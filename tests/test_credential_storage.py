import os
import sqlite3

from core.database_manager import DatabaseManager


def test_mlflow_password_encrypted_and_legacy_migrated(tmp_path):
    path = str(tmp_path / 'serveit.db')
    db = DatabaseManager(path)
    db.save_mlflow_config('https://example.test', password='private-value')
    with sqlite3.connect(path) as conn:
        stored = conn.execute('SELECT password FROM mlflow_config').fetchone()[0]
        assert stored.startswith('fernet:v1:')
        assert 'private-value' not in stored
        conn.execute('UPDATE mlflow_config SET password = ?', ('legacy-value',))
    migrated = DatabaseManager(path)
    assert migrated.get_mlflow_config()['password'] == 'legacy-value'
    with sqlite3.connect(path) as conn:
        assert conn.execute('SELECT password FROM mlflow_config').fetchone()[0].startswith('fernet:v1:')
    assert os.stat(tmp_path / '.credential_key').st_mode & 0o777 == 0o600
