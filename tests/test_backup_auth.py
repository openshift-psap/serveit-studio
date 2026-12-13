"""Backup API authentication and launcher compatibility."""

import gzip
import io
import sqlite3

import pytest


@pytest.fixture(scope='module')
def app():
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
