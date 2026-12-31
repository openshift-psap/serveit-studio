"""BLIS results must retain their simulation provenance and request counts."""

from types import SimpleNamespace

from core.config_generator import TestConfig as Config
from core.optimizer.pipeline import RecipeOptimizer


def test_blis_result_records_simulated_fate_and_window(monkeypatch, tmp_path):
    class Runner:
        last_engine_settings = {}
        last_not_modelled = []
        last_command = None
        last_workload_spec = None
        last_epp_config = None
        last_scenario_arch = 'aggregated'
        result = {'window': {'duration_s': 2.5}, 'request_rows': [
            {'fate': 'completed'}, {'fate': 'completed'}, {'fate': 'in_flight_at_horizon'}]}

        def __init__(self, **kwargs):
            pass

        def generate_scenario(self, *args, **kwargs):
            scenario = tmp_path / 'scenario.yaml'
            scenario.write_text('kind: Scenario\ncluster:\n  hardware: h200\n  nodes: 1\n'
                                '  gpus_per_node: 8\n  host_memory_gib: 1762\n'
                                '---\nkind: Deployment\n')
            return str(scenario)

        def run(self, *args, **kwargs):
            return self.result

        def fetch_traces(self, *args, **kwargs):
            return None

        def run_replay(self, *args, **kwargs):
            return self.result

    from core.blis import BlisRunner
    Runner.duration_reached = staticmethod(BlisRunner.duration_reached)
    monkeypatch.setattr('core.blis.BlisRunner', Runner)
    Runner.summarize = staticmethod(lambda sim: {'ttft_p95_ms': 3, 'itl_mean_ms': 1, 'request_throughput': 1})
    optimizer = object.__new__(RecipeOptimizer)
    optimizer.config = SimpleNamespace(namespace='test', model_name='model/test', dataset_source_mode='synthetic',
                                       epp_config={}, blis_cluster_nodes=0, prefix_cache_hit_pct=50)
    optimizer.log_callback = lambda *args: None
    optimizer.run_id = 1
    optimizer.cluster_resources = {'gpu_model': 'H200', 'max_gpus_per_node': 8}
    optimizer._blis_epp_doc = {'kind': 'EndpointPickerConfig'}
    optimizer._gpu_catalog_name = lambda: 'h200'
    optimizer.orchestrator = SimpleNamespace(_resolve_guidellm_pod_name=lambda **kwargs: 'workload',
        deployment_manager=SimpleNamespace(kubectl=object()), _guidellm_pod_name='workload')
    config = Config(test_id='t', architecture='aggregated', model_name='model/test', namespace='test',
                    isl=128, osl=32, num_users=2, tensor_parallelism=1, replicas=1, request_type='concurrent')
    config.network_type = 'eth0'
    config.test_duration = 3
    Runner.result.update(frame={'stop': {'horizon_s': 3, 'requests': 100}},
                         requests={'generated': 3, 'completed': 2, 'timed_out': 0,
                                   'length_capped': 0, 'failed': 0, 'errored': 0},
                         reports={'engine': {'cluster': {'measured_failed_requests': 0}}})
    Runner.result['request_rows'][-1]['ended_us'] = 3000000
    config.parallel_workloads = [{'isl': 128, 'osl': 32, 'concurrency': 2}]
    result = optimizer._run_blis_test(config)
    assert result.measurement_end_reason == 'blis_simulation'
    assert result.benchmark_duration_s == 2.5
    assert (result.request_total, result.request_successful) == (3, 2)
    assert result.blis_metrics['blis_cluster'] == {
        'hardware': 'h200', 'nodes': 1, 'gpus_per_node': 8, 'host_memory_gib': 1762}
    assert 'kind: Deployment' in result.blis_metrics['blis_scenario']

    Runner.result = {'frame': {'stop': {'horizon_s': 3, 'requests': 2}},
                     'requests': {'generated': 2, 'completed': 2},
                     'window': {'duration_s': .2}, 'request_rows': [{'fate': 'completed'}]}
    exhausted = optimizer._run_blis_test(config)
    assert not exhausted.guidellm_success and 'did not reach' in exhausted.error_message

    Runner.result = {'requests': {'completed': 2, 'timed_out': 1}, 'request_rows': [
        {'fate': 'completed'}, {'fate': 'completed'}, {'fate': 'timed_out'}]}
    failed = optimizer._run_blis_test(config)
    assert not failed.guidellm_success and failed.request_errored == 1

    config.parallel_workloads = None
    # Single-shape cache-hit is now allowed in BLIS (conservative: no shared
    # prefix modeled, only sizing is cache-adjusted). Previously this was a
    # hard failure that killed all 20+ optimization configs.
    result = optimizer._run_blis_test(config)
    assert 'configured cache-hit percentage' not in (result.error_message or '')

    optimizer.config.prefix_cache_hit_pct = 0
    optimizer.config.use_corpus = True
    assert 'corpus workload' in optimizer._run_blis_test(config).error_message
    optimizer.config.use_corpus = False
    config.first_prompt_tokens = 20
    assert 'first-turn prompt' in optimizer._run_blis_test(config).error_message
    config.first_prompt_tokens = None
    optimizer.config.first_prompt_tokens = 99999  # clamped/cleared by config builder
    assert 'first-turn prompt' in optimizer._run_blis_test(config).error_message
    optimizer.config.first_prompt_tokens = None
    config.architecture, config.enable_dbo = 'ep', True
    result = optimizer._run_blis_test(config)
    assert not result.guidellm_success
    assert 'DBO (Dual Batch Overlap)' in result.error_message

    config.enable_dbo = False
    optimizer.config.dataset_source_mode = 'wekatrace'
    # WekaTrace pacing now allowed for BLIS replay (sizing/PD/EP) — not gated.
    # Mock Runner has no trace files, so it falls through to the replay path;
    # just verify the old gate is gone.
    result = optimizer._run_blis_test(config)
    assert 'WekaTrace replay pacing' not in (result.error_message or '')


def test_blis_dispatch_never_calls_real_orchestrator():
    optimizer = object.__new__(RecipeOptimizer)
    optimizer.config = SimpleNamespace(use_blis=True)
    optimizer.orchestrator = SimpleNamespace(run_test=lambda *a, **k: (_ for _ in ()).throw(AssertionError('real deploy')))
    optimizer._run_blis_test = lambda cfg, **kwargs: ('simulated', cfg)
    config = object()
    assert optimizer._execute_test(config, cleanup=True) == ('simulated', config)


def test_real_orchestrator_rejects_simulation_before_profile_or_deployment():
    import pytest
    from core.orchestrator.runner import TestOrchestrator
    runner = object.__new__(TestOrchestrator)
    runner.simulation = True
    with pytest.raises(RuntimeError, match='must use the simulator'):
        runner.run_test(SimpleNamespace(use_blis=True))


def test_blis_aggregated_search_never_deletes_real_resources():
    from core.optimizer.pd_search import PDSearchMixin
    class Optimizer(PDSearchMixin):
        config = SimpleNamespace(use_blis=True, total_gpus=8, isl=128, osl=32,
                                 namespace='ns', objective='full_coverage')
        cluster_resources = SimpleNamespace(gpu_node_count=1, has_rdma=True, max_gpus_per_node=8)
        _is_moe = False
        completed_tests, all_test_results, aggregated_search_results = {}, [], []
        orchestrator = SimpleNamespace(deployment_manager=SimpleNamespace(
            kubectl=SimpleNamespace(run=lambda *a, **k: (_ for _ in ()).throw(AssertionError('mutation')))))
        def log(self, *args): pass
        def _get_valid_tp_options(self): return [1]
        def _should_stop(self): return False
        def _create_aggregated_config(self, **kwargs): return SimpleNamespace(test_id=kwargs['test_id'])
        def _execute_test(self, *args, **kwargs):
            return SimpleNamespace(guidellm_success=True, ttft_p90=1, throughput_mean=1, throughput_p90=1)
        def _save_test_to_database(self, *args): pass
    opt = Optimizer()
    opt._search_aggregated_configs()
    assert opt.aggregated_result.guidellm_success


def test_epp_variants_render_distinct_router_documents():
    import yaml
    from core.optimizer.epp_search import EPPSpec
    optimizer = object.__new__(RecipeOptimizer)
    optimizer.config = SimpleNamespace(namespace='test', scheduler_image='', gateway_class='istio')
    optimizer.log_callback = lambda *args: None
    one = EPPSpec(name='one', arch='aggregated', scorers={'queue': 1}).to_epp_config()
    two = EPPSpec(name='two', arch='aggregated', scorers={'prefix_cache': 3, 'queue': 2}).to_epp_config()
    docs = []
    for config in (one, two):
        cm = optimizer._render_epp_configmap_readonly('aggregated', config)
        docs.append(yaml.safe_load(next(iter(cm['data'].values()))))
    assert docs[0] != docs[1]
    assert any(p['type'] == 'prefix-cache-scorer' for p in docs[1]['plugins'])


def test_tuned_epp_specs_remain_separate_by_architecture():
    from core.optimizer.epp_search import EPPSpec
    optimizer = object.__new__(RecipeOptimizer)
    optimizer.config = SimpleNamespace(epp_config={}, epp_preset='balanced', epp_custom_enabled=True, isl=1024)
    agg = EPPSpec(name='agg', arch='aggregated', picker='weighted-random-picker', scorers={'queue': 2}).to_epp_config()
    pd = EPPSpec(name='pd', arch='pd', scorers={'token_load': 1}).to_epp_config()
    optimizer._tuned_epp_by_arch = {'aggregated': agg, 'pd': pd}
    assert optimizer._build_epp_config('aggregated') == agg
    assert optimizer._build_epp_config('pd') == pd
    assert optimizer._build_epp_config('aggregated')['picker'] == 'weighted-random-picker'


def test_blis_raw_epp_config_is_not_calibrated_or_rewritten():
    optimizer = object.__new__(RecipeOptimizer)
    raw = ('apiVersion: llm-d.ai/v1\nkind: EndpointPickerConfig\nplugins:\n'
           '- type: prefix-cache-affinity-filter\n')
    optimizer.config = SimpleNamespace(use_blis=True, epp_config={'raw_yaml': raw},
                                       epp_calibrate_affinity=True)
    assert optimizer._build_epp_config('aggregated')['raw_yaml'] == raw
