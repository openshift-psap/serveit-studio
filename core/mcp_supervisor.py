"""Start and supervise the loopback MCP subprocess for either application."""

import atexit
import os
import subprocess
import sys
import threading
import time
from pathlib import Path


def start_mcp_supervisor(kind: str):
    if os.environ.get('SERVEIT_MCP_ENABLED', 'true').lower() != 'true':
        return
    if kind not in ('instance', 'launcher'):
        raise ValueError('Unknown MCP server kind')
    script = Path(__file__).resolve().parent.parent / 'AI-assistance' / 'mcp' / (
        'launcher_server.py' if kind == 'launcher' else 'server.py')
    env = os.environ.copy()
    env['SERVEIT_MCP_TRANSPORT'] = 'streamable-http'
    holder = {}

    def supervise():
        while True:
            try:
                python = os.environ.get('SERVEIT_MCP_PYTHON', '/opt/serveit-mcp/bin/python')
                if not os.path.isfile(python):
                    python = sys.executable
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
