"""Unit tests for the deploy-reuse smoke gate.

Kubelet readiness lies — the vLLM container reports ready while the engine
never finished loading (run 505). Reusing a deployment must therefore be
gated on a real completion through the gateway; this gate is the decisive
check both the EPP sweep reuse path (sibling deployments) and the
same-selector reuse path must pass before skipping a fresh deploy.
"""

import types

from core.config_generator import TestConfig
from core.orchestrator.guidellm import GuidellmMixin


class _CP:
    def __init__(self, returncode=0, stdout='', stderr=''):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class Harness(GuidellmMixin):
    """Minimal host for the mixin — no cluster access."""

    def __init__(self, endpoint='http://gw.example', pod_running='workload-pod',
                 ensure_ok=True, smoke_result=True):
        self.namespace = 'test-ns'
        self._guidellm_pod_name = pod_running or 'serveit-workload'
        self._endpoint = endpoint
        self._pod_running = pod_running
        self._ensure_ok = ensure_ok
        self._smoke_result = smoke_result
        self.smoke_calls = []
        self.ensure_calls = 0

    # -- stubs ----------------------------------------------------------
    def _get_service_endpoint(self, test_id, architecture, log_callback=None):
        return self._endpoint

    def _resolve_guidellm_pod_name(self, require_running=False):
        return self._pod_running

    def ensure_guidellm_pod(self, config, log_callback=None):
        self.ensure_calls += 1
        return self._ensure_ok

    def _smoke_test_gateway(self, endpoint, config, log_callback=None,
                            timeout=60, attempts=3):
        self.smoke_calls.append((endpoint, timeout, attempts))
        return self._smoke_result


def make_config(**overrides):
    defaults = dict(
        test_id='unit-run', architecture='pd',
        model_name='meta-llama/Llama-3.1-70B-Instruct', namespace='test-ns',
        isl=128, osl=32, num_users=4, tensor_parallelism=4, replicas=1,
        test_duration=60,
    )
    defaults.update(overrides)
    return TestConfig(**defaults)


def test_gate_passes_when_gateway_completes():
    h = Harness(endpoint='http://gw.example', smoke_result=True)
    assert h._reuse_smoke_gate(make_config()) is True
    assert h.smoke_calls == [('http://gw.example', 60, 3)]
    assert h.ensure_calls == 0  # workload pod already running — no re-apply


def test_gate_fails_when_smoke_test_fails():
    h = Harness(endpoint='http://gw.example', smoke_result=False)
    assert h._reuse_smoke_gate(make_config()) is False
    assert len(h.smoke_calls) == 1


def test_gate_fails_when_endpoint_undiscoverable():
    h = Harness(endpoint=None)
    logs = []
    assert h._reuse_smoke_gate(make_config(), log_callback=logs.append) is False
    assert h.smoke_calls == []  # never reached the gateway
    assert any('could not discover' in l for l in logs)


def test_gate_fails_when_workload_pod_cannot_start():
    h = Harness(pod_running=None, ensure_ok=False)
    assert h._reuse_smoke_gate(make_config()) is False
    assert h.ensure_calls == 1
    assert h.smoke_calls == []


def test_gate_deploys_workload_pod_when_missing():
    h = Harness(pod_running=None, ensure_ok=True, smoke_result=True)
    assert h._reuse_smoke_gate(make_config()) is True
    assert h.ensure_calls == 1
    assert len(h.smoke_calls) == 1


def test_gate_uses_explicit_endpoint_without_discovery():
    class NoDiscovery(Harness):
        def _get_service_endpoint(self, *a, **kw):
            raise AssertionError('discovery must not be called when endpoint is given')

    h = NoDiscovery(smoke_result=True)
    assert h._reuse_smoke_gate(make_config(), endpoint='http://explicit.example') is True
    assert h.smoke_calls == [('http://explicit.example', 60, 3)]
