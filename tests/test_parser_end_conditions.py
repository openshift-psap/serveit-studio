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
