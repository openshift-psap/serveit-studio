"""Instance lifecycle management — create, delete, list ServeIt Studio instances.

UI pods live in the shared launcher namespace (e.g. 'serveit').
Workloads (LWS, guidellm, EPP) get their own per-instance namespace.
Instances are organized into clusters (local or remote).
"""

import json
import logging
import os
import re
import uuid
import base64
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import List, Dict, Optional

logger = logging.getLogger(__name__)

from launcher.database import get_db
from launcher.cluster_permissions import PermissionCheckError

TEMPLATES_DIR = Path(__file__).parent.parent / 'deployment' / 'templates'
BACKUP_ROOT = Path('/mnt/storage/backups')


def _private_backup_dir(path: Path):
    root = BACKUP_ROOT
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(root, 0o700)
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    for directory in (path, path.parent):
        if directory == root or root in directory.parents:
            os.chmod(directory, 0o700)


def _validated_backup_path(value: str) -> Path:
    """Resolve a timestamped backup under the backup root without symlinks."""
    if not value:
        raise ValueError('Invalid backup path')
    root = BACKUP_ROOT.resolve()
    candidate = Path(value)
    if not candidate.is_absolute() or candidate.is_symlink():
        raise ValueError('Invalid backup path')
    if '..' in candidate.parts:
        raise ValueError('Invalid backup path')
    try:
        original_relative = candidate.relative_to(root)
    except ValueError as exc:
        raise ValueError('Invalid backup path') from exc
    if any((root.joinpath(*original_relative.parts[:i])).is_symlink() for i in range(1, len(original_relative.parts) + 1)):
        raise ValueError('Invalid backup path')
    resolved = candidate.resolve()
    try:
        relative = resolved.relative_to(root)
    except ValueError as exc:
        raise ValueError('Invalid backup path') from exc
    if len(relative.parts) != 2 or not resolved.is_dir():
        raise ValueError('Invalid backup path')
    # Refuse paths traversing any symlink even when their target is under root.
    return resolved


_creation_state = threading.local()


class _CreationCancelled(RuntimeError):
    pass


def _cancel_requested(instance_id):
    # Fail closed: on DB failure or missing row, treat cancel as requested so a
    # pending-delete instance is never marked running by mistake.
    try:
        with get_db() as conn:
            row = conn.execute('SELECT delete_requested FROM instances WHERE id = ?', (instance_id,)).fetchone()
        return not row or bool(row[0])
    except Exception:
        logger.warning('Unable to check deletion state for instance %s — treating as cancelled', instance_id)
        return True


def _namespace_has_other_instances(wl_ns: str, exclude_instance_id: int, exclude_cluster_id: int = None) -> bool:
    """True if another active ServeIt instance shares the same workload namespace.

    Rows that are already being deleted, are in error, or have exhausted their
    delete attempts do not block sibling cleanup; only live instances count."""
    if not wl_ns:
        return True
    try:
        with get_db() as conn:
            row = conn.execute(
                """SELECT 1 FROM instances
                   WHERE workload_namespace = ?
                     AND id != ?
                     AND (? IS NULL OR cluster_id = ?)
                     AND status != 'deleting'
                     AND (delete_requested IS NULL OR delete_requested = 0)
                   LIMIT 1""",
                (wl_ns, exclude_instance_id, exclude_cluster_id, exclude_cluster_id),
            ).fetchone()
    except Exception:
        return True
    return row is not None


def _is_namespace_notfound(result, namespace: str) -> bool:
    text = ((result.stdout or '') + (result.stderr or '')).lower()
    wanted = re.escape((namespace or '').lower())
    return re.search(rf'namespaces??\s+["\']{wanted}["\']\s+not found', text) is not None


def _kubectl(args: list, input_data: str = None, proxy: str = None, timeout: int = 60) -> subprocess.CompletedProcess:
    instance_id = getattr(_creation_state, 'id', None)
    if instance_id is not None and not getattr(_creation_state, 'cleanup', False):
        if _cancel_requested(instance_id):
            raise _CreationCancelled(f'Instance {instance_id} creation was cancelled')
    env = None
    if proxy:
        env = os.environ.copy()
        env['HTTPS_PROXY'] = proxy
        env['https_proxy'] = proxy
        env['HTTP_PROXY'] = proxy
        env['http_proxy'] = proxy
    return subprocess.run(['kubectl'] + args, input=input_data, capture_output=True, text=True, timeout=timeout, env=env)


_is_oc_cache = {'value': None, 'ts': 0.0}

def _is_oc() -> bool:
    now = time.time()
    if _is_oc_cache['value']:
        # Positive probe valid for 5 minutes
        if now - _is_oc_cache['ts'] < 300:
            return True
    elif _is_oc_cache['value'] is not None and now - _is_oc_cache['ts'] < 30:
        # Negative probe re-checked after 30s
        return False
    try:
        r = subprocess.run(['kubectl', 'api-resources', '--api-group=route.openshift.io'],
                          capture_output=True, text=True, timeout=10)
        value = r.returncode == 0 and 'Route' in r.stdout
    except (FileNotFoundError, subprocess.TimeoutExpired):
        value = False
    _is_oc_cache['value'] = value
    _is_oc_cache['ts'] = now
    return value


def _render(template_name: str, **ctx) -> str:
    try:
        from jinja2 import Environment, FileSystemLoader
        env = Environment(loader=FileSystemLoader(str(TEMPLATES_DIR)), keep_trailing_newline=True)
        return env.get_template(template_name).render(**ctx)
    except ImportError:
        content = (TEMPLATES_DIR / template_name).read_text()
        for k, v in ctx.items():
            content = content.replace('{{ ' + k + ' }}', str(v))
        return content


def _sanitize(name: str) -> str:
    s = re.sub(r'[^a-z0-9-]', '-', name.lower())
    s = re.sub(r'-+', '-', s).strip('-')[:40].strip('-')
    return s or 'unnamed'


def default_workload_namespace(username: str, name: str) -> str:
    """Return a DNS label consistent with the Launcher wizard's suggestion."""
    return f'serveit-{_sanitize(username)}-{_sanitize(name)}'[:63].rstrip('-')


def _cluster_config(cluster: dict, management_namespace: str) -> str:
    secret = cluster.get('kubeconfig_secret')
    if not secret:
        raise RuntimeError('Remote cluster credentials are unavailable')
    result = _kubectl(['get', 'secret', secret, '-n', management_namespace,
                       '-o', 'jsonpath={.data.kubeconfig}'])
    try:
        config = base64.b64decode(result.stdout.strip(), validate=True).decode() if result.returncode == 0 else ''
    except (ValueError, UnicodeError):
        config = ''
    if not config:
        raise RuntimeError('Cannot read the remote cluster credential Secret')
    return config


def _remote_kubectl(config: str, args: list, proxy: str = None, input_data: str = None, timeout: int = 60):
    import tempfile
    with tempfile.NamedTemporaryFile(mode='w', suffix='.kubeconfig') as tmp:
        tmp.write(config)
        tmp.flush()
        return _kubectl(['--kubeconfig', tmp.name] + args, input_data=input_data, proxy=proxy, timeout=timeout)


def _instance_resource_name(username: str, name: str, cluster_name: str, namespace: str) -> str:
    """Fit OpenShift's generated <route>-<namespace> DNS label in 63 bytes."""
    import hashlib
    full = _sanitize(f'{username}-{name}-{cluster_name}')
    budget = 63 - len(namespace) - len('serveit--ui-')
    if budget < 9:
        raise ValueError('Launcher namespace is too long for an instance route')
    if len(full) <= budget:
        return full
    suffix = hashlib.sha256(f'{username}\0{name}\0{cluster_name}'.encode()).hexdigest()[:8]
    return full[:budget - 9].rstrip('-') + '-' + suffix


def _validate_remote_origin(value: str, kind: str = 'cluster') -> str:
    """Reject local/metadata targets and URL credentials before network access.

    Private cluster addresses are allowed. Egress policy is still required to
    constrain DNS rebinding and the set of reachable internal services.
    """
    import ipaddress
    import socket
    from urllib.parse import urlsplit
    try:
        parsed = urlsplit(value or '')
        port = parsed.port
        host = (parsed.hostname or '').lower().rstrip('.')
    except ValueError as exc:
        raise ValueError(f'Invalid {kind} URL') from exc
    schemes = ('https',) if kind == 'cluster' else ('http', 'https')
    if (parsed.scheme not in schemes or not host or parsed.username or parsed.password
            or parsed.path not in ('', '/') or parsed.query or parsed.fragment
            or host == 'localhost' or host.endswith('.localhost')
            or host == 'metadata.google.internal'):
        raise ValueError(f'Invalid {kind} URL')
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if address and (address.is_loopback or address.is_link_local or address.is_unspecified or address.is_multicast):
        raise ValueError(f'Invalid {kind} URL')
    if address is None:
        try:
            addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except socket.gaierror:
            addresses = []  # preserve the existing DNS fallback for remote clusters
        for item in addresses:
            try:
                resolved = ipaddress.ip_address(item[4][0].split('%', 1)[0])
            except ValueError as exc:
                raise ValueError(f'Invalid {kind} URL') from exc
            if resolved.is_loopback or resolved.is_link_local or resolved.is_unspecified or resolved.is_multicast:
                raise ValueError(f'Invalid {kind} URL')
    return value.rstrip('/')


def _minify_kubeconfig(kc: dict) -> dict:
    """Keep only the selected connection and credentials after authentication."""
    import copy
    current = kc.get('current-context')
    contexts = [x for x in kc.get('contexts', []) if x.get('name') == current]
    if len(contexts) != 1:
        raise ValueError('Kubeconfig must have one selected context')
    context = contexts[0].get('context') or {}
    clusters = [x for x in kc.get('clusters', []) if x.get('name') == context.get('cluster')]
    users = [x for x in kc.get('users', []) if x.get('name') == context.get('user')]
    if len(clusters) != 1 or len(users) != 1:
        raise ValueError('Kubeconfig selected context is incomplete')
    cluster = clusters[0].get('cluster') or {}
    user = users[0].get('user') or {}
    if cluster.get('insecure-skip-tls-verify') and os.environ.get('SERVEIT_ALLOW_INSECURE_CLUSTER_TLS', '').lower() != 'true':
        raise ValueError('Remote cluster TLS verification is required')
    if set(user) not in ({'token'}, {'client-certificate-data', 'client-key-data'}):
        raise ValueError('Kubeconfig must contain one embedded token or client certificate')
    return {'apiVersion': 'v1', 'kind': 'Config', 'current-context': current,
            'clusters': copy.deepcopy(clusters), 'contexts': copy.deepcopy(contexts), 'users': copy.deepcopy(users)}


def _password_login_kubeconfig(server: str, username: str, password: str,
                               ca_certificate: str = None, proxy: str = None,
                               insecure_tls: bool = False) -> str:
    """Exchange OpenShift credentials for an OAuth token without storing a password."""
    import tempfile
    import yaml
    from urllib.parse import urlparse

    _validate_remote_origin(server, 'cluster')
    if proxy:
        _validate_remote_origin(proxy, 'proxy')
    parsed = urlparse(server or '')
    if parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password or parsed.path not in ('', '/') or parsed.query or parsed.fragment:
        raise ValueError('OpenShift API URL must be an HTTPS origin without credentials or a path')
    if not username or not password or any(c in username for c in '\r\n') or any(c in password for c in '\r\n'):
        raise ValueError('Cluster username and password are required')
    if ca_certificate and insecure_tls:
        raise ValueError('Choose a CA certificate or insecure TLS, not both')
    if insecure_tls and os.environ.get('SERVEIT_ALLOW_INSECURE_CLUSTER_TLS', '').lower() != 'true':
        raise ValueError('Remote cluster TLS verification is required')

    # --password would expose the password in process arguments. oc reads an
    # interactive password from stdin when -u is specified without -p.
    with tempfile.TemporaryDirectory(prefix='serveit-oc-login-') as tmpdir:
        path = os.path.join(tmpdir, 'config')
        ca_path = os.path.join(tmpdir, 'ca.crt')
        cmd = ['oc', 'login', server.rstrip('/'), '--username', username,
               '--kubeconfig', path, '--request-timeout=20s']
        if ca_certificate:
            with open(ca_path, 'w') as ca_file:
                ca_file.write(ca_certificate)
            cmd.extend(['--certificate-authority', ca_path])
        if insecure_tls:
            cmd.append('--insecure-skip-tls-verify=true')
        env = os.environ.copy()
        if proxy:
            env['HTTPS_PROXY'] = proxy
            env['https_proxy'] = proxy
            env['HTTP_PROXY'] = proxy
            env['http_proxy'] = proxy
        try:
            login = subprocess.run(cmd, input=password + '\n', text=True, capture_output=True,
                                   timeout=40, env=env)
        except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
            raise RuntimeError('OpenShift login failed or timed out') from exc
        if login.returncode:
            raise RuntimeError('OpenShift login failed; check the API URL, credentials and TLS settings')
        view = subprocess.run(['oc', '--kubeconfig', path, 'config', 'view', '--raw', '--flatten', '--minify', '-o', 'json'],
                              text=True, capture_output=True, timeout=20, env=env)
        if view.returncode:
            raise RuntimeError('Unable to retrieve the authenticated cluster configuration')
        try:
            config = json.loads(view.stdout)
            users = config.get('users') or []
            if len(users) != 1 or not users[0].get('user', {}).get('token'):
                raise ValueError('No OAuth token returned')
            users[0]['user'] = {'token': users[0]['user']['token']}
            for cluster in config.get('clusters', []):
                entry = cluster.get('cluster', {})
                if ca_certificate:
                    entry['certificate-authority-data'] = base64.b64encode(ca_certificate.encode()).decode()
                    entry.pop('certificate-authority', None)
            return yaml.safe_dump(config)
        except (ValueError, TypeError, KeyError) as exc:
            raise RuntimeError('OpenShift login did not return a usable token') from exc


def _validate_kubeconfig(kubeconfig_data: str, proxy: str = None, api_server_ip: str = None,
                         allow_insecure_rewrite: bool = False, target_server: str = None) -> tuple:
    """Validate kubeconfig connectivity and return (cluster_url, cleaned_kubeconfig).

    Uses the kubeconfig's selected context when present, preserving its cluster,
    credentials and namespace. If none is selected, the first remote context is
    used. The launcher's own cluster must use the local cluster option.
    """
    import yaml
    try:
        kc = yaml.safe_load(kubeconfig_data)
    except Exception:
        kc = None
    if not isinstance(kc, dict):
        raise ValueError('Invalid kubeconfig')
    for user in kc.get('users') or []:
        auth = user.get('user', {}) if isinstance(user, dict) else {}
        if any(key in auth for key in ('exec', 'auth-provider', 'tokenFile', 'client-certificate', 'client-key')):
            raise ValueError('Kubeconfig external credential plugins and local credential files are not supported')
    for cluster in kc.get('clusters') or []:
        entry = cluster.get('cluster', {}) if isinstance(cluster, dict) else {}
        if entry.get('certificate-authority'):
            raise ValueError('Kubeconfig CA must be embedded as certificate-authority-data')
        _validate_remote_origin(entry.get('server'), 'cluster')
        if entry.get('proxy-url'):
            _validate_remote_origin(entry['proxy-url'], 'proxy')
    if proxy:
        _validate_remote_origin(proxy, 'proxy')
    for user in kc.get('users') or []:
        auth = user.get('user', {}) if isinstance(user, dict) else {}
        if auth.get('username') or auth.get('password'):
            raise ValueError('Kubeconfig must use a token or embedded client certificate, not a stored password')

    # Detect the launcher's own cluster URL to exclude it
    local_server = None
    try:
        r = subprocess.run(['kubectl', 'cluster-info'], capture_output=True, text=True, timeout=10)
        if r.returncode == 0:
            for line in r.stdout.split('\n'):
                if 'is running at' in line:
                    local_server = line.split('is running at')[-1].strip().split()[0]
                    # Strip ANSI color codes
                    import re
                    local_server = re.sub(r'\x1b\[[0-9;]*m', '', local_server).strip()
                    break
    except Exception:
        pass

    target = None

    if kc:
        current = kc.get('current-context')
        selected = None
        if current:
            selected = next((ctx for ctx in kc.get('contexts', []) if ctx.get('name') == current), None)
            if not selected:
                raise ValueError('Kubeconfig current context was not found')
            cluster_name = selected.get('context', {}).get('cluster')
            selected_cluster = next((cl for cl in kc.get('clusters', []) if cl.get('name') == cluster_name), None)
            selected_server = (selected_cluster or {}).get('cluster', {}).get('server', '')
            if not selected_server:
                raise ValueError('Kubeconfig current context has no cluster server')
            if target_server and selected_server.rstrip('/') != target_server.rstrip('/'):
                raise ValueError('Authenticated kubeconfig points to a different cluster')
            if local_server and selected_server.rstrip('/') == local_server.rstrip('/'):
                raise ValueError('Use the local cluster option for the launcher cluster')
        if target_server and selected is None:
            raise ValueError('Authenticated kubeconfig has no current context')
        # Build a map of cluster name → server URL
        cluster_servers = {}
        for cl in kc.get('clusters', []):
            cluster_servers[cl.get('name', '')] = cl.get('cluster', {}).get('server', '')

        # Respect an explicit selection; only search when none is configured.
        contexts = [selected] if selected else kc.get('contexts', [])
        for ctx in contexts:
            ctx_cluster = ctx.get('context', {}).get('cluster', '')
            server = cluster_servers.get(ctx_cluster, '')
            if not server:
                continue
            # Skip if it's the launcher's own cluster
            if local_server and server.rstrip('/') == local_server.rstrip('/'):
                continue
            # Found a remote cluster context
            kc['current-context'] = ctx.get('name')
            target = server
            kubeconfig_data = yaml.dump(kc, default_flow_style=False)
            break

    if not target:
        target = 'remote'

    import tempfile

    def _try_connect(kc_data, env=None):
        with tempfile.NamedTemporaryFile(mode='w', suffix='.kubeconfig', delete=False) as tmp:
            tmp.write(kc_data)
            tmp_path = tmp.name
        try:
            return subprocess.run(
                # cluster-info lists kube-system Services, which normal users
                # need not access. whoami performs an authenticated self-review.
                ['kubectl', '--kubeconfig', tmp_path, 'auth', 'whoami'],
                capture_output=True, text=True, timeout=15, env=env
            )
        finally:
            os.unlink(tmp_path)

    env = None
    if proxy:
        env = os.environ.copy()
        env['HTTPS_PROXY'] = proxy
        env['https_proxy'] = proxy

    if api_server_ip:
        rewritten = _rewrite_kubeconfig_ip(kubeconfig_data, api_server_ip)
        if rewritten:
            kubeconfig_data = rewritten

    try:
        r = _try_connect(kubeconfig_data, env)
    except subprocess.TimeoutExpired:
        raise RuntimeError(
            f"Connection to {target} timed out. "
            f"Verify the cluster is reachable from this network."
            f"{' Try adding an HTTPS proxy.' if not proxy else ''}")

    if r.returncode != 0 and 'lookup' in r.stderr.lower():
        rewritten = _rewrite_kubeconfig_dns(kubeconfig_data)
        if rewritten:
            try:
                r2 = _try_connect(rewritten, env)
                if r2.returncode == 0:
                    kubeconfig_data = rewritten
                    r = r2
            except subprocess.TimeoutExpired:
                pass

    if r.returncode != 0:
        is_dns = 'lookup' in r.stderr.lower()
        hint = (" The API hostname doesn't resolve from this network."
                " Add the API server IP in the cluster settings." if is_dns else "")
        raise RuntimeError(
            f"Cannot connect to cluster {target}.{hint}\n"
            f"Error: {r.stderr.strip()[:200]}")

    try:
        kubeconfig_data = yaml.safe_dump(_minify_kubeconfig(yaml.safe_load(kubeconfig_data)), sort_keys=False)
    except yaml.YAMLError as exc:
        raise ValueError('Invalid kubeconfig') from exc
    return target, kubeconfig_data


def _rewrite_kubeconfig_ip(kubeconfig_data: str, ip: str) -> str:
    """Connect to an IP while preserving hostname and CA verification."""
    import ipaddress
    import yaml
    from urllib.parse import urlparse
    try:
        kc = yaml.safe_load(kubeconfig_data)
    except Exception:
        return None
    ip = str(ipaddress.ip_address(ip))
    address_obj = ipaddress.ip_address(ip)
    if address_obj.is_loopback or address_obj.is_link_local or address_obj.is_unspecified or address_obj.is_multicast:
        raise ValueError('Invalid cluster API IP')
    address = f'[{ip}]' if ':' in ip else ip
    for cl in kc.get('clusters', []):
        server = cl.get('cluster', {}).get('server', '')
        if not server:
            continue
        parsed = urlparse(server)
        port = parsed.port or 6443
        cl['cluster']['server'] = f"https://{address}:{port}"
        cl['cluster']['tls-server-name'] = parsed.hostname
    return yaml.dump(kc, default_flow_style=False)


def _rewrite_kubeconfig_dns(kubeconfig_data: str) -> str:
    """Rewrite kubeconfig hostnames to IPs when DNS doesn't resolve.

    Extracts the API server hostname, resolves it to an IP using
    alternative methods (system resolver, dig with external DNS),
    and rewrites the kubeconfig while preserving hostname verification.
    """
    import ipaddress
    import yaml, socket
    from urllib.parse import urlparse

    try:
        kc = yaml.safe_load(kubeconfig_data)
    except Exception:
        return None

    changed = False
    for cl in kc.get('clusters', []):
        server = cl.get('cluster', {}).get('server', '')
        if not server:
            continue
        parsed = urlparse(server)
        hostname = parsed.hostname
        if not hostname:
            continue

        ip = None
        try:
            ip = socket.gethostbyname(hostname)
        except socket.gaierror:
            for cmd in [
                ['dig', '+short', hostname],
                ['dig', '+short', hostname, '@8.8.8.8'],
                ['nslookup', hostname, '8.8.8.8'],
            ]:
                try:
                    r = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
                    if r.returncode == 0:
                        for line in r.stdout.strip().split('\n'):
                            line = line.strip()
                            if line and line[0].isdigit() and '.' in line:
                                ip = line.split()[-1]
                                break
                    if ip:
                        break
                except Exception:
                    continue

        if ip and ip != hostname:
            try:
                address = ipaddress.ip_address(ip)
                if address.is_loopback or address.is_link_local or address.is_unspecified or address.is_multicast:
                    raise ValueError
            except ValueError as exc:
                raise ValueError('Invalid resolved cluster API IP') from exc
            cl['cluster']['server'] = f"https://{address}:{parsed.port or 6443}"
            cl['cluster']['tls-server-name'] = hostname
            changed = True

    if changed:
        return yaml.safe_dump(kc, default_flow_style=False)
    return None


# ── Cluster CRUD ─────────────────────────────────────────────────────────────

class NamespaceSelectionRequired(ValueError):
    def __init__(self, discovery):
        self.discovery = discovery
        names = [item['name'] for item in discovery['namespaces']]
        super().__init__('Choose a dedicated workload namespace' if names else
                         'No eligible workload namespace found; ask an administrator to provision one')


def create_cluster(owner_id: int, name: str, icon: str = '🖥️',
                   namespace: str = 'serveit',
                   kubeconfig_data: str = None,
                   storage_class: str = None,
                   proxy: str = None,
                   api_server_ip: str = None,
                   description: str = None, allow_insecure_rewrite: bool = True,
                   target_server: str = None, workload_namespace: str = None) -> Dict:
    """Create a cluster entry. If kubeconfig is provided, validates it and stores as K8s Secret."""
    target_cluster = 'local'
    kubeconfig_secret = None
    permission_report = None
    thanos_report = None
    if storage_class is not None and (not isinstance(storage_class, str) or len(storage_class) > 253
            or not re.fullmatch(r'[a-z0-9](?:[-a-z0-9.]*[a-z0-9])?', storage_class)):
        raise ValueError('Invalid storage class')
    if workload_namespace:
        if not re.fullmatch(r'[a-z0-9](?:[-a-z0-9]*[a-z0-9])?', workload_namespace) or len(workload_namespace) > 63:
            raise ValueError('Invalid workload namespace')
        if not kubeconfig_data:
            raise ValueError('A dedicated workload namespace requires remote cluster credentials')
        from launcher.cluster_permissions import reserved_namespace
        if workload_namespace == namespace or reserved_namespace(workload_namespace):
            raise ValueError('That namespace is reserved for the launcher or cluster components')

    if kubeconfig_data:
        target_cluster, kubeconfig_data = _validate_kubeconfig(kubeconfig_data, proxy=proxy, api_server_ip=api_server_ip,
                                                               allow_insecure_rewrite=allow_insecure_rewrite,
                                                               target_server=target_server)
        from launcher.cluster_permissions import require_cluster_permissions, discover_workload_namespaces, check_cluster_permissions
        if not workload_namespace:
            cluster_report = check_cluster_permissions(kubeconfig_data, proxy)
            if cluster_report['missing']:
                discovery = discover_workload_namespaces(kubeconfig_data, proxy, launcher_namespace=namespace)
                if len(discovery['namespaces']) != 1:
                    raise NamespaceSelectionRequired(discovery)
                workload_namespace = discovery['namespaces'][0]['name']
        permission_report = require_cluster_permissions(kubeconfig_data, proxy, workload_namespace)
        thanos_report = None
        if workload_namespace:
            from launcher.thanos_check import check_thanos, thanos_unreachable_error
            thanos_report = check_thanos(kubeconfig_data, proxy=proxy,
                                         workload_namespace=workload_namespace)
            if not thanos_report['reachable']:
                raise thanos_unreachable_error(thanos_report)

        # Check duplicate cluster URL
        with get_db() as conn:
            existing = conn.execute(
                'SELECT id, name FROM clusters WHERE owner_id = ? AND target_cluster = ?',
                (owner_id, target_cluster)
            ).fetchone()
            if existing:
                raise RuntimeError(f'You already have a cluster "{existing["name"]}" targeting {target_cluster}')

        with get_db() as conn:
            user_row = conn.execute('SELECT username FROM users WHERE id = ?', (owner_id,)).fetchone()
        owner_name = _sanitize(user_row['username']) if user_row else str(owner_id)
        safe = _sanitize(name)
        # Include the immutable owner id: normalized usernames and cluster names
        # can collide, and applying a colliding Secret would replace credentials.
        import secrets
        kubeconfig_secret = f"serveit-kubeconfig-{owner_id}-{owner_name[:12]}-{safe[:12]}-{secrets.token_hex(4)}"
        secret_yaml = json.dumps({
            "apiVersion": "v1", "kind": "Secret",
            "metadata": {"name": kubeconfig_secret, "namespace": namespace},
            "type": "Opaque",
            "stringData": {"kubeconfig": kubeconfig_data}
        })
        r = _kubectl(['create', '-f', '-', '-n', namespace], input_data=secret_yaml)
        if r.returncode != 0:
            raise RuntimeError(f"Failed to create kubeconfig Secret: {r.stderr}")
    else:
        # Check: only one local cluster per user
        with get_db() as conn:
            existing = conn.execute(
                "SELECT id FROM clusters WHERE owner_id = ? AND target_cluster = 'local'",
                (owner_id,)
            ).fetchone()
            if existing:
                raise RuntimeError('You already have a local cluster')

    try:
        thanos_status = thanos_checked_at = thanos_detail = None
        if thanos_report and thanos_report['reachable']:
            thanos_status = 'reachable'
            thanos_checked_at = thanos_report['checked_at']
            thanos_detail = json.dumps({'service': thanos_report['service'],
                                        'warnings': thanos_report.get('warnings') or []})

        with get_db() as conn:
            conn.execute(
                "INSERT INTO clusters (name, icon, owner_id, kubeconfig_secret, target_cluster, storage_class, proxy, description, workload_namespace, thanos_status, thanos_detail, thanos_checked_at, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (name, icon, owner_id, kubeconfig_secret, target_cluster, storage_class, proxy or None, description or None, workload_namespace, thanos_status, thanos_detail, thanos_checked_at, datetime.now().isoformat())
            )
            cid = conn.execute('SELECT last_insert_rowid()').fetchone()[0]
    except Exception:
        if kubeconfig_secret:
            _kubectl(['delete', 'secret', kubeconfig_secret, '-n', namespace, '--ignore-not-found=true'])
        raise

    return {'id': cid, 'name': name, 'icon': icon, 'target_cluster': target_cluster,
            'workload_namespace': workload_namespace,
            'permission_check': permission_report,
            'thanos': thanos_report}


def delete_cluster(cluster_id: int, owner_id: int, is_admin: bool = False, namespace: str = 'serveit') -> bool:
    with get_db() as conn:
        if is_admin:
            row = conn.execute(
                'SELECT * FROM clusters WHERE id = ?', (cluster_id,)
            ).fetchone()
        else:
            row = conn.execute(
                'SELECT * FROM clusters WHERE id = ? AND owner_id = ?',
                (cluster_id, owner_id)
            ).fetchone()
        if not row:
            return False
        row = dict(row)
        instances = conn.execute(
            'SELECT id, status FROM instances WHERE cluster_id = ?',
            (cluster_id,)
        ).fetchall()

    # Delete instances — the async threads handle k8s cleanup, but we need
    # the DB rows gone before deleting the cluster (foreign key constraint)
    for inst in instances:
        if inst['status'] != 'deleting':
            delete_instance(inst['id'], row['owner_id'])

    # Wait for instance rows to be deleted (async threads do DB cleanup in finally block)
    for _ in range(60):
        with get_db() as conn:
            remaining = conn.execute(
                'SELECT COUNT(*) as cnt FROM instances WHERE cluster_id = ?', (cluster_id,)
            ).fetchone()['cnt']
        if remaining == 0:
            break
        time.sleep(1)
    if remaining:
        raise RuntimeError('Instance cleanup has not completed; cluster and credentials retained')

    # Do not delete a credential still shared by another cluster or instance.
    for secret in {row.get('kubeconfig_secret'), row.get('scan_kubeconfig_secret')} - {None, ''}:
        with get_db() as conn:
            used_by_cluster = conn.execute('''SELECT 1 FROM clusters WHERE id != ? AND
                (kubeconfig_secret = ? OR scan_kubeconfig_secret = ?)''', (cluster_id, secret, secret)).fetchone()
            used_by_instance = conn.execute('SELECT 1 FROM instances WHERE kubeconfig_secret = ?', (secret,)).fetchone()
        if not used_by_cluster and not used_by_instance:
            result = _kubectl(['delete', 'secret', secret, '-n', namespace, '--ignore-not-found=true'])
            if result.returncode:
                raise RuntimeError('Failed to delete cluster credential Secret')

    with get_db() as conn:
        conn.execute('DELETE FROM clusters WHERE id = ?', (cluster_id,))
    return True


def list_clusters(owner_id: int) -> List[Dict]:
    with get_db() as conn:
        rows = conn.execute('''
            SELECT c.*,
                   COUNT(DISTINCT CASE WHEN i.owner_id = ? OR ia.user_id IS NOT NULL THEN i.id END) as instance_count,
                   CASE WHEN c.owner_id = ? THEN 1 ELSE 0 END as is_cluster_owner
            FROM clusters c
            LEFT JOIN instances i ON c.id = i.cluster_id
            LEFT JOIN instance_access ia ON i.id = ia.instance_id AND ia.user_id = ?
            WHERE c.owner_id = ?
               OR c.id IN (
                   SELECT i2.cluster_id FROM instances i2
                   JOIN instance_access ia2 ON i2.id = ia2.instance_id
                   WHERE ia2.user_id = ?
               )
            GROUP BY c.id ORDER BY c.created_at
        ''', (owner_id, owner_id, owner_id, owner_id, owner_id)).fetchall()
    return [dict(r) for r in rows]


def update_cluster(cluster_id: int, owner_id: int, name: str = None, icon: str = None, description: str = None) -> bool:
    with get_db() as conn:
        row = conn.execute(
            'SELECT id FROM clusters WHERE id = ? AND owner_id = ?',
            (cluster_id, owner_id)
        ).fetchone()
        if not row:
            return False
        if name is not None:
            conn.execute('UPDATE clusters SET name = ? WHERE id = ?', (name, cluster_id))
        if icon is not None:
            conn.execute('UPDATE clusters SET icon = ? WHERE id = ?', (icon, cluster_id))
        if description is not None:
            conn.execute('UPDATE clusters SET description = ? WHERE id = ?', (description, cluster_id))
    return True


def reconnect_cluster(cluster_id: int, owner_id: int, namespace: str, login: dict) -> None:
    """Replace an existing remote cluster token, retaining the mounted Secret name."""
    with get_db() as conn:
        row = conn.execute('SELECT * FROM clusters WHERE id = ? AND owner_id = ?',
                           (cluster_id, owner_id)).fetchone()
    if not row:
        raise ValueError('Remote cluster not found or not owned by you')
    server = row['target_cluster']
    if server == 'local':
        raise ValueError('Local cluster does not use remote credentials')
    if not isinstance(login, dict):
        raise ValueError('OpenShift username and password are required')
    selected = row['workload_namespace'] or login.get('workload_namespace')
    if not isinstance(selected, str) or len(selected) > 63 or not re.fullmatch(r'[a-z0-9](?:[-a-z0-9]*[a-z0-9])?', selected):
        raise ValueError('Select an administrator-prepared workload namespace before reconnecting')
    from launcher.cluster_permissions import reserved_namespace
    if reserved_namespace(selected) or selected == namespace:
        raise ValueError('That namespace is reserved for the launcher or cluster components')
    if row['workload_namespace'] and login.get('workload_namespace') and login['workload_namespace'] != selected:
        raise ValueError('Reconnect namespace must match the cluster dedicated namespace')
    config = _password_login_kubeconfig(server, login.get('username'), login.get('password'),
        ca_certificate=login.get('ca_certificate') or None, proxy=row['proxy'],
        insecure_tls=login.get('insecure_tls') is True)
    _target, config = _validate_kubeconfig(config, proxy=row['proxy'], target_server=server,
        allow_insecure_rewrite=login.get('insecure_tls') is True)
    from launcher.cluster_permissions import require_cluster_permissions
    permission_report = require_cluster_permissions(config, row['proxy'], selected)
    from launcher.thanos_check import check_thanos, thanos_unreachable_error
    thanos_report = check_thanos(config, proxy=row['proxy'], workload_namespace=selected)
    if not thanos_report['reachable']:
        with get_db() as conn:
            conn.execute('UPDATE clusters SET thanos_status = ?, thanos_detail = ?, thanos_checked_at = ? WHERE id = ? AND owner_id = ?',
                         ('unreachable',
                          json.dumps({'error': thanos_report.get('error'),
                                      'warnings': thanos_report.get('warnings') or []}),
                          thanos_report['checked_at'], cluster_id, owner_id))
        raise thanos_unreachable_error(thanos_report)
    import secrets
    secret_name = row['kubeconfig_secret'] or f'serveit-kubeconfig-{owner_id}-{secrets.token_hex(8)}'
    secret = json.dumps({'apiVersion': 'v1', 'kind': 'Secret',
        'metadata': {'name': secret_name, 'namespace': namespace},
        'type': 'Opaque', 'stringData': {'kubeconfig': config}})
    result = _kubectl(['apply', '-f', '-', '-n', namespace], input_data=secret)
    if result.returncode:
        raise RuntimeError('Failed to update cluster credential Secret')
    with get_db() as conn:
        conn.execute('UPDATE clusters SET kubeconfig_secret = ?, workload_namespace = ?, scan_data = NULL, scanned_at = NULL, thanos_status = ?, thanos_detail = ?, thanos_checked_at = ? WHERE id = ? AND owner_id = ?',
                     (secret_name, selected, 'reachable',
                      json.dumps({'service': thanos_report['service'],
                                  'warnings': thanos_report.get('warnings') or []}),
                      thanos_report['checked_at'],
                      cluster_id, owner_id))
    return permission_report


def _seed_instance_user(deployment_name: str, namespace: str, username: str, password_hash: str):
    """Seed user credentials into instance DB. Retries until pod is Running and exec succeeds."""
    import base64

    b64user = base64.b64encode(username.encode()).decode()
    b64hash = base64.b64encode(password_hash.encode()).decode()
    seed_script = (
        "import sqlite3,os,base64;"
        f"u=base64.b64decode('{b64user}').decode();"
        f"h=base64.b64decode('{b64hash}').decode();"
        "db=os.environ.get('DB_PATH','/mnt/storage/serveit.db');"
        "c=sqlite3.connect(db);"
        "c.execute('CREATE TABLE IF NOT EXISTS users (id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT UNIQUE NOT NULL, password_hash TEXT NOT NULL, created_at TEXT NOT NULL)');"
        "c.execute('INSERT OR IGNORE INTO users (username, password_hash, created_at) VALUES (?, ?, datetime(\"now\"))',(u,h));"
        "c.commit();c.close()"
    )

    for attempt in range(90):
        r = _kubectl(['get', 'pod', '-l', f'app={deployment_name}', '-n', namespace,
                      '-o', 'jsonpath={.items[0].status.phase}'])
        if r.stdout.strip() != 'Running':
            time.sleep(3)
            continue

        # Wait for server to be ready (port 5000) before seeding
        r = _kubectl(['exec', '-n', namespace, f'deploy/{deployment_name}', '--',
                      'python3', '-c',
                      "import socket;s=socket.socket();s.settimeout(1);s.connect(('127.0.0.1',5000));s.close()"])
        if r.returncode != 0:
            time.sleep(3)
            continue

        r = _kubectl(['exec', '-n', namespace, f'deploy/{deployment_name}', '--',
                      'python3', '-c', seed_script])
        if r.returncode == 0:
            return
        time.sleep(2)


# ── User Management (admin) ──────────────────────────────────────────────────

def list_users() -> List[Dict]:
    with get_db() as conn:
        rows = conn.execute('''
            SELECT u.id, u.username, u.is_admin, u.created_at,
                   COUNT(DISTINCT c.id) as cluster_count,
                   COUNT(DISTINCT i.id) as instance_count,
                   COUNT(DISTINCT ia.instance_id) as assigned_count
            FROM users u
            LEFT JOIN clusters c ON u.id = c.owner_id
            LEFT JOIN instances i ON u.id = i.owner_id
            LEFT JOIN instance_access ia ON u.id = ia.user_id
            GROUP BY u.id ORDER BY u.created_at
        ''').fetchall()
    return [dict(r) for r in rows]


def delete_user(user_id: int, namespace: str = 'serveit') -> bool:
    with get_db() as conn:
        row = conn.execute('SELECT id, is_admin FROM users WHERE id = ?', (user_id,)).fetchone()
        if not row:
            return False
        if row['is_admin']:
            return False
        clusters = conn.execute('SELECT id FROM clusters WHERE owner_id = ?', (user_id,)).fetchall()

    for c in clusters:
        delete_cluster(c['id'], user_id, namespace=namespace)

    with get_db() as conn:
        conn.execute('DELETE FROM users WHERE id = ?', (user_id,))
    return True


# ── Instance Access (assignment) ─────────────────────────────────────────────

def list_instance_users(instance_id: int) -> List[Dict]:
    with get_db() as conn:
        rows = conn.execute('''
            SELECT u.id, u.username, ia.granted_at
            FROM instance_access ia
            JOIN users u ON ia.user_id = u.id
            WHERE ia.instance_id = ?
            ORDER BY ia.granted_at
        ''', (instance_id,)).fetchall()
    return [dict(r) for r in rows]


def assign_instance_user(instance_id: int, user_id: int, granted_by: int) -> bool:
    with _instances_cache_lock:
        with get_db() as conn:
            inst = conn.execute('SELECT owner_id FROM instances WHERE id = ?', (instance_id,)).fetchone()
            if not inst or inst['owner_id'] == user_id:
                return False
            try:
                conn.execute(
                    'INSERT INTO instance_access (user_id, instance_id, granted_at, granted_by) VALUES (?, ?, ?, ?)',
                    (user_id, instance_id, datetime.now().isoformat(), granted_by)
                )
            except Exception:
                return False
        _invalidate_user_instances_cache_locked(user_id)
    return True


def revoke_instance_user(instance_id: int, user_id: int) -> bool:
    with _instances_cache_lock:
        with get_db() as conn:
            cursor = conn.execute(
                'DELETE FROM instance_access WHERE user_id = ? AND instance_id = ?',
                (user_id, instance_id)
            )
            changed = cursor.rowcount > 0
            if changed:
                conn.execute('DELETE FROM instance_sessions WHERE user_id = ? AND instance_id = ?', (user_id, instance_id))
        if changed:
            _invalidate_user_instances_cache_locked(user_id)
    return changed


def get_user_assigned_instances(user_id: int) -> List[Dict]:
    with get_db() as conn:
        rows = conn.execute('''
            SELECT i.id, i.name, i.display_name, i.status,
                   c.name as cluster_name, c.icon as cluster_icon,
                   u.username as owner_name, ia.granted_at
            FROM instance_access ia
            JOIN instances i ON ia.instance_id = i.id
            JOIN clusters c ON i.cluster_id = c.id
            JOIN users u ON i.owner_id = u.id
            WHERE ia.user_id = ?
            ORDER BY ia.granted_at DESC
        ''', (user_id,)).fetchall()
    return [dict(r) for r in rows]


# ── Instance CRUD ───────────────────────────────────────────────────────────

def _instance_secret_exists(instance: dict, timeout: int = 10) -> bool:
    """Existence check only — used for status displays; never reads material."""
    name = instance.get('deployment_name')
    namespace = instance.get('namespace')
    if not name or not namespace:
        return False
    args = ['get', 'secret', f'{name}-auth', '-n', namespace, '-o', 'name']
    result = _kubectl(args, timeout=timeout)
    return result.returncode == 0 and result.stdout.strip().startswith('secret/')


def _instance_token(instance: dict, scope: str = 'token', timeout: int = 60) -> str:
    """Read the instance credential from its Secret; support legacy records."""
    name = instance.get('deployment_name')
    namespace = instance.get('namespace')
    if name and namespace:
        args = ['get', 'secret', f'{name}-auth', '-n', namespace, '-o', f'jsonpath={{.data.{scope}}}']
        result = _kubectl(args, timeout=timeout)
        if result.returncode == 0 and result.stdout.strip():
            try:
                return base64.b64decode(result.stdout.strip(), validate=True).decode()
            except (ValueError, UnicodeError):
                raise RuntimeError('Invalid instance authentication Secret')
    return (instance.get('auto_login_token') or '') if scope == 'token' else ''


def _backup_auth_headers(instance: dict) -> dict:
    """Authenticate launcher backup calls using the existing instance token."""
    token = _instance_token(instance, 'backup') or _instance_token(instance)
    return {'Authorization': f'Bearer {token}'} if token else {}


def _finish_inflight_delete(instance_id: int, owner_id: int) -> bool:
    """Complete a pending delete instead of racing it back to running."""
    with get_db() as conn:
        row = conn.execute('SELECT * FROM instances WHERE id = ? AND delete_requested = ?',
                           (instance_id, 1)).fetchone()
    if not row:
        return False
    row = dict(row)
    with get_db() as conn:
        users = [entry['user_id'] for entry in conn.execute(
            'SELECT user_id FROM instance_access WHERE instance_id = ?', (instance_id,)).fetchall()]
    row['_affected_users'] = list({owner_id, *users})
    if instance_id in _deletion_inflight:
        # A worker is deleting; wait for it rather than redoing the work.
        return True
    return _start_delete_worker(row, bool(row.get('delete_backup_requested', 1)))


def _create_target_instance(owner_id, username, name, cluster_id, management_namespace,
                            image, prepared, preset_gpus, preset_nodes, storage_size,
                            storage_class_override):
    """Reserve an instance and create only its own resources on the remote cluster."""
    import secrets
    cluster, config = prepared['cluster'], prepared['kubeconfig']
    ns, proxy = prepared['workload_namespace'], cluster.get('proxy')
    safe_name = _instance_resource_name(username, name, cluster['name'], management_namespace)
    deployment = 'serveit-' + safe_name
    pvc, service = deployment + '-storage', deployment + '-ui'
    with get_db() as conn:
        conn.execute('BEGIN IMMEDIATE')
        if conn.execute('''SELECT 1 FROM instances i JOIN clusters c ON c.id=i.cluster_id
                           WHERE c.target_cluster=? AND i.workload_namespace=?''',
                        (cluster['target_cluster'], ns)).fetchone():
            raise ValueError('The dedicated workload namespace is already assigned to an instance')
        conn.execute('''INSERT INTO instances (name,owner_id,cluster_id,display_name,status,namespace,
            workload_namespace,deployment_name,pvc_name,service_name,kubeconfig_secret,target_cluster,
            preset_gpus,preset_nodes,storage_class,storage_size,created_at,preprovisioned_namespace,hosted_on)
            VALUES (?,?,?,?, 'creating',?,?,?,?,?,?,?,?,?,?,?,?,1,'target')''',
            (safe_name, owner_id, cluster_id, name, management_namespace, ns, deployment, pvc, service,
             cluster['kubeconfig_secret'], cluster['target_cluster'], preset_gpus,
             ','.join(preset_nodes) if preset_nodes else None, storage_class_override or cluster.get('storage_class') or '',
             f'{storage_size or 5}Gi', datetime.now().isoformat()))
        instance_id = conn.execute('SELECT last_insert_rowid()').fetchone()[0]

    created_namespace = False
    _creation_state.id = instance_id
    _creation_state.cleanup = False
    created = []
    mirror_created = False
    def remote(args, data=None):
        return _remote_kubectl(config, args, proxy, input_data=data)
    def create_resource(kind, resource_name, payload):
        result = remote(['create', '-f', '-', '-n', ns], payload)
        if result.returncode:
            raise RuntimeError(f'Failed to create target {kind}: {result.stderr[:500]}')
        created.append((kind, resource_name))
    try:
        namespace_result = remote(['get', 'namespace', ns, '-o', 'name', '--ignore-not-found=true'])
        if namespace_result.returncode:
            raise RuntimeError('Cannot inspect target namespace')
        if not namespace_result.stdout.strip():
            if cluster.get('workload_namespace'):
                raise RuntimeError('The pre-provisioned workload namespace is unavailable')
            payload = json.dumps({'apiVersion':'v1','kind':'Namespace','metadata':{'name':ns,
                                  'labels':{'serveit.io/managed':'true'}}})
            result = remote(['create', '-f', '-'], payload)
            if result.returncode:
                raise RuntimeError('Failed to create target namespace')
            created_namespace = True
            with get_db() as conn:
                conn.execute('UPDATE instances SET preprovisioned_namespace=0 WHERE id=?', (instance_id,))

        auth = {'token':secrets.token_urlsafe(32), 'backup':secrets.token_urlsafe(32), 'mcp':secrets.token_urlsafe(32)}
        mirror_meta = {
            'name': deployment + '-auth',
            'namespace': management_namespace,
            'labels': {
                'app.kubernetes.io/part-of': 'serveit-launcher',
                'serveit.io/mirror-of': safe_name,
                'serveit.io/cluster': _sanitize(str(cluster['name'])),
                'serveit.io/owner': str(owner_id),
                'serveit.io/workload-namespace': ns,
            },
        }
        # Adopt an existing mirror only when it belongs to this owner and this
        # same dedicated workload namespace; otherwise refuse.
        existing = _kubectl(['get', 'secret', deployment + '-auth', '-n', management_namespace,
                             '-o', 'jsonpath={.metadata.labels.serveit\\.io/owner}:{.metadata.labels.serveit\\.io/workload-namespace}'])
        if existing.returncode == 0:
            marker = existing.stdout.strip()
            if marker == f'{owner_id}:{ns}':
                # Ours (same owner + dedicated namespace) — replace with fresh tokens.
                _kubectl(['delete', 'secret', deployment + '-auth', '-n', management_namespace,
                          '--ignore-not-found=true'])
            else:
                # Unlabeled or foreign mirror — fail closed rather than overwrite or brick it.
                raise RuntimeError('An instance authentication Secret with this name is already in use')
        token_secret = {'apiVersion':'v1','kind':'Secret','type':'Opaque',
                        'metadata':{'name':deployment+'-auth','namespace':ns,
                                    'labels':{'serveit.io/mirror-of': safe_name,
                                              'serveit.io/workload-namespace': ns,
                                              'serveit.io/owner': str(owner_id),
                                              'serveit.io/instance': safe_name}},
                        'stringData':auth}
        # Fence adoption of the in-namespace auth secret: only ours (same
        # dedicated namespace + owner) may be replaced after a failed create.
        existing_auth = _remote_kubectl(config, ['get', 'secret', deployment + '-auth', '-n', ns,
                                                 '-o', 'jsonpath={.metadata.labels.serveit\\.io/owner}:{.metadata.labels.serveit\\.io/workload-namespace}'],
                                        proxy)
        if existing_auth.returncode == 0 and existing_auth.stdout.strip():
            marker = existing_auth.stdout.strip()
            owner_field, ns_field = (marker.split(':', 1) + ['', ''])[:2] if ':' in marker else ('', marker)
            if owner_field == str(owner_id) and ns_field == ns:
                remote(['delete', 'secret', deployment + '-auth', '-n', ns, '--ignore-not-found=true'])
            else:
                raise RuntimeError('An authentication Secret already exists for this instance')
        mirror = dict(token_secret, metadata=dict(mirror_meta))
        mirror_created = False
        mirror_input = json.dumps(mirror)
        result = _kubectl(['create','-f','-','-n',management_namespace], input_data=mirror_input)
        if result.returncode:
            raise RuntimeError(f'Failed to create instance authentication Secret: {result.stderr[:200]}')
        mirror_created = True
        create_resource('serviceaccount', deployment, json.dumps({'apiVersion':'v1','kind':'ServiceAccount',
                        'metadata':{'name':deployment,'namespace':ns}}))
        create_resource('secret', deployment+'-auth', json.dumps(token_secret))
        create_resource('secret', deployment+'-kubeconfig', json.dumps({'apiVersion':'v1','kind':'Secret',
                        'metadata':{'name':deployment+'-kubeconfig','namespace':ns},'type':'Opaque',
                        'stringData':{'kubeconfig':config}}))
        sc = storage_class_override or cluster.get('storage_class') or ''
        create_resource('pvc', pvc, _render('pvc.yaml.j2', pvc_name=pvc, namespace=ns,
                        storage_size=f'{storage_size or 5}Gi', storage_class=sc, access_mode='ReadWriteOnce'))
        git_commit = os.environ.get('GIT_COMMIT', '')
        # An instance image must carry the same proxy protocol as the Launcher.
        # Operators may pin it separately for staged deployments.
        git_commit = os.environ.get('SERVEIT_INSTANCE_GIT_COMMIT', git_commit)
        if git_commit and not re.fullmatch(r'[0-9a-f]{40}', git_commit):
            raise ValueError('Invalid pinned Git commit')
        image = os.environ.get('SERVEIT_INSTANCE_IMAGE', image)
        if preset_nodes:
            _nr = re.compile(r'^[a-z0-9](?:[-a-z0-9]*[a-z0-9])?$')
            for _n in preset_nodes:
                if not isinstance(_n, str) or not _n or len(_n) > 63 or not _nr.fullmatch(_n):
                    raise ValueError(f'Invalid node name: {_n!r}')
        deploy = _render('instance-deployment.yaml.j2', name=deployment, namespace=ns, image=image,
            pvc_name=pvc, workload_namespace=ns, preprovisioned_namespace=not created_namespace,
            launcher_session_url='', instance_id=instance_id, dev_mode='false', force_nad='false',
            auth_disabled='false', kubeconfig_secret=deployment+'-kubeconfig', has_kubeconfig='true',
            scan_kubeconfig_secret='', service_account=deployment, preset_gpus=preset_gpus or '',
            preset_nodes=','.join(preset_nodes) if preset_nodes else '', auto_login_token=auth['token'],
            git_branch=os.environ.get('GIT_BRANCH','main'), git_commit=git_commit,
            trusted_ca_configmap='', https_proxy=proxy or '', target_only=True)
        create_resource('deployment', deployment, deploy)
        create_resource('service', service, _render('service.yaml.j2', name=deployment, namespace=ns,
                                                       is_openshift=False, target_only=True))
        with get_db() as conn:
            conn.execute("UPDATE instances SET service_url = ? WHERE id = ?",
                         (f'/instances/{instance_id}/', instance_id))
        if _finish_inflight_delete(instance_id, owner_id):
            _creation_state.id = None
            _creation_state.cleanup = True
            return {'id': instance_id, 'name': name, 'deployment': deployment,
                    'service_url': '', 'target_cluster': cluster['target_cluster'], 'status': 'deleting'}
        with get_db() as conn:
            updated = conn.execute("UPDATE instances SET status='running',service_url=? WHERE id=? AND status!='deleting'",
                         (f'/instances/{instance_id}/',instance_id)).rowcount
        if not updated:
            # The delete worker may have already claimed and removed this row;
            # queue deletion of whatever this attempt created.
            _finish_inflight_delete(instance_id, owner_id)
            _creation_state.id = None
            _creation_state.cleanup = True
            return {'id': instance_id, 'name': name, 'deployment': deployment,
                    'service_url': '', 'target_cluster': cluster['target_cluster'], 'status': 'deleting'}
        _creation_state.id = None
        _invalidate_user_instances_cache(owner_id)
        return {'id':instance_id,'name':name,'deployment':deployment,'service_url':f'/instances/{instance_id}/',
                'target_cluster':cluster['target_cluster'],'status':'running'}
    except Exception as exc:
        _creation_state.cleanup = True
        for kind, resource_name in reversed(created):
            remote(['delete',kind,resource_name,'-n',ns,'--ignore-not-found=true'])
        # Keep a namespace created by this attempt until explicit deletion; a
        # failed resource cleanup must never be followed by namespace deletion.
        if mirror_created:
            _kubectl(['delete','secret',deployment+'-auth','-n',management_namespace,'--ignore-not-found=true'])
        with get_db() as conn:
            conn.execute("UPDATE instances SET status='error',creation_error=? WHERE id=?", (str(exc)[:1000],instance_id))
        with get_db() as conn:
            row = conn.execute('SELECT * FROM instances WHERE id = ? AND delete_requested = ?',
                               (instance_id, 1)).fetchone()
        if row:
            row = dict(row)
            row['_affected_users'] = [owner_id]
            with get_db() as conn:
                conn.execute("UPDATE instances SET delete_backup_requested = 0 WHERE id = ?",
                             (instance_id,))
            row['delete_backup_requested'] = 0
            _start_delete_worker(row, False)
        _invalidate_user_instances_cache(owner_id)
        raise


def prepare_instance_namespace(owner_id: int, cluster_id: int, namespace: str,
                               requested_namespace: str = None) -> dict:
    """Validate the selected namespace and review the current remote credentials."""
    if not cluster_id:
        raise ValueError('A cluster and dedicated workload namespace are required')
    with get_db() as conn:
        cluster = conn.execute('SELECT * FROM clusters WHERE id = ? AND owner_id = ?', (cluster_id, owner_id)).fetchone()
    if not cluster:
        raise PermissionError('Cluster not found or not owned by this user')
    cluster = dict(cluster)
    selected = cluster.get('workload_namespace') or requested_namespace
    if not isinstance(selected, str) or not selected:
        raise ValueError('Select a dedicated workload namespace before creating an instance')
    if not re.fullmatch(r'[a-z0-9](?:[-a-z0-9]*[a-z0-9])?', selected) or len(selected) > 63:
        raise ValueError('Invalid workload namespace')
    if selected == namespace:
        # The instance itself is created outside the launcher's namespace;
        # letting tenant test workloads in would break both the launcher and them.
        raise ValueError('Select a dedicated workload namespace other than the launcher namespace')
    from launcher.cluster_permissions import reserved_namespace
    if reserved_namespace(selected):
        raise ValueError('That namespace is reserved for cluster components')
    if requested_namespace and cluster.get('workload_namespace') and requested_namespace != selected:
        raise ValueError('Instance namespace must match the cluster dedicated namespace')
    secret = cluster.get('kubeconfig_secret')
    if not secret:
        raise ValueError('A dedicated workload namespace requires remote cluster credentials')
    kubeconfig_data = _cluster_config(cluster, namespace)
    from launcher.cluster_permissions import require_cluster_permissions
    # An unrestricted registration was verified cluster-wide at registration;
    # repeat that check before namespace creation. Scoped registrations are
    # reviewed in their existing dedicated namespace.
    try:
        require_cluster_permissions(kubeconfig_data, cluster.get('proxy'), selected)
    except PermissionCheckError:
        if cluster.get('workload_namespace'):
            raise
        require_cluster_permissions(kubeconfig_data, cluster.get('proxy'), None)
    return {'cluster': cluster, 'workload_namespace': selected, 'kubeconfig': kubeconfig_data}


def _recheck_thanos(cluster: dict, kubeconfig: str) -> None:
    """Re-probe thanos at instance provisioning; raise PermissionCheckError if unreachable.

    Registration already gates this once — this catches monitoring regressions
    (RBAC reverted, stack down) between registration and launch. One retry to
    ride out a flaky port-forward; the badge is updated either way.
    """
    from launcher.thanos_check import check_thanos, thanos_unreachable_error
    proxy = cluster.get('proxy')
    namespace = cluster.get('workload_namespace')
    report = check_thanos(kubeconfig, proxy=proxy, workload_namespace=namespace)
    if not report['reachable']:
        time.sleep(3)
        report = check_thanos(kubeconfig, proxy=proxy, workload_namespace=namespace)
    reachable = report['reachable']
    detail = json.dumps({'service': report.get('service'), 'error': report.get('error'),
                         'warnings': report.get('warnings') or []})
    with get_db() as conn:
        conn.execute('UPDATE clusters SET thanos_status = ?, thanos_detail = ?, thanos_checked_at = ? WHERE id = ?',
                     ('reachable' if reachable else 'unreachable', detail, report['checked_at'], cluster.get('id')))
    if not reachable:
        raise thanos_unreachable_error(report)


def create_instance(owner_id: int, username: str, name: str,
                    cluster_id: int = None,
                    namespace: str = 'serveit',
                    image: str = 'quay.io/bbenshab/serveit-studio:server',
                    password_hash: str = None,
                    preset_gpus: int = None,
                    preset_nodes: list = None,
                    storage_size: int = None,
                    storage_class_override: str = None,
                    workload_namespace: str = None, prepared: dict = None) -> Dict:
    """Create an instance. Kubeconfig and storage class come from the cluster."""

    prepared = prepared or prepare_instance_namespace(owner_id, cluster_id, namespace,
                                                       workload_namespace or default_workload_namespace(username, name))
    if prepared['cluster'].get('kubeconfig_secret'):
        _recheck_thanos(prepared['cluster'], prepared['kubeconfig'])
    if prepared['cluster'].get('target_cluster') not in (None, '', 'local'):
        return _create_target_instance(owner_id, username, name, cluster_id, namespace, image, prepared,
                                       preset_gpus, preset_nodes, storage_size, storage_class_override)
    cluster = prepared['cluster']
    kubeconfig_secret = cluster.get('kubeconfig_secret')
    scan_kubeconfig_secret = cluster.get('scan_kubeconfig_secret')
    target_cluster = cluster.get('target_cluster', 'local')
    storage_class = cluster.get('storage_class')
    kubeconfig_data = prepared['kubeconfig']
    # Instances read only the Secrets required for their own operation; an
    # unscoped management-namespace default service account would be unsafe.

    # Include cluster name in resource names to avoid collisions across clusters
    safe_name = _instance_resource_name(username, name, cluster['name'], namespace)
    scoped_namespace = prepared['workload_namespace']
    workload_namespace = scoped_namespace
    deployment_name = f"serveit-{safe_name}"
    pvc_name = f"serveit-{safe_name}-storage"
    service_name = f"serveit-{safe_name}-ui"

    with get_db() as conn:
        occupied = conn.execute('''SELECT i.id FROM instances i JOIN clusters c ON c.id = i.cluster_id
                                   WHERE c.target_cluster = ? AND i.workload_namespace = ?''',
                                (target_cluster, scoped_namespace)).fetchone()
    if occupied:
        raise ValueError('The dedicated workload namespace is already assigned to an instance')

    instance_sa = deployment_name

    # The namespace and cluster-scoped prerequisites are administrator-managed.
    cluster_proxy = cluster.get('proxy')
    import tempfile
    with tempfile.NamedTemporaryFile(mode='w', suffix='.kubeconfig') as tmp:
        tmp.write(kubeconfig_data)
        tmp.flush()
        env = os.environ.copy()
        if cluster_proxy:
            env['HTTPS_PROXY'] = env['https_proxy'] = cluster_proxy
            env['HTTP_PROXY'] = env['http_proxy'] = cluster_proxy
        result = subprocess.run(['kubectl', '--kubeconfig', tmp.name, 'get',
                                 'serviceaccount', 'default', '-n', workload_namespace],
                                capture_output=True, text=True, timeout=30, env=env)
        if result.returncode:
            raise RuntimeError(f"Cannot access dedicated workload namespace {workload_namespace!r}")

    import secrets
    auto_login_token = secrets.token_urlsafe(32)

    with get_db() as conn:
        conn.execute('BEGIN IMMEDIATE')
        occupied = conn.execute('''SELECT i.id FROM instances i JOIN clusters c ON c.id = i.cluster_id
                                   WHERE c.target_cluster = ? AND i.workload_namespace = ?''',
                                (target_cluster, scoped_namespace)).fetchone()
        if occupied:
            raise ValueError('The dedicated workload namespace is already assigned to an instance')
        conn.execute('''
            INSERT INTO instances (name, owner_id, cluster_id, display_name, status, namespace,
                                   workload_namespace, deployment_name, pvc_name, service_name,
                                   kubeconfig_secret, target_cluster, auto_login_token,
                                   preset_gpus, preset_nodes, storage_class, storage_size, created_at,
                                   preprovisioned_namespace)
            VALUES (?, ?, ?, ?, 'creating', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
        ''', (safe_name, owner_id, cluster_id, name, namespace, workload_namespace,
              deployment_name, pvc_name, service_name,
              kubeconfig_secret, target_cluster, None,
              preset_gpus, ','.join(preset_nodes) if preset_nodes else None,
              storage_class_override or storage_class or '',
              f'{storage_size or 50}Gi',
              datetime.now().isoformat()))
        instance_id = conn.execute('SELECT last_insert_rowid()').fetchone()[0]

    sa_created = False
    _creation_state.id = instance_id
    _creation_state.cleanup = False
    try:
        sa = json.dumps({'apiVersion': 'v1', 'kind': 'ServiceAccount',
                         'metadata': {'name': instance_sa, 'namespace': namespace}})
        result = _kubectl(['create', '-f', '-', '-n', namespace], input_data=sa)
        if result.returncode:
            raise RuntimeError('Failed to create instance service account')
        sa_created = True
        sc_name = storage_class_override or storage_class or ''
        access_mode = 'ReadWriteOnce'
        if sc_name:
            r_sc = _kubectl(['get', 'sc', sc_name, '-o', 'jsonpath={.provisioner}'])
            if r_sc.returncode == 0:
                prov = r_sc.stdout.strip().lower()
                if any(k in prov for k in ('nfs', 'cephfs', 'file', 'spectrum-scale', 'efs')):
                    access_mode = 'ReadWriteMany'

        pvc_yaml = _render('pvc.yaml.j2',
            pvc_name=pvc_name, namespace=namespace,
            storage_size=f'{storage_size or 50}Gi', storage_class=sc_name,
            access_mode=access_mode)
        r = _kubectl(['apply', '-f', '-', '-n', namespace], input_data=pvc_yaml)
        if r.returncode != 0:
            raise RuntimeError(f"PVC creation failed: {r.stderr}")

        token_secret = json.dumps({'apiVersion': 'v1', 'kind': 'Secret', 'type': 'Opaque',
                                   'metadata': {'name': f'{deployment_name}-auth', 'namespace': namespace},
                                   'stringData': {'token': auto_login_token,
                                                  'backup': secrets.token_urlsafe(32),
                                                  'mcp': secrets.token_urlsafe(32)}})
        r = _kubectl(['apply', '-f', '-', '-n', namespace], input_data=token_secret)
        if r.returncode:
            raise RuntimeError('Failed to create instance authentication Secret')

        role_name = deployment_name + '-credentials'
        secret_names = [f'{deployment_name}-auth', kubeconfig_secret]
        if scan_kubeconfig_secret:
            secret_names.append(scan_kubeconfig_secret)
        credential_rbac = {'apiVersion': 'v1', 'kind': 'List', 'items': [
            {'apiVersion': 'rbac.authorization.k8s.io/v1', 'kind': 'Role',
             'metadata': {'name': role_name, 'namespace': namespace},
             'rules': [{'apiGroups': [''], 'resources': ['secrets'],
                        'resourceNames': secret_names, 'verbs': ['get']}]},
            {'apiVersion': 'rbac.authorization.k8s.io/v1', 'kind': 'RoleBinding',
             'metadata': {'name': role_name, 'namespace': namespace},
             'roleRef': {'apiGroup': 'rbac.authorization.k8s.io', 'kind': 'Role', 'name': role_name},
             'subjects': [{'kind': 'ServiceAccount', 'name': instance_sa, 'namespace': namespace}]}]}
        r = _kubectl(['apply', '-f', '-', '-n', namespace], input_data=json.dumps(credential_rbac))
        if r.returncode:
            raise RuntimeError('Failed to configure instance credential access')

        git_commit = os.environ.get('GIT_COMMIT', '')
        if git_commit and not re.fullmatch(r'[0-9a-f]{40}', git_commit):
            raise ValueError('Invalid pinned Git commit')
        if preset_nodes:
            _nr2 = re.compile(r'^[a-z0-9](?:[-a-z0-9]*[a-z0-9])?$')
            for _n in preset_nodes:
                if not isinstance(_n, str) or not _n or len(_n) > 63 or not _nr2.fullmatch(_n):
                    raise ValueError(f'Invalid node name: {_n!r}')
        deploy_yaml = _render('instance-deployment.yaml.j2',
            name=deployment_name, namespace=namespace, image=image,
            pvc_name=pvc_name, code_pvc_name='',
            workload_namespace=workload_namespace,
            preprovisioned_namespace=bool(scoped_namespace),
            launcher_session_url=os.environ.get('SERVEIT_LAUNCHER_SESSION_URL', ''),
            instance_id=instance_id,
            dev_mode='false', force_nad='false',
            auth_disabled='false',
            kubeconfig_secret=kubeconfig_secret or '',
            has_kubeconfig='true' if kubeconfig_secret else 'false',
            scan_kubeconfig_secret=scan_kubeconfig_secret or '',
            service_account=instance_sa,
            preset_gpus=preset_gpus or '',
            preset_nodes=','.join(preset_nodes) if preset_nodes else '',
            auto_login_token=auto_login_token,
            git_branch=os.environ.get('GIT_BRANCH', 'main'),
            git_commit=git_commit,
            trusted_ca_configmap=os.environ.get('SERVEIT_TRUSTED_CA_CONFIGMAP', ''),
            https_proxy=cluster_proxy or '')

        r = _kubectl(['apply', '-f', '-', '-n', namespace], input_data=deploy_yaml)
        if r.returncode != 0:
            raise RuntimeError(f"Deployment creation failed: {r.stderr}")

        if _is_oc():
            policy = _render('management-network-policy.yaml.j2', name=deployment_name, namespace=namespace)
            r = _kubectl(['apply', '-f', '-', '-n', namespace], input_data=policy)
            if r.returncode != 0:
                raise RuntimeError(f"NetworkPolicy creation failed: {r.stderr}")
            egress_ports = os.environ.get('SERVEIT_EGRESS_TCP_PORTS', '')
            if egress_ports:
                ports = []
                for value in egress_ports.split(','):
                    if not value.strip().isdigit() or not 1 <= int(value) <= 65535:
                        raise ValueError('Invalid SERVEIT_EGRESS_TCP_PORTS')
                    ports.append(int(value))
                import ipaddress
                cidr_values = os.environ.get('SERVEIT_EGRESS_TCP_CIDRS', '')
                try:
                    networks = [ipaddress.ip_network(value, strict=True) for value in cidr_values.split(',')] if cidr_values else [ipaddress.ip_network('0.0.0.0/0')]
                    if any(net.version != 4 or (net.overlaps(ipaddress.ip_network('169.254.0.0/16')) and str(net) != '0.0.0.0/0') for net in networks):
                        raise ValueError
                except ValueError as exc:
                    raise ValueError('Invalid SERVEIT_EGRESS_TCP_CIDRS') from exc
                policy = _render('management-egress-policy.yaml.j2', name=deployment_name,
                                 namespace=namespace, tcp_ports=ports, tcp_cidrs=[str(net) for net in networks])
                r = _kubectl(['apply', '-f', '-', '-n', namespace], input_data=policy)
                if r.returncode != 0:
                    raise RuntimeError(f"Egress NetworkPolicy creation failed: {r.stderr}")

        is_ocp = _is_oc()
        svc_yaml = _render('service.yaml.j2',
            name=deployment_name, namespace=namespace, is_openshift=is_ocp)
        r = _kubectl(['apply', '-f', '-', '-n', namespace], input_data=svc_yaml)
        if r.returncode != 0:
            raise RuntimeError(f"Service creation failed: {r.stderr}")

        service_url = None
        if is_ocp:
            r = _kubectl(['get', 'route', f'{deployment_name}-ui', '-n', namespace,
                          '-o', 'jsonpath={.spec.host}'])
            service_url = f"https://{r.stdout.strip()}" if r.stdout.strip() else None
        else:
            for _ in range(15):
                r = _kubectl(['get', 'svc', f'{deployment_name}-ui', '-n', namespace,
                              '-o', 'jsonpath={.status.loadBalancer.ingress[0].ip}'])
                ext_ip = r.stdout.strip() if r.returncode == 0 else ''
                if ext_ip and ext_ip != '<pending>':
                    service_url = f"http://{ext_ip}:5000"
                    break
                r2 = _kubectl(['get', 'svc', f'{deployment_name}-ui', '-n', namespace,
                               '-o', 'jsonpath={.status.loadBalancer.ingress[0].hostname}'])
                ext_host = r2.stdout.strip() if r2.returncode == 0 else ''
                if ext_host:
                    service_url = f"http://{ext_host}:5000"
                    break
                time.sleep(2)
            if not service_url:
                r = _kubectl(['get', 'svc', f'{deployment_name}-ui', '-n', namespace,
                              '-o', 'jsonpath={.spec.ports[0].nodePort}'])
                node_port = r.stdout.strip() if r.returncode == 0 else ''
                if node_port:
                    service_url = f"http://localhost:{node_port}"
                else:
                    service_url = f"http://{service_name}.{namespace}.svc.cluster.local:5000"

        if password_hash:
            _seed_instance_user(deployment_name, namespace, username, password_hash)

        with get_db() as conn:
            conn.execute("UPDATE instances SET service_url = ? WHERE id = ?",
                         (service_url, instance_id))
        if _finish_inflight_delete(instance_id, owner_id):
            _creation_state.id = None
            _creation_state.cleanup = True
            return {
                'id': instance_id, 'name': name, 'deployment': deployment_name,
                'service_url': '', 'target_cluster': target_cluster,
                'status': 'deleting',
            }
        with get_db() as conn:
            updated = conn.execute('UPDATE instances SET status = ?, service_url = ? WHERE id = ? AND status != ?',
                         ('running', service_url, instance_id, 'deleting')).rowcount
        if not updated:
            # The delete worker may have already claimed and removed this row;
            # queue deletion of whatever this attempt created.
            _finish_inflight_delete(instance_id, owner_id)
            _creation_state.id = None
            _creation_state.cleanup = True
            return {
                'id': instance_id, 'name': name, 'deployment': deployment_name,
                'service_url': '', 'target_cluster': target_cluster,
                'status': 'deleting',
            }

        _creation_state.id = None
        return {
            'id': instance_id, 'name': name, 'deployment': deployment_name,
            'service_url': service_url, 'target_cluster': target_cluster,
            'status': 'running',
        }

    except Exception as exc:
        _creation_state.cleanup = True
        with get_db() as conn:
            conn.execute("UPDATE instances SET status='error', creation_error=? WHERE id=?",
                         (str(exc)[:1000], instance_id))
        with get_db() as conn:
            row = conn.execute('SELECT * FROM instances WHERE id = ? AND delete_requested = ?',
                               (instance_id, 1)).fetchone()
        if row:
            row = dict(row)
            row['_affected_users'] = [owner_id]
            with get_db() as conn:
                conn.execute("UPDATE instances SET delete_backup_requested = 0 WHERE id = ?",
                             (instance_id,))
            row['delete_backup_requested'] = 0
            _start_delete_worker(row, False)
        if sa_created:
            _kubectl(['delete', 'route', f'{deployment_name}-ui', '-n', namespace, '--ignore-not-found=true'])
            _kubectl(['delete', 'deployment', deployment_name, '-n', namespace, '--ignore-not-found=true'])
            _kubectl(['delete', 'svc', f'{deployment_name}-ui', '-n', namespace, '--ignore-not-found=true'])
            _kubectl(['delete', 'pvc', pvc_name, '-n', namespace, '--ignore-not-found=true'])
            _kubectl(['delete', 'serviceaccount', instance_sa, '-n', namespace, '--ignore-not-found=true'])
            _kubectl(['delete', 'role', deployment_name + '-credentials', '-n', namespace, '--ignore-not-found=true'])
            _kubectl(['delete', 'rolebinding', deployment_name + '-credentials', '-n', namespace, '--ignore-not-found=true'])
            _kubectl(['delete', 'secret', f'{deployment_name}-auth', '-n', namespace, '--ignore-not-found=true'])
            _kubectl(['delete', 'networkpolicy', f'{deployment_name}-ingress', '-n', namespace, '--ignore-not-found=true'])
            _kubectl(['delete', 'networkpolicy', f'{deployment_name}-egress', '-n', namespace, '--ignore-not-found=true'])
        raise


def list_backups() -> List[Dict]:
    """List all available backups across all instances."""
    backup_root = BACKUP_ROOT
    if not backup_root.exists():
        return []
    backups = []
    for instance_dir in sorted(backup_root.iterdir()):
        if instance_dir.is_symlink() or not instance_dir.is_dir():
            continue
        for ts_dir in sorted(instance_dir.iterdir(), reverse=True):
            if ts_dir.is_symlink() or not ts_dir.is_dir():
                continue
            # Try metadata.json first, fall back to backup_info.txt
            meta_file = ts_dir / 'metadata.json'
            if meta_file.exists():
                try:
                    meta = json.loads(meta_file.read_text())
                    meta['path'] = str(ts_dir)
                    backups.append(meta)
                    continue
                except Exception:
                    pass
            info_file = ts_dir / 'backup_info.txt'
            info = info_file.read_text() if info_file.exists() else ''
            size = sum(f.stat().st_size for f in ts_dir.rglob('*') if f.is_file())
            has_db = (ts_dir / 'serveit.db.gz').exists() or (ts_dir / 'serveit.db').exists()
            has_artifacts = (ts_dir / 'serveit-artifacts.tar.gz').exists() or (ts_dir / 'results').is_dir()
            cluster = ''
            for line in info.splitlines():
                if line.startswith('Cluster:'):
                    cluster = line.split(':', 1)[1].strip()
            backups.append({
                'instance': instance_dir.name,
                'cluster': cluster,
                'timestamp': ts_dir.name,
                'path': str(ts_dir),
                'size_mb': round(size / (1024 * 1024), 1),
                'has_db': has_db,
                'has_artifacts': has_artifacts,
                'backup_time': ts_dir.name,
            })
    return backups


def delete_backup(backup_path: str) -> Dict:
    """Delete a backup directory."""
    import shutil
    try:
        backup_dir = _validated_backup_path(backup_path)
    except (ValueError, OSError):
        return {'ok': False, 'error': 'Invalid backup path'}
    try:
        shutil.rmtree(backup_dir)
        # Clean up empty parent directory
        parent = backup_dir.parent
        if parent.exists() and not any(parent.iterdir()):
            parent.rmdir()
        return {'ok': True}
    except Exception as e:
        return {'ok': False, 'error': str(e)}


_restore_lock = threading.Lock()
_restore_inflight: set = set()
_restore_lock_guard = threading.Lock()


def _claim_restore(instance_id: int) -> bool:
    with _restore_lock_guard:
        if instance_id in _restore_inflight:
            return False
        _restore_inflight.add(instance_id)
        return True


def _release_restore(instance_id: int):
    with _restore_lock_guard:
        _restore_inflight.discard(instance_id)


def restore_backup(backup_path: str, target_instance_id: int, owner_id: int, restore_db: bool = True, restore_artifacts: bool = True) -> Dict:
    if not _claim_restore(target_instance_id):
        return {'ok': False, 'error': 'A restore is already in progress for this instance'}
    try:
        return _restore_backup_inner(backup_path, target_instance_id, owner_id, restore_db, restore_artifacts)
    finally:
        _release_restore(target_instance_id)


def _restore_backup_inner(backup_path: str, target_instance_id: int, owner_id: int, restore_db: bool = True, restore_artifacts: bool = True) -> Dict:
    """Restore a backup to a target instance via its API."""
    import requests as _req

    try:
        backup_dir = _validated_backup_path(backup_path)
    except (ValueError, OSError):
        return {'ok': False, 'error': 'Invalid backup path'}

    with get_db() as conn:
        row = conn.execute(
            'SELECT * FROM instances WHERE id = ? AND (owner_id = ? OR ? IN (SELECT id FROM users WHERE is_admin = 1))',
            (target_instance_id, owner_id, owner_id)
        ).fetchone()
    if not row:
        return {'ok': False, 'error': 'Target instance not found or not authorized'}

    row = dict(row)
    if row.get('status') != 'running':
        return {'ok': False,
                'error': 'Restore requires the target instance to be running (current status: %s)' % (row.get('status') or 'unknown')}
    headers = _backup_auth_headers(row)
    if row.get('hosted_on') == 'target':
        from launcher.instance_proxy import request_instance
        failures, results = [], []
        # Restore artifacts first so we never pair a new DB with stale artifacts.
        # A missing backup file (old archives may lack artifacts) does not block the DB restore.
        artifacts_failed = False
        for enabled, filename, endpoint, field in (
            (restore_artifacts, 'serveit-artifacts.tar.gz', '/api/restore/artifacts', 'artifacts'),
            (restore_db, 'serveit.db.gz', '/api/upload_database', 'database')):
            if not enabled:
                continue
            if artifacts_failed:
                failures.append(f'{filename}: skipped (artifacts restore failed)')
                continue
            file_path = backup_dir / filename
            if not file_path.is_file():
                failures.append(f'{filename}: backup file missing')
                continue
            try:
                with file_path.open('rb') as source:
                    response = request_instance(row, 'POST', endpoint, headers=headers,
                        files={field:(filename,source,'application/gzip')}, proxy_user='backup-service', timeout=600)
                payload = response.json()
                if response.ok and payload.get('success'):
                    results.append(f'{filename}: restored')
                else:
                    failures.append(f'{filename}: restore failed')
                    artifacts_failed = artifacts_failed or (field == 'artifacts')
            except Exception:
                failures.append(f'{filename}: restore unavailable')
                artifacts_failed = artifacts_failed or (field == 'artifacts')
        return {'ok':not failures, 'results':results+failures}
    deployment_name = row['deployment_name']
    namespace = row['namespace']
    service_url = row.get('service_url')
    service_name = row.get('service_name', f"{deployment_name}-ui")
    internal_url = f"http://{service_name}.{namespace}.svc.cluster.local:5000"

    # Look up proxy for the target instance's cluster
    target_proxy = None
    target_cluster_id = row.get('cluster_id')
    if target_cluster_id:
        with get_db() as conn:
            cr = conn.execute('SELECT proxy FROM clusters WHERE id = ?', (target_cluster_id,)).fetchone()
            if cr:
                target_proxy = cr['proxy']
    proxies = {'https': target_proxy, 'http': target_proxy} if target_proxy else None

    results = []
    failures = []

    def _try_url(base, use_proxy=False):
        try:
            _req.get(f"{base}/api/health", timeout=5, proxies=proxies if use_proxy else None)
            return True
        except Exception:
            return False

    if _try_url(internal_url):
        base_url = internal_url
        proxies = None
    elif service_url and _try_url(service_url, use_proxy=True):
        base_url = service_url
    else:
        base_url = None
    if not base_url:
        return {'ok': False, 'error': 'Cannot reach target instance — is it running?'}

    artifacts_failed = False
    if restore_artifacts:
        art_file = backup_dir / 'serveit-artifacts.tar.gz'
        if art_file.exists():
            try:
                with open(art_file, 'rb') as f:
                    resp = _req.post(f"{base_url}/api/restore/artifacts",
                                     files={'artifacts': ('serveit-artifacts.tar.gz', f, 'application/gzip')},
                                     timeout=600, proxies=proxies, headers=headers)
                data = resp.json()
                if data.get('success'):
                    results.append(f"Artifacts restored: {data.get('files_restored', '?')} files")
                else:
                    failures.append(f"Artifacts restore failed: {data.get('error', 'unknown')}")
                    artifacts_failed = True
            except Exception as e:
                failures.append(f"Artifacts restore error: {e}")
                artifacts_failed = True
        else:
            failures.append("No artifacts backup found (serveit-artifacts.tar.gz); continuing with DB restore only")

    if restore_db:
        if artifacts_failed:
            failures.append("DB restore skipped (artifacts restore failed)")
        else:
            db_file = backup_dir / 'serveit.db.gz'
            if db_file.exists():
                try:
                    with open(db_file, 'rb') as f:
                        resp = _req.post(f"{base_url}/api/upload_database",
                                         files={'database': ('serveit.db.gz', f, 'application/gzip')},
                                         timeout=120, proxies=proxies, headers=headers)
                    data = resp.json()
                    if data.get('success'):
                        results.append(f"DB restored: {data.get('imported_runs', '?')} runs imported")
                    else:
                        failures.append(f"DB restore failed: {data.get('error', 'unknown')}")
                except Exception as e:
                    failures.append(f"DB restore error: {e}")
            else:
                failures.append("No database backup found (serveit.db.gz)")

    return {'ok': not failures, 'results': results + failures}


def backup_instance(instance_id: int, owner_id: int) -> Dict:
    if not _claim_restore(instance_id):
        return {'ok': False, 'error': 'A restore is already in progress for this instance'}
    try:
        return _backup_instance_inner(instance_id, owner_id)
    finally:
        _release_restore(instance_id)


def _backup_instance_inner(instance_id: int, owner_id: int) -> Dict:
    """Back up instance database and artifacts using the instance's API.

    Calls /api/backup/database and /api/backup/artifacts on the instance,
    which compress the data server-side and stream it back. Verifies MD5.
    """
    import hashlib
    import requests as _req

    with get_db() as conn:
        row = conn.execute(
            'SELECT * FROM instances WHERE id = ? AND (owner_id = ? OR ? IN (SELECT id FROM users WHERE is_admin = 1))',
            (instance_id, owner_id, owner_id)
        ).fetchone()
    if not row:
        return {'ok': False, 'error': 'Instance not found or not authorized'}

    row = dict(row)
    headers = _backup_auth_headers(row)
    instance_name = row['name']
    service_url = row.get('service_url')
    if not service_url:
        return {'ok': False, 'error': 'Instance has no service URL — is it running?'}

    # Look up cluster name and proxy
    cluster_name = 'unknown'
    cluster_proxy = None
    cluster_details = None
    cluster_id = row.get('cluster_id')
    if cluster_id:
        with get_db() as conn:
            cr = conn.execute('SELECT name, proxy, scan_data FROM clusters WHERE id = ?', (cluster_id,)).fetchone()
            if cr:
                cluster_name = cr['name']
                cluster_proxy = cr['proxy']
                if cr['scan_data']:
                    try:
                        sd = json.loads(cr['scan_data'])
                        s = sd.get('summary', sd)
                        cluster_details = {
                            'gpu_node_count': s.get('gpu_node_count'),
                            'total_gpus': s.get('total_gpus'),
                            'gpu_model': s.get('gpu_model'),
                            'ocp_version': s.get('ocp_version'),
                        }
                    except Exception:
                        pass

    proxies = {'https': cluster_proxy, 'http': cluster_proxy} if cluster_proxy else None

    deployment_name = row['deployment_name']
    namespace = row['namespace']
    service_name = row.get('service_name', f"{deployment_name}-ui")
    internal_url = f"http://{service_name}.{namespace}.svc.cluster.local:5000"

    timestamp = datetime.now().strftime('%Y%m%d-%H%M%S') + '-' + uuid.uuid4().hex[:6]
    safe_name = re.sub(r'[^A-Za-z0-9._-]', '_', instance_name or 'instance')
    backup_dir = BACKUP_ROOT / safe_name / timestamp
    resolved = backup_dir.resolve()
    root_resolved = BACKUP_ROOT.resolve()
    if not (resolved == root_resolved or root_resolved in resolved.parents):
        return {'ok': False, 'error': 'Invalid backup path'}
    _private_backup_dir(backup_dir)

    errors = []
    outcomes = {}

    def _download(endpoint, dest_filename, label):
        http_codes = []
        dest = None
        if row.get('hosted_on') == 'target':
            try:
                from launcher.instance_proxy import request_instance
                dest = backup_dir / dest_filename
                try:
                    resp = request_instance(row, 'GET', endpoint, headers=headers,
                                            proxy_user='backup-service', timeout=600,
                                            to_path=str(dest))
                except Exception:
                    dest.unlink(missing_ok=True)
                    raise
                http_codes.append(resp.status_code)
                if resp.status_code == 200:
                    expected = resp.headers.get('x-md5')
                    if not expected:
                        dest.unlink(missing_ok=True)
                        errors.append(f'{label}: backup checksum unavailable')
                        return 'fail'
                    if not resp.md5 or resp.md5.lower() != expected.lower():
                        dest.unlink(missing_ok=True)
                        errors.append(f'{label}: MD5 mismatch')
                        return 'fail'
                    os.chmod(dest, 0o600)
                    return 'ok'
            except Exception:
                pass
            if label == 'Artifacts' and http_codes and all(code == 404 for code in http_codes):
                return 'absent'
            errors.append(f'{label}: target download failed')
            return 'fail'
        for base in [internal_url, service_url]:
            dest = None
            try:
                url = f"{base}{endpoint}"
                use_proxies = proxies if base == service_url else None
                resp = _req.get(url, timeout=600, stream=True, proxies=use_proxies,
                                headers=headers)
                if resp.status_code != 200:
                    http_codes.append(resp.status_code)
                    continue
                dest = backup_dir / dest_filename
                md5 = hashlib.md5()
                fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                os.fchmod(fd, 0o600)
                with os.fdopen(fd, 'wb') as f:
                    for chunk in resp.iter_content(chunk_size=256 * 1024):
                        f.write(chunk)
                        md5.update(chunk)
                expected_md5 = resp.headers.get('X-MD5') or resp.headers.get('x-md5')
                if not expected_md5:
                    errors.append(f'{label}: backup checksum unavailable')
                    dest.unlink(missing_ok=True)
                elif md5.hexdigest().lower() != expected_md5.lower():
                    errors.append(f'{label}: MD5 mismatch (expected {expected_md5}, got {md5.hexdigest()})')
                    dest.unlink(missing_ok=True)
                else:
                    return 'ok'
            except Exception as exc:
                if dest is not None:
                    dest.unlink(missing_ok=True)
                errors.append(f'{label}: download error: {exc}')
                continue
        if label == 'Artifacts':
            artifact_errors = [error for error in errors if error.startswith('Artifacts:')]
            if http_codes and all(code == 404 for code in http_codes) and not artifact_errors:
                return 'absent'
        errors.append(f'{label}: download failed from all URLs')
        return 'fail'
    outcomes['Database'] = _download('/api/backup/database', 'serveit.db.gz', 'Database')
    outcomes['Artifacts'] = _download('/api/backup/artifacts', 'serveit-artifacts.tar.gz', 'Artifacts')

    total_size = sum(f.stat().st_size for f in backup_dir.rglob('*') if f.is_file())
    size_mb = total_size / (1024 * 1024)

    backup_time = datetime.now().isoformat()
    info = (
        f"Instance: {instance_name}\n"
        f"Cluster: {cluster_name}\n"
        f"Backup: {backup_time}\n"
        f"Source: {internal_url}\n"
        f"Size: {size_mb:.1f} MB\n"
    )
    if errors:
        info += f"Warnings: {'; '.join(errors)}\n"
    if outcomes.get('Artifacts') == 'absent':
        info += "Artifacts: none returned by the instance\n"
    (backup_dir / 'backup_info.txt').write_text(info)
    os.chmod(backup_dir / 'backup_info.txt', 0o600)

    metadata = {
        'instance': instance_name,
        'cluster': cluster_name,
        'cluster_details': cluster_details,
        'timestamp': timestamp,
        'backup_time': backup_time,
        'size_mb': round(size_mb, 1),
        'has_db': (backup_dir / 'serveit.db.gz').exists(),
        'has_artifacts': (backup_dir / 'serveit-artifacts.tar.gz').exists(),
        'artifacts': outcomes.get('Artifacts'),
        'error': '; '.join(errors) if errors else None,
    }
    (backup_dir / 'metadata.json').write_text(json.dumps(metadata, indent=2))
    os.chmod(backup_dir / 'metadata.json', 0o600)

    return {
        'ok': outcomes.get('Database') == 'ok' and outcomes.get('Artifacts') != 'fail',
        'path': str(backup_dir),
        'size_mb': round(size_mb, 1),
        'timestamp': timestamp,
        'warnings': errors if errors else None
    }


def _sweep_cluster_scoped_prereqs(_run, wl_ns, instance_id: int = None):
    """Delete cluster-scoped ServeIt prereqs bound to this dedicated namespace.

    Scoped strictly by the workload-namespace label stamped into the SCC and
    EPP ClusterRole/ClusterRoleBinding at creation (plus the serveit-prereq
    component label). Objects pre-dating the label are matched by their
    deterministic per-namespace names. Objects carrying foreign labels are
    never deleted. Skips deletion when other ServeIt instances share the namespace."""
    if instance_id is not None and _namespace_has_other_instances(wl_ns, instance_id):
        logger.warning('Skipping cluster-scoped prereq sweep in %s: other instances share this namespace', wl_ns)
        # Return False so the delete path refuses to remove the row / report success;
        # the sweep is retried once the other instance is deleted.
        return False
    selector = f'serveit.io/workload-namespace={wl_ns},component=serveit-prereq'
    ok = True
    for kind in ('clusterrolebindings', 'clusterroles', 'scc'):
        r = _run(['delete', kind, '-l', selector, '--ignore-not-found=true'])
        if r.returncode != 0:
            out = ((r.stdout or '') + (r.stderr or '')).lower()
            if re.search(r'(doesn\'t have a resource type|no matches for kind|could not find the requested resource|404)', out):
                continue
            logger.warning('Cluster-scoped prereq sweep (labelled) failed in %s: %s', wl_ns, r.stderr)
            ok = False
    # Legacy unlabeled objects (deterministic names)
    legacy = [('scc', f'llm-d-modelserver-scc-{wl_ns}')]
    for base in ('gaie-aggregated-epp', 'gaie-pd-epp', 'gaie-ep-epp'):
        legacy.append(('clusterrolebinding', f'{base}-{wl_ns}-epp'))
        legacy.append(('clusterrole', f'{base}-{wl_ns}-epp'))
    for kind, name in legacy:
        check = _run(['get', kind, name, '-o', 'jsonpath={.metadata.labels.component}'])
        if check.returncode != 0:
            continue
        component = (check.stdout or '').strip()
        if not component:
            # Unlabeled legacy object — cannot prove it is ours; do not delete.
            logger.warning('Skipping unlabeled %s %s in %s: ownership cannot be proven', kind, name, wl_ns)
            continue
        if component != 'serveit-prereq':
            logger.warning('Skipping %s %s in %s: component label is %r', kind, name, wl_ns, component)
            continue
        r = _run(['delete', kind, name, '--ignore-not-found=true'])
        if r.returncode != 0:
            out = ((r.stdout or '') + (r.stderr or '')).lower()
            if re.search(r'(doesn\'t have a resource type|no matches for kind|404|name not found|not found)', out):
                continue
            logger.warning('Cluster-scoped prereq sweep (legacy) failed for %s %s: %s', kind, name, r.stderr)
            ok = False
    # Verify label-based remnants are gone; non-zero reads are unverifiable,
    # which must fail closed rather than pass silently.
    for kind in ('clusterrolebindings', 'clusterroles', 'scc'):
        r = _run(['get', kind, '-l', selector, '-o', 'name'])
        if r.returncode == 0 and r.stdout.strip():
            logger.warning('Cluster-scoped prereqs remain in %s: %s', wl_ns, r.stdout.strip())
            ok = False
        elif r.returncode != 0:
            out = ((r.stdout or '') + (r.stderr or '')).lower()
            if re.search(r"(doesn't have a resource type|no matches for kind|404|not found)", out):
                continue
            logger.warning('Cluster-scoped prereq verification failed in %s: %s', wl_ns, r.stderr)
            ok = False
    # Verify legacy remnants are gone; not-found is fine, other errors are not
    for kind, name in legacy:
        r = _run(['get', kind, name, '-o', 'name'])
        if r.returncode == 0 and r.stdout.strip():
            logger.warning('Cluster-scoped prereq %s %s remains in %s', kind, name, wl_ns)
            ok = False
        elif r.returncode != 0:
            out = ((r.stdout or '') + (r.stderr or '')).lower()
            if re.search(r"(doesn't have a resource type|no matches for kind|name not found|404|not found)", out):
                # Kind absent on this cluster (e.g. plain k8s without SCCs) is
                # indistinguishable from not-found — do not block on it.
                continue
            logger.warning('Cluster-scoped prereq verification failed for %s %s: %s', kind, name, r.stderr)
            ok = False
    return ok


def _sweep_serveit_workloads(_run, wl_ns, instance_id: int = None):
    """Delete ServeIt-owned test/prereq workloads in a namespace we cannot
    delete outright (e.g. a dedicated namespace pre-provisioned for an
    instance) — scoped strictly by ServeIt's component labels so foreign
    objects are never removed. Returns True if nothing remains unswept.
    Skips deletion when other ServeIt instances share the namespace."""
    if instance_id is not None and _namespace_has_other_instances(wl_ns, instance_id):
        logger.warning('Skipping ServeIt workload sweep in %s: other instances share this namespace', wl_ns)
        # Return False so the delete path refuses to remove the row / report success;
        # the sweep is retried once the other instance is deleted.
        return False
    selector = 'component in (serveit-test,serveit-prereq,serveit-benchmark,pd-disaggregation)'
    resources = (
        'leaderworkersets.leaderworkerset.x-k8s.io',
        'deployments',
        'services',
        'inferencepools.inference.networking.k8s.io',
        'inferencepools.inference.networking.x-k8s.io',
        'httproutes.gateway.networking.k8s.io',
        'gateways.gateway.networking.k8s.io',
        'destinationrules.networking.istio.io',
        # ServeIt benchmark jobs and their model PVCs carry serveit-benchmark;
        # GAIE/prereq ConfigMaps carry serveit-prereq
        'jobs',
        'persistentvolumeclaims',
        'configmaps',
        'roles',
        'rolebindings',
        'serviceaccounts',
    )
    ok = True
    for r in resources:
        result = _run(['delete', r, '-n', wl_ns, '-l', selector, '--ignore-not-found=true'])
        if result.returncode == 0:
            continue
        out = ((result.stdout or '') + (result.stderr or '')).lower()
        if re.search(r'(doesn\'t have a resource type|no matches for kind|could not find the requested resource)', out):
            continue
        if _is_namespace_notfound(result, wl_ns):
            # The namespace itself is gone; nothing left to sweep.
            return True
        logger.warning('ServeIt sweep delete failed in %s: %s', wl_ns, result.stderr)
        ok = False
    # Verify the namespace is actually clean of our labeled objects. Retry a
    # few times to allow finalizer-bound objects to finish terminating.
    for attempt in range(5):
        remaining = {}
        for r in resources:
            result = _run(['get', r, '-n', wl_ns, '-l', selector, '-o', 'name'])
            if result.returncode != 0:
                out = ((result.stdout or '') + (result.stderr or '')).lower()
                if re.search(r'(doesn\'t have a resource type|no matches for kind|could not find the requested resource)', out):
                    continue
                if _is_namespace_notfound(result, wl_ns):
                    return True
                logger.warning('ServeIt sweep verification failed in %s: %s', wl_ns, result.stderr)
                remaining[r] = 'unverifiable'
            elif result.stdout.strip():
                remaining[r] = result.stdout.strip()
        if not remaining:
            return ok
        time.sleep(1)
    if ok:
        logger.warning('ServeIt workloads remain after sweep in %s: %s', wl_ns, remaining)
    return False


def cleanup_workloads(instance_id: int, owner_id: int, launcher_namespace: str) -> dict:
    """Sweep ServeIt-owned test/prereq workloads in the instance's namespace.

    Deletes objects carrying ServeIt's component labels (serveit-test,
    serveit-prereq, serveit-benchmark, pd-disaggregation) in the workload
    namespace — including instances' test deployments, services, GAIE
    prereqs and routes/gateways. Foreign workloads without those labels are
    never touched. For remote clusters, uses the cluster's kubeconfig secret
    and proxy. Refuses to act when the namespace is unknown or (for
    non-pre-provisioned namespaces) not verified as managed.
    """
    import base64
    import tempfile

    with get_db() as conn:
        row = conn.execute(
            'SELECT * FROM instances WHERE id = ? AND owner_id = ?',
            (instance_id, owner_id)
        ).fetchone()
    if not row:
        return {'error': 'Instance not found or not owned by you'}

    inst = dict(row)
    wl_ns = inst.get('workload_namespace') or ''
    if not wl_ns:
        # Never guess a namespace name from an instance name; it may belong to
        # another instance. Refuse to act.
        return {'ok': False, 'error': 'Instance has no associated workload namespace'}
    if wl_ns == launcher_namespace:
        # The launcher namespace holds the launcher itself and its secrets;
        # an unscoped sweep must never touch it.
        return {'ok': False, 'error': 'Refusing to clean the launcher namespace'}

    # Get cluster info for remote kubeconfig + proxy
    cluster_proxy = None
    kubeconfig_path = None
    _tmp = None
    if inst.get('cluster_id'):
        with get_db() as conn:
            cluster = conn.execute('SELECT * FROM clusters WHERE id = ?', (inst['cluster_id'],)).fetchone()
            if cluster:
                cluster = dict(cluster)
                cluster_proxy = cluster.get('proxy')
                kc_secret = cluster.get('kubeconfig_secret')
                if kc_secret:
                    r = _kubectl(['get', 'secret', kc_secret, '-n', launcher_namespace,
                                  '-o', 'jsonpath={.data.kubeconfig}'])
                    if r.returncode == 0 and r.stdout.strip():
                        try:
                            kc_data = base64.b64decode(r.stdout.strip()).decode()
                            _tmp = tempfile.NamedTemporaryFile(mode='w', suffix='.kubeconfig', delete=False)
                            _tmp.write(kc_data)
                            _tmp.close()
                            kubeconfig_path = _tmp.name
                        except Exception:
                            if _tmp is not None:
                                try:
                                    os.unlink(_tmp.name)
                                except OSError:
                                    pass
                            kubeconfig_path = None

    if inst.get('target_cluster') not in (None, '', 'local') and not kubeconfig_path:
        return {'ok': False, 'error': 'Remote cluster credentials are unavailable'}

    def _run(args):
        cmd = ['kubectl']
        if kubeconfig_path:
            cmd += ['--kubeconfig', kubeconfig_path]
        env = None
        if cluster_proxy:
            env = os.environ.copy()
            env['HTTPS_PROXY'] = cluster_proxy
            env['https_proxy'] = cluster_proxy
        return subprocess.run(cmd + args, capture_output=True, text=True, timeout=60, env=env)

    if _namespace_has_other_instances(wl_ns, instance_id):
        if kubeconfig_path:
            try:
                os.unlink(kubeconfig_path)
            except OSError:
                pass
        return {'ok': False, 'skipped': True,
                'error': 'Cleanup refused: another instance shares this dedicated namespace. Delete that instance first.'}

    ownership = _run(['get', 'namespace', wl_ns, '-o',
                      'jsonpath={.metadata.labels.serveit\\.io/managed}'])
    if not inst.get('preprovisioned_namespace'):
        if ownership.returncode != 0 or ownership.stdout.strip() != 'true':
            if kubeconfig_path:
                try:
                    os.unlink(kubeconfig_path)
                except OSError:
                    pass
            return {'ok': False,
                    'error': 'Refusing to clean an unverified namespace; ownership could not be established'}

    try:
        # Use the same sweep semantics as the delete path — missing CRDs are not
        # errors, and objects vanishing after delete is success.
        sweep_ok = _sweep_serveit_workloads(_run, wl_ns, instance_id)
        sweep_ok = _sweep_cluster_scoped_prereqs(_run, wl_ns, instance_id) and sweep_ok
    except Exception as sweep_err:
        logger.warning('ServeIt sweep failed in %s: %s', wl_ns, sweep_err)
        sweep_ok = False
    finally:
        if kubeconfig_path:
            try:
                os.unlink(kubeconfig_path)
            except OSError:
                pass
    if sweep_ok:
        return {'ok': True, 'message': 'Deleted: ServeIt workloads', 'namespace': wl_ns}
    return {'ok': False, 'error': 'Some ServeIt workloads could not be deleted (see log)', 'namespace': wl_ns}


_deletion_inflight = set()
_deletion_inflight_lock = threading.Lock()


def _delete_worker(instance_id: int, row: dict, backup: bool, release_restore: bool = False):
    try:
        _delete_instance_async(instance_id, row, backup)
    finally:
        with _deletion_inflight_lock:
            _deletion_inflight.discard(instance_id)
        if release_restore:
            _release_restore(instance_id)


def _start_delete_worker(row: dict, backup: bool, release_restore: bool = False) -> bool:
    instance_id = row['id']
    with _deletion_inflight_lock:
        if instance_id in _deletion_inflight:
            return False
        _deletion_inflight.add(instance_id)
    try:
        threading.Thread(target=_delete_worker,
                         args=(instance_id, row, backup, release_restore),
                         daemon=True).start()
    except Exception:
        with _deletion_inflight_lock:
            _deletion_inflight.discard(instance_id)
        raise
    return True


def _claim_stalled_deletion(instance_id: int, expected_started_at: Optional[str]) -> bool:
    with get_db() as conn:
        row = conn.execute('SELECT delete_attempts FROM instances WHERE id = ?', (instance_id,)).fetchone()
        if row and (row[0] or 0) >= 3:
            conn.execute("UPDATE instances SET delete_requested = 0, status = 'error',"
                         " creation_error = 'Deletion stopped after repeated failures' WHERE id = ?",
                         (instance_id,))
            return False
        if expected_started_at is None:
            cur = conn.execute(
                "UPDATE instances SET delete_started_at = ?, delete_attempts = delete_attempts + 1 "
                "WHERE id = ? AND status = 'deleting' AND delete_started_at IS NULL",
                (datetime.now().isoformat(), instance_id))
        else:
            cur = conn.execute(
                "UPDATE instances SET delete_started_at = ?, delete_attempts = delete_attempts + 1 "
                "WHERE id = ? AND status IN ('deleting', 'error') AND delete_started_at = ?",
                (datetime.now().isoformat(), instance_id, expected_started_at))
        return cur.rowcount == 1


def _resume_rows(rows):
    """Re-queue stale deletion rows without duplicating live workers."""
    now = datetime.now()
    for row in rows:
        row = dict(row)
        if row['id'] in _deletion_inflight:
            continue
        try:
            started = datetime.fromisoformat(row.get('delete_started_at') or row['created_at'])
        except (TypeError, ValueError):
            continue
        if (now - started).total_seconds() < 900:
            continue
        started_at = row.get('delete_started_at')
        if not _claim_stalled_deletion(row['id'], started_at):
            continue
        with get_db() as conn:
            users = [entry['user_id'] for entry in conn.execute(
                'SELECT user_id FROM instance_access WHERE instance_id = ?', (row['id'],)).fetchall()]
        row['_affected_users'] = list({row.get('owner_id'), *users})
        _start_delete_worker(row, bool(row.get('delete_backup_requested', 1)))


def delete_instance(instance_id: int, owner_id: int, backup: bool = True) -> bool:
    if not _claim_restore(instance_id):
        return False
    try:
        result, worker_queued = _delete_instance_inner(instance_id, owner_id, backup)
    except Exception:
        _release_restore(instance_id)
        raise
    # Only a worker carrying release_restore=True may keep this claim;
    # anything else (no worker, or a foreign worker that does not hold
    # the claim) must release it here or the instance is pinned forever.
    if not worker_queued:
        _release_restore(instance_id)
    return result


def _delete_instance_inner(instance_id: int, owner_id: int, backup: bool = True):
    """Returns (accepted, worker_queued)."""
    with get_db() as conn:
        row = conn.execute(
            'SELECT * FROM instances WHERE id = ? AND owner_id = ?',
            (instance_id, owner_id)
        ).fetchone()
        if not row:
            return False, False
        row = dict(row)
        if row['status'] == 'deleting':
            if instance_id in _deletion_inflight:
                # A foreign worker (sweeper/cancellation) is running the
                # delete; it does not hold this claim, so the caller must
                # release it — reporting "queued" would pin the instance.
                return True, False
            try:
                started = datetime.fromisoformat(row.get('delete_started_at') or row['created_at'])
                stale = (datetime.now() - started).total_seconds() >= 900
            except (TypeError, ValueError):
                stale = False
            if stale and _claim_stalled_deletion(instance_id, row.get('delete_started_at')):
                with get_db() as conn:
                    fresh = conn.execute('SELECT * FROM instances WHERE id = ?', (instance_id,)).fetchone()
                    users = [entry['user_id'] for entry in conn.execute(
                        'SELECT user_id FROM instance_access WHERE instance_id = ?', (instance_id,)).fetchall()]
                if fresh:
                    row = dict(fresh)
                row['_affected_users'] = list({owner_id, *(entry['user_id'] for entry in users)})
                queued = False
                try:
                    queued = _start_delete_worker(row, bool(row.get('delete_backup_requested', 1)),
                                                  release_restore=True)
                except Exception as exc:
                    logger.exception('Failed to restart stalled delete for instance %s', instance_id)
                    _mark_delete_error(instance_id,
                                       f'Deletion could not be restarted: {exc}',
                                       terminal=False)
                    raise RuntimeError('Deletion could not be restarted') from exc
                return True, queued
            return True, False
        now = datetime.now().isoformat()
        claimed = conn.execute(
            "UPDATE instances SET status = 'deleting', delete_started_at = ?, "
            "delete_backup_requested = ?, delete_requested = 1, delete_attempts = 0 "
            "WHERE id = ? AND owner_id = ? AND status != 'deleting'",
            (now, int(bool(backup)), instance_id, owner_id)).rowcount
        if claimed:
            affected_users = [entry['user_id'] for entry in conn.execute(
                'SELECT user_id FROM instance_access WHERE instance_id = ?', (instance_id,)).fetchall()]
        else:
            # Concurrent transition took it; no worker queued by us.
            return True, False

    for user_id in {owner_id, *affected_users}:
        try:
            _invalidate_user_instances_cache(user_id)
        except Exception:
            logger.exception('Failed to invalidate user instances cache for user %s', user_id)

    row['_affected_users'] = list({owner_id, *affected_users})
    try:
        queued = _start_delete_worker(row, backup, release_restore=True)
    except Exception as exc:
        logger.exception('Failed to start delete worker for instance %s: %s', instance_id, exc)
        _mark_delete_error(instance_id, f'Deletion could not be started: {exc}', terminal=False)
        raise RuntimeError('Deletion could not be started') from exc
    if not queued:
        # A foreign worker registered first and does not hold this claim.
        return True, False
    return True, True


def _mark_delete_error(instance_id: int, reason: str, terminal: bool = False):
    # Note: never strip the launcher `<name>-auth` mirror secret here. The
    # instance may be running, or the deletion may be resumable by retry;
    # deleting the credential would brick backup/auth for a live instance.
    # The mirror is removed only on the terminal delete path (row deleted).
    with get_db() as conn:
        if terminal:
            conn.execute("UPDATE instances SET status = 'error', delete_requested = 0, creation_error = ? WHERE id = ?",
                         (reason, instance_id))
        else:
            conn.execute("UPDATE instances SET status = 'error', creation_error = ? WHERE id = ?",
                         (reason, instance_id))


def _delete_instance_async(instance_id: int, row: dict, backup: bool):
    ns = row['namespace']

    try:
        if backup and row.get('status') == 'creating':
            logger.warning('Backup skipped for instance %s: it has not started serving yet', instance_id)
            with get_db() as conn:
                conn.execute("UPDATE instances SET delete_backup_requested = 0 WHERE id = ?",
                             (instance_id,))
            backup = False
        if backup:
            result = _backup_instance_inner(instance_id, row['owner_id'])
            if result.get('ok'):
                with get_db() as conn:
                    conn.execute("UPDATE instances SET delete_backup_requested = 0 WHERE id = ?",
                                 (instance_id,))
                backup = False
            else:
                logger.error('Backup failed for instance %s: %s', instance_id, result.get('error'))
                _mark_delete_error(instance_id, f'Backup failed: {result.get("error") or "backup could not be verified"}')
                return
        if row.get('hosted_on') == 'target':
            with get_db() as conn:
                cluster_row = conn.execute('SELECT * FROM clusters WHERE id=?', (row['cluster_id'],)).fetchone()
            if not cluster_row:
                raise RuntimeError('Target cluster is unavailable')
            cluster = dict(cluster_row)
            config = _cluster_config(cluster, ns)
            target_ns = row['workload_namespace']
            if not row.get('preprovisioned_namespace'):
                ownership = _remote_kubectl(config, ['get','namespace',target_ns,'-o',
                    r'jsonpath={.metadata.labels.serveit\.io/managed}'], cluster.get('proxy'))
                if ownership.returncode != 0 and _is_namespace_notfound(ownership, target_ns):
                    # A cancelled create may never have provisioned the namespace; sweep any
                    # cluster-scoped prereqs that may have been applied before the crash.
                    _cancel_run = lambda args: _remote_kubectl(config, args, cluster.get('proxy'))
                    if not _sweep_cluster_scoped_prereqs(_cancel_run, target_ns, instance_id):
                        _mark_delete_error(instance_id,
                                           'Deletion refused: pre-provisioned namespace prereqs could not be cleaned',
                                           terminal=False)
                        return
                elif ownership.returncode != 0:
                    logger.error('Unable to check namespace ownership for remote instance %s', instance_id)
                    with get_db() as conn:
                        _mark_delete_error(instance_id, 'Deletion failed: ownership check failed', terminal=False)
                    return
                elif ownership.stdout.strip() != 'true':
                    logger.error('Refusing to delete remote instance %s: namespace %s is not verified as managed',
                                 instance_id, target_ns)
                    with get_db() as conn:
                        _mark_delete_error(instance_id, 'Deletion refused: ownership or cleanup could not be verified', terminal=True)
                    return
            for kind, name in [('deployment',row['deployment_name']),('service',row['service_name']),
                               ('pvc',row['pvc_name']),('serviceaccount',row['deployment_name']),
                               ('secret',row['deployment_name']+'-auth'),('secret',row['deployment_name']+'-kubeconfig')]:
                result = _remote_kubectl(config, ['delete',kind,name,'-n',target_ns,'--ignore-not-found=true'], cluster.get('proxy'))
                if result.returncode:
                    raise RuntimeError(f'Failed to delete target {kind}')
            if row.get('preprovisioned_namespace'):
                # Dedicated namespace we cannot delete outright — sweep any
                # ServeIt test workloads this instance created.
                remote_run = lambda args: _remote_kubectl(config, args, cluster.get('proxy'))
                if not _sweep_serveit_workloads(remote_run, target_ns, instance_id):
                    _mark_delete_error(instance_id,
                                       'Deletion refused: pre-provisioned namespace workloads could not be cleaned',
                                       terminal=False)
                    return
                if not _sweep_cluster_scoped_prereqs(remote_run, target_ns, instance_id):
                    _mark_delete_error(instance_id,
                                       'Deletion refused: pre-provisioned namespace prereqs (SCC/role bindings) could not be cleaned',
                                       terminal=False)
                    return
            if not row.get('preprovisioned_namespace'):
                result = _remote_kubectl(config, ['get','namespace',target_ns,'-o',
                    r'jsonpath={.metadata.labels.serveit\.io/managed}'], cluster.get('proxy'))
                if result.returncode == 0 and result.stdout.strip() == 'true':
                    cleanup_result = _cleanup_remote_cluster(row['kubeconfig_secret'], ns, target_ns, cluster.get('proxy'), instance_id=instance_id)
                    if cleanup_result not in ('deleted', 'absent'):
                        with get_db() as conn:
                            _mark_delete_error(instance_id, 'Deletion refused: ownership or cleanup could not be verified',
                                               terminal=(cleanup_result == 'unmanaged'))
                        return
                elif _is_namespace_notfound(result, target_ns):
                    pass
                elif result.returncode != 0:
                    logger.error('Unable to re-check namespace ownership for remote instance %s', instance_id)
                    with get_db() as conn:
                        _mark_delete_error(instance_id, 'Deletion failed: ownership check failed', terminal=False)
                    return
                else:
                    logger.error('Refusing to finish deletion of instance %s: namespace %s is no longer verified as managed',
                                 instance_id, target_ns)
                    with get_db() as conn:
                        _mark_delete_error(instance_id, 'Deletion refused: ownership or cleanup could not be verified', terminal=True)
                    return
            result = _kubectl(['delete','secret',row['deployment_name']+'-auth','-n',ns,'--ignore-not-found=true'])
            if result.returncode:
                raise RuntimeError('Failed to delete instance authentication Secret')
            with get_db() as conn:
                conn.execute('DELETE FROM instances WHERE id=?', (instance_id,))
            return

        for resource in [
            f"deployment/{row['deployment_name']}",
            f"service/{row['service_name']}",
            f"pvc/{row['pvc_name']}",
            f"serviceaccount/{row['deployment_name']}",
            f"role/{row['deployment_name']}-credentials",
            f"rolebinding/{row['deployment_name']}-credentials",
            f"secret/{row['deployment_name']}-auth",
            f"networkpolicy/{row['deployment_name']}-ingress",
            f"networkpolicy/{row['deployment_name']}-egress",
        ]:
            result = _kubectl(['delete', resource, '-n', ns, '--ignore-not-found=true'])
            if result.returncode:
                raise RuntimeError(f'Failed to delete {resource}')

        if _is_oc():
            route_result = _kubectl(['delete', 'route', f"{row['deployment_name']}-ui", '-n', ns,
                                      '--ignore-not-found=true'])
            if route_result.returncode:
                raise RuntimeError('Failed to delete instance route')

        if row.get('kubeconfig_secret'):
            try:
                scoped = bool(row.get('preprovisioned_namespace'))
                if row.get('cluster_id'):
                    with get_db() as conn:
                        cluster = conn.execute('SELECT workload_namespace FROM clusters WHERE id = ?',
                                               (row['cluster_id'],)).fetchone()
                        scoped = scoped or bool(cluster and cluster['workload_namespace'])
                if not scoped:
                    cluster_row = None
                    try:
                        with get_db() as conn:
                            cluster_row = conn.execute('SELECT proxy FROM clusters WHERE id = ?', (row.get('cluster_id'),)).fetchone()
                    except Exception:
                        pass
                    proxy = cluster_row['proxy'] if cluster_row else None
                    cleanup_result = _cleanup_remote_cluster(row['kubeconfig_secret'], ns, row.get('workload_namespace', ''), proxy, instance_id=instance_id)
                    if cleanup_result not in ('deleted', 'absent'):
                        with get_db() as conn:
                            _mark_delete_error(instance_id, 'Deletion refused: ownership or cleanup could not be verified',
                                               terminal=(cleanup_result == 'unmanaged'))
                        return
                else:
                    # Scoped/pre-provisioned namespace stays intact; sweep ServeIt workloads instead.
                    scoped_ns = row.get('workload_namespace', '')
                    if scoped_ns and scoped_ns != ns:
                        cfg = None
                        cluster = None
                        with get_db() as conn:
                            cluster_row = conn.execute('SELECT * FROM clusters WHERE id=?', (row.get('cluster_id'),)).fetchone()
                        if cluster_row:
                            cluster = dict(cluster_row)
                            try:
                                cfg = _cluster_config(cluster, ns)
                            except Exception as cfg_err:
                                logger.error('Unable to read kubeconfig for sweep in %s: %s', scoped_ns, cfg_err)
                        if not cfg:
                            _mark_delete_error(instance_id,
                                               'Deletion refused: remote credentials unavailable for sweep',
                                               terminal=False)
                            return
                        proxy = cluster.get('proxy')
                        remote_cfg_run = lambda args: _remote_kubectl(cfg, args, proxy)
                        if not _sweep_serveit_workloads(remote_cfg_run, scoped_ns, instance_id):
                            _mark_delete_error(instance_id,
                                               'Deletion refused: pre-provisioned namespace workloads could not be cleaned',
                                               terminal=False)
                            return
                        if not _sweep_cluster_scoped_prereqs(remote_cfg_run, scoped_ns, instance_id):
                            _mark_delete_error(instance_id,
                                               'Deletion refused: pre-provisioned namespace prereqs could not be cleaned',
                                               terminal=False)
                            return
            except Exception:
                logger.exception('Remote cleanup failed for instance %s', instance_id)
                raise
            # Per-instance scoped credentials can differ from the registration's
            # credentials and must not be left behind after deletion.
            with get_db() as conn:
                cluster = conn.execute('SELECT kubeconfig_secret, scan_kubeconfig_secret FROM clusters WHERE id = ?',
                                       (row.get('cluster_id'),)).fetchone()
                referenced = conn.execute('SELECT 1 FROM instances WHERE id != ? AND kubeconfig_secret = ?',
                                          (instance_id, row['kubeconfig_secret'])).fetchone()
            shared = cluster and row['kubeconfig_secret'] in (cluster['kubeconfig_secret'], cluster['scan_kubeconfig_secret'])
            if not shared and not referenced:
                result = _kubectl(['delete', 'secret', row['kubeconfig_secret'], '-n', ns, '--ignore-not-found=true'])
                if result.returncode:
                    raise RuntimeError('Failed to delete instance credential Secret')

        wl_ns = row.get('workload_namespace', '')
        if wl_ns and wl_ns != ns and not row.get('kubeconfig_secret') and row.get('target_cluster') in (None, '', 'local'):
            managed = _kubectl(['get', 'namespace', wl_ns, '-o',
                                r'jsonpath={.metadata.labels.serveit\.io/managed}'])
            if row.get('preprovisioned_namespace'):
                logger.info('Leaving administrator-preprovisioned local namespace %s intact', wl_ns)
                local_run = lambda args: _kubectl(args, timeout=60)
                if not _sweep_serveit_workloads(local_run, wl_ns, instance_id):
                    with get_db() as conn:
                        _mark_delete_error(instance_id,
                                           'Deletion refused: pre-provisioned namespace workloads could not be cleaned',
                                           terminal=False)
                    return
                local_run = lambda args: _kubectl(args, timeout=60)
                if not _sweep_cluster_scoped_prereqs(local_run, wl_ns, instance_id):
                    with get_db() as conn:
                        _mark_delete_error(instance_id,
                                           'Deletion refused: pre-provisioned namespace prereqs could not be cleaned',
                                           terminal=False)
                    return
            elif managed.returncode != 0 and _is_namespace_notfound(managed, wl_ns):
                logger.info('Namespace %s is already absent; sweeping cluster-scoped prereqs anyway', wl_ns)
                if not _sweep_cluster_scoped_prereqs(lambda args: _kubectl(args, timeout=60), wl_ns, instance_id):
                    with get_db() as conn:
                        _mark_delete_error(instance_id,
                                           'Deletion refused: namespace prereqs could not be cleaned',
                                           terminal=False)
                    return
            elif managed.returncode != 0:
                logger.error('Failed to check ownership of local namespace %s', wl_ns)
                with get_db() as conn:
                    _mark_delete_error(instance_id, 'Deletion failed: namespace check failed', terminal=False)
                return
            elif managed.stdout.strip() != 'true':
                logger.error('Refusing to delete unmanaged local namespace %s', wl_ns)
                with get_db() as conn:
                    _mark_delete_error(instance_id, 'Deletion refused: ownership or cleanup could not be verified', terminal=True)
                return
            else:
                if not _sweep_cluster_scoped_prereqs(lambda args: _kubectl(args, timeout=60), wl_ns, instance_id):
                    with get_db() as conn:
                        _mark_delete_error(instance_id,
                                           'Deletion refused: namespace prereqs could not be cleaned',
                                           terminal=False)
                    return
        if row.get('target_cluster') in (None, '', 'local'):
            if _namespace_has_other_instances(wl_ns, instance_id):
                logger.info('Leaving namespace %s intact: another active instance shares it', wl_ns)
                _mark_delete_error(instance_id,
                                   'Deletion refused: namespace is shared with another active instance',
                                   terminal=False)
                return
            _serveit_component_labels = {'serveit-test', 'serveit-prereq', 'serveit-benchmark',
                                         'pd-disaggregation', 'serveit-instance', 'storage'}
            # 'all' works on every cluster; pull CRD-backed types separately so missing CRDs don't fail the whole call.
            kinds = ('all', 'pvc', 'serviceaccounts', 'cm', 'secrets', 'routes', 'ingresses',
                     'networkpolicies', 'rolebindings', 'roles', 'hpa', 'pdb', 'endpoints',
                     'resourceclaims', 'resourceclaimtemplates', 'podmonitors', 'lws')
            labels = []
            for kind in kinds:
                r = _kubectl(['get', kind, '-n', wl_ns,
                              '-o', 'jsonpath={range .items[*]}{.metadata.labels.component}{"\\n"}{end}'],
                             timeout=20)
                if r.returncode != 0:
                    err = (r.stderr or '').lower()
                    if "doesn't have a resource type" in err or 'no matches for kind' in err or 'not found' in err:
                        continue
                    logger.error('Failed to enumerate kind %s in %s: %s', kind, wl_ns, r.stderr)
                    with get_db() as conn:
                        _mark_delete_error(instance_id, 'Deletion refused: namespace contents could not be verified', terminal=False)
                    return
                for line in (r.stdout or '').splitlines():
                    line = line.rstrip('\n')
                    # An item with no component label emits an empty line —
                    # that is a foreign-unowned object and must block deletion.
                    labels.append(line if line.strip() else '__unlabeled__')
            foreign_bad = [l for l in labels if l not in _serveit_component_labels]
            if foreign_bad:
                logger.error('Refusing to delete namespace %s: foreign workloads present (%s)', wl_ns, foreign_bad)
                with get_db() as conn:
                    _mark_delete_error(instance_id, 'Deletion refused: namespace contains non-ServeIt workloads', terminal=False)
                return
            result = _kubectl(['delete', 'namespace', wl_ns, '--ignore-not-found=true'])
            if result.returncode:
                with get_db() as conn:
                    _mark_delete_error(instance_id, 'Deletion failed: namespace deletion failed', terminal=False)
                return
        # Remote instances skip the local namespace delete; the remote cleanup already handled it or failed closed.
    except Exception as e:
        logger.error(f"Error during async deletion of instance {instance_id}: {e}")
        _mark_delete_error(instance_id, f'Deletion failed: {e}')
    else:
        with get_db() as conn:
            conn.execute('DELETE FROM instances WHERE id = ?', (instance_id,))
    finally:
        for user_id in row.get('_affected_users', [row['owner_id']]):
            _invalidate_user_instances_cache(user_id)


def _cleanup_remote_cluster(kubeconfig_secret: str, namespace: str, workload_namespace: str, proxy: str = None, instance_id: int = None) -> str:
    """'deleted'/'absent' on success; 'unmanaged' terminal/shared; 'error' transient failure."""
    if not workload_namespace:
        return 'absent'
    import tempfile, base64
    r = _kubectl(['get', 'secret', kubeconfig_secret, '-n', namespace,
                  '-o', 'jsonpath={.data.kubeconfig}'])
    if r.returncode != 0 or not r.stdout.strip():
        logger.warning('Cannot read remote cleanup credential; leaving remote namespace %s intact', workload_namespace)
        return 'error'
    try:
        kubeconfig_data = base64.b64decode(r.stdout.strip()).decode()
    except Exception:
        logger.warning('Remote cleanup credential is invalid; leaving remote namespace %s intact', workload_namespace)
        return 'error'
    with tempfile.NamedTemporaryFile(mode='w', suffix='.kubeconfig', delete=False) as tmp:
        tmp.write(kubeconfig_data)
        tmp_path = tmp.name
    try:
        env = os.environ.copy()
        if proxy:
            env['HTTPS_PROXY'] = env['https_proxy'] = proxy
            env['HTTP_PROXY'] = env['http_proxy'] = proxy
        ownership = subprocess.run(['kubectl', '--kubeconfig', tmp_path, 'get', 'namespace',
                                   workload_namespace, '-o',
                                   'jsonpath={.metadata.labels.serveit\\.io/managed}'],
                                  capture_output=True, text=True, timeout=20, env=env)
        if _is_namespace_notfound(ownership, workload_namespace):
            # Namespace already gone — still sweep any cluster-scoped prereqs
            # that may have been applied before the namespace vanished.
            remote_run = lambda args: subprocess.run(['kubectl', '--kubeconfig', tmp_path] + args,
                                                     capture_output=True, text=True, timeout=30, env=env)
            if not _sweep_cluster_scoped_prereqs(remote_run, workload_namespace, instance_id):
                logger.warning('Cluster-scoped prereqs could not be cleaned for %s', workload_namespace)
            return 'absent'
        if ownership.returncode != 0:
            return 'error'
        if ownership.stdout.strip() != 'true':
            logger.warning('Leaving remote namespace %s intact: ownership is unknown or unmanaged', workload_namespace)
            return 'unmanaged'
        # Cluster-scoped prereqs carry the workload-namespace label, so they can
        # be cleaned up safely now.
        remote_run = lambda args: subprocess.run(['kubectl', '--kubeconfig', tmp_path] + args,
                                                 capture_output=True, text=True, timeout=30, env=env)
        if not _sweep_cluster_scoped_prereqs(remote_run, workload_namespace, instance_id):
            logger.warning('Cluster-scoped prereqs could not be verified for %s', workload_namespace)
            return 'error'
        # Same co-tenancy guard as the managed path before removing the namespace.
        if instance_id is not None and _namespace_has_other_instances(workload_namespace, instance_id):
            logger.warning('Leaving namespace %s intact: another instance shares it', workload_namespace)
            return 'error'
        # Verify the namespace holds no foreign workloads before removing it (remote path).
        _serveit_component_labels = {'serveit-test', 'serveit-prereq', 'serveit-benchmark',
                                     'pd-disaggregation', 'serveit-instance', 'storage'}
        remote_labels = []
        for kind in ('all', 'pvc', 'serviceaccounts', 'cm', 'secrets', 'routes', 'ingresses',
                     'networkpolicies', 'rolebindings', 'roles', 'hpa', 'pdb', 'endpoints',
                     'resourceclaims', 'resourceclaimtemplates', 'podmonitors', 'lws'):
            r = subprocess.run(['kubectl', '--kubeconfig', tmp_path, 'get', kind, '-n', workload_namespace,
                                '-o', 'jsonpath={range .items[*]}{.metadata.labels.component}{"\\n"}{end}'],
                               capture_output=True, text=True, timeout=20, env=env)
            if r.returncode != 0:
                err = (r.stderr or '').lower()
                if "doesn't have a resource type" in err or 'no matches for kind' in err or 'not found' in err:
                    continue
                logger.error('Failed to enumerate kind %s in %s: %s', kind, workload_namespace, r.stderr)
                return 'error'
            for line in (r.stdout or '').splitlines():
                line = line.rstrip('\n')
                remote_labels.append(line if line.strip() else '__unlabeled__')
        remote_foreign = [l for l in remote_labels if l not in _serveit_component_labels]
        if remote_foreign:
            logger.error('Refusing to delete remote namespace %s: foreign workloads present (%s)', workload_namespace, remote_foreign)
            return 'error'
        namespace_result = subprocess.run(['kubectl', '--kubeconfig', tmp_path, 'delete', 'namespace',
                              workload_namespace, '--ignore-not-found=true', '--request-timeout=30s'],
                             capture_output=True, text=True, timeout=60, env=env)
        if namespace_result.returncode:
            logger.warning('Failed to delete remote workload namespace %s', workload_namespace)
            return 'error'
        return 'deleted'
    finally:
        os.unlink(tmp_path)


_instances_cache = {}
_degraded_instances = {}
_instances_cache_lock = threading.Lock()
_instances_inflight = {}
_INSTANCES_CACHE_TTL = 30
_INSTANCES_LOAD_WAIT = 35


def _invalidate_user_instances_cache_locked(owner_id: int):
    for key in [key for key in _instances_cache if key[0] == owner_id]:
        _instances_cache.pop(key, None)
    for key in [key for key in _instances_inflight if key[0] == owner_id]:
        _instances_inflight[key]['invalidated'] = True


def _invalidate_user_instances_cache(owner_id: int):
    with _instances_cache_lock:
        _invalidate_user_instances_cache_locked(owner_id)


_STATUS_TIMEOUT = 15


def _authorized_instance_snapshot(owner_id, cluster_id):
    """Read current visibility on every request, including across workers."""
    with get_db() as conn:
        rows = conn.execute('''
            SELECT DISTINCT i.id, CASE WHEN i.owner_id = ? THEN 1 ELSE 0 END AS is_owner
            FROM instances i LEFT JOIN instance_access ia
              ON i.id = ia.instance_id AND ia.user_id = ?
            WHERE (i.owner_id = ? OR ia.user_id = ?)
              AND (? IS NULL OR i.cluster_id = ?)
        ''', (owner_id, owner_id, owner_id, owner_id, cluster_id, cluster_id)).fetchall()
    return {row['id']: bool(row['is_owner']) for row in rows}


def _get_pod_status_for_instance(inst: dict, cluster_sc: dict) -> dict:
    """Get pod status for a single instance via kubectl (runs in thread pool)."""
    inst.pop('kubeconfig_secret', None)
    cmd = 'kubectl'
    if not inst.get('storage_class'):
        inst['storage_class'] = cluster_sc.get(inst.get('cluster_id'), '')
    # Check key availability in parallel with the other instances; the key is
    # fetched again and authorized when the owner actually requests it.
    try:
        inst['api_key_available'] = _instance_secret_exists(inst, timeout=5) if inst.get('is_owner') else False
    except (OSError, RuntimeError, subprocess.TimeoutExpired):
        logger.warning('Unable to check API key availability for %s', inst.get('id'))
        inst['api_key_available'] = False
    inst.pop('auto_login_token', None)

    if inst.get('status') == 'deleting':
        inst['pod_status'] = 'Deleting'
        return inst
    if inst.get('status') == 'error':
        inst['pod_status'] = 'Error'
        return inst

    last_known = inst.get('status', 'Unknown').capitalize()
    if last_known == 'Creating':
        last_known = 'Pending'
    elif last_known not in ('Running', 'Pending', 'Error', 'Failed', 'Unknown'):
        last_known = 'Unknown'

    cluster = None
    remote_config = None
    def run_status(args):
        nonlocal cluster, remote_config
        if inst.get('hosted_on') != 'target':
            return subprocess.run([cmd] + args, capture_output=True, text=True, timeout=_STATUS_TIMEOUT)
        if cluster is None:
            with get_db() as conn:
                cluster_row = conn.execute('SELECT * FROM clusters WHERE id=?', (inst['cluster_id'],)).fetchone()
            if not cluster_row:
                raise RuntimeError('Target cluster unavailable')
            cluster = dict(cluster_row)
            remote_config = _cluster_config(cluster, inst['namespace'])
        return _remote_kubectl(remote_config, args, cluster.get('proxy'), timeout=_STATUS_TIMEOUT)
    target_ns = inst['workload_namespace'] if inst.get('hosted_on') == 'target' else inst['namespace']
    try:
        r = run_status(['get', 'pod', '-l', f"app={inst['deployment_name']}",
             '-n', target_ns,
             '-o', 'jsonpath={.items[0].status.phase}:{.items[0].status.containerStatuses[0].state.waiting.reason}:{.items[0].status.containerStatuses[0].restartCount}'])
    except subprocess.TimeoutExpired:
        logger.warning(f"Pod status TIMEOUT for {inst['deployment_name']}, using last known: {last_known}")
        inst['pod_status'] = last_known
        return inst

    if r.returncode != 0:
        logger.warning(f"Pod status FAILED for {inst['deployment_name']}: rc={r.returncode} stderr={r.stderr.strip()}")
        inst['pod_status'] = last_known
        return inst

    raw = r.stdout.strip()
    parts = raw.split(':')
    phase = parts[0] if parts else ''
    waiting_reason = parts[1] if len(parts) > 1 else ''
    restarts = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
    if waiting_reason in ('CrashLoopBackOff', 'Error', 'ImagePullBackOff'):
        inst['pod_status'] = waiting_reason
    elif phase == 'Running' and restarts > 2:
        inst['pod_status'] = 'CrashLoop'
    elif phase in ('Terminating', 'Pending', 'Failed', 'Succeeded', 'Running'):
        inst['pod_status'] = phase
    elif not raw or not phase:
        try:
            dep_r = run_status(['get', 'deployment', inst['deployment_name'],
                 '-n', target_ns, '--ignore-not-found', '-o', 'name'])
            if dep_r.returncode == 0 and not dep_r.stdout.strip():
                inst['pod_status'] = 'Deleted'
            elif dep_r.returncode == 0:
                inst['pod_status'] = 'Starting'
            else:
                inst['pod_status'] = 'Unknown'
        except subprocess.TimeoutExpired:
            inst['pod_status'] = 'Unknown'
    else:
        inst['pod_status'] = phase or 'Unknown'

    if inst.get('hosted_on') == 'target' and inst['pod_status'] == 'Running':
        try:
            ready = run_status(['get', 'deployment', inst['deployment_name'], '-n', target_ns,
                                '-o', 'jsonpath={.status.readyReplicas}'])
            if ready.returncode or not ready.stdout.strip().isdigit() or int(ready.stdout.strip()) < 1:
                inst['pod_status'] = 'Starting'
        except (subprocess.TimeoutExpired, RuntimeError):
            inst['pod_status'] = 'Starting'

    if inst.get('hosted_on') != 'target' and not inst.get('service_url') and inst['pod_status'] == 'Running':
        try:
            r = subprocess.run(
                [cmd, 'get', 'route', f"{inst['deployment_name']}-ui", '-n', inst['namespace'],
                 '-o', 'jsonpath={.spec.host}'],
                capture_output=True, text=True, timeout=_STATUS_TIMEOUT)
            if r.returncode == 0 and r.stdout.strip():
                inst['service_url'] = f"https://{r.stdout.strip()}"
                with get_db() as conn:
                    conn.execute('UPDATE instances SET service_url = ? WHERE id = ?',
                                 (inst['service_url'], inst['id']))
        except Exception:
            pass

    return inst


def _request_instances_refresh_locked(key):
    """Invalidate an older in-flight snapshot and retain it for degraded reads."""
    cached = _instances_cache.pop(key, None)
    if cached:
        if len(_degraded_instances) >= 64:
            _degraded_instances.pop(next(iter(_degraded_instances)))
        _degraded_instances[key] = cached['data']
    active = _instances_inflight.get(key)
    return active['event'] if active is not None else None


def invalidate_instances_cache(owner_id: int, cluster_id: int = None):
    with _instances_cache_lock:
        _request_instances_refresh_locked((owner_id, cluster_id))


def _degraded_instance_cache(owner_id: int, cluster_id: int = None, cache_key=None):
    """Return the last known entries still authorized now, else an empty list."""
    cache_key = cache_key or (owner_id, cluster_id)
    with _instances_cache_lock:
        cached = _instances_cache.get(cache_key) or {'data': _degraded_instances.get(cache_key, [])}
    current = _authorized_instance_snapshot(owner_id, cluster_id)
    with _instances_cache_lock:
        return [row for row in cached['data']
                if row['id'] in current and bool(row.get('is_owner')) == current[row['id']]]


def _resume_stalled_deletions(owner_id: int):
    try:
        with get_db() as conn:
            rows = conn.execute(
                "SELECT * FROM instances WHERE owner_id = ? AND ((status = 'deleting' AND delete_started_at IS NOT NULL) "
                "OR (status = 'error' AND delete_requested = 1))",
                (owner_id,)).fetchall()
    except Exception as exc:
        logger.debug('Could not inspect stale instance deletions: %s', exc)
        return
    _resume_rows(rows)


def _resume_all_stalled_deletions():
    try:
        with get_db() as conn:
            rows = conn.execute(
                "SELECT * FROM instances WHERE (status = 'deleting' AND delete_started_at IS NOT NULL) "
                "OR (status = 'error' AND delete_requested = 1)").fetchall()
    except Exception as exc:
        logger.debug('Could not inspect stale instance deletions: %s', exc)
        return
    _resume_rows(rows)


_deletion_sweeper_started = False


def _start_deletion_sweeper():
    global _deletion_sweeper_started
    with _deletion_inflight_lock:
        if _deletion_sweeper_started:
            return
        _deletion_sweeper_started = True

    def sweep():
        while True:
            threading.Event().wait(15)
            try:
                _resume_all_stalled_deletions()
            except Exception as exc:
                logger.debug('Stalled deletion sweep failed: %s', exc)

    threading.Thread(target=sweep, daemon=True).start()


def list_instances(owner_id: int, cluster_id: int = None, force_refresh: bool = False) -> List[Dict]:
    _resume_stalled_deletions(owner_id)
    _start_deletion_sweeper()
    cache_key = (owner_id, cluster_id)
    # A forced caller waits out any snapshot that was already underway when
    # it arrived, then joins or starts a newer load. Existing readers are not
    # invalidated, so a stream of refresh requests cannot starve them.
    if force_refresh:
        with _instances_cache_lock:
            active_at_request = _request_instances_refresh_locked(cache_key)
        if active_at_request:
            # The just-published inflight snapshot is intentionally discarded so
            # a forced refresh starts a genuinely new snapshot.
            if not active_at_request.wait(timeout=_INSTANCES_LOAD_WAIT):
                return _degraded_instance_cache(owner_id, cluster_id, cache_key)
            with _instances_cache_lock:
                cached = _instances_cache.get(cache_key)
                if cached and cached.get('event') is active_at_request:
                    _instances_cache.pop(cache_key, None)
    stale = None
    while True:
        with _instances_cache_lock:
            cached = _instances_cache.get(cache_key)
            if cached and time.time() - cached['ts'] < _INSTANCES_CACHE_TTL:
                visible = {row['id']: bool(row.get('is_owner')) for row in cached['data']}
                active = None
                leader = False
                stale = (cached, visible)
            else:
                cached = None
                active = _instances_inflight.get(cache_key)
                if active is None:
                    active = {'event': threading.Event(), 'invalidated': False}
                    _instances_inflight[cache_key] = active
                    leader = True
                else:
                    leader = False
        if stale is not None:
            cached, visible = stale
            authorized = _authorized_instance_snapshot(owner_id, cluster_id)
            with _instances_cache_lock:
                current = _instances_cache.get(cache_key)
                if current is cached and visible == authorized:
                    return cached['data']
                if current is cached:
                    _instances_cache.pop(cache_key, None)
            stale = None
            continue
        if not leader:
            if not active['event'].wait(timeout=_INSTANCES_LOAD_WAIT):
                return _degraded_instance_cache(owner_id, cluster_id, cache_key)
            continue
        try:
            instances = _load_instances(owner_id, cluster_id)
            current = _authorized_instance_snapshot(owner_id, cluster_id)
            with _instances_cache_lock:
                visible = {row['id']: bool(row.get('is_owner')) for row in instances}
                if active['invalidated'] or visible != current:
                    # A change landed while the snapshot was loading. Cache
                    # only the entries authorized now, not the stale view.
                    instances = [row for row in instances
                                 if row['id'] in current and bool(row.get('is_owner')) == current[row['id']]]
                _instances_cache[cache_key] = {'ts': time.time(), 'data': instances, 'event': active['event']}
                _degraded_instances.pop(cache_key, None)
                return instances
        finally:
            with _instances_cache_lock:
                _instances_inflight.pop(cache_key, None)
                active['event'].set()


def _load_instances(owner_id: int, cluster_id: int = None) -> List[Dict]:
    with get_db() as conn:
        if cluster_id is not None:
            rows = conn.execute('''
                SELECT DISTINCT i.*,
                    CASE WHEN i.owner_id = ? THEN 1 ELSE 0 END as is_owner
                FROM instances i
                LEFT JOIN instance_access ia ON i.id = ia.instance_id AND ia.user_id = ?
                WHERE (i.owner_id = ? OR ia.user_id = ?)
                  AND i.cluster_id = ?
                ORDER BY i.created_at DESC
            ''', (owner_id, owner_id, owner_id, owner_id, cluster_id)).fetchall()
        else:
            rows = conn.execute('''
                SELECT DISTINCT i.*,
                    CASE WHEN i.owner_id = ? THEN 1 ELSE 0 END as is_owner
                FROM instances i
                LEFT JOIN instance_access ia ON i.id = ia.instance_id AND ia.user_id = ?
                WHERE (i.owner_id = ? OR ia.user_id = ?)
                ORDER BY i.created_at DESC
            ''', (owner_id, owner_id, owner_id, owner_id)).fetchall()

    cluster_info = {}
    with get_db() as conn:
        for cr in conn.execute('SELECT id, name, storage_class FROM clusters').fetchall():
            cluster_info[cr['id']] = {'name': cr['name'], 'storage_class': cr['storage_class'] or ''}
    cluster_sc = {k: v['storage_class'] for k, v in cluster_info.items()}

    raw_instances = []
    for row in rows:
        inst = dict(row)
        ci = cluster_info.get(inst.get('cluster_id'), {})
        inst['cluster_name'] = ci.get('name', 'local')
        raw_instances.append(inst)

    if not raw_instances:
        return []

    instances = []
    pool = ThreadPoolExecutor(max_workers=min(len(raw_instances), 8))
    try:
        futures = {pool.submit(_get_pod_status_for_instance, inst, cluster_sc): inst
                   for inst in raw_instances}
        completed = set()
        try:
            for future in as_completed(futures, timeout=_INSTANCES_LOAD_WAIT):
                inst = futures[future]
                try:
                    instances.append(future.result())
                except Exception:
                    inst.pop('auto_login_token', None)
                    inst.pop('kubeconfig_secret', None)
                    inst['pod_status'] = 'Unknown'
                    instances.append(inst)
                completed.add(future)
        except TimeoutError:
            logger.warning('Instance status snapshot exceeded %ss; returning remaining entries as unknown',
                           _INSTANCES_LOAD_WAIT)
        for future, inst in futures.items():
            if future in completed:
                continue
            future.cancel()
            # Workers may still mutate inst concurrently; copy via a fixed key
            # list instead of iterating the dict to avoid RuntimeError.
            safe_inst = dict((k, inst[k]) for k in ('id', 'name', 'display_name', 'owner_id', 'cluster_id',
                                        'namespace', 'workload_namespace', 'deployment_name',
                                        'pvc_name', 'service_name', 'service_url', 'status',
                                        'created_at', 'cluster_name', 'storage_class', 'is_owner',
                                        'target_cluster', 'hosted_on', 'api_key_available',
                                        'preprovisioned_namespace', 'storage_size', 'preset_gpus',
                                        'preset_nodes', 'creation_error')
                         if k in inst)
            safe_inst['pod_status'] = 'Unknown'
            instances.append(safe_inst)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    instances.sort(key=lambda x: x.get('created_at', ''), reverse=True)

    return instances
