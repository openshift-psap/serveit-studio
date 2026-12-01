"""Prompt-length statistics for WekaTrace replay.

The affinity filter's stickiness break threshold is ISL / peak_prefill. Trace
replay has no single ISL, so the threshold is derived from the trace's own
requests: the p90 input length of the requests the replay will actually serve
(same per-session context-budget rule as the converter). Results are cached
next to the trace; a 1.8 GB corpus takes a couple of minutes on first use.
"""
import json
import logging
import os

logger = logging.getLogger(__name__)

DEFAULT_BUDGET = 40960


def _cache_path(trace_path):
    return trace_path + ".stats.json"


def _is_fresh(cache, trace):
    try:
        return os.path.getmtime(cache) >= os.path.getmtime(trace)
    except OSError:
        return False


def compute_input_stats(trace_path, max_input_tokens=None):
    """Return {requests, input_p50, input_p90, input_mean, budget}."""
    import statistics as st
    budget = int(max_input_tokens or DEFAULT_BUDGET)
    inputs = []
    sessions = 0
    with open(trace_path) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                sess = json.loads(line)
            except json.JSONDecodeError:
                continue
            sessions += 1
            reqs = [r for r in (sess.get("requests") or [])
                    if r.get("type") != "subagent" and r.get("hash_ids")]
            cum = 0
            for r in reqs:
                tok = int(r.get("in", 0) or 0) + max(1, int(r.get("out", 1) or 1))
                if cum + tok > budget:
                    break
                cum += tok
                inputs.append(int(r.get("in", 0) or 0))
    if not inputs:
        return {}
    p90 = st.quantiles(inputs, n=10)[8] if len(inputs) > 10 else max(inputs)
    return {
        "sessions": sessions,
        "requests": len(inputs),
        "input_p50": int(st.median(inputs)),
        "input_p90": int(p90),
        "input_mean": int(st.mean(inputs)),
        "budget": budget,
    }


def get_input_stats(trace_path, max_input_tokens=None, refresh=False):
    """Cached stats for a trace; computes once and writes <trace>.stats.json."""
    if not trace_path or not os.path.isfile(trace_path):
        return {}
    cache = _cache_path(trace_path)
    if not refresh and os.path.isfile(cache) and _is_fresh(cache, trace_path):
        try:
            with open(cache) as f:
                data = json.load(f)
            if data.get("budget") == int(max_input_tokens or DEFAULT_BUDGET):
                return data
        except (OSError, ValueError):
            pass
    logger.info("Computing prompt-length stats for %s (one-time)", trace_path)
    data = compute_input_stats(trace_path, max_input_tokens)
    if data:
        try:
            with open(cache, "w") as f:
                json.dump(data, f)
        except OSError:
            pass
    return data


def effective_isl(config):
    """ISL used for the stickiness threshold.

    Trace replay: p90 input tokens of the served requests. Everything else:
    the configured ISL. Returns (isl, source).
    """
    if (getattr(config, "dataset_source_mode", "") or "") == "wekatrace":
        budget = getattr(config, "wekatrace_max_context_len", None)
        candidates = [getattr(config, "wekatrace_source", "") or "",
                      "/mnt/storage/blis/traces/cc-traces-weka.jsonl",
                      "/app/traces/cc-traces-weka.jsonl"]
        for path in candidates:
            stats = get_input_stats(path, budget)
            if stats.get("input_p90"):
                return stats["input_p90"], "trace p90 input tokens"
    isl = getattr(config, "isl", 0) or 0
    return isl, "configured ISL"
