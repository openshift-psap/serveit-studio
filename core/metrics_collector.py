"""
ServeIt Studio Metrics Collector
Collects metrics from Prometheus/Thanos for LLM inference optimization.
"""

import os
import json
import logging
import subprocess
from datetime import datetime
from typing import Dict, List, Optional, Any
from dataclasses import dataclass
import requests
from urllib.parse import quote

# Configure logging
logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)


@dataclass
class MetricsConfig:
    """Configuration for metrics collection."""

    thanos_url: str
    namespace: str
    pod_name_pattern: str
    step_seconds: int = 5
    token: Optional[str] = None
    architecture: Optional[str] = None
    gateway_pod_pattern: Optional[str] = None

    @classmethod
    def from_env(cls) -> "MetricsConfig":
        """Create config from environment variables."""
        # Try to get token from env var, fallback to service account token file
        token = os.environ.get("THANOS_TOKEN")
        if not token:
            token_file = "/run/secrets/kubernetes.io/serviceaccount/token"
            if os.path.exists(token_file):
                try:
                    with open(token_file, "r") as f:
                        token = f.read().strip()
                except Exception:
                    pass

        return cls(
            thanos_url=os.environ.get("THANOS_URL", ""),
            namespace=os.environ.get("TARGET_NAMESPACE", "serveit"),
            pod_name_pattern=os.environ.get("POD_NAME_PATTERN", "wide-ep-"),
            step_seconds=int(os.environ.get("METRIC_STEP_SECONDS", "5")),
            token=token,
        )


class MetricsCollector:
    """Collects metrics from Prometheus/Thanos."""

    def __init__(self, config: MetricsConfig):
        self.config = config
        self.session = requests.Session()
        from urllib.parse import urlparse, urlunparse
        import re as _re
        _parsed = urlparse(config.thanos_url or '')
        # Validate thanos_url: only http/https, no userinfo, charset on host
        _host_raw = (_parsed.hostname or '').lower()
        if _parsed.scheme not in ('http', 'https'):
            logger.warning('MetricsCollector: thanos_url scheme must be http/https, got %r — clearing token', _parsed.scheme)
            # keep URL but don't send token (defense in depth)
            _trusted = False
        elif _parsed.username or _parsed.password or '@' in (_parsed.netloc or ''):
            logger.warning('MetricsCollector: thanos_url contains userinfo — stripping and clearing token')
            # strip userinfo for the actual request URL (prevent credential leak via URL)
            _netloc = _parsed.hostname or ''
            if _parsed.port:
                _netloc += f':{_parsed.port}'
            _clean = _parsed._replace(netloc=_netloc)
            try:
                self.config.thanos_url = urlunparse(_clean)
            except Exception:
                pass
            _trusted = False
            _host_raw = (_parsed.hostname or '').lower()
        else:
            if not _host_raw or not _re.fullmatch(r'[a-z0-9.-]+', _host_raw):
                logger.warning('MetricsCollector: thanos_url host %r failed validation — clearing token', _host_raw)
                _trusted = False
            else:
                # Trusted in-cluster/loopback hosts — same allowlist as runner.py
                _trusted = (
                    _host_raw in ('127.0.0.1', 'localhost', '::1')
                    or _host_raw.endswith('.svc')
                    or _host_raw.endswith('.svc.cluster.local')
                    or 'thanos-querier' in _host_raw
                    or 'prometheus' in _host_raw
                )
                if not _trusted and config.token:
                    logger.warning('MetricsCollector: thanos_url host %r not in trusted in-cluster allowlist — stripping bearer token to prevent SA exfil', _host_raw)
        host = _host_raw
        # Loopback port-forward into the target cluster's Thanos — the
        # upstream probe does the same (CERT_NONE in runner.py). The
        # serving cert is signed by the cluster CA, which is not in the
        # instance CA bundle, so stock requests verification fails for
        # every query. This requests build ignores Session.verify, so the
        # flag is also passed explicitly on every request. Loopback only
        # — remote URLs stay verified.
        self.verify = host not in ('localhost', '127.0.0.1', '::1')
        if not self.verify:
            import urllib3
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        # Only attach token if host is trusted; otherwise drop it even if config carried one
        if config.token and _trusted:
            self.session.headers["Authorization"] = f"Bearer {config.token}"
        elif config.token and not _trusted:
            # ensure token not lingering on config for later queries
            self.config.token = None

    def _query_prometheus(self, query: str, start_time: int, end_time: int) -> Dict[str, Any]:
        """
        Execute a Prometheus query over a time range.

        Args:
            query: PromQL query string
            start_time: Start timestamp (unix seconds)
            end_time: End timestamp (unix seconds)

        Returns:
            Query response as dict
        """
        encoded_query = quote(query)
        url = (
            f"{self.config.thanos_url}/api/v1/query_range?"
            f"query={encoded_query}&"
            f"start={start_time}&"
            f"end={end_time}&"
            f"step={self.config.step_seconds}"
        )

        try:
            logger.info(f"Querying: {query[:100]}...")
            response = self.session.get(url, timeout=30, verify=self.verify)
            response.raise_for_status()
            return response.json()
        except requests.RequestException as e:
            logger.error(f"Query failed for '{query[:50]}...': {e}")
            return {}

    def _get_gateway_pod_filter(self) -> str:
        """
        Return a PromQL pod filter that scopes inference gateway metrics to the
        EPP pod for the active architecture. If no architecture/gateway pod
        pattern is set, returns an empty filter (collect across the namespace).

        Returns:
            PromQL filter fragment or empty string
        """
        pattern = self.config.gateway_pod_pattern
        if not pattern and self.config.architecture:
            # EPP pod naming convention: gaie-{arch}-epp
            pattern = f"gaie-{self.config.architecture}-epp.*"
        if not pattern:
            return ""
        return f'pod=~"{pattern}", '

    def _get_istio_gateway_filter(self) -> str:
        """
        Return a PromQL filter that scopes Istio gateway metrics to the
        per-architecture inference gateway (infra-{arch}-inference-gateway).

        Istio request metrics carry a `gateway_name` label (the Gateway
        resource name, e.g. infra-pd-inference-gateway) and a `namespace`
        label. When no architecture is known, fall back to namespace scoping
        only (all Istio gateways in the namespace).

        Returns:
            PromQL filter fragment or empty string
        """
        filters = []
        if self.config.namespace:
            filters.append(f'namespace="{self.config.namespace}"')
        if self.config.architecture:
            gateway_name = f"infra-{self.config.architecture}-inference-gateway"
            filters.append(f'gateway_name="{gateway_name}"')
        if filters:
            return ", ".join(filters) + ", "
        return ""

    def _get_rate_window(self, start_time: int, end_time: int) -> str:
        """
        Calculate rate window as 1/8 of benchmark duration.

        Args:
            start_time: Start timestamp (unix seconds)
            end_time: End timestamp (unix seconds)

        Returns:
            Rate window string (e.g., "120s")
        """
        duration = end_time - start_time
        # Minimum 120s: PodMonitor scrape interval is 30s, and rate() needs
        # at least 2 data points (60s min), with 4x buffer for reliability
        rate_window = max(duration // 8, 120)
        logger.info(f"Benchmark duration: {duration}s, using rate window: {rate_window}s")
        return f"{rate_window}s"

    def _discover_pod_gpu_uuids(self) -> List[str]:
        """GPU UUIDs allocated to the inference pods.

        DRA-allocated GPUs carry no exported_pod label on DCGM series —
        the dcgm-exporter's pod mapping only sees device-plugin
        allocations (verified: our pods' GPUs were unattributed while a
        device-plugin workload's were labeled). The allocated GPU is
        found per pod via nvidia-smi compute-apps (the GPU with an
        attached process), attributed to the pod by matching the
        process's cgroup against the exec'd shell's own cgroup — the
        privileged pods share the host PID namespace, so pids alone
        can't distinguish pods on the same node. Best-effort: pods
        that fail to answer are skipped.
        """
        uuids: List[str] = []
        script = (
            "CG=$(cat /proc/self/cgroup); "
            "nvidia-smi --query-compute-apps=gpu_uuid,pid --format=csv,noheader 2>/dev/null | "
            "while IFS=',' read uuid pid _; do "
            "pid=$(echo $pid | tr -d ' '); "
            "if [ -r /proc/$pid/cgroup ] && grep -qF \"$CG\" /proc/$pid/cgroup 2>/dev/null; then "
            "echo \"$uuid\" | tr -d ' '; fi; done"
        )
        try:
            r = subprocess.run(
                ["kubectl", "get", "pods", "-n", self.config.namespace,
                 "-o", "jsonpath={range .items[*]}{.metadata.name}{'\\n'}{end}"],
                capture_output=True, text=True, timeout=15, check=False,
            )
            if r.returncode != 0:
                return uuids
            pods = [p for p in r.stdout.strip().splitlines()
                    if p.startswith(self.config.pod_name_pattern)]
            for pod in pods:
                try:
                    u = subprocess.run(
                        ["kubectl", "exec", pod, "-n", self.config.namespace,
                         "-c", "vllm", "--", "bash", "-c", script],
                        capture_output=True, text=True, timeout=30, check=False,
                    )
                    if u.returncode == 0:
                        for line in u.stdout.strip().splitlines():
                            line = line.strip()
                            if line.startswith("GPU-"):
                                uuids.append(line)
                except Exception:
                    continue
        except Exception as e:
            logger.warning(f"GPU UUID discovery failed: {e}")
        return list(dict.fromkeys(uuids))  # dedupe, keep order

    def collect_gpu_metrics(self, start_time: int, end_time: int) -> Dict[str, Any]:
        """Collect DCGM GPU metrics.

        Scoped to the inference pods' GPU UUIDs (DRA-proof). Falls back
        to the legacy exported_pod label selector when no UUIDs can be
        discovered (device-plugin clusters where the exporter's pod
        mapping works). Metrics the cluster's exporter does not expose
        return empty and surface as None downstream.

        The full DCGM set is queried — basic device metrics plus the
        PROF grade (SM activity/occupancy, tensor/FP pipes, DRAM,
        NVLink, PCIe) — because availability differs per cluster and
        absent metrics cost nothing.
        """
        logger.info("--- Collecting DCGM GPU metrics ---")

        metrics = {}
        # New dcgm-exporter (v4.9+) names first, legacy names second —
        # both are queried; each cluster answers exactly one of each pair.
        gpu_metric_names = [
            # Basic device metrics (new name, legacy name)
            "DCGM_FI_DEV_GPU_UTIL_RATIO",
            "DCGM_FI_DEV_GPU_UTIL",
            "DCGM_FI_DEV_MEMORY_UTIL_RATIO",
            "DCGM_FI_DEV_MEM_COPY_UTIL",
            "DCGM_FI_DEV_FB_USED_BYTES",
            "DCGM_FI_DEV_FB_USED",
            "DCGM_FI_DEV_BOARD_POWER_WATTS",
            "DCGM_FI_DEV_POWER_USAGE",
            # PROF grade — compute intensity & data movement
            "DCGM_FI_PROF_TENSOR_UTIL_RATIO",
            "DCGM_FI_PROF_PIPE_TENSOR_ACTIVE",
            "DCGM_FI_PROF_GR_ENGINE_UTIL_RATIO",
            "DCGM_FI_PROF_GR_ENGINE_ACTIVE",
            "DCGM_FI_PROF_DRAM_UTIL_RATIO",
            "DCGM_FI_PROF_DRAM_ACTIVE",
            "DCGM_FI_PROF_PCIE_TX_BYTES",
            "DCGM_FI_PROF_PCIE_TX_DATA",
            "DCGM_FI_PROF_PCIE_RX_BYTES",
            "DCGM_FI_PROF_PCIE_RX_DATA",
            # New-only: combined NVLink throughput (legacy splits TX/RX)
            "DCGM_FI_PROF_NVLINK_THROUGHPUT_BYTES_PER_SECOND",
            "DCGM_FI_DEV_NVLINK_THROUGHPUT_BYTES_PER_SECOND",
            # Legacy-only PROF metrics — kept for older exporters
            "DCGM_FI_PROF_SM_ACTIVE",
            "DCGM_FI_PROF_SM_OCCUPANCY",
            "DCGM_FI_PROF_PIPE_FP16_ACTIVE",
            "DCGM_FI_PROF_PIPE_FP32_ACTIVE",
            "DCGM_FI_PROF_PIPE_FP64_ACTIVE",
            "DCGM_FI_PROF_NVLINK_TX_DATA",
            "DCGM_FI_PROF_NVLINK_RX_DATA",
        ]

        uuids = self._discover_pod_gpu_uuids()
        if uuids:
            selector = f'UUID=~"{ "|".join(uuids) }"'
            logger.info(f"DCGM scoped to {len(uuids)} inference GPU UUID(s)")
        else:
            selector = (
                f'exported_namespace="{self.config.namespace}", '
                f'exported_pod=~"{self.config.pod_name_pattern}.*"'
            )
            logger.info("DCGM using legacy exported_pod selector (no UUIDs discovered)")

        for metric_name in gpu_metric_names:
            if metric_name == "DCGM_FI_DEV_FB_USED_BYTES":
                # Exporter v4.9 exports bytes; scale to MB to match the legacy summary unit
                query = f"DCGM_FI_DEV_FB_USED_BYTES{{{selector}}}/1e6"
            else:
                query = f"{metric_name}{{{selector}}}"
            result = self._query_prometheus(query, start_time, end_time)
            metrics[query] = result

        return metrics

    def collect_pod_metrics(self, start_time: int, end_time: int, rate_window: str) -> Dict[str, Any]:
        """Collect pod-level metrics (CPU, memory, network)."""
        logger.info("--- Collecting Pod CPU, Memory, Network metrics ---")

        metrics = {}
        pod_queries = [
            # CPU
            f'irate(container_cpu_usage_seconds_total{{pod=~"{self.config.pod_name_pattern}.*", namespace="{self.config.namespace}"}}[{rate_window}])',
            # Memory
            f'container_memory_working_set_bytes{{pod=~"{self.config.pod_name_pattern}.*", namespace="{self.config.namespace}"}}',
            # Network — eth0 only (management traffic, excludes RDMA/DRA interfaces)
            f'sum by (pod) (irate(container_network_transmit_bytes_total{{pod=~"{self.config.pod_name_pattern}.*", namespace="{self.config.namespace}", interface="eth0"}}[{rate_window}]))',
            f'sum by (pod) (irate(container_network_receive_bytes_total{{pod=~"{self.config.pod_name_pattern}.*", namespace="{self.config.namespace}", interface="eth0"}}[{rate_window}]))',
            f'sum by (pod) (irate(container_network_receive_bytes_total{{pod=~"{self.config.pod_name_pattern}.*", namespace="{self.config.namespace}", interface="eth0"}}[{rate_window}]) + irate(container_network_transmit_bytes_total{{pod=~"{self.config.pod_name_pattern}.*", namespace="{self.config.namespace}", interface="eth0"}}[{rate_window}]))',
            # RDMA/NIXL network — non-eth0 interfaces (DRA-injected enp* NICs)
            f'sum by (pod) (irate(container_network_transmit_bytes_total{{pod=~"{self.config.pod_name_pattern}.*", namespace="{self.config.namespace}", interface!="eth0"}}[{rate_window}]))',
            f'sum by (pod) (irate(container_network_receive_bytes_total{{pod=~"{self.config.pod_name_pattern}.*", namespace="{self.config.namespace}", interface!="eth0"}}[{rate_window}]))',
        ]

        for query in pod_queries:
            result = self._query_prometheus(query, start_time, end_time)
            metrics[query] = result

        return metrics

    def collect_infiniband_metrics(self, start_time: int, end_time: int, rate_window: str) -> Dict[str, Any]:
        """Collect InfiniBand network metrics."""
        logger.info("--- Collecting InfiniBand metrics ---")

        metrics = {}
        ib_queries = [
            f"sum by (instance) (rate(node_infiniband_port_data_transmitted_bytes_total[{rate_window}]))",
            f"sum by (instance) (rate(node_infiniband_port_data_received_bytes_total[{rate_window}]))",
        ]

        for query in ib_queries:
            result = self._query_prometheus(query, start_time, end_time)
            metrics[query] = result

        return metrics

    def collect_vllm_metrics(self, start_time: int, end_time: int, rate_window: str) -> Dict[str, Any]:
        """Collect vLLM-specific metrics."""
        logger.info("--- Collecting vLLM metrics ---")

        metrics = {}

        # Time to First Token (TTFT)
        ttft_queries = [
            f'rate(vllm:time_to_first_token_seconds_sum{{namespace="{self.config.namespace}"}}[{rate_window}])',
            f'rate(vllm:time_to_first_token_seconds_count{{namespace="{self.config.namespace}"}}[{rate_window}])',
            f'histogram_quantile(0.99, sum by(le) (rate(vllm:time_to_first_token_seconds_bucket{{namespace="{self.config.namespace}"}}[{rate_window}])))',
            f'histogram_quantile(0.95, sum by(le) (rate(vllm:time_to_first_token_seconds_bucket{{namespace="{self.config.namespace}"}}[{rate_window}])))',
            f'histogram_quantile(0.90, sum by(le) (rate(vllm:time_to_first_token_seconds_bucket{{namespace="{self.config.namespace}"}}[{rate_window}])))',
            f'histogram_quantile(0.50, sum by(le) (rate(vllm:time_to_first_token_seconds_bucket{{namespace="{self.config.namespace}"}}[{rate_window}])))',
        ]

        # Inter Token Latency (ITL)
        itl_queries = [
            f'rate(vllm:inter_token_latency_seconds_sum{{namespace="{self.config.namespace}"}}[{rate_window}])',
            f'rate(vllm:inter_token_latency_seconds_count{{namespace="{self.config.namespace}"}}[{rate_window}])',
            f'histogram_quantile(0.99, sum by(le) (rate(vllm:inter_token_latency_seconds_bucket{{namespace="{self.config.namespace}"}}[{rate_window}])))',
            f'histogram_quantile(0.95, sum by(le) (rate(vllm:inter_token_latency_seconds_bucket{{namespace="{self.config.namespace}"}}[{rate_window}])))',
            f'histogram_quantile(0.90, sum by(le) (rate(vllm:inter_token_latency_seconds_bucket{{namespace="{self.config.namespace}"}}[{rate_window}])))',
            f'histogram_quantile(0.50, sum by(le) (rate(vllm:inter_token_latency_seconds_bucket{{namespace="{self.config.namespace}"}}[{rate_window}])))',
        ]

        # E2E Request Latency
        e2e_queries = [
            f'rate(vllm:e2e_request_latency_seconds_sum{{namespace="{self.config.namespace}"}}[{rate_window}])',
            f'rate(vllm:e2e_request_latency_seconds_count{{namespace="{self.config.namespace}"}}[{rate_window}])',
            f'histogram_quantile(0.99, sum by(le) (rate(vllm:e2e_request_latency_seconds_bucket{{namespace="{self.config.namespace}"}}[{rate_window}])))',
            f'histogram_quantile(0.95, sum by(le) (rate(vllm:e2e_request_latency_seconds_bucket{{namespace="{self.config.namespace}"}}[{rate_window}])))',
            f'histogram_quantile(0.90, sum by(le) (rate(vllm:e2e_request_latency_seconds_bucket{{namespace="{self.config.namespace}"}}[{rate_window}])))',
            f'histogram_quantile(0.50, sum by(le) (rate(vllm:e2e_request_latency_seconds_bucket{{namespace="{self.config.namespace}"}}[{rate_window}])))',
        ]

        # Prefill and Decode Time
        timing_queries = [
            f'rate(vllm:request_prefill_time_seconds_sum{{namespace="{self.config.namespace}"}}[{rate_window}])',
            f'rate(vllm:request_decode_time_seconds_sum{{namespace="{self.config.namespace}"}}[{rate_window}])',
            f'rate(vllm:request_queue_time_seconds_sum{{namespace="{self.config.namespace}"}}[{rate_window}])',
            f'rate(vllm:request_queue_time_seconds_count{{namespace="{self.config.namespace}"}}[{rate_window}])',
        ]

        # Scheduler State
        scheduler_queries = [
            f'vllm:num_requests_running{{namespace="{self.config.namespace}"}}',
            f'vllm:num_requests_waiting{{namespace="{self.config.namespace}"}}',
            f'vllm:kv_cache_usage_perc{{namespace="{self.config.namespace}"}}',
            # Pod-to-pod routing imbalance: max - min running at each instant
            f'max(vllm:num_requests_running{{namespace="{self.config.namespace}"}}) - min(vllm:num_requests_running{{namespace="{self.config.namespace}"}})',
            # Load distribution CV: stddev/avg (0 = perfect balance, >1 = severe imbalance)
            f'stddev(vllm:num_requests_running{{namespace="{self.config.namespace}"}}) / clamp_min(avg(vllm:num_requests_running{{namespace="{self.config.namespace}"}}), 0.01)',
        ]

        # Token Throughput — sum across pods, split prefill/decode for PD configs
        # For aggregated: all pods count both prompt and generation
        # For PD: prompt_tokens from prefill pods only, generation_tokens from decode pods only
        # (decode pods also report prompt_tokens but those are double-counted)
        throughput_queries = [
            f'sum(rate(vllm:prompt_tokens_total{{namespace="{self.config.namespace}",pod!~".*decode.*"}}[{rate_window}]))',
            f'sum(rate(vllm:generation_tokens_total{{namespace="{self.config.namespace}",pod!~".*prefill.*"}}[{rate_window}]))',
        ]

        # Request Success
        success_queries = [
            f'sum by(finished_reason) (increase(vllm:request_success_total{{namespace="{self.config.namespace}"}}[{rate_window}]))',
            # Per-pod completed requests in this cycle — the routing/fairness
            # signal. Kept separate from the torch profiler, which can miss
            # a pod's trace window entirely.
            f'sum by(pod) (increase(vllm:request_success_total{{namespace="{self.config.namespace}"}}[{rate_window}]))',
            f'sum by(le) (increase(vllm:request_prompt_tokens_bucket{{namespace="{self.config.namespace}"}}[{rate_window}]))',
            f'sum by(le) (increase(vllm:request_generation_tokens_bucket{{namespace="{self.config.namespace}"}}[{rate_window}]))',
        ]

        # Additional Metrics
        extra_queries = [
            f'rate(vllm:request_max_num_generation_tokens_sum{{namespace="{self.config.namespace}"}}[{rate_window}])',
            f'rate(vllm:prefix_cache_hits_total{{namespace="{self.config.namespace}"}}[{rate_window}])',
            f'rate(vllm:prefix_cache_queries_total{{namespace="{self.config.namespace}"}}[{rate_window}])',
            f'rate(vllm:num_preemptions_total{{namespace="{self.config.namespace}"}}[{rate_window}])',
        ]

        # Collect all vLLM metrics
        all_queries = (
            ttft_queries
            + itl_queries
            + e2e_queries
            + timing_queries
            + scheduler_queries
            + throughput_queries
            + success_queries
            + extra_queries
        )

        for query in all_queries:
            result = self._query_prometheus(query, start_time, end_time)
            metrics[query] = result

        return metrics

    def collect_lora_metrics(self, start_time: int, end_time: int, rate_window: str) -> Dict[str, Any]:
        """Collect LoRA adapter and hot-pod routing metrics.

        vLLM only emits vllm:lora_requests_info when --enable-lora is set;
        on non-LoRA tests these queries return empty (harmless). The gauge
        value is a scrape timestamp (set_to_current_time) — the signal lives
        in the labels: max_lora, running_lora_adapters, waiting_lora_adapters
        (comma-joined adapter lists; each label-set change creates a new
        series, so churn is visible as distinct label-sets in the result).
        """
        logger.info("--- Collecting LoRA / routing metrics ---")

        ns = self.config.namespace
        lora_queries = [
            # Per-pod adapter residency: which adapters are running/waiting on
            # each pod, plus the max_loras budget. Adapter-pod affinity evidence
            # for routing validation (RFE-2527): requests for adapter X should
            # land on pods where X appears in running_lora_adapters.
            f'vllm:lora_requests_info{{namespace="{ns}"}}',
            # Per-pod TTFT quantiles — a misrouted request (adapter not
            # GPU-resident on that pod) pays CPU->GPU adapter swap-in, showing
            # up as TTFT spread/bimodality across pods. min/max of the per-pod
            # series = hot-hit vs cold-swap latency delta.
            f'histogram_quantile(0.99, sum by(pod, le) (rate(vllm:time_to_first_token_seconds_bucket{{namespace="{ns}"}}[{rate_window}])))',
            f'histogram_quantile(0.50, sum by(pod, le) (rate(vllm:time_to_first_token_seconds_bucket{{namespace="{ns}"}}[{rate_window}])))',
            # Waiting-queue imbalance across pods: hot-pod overload queues
            # while cold pods idle (0 = perfect balance, >1 = severe).
            f'stddev(vllm:num_requests_waiting{{namespace="{ns}"}}) / clamp_min(avg(vllm:num_requests_waiting{{namespace="{ns}"}}), 0.01)',
        ]

        metrics = {}
        for query in lora_queries:
            result = self._query_prometheus(query, start_time, end_time)
            metrics[query] = result

        return metrics

    def collect_inference_metrics(self, start_time: int, end_time: int, rate_window: str) -> Dict[str, Any]:
        """Collect inference gateway/GAIE metrics."""
        logger.info("--- Collecting Inference Gateway metrics ---")

        gw_filter = self._get_gateway_pod_filter()
        metrics = {}

        # Gateway/EPP request latency — scoped to the active gateway pod so
        # latency from other architectures' gateways is not mixed in.
        inference_queries = [
            f'sum(rate(inference_objective_request_duration_seconds_bucket{{{gw_filter}namespace="{self.config.namespace}"}}[{rate_window}])) by (le)',
            f'sum(rate(inference_extension_scheduler_e2e_duration_seconds_bucket{{{gw_filter}namespace="{self.config.namespace}"}}[{rate_window}])) by (le)',
            f'sum(rate(inference_objective_request_duration_seconds_count{{{gw_filter}namespace="{self.config.namespace}"}}[{rate_window}]))',
            f'sum(rate(inference_objective_request_duration_seconds_sum{{{gw_filter}namespace="{self.config.namespace}"}}[{rate_window}]))',
            f'sum(rate(inference_extension_scheduler_e2e_duration_seconds_count{{{gw_filter}namespace="{self.config.namespace}"}}[{rate_window}]))',
            f'sum(rate(inference_extension_scheduler_e2e_duration_seconds_sum{{{gw_filter}namespace="{self.config.namespace}"}}[{rate_window}]))',
            # Cross-pod gateway metrics — keep per-pod breakdown
            f'sum by (pod) (irate(inference_objective_output_tokens_sum{{{gw_filter}namespace="{self.config.namespace}"}}[{rate_window}]))',
            f'sum by (pod) (irate(inference_objective_request_total{{{gw_filter}namespace="{self.config.namespace}"}}[{rate_window}]))',
            f'sum by (pod) (irate(inference_objective_request_error_total{{{gw_filter}namespace="{self.config.namespace}"}}[{rate_window}]))',
            f'inference_objective_running_requests{{{gw_filter}namespace="{self.config.namespace}"}}',
            f'inference_pool_average_kv_cache_utilization{{{gw_filter}namespace="{self.config.namespace}"}}',
            f'inference_pool_average_queue_size{{{gw_filter}namespace="{self.config.namespace}"}}',
            f'sum by (pod) (inference_pool_per_pod_queue_size{{{gw_filter}namespace="{self.config.namespace}"}})',
            f'inference_pool_ready_pods{{{gw_filter}namespace="{self.config.namespace}"}}',
        ]

        for query in inference_queries:
            result = self._query_prometheus(query, start_time, end_time)
            metrics[query] = result

        # EPP plugin telemetry: affinity-filter decision outcomes (sticky /
        # no_match / load_override / exploration / not_applicable) and the
        # inflight-load-producer gauges. These drive filter-composition
        # tuning (threshold moves, queueThresholdTokens calibration).
        epp_queries = [
            f'sum by (outcome) (increase(llm_d_epp_prefix_cache_affinity_filter_decisions_total{{namespace="{self.config.namespace}"}}[{rate_window}]))',
            f'max(llm_d_epp_inflight_tokens{{namespace="{self.config.namespace}"}})',
            f'avg(llm_d_epp_inflight_tokens{{namespace="{self.config.namespace}"}})',
        ]
        for query in epp_queries:
            result = self._query_prometheus(query, start_time, end_time)
            metrics[query] = result

        return metrics

    def collect_gateway_network_metrics(self, start_time: int, end_time: int, rate_window: str) -> Dict[str, Any]:
        """Collect network/TCP-level latency to the inference gateways.

        Covers two sources:
        1. Istio gateway request duration histogram
           (istio_request_duration_milliseconds_*) — the time a request spends
           traversing the Istio gateway (includes connection handling).
        2. OpenShift network diagnostics TCP connect latency gauge
           (pod_network_connectivity_check_tcp_connect_latency_gauge) — the
           cluster's own measurement of TCP connect latency between components.
        """
        logger.info("--- Collecting Gateway network latency metrics ---")

        istio_filter = self._get_istio_gateway_filter()
        metrics = {}

        # Istio gateway request duration (histogram, ms) — scoped to the active
        # architecture's gateway so other gateways in the namespace don't leak in.
        istio_queries = [
            f"sum(rate(istio_request_duration_milliseconds_bucket{{{istio_filter}}}[{rate_window}])) by (le)",
            f"sum(rate(istio_request_duration_milliseconds_sum{{{istio_filter}}}[{rate_window}]))",
            f"sum(rate(istio_request_duration_milliseconds_count{{{istio_filter}}}[{rate_window}]))",
            f"histogram_quantile(0.99, sum by(le) (rate(istio_request_duration_milliseconds_bucket{{{istio_filter}}}[{rate_window}])))",
            f"histogram_quantile(0.95, sum by(le) (rate(istio_request_duration_milliseconds_bucket{{{istio_filter}}}[{rate_window}])))",
            f"histogram_quantile(0.90, sum by(le) (rate(istio_request_duration_milliseconds_bucket{{{istio_filter}}}[{rate_window}])))",
            f"histogram_quantile(0.50, sum by(le) (rate(istio_request_duration_milliseconds_bucket{{{istio_filter}}}[{rate_window}])))",
        ]

        for query in istio_queries:
            result = self._query_prometheus(query, start_time, end_time)
            metrics[query] = result

        # OpenShift network diagnostics — TCP connect latency gauge (ms).
        # Cluster-wide; no namespace scoping (lives in openshift-network-diagnostics).
        tcp_queries = [
            "pod_network_connectivity_check_tcp_connect_latency_gauge",
            "sum by (checkName) (pod_network_connectivity_check_tcp_connect_latency_gauge)",
        ]

        for query in tcp_queries:
            result = self._query_prometheus(query, start_time, end_time)
            metrics[query] = result

        return metrics

    def collect_all_metrics(self, start_time: datetime, end_time: datetime, output_file: str) -> Dict[str, Any]:
        """
        Collect all metrics and save to file.

        Args:
            start_time: Benchmark start time
            end_time: Benchmark end time
            output_file: Path to output JSON file

        Returns:
            Complete metrics data
        """
        start_unix = int(start_time.timestamp())
        end_unix = int(end_time.timestamp())
        rate_window = self._get_rate_window(start_unix, end_unix)

        logger.info(f"Collecting metrics from {start_time} to {end_time}")

        # Collect all metric categories
        all_metrics = {"benchmark_start": start_time.isoformat(), "benchmark_end": end_time.isoformat(), "metrics": {}}

        # GPU metrics
        all_metrics["metrics"].update(self.collect_gpu_metrics(start_unix, end_unix))

        # Pod metrics
        all_metrics["metrics"].update(self.collect_pod_metrics(start_unix, end_unix, rate_window))

        # InfiniBand metrics
        all_metrics["metrics"].update(self.collect_infiniband_metrics(start_unix, end_unix, rate_window))

        # vLLM metrics
        all_metrics["metrics"].update(self.collect_vllm_metrics(start_unix, end_unix, rate_window))

        # LoRA / hot-pod routing metrics (empty on non-LoRA tests)
        all_metrics["metrics"].update(self.collect_lora_metrics(start_unix, end_unix, rate_window))

        # Inference gateway metrics
        all_metrics["metrics"].update(self.collect_inference_metrics(start_unix, end_unix, rate_window))

        # Gateway network latency metrics (Istio + TCP connect)
        all_metrics["metrics"].update(self.collect_gateway_network_metrics(start_unix, end_unix, rate_window))

        # Save to file
        with open(output_file, "w") as f:
            json.dump(all_metrics, f, indent=2)

        logger.info(f"--- Metrics collection complete. Data saved to {output_file} ---")
        return all_metrics




def extract_resource_series(metrics_file: str, max_points: int = 40) -> Optional[Dict]:
    """Extract a compact per-pod CPU/memory time series from a saved
    Prometheus metrics file, for the Resources report tab.

    Reads the container_memory_working_set_bytes and
    irate(container_cpu_usage_seconds_total) queries, downsamples each pod's
    series to <= max_points bucket averages, and returns:
      {pods: [...], times: [...seconds from start...],
       mem_mib: {pod: [...]}, cpu_mc: {pod: [...]}}
    """
    import json as _json

    try:
        with open(metrics_file) as f:
            data = _json.load(f)
    except Exception:
        return None
    metrics = data.get("metrics", data) if isinstance(data, dict) else None
    if not isinstance(metrics, dict):
        return None

    def series_for(pred):
        for q, res in metrics.items():
            if not pred(q):
                continue
            r = (res.get("data") or {}).get("result") if isinstance(res, dict) else None
            if r:
                return r
        return None

    mem = series_for(lambda q: "container_memory_working_set_bytes" in q)
    cpu = series_for(
        lambda q: "container_cpu_usage_seconds_total" in q and "irate" in q
    )
    if not mem and not cpu:
        return None

    def collect(result):
        by_pod = {}
        for s in result or []:
            pod = (s.get("metric") or {}).get("pod") or "?"
            vals = [(float(t), float(v)) for t, v in s.get("values", []) if v is not None]
            if vals:
                by_pod[pod] = vals
        return by_pod

    mem_by_pod = collect(mem)
    cpu_by_pod = collect(cpu)
    pods = sorted(set(mem_by_pod) | set(cpu_by_pod))
    if not pods:
        return None

    t0 = min(vs[0][0] for vs in list(mem_by_pod.values()) + list(cpu_by_pod.values()))
    t1 = max(vs[-1][0] for vs in list(mem_by_pod.values()) + list(cpu_by_pod.values()))
    span = max(t1 - t0, 1)
    n = min(max_points, max(2, int(span)))
    step = span / n

    def downsample(by_pod, scale):
        out = {}
        for pod, vals in by_pod.items():
            buckets = [[] for _ in range(n)]
            for t, v in vals:
                idx = min(int((t - t0) / step), n - 1)
                buckets[idx].append(v * scale)
            out[pod] = [
                round(sum(b) / len(b), 1) if b else None for b in buckets
            ]
        return out

    return {
        "pods": pods,
        "times": [round(i * step) for i in range(n)],
        "mem_mib": downsample(mem_by_pod, 1.0 / (1024 * 1024)) if mem_by_pod else {},
        "cpu_mc": downsample(cpu_by_pod, 1000.0) if cpu_by_pod else {},
    }


def main():
    """Main entry point for standalone execution."""
    import argparse
    from dateutil import parser as date_parser

    arg_parser = argparse.ArgumentParser(description="Collect Prometheus/Thanos metrics for LLM inference benchmarking")
    arg_parser.add_argument("--start-time", required=True, help="Start time (ISO format or parseable string)")
    arg_parser.add_argument("--end-time", required=True, help="End time (ISO format or parseable string)")
    arg_parser.add_argument("--output", required=True, help="Output JSON file path")
    arg_parser.add_argument("--thanos-url", help="Thanos URL (overrides env var)")
    arg_parser.add_argument("--namespace", help="Target namespace (overrides env var)")
    arg_parser.add_argument("--pod-pattern", help="Pod name pattern (overrides env var)")

    args = arg_parser.parse_args()

    # Parse times
    start_time = date_parser.parse(args.start_time)
    end_time = date_parser.parse(args.end_time)

    # Create config
    config = MetricsConfig.from_env()
    if args.thanos_url:
        config.thanos_url = args.thanos_url
    if args.namespace:
        config.namespace = args.namespace
    if args.pod_pattern:
        config.pod_name_pattern = args.pod_pattern

    # Collect metrics
    collector = MetricsCollector(config)
    collector.collect_all_metrics(start_time, end_time, args.output)


if __name__ == "__main__":
    main()
