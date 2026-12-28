"""Shared finalization helpers for optimization runs.

Both entry paths persist the same slice of the optimizer's results dict on
the ``optimization_runs`` row: the wizard/background path (web/optimization.py)
and the recipe path (core/recipe_executor.py::run_prepared). The slice is
defined here exactly once so the two paths cannot drift — previously the
recipe path never persisted it at all, so fresh recipe runs (real and BLIS)
completed with ``optimal_config`` NULL while resumed UI runs had it set.
"""

import json
import logging
from datetime import datetime

logger = logging.getLogger(__name__)

# Keys persisted to optimization_runs.optimal_config (JSON subset of the
# optimizer's results dict). Single source of truth for both entry paths.
OPTIMAL_CONFIG_KEYS = frozenset({
    "optimal_decode_tp",
    "optimal_prefill_tp",
    "decode_tpsg",
    "prefill_tpsg",
    "concurrency",
    "total_gpus_available",
    "gpu_sizing",
    "feasible_splits_count",
    "pareto_front_count",
    "total_tests_run",
    "pareto_configurations",
    "aggregated_result",
    "calibrated_qps",
    "calibrated_concurrency",
    "sustainable_throughput_rps",
    "calibrated_pd_result",
    "calibrated_agg_result",
    "calibration_analysis",
    "concurrency_sweep",
    "cache_sweep",
    "best_ep",
    "calibrated_ep_result",
    "optimization_goal",
    "stopped",
})


def _warn(log, message):
    if log is not None:
        try:
            log(message)
            return
        except Exception:
            pass
    logger.warning(message)


def constraint_notes_json(results, log=None):
    """Serialize constraint_notes from results, or None when absent/unserializable."""
    try:
        notes = (results or {}).get("constraint_notes")
        return json.dumps(notes) if notes else None
    except (TypeError, ValueError) as exc:
        _warn(log, f"⚠️  constraint_notes serialization failed: {exc}")
        return None


def optimal_config_json(results, log=None):
    """Serialize the persisted optimal_config subset of results.

    Returns None (with a warning logged) instead of raising, so a
    serialization failure never blocks the status finalize — but it now
    leaves an explicit trace instead of a silent NULL.
    """
    if not isinstance(results, dict):
        _warn(log, "⚠️  optimal_config not persisted: optimizer returned no results dict")
        return None
    try:
        return json.dumps({k: v for k, v in results.items() if k in OPTIMAL_CONFIG_KEYS})
    except (TypeError, ValueError) as exc:
        _warn(log, f"⚠️  optimal_config serialization failed: {exc}")
        return None


def persist_constraint_notes_and_optimal_config(conn, run_id, results, status, log=None):
    """Persist final status + constraint_notes + optimal_config in one UPDATE.

    ``conn`` is a DB-API connection or context manager as returned by the
    project's get_connection() helpers. Status is computed by the caller —
    the wizard and recipe paths share the same honest-status rule but derive
    it in different places.
    """
    conn.execute(
        """
        UPDATE optimization_runs
        SET status = ?, completed_at = ?,
            constraint_notes = ?,
            optimal_config = ?
        WHERE id = ?
        """,
        (
            status,
            datetime.now().isoformat(),
            constraint_notes_json(results, log),
            optimal_config_json(results, log),
            run_id,
        ),
    )
