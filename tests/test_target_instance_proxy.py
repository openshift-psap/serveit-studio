"""Authorization and request binding for target-cluster instance proxying."""

import base64
import subprocess
import json

import pytest

from core.proxy_identity import issue_proxy_identity, verify_proxy_identity
from core.mcp_credentials import issue_mcp_credential
from launcher import auth, database, instance_manager
from launcher.app import create_app


@pytest.fixture
def target_app(monkeypatch, tmp_path):
    monkeypatch.setattr(database, 'DB_PATH', str(tmp_path / 'launcher.db'))
    monkeypatch.setattr(auth, 'DB_PATH', database.DB_PATH)
    monkeypatch.setenv('HOME_STORAGE_DIR', str(tmp_path))
    database.init_db()
    with database.get_db() as conn:
        conn.execute("INSERT INTO users (id,username,password_hash,created_at) VALUES (1,'alice','x','now'),(2,'bob','x','now')")
        conn.execute("INSERT INTO clusters (id,name,owner_id,target_cluster,created_at) VALUES (1,'remote',1,'https://cluster.example','now')")
        conn.execute("""INSERT INTO instances (id,name,owner_id,cluster_id,namespace,workload_namespace,
                     deployment_name,pvc_name,service_name,hosted_on,created_at,preprovisioned_namespace)
                     VALUES (7,'test',1,1,'management','dedicated','deployment','pvc','service','target','now',0)""")
    monkeypatch.setattr(instance_manager, '_instance_token',
                        lambda instance, scope='token': 'mcp-secret' if scope == 'mcp' else 'proxy-secret')
    app = create_app()
    app.config['TESTING'] = True
    return app


def test_proxy_identity_is_bound_to_method_and_path():
    token = issue_proxy_identity('secret', 'GET', '/api/status', '/instances/7', 'alice')
    assert verify_proxy_identity('secret', token, 'GET', '/api/status')['user'] == 'alice'
    assert verify_proxy_identity('secret', token, 'POST', '/api/status') is None
    assert verify_proxy_identity('secret', token, 'GET', '/api/config') is None
    assert verify_proxy_identity('other', token, 'GET', '/api/status') is None


def test_service_proxy_signs_exact_multipart_body_and_auth(target_app, monkeypatch):
    import io
    import requests
    from urllib.parse import urlsplit
    from launcher import instance_proxy

    config = {'current-context': 'current', 'contexts': [{'name': 'current', 'context': {'cluster': 'c', 'user': 'u'}}],
              'clusters': [{'name': 'c', 'cluster': {'server': 'https://cluster.example'}}],
              'users': [{'name': 'u', 'user': {'token': 'kube-token'}}]}
    monkeypatch.setattr(instance_proxy, '_cluster_config', lambda *args: json.dumps(config))
    monkeypatch.setattr(instance_proxy, '_minify_kubeconfig', lambda value: value)
    monkeypatch.setattr(instance_proxy, '_validate_remote_origin', lambda *args: None)
    captured = {}
    def send(self, prepared, **kwargs):
        captured['request'] = prepared
        response = requests.Response()
        response.status_code = 200
        response.headers['Content-Type'] = 'application/json'
        response._content = b'{}'
        return response
    monkeypatch.setattr(requests.Session, 'send', send)
    instance = {'id': 7, 'cluster_id': 1, 'namespace': 'management', 'workload_namespace': 'dedicated',
                'service_name': 'service'}
    instance_proxy.request_instance(instance, 'POST', '/api/recipes/import',
        headers={'Authorization': 'Bearer scoped'}, files={'file': ('job.json', io.BytesIO(b'{"a":1}'), 'application/json')},
        query='q=a%20b', proxy_user='alice')
    prepared = captured['request']
    import hashlib
    assert prepared.headers['Authorization'] == 'Bearer kube-token'
    assert prepared.headers['X-ServeIt-Instance-Authorization'] == 'Bearer scoped'
    identity = verify_proxy_identity('proxy-secret', prepared.headers['X-ServeIt-Proxy-Auth'],
        'POST', '/api/recipes/import', authorization='Bearer scoped', query=urlsplit(prepared.url).query,
        body_sha256=hashlib.sha256(prepared.body).hexdigest(), content_type=prepared.headers['Content-Type'])
    assert identity['user'] == 'alice'
    assert b'{"a":1}' in prepared.body


def test_kubernetes_rewritten_asset_paths_use_launcher_prefix():
    from launcher.instance_proxy import _rewrite_service_proxy_html
    source = b'<script src="/api/v1/namespaces/dedicated/services/http:service:5000/proxy/instances/7/static/app.js"></script>'
    assert _rewrite_service_proxy_html(source, 'dedicated', 'service', 7) == b'<script src="/instances/7/static/app.js"></script>'


def test_proxy_authorizes_owner_and_denies_other_tenant(target_app, monkeypatch):
    from launcher import instance_proxy
    seen = []
    class Response:
        status_code = 200
        headers = {'Content-Type':'application/json'}
        content = b'{"ok":true}'
    def forward(instance, method, path, **kwargs):
        seen.append(kwargs['proxy_user'])
        return Response()
    monkeypatch.setattr(instance_proxy, 'request_instance', forward)
    client = target_app.test_client()
    with client.session_transaction() as sess:
        sess.update(user_id=2, username='bob', is_admin=False, session_epoch=0)
    assert client.get('/instances/7/api/status').status_code == 404
    with client.session_transaction() as sess:
        sess.update(user_id=1, username='alice', is_admin=False, session_epoch=0)
    response = client.get('/instances/7/api/status', headers={'X-ServeIt-Proxy-Auth':'forged'})
    assert response.status_code == 200
    assert seen[0] == 'alice'


def test_scoped_bearer_enforced_at_proxy_edge(target_app, monkeypatch):
    from launcher import instance_proxy
    class Response:
        status_code = 200
        headers = {'Content-Type':'application/json'}
        content = b'{}'
    monkeypatch.setattr(instance_proxy, 'request_instance', lambda *args, **kwargs: Response())
    client = target_app.test_client()
    token = issue_mcp_credential('mcp-secret', 'read')
    headers = {'Authorization':'Bearer '+token}
    assert client.get('/instances/7/api/status', headers=headers).status_code == 200
    assert client.post('/instances/7/api/start_optimization', headers=headers).status_code == 403
    assert client.get('/instances/7/api/status', headers={'Authorization':'Bearer invalid'}).status_code == 403


def test_signed_proxy_does_not_elevate_scoped_bearer(monkeypatch, tmp_path):
    from flask import Flask, jsonify
    from core.http_security import init_http_security
    monkeypatch.setenv('SECRET_KEY', 'test')
    monkeypatch.setenv('DB_PATH', str(tmp_path / 'instance.db'))
    import web.auth as instance_auth
    from web.app_context import LauncherProxyMiddleware

    monkeypatch.setenv('AUTO_LOGIN_TOKEN', 'proxy-secret')
    monkeypatch.setenv('SERVEIT_MCP_TOKEN', 'mcp-secret')
    monkeypatch.setenv('SERVEIT_TARGET_ONLY', 'true')
    monkeypatch.setattr(instance_auth, 'DB_PATH', str(tmp_path / 'instance.db'))
    app = Flask('proxy-scope-test')
    app.secret_key = 'test'
    init_http_security(app)
    app.wsgi_app = LauncherProxyMiddleware(app.wsgi_app)
    monkeypatch.setattr(instance_auth, 'app', app)
    instance_auth.register_auth_routes()

    @app.route('/api/benchmark-jobs', methods=['POST'])
    def create_job():
        return jsonify({'ok': True})

    @app.route('/api/benchmark-jobs/job-1', methods=['GET'])
    def get_job():
        return jsonify({'ok': True})

    @app.route('/api/recipes/import', methods=['POST'])
    def import_recipe():
        from flask import request
        return jsonify({'ok': True, 'value': request.form.get('test')})

    client = app.test_client()
    assert client.get('/socket.io/?EIO=4&transport=polling').status_code == 403
    direct = {'Authorization': 'Bearer ' + issue_mcp_credential('mcp-secret', 'benchmark')}
    assert client.post('/api/benchmark-jobs', data=b'{}', content_type='application/json',
                       headers=direct, environ_base={'REMOTE_ADDR': '192.0.2.3'}).status_code == 403
    assert client.post('/api/benchmark-jobs', data=b'{}', content_type='application/json',
                       headers=direct, environ_base={'REMOTE_ADDR': '127.0.0.1'}).status_code == 200
    def headers(method, path, scope=None, body=b''):
        authorization = 'Bearer ' + issue_mcp_credential('mcp-secret', scope) if scope else ''
        content_type = ('application/x-www-form-urlencoded' if path == '/api/recipes/import'
                        else 'application/json' if method == 'POST' else '')
        result = {'X-ServeIt-Proxy-Auth': issue_proxy_identity('proxy-secret', method, path, '/instances/7', 'alice',
                                                              authorization=authorization, body=body, content_type=content_type)}
        if scope:
            result['X-ServeIt-Instance-Authorization'] = authorization
        return result

    path = '/api/benchmark-jobs'
    assert client.post(path, data=b'{}', content_type='application/json', headers=headers('POST', path, 'read', b'{}')).status_code == 403
    assert client.post(path, data=b'{}', content_type='application/json', headers=headers('POST', path, 'benchmark', b'{}')).status_code == 200
    assert client.post(path, data=b'{}', content_type='application/json', headers=headers('POST', path, body=b'{}')).status_code == 200
    signed = headers('POST', path, 'benchmark', b'{}')
    assert client.post(path, data=b'{"changed":true}', content_type='application/json', headers=signed).status_code == 403
    stripped = dict(signed)
    stripped.pop('X-ServeIt-Instance-Authorization')
    assert client.post(path, data=b'{}', content_type='application/json', headers=stripped).status_code == 403
    assert client.post(path + '?changed=1', data=b'{}', content_type='application/json', headers=signed).status_code == 403
    assert client.post(path, data=b'{}', content_type='text/plain', headers=signed).status_code == 403
    path = '/api/benchmark-jobs/job-1'
    assert client.get(path, headers=headers('GET', path, 'benchmark')).status_code == 200
    path = '/api/recipes/import'
    response = client.post(path, data=b'test=value', content_type='application/x-www-form-urlencoded',
                           headers=headers('POST', path, body=b'test=value'))
    assert response.status_code == 200 and response.json['value'] == 'value'


def test_target_cleanup_excludes_instance_resources(target_app, monkeypatch):
    calls = []
    monkeypatch.setattr(instance_manager, '_kubectl', lambda args, **kwargs:
        subprocess.CompletedProcess(args, 0, base64.b64encode(b'config').decode(), ''))
    def run(args, **kwargs):
        calls.append(args)
        output = 'true' if 'namespace' in args else ''
        return subprocess.CompletedProcess(args, 0, output, '')
    monkeypatch.setattr(instance_manager.subprocess, 'run', run)
    with database.get_db() as conn:
        conn.execute("UPDATE clusters SET kubeconfig_secret='credential' WHERE id=1")
    assert instance_manager.cleanup_workloads(7, 1, 'management')['ok']
    for kind in ('deployments', 'services'):
        command = next(command for command in calls if kind in command)
        assert 'component in (serveit-test,serveit-prereq,serveit-benchmark,pd-disaggregation)' in command
        assert '--all' not in command


def test_instance_middleware_only_accepts_signed_prefix(monkeypatch, tmp_path):
    monkeypatch.setenv('SECRET_KEY', 'test-secret')
    monkeypatch.setenv('DB_PATH', str(tmp_path / 'instance.db'))
    from web.app_context import _trusted_launcher_proxy
    monkeypatch.setenv('AUTO_LOGIN_TOKEN', 'proxy-secret')
    environ = {'REQUEST_METHOD':'GET', 'PATH_INFO':'/api/status',
               'HTTP_X_SERVEIT_PROXY_AUTH':issue_proxy_identity('proxy-secret','GET','/api/status','/instances/7','alice', authorization='Bearer scoped'),
               'HTTP_X_SERVEIT_INSTANCE_AUTHORIZATION':'Bearer scoped', 'HTTP_ORIGIN':'https://launcher.example'}
    assert _trusted_launcher_proxy(environ)['user'] == 'alice'
    assert environ['SCRIPT_NAME'] == '/instances/7'
    assert environ['HTTP_AUTHORIZATION'] == 'Bearer scoped'
    assert 'HTTP_ORIGIN' not in environ
    bad = {'REQUEST_METHOD':'POST','PATH_INFO':'/api/status','HTTP_X_SERVEIT_PROXY_AUTH':environ['HTTP_X_SERVEIT_PROXY_AUTH'],
           'HTTP_X_SERVEIT_INSTANCE_AUTHORIZATION':'Bearer scoped'}
    assert _trusted_launcher_proxy(bad) is None
    assert 'HTTP_X_SERVEIT_INSTANCE_AUTHORIZATION' not in bad


def test_target_instance_not_running_until_deployment_ready(target_app, monkeypatch):
    monkeypatch.setattr(instance_manager, '_cluster_config', lambda *args: 'config')
    def remote(config, args, proxy=None, input_data=None, timeout=None):
        output = 'Running::0' if 'pod' in args else ''
        return subprocess.CompletedProcess(args, 0, output, '')
    monkeypatch.setattr(instance_manager, '_remote_kubectl', remote)
    with database.get_db() as conn:
        row = dict(conn.execute('SELECT * FROM instances WHERE id=7').fetchone())
    assert instance_manager._get_pod_status_for_instance(row, {})['pod_status'] == 'Starting'
