"""total_tests_run counts trusted prior-run rows plus rows run this process.

On resume the optimizer skips completed DB rows (they land in
completed_tests, not all_test_results), so reporting only
len(all_test_results) under-reports — e.g. run 505 persisted '6' when the
recommendation rested on 21 completed tests.
"""

from types import SimpleNamespace

from core.optimizer.pipeline import RecipeOptimizer


def _optimizer_stub(all_test_results, completed_tests):
    optimizer = object.__new__(RecipeOptimizer)
    optimizer.optimal_decode_tp = None
    optimizer.optimal_prefill_tp = None
    optimizer.constraint_notes = None
    optimizer.config = SimpleNamespace(qps=32, total_gpus=16, objective='ttft')
    optimizer.feasible_splits = []
    optimizer.pareto_results = []
    optimizer.all_test_results = all_test_results
    optimizer.completed_tests = completed_tests
    optimizer.aggregated_search_results = []
    optimizer.aggregated_result = None
    optimizer.aggregated_tp = None
    optimizer.aggregated_pp = None
    optimizer.aggregated_gpus = None
    optimizer.latency_bounded_result = None
    optimizer.sustainable_throughput_rps = 0.0
    optimizer.achievable_concurrency = 1
    optimizer.calibrated_pd_result = None
    optimizer.calibrated_agg_result = None
    optimizer.calibrated_ep_result = None
    optimizer.ep_results = []
    optimizer.best_ep_result = None
    optimizer.best_ep_config = None
    optimizer.epp_benchmark_results = {}
    optimizer.stopped = False
    return optimizer


def test_resume_counts_prior_and_current_tests():
    optimizer = _optimizer_stub(
        all_test_results=[('cfg', 'res'), ('cfg2', 'res2')],
        completed_tests={'step2-trial-tp1': {}, 'step2-trial-tp2': {}, 'step7-1p7d': {}},
    )
    assert optimizer._build_results()['total_tests_run'] == 5


def test_fresh_run_counts_current_tests_only():
    optimizer = _optimizer_stub(
        all_test_results=[('cfg', 'res'), ('cfg2', 'res2')],
        completed_tests={},
    )
    assert optimizer._build_results()['total_tests_run'] == 2
