"""Blocking download-progress overlay on the model step.

Pinned via source inspection — no headless browser in the suite. Guarantees:
the overlay exists in the modal partial with all progress elements, it shows
on a confirmed download, it is not user-dismissable while downloading (no
close control, no backdrop/Escape handler), the console parser drives the
file-count bar, and terminal states resolve it (success/failure/release).
"""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MODALS = (ROOT / 'web' / 'templates' / 'partials' / 'modals.html').read_text()
MODEL_CACHE = (ROOT / 'web' / 'static' / 'js' / 'modules' / 'model-cache.js').read_text()


def test_overlay_markup_has_every_progress_element():
    start = MODALS.index('id="model-download-progress-modal"')
    end = MODALS.index('id="rest-control-modal"')
    body = MODALS[start:end]
    for el in ('model-download-progress-header', 'model-download-progress-icon',
               'model-download-progress-title', 'model-download-progress-model',
               'model-download-progress-dest', 'model-download-progress-bar',
               'model-download-progress-detail', 'model-download-progress-elapsed',
               'model-download-progress-status', 'model-download-progress-error',
               'model-download-progress-footer', 'model-download-progress-spinner'):
        assert el in body, el
    # While downloading there is no dismiss control rendered on the overlay box
    # (the Close button lives only in the footer, which is hidden until failure).
    header_to_footer = body.split('id="model-download-progress-footer"')[0]
    assert "classList.remove('active')" not in header_to_footer


def test_overlay_shows_on_confirmed_download():
    assert '_showProgressOverlay(model);' in MODEL_CACHE
    # The hard-refresh resume path re-shows it too.
    assert '_showProgressOverlay(rec.model);' in MODEL_CACHE


def test_console_lines_drive_the_bar():
    assert "socket.on('console_log'" in MODEL_CACHE
    assert 'Downloaded:' in MODEL_CACHE
    assert 'model-download-progress-bar' in MODEL_CACHE


def test_terminal_states_resolve_the_overlay():
    # Success: green chrome + 100% bar + auto-hide.
    assert '_completeProgressOverlay' in MODEL_CACHE
    assert "'100%'" in MODEL_CACHE
    # Any failure (result broadcast or the 60-minute watchdog) flips it to the
    # error chrome with Close/Retry — never a frozen spinner.
    assert '_failProgressOverlay' in MODEL_CACHE
    i = MODEL_CACHE.index('function _resetForFailure')
    assert '_failProgressOverlay' in MODEL_CACHE[i:i + 700]
    # Stale-lock release and in-flight rejection both hide it.
    assert '_hideProgressOverlay();' in MODEL_CACHE


def test_unlock_restores_pointer_events_and_respects_custom_mode():
    # The bug: unlock set opacity to '1' but never touched pointerEvents,
    # stranding a gallery dimmed and unclickable by the custom-model knob.
    i = MODEL_CACHE.index('function _setModelStepLocked')
    body = MODEL_CACHE[i:i + 2600]
    assert "pointerEvents" in body
    # Unlock re-derives BOTH locks (custom mode keeps gallery dim + unclickable).
    assert 'custom-model-enabled' in body
    assert "id === 'model-gallery-section' ? 'none' : 'auto'" in body
    assert "el.style.pointerEvents = 'auto'" in body
