"""
ServeIt Studio Prerequisite Manager

Manages deployment of prerequisite infrastructure (GAIE, Gateway, etc.)
"""

import logging
import os
import time
from typing import Optional, Dict
from .k8s_utils import KubectlRunner, require_k8s_name
from .template_manager import TemplateManager

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)

_DEFAULT_EPP_IMAGE = (
    "ghcr.io/llm-d/llm-d-router-endpoint-picker@"
    "sha256:873179822ab0895a37ea09f2112ca39a6ae50a26612561c8bfad7f9a8c5af6f5"
)


class PrereqManager:
    """Manages prerequisite infrastructure deployment."""

    def __init__(
        self,
        namespace: str = "serveit",
        kubeconfig: Optional[str] = None,
        kubectl_runner: Optional[KubectlRunner] = None,
        scheduler_image: Optional[str] = None,
        gateway_class: Optional[str] = None,
    ):
        """
        Initialize PrereqManager.

        Args:
            namespace: Kubernetes namespace
            kubeconfig: Path to kubeconfig file
            kubectl_runner: Existing KubectlRunner to reuse (creates new if None)
            scheduler_image: Custom EPP scheduler image (default: llm-d-router-endpoint-picker:v1.1.0)
        """
        self.namespace = namespace
        self.kubectl = kubectl_runner or KubectlRunner(kubeconfig=kubeconfig, namespace=namespace)
        self.template_mgr = TemplateManager()
        self.scheduler_image = scheduler_image
        self.gateway_class = gateway_class or self._detect_gateway_class()
        self.last_epp_configmap_yaml = None

    def _reconcile_epp_images(self, current_architecture: str, log) -> bool:
        """Re-roll sibling GAIE EPP deployments whose image drifted from the
        requested scheduler image.

        The per-architecture deploy path re-applies only the architecture
        being tested, so persistent gateways (e.g. gaie-pd-epp, gaie-ep-epp)
        silently stay on an old router image until their own phase runs.
        Every prereq deploy therefore converges all three persistent EPPs to
        the requested image; the current architecture is skipped (its image
        is converged by the normal apply). Config convergence for the other
        architectures stays lazy and is handled by their own phase deploys.
        """
        desired = (self.scheduler_image or "").strip() or _DEFAULT_EPP_IMAGE
        ok = True
        for arch in ("aggregated", "ep", "pd"):
            if arch == current_architecture:
                continue
            name = f"gaie-{arch}-epp"
            r = self.kubectl.run(
                ["get", "deployment", name, "-n", self.namespace,
                 "-o", "jsonpath={.spec.template.spec.containers[0].image}"],
                check=False,
            )
            if r.returncode != 0 or not (r.stdout or "").strip():
                log(f"   ⏭️  {name} not found — will be created by its own phase deploy")
                continue
            current = r.stdout.strip()
            if current == desired:
                log(f"   ✅ {name} image up to date ({desired})")
                continue
            log(f"   🔄 {name} image drifted: {current} → {desired} — re-rolling")
            r = self.kubectl.run(
                ["set", "image", f"deployment/{name}", f"epp={desired}", "-n", self.namespace],
                check=False,
            )
            if r.returncode != 0:
                log(f"   ❌ {name} image update failed: {(r.stderr or '').strip()}")
                ok = False
                continue
            r = self.kubectl.run(
                ["rollout", "status", f"deployment/{name}", "-n", self.namespace, "--timeout=300s"],
                check=False,
            )
            if r.returncode != 0:
                log(f"   ❌ {name} rollout did not complete: {(r.stderr or '').strip()}")
                ok = False
                continue
            log(f"   ✅ {name} re-rolled onto {desired}")
        return ok

    def _revert_epp_configmap(self, gaie_name: str, previous_yaml: str, log_callback=None) -> bool:
        """Revert the EPP configmap and verify the router recovers."""
        def log(msg):
            if log_callback:
                log_callback(msg)
        try:
            import yaml as _yaml
            _obj = _yaml.safe_load(previous_yaml)
            if isinstance(_obj, dict):
                _md = _obj.get('metadata') or {}
                for _k in ('uid', 'resourceVersion', 'creationTimestamp', 'managedFields', 'generation'):
                    _md.pop(_k, None)
                _obj.pop('status', None)
                previous_yaml = _yaml.safe_dump(_obj)
        except Exception as e:
            log(f"   ⚠️  Failed to prepare rollback config; live router remains unverified: {e}")
            return False
        result = self.kubectl.run(["apply", "-f", "-", "-n", self.namespace], input_data=previous_yaml, check=False)
        if result.returncode != 0:
            log(f"   ⚠️  Failed to revert EPP configmap: {result.stderr}")
            return False
        restart_result = self.kubectl.run(
            ["rollout", "restart", "deployment", gaie_name, "-n", self.namespace], check=False,
        )
        if restart_result.returncode != 0:
            log(f"   ⚠️  Failed to restart EPP after revert: {restart_result.stderr}")
            return False
        status_result = self.kubectl.run(
            ["rollout", "status", f"deployment/{gaie_name}", "-n", self.namespace, "--timeout=300s"], check=False,
        )
        if status_result.returncode != 0:
            log(f"   ⚠️  EPP rollout did not complete after revert: {status_result.stderr}")
            return False
        log("   ↩️  Reverted configmap to previous EPP config and verified the router rolled out")
        return True

    def _epp_configmap_changed(self, gaie_name: str, new_manifest: str) -> bool:
        """Check if the EPP configmap on the cluster differs from the new one.

        Compares the data payload (not metadata/annotations) so a re-apply
        of an identical config is detected as unchanged — preserving the
        running EPP and enabling pod recycling on resume.
        """
        try:
            r = self.kubectl.run(
                ["get", "configmap", gaie_name, "-n", self.namespace, "-o", "json"], check=False, timeout=15
            )
            if r.returncode != 0 or not r.stdout.strip():
                return True
            import json as _json

            live_obj = _json.loads(r.stdout)
            live_data = (live_obj.get("data") or {}) if isinstance(live_obj, dict) else {}
            # Extract the data from the new manifest (first data key)
            import yaml as _yaml

            doc = _yaml.safe_load(new_manifest)
            new_data = doc.get("data", {})
            for key in set(list(live_data.keys()) + list(new_data.keys())):
                live_val = live_data.get(key, "")
                new_val = new_data.get(key, "")
                try:
                    if _yaml.safe_load(live_val) != _yaml.safe_load(new_val):
                        return True
                except _yaml.YAMLError:
                    if str(live_val).strip() != str(new_val).strip():
                        return True
            return False
        except Exception:
            return True

    def _detect_gateway_class(self) -> str:
        """Detect the best available GatewayClass from the cluster."""
        try:
            r = self.kubectl.run(
                [
                    "get",
                    "gatewayclass",
                    "-o",
                    'jsonpath={range .items[*]}{.metadata.name}{"\\t"}{.status.conditions[0].status}{"\\n"}{end}',
                ],
                check=False,
            )
            if r.returncode == 0 and r.stdout.strip():
                classes = {}
                for line in r.stdout.strip().splitlines():
                    parts = line.strip().split("\t")
                    if len(parts) == 2:
                        classes[parts[0]] = parts[1]
                for preferred in ("istio", "data-science-gateway-class", "openshift-default"):
                    if classes.get(preferred) == "True":
                        return preferred
                for name, accepted in classes.items():
                    if accepted == "True":
                        return name
        except Exception:
            pass
        return "istio"

    def check_prereqs_exist(
        self,
        gaie_name: str = "gaie-pd-epp",
        pool_name: str = "gaie-pd",
        gateway_name: str = "infra-pd-inference-gateway",
    ) -> Dict[str, bool]:
        """
        Check which prerequisite resources already exist.

        Args:
            gaie_name: Name of GAIE deployment/service
            pool_name: Name of InferencePool
            gateway_name: Name of Gateway

        Returns:
            Dict with resource names and existence status
        """
        status = {}

        # Check for Gateway
        result = self.kubectl.run(["get", "gateway", gateway_name, "-n", self.namespace], check=False)
        status["gateway"] = result.returncode == 0

        # Check for GAIE deployment
        result = self.kubectl.run(["get", "deployment", gaie_name, "-n", self.namespace], check=False)
        status["gaie_deployment"] = result.returncode == 0

        # Check for InferencePool
        result = self.kubectl.run(["get", "inferencepool", pool_name, "-n", self.namespace], check=False)
        status["inferencepool"] = result.returncode == 0

        # Check for Service
        result = self.kubectl.run(["get", "service", gaie_name, "-n", self.namespace], check=False)
        status["gaie_service"] = result.returncode == 0

        return status

    def deploy_prereqs(
        self, architecture: str = "aggregated", log_callback=None, epp_config: dict = None, optimizer_config=None
    ) -> bool:
        """
        Deploy prerequisite infrastructure.

        Args:
            architecture: 'aggregated', 'ep', or 'pd'
            log_callback: Optional callback for logging
            epp_config: EPP scoring configuration (preset, plugins, weights, parameters)

        Returns:
            True if deployment succeeded
        """

        def log(msg):
            if log_callback:
                log_callback(msg)
            logger.info(msg)

        try:
            # Ensure pull secret exists in namespace (needed for Red Hat registry images)
            try:
                r = self.kubectl.run(["get", "secret", "rhaii-pull-secret", "-n", self.namespace], check=False)
                if r.returncode != 0 and os.environ.get('SERVEIT_PREPROVISIONED_NAMESPACE', '').lower() != 'true':
                    # Try to copy from istio-system
                    r2 = self.kubectl.run(
                        ["get", "secret", "rhaii-pull-secret", "-n", "istio-system", "-o", "json"], check=False
                    )
                    if r2.returncode == 0 and r2.stdout.strip():
                        import json as _json

                        secret = _json.loads(r2.stdout)
                        secret["metadata"] = {"name": "rhaii-pull-secret", "namespace": self.namespace}
                        self.kubectl.run(["apply", "-f", "-"], input_data=_json.dumps(secret), check=False)
                        log("   ✓ Copied pull secret from istio-system")
            except Exception:
                pass

            log(f"🔍 Checking prerequisite infrastructure for {architecture} architecture...")

            # Architecture-specific names and config
            arch_config = {
                "aggregated": {
                    "gaie_name": "gaie-aggregated-epp",
                    "gaie_pool_name": "gaie-aggregated",
                    "gaie_guide_label": "serveit-aggregated",
                    "config_file": "aggregated-config.yaml",
                    "gateway_name": "infra-aggregated-inference-gateway",
                },
                "ep": {
                    "gaie_name": "gaie-ep-epp",
                    "gaie_pool_name": "gaie-ep",
                    "gaie_guide_label": "serveit-ep",
                    "config_file": "ep-config.yaml",
                    "gateway_name": "infra-ep-inference-gateway",
                },
                "pd": {
                    "gaie_name": "gaie-pd-epp",
                    "gaie_pool_name": "gaie-pd",
                    "gaie_guide_label": "serveit-pd",
                    "config_file": "pd-config.yaml",
                    "gateway_name": "infra-pd-inference-gateway",
                },
            }

            if architecture not in arch_config:
                log(f"❌ Unknown architecture: {architecture}. Must be aggregated, ep, or pd")
                return False

            config = arch_config[architecture]
            if not self._reconcile_epp_images(architecture, log):
                return False

            log(f"📦 Deploying prerequisite infrastructure for {architecture} architecture...")

            # Resolve EPP plugin weights from preset
            epp = epp_config or {}
            try:
                log(f"   EPP config for render: preset={epp.get('preset')!r} "
                    f"exploration={epp.get('explorationProbability')!r} "
                    f"raw_yaml={bool(epp.get('raw_yaml'))}")
            except Exception:
                pass
            epp_preset = (
                epp.get("preset") or optimizer_config.epp_preset
                if optimizer_config and hasattr(optimizer_config, "epp_preset")
                else epp.get("preset", "balanced")
            )
            epp_presets = {
                "balanced": {
                    "prefix_cache_weight": 2.0,
                    "queue_weight": 1.0,
                    "kv_cache_enabled": False,
                    "active_request_enabled": False,
                    "decode_prefix_cache_weight": 2.0,
                    "decode_queue_weight": 1.0,
                    "slo_enabled": False,
                    "slo_weight": 0,
                },
                "cache_optimized": {
                    "prefix_cache_weight": 5.0,
                    "queue_weight": 1.0,
                    "kv_cache_enabled": True,
                    "kv_cache_weight": 1.0,
                    "active_request_enabled": True,
                    "active_request_weight": 1.0,
                    "decode_prefix_cache_weight": 2.0,
                    "decode_queue_weight": 1.0,
                    "slo_enabled": False,
                    "slo_weight": 0,
                },
                "queue_balanced": {
                    "prefix_cache_weight": 1.0,
                    "queue_weight": 3.0,
                    "kv_cache_enabled": True,
                    "kv_cache_weight": 1.0,
                    "active_request_enabled": True,
                    "active_request_weight": 3.0,
                    "decode_prefix_cache_weight": 1.0,
                    "decode_queue_weight": 3.0,
                    "slo_enabled": False,
                    "slo_weight": 0,
                },
                "latency_aware": {
                    "prefix_cache_weight": 2.0,
                    "queue_weight": 1.0,
                    "kv_cache_enabled": False,
                    "active_request_enabled": False,
                    "decode_prefix_cache_weight": 2.0,
                    "decode_queue_weight": 1.0,
                    "slo_enabled": True,
                    "slo_weight": 3.0,
                },
            }
            plugins = epp.get("plugins") or epp
            if epp_preset == "auto" and optimizer_config:
                # Workload-aware auto derivation: compute weights from the
                # user's actual workload inputs (ISL, OSL, cache %, mode,
                # groups, concurrency, turns, corpus, LoRA, SLA)
                auto_w = self._derive_auto_epp_weights(optimizer_config, log)
                # Persist on config so Smart EPP (Step 9) uses these as baseline
                try:
                    optimizer_config.epp_auto_weights = auto_w
                except Exception:
                    pass
                epp_weights = auto_w
            elif epp_preset == "custom" and (
                epp.get("plugins") or epp.get("prefix_cache") or epp.get("active_request")
            ):
                epp_weights = {
                    "prefix_cache_weight": plugins.get("prefix_cache", {}).get("weight", 3.0)
                    if plugins.get("prefix_cache", {}).get("enabled", True)
                    else 0,
                    "kv_cache_weight": plugins.get("kv_cache", {}).get("weight", 2.0)
                    if plugins.get("kv_cache", {}).get("enabled", True)
                    else 0,
                    "kv_cache_enabled": bool(plugins.get("kv_cache", {}).get("enabled", True))
                    and float(plugins.get("kv_cache", {}).get("weight", 0) or 0) > 0,
                    "queue_weight": plugins.get("queue", {}).get("weight", 2.0)
                    if plugins.get("queue", {}).get("enabled", True)
                    else 0,
                    "slo_enabled": plugins.get("slo", {}).get("enabled", False),
                    "slo_weight": plugins.get("slo", {}).get("weight", 3.0)
                    if plugins.get("slo", {}).get("enabled", False)
                    else 0,
                    "precise_prefix_cache_enabled": plugins.get("precise_prefix_cache", {}).get("enabled", False),
                    "precise_prefix_cache_weight": plugins.get("precise_prefix_cache", {}).get("weight", 3.0)
                    if plugins.get("precise_prefix_cache", {}).get("enabled", False)
                    else 0,
                    "active_request_enabled": plugins.get("active_request", {}).get("enabled", False),
                    "active_request_weight": plugins.get("active_request", {}).get("weight", 2.0)
                    if plugins.get("active_request", {}).get("enabled", False)
                    else 0,
                    "no_hit_lru_enabled": plugins.get("no_hit_lru", {}).get("enabled", False),
                    "no_hit_lru_weight": plugins.get("no_hit_lru", {}).get("weight", 1.0)
                    if plugins.get("no_hit_lru", {}).get("enabled", False)
                    else 0,
                    "session_aware_enabled": plugins.get("session_aware", {}).get("enabled", False),
                    "session_aware_weight": plugins.get("session_aware", {}).get("weight", 2.0)
                    if plugins.get("session_aware", {}).get("enabled", False)
                    else 0,
                    "session_affinity_mode": plugins.get("session_aware", {}).get("mode", "filter"),
                    "header_label_affinity_enabled": plugins.get("header_label_affinity", {}).get("enabled", False),
                    "header_label_affinity_weight": plugins.get("header_label_affinity", {}).get("weight", 3.0)
                    if plugins.get("header_label_affinity", {}).get("enabled", False)
                    else 0,
                    "lora_affinity_enabled": plugins.get("lora_affinity", {}).get("enabled", False),
                    "lora_affinity_weight": plugins.get("lora_affinity", {}).get("weight", 3.0)
                    if plugins.get("lora_affinity", {}).get("enabled", False)
                    else 0,
                    "load_aware_enabled": plugins.get("load_aware", {}).get("enabled", False),
                    "load_aware_weight": plugins.get("load_aware", {}).get("weight", 1.0)
                    if plugins.get("load_aware", {}).get("enabled", False)
                    else 0,
                    "token_load_enabled": plugins.get("token_load", {}).get("enabled", False),
                    "token_load_weight": plugins.get("token_load", {}).get("weight")
                    if plugins.get("token_load", {}).get("enabled", False)
                    else 0,
                }
            else:
                epp_weights = epp_presets.get(epp_preset, epp_presets["balanced"])
                epp_weights.setdefault("precise_prefix_cache_enabled", False)
                epp_weights.setdefault("precise_prefix_cache_weight", 0)
                epp_weights.setdefault("active_request_enabled", False)
                epp_weights.setdefault("active_request_weight", 0)
                epp_weights.setdefault("no_hit_lru_enabled", False)
                epp_weights.setdefault("no_hit_lru_weight", 0)
                epp_weights.setdefault("session_aware_enabled", False)
                epp_weights.setdefault("session_aware_weight", 0)
                epp_weights.setdefault("header_label_affinity_enabled", False)
                epp_weights.setdefault("header_label_affinity_weight", 0)
                epp_weights.setdefault("lora_affinity_enabled", False)
                epp_weights.setdefault("lora_affinity_weight", 0)
                epp_weights.setdefault("load_aware_enabled", False)
                epp_weights.setdefault("load_aware_weight", 0)
                epp_weights.setdefault("token_load_enabled", False)
                epp_weights.setdefault("token_load_weight", 0)

            # Check if user wants llm-d default EPP (no custom config)
            epp_use_defaults = not epp.get("preset") or epp.get("preset") == "default"

            # Template parameters
            data_parallel_size = ((getattr(optimizer_config, "data_parallel_size", None)
                                  or getattr(optimizer_config, "data_parallelism", 1) or 1)
                                  if optimizer_config else 1)

            # Affinity-filter calibration for the 3.6 default template:
            # stored measurement (or computed estimate) + workload-derived
            # penalty, so renders match the runner's post-deploy patch and
            # cycles don't spuriously restart the EPP.
            epp_peak = epp_penalty = None
            try:
                from core.epp_calibration import (
                    get_stored_calibration, derive_max_ttft_penalty_ms, estimate_peak_prefill,
                )
                _model = getattr(optimizer_config, "model_name", "") or ""
                _cr = getattr(optimizer_config, "cluster_resources", None) or {}
                if not isinstance(_cr, dict):
                    _cr = {}
                _gpu = _cr.get("gpu_model") or getattr(optimizer_config, "gpu_model", None) or ""
                _gpu_type = (_cr.get("gpu_type")
                             or getattr(optimizer_config, "gpu_type", None) or "")
                _tp = getattr(optimizer_config, "tensor_parallelism", 1) or 1
                _db = "/mnt/storage/serveit.db"
                _cal_on = bool(getattr(optimizer_config, "epp_calibrate_affinity", False))
                # Simulation never consumes a real-GPU measurement: it uses a
                # sim-derived row if one exists, otherwise the estimate. This
                # keeps hardware noise out of BLIS runs (see Step 2 plan).
                _is_blis = bool(getattr(optimizer_config, "use_blis", False))
                _stored = get_stored_calibration(_db, _model, _gpu, _tp,
                                                 gpu_type=_gpu_type,
                                                 exclude_real=_is_blis)
                # Calibration ON  -> use the stored measurement for this
                #                    (model, gpu, tp), else the estimate.
                #                    BLIS never accepts source='real'.
                # Calibration OFF -> estimate only (never the stored value)
                # Real runs overwrite with a fresh measurement after deploy.
                if _stored and _cal_on:
                    epp_peak = _stored["peak_prefill_throughput"]
                    msg = (f"   📐 EPP affinity: stored calibration {epp_peak} tok/s "
                           f"({_stored.get('source', 'real')}, "
                           f"{str(_stored.get('calibrated_at', ''))[:16]})")
                    if log_callback:
                        log_callback(msg)
                    logger.info(msg)
                else:
                    # No stored value: ALWAYS inject the computed estimate.
                    # The previous code injected nothing when calibration was
                    # enabled, so soaks ran the filter's built-in defaults
                    # (15928 tok/s / 18000 ms, tuned for Qwen-32B on 2xH100).
                    # The real runner still overwrites this with a measured
                    # value after deploy when calibration is on.
                    epp_peak = estimate_peak_prefill(_gpu, _tp, {})
                    if epp_peak:
                        _why = ("calibration off" if not _cal_on
                                else "BLIS never uses real calibration"
                                if _is_blis
                                else "no stored calibration")
                        msg = (f"   📐 EPP affinity: {_why} — "
                               f"injecting estimate {epp_peak} tok/s")
                        if log_callback:
                            log_callback(msg)
                        logger.info(msg)
                if epp_peak:
                    _isl = getattr(optimizer_config, "isl", 0) or 0
                    _isl_source = "configured ISL"
                    if getattr(optimizer_config, "dataset_source_mode", "") == "wekatrace":
                        # Trace replay has no single ISL. Derive the stickiness
                        # threshold from the trace's own p90 input length and
                        # the (estimated or stored) peak prefill rate.
                        from core.wekatrace_stats import effective_isl
                        _isl, _isl_source = effective_isl(optimizer_config)
                    epp_penalty = derive_max_ttft_penalty_ms(_isl, epp_peak)
                    # When calibration is enabled and we only have the estimate,
                    # let the runner replace both peak and penalty after it
                    # measures the real prefill rate.
                    if _cal_on and not _stored:
                        try:
                            optimizer_config._epp_peak_provisional = True
                        except Exception:
                            pass
                    if log_callback:
                        log_callback(f"   📐 EPP affinity: penalty {epp_penalty} ms "
                                     f"from {_isl_source} ({_isl} tokens) at {epp_peak} tok/s")
            except Exception:
                pass

            epp_affinity_params = ""
            if epp_peak and epp_penalty:
                epp_affinity_params = (
                    "        parameters:\n"
                    f"          peakPrefillThroughput: {epp_peak}\n"
                    f"          maxTTFTPenaltyMs: {epp_penalty}\n"
                )
                # explorationProbability is NOT implied by calibration.
                # It was hardcoded to 0.10 here (and in the runner), quietly
                # making the router ignore affinity for 10% of requests.
                # Pass it explicitly in the EPP config to opt in.
                _explore = float((epp or {}).get("explorationProbability") or 0)
                if _explore > 0:
                    epp_affinity_params += f"          explorationProbability: {_explore}\n"
            context = {
                "namespace": self.namespace,
                "architecture": architecture,
                "data_parallel_size": data_parallel_size,
                "epp_affinity_params": epp_affinity_params,
                "gaie_name": config["gaie_name"],
                "gaie_pool_name": config["gaie_pool_name"],
                "gaie_guide_label": config.get("gaie_guide_label", "serveit-aggregated"),
                "config_file": "default-plugins.yaml" if epp_use_defaults else config["config_file"],
                "gaie_replicas": 1,
                "gaie_image": self.scheduler_image or _DEFAULT_EPP_IMAGE,
                "epp_v011_plus": is_epp_v011_plus(self.scheduler_image or _DEFAULT_EPP_IMAGE),
                "gateway_name": config["gateway_name"],
                "gateway_class": self.gateway_class,
                "prefix_cache_weight": epp_weights.get("prefix_cache_weight", 2.0),
                "kv_cache_enabled": epp_weights.get("kv_cache_enabled", False),
                "kv_cache_weight": epp_weights.get("kv_cache_weight", 2.0),
                "queue_weight": epp_weights.get("queue_weight", 1.0),
                "slo_enabled": epp_weights.get("slo_enabled", False),
                "slo_weight": epp_weights.get("slo_weight", 3.0),
                "precise_prefix_cache_enabled": epp_weights.get("precise_prefix_cache_enabled", False),
                "precise_prefix_cache_weight": epp_weights.get("precise_prefix_cache_weight", 3.0),
                "active_request_enabled": epp_weights.get("active_request_enabled", False),
                "active_request_weight": epp_weights.get("active_request_weight", 2.0),
                "decode_prefix_cache_weight": epp_weights.get("decode_prefix_cache_weight", 2.0),
                "decode_queue_weight": epp_weights.get("decode_queue_weight", 1.0),
                "decode_active_request_weight": epp_weights.get("decode_active_request_weight", 2.0),
                "no_hit_lru_enabled": epp_weights.get("no_hit_lru_enabled", False),
                "no_hit_lru_weight": epp_weights.get("no_hit_lru_weight", 1.0),
                "session_aware_enabled": epp_weights.get("session_aware_enabled", False),
                "session_aware_weight": epp_weights.get("session_aware_weight", 2.0),
                "session_affinity_mode": epp_weights.get("session_affinity_mode", "filter"),
                "lora_affinity_enabled": epp_weights.get("lora_affinity_enabled", False),
                "lora_affinity_weight": epp_weights.get("lora_affinity_weight", 3.0),
                "header_label_affinity_enabled": epp_weights.get("header_label_affinity_enabled", False),
                "header_label_affinity_weight": epp_weights.get("header_label_affinity_weight", 3.0),
                "header_label_name": "x-llm-d-adapter",
                "load_aware_enabled": epp_weights.get("load_aware_enabled", False),
                "load_aware_weight": epp_weights.get("load_aware_weight", 1.0),
                "token_load_enabled": epp_weights.get("token_load_enabled", False),
                "token_load_weight": epp_weights.get("token_load_weight"),
                "max_prefix_blocks": epp.get("maxPrefixBlocksToMatch", 256),
                "epp_log_verbosity": int(epp.get("logVerbosity", 1) or 1),
                # vLLM's lora_requests_info series leak makes /metrics slow
                # under LoRA traffic; the EPP's 2s default staleness threshold
                # then drops healthy pods from the candidate pool and breaks
                # session-affinity routing. 30s tolerates slow scrapes while
                # still excluding genuinely dead pods.
                "epp_metrics_staleness_threshold": epp.get("metricsStalenessThreshold", "30s"),
                "lru_capacity": epp.get("lruCapacityPerServer", 4000000),
                "non_cached_tokens": epp.get("nonCachedTokens", 16),
                "prefix_cache_affinity_enabled": epp.get("prefixCacheAffinityEnabled", False),
                "peak_prefill_throughput": epp.get("peakPrefillThroughput", 9866),
                "epp_affinity_exploration": epp.get("explorationProbability", 0),
                "epp_affinity_max_penalty": epp.get("maxTTFTPenaltyMs", 0),
                "epp_affinity_threshold": epp.get("affinityThreshold", 0),
                "prefix_cache_auto_tune": str(epp.get("prefixCacheAutoTune", False)).lower(),
                "use_prefix_based_decider": epp.get("usePrefixBasedDecider", True),
            }

            # Exact raw and structured tuner configs must both reach the main
            # configmap render; a legacy render would overwrite tuned pickers.
            _raw_yaml = (epp.get("raw_yaml") or "").strip()
            if (_raw_yaml or epp.get('spec')) and not epp_use_defaults:
                _raw_ctx = self.build_epp_template_context(
                    architecture, epp,
                    scheduler_image=self.scheduler_image,
                    namespace=self.namespace,
                )
                if _raw_ctx:
                    # Merge: raw context provides spec_mode/spec_body_yaml;
                    # keep non-configmap keys (gaie_image, gateway, etc.)
                    for k, v in _raw_ctx.items():
                        if k not in ("namespace",):  # namespace already set
                            context[k] = v

            # A benchmark handoff carries a digest of the exact UTF-8 router
            # document. YAML block rendering normalizes newlines and headers;
            # encode it as a JSON string instead so Kubernetes stores exact bytes.
            exact_router = getattr(optimizer_config, "exact_router_content", None)
            if exact_router is not None:
                import json as _json
                context["exact_router_json"] = _json.dumps(exact_router, ensure_ascii=True)

            # Label namespace for DRA webhook (if DRA is in use)
            if os.environ.get('SERVEIT_PREPROVISIONED_NAMESPACE', '').lower() != 'true':
                self.kubectl.run(
                    ["label", "namespace", self.namespace, "dra.llm-d.io/webhook-enabled=true", "--overwrite"],
                    check=False,
                )

            # Create modelserver ServiceAccount + RBAC (used by LWS test pods)
            self._ensure_modelserver_rbac(log)

            # Create PodMonitor for vLLM metrics scraping
            self._ensure_pod_monitor(log)

            # Deploy RDMA discovery ConfigMap (used by vLLM pods for InfiniBand HCA detection)
            self._ensure_rdma_discovery(context, log)

            # Create network resources (NADs/SriovNetworks) based on user's network selection
            if optimizer_config:
                self._ensure_network_resources(optimizer_config, log)

            # Create per-node NFS PVCs (skip for hostPath/local disk). Runs
            # when per-node storage is chosen OR when node_nfs_pvcs is
            # already populated (cluster-capability discovery fills it even
            # when per_node_storage is off) — the inference and workload
            # pods mount these PVCs unconditionally once listed, and on a
            # fresh namespace they'd Pending-fail forever if not created.
            if (
                optimizer_config
                and not getattr(optimizer_config, "local_disk_path", None)
                and (
                    getattr(optimizer_config, "per_node_storage", False)
                    or getattr(optimizer_config, "node_nfs_pvcs", None)
                )
            ):
                node_nfs_pvcs = self._ensure_per_node_pvcs(optimizer_config, log)
                if node_nfs_pvcs:
                    optimizer_config.node_nfs_pvcs = node_nfs_pvcs
                else:
                    # Fail closed: pods mount whatever is listed in
                    # node_nfs_pvcs — never reference PVCs that don't exist.
                    # Degrade to the shared-cache path and say so.
                    if (getattr(optimizer_config, "per_node_storage", False)
                            or getattr(optimizer_config, "node_nfs_pvcs", None)):
                        log("   ⚠️ Per-node storage could not be provisioned — "
                            "workload pods will use the shared model cache instead")
                    optimizer_config.node_nfs_pvcs = []
                    optimizer_config.per_node_storage = False

            # Deploy in order (RBAC -> ConfigMap -> Service -> Deployment -> InferencePool -> Gateway)
            configmap_template = f"prereq/gaie-configmap-{architecture}.yaml.j2"

            resources = [
                ("ServiceAccount", "prereq/gaie-serviceaccount.yaml.j2"),
                ("Role", "prereq/gaie-role.yaml.j2"),
                ("RoleBinding", "prereq/gaie-rolebinding.yaml.j2"),
                ("ClusterRole", "prereq/gaie-clusterrole.yaml.j2"),
                ("ClusterRoleBinding", "prereq/gaie-clusterrolebinding.yaml.j2"),
            ]
            if os.environ.get('SERVEIT_PREPROVISIONED_NAMESPACE', '').lower() == 'true':
                resources = [entry for entry in resources if entry[0] not in ('ClusterRole', 'ClusterRoleBinding')]
            if epp_use_defaults and exact_router is None:
                # Pick the upstream default matching the EPP version.
                # Numeric comparison — the old string compare misclassified
                # v0.10/v0.11 ("v0.11.0" < "v0.9" is true lexicographically).
                #   >= v0.11  → RHAIIS 3.6 defaults (dataproducer architecture:
                #              approx-prefix-cache-producer, inflight-load-
                #              producer, prefix-cache-affinity-filter,
                #              token-load-scorer)
                #   v0.9-v0.10 → RHAIIS 3.5 defaults (queue-scorer,
                #              kv-cache-utilization-scorer, prefix-cache-
                #              scorer, max-score-picker @ 2/2/3)
                #   < v0.9    → legacy single-profile default
                import re as _re

                def _ver_key(tag):
                    return tuple(int(x) for x in _re.findall(r"\d+", tag))

                sched_img = self.scheduler_image or ""
                sched_tag = sched_img.split(":")[-1] if ":" in sched_img else "v0.11.0"
                # User-selected era overrides the image-derived choice
                # ('auto' / None → match the EPP image version)
                _requested = (getattr(optimizer_config, "epp_default_version", None) or "auto").strip().lstrip("v")
                _vk = _ver_key(sched_tag)
                if _requested in ("3.6",):
                    suffix, era = "-3.6", "RHAIIS 3.6 (user-selected)"
                elif _requested in ("3.5",):
                    suffix, era = "-3.5", "RHAIIS 3.5 (user-selected)"
                elif _vk >= (0, 11):
                    suffix, era = "-3.6", "RHAIIS 3.6"
                elif _vk >= (0, 9):
                    suffix, era = "-3.5", "RHAIIS 3.5"
                else:
                    suffix, era = "", "legacy"
                ver_label = f"{sched_tag} ({era} defaults)"
                if architecture in ("pd", "ep"):
                    resources.append(("ConfigMap", f"prereq/gaie-configmap-default-pd{suffix}.yaml.j2"))
                    log(f"   Using llm-d {ver_label} default PD EPP configuration")
                else:
                    resources.append(("ConfigMap", f"prereq/gaie-configmap-default{suffix}.yaml.j2"))
                    log(f"   Using llm-d {ver_label} default EPP configuration")
            else:
                resources.append(("ConfigMap", configmap_template))
            resources += [
                ("Service", "prereq/gaie-service.yaml.j2"),
                ("Deployment", "prereq/gaie-deployment.yaml.j2"),
                ("InferencePool", "prereq/gaie-inferencepool.yaml.j2"),
                ("Gateway", "prereq/gateway.yaml.j2"),
                ("HTTPRoute", "prereq/httproute.yaml.j2"),
                ("DestinationRule", "prereq/gaie-destinationrule.yaml.j2"),
            ]

            for resource_type, template_path in resources:
                resource_name = (
                    context["gaie_name"]
                    if "gaie" in template_path
                    else context.get("gateway_name", "infra-pd-inference-gateway")
                )

                # Always apply Deployment, ConfigMap, and InferencePool so image/config/targetPorts
                # changes take effect across version upgrades. Skip-if-exists only for immutable resources.
                if resource_type not in ("Deployment", "ConfigMap", "InferencePool"):
                    check_cmd = None
                    if resource_type in ["ServiceAccount", "Role", "RoleBinding", "Service"]:
                        check_cmd = ["get", resource_type.lower(), resource_name, "-n", self.namespace]
                    elif resource_type in ["ClusterRole", "ClusterRoleBinding"]:
                        check_cmd = ["get", resource_type.lower(), f"{context['gaie_pool_name']}-{self.namespace}-epp"]
                    elif resource_type == "InferencePool":
                        check_cmd = ["get", "inferencepool", context["gaie_pool_name"], "-n", self.namespace]
                    elif resource_type == "Gateway":
                        check_cmd = ["get", "gateway", resource_name, "-n", self.namespace]
                    elif resource_type == "HTTPRoute":
                        check_cmd = ["get", "httproute", f"llm-d-{architecture}", "-n", self.namespace]
                    elif resource_type == "DestinationRule":
                        check_cmd = ["get", "destinationrule", context["gaie_name"], "-n", self.namespace]
                    if check_cmd:
                        result = self.kubectl.run(check_cmd, check=False)
                        if result.returncode == 0:
                            log(f"   ✓ {resource_type} already exists")
                            # Capture the live EPP ConfigMap: BLIS needs the
                            # config actually deployed, and skipping the render
                            # left last_epp_configmap_yaml unset (simulator then
                            # ran the router's built-in defaults).
                            if resource_type == "ConfigMap" and "gaie" in template_path:
                                _r = self.kubectl.run(
                                    ["get", "configmap", context["gaie_name"],
                                     "-n", self.namespace, "-o", "yaml"], check=False)
                                if _r.returncode == 0 and _r.stdout:
                                    self.last_epp_configmap_yaml = _r.stdout
                            continue

                # Render template
                log(f"   Applying {resource_type}...")
                manifest = self.template_mgr.render_template(template_path, **context)
                if not (manifest or "").strip():
                    # Never apply an empty manifest, and never substitute an
                    # older schema: the EPP image rejects plugin types from
                    # previous releases (e.g. disagg-headers-handler), which
                    # crash-loops the deployed EPP.
                    log(f"   ❌ {resource_type} template {template_path} is empty — aborting")
                    return False

                # The EPP loads its config ONCE at startup — a configmap
                # update alone is never picked up by the running pods.
                # Compare BEFORE applying: the live configmap still holds
                # the previous config at this point. (Comparing after the
                # apply always matched and the restart never fired, so the
                # EPP silently kept running stale configs across runs.)
                # Only restart when the config actually CHANGED — an
                # unconditional restart on resume breaks pod recycling:
                # the EPP goes down, pool registration times out, and
                # the runner falls back to a full redeploy even though
                # the vLLM pods were up and serving.
                config_changed = None
                previous_yaml = None
                self._config_rollback_yaml = None
                if resource_type == "ConfigMap" and "gaie" in template_path:
                    # Capture the actually-rendered configmap so tests archive
                    # what was deployed (not a legacy stub) and the report can
                    # show real deployed weights.
                    self.last_epp_configmap_yaml = manifest
                    config_changed = self._epp_configmap_changed(context["gaie_name"], manifest)
                    # Save the pre-apply configmap so a failed restart can revert.
                    _prev = self.kubectl.run(["get", "configmap", context["gaie_name"], "-n", self.namespace,
                                              "-o", "yaml"], check=False)
                    if _prev.returncode == 0 and _prev.stdout.strip():
                        previous_yaml = _prev.stdout
                        # Only allow rollback when the config actually changed —
                        # an unrelated GAIE readiness failure should not revert a valid config.
                        if config_changed:
                            self._config_rollback_yaml = previous_yaml

                # Apply manifest
                result = self.kubectl.run(["apply", "-f", "-", "-n", self.namespace], input_data=manifest)

                if result.returncode != 0:
                    log(f"❌ Failed to create {resource_type}: {result.stderr}")
                    return False

                log(f"   ✅ {resource_type} created")

                if config_changed is not None:
                    if config_changed:
                        # If the deployment doesn't exist yet (first install), restart is a no-op.
                        # Distinguish NotFound (legit skip) from any other kubectl failure (fail closed).
                        _deploy_check = self.kubectl.run(
                            ["get", "deployment", context["gaie_name"], "-n", self.namespace,
                             "-o", "name", "--ignore-not-found=true"],
                            check=False,
                        )
                        if _deploy_check.returncode != 0:
                            log(f"   ⚠️  Could not verify GAIE deployment existence: {_deploy_check.stderr}")
                            if previous_yaml:
                                self._revert_epp_configmap(context["gaie_name"], previous_yaml, log_callback)
                            return False
                        deployment_exists = bool((_deploy_check.stdout or '').strip())
                        if not deployment_exists:
                            log("   ⏭️  EPP config applied — deployment will pick it up on first creation")
                        else:
                            r_restart = self.kubectl.run(
                                ["rollout", "restart", "deployment", context["gaie_name"], "-n", self.namespace],
                                check=False,
                            )
                            if r_restart.returncode == 0:
                                log("   🔄 EPP config changed — restarting to load new config")
                            else:
                                log(f"   ⚠️  EPP restart failed: {r_restart.stderr}")
                                if previous_yaml:
                                    self._revert_epp_configmap(context["gaie_name"], previous_yaml, log_callback)
                                return False
                    else:
                        log("   ✅ EPP config unchanged — skipping restart (pod recycling preserved)")

            log("")
            log("⏳ Waiting for GAIE deployment to be ready...")

            # Wait for GAIE deployment
            ready = self._wait_for_deployment_ready(context["gaie_name"], timeout=300, log_callback=log)
            if not ready:
                log("❌ GAIE deployment did not become ready")
                rollback_yaml = getattr(self, '_config_rollback_yaml', None)
                if rollback_yaml:
                    self._revert_epp_configmap(context["gaie_name"], rollback_yaml, log_callback)
                return False

            # Wait for Gateway deployment
            # The gateway controller creates a deployment named {gateway_name}-{class}
            # Try the configured class first, then scan for any matching deployment
            gateway_base = config["gateway_name"]
            gateway_deployment = None
            for suffix in [self.gateway_class, "istio", "data-science-gateway-class"]:
                r = self.kubectl.run(
                    ["get", "deployment", f"{gateway_base}-{suffix}", "-n", self.namespace], check=False
                )
                if r.returncode == 0:
                    gateway_deployment = f"{gateway_base}-{suffix}"
                    break

            if gateway_deployment:
                log(f"⏳ Waiting for Gateway deployment ({gateway_deployment}) to be ready...")
                ready = self._wait_for_deployment_ready(gateway_deployment, timeout=300, log_callback=log)
                if not ready:
                    log("❌ Gateway deployment did not become ready")
                    rollback_yaml = getattr(self, '_config_rollback_yaml', None)
                    if rollback_yaml:
                        self._revert_epp_configmap(context["gaie_name"], rollback_yaml, log_callback)
                    return False
            else:
                log("✅ Gateway deployment not found in namespace — managed externally")

            # Custom configs with the affinity filter render through spec_mode
            # (the user's exact composition). The legacy template above
            # always adds prefix-cache-scorer and queue-scorer; overwrite
            # AFTER the loop applies it so the correct config wins.
            # Post-deploy EPP config update: only needed when the main
            # loop did NOT already render the correct config (i.e., custom
            # + affinity-filter configs that don't carry raw_yaml). Raw-yaml
            # configs are handled in the main loop's context above.
            _epp_cfg_for_spec = epp_config or {}
            if not _epp_cfg_for_spec.get("raw_yaml") and not _epp_cfg_for_spec.get("spec") and (
                _epp_cfg_for_spec.get("preset") == "custom"
                and _epp_cfg_for_spec.get("prefixCacheAffinityEnabled")
            ):
                # Stop quiesce: never mutate EPP after Stop — the pending update is not a failure
                try:
                    from web.realtime import state as _ws2, state_lock as _wl2  # type: ignore
                    with _wl2:
                        if _ws2.get('_stop_requested'):
                            log("ℹ️  Stop requested — skipping spec-mode EPP update")
                            self._config_rollback_yaml = None
                            return True
                except Exception:
                    pass
                if not self.update_epp_config(
                        architecture,
                        _epp_cfg_for_spec,
                        log_callback=log,
                    ):
                    log("❌ EPP spec-mode configmap update failed")
                    rollback_yaml = getattr(self, '_config_rollback_yaml', None)
                    if rollback_yaml:
                        self._revert_epp_configmap(context["gaie_name"], rollback_yaml, log_callback)
                    return False

            self._config_rollback_yaml = None
            log("✅ All prerequisite infrastructure deployed and ready")
            return True

        except Exception as e:
            import traceback

            tb = traceback.format_exc()
            log(f"❌ Failed to deploy prerequisites: {str(e)}")
            for line in tb.strip().splitlines():
                log(f"   {line}")
            self._config_rollback_yaml = None
            return False
        finally:
            self._config_rollback_yaml = None

    @staticmethod
    def build_epp_template_context(
        architecture: str, epp_config: dict, scheduler_image: str = None, namespace: str = None
    ) -> Optional[dict]:
        """Build the template context for an EPP configmap render.

        Spec-driven configs (``epp_config['spec']``, set by the EPP tuner)
        render through spec_mode with the full plugin/profile structure the
        spec defines. Everything else maps the flat legacy plugin dict onto
        the template variables. Shared by update_epp_config and the test
        manifest archiver so both render byte-identical configmaps.
        """
        arch_config = {
            "aggregated": {"gaie_name": "gaie-aggregated-epp", "config_file": "aggregated-config.yaml"},
            "pd": {"gaie_name": "gaie-pd-epp", "config_file": "pd-config.yaml"},
            "ep": {"gaie_name": "gaie-ep-epp", "config_file": "ep-config.yaml"},
        }
        if architecture not in arch_config:
            return None
        config = arch_config[architecture]
        epp = epp_config or {}

        # Raw-YAML passthrough: the user's exact EndpointPickerConfig,
        # rendered verbatim (indent 4 for the configmap data block). Takes
        # precedence over presets and the spec system — used when the
        # target config doesn't fit the spec assumptions (e.g. no profile
        # handler or picker).
        raw_yaml = (epp.get("raw_yaml") or "").strip()
        if raw_yaml:
            # The ConfigMap template already emits the document header
            # (apiVersion/kind). A raw EndpointPickerConfig carries its own,
            # and pasting both produced a YAML document with duplicate keys.
            _lines = [l for l in raw_yaml.split("\n")
                      if not (l.startswith("apiVersion:") or l.startswith("kind:"))]
            raw_yaml = "\n".join(_lines).lstrip()
            body = "\n".join("    " + l if l.strip() else l for l in raw_yaml.split("\n"))
            return {
                "namespace": namespace or "",
                "gaie_name": config["gaie_name"],
                "config_file": config["config_file"],
                "epp_v011_plus": True,
                "spec_mode": True,
                "spec_body_yaml": body,
            }
        epp_preset = epp.get("preset", "balanced")
        spec_dict = epp.get("spec")
        # Custom configs with the affinity filter go through spec_mode so
        # the rendered configmap matches the user's composition exactly —
        # the legacy template hardcodes prefix-cache-scorer and
        # queue-scorer which the user may not have included
        if not spec_dict and epp_preset == "custom" and epp.get("prefixCacheAffinityEnabled"):
            from core.optimizer.epp_search import spec_from_custom_config

            spec_dict = spec_from_custom_config(epp, "aggregated")
            if spec_dict:
                spec_dict = spec_dict.to_dict()
        if spec_dict:
            from core.optimizer.epp_search import EPPSpec, render_spec_body

            spec = EPPSpec.from_dict(spec_dict)
            if spec.arch != architecture:
                spec = spec.copy(arch=architecture)
            return {
                "namespace": namespace or "",
                "gaie_name": config["gaie_name"],
                "config_file": config["config_file"],
                "epp_v011_plus": is_epp_v011_plus(scheduler_image or ""),
                "spec_mode": True,
                "spec_body_yaml": render_spec_body(spec, epp_v011_plus=is_epp_v011_plus(scheduler_image or "")),
            }

        epp_presets = {
            "balanced": {
                "prefix_cache_weight": 2.0,
                "queue_weight": 1.0,
                "kv_cache_enabled": False,
                "active_request_enabled": False,
                "decode_prefix_cache_weight": 2.0,
                "decode_queue_weight": 1.0,
                "slo_enabled": False,
                "slo_weight": 0,
            },
            "cache_optimized": {
                "prefix_cache_weight": 5.0,
                "queue_weight": 1.0,
                "kv_cache_enabled": True,
                "kv_cache_weight": 1.0,
                "active_request_enabled": True,
                "active_request_weight": 1.0,
                "decode_prefix_cache_weight": 2.0,
                "decode_queue_weight": 1.0,
                "slo_enabled": False,
                "slo_weight": 0,
            },
            "queue_balanced": {
                "prefix_cache_weight": 1.0,
                "queue_weight": 3.0,
                "kv_cache_enabled": True,
                "kv_cache_weight": 1.0,
                "active_request_enabled": True,
                "active_request_weight": 3.0,
                "decode_prefix_cache_weight": 1.0,
                "decode_queue_weight": 3.0,
                "slo_enabled": False,
                "slo_weight": 0,
            },
            "latency_aware": {
                "prefix_cache_weight": 2.0,
                "queue_weight": 1.0,
                "kv_cache_enabled": False,
                "active_request_enabled": False,
                "decode_prefix_cache_weight": 2.0,
                "decode_queue_weight": 1.0,
                "slo_enabled": True,
                "slo_weight": 3.0,
            },
        }
        if epp_preset == "custom" and epp.get("plugins"):
            plugins = epp["plugins"]
            epp_weights = {
                "prefix_cache_weight": plugins.get("prefix_cache", {}).get("weight", 3.0)
                if plugins.get("prefix_cache", {}).get("enabled", True)
                else 0,
                "kv_cache_weight": plugins.get("kv_cache", {}).get("weight", 2.0)
                if plugins.get("kv_cache", {}).get("enabled", True)
                else 0,
                "kv_cache_enabled": bool(plugins.get("kv_cache", {}).get("enabled", True))
                and float(plugins.get("kv_cache", {}).get("weight", 0) or 0) > 0,
                "queue_weight": plugins.get("queue", {}).get("weight", 2.0)
                if plugins.get("queue", {}).get("enabled", True)
                else 0,
                "slo_enabled": plugins.get("slo", {}).get("enabled", False),
                "precise_prefix_cache_enabled": plugins.get("precise_prefix_cache", {}).get("enabled", False),
                "precise_prefix_cache_weight": plugins.get("precise_prefix_cache", {}).get("weight", 3.0)
                if plugins.get("precise_prefix_cache", {}).get("enabled", False)
                else 0,
                "active_request_enabled": plugins.get("active_request", {}).get("enabled", False),
                "active_request_weight": plugins.get("active_request", {}).get("weight", 2.0)
                if plugins.get("active_request", {}).get("enabled", False)
                else 0,
                "no_hit_lru_enabled": plugins.get("no_hit_lru", {}).get("enabled", False),
                "no_hit_lru_weight": plugins.get("no_hit_lru", {}).get("weight", 1.0)
                if plugins.get("no_hit_lru", {}).get("enabled", False)
                else 0,
                "session_aware_enabled": plugins.get("session_aware", {}).get("enabled", False),
                "session_aware_weight": plugins.get("session_aware", {}).get("weight", 2.0)
                if plugins.get("session_aware", {}).get("enabled", False)
                else 0,
                "session_affinity_mode": plugins.get("session_aware", {}).get("mode", "filter"),
                "header_label_affinity_enabled": plugins.get("header_label_affinity", {}).get("enabled", False),
                "header_label_affinity_weight": plugins.get("header_label_affinity", {}).get("weight", 3.0)
                if plugins.get("header_label_affinity", {}).get("enabled", False)
                else 0,
                "lora_affinity_enabled": plugins.get("lora_affinity", {}).get("enabled", False),
                "lora_affinity_weight": plugins.get("lora_affinity", {}).get("weight", 3.0)
                if plugins.get("lora_affinity", {}).get("enabled", False)
                else 0,
                "load_aware_enabled": plugins.get("load_aware", {}).get("enabled", False),
                "load_aware_weight": plugins.get("load_aware", {}).get("weight", 1.0)
                if plugins.get("load_aware", {}).get("enabled", False)
                else 0,
                "token_load_enabled": plugins.get("token_load", {}).get("enabled", False),
                "token_load_weight": plugins.get("token_load", {}).get("weight")
                if plugins.get("token_load", {}).get("enabled", False)
                else 0,
            }
        else:
            epp_weights = epp_presets.get(epp_preset, epp_presets["balanced"])
            epp_weights.setdefault("precise_prefix_cache_enabled", False)
            epp_weights.setdefault("precise_prefix_cache_weight", 0)
            epp_weights.setdefault("active_request_enabled", False)
            epp_weights.setdefault("active_request_weight", 0)
            epp_weights.setdefault("no_hit_lru_enabled", False)
            epp_weights.setdefault("no_hit_lru_weight", 0)
            epp_weights.setdefault("session_aware_enabled", False)
            epp_weights.setdefault("session_aware_weight", 0)
            epp_weights.setdefault("header_label_affinity_enabled", False)
            epp_weights.setdefault("header_label_affinity_weight", 0)
            epp_weights.setdefault("lora_affinity_enabled", False)
            epp_weights.setdefault("lora_affinity_weight", 0)
            epp_weights.setdefault("load_aware_enabled", False)
            epp_weights.setdefault("load_aware_weight", 0)
            epp_weights.setdefault("token_load_enabled", False)
            epp_weights.setdefault("token_load_weight", 0)

        return {
            "namespace": namespace or "",
            "gaie_name": config["gaie_name"],
            "config_file": config["config_file"],
            "prefix_cache_weight": epp_weights.get("prefix_cache_weight", 2.0),
            "kv_cache_enabled": epp_weights.get("kv_cache_enabled", False),
            "kv_cache_weight": epp_weights.get("kv_cache_weight", 2.0),
            "queue_weight": epp_weights.get("queue_weight", 1.0),
            "slo_enabled": epp_weights.get("slo_enabled", False),
            "precise_prefix_cache_enabled": epp_weights.get("precise_prefix_cache_enabled", False),
            "precise_prefix_cache_weight": epp_weights.get("precise_prefix_cache_weight", 3.0),
            "active_request_enabled": epp_weights.get("active_request_enabled", False),
            "active_request_weight": epp_weights.get("active_request_weight", 2.0),
            "no_hit_lru_enabled": epp_weights["no_hit_lru_enabled"],
            "no_hit_lru_weight": epp_weights["no_hit_lru_weight"],
            "session_aware_enabled": epp_weights["session_aware_enabled"],
            "session_affinity_mode": epp_weights.get("session_affinity_mode", "filter"),
            "session_aware_weight": epp_weights["session_aware_weight"],
            "header_label_affinity_enabled": epp_weights.get("header_label_affinity_enabled", False),
            "header_label_affinity_weight": epp_weights.get("header_label_affinity_weight", 3.0),
            "lora_affinity_enabled": epp_weights.get("lora_affinity_enabled", False),
            "lora_affinity_weight": epp_weights.get("lora_affinity_weight", 3.0),
            "load_aware_enabled": epp_weights.get("load_aware_enabled", False),
            "load_aware_weight": epp_weights.get("load_aware_weight", 1.0),
            "token_load_enabled": epp_weights.get("token_load_enabled", False),
            "token_load_weight": epp_weights.get("token_load_weight"),
            "epp_v011_plus": is_epp_v011_plus(scheduler_image or ""),
            "max_prefix_blocks": epp.get("maxPrefixBlocksToMatch", 256),
            "lru_capacity": epp.get("lruCapacityPerServer", 4000000),
            "non_cached_tokens": epp.get("nonCachedTokens", 16),
            "prefix_cache_affinity_enabled": epp.get("prefixCacheAffinityEnabled", False),
            "peak_prefill_throughput": epp.get("peakPrefillThroughput", 9866),
            "prefix_cache_auto_tune": str(epp.get("prefixCacheAutoTune", False)).lower(),
            "use_prefix_based_decider": epp.get("usePrefixBasedDecider", True),
        }

    def update_epp_config(self, architecture: str, epp_config: dict, log_callback=None, stop_check=None) -> bool:
        """Update EPP configmap and restart the EPP pod to apply changes.

        Args:
            architecture: 'aggregated', 'pd', or 'ep'
            epp_config: EPP config dict with preset, plugins, weights
            log_callback: Optional callback for logging
            stop_check: Optional callable returning True if user stopped — abort without touching EPP.

        Returns:
            True if update succeeded
        """

        def log(msg):
            if log_callback:
                log_callback(msg)

        # Global quiesce: even when caller forgot stop_check, honor the UI state.
        # After Stop we do NOTHING: no configmap write, no restart, no rollout.
        # Skip in tests — PYTEST_CURRENT_TEST is set and sticky _stop_requested from
        # test_api would otherwise suppress legitimate test operations.
        def _global_stopped():
            if os.environ.get('PYTEST_CURRENT_TEST'):
                return False
            try:
                from web.realtime import state as _ws, state_lock as _wl  # type: ignore
                with _wl:
                    if _ws.get('_stop_requested'):
                        return True
                    return False
            except Exception:
                return False

        if stop_check and stop_check():
            log("ℹ️  Stop requested — skipping EPP configmap update")
            return True
        if _global_stopped():
            log("ℹ️  Stop requested — skipping EPP configmap update")
            return True

        arch_config = {
            "aggregated": {"gaie_name": "gaie-aggregated-epp", "config_file": "aggregated-config.yaml"},
            "pd": {"gaie_name": "gaie-pd-epp", "config_file": "pd-config.yaml"},
            "ep": {"gaie_name": "gaie-ep-epp", "config_file": "ep-config.yaml"},
        }
        if architecture not in arch_config:
            return False

        config = arch_config[architecture]
        context = self.build_epp_template_context(
            architecture, epp_config, scheduler_image=self.scheduler_image, namespace=self.namespace
        )
        if context is None:
            return False

        try:
            template = f"prereq/gaie-configmap-{architecture}.yaml.j2"
            manifest = self.template_mgr.render_template(template, **context)
            config_changed = self._epp_configmap_changed(config["gaie_name"], manifest)
            # Save the pre-apply configmap so a failed rollout can revert it.
            previous = self.kubectl.run(["get", "configmap", config["gaie_name"], "-n", self.namespace, "-o", "yaml"],
                                        check=False)
            previous_yaml = None
            if previous.returncode == 0 and previous.stdout.strip():
                previous_yaml = previous.stdout
            result = self.kubectl.run(["apply", "-f", "-", "-n", self.namespace], input_data=manifest)
            if result.returncode != 0:
                log(f"❌ Failed to update EPP configmap: {result.stderr}")
                return False
            label = "spec" if epp_config.get("spec") else (epp_config or {}).get("preset", "balanced")
            log(f"✅ EPP configmap updated ({label})")

            if config_changed:
                if (stop_check and stop_check()) or _global_stopped():
                    log("ℹ️  Stop requested — skipping EPP pod restart")
                    return True
                result = self.kubectl.run(
                    ["rollout", "restart", f"deployment/{config['gaie_name']}", "-n", self.namespace], check=False
                )
                if result.returncode != 0:
                    log(f"⚠️  Could not restart EPP pod: {result.stderr}")
                    if previous_yaml:
                        self._revert_epp_configmap(config["gaie_name"], previous_yaml, log_callback)
                    return False
                log("✅ EPP config changed — pod restarting...")

                # Wait for rollout to complete (new EPP pod ready with updated configmap)
                if (stop_check and stop_check()) or _global_stopped():
                    log("ℹ️  Stop requested — leaving EPP rollout in progress")
                    return True
                rollout_result = self.kubectl.run(
                    ["rollout", "status", f"deployment/{config['gaie_name']}", "-n", self.namespace, "--timeout=300s"],
                    check=False,
                )
                if rollout_result.returncode != 0:
                    if (stop_check and stop_check()) or _global_stopped():
                        log("ℹ️  Stop requested — ignoring EPP rollout timeout")
                        return True
                    log(f"⚠️  EPP rollout did not finish cleanly: {rollout_result.stderr}")
                    if previous_yaml:
                        self._revert_epp_configmap(config["gaie_name"], previous_yaml, log_callback)
                    return False
                log("✅ EPP pod ready")
            else:
                log("✅ EPP config unchanged — skipping restart (pod recycling preserved)")
            if (stop_check and stop_check()) or _global_stopped():
                return True
            time.sleep(5)
            return True
        except Exception as e:
            log(f"❌ Failed to update EPP config: {e}")
            return False

    def _derive_auto_epp_weights(self, cfg, log=None) -> dict:
        """Derive EPP scoring weights from the user's workload inputs.

        Uses the actual configuration (ISL, OSL, prefix cache %, cache mode,
        groups, concurrency, turns, corpus mode, LoRA, SLA, GPU count) to
        compute initial weights — no measured metrics needed. Smart EPP
        (Step 9) refines these with real Prometheus data later.

        The derivation is transparent: each weight traces to specific
        workload inputs so the user can see WHY each value was chosen.
        """

        def g(attr, default=None):
            return getattr(cfg, attr, default)

        isl = int(g("isl", 1000) or 1000)
        osl = int(g("osl", 100) or 100)
        cache_pct = int(g("prefix_cache_hit_pct", 0) or 0)
        cache_mode = g("prefix_cache_mode", "identical") or "identical"
        groups = int(g("prefix_cache_groups", 1) or 1)
        concurrency = int(g("qps", 10) or 10)
        turns = int(g("turns", 1) or 1)
        use_corpus = bool(g("use_corpus", False))
        total_gpus = int(g("total_gpus", 1) or 1)
        has_sla = bool(g("latency_constraint_enabled", False))
        lora_enabled = bool(g("lora_enabled", False))
        lora_n = int(g("lora_num_adapters", 0) or 0)
        max_seqs = int(g("max_num_seqs", 256) or 256)

        # Pod count for pressure estimates. Per-test deployments (step 6+)
        # carry their actual shape — use it. Only preview-time and
        # calibration-sweep derivations lack it; those fall back to a
        # conservative TP guess. EPP routes to prefill pods on pd/ep.
        arch = g("architecture", "aggregated") or "aggregated"
        if arch in ("pd", "ep"):
            actual_pods = int(g("prefill_replicas", 0) or 0)
        else:
            actual_pods = int(g("replicas", 0) or 0)
        if actual_pods > 0:
            est_pods = actual_pods
        else:
            est_tp = max(1, min(8, total_gpus // 4)) if total_gpus > 4 else 1
            est_pods = max(1, total_gpus // est_tp)

        reasons = []

        # ── 1. Prefix cache weight ──
        # How much can ROUTING improve cache hits?
        if cache_pct == 0:
            routing_value = 0.0
            reasons.append("prefix: no cache hits (0%) → routing has zero effect")
        elif cache_mode == "identical":
            routing_value = 0.1
            reasons.append("prefix: identical prompts → routing is a commodity (any pod has it)")
        elif cache_mode == "shared_prefix":
            routing_value = 0.3
            reasons.append("prefix: shared prefix → modest routing gains")
        elif cache_mode == "multi_group":
            # more groups = more distinct prompt clusters = more routing value
            routing_value = min(0.7, 0.3 + groups * 0.04)
            reasons.append(f"prefix: {groups} groups → routing has real value ({routing_value:.1f})")
        else:
            routing_value = 0.3
            reasons.append("prefix: unknown cache mode → moderate routing value")

        if use_corpus:
            routing_value *= 0.8  # real text has more variation
            reasons.append("prefix: real corpus → −20% routing value (more diversity)")

        # Base weight 2.0 + cache% × routing_value × 3.0 (max ~5)
        w_prefix = round(min(5.0, 2.0 + (cache_pct / 100.0) * routing_value * 3.0), 1)

        # ── 2. KV cache weight ──
        # Long context relative to what a pod can hold = more KV pressure
        est_kv_per_seq = isl + osl
        # Realistic KV capacity is ~0.5× max_seqs × avg context — the KV-cache
        # VRAM fraction, not max_seqs, is the true limit
        est_pod_capacity = int(max_seqs * est_kv_per_seq * 0.5)
        # Per-POD pressure: requests distribute across pods, so divide the
        # total in-flight tokens by the pod count (the un-divided form assumed
        # every concurrent request lands on one pod and overstated pressure by
        # the pod count — e.g. 0.23 estimated vs ~0.06 real at 4 pods).
        per_pod_tokens = (concurrency / max(est_pods, 1)) * est_kv_per_seq
        kv_pressure = min(1.0, per_pod_tokens / max(est_pod_capacity, 1))
        w_kv = round(min(5.0, 1.0 + kv_pressure * 2.5), 1)
        reasons.append(
            f"kv: {concurrency / max(est_pods, 1):.0f} users/pod × {est_kv_per_seq}t ctx vs ~{est_pod_capacity_fmt(est_pod_capacity)} capacity/pod → pressure={kv_pressure:.2f}"
        )

        # ── 3. Queue weight ──
        # High concurrency per pod = queue pressure
        conc_per_pod = concurrency / max(est_pods, 1)
        queue_pressure = min(1.0, conc_per_pod / max(max_seqs, 1))
        w_queue = round(min(5.0, 1.0 + queue_pressure * 2.0), 1)
        reasons.append(f"queue: {conc_per_pod:.0f} users/pod vs {max_seqs} slots → pressure={queue_pressure:.2f}")

        # ── 4. Active request weight ──
        # Multi-turn sessions hold requests longer → active load matters more
        active_multiplier = 1.0 + (turns - 1) * 0.15
        active_load = min(1.0, (conc_per_pod / max(max_seqs, 1)) * active_multiplier)
        w_active = round(min(5.0, 1.0 + active_load * 2.0), 1)
        if turns > 1:
            reasons.append(f"active: {turns} turns × {active_multiplier:.1f} multiplier → load={active_load:.2f}")
        else:
            reasons.append(f"active: single-turn → load={active_load:.2f}")

        # ── 5. LoRA adjustment ──
        # When LoRA is enabled, adapter residency routing always matters
        # (avoid redundant adapter loads across pods; preserve prefix-cache
        # locality for multi-turn conversations on the same adapter):
        # a) weight rebalance: prefix ×0.7, active ×1.3
        # b) enable affinity scorers: session-affinity (sticky by adapter
        #    name in session) + header-label-affinity (route by adapter
        #    header — the RFE-2527 mechanism)
        # The scorer (not the filter) keeps load scorers as tie-breakers,
        # so stickiness does not create hot pods at low adapter counts.
        if lora_enabled:
            w_prefix = round(w_prefix * 0.7, 1)
            w_active = round(min(5.0, w_active * 1.3), 1)
            reasons.append(f"lora: {lora_n} adapters → prefix ×0.7, active ×1.3 (adapter residency > cache affinity)")

            # Enable adapter affinity routing when adapters outnumber
            # GPU-resident slots (thrashing regime — affinity reduces swap-ins)
            session_aware = True
            session_aware_w = 3.0
            session_affinity_mode = "scorer"
            # lora-affinity-scorer: routes by the request's model field
            # (extracted from the body by the EPP director) against
            # per-pod ActiveModels from vllm:lora_requests_info — the
            # actual adapter-locality mechanism. Registered in the
            # deployed EPP v0.9.0.
            # NOTE: header-label-affinity-scorer deliberately NOT emitted:
            # it matches pod labels (which cannot hold adapter names) and
            # is not registered in EPP v0.9.0 (crashes on restart).
            #
            # Regime-aware weight: the scorer's 1.0 signal only fires
            # when the adapter is resident somewhere, so the weight
            # scales with the fraction of the working set that fits in
            # total GPU-resident slots (pods × max_loras). All-resident
            # → full 3.0; overflow → partial signal, floored at 1.5.
            if arch in ("pd", "ep"):
                adapter_pods = int(g("decode_replicas", 0) or 0)
            else:
                adapter_pods = int(g("replicas", 0) or 0)
            max_loras_v = int(g("lora_max_loras", 0) or 0)
            total_slots = adapter_pods * max_loras_v if (adapter_pods > 0 and max_loras_v > 0) else 0
            if total_slots and lora_n <= total_slots:
                lora_affinity = True
                # Session-affinity SCORER (session_id strategy): soft
                # preference for the bound pod — prefers adapter locality
                # but allows load-aware deflection under pressure. Empirical
                # evidence (runs 71 vs 63): the filter's hard pin gave
                # 100% affinity but WORSE performance (TTFT 3.5s vs 0.9s,
                # throughput 6.8 vs 7.1 req/s) because it creates hot pods
                # and destroys prefix-cache locality for multi-turn. The
                # scorer at weight 5 prefers the bound pod (5 > 0.8 × lora_w
                # = 4.0 for free-slot pods) but the queue-scorer can still
                # deflect when the bound pod is severely overloaded.
                # The filter remains available as a user-selectable option.
                lora_affinity_w = 5.0
                session_aware_w = 5.0
                session_affinity_mode = "scorer"
                # The load scorers are demoted but NOT crushed — they
                # provide the load-aware deflection that makes the scorer
                # approach work. prefix/queue at ~0.3 allow meaningful
                # tie-breaking among candidate pods.
                w_prefix = round(max(0.3, w_prefix * 0.25), 1)
                w_kv = round(max(0.3, w_kv * 0.25), 1)
                w_queue = round(max(0.3, w_queue * 0.3), 1)
                w_active = round(max(0.3, w_active * 0.3), 1)
                reasons.append(
                    f"lora: {lora_n} adapters ≤ {adapter_pods} pods × "
                    f"{max_loras_v} slots = {total_slots} → all-resident "
                    f"→ session-affinity-scorer(5.0) load-aware pin "
                    f"+ lora-affinity({lora_affinity_w}) secondary + "
                    f"load scorers as tie-breakers (filter available as option)"
                )
            elif total_slots:
                coverage = total_slots / max(lora_n, 1)
                lora_affinity = True
                lora_affinity_w = round(max(1.5, min(3.0, 3.0 * coverage)), 1)
                reasons.append(
                    f"lora: {lora_n} adapters > {total_slots} slots "
                    f"({adapter_pods} pods × {max_loras_v}) → coverage "
                    f"{coverage:.0%} → lora-affinity({lora_affinity_w}) "
                    f"partial signal (floor 1.5)"
                )
            else:
                lora_affinity = True
                lora_affinity_w = 3.0
                reasons.append(
                    f"lora: {lora_n} adapters → session-affinity(3.0) + lora-affinity(3.0) "
                    f"= route by adapter locality (model field → per-pod ActiveModels)"
                )
        else:
            session_aware = False
            session_aware_w = 0
            session_affinity_mode = "filter"
            lora_affinity = False
            lora_affinity_w = 0

        # ── 6. no-hit LRU ──
        # When prefix cache matters, route no-hit requests to the
        # least-recently-used pod to spread cache population
        no_hit_lru = cache_pct > 0
        no_hit_lru_w = round(1.0 + routing_value, 1) if no_hit_lru else 0
        if no_hit_lru:
            reasons.append(f"no-hit-lru: {cache_pct}% cache → spread misses across pods ({no_hit_lru_w})")

        # ── 7. SLO ──
        slo_w = 3.0 if has_sla else 0
        if has_sla:
            reasons.append("slo: latency constraint enabled → weight 3.0")

        # Enable scorers that have non-trivial weight
        kv_enabled = w_kv >= 1.5
        active_enabled = w_active >= 1.5

        result = {
            "prefix_cache_weight": w_prefix,
            "queue_weight": w_queue,
            "kv_cache_enabled": kv_enabled,
            "kv_cache_weight": w_kv if kv_enabled else 1.0,
            "active_request_enabled": active_enabled,
            "active_request_weight": w_active if active_enabled else 1.0,
            "decode_prefix_cache_weight": round(w_prefix * 0.5, 1),
            "decode_queue_weight": w_queue,
            "decode_active_request_weight": round(w_active * 1.2, 1),
            "slo_enabled": has_sla,
            "slo_weight": slo_w,
            "session_aware_enabled": session_aware,
            "session_aware_weight": session_aware_w,
            "session_affinity_mode": session_affinity_mode,
            "lora_affinity_enabled": lora_affinity,
            "lora_affinity_weight": lora_affinity_w,
            "header_label_affinity_enabled": False,
            "header_label_affinity_weight": 0,
            "no_hit_lru_enabled": no_hit_lru,
            "no_hit_lru_weight": no_hit_lru_w if no_hit_lru else 1.0,
        }

        if log:
            log("  🧮 Auto EPP weights derived from workload:")
            for r in reasons:
                log(f"     {r}")
            kv_str = str(result["kv_cache_weight"]) if kv_enabled else "off"
            active_str = str(result["active_request_weight"]) if active_enabled else "off"
            sess_str = str(session_aware_w) if session_affinity_mode == "scorer" else "filter"
            log(
                f"     → prefix={w_prefix}, kv={kv_str}, "
                f"queue={w_queue}, active={active_str}"
                f"{', slo=3.0' if has_sla else ''}"
                f"{f', session-affinity={sess_str}' if session_aware else ''}"
                f"{f', lora-affinity={lora_affinity_w}' if lora_affinity else ''}"
            )

        return result

    def _ensure_modelserver_rbac(self, log_callback=None):
        """Create llm-d-modelserver ServiceAccount + Role + RoleBinding if missing."""

        def log(msg):
            if log_callback:
                log_callback(msg)

        context = {"namespace": self.namespace}

        resources = [
            (
                "ServiceAccount",
                "prereq/modelserver-serviceaccount.yaml.j2",
                ["get", "sa", "llm-d-modelserver", "-n", self.namespace],
            ),
            ("Role", "prereq/modelserver-role.yaml.j2", ["get", "role", "llm-d-modelserver", "-n", self.namespace]),
            (
                "RoleBinding",
                "prereq/modelserver-rolebinding.yaml.j2",
                ["get", "rolebinding", "llm-d-modelserver", "-n", self.namespace],
            ),
        ]

        for resource_type, template_path, check_cmd in resources:
            result = self.kubectl.run(check_cmd, check=False)
            if result.returncode == 0:
                log(f"   ✓ {resource_type} llm-d-modelserver already exists")
                continue

            manifest = self.template_mgr.render_template(template_path, **context)
            result = self.kubectl.run(["apply", "-f", "-"], input_data=manifest, check=False)
            if result.returncode != 0:
                log(f"   ❌ Failed to create {resource_type}: {result.stderr}")
                return
            log(f"   ✅ {resource_type} llm-d-modelserver created")

        # OpenShift: create SCC for modelserver (allows IPC_LOCK, SYS_RAWIO, runAsUser: 0)
        if os.environ.get('SERVEIT_PREPROVISIONED_NAMESPACE', '').lower() == 'true':
            return
        scc_check = self.kubectl.run(["get", "scc", f"llm-d-modelserver-scc-{self.namespace}"], check=False)
        if scc_check.returncode != 0:
            api_check = self.kubectl.run(["api-resources", "--api-group=security.openshift.io"], check=False)
            if api_check.returncode == 0 and "securitycontextconstraints" in api_check.stdout:
                manifest = self.template_mgr.render_template("prereq/modelserver-scc.yaml.j2", **context)
                result = self.kubectl.run(["apply", "-f", "-"], input_data=manifest, check=False)
                if result.returncode == 0:
                    log("   ✅ SCC llm-d-modelserver created (OpenShift)")
                else:
                    log(f"   ⚠️  Failed to create SCC: {result.stderr[:100]}")

    def _ensure_pod_monitor(self, log_callback=None):
        """Create PodMonitor for vLLM metrics scraping (OpenShift user workload monitoring)."""

        def log(msg):
            if log_callback:
                log_callback(msg)

        r = self.kubectl.run(["get", "podmonitor", "vllm-metrics", "-n", self.namespace], check=False)
        if r.returncode == 0:
            return

        # Check if PodMonitor CRD exists (not available on vanilla K8s without prometheus-operator)
        r = self.kubectl.run(
            ["get", "crd", "podmonitors.monitoring.coreos.com", "--ignore-not-found", "--no-headers"], check=False
        )
        if r.returncode != 0 or not r.stdout.strip():
            return

        import json

        manifest = json.dumps(
            {
                "apiVersion": "monitoring.coreos.com/v1",
                "kind": "PodMonitor",
                "metadata": {
                    "name": "vllm-metrics",
                    "namespace": self.namespace,
                },
                "spec": {
                    "selector": {"matchLabels": {"llm-d.ai/inference-serving": "true"}},
                    "podMetricsEndpoints": [
                        {
                            "port": "vllm",
                            "path": "/metrics",
                            "interval": "15s",
                        }
                    ],
                },
            }
        )
        r = self.kubectl.run(["apply", "-f", "-", "-n", self.namespace], input_data=manifest, check=False)
        if r.returncode == 0:
            log("   ✅ PodMonitor created (vLLM metrics scraping)")
        else:
            log(f"   ⚠️  PodMonitor creation failed: {r.stderr}")

        # EPP metrics PodMonitor — requires SA token secret for kube-rbac-proxy auth
        r = self.kubectl.run(["get", "podmonitor", "epp-metrics", "-n", self.namespace], check=False)
        if r.returncode != 0:
            epp_sa = getattr(self, "_gaie_name", None) or "gaie-pd-epp"
            # Create long-lived SA token secret for Prometheus to authenticate with EPP metrics
            token_secret = json.dumps(
                {
                    "apiVersion": "v1",
                    "kind": "Secret",
                    "metadata": {
                        "name": "epp-metrics-token",
                        "namespace": self.namespace,
                        "annotations": {"kubernetes.io/service-account.name": epp_sa},
                    },
                    "type": "kubernetes.io/service-account-token",
                }
            )
            self.kubectl.run(["apply", "-f", "-", "-n", self.namespace], input_data=token_secret, check=False)

            epp_manifest = json.dumps(
                {
                    "apiVersion": "monitoring.coreos.com/v1",
                    "kind": "PodMonitor",
                    "metadata": {
                        "name": "epp-metrics",
                        "namespace": self.namespace,
                    },
                    "spec": {
                        "selector": {"matchExpressions": [{"key": "inferencepool", "operator": "Exists"}]},
                        "podMetricsEndpoints": [
                            {
                                "port": "metrics",
                                "path": "/metrics",
                                "interval": "15s",
                                "bearerTokenSecret": {"name": "epp-metrics-token", "key": "token"},
                            }
                        ],
                    },
                }
            )
            r = self.kubectl.run(["apply", "-f", "-", "-n", self.namespace], input_data=epp_manifest, check=False)
            if r.returncode == 0:
                log("   ✅ PodMonitor created (EPP metrics scraping)")
            else:
                log(f"   ⚠️  EPP PodMonitor creation failed: {r.stderr}")

        # Istio gateway metrics PodMonitor — scrapes istio_request_duration etc.
        # from the per-architecture inference gateways (infra-{arch}-inference-gateway-istio)
        r = self.kubectl.run(["get", "podmonitor", "istio-gateway-metrics", "-n", self.namespace], check=False)
        if r.returncode != 0:
            gateway_names = [f"infra-{arch}-inference-gateway-istio" for arch in ("aggregated", "ep", "pd")]
            istio_manifest = json.dumps(
                {
                    "apiVersion": "monitoring.coreos.com/v1",
                    "kind": "PodMonitor",
                    "metadata": {
                        "name": "istio-gateway-metrics",
                        "namespace": self.namespace,
                    },
                    "spec": {
                        "selector": {
                            "matchExpressions": [
                                {
                                    "key": "service.istio.io/canonical-name",
                                    "operator": "In",
                                    "values": gateway_names,
                                }
                            ]
                        },
                        "podMetricsEndpoints": [
                            {
                                "port": "metrics",
                                "path": "/metrics",
                                "interval": "15s",
                            }
                        ],
                    },
                }
            )
            r = self.kubectl.run(["apply", "-f", "-", "-n", self.namespace], input_data=istio_manifest, check=False)
            if r.returncode == 0:
                log("   ✅ PodMonitor created (Istio gateway metrics scraping)")
            else:
                log(f"   ⚠️  Istio Gateway PodMonitor creation failed: {r.stderr}")

    def _ensure_rdma_discovery(self, context, log_callback=None):
        """Deploy rdma-discovery-script ConfigMap if missing."""

        def log(msg):
            if log_callback:
                log_callback(msg)

        result = self.kubectl.run(["get", "configmap", "rdma-discovery-script", "-n", self.namespace], check=False)
        if result.returncode == 0:
            log("   ✓ ConfigMap rdma-discovery-script already exists")
            return

        manifest = self.template_mgr.render_template("prereq/rdma-discovery-configmap.yaml.j2", **context)
        result = self.kubectl.run(["apply", "-f", "-"], input_data=manifest, check=False)
        if result.returncode != 0:
            log(f"   ❌ Failed to create RDMA discovery ConfigMap: {result.stderr}")
            return
        log("   ✅ ConfigMap rdma-discovery-script created")

    def _ensure_network_resources(self, config, log_callback=None):
        """Create network resources (NADs/SriovNetworks) based on user's network selection.

        For SR-IOV: creates SriovNetwork CRs from selected policies.
        For NAD/NMState: creates NADs from selected NICs if they don't exist.
        For DRA/Shared Device/eth0: nothing to create.
        """

        def log(msg):
            if log_callback:
                log_callback(msg)

        network_type = getattr(config, "network_type", None)
        if not network_type or network_type in ("eth0", "dra", "shared_device"):
            return

        if network_type == "sriov_multinic":
            selected_policies = getattr(config, "selected_sriov_policies", None)
            if selected_policies:
                from core.networking.sriov import ensure_sriov_networks

                same_subnet = getattr(config, "sriov_same_subnet", False)
                annotation = ensure_sriov_networks(
                    self.kubectl,
                    self.namespace,
                    policy_resource_names=selected_policies,
                    same_subnet=same_subnet,
                )
                if annotation:
                    config.rdma_network_annotation = annotation
                    log(f"   ✅ SR-IOV networks created for {len(selected_policies)} policies")
                else:
                    log("   ⚠️  SR-IOV network creation failed — using existing NADs if available")

        elif network_type in ("nad", "nmstate"):
            # Check if user-selected NADs already exist
            annotation = getattr(config, "rdma_network_annotation", None)
            if annotation:
                import json

                try:
                    nads = json.loads(annotation)
                    for nad in nads:
                        r = self.kubectl.run(
                            ["get", "net-attach-def", nad["name"], "-n", nad.get("namespace", self.namespace)],
                            check=False,
                        )
                        if r.returncode == 0:
                            log(f"   ✓ NAD {nad['name']} already exists")
                        else:
                            log(f"   ⚠️  NAD {nad['name']} not found — admin must create it")
                except Exception:
                    pass

    def _wait_for_deployment_ready(self, deployment_name: str, timeout: int = 300, log_callback=None) -> bool:
        """
        Wait for a deployment to be ready, with image pull error detection.

        Args:
            deployment_name: Name of the deployment
            timeout: Max wait time in seconds
            log_callback: Optional callback for logging

        Returns:
            True if ready within timeout
        """

        def log(msg):
            if log_callback:
                log_callback(msg)

        start_time = time.time()

        while time.time() - start_time < timeout:
            # Check deployment status
            result = self.kubectl.run_json(["get", "deployment", deployment_name, "-n", self.namespace, "-o", "json"])

            if result:
                status = result.get("status", {})
                ready_replicas = status.get("readyReplicas", 0)
                replicas = status.get("replicas", 1)

                if ready_replicas == replicas:
                    log(f"   ✅ {deployment_name} ready")
                    return True

                # Check pods for fatal errors (ImagePullBackOff, ErrImagePull, CrashLoopBackOff)
                # Use the deployment's own selector to find its pods
                match_labels = result.get("spec", {}).get("selector", {}).get("matchLabels", {})
                label_selector = ",".join(f"{k}={v}" for k, v in match_labels.items())
                pod_result = self.kubectl.run(
                    [
                        "get",
                        "pods",
                        "-n",
                        self.namespace,
                        "-l",
                        label_selector,
                        "-o",
                        "jsonpath={.items[*].status.containerStatuses[*].state.waiting.reason}",
                    ],
                    check=False,
                )
                reasons = (pod_result.stdout or '').split()
                fatal = ('ImagePullBackOff', 'ErrImagePull', 'CrashLoopBackOff', 'CreateContainerConfigError')
                if any(r in fatal for r in reasons):
                    log(f"   ❌ {deployment_name} has crash-looping or image-pull pods: {' '.join(reasons)}")
                    return False

                elapsed = int(time.time() - start_time)
                log(f"   ⏳ Waiting for {deployment_name}... ({ready_replicas}/{replicas} ready) [{elapsed}s]")

            time.sleep(5)

        log(f"   ❌ Timeout waiting for {deployment_name} ({timeout}s)")
        return False

    def _ensure_per_node_pvcs(self, config, log_callback=None) -> list:
        """Create per-node NFS PVCs for per-node storage mode.

        Creates one PVC per GPU node using the user-selected storage class.
        Node suffixes are extracted from GPU node names.
        """

        def log(msg):
            if log_callback:
                log_callback(msg)

        import json

        # Get GPU node names
        r = self.kubectl.run(
            [
                "get",
                "nodes",
                "-l",
                "nvidia.com/gpu.present=true",
                "-o",
                'jsonpath={range .items[*]}{.metadata.name}{"\\n"}{end}',
            ],
            check=False,
        )
        if r.returncode != 0 or not r.stdout.strip():
            log("   ⚠️  No GPU nodes found for per-node storage")
            return []

        gpu_nodes = [n.strip() for n in r.stdout.strip().splitlines() if n.strip()]

        storage_class = getattr(config, "storage_class", None)
        from core.model_staging import find_rwx_class, sc_exists, node_suffix
        entries = getattr(config, "node_nfs_pvcs", None) or []
        entries_by_suffix = {e.get("suffix"): e for e in entries
                             if isinstance(e, dict) and e.get("suffix")}

        node_nfs_pvcs = []
        pvc_size = getattr(config, "pvc_size", None) or "200Gi"
        from core.model_staging import _NODE_LOCAL_PROVISIONERS
        created_pvcs = []

        def _rollback_created():
            # Fail closed AND clean: never leave PVCs behind from this run
            # that no workload will reference.
            self._delete_pvcs_best_effort(created_pvcs, log)

        for node in gpu_nodes:
            # Prefer the scan-time entries (UI writes suffix+sc_name there);
            # fall back to the node-name suffix. Never fabricate a class.
            suffix = next((s for s in sorted(entries_by_suffix) if node_suffix(node) == s), None)
            if not suffix:
                suffix = node_suffix(node)
            entry = entries_by_suffix.get(suffix) or {}
            pvc_name = entry.get("pvc_name") or f"model-cache-{suffix}"
            sc = (entry.get("sc_name") or entry.get("storage_class")
                  or storage_class
                  or find_rwx_class(self.kubectl, suffix,
                                    [node_suffix(n) for n in gpu_nodes]))
            require_k8s_name(suffix)
            require_k8s_name(pvc_name)
            require_k8s_name(sc)
            if not sc:
                log(f"   ❌ Node {node}: no RWX storage class for the per-node cache "
                    f"(need an nfs-{suffix} class or a shared RWX class such as nfs-rwx)")
                _rollback_created()
                return []
            if not sc_exists(self.kubectl, sc):
                log(f"   ❌ Node {node}: storage class {sc} does not exist — the per-node cache "
                    f"cannot be provisioned (check the storage classes for this run)")
                _rollback_created()
                return []
            r_prov = self.kubectl.run(["get", "sc", sc, "-o", "jsonpath={.provisioner}"], check=False)
            provisioner = (r_prov.stdout or "").strip() if r_prov.returncode == 0 else ""
            if any(p in provisioner for p in _NODE_LOCAL_PROVISIONERS):
                log(f"   ❌ Node {node}: storage class {sc} is node-local ({provisioner}) — "
                    "per-node PVCs must be multi-attach (RWX); refusing to provision")
                _rollback_created()
                return []
            if "nfs" in provisioner.lower():
                self._ensure_nfs_mount_options(sc, log)

            # Check if PVC already exists — validate it is usable before reuse
            r = self.kubectl.run(["get", "pvc", pvc_name, "-n", self.namespace,
                                  "-o", "jsonpath={.status.phase}:{.spec.storageClassName}:{.spec.accessModes}"], check=False)
            if r.returncode == 0 and r.stdout.strip():
                parts = (r.stdout or "").strip().split(":")
                phase = parts[0].strip() if len(parts) > 0 else ""
                existing_sc = parts[1].strip() if len(parts) > 1 else ""
                access_modes = parts[2] if len(parts) > 2 else ""
                reported = existing_sc or sc
                if phase != "Bound":
                    log(f"   ❌ PVC {pvc_name} exists but is {phase or 'not Bound'} — it cannot hold the model until Ready; delete it or fix storage (class: {reported})")
                    _rollback_created()
                    return []
                if existing_sc and existing_sc != sc:
                    log(f"   ❌ PVC {pvc_name} exists with storageClass {existing_sc} but run requests {sc} — delete it or align the class")
                    _rollback_created()
                    return []
                if "ReadWriteMany" not in access_modes and "ReadWriteOnce" not in access_modes:
                    log(f"   ❌ PVC {pvc_name} exists but accessMode is {access_modes!r} — need RWX or RWO; delete it or fix")
                    _rollback_created()
                    return []
                log(f"   ✓ PVC {pvc_name} already exists (class: {reported}, phase: {phase})")
                node_nfs_pvcs.append({"suffix": suffix, "pvc_name": pvc_name,
                                      "sc_name": reported, "storage_class": reported})
                continue

            pvc_yaml = json.dumps(
                {
                    "apiVersion": "v1",
                    "kind": "PersistentVolumeClaim",
                    "metadata": {
                        "name": pvc_name,
                        "namespace": self.namespace,
                        "labels": {"app": "serveit-cache", "node-suffix": suffix},
                    },
                    "spec": {
                        "accessModes": ["ReadWriteMany"],
                        "storageClassName": sc,
                        "resources": {"requests": {"storage": pvc_size}},
                    },
                }
            )
            r = self.kubectl.run(["apply", "-f", "-", "-n", self.namespace], input_data=pvc_yaml, check=False)
            if r.returncode != 0:
                log(f"   ❌ Failed to create PVC {pvc_name} ({sc}): {r.stderr}")
                _rollback_created()
                return []
            log(f"   ✅ Created PVC {pvc_name} ({sc}) — waiting for Bound…")
            # Poll up to 60s for Bound before proceeding (otherwise jobs sit Pending)
            bound = False
            for _ in range(20):
                time.sleep(3)
                rb = self.kubectl.run(["get", "pvc", pvc_name, "-n", self.namespace,
                                      "-o", "jsonpath={.status.phase}"], check=False)
                if (rb.stdout or "").strip() == "Bound":
                    bound = True
                    break
            if not bound:
                log(f"   ❌ PVC {pvc_name} did not become Bound within 60s — download jobs would sit Pending")
                _rollback_created()
                return []
            log(f"   ✅ PVC {pvc_name} is Bound")
            created_pvcs.append(pvc_name)
            node_nfs_pvcs.append({"suffix": suffix, "pvc_name": pvc_name,
                                  "sc_name": sc, "storage_class": sc})

        if node_nfs_pvcs:
            classes = ", ".join(sorted({e["sc_name"] for e in node_nfs_pvcs}))
            log(f"   📦 Per-node storage: {len(node_nfs_pvcs)} PVCs for {len(gpu_nodes)} GPU nodes (class: {classes})")
        else:
            log("   ⚠️  No per-node cache PVCs provisioned")

        return node_nfs_pvcs

    def _delete_pvcs_best_effort(self, pvc_names, log):
        """Best-effort cleanup of PVCs created earlier in the same call."""
        for name in pvc_names:
            r = self.kubectl.run(
                ["delete", "pvc", name, "-n", self.namespace, "--ignore-not-found", "--wait=false"],
                check=False,
            )
            if r.returncode == 0:
                log(f"   🧹 Deleted PVC {name} created earlier in this run (avoiding an orphaned per-node cache)")
            else:
                log(f"   ⚠️ Could not delete PVC {name} during cleanup: {(r.stderr or '').strip()[:150]}")

    def _ensure_nfs_mount_options(self, sc_name, log=None):
        """Ensure NFS storage class has vers=3 mount option (NFSv3 fallback)."""
        if os.environ.get('SERVEIT_PREPROVISIONED_NAMESPACE', '').lower() == 'true':
            if log:
                log(f"   ℹ️ StorageClass {sc_name} is administrator-managed; mount options are unchanged")
            return
        r = self.kubectl.run(["get", "sc", sc_name, "-o", "jsonpath={.mountOptions}"], check=False)
        if r.returncode == 0 and "vers=3" not in (r.stdout or ""):
            import json as _json

            r2 = self.kubectl.run(["get", "sc", sc_name, "-o", "json"], check=False)
            if r2.returncode == 0:
                sc_obj = _json.loads(r2.stdout)
                sc_obj["mountOptions"] = ["vers=3"]
                sc_obj["metadata"] = {"name": sc_name}
                for k in ["uid", "resourceVersion", "creationTimestamp", "managedFields"]:
                    sc_obj.get("metadata", {}).pop(k, None)
                sc_obj.pop("status", None)
                # P2-11: use patch instead of delete+apply (non-destructive, rollback-safe)
                self.kubectl.run(["patch", "sc", sc_name, "--type=merge", "-p", _json.dumps({"mountOptions": ["vers=3"]})], check=False)
                if log:
                    log(f"   🔧 Patched {sc_name} with mountOptions: [vers=3]")

    def cleanup_prereqs(self, architecture: str = "aggregated", log_callback=None) -> bool:
        """
        Clean up prerequisite infrastructure.

        Args:
            architecture: 'aggregated', 'ep', or 'pd'
            log_callback: Optional callback for logging

        Returns:
            True if cleanup succeeded
        """

        def log(msg):
            if log_callback:
                log_callback(msg)

        try:
            log(f"🧹 Cleaning up prerequisite infrastructure for {architecture} architecture...")

            # Architecture-specific names
            arch_config = {
                "aggregated": {
                    "gaie_name": "gaie-aggregated-epp",
                    "gaie_pool_name": "gaie-aggregated",
                    "gateway_name": "infra-aggregated-inference-gateway",
                },
                "ep": {
                    "gaie_name": "gaie-ep-epp",
                    "gaie_pool_name": "gaie-ep",
                    "gateway_name": "infra-ep-inference-gateway",
                },
                "pd": {
                    "gaie_name": "gaie-pd-epp",
                    "gaie_pool_name": "gaie-pd",
                    "gateway_name": "infra-pd-inference-gateway",
                },
            }

            if architecture not in arch_config:
                log(f"❌ Unknown architecture: {architecture}")
                return False

            config = arch_config[architecture]

            # Delete in reverse order
            # Note: Optimizer RBAC is NOT cleaned up here (managed by optimizer deployment)
            resources = [
                ("DestinationRule", config["gaie_name"]),
                ("HTTPRoute", f"llm-d-{architecture}"),
                ("Gateway", config["gateway_name"]),
                ("InferencePool", config["gaie_pool_name"]),
                ("Deployment", config["gaie_name"]),
                ("Service", config["gaie_name"]),
                ("ConfigMap", config["gaie_name"]),
                ("ClusterRoleBinding", f"{config['gaie_pool_name']}-{self.namespace}-epp"),
                ("ClusterRole", f"{config['gaie_pool_name']}-{self.namespace}-epp"),
                ("RoleBinding", config["gaie_name"]),
                ("Role", config["gaie_name"]),
                ("ServiceAccount", config["gaie_name"]),
                # Modelserver RBAC
                ("RoleBinding", "llm-d-modelserver"),
                ("Role", "llm-d-modelserver"),
                ("ServiceAccount", "llm-d-modelserver"),
            ]
            if os.environ.get('SERVEIT_PREPROVISIONED_NAMESPACE', '').lower() == 'true':
                resources = [entry for entry in resources if entry[0] not in ('ClusterRole', 'ClusterRoleBinding')]

            for resource_type, resource_name in resources:
                cmd = ["delete", resource_type.lower(), resource_name, "--ignore-not-found=true"]

                # Namespace-scoped vs cluster-scoped
                if resource_type not in ["ClusterRole", "ClusterRoleBinding"]:
                    cmd.extend(["-n", self.namespace])

                result = self.kubectl.run(cmd, check=False)

                if result.returncode == 0 and "deleted" in result.stdout.lower():
                    log(f"   ✅ Deleted {resource_type}: {resource_name}")

            log("✅ Prerequisite cleanup complete")
            return True

        except Exception as e:
            log(f"❌ Cleanup failed: {str(e)}")
            return False


def est_pod_capacity_fmt(tokens):
    """Format a token count for human-readable output."""
    if tokens >= 1_000_000:
        return f"{tokens / 1_000_000:.1f}M"
    if tokens >= 1_000:
        return f"{tokens / 1_000:.0f}K"
    return str(tokens)


def main():
    """Main entry point for standalone execution."""
    import argparse

    parser = argparse.ArgumentParser(description="Manage ServeIt Studio prerequisite infrastructure")
    parser.add_argument("action", choices=["deploy", "check", "cleanup"], help="Action to perform")
    parser.add_argument("--namespace", default="serveit", help="Kubernetes namespace")
    parser.add_argument(
        "--architecture",
        "-a",
        default="aggregated",
        choices=["aggregated", "ep", "pd"],
        help="Architecture type (default: aggregated)",
    )

    args = parser.parse_args()

    manager = PrereqManager(namespace=args.namespace)

    if args.action == "check":
        # Check for specific architecture
        arch_config = {
            "aggregated": ("gaie-aggregated-epp", "gaie-aggregated", "infra-aggregated-inference-gateway"),
            "ep": ("gaie-ep-epp", "gaie-ep", "infra-ep-inference-gateway"),
            "pd": ("gaie-pd-epp", "gaie-pd", "infra-pd-inference-gateway"),
        }
        gaie_name, pool_name, gateway_name = arch_config[args.architecture]

        status = manager.check_prereqs_exist(gaie_name, pool_name, gateway_name)
        print(f"Prerequisite Status ({args.architecture} architecture):")
        for resource, exists in status.items():
            status_str = "✅ Exists" if exists else "❌ Missing"
            print(f"  {resource}: {status_str}")

        if all(status.values()):
            print("\n✅ All prerequisites deployed")
        else:
            print("\n⚠️  Some prerequisites are missing")

    elif args.action == "deploy":
        success = manager.deploy_prereqs(architecture=args.architecture, log_callback=print)
        if success:
            print("\n✅ Deployment successful")
        else:
            print("\n❌ Deployment failed")

    elif args.action == "cleanup":
        success = manager.cleanup_prereqs(architecture=args.architecture, log_callback=print)
        if success:
            print("\n✅ Cleanup successful")
        else:
            print("\n❌ Cleanup failed")


if __name__ == "__main__":
    main()


def is_epp_v011_plus(image: str) -> bool:
    """Check if the EPP image is v0.11.0 or newer (new plugin format).

    Version-specific differences (v0.11.0 vs earlier):
    - session-affinity-scorer marked Alpha → requires --allow-experimental-plugins
    - disagg-headers-handler removed from PD templates
    - slo-request-tracker replaced by flow-control layer
    - disagg-profile-handler: deciderPluginName → deciders.prefill
    - Sidecar: --secure-serving flag removed

    Version tags v0.11+ are modern. Unknown digests and legacy
    pins default to modern (BLIS 0.35 no longer accepts the legacy
    `disagg-headers-handler` plugin).
    """
    if not image:
        return True  # default image is v0.11.0
    # Legacy pre-v0.11.0 digest pin was treated as legacy, but BLIS
    # 0.35+ no longer registers `disagg-headers-handler` and rejects
    # any config containing it — treat the pin as modern so PD renders
    # without it and BLIS simulation passes.
    # Parse version tag (e.g., :v0.11.0, :v0.12.0)
    import re

    m = re.search(r":v(\d+)\.(\d+)", image)
    if m:
        major, minor = int(m.group(1)), int(m.group(2))
        return (major, minor) >= (0, 11)
    # Other digests or tags → assume modern
    return True
