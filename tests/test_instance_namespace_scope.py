"""Dedicated namespace selection must survive provisioning and cleanup."""

import base64
import subprocess
import threading

import pytest

from launcher import cluster_permissions, database, instance_manager


@pytest.fixture(autouse=True)
def _thanos_ok(monkeypatch):
    monkeypatch.setattr('launcher.thanos_check.check_thanos',
        lambda *a, **k: {'reachable': True, 'service': 'openshift-monitoring/thanos-querier:9091',
                         'error': None, 'warnings': [], 'checked_at': '2026-12-28T00:00:00'})


@pytest.fixture
def launcher_db(monkeypatch, tmp_path):
    monkeypatch.setattr(database, 'DB_PATH', str(tmp_path / 'launcher.db'))
    database.init_db()
    with database.get_db() as conn:
        conn.execute("INSERT INTO users (id, username, password_hash, created_at) VALUES (1, 'alice', 'x', 'now')")
        conn.execute("""INSERT INTO clusters (id, name, owner_id, kubeconfig_secret, target_cluster, created_at)
                     VALUES (1, 'Janus', 1, 'credential', 'https://cluster.example', 'now')""")
    return tmp_path


def test_missing_namespace_uses_default_before_permission_check(launcher_db, monkeypatch):
    calls, reviews = [], []
    monkeypatch.setattr(instance_manager, '_kubectl', lambda args, **kw: (
        calls.append(args) or subprocess.CompletedProcess(args, 0, base64.b64encode(b'config').decode(), '')))
    monkeypatch.setattr(cluster_permissions, 'require_cluster_permissions', lambda config, proxy, ns: reviews.append(ns))
    monkeypatch.setattr(instance_manager, '_create_target_instance', lambda *args: args[6]['workload_namespace'])
    assert instance_manager.create_instance(1, 'alice', 'test', cluster_id=1, namespace='management') == 'serveit-alice-test'
    assert reviews == ['serveit-alice-test']
    assert all(args[:2] == ['get', 'secret'] for args in calls)


def test_selected_namespace_provisioning_and_cleanup(launcher_db, monkeypatch):
    calls = []
    reviews = []
    def kubectl(args, **kwargs):
        calls.append((args, kwargs.get('input_data')))
        joined = ' '.join(args)
        if 'jsonpath={.metadata.labels.serveit\\.io/owner}:{.metadata.labels.serveit\\.io/workload-namespace}' in joined:
            return subprocess.CompletedProcess(args, 0, '1:dedicated', '')
        output = base64.b64encode(b'config').decode() if args[:2] == ['get', 'secret'] else ''
        if 'namespace' in args and 'get' in args:
            output = 'namespace/dedicated'
        return subprocess.CompletedProcess(args, 0, output, '')
    def run(args, **kwargs):
        calls.append((args, kwargs.get('input')))
        return subprocess.CompletedProcess(args, 0, '', '')
    monkeypatch.setattr(instance_manager, '_kubectl', kubectl)
    monkeypatch.setattr(instance_manager, '_is_oc', lambda: True)
    monkeypatch.setattr(instance_manager.subprocess, 'run', run)
    monkeypatch.setattr(cluster_permissions, 'require_cluster_permissions',
                        lambda config, proxy, ns: reviews.append(ns))
    with database.get_db() as conn:
        conn.execute("UPDATE clusters SET workload_namespace='dedicated' WHERE id=1")
    result = instance_manager.create_instance(1, 'alice', 'test', cluster_id=1,
        namespace='management', workload_namespace='dedicated')
    assert reviews == ['dedicated']
    deployment = next(text for args, text in calls if text and 'kind: Deployment' in text)
    assert 'value: "dedicated"' in deployment
    assert 'SERVEIT_PREPROVISIONED_NAMESPACE' in deployment
    assert 'SERVEIT_TARGET_ONLY' in deployment
    with database.get_db() as conn:
        row = dict(conn.execute('SELECT * FROM instances WHERE id = ?', (result['id'],)).fetchone())
    assert row['workload_namespace'] == 'dedicated'
    assert row['preprovisioned_namespace'] == 1
    assert not any('create' in args and 'namespace' in args for args, _ in calls)
    calls.clear()
    instance_manager._delete_instance_async(result['id'], row, False)
    assert not any('namespace' in args and 'delete' in args for args, _ in calls)
    with database.get_db() as conn:
        assert not conn.execute('SELECT id FROM instances WHERE id = ?', (result['id'],)).fetchone()


def test_namespace_cannot_be_shared_across_registrations(launcher_db, monkeypatch):
    with database.get_db() as conn:
        conn.execute("""INSERT INTO clusters (id, name, owner_id, kubeconfig_secret, target_cluster, created_at)
                     VALUES (2, 'Another', 1, 'credential', 'https://cluster.example', 'now')""")
        conn.execute("""INSERT INTO instances (name, owner_id, cluster_id, status, namespace, workload_namespace,
                     deployment_name, pvc_name, service_name, created_at)
                     VALUES ('existing', 1, 2, 'running', 'management', 'dedicated', 'existing', 'pvc', 'svc', 'now')""")
    monkeypatch.setattr(instance_manager, '_kubectl', lambda args, **kw:
        subprocess.CompletedProcess(args, 0, base64.b64encode(b'config').decode(), ''))
    monkeypatch.setattr(cluster_permissions, 'require_cluster_permissions', lambda *a: None)
    with pytest.raises(ValueError, match='already assigned'):
        instance_manager.create_instance(1, 'alice', 'test', cluster_id=1,
                                         namespace='management', workload_namespace='dedicated')


def test_existing_service_account_is_not_deleted_on_collision(launcher_db, monkeypatch):
    calls = []
    def kubectl(args, **kwargs):
        calls.append(args)
        joined = ' '.join(args)
        if 'jsonpath={.metadata.labels.serveit\\.io/owner}:{.metadata.labels.serveit\\.io/workload-namespace}' in joined:
            return subprocess.CompletedProcess(args, 0, '1:dedicated', '')
        if args[:2] == ['get', 'secret']:
            return subprocess.CompletedProcess(args, 0, base64.b64encode(b'config').decode(), '')
        if '--kubeconfig' in args and 'get' in args and 'namespace' in args:
            return subprocess.CompletedProcess(args, 0, 'namespace/dedicated', '')
        if args[:2] in (['create', '-f'], ['apply', '-f']):
            return subprocess.CompletedProcess(args, 0, '', '')
        return subprocess.CompletedProcess(args, 1, '', 'already exists')
    monkeypatch.setattr(instance_manager, '_kubectl', kubectl)
    monkeypatch.setattr(instance_manager.subprocess, 'run', lambda args, **kwargs:
                        subprocess.CompletedProcess(args, 0, '', ''))
    monkeypatch.setattr(cluster_permissions, 'require_cluster_permissions', lambda *a: None)
    with pytest.raises(RuntimeError, match='serviceaccount'):
        instance_manager.create_instance(1, 'alice', 'test', cluster_id=1,
                                         namespace='management', workload_namespace='dedicated')
    assert not any('delete' in args and 'serviceaccount' in args for args in calls)
    with database.get_db() as conn:
        row = conn.execute('SELECT status, creation_error FROM instances').fetchone()
        assert row['status'] == 'error'
        assert 'serviceaccount' in row['creation_error']


@pytest.mark.parametrize('credential,deleted', [('instance-credential', True), ('credential', False)])
def test_instance_deletion_removes_only_unshared_workload_credential(launcher_db, monkeypatch, credential, deleted):
    with database.get_db() as conn:
        conn.execute("""INSERT INTO instances (id, name, owner_id, cluster_id, status, namespace,
                     workload_namespace, preprovisioned_namespace, deployment_name, pvc_name, service_name,
                     kubeconfig_secret, created_at) VALUES (7, 'test', 1, 1, 'running', 'management',
                     'dedicated', 1, 'test', 'pvc', 'svc', ?, 'now')""", (credential,))
        row = dict(conn.execute('SELECT * FROM instances WHERE id=7').fetchone())
    calls = []
    monkeypatch.setattr(instance_manager, '_kubectl', lambda args, **kw:
        calls.append(args) or (subprocess.CompletedProcess(args, 0, base64.b64encode(b'config').decode(), '')
                               if args[:2] == ['get', 'secret'] else
                               subprocess.CompletedProcess(args, 0, '', '')))
    monkeypatch.setattr(instance_manager, '_is_oc', lambda: True)
    instance_manager._delete_instance_async(7, row, False)
    assert any(args[:3] == ['delete', 'secret', credential] for args in calls) is deleted


def test_remote_instance_without_credentials_never_deletes_local_namespace(launcher_db, monkeypatch):
    with database.get_db() as conn:
        conn.execute("""INSERT INTO instances (id, name, owner_id, cluster_id, status, namespace,
                     workload_namespace, deployment_name, pvc_name, service_name, target_cluster, created_at)
                     VALUES (7, 'test', 1, 1, 'running', 'management', 'dedicated', 'test', 'pvc', 'svc',
                     'https://cluster.example', 'now')""")
        row = dict(conn.execute('SELECT * FROM instances WHERE id=7').fetchone())
    calls = []
    monkeypatch.setattr(instance_manager, '_kubectl', lambda args, **kw:
        calls.append(args) or subprocess.CompletedProcess(args, 0, '', ''))
    monkeypatch.setattr(instance_manager, '_is_oc', lambda: True)
    instance_manager._delete_instance_async(7, row, False)
    assert not any(args[:2] == ['delete', 'namespace'] for args in calls)


def test_remote_scan_without_credentials_fails_closed():
    from launcher.cluster_scanner import scan_cluster_resources
    with pytest.raises(RuntimeError, match='credentials are unavailable'):
        scan_cluster_resources({'target_cluster': 'https://cluster.example'})


def test_user_cleanup_uses_launcher_management_namespace(launcher_db, monkeypatch):
    with database.get_db() as conn:
        conn.execute("INSERT INTO users (id, username, password_hash, created_at) VALUES (2, 'bob', 'x', 'now')")
        conn.execute("INSERT INTO clusters (id,name,owner_id,target_cluster,created_at) VALUES (2,'cluster',2,'local','now')")
    calls = []
    def delete_cluster(cid, uid, **kw):
        calls.append((cid, uid, kw['namespace']))
        with database.get_db() as conn:
            conn.execute('DELETE FROM clusters WHERE id=?', (cid,))
        return True
    monkeypatch.setattr(instance_manager, 'delete_cluster', delete_cluster)
    assert instance_manager.delete_user(2, namespace='inftune')
    assert calls == [(2, 2, 'inftune')]


def test_failed_instance_cleanup_keeps_record_for_retry(launcher_db, monkeypatch):
    with database.get_db() as conn:
        conn.execute("""INSERT INTO instances (id,name,owner_id,cluster_id,status,namespace,workload_namespace,
                     deployment_name,pvc_name,service_name,created_at) VALUES
                     (7,'test',1,1,'deleting','management','dedicated','test','pvc','svc','now')""")
        row = dict(conn.execute('SELECT * FROM instances WHERE id=7').fetchone())
    monkeypatch.setattr(instance_manager, '_kubectl', lambda args, **kw:
                        subprocess.CompletedProcess(args, 1, '', 'forbidden'))
    instance_manager._delete_instance_async(7, row, False)
    with database.get_db() as conn:
        assert conn.execute('SELECT status FROM instances WHERE id=7').fetchone()[0] == 'error'


def test_repeated_delete_does_not_start_duplicate_cleanup(launcher_db, monkeypatch):
    with database.get_db() as conn:
        conn.execute("""INSERT INTO instances (id,name,owner_id,cluster_id,status,namespace,workload_namespace,
                     deployment_name,pvc_name,service_name,created_at) VALUES
                     (7,'test',1,1,'deleting','management','dedicated','test','pvc','svc','now')""")
    monkeypatch.setattr(threading, 'Thread', lambda **kwargs: pytest.fail('duplicate cleanup launched'))
    assert instance_manager.delete_instance(7, 1)


def test_concurrent_reservations_only_create_one_instance(launcher_db, monkeypatch):
    barrier = threading.Barrier(2)
    def _kubectl_factory(args, **kw):
        joined = ' '.join(args)
        if 'jsonpath={.metadata.labels.serveit\\.io/owner}:{.metadata.labels.serveit\\.io/workload-namespace}' in joined:
            return subprocess.CompletedProcess(args, 0, '1:dedicated', '')
        return subprocess.CompletedProcess(args, 0, base64.b64encode(b'config').decode() if args[:2] == ['get', 'secret'] else '', '')
    monkeypatch.setattr(instance_manager, '_kubectl', _kubectl_factory)
    monkeypatch.setattr(instance_manager, '_is_oc', lambda: True)
    def run(args, **kwargs):
        if 'serviceaccount' in args:
            barrier.wait(timeout=10)
        return subprocess.CompletedProcess(args, 0, '', '')
    monkeypatch.setattr(instance_manager.subprocess, 'run', run)
    monkeypatch.setattr(cluster_permissions, 'require_cluster_permissions', lambda *a: None)
    results = []
    def create(name):
        try:
            results.append(instance_manager.create_instance(1, 'alice', name, cluster_id=1,
                           namespace='management', workload_namespace='dedicated'))
        except Exception as exc:
            results.append(exc)
    threads = [threading.Thread(target=create, args=(name,)) for name in ('first', 'second')]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)
    assert len(results) == 2
    assert sum(isinstance(value, dict) for value in results) == 1
    assert any(isinstance(value, ValueError) and 'already assigned' in str(value) for value in results)


def test_scoped_api_rejects_namespace_override(monkeypatch, tmp_path):
    monkeypatch.setenv('DB_PATH', str(tmp_path / 'instance.db'))
    import web.app_context as context
    import web.routes_api
    import web.realtime  # noqa: F401 - registers the optimization API route
    monkeypatch.setattr(context, 'DB_PATH', str(tmp_path / 'instance.db'))
    monkeypatch.setenv('SERVEIT_PREPROVISIONED_NAMESPACE', 'true')
    monkeypatch.setattr(context, 'TARGET_NAMESPACE', 'dedicated')
    context.app.config['TESTING'] = True
    client = context.app.test_client()
    for path in ('/api/config', '/api/start_optimization'):
        response = client.post(path, json={'namespace': 'unrelated'})
        assert response.status_code == 400
        assert 'fixed to dedicated' in response.get_json()['error']


def test_launcher_api_defaults_namespace_and_enforces_scoped_namespace(launcher_db, monkeypatch):
    import launcher.auth as auth
    from launcher.app import create_app
    monkeypatch.setattr(auth, 'DB_PATH', database.DB_PATH)
    monkeypatch.setenv('HOME_STORAGE_DIR', str(launcher_db))
    app = create_app()
    app.config['TESTING'] = True
    client = app.test_client()
    with client.session_transaction() as session:
        session.update(user_id=1, username='alice', is_admin=False, session_epoch=0)
    seen = []
    def prepare(owner, cluster, management, namespace):
        seen.append(namespace)
        raise RuntimeError('stop before provision')
    monkeypatch.setattr(instance_manager, 'prepare_instance_namespace', prepare)
    missing = client.post('/api/instances', json={'cluster_id': 1, 'name': 'test'}, headers={'Origin': 'http://localhost'})
    assert missing.status_code == 503
    assert seen == ['serveit-alice-test']
    with database.get_db() as conn:
        conn.execute("UPDATE clusters SET workload_namespace='dedicated' WHERE id=1")
    mismatch = client.post('/api/instances', json={'cluster_id': 1, 'name': 'test',
                                                    'workload_namespace': 'another'}, headers={'Origin': 'http://localhost'})
    assert mismatch.status_code == 400
    assert 'must match' in mismatch.get_json()['error']


def test_launcher_api_reports_missing_namespace_permissions(launcher_db, monkeypatch):
    import launcher.auth as auth
    from launcher.app import create_app
    monkeypatch.setattr(auth, 'DB_PATH', database.DB_PATH)
    monkeypatch.setenv('HOME_STORAGE_DIR', str(launcher_db))
    monkeypatch.setattr(instance_manager, '_kubectl', lambda args, **kw:
        subprocess.CompletedProcess(args, 0, base64.b64encode(b'config').decode(), ''))
    report = {'missing': [{'resource': 'pods', 'verb': 'create', 'status': 'denied'}]}
    def deny(*args):
        raise cluster_permissions.PermissionCheckError(report)
    monkeypatch.setattr(cluster_permissions, 'require_cluster_permissions', deny)
    app = create_app()
    app.config['TESTING'] = True
    client = app.test_client()
    with client.session_transaction() as session:
        session.update(user_id=1, username='alice', is_admin=False, session_epoch=0)
    response = client.post('/api/instances', json={'cluster_id': 1, 'name': 'test',
                                                    'workload_namespace': 'dedicated'}, headers={'Origin': 'http://localhost'})
    assert response.status_code == 403
    assert response.get_json()['permission_check'] == report
    with database.get_db() as conn:
        assert conn.execute('SELECT COUNT(*) FROM instances').fetchone()[0] == 0
