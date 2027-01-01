"""Hosted launcher MCP server using each caller's launcher session."""

import os
import sys
import threading
from contextvars import ContextVar
from typing import Any

# Ensure repo root is on sys.path for `python core/mcp/launcher_server.py` script mode.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import requests

try:
    from mcp.server.fastmcp import FastMCP
except (ImportError, ModuleNotFoundError):

    class FastMCP:  # fallback shim for mcp>=2 (tests only)
        def __init__(self, name, *a, instructions=None, **kw):
            self.name = name
            self.instructions = instructions
            self._tools = {}

        def tool(self, *a, **kw):
            def decorator(fn):
                self._tools[fn.__name__] = fn
                return fn
            return decorator

        def streamable_http_app(self):
            from starlette.applications import Starlette
            from starlette.responses import JSONResponse
            from starlette.routing import Route

            _self = self

            async def _mcp(request):
                try:
                    body = await request.json()
                except Exception:
                    body = {}
                if isinstance(body, dict) and body.get("method") == "initialize":
                    return JSONResponse({
                        "jsonrpc": "2.0",
                        "id": body.get("id"),
                        "result": {
                            "serverInfo": {"name": _self.name},
                            "protocolVersion": (body.get("params") or {}).get("protocolVersion", "2025-03-26"),
                            "capabilities": {},
                        },
                    })
                jid = body.get("id") if isinstance(body, dict) else 1
                return JSONResponse({"jsonrpc": "2.0", "id": jid, "result": {}})

            return Starlette(routes=[Route("/mcp", endpoint=_mcp, methods=["POST", "GET"])])

        def run(self, *a, **kw):
            pass


from starlette.responses import JSONResponse

mcp = FastMCP('serveit-launcher', stateless_http=True, json_response=True,
    instructions='Manage clusters and instances using the authenticated launcher account. '
                 'A cluster scan reports point-in-time inventory; instance creation is asynchronous.')
_session = ContextVar('launcher_session', default=None)
_thread = threading.local()


def _loopback_base() -> str:
    return f'http://127.0.0.1:{os.environ.get("SERVEIT_PORT", "5000")}'


def _request(method: str, path: str, **kwargs) -> Any:
    cookie = _session.get()
    if not cookie:
        raise RuntimeError('Launcher session required')
    client = getattr(_thread, 'client', None)
    if client is None:
        client = requests.Session()
        client.trust_env = False
        _thread.client = client
    response = client.request(method, _loopback_base() + path,
        headers={'Cookie': 'session=' + cookie, 'Origin': _loopback_base()},
        timeout=120, allow_redirects=False, **kwargs)
    if response.status_code in (301, 302, 303, 307, 308, 401):
        raise RuntimeError('Launcher session expired or access was denied')
    if response.status_code >= 400:
        try:
            data = response.json()
            message = data.get('error', 'Launcher request failed')
            missing = data.get('permission_check', {}).get('missing', [])
            if missing:
                message += ': ' + ', '.join(f"{item['verb']} {item['resource']}{'.' + item['group'] if item['group'] else ''} ({item['status']})" for item in missing)
        except ValueError:
            message = 'Launcher request failed'
        raise RuntimeError(str(message))
    if 'yaml' in response.headers.get('content-type', ''):
        return response.text
    return response.json()


@mcp.tool()
def list_clusters() -> list[dict[str, Any]]:
    """List clusters visible to the authenticated launcher user."""
    clusters = _request('GET', '/api/clusters')
    return [{k: v for k, v in item.items() if k not in ('kubeconfig_secret', 'scan_kubeconfig_secret', 'proxy', 'scan_data')} for item in clusters]


@mcp.tool()
def list_instances(cluster_id: int | None = None) -> list[dict[str, Any]]:
    """List accessible instances, optionally filtered by cluster ID."""
    data = _request('GET', '/api/instances', params={'cluster_id': cluster_id} if cluster_id else {})
    return [{k: v for k, v in item.items() if k not in ('auto_login_token', 'kubeconfig_secret')} for item in data]


@mcp.tool()
def list_engine_options() -> dict:
    """List every engine option ServeIt accepts in a recipe-request `engine:` block.

    The manifest is generated from the same registry the API exposes at
    GET /api/engine-options and the UI renders its Advanced settings from.
    Adding a new option to core/engine_options.py makes it appear here
    automatically.
    """
    import importlib.util as _il
    import os as _os
    _path = _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))), 'core', 'engine_options.py')
    _spec = _il.spec_from_file_location('serveit_engine_options', _path)
    _mod = _il.module_from_spec(_spec)
    sys.modules['serveit_engine_options'] = _mod
    _spec.loader.exec_module(_mod)
    return _mod.manifest()


@mcp.tool()
def scan_cluster(cluster_id: int, format: str = 'json') -> Any:
    """Run a fresh scan of an owned cluster, including available GPU counts.

    format='json' returns the summary; format='yaml' returns the full
    serveit.cluster-scan v1 document (all nodes, storage classes, infra
    versions) as YAML text.
    """
    if format not in ('json', 'yaml'):
        raise RuntimeError("format must be 'json' or 'yaml'")
    return _request('POST', f'/api/clusters/{cluster_id}/scan', json={}, params={'format': format})


@mcp.tool()
def get_cluster_inventory(cluster_id: int) -> dict:
    """Read the most recently cached scan for an owned cluster."""
    return _request('GET', f'/api/clusters/{cluster_id}/scan')


@mcp.tool()
def apply_recipe(cluster_id: int, recipe: str, dry_run: bool = False) -> Any:
    """Apply a serveit.recipe-request document to a registered cluster.

    recipe is the full YAML or JSON document (serveit.recipe-request v1).
    dry_run=True validates and scans only — nothing is deployed. Real runs
    return a run_id; poll get_apply_recipe_status; fetch results with
    get_apply_recipe_measurements.
    """
    if not isinstance(recipe, str) or not recipe.strip():
        raise RuntimeError('recipe must be the YAML/JSON document text')
    params = {'dry_run': '1'} if dry_run else {}
    return _request('POST', f'/api/clusters/{cluster_id}/apply-recipe', data=recipe,
                    params=params, headers={'Content-Type': 'application/x-yaml'})


@mcp.tool()
def get_apply_recipe_status(cluster_id: int, request_id: str) -> dict:
    """Poll the status of a recipe-request applied earlier."""
    from urllib.parse import quote
    return _request('GET', f'/api/clusters/{cluster_id}/apply-recipe/' + quote(str(request_id), safe=''))


@mcp.tool()
def get_apply_recipe_measurements(cluster_id: int, run_id: int, include_simulated: bool = False) -> dict:
    """Download the measurement bundle for a recipe-request run."""
    params = {'include_simulated': 'true'} if include_simulated else {}
    return _request('GET', f'/api/clusters/{cluster_id}/apply-recipe/{run_id}/measurements',
                    params=params)


@mcp.tool()
def discover_workload_namespaces(api_url: str, username: str, password: str,
                                 ca_certificate: str | None = None, insecure_tls: bool = False,
                                 proxy: str | None = None) -> dict:
    """Find namespaces where the supplied OpenShift user has deployment permissions."""
    return _request('POST', '/api/clusters/discover-namespaces', json={'proxy': proxy,
        'login': {'server': api_url, 'username': username, 'password': password,
                  'ca_certificate': ca_certificate, 'insecure_tls': insecure_tls}})


@mcp.tool()
def create_cluster(name: str, api_url: str, username: str, password: str,
                   ca_certificate: str | None = None, insecure_tls: bool = False,
                   proxy: str | None = None, storage_class: str | None = None,
                   workload_namespace: str | None = None) -> dict:
    """Register an OpenShift cluster using username/password; the password is not stored."""
    return _request('POST', '/api/clusters', json={'name': name, 'remote': True,
        'storage_class': storage_class, 'workload_namespace': workload_namespace, 'proxy': proxy, 'login': {'server': api_url,
        'username': username, 'password': password, 'ca_certificate': ca_certificate,
        'insecure_tls': insecure_tls}})


@mcp.tool()
def reconnect_cluster(cluster_id: int, username: str, password: str,
                      ca_certificate: str | None = None, insecure_tls: bool = False,
                      workload_namespace: str | None = None) -> dict:
    """Refresh an owned OpenShift cluster's expired login token."""
    return _request('POST', f'/api/clusters/{cluster_id}/reconnect', json={'username': username,
        'password': password, 'ca_certificate': ca_certificate, 'insecure_tls': insecure_tls,
        'workload_namespace': workload_namespace})


@mcp.tool()
def create_instance(cluster_id: int, name: str, preset_gpus: int | None = None,
                    preset_nodes: list[str] | None = None, storage_size: int | None = None,
                    storage_class: str | None = None, workload_namespace: str | None = None) -> dict:
    """Create an instance; omit the namespace for an automatic default or provide an override."""
    return _request('POST', '/api/instances', json={'cluster_id': cluster_id, 'name': name,
        'preset_gpus': preset_gpus, 'preset_nodes': preset_nodes,
        'storage_size': storage_size, 'storage_class': storage_class, 'workload_namespace': workload_namespace})


@mcp.tool()
def validate_benchmark_job(instance_id: int, document: dict[str, Any]) -> dict:
    """Assess a complete benchmark job handoff without storing it.

    Pass {"instance_id": 17, "document": <job object>}, replacing 17 with an
    accessible instance ID. See docs/contracts.md for examples.
    Check ready_to_execute and blockers before prepare/start. This assesses one
    exact benchmark, not an optimizer search.
    """
    return _request('POST', f'/api/instances/{instance_id}/benchmark-jobs/validate', json=document)


@mcp.tool()
def prepare_benchmark_job(instance_id: int, document: dict[str, Any]) -> dict:
    """Store the validated document idempotently without starting it.

    Pass instance_id and document; use a new request_id if contents change.
    """
    return _request('POST', f'/api/instances/{instance_id}/benchmark-jobs', json=document)


@mcp.tool()
def get_benchmark_job(instance_id: int, request_id: str) -> dict:
    """Poll a handoff by instance_id and request_id; inspect status and error."""
    from urllib.parse import quote
    return _request('GET', f'/api/instances/{instance_id}/benchmark-jobs/' + quote(request_id, safe=''))


@mcp.tool()
def start_benchmark_job(instance_id: int, request_id: str) -> dict:
    """Start an executable handoff by instance_id and request_id; returns run_id."""
    from urllib.parse import quote
    return _request('POST', f'/api/instances/{instance_id}/benchmark-jobs/' + quote(request_id, safe='') + '/start', json={})


@mcp.tool()
def get_benchmark_job_measurements(instance_id: int, request_id: str) -> dict:
    """Fetch measurements by instance_id and request_id after job completion."""
    from urllib.parse import quote
    return _request('GET', f'/api/instances/{instance_id}/benchmark-jobs/' + quote(request_id, safe='') + '/measurements')


@mcp.tool()
def delete_benchmark_job(instance_id: int, request_id: str) -> dict:
    """Delete a non-running handoff by instance_id and request_id."""
    from urllib.parse import quote
    return _request('DELETE', f'/api/instances/{instance_id}/benchmark-jobs/' + quote(request_id, safe=''))


@mcp.tool()
def delete_cluster(cluster_id: int) -> dict:
    """Delete an owned cluster and its instances."""
    return _request('DELETE', f'/api/clusters/{cluster_id}')


@mcp.tool()
def delete_instance(instance_id: int, backup: bool = True) -> dict:
    """Delete an owned instance, optionally requesting its backup."""
    return _request('DELETE', f'/api/instances/{instance_id}', params={'backup': '1' if backup else '0'})


@mcp.tool()
def cleanup_instance(instance_id: int) -> dict:
    """Remove workload resources in an owned instance's workload namespace."""
    return _request('POST', f'/api/instances/{instance_id}/cleanup', json={})


def hosted_app():
    inner = mcp.streamable_http_app()

    async def app(scope, receive, send):
        if scope['type'] != 'http':
            return await inner(scope, receive, send)
        headers = {k.lower(): v for k, v in scope.get('headers', [])}
        auth = headers.get(b'authorization', b'')
        cookie = auth[7:].decode('utf-8', 'replace') if auth.lower().startswith(b'bearer ') else ''
        if not cookie or any(c in cookie for c in '\r\n;'):
            return await JSONResponse({'error': 'launcher_session_required'}, status_code=401,
                headers={'WWW-Authenticate': 'Bearer'})(scope, receive, send)
        import anyio
        def validate():
            with requests.Session() as client:
                client.trust_env = False
                return client.get(_loopback_base() + '/api/clusters',
                    headers={'Cookie': 'session=' + cookie}, timeout=20, allow_redirects=False)
        try:
            response = await anyio.to_thread.run_sync(validate)
        except requests.RequestException:
            return await JSONResponse({'error': 'launcher_unavailable'}, status_code=503)(scope, receive, send)
        if response.status_code != 200 or 'application/json' not in response.headers.get('Content-Type', ''):
            return await JSONResponse({'error': 'launcher_session_invalid'}, status_code=401,
                headers={'WWW-Authenticate': 'Bearer'})(scope, receive, send)
        if scope.get('method') == 'POST':
            body = bytearray()
            while True:
                message = await receive()
                if message['type'] != 'http.request':
                    return await JSONResponse({'error': 'invalid_request'}, status_code=400)(scope, receive, send)
                body.extend(message.get('body', b''))
                if len(body) > 1024 * 1024:
                    return await JSONResponse({'error': 'request_too_large'}, status_code=413)(scope, receive, send)
                if not message.get('more_body'):
                    break
            consumed = False
            original_receive = receive

            async def replay():
                nonlocal consumed
                if not consumed:
                    consumed = True
                    return {'type': 'http.request', 'body': bytes(body), 'more_body': False}
                return await original_receive()

            receive = replay
        marker = _session.set(cookie)
        try:
            await inner(scope, receive, send)
        finally:
            _session.reset(marker)
    return app


if __name__ == '__main__':
    import uvicorn
    uvicorn.run(hosted_app(), host='127.0.0.1', port=int(os.environ.get('SERVEIT_MCP_PORT', '8765')))
