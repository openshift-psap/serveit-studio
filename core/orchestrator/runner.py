"""TestOrchestrator — main test runner and infrastructure management."""

import os
import json
import re
import time
import copy
import socket
import logging
import subprocess
from datetime import datetime
from pathlib import Path
from typing import List, Optional, Callable

from dataclasses import asdict

from core.orchestrator.result import TestResult
from core.config_generator import TestConfig, OptimizationPlan
from core.deployment_manager import DeploymentManager
from core.metrics_collector import MetricsCollector, MetricsConfig
from core.orchestrator.parser import ParserMixin
from core.orchestrator.guidellm import GuidellmMixin

logger = logging.getLogger(__name__)


def _discover_monitoring_services(env):
    """Discover Prometheus/Thanos services the workload kubeconfig may reach.

    Tries a cluster-wide service list first (full-access kubeconfigs), then
    falls back to the monitoring namespaces, where scoped instances hold a
    namespace-scoped read grant by provisioning. Returns (services, warnings).
    """
    import json as _json2

    services = []
    warnings = []

    def _collect_from(payload):
        for svc in payload.get("items", []):
            name = svc["metadata"]["name"]
            ns = svc["metadata"]["namespace"]
            if "thanos-querier" in name or "prometheus" in name:
                for p in svc.get("spec", {}).get("ports", []):
                    services.append((ns, name, p["port"], p.get("name", "")))

    try:
        r = subprocess.run(
            ["kubectl", "get", "svc", "-A", "-o", "json"],
            capture_output=True, text=True, timeout=15, env=env, check=False,
        )
        if r.returncode == 0:
            _collect_from(_json2.loads(r.stdout))
            return services, warnings
        warnings.append(f"kubectl get svc -A denied (rc={r.returncode}) — falling back to monitoring namespaces")
        for ns in ("openshift-monitoring", "openshift-user-workload-monitoring"):
            r2 = subprocess.run(
                ["kubectl", "get", "svc", "-n", ns, "-o", "json"],
                capture_output=True, text=True, timeout=15, env=env, check=False,
            )
            if r2.returncode == 0:
                _collect_from(_json2.loads(r2.stdout))
            else:
                warnings.append(f"kubectl get svc -n {ns} (rc={r2.returncode}): {(r2.stderr or '').strip()[:300]}")
    except Exception as e:
        warnings.append(f"kubectl get svc raised: {e}")
    return services, warnings


def _is_trusted_thanos_host(url: str) -> bool:
    """Return True only for loopback/in-cluster hosts — blocks SA-token exfil to external hosts.

    Allowlist: 127.0.0.1, localhost, ::1, *.svc, *.svc.cluster.local,
    thanos-querier*, prometheus* (and any host containing those substrings).
    Rejects userinfo in URL and non-http(s) schemes.
    """
    try:
        from urllib.parse import urlparse as _up
        p = _up(url or '')
        if p.scheme not in ('http', 'https'):
            return False
        # Reject userinfo — attacker could smuggle creds in URL
        if p.username or p.password or '@' in (p.netloc or ''):
            return False
        h = (p.hostname or '').lower()
        if not h:
            return False
        if h in ('127.0.0.1', 'localhost', '::1'):
            return True
        if h.endswith('.svc') or h.endswith('.svc.cluster.local'):
            return True
        if 'thanos-querier' in h or 'prometheus' in h:
            return True
        # also allow bare in-cluster short names like thanos-querier, prometheus-k8s
        if h.startswith('thanos-querier') or h.startswith('prometheus'):
            return True
        return False
    except Exception:
        return False


def _thanos_url_ok(url: str) -> bool:
    """Validate thanos_url is http/https without userinfo; logs on reject."""
    try:
        from urllib.parse import urlparse as _up2
        p = _up2(url or '')
        if p.scheme not in ('http', 'https'):
            logger.warning('thanos_url rejected: scheme must be http/https, got %r', p.scheme)
            return False
        if p.username or p.password or '@' in (p.netloc or ''):
            logger.warning('thanos_url rejected: userinfo not allowed in URL')
            return False
        h = (p.hostname or '').lower()
        if not h:
            logger.warning('thanos_url rejected: empty host')
            return False
        import re as _re
        if not _re.fullmatch(r'[a-z0-9.-]+', h):
            logger.warning('thanos_url rejected: host %r failed charset check', h)
            return False
        return True
    except Exception as e:
        logger.warning('thanos_url validation error: %s', e)
        return False


class TestOrchestrator(ParserMixin, GuidellmMixin):
    """Orchestrates test deployment, benchmarking, and result collection."""

    def __init__(
        self,
        namespace: str = "serveit",
        kubeconfig: Optional[str] = None,
        thanos_url: Optional[str] = None,
        deployment_timeout: int = 3600,
        test_duration: int = 300,
        run_id: Optional[int] = None,
        simulation: bool = False,
    ):
        """
        Initialize TestOrchestrator.

        Args:
            namespace: Kubernetes namespace
            kubeconfig: Path to kubeconfig file
            thanos_url: Thanos/Prometheus URL for metrics collection (if None, will auto-discover)
            deployment_timeout: Timeout for deployment readiness (seconds)
            test_duration: Default test duration (seconds)
        """
        self.namespace = namespace
        self.deployment_timeout = deployment_timeout
        self.test_duration = test_duration
        self.run_id = run_id
        self.simulation = simulation
        self._pf_process = None

        self.deployment_manager = DeploymentManager(namespace=namespace, kubeconfig=kubeconfig)

        # Pod pprof profiling (EPP always; vLLM when enable_pprof is set)
        from core.profile_collector import ProfileCollector

        self.profile_collector = ProfileCollector(
            self.deployment_manager.kubectl, namespace,
            workload_pod=getattr(self, "_guidellm_pod_name", "serveit-workload"),
            run_id=run_id,
        )

        if simulation:
            self.metrics_collector = None
            return

        # Enable namespace monitoring for metrics collection (OpenShift only)
        self._enable_namespace_monitoring(namespace)

        # Auto-discover Thanos/Prometheus URL if not provided
        is_remote = kubeconfig or os.environ.get("KUBECONFIG")
        if thanos_url is None and not is_remote:
            thanos_url = self._get_thanos_url()

        # Port-forward to Prometheus (remote clusters, vanilla K8s, or when local Thanos not found)
        if thanos_url is None:
            thanos_url = self._start_prometheus_port_forward(kubeconfig)

        self.metrics_collector = None
        if thanos_url:
            # Cheap SSRF/SA-token guard: validate URL shape before any token handling
            if not _thanos_url_ok(thanos_url):
                logger.warning('thanos_url %r failed validation — metrics collection disabled', thanos_url)
                thanos_url = None
        if thanos_url:
            logger.info(f"Initializing MetricsCollector with Thanos URL: {thanos_url}")

            # Use bearer token from port-forward setup if available, or create one
            # — but only for loopback/in-cluster hosts; never send SA token to external host
            _trusted = _is_trusted_thanos_host(thanos_url)
            token = getattr(self, "_prom_bearer", None)
            # If we already have a pf bearer but host is untrusted, drop it (defense in depth)
            if token and not _trusted:
                logger.warning('thanos_url host %r is not trusted — stripping bearer token to prevent exfil', thanos_url)
                token = None
            if not token and _trusted and not thanos_url.startswith("http://localhost"):
                # Best: create a token for the instance namespace SA (has monitoring RBAC)
                try:
                    r = subprocess.run(
                        ["kubectl", "create", "token", "default", "-n", namespace, "--duration=24h"],
                        capture_output=True,
                        text=True,
                        timeout=10,
                    )
                    if r.returncode == 0 and r.stdout.strip():
                        token = r.stdout.strip()
                        logger.info(f"Created token for SA default in namespace {namespace}")
                except Exception:
                    pass
                # Fallback: kubeconfig token
                if not token:
                    try:
                        r = subprocess.run(
                            ["kubectl", "config", "view", "--raw", "-o", "jsonpath={.users[0].user.token}"],
                            capture_output=True,
                            text=True,
                            timeout=5,
                        )
                        if r.returncode == 0 and r.stdout.strip():
                            token = r.stdout.strip()
                            logger.info("Loaded token from kubeconfig for Thanos authentication")
                    except Exception:
                        pass
                # Last resort: local SA token
                if not token:
                    token_file = "/run/secrets/kubernetes.io/serviceaccount/token"
                    if os.path.exists(token_file):
                        try:
                            with open(token_file, "r") as f:
                                token = f.read().strip()
                            logger.info("Loaded local SA token for Thanos authentication")
                        except Exception as e:
                            logger.warning(f"Failed to read service account token: {e}")

            metrics_config = MetricsConfig(
                thanos_url=thanos_url, namespace=namespace, pod_name_pattern="", step_seconds=5, token=token
            )
            self.metrics_collector = MetricsCollector(metrics_config)
        else:
            logger.warning("No Thanos URL provided - metrics collection will be disabled")

    def _start_prometheus_port_forward(self, kubeconfig: Optional[str]) -> Optional[str]:
        """Start kubectl port-forward to Prometheus. Works with explicit kubeconfig or in-cluster SA."""
        kubeconfig = kubeconfig or os.environ.get("KUBECONFIG")

        s = socket.socket()
        s.bind(("", 0))
        port = s.getsockname()[1]
        s.close()

        env = os.environ.copy()
        if kubeconfig:
            env["KUBECONFIG"] = os.path.expanduser(kubeconfig)

        # Auto-discover Prometheus/Thanos services and port-forward
        import urllib.request, ssl

        # Discover services with prometheus/thanos in the name across all namespaces
        prom_services = []
        prom_services, _discovery_warnings = _discover_monitoring_services(env)
        for _w in _discovery_warnings:
            logger.warning("Prometheus discovery: %s", _w)
        if not prom_services:
            logger.warning(
                "Prometheus discovery found no thanos/prometheus services — metrics collection will be DISABLED "
                "(EPP tuning and the vLLM Metrics tab will be empty). This is usually missing RBAC for the "
                "workload kubeconfig — it needs `services` list (+ pods/portforward for port-forward) in "
                "openshift-monitoring, or an externally reachable thanos_url via the run config/THANOS_URL env.",
            )

        # Prioritize: thanos-querier first, then user-workload prometheus, then platform, then vanilla
        def _sort_key(entry):
            ns, name, port_num, port_name = entry
            if "thanos-querier" in name:
                return (0, port_num)
            if "user-workload" in ns:
                return (1, port_num)
            if "openshift-monitoring" in ns:
                return (2, port_num)
            return (3, port_num)

        prom_services.sort(key=_sort_key)

        if prom_services:
            logger.info(f"Discovered {len(prom_services)} Prometheus/Thanos service ports")

        # Get bearer token for OpenShift auth
        bearer = None
        try:
            token_r = subprocess.run(
                ["kubectl", "create", "token", "default", "-n", self.namespace, "--duration=12h"],
                capture_output=True,
                text=True,
                timeout=10,
                env=env,
                check=False,
            )
            if token_r.returncode == 0:
                bearer = token_r.stdout.strip()
            else:
                logger.warning(
                    "Prometheus discovery: kubectl create token failed (rc=%s): %s — metrics queries may be unauthorized",
                    token_r.returncode, (token_r.stderr or "").strip()[:300],
                )
        except Exception as e:
            logger.warning("Prometheus discovery: kubectl create token raised: %s", e)

        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE

        # First try direct in-cluster connection (no port-forward needed)
        for svc_ns, svc_name, svc_port, port_name in prom_services:
            for scheme in ("http", "https"):
                try:
                    direct_url = f"{scheme}://{svc_name}.{svc_ns}.svc:{svc_port}"
                    req = urllib.request.Request(
                        f"{direct_url}/api/v1/query?query=up",
                        headers={"Authorization": f"Bearer {bearer}"} if bearer else {},
                    )
                    kw = {"timeout": 3}
                    if scheme == "https":
                        kw["context"] = ctx
                    r = urllib.request.urlopen(req, **kw)
                    if r.status == 200:
                        if bearer:
                            self._prom_bearer = bearer
                        logger.info(f"Direct connection to {svc_ns}/{svc_name}:{svc_port} at {direct_url}")
                        return direct_url
                except Exception:
                    continue

        # Fallback: port-forward (needed when running outside the cluster)
        for svc_ns, svc_name, svc_port, port_name in prom_services:
            try:
                self._pf_process = subprocess.Popen(
                    ["kubectl", "port-forward", "-n", svc_ns, f"svc/{svc_name}", f"{port}:{svc_port}"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    env=env,
                )
                time.sleep(2)
                if self._pf_process.poll() is not None:
                    self._pf_process = None
                    continue

                for scheme, headers in [
                    ("https", {"Authorization": f"Bearer {bearer}"} if bearer else {}),
                    ("https", {}),
                    ("http", {}),
                ]:
                    try:
                        req = urllib.request.Request(
                            f"{scheme}://localhost:{port}/api/v1/query?query=up", headers=headers
                        )
                        kw = {"timeout": 3}
                        if scheme == "https":
                            kw["context"] = ctx
                        r = urllib.request.urlopen(req, **kw)
                        if r.status == 200:
                            if bearer and "Authorization" in headers:
                                self._prom_bearer = bearer
                            url = f"{scheme}://localhost:{port}"
                            logger.info(f"Port-forwarding to {svc_ns}/{svc_name}:{svc_port} at {url}")
                            return url
                    except Exception:
                        continue

                self._pf_process.terminate()
                self._pf_process = None
            except Exception:
                if self._pf_process and self._pf_process.poll() is None:
                    self._pf_process.terminate()
                self._pf_process = None

        logger.warning(
            "Prometheus port-forward: could not connect to any Prometheus service "
            "(see discovery warnings above — usually RBAC, not network)"
        )
        return None

    def cleanup(self):
        """Clean up resources (port-forwards, etc.)."""
        if self._pf_process and self._pf_process.poll() is None:
            logger.info("Stopping Prometheus port-forward")
            self._pf_process.terminate()
            try:
                self._pf_process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._pf_process.kill()
            self._pf_process = None

    def cleanup_deployment(self, config: TestConfig, log_callback=None):
        """Clean up a test deployment (LWS + services). Used by sweeps to clean up after all levels."""
        if log_callback:
            log_callback(f"🧹 Cleaning up deployment: {config.test_id}")
        self.deployment_manager.delete_deployment(config.deploy_selector_id, config.architecture, log_callback=log_callback)
        self.deployment_manager.wait_for_pods_terminated(config.deploy_selector_id, timeout=300, log_callback=log_callback)

    def _get_service_endpoint(
        self, test_id: str, architecture: str, log_callback: Optional[Callable[[str], None]] = None
    ) -> Optional[str]:
        """
        Get service endpoint for a deployed configuration via Istio gateway.

        Args:
            test_id: Test ID
            architecture: Architecture type
            log_callback: Optional callback for logging

        Returns:
            Service endpoint URL or None if not found
        """
        # Always use gateway discovery - NEVER use direct pod/service IPs
        return self._discover_istio_gateway(
            namespace=self.namespace, test_id=test_id, architecture=architecture, log_callback=log_callback
        )

    def _run_curl_test(
        self, endpoint: str, config: TestConfig, log_callback: Optional[Callable[[str], None]] = None
    ) -> bool:
        """
        Run a curl test via the workload pod to verify the gateway endpoint.
        Uses kubectl exec so it works for both local and remote clusters.
        """
        try:
            if log_callback:
                log_callback(f"🔍 Testing endpoint: {endpoint}")

            import shlex as _shlex_curl
            def _remote_curl(url, method="GET", data=None, timeout=10):
                if data:
                    cmd = f"curl -s -o /dev/null -w '%{{http_code}}' --connect-timeout {timeout} -X {method} -H 'Content-Type: application/json' -d {_shlex_curl.quote(data)} {_shlex_curl.quote(url)}"
                else:
                    cmd = f"curl -s -o /dev/null -w '%{{http_code}}' --connect-timeout {timeout} {_shlex_curl.quote(url)}"
                r = self.deployment_manager.kubectl.run(
                    ["exec", self._guidellm_pod_name, "-n", self.namespace, "--", "bash", "-c", cmd], check=False
                )
                return r.stdout.strip() if r.returncode == 0 else "000"

            # Try models endpoint
            models_url = f"{endpoint}/models"
            if log_callback:
                log_callback(f"   Checking models endpoint: {models_url}")
            code = _remote_curl(models_url)
            if code == "200":
                if log_callback:
                    log_callback(f"   ✅ Models endpoint passed: {code}")
                return True
            elif log_callback:
                log_callback(f"   ⚠️  Models endpoint returned: {code}")

            # Try health endpoint
            health_url = endpoint.replace("/v1", "/health")
            if log_callback:
                log_callback(f"   Checking health endpoint: {health_url}")
            code = _remote_curl(health_url)
            if code == "200":
                if log_callback:
                    log_callback(f"   ✅ Health check passed: {code}")
                return True
            elif log_callback:
                log_callback(f"   ⚠️  Health endpoint returned: {code}")

            return False

        except Exception as e:
            error_msg = f"Curl test failed: {e}"
            logger.error(error_msg)
            if log_callback:
                log_callback(f"❌ {error_msg}")
            return False

    def _calibrate_epp_if_needed(self, config, log_callback=None):
        """Calibrate the EPP prefix-cache-affinity-filter once per (model, gpu, tp).

        Runs the peak-prefill measurement against one serving pod (fresh
        random token-ID prompts, prefix cache always misses), persists it,
        derives maxTTFTPenaltyMs from the workload's ISL (the re-prefill
        crossover), injects both into the EPP config, and restarts the EPP
        deployment once to load the tuned config. No-op when the config
        doesn't use the affinity filter, already carries explicit
        parameters, or a stored calibration applies.
        """
        try:
            from core.epp_calibration import (
                calibrate_peak_prefill,
                derive_max_ttft_penalty_ms,
                get_stored_calibration,
                store_calibration,
                inject_affinity_filter_params,
            )
        except ImportError:
            return

        if not getattr(config, "epp_calibrate_affinity", False):
            return  # opt-in: only measure when the user enabled calibration

        # Detect the affinity filter from the LIVE configmap — covers both
        # config sources: custom raw_yaml AND the upstream-default templates
        # (3.6 defaults contain the filter but carry no raw_yaml, so checking
        # config.epp_config alone misses them).
        gaie_name = f"gaie-{config.architecture}-epp"
        kubectl = self.deployment_manager.kubectl
        r = kubectl.run(
            ["get", "configmap", gaie_name, "-n", self.namespace, "-o", "json"],
            check=False, timeout=15,
        )
        if r.returncode != 0:
            return
        import json as _json
        try:
            cm = _json.loads(r.stdout)
        except Exception:
            return
        config_key = None
        raw_yaml = None
        for key, val in (cm.get("data") or {}).items():
            if "prefix-cache-affinity-filter" in val:
                config_key, raw_yaml = key, val
                break
        if not raw_yaml:
            if log_callback:
                log_callback("   📐 EPP affinity: filter not present in the deployed "
                             "config — calibration N/A")
            return  # no affinity filter in the deployed config
        if ("peakPrefillThroughput" in raw_yaml
                and not getattr(config, "_epp_peak_provisional", False)):
            return  # explicit parameters — respect them

        model = config.model_name
        tp = getattr(config, "tensor_parallelism", 1) or 1
        # Hardware label for the calibration key. The scanner exposes a
        # ClusterResources *object*, while session configs carry a dict —
        # handle both, then fall back to explicit fields on the config.
        def _labels(src):
            if not src:
                return "", ""
            if isinstance(src, dict):
                return (src.get("gpu_model") or "", src.get("gpu_type") or "")
            return (getattr(src, "gpu_model", None) or "",
                    getattr(src, "gpu_type", None) or "")

        gpu_model, gpu_type = "", ""
        for _src in (getattr(config, "cluster_resources", None),
                     getattr(self, "cluster_resources", None)):
            _m, _t = _labels(_src)
            if _m or _t:
                gpu_model, gpu_type = _m, _t
                break
        gpu_model = gpu_model or getattr(config, "gpu_model", None) or ""
        gpu_type = gpu_type or getattr(config, "gpu_type", None) or ""
        db_path = "/mnt/storage/serveit.db"

        # Simulation must not inherit a real-GPU measurement (BLIS policy).
        _is_blis = bool(getattr(config, "use_blis", False))
        stored = get_stored_calibration(db_path, model, gpu_model, tp,
                                        gpu_type=gpu_type,
                                        exclude_real=_is_blis)
        if stored:
            peak = stored["peak_prefill_throughput"]
            if log_callback:
                log_callback(
                    f"   📐 EPP affinity: using stored calibration "
                    f"({peak} tok/s, {stored.get('source', 'real')}, "
                    f"{stored['calibrated_at'][:16]})"
                )
        else:
            if log_callback:
                log_callback("   📐 Calibrating EPP affinity filter (peak prefill throughput)...")
            # Find one serving pod + the workload pod for the measurement
            kubectl = self.deployment_manager.kubectl
            r = kubectl.run(
                ["get", "pods", "-n", self.namespace, "-l",
                 f"llm-d.ai/test-id={config.deploy_selector_id}",
                 "-o", 'jsonpath={.items[0].metadata.name}{" "}{.items[0].status.podIP}'],
                check=False, timeout=15,
            )
            if r.returncode != 0 or not r.stdout.strip():
                if log_callback:
                    log_callback("   ⚠️  EPP calibration skipped (no serving pod found)")
                return
            parts = r.stdout.strip().split()
            pod_name, pod_ip = parts[0], parts[-1]

            # max-num-batched-tokens on the running pod (CHUNK must match it)
            chunk = 8192
            r_args = kubectl.run(
                ["get", "pod", pod_name, "-n", self.namespace, "-o",
                 "jsonpath={.spec.containers[0].args}"],
                check=False, timeout=15,
            )
            if r_args.returncode == 0:
                import re as _re
                m = _re.search(r"max-num-batched-tokens (\d+)", r_args.stdout)
                if m:
                    chunk = int(m.group(1))

            # Workload pod executes the measurement
            workload_pod = None
            try:
                pc = getattr(self, "profile_collector", None)
                if pc:
                    pc._resolve_workload_pod()
                    workload_pod = pc.workload_pod
            except Exception:
                pass
            if not workload_pod:
                if log_callback:
                    log_callback("   ⚠️  EPP calibration skipped (no workload pod)")
                return

            result_cal = calibrate_peak_prefill(
                kubectl, self.namespace, workload_pod, pod_ip, model, chunk,
                log=log_callback,
            )
            if not result_cal:
                if log_callback:
                    log_callback("   ⚠️  EPP calibration failed — keeping filter defaults")
                return
            peak = result_cal["r_peak"]
            store_calibration(db_path, model, gpu_model, tp, peak,
                              result_cal["median_ttft_s"], chunk,
                              source="real", gpu_type=gpu_type)

        # Workload-aware stickiness-break threshold: the re-prefill crossover.
        # Trace replay uses the corpus's own p90 input length, not the UI's
        # placeholder ISL.
        _isl, _isl_source = (getattr(config, "isl", 0) or 0), "configured ISL"
        if (getattr(config, "dataset_source_mode", "") or "") == "wekatrace":
            from core.wekatrace_stats import effective_isl
            _isl, _isl_source = effective_isl(config)
        penalty = derive_max_ttft_penalty_ms(_isl, peak)
        if log_callback:
            log_callback(
                f"   📐 peakPrefillThroughput={peak}, maxTTFTPenaltyMs={penalty} "
                f"({_isl_source}: {_isl} tokens re-prefill crossover)"
            )

        # Inject into the config so every subsequent render (this run's
        # cycles, future runs) carries the parameters — and patch the live
        # configmap + restart the EPP once.
        # explorationProbability stays 0 unless the user set it explicitly
        _explore = float(((getattr(config, "epp_config", None) or {})
                          .get("explorationProbability")) or 0)
        new_yaml = inject_affinity_filter_params(raw_yaml, peak, penalty, _explore)
        if new_yaml == raw_yaml:
            return
        config_file = config_key
        configmap = json.dumps({
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {
                "name": gaie_name,
                "namespace": self.namespace,
                "labels": {
                    "app.kubernetes.io/name": gaie_name,
                    "component": "serveit-prereq",
                    "architecture": config.architecture,
                },
            },
            "data": {config_file: new_yaml},
        })
        # Save the pre-calibration config so a failed rollout can revert the live bundle cleanly
        previous_yaml = raw_yaml
        r = kubectl.run(["apply", "-f", "-"], input_data=configmap,
                        check=False, timeout=30)
        if r.returncode != 0:
            # Patch didn't land — keep the pre-existing router and measure truthfully.
            if log_callback:
                log_callback(f"   ⚠️  EPP calibration patch failed: {(r.stderr or b'')[:150]}")
            return
        rr = kubectl.run(["rollout", "restart", "deployment", gaie_name, "-n", self.namespace],
                         check=False, timeout=60)
        rs = kubectl.run(["rollout", "status", "deployment", gaie_name, "-n", self.namespace,
                          "--timeout=120s"], check=False, timeout=140)
        if rr.returncode != 0 or rs.returncode != 0:
            # Revert the live bundle: the router still runs the old config and future pod
            # starts should not silently pick up a half-applied calibration.
            rollback_cm = json.dumps({
                "apiVersion": "v1",
                "kind": "ConfigMap",
                "metadata": {
                    "name": gaie_name,
                    "namespace": self.namespace,
                    "labels": {
                        "app.kubernetes.io/name": gaie_name,
                        "component": "serveit-prereq",
                        "architecture": config.architecture,
                    },
                },
                "data": {config_file: previous_yaml},
            })
            rb = kubectl.run(["apply", "-f", "-"], input_data=rollback_cm,
                             check=False, timeout=30)
            if rb.returncode != 0:
                if log_callback:
                    log_callback(f"   ⚠️  Failed to revert live configmap: {(rb.stderr or b'')[:150]}")
                    log_callback("   ⚠️  Router may be serving the calibrated config — aborting this test")
                raise RuntimeError('EPP calibration rollback failed')
            rb_restart = kubectl.run(["rollout", "restart", "deployment", gaie_name, "-n", self.namespace],
                                     check=False, timeout=60)
            rb_status = kubectl.run(["rollout", "status", "deployment", gaie_name, "-n", self.namespace,
                                     "--timeout=120s"], check=False, timeout=140)
            if rb_restart.returncode != 0 or rb_status.returncode != 0:
                if log_callback:
                    log_callback("   ⚠️  Router did not recover cleanly after revert — aborting this test")
                raise RuntimeError('EPP calibration rollback did not recover')
            if log_callback:
                log_callback("   ⚠️  EPP calibration router rollout did not complete cleanly — "
                             "reverted the live config; the previous router is serving")
            return
        # Only expose the calibrated config to the run once the rollout is verified.
        try:
            config._epp_peak_provisional = False
        except Exception:
            pass
        epp_cfg = getattr(config, "epp_config", None) or {}
        if (epp_cfg.get("raw_yaml") or "").strip():
            epp_cfg["raw_yaml"] = new_yaml
            try:
                config.epp_config = epp_cfg
            except Exception:
                pass
        if log_callback:
            log_callback("   ✅ EPP config updated with calibrated parameters")

    def _wait_for_model_loaded(
        self,
        test_id: str,
        timeout: int = 3600,
        log_callback: Optional[Callable[[str], None]] = None,
        stop_check: Optional[Callable[[], bool]] = None,
        config=None,
    ) -> int:
        """Wait for vLLM pods to finish loading the model by checking logs
        for 'Application startup complete'. For multi-node (lws_size > 1),
        only waits for leader pods since workers run --headless."""
        start_time = time.time()
        ready_pods = set()

        while time.time() - start_time < timeout:
            if stop_check and stop_check():
                if log_callback:
                    log_callback("🛑 Model load wait cancelled — optimization stopped")
                return -1

            try:
                label_selector = f"llm-d.ai/test-id={test_id}"
                if config and getattr(config, "lws_size", None) and config.lws_size > 1:
                    label_selector += ",leaderworkerset.sigs.k8s.io/worker-index=0"
                result = subprocess.run(
                    [
                        "kubectl",
                        "get",
                        "pods",
                        "-n",
                        self.namespace,
                        "-l",
                        label_selector,
                        "-o",
                        'jsonpath={range .items[*]}{.metadata.name}{" "}{end}',
                    ],
                    capture_output=True,
                    text=True,
                    timeout=15,
                    check=False,
                )
                pod_names = result.stdout.strip().split()
                pod_names = [p for p in pod_names if p]

                if not pod_names:
                    time.sleep(10)
                    continue

                for pod_name in pod_names:
                    if pod_name in ready_pods:
                        continue

                    # Primary: check logs for startup message (use large tail so
                    # metrics scrape lines don't push the startup message out)
                    log_result = subprocess.run(
                        ["kubectl", "logs", pod_name, "-n", self.namespace, "-c", "vllm", "--tail=2000"],
                        capture_output=True,
                        text=True,
                        timeout=30,
                        check=False,
                    )
                    startup_in_logs = "Application startup complete" in log_result.stdout

                    # Fallback: if log scraping missed it, query /health directly
                    if not startup_in_logs:
                        health_result = subprocess.run(
                            [
                                "kubectl",
                                "exec",
                                pod_name,
                                "-n",
                                self.namespace,
                                "-c",
                                "vllm",
                                "--",
                                "curl",
                                "-sf",
                                "--max-time",
                                "5",
                                "http://localhost:8200/health",
                            ],
                            capture_output=True,
                            text=True,
                            timeout=15,
                            check=False,
                        )
                        startup_in_logs = health_result.returncode == 0

                    if startup_in_logs:
                        ready_pods.add(pod_name)
                        if log_callback:
                            log_callback(f"   {pod_name}: model loaded ({len(ready_pods)}/{len(pod_names)})")

                if len(ready_pods) >= len(pod_names) and len(pod_names) > 0:
                    elapsed = int(time.time() - start_time)
                    if log_callback:
                        n = len(pod_names)
                        log_callback(f"   {'Pod has' if n == 1 else f'All {n} pods have'} model loaded ({elapsed}s)")
                    return elapsed

                # Check for CrashLoopBackOff — early exit on OOM during loading
                for pod_name in pod_names:
                    if pod_name in ready_pods:
                        continue
                    phase_r = subprocess.run(
                        [
                            "kubectl",
                            "get",
                            "pod",
                            pod_name,
                            "-n",
                            self.namespace,
                            "-o",
                            "jsonpath={.status.containerStatuses[0].state.waiting.reason}",
                        ],
                        capture_output=True,
                        text=True,
                        timeout=10,
                        check=False,
                    )
                    reason = phase_r.stdout.strip()
                    if reason in ("CrashLoopBackOff", "Error"):
                        crash_logs = subprocess.run(
                            [
                                "kubectl",
                                "logs",
                                pod_name,
                                "-n",
                                self.namespace,
                                "-c",
                                "vllm",
                                "--previous",
                                "--tail=50",
                            ],
                            capture_output=True,
                            text=True,
                            timeout=15,
                            check=False,
                        )
                        crash_text = crash_logs.stdout or ""
                        oom_keywords = [
                            "out of memory",
                            "no available memory for the cache blocks",
                            "cuda out of memory",
                            "oom",
                        ]
                        if any(k in crash_text.lower() for k in oom_keywords):
                            if log_callback:
                                log_callback(f"   {pod_name}: OOM during model loading")
                            return -2
                        if log_callback:
                            log_callback(f"   {pod_name}: crashed during model loading ({reason})")
                        return -1

            except Exception as e:
                logger.warning(f"Failed to check model loading: {e}")

            time.sleep(15)

        elapsed = int(time.time() - start_time)
        if log_callback:
            log_callback(f"   Timeout after {elapsed}s waiting for model to load")
        return -1

    def _are_overload_errors(self, guidellm_output: str) -> bool:
        """Check if all sampled errors are 503/disconnect (overload, not infra failure)."""
        try:
            import json as _json
            from pathlib import Path

            if Path(guidellm_output).exists():
                with open(guidellm_output) as f:
                    data = _json.load(f)
            else:
                data = _json.loads(guidellm_output)
            for bm in data.get("benchmarks", []):
                reqs = bm.get("requests", {})
                errored = reqs.get("errored", [])
                if not errored:
                    return True
                overload_patterns = [
                    "503",
                    "service unavailable",
                    "disconnect",
                    "jsondecodeerror",
                    "unterminated string",
                    "remotedisconnected",
                    "readtimeout",
                    "400",
                    "bad request",
                ]
                for e in errored:
                    info = e.get("info", {})
                    err = str(info.get("error", "")).lower()
                    if not any(p in err for p in overload_patterns):
                        return False
                return True
        except Exception:
            return False

    def _get_first_error(self, guidellm_output: str) -> Optional[str]:
        """Extract the first error message from guidellm output for debugging."""
        try:
            import json as _json
            from pathlib import Path

            if Path(guidellm_output).exists():
                with open(guidellm_output) as f:
                    data = _json.load(f)
            else:
                data = _json.loads(guidellm_output)
            for bm in data.get("benchmarks", []):
                for e in bm.get("requests", {}).get("errored", []):
                    return str(e.get("info", {}).get("error", ""))[:200]
        except Exception:
            pass
        return None

    def _collect_pod_timings(self, test_id: str, log_callback=None) -> Optional[dict]:
        """Collect per-pod creation time and model load time.

        Uses pod startTime and 'Application startup complete' log timestamp
        to compute how long each pod took from creation to serving.
        """
        from datetime import datetime as _dt

        kubectl = self.deployment_manager.kubectl
        try:
            r = kubectl.run(
                [
                    "get",
                    "pods",
                    "-n",
                    self.namespace,
                    "-l",
                    f"llm-d.ai/test-id={test_id}",
                    "-o",
                    "jsonpath={range .items[*]}{.metadata.name}|{.status.startTime}\\n{end}",
                ],
                check=False,
            )
            if r.returncode != 0 or not r.stdout.strip():
                return None

            pod_starts = {}
            for line in r.stdout.strip().splitlines():
                parts = line.split("|")
                if len(parts) == 2 and parts[0] and parts[1]:
                    pod_starts[parts[0]] = parts[1]

            timings = {}
            for pod_name, start_str in pod_starts.items():
                start_time = _dt.fromisoformat(start_str.replace("Z", "+00:00"))

                log_r = kubectl.run(
                    ["logs", pod_name, "-n", self.namespace, "-c", "vllm", "--timestamps", "--tail=200"], check=False
                )
                model_ready_time = None
                if log_r.returncode == 0:
                    for log_line in log_r.stdout.splitlines():
                        if "Application startup complete" in log_line:
                            ts = log_line.split(" ")[0].rstrip("Z")
                            try:
                                if "." in ts and len(ts.split(".")[-1]) > 6:
                                    ts = ts[: ts.index(".") + 7]
                                model_ready_time = _dt.fromisoformat(ts + "+00:00")
                            except Exception:
                                pass
                            break

                pod_info = {"start_time": start_str}
                if model_ready_time:
                    load_s = int((model_ready_time - start_time).total_seconds())
                    pod_info["model_load_s"] = load_s
                    pod_info["ready_time"] = model_ready_time.isoformat()

                timings[pod_name] = pod_info

            if timings and log_callback:
                load_times = [v["model_load_s"] for v in timings.values() if "model_load_s" in v]
                if load_times:
                    log_callback(
                        f"   📊 Pod load times: min={min(load_times)}s, max={max(load_times)}s, avg={sum(load_times) // len(load_times)}s ({len(load_times)} pods)"
                    )

            return timings
        except Exception as e:
            logger.warning(f"Failed to collect pod timings: {e}")
            return None

    def _wait_for_gateway_ready(
        self,
        endpoint: str,
        config: TestConfig,
        expected_pods: int,
        timeout: int = 300,
        log_callback: Optional[Callable[[str], None]] = None,
    ) -> bool:
        """
        Wait for the gateway to have all expected pods registered and serving.

        After K8s reports pods as Ready, the EPP still needs time to discover
        and register them in its datastore. This method polls until:
        1. All expected pods with the test-id label are Ready in K8s
        2. A test completion request through the gateway succeeds

        Args:
            endpoint: Gateway endpoint URL
            config: Test configuration
            expected_pods: Number of pods expected to be ready
            timeout: Max seconds to wait
            log_callback: Optional callback for logging

        Returns:
            True if gateway is ready with all pods
        """
        if log_callback:
            log_callback(
                f"🔄 Waiting for EPP to register {'1 pod' if expected_pods == 1 else f'all {expected_pods} pods'} in the inference pool..."
            )

        start_time = time.time()
        last_ready_count = -1
        models_ok = False
        self._pool_wait_logged = False
        self._gw_wait_logged = False
        self._routing_wait_logged = False

        while time.time() - start_time < timeout:
            elapsed = int(time.time() - start_time)

            # Step 1: Count Ready pods matching the test-id label
            try:
                result = self.deployment_manager.kubectl.run(
                    ["get", "pods", "-n", self.namespace, "-l", f"llm-d.ai/test-id={config.deploy_selector_id}", "-o", "json"],
                    check=False,
                )

                ready_count = 0
                total_count = 0
                if result.returncode == 0 and result.stdout.strip():
                    pods_data = json.loads(result.stdout)
                    for pod in pods_data.get("items", []):
                        total_count += 1
                        conditions = pod.get("status", {}).get("conditions", [])
                        for cond in conditions:
                            if cond.get("type") == "Ready" and cond.get("status") == "True":
                                ready_count += 1
                                break

                if ready_count != last_ready_count:
                    if log_callback:
                        p = "pod" if expected_pods == 1 else "pods"
                        log_callback(f"   EPP pod discovery: {ready_count}/{expected_pods} {p} ready in K8s")
                    last_ready_count = ready_count

                if ready_count < expected_pods:
                    time.sleep(10)
                    continue

            except Exception as e:
                logger.warning(f"Failed to count ready pods: {e}")
                time.sleep(10)
                continue

            # Step 2: All pods Ready in K8s — verify gateway routing works
            # Use kubectl exec on workload pod to reach the gateway (works for both local and remote clusters)
            try:
                models_url = endpoint.rstrip("/") + "/v1/models"
                curl_cmd = f"curl -s -o /dev/null -w '%{{http_code}}' --connect-timeout 5 --max-time 15 '{models_url}'"
                r = self.deployment_manager.kubectl.run(
                    ["exec", self._guidellm_pod_name, "-n", self.namespace, "--", "bash", "-c", curl_cmd],
                    check=False,
                    timeout=30,
                )
                http_code = r.stdout.strip() if r.returncode == 0 else "000"
                if http_code != "200":
                    if log_callback and not getattr(self, "_pool_wait_logged", False):
                        log_callback(f"   EPP gateway check: waiting for pool registration... (HTTP {http_code})")
                        self._pool_wait_logged = True
                    time.sleep(5)
                    continue
                elif not models_ok:
                    models_ok = True
                    if log_callback:
                        log_callback("   EPP gateway check: models endpoint OK, verifying routing...")
                    # Step 3.5: wait for the EPP's endpoint pool BEFORE the
                    # smoke test. After an EPP restart (EPP tuning variants),
                    # the EPP responds to API calls (models endpoint 200) but
                    # hasn't registered the model pods in its scheduling pool
                    # yet — the smoke test gets 503 and the runner aborts
                    # before the pool check (which was Step 4, only reached
                    # after a successful smoke test).
                    self._wait_for_epp_endpoint_pool(
                        config, expected_pods, deadline=start_time + timeout, log_callback=log_callback
                    )
            except Exception as e:
                if log_callback and not getattr(self, "_gw_wait_logged", False):
                    log_callback(f"   EPP gateway check: waiting for gateway... (error: {e})")
                    self._gw_wait_logged = True
                time.sleep(5)
                continue

            # Step 3: Send a test completion to verify full routing through the pool
            try:
                turns = getattr(config, "turns", 1) or 1
                if turns > 1:
                    completion_url = endpoint.rstrip("/") + "/v1/chat/completions"
                    payload_json = json.dumps(
                        {
                            "model": config.model_name,
                            "messages": [{"role": "user", "content": "Hello"}],
                            "max_tokens": 1,
                            "temperature": 0.0,
                            "stream": False,
                        }
                    )
                else:
                    completion_url = endpoint.rstrip("/") + "/v1/completions"
                    payload_json = json.dumps(
                        {"model": config.model_name, "prompt": "Hello", "max_tokens": 1, "temperature": 0.0}
                    )
                from core.model_validation import require_model_name as _need_model
                _need_model(config.model_name)
                import shlex as _sq5
                curl_cmd = f"curl -s -w '\\n%{{http_code}}' --connect-timeout 10 --max-time 30 -X POST -H 'Content-Type: application/json' -d {_sq5.quote(payload_json)} {_sq5.quote(completion_url)}"
                r = self.deployment_manager.kubectl.run(
                    ["exec", self._guidellm_pod_name, "-n", self.namespace, "--", "bash", "-c", curl_cmd],
                    check=False,
                    timeout=45,
                )
                lines = r.stdout.strip().split("\n") if r.returncode == 0 else []
                http_code = lines[-1] if lines else "000"
                resp_body = "\n".join(lines[:-1]) if len(lines) > 1 else ""

                # Simulate response object for downstream code
                class _RemoteResp:
                    def __init__(self, code, body):
                        self.status_code = int(code) if code.isdigit() else 0
                        self._body = body

                    def json(self):
                        return json.loads(self._body)

                resp = _RemoteResp(http_code, resp_body)
                if resp.status_code == 200:
                    # Step 4: verify the EPP's metrics-fresh endpoint pool.
                    # Steps 1-3 pass once a single endpoint routes, but the
                    # benchmark needs ALL endpoints in the EPP's candidate
                    # set (pods the EPP polls successfully). During pod
                    # transitions the pool lags K8s readiness — dying pods
                    # fail metrics polls and fresh pods need a first scrape —
                    # and requests scheduled against a shrunken pool deflect
                    # session-affinity bindings to other pods.
                    self._wait_for_epp_endpoint_pool(
                        config, expected_pods, deadline=start_time + timeout, log_callback=log_callback
                    )
                    elapsed = int(time.time() - start_time)
                    if log_callback:
                        p = "pod" if ready_count == 1 else "pods"
                        log_callback(f"   ✅ EPP ready — {ready_count} {p} registered in inference pool ({elapsed}s)")
                    return True
                else:
                    elapsed = int(time.time() - start_time)
                    if log_callback and elapsed % 30 < 6:
                        log_callback(
                            f"   EPP pool registration: pods not yet routable (HTTP {resp.status_code}, {elapsed}s elapsed)"
                        )
                    time.sleep(5)
            except Exception as e:
                if log_callback and not getattr(self, "_routing_wait_logged", False):
                    log_callback(f"   EPP pool registration: routing test failed ({e}), waiting...")
                    self._routing_wait_logged = True
                time.sleep(5)

        elapsed = int(time.time() - start_time)
        if log_callback:
            p = "pod" if expected_pods == 1 else "pods"
            log_callback(
                f"   ⏱️ Timeout after {elapsed}s waiting for EPP pool registration ({last_ready_count}/{expected_pods} {p})"
            )
        try:
            arch = getattr(config, "architecture", "pd") or "pd"
            epp_name = f"gaie-{arch}-epp"
            r = self.deployment_manager.kubectl.run(
                ["logs", f"deployment/{epp_name}", "-n", self.namespace, "--since=10m", "--tail=300"],
                check=False,
                timeout=60,
            )
            if r.returncode == 0 and r.stdout:
                keep = []
                for line in r.stdout.splitlines():
                    low = line.lower()
                    if any(k in low for k in ("error", "warn", "endpoint", "picker", "no ready", "fail")):
                        keep.append(line.strip()[:400])
                if keep and log_callback:
                    log_callback("   📋 EPP log tail at failure (filtered):")
                    for line in keep[-25:]:
                        log_callback(f"      {line}")
        except Exception:
            pass
        return False

    def _wait_for_epp_endpoint_pool(
        self,
        config: TestConfig,
        expected_pods: int,
        deadline: float,
        budget: int = 90,
        log_callback: Optional[Callable[[str], None]] = None,
    ) -> bool:
        """Wait until the EPP's metrics-fresh endpoint pool covers all pods.

        Soft gate: if the EPP's metrics endpoint cannot be scraped or the
        pool does not fill within the budget, log and proceed anyway — the
        benchmark still runs, just with a possibly shrunken candidate set.
        """
        arch = getattr(config, "architecture", "pd") or "pd"
        epp_name = f"gaie-{arch}-epp"
        pool_name = f"gaie-{arch}"
        end = min(time.time() + budget, deadline)
        last_count = -1
        while time.time() < end:
            ready = self._query_epp_ready_endpoints(epp_name, pool_name)
            if ready is None:
                if log_callback:
                    log_callback("   ⚠️  Cannot scrape EPP metrics endpoint — skipping pool freshness check")
                return True
            if ready != last_count:
                if log_callback:
                    log_callback(f"   EPP endpoint pool: {ready}/{expected_pods} endpoints with fresh metrics")
                last_count = ready
            if ready >= expected_pods:
                return True
            time.sleep(5)
        if log_callback and last_count >= 0:
            log_callback(
                f"   ⚠️  EPP endpoint pool still at {last_count}/{expected_pods} after {budget}s — proceeding anyway"
            )
        return True

    def _query_epp_ready_endpoints(self, epp_name: str, pool_name: str) -> Optional[int]:
        """Scrape the EPP's /metrics for llm_d_epp_ready_endpoints.

        The deployment template serves the endpoint unauthenticated
        (--metrics-endpoint-auth=false, ClusterIP-only); older deployments
        still authenticate, so a token scrape is tried as fallback.

        Returns the gauge value, or None when the endpoint cannot be
        reached or parsed.
        """
        import shlex as _sq6
        metrics_url = f"http://{epp_name}.{self.namespace}.svc:9090/metrics"
        curl_plain = f"curl -s -m 10 {_sq6.quote(metrics_url)}"
        try:
            tr = self.deployment_manager.kubectl.run(
                ["create", "token", epp_name, "-n", self.namespace, "--duration=5m"], check=False, timeout=15
            )
            token = tr.stdout.strip() if tr.returncode == 0 else ""
        except Exception:
            token = ""
        curl_authed = f"curl -s -m 10 -H {_sq6.quote('Authorization: Bearer ' + token)} {_sq6.quote(metrics_url)}" if token else None
        for curl_cmd in (curl_plain, curl_authed):
            if not curl_cmd:
                continue
            try:
                r = self.deployment_manager.kubectl.run(
                    ["exec", self._guidellm_pod_name, "-n", self.namespace, "--", "bash", "-c", curl_cmd],
                    check=False,
                    timeout=30,
                )
                if r.returncode != 0 or not r.stdout:
                    continue
                m = re.search(rf'^llm_d_epp_ready_endpoints{{name="{pool_name}"}}\s+(\d+)', r.stdout, re.M)
                if m:
                    return int(m.group(1))
            except Exception:
                continue
        return None

    def _discover_istio_gateway(
        self, namespace: str, test_id: str, architecture: str, log_callback: Optional[Callable[[str], None]] = None
    ) -> str:
        """
        Discover Istio gateway endpoint or fallback to direct service.

        Args:
            namespace: Kubernetes namespace
            test_id: Test ID
            architecture: Architecture type
            log_callback: Optional callback for logging

        Returns:
            Service URL
        """
        logger.debug("Discovering Istio gateway endpoint...")

        # Query for Gateway API gateways in namespace
        # Map architecture to expected gateway prefix
        gateway_mapping = {"pd": "infra-pd", "ep": "infra-ep", "aggregated": "infra-aggregated"}

        gateway_prefix = gateway_mapping.get(architecture, "infra-aggregated")
        logger.debug(f"Architecture: {architecture} -> gateway prefix: {gateway_prefix}")

        try:
            # Query all gateways in namespace
            result = self.deployment_manager.kubectl.run(["get", "gateway", "-n", namespace, "-o", "json"], check=False)

            if result.returncode == 0 and result.stdout.strip():
                import json

                gateways = json.loads(result.stdout)

                available = [gw["metadata"]["name"] for gw in gateways.get("items", [])]
                logger.debug(f"Available gateways: {', '.join(available) if available else 'none'}")

                # Find gateway matching architecture
                for gateway in gateways.get("items", []):
                    gateway_name = gateway["metadata"]["name"]
                    if gateway_name.startswith(gateway_prefix):
                        gateway_class = gateway.get("spec", {}).get("gatewayClassName", "istio")
                        if gateway_class == "istio":
                            # Upstream Istio: creates service in same namespace with -istio suffix
                            svc = f"{gateway_name}-istio.{namespace}.svc.cluster.local"
                        else:
                            # Other gateway controllers (data-science, openshift-default):
                            # create service in same namespace as the Gateway resource
                            svc = f"{gateway_name}-{gateway_class}.{namespace}.svc.cluster.local"
                        service_url = f"http://{svc}"
                        logger.debug(f"Using gateway: {svc} (class: {gateway_class})")
                        return service_url
            else:
                error_msg = f"kubectl get gateway failed: {result.stderr}"
                logger.error(error_msg)
                if log_callback:
                    log_callback(f"   ❌ {error_msg}")
                raise RuntimeError(error_msg)
        except Exception as e:
            error_msg = f"Failed to query gateways: {e}"
            logger.error(error_msg)
            if log_callback:
                log_callback(f"   ❌ {error_msg}")
            raise RuntimeError(error_msg)

        # Gateway not found - fail the test
        error_msg = f"No gateway found with prefix '{gateway_prefix}' in namespace {namespace} for architecture '{architecture}'"
        logger.error(error_msg)
        if log_callback:
            log_callback(f"   ❌ {error_msg}")
        raise RuntimeError(error_msg)

    def _monitor_pods_during_benchmark(
        self,
        namespace: str,
        test_id: str,
        expected_pod_count: int,
        benchmark_start: float,
        test_duration: int,
        check_interval: int,
        log_callback: Optional[Callable[[str], None]] = None,
    ) -> Optional[str]:
        """
        Monitor pods for crashes during benchmark.

        Args:
            namespace: Kubernetes namespace
            test_id: Test ID
            expected_pod_count: Expected number of pods
            benchmark_start: Benchmark start time
            test_duration: Test duration in seconds
            check_interval: How often to check (seconds)
            log_callback: Optional callback for logging

        Returns:
            Error message if pods crashed, None if healthy
        """
        try:
            # Get current pod status
            result = self.deployment_manager.kubectl.run(
                [
                    "get",
                    "pods",
                    "-n",
                    namespace,
                    "-l",
                    f"llm-d.ai/test-id={test_id}",
                    "-o",
                    'jsonpath={range .items[*]}{.metadata.name}:{.status.phase}:{.status.containerStatuses[0].restartCount}{"\\n"}{end}',
                ],
                check=False,
                timeout=10,
            )

            if result.returncode != 0:
                return None

            crashed_pods = []
            restarted_pods = []
            current_pods = []

            for line in result.stdout.strip().split("\n"):
                if line and ":" in line:
                    parts = line.split(":")
                    if len(parts) >= 3:
                        pod_name, phase, restart_count = parts[0], parts[1], parts[2]
                        current_pods.append(pod_name)
                        if phase != "Running":
                            crashed_pods.append(f"{pod_name} ({phase})")
                        elif int(restart_count) > 0:
                            restarted_pods.append(f"{pod_name} (restarts: {restart_count})")

            # Check if pods disappeared (deleted/terminated)
            current_pod_count = len(current_pods)
            if current_pod_count < expected_pod_count:
                missing_count = expected_pod_count - current_pod_count
                crashed_pods.append(f"{missing_count} pod(s) disappeared/deleted")

            if crashed_pods:
                if log_callback:
                    log_callback("❌ Pod crashes detected:")
                    for pod in crashed_pods:
                        log_callback(f"   {pod}")
                    log_callback("🛑 Stopping test - pods crashed during benchmark")
                return f"Pods crashed: {', '.join(crashed_pods)}"

            if restarted_pods and log_callback:
                log_callback("⚠️  Pod restarts detected:")
                for pod in restarted_pods:
                    log_callback(f"   {pod}")

            # Log progress
            elapsed = int(time.time() - benchmark_start)
            if log_callback:
                log_callback(f"   [{elapsed}s/{test_duration}s] All {current_pod_count} pods healthy")

            return None

        except Exception as e:
            if log_callback:
                log_callback(f"⚠️  Warning: Pod health check failed: {str(e)[:100]}")
            return None

    def _clear_gpu_cache(self, test_id: str, log_callback=None):
        """No-op (kept for call-site compatibility).

        The previous implementation ran `torch.cuda.empty_cache()` via
        kubectl exec — a SEPARATE process with its own CUDA context,
        which cannot touch the running vLLM server's allocator. vLLM
        manages its own memory pool; there is no remote cache-clear
        endpoint. Removing the pointless exec.
        """
        return

    def _ensure_metrics_port_forward(self, log_callback: Optional[Callable[[str], None]] = None):
        """Verify the metrics port-forward is usable; re-establish it if not.

        Called before EVERY collection (per test) so a dead tunnel is always
        recreated in time for the next one. A kubectl port-forward process
        can stay alive while its tunnel is dead (poll() is None) — an
        unreachable probe must trigger reconnect, not silence.
        """
        if not self.metrics_collector:
            return
        # BLIS/simulator has no Prom/DCGM port-forward — never warn here.
        if getattr(self, "simulation", False):
            return
        pf_needs_reconnect = False
        if self._pf_process and self._pf_process.poll() is None:
            try:
                probe = self.metrics_collector.session.get(
                    f"{self.metrics_collector.config.thanos_url}/api/v1/query?query=up",
                    timeout=5, verify=getattr(self.metrics_collector, 'verify', True))
                pf_needs_reconnect = probe.status_code != 200
                if pf_needs_reconnect:
                    msg = f"Prometheus port-forward probe returned {probe.status_code} — reconnecting"
                    logger.warning(msg)
                    if log_callback:
                        log_callback(f"⚠️  Metrics: {msg} (Thanos/DCGM queries will fail until reconnected)")
            except Exception as e:
                pf_needs_reconnect = True
                msg = f"Prometheus port-forward probe failed ({e}) — reconnecting"
                logger.warning(msg)
                if log_callback:
                    log_callback(f"⚠️  Metrics: {msg}")
        else:
            pf_needs_reconnect = True
        if pf_needs_reconnect:
            try:
                if self._pf_process:
                    self._pf_process.terminate()
                    self._pf_process.wait(timeout=5)
            except Exception:
                pass
            self._pf_process = None
        if not self._pf_process:
            logger.warning("Establishing Prometheus port-forward...")
            if log_callback:
                log_callback("🔄 Metrics: (re-)establishing Prometheus/Thanos connection for DCGM/vLLM...")
            kubeconfig_path = os.environ.get("KUBECONFIG")
            new_url = self._start_prometheus_port_forward(kubeconfig_path)
            if new_url:
                self.metrics_collector.config.thanos_url = new_url
                token = getattr(self, "_prom_bearer", None)
                if token:
                    self.metrics_collector.session.headers["Authorization"] = f"Bearer {token}"
                logger.info(f"Prometheus connected at {new_url}")
                if log_callback:
                    log_callback(f"✅ Metrics: Prometheus reconnected at {new_url}")
            else:
                msg = "Prometheus port-forward could not be established — metrics will be empty"
                logger.warning(msg)
                if log_callback:
                    log_callback(f"⚠️  Metrics: {msg} — DCGM + vLLM tabs will be empty. Check RBAC in openshift-monitoring (services get/list + pods/portforward create) or set thanos_url/THANOS_URL.")

    def _collect_metrics(
        self, config: TestConfig, start_time: str, end_time: str, log_callback: Optional[Callable[[str], None]] = None
    ) -> Optional[str]:
        """
        Collect metrics from Prometheus/Thanos.

        Args:
            config: Test configuration
            start_time: Test start time (ISO format)
            end_time: Test end time (ISO format)
            log_callback: Optional callback for logging

        Returns:
            Path to metrics file or None if failed
        """
        if not self.metrics_collector:
            # Simulator (BLIS) has no Prometheus/DCGM — don't warn; it's expected.
            if getattr(config, "use_blis", False) or getattr(self, "simulation", False):
                return None
            if log_callback:
                log_callback(
                    "⚠️  Metrics collector not configured — DCGM + Thanos/Prometheus disabled. "
                    "No vLLM Metrics / DCGM GPU data will be collected (RBAC missing in openshift-monitoring "
                    "or no thanos_url). Fix: apply deployment/scoped-rbac.py manifest for this namespace "
                    "(grants services get/list + pods/portforward in openshift-monitoring) or set thanos_url/THANOS_URL."
                )
            return None

        try:
            if log_callback:
                log_callback("📊 Collecting metrics from Prometheus/Thanos...")

            output_dir = Path(f"/mnt/storage/results/{config.test_id}")
            output_dir.mkdir(parents=True, exist_ok=True)
            output_file = output_dir / "metrics.json"

            # Convert ISO format strings to datetime objects
            from datetime import datetime

            start_dt = datetime.fromisoformat(start_time)
            end_dt = datetime.fromisoformat(end_time)

            # Proactively verify/repair the port-forward before collecting —
            # a dead tunnel used to leave every query hitting connection refused.
            self._ensure_metrics_port_forward(log_callback)

            # Update the pod_name_pattern — per_node_storage uses stable LWS names
            if getattr(config, "per_node_storage", False):
                if config.architecture == "aggregated":
                    self.metrics_collector.config.pod_name_pattern = f"aggregated-tp{config.tensor_parallelism}"
                else:
                    self.metrics_collector.config.pod_name_pattern = f"(prefill-tp{getattr(config, 'prefill_tp', config.tensor_parallelism)}|decode-tp{getattr(config, 'decode_tp', config.tensor_parallelism)})"
            else:
                self.metrics_collector.config.pod_name_pattern = config.test_id

            # Scope gateway latency metrics to the active architecture's EPP gateway
            self.metrics_collector.config.architecture = config.architecture

            # Collect metrics
            self.metrics_collector.collect_all_metrics(
                start_time=start_dt, end_time=end_dt, output_file=str(output_file)
            )

            if log_callback:
                log_callback(f"✅ Metrics saved to {output_file}")

            # Surface empty-result warnings: vLLM, DCGM, and overall Thanos failure.
            # Skip entirely for BLIS/simulator — they have no Prom/DCGM by design.
            if getattr(config, "use_blis", False) or getattr(self, "simulation", False):
                return str(output_file)
            try:
                import json as _mj

                with open(output_file) as _mf:
                    saved = _mj.load(_mf)
                check = saved.get("metrics", saved) if isinstance(saved, dict) else {}
                if isinstance(check, dict):
                    def _has_data_for(pred):
                        for k, v in check.items():
                            if not pred(k):
                                continue
                            if isinstance(v, dict):
                                res = (v.get("data") or {}).get("result")
                                if res:
                                    return True
                            elif v:
                                return True
                        return False

                    has_vllm = _has_data_for(lambda k: "vllm" in k.lower())
                    has_dcgm = _has_data_for(lambda k: "DCGM" in k)
                    has_any = any(
                        isinstance(v, dict) and ((v.get("data") or {}).get("result")) or (v and not isinstance(v, dict))
                        for v in check.values()
                    ) if check else False

                    if not has_vllm:
                        if log_callback:
                            log_callback(
                                "⚠️  Prometheus returned no vLLM metrics for this test — "
                                "vLLM Metrics tab will be empty (pods may have terminated before scrape, "
                                "or Thanos/DCGM access failed; check openshift-monitoring RBAC)"
                            )
                    if not has_dcgm:
                        if log_callback:
                            log_callback(
                                "⚠️  DCGM metrics collection failed — no GPU metrics returned for this test. "
                                "DCGM tab will be empty. Check: dcgm-exporter running, thanos-querier reachable, "
                                "and workload SA has services get/list + pods/portforward in openshift-monitoring."
                            )
                    if not has_any:
                        if log_callback:
                            log_callback(
                                "⚠️  Thanos/Prometheus returned no metrics at all for this test — "
                                "all prometheus panels will be empty. Most likely RBAC (missing Role in "
                                "openshift-monitoring) or thanos-querier port-forward failure."
                            )
            except Exception:
                pass

            return str(output_file)

        except Exception as e:
            error_msg = f"Failed to collect metrics: {e}"
            logger.error(error_msg)
            # BLIS/simulation: expected to have no Prom/DCGM, don't console-warn.
            if getattr(config, "use_blis", False) or getattr(self, "simulation", False):
                return None
            if log_callback:
                log_callback(f"❌ Metrics collection failed: {e} — DCGM + vLLM + Thanos tabs will be empty for this test. Check thanos-querier connectivity and openshift-monitoring RBAC.")
            return None

    def _archive_test_artifacts(self, config: TestConfig, result, log_callback: Optional[Callable[[str], None]] = None):
        """Copy all test artifacts to an organized directory on the instance PVC.

        Structure: /mnt/storage/test-artifacts/run-<run_id>/<test_id>/
            guidellm-raw.json      — Raw guidellm output from workload pod
            guidellm-raw-w{i}.json — Per-workload outputs (parallel runs)
            metrics-prometheus.json — Prometheus/Thanos metrics (if collected)
            test-config.json       — Full TestConfig used for this test
            test-result.json       — Parsed results summary
            manifests.yaml         — K8s manifests deployed
        """
        try:
            _prefix = f"run-{self.run_id}" if self.run_id else "unscoped"
            artifact_dir = Path(f"/mnt/storage/test-artifacts/{_prefix}/{config.test_id}")
            artifact_dir.mkdir(parents=True, exist_ok=True)

            # 1. Copy guidellm raw JSON(s) from workload pod with MD5
            #    verification. Parallel workloads write one file per shape
            #    (-w0, -w1, ...); archive every remote output that exists.
            kubectl = self.deployment_manager.kubectl
            env = os.environ.copy()
            env["KUBECONFIG"] = os.path.expanduser(kubectl.kubeconfig)

            if getattr(config, "parallel_workloads", None):
                remote_outputs = [
                    (f"/mnt/storage/tmp/guidellm-{config.test_id}-w{i}.json", artifact_dir / f"guidellm-raw-w{i}.json")
                    for i in range(len(config.parallel_workloads))
                ]
            else:
                remote_outputs = [
                    (f"/mnt/storage/tmp/guidellm-{config.test_id}.json", artifact_dir / "guidellm-raw.json")
                ]
            for _rpath, _lpath in remote_outputs:
                self._copy_guidellm_remote(kubectl, env, _rpath, _lpath, log_callback)

            # 2. Copy Prometheus metrics if collected
            if result.metrics_file and Path(result.metrics_file).exists():
                import shutil

                shutil.copy2(result.metrics_file, artifact_dir / "metrics-prometheus.json")

            # 3. Save test config. Prefer the DB row, which includes the
            # deployed EPP config/plugins; asdict(config) only has the
            # requested preset and produced artifacts that disagreed with
            # manifests.yaml.
            from dataclasses import asdict
            tc_dict = None
            try:
                import sqlite3 as _sq
                with _sq.connect("/mnt/storage/serveit.db") as _c:
                    _row = _c.execute(
                        "SELECT test_config_json FROM test_configurations "
                        "WHERE run_id=? AND config_name=? ORDER BY id DESC LIMIT 1",
                        (self.run_id, config.test_id),
                    ).fetchone()
                    if _row and _row[0]:
                        tc_dict = json.loads(_row[0])
            except Exception:
                tc_dict = None
            if tc_dict is None:
                tc_dict = asdict(config)
                for key in ("hf_token", "selected_nodes"):
                    tc_dict.pop(key, None)
            with open(artifact_dir / "test-config.json", "w") as f:
                json.dump(tc_dict, f, indent=2, default=str)

            # 4. Save parsed results summary
            result_summary = {
                "test_id": config.test_id,
                "architecture": config.architecture,
                "ttft_p50": result.ttft_p50,
                "ttft_p90": result.ttft_p90,
                "ttft_p95": result.ttft_p95,
                "ttft_p99": result.ttft_p99,
                "throughput_p50": result.throughput_p50,
                "throughput_p90": result.throughput_p90,
                "throughput_p95": result.throughput_p95,
                "throughput_p99": result.throughput_p99,
                "itl_p50": result.itl_p50,
                "itl_p90": result.itl_p90,
                "tpot_p50": result.tpot_p50,
                "tpot_p90": result.tpot_p90,
                "request_total": result.request_total,
                "request_successful": result.request_successful,
                "request_errored": result.request_errored,
                "guidellm_success": result.guidellm_success,
                "error_message": result.error_message,
                "test_start_time": result.test_start_time,
                "test_end_time": result.test_end_time,
            }
            if getattr(result, "workloads", None):
                result_summary["workloads"] = result.workloads
            with open(artifact_dir / "test-result.json", "w") as f:
                json.dump(result_summary, f, indent=2, default=str)

            # 5. Save manifests
            if hasattr(result, "manifests") and result.manifests:
                with open(artifact_dir / "manifests.yaml", "w") as f:
                    if isinstance(result.manifests, dict):
                        for name, yaml_content in result.manifests.items():
                            f.write(f"---\n# {name}\n{yaml_content}\n")
                    else:
                        f.write(str(result.manifests))

        except Exception as e:
            logger.warning(f"Failed to archive test artifacts: {e}")

    def _copy_guidellm_remote(self, kubectl, env, remote_path, local_raw, log_callback):
        """Copy one guidellm output from the workload pod with MD5 verify.

        A missing remote output logs a warning and returns — a failed
        parallel workload must not sink the whole archive.
        """
        try:
            import hashlib
            import subprocess as _sp
            import time as _time

            max_retries = 5
            for attempt in range(max_retries):
                # Fresh remote hash every attempt: a hash taken while the
                # remote file (or its NFS view) was still settling must not
                # poison every retry against a copy that is actually fine.
                md5_r = kubectl.run(
                    ["exec", self._guidellm_pod_name, "-n", self.namespace, "--", "md5sum", remote_path], check=False
                )
                remote_md5 = md5_r.stdout.strip().split()[0] if md5_r.returncode == 0 else None
                if not remote_md5:
                    if log_callback:
                        log_callback(f"   \u26a0\ufe0f  No guidellm output at {remote_path}")
                    return

                if attempt < 3:
                    cat_r = _sp.run(
                        [
                            kubectl.kubectl_cmd,
                            "exec",
                            self._guidellm_pod_name,
                            "-n",
                            self.namespace,
                            "--",
                            "cat",
                            remote_path,
                        ],
                        env=env,
                        capture_output=True,
                        timeout=180,
                        check=False,
                    )
                    if cat_r.returncode == 0 and cat_r.stdout:
                        local_raw.write_bytes(cat_r.stdout)
                        # hash the bytes we just wrote — an NFS read-back
                        # can serve a stale page and fail a perfect copy
                        local_md5 = hashlib.md5(cat_r.stdout).hexdigest()
                else:
                    import base64 as _b64

                    b64_r = _sp.run(
                        [
                            kubectl.kubectl_cmd,
                            "exec",
                            self._guidellm_pod_name,
                            "-n",
                            self.namespace,
                            "--",
                            "base64",
                            "-w0",
                            remote_path,
                        ],
                        env=env,
                        capture_output=True,
                        timeout=300,
                        check=False,
                    )
                    if b64_r.returncode == 0 and b64_r.stdout:
                        _decoded = _b64.b64decode(b64_r.stdout)
                        local_raw.write_bytes(_decoded)
                        local_md5 = hashlib.md5(_decoded).hexdigest()
                if not local_raw.exists() or local_raw.stat().st_size == 0:
                    continue

                if remote_md5:
                    if local_md5 == remote_md5:
                        if log_callback:
                            log_callback(
                                f"   \U0001f4c1 Archived guidellm raw output ({local_raw.stat().st_size // 1024}KB, MD5 verified)"
                            )
                        break
                    else:
                        if log_callback:
                            log_callback(
                                f"   \u26a0\ufe0f  MD5 mismatch (attempt {attempt + 1}/{max_retries}), retrying copy..."
                            )
                        local_raw.unlink(missing_ok=True)
                        _time.sleep(2)
                else:
                    if log_callback:
                        log_callback(
                            f"   \U0001f4c1 Archived guidellm raw output ({local_raw.stat().st_size // 1024}KB)"
                        )
                    break
            else:
                if log_callback:
                    log_callback(f"   \u274c Failed to copy guidellm output after {max_retries} attempts")
                # keep the last copy for post-hoc analysis instead of losing it
                if local_raw.exists():
                    _unv = local_raw.with_suffix(".unverified")
                    try:
                        local_raw.rename(_unv)
                        if log_callback:
                            log_callback(f"   \u274c Last copy kept at {_unv.name}")
                    except Exception:
                        local_raw.unlink(missing_ok=True)
                local_raw.unlink(missing_ok=True)
        except Exception as e:
            logger.warning(f"Failed to copy guidellm output {remote_path}: {e}")

    def run_test(
        self,
        config: TestConfig,
        log_callback: Optional[Callable[[str], None]] = None,
        cleanup: bool = True,
        skip_workload: bool = False,
        stop_check: Optional[Callable[[], bool]] = None,
        skip_prereqs: bool = False,
        skip_deploy: bool = False,
    ) -> TestResult:
        """
        Run a complete test for a single configuration.

        Args:
            config: Test configuration
            log_callback: Optional callback for logging
            cleanup: Whether to cleanup deployment after test

        Returns:
            TestResult with test outcome
        """
        if getattr(self, 'simulation', False) or getattr(config, 'use_blis', False):
            raise RuntimeError('BLIS tests must use the simulator, not the GPU test orchestrator')
        # Run-level vLLM profiling opt-in applies to every test config
        if getattr(self, "enable_pprof", False):
            config.enable_pprof = True
        if hasattr(self, "enable_epp_profile"):
            config.enable_epp_profile = self.enable_epp_profile

        if log_callback:
            log_callback(f"\n{'=' * 70}")
            log_callback(f"🚀 Starting Test: {config.test_id}")
            log_callback(f"   Architecture: {config.architecture}")
            log_callback(f"   Model: {config.model_name}")
            if config.architecture in ("pd", "ep") and (config.prefill_tp or config.decode_tp):
                log_callback(
                    f"   Prefill TP: {config.prefill_tp or config.tensor_parallelism}, Decode TP: {config.decode_tp or config.tensor_parallelism}"
                )
                log_callback(f"   Prefill Pods: {config.prefill_replicas}, Decode Pods: {config.decode_replicas}")
            else:
                log_callback(f"   TP: {config.tensor_parallelism}")
            log_callback(f"{'=' * 70}\n")

        # Guard: a None model means the download was skipped and vLLM will
        # crash-loop with LocalEntryNotFoundError (offline, HF_HUB_OFFLINE=1)
        if not config.model_name or config.model_name == "None":
            if log_callback:
                log_callback(
                    "❌ Test aborted: model_name is empty — the model was never "
                    "downloaded to the PVC. Select a model on Step 1 and restart.",
                    "error",
                )
            result = TestResult(
                test_id=config.test_id,
                architecture=config.architecture,
                deployment_success=False,
                deployment_ready=False,
                guidellm_success=False,
                metrics_collected=False,
                deployment_start_time=datetime.now().isoformat(),
                error_message="model_name is empty — model not downloaded",
            )
            return result

        result = TestResult(
            test_id=config.test_id,
            architecture=config.architecture,
            deployment_success=False,
            deployment_ready=False,
            guidellm_success=False,
            metrics_collected=False,
            deployment_start_time=datetime.now().isoformat(),
        )

        try:
            # Early stop check — catches stop pressed right after starting
            if stop_check and stop_check():
                if log_callback:
                    log_callback("🛑 Optimization stopped before test started")
                result.error_message = "Stopped by user"
                return result

            # Step 0: Check/Deploy prerequisite infrastructure
            if not skip_prereqs and not skip_deploy:
                if log_callback:
                    log_callback("")
                    log_callback("=" * 60)
                    log_callback("📋 Step 1: Deploying Prerequisite Infrastructure")
                    log_callback("=" * 60)

                from core import PrereqManager

                prereq_mgr = PrereqManager(
                    namespace=self.namespace,
                    kubectl_runner=self.deployment_manager.kubectl,
                    scheduler_image=getattr(config, "scheduler_image", None),
                    gateway_class=getattr(config, "gateway_class", "istio"),
                )

                try:
                    success = prereq_mgr.deploy_prereqs(
                        architecture=config.architecture,
                        log_callback=lambda msg: log_callback(msg) if log_callback else None,
                        epp_config=getattr(config, "epp_config", None),
                        optimizer_config=config,
                    )

                    if not success:
                        if log_callback:
                            log_callback("")
                            log_callback("❌ Failed to deploy prerequisite infrastructure")
                            log_callback("")
                        result.error_message = "Failed to deploy prerequisite infrastructure"
                        return result

                    applied_epp_cm = getattr(prereq_mgr, "last_epp_configmap_yaml", None)
                    if applied_epp_cm:
                        try:
                            config._epp_configmap_yaml = applied_epp_cm
                        except Exception:
                            pass

                    if getattr(config, "exact_router_content", None) is not None:
                        import hashlib
                        expected = config.exact_router_content.encode()
                        arch = config.architecture
                        epp_name = f"gaie-{arch}-epp"
                        live = self.deployment_manager.kubectl.run_json(
                            ["get", "configmap", epp_name, "-n", self.namespace]
                        )
                        actual = (live.get("data") or {}).get(f"{arch}-config.yaml")
                        if not isinstance(actual, str) or actual.encode() != expected:
                            raise ValueError("Deployed router config does not match the handoff bytes")
                        epp_deployment = self.deployment_manager.kubectl.run_json(
                            ["get", "deployment", epp_name, "-n", self.namespace]
                        )
                        config._epp_deployment_json = json.dumps(epp_deployment)
                        if log_callback:
                            log_callback("Verified deployed router SHA-256: " + hashlib.sha256(expected).hexdigest())

                    if log_callback:
                        log_callback("")
                        log_callback("ℹ️  Note: Gateway typically takes 1-2 minutes to become fully healthy")
                        log_callback("   Waiting for gateway to be ready before proceeding...")
                except Exception as e:
                    if log_callback:
                        log_callback("")
                        log_callback(f"❌ Failed to deploy prerequisites: {str(e)}")
                        log_callback("")
                    result.error_message = f"Failed to deploy prerequisites: {str(e)}"
                    return result

            if stop_check and stop_check():
                if log_callback:
                    log_callback("🛑 Optimization stopped before pod deployment")
                result.error_message = "Stopped by user"
                return result

            if skip_deploy:
                # Same-selector reuse (long_run cycles, sweeps) only makes sense
                # when the reused pods actually serve — a deployment left behind
                # by a failed readiness probe would otherwise fail every
                # subsequent cycle's smoke test.
                from core.pod_health import pods_serving
                _sel = getattr(config, "deploy_selector_id", None) or config.test_id
                try:
                    _r = self.deployment_manager.kubectl.run(
                        ["get", "pods", "-n", self.namespace,
                         "-l", f"llm-d.ai/test-id={_sel}",
                         "-o", "jsonpath={range .items[*]}{.metadata.name}{' '}{end}"],
                        check=False, timeout=15)
                    _pods = [p for p in (_r.stdout or "").split() if p]
                except Exception:
                    _pods = []
                # Cheap pre-filter, then the honest gate: a completion through
                # the gateway. Kubelet readiness lies — the vLLM container
                # reports ready while the engine never finished loading
                # (run 505).
                _reuse_ok = bool(_pods) and pods_serving(
                    self.deployment_manager.kubectl, self.namespace, _pods
                )
                if _reuse_ok:
                    if log_callback:
                        log_callback("⏩ Reuse candidate is kubelet-ready — verifying with a gateway smoke test...")
                    _reuse_ok = self._reuse_smoke_gate(config, log_callback=log_callback)
                    if not _reuse_ok and log_callback:
                        log_callback("⚠️  Reused deployment failed the gateway smoke test — deleting it and re-deploying from scratch")
                if _pods and not _reuse_ok:
                    if log_callback:
                        log_callback("⚠️  Reused deployment is not serving — deleting it and re-deploying from scratch")
                    try:
                        self.deployment_manager.delete_deployment(_sel, config.architecture, log_callback)
                        self.deployment_manager.wait_for_pods_terminated(_sel, timeout=120, log_callback=log_callback)
                    except Exception as e:
                        if log_callback:
                            log_callback(f"⚠️  Sweep teardown failed: {e}")
                    skip_deploy = False
                elif not _pods:
                    # Sweep variants reuse a deployment labeled with the base
                    # test-id — the exact-selector query matches nothing. The
                    # sibling gate in epp_tuning (or the Step 5
                    # smoke test) is the backstop for that case.
                    if log_callback:
                        log_callback("⏩ No pods match the exact test-id selector — reusing (sibling gate / Step 5 smoke test is the backstop)")

            if skip_deploy:
                if log_callback:
                    log_callback("⏩ Reusing existing deployment (sweep mode)")
                result.deployment_success = True
                result.deployment_ready = True
                # Pods were reused — no model load occurred, but the field must be set
                # so the Deployment Timing tab shows all tests (not just fresh deploys)
                result.model_load_time_s = 0

            # The bundle must archive the EPP ConfigMap the run actually used.
            # Skipped/reused prereq deploys never capture one, so record the
            # live ConfigMap instead of omitting the entry.
            if getattr(config, "_epp_configmap_yaml", None) is None:
                try:
                    _arch = (config.architecture or "aggregated").lower()
                    _name = {"pd": "gaie-pd-epp", "ep": "gaie-ep-epp"}.get(_arch, "gaie-aggregated-epp")
                    _cm = self.deployment_manager.kubectl.run(
                        ["get", "configmap", _name, "-n", self.namespace, "-o", "yaml"],
                        check=False, timeout=20)
                    if _cm.returncode == 0 and _cm.stdout and _cm.stdout.strip():
                        config._epp_configmap_yaml = _cm.stdout
                except Exception:
                    pass

            if not skip_deploy:
                if log_callback:
                    log_callback("")
                    if skip_prereqs:
                        log_callback("⏩ Skipping prerequisite deployment (reusing existing)")
                    else:
                        log_callback("▶️  Prerequisites ready, continuing with inference pod deployment...")
                    log_callback("")
                    log_callback("=" * 60)
                    log_callback("📋 Step 2: Deploying Inference Pods")
                    log_callback("=" * 60)
                    log_callback("")

            # Step 1a: Check if existing deployment is already serving
            # Reuse running pods to avoid 30+ min model reload on large models
            if not skip_deploy:
                existing = self.deployment_manager.get_deployment_status(config.deploy_selector_id, config.architecture)
                if existing.deployed:
                    # Check if ALL pods are serving
                    r = subprocess.run(
                        [
                            "kubectl",
                            "get",
                            "pods",
                            "-n",
                            self.namespace,
                            "-l",
                            f"llm-d.ai/test-id={config.deploy_selector_id}",
                            "-o",
                            'jsonpath={range .items[*]}{.metadata.name}{" "}{end}',
                        ],
                        capture_output=True,
                        text=True,
                        timeout=15,
                        check=False,
                    )
                    pod_names = [p for p in r.stdout.strip().split() if p]
                    # Ground truth is the vLLM container's own readiness
                    # status — an exec-based /health probe answered on the
                    # routing-proxy sidecar (port 8000) even with a dead
                    # engine, which reused crashed deployments into sweeps.
                    from core.pod_health import pods_serving
                    all_serving = pods_serving(self.deployment_manager.kubectl, self.namespace, pod_names)

                    if all_serving:
                        if log_callback:
                            log_callback(f"♻️  Reusing {len(pod_names)} existing serving pod(s) — skipping deployment")
                        skip_deploy = True
                        result.deployment_success = True
                        result.deployment_ready = True
                    else:
                        if log_callback:
                            log_callback(f"🧹 Cleaning up leftover deployment (not all pods serving): {config.test_id}")
                        self.deployment_manager.delete_deployment(
                            config.deploy_selector_id, config.architecture, log_callback=log_callback
                        )
                        self.deployment_manager.wait_for_pods_terminated(
                            config.test_id, timeout=300, log_callback=log_callback
                        )

            if not skip_deploy:
                from core.gpu_availability import wait_for_gpu_capacity
                interval = getattr(self, 'gpu_wait_interval_seconds', None) or int(os.environ.get('SERVEIT_GPU_WAIT_INTERVAL_SECONDS', '300'))
                if not wait_for_gpu_capacity(self.deployment_manager.kubectl, config, interval,
                                             stop_check=stop_check, log_callback=log_callback):
                    result.error_message = 'Stopped while waiting for GPU availability'
                    return result
                deploy_start_time = time.time()
                deployment_success = self.deployment_manager.deploy_config(config, log_callback=log_callback)

                result.deployment_success = deployment_success

                if not deployment_success:
                    result.error_message = "Deployment failed"
                    return result

                if stop_check and stop_check():
                    if log_callback:
                        log_callback("🛑 Optimization stopped — cleaning up deployed pods")
                    result.error_message = "Stopped by user"
                    return result

                if log_callback:
                    log_callback("\n⏳ Step 3: Waiting for deployment to be ready...")

                ready = self.deployment_manager.wait_for_ready(
                    config.deploy_selector_id,
                    config.architecture,
                    timeout=self.deployment_timeout,
                    log_callback=log_callback,
                    stop_check=stop_check,
                )

                result.deployment_ready = ready
                result.deployment_ready_time = datetime.now().isoformat()

                if not ready:
                    result.error_message = "Deployment did not become ready in time"
                    return result

                if log_callback:
                    log_callback("\n⏳ Step 3b: Waiting for vLLM model loading...")

                model_load_time = self._wait_for_model_loaded(
                    config.deploy_selector_id,
                    timeout=self.deployment_timeout,
                    log_callback=log_callback,
                    stop_check=stop_check,
                    config=config,
                )

                if model_load_time == -2:
                    result.error_message = "OOM: No available memory for the cache blocks"
                    return result
                if model_load_time < 0:
                    result.error_message = "vLLM model did not finish loading in time"
                    return result

                if getattr(config, "exact_backend_version", None):
                    pods = self.deployment_manager.kubectl.run_json([
                        "get", "pods", "-n", self.namespace, "-l",
                        f"llm-d.ai/test-id={config.deploy_selector_id}",
                    ]).get("items", [])
                    expected_roles = ({'prefill': config.prefill_replicas, 'decode': config.decode_replicas}
                                      if config.architecture in ('pd', 'ep') else {'aggregated': config.replicas})
                    actual_roles = {}
                    for pod in pods:
                        role = (pod.get('metadata', {}).get('labels') or {}).get('llm-d.ai/role')
                        actual_roles[role] = actual_roles.get(role, 0) + 1
                    if actual_roles != expected_roles:
                        raise ValueError("Serving pod count does not match the handoff")
                    for pod in pods:
                        if config.architecture in ('pd', 'ep'):
                            role = pod['metadata']['labels']['llm-d.ai/role']
                            if role == 'decode':
                                sidecars = pod.get('spec', {}).get('initContainers', []) + pod.get('spec', {}).get('containers', [])
                                image = next((item.get('image') for item in sidecars if item.get('name') == 'routing-proxy'), None)
                                if image != config.routing_proxy_image:
                                    raise ValueError('Deployed disaggregation sidecar image does not match the handoff')
                        version = self.deployment_manager.kubectl.run([
                            "exec", pod["metadata"]["name"], "-n", self.namespace, "-c", "vllm", "--",
                            "python3", "-c", "import importlib.metadata;print(importlib.metadata.version('vllm'))",
                        ], check=False)
                        if version.returncode or version.stdout.strip() != config.exact_backend_version:
                            raise ValueError("Serving vLLM version does not match the handoff")
                    if log_callback:
                        log_callback(f"Verified serving vLLM version: {config.exact_backend_version}")

                # Total time from deploy start to model loaded (includes pod scheduling + model load)
                result.model_load_time_s = int(time.time() - deploy_start_time)

                pod_timings = self._collect_pod_timings(config.deploy_selector_id, log_callback=log_callback)
                if pod_timings:
                    result.pod_timings = pod_timings

                gpu_mem_util = getattr(config, "gpu_memory_utilization", 0.95)
                gpu_vram = getattr(config, "gpu_vram_gb", None)
                if gpu_vram:
                    self._profile_vllm_memory(config.test_id, gpu_mem_util, gpu_vram, result, log_callback=log_callback)

                # EPP affinity-filter calibration. The filter estimates
                # per-endpoint TTFT as inFlightTokens / peakPrefillThroughput
                # and breaks stickiness above maxTTFTPenaltyMs — both defaults
                # are calibrated for Qwen-32B on 2x H100 (15928 tok/s, 18000
                # ms), wrong for any other stack, and the 18s penalty can
                # never fire at modest concurrency — cache affinity
                # concentrates load on few pods. We know the workload (ISL)
                # and the hardware, so calibrate once per (model, gpu, tp),
                # persist, and inject workload-aware parameters.
                self._calibrate_epp_if_needed(config, log_callback=log_callback)

            # Step 4: Get service endpoint

            endpoint = self._get_service_endpoint(config.test_id, config.architecture, log_callback=log_callback)

            result.service_endpoint = endpoint

            if not endpoint:
                result.error_message = "Failed to get service endpoint"
                return result

            # Ensure workload pod exists (needed for gateway health checks via kubectl exec)
            self.ensure_guidellm_pod(config, log_callback=log_callback)

            # Step 4b: Wait for gateway to register all pods in EPP (skip if reusing deployment)
            if skip_deploy:
                expected_pods = 0
            elif config.architecture in ("pd", "ep"):
                expected_pods = (config.prefill_replicas or 0) + (config.decode_replicas or 0)
            else:
                expected_pods = config.replicas

            if expected_pods > 0:
                if log_callback:
                    p = "pod" if expected_pods == 1 else "pods"
                    log_callback(f"\n🔄 Step 4b: Waiting for {expected_pods} {p} to register in EPP inference pool...")

                gateway_ready = self._wait_for_gateway_ready(
                    endpoint=endpoint,
                    config=config,
                    expected_pods=expected_pods,
                    timeout=120,
                    log_callback=log_callback,
                )

                if not gateway_ready:
                    arch = config.architecture or "pd"
                    epp_name = f"gaie-{arch}-epp"
                    if log_callback:
                        log_callback(
                            f"🔄 EPP failed to register pods — restarting {epp_name} only (inference pods kept)"
                        )
                    r_restart = self.deployment_manager.kubectl.run(
                        ["rollout", "restart", "deployment", epp_name, "-n", self.namespace], check=False, timeout=60
                    )
                    if r_restart.returncode == 0:
                        self.deployment_manager.kubectl.run(
                            ["rollout", "status", "deployment", epp_name, "-n", self.namespace, "--timeout=180s"],
                            check=False,
                            timeout=200,
                        )
                        time.sleep(10)
                        if log_callback:
                            log_callback("   ✅ EPP restarted — re-checking pool registration")
                        gateway_ready = self._wait_for_gateway_ready(
                            endpoint=endpoint,
                            config=config,
                            expected_pods=expected_pods,
                            timeout=90,
                            log_callback=log_callback,
                        )

                if not gateway_ready:
                    result.error_message = "Gateway did not register all pods in time"
                    if log_callback:
                        log_callback("❌ EPP gateway failed to register all pods — aborting test")
                    return result

            if stop_check and stop_check():
                if log_callback:
                    log_callback("🛑 Optimization stopped before benchmark")
                result.error_message = "Stopped by user"
                return result

            if skip_workload:
                # Step 5 (Simplified): Curl test only - skip guidellm and metrics
                if log_callback:
                    log_callback("\n🧪 Step 5: Running curl verification test...")

                result.test_start_time = datetime.now().isoformat()

                # Simple curl test to verify endpoint is responding
                curl_success = self._run_curl_test(endpoint, config, log_callback=log_callback)

                result.test_end_time = datetime.now().isoformat()
                result.guidellm_success = curl_success

                if curl_success:
                    if log_callback:
                        log_callback("✅ Curl test passed - endpoint is serving")
                else:
                    result.error_message = "Curl test failed - endpoint not responding"
                    if log_callback:
                        log_callback("❌ Curl test failed")

                # Skip metrics collection
                if log_callback:
                    log_callback("\n⏭️  Skipping guidellm workload and metrics collection (validation mode)")

            else:
                # ── Profiling pass (two-run design) ─────────────────────────
                # For long tests with torch profiling: run a SHORT load with
                # the profiler attached, wait out the trace export, collect
                # the profiles — then run the REAL measurement load clean.
                # The trace export runs synchronously on the engine thread
                # and freezes the fleet for ~3 minutes (370k-event trace);
                # when it fired mid-measurement it poisoned p99 with ~200s
                # TTFTs (verified: 8/8 stuck requests aligned with
                # profiler_stop ±8s). The profiling pass absorbs the freeze
                # — its latency data is discarded, its only job is to
                # generate realistic load while the trace records.
                # Smoke-test the gateway before ANY load, including the
                # profiling pass: a wedged EPP would otherwise burn the 90 s
                # profile load and poison the trace with stuck requests.
                if not self._smoke_test_gateway(endpoint, config, log_callback=log_callback):
                    result.error_message = ("Gateway smoke test failed — gateway is not "
                                            "completing requests")
                    if log_callback:
                        log_callback(
                            "❌ Gateway is not completing requests — aborting before "
                            "the profiling pass (check EPP/gateway pods)"
                        )
                    return result

                _profiles_from_pass = None
                _prof_pass_ran = False
                _dur = getattr(config, "test_duration", 0) or 0
                if getattr(config, "enable_pprof", False) and _dur >= 240:
                    _prof_pass_ran = True
                    try:
                        if log_callback:
                            log_callback(
                                "\n🔬 PROFILING PASS — short load with torch profiler.\n"
                                "   Its latency data is DISCARDED: the trace export freezes the\n"
                                "   fleet (~3 min) and must never overlap the measurement pass."
                            )
                        prof_cfg = copy.deepcopy(config)
                        prof_cfg.test_duration = 300  # system warmup + 300-step recording window
                        # A single AgentX replay is only ~108 s, which ends
                        # before low-traffic pods accumulate the 300-step
                        # window. Repeat the trace for the profiling pass so
                        # the load lasts long enough for every pod to record
                        # the full window (its latency is discarded anyway).
                        if getattr(prof_cfg, "dataset_source_mode", "") == "wekatrace":
                            prof_cfg.wekatrace_copies = max(
                                3, int(getattr(prof_cfg, "wekatrace_copies", 1) or 1)
                            )
                        self._profile_handle = self.profile_collector.start_cpu_captures(
                            prof_cfg, log_callback=log_callback, torch_delay_s=60
                        )
                        # Load runs 300 s; the profiler starts after a 60 s
                        # system warmup, so the trace records a warm,
                        # representative 300-step window. Do not gate the
                        # load on profiler_start: vLLM emits it only after
                        # the profiler's warmup steps.
                        # Short load — output ignored, no retries, no metrics
                        self._run_guidellm_job(
                            endpoint, prof_cfg,
                            log_callback=log_callback,
                            stop_check=stop_check,
                            collect_metrics=False,
                        )
                        # Wait for the export to finish before measuring
                        if log_callback:
                            log_callback("   ⏳ Waiting for trace export to complete...")
                        self.profile_collector.wait_for_torch_export(
                            self._profile_handle, timeout=900, log_callback=log_callback
                        )
                        # Collect profiles now, into the cycle's artifact dir
                        if log_callback:
                            log_callback("   🔬 Collecting pod profiles (from profiling pass)...")
                        _profiles_from_pass = self.profile_collector.finish_captures(
                            self._profile_handle, config, log_callback=log_callback
                        )
                        # Brief settle so the measurement starts quiesced
                        if log_callback:
                            log_callback("   ⏸️ Settle 15s before measurement pass...")
                        time.sleep(15)
                    except Exception as e:
                        logger.warning(f"profiling pass failed (non-fatal): {e}")
                        if log_callback:
                            log_callback(f"   ⚠️ Profiling pass failed (non-fatal): {e}")
                    finally:
                        self._profile_handle = None

                # Step 5: Run guidellm test (retry up to 3 times on 2-4% error rate)
                max_guidellm_retries = 3
                for guidellm_attempt in range(1, max_guidellm_retries + 1):
                    if stop_check and stop_check():
                        if log_callback:
                            log_callback("🛑 Optimization stopped")
                        result.error_message = "Stopped by user"
                        return result

                    if guidellm_attempt > 1:
                        if log_callback:
                            log_callback(
                                f"\n🔄 Retrying guidellm (attempt {guidellm_attempt}/{max_guidellm_retries}) — pods still running"
                            )

                    # Smoke-test the gateway path before every attempt: a wedged
                    # EPP still serves /v1/models but hangs completions, which
                    # otherwise turns the load test into a dead multi-minute run.
                    if not self._smoke_test_gateway(endpoint, config, log_callback=log_callback):
                        result.error_message = "Gateway smoke test failed — gateway is not completing requests"
                        if log_callback:
                            log_callback(
                                "❌ Gateway is not completing requests — aborting guidellm (check EPP/gateway pods)"
                            )
                        return result

                    if log_callback:
                        log_callback("\n🧪 Step 5: Running guidellm load test...")

                    result.test_start_time = datetime.now().isoformat()

                    # Start pod CPU profile captures on the first attempt so
                    # the capture window covers the benchmark load. Skipped
                    # when the profiling pass already collected everything
                    # (two-run design) — the measurement pass must run with
                    # NO profiler attached, and short tests (< 240s) keep
                    # the simple pre-load start.
                    if guidellm_attempt == 1 and not _prof_pass_ran:
                        try:
                            self._profile_handle = self.profile_collector.start_cpu_captures(
                                config, log_callback=log_callback
                            )
                        except Exception as e:
                            logger.warning(f"profile capture start failed: {e}")
                            self._profile_handle = None

                    use_job = os.environ.get("GUIDELLM_USE_JOB", "true").lower() == "true"
                    if use_job:
                        guidellm_success, guidellm_output, metrics_output = self._run_guidellm_job(
                            endpoint,
                            config,
                            log_callback=log_callback,
                            stop_check=stop_check,
                        )
                    else:
                        guidellm_success, guidellm_output, metrics_output = self._run_guidellm_test(
                            endpoint,
                            config,
                            log_callback=log_callback,
                        )

                    result.test_end_time = datetime.now().isoformat()
                    result.guidellm_success = guidellm_success
                    result.guidellm_output = guidellm_output
                    result.metrics_output = metrics_output

                    if guidellm_success and guidellm_output:
                        self._parse_guidellm_results(guidellm_output, result)

                    if not result.guidellm_success or (result.request_successful or 0) == 0:
                        if stop_check and stop_check():
                            result.error_message = "Stopped by user"
                            return result
                        if guidellm_attempt < max_guidellm_retries:
                            if log_callback:
                                log_callback(
                                    f"⚠️  guidellm failed ({result.request_successful or 0} completed requests) — retrying ({guidellm_attempt}/{max_guidellm_retries})"
                                )
                            # Wait for pods to be ready before retrying
                            if log_callback:
                                log_callback("   ⏳ Waiting for inference pods to be ready...")
                            for _wait in range(60):
                                if stop_check and stop_check():
                                    result.error_message = "Stopped by user"
                                    return result
                                expected_pods = (
                                    (config.prefill_replicas or 0) + (config.decode_replicas or 0)
                                    or config.replicas
                                    or 1
                                )
                                if self.deployment_manager._verify_pods_ready(config.test_id, expected_pods):
                                    break
                                time.sleep(5)
                            else:
                                if log_callback:
                                    log_callback("   ⚠️  Pods not ready after 5 min — retrying anyway")
                            time.sleep(10)
                            continue
                        result.error_message = "guidellm test failed after retries"
                        break

                    total = result.request_total or 0
                    errored = result.request_errored or 0
                    if total > 0 and errored > 0:
                        error_pct = errored / total * 100
                        if error_pct > 2.0 and guidellm_attempt < max_guidellm_retries:
                            # Check if errors are all overload/disconnection (503, DC)
                            if self._are_overload_errors(guidellm_output):
                                if log_callback:
                                    log_callback(
                                        f"⚠️  Error rate {error_pct:.1f}% ({errored}/{total}) — all 503/disconnect errors, config at capacity"
                                    )
                                result.guidellm_retries = guidellm_attempt - 1
                                break
                            sample_err = self._get_first_error(guidellm_output)
                            if log_callback:
                                if sample_err:
                                    log_callback(
                                        f"⚠️  Error rate {error_pct:.1f}% ({errored}/{total}) — sample: {sample_err[:150]}"
                                    )
                                log_callback(f"⚠️  Error rate {error_pct:.1f}% ({errored}/{total}) — retrying guidellm")
                            result.guidellm_retries = guidellm_attempt
                            continue
                    result.guidellm_retries = guidellm_attempt - 1
                    break

                if stop_check and stop_check():
                    result.error_message = "Stopped by user"
                    return result

                # Finish pod profile collection: join CPU threads, snapshot
                # heap/goroutines, write files, build the report summary.
                # With the two-run design the profiles were already collected
                # after the profiling pass — attach them here.
                if _profiles_from_pass is not None:
                    result.profiles = _profiles_from_pass
                elif getattr(self, "_profile_handle", None):
                    try:
                        if log_callback:
                            log_callback("\n🔬 Collecting pod profiles...")
                        result.profiles = self.profile_collector.finish_captures(
                            self._profile_handle, config, log_callback=log_callback
                        )
                    except Exception as e:
                        logger.warning(f"profile collection failed: {e}")
                    finally:
                        self._profile_handle = None

                # Step 6: Collect metrics (if configured)
                if self.metrics_collector and result.test_start_time and result.test_end_time:
                    if log_callback:
                        log_callback("\n📊 Step 6: Collecting metrics...")

                    metrics_file = self._collect_metrics(
                        config, result.test_start_time, result.test_end_time, log_callback=log_callback
                    )

                    result.metrics_file = metrics_file
                    result.metrics_collected = metrics_file is not None

                    # Per-pod CPU/memory time series for the Resources tab
                    if metrics_file:
                        try:
                            from core.metrics_collector import extract_resource_series
                            result.resource_series = extract_resource_series(metrics_file)
                        except Exception as e:
                            logger.warning(f"resource series extraction failed: {e}")

                if stop_check and stop_check():
                    result.error_message = "Stopped by user"
                    return result

                # Archive test artifacts to PVC for MLflow/analysis
                self._archive_test_artifacts(config, result, log_callback=log_callback)

                if stop_check and stop_check():
                    result.error_message = "Stopped by user"
                    return result

                # Scan pod logs for critical errors
                try:
                    from core.pod_error_scanner import scan_pod_logs

                    if log_callback:
                        log_callback("\n🔍 Scanning pod logs for critical errors...")
                    scan_result = scan_pod_logs(self.namespace, config.deploy_selector_id)
                    if scan_result.nixl_error_count > 0:
                        result.nixl_errors = scan_result.nixl_error_count
                    if scan_result.has_errors:
                        result.pod_errors_json = scan_result.to_json()
                        if scan_result.has_critical_errors:
                            result.pod_errors_detected = True
                            # Critical pod errors invalidate the benchmark:
                            # fail the test. Metrics are preserved (already
                            # collected) so the failure is investigable.
                            result.success = False
                            result.error_message = f"Critical pod errors detected: {scan_result.summary}"
                            if log_callback:
                                log_callback(f"🚨 CRITICAL POD ERRORS DETECTED: {scan_result.summary}")
                                for report in scan_result.pod_reports:
                                    log_callback(f"   Pod: {report.pod_name}")
                                    for err in report.errors[:5]:
                                        log_callback(f"      [{err.pattern_name}] {err.line[:150]}")
                                log_callback("   ❌ Test marked as failed — metrics preserved for investigation")
                                log_callback("\n⚠️  Pods left running for investigation:")
                                log_callback(
                                    f"   kubectl logs -n {self.namespace} -l llm-d.ai/test-id={config.test_id} -c vllm"
                                )
                        else:
                            if log_callback:
                                log_callback(f"⚠️  Pod warnings: {scan_result.summary}")
                                if scan_result.nixl_error_count > 0:
                                    log_callback(
                                        f"   NIXL transfer errors: {scan_result.nixl_error_count} (non-critical, vLLM retries automatically)"
                                    )
                except ImportError:
                    pass

                # Clear GPU cache on all serving pods after each test
                self._clear_gpu_cache(config.deploy_selector_id, log_callback=log_callback)

        except Exception as e:
            import traceback

            tb = traceback.format_exc()
            error_msg = f"Test execution failed: {e}"
            logger.error(f"{error_msg}\n{tb}")
            result.error_message = error_msg
            if log_callback:
                log_callback(f"\n❌ {error_msg}")
                log_callback(f"📋 Full traceback:\n{tb}")

        finally:
            # Step 7: Cleanup
            # Skip cleanup if pod errors or high request error rate — user needs to investigate
            high_error_rate = False

            if result.pod_errors_detected:
                if log_callback:
                    log_callback("\n⚠️  Skipping cleanup — pods left running due to critical errors")
                    log_callback(
                        f"🧹 Manual cleanup: kubectl delete lws -n {self.namespace} -l test-id={config.test_id}"
                    )
            elif high_error_rate:
                if log_callback:
                    log_callback(
                        f"\n⚠️  Skipping cleanup — high request error rate ({result.request_errored}/{result.request_total} errored)"
                    )
                    log_callback("   Pods left running for investigation.")
                    log_callback(
                        f"🧹 Manual cleanup: kubectl delete lws -n {self.namespace} -l test-id={config.test_id}"
                    )
            elif cleanup and result.guidellm_success:
                if log_callback:
                    log_callback("\n🧹 Step 7: Cleaning up deployment...")

                self.deployment_manager.delete_deployment(
                    config.deploy_selector_id, config.architecture, log_callback=log_callback
                )
                self.deployment_manager.wait_for_pods_terminated(config.deploy_selector_id, timeout=300, log_callback=log_callback)

                result.cleanup_time = datetime.now().isoformat()
            elif cleanup and not result.guidellm_success:
                if stop_check and stop_check():
                    # User requested stop: leave the (broken) deployment in
                    # place — the next run's reuse logic cleans it up on
                    # redeploy ("not all pods serving -> cleanup"). Nothing is
                    # deleted as part of stopping.
                    if log_callback:
                        log_callback(
                            "\nℹ️  Stop requested — skipping failure cleanup; pods left for the next run to reconcile"
                        )
                else:
                    if log_callback:
                        log_callback("\n⚠️  Test failed — cleaning up deployment...")

                    self.deployment_manager.delete_deployment(
                        config.deploy_selector_id, config.architecture, log_callback=log_callback
                    )
                    self.deployment_manager.wait_for_pods_terminated(
                        config.test_id, timeout=300, log_callback=log_callback
                    )

                    result.cleanup_time = datetime.now().isoformat()

        # Final summary
        if log_callback:
            log_callback(f"\n{'=' * 70}")
            if result.guidellm_success and result.deployment_success:
                log_callback(f"✅ Test completed successfully: {config.test_id}")
            else:
                log_callback(f"❌ Test failed: {config.test_id}")
                if result.error_message:
                    log_callback(f"   Error: {result.error_message}")
            log_callback(f"{'=' * 70}\n")

        return result

    def run_optimization_plan(
        self,
        plan: OptimizationPlan,
        log_callback: Optional[Callable[[str], None]] = None,
        cleanup_between_tests: bool = True,
    ) -> List[TestResult]:
        """
        Run all tests in an optimization plan.

        Args:
            plan: Optimization plan with test configurations
            log_callback: Optional callback for logging
            cleanup_between_tests: Whether to cleanup between tests

        Returns:
            List of TestResult objects
        """
        if log_callback:
            log_callback(f"\n{'#' * 70}")
            log_callback(f"# Optimization Run: {plan.run_name}")
            log_callback(f"# Model: {plan.model_name}")
            log_callback(f"# Total Tests: {len(plan.test_configs)}")
            log_callback(f"{'#' * 70}\n")

        results = []

        # Errors that indicate critical infrastructure failure — stop entire run
        critical_error_patterns = {
            "vLLM model did not finish loading",
            "Deployment failed",
            "Deployment did not become ready",
            "Failed to deploy prerequisite infrastructure",
            "Failed to get service endpoint",
            "Gateway did not register all pods",
            "OOM: No available memory for the cache blocks",
        }

        for i, config in enumerate(plan.test_configs, 1):
            if log_callback:
                log_callback(f"\n>>> Test {i}/{len(plan.test_configs)} <<<\n")

            result = self.run_test(config, log_callback=log_callback, cleanup=cleanup_between_tests)

            results.append(result)

            # Check for critical failure that means infrastructure is broken
            if result.error_message:
                is_critical = any(pattern in result.error_message for pattern in critical_error_patterns)
                if is_critical:
                    if log_callback:
                        log_callback(f"\n🛑 CRITICAL ERROR: {result.error_message}")
                        log_callback("🛑 Stopping optimization run — infrastructure failure detected")
                    break

            # Brief pause between tests for API server to settle
            if cleanup_between_tests and i < len(plan.test_configs):
                time.sleep(2)

        # Final summary
        if log_callback:
            successful = sum(1 for r in results if r.guidellm_success)
            log_callback(f"\n{'#' * 70}")
            log_callback("# Optimization Run Complete")
            log_callback(f"# Successful Tests: {successful}/{len(results)}")
            log_callback(f"{'#' * 70}\n")

        return results


def main():
    """Main entry point for standalone execution."""
    import argparse

    parser = argparse.ArgumentParser(description="Run ServeIt Studio test orchestration")
    parser.add_argument("--plan-file", required=True, help="Path to optimization plan JSON file")
    parser.add_argument("--namespace", default="serveit", help="Kubernetes namespace")
    parser.add_argument("--thanos-url", help="Thanos/Prometheus URL for metrics collection")
    parser.add_argument("--no-cleanup", action="store_true", help="Do not cleanup deployments after tests")

    args = parser.parse_args()

    # Load optimization plan
    with open(args.plan_file, "r") as f:
        plan_dict = json.load(f)

    # Reconstruct plan
    from core.config_generator import TestConfig, OptimizationPlan, ClusterResources

    test_configs = [TestConfig(**cfg) for cfg in plan_dict["test_configs"]]
    cluster_resources = ClusterResources(**plan_dict["cluster_resources"])

    plan = OptimizationPlan(
        run_name=plan_dict["run_name"],
        model_name=plan_dict["model_name"],
        isl=plan_dict["isl"],
        osl=plan_dict["osl"],
        num_users=plan_dict["num_users"],
        optimization_goal=plan_dict["optimization_goal"],
        test_configs=test_configs,
        cluster_resources=cluster_resources,
        created_at=plan_dict["created_at"],
    )

    # Run orchestration
    orchestrator = TestOrchestrator(namespace=args.namespace, thanos_url=args.thanos_url)

    results = orchestrator.run_optimization_plan(plan, log_callback=print, cleanup_between_tests=not args.no_cleanup)

    # Save results
    results_file = f"results/{plan.run_name}_results.json"
    with open(results_file, "w") as f:
        json.dump([asdict(r) for r in results], f, indent=2)

    print(f"\n✅ Results saved to {results_file}")


if __name__ == "__main__":
    main()
