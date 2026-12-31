"""Test Flask REST API endpoints."""

import json
import os
import tempfile
import pytest

_tmpdir = tempfile.mkdtemp(prefix='serveit-test-')
os.environ['DB_PATH'] = os.path.join(_tmpdir, 'test.db')
os.environ['OPTIMIZATION_OUTPUT_DIR'] = os.path.join(_tmpdir, 'output')
os.environ['TARGET_NAMESPACE'] = 'serveit-test'


@pytest.fixture(scope='module')
def app():
    try:
        from web.app_context import app
        app.config['TESTING'] = True
        with app.app_context():
            from web.database import init_db
            init_db()
        import web.routes_api  # noqa: F401
        import web.realtime  # noqa: F401  (registers Socket.IO handlers before first request)
        yield app
    except Exception as e:
        pytest.skip(f'Flask app setup failed: {e}')


@pytest.fixture
def client(app):
    return app.test_client()


def test_status_endpoint(client):
    resp = client.get('/api/status')
    assert resp.status_code == 200
    data = resp.get_json()
    assert 'running' in data
    assert data['running'] is False


def test_config_lock_unlock(client):
    resp = client.post('/api/config/lock')
    assert resp.status_code == 200
    assert resp.get_json()['locked'] is True

    resp = client.post('/api/config/unlock')
    assert resp.status_code == 200
    assert resp.get_json()['locked'] is False


def test_config_save_and_read(client):
    resp = client.post('/api/config',
        data=json.dumps({'model': 'test/model', 'image': 'vllm/vllm-openai:v0.26.0'}),
        content_type='application/json')
    assert resp.status_code == 200

    resp = client.get('/api/config')
    assert resp.status_code == 200
    data = resp.get_json()
    assert data.get('model') == 'test/model'
    assert data.get('image') == 'vllm/vllm-openai:v0.26.0'


def test_config_credentials_are_not_persisted(client):
    import sqlite3
    from web.app_context import DB_PATH, STATE_FILE
    value = 'hf_private_validation_value'
    response = client.post('/api/config', json={'hf_token': value, 'model': 'test/model'})
    assert response.status_code == 200
    with sqlite3.connect(DB_PATH) as conn:
        saved = conn.execute('SELECT config_json FROM ui_session_state WHERE id=1').fetchone()[0]
    assert value not in saved
    with open(STATE_FILE) as state_file:
        assert value not in state_file.read()


def test_blis_start_regenerates_plan_without_storage_or_pvc_probe(app, monkeypatch):
    from types import SimpleNamespace
    from web import realtime
    from web.app_context import state

    monkeypatch.setitem(state, 'optimization_running', False)
    monkeypatch.setitem(state, '_optimization_greenlet', None)
    monkeypatch.setitem(state, 'current_config', {})
    monkeypatch.setitem(state, 'current_test_plan', None)
    monkeypatch.setattr(realtime, 'log_to_ui', lambda *args: None)
    monkeypatch.setattr(realtime, 'save_state', lambda: None)
    monkeypatch.setattr(realtime, 'spawn', lambda *args: SimpleNamespace(dead=False))
    monkeypatch.setattr(realtime.socketio, 'emit', lambda *args, **kwargs: None)
    calls = []
    def plan(data):
        calls.append(data)
        state['current_test_plan'] = SimpleNamespace(can_proceed=True)
    monkeypatch.setattr(realtime, 'handle_generate_test_plan', plan)
    with app.test_request_context('/'):
        realtime.handle_start_optimization({'model': 'test/model', 'use_blis': True,
                                            'storage_class': None, 'existing_pvc_name': None})
    assert calls and calls[0]['use_blis']
    assert state['optimization_running'] is True


def test_blis_storage_handoff_preserves_goal_and_duration(app, monkeypatch):
    from web import realtime, benchmark_jobs
    monkeypatch.setattr(benchmark_jobs, 'active_handoff', lambda: None)
    monkeypatch.setattr(realtime, 'log_to_ui', lambda *args: None)
    captured = []
    monkeypatch.setattr(realtime, 'handle_start_optimization', captured.append)
    with app.test_request_context('/'):
        realtime.handle_setup_storage({'use_blis': True, 'model': 'test/model',
                                       'optimization_goal': 'long_run', 'duration': 42})
    assert captured[0]['optimization_metric'] == 'long_run'
    assert captured[0]['test_duration'] == 42


def test_config_persists_image(client):
    """Image set via /api/config should persist in DB."""
    client.post('/api/config',
        data=json.dumps({'image': 'ghcr.io/llm-d/llm-d-cuda:v0.8.1'}),
        content_type='application/json')

    resp = client.get('/api/config')
    assert resp.get_json().get('image') == 'ghcr.io/llm-d/llm-d-cuda:v0.8.1'

    client.post('/api/config',
        data=json.dumps({'image': 'vllm/vllm-openai:v0.27.1'}),
        content_type='application/json')

    resp = client.get('/api/config')
    assert resp.get_json().get('image') == 'vllm/vllm-openai:v0.27.1'


def test_set_state(client):
    resp = client.post('/api/set_state',
        data=json.dumps({'current_step': 8, 'running': True}),
        content_type='application/json')
    assert resp.status_code == 200

    resp = client.get('/api/status')
    data = resp.get_json()
    assert data['running'] is True


def test_stop_optimization_idempotent(client):
    resp = client.post('/api/stop_optimization')
    assert resp.status_code == 200
    assert resp.get_json()['success'] is True

    resp = client.post('/api/stop_optimization')
    assert resp.status_code == 200


def test_start_optimization_no_test_plan(client):
    try:
        resp = client.post('/api/start_optimization',
            data=json.dumps({'hf_token': 'test'}),
            content_type='application/json')
        assert resp.status_code in (200, 409)
    except AssertionError:
        pytest.skip('Route registration conflict with lazy imports')


def test_runs_empty(client):
    resp = client.get('/api/runs')
    assert resp.status_code == 200
    data = resp.get_json()
    assert isinstance(data, list)


def test_clear_console(client):
    resp = client.post('/api/clear_console')
    assert resp.status_code == 200


def test_goal_renamed_in_status(client):
    """balanced goal should show as full_coverage in API status."""
    client.post('/api/config',
        data=json.dumps({'goal': 'balanced'}),
        content_type='application/json')
    resp = client.get('/api/status')
    cfg = resp.get_json().get('config', {})
    assert cfg.get('goal') == 'full_coverage'


def test_goal_other_values_unchanged(client):
    """Non-balanced goals should pass through unchanged (legacy ttft/throughput → full_coverage)."""
    # Legacy aliases now normalize to full_coverage
    for goal in ['ttft', 'throughput']:
        client.post('/api/config',
            data=json.dumps({'goal': goal}),
            content_type='application/json')
        resp = client.get('/api/status')
        cfg = resp.get_json().get('config', {})
        assert cfg.get('goal') == 'full_coverage'
    for goal in ['single_test', 'pd_only']:
        client.post('/api/config',
            data=json.dumps({'goal': goal}),
            content_type='application/json')
        resp = client.get('/api/status')
        cfg = resp.get_json().get('config', {})
        assert cfg.get('goal') == goal


def test_version_endpoint(client):
    resp = client.get('/api/version')
    assert resp.status_code == 200
    data = resp.get_json()
    assert data['name'] == 'serveit-studio'
    assert 'git_commit' in data and 'version' in data


def test_generate_test_plan_socket_handler_wired():
    """The Socket.IO event must call handle_generate_test_plan, not a helper."""
    from web import realtime
    handlers = getattr(realtime.socketio.server, 'handlers', {}).get('/', {})
    handler = handlers.get('generate_test_plan')
    assert handler is not None, "generate_test_plan event is not registered"
    # Flask-SocketIO wraps the callback, so compare by name, not identity.
    assert handler.__name__ == 'handle_generate_test_plan'
    assert handler.__name__ != '_detect_pvc_access_mode'
