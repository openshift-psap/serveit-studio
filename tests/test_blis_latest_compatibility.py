"""Scenario and routing compatibility with the pinned BLIS release."""

import json
from types import SimpleNamespace

import yaml
import pytest

from core.blis import BlisRunner
from core.config_generator import TestConfig as Config


def _runner(tmp_path):
    runner = BlisRunner(blis_home=str(tmp_path / 'home'))
    runner.resolve_model = lambda name: 'qwen3-30b-a3b'
    runner.hardware_supported = lambda gpu: True
    return runner


def _config(architecture):
    return Config(test_id='smoke', architecture=architecture, model_name='Qwen/Qwen3-30B-A3B',
                  namespace='test', isl=128, osl=32, num_users=2, tensor_parallelism=1, replicas=1,
                  prefill_replicas=1, decode_replicas=1, prefill_tp=1, decode_tp=1,
                  max_model_len=1024, max_num_seqs=8, max_num_batched_tokens=1024, block_size=16)


def test_generated_scenarios_use_embedded_engine_and_pd_router(tmp_path):
    runner = _runner(tmp_path)
    for architecture in ('aggregated', 'pd'):
        path = runner.generate_scenario(_config(architecture), architecture, str(tmp_path), fabric='roce-400g')
        scenario, deployment = list(yaml.safe_load_all(open(path)))
        assert scenario['engine'] == {'kind': 'vllm'}
        if architecture == 'pd':
            router = yaml.safe_load((tmp_path / deployment['router']['endpoint_picker_config']).read_text())
            types = {plugin['type'] for plugin in router['plugins']}
            assert {'always-disagg-pd-decider', 'disagg-profile-handler', 'max-score-picker'} <= types
            assert 'random-picker' not in types


def test_incompatible_router_fails_without_policy_substitution(tmp_path):
    runner = _runner(tmp_path)
    config = _config('pd')
    path = runner.generate_scenario(config, 'fallback', str(tmp_path), fabric='roce-400g', epp_config={'kind': 'EndpointPickerConfig'})
    runner.available = lambda: True
    runner._exec_result_file = lambda args, out_file, timeout, **kwargs: SimpleNamespace(
            returncode=1, stderr='failed to parse', stdout='')
    runner.kubectl = SimpleNamespace(run=lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout=''))
    runner.pod_name, runner.namespace = 'pod', 'test'
    assert runner.run(path, 'fallback', config) is None
    assert runner.last_epp_config_name.startswith('router/serveit-epp-')
    assert runner.last_epp_config_name in open(path).read()


def test_single_replica_preserves_supplied_epp(tmp_path):
    runner = _runner(tmp_path)
    doc = {'apiVersion': 'llm-d.ai/v1alpha1', 'kind': 'EndpointPickerConfig',
           'plugins': [{'type': 'max-score-picker'}],
           'schedulingProfiles': [{'name': 'default', 'plugins': [{'pluginRef': 'max-score-picker'}]}]}
    path = runner.generate_scenario(_config('aggregated'), 'single', str(tmp_path), epp_config=doc)
    _, deployment = list(yaml.safe_load_all(open(path)))
    ref = deployment['router']['endpoint_picker_config']
    assert ref.startswith('router/serveit-epp-')
    assert yaml.safe_load((tmp_path / ref).read_text()) == doc
    assert '--endpoint-selector=llm-d.ai/inference-serving=true' in deployment['router']['epp_flags']
    assert '--endpoint-target-ports=8000' in deployment['router']['epp_flags']


def test_ep_scenario_has_disaggregated_role_pools(tmp_path):
    runner = _runner(tmp_path)
    config = _config('ep')
    config.prefill_tp, config.decode_tp = 2, 1
    config.enable_expert_parallel = True
    path = runner.generate_scenario(config, 'ep', str(tmp_path), fabric='roce-200g')
    _, deployment = list(yaml.safe_load_all(open(path)))
    prefill, decode = deployment['pools']
    assert (prefill['role'], decode['role']) == ('prefill', 'decode')
    assert prefill['parallel']['enable_expert_parallel'] is True
    assert decode['parallel']['enable_expert_parallel'] is False
    assert deployment['pd_transfer']['connector'] == 'NixlConnector'


def test_ep_rejects_unmodelled_load_balancing_and_backends(tmp_path):
    runner = _runner(tmp_path)
    config = _config('ep')
    config.enable_eplb = True
    assert runner.generate_scenario(config, 'ep-eplb', str(tmp_path)) is None
    config.enable_eplb = False
    config.decode_all2all_backend = 'deepep'
    assert runner.generate_scenario(config, 'ep-backend', str(tmp_path)) is None


@pytest.mark.parametrize('field', ['prefill_attention_config', 'prefill_kernel_config',
                                   'speculative_extra_config', 'extra_vllm_args'])
def test_unmapped_engine_overrides_are_rejected(tmp_path, field):
    runner = _runner(tmp_path)
    config = _config('aggregated')
    setattr(config, field, 'configured')
    assert runner.generate_scenario(config, 'unsupported', str(tmp_path)) is None


def test_pd_pools_share_one_node_without_overlapping_gpus(tmp_path):
    runner = _runner(tmp_path)
    config = _config('pd')
    config.prefill_replicas, config.decode_replicas = 3, 5
    path = runner.generate_scenario(config, 'pd-shared', str(tmp_path), cluster_nodes=1)
    scenario, deployment = list(yaml.safe_load_all(open(path)))
    assert scenario['cluster']['nodes'] == 1
    allocations = [tuple(p.values()) for pool in deployment['pools'] for p in pool['gpu_placements']]
    assert len(allocations) == len(set(allocations)) == 8
    assert all(node == 0 for node, _ in allocations)


def test_aggregated_dp_ep_is_rejected_instead_of_misrepresented(tmp_path):
    runner = _runner(tmp_path)
    config = _config('aggregated')
    config.data_parallel_size = 4
    config.enable_expert_parallel = True
    assert runner.generate_scenario(config, 'unsupported', str(tmp_path)) is None


def test_per_test_load_and_duration_reach_blis(tmp_path):
    runner = _runner(tmp_path)
    config = _config('aggregated')
    config.isl, config.osl = 1, 32
    config.request_type, config.request_rate = 'concurrent', 7
    config.test_duration, config.parallel_workloads = 90, None
    config.max_requests = 2  # stale value must not constrain duration mode
    path = runner.generate_scenario(config, 'calibration', str(tmp_path))
    runner.available = lambda: True
    captured = []
    def execute(args, out_file, timeout, **kwargs):
        captured.extend(args)
        with open(out_file, 'w') as f:
            json.dump({'metrics': {}}, f)
        return SimpleNamespace(returncode=0, stderr='', stdout='')
    runner._exec_result_file = execute
    runner.run(path, 'calibration', config)
    assert captured[captured.index('--concurrency') + 1] == '7'
    assert captured[captured.index('--horizon') + 1] == '90000000'
    assert captured[captured.index('--prompt-tokens-min') + 1] == '1'
    assert int(captured[captured.index('--num-requests') + 1]) > 2


def test_failed_router_transfer_stops_run(tmp_path):
    runner = _runner(tmp_path)
    config = _config('aggregated')
    path = runner.generate_scenario(config, 'single', str(tmp_path),
                                    epp_config={'kind': 'EndpointPickerConfig'})
    runner.kubectl = SimpleNamespace(run=lambda args, **kwargs: SimpleNamespace(
        returncode=1 if args[0] == 'cp' and 'serveit-epp-' in args[1] else 0))
    runner.pod_name, runner.namespace = 'pod', 'test'
    runner._exec_result_file = lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError('must not execute'))
    assert runner.run(path, 'single', config) is None


def test_distinct_router_configs_do_not_overwrite_each_other(tmp_path):
    runner = _runner(tmp_path)
    config = _config('aggregated')
    paths = [runner.generate_scenario(config, name, str(tmp_path), epp_config=doc)
             for name, doc in [('one', {'kind': 'EndpointPickerConfig', 'plugins': [{'type': 'queue-scorer'}]}),
                               ('two', {'kind': 'EndpointPickerConfig', 'plugins': [{'type': 'max-score-picker'}]})]]
    refs = [list(yaml.safe_load_all(open(path)))[1]['router']['endpoint_picker_config'] for path in paths]
    assert refs[0] != refs[1]
    assert yaml.safe_load((tmp_path / refs[0]).read_text())['plugins'][0]['type'] == 'queue-scorer'


def test_embedded_model_does_not_load_unrelated_overlay(tmp_path):
    runner = BlisRunner(blis_home=str(tmp_path))
    runner._exec = lambda args: SimpleNamespace(returncode=0, stdout=json.dumps({'identity': 'qwen3-30b-a3b'}))
    assert runner.resolve_model('Qwen/Qwen3-30B-A3B') == 'qwen3-30b-a3b'
    assert runner._selected_overlay is None


def test_failed_workload_copy_stops_before_running_stale_spec(tmp_path):
    runner = _runner(tmp_path)
    config = _config('aggregated')
    path = runner.generate_scenario(config, 'case', str(tmp_path))
    config.parallel_workloads = [{'name': 'chat', 'isl': 128, 'osl': 32, 'concurrency': 2}]
    runner.kubectl = SimpleNamespace(run=lambda args, **kwargs: SimpleNamespace(
        returncode=1 if args[0] == 'cp' and 'serveit-workload-spec-' in args[1] else 0))
    runner.pod_name, runner.namespace = 'pod', 'test'
    runner._exec_result_file = lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError('must not execute'))
    assert runner.run(path, 'case', config) is None


def test_disabled_custom_all_reduce_is_rejected(tmp_path):
    runner = _runner(tmp_path)
    config = _config('aggregated')
    config.disable_custom_all_reduce = True
    assert runner.generate_scenario(config, 'custom-all-reduce', str(tmp_path)) is None


def test_failed_scenario_copy_stops_before_running(tmp_path):
    runner = _runner(tmp_path)
    config = _config('aggregated')
    path = runner.generate_scenario(config, 'case', str(tmp_path))
    runner.kubectl = SimpleNamespace(run=lambda args, **kwargs: SimpleNamespace(returncode=1 if args[0] == 'cp' else 0))
    runner.pod_name, runner.namespace = 'pod', 'test'
    runner._exec_result_file = lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError('must not execute'))
    assert runner.run(path, 'case', config) is None


def test_remote_attempt_directories_are_distinct(tmp_path):
    runner = _runner(tmp_path)
    runner.kubectl = SimpleNamespace(run=lambda *args, **kwargs: SimpleNamespace(returncode=0))
    runner.pod_name, runner.namespace = 'pod', 'test'
    first, second = runner._new_remote_scenario_dir(), runner._new_remote_scenario_dir()
    assert first.startswith('/tmp/blis-runs/')
    assert first != second


def test_overlay_copy_failure_cannot_reuse_stale_remote_catalog(tmp_path):
    runner = _runner(tmp_path)
    config = _config('aggregated')
    path = runner.generate_scenario(config, 'overlay-test', str(tmp_path))
    overlay = tmp_path / 'overlay'
    overlay.mkdir()
    runner._selected_overlay = str(overlay)
    runner.kubectl = SimpleNamespace(run=lambda args, **kwargs: SimpleNamespace(
        returncode=1 if args[0] == 'cp' and args[1] == str(overlay) else 0))
    runner.pod_name, runner.namespace = 'pod', 'test'
    runner._exec_result_file = lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError('must not execute'))
    with pytest.raises(ValueError, match='overlay transfer failed'):
        runner.run(path, 'overlay-test', config)


def test_parallel_input_distribution_preserves_mean_stdev_and_bounds(tmp_path):
    shapes = [{'name': 'asymmetric', 'isl': 1200, 'isl_stdev': 100,
               'isl_min': 900, 'isl_max': 1500, 'osl': 32,
               'prefix_tokens': 200, 'concurrency': 2}]
    path = BlisRunner.build_workload_spec(shapes, out_dir=str(tmp_path), max_model_len=2000)
    params = yaml.safe_load(open(path))['clients'][0]['input_distribution']['params']
    assert params == {'mean': 1000, 'std_dev': 100, 'min': 700, 'max': 1300}
    shapes[0].update(isl_min=None, isl_max=None)
    path = BlisRunner.build_workload_spec(shapes, out_dir=str(tmp_path))
    params = yaml.safe_load(open(path))['clients'][0]['input_distribution']['params']
    assert params == {'mean': 1000, 'std_dev': 100, 'min': 800, 'max': 1200}
    with pytest.raises(ValueError, match='exceeds max_model_len'):
        BlisRunner.build_workload_spec(shapes, out_dir=str(tmp_path), max_model_len=1000)
