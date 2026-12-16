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
    assert client.post('/change', base_url='https://serveit.example', headers={'Origin': 'null', 'Sec-Fetch-Site': 'same-origin'}).status_code == 200
    assert client.post('/change', base_url='https://serveit.example', headers={'Origin': 'null', 'Sec-Fetch-Site': 'cross-site'}).status_code == 403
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


def test_api_form_posts_require_origin_or_bearer():
    app = Flask(__name__)
    app.secret_key = 'test-key'
    init_http_security(app)
    @app.post('/api/upload')
    def upload():
        return 'ok'
    client = app.test_client()
    assert client.post('/api/upload', base_url='https://serveit.example', data={'x': 'y'}).status_code == 403
    assert client.post('/api/upload', base_url='https://serveit.example', data={'x': 'y'},
                       headers={'Origin': 'https://serveit.example'}).status_code == 200
    assert client.post('/api/upload', base_url='https://serveit.example', data={'x': 'y'},
                       headers={'Authorization': 'Bearer machine-key'}).status_code == 200


def test_cookie_writes_require_origin_and_mcp_requires_bearer():
    app = Flask(__name__)
    app.secret_key = 'test-key'
    init_http_security(app)
    @app.post('/api/change')
    def change():
        return 'ok'
    @app.post('/mcp')
    def proxy_mcp():
        from flask import request
        return request.get_data()
    client = app.test_client()
    client.set_cookie('session', 'cookie')
    assert client.post('/api/change', json={}).status_code == 403
    assert client.post('/api/change', json={}, headers={'Origin': 'http://localhost'}).status_code == 200
    assert client.post('/mcp', json={}).status_code == 401
    assert client.post('/mcp', data='hello', headers={'Authorization': 'Bearer key'}).data == b'hello'
