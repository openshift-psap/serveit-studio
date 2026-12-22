"""BLIS (Blackbox Inference Simulator) integration.

Pre-screens deployment configurations in CPU simulation before GPU time is
spent: generates a blis-schemas Scenario+Deployment pair from a ServeIt test
config, runs the discrete-event simulator, and parses the Result into the
same metric shape the cluster benchmark produces.

BLIS embeds the real llm-d router (EndpointPickerConfig) and engine cost
models. Models must exist in the BLIS catalog (or an overlay); the
cluster hardware must be catalogued (e.g. h200). Simulation is skipped
with an explanatory message otherwise — it never blocks a cluster run.

Layout on shared storage (BLIS_HOME):
    blis            static linux/amd64 binary (CGO_ENABLED=0 build)
    scenarios/      example scenarios + router/ EPP configs
    runs/<run_id>/  generated per-run scenarios and Result documents
"""

import json
import math
import copy
import hashlib
import gzip
import os
import subprocess
import uuid
from typing import Optional

BLIS_HOME = os.environ.get("BLIS_HOME", "/mnt/storage/blis")

# Coefficient sets every scenario prices with (the standard list the
# blis-substrate examples use; recurrent models add cost-model-recurrent).
_COEFFICIENTS = [
    "cost-model-primitives",
    "cost-model-collectives",
    "cost-model-host-overheads",
    "cost-model-attention",
    "cost-model-recurrent",
    "cost-model-memory",
    "cost-model-fabric",
]

# Metric name -> (ServeIt report label, better-is-lower)
_RESULT_METRICS = {
    "ttft_mean_ms": ("TTFT mean (sim)", True),
    "ttft_p50_ms": ("TTFT p50 (sim)", True),
    "ttft_p90_ms": ("TTFT p90 (sim)", True),
    "ttft_p95_ms": ("TTFT p95 (sim)", True),
    "ttft_p99_ms": ("TTFT p99 (sim)", True),
    "itl_mean_ms": ("ITL mean (sim)", True),
    "itl_p50_ms": ("ITL p50 (sim)", True),
    "itl_p90_ms": ("ITL p90 (sim)", True),
    "itl_p95_ms": ("ITL p95 (sim)", True),
    "itl_p99_ms": ("ITL p99 (sim)", True),
    "e2e_mean_ms": ("E2E mean (sim)", True),
    "e2e_p95_ms": ("E2E p95 (sim)", True),
    "e2e_p99_ms": ("E2E p99 (sim)", True),
    "request_throughput": ("Throughput req/s (sim)", False),
    "scheduling_delay_mean_ms": ("Scheduling delay mean (sim)", True),
    "scheduling_delay_p95_ms": ("Scheduling delay p95 (sim)", True),
    "preemptions": ("Preemptions (sim)", True),
    "interactivity_mean": ("Interactivity tok/s/user (sim)", False),
    "step_interval_mean_ms": ("Step interval mean (sim)", True),
    "output_tok_s_per_gpu": ("Output tok/s per GPU (sim)", False),
    "total_tokens_per_second_per_gpu": ("Total tok/s per GPU (sim)", False),
    "slo_attainment": ("SLO attainment (sim)", False),
    "goodput_rps": ("Goodput req/s (sim)", False),
}

_DEFAULT_ROUTER_CONFIG = """\
# llm-d router defaults (queue + kv-utilization + prefix-cache scorers),
# the configuration the router builds when given none — written as a file
# so generated scenarios can name it explicitly.
apiVersion: llm-d.ai/v1
kind: EndpointPickerConfig
plugins:
- type: queue-scorer
- type: kv-cache-utilization-scorer
- type: prefix-cache-scorer
- type: metrics-data-source
- type: core-metrics-extractor
schedulingProfiles:
- name: default
  plugins:
  - pluginRef: queue-scorer
    weight: 2
  - pluginRef: kv-cache-utilization-scorer
    weight: 2
  - pluginRef: prefix-cache-scorer
    weight: 3
dataLayer:
  sources:
  - pluginRef: metrics-data-source
    extractors:
    - pluginRef: core-metrics-extractor
"""

_DEFAULT_PD_ROUTER_CONFIG = """\
apiVersion: llm-d.ai/v1
kind: EndpointPickerConfig
plugins:
- type: always-disagg-pd-decider
- type: disagg-profile-handler
  parameters:
    deciders:
      prefill: always-disagg-pd-decider
- type: prefill-filter
- type: decode-filter
- type: max-score-picker
schedulingProfiles:
- name: prefill
  plugins:
  - pluginRef: prefill-filter
  - pluginRef: max-score-picker
- name: decode
  plugins:
  - pluginRef: decode-filter
  - pluginRef: max-score-picker
"""


def _quantization_of(model_name: str) -> str:
    """Map the model repo name to a BLIS engine quantization."""
    m = (model_name or "").lower()
    if "nvfp4" in m or "-fp4" in m:
        return "nvfp4"
    if "fp8" in m:
        return "fp8"
    # empty = checkpoint's own dtype (the catalog graph governs) —
    # the kernel refuses invented values like bf16/fp16
    return ""


# vLLM 0.31 OpenAI-server batch defaults by device memory (arg_utils
# get_batch_defaults): the deployment passes neither flag, so these are the
# values it EFFECTIVELY runs with and the scenario must mirror.
_VLLM_DEVICE_GB = {
    "b200": 192, "b300": 192, "gb200": 192, "gb200-nvl72": 192, "h200": 141, "h100": 80,
    "h800": 80, "a100": 80, "l40s": 48, "l4": 24, "mi300x": 192,
}


def _vllm_batch_defaults(gpu_type: str, max_model_len: int, chunked: bool):
    """(max_num_batched_tokens, max_num_seqs) the deployed vLLM picks."""
    gb = _VLLM_DEVICE_GB.get((gpu_type or "h200").lower(), 80)
    if gb >= 160:
        batched, seqs = 16384, 1024
    elif gb >= 70 and "a100" not in (gpu_type or "").lower():
        batched, seqs = 8192, 1024
    else:
        batched, seqs = 2048, 256
    if not chunked:
        batched = max(max_model_len, batched)
    return min(seqs * max_model_len, batched), seqs


def _engine_settings(cfg, arch: str, gpu_type: str):
    """Mirror the values the deployment will run with.

    Templates emit a flag only when its TestConfig field is truthy; an unset
    field means vLLM's own default, which for booleans can be ON (chunked
    prefill and prefix caching both default on for decoder models). So the
    effective value is: field if set, else the engine default.
    """
    max_model_len = int(getattr(cfg, "max_model_len", 32768) or 32768)
    prefix = bool(getattr(cfg, "enable_prefix_caching", True))
    # absent flag -> vLLM default (on for decoder-only models)
    # An absent --enable-chunked-prefill flag leaves vLLM's default (ON for
    # decoder-only models); the effective value is True either way.
    chunked = True
    batched_def, seqs_def = _vllm_batch_defaults(gpu_type, max_model_len, chunked)

    shared = {
        "block_size": int(getattr(cfg, "block_size", 0) or 16),
        "kv_cache_dtype": getattr(cfg, "kv_cache_dtype", None) or "auto",
        "enable_prefix_caching": prefix,
        "enable_chunked_prefill": chunked,
        "max_model_len": max_model_len,
    }
    if getattr(cfg, "dtype", None):
        shared["dtype"] = cfg.dtype
    if getattr(cfg, "speculative_method", None):
        spec = {"method": cfg.speculative_method}
        if getattr(cfg, "speculative_num_tokens", None):
            spec["num_spec_tokens"] = int(cfg.speculative_num_tokens)
        if getattr(cfg, "speculative_model", None):
            spec["model"] = cfg.speculative_model
        shared["speculative_config"] = spec

    def _role(prefix_attr, default_gmu=0.9):
        return {
            "max_num_seqs": int(getattr(cfg, prefix_attr + "max_num_seqs", 0)
                                or getattr(cfg, "max_num_seqs", 0) or seqs_def),
            "max_num_batched_tokens": int(getattr(cfg, prefix_attr + "max_num_batched_tokens", 0)
                                          or getattr(cfg, "max_num_batched_tokens", 0) or batched_def),
            "gpu_memory_utilization": float(getattr(cfg, prefix_attr + "gpu_memory_utilization", 0)
                                            or getattr(cfg, "gpu_memory_utilization", 0) or default_gmu),
        }

    settings = {"shared": shared}
    if arch in ("pd", "ep"):
        settings["prefill"] = _role("prefill_")
        settings["decode"] = _role("decode_", 0.85)
    else:
        settings["colocated"] = _role("")
    if arch == "ep":
        settings["ep"] = {"enable_expert_parallel": True,
                          "dp": int(getattr(cfg, "data_parallel_size", 0) or 1),
                          "enable_eplb": bool(getattr(cfg, "enable_eplb", False))}
        for k in ("moe_backend", "all2all_backend"):
            if getattr(cfg, k, None):
                settings["ep"][k] = getattr(cfg, k)
    return settings


def blis_evidence_trusted(metrics_json, config=None):
    """Return whether a simulated row has complete, zero-failure horizon evidence."""
    try:
        metrics = json.loads(metrics_json) if isinstance(metrics_json, str) else metrics_json
        if not isinstance(metrics, dict):
            return False
        extra = metrics.get('additional_metrics') or {}
        fate = extra.get('fate') or {}
        fate_required = ('timed_out', 'length_capped')
        if (not isinstance(fate, dict)
                or extra.get('blis_measured_failed_requests') is None
                or any(fate.get(key) is None for key in fate_required)):
            return False
        try:
            failed = int(fate.get('timed_out', 0) or 0) + int(fate.get('length_capped', 0) or 0)
            failed += int(fate.get('failed', 0) or 0) + int(fate.get('errored', 0) or 0)
            failed = max(failed, int(extra['blis_measured_failed_requests']))
        except (TypeError, ValueError):
            return False
        if failed:
            return False
        if isinstance(config, str):
            cfg = json.loads(config)
        elif isinstance(config, dict) or config is None:
            cfg = config or {}
        else:
            from dataclasses import asdict, is_dataclass
            cfg = asdict(config) if is_dataclass(config) else vars(config)
        if cfg.get('stop_mode', 'duration') == 'max_requests':
            requested = cfg.get('max_requests')
            generated = fate.get('generated')
            return (requested is not None and requested > 0 and generated is not None
                    and int(generated) >= int(requested))
        duration = cfg.get('test_duration')
        try:
            duration_match = duration is not None and abs(float(metrics.get('configured_duration_s')) - float(duration)) < 1e-6
        except (TypeError, ValueError):
            duration_match = False
        return (metrics.get('duration_exceeded') is True or metrics.get('duration_exceeded') == 1) \
            and duration_match
    except (TypeError, ValueError, AttributeError, json.JSONDecodeError):
        return False


def _not_modelled(cfg):
    """Deployment settings BLIS does not model (warned, not silently dropped)."""
    out = []
    if getattr(cfg, "lora_enabled", False):
        out.append("lora (--enable-lora/--lora-modules)")
    if getattr(cfg, "enable_dbo", False):
        out.append("DBO (Dual Batch Overlap)")
    if getattr(cfg, "disable_custom_all_reduce", False):
        out.append("disabled custom all-reduce")
    if (getattr(cfg, 'architecture', '').lower() == 'pd'
            and any(getattr(cfg, key, False) for key in
                    ('enable_expert_parallel', 'prefill_expert_parallel', 'decode_expert_parallel'))):
        out.append('expert-parallel PD placement')
    if getattr(cfg, 'architecture', '').lower() == 'ep':
        if getattr(cfg, 'enable_eplb', False):
            out.append('EPLB (expert load balancing)')
        for field in ('moe_backend', 'all2all_backend', 'prefill_all2all_backend', 'decode_all2all_backend'):
            if getattr(cfg, field, None):
                out.append(field)
    for field in ('context_parallel_size', 'prefill_context_parallel_size', 'decode_context_parallel_size'):
        if int(getattr(cfg, field, 1) or 1) > 1:
            out.append(field)
    for field in ('kv_cache_memory_bytes', 'prefill_kv_cache_memory_bytes'):
        if getattr(cfg, field, None):
            out.append(field)
    for field in ('prefill_attention_config', 'prefill_kernel_config',
                  'speculative_extra_config', 'extra_vllm_args'):
        if getattr(cfg, field, None):
            out.append(field)
    if (getattr(cfg, 'architecture', '').lower() in ('pd', 'ep')
            and (getattr(cfg, 'speculative_method', None) or getattr(cfg, 'speculative_num_tokens', None))):
        out.append('per-role speculative decoding')
    if getattr(cfg, "enable_scale_out", False):
        out.append("enable_scale_out (kv scale-out)")
    for attr, label in (("cpu_offload_gb", "cpu offload"),
                        ("disk_offload_kv_path", "disk KV offload"),
                        ("decode_attention_config", "attention_config"),
                        ("decode_compilation_config", "compilation_config")):
        if getattr(cfg, attr, None):
            out.append(label)
    return out


class BlisRunner:
    """Thin wrapper around the blis binary for scenario generation and runs.

    Execution modes:
      local  — subprocess on this host (binary at BLIS_HOME/blis)
      remote — kubectl exec into the workload pod on the target cluster
               (binary baked into the workload image at /usr/local/bin/blis,
               with the shared-storage copy as fallback)

    Scenarios and Result documents live on shared storage so both the
    server and the workload pod see the same paths.
    """

    # in-image binary (workload-v4+); the pod's /mnt/storage is node-local,
    # so the server-side shared-storage copy is NOT visible there
    # in-image binary (workload-v4+); the pod's /mnt/storage is node-local,
    # so the server-side shared-storage copy is NOT visible there
    REMOTE_BINARY_FALLBACK = "/usr/local/bin/blis"

    # Catalog overlays: the repo ships entries the embedded catalog lacks
    # (deployed with the code — no manual staging); the shared-storage dir
    # extends/overrides for models added ad hoc on an install.
    REPO_OVERLAY_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "blis-overlay")
    STORAGE_OVERLAY_DIR = os.path.join(BLIS_HOME, "catalog-overlay")

    @property
    def OVERLAY_DIR(self):  # noqa: N802 — kept for call-site compatibility
        if os.path.isdir(os.path.join(self.STORAGE_OVERLAY_DIR, "models")):
            return self.STORAGE_OVERLAY_DIR
        if os.path.isdir(os.path.join(self.REPO_OVERLAY_DIR, "models")):
            return self.REPO_OVERLAY_DIR
        return None

    def __init__(self, log=None, blis_home=None, kubectl=None, namespace=None, pod_name=None):
        self.home = blis_home or BLIS_HOME
        self.binary = os.path.join(self.home, "blis")
        self.scenarios_dir = os.path.join(self.home, "scenarios")
        self._log = log or (lambda msg, level="info": None)
        # remote mode: kubectl runner + workload pod on the target cluster
        self.kubectl = kubectl
        self.namespace = namespace
        self.pod_name = pod_name
        # Last command line handed to the simulator (populated by run /
        # run_replay). Callers record it in the report; no monkeypatching.
        self.last_command = None
        # Text of the workload spec used, when one was generated (parallel
        # shapes) and of the EPP router config the scenario references.
        # Both are shown alongside the command in the report.
        self.last_workload_spec = None
        self.last_epp_config = None
        self.last_epp_config_name = None
        # Mirrored engine settings written into the scenario, deployment
        # settings BLIS cannot model, and P/D instance counts
        self.last_engine_settings = None
        self.last_not_modelled = []
        self._remote_attempt_dirs = []
        self.last_scenario_arch = None
        self.last_instance_counts = (0, 0)

    @property
    def remote(self):
        return bool(self.kubectl and self.pod_name)

    # -- environment ----------------------------------------------------

    def available(self) -> bool:
        if self.remote:
            return True  # workload pod guarantees the binary (image or NFS)
        return os.path.isfile(self.binary) and os.access(self.binary, os.X_OK)

    def _cleanup_remote_attempt(self, directory):
        """Stop attempt-scoped simulators and remove their staging directory."""
        if not self.remote or not directory or not directory.startswith('/tmp/blis-runs/'):
            return
        import shlex
        marker = directory.rsplit('/', 1)[-1]
        command = f'pkill -f "[b]lis .*blis-runs/{marker}" 2>/dev/null || true; rm -rf {shlex.quote(directory)}'
        try:
            self.kubectl.run(["exec", self.pod_name, "-n", self.namespace,
                              "--", "bash", "-c", command],
                             check=False, timeout=30)
        except Exception as exc:
            self._log(f"BLIS: could not clean remote attempt directory: {exc}", "warn")

    def _cleanup_local_artifacts(self, out_file):
        """Best-effort removal of local transfer artifacts next to out_file.

        The result document and the gz/raw/retry copies are scratch: the
        parsed metrics are what the run keeps (DB + report), and nothing
        re-reads these files. They can be tens of MB per attempt. The
        scenario yaml and .stderr.log are kept for MLflow provenance and
        failure diagnosis.
        """
        directory = os.path.dirname(out_file)
        base = os.path.basename(out_file)
        if not directory or not base:
            return
        try:
            for entry in os.listdir(directory):
                if entry == base or (entry.startswith(base + ".")
                                     and entry != base + ".stderr.log"):
                    try:
                        os.unlink(os.path.join(directory, entry))
                    except OSError:
                        pass
        except OSError:
            pass

    def _cleanup_remote_files(self, paths):
        """Best-effort removal of attempt-owned files from the workload pod."""
        if not self.remote or not paths:
            return
        try:
            self.kubectl.run(["exec", self.pod_name, "-n", self.namespace, "--",
                              "rm", "-f", *paths], check=False, timeout=30)
        except Exception as exc:
            self._log(f"BLIS: could not remove remote result files: {exc}", "warn")

    def _exec_result_file(self, args, out_file, timeout=600, stop_check=None):
        """Execute writing the Result to a file, then copy it back.

        A Result with thousands of request rows is ~10 MB of JSON; streaming
        that through kubectl exec's stdout intermittently dies with
        'error reading from error stream: unexpected EOF' (client-go v2
        stream). Writing to a file inside the pod keeps exec stdout to a
        single EXIT line, and the copy is a plain file transfer.
        """
        if not self.remote:
            cmd = [self.binary] + args
            if stop_check is not None:
                from core.k8s_utils import _run_stoppable
                return _run_stoppable(cmd, None, False, timeout, None, stop_check)
            return subprocess.run(cmd, capture_output=True,
                                  text=True, timeout=timeout)
        import shlex
        # out_file is a *server-side* path; /mnt/storage is not mounted in
        # the workload pod, so the pod writes under /tmp and we copy back
        _base = os.path.basename(out_file)
        attempt = uuid.uuid4().hex
        remote_out = f"/tmp/{_base}.{attempt}.pod.json"
        remote_err = f"/tmp/{_base}.{attempt}.pod.stderr"
        remote_files = [remote_out, remote_err, remote_out + '.gz']
        self._last_remote_result_files = remote_files
        cmd_str = (
            'B=$(command -v blis || echo ' + shlex.quote(self.REMOTE_BINARY_FALLBACK) + '); '
            '"$B" ' + " ".join(shlex.quote(a) for a in args) +
            ' > ' + shlex.quote(remote_out) +
            ' 2> ' + shlex.quote(remote_err) + '; echo "EXIT:$?"'
        )
        r = self.kubectl.run(
            ["exec", self.pod_name, "-n", self.namespace, "--", "bash", "-c", cmd_str],
            check=False, timeout=timeout, stop_check=stop_check,
        )
        rc = 1
        for line in (r.stdout or "").splitlines() if r.returncode == 0 else ():
            if line.startswith("EXIT:"):
                try:
                    rc = int(line.split(":", 1)[1].strip())
                except ValueError:
                    rc = 1
        err_text = ""
        try:
            er = self.kubectl.run(
                ["exec", self.pod_name, "-n", self.namespace, "--", "cat", remote_err],
                check=False, timeout=120)
            err_text = er.stdout or ""
        except Exception:
            pass
        stdout_text = ""
        if rc == 0:
            # The Result for a high-concurrency run is ~70 MB of JSON. A
            # plain `kubectl cp` of that tar stream intermittently truncates
            # while returning success-like output, which surfaced as
            # "result parse failed: Unterminated string" on 2 of 10 cycles
            # (run 327). Compress in the pod first, verify the copy's exit
            # code, and fall back to the raw transfer before giving up.
            _gz_remote = remote_out + ".gz"
            _gz_local = out_file + f".{attempt}.gz"
            _copied = False
            try:
                # gzip INSIDE the pod, then kubectl cp the archive file —
                # no large JSON crosses an exec stdout stream.
                self.kubectl.run(
                    ["exec", self.pod_name, "-n", self.namespace, "--",
                     "gzip", "-kf", remote_out],
                    check=False, timeout=timeout)
                cr = self.kubectl.run(
                    ["cp", f"{self.pod_name}:{_gz_remote}", _gz_local,
                     "-n", self.namespace], check=False, timeout=timeout)
                if getattr(cr, "returncode", 1) == 0 and os.path.isfile(_gz_local):
                    with gzip.open(_gz_local, "rb") as f:
                        stdout_text = f.read().decode("utf-8", "replace")
                    _copied = True
            except (OSError, ValueError, EOFError):
                _copied = False
            if not _copied:
                try:
                    raw_local = out_file + f".{attempt}.raw"
                    cr = self.kubectl.run(
                        ["cp", f"{self.pod_name}:{remote_out}", raw_local,
                          "-n", self.namespace], check=False, timeout=timeout)
                    if getattr(cr, "returncode", 1) == 0:
                        with open(raw_local) as f:
                            stdout_text = f.read()
                except OSError:
                    stdout_text = ""
            else:
                try:
                    with open(out_file, "w") as f:
                        f.write(stdout_text)
                except OSError:
                    pass
            if stdout_text:
                try:
                    json.loads(stdout_text)
                except json.JSONDecodeError as e:
                    # Truncated transfer: try the raw copy once more.
                    try:
                        raw_local = out_file + f".{attempt}.retry"
                        cr = self.kubectl.run(
                            ["cp", f"{self.pod_name}:{remote_out}", raw_local,
                              "-n", self.namespace], check=False,
                            timeout=timeout)
                        if getattr(cr, "returncode", 1) == 0:
                            with open(raw_local) as f:
                                stdout_text = f.read()
                        else:
                            stdout_text = ""
                    except OSError:
                        stdout_text = ""
                    if stdout_text:
                        try:
                            json.loads(stdout_text)
                        except json.JSONDecodeError:
                            self._log(
                                "BLIS: Result transfer is truncated "
                                f"({e}); retrying the copy did not help", "warn")
        class _R:
            pass
        o = _R()
        o.returncode = rc
        o.stdout = stdout_text
        o.stderr = err_text
        return o

    def _exec(self, args, timeout=600):
        if self.remote:
            import shlex
            # prefer the in-image binary; fall back to the shared-storage
            # copy for workload pods built before BLIS was baked in
            cmd_str = (
                'B=$(command -v blis || echo ' + shlex.quote(self.REMOTE_BINARY_FALLBACK) + '); '
                '"$B" ' + " ".join(shlex.quote(a) for a in args)
            )
            return self.kubectl.run(
                ["exec", self.pod_name, "-n", self.namespace, "--", "bash", "-c", cmd_str],
                check=False, timeout=timeout,
            )
        cmd = [self.binary] + args
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)

    def ensure_default_router(self):
        """Write the default colocated router config if missing."""
        rdir = os.path.join(self.scenarios_dir, "router")
        os.makedirs(rdir, exist_ok=True)
        rpath = os.path.join(rdir, "default-colocated.yaml")
        if not os.path.isfile(rpath):
            with open(rpath, "w") as f:
                f.write(_DEFAULT_ROUTER_CONFIG)
        return rpath

    # -- resolution -----------------------------------------------------

    def resolve_model(self, model_name: str):
        """Resolve a ServeIt model name to a BLIS catalog identity.

        Tries the full HF name, the repo basename, and progressively
        de-quantized variants. Returns the catalog identity or None.
        """
        if not model_name:
            return None
        candidates = [model_name]
        base = model_name.split("/")[-1]
        if base != model_name:
            candidates.append(base)
        # strip common quant suffixes from the basename
        for suffix in ("-FP8-dynamic", "-FP8-Dynamic", "-fp8", "-FP8",
                       "-nvfp4", "-NVFP4", "-bf16", "-GPTQ-Int4"):
            if base.endswith(suffix):
                candidates.append(base[: -len(suffix)])
                break
        seen = set()
        # Prefer the binary's own catalog: an unrelated stale overlay can
        # invalidate the entire catalog even when the requested model exists.
        for cand in candidates:
            for variant in (cand, cand.lower()):
                if variant in seen:
                    continue
                seen.add(variant)
                r = self._exec(["catalog", "resolve", "--model", variant, "--json"])
                if r.returncode != 0:
                    continue
                try:
                    out = json.loads(r.stdout)
                except json.JSONDecodeError:
                    continue
                if out.get("identity"):
                    self._selected_overlay = None
                    return out["identity"]
        # Fall back to local catalog overlays for models absent from the binary
        # (resolve has no --catalog-overlay flag, so check the directory)
        overlay_models = os.path.join(self.OVERLAY_DIR, "models") if self.OVERLAY_DIR else None
        if overlay_models and os.path.isdir(overlay_models):
            for cand in candidates:
                for variant in (cand, cand.lower()):
                    d = os.path.join(overlay_models, variant)
                    if os.path.isdir(d) and os.path.isfile(os.path.join(d, "graph.yaml")):
                        self._selected_overlay = self.OVERLAY_DIR
                        return variant
            # source-repo match against overlay model.yaml files
            try:
                import glob as _glob
                import yaml as _yaml
                for my in _glob.glob(os.path.join(overlay_models, "*", "model.yaml")):
                    try:
                        repo = ((_yaml.safe_load(open(my) or {}).get("source") or {}).get("repo") or "").lower()
                    except Exception:
                        continue
                    if repo and repo in (model_name.lower(),):
                        self._selected_overlay = self.OVERLAY_DIR
                        return os.path.basename(os.path.dirname(my))
            except ImportError:
                pass
        return None

    def hardware_supported(self, gpu_type: str) -> bool:
        if not gpu_type:
            return False
        r = self._exec(["catalog", "resolve", "--chip", gpu_type.lower(), "--json"])
        if r.returncode != 0:
            return False
        try:
            return bool(json.loads(r.stdout).get("identity"))
        except json.JSONDecodeError:
            return False

    # -- scenario generation ---------------------------------------------

    def generate_scenario(self, cfg, name: str, out_dir: str,
                          gpu_type: str = "h200", gpus_per_node: int = 8,
                          epp_config=None, cluster_nodes: int = None,
                          fabric: str = None, host_memory_gib: int = None):
        """Write a Scenario+Deployment YAML for an aggregated deployment.

        cfg is any object with the ServeIt test-config fields (model_name,
        tensor_parallelism, replicas/prefill_pods, max_model_len,
        max_num_seqs, max_num_batched_tokens, block_size, isl, osl, ...).

        epp_config is ServeIt's EndpointPickerConfig dict (the same document
        deployed as the gaie configmap, including calibrated affinity
        parameters). When given it is written beside the scenario and the
        embedded llm-d router runs OUR routing policy; otherwise an
        architecture-appropriate fallback applies.

        Returns the scenario file path, or None when the model is not in
        the catalog (caller logs and skips simulation).
        """
        model = self.resolve_model(getattr(cfg, "model_name", ""))
        if not model:
            return None
        if not self.hardware_supported(gpu_type):
            self._log(f"BLIS: hardware '{gpu_type}' not in catalog — skipping simulation", "warn")
            return None
        if int(getattr(cfg, 'pipeline_parallel_size', 1) or 1) != 1:
            self._log('BLIS: pipeline parallelism is not mapped by this integration', 'warn')
            return None

        os.makedirs(out_dir, exist_ok=True)
        self.ensure_default_router()
        # router configs resolve relative to the run's scenarios dir —
        # stage the default beside the generated scenario
        run_router_dir = os.path.join(out_dir, "router")
        os.makedirs(run_router_dir, exist_ok=True)
        run_router = os.path.join(run_router_dir, "default-colocated.yaml")
        if not os.path.isfile(run_router):
            with open(run_router, "w") as f:
                f.write(_DEFAULT_ROUTER_CONFIG)
        arch = (getattr(cfg, "architecture", "aggregated") or "aggregated").lower()
        unsupported = _not_modelled(cfg)
        if unsupported:
            self._log('BLIS: unsupported deployment settings: ' + ', '.join(unsupported), 'warn')
            return None
        router_ref = "router/default-colocated.yaml"
        if arch in ("pd", "ep"):
            router_ref = "router/default-pd.yaml"
            with open(os.path.join(out_dir, router_ref), "w") as f:
                f.write(_DEFAULT_PD_ROUTER_CONFIG)
        if epp_config:
            # OUR EPP config: same llm-d.ai/v1 EndpointPickerConfig the
            # pipeline deploys as the gaie configmap (calibrated scorers,
            # affinity filter, scheduling profiles). The embedded router
            # in the simulator runs this policy.
            try:
                import yaml as _yaml
                epp_text = _yaml.safe_dump(epp_config, sort_keys=False)
            except ImportError:
                epp_text = json.dumps(epp_config, indent=2)
            router_name = f"serveit-epp-{hashlib.sha256(epp_text.encode()).hexdigest()[:16]}.yaml"
            our_router = os.path.join(run_router_dir, router_name)
            with open(our_router, "w") as f:
                f.write(epp_text)
            router_ref = f"router/{router_name}"

        self.last_scenario_arch = arch
        es = _engine_settings(cfg, arch, gpu_type)
        self.last_engine_settings = es
        self.last_not_modelled = _not_modelled(cfg)
        sh = es["shared"]
        quant = _quantization_of(getattr(cfg, "model_name", ""))
        host_memory = f"\n  host_memory_gib: {int(host_memory_gib)}" if host_memory_gib else ""

        def engine_block(d, indent=6):
            pad = " " * indent
            lines = [f"{pad}quantization: {quant}"]
            for k in ("dtype", "kv_cache_dtype", "enable_prefix_caching",
                      "enable_chunked_prefill", "block_size",
                      "max_num_batched_tokens", "max_num_seqs",
                      "max_model_len", "gpu_memory_utilization"):
                if k in d:
                    lines.append(f"{pad}{k}: {json.dumps(d[k])}")
            if "enable_eplb" in d:
                lines.append(f"{pad}enable_eplb: {json.dumps(d['enable_eplb'])}")
            for k in ("moe_backend", "all2all_backend"):
                if k in d:
                    lines.append(f"{pad}{k}: {json.dumps(d[k])}")
            if "speculative_config" in d:
                lines.append(f"{pad}speculative_config:")
                for kk, vv in d["speculative_config"].items():
                    lines.append(f"{pad}  {kk}: {json.dumps(vv)}")
            return "\n".join(lines)

        # ── P/D disaggregated: one pool per role, never sharing nodes ──
        if arch in ("pd", "ep"):
            tp_p = int(getattr(cfg, "prefill_tp", 0) or getattr(cfg, "tensor_parallelism", 1) or 1)
            tp_d = int(getattr(cfg, "decode_tp", 0) or getattr(cfg, "tensor_parallelism", 1) or 1)
            pods_p = int(getattr(cfg, "prefill_replicas", 0) or 0)
            pods_d = int(getattr(cfg, "decode_replicas", 0) or 0)
            if pods_p < 1 or pods_d < 1:
                self._log("BLIS: PD scenario needs prefill/decode replica counts — "
                          "falling back to a colocated scenario", "warn")
                return None
            else:
                connector = getattr(cfg, 'kv_connector', None) or 'NixlConnector'
                if connector not in ('NixlConnector', 'NixlPullConnector'):
                    self._log(f"BLIS: unsupported KV connector '{connector}'", 'warn')
                    return None
                # Place TP groups deterministically on the available nodes;
                # unlike separate node pools, P/D may share a physical host.
                if tp_p > gpus_per_node or tp_d > gpus_per_node:
                    self._log('BLIS: multi-node P/D TP placement is not mapped', 'warn')
                    return None
                minimum_nodes = math.ceil((tp_p * pods_p + tp_d * pods_d) / gpus_per_node)
                total_nodes = int(cluster_nodes or minimum_nodes)
                if total_nodes < minimum_nodes:
                    self._log('BLIS: selected cluster cannot fit the P/D GPU groups', 'warn')
                    return None
                free = [gpus_per_node] * total_nodes
                placements = {'prefill': [], 'decode': []}
                groups = sorted([('prefill', tp_p)] * pods_p + [('decode', tp_d)] * pods_d,
                                key=lambda item: -item[1])
                for role, width in groups:
                    node = next((i for i, available in enumerate(free) if available >= width), None)
                    if node is None:
                        self._log('BLIS: selected cluster cannot place the P/D GPU groups', 'warn')
                        return None
                    start = gpus_per_node - free[node]
                    placements[role].extend((node, gpu) for gpu in range(start, start + width))
                    free[node] -= width
                nodes_p = len({node for node, _ in placements['prefill']})
                nodes_d = len({node for node, _ in placements['decode']})
                if total_nodes > 1 and not fabric:
                    self._log("BLIS: multi-node P/D needs a known inter-node fabric", "warn")
                    return None
                fabric_line = f'\n  fabric: {fabric}' if fabric else ''
                def placement_block(role):
                    return '\n'.join(f'      - {{node: {node}, gpu: {gpu}}}'
                                     for node, gpu in placements[role])
                eng_p = {**sh, **es["prefill"]}
                eng_d = {**sh, **es["decode"]}
                dp = int(getattr(cfg, 'data_parallel_size', 0) or 1)
                if arch == 'ep' and dp > 1:
                    self._log('BLIS: DP+EP disaggregation requires verified per-role layout; skipping', 'warn')
                    return None
                ep_enabled = bool(getattr(cfg, 'enable_expert_parallel', False)) and arch == 'ep'
                p_ep = getattr(cfg, 'prefill_expert_parallel', None)
                d_ep = getattr(cfg, 'decode_expert_parallel', None)
                p_ep = bool(p_ep) if p_ep is not None else ep_enabled and tp_p > 1
                d_ep = bool(d_ep) if d_ep is not None else ep_enabled and tp_d > 1
                self.last_instance_counts = (pods_p, pods_d)
                scenario = f"""\
kind: Scenario
name: {name}
engine:
  kind: vllm
model: {model}
coefficients: [{', '.join(_COEFFICIENTS)}]
cluster:
  hardware: {gpu_type.lower()}
  nodes: {total_nodes}
  gpus_per_node: {gpus_per_node}{host_memory}{fabric_line}
---
kind: Deployment
name: {name}
pools:
  - role: prefill
    nodes: {nodes_p}
    gpu_placements:
{placement_block('prefill')}
    parallel:
      tp: {tp_p}
      pp: 1
      dp: 1
      enable_expert_parallel: {json.dumps(p_ep)}
    engine:
{engine_block(eng_p, 6)}
  - role: decode
    nodes: {nodes_d}
    gpu_placements:
{placement_block('decode')}
    parallel:
      tp: {tp_d}
      pp: 1
      dp: 1
      enable_expert_parallel: {json.dumps(d_ep)}
    engine:
{engine_block(eng_d, 6)}
pd_transfer:
  connector: {connector}
"""
                scenario += (f"\nrouter:\n  endpoint_picker_config: {router_ref}\n"
                             '  epp_flags: ["--endpoint-selector=llm-d.ai/inference-serving=true", "--endpoint-target-ports=8000", "--allow-experimental-plugins"]\n')
                path = os.path.join(out_dir, f"{name}.yaml")
                with open(path, "w") as f:
                    f.write(scenario)
                return path

        # ── colocated (aggregated / EP) ──
        tp = int(getattr(cfg, "tensor_parallelism", 1) or 1)
        if int(getattr(cfg, 'data_parallel_size', 1) or 1) > 1 or getattr(cfg, 'enable_expert_parallel', False):
            self._log('BLIS: aggregated DP/expert-parallel placement is not mapped', 'warn')
            return None
        replicas = int(getattr(cfg, "prefill_pods", None)
                       or getattr(cfg, "replicas", 1)
                       or getattr(cfg, "single_test_replicas", 1) or 1)
        total_gpus = tp * replicas
        if cluster_nodes and total_gpus > int(cluster_nodes) * gpus_per_node:
            self._log('BLIS: selected cluster cannot fit the aggregated GPU groups', 'warn')
            return None
        if not cluster_nodes or int(cluster_nodes) < 1:
            cluster_nodes = max(1, math.ceil(total_gpus / max(gpus_per_node, 1)))
        cluster_nodes = int(cluster_nodes)
        nodes = cluster_nodes
        self.last_instance_counts = (0, 0)

        if cluster_nodes > 1 and not fabric:
            self._log("BLIS: multi-node simulation needs a known fabric and link speed", "warn")
            return None
        # A single-node deployment never crosses the inter-node fabric.
        _fabric = f"\n  fabric: {fabric}" if fabric and cluster_nodes > 1 else ""
        ep = es.get("ep") or {}
        dp = int(ep.get("dp") or 1)
        if "enable_eplb" in ep:
            ep["enable_eplb"] = bool(ep["enable_eplb"])
        parallel_extra = (f"\n      dp: {dp}"
                          f"\n      enable_expert_parallel: {json.dumps(bool(ep.get('enable_expert_parallel', False)))}")
        engine = {**sh, **es["colocated"], **{k: v for k, v in ep.items()
                                              if k in ("enable_eplb", "moe_backend", "all2all_backend")}}

        scenario = f"""\
kind: Scenario
name: {name}
engine:
  kind: vllm
model: {model}
coefficients: [{', '.join(_COEFFICIENTS)}]
cluster:
  hardware: {gpu_type.lower()}
  nodes: {cluster_nodes}
  gpus_per_node: {gpus_per_node}{host_memory}{_fabric}
---
kind: Deployment
name: {name}
pools:
  - role: colocated
    nodes: {nodes}
    parallel:
      tp: {tp}
      pp: 1{parallel_extra}
    engine:
{engine_block(engine, 6)}
"""
        # Real requests pass through the configured EPP even with one replica.
        scenario += (f"\nrouter:\n  endpoint_picker_config: {router_ref}\n"
                     '  epp_flags: ["--endpoint-selector=llm-d.ai/inference-serving=true", "--endpoint-target-ports=8000", "--allow-experimental-plugins"]\n')

        path = os.path.join(out_dir, f"{name}.yaml")
        with open(path, "w") as f:
            f.write(scenario)
        return path

    # -- execution --------------------------------------------------------

    def _record_scenario_epp(self, scenario_path):
        """Store the EndpointPickerConfig the scenario points at (post-fallback)."""
        self.last_epp_config = None
        self.last_epp_config_name = None
        try:
            with open(scenario_path) as f:
                _scn = f.read()
            import re as _re
            m = _re.search(r"endpoint_picker_config:\s*(\S+)", _scn)
            if not m:
                return
            ref = m.group(1)
            path = os.path.join(os.path.dirname(scenario_path), ref)
            with open(path) as f:
                self.last_epp_config = f.read()
            self.last_epp_config_name = ref
        except OSError:
            self.last_epp_config = None

    def _stage_catalog_overlay(self, overlay, pod_scenarios_dir):
        """Stage an overlay in a fresh remote directory; never reuse stale files."""
        if not overlay:
            return None
        if not os.path.isdir(overlay):
            raise ValueError(f'BLIS: catalog overlay not found: {overlay}')
        if not self.remote:
            return overlay
        dest = f'{pod_scenarios_dir}/catalog-overlay-{uuid.uuid4().hex}'
        staged = self.kubectl.run(['cp', overlay, f'{self.pod_name}:{dest}',
                                   '-n', self.namespace], check=False, timeout=300)
        if staged.returncode != 0:
            raise ValueError('BLIS: catalog overlay transfer failed')
        return dest

    def _new_remote_scenario_dir(self):
        """Allocate an isolated staging directory for one simulation attempt."""
        directory = f'/tmp/blis-runs/{uuid.uuid4().hex}'
        staged = self.kubectl.run(['exec', self.pod_name, '-n', self.namespace, '--',
                                   'mkdir', '-p', directory + '/router'], check=False)
        if staged.returncode:
            self._log('BLIS: scenario staging directory failed', 'warn')
            return None
        return directory

    def run(self, scenario_path: str, scenario_name: str, cfg,
            seed: int = 42, timeout: int = 900, instances: int = None,
            stop_check=None):
        """Run once, always cleaning attempt-owned remote state."""
        self._remote_attempt_dirs = []
        try:
            return self._run_attempt(scenario_path, scenario_name, cfg,
                                     seed=seed, timeout=timeout, instances=instances,
                                     stop_check=stop_check)
        finally:
            for directory in self._remote_attempt_dirs:
                self._cleanup_remote_attempt(directory)
            self._remote_attempt_dirs = []

    def _run_attempt(self, scenario_path: str, scenario_name: str, cfg,
                     seed: int = 42, timeout: int = 900, instances: int = None,
                     stop_check=None):
        """Run the simulator with the workload derived from cfg.

        Returns the parsed Result dict, or None on failure (with the
        error logged).
        """
        if not self.available():
            self._log("BLIS: binary not found — skipping simulation", "warn")
            return None

        isl = int(getattr(cfg, "isl", 2048) or 2048)
        osl = int(getattr(cfg, "osl", 512) or 512)
        isl_stdev = int(getattr(cfg, "isl_stdev", 0) or 0)
        osl_stdev = int(getattr(cfg, "osl_stdev", 0) or 0)
        qps = float(getattr(cfg, "request_rate", None) or getattr(cfg, "qps", 10) or 10)
        rate_type = getattr(cfg, "request_type", None) or getattr(cfg, "rate_type", "concurrent") or "concurrent"
        duration = int(getattr(cfg, "test_duration", 300) or 300)
        max_requests = int(getattr(cfg, "max_requests", 0) or 0)
        if getattr(cfg, 'parallel_workloads', None) and getattr(cfg, 'stop_mode', 'duration') == 'max_requests':
            self._log('BLIS: max-request stopping for parallel workloads is not mapped', 'warn')
            return None
        # Duration-based closed-loop runs may complete many requests per
        # user; a low cap would stop before the requested horizon.
        if getattr(cfg, 'stop_mode', 'duration') == 'max_requests':
            if max_requests <= 0:
                raise ValueError('BLIS max-request stopping requires a positive request count')
            num_requests = max_requests
        else:
            concurrency = int(getattr(cfg, 'num_users', 0) or getattr(cfg, 'concurrency', 0) or 1)
            if str(rate_type).lower() == 'concurrent':
                num_requests = max(1000, concurrency * duration * 100)
            else:
                num_requests = max(1000, int(qps * duration * 5))
        prefix_tokens = int(getattr(cfg, "prefix_tokens", 0) or 0)

        out_file = os.path.splitext(scenario_path)[0] + ".result.json"
        if not scenario_name.endswith(".yaml"):
            scenario_name += ".yaml"

        # Remote mode: /mnt/storage is NOT shared between the server and
        # the target cluster — stage the scenario (and any router config
        # it references) onto the workload pod, and parse the Result
        # document from stdout so nothing needs copying back.
        pod_scenarios_dir = None
        if self.remote:
            pod_scenarios_dir = self._new_remote_scenario_dir()
            if not pod_scenarios_dir:
                return None
            self._remote_attempt_dirs.append(pod_scenarios_dir)
            staged = self.kubectl.run(
                ["cp", scenario_path,
                  f"{self.pod_name}:{pod_scenarios_dir}/{scenario_name}",
                  "-n", self.namespace], check=False, timeout=120)
            if staged.returncode != 0:
                self._log("BLIS: scenario transfer failed", "warn")
                return None
            import re as _re
            with open(scenario_path) as f:
                _scn = f.read()
            _m = _re.search(r"endpoint_picker_config:\s*(\S+)", _scn)
            if _m:
                _ref = _m.group(1).strip("\"'")
                _local_router = os.path.join(os.path.dirname(scenario_path), _ref)
                if not os.path.isfile(_local_router):
                    self._log(f"BLIS: EPP configuration not found: {_local_router}", "warn")
                    return None
                if os.path.isfile(_local_router):
                    staged = self.kubectl.run(
                        ["exec", self.pod_name, "-n", self.namespace, "--",
                         "mkdir", "-p",
                         f"{pod_scenarios_dir}/{os.path.dirname(_ref) or '.'}"],
                        check=False)
                    if staged.returncode != 0:
                        self._log("BLIS: EPP directory staging failed", "warn")
                        return None
                    staged = self.kubectl.run(
                        ["cp", _local_router,
                         f"{self.pod_name}:{pod_scenarios_dir}/{_ref}",
                         "-n", self.namespace], check=False, timeout=120)
                    if staged.returncode != 0:
                        self._log("BLIS: EPP configuration transfer failed", "warn")
                        return None

        scenarios_dir = pod_scenarios_dir or os.path.dirname(scenario_path)
        # parallel-workload shapes run via a BLIS workload spec (one
        # closed-loop client per shape) instead of single-shape flags
        workload_spec_flag = None
        if getattr(cfg, "parallel_workloads", None):
            spec_path = BlisRunner.build_workload_spec(
                cfg.parallel_workloads,
                duration_s=duration,
                out_dir=os.path.dirname(scenario_path),
                max_model_len=int(getattr(cfg, "max_model_len", 0) or 0) or None,
                filename=f'serveit-workload-spec-{uuid.uuid4().hex}.yaml')
            if spec_path:
                try:
                    with open(spec_path) as _f:
                        self.last_workload_spec = _f.read()
                except OSError:
                    self.last_workload_spec = None
                if self.remote:
                    staged = self.kubectl.run(
                        ["cp", spec_path,
                         f"{self.pod_name}:{pod_scenarios_dir}/serveit-workload-spec.yaml",
                          "-n", self.namespace], check=False, timeout=120)
                    if staged.returncode != 0:
                        self._log("BLIS: workload specification transfer failed", "warn")
                        return None
                    workload_spec_flag = f"{pod_scenarios_dir}/serveit-workload-spec.yaml"
                else:
                    workload_spec_flag = spec_path
        overlay_flag = self._stage_catalog_overlay(getattr(self, '_selected_overlay', None), pod_scenarios_dir)
        args = [
            "run",
            "--scenarios", scenarios_dir,
            "--scenario", scenario_name,
            "--seed", str(seed),
        ]
        if workload_spec_flag:
            args += ["--workload-spec", workload_spec_flag,
                     "--horizon", str(duration * 1_000_000)]
        else:
            args += [
                "--prompt-tokens", str(isl),
                "--prompt-tokens-min", str(int(getattr(cfg, 'isl_min', None) or max(1, isl - 2 * isl_stdev))),
                "--prompt-tokens-max", str(int(getattr(cfg, 'isl_max', None) or (isl + 2 * isl_stdev))),
                "--prompt-tokens-stdev", str(isl_stdev),
                "--output-tokens", str(osl),
                "--output-tokens-min", str(int(getattr(cfg, 'osl_min', None) or max(1, osl - 2 * osl_stdev))),
                "--output-tokens-max", str(int(getattr(cfg, 'osl_max', None) or (osl + 2 * osl_stdev))),
                "--output-tokens-stdev", str(osl_stdev),
                "--num-requests", str(num_requests),
            ]
            if getattr(cfg, "stop_mode", "duration") != "max_requests":
                args += ["--horizon", str(duration * 1_000_000)]
        if overlay_flag:
            args += ["--catalog-overlay", overlay_flag]
        if not self.remote:
            args += ["--output", out_file]
        if not workload_spec_flag:
            if rate_type == "concurrent":
                args += ["--concurrency", str(int(qps))]
            else:
                args += ["--rate", str(qps)]
        if prefix_tokens > 0:
            args += ["--prefix-tokens", str(prefix_tokens)]
        # instance count: multiple replicas pack onto the scenario's nodes.
        # Explicit param wins; the attribute chain is a fallback with None
        # defaults (a truthy default like 1 short-circuits the or-chain
        # when the recipe config lacks the field — run 253 simulated a
        # single instance because getattr(cfg, "replicas", 1) returned the
        # default 1 and single_test_replicas was never reached).
        _arch = (getattr(self, "last_scenario_arch", None)
                 or getattr(cfg, "architecture", "aggregated") or "aggregated").lower()
        _pre, _dec = getattr(self, "last_instance_counts", (0, 0))
        if _arch in ("pd", "ep") and int(_pre) > 0 and int(_dec) > 0:
            # Dissaggregated: every instance is prefill or decode and the
            # per-role counts must add up to --num-instances
            args += ["--prefill-instances", str(int(_pre)),
                     "--decode-instances", str(int(_dec)),
                     "--num-instances", str(int(_pre) + int(_dec)),
                     "--pd-transfer-contention"]
        else:
            _rep = instances or getattr(cfg, "prefill_pods", None) \
                or getattr(cfg, "replicas", None) \
                or getattr(cfg, "single_test_replicas", None) or 1
            if int(_rep) > 1:
                args += ["--num-instances", str(int(_rep))]

        self._record_scenario_epp(scenario_path)
        self.last_command = " ".join(str(a) for a in args)
        self._last_remote_result_files = []
        try:
            try:
                r = self._exec_result_file(args, out_file, timeout=timeout,
                                           stop_check=stop_check)
            except subprocess.TimeoutExpired:
                self._log(f"BLIS: simulation timed out after {timeout}s", "warn")
                return None
        finally:
            self._cleanup_remote_files(getattr(self, '_last_remote_result_files', []))
            self._last_remote_result_files = []

        if r.returncode != 0:
            _err = r.stderr or r.stdout or ""
            # Warnings dominate the head of stderr; the actual error is at
            # the tail. Persist the full text next to the scenario and log
            # the tail so failures are diagnosable.
            _err_path = out_file + ".stderr.log"
            try:
                with open(_err_path, "w") as f:
                    f.write(_err)
            except OSError:
                _err_path = None
            _tail = " | ".join(
                ln.strip() for ln in _err.strip().splitlines()[-3:] if ln.strip()
            )
            self._log(
                f"BLIS: run failed (exit {r.returncode}"
                f"{', full stderr: ' + _err_path if _err_path else ''}): "
                f"{_tail[:400]}", "warn")
            self._cleanup_local_artifacts(out_file)
            return None
        try:
            if self.remote:
                result = json.loads(r.stdout)
            else:
                with open(out_file) as f:
                    result = json.load(f)
        except (OSError, json.JSONDecodeError) as e:
            self._log(f"BLIS: result parse failed: {e}", "warn")
            self._cleanup_local_artifacts(out_file)
            return None
        self._cleanup_local_artifacts(out_file)
        return result

    def fetch_traces(self, traces_path: str) -> Optional[str]:
        """Return a server-readable path for the traces file.

        The wizard's default WekaTrace source is the path baked into the
        WORKLOAD image (/app/traces/...), which the server cannot read.
        When the file is missing server-side and we run remotely, pull it
        from the workload pod once into a shared-storage cache.
        """
        if os.path.isfile(traces_path):
            return traces_path
        if not self.remote:
            return None
        cached = os.path.join(self.home, "traces", os.path.basename(traces_path))
        if os.path.isfile(cached):
            return cached
        try:
            os.makedirs(os.path.dirname(cached), exist_ok=True)
            self.kubectl.run(
                ["cp", f"{self.pod_name}:{traces_path}", cached,
                 "-n", self.namespace], check=False, timeout=600)
            if os.path.isfile(cached):
                self._log(f"   BLIS: pulled traces from the workload pod "
                          f"({os.path.basename(traces_path)}, {os.path.getsize(cached)//1024//1024}MB)", "info")
                return cached
        except Exception as e:
            self._log(f"   BLIS: traces fetch failed: {e}", "warn")
        return None

    @staticmethod
    def duration_reached(result, duration_s):
        """Check horizon evidence, independently of last-completion window length."""
        if not isinstance(result, dict) or duration_s <= 0:
            return False
        fate = result.get('requests') or {}
        stop = ((result.get('frame') or {}).get('stop') or {})
        try:
            requested = int(stop.get('requests') or 0)
            generated = int(fate.get('generated') or 0)
            horizon = float(stop.get('horizon_s') or 0)
        except (TypeError, ValueError):
            return False
        horizon_us = int(duration_s * 1_000_000)
        rows = result.get('request_rows') or []
        try:
            reached = any(row.get('fate') in ('in_flight_at_horizon', 'queued_at_horizon')
                          and int(row.get('ended_us') or 0) >= horizon_us for row in rows)
        except (TypeError, ValueError):
            return False
        if requested <= 0:
            return abs(horizon - float(duration_s)) <= 1e-6 and reached
        if abs(horizon - float(duration_s)) > 1e-6 or generated >= requested:
            return False
        return reached

    @staticmethod
    def build_workload_spec(shapes, duration_s: int = 300, out_dir: str = "/tmp",
                            max_model_len: int = None, filename: str = "serveit-workload-spec.yaml"):
        """Convert ServeIt parallel-workload shapes to a BLIS workload spec.

        Each shape becomes a closed-loop ClientSpec with its own
        concurrency, ISL/OSL distribution and shared prefix group — the
        analog of guidellm's parallel per-shape processes.
        Returns the spec file path or None.
        """
        if not shapes:
            return None
        import yaml as _yaml
        clients = []
        total_conc = 0
        for sh in shapes:
            if sh.get('rate_type') not in (None, '', 'concurrent'):
                raise ValueError('BLIS parallel workloads require concurrent arrival profiles')
            if any(sh.get(k) is not None for k in ('osl_stdev', 'osl_min', 'osl_max')):
                raise ValueError('BLIS parallel output distributions are not mapped')
            isl = int(sh.get("isl") or 4500)
            isl_min = sh.get("isl_min")
            isl_max = sh.get("isl_max")
            osl = int(sh.get("osl") or 200)
            conc = int(sh.get("concurrency") or 1)
            total_conc += conc
            # BLIS PREPENDS prefix_length ON TOP of the input
            # distribution — guidellm CARVES prefix_tokens OUT of the ISL.
            # The non-prefix portion = ISL - prefix_tokens. Without this
            # subtraction, W1 (ISL 6000, prefix 4800) becomes 10800 total
            # tokens and the cache hit collapses (3.5% vs the real 29.5%).
            prefix_len = int(sh.get("prefix_tokens") or 0)
            if prefix_len and prefix_len >= isl:
                raise ValueError(f"BLIS prefix_tokens ({prefix_len}) must be smaller than isl ({isl})")
            non_prefix = max(2, isl - prefix_len)
            stdev = sh.get('isl_stdev')
            if stdev is not None:
                stdev = int(stdev)
                if stdev < 0:
                    raise ValueError('BLIS input standard deviation must be non-negative')
                lo = int(isl_min) - prefix_len if isl_min is not None else max(2, non_prefix - 2 * stdev)
                hi = int(isl_max) - prefix_len if isl_max is not None else non_prefix + 2 * stdev
            elif isl_min is not None and isl_max is not None:
                lo, hi = int(isl_min) - prefix_len, int(isl_max) - prefix_len
                stdev = max(1, (hi - lo) // 4)
            elif isl_min is not None or isl_max is not None:
                raise ValueError('BLIS parallel input ranges need both bounds or an explicit standard deviation')
            else:
                lo = hi = non_prefix
                stdev = 0
            lo = max(2, lo)
            if hi < lo or not lo <= non_prefix <= hi:
                raise ValueError('BLIS parallel input mean must lie within its bounds')
            params = {"mean": non_prefix, "std_dev": stdev, "min": lo, "max": hi}
            # BLIS prepends the prefix, so the total prompt plus output must
            # fit the model window. Reject rather than alter the distribution.
            if max_model_len:
                headroom = max(64, int(osl))
                allowed = max(2, int(max_model_len) - headroom - prefix_len)
                if params["max"] > allowed:
                    raise ValueError('BLIS parallel input distribution exceeds max_model_len')
            # Distinct per-user prefixes: split the shape's concurrency
            # across `prefix_count` prefix groups so the router sees
            # independent caches instead of one shared warm group. A single
            # shared prefix makes every pod equally warm, which masks the
            # affinity hotspots this knob exists to study.
            prefix_count = int(sh.get("prefix_count") or 1)
            name = sh.get("name") or f"shape-{len(clients)}"
            client = {
                "closed_loop": True,
                "prefix_length": prefix_len,
                "input_distribution": {"type": "gaussian", "params": params},
                "output_distribution": {
                    "type": "constant", "params": {"value": osl}},
            }
            if prefix_count > 1 and prefix_len > 0 and conc > 1:
                groups = min(prefix_count, conc)
                per, extra = divmod(conc, groups)
                for gi in range(groups):
                    c = per + (1 if gi < extra else 0)
                    if c <= 0:
                        continue
                    entry = copy.deepcopy(client)
                    entry.update(id=f"{name}-p{gi}", concurrency=c,
                                 prefix_group=f"{name}-p{gi}")
                    clients.append(entry)
            else:
                entry = copy.deepcopy(client)
                entry.update(id=name, concurrency=conc, prefix_group=name)
                clients.append(entry)
        # enough requests to fill the window at these concurrencies;
        # horizon caps the simulated duration
        # generous request budget — the horizon is the binding
        # constraint, matching the real run's duration semantics
        num_requests = max(1000, total_conc * duration_s * 100)
        spec = {"version": "2", "num_requests": num_requests, "clients": clients}
        os.makedirs(out_dir, exist_ok=True)
        spec_path = os.path.join(out_dir, filename)
        with open(spec_path, "w") as f:
            _yaml.safe_dump(spec, f, sort_keys=False)
        return spec_path

    # -- trace replay ------------------------------------------------------

    @staticmethod
    def convert_wekatrace(traces_path: str, out_dir: str, name: str,
                          max_traces: int = 0, duration_s: int = 300,
                          model_name: str = "model", block_tokens: int = 64,
                          max_input_tokens: int = None):
        """Convert WekaTrace agentic-session JSONL to BLIS TraceV2.

        Each JSONL line is one session (requests with hash_ids, in/out
        token counts, arrival t in seconds). Produces the header YAML +
        data CSV blis replay consumes. Arrival times are COMPRESSED to
        fit duration_s (order, session structure, burst ratios and
        prefix sharing preserved; absolute pacing is not).

        max_input_tokens drops requests whose prompt exceeds the model's
        context budget (they would be unservable in the simulator exactly
        as they would 400 on a real deployment).

        Returns (header_path, csv_path) or (None, None) on failure.
        """
        import csv as _csv

        sessions = []
        try:
            with open(traces_path) as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        sessions.append(json.loads(line))
                    except json.JSONDecodeError:
                        continue
        except OSError:
            return None, None
        sessions = [s for s in sessions if s.get("requests")]
        if max_traces and max_traces > 0:
            sessions = sessions[:max_traces]
        if not sessions:
            return None, None

        rows = []
        skipped = 0
        request_id = 0
        t_max = 0.0
        for s_idx, sess in enumerate(sessions):
            sid = f"weka-{s_idx:03d}"
            reqs = []
            for r in sess.get("requests", []):
                if r.get("type") == "subagent" or not r.get("hash_ids"):
                    continue
                _in = int(r.get("in", 0) or 0)
                _out = max(1, int(r.get("out", 1) or 1))
                if max_input_tokens and (_in + _out) > max_input_tokens:
                    skipped += 1
                    continue
                reqs.append(r)
            # Conversation budget: guidellm's native weka deserializer drops a
            # turn (and all later turns of that session) once cumulative
            # input+output exceeds max_context_len. Mirror it here so BLIS and
            # the real replay serve the SAME request set — a per-request filter
            # kept ~3.7x more long turns and made the two incomparable.
            if max_input_tokens:
                _cum = 0
                _kept = []
                for _r in reqs:
                    _tok = int(_r.get("in", 0) or 0) + max(1, int(_r.get("out", 1) or 1))
                    if _cum + _tok > max_input_tokens:
                        skipped += len(reqs) - len(_kept)
                        break
                    _cum += _tok
                    _kept.append(_r)
                reqs = _kept
            prev_ids = []
            for r_idx, r in enumerate(reqs):
                t = float(r.get("t", 0) or 0)
                t_max = max(t_max, t)
                hash_ids = r.get("hash_ids") or []
                # The corpus's hash_ids are a per-request LOCAL block list
                # (0..N-1), not global content hashes: two requests in different
                # sessions both start at 0 even when their content differs. The
                # only real reuse the ids encode is cumulative within a session
                # (turn k's prompt contains turn k-1), so we credit the leading
                # match against the previous turn of THIS session. Cross-session
                # sharing is not recoverable from this trace; it needs the real
                # prompt text/hashes (see routing.md: BLIS uses placeholder
                # tokens and only models "which prompts share a prefix").
                shared = 0
                for a, b in zip(prev_ids, hash_ids):
                    if a != b:
                        break
                    shared += 1
                _in_tok = int(r.get("in", 0) or 0)
                rows.append({
                    "_t": t,
                    "request_id": request_id,
                    "session_id": sid,
                    "client_id": sid,
                    "round_index": r_idx,
                    "arrival_time_us": 0,  # filled after scaling
                    "input_tokens": _in_tok,
                    "output_tokens": max(1, int(r.get("out", 1) or 1)),
                    "prefix_length": min(shared * block_tokens, _in_tok),
                    "prefix_group": sid,
                    "model": model_name,
                    "status": "completed",
                    "slo_class": "standard",
                    "streaming": "true",
                    "tenant_id": "serveit",
                    "deadline_us": 0,
                    "first_chunk_time_us": 0,
                    "last_chunk_time_us": 0,
                    "think_time_us": 0,
                    "reason_ratio": 0.0,
                    "text_tokens": int(r.get("in", 0) or 0),
                    "image_tokens": 0,
                    "audio_tokens": 0,
                    "video_tokens": 0,
                })
                request_id += 1
                prev_ids = hash_ids

        if not rows:
            return None, None

        # compress arrivals into the soak window
        scale = (duration_s / t_max) if t_max > 0 else 1.0
        for row in rows:
            row["arrival_time_us"] = int(row["_t"] * scale * 1_000_000)
            del row["_t"]

        os.makedirs(out_dir, exist_ok=True)
        header_path = os.path.join(out_dir, f"{name}.trace-header.yaml")
        csv_path = os.path.join(out_dir, f"{name}.trace-data.csv")
        fields = [
            "request_id", "session_id", "client_id", "round_index",
            "arrival_time_us", "deadline_us", "first_chunk_time_us",
            "last_chunk_time_us", "think_time_us", "input_tokens",
            "output_tokens", "prefix_length", "prefix_group", "model",
            "status", "slo_class", "streaming", "tenant_id", "reason_ratio",
            "text_tokens", "image_tokens", "audio_tokens", "video_tokens",
        ]
        with open(csv_path, "w", newline="") as f:
            w = _csv.DictWriter(f, fieldnames=fields)
            w.writeheader()
            w.writerows(rows)
        with open(header_path, "w") as f:
            f.write("mode: converted\n"
                    "time_unit: us\n"
                    "trace_version: 4\n"
                    "workload_seed: 42\n")
        if skipped:
            import sys as _sys
            print(f"WekaTrace->TraceV2: kept {len(rows)} requests, dropped "
                  f"{skipped} over the {max_input_tokens}-token context budget",
                  file=_sys.stderr)
        # sidecar stats so reports can explain thin routing cells
        with_prefix = sum(1 for r in rows if r.get("prefix_length", 0) > 0)
        shared_tokens = sum(r.get("prefix_length", 0) for r in rows)
        total_in = sum(max(1, r.get("input_tokens", 0)) for r in rows)
        try:
            _inputs = sorted(r.get("input_tokens", 0) for r in rows)
            _p50 = _inputs[len(_inputs) // 2]
            _p90 = _inputs[min(len(_inputs) - 1, int(len(_inputs) * 0.9))]
            with open(os.path.join(out_dir, f"{name}.stats.json"), "w") as f:
                json.dump({"kept": len(rows), "dropped_over_budget": skipped,
                           "max_input_tokens": max_input_tokens,
                           "requests_with_prefix": with_prefix,
                           "shared_token_fraction": round(shared_tokens / total_in, 4) if total_in else 0.0,
                           "input_p50": _p50, "input_p90": _p90}, f)
        except OSError:
            pass
        if rows and with_prefix / len(rows) < 0.05:
            import sys as _sys
            print(f"WekaTrace->TraceV2: only {with_prefix}/{len(rows)} requests carry a "
                  f"prefix — the affinity filter's affinityThreshold will not be met; "
                  f"lower it or widen max_input_tokens", file=_sys.stderr)
        return header_path, csv_path

    def run_replay(self, scenario_path: str, scenario_name: str,
                   trace_header: str, trace_data: str, timeout: int = 1800,
                   instances: int = None, slo_ttft_ms: int = None):
        """Replay once, always cleaning attempt-owned remote state."""
        self._remote_attempt_dirs = []
        try:
            return self._run_replay_attempt(scenario_path, scenario_name,
                                            trace_header, trace_data, timeout=timeout,
                                            instances=instances, slo_ttft_ms=slo_ttft_ms)
        finally:
            for directory in self._remote_attempt_dirs:
                self._cleanup_remote_attempt(directory)
            self._remote_attempt_dirs = []

    def _run_replay_attempt(self, scenario_path: str, scenario_name: str,
                            trace_header: str, trace_data: str, timeout: int = 1800,
                            instances: int = None, slo_ttft_ms: int = None):
        """Replay a TraceV2 file through the scenario (blis replay).

        Stages scenario, router config, catalog overlay and both trace
        files to the workload pod in remote mode; Result parsed from
        stdout like run().
        """
        if not scenario_name.endswith(".yaml"):
            scenario_name += ".yaml"
        if not self.available():
            self._log("BLIS: binary not found — skipping replay", "warn")
            return None

        pod_scenarios_dir = None
        if self.remote:
            pod_scenarios_dir = self._new_remote_scenario_dir()
            if not pod_scenarios_dir:
                return None
            self._remote_attempt_dirs.append(pod_scenarios_dir)
            staged = self.kubectl.run(
                ["cp", scenario_path,
                 f"{self.pod_name}:{pod_scenarios_dir}/{scenario_name}",
                 "-n", self.namespace], check=False, timeout=120)
            if staged.returncode != 0:
                self._log("BLIS: replay scenario transfer failed", "warn")
                return None
            import re as _re
            with open(scenario_path) as f:
                _scn = f.read()
            _m = _re.search(r"endpoint_picker_config:\s*(\S+)", _scn)
            if _m:
                _ref = _m.group(1).strip("\"'")
                _local_router = os.path.join(os.path.dirname(scenario_path), _ref)
                if not os.path.isfile(_local_router):
                    self._log(f"BLIS: EPP configuration not found: {_local_router}", "warn")
                    return None
                if os.path.isfile(_local_router):
                    staged = self.kubectl.run(
                        ["exec", self.pod_name, "-n", self.namespace, "--",
                         "mkdir", "-p",
                         f"{pod_scenarios_dir}/{os.path.dirname(_ref) or '.'}"],
                        check=False)
                    if staged.returncode != 0:
                        self._log("BLIS: replay EPP directory staging failed", "warn")
                        return None
                    staged = self.kubectl.run(
                        ["cp", _local_router,
                         f"{self.pod_name}:{pod_scenarios_dir}/{_ref}",
                         "-n", self.namespace], check=False, timeout=120)
                    if staged.returncode != 0:
                        self._log("BLIS: replay EPP configuration transfer failed", "warn")
                        return None
            for local in (trace_header, trace_data):
                staged = self.kubectl.run(
                    ["cp", local,
                     f"{self.pod_name}:{pod_scenarios_dir}/{os.path.basename(local)}",
                     "-n", self.namespace], check=False, timeout=600)
                if staged.returncode != 0:
                    self._log("BLIS: replay trace transfer failed", "warn")
                    return None
            _th = f"{pod_scenarios_dir}/{os.path.basename(trace_header)}"
            _td = f"{pod_scenarios_dir}/{os.path.basename(trace_data)}"
        else:
            _th, _td = trace_header, trace_data

        scenarios_dir = pod_scenarios_dir or os.path.dirname(scenario_path)
        overlay_flag = self._stage_catalog_overlay(getattr(self, '_selected_overlay', None), pod_scenarios_dir)

        args = [
            "replay",
            "--scenarios", scenarios_dir,
            "--scenario", scenario_name,
            "--trace-header", _th,
            "--trace-data", _td,
        ]
        if getattr(self, "last_scenario_arch", None) in ("pd", "ep"):
            pre, dec = getattr(self, 'last_instance_counts', (0, 0))
            if pre and dec:
                args += ['--prefill-instances', str(pre), '--decode-instances', str(dec),
                         '--num-instances', str(pre + dec)]
            args += ["--pd-transfer-contention"]
        if overlay_flag:
            args += ["--catalog-overlay", overlay_flag]
        # instance count: multiple replicas pack onto the scenario's nodes
        if instances and int(instances) > 1 and getattr(self, 'last_scenario_arch', None) not in ('pd', 'ep'):
            args += ["--num-instances", str(int(instances))]
        # SLO target from the wizard's latency constraint: enables
        # slo_attainment + goodput_rps in the Result
        if slo_ttft_ms and int(slo_ttft_ms) > 0:
            args += ["--slo-ttft", f"standard={int(slo_ttft_ms)}ms"]
        # Saturation detection: composite detector + verdict trace
        # inference-sim v0.18.1 replaced the composite/threshold/backlog
        # detectors with "settle"; any other value is a fatal error.
        args += ["--detectors", "settle"]
        if self.remote:
            args += ["--saturation-report", f"{pod_scenarios_dir}/saturation.json"]

        self._record_scenario_epp(scenario_path)
        self.last_command = " ".join(str(a) for a in args)
        try:
            r = self._exec(args, timeout=timeout)
        except subprocess.TimeoutExpired:
            self._log(f"BLIS: replay timed out after {timeout}s", "warn")
            return None
        if r.returncode != 0:
            self._log(f"BLIS: replay failed: {(r.stderr or r.stdout)[:400]}", "warn")
            return None
        try:
            result = json.loads(r.stdout)
        except (OSError, json.JSONDecodeError) as e:
            self._log(f"BLIS: replay result parse failed: {e}", "warn")
            return None
        # merge the saturation verdict (written to a file, not the Result)
        if self.remote:
            _sat = self.kubectl.run(
                ["exec", self.pod_name, "-n", self.namespace, "--",
                 "cat", f"{pod_scenarios_dir}/saturation.json"],
                check=False, timeout=60)
            if _sat.returncode == 0 and _sat.stdout.strip():
                try:
                    result["saturation"] = json.loads(_sat.stdout)
                except json.JSONDecodeError:
                    pass
        return result

    # -- results ----------------------------------------------------------

    @staticmethod
    def _pct(values, p):
        """Nearest-rank percentile of a list."""
        if not values:
            return None
        s = sorted(values)
        k = min(len(s) - 1, max(0, int(round((p / 100.0) * (len(s) - 1)))))
        return s[k]

    @staticmethod
    def summarize(result: dict):
        """Flatten a BLIS Result into ServeIt-style metric names.

        blis run Results carry ttft_*/itl_*/e2e_* in metrics; blis replay
        Results carry per-request rows (ttft_us/tpot_us/e2e_us) with only
        throughput keys in metrics — aggregate the rows in that case.
        """
        if not result:
            return {}
        metrics = result.get("metrics", {})
        out = {}
        for blis_key, (label, _) in _RESULT_METRICS.items():
            entry = metrics.get(blis_key)
            if isinstance(entry, dict) and entry.get("value") is not None:
                out[blis_key] = entry["value"]

        if not out.get("ttft_p95_ms") and result.get("request_rows"):
            rows = [r for r in result["request_rows"]
                    if r.get("fate") == "completed" and r.get("ttft_us") is not None]
            if rows:
                ttft = [r["ttft_us"] / 1000.0 for r in rows]
                tpot = [r["tpot_us"] / 1000.0 for r in rows if r.get("tpot_us")]
                e2e = [r["e2e_us"] / 1000.0 for r in rows if r.get("e2e_us")]
                out["ttft_mean_ms"] = sum(ttft) / len(ttft)
                out["itl_mean_ms"] = (sum(tpot) / len(tpot)) if tpot else None
                out["e2e_mean_ms"] = (sum(e2e) / len(e2e)) if e2e else None
                for p in (50, 90, 95, 99):
                    out[f"ttft_p{p}_ms"] = BlisRunner._pct(ttft, p)
                    out[f"itl_p{p}_ms"] = BlisRunner._pct(tpot, p)
                    out[f"e2e_p{p}_ms"] = BlisRunner._pct(e2e, p)
            if out.get("request_throughput") is None:
                rt = metrics.get("request_throughput")
                if isinstance(rt, dict) and rt.get("value") is not None:
                    out["request_throughput"] = rt["value"]
        return out
