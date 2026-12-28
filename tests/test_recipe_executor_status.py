"""Final-status honesty for the recipe path (run_prepared).

A run must never be marked 'completed' when its tests failed or the user
stopped it. Run 505 was finalized as 'completed' even though its EPP
screening never produced a single result — every failed variant left no
trace and the DB showed only successes.
"""

import types

from core.config_generator import TestConfig


class _Conn:
    def __init__(self, cursor):
        self._cursor = cursor

    def __enter__(self):
        return self._cursor

    def __exit__(self, *a):
        return False


class FakeCursor:
    """Serves the failed-count SELECT; records UPDATE statements."""

    def __init__(self, failed_count):
        self.failed_count = failed_count
        self.updates = []

    def execute(self, sql, params=()):
        if sql.strip().upper().startswith('SELECT COUNT(*)'):
            self._result = (self.failed_count,)
        elif sql.strip().upper().startswith('UPDATE'):
            self.updates.append((sql, params))
            self._result = ()
        else:
            self._result = ()
        return self

    def fetchone(self):
        return self._result


def _cfg():
    return TestConfig(
        test_id='t', architecture='aggregated',
        model_name='meta-llama/Llama-3.1-70B-Instruct', namespace='test-ns',
        isl=128, osl=32, num_users=4, tensor_parallelism=1, replicas=1,
        test_duration=60,
    )


def _prepared(tmp_path, run_id=42):
    return {'status': 'prepared', 'request_id': 'req-test', 'run_id': run_id,
            'config': _cfg(), 'db_path': str(tmp_path / 'db.sqlite')}


def _run(monkeypatch, tmp_path, *, optimize_results, failed_count):
    import core.recipe_executor as executor
    import core.model_staging as ms

    monkeypatch.setattr(ms, 'ensure_model_staged',
                        lambda **kw: {'status': 'ok', 'jobs': []})

    cursor = FakeCursor(failed_count)

    class FakeDB:
        def __init__(self, db_path=None):
            pass

        def get_connection(self):
            return _Conn(cursor)

    import core.database_manager as dbm
    monkeypatch.setattr(dbm, 'DatabaseManager', FakeDB)

    class FakeOptimizer:
        def __init__(self, **kw):
            pass

        def optimize(self, resume=True):
            return optimize_results

    import core.recipe_optimizer as ro
    monkeypatch.setattr(ro, 'RecipeOptimizer', FakeOptimizer)

    out = executor.run_prepared(_prepared(tmp_path), log=lambda *_: None)
    final_updates = [u for u in cursor.updates if u[1] and u[1][0] in ('completed', 'completed_with_errors', 'stopped')]
    assert len(final_updates) == 1
    return out, final_updates[0][1][0]


def test_completed_when_no_failed_tests(monkeypatch, tmp_path):
    out, status = _run(monkeypatch, tmp_path,
                       optimize_results={'stopped': False},
                       failed_count=0)
    assert status == 'completed'
    assert out['run_status'] == 'completed'


def test_completed_with_errors_when_failed_rows_exist(monkeypatch, tmp_path):
    out, status = _run(monkeypatch, tmp_path,
                       optimize_results={'stopped': False},
                       failed_count=2)
    assert status == 'completed_with_errors'
    assert out['run_status'] == 'completed_with_errors'


def test_stopped_wins_over_failed_rows(monkeypatch, tmp_path):
    out, status = _run(monkeypatch, tmp_path,
                       optimize_results={'stopped': True},
                       failed_count=2)
    assert status == 'stopped'
    assert out['run_status'] == 'stopped'


class _CaptureCursor(FakeCursor):
    """Records every UPDATE with its params for payload assertions."""

    def execute(self, sql, params=()):
        if sql.strip().upper().startswith('UPDATE'):
            self.updates.append((sql, params))
            self._result = ()
            return self
        return super().execute(sql, params)


def _run_capture(monkeypatch, tmp_path, *, optimize_results, failed_count, log=None):
    import core.recipe_executor as executor
    import core.model_staging as ms

    monkeypatch.setattr(ms, 'ensure_model_staged',
                        lambda **kw: {'status': 'ok', 'jobs': []})

    cursor = _CaptureCursor(failed_count)

    class FakeDB:
        def __init__(self, db_path=None):
            self._cursor = cursor

        def get_connection(self):
            return _Conn(self._cursor)

    import core.database_manager as dbm
    monkeypatch.setattr(dbm, 'DatabaseManager', FakeDB)

    class FakeOptimizer:
        def __init__(self, **kw):
            pass

        def optimize(self, resume=True):
            return optimize_results

    import core.recipe_optimizer as ro
    monkeypatch.setattr(ro, 'RecipeOptimizer', FakeOptimizer)

    logs = []
    out = executor.run_prepared(_prepared(tmp_path), log=lambda m: logs.append(str(m)))
    final = [u for u in cursor.updates
             if u[1] and len(u[1]) == 5 and u[1][0] in ('completed', 'completed_with_errors', 'stopped')]
    assert len(final) == 1
    return out, final[0][1], logs


def test_recipe_run_persists_optimal_config_and_constraint_notes(monkeypatch, tmp_path):
    import json as _json
    results = {
        'stopped': False,
        'optimal_decode_tp': 1,
        'optimal_prefill_tp': 2,
        'decode_tpsg': 1234.5,
        'gpu_sizing': {'concurrency': 32},
        'optimization_goal': 'ttft',
        'pareto_configurations': [{'prefill_tp': 2, 'decode_tp': 4}],
        'constraint_notes': ['prefill skipped: unsupported'],
        'not_a_persisted_key': 'must-not-be-saved',
    }
    out, params, _ = _run_capture(monkeypatch, tmp_path,
                                  optimize_results=results,
                                  failed_count=0)
    assert params[0] == 'completed'
    constraint_notes = _json.loads(params[2])
    optimal_config = _json.loads(params[3])
    assert constraint_notes == ['prefill skipped: unsupported']
    assert optimal_config['optimal_decode_tp'] == 1
    assert optimal_config['optimal_prefill_tp'] == 2
    assert optimal_config['decode_tpsg'] == 1234.5
    assert optimal_config['gpu_sizing'] == {'concurrency': 32}
    assert optimal_config['optimization_goal'] == 'ttft'
    assert optimal_config['pareto_configurations'] == [{'prefill_tp': 2, 'decode_tp': 4}]
    assert 'not_a_persisted_key' not in optimal_config


def test_serialization_failure_does_not_block_finalize_but_logs(monkeypatch, tmp_path):
    class NotSerializable:
        pass

    out, params, logs = _run_capture(monkeypatch, tmp_path,
                                     optimize_results={'stopped': False,
                                                       'gpu_sizing': {'bad': NotSerializable()}},
                                     failed_count=0)
    # Status still lands on the row; optimal_config is NULL with a logged warning.
    assert params[0] == 'completed'
    assert params[3] is None
    assert any('optimal_config serialization failed' in m for m in logs)
