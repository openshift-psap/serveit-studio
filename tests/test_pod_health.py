"""Tests for the vLLM pod-liveness probe used by deployment-reuse paths."""

from types import SimpleNamespace

from core.pod_health import pods_serving, probe_pod


class Kubectl:
    def __init__(self, serving):
        self.serving = set(serving)

    def run(self, args, **kwargs):
        if args[:2] == ["exec", args[1]]:
            return SimpleNamespace(returncode=0 if args[1] in self.serving else 1,
                                   stdout="", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")


def test_all_pods_serving_is_true():
    kc = Kubectl({"p1", "p2"})
    assert pods_serving(kc, "ns", ["p1", "p2"]) is True


def test_one_unserving_pod_is_false():
    kc = Kubectl({"p1"})
    assert pods_serving(kc, "ns", ["p1", "p2"]) is False


def test_empty_pod_list_is_false():
    assert pods_serving(Kubectl(set()), "ns", []) is False


def test_probe_failure_is_false():
    kc = Kubectl(set())
    assert probe_pod(kc, "ns", "p1") is False


def test_probe_success_is_true():
    kc = Kubectl({"p1"})
    assert probe_pod(kc, "ns", "p1") is True
