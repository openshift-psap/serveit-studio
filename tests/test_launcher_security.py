"""Cluster authentication and launcher authorization boundaries."""

import json
import subprocess
import yaml
import pytest

from launcher import instance_manager


def test_password_login_uses_stdin_and_exports_only_token(monkeypatch):
    calls = []
    def run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        if 'login' in cmd:
            return subprocess.CompletedProcess(cmd, 0, '', '')
        config = {'clusters': [{'name': 'test', 'cluster': {'server': 'https://api.example:6443'}}],
                  'users': [{'name': 'test', 'user': {'token': 'access-token', 'password': 'should-not-survive'}}]}
        return subprocess.CompletedProcess(cmd, 0, json.dumps(config), '')
    monkeypatch.setattr(instance_manager.subprocess, 'run', run)
    config = yaml.safe_load(instance_manager._password_login_kubeconfig('https://api.example:6443', 'alice', 'password-value'))
    assert config['users'][0]['user'] == {'token': 'access-token'}
    assert calls[0][1]['input'] == 'password-value\n'
    assert 'password-value' not in ' '.join(calls[0][0])
    assert 'password-value' not in yaml.safe_dump(config)


@pytest.mark.parametrize('server', ['http://api.example', 'https://user:pass@api.example', 'https://api.example/path'])
def test_password_login_rejects_invalid_server(server):
    with pytest.raises(ValueError):
        instance_manager._password_login_kubeconfig(server, 'alice', 'password')


@pytest.mark.parametrize('target', ['https://127.0.0.1:6443', 'https://[::1]:6443',
                                    'https://169.254.169.254', 'https://localhost',
                                    'https://metadata.google.internal'])
def test_cluster_url_rejects_local_and_metadata_targets(target):
    with pytest.raises(ValueError):
        instance_manager._validate_remote_origin(target)


def test_cluster_proxy_rejects_embedded_credentials_and_allows_private_api():
    with pytest.raises(ValueError):
        instance_manager._validate_remote_origin('http://user:password@proxy.example:3128', 'proxy')
    assert instance_manager._validate_remote_origin('https://10.1.2.3:6443') == 'https://10.1.2.3:6443'


@pytest.mark.parametrize('target', ['https://localhost-alias.example:6443', 'https://0x7f000001:6443'])
def test_cluster_url_rejects_hostnames_resolving_to_loopback(monkeypatch, target):
    import socket
    monkeypatch.setattr(socket, 'getaddrinfo', lambda *args, **kwargs:
                        [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('127.0.0.1', 6443))])
    with pytest.raises(ValueError, match='Invalid cluster URL'):
        instance_manager._validate_remote_origin(target)


def test_dns_fallback_rejects_link_local_resolution(monkeypatch):
    import socket
    monkeypatch.setattr(socket, 'gethostbyname', lambda host: '169.254.169.254')
    config = yaml.safe_dump({'clusters': [{'cluster': {'server': 'https://api.example:6443'}}]})
    with pytest.raises(ValueError, match='Invalid resolved cluster API IP'):
        instance_manager._rewrite_kubeconfig_dns(config)


def test_kubeconfig_rejects_exec_plugin():
    kubeconfig = yaml.safe_dump({'users': [{'name': 'bad', 'user': {'exec': {'command': '/tmp/evil'}}}]})
    with pytest.raises(ValueError, match='external credential'):
        instance_manager._validate_kubeconfig(kubeconfig)


def test_kubeconfig_connectivity_does_not_require_system_namespace_access(monkeypatch):
    calls = []
    def run(cmd, **kwargs):
        calls.append(cmd)
        if 'cluster-info' in cmd:
            return subprocess.CompletedProcess(cmd, 1, '', 'forbidden')
        return subprocess.CompletedProcess(cmd, 0, 'system:user', '')
    monkeypatch.setattr(instance_manager.subprocess, 'run', run)
    config = yaml.safe_dump({'current-context': 'target', 'clusters': [{'name': 'target', 'cluster': {'server': 'https://api.example:6443'}}],
                             'contexts': [{'name': 'target', 'context': {'cluster': 'target', 'user': 'user'}}],
                             'users': [{'name': 'user', 'user': {'token': 'token'}}]})
    assert instance_manager._validate_kubeconfig(config, target_server='https://api.example:6443')[0] == 'https://api.example:6443'
    assert any('whoami' in cmd for cmd in calls)


def test_kubeconfig_keeps_current_context_and_namespace(monkeypatch):
    monkeypatch.setattr(instance_manager, '_validate_remote_origin', lambda *args: None)
    def run(cmd, **kwargs):
        if 'cluster-info' in cmd:
            return subprocess.CompletedProcess(cmd, 1, '', 'not configured')
        return subprocess.CompletedProcess(cmd, 0, 'system:user', '')
    monkeypatch.setattr(instance_manager.subprocess, 'run', run)
    config = {
        'current-context': 'selected',
        'clusters': [{'name': 'first', 'cluster': {'server': 'https://first.example'}},
                     {'name': 'selected', 'cluster': {'server': 'https://selected.example'}}],
        'contexts': [{'name': 'first', 'context': {'cluster': 'first', 'user': 'first-user', 'namespace': 'wrong'}},
                     {'name': 'selected', 'context': {'cluster': 'selected', 'user': 'selected-user', 'namespace': 'team'}}],
        'users': [{'name': 'first-user', 'user': {'token': 'first-token'}},
                  {'name': 'selected-user', 'user': {'token': 'selected-token'}}],
    }
    target, cleaned = instance_manager._validate_kubeconfig(yaml.safe_dump(config))
    selected = yaml.safe_load(cleaned)
    assert target == 'https://selected.example'
    assert selected['current-context'] == 'selected'
    assert selected['contexts'][0]['context']['namespace'] == 'team'
    assert selected['users'][0]['name'] == 'selected-user'


def test_kubeconfig_minimization_removes_other_credentials_and_rejects_insecure_tls(monkeypatch):
    config = {'current-context': 'one', 'clusters': [{'name': 'one', 'cluster': {'server': 'https://one.example'}},
              {'name': 'two', 'cluster': {'server': 'https://two.example'}}],
              'contexts': [{'name': 'one', 'context': {'cluster': 'one', 'user': 'one'}},
                           {'name': 'two', 'context': {'cluster': 'two', 'user': 'two'}}],
              'users': [{'name': 'one', 'user': {'token': 'one'}}, {'name': 'two', 'user': {'token': 'two'}}]}
    result = instance_manager._minify_kubeconfig(config)
    assert [user['name'] for user in result['users']] == ['one']
    assert [cluster['name'] for cluster in result['clusters']] == ['one']
    monkeypatch.delenv('SERVEIT_ALLOW_INSECURE_CLUSTER_TLS', raising=False)
    config['clusters'][0]['cluster']['insecure-skip-tls-verify'] = True
    with pytest.raises(ValueError, match='TLS verification'):
        instance_manager._minify_kubeconfig(config)


def test_api_ip_override_preserves_tls_hostname_and_ca():
    kubeconfig = yaml.safe_dump({'clusters': [{'cluster': {'server': 'https://api.example:6443',
                                                            'certificate-authority-data': 'Y2E='}}]})
    rewritten = yaml.safe_load(instance_manager._rewrite_kubeconfig_ip(kubeconfig, '10.1.2.3'))
    cluster = rewritten['clusters'][0]['cluster']
    assert cluster['server'] == 'https://10.1.2.3:6443'
    assert cluster['tls-server-name'] == 'api.example'
    assert cluster['certificate-authority-data'] == 'Y2E='
    assert 'insecure-skip-tls-verify' not in cluster
    with pytest.raises(ValueError):
        instance_manager._rewrite_kubeconfig_ip(kubeconfig, 'host.example')


def test_password_login_against_openshift_when_configured():
    import os
    server = os.environ.get('SERVEIT_TEST_OCP_SERVER')
    if not server:
        pytest.skip('No OpenShift test endpoint configured')
    config = yaml.safe_load(instance_manager._password_login_kubeconfig(
        server, os.environ['SERVEIT_TEST_OCP_USER'], os.environ['SERVEIT_TEST_OCP_PASSWORD'],
        ca_certificate=os.environ.get('SERVEIT_TEST_OCP_CA')))
    assert config['users'][0]['user']['token']


def test_backup_path_rejects_traversal_and_symlinks(monkeypatch, tmp_path):
    root = tmp_path / 'backups'
    valid = root / 'instance' / 'timestamp'
    valid.mkdir(parents=True)
    outside = tmp_path / 'outside'
    outside.mkdir()
    (root / 'link').symlink_to(outside, target_is_directory=True)
    monkeypatch.setattr(instance_manager, 'BACKUP_ROOT', root)
    assert instance_manager._validated_backup_path(str(valid)) == valid
    with pytest.raises(ValueError):
        instance_manager._validated_backup_path(str(root / 'instance' / '..' / '..' / 'outside'))
    with pytest.raises(ValueError):
        instance_manager._validated_backup_path(str(root / 'link'))


def test_socket_requires_authenticated_session(monkeypatch, tmp_path):
    monkeypatch.setenv('DB_PATH', str(tmp_path / 'serveit.db'))
    from web.app_context import app, socketio
    import web.auth as auth
    import web.realtime  # noqa: F401
    monkeypatch.setattr(auth, 'AUTH_DISABLED', False)
    anonymous = socketio.test_client(app)
    assert not anonymous.is_connected()
    web_client = app.test_client()
    with web_client.session_transaction() as session:
        session['user'] = 'test-user'
    authenticated = socketio.test_client(app, flask_test_client=web_client)
    assert authenticated.is_connected()
    authenticated.disconnect()


def test_revoking_instance_access_clears_all_user_cache_entries():
    cache = instance_manager._instances_cache
    lock = instance_manager._instances_cache_lock
    with lock:
        cache[(9123, None)] = {'data': [{'auto_login_token': 'sensitive'}]}
        cache[(9123, 4)] = {'data': [{'auto_login_token': 'sensitive'}]}
        cache[(9124, None)] = {'data': []}
    try:
        instance_manager._invalidate_user_instances_cache(9123)
        assert (9123, None) not in cache
        assert (9123, 4) not in cache
        assert (9124, None) in cache
    finally:
        with lock:
            cache.pop((9124, None), None)
def test_instance_names_fit_generated_openshift_route():
    from launcher.instance_manager import _instance_resource_name
    namespace = 'serveit-e2e-control-f6e0df'
    first = _instance_resource_name('a-very-long-user', 'first-instance', 'cluster-name', namespace)
    second = _instance_resource_name('a-very-long-user', 'second-instance', 'cluster-name', namespace)
    assert len(f'serveit-{first}-ui-{namespace}') <= 63
    assert first != second
