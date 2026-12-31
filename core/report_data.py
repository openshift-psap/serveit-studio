"""
Report data models and database loader.

Contains TestResult and ParetoPoint dataclasses, and ReportDataLoader
for reading test results from the SQLite database.
"""

import sqlite3
import logging
from typing import List, Optional
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass
class TestResult:
    """Individual test result from database."""
    id: int
    config_name: str
    architecture: str
    prefill_pods: int
    decode_pods: int
    tensor_parallelism: int
    prefill_tp: Optional[int]
    decode_tp: Optional[int]
    status: str

    # Performance metrics
    ttft_p50: Optional[float]
    ttft_p90: Optional[float]
    ttft_p95: Optional[float]
    ttft_p99: Optional[float]
    itl_p50: Optional[float]
    itl_p90: Optional[float]
    itl_p95: Optional[float]
    itl_p99: Optional[float]
    throughput_p50: Optional[float]
    throughput_p90: Optional[float]
    throughput_p95: Optional[float]
    throughput_p99: Optional[float]

    # Resource metrics
    gpu_utilization: Optional[float]
    kv_cache_usage: Optional[float]

    # Timing
    started_at: Optional[str]
    completed_at: Optional[str]

    # Raw data
    metrics_json: Optional[str]
    manifests_yaml: Optional[str]
    test_config_json: Optional[str] = None
    quality: str = 'ok'  # 'ok', 'warning', 'discard'
    profiles_blob: Optional[str] = None

    @property
    def throughput_mean(self) -> Optional[float]:
        """Mean throughput from guidellm's measurement window (req/s)."""
        if self.metrics_json:
            try:
                import json
                return json.loads(self.metrics_json).get('throughput_mean')
            except Exception:
                pass
        return None

    @property
    def cache_hit_pct(self) -> Optional[float]:
        """Prefix cache hit percentage from Prometheus metrics."""
        if self.metrics_json:
            try:
                import json
                mj = json.loads(self.metrics_json)
                pm = mj.get('prometheus_metrics', {})
                from core.cache_hit_ratio import prom_cache_hit_pct
                return prom_cache_hit_pct(pm)
            except Exception:
                pass
        return None

    def _metrics_val(self, key):
        if self.metrics_json:
            try:
                import json
                m = json.loads(self.metrics_json) if isinstance(self.metrics_json, str) else self.metrics_json
                return m.get(key)
            except Exception:
                pass
        return None

    def _e2e_fallback(self, primary_key: str):
        """Return primary e2e value or the best available fallback.

        BLIS simulations historically lacked e2e_p90 (only mean/p95/p99 in the
        summary), leaving the Latency and Efficiency table empty. Fall back
        through the other e2e percentiles, then Prometheus, then workload
        averages, preserving the original unit (seconds). Real-GPU paths
        return immediately without fallback.
        """
        v = self._metrics_val(primary_key)
        if v is not None:
            return v
        for fk in ('e2e_latency_p95', 'e2e_latency_p99', 'e2e_latency_mean', 'e2e_latency_p50'):
            if fk == primary_key:
                continue
            v2 = self._metrics_val(fk)
            if v2 is not None:
                return v2
        try:
            import json as _j
            mj = _j.loads(self.metrics_json) if isinstance(self.metrics_json, str) else (self.metrics_json or {})
            pm = (mj.get('prometheus_metrics') or {}) if isinstance(mj, dict) else {}
            for pk in ('vllm_e2e_p90', 'vllm_e2e_p95', 'vllm_e2e_p99', 'vllm_e2e_p50'):
                pv = pm.get(pk)
                if isinstance(pv, dict) and pv.get('avg') is not None:
                    return pv.get('avg')
                if isinstance(pv, (int, float)):
                    return pv
            wls = mj.get('workloads') if isinstance(mj, dict) else None
            if isinstance(wls, list) and wls:
                for wk in ('e2e_latency_p90', 'e2e_latency_p95', 'e2e_latency_p99', 'e2e_latency_mean'):
                    vals = [w.get(wk) for w in wls if isinstance(w, dict) and w.get(wk) is not None]
                    if vals:
                        return sum(vals) / len(vals)
        except Exception:
            pass
        return None

    @property
    def e2e_latency_p50(self): return self._e2e_fallback('e2e_latency_p50')
    @property
    def e2e_latency_p90(self): return self._e2e_fallback('e2e_latency_p90')
    @property
    def e2e_latency_p95(self): return self._e2e_fallback('e2e_latency_p95')
    @property
    def e2e_latency_p99(self): return self._e2e_fallback('e2e_latency_p99')

    @property
    def total_gpus(self) -> int:
        """Calculate total GPUs used."""
        if self.architecture in ('pd', 'ep'):
            prefill_gpus = self.prefill_pods * (self.prefill_tp or self.tensor_parallelism)
            decode_gpus = self.decode_pods * (self.decode_tp or self.tensor_parallelism)
            return prefill_gpus + decode_gpus
        else:  # aggregated
            total_pods = self.prefill_pods + self.decode_pods
            pp = self.pipeline_parallelism
            if pp and pp > 1:
                total_pods *= pp
            return total_pods * self.tensor_parallelism

    @property
    def display_label(self) -> str:
        """Human-readable label for charts (e.g. '3P×TP8 + 1D×TP8')."""
        prefix = 'Single · ' if self.config_name.startswith('single-') else ''
        suffix = ''
        # Long-run cycles: label with the cycle number so each row is
        # distinguishable (the deployment label alone is identical)
        import re as _re
        _m = _re.search(r'-c(\d+)$', self.config_name)
        if _m:
            suffix = ' · cycle ' + str(int(_m.group(1)))
        if self.config_name.startswith('step11-epp-'):
            suffix = ' · ' + self.config_name.rsplit('-', 1)[-1]
        if self.architecture in ('pd', 'ep'):
            ptp = self.prefill_tp or self.tensor_parallelism
            dtp = self.decode_tp or self.tensor_parallelism
            tag = 'EP' if self.architecture == 'ep' else 'PD'
            return f"{prefix}{self.prefill_pods}P×TP{ptp} + {self.decode_pods}D×TP{dtp} ({tag}){suffix}"
        else:
            total_pods = self.prefill_pods + self.decode_pods
            pp = self.pipeline_parallelism
            if pp and pp > 1:
                total_pods *= pp
                return f"{prefix}{total_pods}×TP{self.tensor_parallelism} (AG PPx{pp}){suffix}"
            return f"{prefix}{total_pods}×TP{self.tensor_parallelism} (AG){suffix}"

    @property
    def pipeline_parallelism(self) -> Optional[int]:
        """Pipeline parallelism size for aggregated configs (from PP variants)."""
        if self.architecture != 'aggregated' or not self.test_config_json:
            return None
        try:
            import json
            return json.loads(self.test_config_json).get('pipeline_parallel_size')
        except Exception:
            return None

    @property
    def is_successful(self) -> bool:
        """Check if test completed successfully with valid metrics."""
        return (self.status == 'completed' and
                self.ttft_p90 is not None and
                self.throughput_p90 is not None and
                self.ttft_p90 > 0 and  # guidellm writes 0 for missing TTFT — never a valid measurement
                self.throughput_p90 > 0 and
                self.ttft_p90 < 10000000)  # Filter out penalty values (10s = 10M ms; WekaTrace on huge models can queue >1M)


@dataclass
class ParetoPoint:
    """Point on Pareto frontier."""
    config: TestResult
    ttft: float  # ms
    throughput: float  # req/s
    cost: int  # Total GPUs
    efficiency: float  # throughput / GPU

    def __str__(self) -> str:
        return (f"{self.config.config_name}: "
                f"TTFT={self.ttft:.1f}ms, "
                f"Throughput={self.throughput:.2f}req/s, "
                f"GPUs={self.cost}, "
                f"Efficiency={self.efficiency:.3f}req/s/GPU")


class ReportDataLoader:
    """Load test results from the SQLite database."""

    def __init__(self, db_path: str = '/mnt/storage/serveit.db'):
        self.db_path = db_path
        self.conn: Optional[sqlite3.Connection] = None

    def __enter__(self):
        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if self.conn:
            self.conn.close()

    def get_all_test_results(self, run_id: Optional[int] = None) -> List[TestResult]:
        """Load all test results from database."""
        query = """
            SELECT
                tc.*,
                CASE
                    WHEN tc.architecture IS NOT NULL AND tc.architecture != '' THEN tc.architecture
                    WHEN tc.prefill_pods > 0 AND tc.decode_pods > 0 THEN 'pd'
                    ELSE 'aggregated'
                END as architecture
            FROM test_configurations tc
        """

        params = []
        if run_id is not None:
            query += " WHERE tc.run_id = ?"
            params.append(run_id)

        query += " ORDER BY tc.id"

        cursor = self.conn.cursor()
        cursor.execute(query, params)

        results = []
        for row in cursor.fetchall():
            config_name = row['config_name']
            prefill_tp = None
            decode_tp = None

            # Read decode_tp from DB column first, fall back to config_name parsing
            try:
                decode_tp = row['decode_tp']
            except (IndexError, KeyError):
                pass
            if 'ptp' in config_name:
                try:
                    start = config_name.index('ptp') + 3
                    end = start
                    while end < len(config_name) and config_name[end].isdigit():
                        end += 1
                    if end > start:
                        prefill_tp = int(config_name[start:end])
                except (ValueError, IndexError):
                    pass
            if not decode_tp and 'dtp' in config_name:
                try:
                    start = config_name.index('dtp') + 3
                    end = start
                    while end < len(config_name) and config_name[end].isdigit():
                        end += 1
                    if end > start:
                        decode_tp = int(config_name[start:end])
                except (ValueError, IndexError):
                    pass

            # Safely read optional fields (may not exist in older DBs)
            try:
                manifests_yaml = row['manifests_yaml']
            except (IndexError, KeyError):
                manifests_yaml = None
            try:
                test_config_json = row['test_config_json']
            except (IndexError, KeyError):
                test_config_json = None
            try:
                quality = row['quality'] or 'ok'
            except (IndexError, KeyError):
                quality = 'ok'
            try:
                profiles_blob = row['profiles_blob']
            except (IndexError, KeyError):
                profiles_blob = None

            results.append(TestResult(
                id=row['id'],
                config_name=config_name,
                architecture=row['architecture'],
                prefill_pods=row['prefill_pods'],
                decode_pods=row['decode_pods'],
                tensor_parallelism=row['tensor_parallelism'],
                prefill_tp=prefill_tp,
                decode_tp=decode_tp,
                status=row['status'],
                ttft_p50=row['ttft_p50'],
                ttft_p90=row['ttft_p90'],
                ttft_p95=row['ttft_p95'],
                ttft_p99=row['ttft_p99'],
                itl_p50=row['itl_p50'],
                itl_p90=row['itl_p90'],
                itl_p95=row['itl_p95'],
                itl_p99=row['itl_p99'],
                throughput_p50=row['throughput_p50'],
                throughput_p90=row['throughput_p90'],
                throughput_p95=row['throughput_p95'],
                throughput_p99=row['throughput_p99'],
                gpu_utilization=row['gpu_utilization'],
                kv_cache_usage=row['kv_cache_usage'],
                started_at=row['started_at'],
                completed_at=row['completed_at'],
                metrics_json=row['metrics_json'],
                manifests_yaml=manifests_yaml,
                test_config_json=test_config_json,
                quality=quality,
                profiles_blob=profiles_blob
            ))

        return results
