import json
import os
import sqlite3
import time

from core.security_audit import audit, configure_audit_storage


def test_audit_persistence_is_private_and_retention_is_separate(monkeypatch, tmp_path):
    monkeypatch.delenv('SERVEIT_AUDIT_DB', raising=False)
    monkeypatch.setenv('SERVEIT_AUDIT_RETENTION_DAYS', '30')
    configure_audit_storage(str(tmp_path / 'launcher.db'), 'launcher')
    path = tmp_path / 'launcher-security-audit.db'
    audit('launcher.login', actor='alice')
    assert os.stat(path).st_mode & 0o777 == 0o600
    with sqlite3.connect(path) as conn:
        assert json.loads(conn.execute('SELECT record FROM audit_events').fetchone()[0])['actor'] == 'alice'
        conn.execute('INSERT INTO audit_events (timestamp, record) VALUES (?, ?)', (int(time.time()) - 31 * 86400, '{}'))
        conn.execute("UPDATE audit_metadata SET value=0 WHERE key='last_prune'")
    audit('launcher.login', actor='bob', outcome='denied')
    with sqlite3.connect(path) as conn:
        rows = [json.loads(row[0]) for row in conn.execute('SELECT record FROM audit_events')]
    assert [row['actor'] for row in rows] == ['alice', 'bob']
