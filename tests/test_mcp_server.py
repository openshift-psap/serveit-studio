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
            return {'success': True}
    monkeypatch.setattr(server, '_instance', Client())
    server.start_optimization({'model': 'test/model', 'users': 2, 'num_users': 32})
    server.get_measurements(42, True)
    server.get_logs(42, 9000)
    assert calls[0] == ('POST', '/api/start_optimization', {'json': {'model': 'test/model', 'users': 2, 'num_users': 2}})
    assert calls[1][2]['params']['include_simulated'] == 'true'
    assert calls[2][2]['params'] == {'limit': 1000, 'run_id': 42}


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
