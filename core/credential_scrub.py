"""Remove known credentials from historical JSON configuration snapshots."""

import json

from core.config_redaction import redact_config


def scrub_config_snapshots(conn):
    """Scrub known tables in an existing SQLite connection; return changed rows."""
    targets = {
        'ui_session_state': ('config_json',),
        'optimization_runs': ('config_json', 'ui_config_json'),
        'test_configurations': ('test_config_json',),
        'dataset_seeds': ('config_json',),
    }
    changed = 0
    conn.execute('PRAGMA secure_delete = ON')
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for table, requested in targets.items():
        if table not in tables:
            continue
        available = {row[1] for row in conn.execute(f'PRAGMA table_info({table})')}
        for column in set(requested) & available:
            for rowid, value in conn.execute(f'SELECT rowid, {column} FROM {table} WHERE {column} IS NOT NULL').fetchall():
                try:
                    parsed = json.loads(value)
                except (ValueError, TypeError):
                    continue
                clean = redact_config(parsed)
                if clean != parsed:
                    conn.execute(f'UPDATE {table} SET {column} = ? WHERE rowid = ?', (json.dumps(clean), rowid))
                    changed += 1
    return changed
