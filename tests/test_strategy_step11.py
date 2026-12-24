"""Regression tests: every optimization strategy that produces a Pareto/EP
front must run Step 11 (Calibrated Load Validation / Concurrency Sweep)
when the user enables it.

Bug: PDOnlyStrategy and EPOnlyStrategy never called
_validate_at_calibrated_load — a pd_only run with the Concurrency Sweep
enabled silently skipped it (run 46, Oct 11 2026)."""

import types



class _FakeOptimizer:
    """Minimal RecipeOptimizer stand-in capturing strategy-driven calls."""

    def __init__(self, calibrated_load_enabled, has_results):
        self.config = types.SimpleNamespace(calibrated_load_enabled=calibrated_load_enabled, total_gpus=32)
        self.pareto_results = [object()] if has_results else []
        self.ep_results = [object()] if has_results else []
        self.calls = []
        self.logs = []

    def log(self, msg, level='info'):
        self.logs.append(msg)

    def _should_stop(self):
        return False

    def _recalculate_achievable_concurrency(self):
        self.calls.append('recalculate')

    def _validate_at_calibrated_load(self):
        self.calls.append('validate')

    def _validate_ep_at_calibrated_load(self):
        self.calls.append('validate_ep')

    def _should_run_latency_bounded_search(self):
        return False

    def _run_latency_bounded_search(self):
        pass

    def _select_tp_pairs(self):
        pass

    def _calculate_feasible_splits(self):
        pass

    def _optimize_pd_splits(self):
        pass


def _strategy_with_mixin(opt, strategy_cls):
    """Attach the no-op helper mixins the strategies expect."""

    class _WithHelpers(strategy_cls):
        def _run_epp_tuning_if_enabled(self):
            pass

        def _run_speculative_if_enabled(self):
            pass

        def _run_cache_sweep_if_enabled(self):
            pass

    return _WithHelpers(opt)


def _run_strategy(strategy_cls, calibrated_load_enabled=True, has_results=True):
    opt = _FakeOptimizer(calibrated_load_enabled, has_results)
    strategy = _strategy_with_mixin(opt, strategy_cls)
    # EPOnlyStrategy borrows ThroughputStrategy internals at execute time;
    # stub the EP config enumeration/test phases (covered elsewhere).
    from core.optimization_strategies import ThroughputStrategy
    saved_calc = ThroughputStrategy._calculate_ep_configs
    saved_test = ThroughputStrategy._test_ep_configs
    saved_validate = ThroughputStrategy._validate_ep_at_calibrated_load
    ThroughputStrategy._calculate_ep_configs = lambda self: None
    ThroughputStrategy._test_ep_configs = lambda self: None
    ThroughputStrategy._validate_ep_at_calibrated_load =         lambda self: self.opt.calls.append('validate_ep')
    try:
        strategy.execute()
    finally:
        ThroughputStrategy._calculate_ep_configs = saved_calc
        ThroughputStrategy._test_ep_configs = saved_test
        ThroughputStrategy._validate_ep_at_calibrated_load = saved_validate
    return opt


class TestPDOnlyStrategyStep11:
    def test_sweep_runs_when_enabled(self):
        from core.optimization_strategies import PDOnlyStrategy
        opt = _run_strategy(PDOnlyStrategy)
        assert 'validate' in opt.calls

    def test_sweep_skipped_when_disabled(self):
        from core.optimization_strategies import PDOnlyStrategy
        opt = _run_strategy(PDOnlyStrategy, calibrated_load_enabled=False)
        assert 'validate' not in opt.calls

    def test_sweep_skipped_without_pareto_results(self):
        from core.optimization_strategies import PDOnlyStrategy
        opt = _run_strategy(PDOnlyStrategy, has_results=False)
        assert 'validate' not in opt.calls


class TestEPOnlyStrategyStep11:
    def test_sweep_runs_when_enabled(self):
        from core.optimization_strategies import EPOnlyStrategy
        opt = _run_strategy(EPOnlyStrategy)
        assert 'validate_ep' in opt.calls

    def test_sweep_skipped_when_disabled(self):
        from core.optimization_strategies import EPOnlyStrategy
        opt = _run_strategy(EPOnlyStrategy, calibrated_load_enabled=False)
        assert 'validate_ep' not in opt.calls


def test_single_ep_builds_explicit_disaggregated_split():
    from core.optimization_strategies import SingleTestStrategy
    from types import SimpleNamespace
    cfg = SimpleNamespace(single_test_architecture='ep', single_test_prefill_tp=2,
                          single_test_decode_tp=4, single_test_prefill_pods=2,
                          single_test_decode_pods=1, single_test_tp=None,
                          use_blis=True, calibrated_load_enabled=False,
                          epp_benchmark=False, lora_enabled=False)
    captured = []
    opt = SimpleNamespace(config=cfg, cluster_resources=SimpleNamespace(has_rdma=True),
                          completed_tests={}, all_test_results=[], pareto_results=[],
                          best_ep_result=None, best_ep_config=None,
                          log=lambda *args: None,
                          _create_ep_config=lambda split: captured.append(split) or SimpleNamespace(test_id=''),
                          _run_blis_test=lambda test: SimpleNamespace(guidellm_success=False),
                          _save_test_to_database=lambda *args: None)
    SingleTestStrategy(opt).execute()
    assert len(captured) == 1
    assert (captured[0].prefill_pods, captured[0].prefill_tp,
            captured[0].decode_pods, captured[0].decode_tp, captured[0].total_gpus) == (2, 2, 1, 4, 8)


def test_single_ep_registers_candidate_for_calibrated_sweep():
    from core.optimization_strategies import SingleTestStrategy
    from types import SimpleNamespace
    cfg = SimpleNamespace(single_test_architecture='ep', single_test_prefill_tp=2,
                          single_test_decode_tp=4, single_test_prefill_pods=2,
                          single_test_decode_pods=1, single_test_tp=None,
                          use_blis=True, calibrated_load_enabled=True,
                          epp_benchmark=False, lora_enabled=False)
    result = SimpleNamespace(guidellm_success=True, ttft_p90=100, throughput_mean=10)
    calls = []
    opt = SimpleNamespace(config=cfg, cluster_resources=SimpleNamespace(has_rdma=True),
                          completed_tests={}, all_test_results=[], pareto_results=[], ep_results=[],
                          best_ep_result=None, best_ep_config=None,
                          log=lambda *args: None, _should_stop=lambda: False,
                          _create_ep_config=lambda split: SimpleNamespace(test_id=''),
                          _run_blis_test=lambda test: result, _save_test_to_database=lambda *args: None)
    opt._validate_at_calibrated_load = lambda: calls.extend(opt.ep_results)
    SingleTestStrategy(opt).execute()
    assert len(calls) == 1 and calls[0][1] is result
    assert calls[0][0] is opt.best_ep_config


def test_mixed_blis_sweep_preserves_fixed_shape_concurrency():
    from core.optimizer.latency_search import LatencySearchMixin
    from types import SimpleNamespace
    class Optimizer(LatencySearchMixin):
        def __init__(self):
            self.config = SimpleNamespace(use_blis=True, parallel_workloads=[{'concurrency': 3}, {'concurrency': 4}])
            self.concurrency_sweep_results = {}
            self.logs = []
        def log(self, msg, level='info'): self.logs.append(msg)
    opt = Optimizer()
    result = opt._run_sweep_for_arch('aggregated', 7, [4, 8],
                                     lambda: (_ for _ in ()).throw(AssertionError('must not run')), 8)
    assert result == []
    assert any('configured concurrency' in msg for msg in opt.logs)
    opt._run_latency_bounded_search()
    assert opt.latency_search_results == {}
    assert any('latency-bounded concurrency search' in msg for msg in opt.logs)


def test_pd_final_epp_candidate_can_run_calibrated_retest():
    from core.optimizer.latency_search import LatencySearchMixin
    from types import SimpleNamespace
    split = SimpleNamespace(prefill_pods=1, prefill_tp=1, decode_pods=1, decode_tp=1)
    baseline = SimpleNamespace(ttft_p90=100, ttft_p50=90, throughput_mean=2, throughput_p90=2)
    final = SimpleNamespace(ttft_p90=50, throughput_p90=2, guidellm_success=True,
                                success=True, request_errored=0, duration_exceeded=True,
                                configured_duration_s=60, requests_exhausted=False, created_requests=2,
                                request_incomplete=0,
                                epp_test_config=SimpleNamespace(test_duration=60, stop_mode='duration', max_requests=None))
    class Optimizer(LatencySearchMixin):
        def __init__(self):
            self.config = SimpleNamespace(qps=2, total_gpus=2, use_blis=False,
                inferencex_sweep_enabled=False, concurrency_sweep_use_epp_tuned=True)
            self.pareto_results = [(split, baseline)]
            self.aggregated_tp = self.aggregated_result = None
            self.ep_results = []
            self.epp_benchmark_results = {'pd': [('final', {'phase': 'final'}, final)]}
            self._tuned_epp_by_arch = {'pd': {'preset': 'custom'}}
            self.completed_tests, self.all_test_results = {}, []
        def log(self, *args): pass
        def _should_stop(self): return False
        def _compute_calibrated_concurrency(self, *args, **kwargs): return 2
        def _run_sweep_for_arch(self, *args, **kwargs): return []
        def _create_pd_config(self, split): return SimpleNamespace()
        def _epp_best_entry(self, entries): return entries[0]
        def _epp_objective(self, result): return result.ttft_p90
        def _epp_tuned_config_for(self, *args): return {'preset': 'custom'}
        def _execute_test(self, cfg, **kwargs):
            self.executed = cfg
            return final
        def _save_test_to_database(self, *args): pass
    opt = Optimizer()
    opt._validate_at_calibrated_load()
    assert opt.executed.test_id.startswith('step10-epp-')


def test_blis_soak_does_not_kill_shared_workload_processes(monkeypatch, tmp_path):
    import glob
    import subprocess
    from core.optimization_strategies import LongRunStrategy
    from types import SimpleNamespace
    monkeypatch.setattr(glob, 'glob', lambda *args: (_ for _ in ()).throw(AssertionError('artifact scan')))
    monkeypatch.setattr(subprocess, 'run', lambda *a, **k: (_ for _ in ()).throw(AssertionError('kubectl invoked')))
    cfg = SimpleNamespace(use_blis=True, long_run_cycles=1, single_test_architecture='aggregated',
                          single_test_tp=1, single_test_replicas=1, single_test_pipeline_parallelism=1,
                          isl=128, osl=32)
    base = SimpleNamespace(test_id='', architecture='aggregated', isl=128, osl=32, num_users=1)
    result = SimpleNamespace(guidellm_success=True, ttft_p90=1, throughput_mean=1)
    opt = SimpleNamespace(config=cfg, cluster_resources=SimpleNamespace(has_rdma=True),
                          completed_tests={}, all_test_results=[], orchestrator=SimpleNamespace(_guidellm_pod_name='workload'),
                          log=lambda *args: None, _should_stop=lambda: False,
                          _create_aggregated_config=lambda **kwargs: base,
                          _run_blis_test=lambda config: result, _save_test_to_database=lambda *args: None)
    LongRunStrategy(opt).execute()
    assert len(opt.all_test_results) == 1
