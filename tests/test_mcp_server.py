"""MCP clients reach ServeIt through authenticated, typed tool calls."""

import importlib.util
from pathlib import Path

import pytest

pytest.importorskip('mcp')
spec = importlib.util.spec_from_file_location('serveit_mcp',
    Path(__file__).resolve().parent.parent / 'AI-assistance/mcp/server.py')
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)


def test_tools_forward_to_the_documented_api(monkeypatch):
    calls = []
    class Client:
        def request(self, method, path, **kwargs):
            calls.append((method, path, kwargs))
            if path == '/api/scan':
                return {'total_gpus': 8, 'gpu_node_count': 1, 'gpu_model': 'H200', 'gpus_in_use': 3, 'gpus_available': 5}
            return {'success': True}
    monkeypatch.setattr(server, '_instance', Client())
    server.start_optimization({'model': 'test/model', 'users': 2, 'num_users': 32})
    server.get_measurements(42, True)
    server.get_logs(42, 9000)
    assert calls[0] == ('POST', '/api/scan', {'json': {}})
    assert calls[1] == ('POST', '/api/start_optimization', {'json': {'model': 'test/model', 'users': 2, 'num_users': 2}})
    assert calls[2][2]['params']['include_simulated'] == 'true'
    assert calls[3][2]['params'] == {'limit': 1000, 'run_id': 42}


def test_benchmark_handoff_tools_forward_without_starting(monkeypatch):
    calls = []
    class Client:
        def request(self, method, path, **kwargs):
            calls.append((method, path, kwargs))
            return {'status': 'prepared'}
    monkeypatch.setattr(server, '_instance', Client())
    server.validate_benchmark_job({'request_id': 'test'})
    server.prepare_benchmark_job({'request_id': 'test'})
    server.get_benchmark_job('test:1')
    server.delete_benchmark_job('test:1')
    assert [item[1] for item in calls] == ['/api/benchmark-jobs/validate',
        '/api/benchmark-jobs', '/api/benchmark-jobs/test%3A1', '/api/benchmark-jobs/test%3A1']


@pytest.mark.parametrize('operation,args,path', [
    ('prepare_storage', ({'model': 'test/model'},), '/api/setup_storage'),
    ('generate_test_plan', ({'model': 'test/model'},), '/api/generate_test_plan'),
    ('start_optimization', ({'model': 'test/model'},), '/api/start_optimization'),
    ('resume_optimization', (42,), '/api/resume_optimization'),
])
def test_run_operations_always_scan_first(monkeypatch, operation, args, path):
    calls = []
    class Client:
        def request(self, method, target, **kwargs):
            calls.append(target)
            if target == '/api/runs':
                return [{'id': 42}]
            return {'total_gpus': 8, 'gpu_node_count': 1, 'gpus_in_use': 3, 'gpus_available': 5} if target == '/api/scan' else {'success': True}
    monkeypatch.setattr(server, '_instance', Client())
    result = getattr(server, operation)(*args)
    assert calls == (['/api/runs'] if operation == 'resume_optimization' else []) + ['/api/scan', path]
    assert result['cluster_scan']['total_gpus'] == 8
    assert result['cluster_scan']['gpus_in_use'] == 3
    assert result['cluster_scan']['gpus_available'] == 5


@pytest.mark.parametrize('scan', [
    {'error': 'scan failed'}, {'success': False}, {},
    {'total_gpus': 0, 'gpu_node_count': 0},
    {'total_gpus': 8, 'gpu_node_count': None},
    {'total_gpus': 8, 'gpu_node_count': 1, 'gpus_in_use': None, 'gpus_available': None},
])
def test_failed_scan_prevents_run_submission(monkeypatch, scan):
    calls = []
    class Client:
        def request(self, method, target, **kwargs):
            calls.append(target)
            return scan
    monkeypatch.setattr(server, '_instance', Client())
    with pytest.raises(RuntimeError, match='no test operation was submitted'):
        server.start_optimization({'model': 'test/model'})
    assert calls == ['/api/scan']


def test_zero_free_gpus_does_not_block_submission(monkeypatch):
    calls = []
    class Client:
        def request(self, method, target, **kwargs):
            calls.append(target)
            if target == '/api/scan':
                return {'total_gpus': 8, 'gpu_node_count': 1, 'gpus_in_use': 8, 'gpus_available': 0}
            return {'success': True}
    monkeypatch.setattr(server, '_instance', Client())
    result = server.start_optimization({'model': 'test/model'})
    assert result['cluster_scan']['gpus_available'] == 0
    assert calls == ['/api/scan', '/api/start_optimization']


def test_resume_missing_run_is_not_submitted(monkeypatch):
    calls = []
    class Client:
        def request(self, method, target, **kwargs):
            calls.append(target)
            return []
    monkeypatch.setattr(server, '_instance', Client())
    with pytest.raises(ValueError, match='not found'):
        server.resume_optimization(42)
    assert calls == ['/api/runs']


def test_launcher_instance_tokens_are_not_returned(monkeypatch):
    class Client:
        def request(self, method, path, **kwargs):
            return [{'id': 1, 'auto_login_token': 'private', 'kubeconfig_secret': 'secret-ref'}]
    monkeypatch.setattr(server, '_launcher', Client())
    assert server.list_instances() == [{'id': 1}]


def test_client_rejects_urls_with_embedded_credentials():
    with pytest.raises(ValueError):
        server.ServeItClient('https://user:password@example.com')


def test_hosted_mcp_requires_bearer_and_serves_protocol(monkeypatch):
    from starlette.testclient import TestClient

    monkeypatch.setenv('AUTO_LOGIN_TOKEN', 'test-mcp-token')
    monkeypatch.setenv('SERVEIT_ALLOW_LEGACY_MCP_TOKEN', 'true')
    app = server.hosted_app()
    with TestClient(app, base_url='http://127.0.0.1:8765') as client:
        headers = {'Accept': 'application/json, text/event-stream', 'Content-Type': 'application/json'}
        body = {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {
            'protocolVersion': '2025-03-26', 'capabilities': {},
            'clientInfo': {'name': 'test', 'version': '1'}}}
        assert client.post('/mcp', json=body, headers=headers).status_code == 401
        assert client.post('/mcp', json=body, headers={**headers, 'Authorization': 'Bearer bad'}).status_code == 401
        response = client.post('/mcp', json=body, headers={**headers, 'Authorization': 'Bearer test-mcp-token'})
        assert response.status_code == 200
        assert response.json()['result']['serverInfo']['name'] == 'serveit-studio'


def test_hosted_scoped_token_rejects_unauthorized_tool_and_batch(monkeypatch):
    from starlette.testclient import TestClient
    from core.mcp_credentials import issue_mcp_credential
    monkeypatch.setenv('SERVEIT_MCP_TOKEN', 'signing-key')
    monkeypatch.delenv('SERVEIT_ALLOW_LEGACY_MCP_TOKEN', raising=False)
    token = issue_mcp_credential('signing-key', 'read')
    headers = {'Accept': 'application/json, text/event-stream', 'Content-Type': 'application/json',
               'Authorization': 'Bearer ' + token}
    fresh_spec = importlib.util.spec_from_file_location('serveit_mcp_scope_test',
        Path(__file__).resolve().parent.parent / 'AI-assistance/mcp/server.py')
    fresh = importlib.util.module_from_spec(fresh_spec)
    fresh_spec.loader.exec_module(fresh)
    with TestClient(fresh.hosted_app(), base_url='http://127.0.0.1:8765') as client:
        body = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                'params': {'name': 'start_optimization', 'arguments': {'settings': {}}}}
        assert client.post('/mcp', json=body, headers=headers).status_code == 403
        assert client.post('/mcp', json=[body], headers=headers).status_code == 400
        assert client.post('/mcp', json=body, headers={**headers, 'Authorization': 'Bearer signing-key'}).status_code == 401


def test_hosted_tool_list_excludes_launcher_tools(monkeypatch):
    monkeypatch.setenv('SERVEIT_MCP_TRANSPORT', 'streamable-http')
    hosted_spec = importlib.util.spec_from_file_location('serveit_mcp_hosted',
        Path(__file__).resolve().parent.parent / 'AI-assistance/mcp/server.py')
    hosted = importlib.util.module_from_spec(hosted_spec)
    hosted_spec.loader.exec_module(hosted)
    import anyio
    names = {tool.name for tool in anyio.run(hosted.mcp.list_tools)}
    assert 'get_measurements' in names
    assert not names.intersection({'list_clusters', 'list_instances', 'get_cluster_inventory'})
