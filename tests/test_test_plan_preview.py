"""Unit tests for the read-only test-plan preview enumerator."""

from types import SimpleNamespace

from core import test_plan_preview
from core.system_scanner import CloudProvider


class FakeResources:
    """Minimal ClusterResources stand-in."""

    def __init__(self, total_gpus=16, gpus_per_node=8, gpu_nodes=2, has_rdma=True,
                 gpu_memory_per_gpu_mb=143771):
        self.total_gpus = total_gpus
        self.gpus_per_node = {f'node-{i}': gpus_per_node for i in range(gpu_nodes)}
        self.max_gpus_per_node = gpus_per_node
        self.min_gpus_per_node = gpus_per_node
        self.gpu_node_count = gpu_nodes
        self.total_gpu_memory_gb = 250
        self.gpu_memory_per_gpu_mb = gpu_memory_per_gpu_mb
        self.total_cpu_cores = 192
        self.total_memory_gb = 2048
        self.node_count = gpu_nodes + 1
        self.has_rdma = has_rdma
        self.rdma_capable_nodes = gpu_nodes if has_rdma else 0
        self.gpu_type = 'nvidia.com/gpu'
        self.gpu_vendor = 'NVIDIA'
        self.gpu_model = 'H200'
        self.total_network_interfaces = gpu_nodes * 4
        self.network_interfaces_by_type = {'roce': gpu_nodes * 4}
        self.network_interfaces_by_vendor = {'mellanox': gpu_nodes * 4}
        self.storage_classes = []
        self.nodes = []
        self.cloud_provider = CloudProvider.COREWEAVE

    def get_tp_options(self):
        out, tp = [], 1
        while tp <= self.max_gpus_per_node:
            out.append(tp)
            tp *= 2
        return out

    def get_multi_node_tp_options(self):
        if not self.max_gpus_per_node:
            return []
        out, tp = [], self.max_gpus_per_node * 2
        while tp <= self.total_gpus:
            out.append(tp)
            tp *= 2
        return out

    def estimate_model_gpu_requirement(self, *, model_size_gb, dtype='fp16', **kwargs):
        # Tiny model fits in one GPU; caller tests drive TP filters
        return 1


def _cfg(**overrides):
    base = dict(
        total_gpus=16, isl=3000, osl=100, test_duration=300,
        skip_tp16=True, memory_reserve_pct=0.0, use_blis=False,
        allow_asymmetric_tp=False,
        asymmetric_allow_decode_gt_prefill=True,
        asymmetric_allow_prefill_gt_decode=True,
        epp_benchmark=False, epp_calibrate_affinity=False, epp_max_evals=12,
        objective='full_coverage',
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _moe_config(**overrides):
    cfg = {
        'hidden_size': 2048, 'vocab_size': 151936, 'num_hidden_layers': 48,
        'intermediate_size': 768, 'moe_intermediate_size': 768,
        'n_routed_experts': 128, 'num_local_experts': 128, 'num_experts': 128,
        'num_attention_heads': 32, 'num_key_value_heads': 4, 'n_shared_experts': 1,
        'num_experts_per_tok': 8,
    }
    cfg.update(overrides)
    return cfg


def test_tp_options_basic():
    res = FakeResources()
    tps = test_plan_preview.valid_tp_options(
        resources=res, model_config=_moe_config(), model_size_gb=65,
        model_dtype='bf16', is_moe=True, isl=30000, osl=3000,
        total_gpus=16, skip_tp16=True)
    # 16 (2x8 spans 2 nodes, needs TP16 skipped) → base [1,2,4,8]
    assert tps == [1, 2, 4, 8]


def test_fp8_block_filters_tp():
    res = FakeResources()
    cfg = _moe_config(**{'quantization_config': {'config_groups': {
        'block_0': {'weights': {'strategy': 'block', 'block_structure': [128, 128]}}}}})
    tps = test_plan_preview.valid_tp_options(
        resources=res, model_config=cfg, model_size_gb=65,
        model_dtype='fp8', is_moe=True, isl=30000, osl=3000,
        total_gpus=16, skip_tp16=True)
    # intermediate 768 // 128 = 6 → TP8 blocked
    assert tps == [1, 2, 4]


def test_attention_head_filter():
    res = FakeResources()
    # 30 heads: TP4 excluded (30 % 4 != 0), TP8 excluded
    tps = test_plan_preview.valid_tp_options(
        resources=res, model_config=_moe_config(num_attention_heads=30),
        model_size_gb=65, model_dtype='bf16', is_moe=True,
        isl=30000, osl=3000, total_gpus=16, skip_tp16=True)
    assert tps == [1, 2]


def test_no_rdma_excludes_multi_node():
    res = FakeResources(has_rdma=False)
    tps = test_plan_preview.valid_tp_options(
        resources=res, model_config=_moe_config(),
        model_size_gb=65, model_dtype='bf16', is_moe=True,
        isl=30000, osl=3000, total_gpus=16, skip_tp16=False)  # TP16 not skipped
    # Only base [1,2,4,8]; TP16 excluded without RDMA
    assert 16 not in tps
    assert tps == [1, 2, 4, 8]


def test_build_preview_has_stages_and_totals():
    res = FakeResources()
    preview = test_plan_preview.build_preview(
        cfg=_cfg(), resources=res, model_config=_moe_config(),
        model_size_gb=65, model_dtype='bf16', is_moe=True, num_experts=128)
    kinds = [s['kind'] for s in preview['stages']]
    assert kinds[:3] == ['calibration', 'calibration', 'aggregated']
    assert 'pd' in kinds
    assert 'ep' in kinds                       # MoE → EP stage present
    assert preview['totals']['tests'] == sum(s['count'] for s in preview['stages'])
    assert preview['totals']['est_duration_s'] == sum(s['est_duration_s'] for s in preview['stages'])
    assert preview['totals']['uses_estimates'] is True


def test_dense_model_omits_ep_stage():
    res = FakeResources()
    dense = _moe_config(n_routed_experts=1, num_local_experts=1, num_experts=1)
    preview = test_plan_preview.build_preview(
        cfg=_cfg(), resources=res, model_config=dense,
        model_size_gb=19, model_dtype='bf16', is_moe=False, num_experts=0)
    kinds = [s['kind'] for s in preview['stages']]
    assert 'ep' not in kinds


def test_epp_stage_only_when_enabled():
    res = FakeResources()
    p0 = test_plan_preview.build_preview(
        cfg=_cfg(epp_benchmark=False, epp_calibrate_affinity=False),
        resources=res, model_config=_moe_config(),
        model_size_gb=65, model_dtype='bf16', is_moe=True, num_experts=128)
    kinds0 = {s['kind'] for s in p0['stages']}
    assert 'epp' not in kinds0
    p1 = test_plan_preview.build_preview(
        cfg=_cfg(epp_benchmark=True, epp_max_evals=4),
        resources=res, model_config=_moe_config(),
        model_size_gb=65, model_dtype='bf16', is_moe=True, num_experts=128)
    epp = next(s for s in p1['stages'] if s['kind'] == 'epp')
    assert epp['count'] == 4


def test_preview_zero_gpus_is_safe():
    res = FakeResources(total_gpus=0, gpu_nodes=0, gpus_per_node=0)
    preview = test_plan_preview.build_preview(
        cfg=_cfg(total_gpus=0), resources=res, model_config=None,
        model_size_gb=8, model_dtype='fp16', is_moe=False)
    assert preview['totals']['tests'] >= 0


def test_pd_pairs_respect_tp_pair_top_n():
    pairs = test_plan_preview._tp_pairs([1, 2, 4, 8], tp_pair_top_n=2,
                                        allow_asymmetric=True,
                                        allow_decode_gt_prefill=True,
                                        allow_prefill_gt_decode=True)
    assert len(pairs) == 4  # top-2 × top-2 cross product


def test_jobs_morph_single_test():
    res = FakeResources()
    preview = test_plan_preview.build_preview(
        cfg=_cfg(objective='single_test', single_test_architecture='aggregated',
                 single_test_tp=4, single_test_replicas=2),
        resources=res, model_config=_moe_config(),
        model_size_gb=65, model_dtype='bf16', is_moe=True, num_experts=128)
    assert len(preview['stages']) == 1
    assert preview['stages'][0]['kind'] == 'single_test'
    assert preview['totals']['tests'] == 1


def test_jobs_morph_long_run():
    res = FakeResources()
    preview = test_plan_preview.build_preview(
        cfg=_cfg(objective='long_run', long_run_cycles=4),
        resources=res, model_config=None,
        model_size_gb=8, model_dtype='fp16', is_moe=False)
    assert preview['stages'][0]['kind'] == 'long_run'
    assert preview['stages'][0]['count'] == 1
    assert preview['totals']['tests'] == 1


def test_jobs_morph_config_gen():
    res = FakeResources()
    preview = test_plan_preview.build_preview(
        cfg=_cfg(objective='config_gen'),
        resources=res, model_config=_moe_config(),
        model_size_gb=65, model_dtype='bf16', is_moe=True, num_experts=128)
    assert preview['totals']['tests'] > 0            # manifests enumerated, not benchmarks
    assert preview['stages'][0]['kind'] == 'config_gen'
    assert preview['totals']['est_duration_s'] == 0


def test_fail_soft_returns_error_payload():
    class BrokenConfig:
        pass
    preview = test_plan_preview.build_preview(
        cfg=BrokenConfig(), resources=None, model_config=None,
        model_size_gb=8, model_dtype='fp16', is_moe=False)
    assert preview['totals']['tests'] >= 0


def test_pp_variants_included_for_supported_arch_without_rdma():
    res = FakeResources(has_rdma=False)
    preview = test_plan_preview.build_preview(
        cfg=_cfg(), resources=res,
        model_config=_moe_config(architectures=['LlamaForCausalLM']),
        model_size_gb=65, model_dtype='bf16', is_moe=True, num_experts=128)
    agg = next(s for s in preview['stages'] if s['kind'] == 'aggregated')
    pp_items = [it for it in agg['items'] if it['label'].startswith('pp')]
    assert pp_items, 'expected multi-node PP variants for a PP-supported arch'


def test_skip_pp_drops_pp_variants():
    res = FakeResources(has_rdma=False)
    preview = test_plan_preview.build_preview(
        cfg=_cfg(skip_pp=True), resources=res,
        model_config=_moe_config(architectures=['LlamaForCausalLM']),
        model_size_gb=65, model_dtype='bf16', is_moe=True, num_experts=128)
    agg = next(s for s in preview['stages'] if s['kind'] == 'aggregated')
    assert not any(it['label'].startswith('pp') for it in agg['items'])
    # aggregated TP configs themselves are untouched
    assert any(it['label'].startswith('agg-tp') for it in agg['items'])


def test_pp_variants_absent_for_unsupported_arch():
    res = FakeResources(has_rdma=False)
    preview = test_plan_preview.build_preview(
        cfg=_cfg(), resources=res,
        model_config=_moe_config(architectures=['NotASupportedArchForPP']),
        model_size_gb=65, model_dtype='bf16', is_moe=True, num_experts=128)
    agg = next(s for s in preview['stages'] if s['kind'] == 'aggregated')
    assert not any(it['label'].startswith('pp') for it in agg['items'])


def test_no_rdma_plan_is_aggregated_only():
    res = FakeResources(has_rdma=False)
    preview = test_plan_preview.build_preview(
        cfg=_cfg(), resources=res, model_config=_moe_config(),
        model_size_gb=65, model_dtype='bf16', is_moe=True, num_experts=128)
    kinds = [s['kind'] for s in preview['stages']]
    assert 'pd' not in kinds
    assert 'ep' not in kinds
    assert 'aggregated' in kinds
    # no 3-way compare when PD/EP absent
    assert 'compare' not in kinds


def test_latency_stage_present_when_enabled():
    res = FakeResources()
    preview = test_plan_preview.build_preview(
        cfg=_cfg(latency_constraint_enabled=True, latency_constraint_ms=200),
        resources=res, model_config=_moe_config(),
        model_size_gb=65, model_dtype='bf16', is_moe=True, num_experts=128)
    latency = [s for s in preview['stages'] if s['kind'] == 'latency_bounded_search']
    assert len(latency) == 1
    assert latency[0]['count'] == 2


def test_concurrency_sweep_stage_uses_inferencex_flag():
    res = FakeResources()
    preview = test_plan_preview.build_preview(
        cfg=_cfg(inferencex_sweep_enabled=True, concurrency_sweep_count=4),
        resources=res, model_config=_moe_config(),
        model_size_gb=65, model_dtype='bf16', is_moe=True, num_experts=128)
    kinds = [s['kind'] for s in preview['stages']]
    assert 'concurrency_sweep' in kinds


def test_intra_node_pp_adds_same_node_variants_with_rdma():
    res = FakeResources(has_rdma=True)
    preview = test_plan_preview.build_preview(
        cfg=_cfg(allow_intra_node_pp=True), resources=res,
        model_config=_moe_config(architectures=['LlamaForCausalLM']),
        model_size_gb=65, model_dtype='bf16', is_moe=True, num_experts=128)
    agg = next(s for s in preview['stages'] if s['kind'] == 'aggregated')
    pp_items = [it for it in agg['items'] if it['label'].startswith('pp')]
    assert pp_items, 'expected same-node PP variants with the opt-in enabled'
    for it in pp_items:
        assert it['tp'] * it['pp'] <= FakeResources().max_gpus_per_node, \
            'same-node PP pod must fit one node'


def test_intra_node_pp_off_by_default_with_rdma():
    res = FakeResources(has_rdma=True)
    preview = test_plan_preview.build_preview(
        cfg=_cfg(), resources=res,
        model_config=_moe_config(architectures=['LlamaForCausalLM']),
        model_size_gb=65, model_dtype='bf16', is_moe=True, num_experts=128)
    agg = next(s for s in preview['stages'] if s['kind'] == 'aggregated')
    assert not any(it['label'].startswith('pp') for it in agg['items'])


def test_intra_node_pp_ignored_for_unsupported_arch():
    res = FakeResources(has_rdma=True)
    preview = test_plan_preview.build_preview(
        cfg=_cfg(allow_intra_node_pp=True), resources=res,
        model_config=_moe_config(architectures=['NotASupportedArchForPP']),
        model_size_gb=65, model_dtype='bf16', is_moe=True, num_experts=128)
    agg = next(s for s in preview['stages'] if s['kind'] == 'aggregated')
    assert not any(it['label'].startswith('pp') for it in agg['items'])


def test_intra_node_pp_respects_skip_pp():
    res = FakeResources(has_rdma=False)
    preview = test_plan_preview.build_preview(
        cfg=_cfg(skip_pp=True, allow_intra_node_pp=True), resources=res,
        model_config=_moe_config(architectures=['LlamaForCausalLM']),
        model_size_gb=65, model_dtype='bf16', is_moe=True, num_experts=128)
    agg = next(s for s in preview['stages'] if s['kind'] == 'aggregated')
    assert not any(it['label'].startswith('pp') for it in agg['items'])


def test_intra_node_pp_replaces_multi_node_without_rdma():
    # No RDMA + opt-in ON: the same-node tier replaces multi-node entirely —
    # no PP pod may span nodes, and cross-node-only candidates must be gone.
    res = FakeResources(has_rdma=False)
    preview = test_plan_preview.build_preview(
        cfg=_cfg(allow_intra_node_pp=True), resources=res,
        model_config=_moe_config(architectures=['LlamaForCausalLM']),
        model_size_gb=65, model_dtype='bf16', is_moe=True, num_experts=128)
    agg = next(s for s in preview['stages'] if s['kind'] == 'aggregated')
    pp_items = [it for it in agg['items'] if it['label'].startswith('pp')]
    assert pp_items
    assert all(it['tp'] * it['pp'] <= res.max_gpus_per_node for it in pp_items)
    assert (8, 2) not in [(it['tp'], it['pp']) for it in pp_items]  # spans 2 nodes
    # Without the opt-in, the multi-node tier still runs (incl. cross-node TP8xPP2)
    preview_off = test_plan_preview.build_preview(
        cfg=_cfg(), resources=res,
        model_config=_moe_config(architectures=['LlamaForCausalLM']),
        model_size_gb=65, model_dtype='bf16', is_moe=True, num_experts=128)
    agg_off = next(s for s in preview_off['stages'] if s['kind'] == 'aggregated')
    off_keys = {(it['tp'], it['pp']) for it in agg_off['items'] if it['label'].startswith('pp')}
    assert (8, 2) in off_keys


def test_blis_excludes_pp_rows_even_on_multi_node_without_rdma():
    # Same fixture that yields multi-node PP rows in a real run — BLIS must not list them
    res = FakeResources(has_rdma=False)
    preview = test_plan_preview.build_preview(
        cfg=_cfg(use_blis=True), resources=res,
        model_config=_moe_config(architectures=['LlamaForCausalLM']),
        model_size_gb=65, model_dtype='bf16', is_moe=True, num_experts=128)
    agg = next(s for s in preview['stages'] if s['kind'] == 'aggregated')
    assert not any(it['label'].startswith('pp') for it in agg['items'])
    assert 'PP excluded in BLIS' in agg['detail']


def test_blis_excludes_pp_rows_with_intra_node_opt_in():
    res = FakeResources(has_rdma=False)
    preview = test_plan_preview.build_preview(
        cfg=_cfg(use_blis=True, allow_intra_node_pp=True), resources=res,
        model_config=_moe_config(architectures=['LlamaForCausalLM']),
        model_size_gb=65, model_dtype='bf16', is_moe=True, num_experts=128)
    agg = next(s for s in preview['stages'] if s['kind'] == 'aggregated')
    assert not any(it['label'].startswith('pp') for it in agg['items'])


def test_blis_multi_node_pp_present_without_blis():
    # Sanity: same fixture WITHOUT BLIS does list PP rows
    res = FakeResources(has_rdma=False)
    preview = test_plan_preview.build_preview(
        cfg=_cfg(), resources=res,
        model_config=_moe_config(architectures=['LlamaForCausalLM']),
        model_size_gb=65, model_dtype='bf16', is_moe=True, num_experts=128)
    agg = next(s for s in preview['stages'] if s['kind'] == 'aggregated')
    assert any(it['label'].startswith('pp') for it in agg['items'])
