import time

from core.mcp_credentials import api_allowed, issue_mcp_credential, mcp_tool_allowed, verify_mcp_credential


def test_scoped_tokens_expire_and_cannot_be_forged():
    now = int(time.time())
    token = issue_mcp_credential('private-signing-key', 'benchmark', 86400, now=now)
    assert verify_mcp_credential('private-signing-key', token, now=now + 86399) == 'benchmark'
    assert verify_mcp_credential('private-signing-key', token, now=now + 86400) is None
    assert verify_mcp_credential('wrong-key', token) is None
    assert verify_mcp_credential('private-signing-key', 'private-signing-key') is None


def test_unlimited_and_long_lived_credentials():
    import pytest
    now = int(time.time())
    unlimited = issue_mcp_credential('key', 'read', None, now=now)
    assert verify_mcp_credential('key', unlimited, now=now + 10 * 365 * 86400) == 'read'
    long_lived = issue_mcp_credential('key', 'operate', 30 * 86400, now=now)
    assert verify_mcp_credential('key', long_lived, now=now + 29 * 86400) == 'operate'
    assert verify_mcp_credential('key', long_lived, now=now + 30 * 86400) is None
    with pytest.raises(ValueError):
        issue_mcp_credential('key', 'read', 86399)


def test_read_and_benchmark_scopes_block_other_operations():
    assert api_allowed('read', 'GET', '/api/runs/2/measurements')
    assert not api_allowed('read', 'POST', '/api/start_optimization')
    assert not api_allowed('read', 'POST', '/api/benchmark-jobs')
    assert api_allowed('benchmark', 'POST', '/api/benchmark-jobs/id/start')
    assert api_allowed('benchmark', 'GET', '/api/benchmark-jobs/id/measurements')
    assert not api_allowed('benchmark', 'POST', '/api/start_optimization')
    assert not api_allowed('benchmark', 'GET', '/api/backup/database')
    assert not mcp_tool_allowed('read', 'start_optimization')
    assert mcp_tool_allowed('benchmark', 'start_benchmark_job')
    assert not mcp_tool_allowed('benchmark', 'configure')


def test_default_scope_allows_scan_recipe_apply_and_jobs():
    # allowed: exactly what a sizing/benchmarking caller needs
    assert api_allowed('configiq', 'POST', '/api/scan')
    assert api_allowed('configiq', 'POST', '/api/recipe/apply')
    assert api_allowed('configiq', 'POST', '/api/resume_optimization')
    assert api_allowed('configiq', 'POST', '/api/stop_optimization')
    assert api_allowed('configiq', 'POST', '/api/benchmark-jobs/validate')
    assert api_allowed('configiq', 'POST', '/api/benchmark-jobs/abc123/start')
    assert api_allowed('configiq', 'DELETE', '/api/benchmark-jobs/abc123')
    assert api_allowed('configiq', 'GET', '/api/runs/7/measurements')
    assert api_allowed('configiq', 'GET', '/api/status')
    assert api_allowed('configiq', 'GET', '/api/benchmark-jobs/abc123/measurements')
    # MCP tools
    assert mcp_tool_allowed('configiq', 'scan_cluster')
    assert mcp_tool_allowed('configiq', 'apply_recipe')
    assert mcp_tool_allowed('configiq', 'resume_optimization')
    assert mcp_tool_allowed('configiq', 'stop_optimization')
    assert mcp_tool_allowed('configiq', 'start_benchmark_job')
    assert mcp_tool_allowed('configiq', 'status')
    # denied: everything else
    assert not api_allowed('configiq', 'POST', '/api/config')
    assert not api_allowed('configiq', 'POST', '/api/set_state')
    assert not api_allowed('configiq', 'POST', '/api/cleanup')
    assert not api_allowed('configiq', 'DELETE', '/api/runs/7')
    assert not api_allowed('configiq', 'GET', '/api/backup/database')
    assert not api_allowed('configiq', 'POST', '/api/recipes/apply/serveit')
    assert not api_allowed('configiq', 'POST', '/api/start_optimization')
    assert not mcp_tool_allowed('configiq', 'start_optimization')
    assert not mcp_tool_allowed('configiq', 'configure')
    # read scope must remain inventory-only
    assert not api_allowed('read', 'POST', '/api/scan')
    assert not mcp_tool_allowed('read', 'scan_cluster')
    assert mcp_tool_allowed('read', 'status')


def test_default_scope_credentials_issue_and_verify():
    now = int(time.time())
    token = issue_mcp_credential('default-key', 'configiq', 86400, now=now)
    assert verify_mcp_credential('default-key', token, now=now + 86399) == 'configiq'
    assert verify_mcp_credential('default-key', token, now=now + 86400) is None
