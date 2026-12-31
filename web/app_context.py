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
# Validate at import — fail-fast on reserved/invalid namespace
try:
    from core.k8s_utils import require_k8s_name as _require_ns
    _require_ns(TARGET_NAMESPACE, kind='namespace')
except Exception as _e:
    import logging as _lg; _lg.getLogger(__name__).warning('Invalid TARGET_NAMESPACE %r: %s', TARGET_NAMESPACE, _e)


def workload_namespace(requested=None):
    """Keep pre-provisioned instances within their assigned workload namespace."""
    if requested is not None:
        from core.k8s_utils import require_k8s_name
        require_k8s_name(requested, kind='namespace')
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
    try:
        fd = os.open(key_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w') as f:
            f.write(key)
    except FileExistsError:
        # Race: another process created it first — read existing
        return open(key_file).read().strip()
    return key


app = Flask(__name__, template_folder='templates')
from core.session_lifetime import UserSessionInterface
app.session_interface = UserSessionInterface()


def _trusted_launcher_proxy(environ):
    import hashlib
    import tempfile
    from core.proxy_identity import verify_proxy_identity
    key = os.environ.get('AUTO_LOGIN_TOKEN', '')
    token = environ.get('HTTP_X_SERVEIT_PROXY_AUTH', '')
    authorization = environ.get('HTTP_X_SERVEIT_INSTANCE_AUTHORIZATION', '')
    method, path = environ.get('REQUEST_METHOD', ''), environ.get('PATH_INFO', '')
    query = environ.get('QUERY_STRING', '')
    content_type = environ.get('CONTENT_TYPE', '')
    body_sha256 = hashlib.sha256(b'').hexdigest()
    # Authenticate the assertion before consuming a potentially large body,
    # then verify the body streamed into a spooled file.
    identity = verify_proxy_identity(key, token, method, path, authorization=authorization,
                                     query=query, content_type=content_type, check_body=False)
    if identity:
        try:
            length = int(environ.get('CONTENT_LENGTH') or 0)
        except (ValueError, TypeError):
            length = -1
        if length < 0 or length > 256 * 1024 * 1024:
            identity = None
        else:
            stream = tempfile.SpooledTemporaryFile(max_size=1024 * 1024, mode='w+b')
            digest = hashlib.sha256()
            remaining = length
            while remaining:
                chunk = environ['wsgi.input'].read(min(remaining, 64 * 1024))
                if not chunk:
                    break
                stream.write(chunk)
                digest.update(chunk)
                remaining -= len(chunk)
            body_sha256 = digest.hexdigest()
            stream.seek(0)
            environ['wsgi.input'] = stream
            environ['serveit.proxy_spooled_input'] = True
            if remaining or not verify_proxy_identity(key, token, method, path,
                    authorization=authorization, query=query, body_sha256=body_sha256, content_type=content_type):
                identity = None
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
        if token:
            environ['serveit.proxy_rejected'] = True
    return identity


class LauncherProxyMiddleware:
    def __init__(self, application):
        self.application = application

    def __call__(self, environ, start_response):
        _trusted_launcher_proxy(environ)
        # The local MCP bridge authenticates each scoped token itself and
        # reaches the instance API over loopback without the Launcher proxy.
        local_mcp = (environ.get('REMOTE_ADDR') in ('127.0.0.1', '::1')
                     and environ.get('PATH_INFO', '').startswith('/api/')
                     and environ.get('HTTP_AUTHORIZATION', '').lower().startswith('bearer '))
        if (os.environ.get('SERVEIT_TARGET_ONLY', '').lower() == 'true'
                and not environ.get('serveit.proxy_identity')
                and not local_mcp
                and environ.get('PATH_INFO') != '/healthz'):
            from werkzeug.wrappers import Response
            if environ.get('serveit.proxy_spooled_input'):
                environ['wsgi.input'].close()
            return Response('{"error":"launcher_proxy_required"}', status=403,
                            content_type='application/json')(environ, start_response)
        if environ.get('serveit.proxy_spooled_input'):
            from werkzeug.wsgi import ClosingIterator
            try:
                response = self.application(environ, start_response)
            except BaseException:
                environ['wsgi.input'].close()
                raise
            return ClosingIterator(response, [environ['wsgi.input'].close])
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
                    if _socket_origins else [],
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

import re as _re

def safe_download_filename(name, fallback='download'):
    """Sanitize a value for use inside a quoted Content-Disposition filename.

    Strips anything outside [A-Za-z0-9._-] (quotes, percent-encoding, non-ASCII,
    control chars) and leading dots, so the parameter cannot break out of the
    quoted-string or carry traversal segments.
    """
    cleaned = _re.sub(r'[^A-Za-z0-9._-]', '_', str(name)).strip('.')
    return (cleaned[:128] or fallback)
