"""MCP tools for an existing ServeIt instance and its launcher."""

import os
import sys
import importlib.util
import threading
import hmac
from contextvars import ContextVar
from typing import Any
from urllib.parse import urlsplit

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
# Credentials live in core/mcp/credentials.py — support both `python -m core.mcp.server`
# (package import) and `python core/mcp/server.py` (script) invocations.
try:
    from core.mcp.credentials import api_allowed as _api_allowed  # noqa: F401
    from core.mcp.credentials import mcp_tool_allowed as _mcp_tool_allowed  # noqa: F401
    from core.mcp.credentials import verify_mcp_credential as _verify  # noqa: F401
    import core.mcp.credentials as _credential_module
except ImportError:
    _credential_spec = importlib.util.spec_from_file_location(
        'serveit_mcp_credentials', os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), 'core', 'mcp', 'credentials.py'))
    _credential_module = importlib.util.module_from_spec(_credential_spec)
    _credential_spec.loader.exec_module(_credential_module)

import requests

try:
    from mcp.server.fastmcp import FastMCP
except (ImportError, ModuleNotFoundError):
    from types import SimpleNamespace as _SNS

    class FastMCP:  # fallback shim for mcp>=2 (tests only exercise credential + HTTP stubs)
        def __init__(self, name, *a, instructions=None, **kw):
            self.name = name
            self.instructions = instructions
            self._tools = {}

        def tool(self, *a, **kw):
            def decorator(fn):
                self._tools[fn.__name__] = fn
                return fn
            return decorator

        def remove_tool(self, name):
            self._tools.pop(name, None)

        async def list_tools(self):
            return [_SNS(name=n) for n in self._tools]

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


_hosted = os.environ.get('SERVEIT_MCP_TRANSPORT', 'stdio') == 'streamable-http'
mcp = FastMCP('serveit-studio', stateless_http=True, json_response=True, instructions=(
    'Use the ServeIt API workflow: inspect status and config, scan the cluster, configure, prepare '
    'storage and the test plan, start a run, then poll logs and results. '
    'Preparation, plan generation, start and resume automatically rescan the cluster. '
    'Storage setup and run start are asynchronous; check status and logs.'
))


class ServeItClient:
    def __init__(self, url: str, token: str = '', username: str = '', password: str = '', verify: bool = True):
        parsed = urlsplit(url)
        if parsed.scheme not in ('http', 'https') or not parsed.netloc or parsed.username or parsed.password:
            raise ValueError('Set a valid ServeIt URL without embedded credentials')
        self.url = url.rstrip('/')
        self.token = token
        self.username = username
        self.password = password
        self.verify = verify
        self.session = requests.Session()
        self.session.headers['Origin'] = f'{parsed.scheme}://{parsed.netloc}'
        self.authenticated = False

    def authenticate(self):
        if self.authenticated:
            return
        if self.token:
            # MCP API tokens authenticate individual requests, not browser login.
            self.session.headers['Authorization'] = 'Bearer ' + self.token
        elif self.username and self.password:
            response = self.session.post(self.url + '/login', data={'username': self.username, 'password': self.password},
                                         verify=self.verify, timeout=20, allow_redirects=False)
            response.raise_for_status()
        # Probe a protected JSON endpoint: a login redirect is not a successful login.
        response = self.session.get(self.url + '/api/version', verify=self.verify, timeout=20, allow_redirects=False)
        if response.status_code != 200 or 'application/json' not in response.headers.get('Content-Type', ''):
            raise RuntimeError('ServeIt authentication failed; check instance URL and credentials')
        self.authenticated = True

    def request(self, method: str, path: str, **kwargs) -> Any:
        self.authenticate()
        response = self.session.request(method, self.url + path, verify=self.verify,
                                        timeout=60, allow_redirects=False, **kwargs)
        if response.status_code in (301, 302, 303, 307, 308, 401, 403):
            self.authenticated = False
            raise RuntimeError('ServeIt session expired or access was denied')
        response.raise_for_status()
        content_type = response.headers.get('Content-Type', '')
        if 'yaml' in content_type:
            return response.text
        if 'application/json' not in content_type:
            raise RuntimeError('ServeIt returned a non-JSON response')
        return response.json()


_request_token = ContextVar('serveit_mcp_token', default=None)
_client_local = threading.local()


def _loopback_base() -> str:
    return f'http://127.0.0.1:{os.environ.get("SERVEIT_PORT", "5000")}'


def _client():
    global _instance
    if _hosted:
        token = _request_token.get()
        if not token:
            raise RuntimeError('Authenticated MCP request required')
        api_token = os.environ.get('SERVEIT_MCP_TOKEN') or os.environ.get('AUTO_LOGIN_TOKEN', '')
        if not api_token:
            # The hosted endpoint re-validates the caller's bearer on every
            # loopback request; without the signing key there is no path in.
            raise RuntimeError('Hosted MCP requires SERVEIT_MCP_TOKEN (or AUTO_LOGIN_TOKEN)')
        # Forward the caller's short-lived scoped credential, never the signing key.
        client = getattr(_client_local, 'client', None)
        if client is None or client.token != token:
            client = ServeItClient(_loopback_base(), token=token)
            _client_local.client = client
        return client
    if _instance is None:
        _instance = ServeItClient(os.environ.get('SERVEIT_URL', ''), os.environ.get('SERVEIT_TOKEN', ''),
            os.environ.get('SERVEIT_USERNAME', ''), os.environ.get('SERVEIT_PASSWORD', ''),
            os.environ.get('SERVEIT_VERIFY_TLS', 'true').lower() != 'false')
    return _instance


_instance = None


@mcp.tool()
def status() -> dict:
    """Get instance status, current sanitized configuration, and whether a run is active."""
    return _client().request('GET', '/api/status')


@mcp.tool()
def version() -> dict:
    """Get ServeIt build and supported contract versions."""
    return _client().request('GET', '/api/version')


@mcp.tool()
def apply_recipe(recipe: str, dry_run: bool = False) -> Any:
    """Apply a serveit.recipe-request document on this instance's cluster.

    recipe is the full YAML or JSON document (serveit.recipe-request v1).
    dry_run=True scans and checks feasibility only — nothing is deployed.
    Real runs return a run_id; monitor with the usual run tools.
    """
    if not isinstance(recipe, str) or not recipe.strip():
        raise RuntimeError('recipe must be the YAML/JSON document text')
    params = {'dry_run': '1'} if dry_run else {}
    return _client().request('POST', '/api/recipe/apply', data=recipe,
                             params=params,
                             headers={'Content-Type': 'application/x-yaml'})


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
def scan_cluster(format: str = 'json'):
    """Scan the target cluster.

    format='json' reports total/in-use/available GPU counts (validated).
    format='yaml' returns the full serveit.cluster-scan v1 document as YAML text.
    """
    if format not in ('json', 'yaml'):
        raise RuntimeError("format must be 'json' or 'yaml'")
    if format == 'yaml':
        result = _client().request('POST', '/api/scan', json={'format': 'yaml'})
        if not isinstance(result, str) or 'serveit.cluster-scan' not in result:
            raise RuntimeError('Cluster rescan did not return a YAML scan document')
        return result
    return _fresh_cluster_scan(_client())


def _fresh_cluster_scan(client) -> dict:
    """Perform a new synchronous scan; never start work after an invalid scan."""
    result = client.request('POST', '/api/scan', json={})
    if not isinstance(result, dict) or result.get('error') or result.get('success') is False:
        raise RuntimeError('Cluster rescan failed; no test operation was submitted')
    total = result.get('total_gpus')
    nodes = result.get('gpu_node_count')
    in_use = result.get('gpus_in_use')
    available = result.get('gpus_available')
    if (isinstance(total, bool) or not isinstance(total, (int, float)) or total <= 0
            or isinstance(nodes, bool) or not isinstance(nodes, (int, float)) or nodes <= 0):
        raise RuntimeError('Cluster rescan found no GPU capacity or returned incomplete inventory; no test operation was submitted')
    if (isinstance(in_use, bool) or not isinstance(in_use, int) or in_use < 0
            or isinstance(available, bool) or not isinstance(available, int) or available < 0):
        raise RuntimeError('Cluster GPU usage could not be determined; no test operation was submitted')
    return result


def _after_fresh_scan(path: str, payload: dict) -> dict:
    client = _client()
    scan = _fresh_cluster_scan(client)
    result = client.request('POST', path, json=payload)
    if not isinstance(result, dict):
        raise RuntimeError('ServeIt returned an invalid response after the cluster rescan')
    return {**result, 'cluster_scan': {'total_gpus': scan['total_gpus'],
                                       'gpus_in_use': scan['gpus_in_use'],
                                       'gpus_available': scan['gpus_available'],
                                       'gpu_node_count': scan['gpu_node_count'],
                                       'gpu_model': scan.get('gpu_model'),
                                       'network_type': scan.get('network_type')}}


@mcp.tool()
def get_config() -> dict:
    """Read the saved wizard settings; credential fields are omitted."""
    return _client().request('GET', '/api/config')


@mcp.tool()
def configure(settings: dict[str, Any]) -> dict:
    """Merge wizard settings into the instance configuration. Use the same keys as /api/config."""
    return _client().request('POST', '/api/config', json=settings)


@mcp.tool()
def prepare_storage(settings: dict[str, Any]) -> dict:
    """Rescan the cluster, then start asynchronous model-storage setup and test-plan generation."""
    return _after_fresh_scan('/api/setup_storage', settings)


@mcp.tool()
def generate_test_plan(settings: dict[str, Any]) -> dict:
    """Rescan and generate a plan; pass an optional hf_token for gated models."""
    return _after_fresh_scan('/api/generate_test_plan', settings)


@mcp.tool()
def start_optimization(settings: dict[str, Any]) -> dict:
    """Rescan the cluster and start an optimization asynchronously; poll status and logs.

    When provided, the wizard's users field takes precedence over num_users.
    Pass an optional hf_token in settings for gated model metadata. It is not
    saved in the run configuration; supply it again when needed.
    """
    payload = dict(settings)
    if 'users' in payload:
        payload['num_users'] = payload['users']
    return _after_fresh_scan('/api/start_optimization', payload)


@mcp.tool()
def resume_optimization(run_id: int) -> dict:
    """Rescan the cluster, then resume a stopped run using its saved configuration."""
    client = _client()
    runs = client.request('GET', '/api/runs')
    if not isinstance(runs, list) or not any(isinstance(run, dict) and run.get('id') == run_id for run in runs):
        raise ValueError(f'Run {run_id} not found; no resume was submitted')
    return _after_fresh_scan('/api/resume_optimization', {'run_id': run_id})


@mcp.tool()
def stop_optimization() -> dict:
    """Stop the active optimization."""
    return _client().request('POST', '/api/stop_optimization', json={})


@mcp.tool()
def list_runs() -> list[dict[str, Any]]:
    """List optimization runs and their status."""
    return _client().request('GET', '/api/runs')


@mcp.tool()
def get_logs(run_id: int | None = None, limit: int = 100) -> dict:
    """Read recent run logs, optionally filtered by run ID (maximum 1000)."""
    params = {'limit': max(1, min(limit, 1000))}
    if run_id is not None:
        params['run_id'] = run_id
    return _client().request('GET', '/api/logs', params=params)


@mcp.tool()
def get_measurements(run_id: int, include_simulated: bool = False) -> dict:
    """Read a run's versioned measurement bundle, excluding simulation by default."""
    return _client().request('GET', f'/api/runs/{run_id}/measurements',
                             params={'include_simulated': str(include_simulated).lower()})


@mcp.tool()
def validate_benchmark_job(document: dict[str, Any]) -> dict:
    """Assess a complete benchmark job handoff without storing it.

    Pass {"document": <job object>}; see docs/contracts.md for
    examples. Check ready_to_execute and blockers before prepare/start. This
    assesses one exact benchmark, not an optimizer search.
    """
    return _client().request('POST', '/api/benchmark-jobs/validate', json=document)


@mcp.tool()
def prepare_benchmark_job(document: dict[str, Any]) -> dict:
    """Persist the validated document idempotently; does not start a run.

    Pass {"document": <job object>}; use a new request_id if contents change.
    """
    return _client().request('POST', '/api/benchmark-jobs', json=document)


@mcp.tool()
def get_benchmark_job(request_id: str) -> dict:
    """Poll a handoff by request_id; inspect status, error and assessment."""
    from urllib.parse import quote
    return _client().request('GET', '/api/benchmark-jobs/' + quote(request_id, safe=''))


@mcp.tool()
def start_benchmark_job(request_id: str) -> dict:
    """Start a prepared executable handoff by request_id; returns a run_id."""
    from urllib.parse import quote
    return _client().request('POST', '/api/benchmark-jobs/' + quote(request_id, safe='') + '/start', json={})


@mcp.tool()
def get_benchmark_job_measurements(request_id: str) -> dict:
    """Fetch the measurement bundle by request_id after the job completes."""
    from urllib.parse import quote
    return _client().request('GET', '/api/benchmark-jobs/' + quote(request_id, safe='') + '/measurements')


@mcp.tool()
def delete_benchmark_job(request_id: str) -> dict:
    """Delete a non-running benchmark handoff by request_id."""
    from urllib.parse import quote
    return _client().request('DELETE', '/api/benchmark-jobs/' + quote(request_id, safe=''))


@mcp.tool()
def get_report(run_id: int) -> dict:
    """Get the run's report data, charts and recommendation as JSON."""
    return _client().request('GET', f'/api/runs/{run_id}/charts')


@mcp.tool()
def list_recipes() -> dict:
    """List tested recipes and their cluster-availability information."""
    return _client().request('GET', '/api/recipes')


def _launcher_client():
    global _launcher
    if _hosted:
        raise RuntimeError('Launcher tools require a separately configured stdio launcher session')
    if _launcher is None:
        _launcher = ServeItClient(os.environ.get('SERVEIT_LAUNCHER_URL', ''),
            username=os.environ.get('SERVEIT_LAUNCHER_USERNAME', ''),
            password=os.environ.get('SERVEIT_LAUNCHER_PASSWORD', ''),
            verify=os.environ.get('SERVEIT_VERIFY_TLS', 'true').lower() != 'false')
        # Launcher uses a different protected endpoint from an instance.
        _launcher.authenticate = lambda: _authenticate_launcher(_launcher)
    return _launcher


def _authenticate_launcher(client):
    if client.authenticated:
        return
    if client.username and client.password:
        response = client.session.post(client.url + '/login', data={'username': client.username, 'password': client.password},
                                       verify=client.verify, timeout=20, allow_redirects=False)
        response.raise_for_status()
    response = client.session.get(client.url + '/api/clusters', verify=client.verify, timeout=20, allow_redirects=False)
    if response.status_code != 200 or 'application/json' not in response.headers.get('Content-Type', ''):
        raise RuntimeError('Launcher authentication failed; check URL and credentials')
    client.authenticated = True


_launcher = None


@mcp.tool()
def list_clusters() -> list[dict[str, Any]]:
    """List clusters accessible to the configured launcher account."""
    clusters = _launcher_client().request('GET', '/api/clusters')
    # Launcher responses carry cluster credentials; never surface them to agents.
    return [{k: v for k, v in item.items() if k not in ('kubeconfig_secret', 'scan_kubeconfig_secret', 'proxy', 'scan_data')}
            for item in clusters]


@mcp.tool()
def list_instances(cluster_id: int | None = None) -> list[dict[str, Any]]:
    """List accessible launcher instances, optionally filtered by cluster ID."""
    data = _launcher_client().request('GET', '/api/instances', params={'cluster_id': cluster_id} if cluster_id else {})
    # Launcher responses contain the login key; it must not be sent to agents.
    return [{k: v for k, v in item.items() if k not in ('auto_login_token', 'kubeconfig_secret')} for item in data]


@mcp.tool()
def get_cluster_inventory(cluster_id: int) -> dict:
    """Get the launcher's cached hardware inventory for a cluster."""
    return _launcher_client().request('GET', f'/api/clusters/{cluster_id}/scan')


# A hosted instance has no launcher session. Do not advertise tools that are
# only usable in the separately configured local stdio launcher session.
if _hosted:
    for _tool in ('list_clusters', 'list_instances', 'get_cluster_inventory'):
        mcp.remove_tool(_tool)


def hosted_app():
    """Authenticated ASGI MCP app, intended for loopback behind the Flask route."""
    from starlette.responses import JSONResponse

    inner = mcp.streamable_http_app()

    async def app(scope, receive, send):
        if scope['type'] != 'http':
            return await inner(scope, receive, send)
        headers = {k.lower(): v for k, v in scope.get('headers', [])}
        supplied = headers.get(b'authorization', b'')
        expected = os.environ.get('SERVEIT_MCP_TOKEN') or os.environ.get('AUTO_LOGIN_TOKEN', '')
        token = supplied[7:].decode('utf-8', 'replace') if supplied.lower().startswith(b'bearer ') else ''
        credential_scope = _credential_module.verify_mcp_credential(expected, token)
        if not credential_scope and os.environ.get('SERVEIT_ALLOW_LEGACY_MCP_TOKEN', '').lower() == 'true':
            if expected and hmac.compare_digest(token.encode(), expected.encode()):
                credential_scope = 'operate'
        if not credential_scope:
            return await JSONResponse({'error': 'authentication_required'}, status_code=401,
                                      headers={'WWW-Authenticate': 'Bearer'})(scope, receive, send)
        if scope.get('method') == 'POST':
            import json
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
            try:
                payload = json.loads(body)
                if not isinstance(payload, dict):
                    raise ValueError
                if payload.get('method') == 'tools/call':
                    tool = (payload.get('params') or {}).get('name')
                    if not isinstance(tool, str) or not _credential_module.mcp_tool_allowed(credential_scope, tool):
                        return await JSONResponse({'error': 'insufficient_scope'}, status_code=403)(scope, receive, send)
            except (ValueError, TypeError, AttributeError):
                return await JSONResponse({'error': 'invalid_request'}, status_code=400)(scope, receive, send)
            consumed = False
            original_receive = receive
            async def replay():
                nonlocal consumed
                if not consumed:
                    consumed = True
                    return {'type': 'http.request', 'body': bytes(body), 'more_body': False}
                return await original_receive()
            receive = replay
        context = _request_token.set(token)
        try:
            await inner(scope, receive, send)
        finally:
            _request_token.reset(context)
    return app


if __name__ == '__main__':
    if _hosted:
        import uvicorn
        uvicorn.run(hosted_app(), host='127.0.0.1', port=int(os.environ.get('SERVEIT_MCP_PORT', '8765')),
                    log_level='info')
    else:
        mcp.run(transport='stdio')
