"""Forward requests to remote instance Services through the Kubernetes API."""

import base64
import os
import re
import tempfile
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote
from urllib.parse import unquote

import requests
import yaml

from launcher.database import get_db
from launcher.instance_manager import _cluster_config, _validate_remote_origin, _minify_kubeconfig, _instance_token


def _rewrite_service_proxy_html(body, namespace, service, instance_id):
    service_prefix = '/api/v1/namespaces/' + namespace + '/services/http:' + service + ':5000/proxy'
    public_prefix = f'/instances/{instance_id}'
    for prefix in (service_prefix, quote(service_prefix, safe='/'), unquote(service_prefix)):
        body = body.replace((prefix + public_prefix + '/').encode(), (public_prefix + '/').encode())
    return body


def request_instance(instance, method, path, *, headers=None, data=None, files=None,
                     query='', stream=False, timeout=120, proxy_user=None,
                     to_path=None):
    """Send an HTTP request using only the selected, embedded kubeconfig credentials."""
    with get_db() as conn:
        row = conn.execute('SELECT * FROM clusters WHERE id=?', (instance['cluster_id'],)).fetchone()
    if not row:
        raise RuntimeError('Target cluster unavailable')
    cluster = dict(row)
    config = _minify_kubeconfig(yaml.safe_load(_cluster_config(cluster, instance['namespace'])))
    context = next(x['context'] for x in config['contexts'] if x['name'] == config['current-context'])
    endpoint = next(x['cluster'] for x in config['clusters'] if x['name'] == context['cluster'])
    _validate_remote_origin(endpoint.get('server'), 'cluster')
    if cluster.get('proxy'):
        _validate_remote_origin(cluster['proxy'], 'proxy')
    credential = next(x['user'] for x in config['users'] if x['name'] == context['user'])
    ns, service = instance['workload_namespace'], instance['service_name']
    if not all(isinstance(x, str) and len(x) <= 63 and re.fullmatch(r'[a-z0-9](?:[-a-z0-9]*[a-z0-9])?', x) for x in (ns, service)):
        raise ValueError('Invalid instance service configuration')
    if not path.startswith('/') or path.startswith('//') or any(x in path.split('/') for x in ('.', '..')):
        raise ValueError('Invalid instance path')
    url = endpoint['server'].rstrip('/') + '/api/v1/namespaces/' + ns + '/services/http:' + service + ':5000/proxy' + quote(path, safe='/')
    if query:
        url += '?' + query
    with tempfile.TemporaryDirectory(prefix='serveit-proxy-') as tmp, requests.Session() as client:
        client.trust_env = False
        verify = True
        if endpoint.get('certificate-authority-data'):
            ca = os.path.join(tmp, 'ca.pem')
            with open(ca, 'wb') as f:
                f.write(base64.b64decode(endpoint['certificate-authority-data'], validate=True))
            verify = ca
        elif endpoint.get('insecure-skip-tls-verify'):
            raise ValueError('Verified cluster TLS is required for the instance proxy')
        tls_name = endpoint.get('tls-server-name')
        if tls_name:
            # requests does not expose a per-request TLS server name. Do not
            # silently skip verification for DNS-rewritten kubeconfigs.
            from requests.adapters import HTTPAdapter
            class TLSNameAdapter(HTTPAdapter):
                def init_poolmanager(self, *args, **kwargs):
                    kwargs.update(assert_hostname=tls_name, server_hostname=tls_name)
                    return super().init_poolmanager(*args, **kwargs)
                def proxy_manager_for(self, proxy, **kwargs):
                    kwargs.update(assert_hostname=tls_name, server_hostname=tls_name)
                    return super().proxy_manager_for(proxy, **kwargs)
            client.mount('https://', TLSNameAdapter())
        request_headers = {k: v for k, v in (headers or {}).items()
                           if k.lower() not in ('x-serveit-proxy-auth', 'x-serveit-instance-authorization')}
        # The session prepares multipart uploads before signing so the exact
        # transmitted bytes, including the boundary, are authenticated.
        # Preserve the exact query bytes the instance will verify. requests may
        # normalize URL quoting while preparing it, so sign the prepared query.
        prepared = client.prepare_request(requests.Request(method, url, headers=request_headers, data=data, files=files))
        from urllib.parse import urlsplit
        prepared_query = urlsplit(prepared.url).query
        body = prepared.body or b''
        if isinstance(body, str):
            body = body.encode('utf-8')
        if not isinstance(body, bytes):
            raise ValueError('Unsupported streaming instance request')
        if not isinstance(proxy_user, str) or not proxy_user:
            raise ValueError('Proxy identity is required')
        from core.proxy_identity import issue_proxy_identity
        prepared.headers['X-ServeIt-Proxy-Auth'] = issue_proxy_identity(
            _instance_token(instance), method, path, f"/instances/{instance['id']}", proxy_user,
            authorization=prepared.headers.get('Authorization', ''), query=prepared_query, body=body,
            content_type=prepared.headers.get('Content-Type', ''))
        # Kubernetes consumes Authorization for its own authentication; carry
        # the instance's bearer separately and restore it after proxy validation.
        if 'Authorization' in prepared.headers:
            prepared.headers['X-ServeIt-Instance-Authorization'] = prepared.headers.pop('Authorization')
        if credential.get('token'):
            prepared.headers['Authorization'] = 'Bearer ' + credential['token']
        cert = None
        if credential.get('client-certificate-data') and credential.get('client-key-data'):
            cert = (os.path.join(tmp, 'client.pem'), os.path.join(tmp, 'key.pem'))
            for target, field in zip(cert, ('client-certificate-data','client-key-data')):
                fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, 'wb') as f:
                    f.write(base64.b64decode(credential[field], validate=True))
        proxies = {'https': cluster['proxy']} if cluster.get('proxy') else None
        if to_path:
            from launcher.instance_manager import BACKUP_ROOT
            root = BACKUP_ROOT.resolve()
            dest_resolved = Path(to_path).resolve()
            if root not in dest_resolved.parents and root != dest_resolved:
                raise RuntimeError('to_path must stay under the backup root')
        response = client.send(prepared, verify=verify, cert=cert, proxies=proxies,
                               timeout=timeout, allow_redirects=False, stream=to_path is not None)
        if to_path:
            import hashlib
            if response.status_code != 200:
                response.close()
                return SimpleNamespace(status_code=response.status_code,
                                       headers={k.lower(): v for k, v in response.headers.items()},
                                       md5=None)
            md5 = hashlib.md5()
            fd = os.open(to_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                with os.fdopen(fd, 'wb') as f:
                    for chunk in response.iter_content(chunk_size=256 * 1024):
                        f.write(chunk)
                        md5.update(chunk)
            finally:
                response.close()
            return SimpleNamespace(status_code=response.status_code,
                                   headers={k.lower(): v for k, v in response.headers.items()},
                                   md5=md5.hexdigest())
        # Read before deleting temporary TLS files and closing the session.
        body = response.content
        # The Kubernetes Service proxy rewrites root-relative href/src values
        # in HTML to its own API path. Those paths are not browser-accessible:
        # expose the authenticated Launcher prefix instead.
        if 'text/html' in response.headers.get('Content-Type', ''):
            response._content = _rewrite_service_proxy_html(body, ns, service, instance['id'])
        return response
