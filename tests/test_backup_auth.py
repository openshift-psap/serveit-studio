"""Backup API authentication and launcher compatibility."""

import gzip
import io
import json
import sqlite3
import tarfile

import pytest


@pytest.fixture(scope='module')
def app(tmp_path_factory):
    import os
    os.environ.setdefault('DB_PATH', str(tmp_path_factory.mktemp('backup-api') / 'test.db'))
    from web.app_context import app
    from web.auth import _require_backup_auth
    from web.database import init_db
    import web.routes_api  # noqa: F401
    import web.realtime  # noqa: F401

    app.config['TESTING'] = True
    init_db()
    previous_handlers = list(app.before_request_funcs.get(None, []))
    app.before_request_funcs.setdefault(None, []).insert(0, _require_backup_auth)
    yield app
    app.before_request_funcs[None] = previous_handlers


@pytest.mark.parametrize('method,path', [
    ('get', '/api/backup/database'),
    ('get', '/api/backup/artifacts'),
    ('post', '/api/upload_database'),
    ('post', '/api/restore/artifacts'),
])
def test_backup_routes_require_auth_even_with_auth_disabled(app, monkeypatch, method, path):
    import web.auth as auth
    monkeypatch.setattr(auth, 'AUTH_DISABLED', True)
    monkeypatch.delenv('AUTO_LOGIN_TOKEN', raising=False)
    client = app.test_client()
    assert getattr(client, method)(path).status_code == 401
    assert getattr(client, method)(path, headers={'Authorization': 'Bearer wrong'}).status_code == 401


def test_backup_and_restore_database_with_launcher_token(app, monkeypatch):
    from launcher.instance_manager import _backup_auth_headers
    from web.app_context import DB_PATH

    token = 'test-backup-token'
    monkeypatch.setenv('AUTO_LOGIN_TOKEN', token)
    headers = _backup_auth_headers({'auto_login_token': token})
    client = app.test_client()

    response = client.get('/api/backup/database', headers=headers)
    assert response.status_code == 200
    restored = gzip.decompress(response.data)
    assert restored.startswith(b'SQLite format 3')

    conn = sqlite3.connect(DB_PATH)
    conn.execute("INSERT INTO optimization_runs (run_name, model, isl, osl, num_users, status, created_at) "
                 "VALUES ('backup-auth-test', 'test/model', 1, 1, 1, 'completed', '2026-01-01')")
    conn.commit()
    conn.close()
    response = client.get('/api/backup/database', headers=headers)
    response = client.post('/api/upload_database', headers=headers,
                           data={'database': (io.BytesIO(response.data), 'serveit.db.gz')})
    assert response.status_code == 200
    assert response.get_json()['success'] is True
    conn = sqlite3.connect(DB_PATH)
    conn.execute("DELETE FROM optimization_runs WHERE run_name = 'backup-auth-test'")
    conn.commit()
    conn.close()


def test_backup_accepts_session_and_launcher_token(app, monkeypatch):
    monkeypatch.setenv('AUTO_LOGIN_TOKEN', 'legacy-token')
    client = app.test_client()
    assert client.get('/api/backup/database', headers={'Authorization': 'Bearer legacy-token'}).status_code == 200
    with client.session_transaction() as session:
        session['user'] = 'test-user'
    assert client.get('/api/backup/database').status_code == 200


def test_backup_token_is_independent_from_mcp_token(app, monkeypatch):
    monkeypatch.setenv('AUTO_LOGIN_TOKEN', 'browser-secret')
    monkeypatch.setenv('SERVEIT_BACKUP_TOKEN', 'backup-secret')
    monkeypatch.setenv('SERVEIT_MCP_TOKEN', 'mcp-secret')
    client = app.test_client()
    assert client.get('/api/backup/database', headers={'Authorization': 'Bearer browser-secret'}).status_code == 401
    assert client.get('/api/backup/database', headers={'Authorization': 'Bearer mcp-secret'}).status_code == 401
    assert client.get('/api/backup/database', headers={'Authorization': 'Bearer backup-secret'}).status_code == 200


def test_revoked_launcher_session_cannot_access_backup(app, monkeypatch):
    import web.auth as auth
    monkeypatch.setattr(auth, 'instance_session_valid', lambda: False)
    monkeypatch.delenv('SERVEIT_BACKUP_TOKEN', raising=False)
    monkeypatch.delenv('AUTO_LOGIN_TOKEN', raising=False)
    client = app.test_client()
    with client.session_transaction() as session:
        session['user'] = 'revoked'
        session['launcher_session_token'] = 'revoked-token'
    assert client.get('/api/backup/database').status_code == 401


def test_backup_includes_committed_wal_data(app, monkeypatch, tmp_path):
    import web.routes_api as api

    db = tmp_path / 'wal-source.db'
    writer = sqlite3.connect(db)
    writer.execute('PRAGMA journal_mode=WAL')
    writer.execute('CREATE TABLE evidence (value TEXT)')
    writer.execute("INSERT INTO evidence VALUES ('committed-in-wal')")
    writer.commit()
    assert (tmp_path / 'wal-source.db-wal').exists()
    monkeypatch.setattr(api, 'DB_PATH', str(db))
    monkeypatch.setenv('AUTO_LOGIN_TOKEN', 'test-backup-token')
    response = app.test_client().get('/api/backup/database', headers={'Authorization': 'Bearer test-backup-token'})
    assert response.status_code == 200
    snapshot = tmp_path / 'snapshot.db'
    snapshot.write_bytes(gzip.decompress(response.data))
    with sqlite3.connect(snapshot) as restored:
        assert restored.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
        assert restored.execute('SELECT value FROM evidence').fetchone()[0] == 'committed-in-wal'
    writer.close()


def test_portable_backup_removes_mlflow_credentials(app, monkeypatch, tmp_path):
    import web.routes_api as api
    db = tmp_path / 'source.db'
    with sqlite3.connect(db) as conn:
        conn.execute('CREATE TABLE mlflow_config (password TEXT)')
        conn.execute('INSERT INTO mlflow_config VALUES (?)', ('sensitive-password',))
        conn.execute('CREATE TABLE optimization_runs (config_json TEXT)')
        conn.execute('INSERT INTO optimization_runs VALUES (?)', ('{"model":"example","hf_token":"hf_sensitive_backup"}',))
    monkeypatch.setattr(api, 'DB_PATH', str(db))
    monkeypatch.setenv('AUTO_LOGIN_TOKEN', 'test-backup-token')
    response = app.test_client().get('/api/backup/database', headers={'Authorization': 'Bearer test-backup-token'})
    assert response.status_code == 200
    data = gzip.decompress(response.data)
    assert b'sensitive-password' not in data
    assert b'hf_sensitive_backup' not in data
    snapshot = tmp_path / 'snapshot.db'
    snapshot.write_bytes(data)
    with sqlite3.connect(snapshot) as conn:
        assert conn.execute('SELECT password FROM mlflow_config').fetchone()[0] is None
        assert json.loads(conn.execute('SELECT config_json FROM optimization_runs').fetchone()[0]) == {'model': 'example'}


def test_artifact_restore_rejects_links_and_unexpected_paths(app, monkeypatch):
    monkeypatch.setenv('AUTO_LOGIN_TOKEN', 'test-backup-token')
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w:gz') as tar:
        entry = tarfile.TarInfo('test-artifacts/link')
        entry.type = tarfile.SYMTYPE
        entry.linkname = '/etc'
        tar.addfile(entry)
    buf.seek(0)
    response = app.test_client().post('/api/restore/artifacts',
        headers={'Authorization': 'Bearer test-backup-token'},
        data={'artifacts': (buf, 'artifacts.tar.gz')})
    assert response.status_code == 400
    assert response.get_json()['success'] is False
