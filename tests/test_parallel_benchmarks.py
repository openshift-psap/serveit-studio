"""GuideLLM parallel-workload aggregation must fail closed (BLIS parity)."""

from core.orchestrator.parser import ParserMixin, full_duration_evidence
from core.orchestrator.result import TestResult


def _bench(total=10, successful=10, incomplete=0, errored=0):
    return {
        'metrics': {
            'request_totals': {'total': total, 'successful': successful,
                               'incomplete': incomplete, 'errored': errored},
            'time_to_first_token_ms': {
                'successful': {'count': 0, 'percentiles': {}},
                'total': {'count': 0, 'percentiles': {}},
            },
        },
        'duration': 60,
        'configured_duration_s': 60,
        'duration_exceeded': True,
        'requests_exhausted': False,
        'created_requests': total,
    }


def _new_result():
    return TestResult(
        test_id='t', architecture='aggregated',
        deployment_success=True, deployment_ready=True,
        guidellm_success=True, metrics_collected=False,
        deployment_start_time='',
    )


def test_parallel_aggregates_all_workloads_with_zero_failures():
    result = _new_result()
    ParserMixin._parse_parallel_benchmarks([_bench(), _bench()], result)
    assert result.guidellm_success
    assert result.request_errored == 0
    assert result.request_incomplete == 0
    assert full_duration_evidence(
        {'success': result.guidellm_success,
         'request_errored': result.request_errored,
         'request_incomplete': result.request_incomplete,
         'duration_exceeded': result.duration_exceeded,
         'configured_duration_s': result.configured_duration_s},
        {'stop_mode': 'duration', 'test_duration': 60})


def test_parallel_with_one_failed_workload_does_not_claim_zero_failures():
    result = _new_result()
    # A benchmark whose guidellm section cannot be parsed leaves no evidence
    ParserMixin._parse_parallel_benchmarks([_bench(), {}], result)
    assert not result.guidellm_success
    assert result.request_errored is None
    assert result.request_incomplete is None
    assert not full_duration_evidence(
        {'success': result.guidellm_success,
         'request_errored': result.request_errored,
         'request_incomplete': result.request_incomplete,
         'duration_exceeded': result.duration_exceeded,
         'configured_duration_s': result.configured_duration_s},
        {'stop_mode': 'duration', 'test_duration': 60})
