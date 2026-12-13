"""MCP tools for an existing ServeIt instance and its launcher (stdio)."""

import os
from typing import Any
from urllib.parse import urlsplit

import requests
from mcp.server.fastmcp import FastMCP

mcp = FastMCP('serveit-studio', instructions=(
    'Use the ServeIt API workflow: inspect status and config, configure, prepare '
    'storage and the test plan, start a run, then poll logs and results. '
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
        self.authenticated = False

    def authenticate(self):
        if self.authenticated:
            return
        if self.token:
            response = self.session.get(self.url + '/auto-login', params={'token': self.token},
                                        verify=self.verify, timeout=20, allow_redirects=False)
            response.raise_for_status()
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
        if 'application/json' not in response.headers.get('Content-Type', ''):
            raise RuntimeError('ServeIt returned a non-JSON response')
        return response.json()


def _client():
    global _instance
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
def scan_cluster() -> dict:
    """Scan the target cluster for GPUs, networking and storage capabilities."""
    return _client().request('POST', '/api/scan', json={})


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
    """Start asynchronous model-storage setup and test-plan generation; inspect logs before starting."""
    return _client().request('POST', '/api/setup_storage', json=settings)


@mcp.tool()
def generate_test_plan(settings: dict[str, Any]) -> dict:
    """Start asynchronous test-plan generation using model, workload and hardware settings."""
    return _client().request('POST', '/api/generate_test_plan', json=settings)


@mcp.tool()
def start_optimization(settings: dict[str, Any]) -> dict:
    """Start an optimization asynchronously after a test plan is ready; poll status and logs.

    When provided, the wizard's users field takes precedence over num_users.
    """
    payload = dict(settings)
    if 'users' in payload:
        payload['num_users'] = payload['users']
    return _client().request('POST', '/api/start_optimization', json=payload)


@mcp.tool()
def resume_optimization(run_id: int) -> dict:
    """Resume an existing stopped run using its saved configuration."""
    return _client().request('POST', '/api/resume_optimization', json={'run_id': run_id})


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
def get_report(run_id: int) -> dict:
    """Get the run's report data, charts and recommendation as JSON."""
    return _client().request('GET', f'/api/runs/{run_id}/charts')


@mcp.tool()
def list_recipes() -> dict:
    """List tested recipes and their cluster-availability information."""
    return _client().request('GET', '/api/recipes')


def _launcher_client():
    global _launcher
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
    return _launcher_client().request('GET', '/api/clusters')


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


if __name__ == '__main__':
    mcp.run(transport='stdio')
