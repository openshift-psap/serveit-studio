"""Landing on Step 3 must always release a stale model-download lock.

Pinned via source inspection (same convention as
test_model_download_failfast.py — no pods, no network): the lock release is
server-arbitrated (only /api/status's model_download_in_flight keeps the
lock), every navigation to step 3 triggers it, and the Next gate re-derives
honestly afterwards.
"""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MODEL_CACHE = (ROOT / 'web' / 'static' / 'js' / 'modules' / 'model-cache.js').read_text()
NAV = (ROOT / 'web' / 'static' / 'js' / 'modules' / 'navigation.js').read_text()


def test_release_helper_is_server_arbitrated():
    i = MODEL_CACHE.index('window.releaseModelLockIfIdle')
    body = MODEL_CACHE[i:]
    # The server's in-flight flag is the only thing that keeps the lock.
    assert "fetch('/api/status')" in body
    assert "st.model_download_in_flight === true" in body
    # Idle (or unreachable) server -> release every client-side trace.
    assert "localStorage.removeItem('serveit-model-download')" in body
    assert "_setModelStepLocked(false)" in body
    assert "window._modelDownloadState = 'idle'" in body
    # The honest gate is re-derived, not bypassed.
    assert 'onModelSelectionChanged' in body


def test_step3_navigation_releases_the_lock():
    i = NAV.index('if (step === 3)')
    body = NAV[i:i + 600]
    assert 'releaseModelLockIfIdle' in body, \
        'goToStep(3) must call releaseModelLockIfIdle so navigation never strands a stale lock'
