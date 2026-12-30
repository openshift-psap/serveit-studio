"""Thanos reachability probe for remote clusters.

Runs at cluster registration (hard gate) and at instance provisioning
(re-check) so a cluster registered with the scoped / least-privilege
RBAC template is always verified against the platform monitoring stack the
same way the optimizer reaches it at benchmark time: discover
thanos-querier / prometheus services through the workload kubeconfig,
port-forward to the best candidate, and query the API.

No thanos URL is ever configured — the reachable endpoint is the
port-forward itself. "Configure thanos" here means "prove it works and
record the verdict on the cluster" (thanos_status / thanos_detail /
thanos_checked_at on the clusters table, rendered as a badge in the UI).
"""

import json
import os
import shutil
import socket
import ssl
import subprocess
import tempfile
import time
import urllib.request
from datetime import datetime


_MONITORING_NAMESPACES = ('openshift-monitoring', 'openshift-user-workload-monitoring')


def _env_with_proxy(proxy):
    env = os.environ.copy()
    if proxy:
        env['HTTPS_PROXY'] = env['https_proxy'] = proxy
        env['HTTP_PROXY'] = env['http_proxy'] = proxy
    return env


def _collect_services(payload):
    out = []
    for svc in payload.get('items', []):
        meta = svc.get('metadata', {})
        name = meta.get('name', '')
        ns = meta.get('namespace', '')
        if 'thanos-querier' not in name and 'prometheus' not in name:
            continue
        for p in svc.get('spec', {}).get('ports', []):
            out.append((ns, name, p.get('port'), p.get('name', '')))
    return out


def _discover_services(env, kubeconfig_path):
    """Return (candidates, warnings); candidates are (ns, name, port, port_name)."""
    warnings = []
    try:
        r = subprocess.run(['kubectl', '--kubeconfig', kubeconfig_path, 'get', 'svc', '-A', '-o', 'json'],
                           capture_output=True, text=True, timeout=15, env=env, check=False)
    except Exception as e:
        warnings.append(f'get svc -A raised: {e}')
        r = None
    if r is not None and r.returncode == 0:
        try:
            return _collect_services(json.loads(r.stdout)), warnings
        except json.JSONDecodeError:
            warnings.append('failed to parse Services across namespaces')

    candidates = []
    for ns in _MONITORING_NAMESPACES:
        r2 = subprocess.run(['kubectl', '--kubeconfig', kubeconfig_path, 'get', 'svc', '-n', ns, '-o', 'json'],
                            capture_output=True, text=True, timeout=15, env=env, check=False)
        if r2.returncode == 0:
            try:
                candidates.extend(_collect_services(json.loads(r2.stdout)))
            except json.JSONDecodeError:
                warnings.append(f'failed to parse Services in {ns}')
        else:
            warnings.append(f"cannot list services in {ns}: {(r2.stderr or '').strip()[:200]}")
    return candidates, warnings


def _sort_key(entry):
    ns, name, port, _ = entry
    port = port or 0
    if 'thanos-querier' in name:
        return (0, port)
    if 'user-workload' in ns:
        return (1, port)
    if 'openshift-monitoring' in ns:
        return (2, port)
    return (3, port)


def _mint_token(env, kubeconfig_path, namespace):
    if not namespace:
        return None
    try:
        r = subprocess.run(['kubectl', '--kubeconfig', kubeconfig_path, 'create', 'token', 'default',
                            '-n', namespace, '--duration=10m'],
                           capture_output=True, text=True, timeout=15, env=env, check=False)
    except Exception:
        return None
    return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else None


def _free_port():
    s = socket.socket()
    s.bind(('', 0))
    port = s.getsockname()[1]
    s.close()
    return port


def check_thanos(kubeconfig_data, proxy=None, workload_namespace=None) -> dict:
    """Probe the target cluster for a reachable thanos/prometheus HTTP API.

    Returns a JSON-serializable dict:
      reachable (bool), service ("ns/name:port" | None), error (str | None),
      warnings (list), checked_at (iso str)

    Never returns credentials; error text is truncated. Any internal failure
    fails closed (reachable=False) instead of raising — a probe bug must not
    crash registration with an opaque 500.
    """
    result = {'reachable': False, 'service': None, 'error': None, 'warnings': [],
              'checked_at': datetime.now().isoformat()}
    tmpdir = tempfile.mkdtemp(prefix='thanos-check-')
    kc_path = os.path.join(tmpdir, 'kubeconfig')
    try:
        with open(kc_path, 'w') as f:
            f.write(kubeconfig_data)
        os.chmod(kc_path, 0o600)
        env = _env_with_proxy(proxy)

        candidates, warnings = _discover_services(env, kc_path)
        result['warnings'] = warnings
        if not candidates:
            checked = ', '.join(_MONITORING_NAMESPACES)
            result['error'] = (f'no thanos-querier/prometheus services discovered '
                               f'(cluster-wide list denied or empty; checked {checked})')
            return result
        candidates.sort(key=_sort_key)

        bearer = _mint_token(env, kc_path, workload_namespace)
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        headers = {'Authorization': f'Bearer {bearer}'} if bearer else {}

        # Mirror the optimizer's port-forward fallback (core/orchestrator/runner.py):
        # try https+bearer, https anonymous, http anonymous.
        scheme_attempts = [('https', headers, 3, ctx), ('https', {}, 3, ctx), ('http', {}, 3, None)]
        for ns, name, port, _port_name in candidates[:6]:
            if not port:
                continue
            local_port = _free_port()
            pf = subprocess.Popen(
                ['kubectl', '--kubeconfig', kc_path, 'port-forward', '-n', ns,
                 f'svc/{name}', f'{local_port}:{port}'],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)
            try:
                deadline = time.time() + 12
                while time.time() < deadline:
                    if pf.poll() is not None:
                        break
                    for scheme, hdrs, timeout, scheme_ctx in scheme_attempts:
                        try:
                            req = urllib.request.Request(
                                f'{scheme}://localhost:{local_port}/api/v1/query?query=up',
                                headers=hdrs)
                            kw = {'timeout': timeout}
                            if scheme_ctx is not None:
                                kw['context'] = scheme_ctx
                            r = urllib.request.urlopen(req, **kw)
                            if r.status == 200:
                                result.update(reachable=True, service=f'{ns}/{name}:{port}')
                                return result
                        except Exception:
                            continue
                    time.sleep(0.5)
            finally:
                pf.terminate()
                try:
                    pf.wait(timeout=5)
                except Exception:
                    pf.kill()
        result['error'] = ('discovered thanos/prometheus services but none answered a metrics '
                           'query via port-forward (RBAC, monitoring stack down, or proxy)')
        return result
    except Exception as e:
        result['error'] = f'{type(e).__name__}: {str(e)[:200]}'
        return result
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def thanos_fix_hint() -> str:
    """Human-readable remediation, attached to registration/provisioning failures."""
    return ('Monitoring access is required for ServeIt to fill the vLLM Metrics tab and EPP tuning. '
            'Apply the scoped monitoring grant from docs/cluster-setup/README.md '
            '(the serveit-monitoring-* Role in openshift-monitoring: get/list services, endpoints, pods, '
            'and create pods/portforward) — or the generated manifest in '
            'docs/cluster-setup/serveit-scoped-rbac-example.yaml — then retry.')


def thanos_unreachable_error(probe: dict):
    """Build the PermissionCheckError raised when the probe fails (registration gate)."""
    from launcher.cluster_permissions import PermissionCheckError
    detail = probe.get('error') or 'unknown error'
    return PermissionCheckError({
        'missing': [{
            'group': '',
            'resource': 'pods/portforward -> thanos-querier',
            'verb': 'create',
            'namespace': 'openshift-monitoring',
            'status': 'unreachable',
        }],
        'scope': 'monitoring (thanos/prometheus)',
        'hint': f'{thanos_fix_hint()} Probe detail: {detail}',
    })
