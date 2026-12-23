"""Read-only test-plan preview.

Enumerates what a recipe run will execute (TP calibration, aggregated search,
PD candidate pairs, EP split grid) without deploying anything. Mirrors the
enumeration functions used by the live pipeline; adaptive stages are labeled.

Preview = best effort; estimates are not a commitment.
"""

from typing import Any, Dict, List, Optional, Sequence

CALIBRATION_DECODE_S = 180
CALIBRATION_PREFILL_S = 90
MAX_PD_SPLITS_PER_PAIR = 4   # pd_search._smart_pd_search upper bound per TP pair


def _fp8_max_tp(model_config: Optional[dict], dtype: str, model_name: str = '') -> int:
    if not (model_config and dtype == 'fp8'):
        return 9999
    model_name = str(model_name or '').lower()
    is_block = 'block' in model_name
    if not is_block:
        qcfg = model_config.get('quantization_config', {}) or {}
        for group in (qcfg.get('config_groups') or {}).values():
            if isinstance(group, dict):
                w = group.get('weights', {}) or {}
                if w.get('block_structure') or w.get('strategy') == 'block':
                    is_block = True
                    break
    if not is_block:
        return 9999
    dims = [model_config.get('intermediate_size', 0) or 0]
    moe_intermediate = model_config.get('moe_intermediate_size', 0) or 0
    shared_expert = model_config.get('shared_expert_intermediate_size', 0) or 0
    for d in (moe_intermediate, shared_expert):
        if d:
            dims.append(d)
    smallest = min(d for d in dims if d > 0) if any(d > 0 for d in dims) else 0
    return smallest // 128 if smallest > 0 else 9999


def valid_tp_options(
    *,
    resources,
    model_config: Optional[dict],
    model_size_gb: float,
    model_dtype: str,
    is_moe: bool,
    isl: int,
    osl: int,
    total_gpus: int,
    skip_tp16: bool = True,
    memory_reserve_pct: float = 0.0,
    use_blis: bool = False,
    gpu_vram_gb: Optional[float] = None,
    max_tp: int = 16,
    model_name: str = '',
) -> List[int]:
    if resources is None:
        return []
    tp_options = list(resources.get_tp_options())
    multi_node = list(resources.get_multi_node_tp_options()) if hasattr(resources, 'get_multi_node_tp_options') else []
    if multi_node and not resources.has_rdma:
        multi_node = []
    tp_options = tp_options + multi_node
    seq_len = (isl or 0) + (osl or 0)
    min_conc = 4 if seq_len < 4000 else (2 if seq_len < 32000 else 1)
    kwargs: Dict[str, Any] = {}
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
        gpu_memory_utilization=0.85,
        **kwargs,
    )
    gpu_budget = total_gpus  # aggregated/budget-once behavior for this preview
    tp_options = [tp for tp in tp_options if tp >= min_tp and tp <= min(gpu_budget, max_tp)]
    if skip_tp16 and 16 in tp_options:
        tp_options = [tp for tp in tp_options if tp != 16]
    fp8_cap = _fp8_max_tp(model_config, model_dtype, model_name)
    if fp8_cap < 9999:
        tp_options = [tp for tp in tp_options if tp <= fp8_cap]
    if model_config:
        heads = model_config.get('num_attention_heads', 0) or 0
        if heads:
            tp_options = [tp for tp in tp_options if heads % tp == 0]
        n_groups = model_config.get('n_groups', 0) or 0
        if n_groups > 1:
            tp_options = [tp for tp in tp_options if n_groups % tp == 0]
    return tp_options


def _tp_pairs(valid_tp: Sequence[int], *,
              allow_asymmetric: bool,
              allow_decode_gt_prefill: bool,
              allow_prefill_gt_decode: bool) -> List[tuple]:
    pairs = []
    for p in valid_tp:
        for d in valid_tp:
            if p > d and not allow_asymmetric:
                continue
            if p > d and not allow_prefill_gt_decode:
                continue
            if d > p and not allow_decode_gt_prefill:
                continue
            pairs.append((p, d))
    # Primary pair first (best effort: largest TP first — calibration will re-rank)
    pairs.sort(key=lambda x: (min(x), max(x)), reverse=True)
    return pairs


def _ep_grid(valid_tp: Sequence[int], *, total_gpus: int, num_experts: int,
             allow_asymmetric: bool) -> List[dict]:
    configs = []
    seen = set()
    for prefill_tp in valid_tp:
        for decode_tp in valid_tp:
            if prefill_tp > decode_tp and not allow_asymmetric:
                continue
            max_prefill_pods = total_gpus // prefill_tp
            for prefill_pods in range(1, max_prefill_pods + 1):
                prefill_gpus = prefill_tp * prefill_pods
                remaining = total_gpus - prefill_gpus
                if remaining < decode_tp:
                    continue
                decode_pods = remaining // decode_tp
                if decode_pods < 1:
                    continue
                decode_gpus = decode_pods * decode_tp
                if prefill_gpus + decode_gpus != total_gpus:
                    continue
                decode_ep = decode_tp * decode_pods
                prefill_ep = prefill_tp * prefill_pods
                if num_experts > 1 and (num_experts % decode_ep or num_experts % prefill_ep):
                    continue
                key = (prefill_tp, decode_tp, prefill_pods, decode_pods)
                if key in seen:
                    continue
                seen.add(key)
                configs.append({
                    'prefill_tp': prefill_tp, 'decode_tp': decode_tp,
                    'prefill_pods': prefill_pods, 'decode_pods': decode_pods,
                    'prefill_gpus': prefill_gpus, 'decode_gpus': decode_gpus,
                })
    return configs


def build_preview(*, cfg, resources, model_config: Optional[dict],
                  model_size_gb: float, model_dtype: str, is_moe: bool,
                  num_experts: int = 0, model_name: str = '') -> Dict[str, Any]:
    """Build the grouped stage preview for a run. Read-only enumeration."""
    total_gpus = getattr(cfg, 'total_gpus', 0) or 0
    isl = getattr(cfg, 'isl', 3000)
    osl = getattr(cfg, 'osl', 100)
    test_duration = getattr(cfg, 'test_duration', 300) or 300
    skip_tp16 = getattr(cfg, 'skip_tp16', True)
    memory_reserve_pct = getattr(cfg, 'memory_reserve_pct', 0.0)
    use_blis = getattr(cfg, 'use_blis', False)
    gpu_vram_gb = getattr(resources, 'gpu_memory_per_gpu_mb', 0) / 1024 if resources else None
    tp_options = valid_tp_options(
        resources=resources, model_config=model_config, model_size_gb=model_size_gb,
        model_dtype=model_dtype, is_moe=is_moe, isl=isl, osl=osl,
        total_gpus=total_gpus, skip_tp16=skip_tp16,
        memory_reserve_pct=memory_reserve_pct, use_blis=use_blis,
        gpu_vram_gb=gpu_vram_gb, model_name=model_name)

    stages = []
    tp_options = tp_options or []

    # Stage: TP calibration (decode)
    decode_items = [{'label': f'TP{tp} decode probe', 'tp': tp} for tp in tp_options]
    stages.append({
        'name': 'TP calibration — decode',
        'kind': 'calibration',
        'exactness': 'exact',
        'items': decode_items,
        'count': len(decode_items),
        'est_duration_s': len(decode_items) * CALIBRATION_DECODE_S,
        'detail': f'{len(decode_items)} decode probes × {CALIBRATION_DECODE_S}s',
    })

    # Stage: TP calibration (prefill)
    prefill_items = [{'label': f'TP{tp} prefill probe', 'tp': tp} for tp in tp_options]
    stages.append({
        'name': 'TP calibration — prefill',
        'kind': 'calibration',
        'exactness': 'exact',
        'items': prefill_items,
        'count': len(prefill_items),
        'est_duration_s': len(prefill_items) * CALIBRATION_PREFILL_S,
        'detail': f'{len(prefill_items)} prefill probes × {CALIBRATION_PREFILL_S}s',
    })

    # Stage: Aggregated search (one test per TP, full workload)
    agg_items = []
    for tp in tp_options:
        replicas = total_gpus // tp if tp else 0
        gpus = tp * replicas
        agg_items.append({'label': f'agg-tp{tp} · {replicas}×TP{tp} · {gpus} GPU',
                          'tp': tp, 'replicas': replicas, 'gpus': gpus})
    stages.append({
        'name': 'Aggregated search (full workload)',
        'kind': 'aggregated',
        'exactness': 'exact',
        'items': agg_items,
        'count': len(agg_items),
        'est_duration_s': len(agg_items) * test_duration,
        'detail': f'{len(agg_items)} aggregated configurations × {test_duration}s',
    })

    # Stage: PD candidate pairs (splits adapt after calibration — labeled estimate)
    pairs = _tp_pairs(tp_options,
                      allow_asymmetric=getattr(cfg, 'allow_asymmetric_tp', False),
                      allow_decode_gt_prefill=getattr(cfg, 'asymmetric_allow_decode_gt_prefill', True),
                      allow_prefill_gt_decode=getattr(cfg, 'asymmetric_allow_prefill_gt_decode', True))
    pair_items = [{'label': f'PTP{p}/DTP{d}', 'prefill_tp': p, 'decode_tp': d}
                  for p, d in pairs]
    stages.append({
        'name': 'PD search (candidate pairs)',
        'kind': 'pd',
        'exactness': 'estimate',
        'items': pair_items,
        'count': len(pair_items),
        'est_duration_s': len(pair_items) * MAX_PD_SPLITS_PER_PAIR * test_duration,
        'detail': (f'{len(pair_items)} TP pairs × up to {MAX_PD_SPLITS_PER_PAIR} splits each — '
                   f'splits adapt after calibration'),
    })

    # Stage: EP search (MoE only; excluded when EP unsupported)
    if is_moe:
        ep_configs = _ep_grid(tp_options, total_gpus=total_gpus,
                              num_experts=num_experts,
                              allow_asymmetric=getattr(cfg, 'allow_asymmetric_tp', False))
        ep_items = [{'label': f"PTP{c['prefill_tp']}×{c['prefill_pods']}P / DTP{c['decode_tp']}×{c['decode_pods']}D",
                     **c}
                    for c in ep_configs]
        stages.append({
            'name': 'EP search (expert parallelism)',
            'kind': 'ep',
            'exactness': 'exact',
            'items': ep_items,
            'count': len(ep_items),
            'est_duration_s': len(ep_items) * test_duration,
            'detail': f'{len(ep_items)} EP splits × {test_duration}s',
        })

    # Stage: EPP tuning (only if enabled)
    epp_items = []
    if getattr(cfg, 'epp_benchmark', False):
        for i in range(int(getattr(cfg, 'epp_max_evals', 12) or 12)):
            epp_items.append({'label': f'EPP candidate {i + 1}'})
    if getattr(cfg, 'epp_calibrate_affinity', False):
        epp_items.append({'label': 'EPP affinity calibration (decode)'})
        epp_items.append({'label': 'EPP affinity calibration (prefill)'})
    if epp_items:
        stages.append({
            'name': 'EPP tuning candidates',
            'kind': 'epp',
            'exactness': 'exact',
            'items': epp_items,
            'count': len(epp_items),
            'est_duration_s': len(epp_items) * test_duration,
            'detail': f'{len(epp_items)} EPP configurations × {test_duration}s',
        })

    total_tests = sum(s['count'] for s in stages)
    total_duration = sum(s['est_duration_s'] for s in stages)
    return {
        'stages': stages,
        'totals': {
            'tests': total_tests,
            'est_duration_s': total_duration,
            'uses_estimates': any(s['exactness'] == 'estimate' for s in stages),
        },
        'model': {
            'max_position_embeddings': (model_config or {}).get('max_position_embeddings'),
        },
        'tp_options': tp_options,
    }
