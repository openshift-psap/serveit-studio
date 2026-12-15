"""Rotation replaces only verified credentials and fails closed on errors."""

import base64
import json
import subprocess
from datetime import datetime, timedelta, timezone

import pytest
import yaml

from launcher import credential_rotation as rotation


NOW = datetime(2026, 12, 15, tzinfo=timezone.utc)


def token(subject):
    payload = base64.urlsafe_b64encode(json.dumps({'sub': subject}).encode()).decode().rstrip('=')
    return 'header.' + payload + '.signature'


def secret(expires=None):
    config = {'apiVersion': 'v1', 'kind': 'Config', 'current-context': 'test',
              'clusters': [{'name': 'test', 'cluster': {'server': 'https://api.example:6443',
                           'certificate-authority-data': 'Y2E='}}],
              'contexts': [{'name': 'test', 'context': {'cluster': 'test', 'user': 'service', 'namespace': 'work'}}],
              'users': [{'name': 'service', 'user': {'token': token('system:serviceaccount:work:client')}}]}
    return {'metadata': {'name': 'credential', 'resourceVersion': '123',
                         'labels': {rotation.MANAGED: 'true'},
                         'annotations': {rotation.EXPIRY: expires} if expires else {}},
            'data': {'kubeconfig': base64.b64encode(yaml.safe_dump(config).encode()).decode()}}


def test_rotation_requests_expiring_token_verifies_and_patches_without_argv_secrets():
    calls = []
    new_token = token('system:serviceaccount:work:client')
    def run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        assert new_token not in ' '.join(cmd)
        if 'create' in cmd:
            assert json.loads(kwargs['input'])['spec']['expirationSeconds'] == 86400
            return subprocess.CompletedProcess(cmd, 0, json.dumps({'status': {'token': new_token,
                'expirationTimestamp': (NOW + timedelta(hours=24)).isoformat()}}), '')
        if 'whoami' in cmd:
            return subprocess.CompletedProcess(cmd, 0, json.dumps({'status': {'userInfo': {
                'username': 'system:serviceaccount:work:client'}}}), '')
        patch = json.loads(kwargs['input'])
        assert patch[0] == {'op': 'test', 'path': '/metadata/resourceVersion', 'value': '123'}
        config = yaml.safe_load(base64.b64decode(patch[2]['value']))
        assert config['users'][0]['user']['token'] == new_token
        return subprocess.CompletedProcess(cmd, 0, '', '')
    assert rotation.rotate_secret(secret(), 'control', now=NOW, runner=run) == 'rotated'
    assert len(calls) == 4


def test_current_credential_is_not_rotated():
    value = (NOW + timedelta(hours=15)).isoformat()
    assert rotation.rotate_secret(secret(value), 'control', now=NOW,
                                  runner=lambda *a, **k: pytest.fail('unexpected call')) == 'current'


def test_failed_token_request_never_patches():
    calls = []
    def run(cmd, **kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 1, '', 'denied')
    with pytest.raises(RuntimeError, match='existing credential retained'):
        rotation.rotate_secret(secret(), 'control', now=NOW, runner=run)
    assert len(calls) == 1


def test_unexpected_token_identity_never_patches():
    def run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 0, json.dumps({'status': {
            'token': token('system:serviceaccount:other:client'),
            'expirationTimestamp': (NOW + timedelta(hours=24)).isoformat()}}), '')
    with pytest.raises((RuntimeError, ValueError)):
        rotation.rotate_secret(secret(), 'control', now=NOW, runner=run)


def test_unmanaged_secret_is_ignored():
    value = secret()
    value['metadata']['labels'] = {}
    assert rotation.rotate_secret(value, 'control', now=NOW) == 'unmanaged'
