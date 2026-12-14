import time

from core.token_handoff import consume_handoff, issue_handoff


def test_handoff_is_scoped_expires_and_cannot_be_replayed(tmp_path, monkeypatch):
    db = str(tmp_path / 'instance.db')
    token = issue_handoff('browser-secret')
    assert not consume_handoff('different-secret', token, db)
    assert consume_handoff('browser-secret', token, db)
    assert not consume_handoff('browser-secret', token, db)
    token = issue_handoff('browser-secret')
    import itsdangerous.timed
    original = time.time
    monkeypatch.setattr(itsdangerous.timed.time, 'time', lambda: original() + 120)
    assert not consume_handoff('browser-secret', token, db, max_age=60)


def test_instance_login_rejects_raw_key_and_replay(monkeypatch, tmp_path):
    import sqlite3
    from flask import Flask
    monkeypatch.setenv('DB_PATH', str(tmp_path / 'login.db'))
    monkeypatch.setenv('SECRET_KEY', 'test-secret')
    import web.auth as auth
    app = Flask(__name__)
    app.secret_key = 'test-secret'
    app.add_url_rule('/', 'index', lambda: 'ok')
    monkeypatch.setattr(auth, 'app', app)
    db = tmp_path / 'login.db'
    with sqlite3.connect(db) as conn:
        conn.execute('CREATE TABLE users (id INTEGER, username TEXT)')
        conn.execute('INSERT INTO users VALUES (?, ?)', (1, 'test'))
    monkeypatch.setattr(auth, 'DB_PATH', str(db))
    monkeypatch.setenv('AUTO_LOGIN_TOKEN', 'browser-secret')
    auth.register_auth_routes()
    app.config['TESTING'] = True
    first = app.test_client()
    assert first.post('/auto-login', data={'token': 'browser-secret'}).location.endswith('/login')
    ticket = issue_handoff('browser-secret')
    assert first.post('/auto-login', data={'token': ticket}).location.endswith('/')
    assert app.test_client().post('/auto-login', data={'token': ticket}).location.endswith('/login')
