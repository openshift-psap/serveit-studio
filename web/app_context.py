"""
Shared application context — the single source of truth for Flask app,
SocketIO, database access, and mutable global state.

Every web module imports from here. Never define app/socketio/state elsewhere.
"""

# IMPORTANT: gevent monkey patch must happen before this module is imported.
# server.py handles this before importing anything.

import os
import sqlite3
import logging
from contextlib import contextmanager
from threading import RLock
from datetime import timedelta

from flask import Flask
from flask_socketio import SocketIO

from core import __version__ as SERVEIT_VERSION

logger = logging.getLogger(__name__)

# ── Path Constants ───────────────────────────────────────────────────────────
APP_PATH = os.environ.get('INFTUNE_PATH', '/opt/serveit')
STATE_DIR = '/tmp/infe_recipe_state'
STATE_FILE = os.path.join(STATE_DIR, 'state.json')
DB_PATH = os.environ.get('DB_PATH', '/mnt/storage/serveit.db')
OPTIMIZATION_OUTPUT_DIR = os.environ.get('OPTIMIZATION_OUTPUT_DIR', '/mnt/storage/optimization-runs')

if not os.environ.get('HF_HOME'):
    os.environ['HF_HOME'] = os.path.join(os.path.dirname(DB_PATH), '.cache', 'huggingface')
TARGET_NAMESPACE = os.environ.get('TARGET_NAMESPACE', 'serveit')


def workload_namespace(requested=None):
    """Keep pre-provisioned instances within their assigned workload namespace."""
    if os.environ.get('SERVEIT_PREPROVISIONED_NAMESPACE', '').lower() == 'true':
        if requested and requested != TARGET_NAMESPACE:
            raise ValueError(f'Workload namespace is fixed to {TARGET_NAMESPACE}')
        return TARGET_NAMESPACE
    return requested or TARGET_NAMESPACE


# ── Mutable Global State (shared dict so mutations are visible everywhere) ──
state = {
    'optimization_running': False,
    'current_config': {},
    'current_test_plan': None,
    'active_ui_session': None,
}
state_lock = RLock()
_session_lock = RLock()
_SESSION_TIMEOUT_SECS = 15


# ── Flask & SocketIO ────────────────────────────────────────────────────────
def _get_secret_key():
    if os.environ.get('SECRET_KEY'):
        return os.environ['SECRET_KEY']
    key_file = os.path.join(os.path.dirname(DB_PATH), '.flask_secret_key')
    if os.path.exists(key_file):
        os.chmod(key_file, 0o600)
        return open(key_file).read().strip()
    key = os.urandom(32).hex()
    os.makedirs(os.path.dirname(key_file), exist_ok=True)
    with open(key_file, 'w') as f:
        f.write(key)
    os.chmod(key_file, 0o600)
    return key


app = Flask(__name__, template_folder='templates')


def _trusted_launcher_proxy(environ):
    from core.proxy_identity import verify_proxy_identity
    key = os.environ.get('AUTO_LOGIN_TOKEN', '')
    identity = verify_proxy_identity(key, environ.get('HTTP_X_SERVEIT_PROXY_AUTH', ''),
                                     environ.get('REQUEST_METHOD', ''), environ.get('PATH_INFO', ''))
    if identity:
        environ['serveit.proxy_identity'] = identity
        environ['SCRIPT_NAME'] = identity['prefix']
        auth = environ.get('HTTP_X_SERVEIT_INSTANCE_AUTHORIZATION')
        if auth:
            environ['HTTP_AUTHORIZATION'] = auth
        else:
            environ.pop('HTTP_AUTHORIZATION', None)
        # Browser origin was already checked by the Launcher. The upstream
        # host is the target Service, not the public Launcher host.
        environ.pop('HTTP_ORIGIN', None)
        environ.pop('HTTP_COOKIE', None)
    else:
        # Never let untrusted callers supply the internal identity or bearer.
        environ.pop('serveit.proxy_identity', None)
        environ.pop('HTTP_X_SERVEIT_INSTANCE_AUTHORIZATION', None)
    return identity


class LauncherProxyMiddleware:
    def __init__(self, application):
        self.application = application

    def __call__(self, environ, start_response):
        _trusted_launcher_proxy(environ)
        return self.application(environ, start_response)

# ── Gzip JSON/HTML responses ─────────────────────────────────────────────
# The UI fetches multi-megabyte payloads (/api/runs/<id>/charts can be
# >2MB of JSON). Over a port-forward or slow route that is tens of
# seconds; gzip cuts it ~10x. Small responses are left untouched.
import gzip as _gzip
from flask import request as _req


@app.after_request
def _gzip_api_response(resp):
    try:
        if resp.direct_passthrough or resp.headers.get('Content-Encoding'):
            return resp
        if resp.status_code >= 300:
            return resp
        ae = (_req.headers.get('Accept-Encoding') or '').lower()
        if 'gzip' not in ae:
            return resp
        ct = (resp.headers.get('Content-Type') or '').lower()
        if not any(t in ct for t in (
                'application/json', 'text/html', 'text/css',
                'javascript', 'image/svg')):
            return resp
        data = resp.get_data()
        if len(data) < 1024:
            return resp
        comp = _gzip.compress(data, 6)
        if len(comp) >= len(data):
            return resp
        resp.set_data(comp)
        resp.headers['Content-Encoding'] = 'gzip'
        resp.headers['Content-Length'] = str(len(comp))
        # Preserve any existing Vary (e.g. Cookie) and drop the stale ETag:
        # it was computed over the uncompressed body
        _parts = [t.strip() for t in (resp.headers.get('Vary') or '').split(',') if t.strip()]
        if not any(t.lower() == 'accept-encoding' for t in _parts):
            _parts.append('Accept-Encoding')
        resp.headers['Vary'] = ', '.join(_parts) or 'Accept-Encoding'
        resp.headers.pop('ETag', None)
    except Exception:
        pass
    return resp

app.config['TEMPLATES_AUTO_RELOAD'] = True
app.config['SECRET_KEY'] = _get_secret_key()
app.jinja_env.globals['SERVEIT_VERSION'] = SERVEIT_VERSION
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(hours=24)
from core.http_security import init_http_security
init_http_security(app)

_socket_origins = os.environ.get('CORS_ALLOWED_ORIGINS', '').strip()
socketio = SocketIO(app,
                    async_mode='gevent',
                    cors_allowed_origins=[origin.strip() for origin in _socket_origins.split(',') if origin.strip()]
                    if _socket_origins else None,
                    logger=False,
                    engineio_logger=False,
                    ping_timeout=60,
                    ping_interval=25)
app.wsgi_app = LauncherProxyMiddleware(app.wsgi_app)


# ── Database ────────────────────────────────────────────────────────────────
@contextmanager
def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
