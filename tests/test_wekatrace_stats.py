import json
from types import SimpleNamespace

from core.wekatrace_stats import compute_input_stats, effective_isl
from core.epp_calibration import derive_max_ttft_penalty_ms


def _write_trace(path, sessions):
    with open(path, "w") as f:
        for sess in sessions:
            f.write(json.dumps(sess) + "\n")


def test_compute_input_stats_p50_p90(tmp_path):
    trace = tmp_path / "t.jsonl"
    reqs = [{"in": v, "out": 10, "hash_ids": [1]} for v in (100, 200, 300, 400, 500)]
    _write_trace(trace, [{"requests": reqs}])
    s = compute_input_stats(str(trace), max_input_tokens=10000)
    assert s["requests"] == 5
    assert s["input_p50"] == 300
    assert s["input_p90"] == 500


def test_budget_drops_long_turns(tmp_path):
    trace = tmp_path / "t.jsonl"
    reqs = [{"in": 500, "out": 10, "hash_ids": [1]},
            {"in": 500, "out": 10, "hash_ids": [1]}]
    _write_trace(trace, [{"requests": reqs}])
    s = compute_input_stats(str(trace), max_input_tokens=600)  # first turn only
    assert s["requests"] == 1
    assert s["input_p50"] == 500


def test_effective_isl_prefers_trace_p90(tmp_path):
    trace = tmp_path / "t.jsonl"
    _write_trace(trace, [{"requests": [{"in": v, "out": 1, "hash_ids": [1]}
                                       for v in (1000, 2000, 3000)]}])
    cfg = SimpleNamespace(dataset_source_mode="wekatrace", wekatrace_source=str(trace),
                          isl=1024, wekatrace_max_context_len=100000)
    isl, source = effective_isl(cfg)
    assert isl == 3000
    assert "p90" in source
    # and the threshold follows from the measurement, not a hard-coded 18000
    penalty = derive_max_ttft_penalty_ms(isl, 15974)
    assert penalty == max(200, min(10000, int(isl / 15974 * 1000)))


def test_effective_isl_falls_back_to_configured(tmp_path):
    cfg = SimpleNamespace(dataset_source_mode="wekatrace",
                          wekatrace_source=str(tmp_path / "missing.jsonl"),
                          isl=12000, wekatrace_max_context_len=None)
    isl, source = effective_isl(cfg)
    assert isl == 12000
    assert source == "configured ISL"
