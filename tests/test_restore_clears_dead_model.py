"""Restore-time model check: a restored session whose saved model is gone
from Hugging Face must lose the selection with one console line — not nag
with the Settings-token warning on every page load (the model cannot be
downloaded anyway; a token cannot resurrect a deleted repo). Explicit
user selections keep the full warning.
"""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INFO = (ROOT / 'web' / 'static' / 'js' / 'modules' / 'model-info.js').read_text()
CONFIG = (ROOT / 'web' / 'static' / 'js' / 'modules' / 'config.js').read_text()


def test_restore_path_clears_dead_model_with_one_line():
    assert 'opts.restore' in INFO
    assert 'cleared from your restored session' in INFO
    assert '_clearStagedModel' in INFO


def test_config_restore_marks_refresh_as_restore():
    assert 'refreshModelInfo({restore: true})' in CONFIG


def test_explicit_selection_keeps_the_settings_token_warning():
    # The restore branch must not remove the nag for explicit selections.
    assert 'Add or update a working Hugging Face token in Settings' in INFO


def test_restore_clear_re_enables_gallery():
    # updateUIFromConfig dims #model-gallery-section (0.35, pointer-events:none)
    # when the saved model is not in the catalog; the restore-clear must undo
    # that override or the picker stays unclickable for the session.
    assert "pointerEvents = 'auto'" in INFO
    assert "model-gallery-section" in INFO
    assert "custom-model-enabled');" in INFO or "custom-model-enabled" in INFO
    assert "translateX(0)" in INFO
