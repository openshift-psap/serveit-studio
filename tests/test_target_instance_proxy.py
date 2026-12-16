"""Authorization and request binding for target-cluster instance proxying."""

import base64
import subprocess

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
                     deployment_name,pvc_name,service_name,hosted_on,created_at)
                     VALUES (7,'test',1,1,'management','dedicated','deployment','pvc','service','target','now')""")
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
        seen.append(verify_proxy_identity('proxy-secret', kwargs['headers']['X-ServeIt-Proxy-Auth'], method, path))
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
    assert seen[0]['user'] == 'alice' and seen[0]['prefix'] == '/instances/7'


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


def test_target_cleanup_excludes_instance_resources(target_app, monkeypatch):
    calls = []
    monkeypatch.setattr(instance_manager, '_kubectl', lambda args, **kwargs:
        subprocess.CompletedProcess(args, 0, base64.b64encode(b'config').decode(), ''))
    def run(args, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, '', '')
    monkeypatch.setattr(instance_manager.subprocess, 'run', run)
    with database.get_db() as conn:
        conn.execute("UPDATE clusters SET kubeconfig_secret='credential' WHERE id=1")
    assert instance_manager.cleanup_workloads(7, 1, 'management')['ok']
    for kind in ('deployments', 'services'):
        command = next(command for command in calls if kind in command)
        assert 'component!=serveit-instance' in command
        assert '--all' not in command


def test_instance_middleware_only_accepts_signed_prefix(monkeypatch, tmp_path):
    monkeypatch.setenv('SECRET_KEY', 'test-secret')
    monkeypatch.setenv('DB_PATH', str(tmp_path / 'instance.db'))
    from web.app_context import _trusted_launcher_proxy
    monkeypatch.setenv('AUTO_LOGIN_TOKEN', 'proxy-secret')
    environ = {'REQUEST_METHOD':'GET', 'PATH_INFO':'/api/status',
               'HTTP_X_SERVEIT_PROXY_AUTH':issue_proxy_identity('proxy-secret','GET','/api/status','/instances/7','alice'),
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
    def remote(config, args, proxy=None, input_data=None):
        output = 'Running::0' if 'pod' in args else ''
        return subprocess.CompletedProcess(args, 0, output, '')
    monkeypatch.setattr(instance_manager, '_remote_kubectl', remote)
    with database.get_db() as conn:
        row = dict(conn.execute('SELECT * FROM instances WHERE id=7').fetchone())
    assert instance_manager._get_pod_status_for_instance(row, {})['pod_status'] == 'Starting'
