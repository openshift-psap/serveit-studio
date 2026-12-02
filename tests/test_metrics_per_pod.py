import json

from core.metrics_analyzer import MetricsAnalyzer


def test_extract_per_pod_request_counts(tmp_path):
    metrics = {
        "metrics": {
            'sum by(pod) (increase(vllm:request_success_total{namespace="ns"}[60s]))': {
                "data": {"result": [
                    {"metric": {"pod": "p0"}, "values": [[1, "10"], [2, "12"]]},
                    {"metric": {"pod": "p1"}, "values": [[1, "0"], [2, "3"]]},
                ]}
            }
        }
    }
    p = tmp_path / "metrics.json"
    p.write_text(json.dumps(metrics))
    out = MetricsAnalyzer.extract_prometheus_summaries(p)
    assert out["vllm_requests_per_pod"] == {"p0": 12.0, "p1": 3.0}
