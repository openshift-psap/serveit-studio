"""Read-only test-plan preview.

Enumerates what a recipe run will execute (TP calibration, aggregated search,
PD candidate pairs, EP split grid, sweeps) without deploying anything. Uses the
same TP-option enumerator as the live pipeline (core.tp_options) so the preview
cannot silently drift from the run. Calibration and winners are unknown up
front — levels and pair selection are labeled 'estimate'.
"""

from typing import Any, Dict, Optional

from core.tp_options import compute_valid_tp_options

CALIBRATION_DECODE_S = 180
CALIBRATION_PREFILL_S = 90
MAX_PD_SPLITS_PER_PAIR = 4   # pd_search._smart_pd_search upper bound per TP pair

# BLIS simulation: CPU-only, no deployment, no model load. Observed wall time
# per simulated config is ~5-25s (calibration, mixed-workload shapes).
BLIS_CALIBRATION_DECODE_S = 15
BLIS_CALIBRATION_PREFILL_S = 15
BLIS_TEST_S = 30
BLIS_PD_TP_PAIR_S = 40
BLIS_EP_SPLIT_S = 30

# Per-deployment model load estimate. Includes pod start + weight load + graph
# capture; runtime is dominated by model size (observed ~6s per GB on H200
# clusters with local NFS/LWS model cache). Unknown size → mid-size default.
MODEL_LOAD_BASE_S = 90
MODEL_LOAD_PER_GB_S = 5.0
MODEL_LOAD_MIN_S = 180
MODEL_LOAD_MAX_S = 3600


def _model_load_s(model_size_gb) -> int:
    if not model_size_gb or model_size_gb <= 0:
        return 300
    est = MODEL_LOAD_BASE_S + model_size_gb * MODEL_LOAD_PER_GB_S
    return int(min(max(est, MODEL_LOAD_MIN_S), MODEL_LOAD_MAX_S))


def _weighted_gpus(stages, use_blis=False):
    if use_blis:
        return 0.0
    total_gpu_sec = 0.0
    for st in stages:
        if not st.get('est_duration_s'):
            continue
        per_test = st['est_duration_s'] / max(st.get('count') or 1, 1)
        for item in st.get('items') or []:
            total_gpu_sec += (item.get('gpus') or _item_tp(item) or 1) * per_test
    return total_gpu_sec / 3600.0


def _item_tp(item):
    return item.get('tp') or item.get('prefill_tp') or 1


def valid_tp_options(*, resources, model_size_gb, model_config, model_dtype, is_moe,
                     isl, osl, total_gpus, skip_tp16=True,
                     memory_reserve_pct=0.0, use_blis=False,
                     gpu_vram_gb=None, max_tp=16,
                     objective='full_coverage', model_name='', role='aggregated'):
    return compute_valid_tp_options(
        resources=resources, model_size_gb=model_size_gb, model_config=model_config,
        model_dtype=model_dtype, is_moe=is_moe, isl=isl, osl=osl,
        total_gpus=total_gpus, role=role, skip_tp16=skip_tp16,
        memory_reserve_pct=memory_reserve_pct, use_blis=use_blis,
        gpu_vram_gb=gpu_vram_gb, max_tp=max_tp,
        model_name=model_name, objective=objective,
    )[0]


def _pair_kwargs(cfg):
    return dict(tp_pair_top_n=max(1, int(getattr(cfg, 'tp_pair_top_n', 4) or 4)),
                allow_asymmetric=getattr(cfg, 'allow_asymmetric_tp', False),
                allow_decode_gt_prefill=getattr(cfg, 'asymmetric_allow_decode_gt_prefill', True),
                allow_prefill_gt_decode=getattr(cfg, 'asymmetric_allow_prefill_gt_decode', True))


def _pairs_filter(pairs, *, allow_asymmetric,
                  allow_decode_gt_prefill, allow_prefill_gt_decode):
    out = []
    for p, d in pairs:
        if p != d and not allow_asymmetric:
            continue
        if p > d and not allow_prefill_gt_decode:
            continue
        if d > p and not allow_decode_gt_prefill:
            continue
        out.append((p, d))
    return out


def _tp_pairs(valid_tp, *, tp_pair_top_n, allow_asymmetric,
              allow_decode_gt_prefill, allow_prefill_gt_decode):
    """Top-N per side (proxy: largest TP = best throughput) cross product.

    Mirrors _select_tp_pairs' cross-product of top-N prefill and top-N decode
    TPs, deduplicated, asymmetry rules honored. Calibration will re-rank.
    """
    n = max(1, int(tp_pair_top_n or 1))
    top = list(sorted(set(valid_tp), reverse=True))[:n]
    return _pairs_filter([(p, d) for p in top for d in top],
                         allow_asymmetric=allow_asymmetric,
                         allow_decode_gt_prefill=allow_decode_gt_prefill,
                         allow_prefill_gt_decode=allow_prefill_gt_decode)


def _all_pairs(valid_tp, *, allow_asymmetric,
               allow_decode_gt_prefill, allow_prefill_gt_decode):
    """Every feasible (P, D) pair before the top-N selection."""
    return _pairs_filter([(p, d) for p in valid_tp for d in valid_tp],
                         allow_asymmetric=allow_asymmetric,
                         allow_decode_gt_prefill=allow_decode_gt_prefill,
                         allow_prefill_gt_decode=allow_prefill_gt_decode)


def _ep_grid(valid_tp, *, total_gpus, num_experts, allow_asymmetric):
    configs = []
    seen = set()
    for prefill_tp in valid_tp:
        for decode_tp in valid_tp:
            if prefill_tp != decode_tp and not allow_asymmetric:
                continue
            max_prefill_pods = total_gpus // prefill_tp if prefill_tp else 0
            for prefill_pods in range(1, max_prefill_pods + 1):
                prefill_gpus = prefill_tp * prefill_pods
                remaining = total_gpus - prefill_gpus
                if remaining < decode_tp:
                    continue
                decode_pods = remaining // decode_tp if decode_tp else 0
                if decode_pods < 1:
                    continue
                decode_gpus = decode_pods * decode_tp
                if prefill_gpus + decode_gpus != total_gpus:
                    continue
                prefill_ep = prefill_tp * prefill_pods
                decode_ep = decode_tp * decode_pods
                if num_experts > 1 and (num_experts % decode_ep or num_experts % prefill_ep):
                    continue
                key = (prefill_tp, decode_tp, prefill_pods, decode_pods)
                if key in seen:
                    continue
                seen.add(key)
                configs.append({'prefill_tp': prefill_tp, 'decode_tp': decode_tp,
                                'prefill_pods': prefill_pods, 'decode_pods': decode_pods,
                                'prefill_gpus': prefill_gpus, 'decode_gpus': decode_gpus,
                                'gpus': total_gpus})
    return configs


def _pp_variants(tp_options, *, total_gpus, resources, model_config, allow_intra_node=False):
    """PP variants for supported architectures.

    Two tiers, mutually exclusive:
    - same-node PP (opt-in via allow_intra_node): the whole PP pod footprint
      (tp × pp GPUs) fits a single node — valid even with RDMA, e.g.
      TP4×PP2 on an 8-GPU node. Replaces the multi-node tier entirely.
      vLLM cannot combine PP with speculative decoding; the executor strips
      speculative settings for PP configs.
    - multi-node PP (default, only without RDMA): each stage sits on its own
      node with node-local TP — the eth0-friendly scaling path.
    """
    items = []
    node_count = getattr(resources, 'gpu_node_count', 1) or 1
    has_rdma = getattr(resources, 'has_rdma', False)
    archs = (model_config or {}).get('architectures') or []
    from core.tp_options import pp_supported_architectures, pp_variant_grid
    if not any(a in pp_supported_architectures() for a in archs):
        return items
    gpus_per_node = getattr(resources, 'max_gpus_per_node', 8) or 8

    for tp, pp in pp_variant_grid(tp_options, total_gpus=total_gpus, gpu_node_count=node_count,
                                  has_rdma=has_rdma, gpus_per_node=gpus_per_node,
                                  allow_intra_node=allow_intra_node):
        replicas = total_gpus // (tp * pp)
        gpus = tp * pp * replicas
        suffix = ' · same-node' if allow_intra_node else ''
        items.append({'label': f'pp{pp} · TP{tp} · {replicas}×TP{tp} · {gpus} GPU{suffix}',
                      'tp': tp, 'pp': pp, 'replicas': replicas, 'gpus': gpus})
    return items


def _sweep_items(cfg, prefix):
    items = []
    levels = getattr(cfg, prefix + '_levels', None)
    if not (isinstance(levels, list) and levels):
        levels = list(range(1, int(getattr(cfg, prefix + '_count', 7) or 7) + 1))
    for i, _ in enumerate(levels, start=1):
        items.append({'label': f'{prefix.replace("_", " ")} level {i}'})
    return items


def _lora_sweep_items(cfg):
    items = []
    if not getattr(cfg, 'lora_enabled', False):
        # LoRA sweeps are only meaningful when LoRA itself is enabled —
        # lora_benchmark_mode defaults to "round_robin" (truthy), so gating on
        # the mode string alone surfaced the sweep for every run.
        return items
    if getattr(cfg, 'lora_sweep_enabled', False):
        items.extend(_sweep_items(cfg, 'lora_sweep'))
    items.append({'label': 'LoRA benchmark run (enabled sweeps)'})
    return items


def _concurrency_sweep_items(cfg):
    enabled = (getattr(cfg, 'inferencex_sweep_enabled', False)
               or getattr(cfg, 'concurrency_sweep_enabled', False))
    if not enabled:
        return []
    return _sweep_items(cfg, 'concurrency_sweep')


def _latency_items(cfg):
    items = []
    if getattr(cfg, 'latency_constraint_enabled', False):
        items.append({'label': (f'Latency-bounded throughput search ({getattr(cfg, "latency_constraint_ms", 500)}ms '
                                f'{getattr(cfg, "latency_constraint_percentile", "p90")} SLA)')})
    return items


def _cache_sweep_items(cfg):
    if not (getattr(cfg, 'cache_sweep_enabled', False) or getattr(cfg, 'cache_sweep_use_calibrated', False)):
        return []
    return _sweep_items(cfg, 'cache_sweep')


def _manifest_stages(cfg, tp_options, resources, model_config, is_moe, num_experts):
    """config_gen flow: enumerate every configuration that would be rendered — no deployments."""
    total_gpus = getattr(cfg, 'total_gpus', 0) or 0
    allow_asymmetric = getattr(cfg, 'allow_asymmetric_tp', False)
    use_blis = bool(getattr(cfg, 'use_blis', False))

    items = []
    for tp in tp_options:
        replicas = total_gpus // tp if tp else 0
        gpus = tp * replicas
        items.append({'label': f'manifest · aggregated · TP{tp} · {replicas}×TP{tp} · {gpus} GPU',
                      'tp': tp, 'gpus': gpus})
    # PP is never simulated — BLIS excludes it from the plan entirely;
    # unticking PP skips it here as everywhere else
    pp_items = ([] if use_blis or bool(getattr(cfg, 'skip_pp', False)) else _pp_variants(
        tp_options, total_gpus=total_gpus, resources=resources, model_config=model_config,
        allow_intra_node=bool(getattr(cfg, 'allow_intra_node_pp', False))))
    for item in pp_items:
        items.append({'label': f"manifest · PP{item['pp']} · TP{item['tp']} · {item['replicas']}×TP{item['tp']} · {item['gpus']} GPU",
                      'tp': item['tp'], 'gpus': item['gpus']})
    pairs = _tp_pairs(tp_options, **_pair_kwargs(cfg))
    for p, d in pairs:
        items.append({'label': f'manifest · PD · PTP{p} / DTP{d}',
                      'prefill_tp': p, 'decode_tp': d, 'gpus': p + d})
    if is_moe:
        ep = _ep_grid(tp_options, total_gpus=total_gpus, num_experts=num_experts,
                      allow_asymmetric=allow_asymmetric)
        for c in ep:
            items.append({'label': f"manifest · EP · PTP{c['prefill_tp']}×{c['prefill_pods']}P / DTP{c['decode_tp']}×{c['decode_pods']}D",
                          **c})
    stages = [{'name': 'Manifest generation (no deployments)',
               'kind': 'config_gen', 'exactness': 'exact', 'items': items,
               'count': len(items), 'est_duration_s': 0,
               'detail': (f'{len(items)} configurations would be rendered; '
                          f'no pods are deployed and no GPUs are used')}]
    return stages


def _goal_stages(cfg, tp_options, resources=None, model_config=None,
                 is_moe=False, num_experts=0, model_size_gb=0, use_blis=False):
    """Stage list implied by the selected job/goal."""
    _load = 0 if use_blis else _model_load_s(model_size_gb)
    goal = str(getattr(cfg, 'objective', 'full_coverage') or 'full_coverage').lower()

    def _job_deploy_items():
        arch = getattr(cfg, 'single_test_architecture', 'aggregated') or 'aggregated'
        if arch in ('aggregated', 'ep'):
            tp = int(getattr(cfg, 'single_test_tp', 0) or 0) or (tp_options[-1] if tp_options else 1)
            replicas = int(getattr(cfg, 'single_test_replicas', 0) or 1)
            return [{'label': f'{arch} · TP{tp} · {replicas} replica(s)',
                     'tp': tp, 'gpus': tp * replicas}]
        ptp = int(getattr(cfg, 'single_test_prefill_tp', 0) or 0) or (tp_options[0] if tp_options else 1)
        dtp = int(getattr(cfg, 'single_test_decode_tp', 0) or 0) or (tp_options[-1] if tp_options else 1)
        pp_count = int(getattr(cfg, 'single_test_prefill_pods', 1) or 1)
        dp_count = int(getattr(cfg, 'single_test_decode_pods', 1) or 1)
        return [{'label': f'PD · PTP{ptp}×{pp_count}P / DTP{dtp}×{dp_count}D',
                 'prefill_tp': ptp, 'decode_tp': dtp, 'gpus': ptp * pp_count + dtp * dp_count}]

    if goal == 'single_test':
        items = _job_deploy_items()
        model_load_s = _load
        per_test = BLIS_TEST_S if use_blis else (getattr(cfg, 'test_duration', 300) or 300)
        return [{'name': 'Single deployment', 'kind': 'single_test', 'exactness': 'exact',
                 'items': items, 'count': 1,
                 'est_duration_s': per_test + model_load_s,
                 'detail': (f'One exact simulation (~{per_test}s)' if use_blis
                            else f'One exact deployment (~{model_load_s // 60} min model load), benchmarked once')}]
    if goal == 'long_run':
        cycles = int(getattr(cfg, 'long_run_cycles', 10) or 10)
        model_load_s = _load
        per_cycle = BLIS_TEST_S if use_blis else (getattr(cfg, 'test_duration', 300) or 300)
        items = _job_deploy_items()
        items[0]['label'] = f'soak · {cycles} cycle(s) · ' + items[0]['label']
        return [{'name': 'Soak test', 'kind': 'long_run', 'exactness': 'exact',
                 'items': items, 'count': 1, 'est_duration_s': cycles * per_cycle + model_load_s,
                 'detail': (f'One simulation, {cycles} cycles' if use_blis
                            else f'One deployment (~{model_load_s // 60} min model load), {cycles} cycles')}]
    if goal == 'config_gen':
        return _manifest_stages(cfg, tp_options, resources, model_config, is_moe, num_experts)
    return None  # full_coverage / balanced / aggregated_only / pd_only / ep_only


def build_preview(*, cfg, resources, model_config: Optional[dict],
                  model_size_gb: float, model_dtype: str, is_moe: bool,
                  num_experts: int = 0, model_name: str = '') -> Dict[str, Any]:
    """Build the grouped stage preview for a run. Read-only enumeration."""
    total_gpus = getattr(cfg, 'total_gpus', 0) or 0
    from core.tp_options import effective_isl as _effective_isl
    turns = max(1, int(getattr(cfg, 'turns', 1) or 1))
    isl = getattr(cfg, 'isl', 3000)
    osl = getattr(cfg, 'osl', 100)
    # Multi-turn context accumulation — same formula as core/test_planner.py
    eff = _effective_isl(isl, turns, getattr(cfg, 'prefix_tokens', 0), osl)
    test_duration = getattr(cfg, 'test_duration', 300) or 300
    skip_tp16 = getattr(cfg, 'skip_tp16', True)
    memory_reserve_pct = getattr(cfg, 'memory_reserve_pct', 0.0)
    use_blis = getattr(cfg, 'use_blis', False)
    objective = str(getattr(cfg, 'objective', 'full_coverage') or 'full_coverage').lower()
    gpu_vram_gb = getattr(resources, 'gpu_memory_per_gpu_mb', 0) / 1024 if resources else None

    tp_agg = valid_tp_options(
        resources=resources, model_size_gb=model_size_gb, model_config=model_config,
        model_dtype=model_dtype, is_moe=is_moe, isl=eff, osl=osl,
        total_gpus=total_gpus, skip_tp16=skip_tp16,
        memory_reserve_pct=memory_reserve_pct, use_blis=use_blis,
        gpu_vram_gb=gpu_vram_gb, model_name=model_name,
        objective=objective, role='aggregated')
    tp_decode = valid_tp_options(
        resources=resources, model_size_gb=model_size_gb, model_config=model_config,
        model_dtype=model_dtype, is_moe=is_moe, isl=eff, osl=osl,
        total_gpus=total_gpus, skip_tp16=skip_tp16,
        memory_reserve_pct=memory_reserve_pct, use_blis=use_blis,
        gpu_vram_gb=gpu_vram_gb, model_name=model_name,
        objective=objective, role='decode')
    tp_prefill = valid_tp_options(
        resources=resources, model_size_gb=model_size_gb, model_config=model_config,
        model_dtype=model_dtype, is_moe=is_moe, isl=eff, osl=osl,
        total_gpus=total_gpus, skip_tp16=skip_tp16,
        memory_reserve_pct=memory_reserve_pct, use_blis=use_blis,
        gpu_vram_gb=gpu_vram_gb, model_name=model_name,
        objective=objective, role='prefill')
    tp_options = tp_agg

    # No RDMA: PD/EP are not valid — only aggregated configs are tested
    has_rdma = getattr(resources, 'has_rdma', False) if resources else False

    stages = []

    # Jobs morph early: single_test / long_run / config_gen collapse the plan
    goal_stages = _goal_stages(cfg, tp_options, resources=resources,
                               model_config=model_config, is_moe=is_moe,
                               num_experts=num_experts, model_size_gb=model_size_gb,
                               use_blis=use_blis)
    if goal_stages is not None:
        stages = goal_stages
        total_tests = sum(s['count'] for s in stages)
        total_duration = sum(s['est_duration_s'] for s in stages)
        return _payload(stages=stages, total_tests=total_tests, total_duration=total_duration,
                        est_gpu_hours=_weighted_gpus(stages, use_blis=use_blis),
                        model_config=model_config, tp_options=tp_options)

    model_load_s = 0 if use_blis else _model_load_s(model_size_gb)

    # Calibration — decode / prefill
    decode_items = [{'label': f'TP{tp} decode probe', 'tp': tp, 'gpus': tp} for tp in tp_decode]
    cal_decode_s = BLIS_CALIBRATION_DECODE_S if use_blis else CALIBRATION_DECODE_S
    cal_prefill_s = BLIS_CALIBRATION_PREFILL_S if use_blis else CALIBRATION_PREFILL_S
    stages.append({'name': 'TP calibration — decode', 'kind': 'calibration',
                   'exactness': 'exact', 'items': decode_items, 'count': len(decode_items),
                   'est_duration_s': len(decode_items) * (cal_decode_s + model_load_s),
                   'detail': (f'{len(decode_items)} decode probes (simulation)' if use_blis
                              else f'{len(decode_items)} decode probes × ({CALIBRATION_DECODE_S}s + ~{model_load_s // 60} min load)')})
    prefill_items = [{'label': f'TP{tp} prefill probe', 'tp': tp, 'gpus': tp} for tp in tp_prefill]
    stages.append({'name': 'TP calibration — prefill', 'kind': 'calibration',
                   'exactness': 'exact', 'items': prefill_items, 'count': len(prefill_items),
                   'est_duration_s': len(prefill_items) * (cal_prefill_s + model_load_s),
                   'detail': (f'{len(prefill_items)} prefill probes (simulation)' if use_blis
                              else f'{len(prefill_items)} prefill probes × ({CALIBRATION_PREFILL_S}s + ~{model_load_s // 60} min load)')})

    # Aggregated search — one test per valid TP (full workload)
    skip_agg = bool(getattr(cfg, 'skip_aggregated', False))
    include_agg = (not skip_agg) and objective in ('full_coverage', 'balanced', 'throughput', 'aggregated_only')
    if include_agg:
        agg_items = []
        for tp in tp_options:
            replicas = total_gpus // tp if tp else 0
            gpus = tp * replicas
            agg_items.append({'label': f'agg-tp{tp} · {replicas}×TP{tp} · {gpus} GPU',
                              'tp': tp, 'replicas': replicas, 'gpus': gpus})
        # PP variants — unless disabled. Same-node opt-in replaces the
        # multi-node tier entirely (even without RDMA): the candidates are the
        # whole-pod-fits-one-node TP×PP configurations (e.g. TP4×PP2).
        # Excluded entirely in BLIS mode: the simulator cannot map Pipeline
        # Parallelism, so advertising the tests would pad the plan with runs
        # that fail at scenario generation.
        if not use_blis and not bool(getattr(cfg, 'skip_pp', False)):
            for item in _pp_variants(tp_options, total_gpus=total_gpus,
                                     resources=resources, model_config=model_config,
                                     allow_intra_node=bool(getattr(cfg, 'allow_intra_node_pp', False))):
                agg_items.append(item)
        per_test = BLIS_TEST_S if use_blis else test_duration
        blis_pp_note = '; PP excluded in BLIS (not simulated)' if use_blis else ''
        stages.append({'name': 'Aggregated search (full workload)', 'kind': 'aggregated',
                       'exactness': 'exact', 'items': agg_items, 'count': len(agg_items),
                       'est_duration_s': len(agg_items) * (per_test + model_load_s),
                       'detail': ((f'{len(agg_items)} aggregated configurations (simulated)' if use_blis
                                   else f'{len(agg_items)} aggregated configurations × ({test_duration}s + ~{model_load_s // 60} min load)')
                                  + blis_pp_note)})

    # PD candidate pairs — splits adapt after calibration
    include_pd = (not bool(getattr(cfg, 'skip_pd', False))
                  and objective in ('full_coverage', 'balanced', 'ttft', 'pd_only') and has_rdma)
    if include_pd:
        pk = _pair_kwargs(cfg)
        asym_kwargs = {k: pk[k] for k in ('allow_asymmetric', 'allow_decode_gt_prefill', 'allow_prefill_gt_decode')}
        all_pairs = _all_pairs(tp_options, **asym_kwargs)
        tested_pairs = set(_tp_pairs(tp_options, **pk))
        pair_items = []
        for p, d in all_pairs:
            selected = (p, d) in tested_pairs
            pair_items.append({'label': f'PTP{p}/DTP{d}' + (' · selected by top-N — tested' if selected else ' · candidate (pruned after calibration)'),
                               'prefill_tp': p, 'decode_tp': d,
                               'gpus': p + d})
        pd_deploys = len(tested_pairs) * MAX_PD_SPLITS_PER_PAIR
        pd_unit = BLIS_PD_TP_PAIR_S if use_blis else test_duration
        stages.append({'name': 'PD search (candidate pairs)', 'kind': 'pd',
                       'exactness': 'estimate', 'items': pair_items, 'count': len(tested_pairs),
                       'est_duration_s': pd_deploys * (pd_unit + model_load_s),
                       'detail': (f'{len(all_pairs)} feasible pairs shown; '
                                  f'this config tests the top-{max(1, int(getattr(cfg, "tp_pair_top_n", 4) or 4))} by TP size '
                                  f'({len(tested_pairs)} pairs). The PD sweep then re-ranks after TP calibration and prunes '
                                  f'each tested pair to its best splits (up to {MAX_PD_SPLITS_PER_PAIR} each) — '
                                  f'{pd_deploys} deployments estimated' if not use_blis else
                                  f'{len(all_pairs)} feasible pairs shown; '
                                  f'this config tests the top-{max(1, int(getattr(cfg, "tp_pair_top_n", 4) or 4))} by TP size '
                                  f'({len(tested_pairs)} pairs). The PD sweep re-ranks after TP calibration and prunes '
                                  f'each tested pair to its best splits (up to {MAX_PD_SPLITS_PER_PAIR} each) — '
                                  f'{pd_deploys} simulated deployments estimated')})

    # EP search — MoE only, and only with RDMA
    include_ep = (not bool(getattr(cfg, 'skip_ep', False))
                  and objective in ('full_coverage', 'balanced', 'throughput', 'ep_only', 'dpep_only') and has_rdma)
    if is_moe and include_ep:
        ep_configs = _ep_grid(tp_options, total_gpus=total_gpus,
                              num_experts=num_experts,
                              allow_asymmetric=getattr(cfg, 'allow_asymmetric_tp', False))
        ep_items = [{'label': f"PTP{c['prefill_tp']}×{c['prefill_pods']}P / DTP{c['decode_tp']}×{c['decode_pods']}D",
                     'gpus': c['prefill_tp'] * c['prefill_pods'] + c['decode_tp'] * c['decode_pods'],
                     **c} for c in ep_configs]
        ep_unit = BLIS_EP_SPLIT_S if use_blis else test_duration
        stages.append({'name': 'EP search (expert parallelism)', 'kind': 'ep',
                       'exactness': 'exact' if objective == 'ep_only' else 'estimate',
                       'items': ep_items, 'count': len(ep_items),
                       'est_duration_s': len(ep_items) * (ep_unit + model_load_s),
                       'detail': (f'{len(ep_items)} EP splits (simulated)' if use_blis
                                  else f'{len(ep_items)} EP splits × ({test_duration}s + ~{model_load_s // 60} min load)')})

    # D-EP search (DP+EP) — DeepSeek-class MoE only; the pipeline skips it for
    # other architectures (no DeepEP all-to-all), so the preview mirrors that.
    from core.optimizer.dpep_search import DPEPSearchMixin
    moe_archs = set(DPEPSearchMixin._DEEPEP_SUPPORTED_ARCHS)
    model_archs = (model_config or {}).get('architectures') or []
    deepep_ok = bool(is_moe) and any(a in moe_archs for a in model_archs)
    if deepep_ok and not bool(getattr(cfg, 'skip_dpep', False)):
        gpus_per_node = getattr(resources, 'max_gpus_per_node', 8) or 8
        is_blis = use_blis
        dpep_items = []
        for dp_size in sorted({gpus_per_node, 4, 8, 16, 32}):
            if dp_size > gpus_per_node or dp_size > total_gpus:
                continue
            max_pods = total_gpus // (2 * dp_size)
            for pods in range(1, max_pods + 1):
                gpus_used = 2 * dp_size * pods
                label = (f'{pods}×DP{dp_size} · {2 * pods} pods (P+D) · {gpus_used} GPUs'
                         if pods > 1 else f'DP{dp_size} · 1 prefill + 1 decode pod · {gpus_used} GPUs')
                dpep_items.append({'label': label,
                                   'prefill_tp': 1, 'decode_tp': 1,
                                   'gpus': gpus_used})
        dpep_unit = BLIS_TEST_S if is_blis else test_duration
        stages.append({'name': 'D-EP search (DP+EP)', 'kind': 'dpep',
                       'exactness': 'estimate', 'items': dpep_items,
                       'count': len(dpep_items),
                       'est_duration_s': len(dpep_items) * (dpep_unit + model_load_s),
                       'detail': (f'{len(dpep_items)} DP+EP configurations (DeepSeek-class MoE) — '
                                  f'experts distributed across DP ranks, full attention replicated per GPU; '
                                  f'estimates only')})

    # 3-way compare — no new deployments; only meaningful when the plan
    # contains all three architectures
    stage_kinds = {s['kind'] for s in stages}
    if has_rdma and {'aggregated', 'pd'} <= stage_kinds and ({'ep', 'dpep'} & stage_kinds):
        stages.append({'name': '3-way compare (Aggregated vs PD vs EP)', 'kind': 'compare',
                       'exactness': 'exact', 'items': [], 'count': 0,
                       'est_duration_s': 0,
                       'detail': 'Compare winners across architectures; no new deployments'})

    # EPP tuning (only if enabled)
    epp_items = []
    if getattr(cfg, 'epp_benchmark', False):
        for i in range(int(getattr(cfg, 'epp_max_evals', 12) or 12)):
            epp_items.append({'label': f'EPP candidate {i + 1}'})
    if getattr(cfg, 'epp_calibrate_affinity', False):
        epp_items.append({'label': 'EPP affinity calibration (decode)'})
        epp_items.append({'label': 'EPP affinity calibration (prefill)'})
    if epp_items:
        epp_unit = BLIS_TEST_S if use_blis else test_duration
        stages.append({'name': 'EPP tuning candidates', 'kind': 'epp',
                       'exactness': 'estimate', 'items': epp_items, 'count': len(epp_items),
                       'est_duration_s': len(epp_items) * epp_unit,
                       'detail': (f'{len(epp_items)} EPP configurations (simulated)' if use_blis
                                  else f'{len(epp_items)} EPP configurations × {test_duration}s')})

    # Sweeps — adaptive, one stage each
    for name, items in (('Concurrency sweep', _concurrency_sweep_items(cfg)),
                        ('Cache-hit sweep', _cache_sweep_items(cfg)),
                        ('LoRA adapter-count sweep', _lora_sweep_items(cfg)),
                        ('Latency-bounded search', _latency_items(cfg))):
        if items:
            sweep_unit = BLIS_TEST_S if use_blis else test_duration
            stages.append({'name': name, 'kind': name.lower().replace(' ', '_').replace('-', '_'),
                           'exactness': 'estimate', 'items': items,
                           'count': len(items) * 2,  # ~2 candidate architectures
                           'est_duration_s': len(items) * 2 * sweep_unit,
                           'detail': (f'{len(items)} levels × ~2 candidate configurations (simulated)' if use_blis
                                      else f'{len(items)} levels × ~2 candidate configurations × {test_duration}s')})

    # Explain why an enabled toggle is missing from the plan. The toggles in
    # "What gets tested" mean "also test this architecture" — they are not
    # "only test this one". A legacy Goal like 'aggregated_only' overrides them.
    omitted = []
    pd_allowed_objectives = ('full_coverage', 'balanced', 'ttft', 'pd_only')
    ep_allowed_objectives = ('full_coverage', 'balanced', 'throughput', 'ep_only', 'dpep_only')
    legacy_goal_hint = "Your saved Goal is '%s' — this old mode overrides the toggles. Click Full configuration sweep (Step 1) to let the 'What gets tested' toggles control the plan."
    if not bool(getattr(cfg, 'skip_pd', False)) and objective not in pd_allowed_objectives:
        if objective in ('aggregated_only', 'ep_only', 'dpep_only'):
            omitted.append(legacy_goal_hint % objective + " (PD needs Full configuration sweep / Balanced / TTFT)")
        else:
            omitted.append(f"PD search hidden by Goal '{objective}' — use Full configuration sweep / Balanced / TTFT to include PD")
    elif not bool(getattr(cfg, 'skip_pd', False)) and not has_rdma:
        omitted.append("PD search hidden — cluster has no RDMA (needs RoCE or InfiniBand). Set BLIS fabric to RoCE/IB or use an RDMA-equipped cluster")
    if is_moe and not bool(getattr(cfg, 'skip_ep', False)) and objective not in ep_allowed_objectives:
        if objective in ('aggregated_only', 'pd_only'):
            omitted.append(legacy_goal_hint % objective + " (EP needs Full configuration sweep / Balanced / Throughput)")
        else:
            omitted.append(f"EP search hidden by Goal '{objective}' — use Full configuration sweep / Balanced / Throughput to include EP")
    elif is_moe and not bool(getattr(cfg, 'skip_ep', False)) and not has_rdma:
        omitted.append("EP search hidden — cluster has no RDMA")
    # D-EP is a separate axis — only for DeepSeek-class MoE; explain when hidden by toggle
    if deepep_ok and bool(getattr(cfg, 'skip_dpep', False)):
        omitted.append("D-EP search hidden — Data-Parallel+Expert-Parallel was unticked in 'What gets tested' (it means 'also test DP+EP', not 'only DP+EP')")
    if use_blis and not bool(getattr(cfg, 'skip_pp', False)):
        omitted.append("Pipeline Parallelism excluded in BLIS simulation (not simulatable) — shown as 'Not simulatable in BLIS'")

    total_tests = sum(s['count'] for s in stages)
    total_duration = sum(s['est_duration_s'] for s in stages)
    return _payload(stages=stages, total_tests=total_tests, total_duration=total_duration,
                    est_gpu_hours=_weighted_gpus(stages, use_blis=use_blis),
                    model_config=model_config, tp_options=tp_options, omitted=omitted)


def _payload(*, stages, total_tests, total_duration, est_gpu_hours, model_config, tp_options, omitted=None):  # noqa: E501
    return {
        'stages': stages,
        'omitted': list(omitted or []),
        'totals': {
            'tests': total_tests,
            'est_duration_s': total_duration,
            'est_gpu_hours': round(est_gpu_hours, 2),
            'uses_estimates': any(s['exactness'] == 'estimate' for s in stages),
        },
        'model': {
            'max_position_embeddings': (model_config or {}).get('max_position_embeddings'),
        },
        'tp_options': list(tp_options or []),
    }
