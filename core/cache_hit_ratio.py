"""Shared prefix-cache hit-ratio extraction.

Real-GPU runs collect Prometheus counters `vllm_prefix_cache_hits_rate` /
`vllm_prefix_cache_queries_rate`; the BLIS simulator reports only a single
ratio (`blis_cache_hit_ratio`, carried in prometheus_metrics as
{"avg": ratio} where ratio is 0-1). Consumers must use this helper so the
two sources behave identically. Returns a percentage (0-100) or None.
"""

from typing import Optional


def prom_cache_hit_pct(pm) -> Optional[float]:
    if not isinstance(pm, dict):
        return None
    ratio = pm.get('blis_cache_hit_ratio')
    if isinstance(ratio, dict):
        avg = ratio.get('avg')
        if isinstance(avg, (int, float)) and avg == avg:  # NaN check
            return round(min(max(avg, 0.0), 1.0) * 100, 1)
    elif isinstance(ratio, (int, float)) and ratio == ratio:
        return round(min(max(ratio, 0.0), 1.0) * 100, 1)
    hits = pm.get('vllm_prefix_cache_hits_rate') or {}
    queries = pm.get('vllm_prefix_cache_queries_rate') or {}
    h = hits.get('avg', 0) if isinstance(hits, dict) else 0
    q = queries.get('avg', 0) if isinstance(queries, dict) else 0
    try:
        h = float(h or 0)
        q = float(q or 0)
    except (TypeError, ValueError):
        return None
    if q > 0:
        return round(h / q * 100, 1)
    return None
