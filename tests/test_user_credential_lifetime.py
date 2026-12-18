"""Per-user lifetime selection applies to cookies, handoffs and API keys."""

import hashlib
import time

from core.mcp_credentials import verify_mcp_credential
from core.session_lifetime import UserSessionInterface
from core.token_handoff import consume_handoff
from launcher import auth, database, instance_manager
from launcher.app import create_app


def test_per_user_settings_and_credentials(monkeypatch, tmp_path):
    monkeypatch.setenv('HOME_STORAGE_DIR', str(tmp_path))
    monkeypatch.setenv('SERVEIT_LAUNCHER_SESSION_URL', 'http://launcher/internal')
    monkeypatch.setattr(database, 'DB_PATH', str(tmp_path / 'launcher.db'))
    monkeypatch.setattr(auth, 'DB_PATH', database.DB_PATH)
    database.init_db()
    with database.get_db() as conn:
        conn.execute("INSERT INTO users (id, username, password_hash, created_at) VALUES (1,'alice','x','now'),(2,'bob','x','now')")
        conn.execute("INSERT INTO instances (id,name,owner_id,status,namespace,workload_namespace,deployment_name,pvc_name,service_name,created_at) VALUES (7,'test',1,'running','mgmt','work','test','pvc','svc','now')")
    monkeypatch.setattr(instance_manager, '_instance_token', lambda row, scope='token': 'instance-secret')
    app = create_app()
    app.config['TESTING'] = True
    client = app.test_client()
    client.environ_base['HTTP_ORIGIN'] = 'http://localhost'
    with client.session_transaction() as session:
        session.update(user_id=1, username='alice', is_admin=False, session_epoch=0)
    assert client.get('/api/user/settings').json == {'credential_lifetime': 86400}
    assert client.post('/api/user/settings', json={'credential_lifetime': 86399}).status_code == 400
    assert client.post('/api/user/settings', json={'credential_lifetime': 'unlimited'}).status_code == 200
    with client.session_transaction() as session:
        assert session['_serveit_expires_at'] is None
    with database.get_db() as conn:
        assert conn.execute('SELECT credential_lifetime FROM users WHERE id=2').fetchone()[0] == '86400'
    key = client.post('/api/instances/7/api-key', json={'scope': 'read'}).json
    assert key['expires_in'] is None
    assert verify_mcp_credential('instance-secret', key['api_key'], now=int(time.time()) + 365 * 86400) == 'read'
    ticket = client.post('/api/instances/7/handoff').json['handoff']
    payload = consume_handoff('instance-secret', ticket, str(tmp_path / 'instance.db'))
    assert payload['session_expires_at'] is None
    with database.get_db() as conn:
        row = conn.execute('SELECT expires_at FROM instance_sessions WHERE token_hash=?',
                           (hashlib.sha256(payload['session_token'].encode()).hexdigest(),)).fetchone()
        assert row[0] == 9223372036854775807
    assert client.post('/api/user/settings', json={'credential_lifetime': 7 * 86400}).json == {'credential_lifetime': 604800}
    assert client.post('/api/instances/7/api-key', json={'ttl_seconds': 1}).status_code == 400


def test_signed_session_expiry_and_unlimited(monkeypatch, tmp_path):
    monkeypatch.setenv('HOME_STORAGE_DIR', str(tmp_path))
    app = create_app()
    interface = app.session_interface
    assert isinstance(interface, UserSessionInterface)
    serializer = interface.get_signing_serializer(app)
    client = app.test_client()
    client.set_cookie('session', serializer.dumps({'user_id': 1, '_serveit_expires_at': int(time.time()) - 1}))
    with client.session_transaction() as session:
        assert 'user_id' not in session
    client.set_cookie('session', serializer.dumps({'user_id': 1, '_serveit_expires_at': None}))
    with client.session_transaction() as session:
        assert session['user_id'] == 1
