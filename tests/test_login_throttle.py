import concurrent.futures
import sqlite3

from core.login_throttle import LoginThrottle, client_address


def test_client_address_only_trusts_explicit_proxy_chain():
    assert client_address('198.51.100.9', '203.0.113.7', '10.0.0.0/8') == '198.51.100.9'
    assert client_address('10.1.2.3', '203.0.113.7, 10.1.2.4', '10.0.0.0/8') == '203.0.113.7'
    assert client_address('10.1.2.3', '203.0.113.7, spoof', '10.0.0.0/8') == '10.1.2.3'
    assert client_address('10.1.2.3', '203.0.113.7', '') == '10.1.2.3'


def test_limits_are_atomic_persistent_and_do_not_store_identity(tmp_path):
    path = str(tmp_path / 'auth.db')
    throttle = LoginThrottle(path, 'persistent-key')
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: throttle.reserve('203.0.113.4', 'alice', now=100), range(8)))
    assert sum(allowed for allowed, _ in results) == 5
    assert LoginThrottle(path, 'persistent-key').reserve('203.0.113.4', 'alice', now=101)[0] is False
    assert throttle.reserve('203.0.113.4', 'bob', now=101)[0] is True
    assert throttle.reserve('203.0.113.4', 'alice', now=160)[0] is True
    with sqlite3.connect(path) as conn:
        values = repr(conn.execute('SELECT * FROM login_throttle').fetchall())
    assert 'alice' not in values and '203.0.113.4' not in values


def test_client_limit_bounds_password_spraying(tmp_path):
    throttle = LoginThrottle(str(tmp_path / 'auth.db'), 'key', client_limit=3)
    assert all(throttle.reserve('198.51.100.3', str(i), now=100)[0] for i in range(3))
    assert not throttle.reserve('198.51.100.3', 'another', now=100)[0]


def test_initial_launcher_admin_is_atomic(monkeypatch, tmp_path):
    import launcher.auth as auth
    import launcher.database as database
    path = str(tmp_path / 'launcher.db')
    monkeypatch.setattr(database, 'DB_PATH', path)
    monkeypatch.setattr(auth, 'DB_PATH', path)
    database.init_db()
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda name: auth.create_initial_admin(name, 'correct-long-password'), ['one', 'two']))
    assert sorted(results) == [False, True]
    with sqlite3.connect(path) as conn:
        assert conn.execute('SELECT count(*) FROM users WHERE is_admin=1').fetchone()[0] == 1
