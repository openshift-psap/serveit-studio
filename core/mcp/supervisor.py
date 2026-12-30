"""Start and supervise the loopback MCP subprocess for either application."""

import atexit
import hashlib
import os
import subprocess
import sys
import threading
import time
from pathlib import Path


def ensure_mcp_runtime(python=None, storage_dir=None, requirements=None):
    """Use the image runtime or bootstrap a dedicated venv for older images."""
    storage = Path(storage_dir or os.environ.get('HOME_STORAGE_DIR', '/mnt/storage'))
    managed = storage / 'serveit-mcp-venv' / 'bin/python'
    # Older installations pinned this managed environment explicitly. Treat
    # it as managed so changed requirements are installed, or prefer the
    # complete image-bundled runtime when it is available.
    if python and os.path.abspath(python) == os.path.abspath(str(managed)):
        python = None
    if python and os.path.isfile(python):
        return python
    if python:
        print(f'Configured MCP Python is unavailable; using automatic runtime: {python}', flush=True)
    bundled = '/opt/serveit-mcp/bin/python'
    if os.path.isfile(bundled):
        return bundled
    requirements = Path(requirements or (Path(__file__).resolve().parent / 'requirements.txt'))
    venv = storage / 'serveit-mcp-venv'
    executable = venv / 'bin/python'
    marker = venv / '.serveit-requirements-sha256'
    digest = hashlib.sha256(requirements.read_bytes()).hexdigest()
    if executable.is_file() and marker.is_file() and marker.read_text().strip() == digest:
        return str(executable)
    # This isolated environment does not modify the Flask application runtime.
    storage.mkdir(parents=True, exist_ok=True)
    if not executable.is_file():
        subprocess.run([sys.executable, '-m', 'venv', str(venv)], check=True, timeout=120)
    subprocess.run([str(executable), '-m', 'pip', 'install', '--disable-pip-version-check',
                    '--no-cache-dir', '-r', str(requirements)], check=True, timeout=300)
    subprocess.run([str(executable), '-c', 'import mcp.server.fastmcp, requests, starlette, anyio, uvicorn'], check=True, timeout=30)
    marker.write_text(digest + '\n')
    return str(executable)


def start_mcp_supervisor(kind: str):
    if os.environ.get('SERVEIT_MCP_ENABLED', 'true').lower() != 'true':
        return
    if kind not in ('instance', 'launcher'):
        raise ValueError('Unknown MCP server kind')
    # Servers live at core/mcp/{server,launcher_server}.py relative to this file.
    # Use file-path launch (not `python -m`) to avoid importing the heavy
    # `core/__init__.py` (which needs jinja2) in the minimal MCP venv
    # (/opt/serveit-mcp lacks jinja2). File launch uses the servers' own
    # sys.path + importlib fallback to load only credentials.
    script = Path(__file__).resolve().parent / (
        'launcher_server.py' if kind == 'launcher' else 'server.py')
    env = os.environ.copy()
    env['SERVEIT_MCP_TRANSPORT'] = 'streamable-http'
    holder = {}

    def supervise():
        while True:
            try:
                python = ensure_mcp_runtime(os.environ.get('SERVEIT_MCP_PYTHON'))
                process = subprocess.Popen([python, str(script)], env=env)
                holder['process'] = process
                print(f'{kind} MCP server exited ({process.wait()}); retrying in 5s', flush=True)
            except Exception as exc:
                print(f'Could not start {kind} MCP server: {exc}; retrying in 5s', flush=True)
            time.sleep(5)

    def stop():
        process = holder.get('process')
        if process and process.poll() is None:
            process.terminate()

    atexit.register(stop)
    threading.Thread(target=supervise, daemon=True, name=f'{kind}-mcp-supervisor').start()
