"""Browser origin and session protection for launcher and instance."""

from flask import Flask, session
from core.http_security import init_http_security


def test_session_cookie_secure_for_remote_and_loopback_works():
    app = Flask(__name__)
    app.secret_key = 'test-key'
    init_http_security(app)
    @app.route('/login', methods=['POST'])
    def login():
        session['user'] = 'test'
        return 'ok'
    client = app.test_client()
    remote = client.post('/login', base_url='https://serveit.example')
    assert 'Secure' in remote.headers['Set-Cookie']
    assert remote.headers['X-Frame-Options'] == 'DENY'
    local = client.post('/login', base_url='http://localhost:5000')
    assert 'Secure' not in local.headers['Set-Cookie']


def test_cross_origin_write_is_rejected():
    app = Flask(__name__)
    app.secret_key = 'test-key'
    init_http_security(app)
    @app.route('/change', methods=['POST'])
    def change():
        return 'ok'
    client = app.test_client()
    assert client.post('/change', base_url='https://serveit.example', headers={'Origin': 'https://attacker.example'}).status_code == 403
    assert client.post('/change', base_url='https://serveit.example', headers={'Origin': 'https://serveit.example'}).status_code == 200
    assert client.post('/change', base_url='http://localhost:5000', headers={'Origin': 'http://localhost:9999'}).status_code == 403
    assert client.post('/change', base_url='https://serveit.example', headers={'Sec-Fetch-Site': 'cross-site'}).status_code == 403
    assert client.post('/change', base_url='https://serveit.example', headers={'Origin': 'http://serveit.example:443'}).status_code == 403
    assert client.post('/change', base_url='https://serveit.example', headers={'Origin': 'https://serveit.example/path'}).status_code == 403
    assert client.post('/change', base_url='http://localhost:5000', headers={'Origin': 'http://localhost:5000'}).status_code == 200
    response = client.get('/change')
    assert "connect-src 'self';" in response.headers['Content-Security-Policy']


def test_launcher_may_post_instance_login():
    app = Flask(__name__)
    app.secret_key = 'test-key'
    init_http_security(app)
    @app.route('/auto-login', methods=['POST'])
    def auto_login():
        return 'token validation runs here'
    client = app.test_client()
    assert client.post('/auto-login', base_url='https://instance.example',
                       headers={'Origin': 'https://launcher.example'}).status_code == 200
