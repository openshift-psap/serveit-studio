"""Persistent, atomic login-attempt limits and trusted-proxy address handling."""

import hashlib
import hmac
import ipaddress
import os
import sqlite3
import time


def _ip(value):
    try:
        return ipaddress.ip_address(value)
    except (ValueError, TypeError):
        return None


def client_address(remote_addr, forwarded_for=None, trusted_proxy_cidrs=''):
    """Trust forwarded addresses only while walking explicitly trusted hops."""
    peer = _ip(remote_addr)
    if peer is None:
        return 'unknown'
    networks = []
    for value in trusted_proxy_cidrs.split(','):
        if value.strip():
            try:
                networks.append(ipaddress.ip_network(value.strip(), strict=True))
            except ValueError as exc:
                raise ValueError('Invalid SERVEIT_TRUSTED_PROXY_CIDRS') from exc
    def trusted(address):
        return any(address.version == net.version and address in net for net in networks)
    if not trusted(peer) or not forwarded_for:
        return str(peer)
    chain = forwarded_for.split(',')
    if len(chain) > 20 or any(_ip(value.strip()) is None for value in chain):
        return str(peer)
    current = peer
    for value in reversed(chain):
        if not trusted(current):
            break
        current = _ip(value.strip())
    return str(current)


def _key(secret, scope, value):
    return hmac.new(secret.encode(), (scope + '\0' + value).encode(), hashlib.sha256).hexdigest()


class LoginThrottle:
    """Bound each client/account and aggregate client; rows contain only HMACs."""

    def __init__(self, db_path, secret, window=60, pair_limit=5, client_limit=30):
        self.db_path = db_path
        self.secret = secret
        self.window = window
        self.pair_limit = pair_limit
        self.client_limit = client_limit
        if not secret:
            raise ValueError('A persistent signing secret is required')

    def reserve(self, client, username, now=None):
        """Reserve a slot before password verification, including concurrent calls."""
        now = int(time.time() if now is None else now)
        username = str(username or '')[:256].casefold()
        identities = [('client', client, self.client_limit),
                      ('pair', client + '\0' + username, self.pair_limit)]
        with sqlite3.connect(self.db_path, timeout=10) as conn:
            conn.execute('CREATE TABLE IF NOT EXISTS login_throttle (identity TEXT PRIMARY KEY, window_start INTEGER NOT NULL, attempts INTEGER NOT NULL)')
            conn.execute('BEGIN IMMEDIATE')
            conn.execute('DELETE FROM login_throttle WHERE window_start <= ?', (now - self.window,))
            # Bound storage even if attackers rotate usernames or source IPs.
            if conn.execute('SELECT COUNT(*) FROM login_throttle').fetchone()[0] >= 100000:
                return False, self.window
            buckets = []
            for scope, value, limit in identities:
                key = _key(self.secret, scope, value)
                row = conn.execute('SELECT window_start, attempts FROM login_throttle WHERE identity = ?', (key,)).fetchone()
                if row and row[1] >= limit:
                    return False, max(1, self.window - (now - row[0]))
                buckets.append((key, row[0] if row else now, (row[1] if row else 0) + 1))
            conn.executemany('INSERT OR REPLACE INTO login_throttle VALUES (?, ?, ?)', buckets)
        return True, 0


def request_client_address(request):
    return client_address(request.remote_addr, request.headers.get('X-Forwarded-For'),
                          os.environ.get('SERVEIT_TRUSTED_PROXY_CIDRS', ''))
