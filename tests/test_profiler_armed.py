from types import SimpleNamespace

from core.profile_collector import ProfileCollector


def _pc():
    pc = ProfileCollector.__new__(ProfileCollector)
    pc.namespace = "ns"
    pc.workload_pod = "workload"
    return pc


def test_profiler_armed_requires_marker(monkeypatch):
    pc = _pc()
    monkeypatch.setattr(pc, "_run_kubectl", lambda *a, **k: SimpleNamespace(
        returncode=0, stdout="USDT profiler_start\n"))
    assert pc._profiler_armed("pod-0", timeout_s=1) is True


def test_profiler_armed_rejects_http_only_success(monkeypatch):
    pc = _pc()
    monkeypatch.setattr(pc, "_run_kubectl", lambda *a, **k: SimpleNamespace(
        returncode=0, stdout="INFO started server\n"))
    assert pc._profiler_armed("pod-6", timeout_s=1) is False


def test_disabled_epp_profiling_does_not_warn_or_discover(monkeypatch):
    pc = _pc()
    monkeypatch.setattr(pc, '_resolve_workload_pod', lambda: None)
    monkeypatch.setattr(pc, 'discover_epp_pod', lambda *_: (_ for _ in ()).throw(AssertionError('not enabled')))
    messages = []
    config = SimpleNamespace(test_id='cycle', deploy_selector_id='deployment', architecture='aggregated',
                             test_duration=300, enable_pprof=False, enable_epp_profile=False)
    handle = pc.start_cpu_captures(config, log_callback=messages.append)
    assert handle['enable_epp'] is False
    assert messages == []


def test_enabled_epp_profiling_warns_when_target_missing(monkeypatch):
    pc = _pc()
    monkeypatch.setattr(pc, '_resolve_workload_pod', lambda: None)
    monkeypatch.setattr(pc, 'discover_epp_pod', lambda *_: None)
    messages = []
    config = SimpleNamespace(test_id='cycle', deploy_selector_id='deployment', architecture='aggregated',
                             test_duration=300, enable_pprof=False, enable_epp_profile=True)
    pc.start_cpu_captures(config, log_callback=messages.append)
    assert any('EPP pod/workload pod not found' in message for message in messages)
