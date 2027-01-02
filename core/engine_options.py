"""
Engine option registry — the single source of truth for the structured
`engine:` block in a `serveit.recipe-request` document.

Every option ServeIt's Advanced vLLM settings UI exposes is registered here.
The registry drives, with no other lists to keep in sync:

- validation and normalization of the recipe-request `engine:` block
  (unknown options are reported, not silently dropped; known options are
  type-checked and normalized onto the existing advanced_vllm shape),
- the published manifest (`GET /api/engine-options`) callers introspect,
- the `list_engine_options` MCP tool,
- docs/engine-options.md (regenerate: python -m core.engine_options),

When a new option is added to the UI, add one OptionSpec here and it is
automatically accepted, validated, documented and discoverable over the
API/MCP. The executor applies it by the same `advanced_vllm` path the UI uses.
"""

from __future__ import annotations

import logging as _logging

logger = _logging.getLogger(__name__)

from dataclasses import dataclass
from typing import Any, Dict, List, Optional
import json


@dataclass(frozen=True)
class OptionSpec:
    key: str                    # canonical key (underscored); hyphens are accepted as aliases
    category: str               # UI section
    kind: str                   # value | toggle | list | preset | internal
    value_type: str             # int | float | str | json | bool | none
    description: str
    target: str = 'advanced_vllm'   # advanced_vllm | wizard
    modes: tuple = ('auto', 'custom', 'off', 'default', 'on', 'disabled')
    default_mode: str = 'auto'
    requires_moe: bool = False      # MoE-only notes surfaced in docs/manifest
    requires_capability: Optional[str] = None  # vllm_capabilities check (e.g. supports_eplb, supports_pp, is_moe, supports_mtp, is_mla, has_hybrid_attention, supports_lora)


# Modes that are meaningful per kind (validation is lenient about unknown
# modes with a warning; these are documented in the manifest).
_VALUE_MODES = ('auto', 'custom', 'off', 'default')
_TOGGLE_MODES = ('auto', 'on', 'off')
_PRESET_MODES = ('auto', 'off', 'disabled', 'custom', 'default')
_NONE: tuple = ()


def _v(key, category, value_type, description, modes=_VALUE_MODES,
       default_mode='auto', requires_moe=False, requires_capability=None, target='advanced_vllm'):
    return OptionSpec(key=key, category=category, kind='value', value_type=value_type,
                      description=description, target=target, modes=modes,
                      default_mode=default_mode, requires_moe=requires_moe,
                      requires_capability=requires_capability)


def _t(key, category, description, modes=_TOGGLE_MODES,
       default_mode='auto', requires_moe=False, requires_capability=None, target='advanced_vllm'):
    return OptionSpec(key=key, category=category, kind='toggle', value_type='bool',
                      description=description, target=target, modes=modes,
                      default_mode=default_mode, requires_moe=requires_moe,
                      requires_capability=requires_capability)


def _l(key, category, value_type, description, requires_capability=None, target='advanced_vllm'):
    return OptionSpec(key=key, category=category, kind='list', value_type=value_type,
                      description=description, target=target, modes=_NONE,
                      default_mode='custom', requires_capability=requires_capability)


def _i(key, category, description, value_type='int', requires_capability=None):
    return OptionSpec(key=key, category=category, kind='internal', value_type=value_type,
                      description=description, target='advanced_vllm', modes=_VALUE_MODES,
                      default_mode='auto', requires_capability=requires_capability)


REGISTRY: List[OptionSpec] = [
    # ── Core engine settings ──────────────────────────────────────────────
    _v('max_model_len', 'Core Engine', 'int',
       'Max total text length (input + output) per request. Larger values reserve more KV cache memory. Auto = ServeIt-calculated from ISL + OSL.'),
    _v('gpu_memory_utilization', 'Core Engine', 'float',
       'Fraction of GPU memory the engine may use (0.0-0.99). Higher = more KV cache, less spike headroom. Auto = calculated from model size and GPU VRAM.'),
    _v('max_num_seqs', 'Core Engine', 'int',
       'Max requests processed simultaneously. Too high OOMs; too low wastes capacity. Auto = calculated from your concurrency and GPU count.'),
    _v('max_num_batched_tokens', 'Core Engine', 'int',
       'Max tokens per forward pass. Larger batches improve throughput at the cost of memory. Auto = calculated to match your workload.'),
    _v('block_size', 'Core Engine', 'int',
       'Tokens per KV-cache block. Larger blocks cut management overhead and improve NIXL KV-transfer efficiency in P/D. Auto = next power of 2 of sqrt(ISL+OSL); minimum 128 for P/D.'),
    _v('dtype', 'Core Engine', 'str',
       'Precision for model weights. Default = vLLM detects from model config.', ('default', 'auto', 'custom'), 'default'),
    _v('kv_cache_dtype', 'Core Engine', 'str',
       'Precision for KV cache. FP8 halves cache memory, fitting more concurrent users. Default = vLLM default (model dtype).', ('default', 'auto', 'custom'), 'default'),
    _v('pipeline_parallel_size', 'Core Engine', 'int',
       'Split the model across GPU groups in sequence. Only when the model is too large for TP alone. Default = 1 (disabled).', ('default', 'auto', 'custom'), 'default',
       requires_capability='supports_pp'),
    _v('model_loader_extra_config', 'Core Engine', 'json',
       'JSON loader config, e.g. {"enable_multithread_load": true, "num_threads": 96} for fast loads of large models. Default = vLLM default.'),

    # ── MoE & expert parallelism ──────────────────────────────────────────
    _v('moe_backend', 'MoE & Expert Parallelism', 'str',
       'Computation backend for MoE expert layers. deep_gemm = optimized kernels for block-sparse experts. Only applies to MoE models.', requires_moe=True, requires_capability='is_moe'),
    _v('all2all_backend', 'MoE & Expert Parallelism', 'str',
       'Communication backend for MoE expert-parallel all-to-all. High throughput for prefill, low latency for decode. Only applies to MoE/EP.', requires_moe=True, requires_capability='is_moe'),
    _v('prefill_all2all_backend', 'MoE & Expert Parallelism', 'str',
       'Per-role override: all2all backend for prefill pods only.', requires_moe=True, requires_capability='is_moe'),
    _v('decode_all2all_backend', 'MoE & Expert Parallelism', 'str',
       'Per-role override: all2all backend for decode pods only.', requires_moe=True, requires_capability='is_moe'),
    _v('dbo_prefill_token_threshold', 'MoE & Expert Parallelism', 'int',
       'Minimum tokens to trigger Dual Batch Overlap on prefill. Lower = more aggressive overlap. Applies when DBO is enabled.', requires_moe=True, requires_capability='is_moe'),
    _v('dbo_decode_token_threshold', 'MoE & Expert Parallelism', 'int',
       'Minimum tokens to trigger Dual Batch Overlap on decode. Lower = more aggressive overlap. Applies when DBO is enabled.', requires_moe=True, requires_capability='is_moe'),

    # ── Per-role overrides (P/D split) ────────────────────────────────────
    _v('prefill_max_num_seqs', 'Per-Role Overrides', 'int',
       'Per-role: max concurrent requests on prefill pods.'),
    _v('decode_max_num_seqs', 'Per-Role Overrides', 'int',
       'Per-role: max concurrent requests on decode pods.'),
    _v('prefill_max_num_batched_tokens', 'Per-Role Overrides', 'int',
       'Per-role: max tokens per forward pass on prefill pods (e.g. 4096).'),
    _v('decode_max_num_batched_tokens', 'Per-Role Overrides', 'int',
       'Per-role: max tokens per forward pass on decode pods (e.g. 128).'),
    _v('prefill_gpu_memory_utilization', 'Per-Role Overrides', 'float',
       'Per-role: GPU memory utilization on prefill pods (e.g. 0.90).'),
    _v('decode_gpu_memory_utilization', 'Per-Role Overrides', 'float',
       'Per-role: GPU memory utilization on decode pods (e.g. 0.95).'),
    _v('prefill_kv_cache_memory_bytes', 'Per-Role Overrides', 'int',
       'Per-role: fixed KV cache size on prefill pods (bytes, e.g. 15032385536). Not auto-tuned — set explicitly or leave off.',
       ('auto', 'off', 'custom', 'default'), 'off'),
    _v('decode_compilation_config', 'Per-Role Overrides', 'json',
       'Per-role (decode): compilation config, e.g. {"cudagraph_mode": "FULL_AND_PIECEWISE"}.',
       ('auto', 'off', 'custom', 'default'), 'off'),
    _v('prefill_kernel_config', 'Per-Role Overrides', 'json',
       'Per-role (prefill): kernel config, e.g. {"enable_flashinfer_autotune": false}.',
       ('auto', 'off', 'custom', 'default'), 'off'),

    # ── Memory & offloading ───────────────────────────────────────────────
    _v('cpu_offload_gb', 'Memory & Offloading', 'int',
       'CPU memory (GB) for KV cache offloading via OffloadingConnector. Extends prefix cache beyond GPU HBM. PD mode only.',
       ('disabled', 'off', 'custom', 'default', 'auto'), 'off'),
    _v('weight_cpu_offload_gb', 'Memory & Offloading', 'int',
       'Offload model weights from GPU to CPU RAM (--cpu-offload-gb). Frees HBM for KV cache at lower inference speed.',
       ('disabled', 'off', 'custom', 'default', 'auto'), 'off'),
    _v('disk_offload_kv', 'Memory & Offloading', 'json',
       'Offload KV cache to local NVMe. {"enabled": bool, "read_threads": int, "write_threads": int}. Shared per node; needs local-disk storage.',
       ('disabled', 'off', 'custom', 'default', 'auto'), 'off'),
    _v('shm_size_gb', 'Memory & Offloading', 'int',
       '/dev/shm size in GiB. Must cover cpu_offload_gb + overhead when CPU offloading. Auto = 1 GiB per TP rank (min 2); cpu_offload_gb + 210 when offload on.'),

    # ── Serving & app integration ─────────────────────────────────────────
    _v('http_timeout_keep_alive', 'Serving & App Integration', 'int',
       'HTTP keep-alive timeout (seconds). Raise for long agentic requests that idle between tool calls.', ('default', 'auto', 'custom'), 'default'),
    _v('override_generation_config', 'Serving & App Integration', 'json',
       'JSON overriding model generation params (temperature, top_p, ...). Disabled by default.',
       ('default', 'off', 'disabled', 'auto', 'custom'), 'off'),
    _v('prefix_cache_retention', 'Serving & App Integration', 'int',
       'Prefix cache retention interval (VLLM_PREFIX_CACHE_RETENTION_INTERVAL). Set 0 for Mamba-hybrid models.', ('default', 'auto', 'custom'), 'default'),
    _v('tool_call_parser', 'Serving & App Integration', 'str',
       'How the engine parses tool calls in the output. Only needed for tool calling.',
       ('default', 'off', 'disabled', 'auto', 'custom'), 'off'),
    _v('reasoning_parser', 'Serving & App Integration', 'str',
       'Parser for chain-of-thought extraction. Required for reasoning models (DeepSeek-R1, Qwen3).',
       ('default', 'off', 'disabled', 'auto', 'custom'), 'off'),
    _v('chat_template_content_format', 'Serving & App Integration', 'str',
       "How chat message content is formatted before templating. Some models (GLM) require 'string'.", ('default', 'auto', 'custom'), 'default'),
    _v('ssm_conv_state_layout', 'Serving & App Integration', 'str',
       'SSM convolution state layout (VLLM_SSM_CONV_STATE_LAYOUT). Required for Mamba-hybrid models.', ('default', 'auto', 'custom'), 'default',
       requires_capability='has_hybrid_attention'),

    # ── ServeIt sizing parameters (not pod flags) ─────────────────────────
    _i('headroom', 'ServeIt Sizing', 'Safety margin for sustainable throughput (divisor on cluster max throughput). Auto = 1.3.', 'float'),
    _i('memory_reserve_pct', 'ServeIt Sizing', 'Extra GPU memory reserve as safety margin when calculating minimum TP. Auto = 0%.', 'float'),
    _i('skip_asymmetric_mla_tp', 'ServeIt Sizing',
       'Skip asymmetric P/D TP pairs for MLA models (upstream vLLM crashes on first KV transfer). Set true to skip such pairs.', 'bool',
       requires_capability='is_mla'),
    _i('per_node_storage', 'ServeIt Sizing',
       'Per-node NFS model cache: create one PVC per GPU node (model-cache-<node-suffix>) and symlink it into pods instead of a single shared PVC. The model is downloaded once per node. Pass an nfs storage_class to choose the class; without one ServeIt auto-detects nfs-<suffix> classes.', 'bool'),
    _i('node_nfs_pvcs', 'ServeIt Sizing',
       'Explicit per-node PVCs (list of {suffix, pvc_name[, sc_name]}). Skips auto-discovery; the named PVCs must already exist or be creatable on the given sc_name (or a shared RWX class).', 'nfs-pvcs'),
    _i('warmup_enabled', 'ServeIt Sizing',
       'GuideLLM warmup phase (default on). Warmup requests run before the measurement window and are excluded from the reported metric percentiles. Set false to disable warmup entirely. Real GPU benchmarks only; ignored by BLIS.', 'bool'),
    _i('warmup_duration_s', 'ServeIt Sizing',
       'Warmup horizon in seconds. Clamped to [0, test_duration - 5]. Default when unset: min(60, test_duration - 30) for synthetic workloads, 0 for dataset/weka-replay. Explicit 0 disables. Real GPU benchmarks only; ignored by BLIS.', 'float'),

    # ── Context parallelism ───────────────────────────────────────────────
    _v('context_parallel_size', 'Context Parallelism', 'int',
       'Split long sequences across GPUs (general CP size).'),
    _v('prefill_context_parallel_size', 'Context Parallelism', 'int',
       'Prefill Context Parallel size. Recommended for 1M-context serving.'),
    _v('decode_context_parallel_size', 'Context Parallelism', 'int',
       'Decode Context Parallel size. Recommended for 1M-context serving.'),
    _l('context_parallel_entries', 'Context Parallelism', 'cp-entries',
       'Editable CP flags: [{"flag": "--prefill-context-parallel-size", "value": 8|null}] where null = auto (TP × within pod).'),

    # ── Speculative decoding ──────────────────────────────────────────────
    _v('speculative_model', 'Speculative Decoding', 'str',
       'Draft model for speculative decoding (HF path), or MTP when the target has built-in MTP.', requires_capability='supports_mtp'),
    _v('num_speculative_tokens', 'Speculative Decoding', 'int',
       'Number of speculative tokens per step for the main model.', requires_capability='supports_mtp'),
    _v('prefill_speculative_num_tokens', 'Speculative Decoding', 'int',
       'Per-role override: speculative tokens for prefill pods.', requires_capability='supports_mtp'),
    _v('speculative_method', 'Speculative Decoding', 'str',
       'Speculative decoding method (set by preset dropdown or custom).', requires_capability='supports_mtp'),
    _l('speculative_extra_config', 'Speculative Decoding', 'kv-entries',
       'Extra speculative-config key/value pairs: [{"key": "...", "value": ...}].', requires_capability='supports_mtp'),

    # ── Attention config (per-role) ───────────────────────────────────────
    _v('prefill_attention_config', 'Attention Config', 'json',
       'JSON attention backend config for prefill pods (e.g. HiSparse sparse MLA).',
       ('auto', 'off', 'custom', 'default'), 'auto', requires_capability='is_mla'),
    _v('decode_attention_config', 'Attention Config', 'json',
       'JSON attention backend config for decode pods.',
       ('auto', 'off', 'custom', 'default'), 'auto', requires_capability='is_mla'),

    # ── Toggle flags ──────────────────────────────────────────────────────
    _t('enable_prefix_caching', 'Toggle Flags', 'Reuse computation for repeated prompt openings.'),
    _t('disable_custom_all_reduce', 'Toggle Flags',
       'Turn off optimized GPU-to-GPU communication. Only if you see NCCL errors. Auto = vLLM default (off).'),
    _t('enable_auto_tool_choice', 'Toggle Flags', 'Engine decides when to invoke tools/functions. Only for tool-calling apps.'),
    _t('enable_expert_parallel', 'Toggle Flags', 'Split MoE experts across GPUs instead of replicating. Needs MoE + TP>1.', requires_moe=True, requires_capability='is_moe'),
    _t('enable_dbo', 'Toggle Flags', 'Dual Batch Overlap — overlap MoE all-to-all with compute. Only for EP models.', requires_moe=True, requires_capability='is_moe'),
    _t('enable_eplb', 'Toggle Flags', 'Expert-Parallel Load Balancing — replicate hot experts (~2GB each). Only for EP models.', requires_moe=True, requires_capability='supports_eplb'),
    _t('trust_remote_code', 'Toggle Flags', 'Allow the model to run custom Python code from HF. Security implications.'),
    _t('disable_log_requests', 'Toggle Flags', 'Stop logging individual request/response details. Auto = on (less log volume).'),
    _t('vllm_debug_logs', 'Toggle Flags', 'Verbose vLLM engine logs (ERROR level only otherwise). Very noisy.'),
    _t('nccl_debug_logs', 'Toggle Flags', 'Verbose NCCL communication logs. Very noisy.'),
    _t('enable_bidirectional_kv', 'Toggle Flags', 'Bidirectional KV transfer in NixlConnector. Required for Mamba-hybrid and multi-turn P/D.', requires_capability='has_hybrid_attention'),
    _t('prefill_enable_scale_out', 'Toggle Flags',
       'Scale-out flags on prefill pods: --enable-scale-out, --safetensors-load-strategy lazy, --long-prefill-token-threshold. Production pattern: prefill only.'),
    _t('decode_enable_scale_out', 'Toggle Flags', 'Scale-out flags on decode pods (usually off).'),
    _t('enable_scale_out', 'Toggle Flags', 'Scale-out flags on both roles (use prefill/decode variants to scope).'),
]


_BY_KEY = {spec.key: spec for spec in REGISTRY}
_ALIASES = {spec.key.replace('_', '-'): spec.key for spec in REGISTRY}


def normalize_key(raw: str) -> str:
    key = str(raw).strip().lower().replace('-', '_')
    return key


def lookup(raw: str) -> Optional[OptionSpec]:
    return _BY_KEY.get(normalize_key(raw))


def _coerce(spec: OptionSpec, value, warnings: List[str], path: str):
    """Coerce value to spec.value_type. Raises ValueError on hard mismatch."""
    if value is None:
        return None
    vt = spec.value_type
    try:
        if vt == 'int':
            if isinstance(value, bool): raise ValueError('boolean is not an int')
            return int(float(value))
        if vt == 'float':
            if isinstance(value, bool): raise ValueError('boolean is not a float')
            return float(value)
        if vt == 'bool':
            if isinstance(value, bool): return value
            if isinstance(value, str) and value.lower() in ('true', 'false', 'on', 'off', '1', '0'):
                return value.lower() in ('true', 'on', '1')
            raise ValueError(f'expected boolean, got {value!r}')
        if vt == 'str':
            return str(value)
        if vt == 'json':
            if isinstance(value, (dict, list)): return value
            return json.loads(str(value)) if isinstance(value, str) else json.loads(json.dumps(value))
        if vt == 'cp-entries':
            if not isinstance(value, list): raise ValueError('expected a list of {flag, value} objects')
            out = []
            for e in value:
                if not isinstance(e, dict) or not e.get('flag'):
                    raise ValueError('context_parallel_entries entries must be {"flag": str, "value": int|null}')
                v = e.get('value')
                if v is not None: v = int(float(v))
                out.append({'flag': str(e['flag']).strip(), 'value': v})
            return out
        if vt == 'nfs-pvcs':
            if not isinstance(value, list): raise ValueError('expected a list of {suffix, pvc_name} entries')
            out = []
            for e in value:
                if not isinstance(e, dict) or not e.get('pvc_name'):
                    raise ValueError('node_nfs_pvcs entries must be {"suffix": str, "pvc_name": str}')
                sfx = str(e.get('suffix') or '').strip()
                pvc = str(e['pvc_name']).strip()
                if not pvc or len(pvc) > 100: raise ValueError('node_nfs_pvcs pvc_name must be a valid PVC name')
                entry = {'suffix': sfx, 'pvc_name': pvc}
                sc = e.get('sc_name') or e.get('storage_class')
                if sc:
                    sc = str(sc).strip()
                    if not sc or len(sc) > 100: raise ValueError('node_nfs_pvcs storage class must be a valid class name')
                    entry['sc_name'] = sc
                    entry['storage_class'] = sc
                if e.get('kind'):
                    entry['kind'] = str(e['kind']).strip()
                out.append(entry)
            return out
        if vt == 'kv-entries':
            if not isinstance(value, list): raise ValueError('expected a list of {key, value} objects')
            out = []
            for e in value:
                if not isinstance(e, dict) or not e.get('key'):
                    raise ValueError('speculative_extra_config entries must be {"key": str, "value": any}')
                out.append({'key': str(e['key']).strip(), 'value': e.get('value')})
            return out
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise ValueError(f'{path}: {exc}') from None
    return value


def _wrap(spec: OptionSpec, value, warnings: List[str], path: str):
    if spec.kind == 'toggle':
        mode = _coerce(spec, value, warnings, path)
        if not isinstance(mode, bool): raise ValueError(f'{path}: expected boolean')
        return {'mode': 'on' if mode else 'off'}
    if isinstance(value, dict) and set(value) >= {'mode'}:
        # already an {mode, value} form — pass through mode/value untouched
        mode = str(value.get('mode', spec.default_mode)).lower()
        val = value.get('value')
        if mode in ('custom', 'on') and val is not None:
            val = _coerce(spec, val, warnings, path)
        return {'mode': mode, 'value': val}
    # scalar: custom with coerced value (explicit override)
    coerced = _coerce(spec, value, warnings, path)
    return {'mode': 'custom', 'value': coerced}


def normalize_engine_map(raw: Any) -> Dict[str, Any]:
    """
    Normalize a recipe `engine:` mapping into (advanced_vllm, wizard, warnings).

    Unknown keys produce warnings, never hard failure. Type mismatches on
    known keys are hard errors (caller converts to 400).
    """
    advanced: Dict[str, Any] = {}
    wizard: Dict[str, Any] = {}
    warnings: List[str] = []

    if raw is None:
        return {'advanced_vllm': advanced, 'wizard': wizard, 'warnings': warnings}
    if not isinstance(raw, dict):
        raise ValueError('engine must be a mapping')

    for raw_key, value in raw.items():
        key = normalize_key(raw_key)
        if key == 'raw_flags':
            if isinstance(value, str):
                flags = [ln for ln in value.splitlines() if ln.strip()]
            elif isinstance(value, list) and all(isinstance(f, str) for f in value):
                flags = value
            else:
                raise ValueError('engine.raw_flags must be a string or a list of flag strings')
            advanced['_raw_flags'] = list(advanced.get('_raw_flags', [])) + flags
            continue
        if key == 'simulator':
            if isinstance(value, bool):
                wizard['use_blis'] = bool(value)
            else:
                sim = str(value).strip().lower()
                if sim in ('aisim', 'blis', 'simulation', 'sim', 'true', 'yes', '1'):
                    wizard['use_blis'] = True
                elif sim in ('real', 'gpu', 'live', 'false', 'no', '0'):
                    wizard['use_blis'] = False
                else:
                    warnings.append(f'engine.simulator: unrecognized {value!r} (expected true/false or blis/real); ignored')
            continue
        spec = lookup(key)
        if spec is None:
            warnings.append(f'engine.{key}: not recognized by this ServeIt build; ignored')
            continue
        path = f'engine.{key}'
        if spec.kind == 'list':
            advanced[spec.key] = _coerce(spec, value, warnings, path)
        elif spec.kind == 'internal':
            if spec.value_type == 'float':
                wizard[spec.key] = _coerce(spec, value, warnings, path)
            elif spec.value_type == 'bool':
                wizard[spec.key] = _coerce(spec, value, warnings, path)
            else:
                wizard[spec.key] = _coerce(spec, value, warnings, path)
        else:
            advanced[spec.key] = _wrap(spec, value, warnings, path)

    return {'advanced_vllm': advanced, 'wizard': wizard, 'warnings': warnings}


def _check_capability(capability: Optional[str], model_config: Optional[dict], model_id: Optional[str] = None) -> tuple[bool, Optional[str]]:
    """Check a single capability string against model_config via core.vllm_capabilities.

    Returns (available, reason). When model_config is None/unknown, returns True (unknown = allowed).
    Uses a dispatch map instead of a repeated if-cascade (fixes Repeated Switches smell).
    """
    if not capability:
        return True, None
    if not model_config:
        return True, None
    try:
        import core.vllm_capabilities as caps

        cap = capability.strip()
        mt = (model_config.get('model_type') or '').lower()
        archs = model_config.get('architectures') or []
        arch_str = archs[0] if archs else mt or 'model'
        qm = ''
        qcfg = model_config.get('quantization_config')
        if isinstance(qcfg, dict):
            qm = qcfg.get('quant_method', '') or ''
        vllm_ver = getattr(caps, 'VLLM_VERSION', 'v0.31.0')

        def _eplb_check() -> tuple[bool, Optional[str]]:
            ok = caps.supports_eplb(model_config, quant_method=qm or None, dtype=None, model_id=model_id)
            if ok:
                return True, None
            qm_dbg = qm or 'unquantized'
            if not caps.is_moe(model_config):
                return False, f"EPLB requires MoE — {arch_str} has no experts"
            if 'gpt_oss' in mt or (model_id and 'gpt-oss' in model_id.lower()):
                return False, f"EPLB not supported for {arch_str} ({qm_dbg}) — GptOssMxfp4MoEMethod (vLLM {vllm_ver})"
            return False, f"EPLB not supported for {arch_str} with {qm_dbg} (vLLM {vllm_ver})"

        dispatch = {
            'is_moe': lambda: (caps.is_moe(model_config), f"Not a MoE model ({arch_str}); MoE features unavailable"),
            'is_mixture_of_experts': lambda: (caps.is_moe(model_config), f"Not a MoE model ({arch_str})"),
            'supports_eplb': _eplb_check,
            'supports_pp': lambda: (caps.supports_pp(model_config), f"Pipeline Parallelism not on vLLM Support matrix for {arch_str}"),
            'supports_mtp': lambda: (caps.supports_mtp(model_config), f"MTP/speculative decoding not supported for {arch_str} — no built-in MTP layers"),
            'supports_lora': lambda: (caps.supports_lora(model_config), f"LoRA not supported for {arch_str}"),
            'supports_multimodal': lambda: (caps.supports_multimodal(model_config), f"Multimodal not detected for {arch_str}"),
            'has_hybrid_attention': lambda: (caps.has_hybrid_attention(model_config), f"Hybrid attention not present in {arch_str}"),
            'is_mla': lambda: (caps.is_mla(model_config), f"MLA attention not present in {arch_str}"),
        }
        handler = dispatch.get(cap)
        if handler is None:
            return True, None
        # eplb handler already returns tuple; others return (ok, reason_template)
        result = handler()
        if cap == 'supports_eplb':
            return result  # already (bool, reason|None)
        ok, reason = result
        return (True, None) if ok else (False, reason)
    except Exception as e:
        logger.debug('capability check %r failed: %s — allowing (fail-open)', capability, e)
        return True, None


def options_availability(model_config: Optional[dict], model_id: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
    """Per-model availability map for every REGISTRY option.

    Returns {key: {available: bool, reason: str|None, requires_capability: str|None}}.
    Used by UI to grey-out unsupported toggles and by optimizer to drop invalid overrides.
    """
    out: Dict[str, Dict[str, Any]] = {}
    for spec in REGISTRY:
        cap = getattr(spec, 'requires_capability', None)
        # Legacy requires_moe is equivalent to is_moe
        if not cap and getattr(spec, 'requires_moe', False):
            cap = 'is_moe'
        available, reason = _check_capability(cap, model_config, model_id=model_id)
        out[spec.key] = {
            'available': available,
            'reason': reason,
            'requires_capability': cap,
        }
    return out


def manifest(model_config: Optional[dict] = None, model_id: Optional[str] = None) -> Dict[str, Any]:
    """The wire format behind GET /api/engine-options and list_engine_options.

    When model_config is supplied, each option includes availability info
    (whether the model supports it and why not). Without it, all are reported
    as available (for docs/discovery).
    """
    availability = options_availability(model_config, model_id=model_id) if model_config is not None else None
    options = []
    for spec in REGISTRY:
        entry = {
            'key': spec.key,
            'aliases': [spec.key.replace('_', '-')],
            'category': spec.category,
            'kind': spec.kind,
            'value_type': spec.value_type,
            'description': spec.description,
            'modes': list(spec.modes),
            'default_mode': spec.default_mode,
            'requires_moe': spec.requires_moe,
            'requires_capability': getattr(spec, 'requires_capability', None),
            'target': spec.target,
        }
        if availability is not None:
            av = availability.get(spec.key, {})
            entry['available'] = av.get('available', True)
            entry['reason'] = av.get('reason')
        options.append(entry)
    resp: Dict[str, Any] = {'contract': 'serveit.engine-options', 'version': 2,
            'counts': {'options': len(options)},
            'categories': sorted({s.category for s in REGISTRY}),
            'options': options}
    if model_config is not None:
        resp['model'] = model_id
        # Also expose a compact helper map for UI quick lookup
        resp['availability'] = availability
        # Expose capability summary for banner/debug
        try:
            import core.vllm_capabilities as _caps
            resp['capabilities'] = {
                'is_moe': _caps.is_moe(model_config),
                'supports_eplb': _caps.supports_eplb(model_config, model_id=model_id),
                'supports_pp': _caps.supports_pp(model_config),
                'supports_mtp': _caps.supports_mtp(model_config),
                'supports_lora': _caps.supports_lora(model_config),
                'supports_multimodal': _caps.supports_multimodal(model_config),
                'has_hybrid_attention': _caps.has_hybrid_attention(model_config),
                'is_mla': _caps.is_mla(model_config),
                'vllm_version': _caps.VLLM_VERSION,
            }
        except Exception:
            pass
    return resp


def docs_markdown() -> str:
    lines = ['| Key | Kind | Type | Category | Default mode | Capability | Description |',
             '|---|---|---|---|---|---|---|']
    for spec in sorted(REGISTRY, key=lambda s: (s.category, s.key)):
        desc = spec.description.replace('|', '\\|')
        cap = getattr(spec, 'requires_capability', None) or ''
        lines.append(f'| `{spec.key}` | {spec.kind} | {spec.value_type} | {spec.category} | {spec.default_mode} | {cap} | {desc} |')
    return '\n'.join(lines)


if __name__ == '__main__':
    print(json.dumps(manifest(), indent=2))
