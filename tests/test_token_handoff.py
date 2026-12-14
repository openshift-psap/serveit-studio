import time

from core.token_handoff import consume_handoff, issue_handoff


def test_handoff_is_scoped_expires_and_cannot_be_replayed(tmp_path, monkeypatch):
    db = str(tmp_path / 'instance.db')
    token = issue_handoff('browser-secret')
    assert not consume_handoff('different-secret', token, db)
    assert consume_handoff('browser-secret', token, db)
    assert not consume_handoff('browser-secret', token, db)
    token = issue_handoff('browser-secret')
    import itsdangerous.timed
    original = time.time
    monkeypatch.setattr(itsdangerous.timed.time, 'time', lambda: original() + 120)
    assert not consume_handoff('browser-secret', token, db, max_age=60)
