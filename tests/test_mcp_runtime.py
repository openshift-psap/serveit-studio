"""MCP runtime bootstrap for older pinned server images."""

import hashlib
import subprocess
import sys

from core.mcp_supervisor import ensure_mcp_runtime


def test_bootstrap_reuses_verified_runtime_and_refreshes_changed_requirements(monkeypatch, tmp_path):
    req = tmp_path / 'requirements.txt'
    req.write_text('mcp==1.26.0\nrequests==2.32.5\n')
    storage = tmp_path / 'storage'
    calls = []

    def run(args, **kwargs):
        calls.append(args)
        if args[1:3] == ['-m', 'venv']:
            binary = storage / 'serveit-mcp-venv/bin/python'
            binary.parent.mkdir(parents=True)
            binary.touch()
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(subprocess, 'run', run)
    result = ensure_mcp_runtime(storage_dir=str(storage), requirements=str(req))
    assert result == str(storage / 'serveit-mcp-venv/bin/python')
    assert calls[0][:3] == [sys.executable, '-m', 'venv']
    assert any('-r' in call and str(req) in call for call in calls)
    marker = storage / 'serveit-mcp-venv/.serveit-requirements-sha256'
    assert marker.read_text().strip() == hashlib.sha256(req.read_bytes()).hexdigest()
    count = len(calls)
    assert ensure_mcp_runtime(storage_dir=str(storage), requirements=str(req)) == result
    assert len(calls) == count
    req.write_text('mcp==1.26.0\nrequests==2.32.4\n')
    ensure_mcp_runtime(storage_dir=str(storage), requirements=str(req))
    assert len(calls) == count + 2


def test_explicit_runtime_is_preserved(tmp_path):
    executable = tmp_path / 'python'
    executable.touch()
    assert ensure_mcp_runtime(str(executable)) == str(executable)


def test_explicit_managed_runtime_updates_requirements(monkeypatch, tmp_path):
    req = tmp_path / 'requirements.txt'
    req.write_text('itsdangerous==2.2.0\n')
    executable = tmp_path / 'serveit-mcp-venv/bin/python'
    executable.parent.mkdir(parents=True)
    executable.touch()
    calls = []
    monkeypatch.setattr(subprocess, 'run', lambda args, **kw: calls.append(args) or subprocess.CompletedProcess(args, 0))
    assert ensure_mcp_runtime(str(executable), storage_dir=str(tmp_path), requirements=str(req)) == str(executable)
    assert any('-r' in args for args in calls)
