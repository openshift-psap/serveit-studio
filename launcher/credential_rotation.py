"""Renew explicitly managed service-account kubeconfigs without pod restarts."""

import base64
import json
import logging
import os
import re
import subprocess
import tempfile
import time
from datetime import datetime, timezone

import yaml

from core.security_audit import audit

logger = logging.getLogger(__name__)
MANAGED = 'serveit.io/rotating-kubeconfig'
EXPIRY = 'serveit.io/token-expiration'
TOKEN_SECONDS = 24 * 60 * 60
RENEW_BEFORE_SECONDS = 12 * 60 * 60


def _expiration(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        result = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if result.tzinfo is None:
            return None
        return result.astimezone(timezone.utc)
    except ValueError:
        return None


def _proxy_env(value):
    env = os.environ.copy()
    if value:
        from launcher.instance_manager import _validate_remote_origin
        proxy = _validate_remote_origin(value, 'proxy')
        env['HTTPS_PROXY'] = env['https_proxy'] = proxy
    return env


def _identity(config):
    """Extract a single service account from the selected kubeconfig context."""
    if not isinstance(config, dict):
        raise ValueError('Invalid kubeconfig')
    current = config.get('current-context')
    contexts = [x for x in config.get('contexts', []) if x.get('name') == current]
    if len(contexts) != 1:
        raise ValueError('Expected one selected kubeconfig context')
    context = contexts[0].get('context') or {}
    users = [x for x in config.get('users', []) if x.get('name') == context.get('user')]
    clusters = [x for x in config.get('clusters', []) if x.get('name') == context.get('cluster')]
    if len(users) != 1 or len(clusters) != 1:
        raise ValueError('Invalid kubeconfig references')
    user = users[0].get('user') or {}
    token = user.get('token')
    if set(user) != {'token'} or not isinstance(token, str):
        raise ValueError('Rotation requires an embedded service-account token')
    parts = token.split('.')
    if len(parts) != 3:
        raise ValueError('Invalid service-account token')
    try:
        payload = json.loads(base64.urlsafe_b64decode(parts[1] + '=' * (-len(parts[1]) % 4)))
    except (ValueError, UnicodeError) as exc:
        raise ValueError('Invalid service-account token claims') from exc
    subject = payload.get('sub', '')
    match = re.fullmatch(r'system:serviceaccount:([a-z0-9](?:[-a-z0-9]*[a-z0-9])?):([a-z0-9](?:[-a-z0-9]*[a-z0-9])?)', subject)
    if not match or len(match.group(1)) > 63 or len(match.group(2)) > 63:
        raise ValueError('Token is not a service-account identity')
    namespace, account = match.groups()
    if context.get('namespace') != namespace:
        raise ValueError('Token identity must match the kubeconfig namespace')
    cluster = clusters[0].get('cluster') or {}
    from launcher.instance_manager import _validate_remote_origin
    _validate_remote_origin(cluster.get('server', ''), 'cluster')
    if cluster.get('insecure-skip-tls-verify'):
        raise ValueError('Rotation requires verified HTTPS for the cluster API')
    if not cluster.get('certificate-authority-data'):
        raise ValueError('Rotation requires an embedded cluster CA')
    # Never pass hidden credential plugins or file references to kubectl.
    if len(config.get('contexts', [])) != 1 or len(config.get('clusters', [])) != 1 or len(config.get('users', [])) != 1:
        raise ValueError('Rotation requires a single-context kubeconfig')
    if set(cluster) - {'server', 'certificate-authority-data', 'tls-server-name'}:
        raise ValueError('Unsupported cluster configuration')
    return namespace, account, user


def rotate_secret(secret, namespace, now=None, runner=subprocess.run):
    """Renew one opted-in Secret, preserving concurrent edits and old tokens on failure."""
    metadata = secret.get('metadata') or {}
    labels = metadata.get('labels') or {}
    if labels.get(MANAGED) != 'true':
        return 'unmanaged'
    now = now or datetime.now(timezone.utc)
    expiry = _expiration((metadata.get('annotations') or {}).get(EXPIRY))
    if expiry and (expiry - now).total_seconds() > RENEW_BEFORE_SECONDS:
        return 'current'
    name = metadata.get('name', '')
    if not re.fullmatch(r'[a-z0-9](?:[-a-z0-9.]*[a-z0-9])?', name):
        raise ValueError('Invalid Secret name')
    try:
        encoded = secret['data']['kubeconfig']
        raw = base64.b64decode(encoded, validate=True).decode()
        config = yaml.safe_load(raw)
    except (KeyError, ValueError, UnicodeError, yaml.YAMLError) as exc:
        raise ValueError('Invalid kubeconfig Secret') from exc
    workload_namespace, account, user = _identity(config)
    with tempfile.NamedTemporaryFile(mode='w', suffix='.kubeconfig') as temp:
        temp.write(raw)
        temp.flush()
        remote_env = _proxy_env((metadata.get('annotations') or {}).get('serveit.io/credential-proxy'))
        request = {'apiVersion': 'authentication.k8s.io/v1', 'kind': 'TokenRequest',
                   'spec': {'expirationSeconds': TOKEN_SECONDS}}
        result = runner(['kubectl', '--kubeconfig', temp.name, 'create', '--raw',
                         f'/api/v1/namespaces/{workload_namespace}/serviceaccounts/{account}/token', '-f', '-',
                         '--request-timeout=20s'], input=json.dumps(request), capture_output=True, text=True, timeout=30,
                        env=remote_env)
        if result.returncode:
            raise RuntimeError('TokenRequest failed; existing credential retained')
        try:
            status = json.loads(result.stdout)['status']
            new_token = status['token']
            new_expiry = _expiration(status['expirationTimestamp'])
        except (ValueError, KeyError, TypeError) as exc:
            raise RuntimeError('Invalid TokenRequest response; existing credential retained') from exc
        if not isinstance(new_token, str) or not new_token or not new_expiry or (new_expiry - now).total_seconds() < 3600:
            raise RuntimeError('TokenRequest lifetime too short; existing credential retained')
        user['token'] = new_token
        if _identity(config)[:2] != (workload_namespace, account):
            raise RuntimeError('TokenRequest changed identity; existing credential retained')
        # New bounded tokens must be able to renew themselves before replacing
        # the long-lived bootstrap credential.
        with tempfile.NamedTemporaryFile(mode='w', suffix='.kubeconfig') as renewal_config:
            renewal_config.write(yaml.safe_dump(config, sort_keys=False))
            renewal_config.flush()
            renewal = runner(['kubectl', '--kubeconfig', renewal_config.name, 'create', '--raw',
                              f'/api/v1/namespaces/{workload_namespace}/serviceaccounts/{account}/token', '-f', '-',
                              '--request-timeout=20s'], input=json.dumps(request), capture_output=True, text=True,
                             timeout=30, env=remote_env)
            if renewal.returncode:
                raise RuntimeError('Renewed token cannot renew itself; existing credential retained')
            try:
                renewal_status = json.loads(renewal.stdout)['status']
                renewal_expiry = _expiration(renewal_status['expirationTimestamp'])
                prior = user['token']
                user['token'] = renewal_status['token']
                if (_identity(config)[:2] != (workload_namespace, account) or not renewal_expiry
                        or (renewal_expiry - now).total_seconds() < 3600):
                    raise ValueError('Unexpected renewal identity')
                user['token'] = prior
            except (ValueError, KeyError, TypeError) as exc:
                raise RuntimeError('Cannot verify token renewal; existing credential retained') from exc
        with tempfile.NamedTemporaryFile(mode='w', suffix='.kubeconfig') as candidate:
            candidate.write(yaml.safe_dump(config, sort_keys=False))
            candidate.flush()
            verified = runner(['kubectl', '--kubeconfig', candidate.name, 'auth', 'whoami', '-o', 'json',
                               '--request-timeout=20s'], capture_output=True, text=True, timeout=30, env=remote_env)
            try:
                actual_user = json.loads(verified.stdout)['status']['userInfo']['username']
            except (ValueError, KeyError, TypeError) as exc:
                raise RuntimeError('Cannot verify renewed credential; existing credential retained') from exc
            if verified.returncode or actual_user != f'system:serviceaccount:{workload_namespace}:{account}':
                raise RuntimeError('Renewed credential identity mismatch; existing credential retained')
        new_data = base64.b64encode(yaml.safe_dump(config, sort_keys=False).encode()).decode()
        patch = [{'op': 'test', 'path': '/metadata/resourceVersion', 'value': metadata['resourceVersion']},
                 {'op': 'test', 'path': '/data/kubeconfig', 'value': encoded},
                 {'op': 'replace', 'path': '/data/kubeconfig', 'value': new_data}]
        annotations = dict(metadata.get('annotations') or {})
        annotations[EXPIRY] = new_expiry.isoformat().replace('+00:00', 'Z')
        patch.append({'op': 'replace' if 'annotations' in metadata else 'add',
                      'path': '/metadata/annotations', 'value': annotations})
        update = runner(['kubectl', '-n', namespace, 'patch', 'secret', name, '--type=json', '--patch-file=/dev/stdin'],
                        input=json.dumps(patch), capture_output=True, text=True, timeout=30)
        if update.returncode:
            raise RuntimeError('Secret update failed; existing credential retained')
    audit('launcher.credential_rotation', actor='system', secret=name, expires_at=annotations[EXPIRY])
    return 'rotated'


def rotate_managed_credentials(namespace):
    result = subprocess.run(['kubectl', '-n', namespace, 'get', 'secrets', '-l', MANAGED + '=true', '-o', 'json'],
                            capture_output=True, text=True, timeout=30)
    if result.returncode:
        raise RuntimeError('Cannot list managed credential Secrets')
    for secret in json.loads(result.stdout).get('items', []):
        name = secret.get('metadata', {}).get('name', 'unknown')
        try:
            status = rotate_secret(secret, namespace)
            logger.info('Credential %s: %s', name, status)
        except Exception as exc:
            logger.error('Credential %s rotation failed: %s', name, exc)
            audit('launcher.credential_rotation', actor='system', outcome='failed', secret=name)


def rotation_loop(namespace):
    while True:
        try:
            rotate_managed_credentials(namespace)
        except Exception:
            logger.exception('Credential rotation pass failed')
        time.sleep(15 * 60)
