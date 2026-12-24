"""Completed architecture-specific EPP winners survive a run restart."""
import json
import sqlite3
from types import SimpleNamespace

from core.optimizer.epp_search import EPPSpec
from core.optimizer.pipeline import RecipeOptimizer


def test_resume_restores_ep_final_and_reapplies_its_exact_picker(tmp_path, monkeypatch):
    from pathlib import Path
    monkeypatch.setattr(Path, 'exists', lambda self: True)
    spec = EPPSpec(name='final-weighted', arch='ep', phase='final',
                   picker='weighted-random-picker', scorers={'queue': 2})
    db = tmp_path / 'results.db'
    with sqlite3.connect(db) as conn:
        conn.execute('CREATE TABLE test_configurations (run_id INTEGER, status TEXT, config_name TEXT, '
                     'architecture TEXT, ttft_p90 REAL, test_config_json TEXT, metrics_json TEXT)')
        conn.execute('INSERT INTO test_configurations VALUES (?,?,?,?,?,?,?)',
                     (1, 'completed', 'step11-epp-ep-final-weighted', 'ep', 80,
                      json.dumps({'epp_config': spec.to_epp_config(), 'enable_dbo': False, 'test_duration': 60}),
                      json.dumps({'duration_exceeded': True, 'configured_duration_s': 60,
                                  'additional_metrics': {'fate': {'timed_out': 0, 'length_capped': 0, 'failed': 0, 'errored': 0}, 'blis_measured_failed_requests': 0}})))
        conn.execute('INSERT INTO test_configurations VALUES (?,?,?,?,?,?,?)',
                     (1, 'completed', 'step7-ep-invalid', 'ep', 10,
                      json.dumps({'enable_dbo': True}), '{}'))
        conn.execute('INSERT INTO test_configurations VALUES (?,?,?,?,?,?,?)',
                     (1, 'completed', 'step11-epp-ep-legacy', 'ep', 5,
                      json.dumps({'epp_config': spec.to_epp_config()}), '{}'))
        conn.execute('INSERT INTO test_configurations VALUES (?,?,?,?,?,?,?)',
                     (1, 'completed', 'step11-epp-aggregated-legacy', 'aggregated', 5,
                      json.dumps({'epp_config': spec.to_epp_config(), 'enable_dbo': False}), '{}'))
        conn.execute('INSERT INTO test_configurations VALUES (?,?,?,?,?,?,?)',
                     (1, 'completed', 'step11-epp-aggregated-final-short', 'aggregated', 5,
                      json.dumps({'enable_dbo': False, 'test_duration': 60}),
                      json.dumps({'configured_duration_s': 60, 'duration_exceeded': False,
                                  'additional_metrics': {'fate': {'timed_out': 0, 'length_capped': 0, 'failed': 0, 'errored': 0}, 'blis_measured_failed_requests': 0}})))
        conn.execute('INSERT INTO test_configurations VALUES (?,?,?,?,?,?,?)',
                     (1, 'completed', 'step6-agg-failed', 'aggregated', 1,
                      json.dumps({'enable_dbo': False}),
                      json.dumps({'additional_metrics': {'fate': {'timed_out': 1}}})))

    optimizer = object.__new__(RecipeOptimizer)
    optimizer.run_id = 1
    optimizer.db_manager = SimpleNamespace(get_connection=lambda: sqlite3.connect(db))
    optimizer.config = SimpleNamespace(total_gpus=8, use_blis=True, epp_apply_tuned=True,
                                       epp_auto_weights={}, lora_enabled=False,
                                       latency_constraint_enabled=False)
    optimizer.completed_tests, optimizer.epp_benchmark_results, optimizer.all_test_results = {}, {}, []
    optimizer.aggregated_result, optimizer.pareto_results = None, []
    optimizer.best_ep_result = SimpleNamespace(ttft_p90=100)
    logs = []
    optimizer.log_callback = lambda *args: logs.append(args)
    optimizer._rebuild_state_from_db = lambda: None
    optimizer._load_completed_tests()
    assert 'step7-ep-invalid' not in optimizer.completed_tests
    assert 'step11-epp-ep-legacy' not in optimizer.completed_tests
    assert 'step11-epp-aggregated-legacy' not in optimizer.completed_tests
    assert 'step11-epp-aggregated-final-short' not in optimizer.completed_tests
    assert 'step6-agg-failed' not in optimizer.completed_tests
    assert 'ep' in optimizer.epp_benchmark_results, logs
    name, weights, result = optimizer.epp_benchmark_results['ep'][0]
    assert name == 'final-weighted'
    assert weights['phase'] == 'final'
    assert result.ttft_p90 == 80
    optimizer._apply_best_epp_config()
    assert optimizer._build_epp_config('ep')['picker'] == 'weighted-random-picker'
    assert optimizer._build_epp_config('ep')['spec'] == spec.to_dict()


def test_epp_search_uses_selected_throughput_winner(tmp_path):
    from core.optimizer.epp_tuning import EPPTuningMixin
    from dataclasses import asdict
    from core.config_generator import TestConfig
    db = tmp_path / 'topologies.db'
    with sqlite3.connect(db) as conn:
        conn.execute('CREATE TABLE test_configurations (run_id INTEGER, status TEXT, config_name TEXT, '
                         'architecture TEXT, tensor_parallelism INTEGER, decode_tp INTEGER, prefill_pods INTEGER, '
                         'decode_pods INTEGER, ttft_p90 REAL, ttft_p99 REAL, throughput_p90 REAL, test_config_json TEXT, metrics_json TEXT, '
                         'ttft_p50 REAL, ttft_p95 REAL)')
        for name, tp, latency, throughput in [('step6-fast', 4, 100, 40), ('step6-throughput', 2, 200, 80)]:
            saved = TestConfig(test_id=name, architecture='aggregated', model_name='test/model',
                               namespace='test', isl=128, osl=32, num_users=8,
                               tensor_parallelism=tp, replicas=8 // tp, max_num_seqs=77)
            conn.execute('INSERT INTO test_configurations VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                         (1, 'completed', name, 'aggregated', tp, None, 8 // tp, 0, latency, latency,
                          throughput, json.dumps(asdict(saved)),
                          json.dumps({'duration_exceeded': True, 'configured_duration_s': saved.test_duration,
                                      'additional_metrics': {'fate': {'timed_out': 0, 'length_capped': 0, 'failed': 0, 'errored': 0},
                                                             'blis_measured_failed_requests': 0}}), latency, latency))
    opt = object.__new__(RecipeOptimizer)
    opt.db_manager = SimpleNamespace(get_connection=lambda: sqlite3.connect(db))
    opt.run_id = 1
    opt.config = SimpleNamespace(use_blis=True, epp_benchmark=True, stop_mode='duration',
                                 dataset_source_mode='synthetic', qps=8, total_gpus=8, isl=128, osl=32,
                                 namespace='test', objective='throughput', epp_auto_weights={})
    opt.aggregated_result = SimpleNamespace(test_id='step6-throughput', ttft_p90=200)
    opt.pareto_results, opt.epp_benchmark_results, opt.all_test_results = [], {}, []
    opt.log_callback = lambda *args: None
    opt._should_stop = lambda: False
    seen = []
    opt._create_aggregated_config = lambda **kw: (_ for _ in ()).throw(AssertionError('baseline rebuilt'))
    opt._get_best_result_prom = lambda arch: {}
    opt._run_epp_search = lambda manager, arch, cfg, concurrency, pods: seen.append((arch, cfg.tensor_parallelism, pods, cfg.max_num_seqs)) or []
    opt.orchestrator = SimpleNamespace(deployment_manager=SimpleNamespace(kubectl=SimpleNamespace()))
    EPPTuningMixin._benchmark_epp_strategies(opt)
    assert seen == [('aggregated', 2, 4, 77)]


def test_blis_epp_search_rejects_max_request_mode():
    optimizer = object.__new__(RecipeOptimizer)
    optimizer.config = SimpleNamespace(epp_benchmark=True, use_blis=True, stop_mode='max_requests')
    logs = []
    optimizer.log_callback = lambda message, level: logs.append(message)
    optimizer._benchmark_epp_strategies()
    assert any('max-request stopping' in message for message in logs)


def test_constrained_objective_does_not_silently_use_p90_when_percentile_is_missing():
    optimizer = object.__new__(RecipeOptimizer)
    optimizer.config = SimpleNamespace(use_blis=True, epp_apply_tuned=True, lora_enabled=True)
    optimizer.log_callback = lambda *args: None
    optimizer.aggregated_result = SimpleNamespace(ttft_p90=100)
    optimizer.pareto_results = []
    spec = EPPSpec(name='final', arch='aggregated', phase='final', scorers={'queue': 1})
    optimizer.epp_benchmark_results = {'aggregated': [('final', spec.legacy_weights(),
                                                       SimpleNamespace(ttft_p90=50, guidellm_success=True))]}
    optimizer._apply_best_epp_config()
    assert not getattr(optimizer, '_tuned_epp_by_arch', {})


def test_full_duration_evidence_requires_requested_horizon_and_zero_errors():
    from core.orchestrator.parser import full_duration_evidence
    config = {'stop_mode': 'duration', 'test_duration': 60}
    metrics = {'success': True, 'request_errored': 0, 'duration_exceeded': True,
               'configured_duration_s': 60, 'request_incomplete': 0}
    assert full_duration_evidence(metrics, config)
    assert not full_duration_evidence({**metrics, 'request_errored': 1}, config)
    assert not full_duration_evidence({**metrics, 'configured_duration_s': 30}, config)
    assert not full_duration_evidence({**metrics, 'request_incomplete': 2}, config)
    assert not full_duration_evidence({k: v for k, v in metrics.items() if k != 'request_incomplete'}, config)
    capped = {'stop_mode': 'max_requests', 'max_requests': 10}
    assert full_duration_evidence({'success': True, 'request_errored': 0,
                                   'requests_exhausted': True, 'created_requests': 10,
                                   'request_incomplete': 0}, capped)
    assert not full_duration_evidence({'success': True, 'request_errored': 0,
                                       'requests_exhausted': True, 'created_requests': 9,
                                       'request_incomplete': 0}, capped)


def test_screening_result_is_not_applied_without_final_validation():
    optimizer = object.__new__(RecipeOptimizer)
    optimizer.config = SimpleNamespace(use_blis=True, epp_apply_tuned=True)
    optimizer.log_callback = lambda *args: None
    spec = EPPSpec(name='screen', arch='aggregated', phase='screen', scorers={'queue': 1})
    optimizer.epp_benchmark_results = {'aggregated': [('screen', spec.legacy_weights(),
                                                       SimpleNamespace(ttft_p90=1))]}
    optimizer._apply_best_epp_config()
    assert not getattr(optimizer, '_tuned_epp_by_arch', {})


def test_tuned_epp_does_not_change_other_architecture_auto_weights():
    optimizer = object.__new__(RecipeOptimizer)
    original = {'queue_weight': 7, 'prefix_cache_weight': 4}
    optimizer.config = SimpleNamespace(use_blis=True, epp_apply_tuned=True,
                                       epp_auto_weights=dict(original), lora_enabled=False,
                                       latency_constraint_enabled=False)
    optimizer.log_callback = lambda *args: None
    optimizer.aggregated_result = SimpleNamespace(ttft_p90=100)
    optimizer.pareto_results = []
    spec = EPPSpec(name='final', arch='aggregated', phase='final', scorers={'queue': 1})
    epp_cfg = SimpleNamespace(test_duration=60, stop_mode='duration', max_requests=None)
    optimizer.epp_benchmark_results = {'aggregated': [('final', spec.legacy_weights(),
                                                       SimpleNamespace(ttft_p90=50, guidellm_success=True,
                                                                       epp_test_config=epp_cfg,
                                                                       duration_exceeded=True,
                                                                       configured_duration_s=60,
                                                                                        blis_metrics={'fate': {'timed_out': 0, 'length_capped': 0, 'failed': 0, 'errored': 0},
                                                                                     'blis_measured_failed_requests': 0}))]}
    optimizer._apply_best_epp_config()
    assert optimizer.config.epp_auto_weights == original
    assert 'aggregated' in optimizer._tuned_epp_by_arch
    assert 'pd' not in optimizer._tuned_epp_by_arch


def test_validated_epp_winner_is_retained_with_default_sweep_setting():
    optimizer = object.__new__(RecipeOptimizer)
    optimizer.config = SimpleNamespace(use_blis=True, concurrency_sweep_use_epp_tuned=False,
                                       lora_enabled=False, latency_constraint_enabled=False)
    optimizer.log_callback = lambda *args: None
    optimizer.aggregated_result = SimpleNamespace(ttft_p90=100)
    optimizer.pareto_results = []
    spec = EPPSpec(name='final', arch='aggregated', phase='final', scorers={'queue': 1})
    epp_cfg = SimpleNamespace(test_duration=60, stop_mode='duration', max_requests=None)
    optimizer.epp_benchmark_results = {'aggregated': [('final', spec.legacy_weights(),
                                                       SimpleNamespace(ttft_p90=50, guidellm_success=True,
                                                                       epp_test_config=epp_cfg,
                                                                       duration_exceeded=True,
                                                                       configured_duration_s=60,
                                                                                        blis_metrics={'fate': {'timed_out': 0, 'length_capped': 0, 'failed': 0, 'errored': 0},
                                                                                     'blis_measured_failed_requests': 0}))]}
    optimizer._apply_best_epp_config()
    assert optimizer._tuned_epp_by_arch['aggregated']['spec'] == spec.to_dict()


def test_epp_winner_compares_same_selected_percentile():
    optimizer = object.__new__(RecipeOptimizer)
    optimizer.config = SimpleNamespace(use_blis=True, epp_config={'raw_yaml': 'original'}, lora_enabled=False,
                                       latency_constraint_enabled=True, latency_constraint_percentile='p99')
    optimizer.log_callback = lambda *args: None
    optimizer.aggregated_result = SimpleNamespace(ttft_p90=100, ttft_p99=200)
    optimizer.pareto_results = []
    spec = EPPSpec(name='winner', arch='aggregated', phase='final', scorers={'queue': 1})
    epp_cfg = SimpleNamespace(test_duration=60, stop_mode='duration', max_requests=None)
    optimizer.epp_benchmark_results = {'aggregated': [('winner', spec.legacy_weights(),
                                                       SimpleNamespace(ttft_p90=90, ttft_p99=150,
                                                                       guidellm_success=True,
                                                                       epp_test_config=epp_cfg,
                                                                       duration_exceeded=True,
                                                                       configured_duration_s=60,
                                                                                        blis_metrics={'fate': {'timed_out': 0, 'length_capped': 0, 'failed': 0, 'errored': 0},
                                                                                     'blis_measured_failed_requests': 0}))]}
    optimizer._apply_best_epp_config()
    assert optimizer._tuned_epp_by_arch['aggregated']['spec'] == spec.to_dict()
    optimizer._building_baseline_sweep = True
    assert optimizer._build_epp_config('aggregated') != optimizer._tuned_epp_by_arch['aggregated']


def test_single_pod_epp_skip_serializes_without_metrics():
    optimizer = object.__new__(RecipeOptimizer)
    optimizer.config = SimpleNamespace(qps=1, total_gpus=1, objective='single_test')
    for field in ('optimal_decode_tp', 'optimal_prefill_tp', 'aggregated_result',
                  'latency_bounded_result', 'calibrated_pd_result', 'calibrated_agg_result',
                  'best_ep_result', 'best_ep_config', 'calibrated_ep_result',
                  'sustainable_throughput_rps', 'achievable_concurrency'):
        setattr(optimizer, field, None)
    for field in ('feasible_splits', 'pareto_results', 'all_test_results',
                  'aggregated_search_results', 'ep_results'):
        setattr(optimizer, field, [])
    optimizer.constraint_notes = []
    optimizer.stopped = False
    optimizer.epp_benchmark_results = {'aggregated': [('_skipped_single_pod', {}, None)]}
    row = optimizer._build_results()['epp_tuning']['aggregated'][0]
    assert row['status'] == 'skipped'
    assert row['ttft_p90'] is None
    assert row['weights']['prefix_cache'] is None


def test_report_winner_only_uses_successful_final_epp():
    from core.report_analysis import _validated_epp_winner
    import yaml
    def manifest(picker):
        body = yaml.safe_dump({'kind': 'EndpointPickerConfig', 'plugins': [{'type': picker}]})
        return json.dumps({'epp-configmap': yaml.safe_dump({'data': {'router.yaml': body}})})
    winner = _validated_epp_winner({'phase': 'screen', 'validated': True, 'ttft_p90': 1, 'name': 'screen'},
                                   manifest('screen-picker'), None)
    assert winner is None
    assert _validated_epp_winner({'phase': 'final', 'validated': False, 'ttft_p90': 1, 'name': 'old'},
                                 manifest('old-picker'), None) is None
    winner = _validated_epp_winner({'phase': 'final', 'validated': True, 'ttft_p90': 10, 'name': 'final'},
                                   manifest('final-picker'), winner)
    winner = _validated_epp_winner({'phase': 'screen', 'validated': True, 'ttft_p90': .5, 'name': 'screen'},
                                   manifest('screen-picker'), winner)
    assert winner[2] == 'final'
    assert winner[1]['plugins'][0]['type'] == 'final-picker'
    winner = _validated_epp_winner({'phase': 'final', 'validated': True, 'ttft_p90': 20, 'ttft_p99': 30, 'name': 'low-p90-high-p99'},
                                   manifest('old-picker'), None, 'p99')
    winner = _validated_epp_winner({'phase': 'final', 'validated': True, 'ttft_p90': 30, 'ttft_p99': 15, 'name': 'better-p99'},
                                   manifest('better-picker'), winner, 'p99')
    assert winner[0] == 15
    assert winner[2] == 'better-p99'
