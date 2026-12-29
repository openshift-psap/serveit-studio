"""Authentication — login, setup, session guard, rate limiting."""

import os
import hmac
import sqlite3
from datetime import datetime, timedelta
from flask import render_template, request, redirect, url_for, session, jsonify, g
from werkzeug.security import generate_password_hash, check_password_hash

from web.app_context import app, DB_PATH
from core.token_handoff import consume_handoff
from core.security_audit import audit
from core.login_throttle import LoginThrottle, request_client_address

# When managed by the launcher, auth is disabled
AUTH_DISABLED = os.environ.get('AUTH_DISABLED', 'false').lower() == 'true'

def instance_session_valid():
    """Recheck launcher-granted access on every HTTP or Socket.IO request."""
    if not session.get('launcher_session_token'):
        return not os.environ.get('SERVEIT_LAUNCHER_SESSION_URL') or not session.get('launcher_user_id')
    import requests
    url = os.environ.get('SERVEIT_LAUNCHER_SESSION_URL', '')
    key = os.environ.get('AUTO_LOGIN_TOKEN', '')
    if not url or not key:
        return False
    try:
        with requests.Session() as client:
            client.trust_env = False
            response = client.post(url, json={'instance_id': int(os.environ['SERVEIT_INSTANCE_ID']),
                'user_id': session.get('launcher_user_id'), 'session_token': session['launcher_session_token']},
                headers={'Authorization': 'Bearer ' + key},
                verify=os.environ.get('REQUESTS_CA_BUNDLE') or True, timeout=5, allow_redirects=False)
            return response.status_code == 200
    except (requests.RequestException, ValueError, KeyError):
        return False

# These routes expose or modify complete backups and require authentication even
# when the ordinary UI authentication is disabled. The launcher uses the
# existing per-instance token during the transition to dedicated credentials.
_BACKUP_ENDPOINTS = frozenset({
    'backup_database', 'backup_artifacts', 'restore_artifacts', 'upload_database',
    # Full unscrubbed SQLite / artifact downloads — same token gate as backup.
    'download_database', 'download_raw_data',
})


def _has_backup_token():
    expected = os.environ.get('SERVEIT_BACKUP_TOKEN') or os.environ.get('AUTO_LOGIN_TOKEN', '')
    auth = request.authorization
    return bool(expected and auth and auth.type.lower() == 'bearer' and auth.token
                and hmac.compare_digest(auth.token.encode(), expected.encode()))


def _require_backup_auth():
    if request.endpoint in _BACKUP_ENDPOINTS:
        allowed = ('user' in session and instance_session_valid()) or _has_backup_token()
        audit('instance.backup_access', actor=session.get('user') or 'service',
              outcome='success' if allowed else 'denied', operation=request.endpoint)
        if not allowed:
            return jsonify({'error': 'authentication_required'}), 401


def _has_any_users():
    conn = sqlite3.connect(DB_PATH)
    conn.execute('CREATE TABLE IF NOT EXISTS users (id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT UNIQUE NOT NULL, password_hash TEXT NOT NULL, created_at TEXT NOT NULL)')
    count = conn.execute('SELECT COUNT(*) FROM users').fetchone()[0]
    conn.close()
    return count > 0


def _create_user(username, password):
    with sqlite3.connect(DB_PATH, timeout=10) as conn:
        conn.execute('BEGIN IMMEDIATE')
        if conn.execute('SELECT 1 FROM users LIMIT 1').fetchone():
            return False
        conn.execute('INSERT INTO users (username, password_hash, created_at) VALUES (?, ?, ?)',
                     (username, generate_password_hash(password), datetime.now().isoformat()))
    return True


def _check_auth(username, password):
    conn = sqlite3.connect(DB_PATH)
    row = conn.execute('SELECT password_hash FROM users WHERE username = ?', (username,)).fetchone()
    conn.close()
    return row is not None and check_password_hash(row[0], password)


def register_auth_routes():
    """Register auth routes on the Flask app. Call once at startup."""

    @app.route('/setup', methods=['GET', 'POST'])
    def setup():
        if _has_any_users():
            return redirect(url_for('login'))
        error = None
        if request.method == 'POST':
            username = request.form.get('username', '').strip()
            password = request.form.get('password', '')
            confirm = request.form.get('confirm_password', '')
            if len(username) < 3:
                error = 'Username must be at least 3 characters.'
            elif len(password) < 12:
                error = 'Password must be at least 12 characters.'
            elif password != confirm:
                error = 'Passwords do not match.'
            else:
                if not _create_user(username, password):
                    return redirect(url_for('login'))
                session.permanent = True
                app.permanent_session_lifetime = timedelta(hours=24)
                session['user'] = username
                session['_created'] = datetime.now().timestamp()
                return redirect(url_for('index'))
        return render_template('setup.html', error=error)

    @app.route('/login', methods=['GET', 'POST'])
    def login():
        if not _has_any_users():
            return redirect(url_for('setup'))
        error = None
        if request.method == 'POST':
            username = request.form.get('username', '')
            allowed, retry_after = LoginThrottle(DB_PATH, app.secret_key).reserve(request_client_address(request), username)
            if not allowed:
                audit('instance.login', actor=username, outcome='rate_limited')
                return render_template('login.html', error='Too many login attempts. Try again shortly.'), 429, {'Retry-After': str(retry_after)}
            else:
                password = request.form.get('password', '')
                if _check_auth(username, password):
                    audit('instance.login', actor=username)
                    session.permanent = True
                    app.permanent_session_lifetime = timedelta(hours=24)
                    session['user'] = username
                    session['_created'] = datetime.now().timestamp()
                    return redirect(url_for('index'))
                audit('instance.login', actor=username, outcome='denied')
                error = 'Invalid username or password.'
        return render_template('login.html', error=error)

    @app.route('/logout')
    def logout():
        session.clear()
        return redirect(url_for('login'))

    @app.route('/auto-login', methods=['POST'])
    def auto_login():
        """Exchange an instance token for a browser session without a URL secret."""
        token = request.form.get('token', '')
        if not token:
            return redirect(url_for('login'))
        expected = os.environ.get('AUTO_LOGIN_TOKEN', '')
        payload = consume_handoff(expected, token, DB_PATH)
        if not payload:
            audit('instance.handoff', outcome='denied')
            return redirect(url_for('login'))
        # Find the first user and log them in
        conn = sqlite3.connect(DB_PATH)
        row = conn.execute('SELECT username FROM users ORDER BY id LIMIT 1').fetchone()
        conn.close()
        if row:
            audit('instance.handoff', actor=row[0])
            session.clear()
            session.permanent = True
            if 'session_expires_at' in payload:
                session['_serveit_expires_at'] = payload['session_expires_at']
            session['user'] = row[0]
            if payload.get('session_token') and payload.get('user_id'):
                session['launcher_session_token'] = payload['session_token']
                session['launcher_user_id'] = payload['user_id']
            session['_created'] = datetime.now().timestamp()
        response = redirect(url_for('index'))
        response.headers['Cache-Control'] = 'no-store'
        response.headers['Referrer-Policy'] = 'no-referrer'
        return response

    @app.before_request
    def require_auth():
        if request.environ.get('serveit.proxy_rejected'):
            return jsonify({'error': 'invalid_proxy_identity'}), 403
        if (os.environ.get('SERVEIT_TARGET_ONLY', '').lower() == 'true'
                and not request.environ.get('serveit.proxy_identity')
                and not (request.remote_addr in ('127.0.0.1', '::1')
                         and request.path.startswith('/api/') and request.authorization
                         and request.authorization.type.lower() == 'bearer')
                and request.endpoint != 'healthz'):
            return jsonify({'error': 'launcher_proxy_required'}), 403
        if request.endpoint in _BACKUP_ENDPOINTS:
            return _require_backup_auth()
        if request.path.startswith('/api/'):
            auth = request.authorization
            expected = os.environ.get('SERVEIT_MCP_TOKEN') or os.environ.get('AUTO_LOGIN_TOKEN', '')
            if expected and auth and auth.type.lower() == 'bearer' and auth.token:
                from core.mcp_credentials import api_allowed, verify_mcp_credential
                scope = verify_mcp_credential(expected, auth.token)
                if scope and api_allowed(scope, request.method, request.path):
                    # Stash the verified scope so routes can distinguish a
                    # scoped MCP credential from a session/proxy caller.
                    g.mcp_scope = scope
                    return
                # Existing standalone integrations can explicitly retain their
                # configured static key; launcher-managed instances fail closed.
                if (os.environ.get('SERVEIT_ALLOW_LEGACY_MCP_TOKEN', '').lower() == 'true'
                        and hmac.compare_digest(auth.token.encode(), expected.encode())):
                    return
                return jsonify({'error': 'invalid_or_insufficient_credential'}), 403
        if request.environ.get('serveit.proxy_identity'):
            return
        if AUTH_DISABLED:
            return
        if request.endpoint in ('login', 'setup', 'auto_login', 'static', 'proxy_mcp', 'healthz'):
            return
        if not _has_any_users():
            return redirect(url_for('setup'))
        if 'user' not in session:
            return redirect(url_for('login'))
        if not instance_session_valid():
            session.clear()
            if request.path.startswith('/api/'):
                return jsonify({'error': 'session_expired'}), 401
            return redirect(url_for('login'))
