"""Encrypt application credentials with a per-installation Fernet key."""

import os
import time
from pathlib import Path

PREFIX = 'fernet:v1:'


def _cipher(db_path):
    from cryptography.fernet import Fernet
    key_path = Path(os.environ.get('SERVEIT_CREDENTIAL_KEY_FILE') or
                    str(Path(db_path).parent / '.credential_key'))
    key_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        # A concurrent process may have created the file but not written it.
        for _ in range(100):
            if key_path.stat().st_size:
                break
            time.sleep(.01)
    else:
        with os.fdopen(fd, 'wb') as output:
            output.write(Fernet.generate_key())
    os.chmod(key_path, 0o600)
    return Fernet(key_path.read_bytes())


def encrypt(value, db_path):
    if not value or value.startswith(PREFIX):
        return value
    return PREFIX + _cipher(db_path).encrypt(value.encode()).decode()


def decrypt(value, db_path):
    if not value or not value.startswith(PREFIX):
        return value
    return _cipher(db_path).decrypt(value[len(PREFIX):].encode()).decode()
