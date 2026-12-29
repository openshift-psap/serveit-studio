"""Sweep completeness gate (Steps 2-3).

Recipe testing depends on sweep results — every downstream step (aggregated
selection, PD split, EPP, the PD-vs-Aggregated decision) is derived from
them. A missing or untrustworthy sweep result must abort the run before any
of that happens, unless the run config explicitly sets
allow_partial_sweep=true.

Covers:
1. Missing sweep result (decode OOM → prefill skipped too) → RuntimeError
   naming the missing tests.
2. Same setup with allow_partial_sweep=true → proceeds.
3. User-stopped runs → the gate is exempt (stop is a deliberate abort);
   downstream _select_best_tp's own empty-candidates error is what fires.
4. All sweep tests producing candidates → no error.
"""

import types

import pytest

from core.optimizer.tp_calibration import TPCalibrationMixin


class _FakeResult:
    def __init__(self, success=True, throughput_p90=5.0, oom=False):
        self.guidellm_success = success
        self.throughput_p90 = throughput_p90 if success else None
        self.throughput_p50 = throughput_p90 if success else None
        self.ttft_p90 = 100.0 if success else None
        self.error_message = 'CUDA out of memory' if oom else ''
        self.oom = oom
        self.metrics_file = None


class _FakeOrchestrator:
    def __init__(self, owner, oom_tps=()):
        self.owner = owner
        self.oom_tps = set(oom_tps)
        self.run_configs = []

    def run_test(self, config, **kwargs):
        self.run_configs.append(config)
        tp = getattr(config, 'num_gpus', None) or _infer_tp(config)
        if tp in self.oom_tps:
            return _FakeResult(success=False, oom=True)
        return _FakeResult(success=True)

    def cleanup_deployment(self, config, log_callback=None):
        pass


def _infer_tp(config):
    # decode_test_id / prefill_test_id end in 'tp<N>' (e.g. step3-trial2-prefill-tp8)
    tid = str(getattr(config, 'test_id', '') or '')
    try:
        return int(tid.rsplit('tp', 1)[1])
    except (ValueError, IndexError):
        return None


class _StubOptimizer(TPCalibrationMixin):
    """Minimal RecipeOptimizer stand-in for the calibration mixin."""

    def __init__(self, valid_tps=(4, 8), oom_tps=(), allow_partial_sweep=False,
                 stopped=False):
        self.config = types.SimpleNamespace(
            objective='balanced', max_model_len=8192,
            isl=1500, osl=500, qps=50, model_name='test/model',
            namespace='ns', use_blis=False,
            allow_partial_sweep=allow_partial_sweep)
        self._valid_tps = list(valid_tps)
        self._stopped = stopped
        self._model_config = {'num_key_value_heads': 8, 'head_dim': 128,
                              'num_hidden_layers': 32}
        self._gpu_vram_gb = 141.0
        self.logs = []
        self.orchestrator = _FakeOrchestrator(self, oom_tps=oom_tps)
        self.completed_tests = {}
        self.all_test_results = []

    def log(self, msg, level='info'):
        self.logs.append(msg)

    def _should_stop(self):
        return self._stopped

    def _get_valid_tp_options(self, role='aggregated'):
        return self._valid_tps

    def _estimate_model_size_gb(self):
        return 30.0

    def _estimate_safe_concurrency(self, tp, isl=None, osl=None):
        return 16

    def _compute_gpu_mem_util(self, tp, log=True):
        return 0.90

    def _compute_max_num_seqs(self, tp, role='aggregated',
                              gpu_mem_util_override=None, num_pods=1):
        return 64

    def _create_aggregated_config(self, tp, num_gpus=None, isl=1, osl=500,
                                  test_id='', use_concurrency=False,
                                  concurrency_override=None):
        return types.SimpleNamespace(
            test_id=test_id, num_gpus=num_gpus or tp, isl=isl, osl=osl,
            num_users=1, request_rate=1, stop_mode='duration',
            test_duration=300, max_requests=None, max_model_len=8192,
            speculative_method=None, speculative_num_tokens=None,
            prefill_speculative_num_tokens=None, cpu_offload_gb=None,
            lora_enabled=False, lora_num_adapters=0, weight_cpu_offload_gb=None)

    def _generate_calibration_dataset(self, isl, osl, label='calibration',
                                      pool_size=0):
        return None

    def _save_test_to_database(self, config, result):
        pass

    def _execute_test(self, config, **kwargs):
        return self.orchestrator.run_test(config, **kwargs)

    def _check_pod_errors(self, config, result):
        pass

    def _check_request_errors(self, config, result):
        pass

    def _is_memory_failure(self, result):
        return bool(result) and getattr(result, 'oom', False)


def test_missing_sweep_result_aborts_run():
    opt = _StubOptimizer(valid_tps=[4, 8], oom_tps={8})
    with pytest.raises(RuntimeError, match=r'Sweep incomplete.*decode tp8.*prefill tp8'):
        opt._optimize_tp_combined()


def test_allow_partial_sweep_proceeds():
    opt = _StubOptimizer(valid_tps=[4, 8], oom_tps={8}, allow_partial_sweep=True)
    opt._optimize_tp_combined()  # must not raise
    assert opt.optimal_decode_tp.tp == 4
    assert opt.optimal_prefill_tp.tp == 4


def test_user_stop_exempts_gate():
    opt = _StubOptimizer(valid_tps=[4, 8], stopped=True)
    # Gate is exempt; the pre-existing empty-candidates error is what fires
    with pytest.raises(RuntimeError, match='All decode TP tests failed'):
        opt._optimize_tp_combined()


def test_all_sweep_results_present_no_error():
    opt = _StubOptimizer(valid_tps=[4, 8])
    opt._optimize_tp_combined()  # must not raise
    assert {c.tp for c in (opt.optimal_decode_tp, opt.optimal_prefill_tp)} == {4}
