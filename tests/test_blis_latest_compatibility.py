"""Scenario and routing compatibility with the pinned BLIS release."""

import json
from types import SimpleNamespace

import yaml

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


def test_pd_router_fallback_is_staged_and_recorded(tmp_path):
    runner = _runner(tmp_path)
    config = _config('pd')
    path = runner.generate_scenario(config, 'fallback', str(tmp_path), fabric='roce-400g', epp_config={'kind': 'EndpointPickerConfig'})
    runner.available = lambda: True
    runner._exec_result_file = lambda args, out_file, timeout: (
        SimpleNamespace(returncode=1, stderr='failed to parse', stdout='')
        if 'serveit-epp.yaml' in open(path).read() else
        SimpleNamespace(returncode=0, stderr='', stdout=json.dumps({'requests': {'completed': 1}})))
    runner.kubectl = SimpleNamespace(run=lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout=''))
    runner.pod_name, runner.namespace = 'pod', 'test'
    result = runner.run(path, 'fallback', config)
    assert result['requests']['completed'] == 1
    assert runner.last_epp_config_name == 'router/default-pd.yaml'
    assert 'max-score-picker' in runner.last_epp_config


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
        returncode=1 if args[0] == 'cp' and 'serveit-workload-spec.yaml' in args[1] else 0))
    runner.pod_name, runner.namespace = 'pod', 'test'
    runner._exec_result_file = lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError('must not execute'))
    assert runner.run(path, 'case', config) is None


def test_failed_scenario_copy_stops_before_running(tmp_path):
    runner = _runner(tmp_path)
    config = _config('aggregated')
    path = runner.generate_scenario(config, 'case', str(tmp_path))
    runner.kubectl = SimpleNamespace(run=lambda args, **kwargs: SimpleNamespace(returncode=1 if args[0] == 'cp' else 0))
    runner.pod_name, runner.namespace = 'pod', 'test'
    runner._exec_result_file = lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError('must not execute'))
    assert runner.run(path, 'case', config) is None
