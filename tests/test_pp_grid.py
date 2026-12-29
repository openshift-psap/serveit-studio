"""Unit tests for the shared PP enumeration (pp_variant_grid, the recipe-plan
PP candidate helper, and the tolerant PP size parser) — the single source of
truth shared by the preview, the executor and the Step 2/3 planner."""

from types import SimpleNamespace

from core.tp_options import pp_variant_grid, parse_pipeline_parallel_size
from core.test_planner import _pp_candidate_tests
from core.test_planner import Architecture
from core import test_plan_preview
from core.system_scanner import CloudProvider


# ---------- parse_pipeline_parallel_size ----------

def test_parse_pp_size_accepts_ints_and_numeric_strings():
    assert parse_pipeline_parallel_size(2) == 2
    assert parse_pipeline_parallel_size('3') == 3
    assert parse_pipeline_parallel_size(4.0) == 4
    assert parse_pipeline_parallel_size(True) == 1


def test_parse_pp_size_tolerates_cache_restore_garbage():
    assert parse_pipeline_parallel_size(None) == 0
    assert parse_pipeline_parallel_size('') == 0
    assert parse_pipeline_parallel_size('abc') == 0
    assert parse_pipeline_parallel_size('2.5.1') == 0
    assert parse_pipeline_parallel_size([2]) == 0


def test_parse_pp_size_never_negative():
    assert parse_pipeline_parallel_size(-4) == 0


# ---------- pp_variant_grid ----------

def test_grid_no_rdma_multi_node_tier():
    got = list(pp_variant_grid([2, 4, 8], total_gpus=16, gpu_node_count=2,
                               has_rdma=False, gpus_per_node=8))
    assert got == [(2, 2), (4, 2), (8, 2)]


def test_grid_rdma_without_optin_yields_nothing():
    assert list(pp_variant_grid([2, 4, 8], total_gpus=16, gpu_node_count=2,
                                has_rdma=True, gpus_per_node=8)) == []


def test_grid_single_node_without_optin_yields_nothing():
    assert list(pp_variant_grid([2, 4, 8], total_gpus=8, gpu_node_count=1,
                                has_rdma=False, gpus_per_node=8)) == []


def test_grid_same_node_optin_replaces_multi_node_even_without_rdma():
    got = list(pp_variant_grid([2, 4, 8], total_gpus=16, gpu_node_count=2,
                               has_rdma=False, gpus_per_node=8,
                               allow_intra_node=True))
    # same-node footprints only: TP2 → PP2..4, TP4 → PP2, TP8 → none (8×2 > 8/node)
    assert got == [(2, 2), (2, 3), (2, 4), (4, 2)]


def test_grid_same_node_optin_valid_with_rdma():
    got = list(pp_variant_grid([4, 8], total_gpus=16, gpu_node_count=2,
                               has_rdma=True, gpus_per_node=8,
                               allow_intra_node=True))
    assert got == [(4, 2)]


def test_grid_drops_pairs_without_a_replica():
    # tp*pp > total_gpus leaves no replica — must not be enumerated
    got = list(pp_variant_grid([8], total_gpus=8, gpu_node_count=2,
                               has_rdma=False, gpus_per_node=8))
    assert got == []


def test_grid_skips_tp_larger_than_node():
    got = list(pp_variant_grid([16], total_gpus=32, gpu_node_count=4,
                               has_rdma=False, gpus_per_node=8))
    assert got == []


# ---------- _pp_candidate_tests (Step 2/3 planner) ----------

def _pp_tests(**overrides):
    base = dict(recipe_step=2, step_name='Decode Pareto', workload_isl=1, workload_osl=512,
                max_gpus_to_use=16, node_count=2, has_rdma=False, max_gpus_per_node=8,
                allow_intra_node_pp=False, use_blis=False, skip_pp=False,
                pp_model_supported=True, architecture=Architecture.AGGREGATED)
    base.update(overrides)
    return _pp_candidate_tests([2, 4, 8], **base)


def test_planner_pp_multi_node_default_on_no_rdma():
    got = _pp_tests()
    assert [(t.tp, t.pipeline_parallelism) for t in got] == [(2, 2), (4, 2), (8, 2)]
    assert all(t.recipe_phase == 'decode_pareto' for t in got)
    assert all(t.gpus_required == 16 for t in got)


def test_planner_pp_absent_in_blis():
    assert _pp_tests(use_blis=True) == []


def test_planner_pp_absent_when_user_unticked_pp():
    assert _pp_tests(skip_pp=True) == []


def test_planner_pp_absent_for_unsupported_model():
    assert _pp_tests(pp_model_supported=False) == []


def test_planner_same_node_optin_replaces_multi_node():
    got = _pp_tests(allow_intra_node_pp=True, has_rdma=False)
    assert [(t.tp, t.pipeline_parallelism) for t in got] == [(2, 2), (2, 3), (2, 4), (4, 2)]


def test_planner_step3_naming_and_workload():
    got = _pp_tests(recipe_step=3, step_name='Prefill Efficiency',
                    workload_isl=2048, workload_osl=1)
    assert all(t.recipe_phase == 'prefill_efficiency' for t in got)
    assert all(t.test_name.startswith('Step 3: Prefill Efficiency - TP=') for t in got)
    assert all(t.workload_isl == 2048 and t.workload_osl == 1 for t in got)


# ---------- config_gen manifest respects the PP untick ----------

class FakeResources:
    def __init__(self):
        self.total_gpus = 16
        self.gpus_per_node = {'n0': 8, 'n1': 8}
        self.max_gpus_per_node = 8
        self.min_gpus_per_node = 8
        self.gpu_node_count = 2
        self.gpu_type = 'nvidia.com/gpu'
        self.has_rdma = False
        self.total_gpu_memory_gb = 250
        self.gpu_memory_per_gpu_mb = 143771
        self.cloud_provider = CloudProvider.COREWEAVE
        self.nodes = []
        self.storage_classes = []

    def get_tp_options(self):
        out, tp = [], 1
        while tp <= self.max_gpus_per_node:
            out.append(tp)
            tp *= 2
        return out

    def get_multi_node_tp_options(self):
        return [16]

    def estimate_model_gpu_requirement(self, **kwargs):
        return 1


def _resources():
    return FakeResources()


def _cfg(**overrides):
    base = dict(
        total_gpus=16, isl=3000, osl=100, test_duration=300,
        skip_tp16=True, memory_reserve_pct=0.0, use_blis=False,
        objective='config_gen', allow_asymmetric_tp=False,
        asymmetric_allow_decode_gt_prefill=True,
        asymmetric_allow_prefill_gt_decode=True,
        epp_benchmark=False, epp_calibrate_affinity=False, epp_max_evals=12,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _model_config():
    return {'hidden_size': 2048, 'vocab_size': 151936, 'num_hidden_layers': 48,
            'intermediate_size': 768, 'moe_intermediate_size': 768,
            'n_routed_experts': 128, 'num_local_experts': 128, 'num_experts': 128,
            'num_attention_heads': 32, 'num_key_value_heads': 4, 'n_shared_experts': 1,
            'num_experts_per_tok': 8, 'architectures': ['LlamaForCausalLM']}


def test_manifest_lists_pp_by_default_on_no_rdma_cluster():
    preview = test_plan_preview.build_preview(
        cfg=_cfg(), resources=_resources(), model_config=_model_config(),
        model_size_gb=65, model_dtype='bf16', is_moe=True, num_experts=128)
    manifest = next(s for s in preview['stages'] if s['kind'] == 'config_gen')
    assert any(it['label'].startswith('manifest · PP') for it in manifest['items'])


def test_manifest_omits_pp_when_pp_unticked():
    preview = test_plan_preview.build_preview(
        cfg=_cfg(skip_pp=True), resources=_resources(), model_config=_model_config(),
        model_size_gb=65, model_dtype='bf16', is_moe=True, num_experts=128)
    manifest = next(s for s in preview['stages'] if s['kind'] == 'config_gen')
    assert not any(it['label'].startswith('manifest · PP') for it in manifest['items'])
