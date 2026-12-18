"""Short-lived signed browser handoffs with replay protection."""

import hashlib
import secrets
import sqlite3
import time

from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

_SALT = 'serveit-browser-handoff-v1'


def issue_handoff(key, user_id=None, session_token=None, session_expires_at=None):
    if not key:
        raise ValueError('Instance handoff credential is unavailable')
    payload = {'nonce': secrets.token_urlsafe(32)}
    if user_id is not None:
        payload['user_id'] = user_id
    if session_token:
        payload['session_token'] = session_token
        payload['session_expires_at'] = session_expires_at
    return URLSafeTimedSerializer(key, salt=_SALT).dumps(payload)


def consume_handoff(key, token, db_path, max_age=60):
    if not key or not token or len(token) > 2048:
        return False
    try:
        payload = URLSafeTimedSerializer(key, salt=_SALT).loads(token, max_age=max_age)
        nonce = payload.get('nonce') if isinstance(payload, dict) else None
        if not isinstance(nonce, str) or len(nonce) < 32:
            return False
    except (BadSignature, SignatureExpired, ValueError, TypeError):
        return False
    now = int(time.time())
    digest = hashlib.sha256(nonce.encode()).hexdigest()
    with sqlite3.connect(db_path, timeout=10) as conn:
        conn.execute('CREATE TABLE IF NOT EXISTS consumed_handoffs (nonce TEXT PRIMARY KEY, consumed_at INTEGER NOT NULL)')
        conn.execute('DELETE FROM consumed_handoffs WHERE consumed_at < ?', (now - max_age - 60,))
        try:
            conn.execute('INSERT INTO consumed_handoffs VALUES (?, ?)', (digest, now))
        except sqlite3.IntegrityError:
            return False
    return payload
