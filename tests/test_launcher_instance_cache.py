"""Concurrent Launcher sessions should share instance-status work safely."""

from concurrent.futures import ThreadPoolExecutor
import threading
import subprocess
import sqlite3

import pytest

from launcher import instance_manager

_REAL_AUTHORIZED_SNAPSHOT = instance_manager._authorized_instance_snapshot


@pytest.fixture(autouse=True)
def status_test_authorization(monkeypatch):
    # Individual concurrency tests below stub status loading; visibility is
    # exercised separately against a real shared SQLite database.
    monkeypatch.setattr(instance_manager, '_authorized_instance_snapshot',
                        lambda owner, cluster: {1: False})


def test_concurrent_instance_cache_misses_share_one_refresh(monkeypatch):
    key = (98761, 54321)
    instance_manager.invalidate_instances_cache(*key)
    started, release, follower_waiting = threading.Event(), threading.Event(), threading.Event()
    calls = []

    def load(owner, cluster):
        calls.append((owner, cluster))
        started.set()
        assert release.wait(5)
        return [{'id': 1, 'is_owner': False}]

    monkeypatch.setattr(instance_manager, '_load_instances', load)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(instance_manager.list_instances, *key)
        assert started.wait(5)
        with instance_manager._instances_cache_lock:
            event = instance_manager._instances_inflight[key]['event']
            class ObservableEvent:
                def wait(self, timeout=None):
                    follower_waiting.set()
                    return event.wait(timeout)
                def set(self): event.set()
            instance_manager._instances_inflight[key]['event'] = ObservableEvent()
        second = pool.submit(instance_manager.list_instances, *key)
        assert follower_waiting.wait(5)
        release.set()
        assert first.result(timeout=5) == second.result(timeout=5) == [{'id': 1, 'is_owner': False}]
    assert calls == [key]
    instance_manager.invalidate_instances_cache(*key)


def test_access_invalidation_discards_inflight_results(monkeypatch):
    key = (98762, 54322)
    instance_manager.invalidate_instances_cache(*key)
    started, release = threading.Event(), threading.Event()
    calls = []
    monkeypatch.setattr(instance_manager, '_authorized_instance_snapshot', lambda *args: {} if len(calls) else {1: False})

    def load(owner, cluster):
        calls.append((owner, cluster))
        if len(calls) == 1:
            started.set()
            assert release.wait(5)
            return [{'id': 1, 'is_owner': 0}]
        return []

    monkeypatch.setattr(instance_manager, '_load_instances', load)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(instance_manager.list_instances, *key)
        assert started.wait(5)
        instance_manager._invalidate_user_instances_cache(key[0])
        release.set()
        assert pending.result(timeout=5) == []
    assert len(calls) == 1
    assert instance_manager.list_instances(*key) == []
    assert len(calls) == 1
    instance_manager.invalidate_instances_cache(*key)


def test_forced_refresh_waits_for_new_snapshot_without_starvation(monkeypatch):
    key = (98763, 54323)
    instance_manager.invalidate_instances_cache(*key)
    started, release, refreshing, finish, waiting = (threading.Event() for _ in range(5))
    calls = []
    monkeypatch.setattr(instance_manager, '_authorized_instance_snapshot', lambda *args: {1: False})

    def load(owner, cluster):
        calls.append((owner, cluster))
        if len(calls) == 1:
            started.set()
            assert release.wait(5)
            return [{'id': 1, 'version': 'old'}]
        if len(calls) == 2:
            refreshing.set()
            assert finish.wait(5)
            return [{'id': 1, 'version': 'intermediate'}]
        return [{'id': 1, 'version': 'new'}]

    monkeypatch.setattr(instance_manager, '_load_instances', load)
    with ThreadPoolExecutor(max_workers=3) as pool:
        first = pool.submit(instance_manager.list_instances, *key)
        assert started.wait(5)
        with instance_manager._instances_cache_lock:
            event = instance_manager._instances_inflight[key]['event']
            class ObservableEvent:
                def wait(self, timeout=None):
                    waiting.set()
                    return event.wait(timeout)
                def set(self): event.set()
            instance_manager._instances_inflight[key]['event'] = ObservableEvent()
        forced = pool.submit(instance_manager.list_instances, *key, force_refresh=True)
        assert waiting.wait(5)
        release.set()
        assert refreshing.wait(5)
        waiting.clear()
        with instance_manager._instances_cache_lock:
            event = instance_manager._instances_inflight[key]['event']
            class ObservableEvent:
                def wait(self, timeout=None):
                    waiting.set()
                    return event.wait(timeout)
                def set(self): event.set()
            instance_manager._instances_inflight[key]['event'] = ObservableEvent()
        second_forced = pool.submit(instance_manager.list_instances, *key, force_refresh=True)
        assert waiting.wait(5)
        finish.set()
        assert first.result(timeout=5) == [{'id': 1, 'version': 'old'}]
        assert forced.result(timeout=5) == [{'id': 1, 'version': 'intermediate'}]
        assert second_forced.result(timeout=5) == [{'id': 1, 'version': 'new'}]
    assert len(calls) == 3
    instance_manager.invalidate_instances_cache(*key)


def test_instance_status_uses_one_remote_credential_lookup(monkeypatch):
    calls = []
    class Connection:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def execute(self, *args): return self
        def fetchone(self): return {'proxy': None}
    monkeypatch.setattr(instance_manager, 'get_db', lambda: Connection())
    monkeypatch.setattr(instance_manager, '_cluster_config', lambda *args: calls.append('credential') or 'config')
    monkeypatch.setattr(instance_manager, '_instance_token', lambda *args, **kwargs: 'key')
    def remote(config, args, proxy=None, timeout=None):
        calls.append(args[1])
        return subprocess.CompletedProcess(args, 0, 'Running::0' if args[1] == 'pod' else '1', '')
    monkeypatch.setattr(instance_manager, '_remote_kubectl', remote)
    inst = {'id': 1, 'cluster_id': 1, 'namespace': 'management', 'workload_namespace': 'target',
            'hosted_on': 'target', 'deployment_name': 'test', 'status': 'running', 'is_owner': 1}
    result = instance_manager._get_pod_status_for_instance(inst, {})
    assert result['pod_status'] == 'Running'
    assert calls == ['credential', 'pod', 'deployment']


def test_cached_visibility_observes_other_worker_revocation(monkeypatch, tmp_path):
    from contextlib import contextmanager
    db = tmp_path / 'visibility.db'
    with sqlite3.connect(db) as conn:
        conn.executescript('''
            CREATE TABLE instances (id INTEGER PRIMARY KEY, owner_id INTEGER, cluster_id INTEGER);
            CREATE TABLE instance_access (user_id INTEGER, instance_id INTEGER);
            INSERT INTO instances VALUES (10, 1, 3);
            INSERT INTO instance_access VALUES (2, 10);
        ''')
    @contextmanager
    def connection():
        conn = sqlite3.connect(db)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()
    monkeypatch.setattr(instance_manager, 'get_db', connection)
    monkeypatch.setattr(instance_manager, '_authorized_instance_snapshot', _REAL_AUTHORIZED_SNAPSHOT)
    def connection_snapshot(owner, cluster):
        with connection() as conn:
            return conn.execute('''SELECT i.id, i.owner_id = ? AS is_owner FROM instances i
                LEFT JOIN instance_access a ON a.instance_id=i.id AND a.user_id=?
                WHERE (i.owner_id=? OR a.user_id=?) AND i.cluster_id=?''',
                                (owner, owner, owner, owner, cluster)).fetchall()
    monkeypatch.setattr(instance_manager, '_load_instances', lambda owner, cluster: [
        {'id': r['id'], 'is_owner': bool(r['is_owner'])} for r in connection_snapshot(owner, cluster)])
    assert instance_manager.list_instances(2, 3) == [{'id': 10, 'is_owner': False}]
    with sqlite3.connect(db) as conn:
        conn.execute('DELETE FROM instance_access WHERE user_id=2 AND instance_id=10')
    assert instance_manager.list_instances(2, 3) == []
    instance_manager.invalidate_instances_cache(2, 3)


def test_cluster_list_omits_large_scan_payload(monkeypatch, tmp_path):
    from launcher import auth, database
    from launcher.app import create_app
    monkeypatch.setenv('HOME_STORAGE_DIR', str(tmp_path))
    monkeypatch.setattr(database, 'DB_PATH', str(tmp_path / 'launcher.db'))
    monkeypatch.setattr(auth, 'DB_PATH', database.DB_PATH)
    database.init_db()
    with database.get_db() as conn:
        conn.execute("INSERT INTO users (id,username,password_hash,created_at) VALUES (1,'alice','x','now')")
        conn.execute("INSERT INTO clusters (id,name,owner_id,target_cluster,scan_data,created_at) VALUES (1,'cluster',1,'local','{\"large\":true}','now')")
    client = create_app().test_client()
    with client.session_transaction() as session:
        session.update(user_id=1, username='alice', is_admin=False, session_epoch=0)
    response = client.get('/api/clusters')
    assert response.status_code == 200
    assert response.json[0]['name'] == 'cluster'
    assert 'scan_data' not in response.json[0]
    assert 'kubeconfig_secret' not in response.json[0]
    assert client.get('/api/session/status').json == {'ok': True}
    assert create_app().test_client().get('/api/session/status').status_code == 401
    assert client.get('/api/status-refresh-settings').json == {
        'status_refresh_enabled': 'true', 'status_refresh_sec': '60'}
