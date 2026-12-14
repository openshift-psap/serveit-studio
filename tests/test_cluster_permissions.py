"""Remote registration permission reviews reject missing or unverified access."""

import json
import subprocess
from contextlib import contextmanager

import pytest

from launcher import cluster_permissions, instance_manager


def test_access_reviews_cover_cluster_and_workload_permissions(monkeypatch):
    seen = []
    def run(cmd, **kwargs):
        body = json.loads(kwargs['input'])
        attrs = body['spec']['resourceAttributes']
        seen.append(attrs)
        allowed = not (attrs['resource'] == 'nodes' and attrs['verb'] == 'list')
        return subprocess.CompletedProcess(cmd, 0, json.dumps({'status': {'allowed': allowed}}), '')
    monkeypatch.setattr(cluster_permissions.subprocess, 'run', run)
    report = cluster_permissions.check_cluster_permissions('apiVersion: v1')
    assert report['missing'] == [{'group': '', 'resource': 'nodes', 'verb': 'list', 'status': 'denied'}]
    assert any(x.get('resource') == 'pods' and x.get('subresource') == 'exec' for x in seen)
    assert any(x.get('resource') == 'securitycontextconstraints' for x in seen)
    assert all('namespace' not in x for x in seen)


def test_unverified_review_fails_closed(monkeypatch):
    monkeypatch.setattr(cluster_permissions.subprocess, 'run',
        lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 1, '', 'forbidden'))
    with pytest.raises(cluster_permissions.PermissionCheckError) as exc:
        cluster_permissions.require_cluster_permissions('apiVersion: v1')
    assert all(item['status'] == 'unverified' for item in exc.value.report['missing'])


def test_registration_does_not_create_secret_when_permissions_missing(monkeypatch):
    monkeypatch.setattr(instance_manager, '_validate_kubeconfig', lambda *a, **k: ('https://cluster', 'config'))
    monkeypatch.setattr(cluster_permissions, 'require_cluster_permissions', lambda *a, **k: (_ for _ in ()).throw(
        cluster_permissions.PermissionCheckError({'missing': [{'resource': 'nodes', 'verb': 'list'}]})))
    calls = []
    monkeypatch.setattr(instance_manager, '_kubectl', lambda *a, **k: calls.append(a))
    with pytest.raises(cluster_permissions.PermissionCheckError):
        instance_manager.create_cluster(1, 'test', kubeconfig_data='config')
    assert calls == []
