"""Tests for GAIE EPP image drift reconciliation.

Persistent EPP deployments (gaie-{aggregated,pd,ep}-epp) were only re-rolled
when their own architecture was deployed, so a bump of the configured
scheduler image silently left sibling gateways on the old image. The prereq
deploy now converges all three to the requested image.
"""

from types import SimpleNamespace

from core.prereq_manager import PrereqManager, _DEFAULT_EPP_IMAGE


class Kubectl:
    def __init__(self, images, fail_set_image=False, fail_rollout=False):
        self.images = dict(images)
        self.fail_set_image = fail_set_image
        self.fail_rollout = fail_rollout
        self.calls = []

    def run(self, args, **kwargs):
        self.calls.append(list(args))
        if args[:2] == ["get", "deployment"]:
            img = self.images.get(args[2])
            if img is None:
                return SimpleNamespace(returncode=1, stdout="", stderr="not found")
            return SimpleNamespace(returncode=0, stdout=img, stderr="")
        if args[:2] == ["set", "image"]:
            if self.fail_set_image:
                return SimpleNamespace(returncode=1, stdout="", stderr="boom")
            name = args[2].split("/", 1)[1]
            self.images[name] = args[3].split("=", 1)[1]
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if args[:2] == ["rollout", "status"]:
            if self.fail_rollout:
                return SimpleNamespace(returncode=1, stdout="", stderr="timeout")
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")


def _mgr(kubectl, scheduler_image="router:v1.1.0"):
    return PrereqManager(namespace="ns", kubectl_runner=kubectl,
                         scheduler_image=scheduler_image, gateway_class="istio")


def _log(_):
    pass


def test_drifted_siblings_are_rerolled_and_current_arch_is_skipped():
    kc = Kubectl({
        "gaie-aggregated-epp": "router:v1.1.0",
        "gaie-pd-epp": "router:v0.11.0",
        "gaie-ep-epp": "router:v0.10.0",
    })
    assert _mgr(kc)._reconcile_epp_images("aggregated", _log) is True
    assert kc.images["gaie-pd-epp"] == "router:v1.1.0"
    assert kc.images["gaie-ep-epp"] == "router:v1.1.0"
    assert kc.images["gaie-aggregated-epp"] == "router:v1.1.0"
    # the current architecture is converged by its own apply path, never set-image
    assert not any(c[:2] == ["set", "image"] and "aggregated" in c[2] for c in kc.calls)
    assert sum(1 for c in kc.calls if c[:2] == ["rollout", "status"]) == 2


def test_up_to_date_siblings_are_not_touched():
    kc = Kubectl({
        "gaie-pd-epp": "router:v1.1.0",
        "gaie-ep-epp": "router:v1.1.0",
    })
    assert _mgr(kc)._reconcile_epp_images("aggregated", _log) is True
    assert not any(c[:2] == ["set", "image"] for c in kc.calls)


def test_missing_deployment_is_skipped_not_an_error():
    kc = Kubectl({})
    assert _mgr(kc)._reconcile_epp_images("aggregated", _log) is True
    assert not any(c[:2] == ["set", "image"] for c in kc.calls)


def test_set_image_failure_is_a_prereq_failure():
    kc = Kubectl({"gaie-pd-epp": "router:v0.11.0"}, fail_set_image=True)
    assert _mgr(kc)._reconcile_epp_images("aggregated", _log) is False


def test_rollout_failure_is_a_prereq_failure():
    kc = Kubectl({"gaie-pd-epp": "router:v0.11.0"}, fail_rollout=True)
    assert _mgr(kc)._reconcile_epp_images("aggregated", _log) is False


def test_none_scheduler_image_falls_back_to_default_image():
    kc = Kubectl({"gaie-pd-epp": "router:v0.11.0"})
    assert _mgr(kc, scheduler_image=None)._reconcile_epp_images("aggregated", _log) is True
    assert kc.images["gaie-pd-epp"] == _DEFAULT_EPP_IMAGE
