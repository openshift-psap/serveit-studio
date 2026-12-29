"""Tests for run liveness detection (force-stop gating in the UI state paths).

Covers the fix for a live optimization run being marked stopped:
- handle_load_config / _replay_state_to_client force-stop a 'running' run
  when the _optimization_greenlet state entry looks dead. That entry can go
  stale while the actual work greenlet keeps executing (a second spawn
  overwriting it, or an in-memory state reset), which flipped the UI to the
  green Start button mid-run and stopped persisting results.
- _run_greenlet_alive() accepts recent run-phase console_logs activity as
  proof of life, and both state paths report running=True when work is
  provably alive even if the flag/run row says stopped.
- Logs tagged with job_name (model download / staging streams) are NOT run
  activity — refreshing the page mid-download must not resurrect a dead run
  as "running" (Step 8 + Stop Optimization with nothing executing).
"""

import os
import tempfile
from datetime import datetime, timedelta

import pytest

_tmpdir = tempfile.mkdtemp(prefix='serveit-test-')
# setdefault: test_api.py may have already configured the shared Flask app
# singleton with its own temp DB — reuse it instead of conflicting.
os.environ.setdefault('DB_PATH', os.path.join(_tmpdir, 'test.db'))
os.environ.setdefault('OPTIMIZATION_OUTPUT_DIR', os.path.join(_tmpdir, 'output'))
os.environ.setdefault('TARGET_NAMESPACE', 'serveit-test')

# Import during collection (before any test serves a request) so route
# registration on the shared Flask app succeeds.
try:
    import web.realtime  # noqa: F401
except Exception:
    pass


@pytest.fixture(scope='module')
def app():
    try:
        from web.app_context import app
        app.config['TESTING'] = True
        with app.app_context():
            from web.database import init_db
            init_db()
        yield app
    except Exception as e:
        pytest.skip(f'Flask app setup failed: {e}')


@pytest.fixture
def clean_state(app):
    """Isolated state + empty console_logs for each test."""
    from web.realtime import state
    from web.database import get_db
    state['_optimization_greenlet'] = None
    with get_db() as conn:
        conn.execute('DELETE FROM console_logs')
        conn.execute('DELETE FROM optimization_runs')
    yield state
    state['_optimization_greenlet'] = None


def _add_log(timestamp, job_name=None):
    from web.database import get_db
    with get_db() as conn:
        conn.execute(
            'INSERT INTO console_logs (timestamp, log_type, message, job_name) VALUES (?, ?, ?, ?)',
            (timestamp, 'info', 'test log line', job_name))


def _add_run(status):
    from web.database import get_db
    with get_db() as conn:
        conn.execute(
            "INSERT INTO optimization_runs (run_name, model, isl, osl, num_users, status, created_at) "
            "VALUES ('test-run', 'test/model', 100, 10, 1, ?, datetime('now'))",
            (status,))


def test_no_greenlet_no_activity_is_dead(app, clean_state):
    from web.realtime import _run_greenlet_alive
    assert _run_greenlet_alive() is False


def test_live_greenlet_is_alive(app, clean_state):
    import gevent
    from web.realtime import _run_greenlet_alive
    gl = gevent.spawn(gevent.sleep, 60)
    clean_state['_optimization_greenlet'] = gl
    try:
        assert _run_greenlet_alive() is True
    finally:
        gl.kill()


def test_dead_greenlet_with_recent_activity_is_alive(app, clean_state):
    from web.realtime import _run_greenlet_alive
    _add_log(datetime.now().isoformat())
    assert _run_greenlet_alive() is True


def test_dead_greenlet_with_stale_activity_is_dead(app, clean_state):
    from web.realtime import _run_greenlet_alive
    _add_log((datetime.now() - timedelta(minutes=11)).isoformat())
    assert _run_greenlet_alive() is False


def test_stopped_run_with_aged_logs_is_dead(app, clean_state):
    """A user-stopped run whose cleanup finished a few minutes ago must not
    report as running on refresh (regression: 10-minute activity window kept
    showing Stop long after the stop)."""
    from web.realtime import _run_greenlet_alive
    _add_run('stopped')
    _add_log((datetime.now() - timedelta(minutes=3)).isoformat())
    assert _run_greenlet_alive() is False


def test_dead_greenlet_beats_stale_activity(app, clean_state):
    """A dead state entry with recent logs still counts as alive (recency wins)."""
    from web.realtime import _run_greenlet_alive
    _add_log(datetime.now().isoformat())
    assert _run_greenlet_alive() is True


def test_killed_greenlet_with_no_activity_is_dead(app, clean_state):
    import gevent
    from web.realtime import _run_greenlet_alive
    gl = gevent.spawn(gevent.sleep, 60)
    gl.kill()
    gevent.sleep(0)
    clean_state['_optimization_greenlet'] = gl
    assert _run_greenlet_alive() is False


def test_completed_run_with_recent_logs_is_dead(app, clean_state):
    """A normally-completed run's final logs must not keep the UI showing
    Stop for 10 minutes after completion (regression: liveness heuristic
    treated the completion messages as ongoing activity)."""
    from web.realtime import _run_greenlet_alive
    _add_run('completed')
    _add_log(datetime.now().isoformat())
    assert _run_greenlet_alive() is False


def test_stopped_run_with_recent_logs_is_alive(app, clean_state):
    """The zombie-flag case is preserved: a run marked stopped while work
    provably continues (recent logs) still counts as alive."""
    from web.realtime import _run_greenlet_alive
    _add_run('stopped')
    _add_log(datetime.now().isoformat())
    assert _run_greenlet_alive() is True


def test_running_run_with_recent_logs_is_alive(app, clean_state):
    from web.realtime import _run_greenlet_alive
    _add_run('running')
    _add_log(datetime.now().isoformat())
    assert _run_greenlet_alive() is True


def test_dead_greenlet_with_recent_download_logs_only_is_dead(app, clean_state):
    """Model-download / staging stream logs (job_name set) are not run activity —
    a refresh mid-download must not resurrect the run as 'running'."""
    from web.realtime import _run_greenlet_alive
    _add_log(datetime.now().isoformat(), job_name='serveit-model-download-20261229-1020')
    assert _run_greenlet_alive() is False


def test_stopped_run_with_recent_download_logs_is_dead(app, clean_state):
    """The exact reported case: stopped run + browser refresh right after a
    model download completed (completion lines still fresh) must not show Stop."""
    from web.realtime import _run_greenlet_alive
    _add_run('stopped')
    _add_log(datetime.now().isoformat(), job_name='serveit-model-download-20261229-1020')
    assert _run_greenlet_alive() is False


def test_running_run_with_only_download_logs_is_dead(app, clean_state):
    """A 'running' row whose greenlet vanished and which shows only download
    stream lines within the window is not provably alive."""
    from web.realtime import _run_greenlet_alive
    _add_run('running')
    _add_log(datetime.now().isoformat(), job_name='serveit-model-download-20261229-1020')
    assert _run_greenlet_alive() is False


def test_run_log_after_download_log_still_counts(app, clean_state):
    """Mixed case: a run-phase line newer than staging lines is proof of life."""
    from web.realtime import _run_greenlet_alive
    _add_log((datetime.now() - timedelta(minutes=1)).isoformat(),
             job_name='serveit-model-download-20261229-1020')
    _add_log(datetime.now().isoformat())
    assert _run_greenlet_alive() is True
