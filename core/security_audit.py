"""Structured security audit events without credentials or request bodies."""

import json
import logging
import os
import sqlite3
from datetime import datetime, timezone

logger = logging.getLogger('serveit.security.audit')


def configure_audit_storage(db_path, app):
    """Store security events independently from user-clearable console logs."""
    if app not in ('launcher', 'instance'):
        raise ValueError('Invalid audit application')
    os.environ['SERVEIT_AUDIT_DB'] = os.path.join(os.path.dirname(db_path), f'{app}-security-audit.db')


def audit(event, actor=None, outcome='success', **metadata):
    record = {'event': event, 'actor': actor or 'anonymous', 'outcome': outcome,
              'timestamp': datetime.now(timezone.utc).isoformat()}
    record.update(metadata)
    logger.info(json.dumps(record, sort_keys=True, default=str))
    path = os.environ.get('SERVEIT_AUDIT_DB')
    if not path:
        return
    try:
        retention = int(os.environ.get('SERVEIT_AUDIT_RETENTION_DAYS', '90'))
        if not 1 <= retention <= 3650:
            raise ValueError('audit retention must be between 1 and 3650 days')
        fd = os.open(path, os.O_CREAT | os.O_WRONLY, 0o600)
        os.close(fd)
        os.chmod(path, 0o600)
        with sqlite3.connect(path, timeout=10) as conn:
            conn.execute('CREATE TABLE IF NOT EXISTS audit_events (id INTEGER PRIMARY KEY, timestamp INTEGER NOT NULL, record TEXT NOT NULL)')
            conn.execute('CREATE INDEX IF NOT EXISTS idx_audit_timestamp ON audit_events(timestamp)')
            now = int(datetime.now(timezone.utc).timestamp())
            conn.execute('INSERT INTO audit_events (timestamp, record) VALUES (?, ?)',
                         (now, json.dumps(record, sort_keys=True, default=str)))
            conn.execute('CREATE TABLE IF NOT EXISTS audit_metadata (key TEXT PRIMARY KEY, value INTEGER NOT NULL)')
            last = conn.execute("SELECT value FROM audit_metadata WHERE key = 'last_prune'").fetchone()
            if not last or last[0] < now - 86400:
                conn.execute('DELETE FROM audit_events WHERE timestamp < ?', (now - retention * 86400,))
                conn.execute("INSERT OR REPLACE INTO audit_metadata VALUES ('last_prune', ?)", (now,))
    except (OSError, ValueError, sqlite3.Error):
        logger.exception('Failed to persist security audit event')
