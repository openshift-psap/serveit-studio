from core.orchestrator.parser import ParserMixin
from core.orchestrator.result import TestResult as BenchResult


def _result():
    return BenchResult(
        test_id="t", architecture="aggregated", deployment_success=True,
        deployment_ready=True, guidellm_success=True, metrics_collected=True,
        deployment_start_time="",
    )


def test_parse_single_benchmark_reads_reconstructed_end_conditions():
    bench = {
        "duration": 52.5,
        "warmup_duration": 0.0,
        "configured_duration_s": 300,
        "requests_exhausted": True,
        "duration_exceeded": False,
        "created_requests": 359,
        "metrics": {},
    }
    r = _result()
    ParserMixin._parse_single_benchmark(bench, r)
    assert r.benchmark_duration_s == 52.5
    assert r.configured_duration_s == 300
    assert r.requests_exhausted is True
    assert r.duration_exceeded is False
    assert r.created_requests == 359


def test_parse_single_benchmark_falls_back_to_scheduler_state():
    bench = {
        "duration": 10.0,
        "metrics": {},
        "scheduler_state": {"scheduler_constraints": {
            "max_duration": {"metadata": {"max_duration": 300, "duration_exceeded": False}},
            "requests_exhausted": {"metadata": {"created_requests": 12}},
        }},
    }
    r = _result()
    ParserMixin._parse_single_benchmark(bench, r)
    assert r.configured_duration_s == 300
    assert r.requests_exhausted is True
    assert r.created_requests == 12


def test_negative_warmup_duration_is_unknown():
    result = _result()
    ParserMixin._parse_single_benchmark({'duration': 21, 'warmup_duration': -1, 'metrics': {}}, result)
    assert result.warmup_duration_s is None


def test_p99_metrics_use_p99_not_p999():
    result = _result()
    distribution = {'successful': {'count': 10, 'percentiles': {'p99': 99, 'p999': 999}}}
    metrics = {name: distribution for name in ('time_to_first_token_ms', 'inter_token_latency_ms',
               'time_per_output_token_ms', 'request_latency', 'output_tokens_per_second')}
    metrics['request_totals'] = {'total': 10, 'successful': 10}
    ParserMixin._parse_single_benchmark({'duration': 5, 'metrics': metrics}, result)
    assert [result.ttft_p99, result.itl_p99, result.tpot_p99,
            result.e2e_latency_p99, result.output_tps_p99] == [99] * 5


def test_missing_p99_is_not_replaced_by_p999():
    result = _result()
    metrics = {'time_to_first_token_ms': {'successful': {'count': 1, 'percentiles': {'p999': 999}}},
               'request_totals': {'total': 1, 'successful': 1}}
    ParserMixin._parse_single_benchmark({'duration': 1, 'metrics': metrics}, result)
    assert result.ttft_p99 is None
