"""Shared TP-option enumeration for the optimizer pipeline and the UI preview.

Single source of truth for "which TP values are valid for this model on this
cluster" so the preview can never drift from the run. Extracted from
RecipeOptimizer._get_valid_tp_options; behavior must match exactly.
"""

from typing import Optional, List, Tuple

GMU_BY_ROLE = {'prefill': 0.80, 'decode': 0.85, 'aggregated': 0.90}


def _gmu(role: str) -> float:
    return GMU_BY_ROLE.get(str(role or '').lower(), 0.90)


def _min_concurrency(seq_len: int) -> int:
    if seq_len < 4000:
        return 4
    if seq_len < 32000:
        return 2
    return 1


def _fp8_block_dims(model_config: Optional[dict]):
    dims = [model_config.get('intermediate_size', 0) if model_config else 0]
    if model_config and model_config.get('moe_intermediate_size'):
        dims.append(model_config['moe_intermediate_size'])
    if model_config and model_config.get('shared_expert_intermediate_size'):
        dims.append(model_config['shared_expert_intermediate_size'])
    return dims


def _is_block_quantized(model_config: Optional[dict], model_name: str) -> bool:
    if not model_config:
        return False
    if 'block' in str(model_name or '').lower():
        return True
    qcfg = model_config.get('quantization_config', {}) or {}
    for group in (qcfg.get('config_groups') or {}).values():
        if isinstance(group, dict):
            w = group.get('weights', {}) or {}
            if w.get('block_structure') or w.get('strategy') == 'block':
                return True
    return False


_PP_SUPPORTED_CACHE: List[str] = []


def effective_isl(isl, turns, prefix_tokens=0, osl=None):
    """Multi-turn context accumulation — same formula as core/test_planner.py.

    effective_total = turns × ISL + (turns−1) × OSL + prefix + 500
    """
    t = max(1, int(turns or 1))
    i = int(isl or 0)
    p = int(prefix_tokens or 0)
    o = int(osl or 0)
    overhead = 500
    return i * t + (t - 1) * o + p + overhead


def pp_supported_architectures() -> List[str]:
    """Model architectures that support vLLM Pipeline Parallelism (from pp_supported_models.yaml)."""
    global _PP_SUPPORTED_CACHE
    if _PP_SUPPORTED_CACHE:
        return _PP_SUPPORTED_CACHE
    import os
    import yaml
    path = os.path.join(os.path.dirname(__file__), 'optimizer', 'pp_supported_models.yaml')
    try:
        with open(path) as f:
            config = yaml.safe_load(f) or {}
        supported = list(config.get('dense_models') or []) + list(config.get('moe_models') or [])
    except Exception as e:
        import logging
        logging.getLogger(__name__).warning('pp_supported_architectures: failed to load pp_supported_models.yaml (%s); using fallback list', e)
        supported = ['LlamaForCausalLM', 'MistralForCausalLM', 'PhiForCausalLM', 'QwenForCausalLM',
                     'Qwen3ForCausalLM', 'GemmaForCausalLM', 'GLMForCausalLM', 'GPT2LMHeadModel',
                     'GPTNeoForCausalLM', 'GPTNeoXForCausalLM', 'BloomForCausalLM',
                     'Falcon', 'FalconForCausalLM', 'DeepseekForCausalLM',
                     'DeepseekV4ForCausalLM', 'Qwen3NextForCausalLM', 'Yi']
    _PP_SUPPORTED_CACHE = supported
    return supported


def compute_valid_tp_options(*, resources, model_size_gb, model_config, model_dtype,
                                   is_moe, isl, osl, total_gpus, role: str = 'aggregated',
                                   skip_tp16: bool = True, memory_reserve_pct: float = 0.0,
                                   use_blis: bool = False, gpu_vram_gb: Optional[float] = None,
                                   max_tp: int = 16, fallback_tp_options=(1, 2, 4, 8),
                                   model_name: str = '', objective: str = 'full_coverage',
                                   logger=None) -> Tuple[List[int], List[str]]:
    notes: List[str] = []

    def note(msg: str):
        notes.append(msg)
        if logger:
            logger(msg)

    if resources is None:
        tp_options = list(fallback_tp_options)
        gpu_budget = total_gpus
    else:
        tp_options = list(resources.get_tp_options())
        multi_node = list(resources.get_multi_node_tp_options()) if hasattr(resources, 'get_multi_node_tp_options') else []
        if multi_node and not getattr(resources, 'has_rdma', False):
            note(f"Skipping multi-node TP options {multi_node} — no RDMA (multi-node TP on eth0; use PP for multi-node)")
            multi_node = []
        tp_options = tp_options + multi_node

        seq_len = (isl or 0) + (osl or 0)
        min_conc = _min_concurrency(seq_len)
        kwargs = {}
        if use_blis and gpu_vram_gb:
            kwargs['gpu_memory_per_gpu_mb'] = int(gpu_vram_gb * 1024)
        min_tp = resources.estimate_model_gpu_requirement(
            model_size_gb=model_size_gb,
            dtype=model_dtype,
            is_moe=is_moe,
            model_config=model_config,
            seq_len=seq_len,
            min_concurrency=min_conc,
            extra_reserve_pct=memory_reserve_pct,
            gpu_memory_utilization=_gmu(role),
            **kwargs,
        )
        gpu_budget = total_gpus // 2 if objective == 'pd_only' else total_gpus
        tp_options = [tp for tp in tp_options if tp >= min_tp and tp <= min(gpu_budget, max_tp)]

    if skip_tp16 and 16 in tp_options:
        note('Skipping TP16 configurations (skip TP16 enabled)')
        tp_options = [tp for tp in tp_options if tp != 16]

    if model_config and model_dtype == 'fp8' and _is_block_quantized(model_config, model_name):
        dims = _fp8_block_dims(model_config)
        smallest = min(d for d in dims if d > 0) if any(d > 0 for d in dims) else 0
        cap = smallest // 128 if smallest > 0 else 9999
        if cap < 9999:
            before = len(tp_options)
            tp_options = [tp for tp in tp_options if tp <= cap]
            if len(tp_options) < before:
                note(f'FP8 block quantization: max TP={cap} (shared/MoE intermediate too small for higher TP)')

    if model_config:
        heads = model_config.get('num_attention_heads', 0) or 0
        if heads > 0:
            before = len(tp_options)
            tp_options = [tp for tp in tp_options if heads % tp == 0]
            if len(tp_options) < before:
                note(f'Attention heads {heads} filter — valid TP values: {tp_options}')
        n_groups = model_config.get('n_groups', 0) or 0
        if n_groups > 1:
            before = len(tp_options)
            tp_options = [tp for tp in tp_options if n_groups % tp == 0]
            if len(tp_options) < before:
                note(f'Mamba n_groups filter — valid TP values: {tp_options}')

        qcfg = model_config.get('quantization_config', {}) or {}
        is_fp4 = (
            'fp4' in str(qcfg.get('quant_method', '')).lower()
            or 'nvfp4' in str(qcfg.get('quant_method', '')).lower()
            or 'w4a4' in str(qcfg.get('quant_method', '')).lower()
            or any('fp4' in str(v).lower() for v in qcfg.values() if isinstance(v, (str, dict)))
        )
        if is_fp4:
            inter = model_config.get('intermediate_size', 0) or 0
            moe_inter = model_config.get('moe_intermediate_size', 0) or 0
            check_dims = [d for d in [inter, moe_inter] if d > 0]
            if check_dims:
                before = len(tp_options)
                tp_options = [tp for tp in tp_options if all((d // tp) % 4 == 0 for d in check_dims)]
                if len(tp_options) < before:
                    note(f'NVFP4 Marlin filter (intermediate={inter}, moe_intermediate={moe_inter}) — valid TP: {tp_options}')

        if is_moe:
            moe_inter = model_config.get('moe_intermediate_size', 0) or 0
            if moe_inter > 0:
                before = len(tp_options)
                tp_options = [tp for tp in tp_options if (moe_inter // tp) % 16 == 0]
                if len(tp_options) < before:
                    note(f'MoE Triton alignment filter (moe_intermediate={moe_inter}) — valid TP: {tp_options}')

    return tp_options or list(fallback_tp_options), notes
