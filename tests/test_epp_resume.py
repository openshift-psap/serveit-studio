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
                      json.dumps({'epp_config': spec.to_epp_config()}), '{}'))
        conn.execute('INSERT INTO test_configurations VALUES (?,?,?,?,?,?,?)',
                     (1, 'completed', 'step7-ep-invalid', 'ep', 10,
                      json.dumps({'enable_dbo': True}), '{}'))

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
    assert 'ep' in optimizer.epp_benchmark_results, logs
    name, weights, result = optimizer.epp_benchmark_results['ep'][0]
    assert name == 'final-weighted'
    assert weights['phase'] == 'final'
    assert result.ttft_p90 == 80
    optimizer._apply_best_epp_config()
    assert optimizer._build_epp_config('ep')['picker'] == 'weighted-random-picker'
    assert optimizer._build_epp_config('ep')['spec'] == spec.to_dict()
