"""Tests for GuideLLM warmup horizon resolution (user-configurable via the wizard / job YAML)."""

from types import SimpleNamespace

from core.orchestrator.guidellm import _fmt_warmup, _resolve_warmup_seconds


def _cfg(**kw):
    base = dict(test_duration=300, workload_mode='synthetic',
                dataset_source_mode='synthetic', wekatrace_native=False,
                warmup_enabled=True, warmup_duration_s=None)
    base.update(kw)
    return SimpleNamespace(**base)


def test_default_synthetic():
    assert _resolve_warmup_seconds(_cfg(test_duration=300)) == 60.0  # min(60, 300 - 30)
    assert _resolve_warmup_seconds(_cfg(test_duration=45)) == 15.0   # min(60, 45 - 30)
    assert _resolve_warmup_seconds(_cfg(test_duration=10)) == 0.0    # nothing left for measurement


def test_default_dataset_and_weka_replay_are_zero():
    assert _resolve_warmup_seconds(_cfg(workload_mode='dataset')) == 0.0
    assert _resolve_warmup_seconds(_cfg(dataset_source_mode='wekatrace', wekatrace_native=True)) == 0.0


def test_warmup_can_be_disabled():
    assert _resolve_warmup_seconds(_cfg(warmup_enabled=False)) == 0.0
    assert _resolve_warmup_seconds(_cfg(warmup_enabled=False, warmup_duration_s=45)) == 0.0


def test_explicit_duration_honored_and_clamped():
    assert _resolve_warmup_seconds(_cfg(warmup_duration_s=45)) == 45.0
    assert _resolve_warmup_seconds(_cfg(warmup_duration_s=0)) == 0.0
    assert _resolve_warmup_seconds(_cfg(warmup_duration_s=10_000, test_duration=120)) == 115.0  # clamped
    assert _resolve_warmup_seconds(_cfg(warmup_duration_s=-5)) == 0.0


def test_explicit_duration_wins_over_dataset_auto_zero():
    assert _resolve_warmup_seconds(_cfg(workload_mode='dataset', warmup_duration_s=30)) == 30.0
    assert _resolve_warmup_seconds(_cfg(dataset_source_mode='wekatrace', wekatrace_native=True,
                                         warmup_duration_s=30)) == 30.0


def test_fmt_warmup():
    assert _fmt_warmup(60) == '60'
    assert _fmt_warmup(12.5) == '12.5'
