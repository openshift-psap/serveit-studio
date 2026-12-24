"""Launcher REST session and hosted MCP preserve user authorization."""

import importlib.util
from pathlib import Path

import pytest

pytest.importorskip('mcp')
spec = importlib.util.spec_from_file_location('launcher_mcp_test',
    Path(__file__).resolve().parent.parent / 'AI-assistance/mcp/launcher_server.py')
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)


def test_launcher_tools_forward_operations_and_hide_tokens(monkeypatch):
    calls = []
    def request(method, path, **kwargs):
        calls.append((method, path, kwargs))
        if path == '/api/instances':
            return [{'id': 1, 'auto_login_token': 'secret', 'kubeconfig_secret': 'secret-ref'}]
        return {'ok': True}
    monkeypatch.setattr(server, '_request', request)
    assert server.list_instances() == [{'id': 1}]
    server.create_cluster('test', 'https://api.example:6443', 'alice', 'password', workload_namespace='dedicated')
    assert calls[1][1] == '/api/clusters'
    assert calls[1][2]['json']['login']['username'] == 'alice'
    assert calls[1][2]['json']['workload_namespace'] == 'dedicated'
    server.reconnect_cluster(4, 'alice', 'password')
    assert calls[2][1] == '/api/clusters/4/reconnect'


def test_launcher_benchmark_tools_target_selected_instance(monkeypatch):
    calls = []
    monkeypatch.setattr(server, '_request', lambda method, path, **kwargs:
                        calls.append((method, path, kwargs)) or {'status': 'prepared'})
    server.validate_benchmark_job(7, {'request_id': 'test'})
    server.prepare_benchmark_job(7, {'request_id': 'test'})
    server.get_benchmark_job(7, 'test:1')
    server.delete_benchmark_job(7, 'test:1')
    assert [call[1] for call in calls] == ['/api/instances/7/benchmark-jobs/validate',
        '/api/instances/7/benchmark-jobs', '/api/instances/7/benchmark-jobs/test%3A1',
        '/api/instances/7/benchmark-jobs/test%3A1']


def test_launcher_mcp_rejects_missing_and_invalid_session(monkeypatch):
    from starlette.testclient import TestClient
    import requests
    class Result:
        status_code = 401
        headers = {'Content-Type': 'application/json'}
    monkeypatch.setattr(requests.Session, 'get', lambda *a, **k: Result())
    with TestClient(server.hosted_app(), base_url='http://127.0.0.1:8765') as client:
        body = {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {
            'protocolVersion': '2025-03-26', 'capabilities': {},
            'clientInfo': {'name': 'test', 'version': '1'}}}
        headers = {'Accept': 'application/json, text/event-stream', 'Content-Type': 'application/json'}
        assert client.post('/mcp', json=body, headers=headers).status_code == 401
        assert client.post('/mcp', json=body, headers={**headers, 'Authorization': 'Bearer invalid'}).status_code == 401


def test_launcher_session_endpoint_issues_real_session(monkeypatch, tmp_path):
    import launcher.auth as auth
    from launcher.app import create_app
    monkeypatch.setenv('HOME_STORAGE_DIR', str(tmp_path))
    monkeypatch.setattr(auth, 'DB_PATH', str(tmp_path / 'launcher.db'))
    monkeypatch.setattr(auth, 'has_any_users', lambda: True)
    monkeypatch.setattr(auth, 'check_auth', lambda username, password: (7, False, False) if (username, password) == ('alice', 'correct') else (None, False, False))
    monkeypatch.setattr(auth, '_session_epoch', lambda user_id: 0)
    monkeypatch.setattr(auth, 'credential_lifetime', lambda user_id: 86400)
    app = create_app()
    app.config['TESTING'] = True
    client = app.test_client()
    assert client.post('/api/session', json={'username': 'alice', 'password': 'wrong'}).status_code == 401
    response = client.post('/api/session', json={'username': 'alice', 'password': 'correct'})
    assert response.status_code == 200
    with client.session_transaction() as session:
        assert session['user_id'] == 7


def test_deleted_user_session_is_rejected(monkeypatch, tmp_path):
    import sqlite3
    import launcher.auth as auth
    from launcher.app import create_app
    db = tmp_path / 'launcher.db'
    conn = sqlite3.connect(db)
    conn.execute('CREATE TABLE users (id INTEGER, username TEXT, is_admin INTEGER, must_reset INTEGER, session_epoch INTEGER)')
    conn.commit()
    conn.close()
    monkeypatch.setattr(auth, 'DB_PATH', str(db))
    monkeypatch.setattr(auth, 'has_any_users', lambda: True)
    monkeypatch.setenv('HOME_STORAGE_DIR', str(tmp_path))
    app = create_app()
    app.config['TESTING'] = True
    client = app.test_client()
    with client.session_transaction() as session:
        session['user_id'] = 7
        session['is_admin'] = True
    assert client.get('/api/clusters').status_code == 401


def test_instance_session_validation_denies_revoked_user(monkeypatch, tmp_path):
    import hashlib
    import sqlite3
    import launcher.database as database
    import launcher.instance_manager as manager
    from launcher.app import create_app
    db = tmp_path / 'launcher.db'
    monkeypatch.setattr(database, 'DB_PATH', str(db))
    monkeypatch.setenv('HOME_STORAGE_DIR', str(tmp_path))
    database.init_db()
    with sqlite3.connect(db) as conn:
        conn.execute("INSERT INTO users (id,username,password_hash,created_at) VALUES (1,'owner','x','now'),(2,'shared','x','now')")
        conn.execute("INSERT INTO instances (id,name,owner_id,status,namespace,workload_namespace,deployment_name,pvc_name,service_name,created_at) VALUES (7,'test',1,'running','mgmt','work','test','pvc','svc','now')")
        conn.execute("INSERT INTO instance_access VALUES (2,7,'now',1)")
        conn.execute("INSERT INTO instance_sessions VALUES (?,2,7,unixepoch()+3600)", (hashlib.sha256(b'session').hexdigest(),))
    monkeypatch.setattr(manager, '_instance_token', lambda row, scope='token': 'instance-secret')
    app = create_app()
    app.config['TESTING'] = True
    client = app.test_client()
    args = {'json': {'instance_id': 7, 'user_id': 2, 'session_token': 'session'},
            'headers': {'Authorization': 'Bearer instance-secret'}}
    assert client.post('/internal/instance-session/validate', **args).status_code == 200
    with sqlite3.connect(db) as conn:
        conn.execute('DELETE FROM instance_access WHERE user_id = 2 AND instance_id = 7')
    assert client.post('/internal/instance-session/validate', **args).status_code == 401


def test_password_change_revokes_other_launcher_sessions(monkeypatch, tmp_path):
    import launcher.database as database
    import launcher.auth as auth
    from launcher.app import create_app
    db = tmp_path / 'launcher.db'
    monkeypatch.setattr(database, 'DB_PATH', str(db))
    monkeypatch.setattr(auth, 'DB_PATH', str(db))
    monkeypatch.setenv('HOME_STORAGE_DIR', str(tmp_path))
    database.init_db()
    auth.create_user('alice', 'old-long-password')
    monkeypatch.setattr('launcher.instance_manager.list_clusters', lambda *_: [])
    app = create_app()
    app.config['TESTING'] = True
    client = app.test_client()
    assert client.post('/api/session', json={'username': 'alice', 'password': 'old-long-password'}).status_code == 200
    assert client.get('/api/clusters').status_code == 200
    auth.change_own_password(1, 'new-long-password')
    assert client.get('/api/clusters').status_code == 401
