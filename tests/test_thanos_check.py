"""Thanos probe (registration gate) and cluster registration blocking.

The probe mirrors what the optimizer does at benchmark time: discover
thanos-querier / prometheus services via the workload kubeconfig,
port-forward, and query the metrics API. Registration of a scoped
(dedicated-namespace) cluster is refused until the probe succeeds.
"""

import contextlib
import json
import sqlite3
import subprocess

import pytest

from launcher import cluster_permissions, instance_manager, thanos_check

THANOS_SVC = {
    'items': [
        {'metadata': {'name': 'prometheus-k8s', 'namespace': 'openshift-monitoring'},
         'spec': {'ports': [{'port': 9090, 'name': 'web'}]}},
        {'metadata': {'name': 'thanos-querier', 'namespace': 'openshift-monitoring'},
         'spec': {'ports': [{'port': 9091, 'name': 'grpc'}]}},
    ]
}


def _run_ok(cmd, **kwargs):
    if 'svc' in cmd and '-A' in cmd:
        return subprocess.CompletedProcess(cmd, 1, '', 'Forbidden')
    if 'svc' in cmd and 'openshift-monitoring' in cmd:
        return subprocess.CompletedProcess(cmd, 0, json.dumps(THANOS_SVC), '')
    if 'svc' in cmd and 'openshift-user-workload-monitoring' in cmd:
        return subprocess.CompletedProcess(cmd, 1, '', 'Forbidden')
    if 'create' in cmd and 'token' in cmd:
        return subprocess.CompletedProcess(cmd, 0, 's3cr3t\n', '')
    return subprocess.CompletedProcess(cmd, 0, '', '')


class _FakePF:
    def __init__(self):
        self.terminated = False

    def poll(self):
        return None

    def terminate(self):
        self.terminated = True

    def wait(self, timeout=5):
        return 0

    def kill(self):
        self.terminated = True


class _FakeResp:
    status = 200


def test_probe_falls_back_and_prefers_thanos_querier(monkeypatch):
    pfs = []

    def fake_popen(cmd, **kwargs):
        pf = _FakePF()
        pfs.append(cmd)
        return pf

    monkeypatch.setattr(thanos_check.subprocess, 'run', _run_ok)
    monkeypatch.setattr(thanos_check.subprocess, 'Popen', fake_popen)
    monkeypatch.setattr(thanos_check.urllib.request, 'urlopen', lambda *a, **k: _FakeResp())

    result = thanos_check.check_thanos('apiVersion: v1', workload_namespace='dedicated')
    assert result['reachable'] is True
    assert result['service'] == 'openshift-monitoring/thanos-querier:9091'
    # port-forward targeted thanos-querier, not prometheus-k8s
    assert any('svc/thanos-querier' in ' '.join(cmd) for cmd in pfs)
    assert not any('svc/prometheus-k8s' in ' '.join(cmd) for cmd in pfs)


def test_probe_unreachable_when_no_monitoring_services(monkeypatch):
    def fake_run(cmd, **kwargs):
        if 'svc' in cmd:
            return subprocess.CompletedProcess(cmd, 1, '', 'Forbidden')
        return subprocess.CompletedProcess(cmd, 0, '', '')

    monkeypatch.setattr(thanos_check.subprocess, 'run', fake_run)
    result = thanos_check.check_thanos('apiVersion: v1', workload_namespace='dedicated')
    assert result['reachable'] is False
    assert 'no thanos-querier/prometheus' in result['error']


class _DiePF(_FakePF):
    def __init__(self):
        super().__init__()
        self.n = 0

    def poll(self):
        self.n += 1
        return 0 if self.n > 1 else None


def test_probe_unreachable_when_query_never_answers(monkeypatch):
    monkeypatch.setattr(thanos_check.subprocess, 'run', _run_ok)
    monkeypatch.setattr(thanos_check.subprocess, 'Popen', lambda *a, **k: _DiePF())

    def boom(*a, **k):
        raise OSError('connection refused')

    monkeypatch.setattr(thanos_check.urllib.request, 'urlopen', boom)
    result = thanos_check.check_thanos('apiVersion: v1', workload_namespace='dedicated')
    assert result['reachable'] is False
    assert 'none answered' in result['error']


def test_scoped_registration_blocked_when_thanos_unreachable(monkeypatch):
    monkeypatch.setattr(instance_manager, '_validate_kubeconfig', lambda *a, **k: ('https://cluster', 'config'))
    monkeypatch.setattr(cluster_permissions, 'require_cluster_permissions', lambda *a, **k: {'missing': []})
    monkeypatch.setattr('launcher.thanos_check.check_thanos',
                        lambda *a, **k: {'reachable': False, 'service': None,
                                         'error': 'cannot list services in openshift-monitoring: Forbidden',
                                         'warnings': [], 'checked_at': '2026-12-28T00:00:00'})
    calls = []
    monkeypatch.setattr(instance_manager, '_kubectl', lambda *a, **k: calls.append(a))
    with pytest.raises(cluster_permissions.PermissionCheckError) as exc:
        instance_manager.create_cluster(1, 'blocked', kubeconfig_data='config', workload_namespace='dedicated')
    # nothing was provisioned: no Secret, no DB row, no namespace
    assert calls == []
    assert 'thanos' in json.dumps(exc.value.report).lower() or 'portforward' in json.dumps(exc.value.report).lower()
    assert exc.value.report['hint']


def test_scoped_registration_persists_thanos_status(monkeypatch):
    monkeypatch.setattr(instance_manager, '_validate_kubeconfig', lambda *a, **k: ('https://cluster', 'config'))
    monkeypatch.setattr(cluster_permissions, 'require_cluster_permissions', lambda *a, **k: {'missing': []})
    monkeypatch.setattr('launcher.thanos_check.check_thanos',
                        lambda *a, **k: {'reachable': True, 'service': 'openshift-monitoring/thanos-querier:9091',
                                         'error': None, 'warnings': ['svc -A denied'],
                                         'checked_at': '2026-12-28T00:00:00'})
    secret_calls = []

    class _Noop:
        returncode = 0
        stdout = ''
        stderr = ''

    monkeypatch.setattr(instance_manager, '_kubectl', lambda *a, **k: (secret_calls.append(a), _Noop())[-1])

    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    conn.executescript('''
        CREATE TABLE clusters (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
            icon TEXT NOT NULL DEFAULT '🖥️', owner_id INTEGER NOT NULL, kubeconfig_secret TEXT,
            target_cluster TEXT DEFAULT 'local', workload_namespace TEXT, storage_class TEXT,
            proxy TEXT, description TEXT, scan_data TEXT, scanned_at TEXT,
            thanos_status TEXT, thanos_detail TEXT, thanos_checked_at TEXT,
            created_at TEXT NOT NULL, UNIQUE(owner_id, name));
        CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT);
        INSERT INTO users VALUES (1, 'alice');
    ''')

    @contextlib.contextmanager
    def fake_db():
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    monkeypatch.setattr(instance_manager, 'get_db', fake_db)

    result = instance_manager.create_cluster(1, 'ok-cluster', kubeconfig_data='config',
                                             workload_namespace='dedicated')
    row = conn.execute('SELECT thanos_status, thanos_detail, thanos_checked_at FROM clusters').fetchone()
    assert row['thanos_status'] == 'reachable'
    assert json.loads(row['thanos_detail'])['service'] == 'openshift-monitoring/thanos-querier:9091'
    assert row['thanos_checked_at'] == '2026-12-28T00:00:00'
    assert result['thanos']['reachable'] is True
    conn.close()
