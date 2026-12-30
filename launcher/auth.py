"""Launcher authentication — signup, login, session management."""

import sqlite3
from datetime import datetime
from flask import render_template, request, redirect, url_for, session, jsonify, current_app
from werkzeug.security import generate_password_hash, check_password_hash

from launcher.database import DB_PATH
from core.security_audit import audit
from core.login_throttle import LoginThrottle, request_client_address
from core.session_lifetime import DEFAULT_LIFETIME, UNLIMITED, parse_lifetime, set_session_lifetime
import os
import logging
import hmac

logger = logging.getLogger(__name__)

# Launcher AUTH_DISABLED handling — mirrors web/auth.py _auth_bypass_effective.
# If AUTH_DISABLED would bypass but sensitive envs are present, require ALLOW_UNAUTH.
_SENSITIVE_AUTH_ENVS = (
    'LAUNCHER_TOKEN',
    'OIDC_ISSUER', 'OIDC_CLIENT_ID', 'OIDC_DISCOVERY_URL',
    'OAUTH_ISSUER', 'OAUTH_CLIENT_ID', 'KEYCLOAK_URL',
    'SERVEIT_LAUNCHER_SESSION_URL', 'AUTO_LOGIN_TOKEN',
    'SERVEIT_MCP_TOKEN', 'SERVEIT_TARGET_ONLY',
    'AUTH_DISABLED',
)

def _launcher_auth_bypass_effective() -> bool:
    if os.environ.get('AUTH_DISABLED', 'false').lower() != 'true':
        return False
    sensitive_present = any(os.environ.get(k) for k in _SENSITIVE_AUTH_ENVS if k != 'AUTH_DISABLED')
    # Also consider LAUNCHER_TOKEN / OIDC presence even if AUTH_DISABLED itself set
    if not sensitive_present:
        return True
    allow_unauth = os.environ.get('ALLOW_UNAUTH', '').lower() == 'true'
    if not allow_unauth:
        logger.warning(
            "AUTH_DISABLED=true but sensitive env present (%s) — bypass denied; set ALLOW_UNAUTH=true to explicitly permit",
            ", ".join(k for k in _SENSITIVE_AUTH_ENVS if os.environ.get(k)),
        )
        return False
    return True


def _launcher_bearer_valid() -> bool:
    """Check Authorization Bearer against known launcher tokens when auth would otherwise be bypassed."""
    expected_tokens = [
        os.environ.get('LAUNCHER_TOKEN', ''),
        os.environ.get('AUTO_LOGIN_TOKEN', ''),
        os.environ.get('SERVEIT_MCP_TOKEN', ''),
        os.environ.get('SERVEIT_BACKUP_TOKEN', ''),
    ]
    expected_tokens = [t for t in expected_tokens if t]
    if not expected_tokens:
        return False
    from flask import request as flask_request
    auth = flask_request.authorization
    if not auth or auth.type.lower() != 'bearer' or not auth.token:
        return False
    for exp in expected_tokens:
        if hmac.compare_digest(auth.token.encode(), exp.encode()):
            return True
    return False

def _allowed_attempt(username):
    return LoginThrottle(DB_PATH, current_app.secret_key).reserve(request_client_address(request), username)


def has_any_users():
    conn = sqlite3.connect(DB_PATH)
    conn.execute('CREATE TABLE IF NOT EXISTS users (id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT UNIQUE NOT NULL, password_hash TEXT NOT NULL, is_admin INTEGER NOT NULL DEFAULT 0, must_reset INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL)')
    count = conn.execute('SELECT COUNT(*) FROM users').fetchone()[0]
    conn.close()
    return count > 0


def create_user(username, password, is_admin=False):
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        'INSERT INTO users (username, password_hash, is_admin, must_reset, created_at) VALUES (?, ?, ?, 0, ?)',
        (username, generate_password_hash(password), 1 if is_admin else 0, datetime.now().isoformat())
    )
    conn.commit()
    conn.close()


def create_initial_admin(username, password):
    """Atomically admit one bootstrap administrator even under concurrent setup."""
    with sqlite3.connect(DB_PATH, timeout=10) as conn:
        conn.execute('BEGIN IMMEDIATE')
        if conn.execute('SELECT 1 FROM users LIMIT 1').fetchone():
            return False
        conn.execute('INSERT INTO users (username,password_hash,is_admin,must_reset,created_at) VALUES (?,?,1,0,?)',
                     (username, generate_password_hash(password), datetime.now().isoformat()))
    return True


def check_auth(username, password):
    conn = sqlite3.connect(DB_PATH)
    row = conn.execute('SELECT id, password_hash, is_admin, must_reset FROM users WHERE username = ?', (username,)).fetchone()
    conn.close()
    if row and check_password_hash(row[1], password):
        return row[0], bool(row[2]), bool(row[3])
    return None, False, False


def reset_password(user_id, new_password):
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        'UPDATE users SET password_hash = ?, must_reset = 1, session_epoch = session_epoch + 1 WHERE id = ?',
        (generate_password_hash(new_password), user_id)
    )
    conn.execute('DELETE FROM instance_sessions WHERE user_id = ?', (user_id,))
    conn.commit()
    conn.close()


def change_own_password(user_id, new_password):
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        'UPDATE users SET password_hash = ?, must_reset = 0, session_epoch = session_epoch + 1 WHERE id = ?',
        (generate_password_hash(new_password), user_id)
    )
    conn.execute('DELETE FROM instance_sessions WHERE user_id = ?', (user_id,))
    conn.commit()
    conn.close()


def get_user_id():
    return session.get('user_id')


def _session_epoch(user_id):
    conn = sqlite3.connect(DB_PATH)
    try:
        row = conn.execute('SELECT session_epoch FROM users WHERE id = ?', (user_id,)).fetchone()
        return row[0] if row else None
    finally:
        conn.close()


def credential_lifetime(user_id):
    conn = sqlite3.connect(DB_PATH)
    try:
        row = conn.execute('SELECT credential_lifetime FROM users WHERE id = ?', (user_id,)).fetchone()
        value = row[0] if row else str(DEFAULT_LIFETIME)
        return parse_lifetime(UNLIMITED if value == UNLIMITED else int(value))
    finally:
        conn.close()


def start_session(user_id, username, admin, must_reset=False):
    session.clear()
    set_session_lifetime(session, credential_lifetime(user_id))
    session['user_id'] = user_id
    session['username'] = username
    session['is_admin'] = admin
    session['session_epoch'] = _session_epoch(user_id)
    session['must_reset'] = must_reset


def get_username():
    return session.get('username')


def is_admin():
    return session.get('is_admin', False)


def register_auth_routes(app):

    @app.route('/setup', methods=['GET', 'POST'])
    def setup():
        if has_any_users():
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
                if not create_initial_admin(username, password):
                    return redirect(url_for('login'))
                user_id, admin, _ = check_auth(username, password)
                start_session(user_id, username, admin)
                return redirect(url_for('dashboard'))
        return render_template('login.html', setup=True, error=error)

    @app.route('/login', methods=['GET', 'POST'])
    def login():
        if not has_any_users():
            return redirect(url_for('setup'))
        error = None
        if request.method == 'POST':
            username = request.form.get('username', '')
            allowed, retry_after = _allowed_attempt(username)
            if not allowed:
                audit('launcher.login', outcome='rate_limited')
                return render_template('login.html', setup=False, error='Too many login attempts. Try again shortly.'), 429, {'Retry-After': str(retry_after)}
            password = request.form.get('password', '')
            user_id, admin, must_reset = check_auth(username, password)
            if user_id:
                audit('launcher.login', actor=username)
                start_session(user_id, username, admin, must_reset)
                if must_reset:
                    return redirect(url_for('reset_password_page'))
                return redirect(url_for('dashboard'))
            error = 'Invalid username or password.'
            audit('launcher.login', actor=username, outcome='denied')
        return render_template('login.html', setup=False, error=error)

    @app.route('/api/session', methods=['POST'])
    def api_session():
        """Authenticate an API/MCP client and issue a launcher session cookie."""
        data = request.get_json(silent=True) or {}
        username = data.get('username', '')
        password = data.get('password', '')
        if not isinstance(username, str) or not isinstance(password, str):
            return jsonify({'error': 'invalid_credentials'}), 401
        allowed, retry_after = _allowed_attempt(username)
        if not allowed:
            audit('launcher.api_login', actor=username, outcome='rate_limited')
            return jsonify({'error': 'rate_limited'}), 429, {'Retry-After': str(retry_after)}
        user_id, admin, must_reset = check_auth(username, password)
        if not user_id:
            audit('launcher.api_login', actor=username, outcome='denied')
            return jsonify({'error': 'invalid_credentials'}), 401
        if must_reset:
            return jsonify({'error': 'password_reset_required'}), 403
        audit('launcher.api_login', actor=username)
        start_session(user_id, username, admin)
        return jsonify({'ok': True, 'username': username})

    @app.route('/reset-password', methods=['GET', 'POST'])
    def reset_password_page():
        if 'user_id' not in session:
            return redirect(url_for('login'))
        if session.get('session_epoch', 0) != _session_epoch(session['user_id']):
            session.clear()
            return redirect(url_for('login'))
        error = None
        if request.method == 'POST':
            password = request.form.get('password', '')
            confirm = request.form.get('confirm_password', '')
            if len(password) < 12:
                error = 'Password must be at least 12 characters.'
            elif password != confirm:
                error = 'Passwords do not match.'
            else:
                change_own_password(session['user_id'], password)
                audit('launcher.password_change', actor=session.get('username'))
                session['must_reset'] = False
                session['session_epoch'] = _session_epoch(session['user_id'])
                return redirect(url_for('dashboard'))
        return render_template('login.html', reset=True, error=error)

    @app.route('/logout')
    def logout():
        if session.get('user_id'):
            conn = sqlite3.connect(DB_PATH)
            try:
                conn.execute('UPDATE users SET session_epoch = session_epoch + 1 WHERE id = ?', (session['user_id'],))
                conn.execute('DELETE FROM instance_sessions WHERE user_id = ?', (session['user_id'],))
                conn.commit()
            finally:
                conn.close()
        session.clear()
        return redirect(url_for('login'))

    @app.before_request
    def require_auth():
        # Instance bearer credentials are verified against that instance in the
        # proxy route. Browser requests still require a valid Launcher session.
        if request.endpoint == 'proxy_instance' and request.authorization and request.authorization.type.lower() == 'bearer':
            return
        if request.endpoint in ('login', 'setup', 'reset_password_page', 'logout', 'static', 'proxy_mcp', 'api_session', 'validate_instance_session', 'healthz'):
            return
        # Launcher instances unauthenticated direct: when AUTH_DISABLED would bypass
        # but instances exist, enforce Bearer token check. Fail-closed with 401 + log.
        if request.path.startswith('/api/instances'):
            # If no session, check if bypass would be allowed; if not, require token.
            if 'user_id' not in session:
                # Check if there are any instances — if none, allow setup flow; if some, enforce.
                try:
                    conn = sqlite3.connect(DB_PATH)
                    cnt = conn.execute('SELECT COUNT(*) FROM instances').fetchone()[0]
                    conn.close()
                except Exception:
                    cnt = 0
                if cnt > 0:
                    # If AUTH_DISABLED bypass would be effective, we would have returned already.
                    # Here we are in the no-session path: check bearer token.
                    if _launcher_bearer_valid():
                        return
                    # If launcher is in bypass mode (ALLOW_UNAUTH), still require token for instances
                    if _launcher_auth_bypass_effective():
                        # Bypass explicitly allowed — but task says instances still need token.
                        # So even with ALLOW_UNAUTH, instances endpoints require bearer unless log says otherwise.
                        # We enforce token anyway and log.
                        if not _launcher_bearer_valid():
                            logger.warning("launcher /api/instances access denied — AUTH_DISABLED but instances exist; bearer token required")
                            return jsonify({'error': 'authentication_required', 'reason': 'launcher token required for /api/instances'}), 401
                        return
                    logger.warning("launcher /api/instances unauthenticated access denied — bearer token required")
                    return jsonify({'error': 'authentication_required'}), 401
        # Honor explicit ALLOW_UNAUTH bypass for non-instance routes (fail-closed elsewhere handles)
        if _launcher_auth_bypass_effective():
            return
        if os.environ.get('AUTH_DISABLED', 'false').lower() == 'true' and not _launcher_auth_bypass_effective():
            # AUTH_DISABLED requested but denied — enforce auth with clear message
            if request.path.startswith('/api/'):
                return jsonify({'error': 'authentication_required', 'reason': 'AUTH_DISABLED denied — set ALLOW_UNAUTH=true to permit'}), 401
            return redirect(url_for('login'))
        if not has_any_users():
            if request.path.startswith('/api/'):
                return jsonify({'error': 'setup_required'}), 401
            return redirect(url_for('setup'))
        if 'user_id' not in session:
            if request.path.startswith('/api/'):
                return jsonify({'error': 'session_expired'}), 401
            return redirect(url_for('login'))
        conn = sqlite3.connect(DB_PATH)
        try:
            row = conn.execute('SELECT username, is_admin, must_reset, session_epoch FROM users WHERE id = ?',
                               (session['user_id'],)).fetchone()
        finally:
            conn.close()
        if not row:
            session.clear()
            if request.path.startswith('/api/'):
                return jsonify({'error': 'session_expired'}), 401
            return redirect(url_for('login'))
        if session.get('session_epoch', 0) != row[3]:
            session.clear()
            if request.path.startswith('/api/'):
                return jsonify({'error': 'session_expired'}), 401
            return redirect(url_for('login'))
        session['username'] = row[0]
        session['is_admin'] = bool(row[1])
        session['must_reset'] = bool(row[2])
        if session['must_reset']:
            if request.path.startswith('/api/'):
                return jsonify({'error': 'password_reset_required'}), 403
            return redirect(url_for('reset_password_page'))
