"""Tests for the vLLM pod-readiness probe used by deployment-reuse paths.

The probe reads the vLLM container's own readiness status — the same
signal the deployment-ready wait uses — instead of an exec-based HTTP
probe (which the routing-proxy sidecar satisfied even for dead engines).
"""

from types import SimpleNamespace

from core.pod_health import pods_serving, probe_pod


class Kubectl:
    def __init__(self, ready_map, rc=0):
        self.ready_map = dict(ready_map)
        self.rc = rc

    def run(self, args, **kwargs):
        if args[:2] == ["get", "pods"]:
            lines = [f"{name}={'true' if ready else 'false'}"
                     for name, ready in self.ready_map.items()]
            return SimpleNamespace(returncode=self.rc, stdout="\n".join(lines), stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")


def test_all_pods_ready_is_true():
    kc = Kubectl({"p1": True, "p2": True})
    assert pods_serving(kc, "ns", ["p1", "p2"]) is True


def test_one_not_ready_pod_is_false():
    kc = Kubectl({"p1": True, "p2": False})
    assert pods_serving(kc, "ns", ["p1", "p2"]) is False


def test_pod_missing_from_status_is_false():
    kc = Kubectl({"p1": True})
    assert pods_serving(kc, "ns", ["p1", "p2"]) is False


def test_kubectl_failure_is_false():
    kc = Kubectl({"p1": True}, rc=1)
    assert pods_serving(kc, "ns", ["p1"]) is False


def test_empty_pod_list_is_false():
    assert pods_serving(Kubectl({}), "ns", []) is False


def test_probe_pod_true_and_false():
    kc = Kubectl({"p1": True, "p2": False})
    assert probe_pod(kc, "ns", "p1") is True
    assert probe_pod(kc, "ns", "p2") is False
    assert probe_pod(kc, "ns", "p3") is False
