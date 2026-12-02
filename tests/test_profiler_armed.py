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
