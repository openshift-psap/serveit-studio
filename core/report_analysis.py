"""
Report analysis engine.

Contains all business logic for analyzing optimization results:
Pareto frontier calculation, summary statistics, deployment
recommendations, chart data preparation.
"""

import logging
import json
from typing import List, Dict, Any

from core.report_data import TestResult, ParetoPoint

logger = logging.getLogger(__name__)


def _report_ranking_ok(row):
    """Rankings accept only rows whose content can be trusted."""
    return _report_row_usable(row)


def _is_blis_truthy(v):
    """Canonical BLIS truth check — accepts bool, int, str variants."""
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return v == 1
    if isinstance(v, str):
        return v.strip().lower() in ('1', 'true', 'yes', 'blis', 'aisim', 'simulation', 'sim')
    return False


def _row_is_pp(row):
    """PP variants are aggregated rows with pipeline_parallelism>1 or test_config.pp>1."""
    for attr in ('pipeline_parallelism', 'pipeline_parallel_size'):
        try:
            v = getattr(row, attr, None) if hasattr(row, attr) else (row.get(attr) if isinstance(row, dict) else None)
            if v and int(v) > 1:
                return True
        except Exception:
            pass
    tc = getattr(row, 'test_config_json', None)
    if tc is None and isinstance(row, dict):
        tc = row.get('test_config_json')
    if tc:
        try:
            d = json.loads(tc) if isinstance(tc, str) else tc
            if isinstance(d, dict):
                for kk in ('pipeline_parallelism', 'pipeline_parallel_size', 'pipeline_parallel'):
                    try:
                        if d.get(kk) and int(d.get(kk)) > 1:
                            return True
                    except Exception:
                        pass
        except Exception:
            pass
    return False


def _row_is_dpep(row):
    """D-EP is EP with enable_dbo truthy or config_name prefix."""
    cfg = getattr(row, '_test_config_dict', None)
    if cfg is None:
        tc = getattr(row, 'test_config_json', None)
        if tc is None and isinstance(row, dict):
            tc = row.get('test_config_json')
        if tc:
            try:
                cfg = json.loads(tc) if isinstance(tc, str) else tc
            except Exception:
                cfg = {}
    if isinstance(cfg, dict) and _is_blis_truthy(cfg.get('enable_dbo')):
        return True
    cn = getattr(row, 'config_name', '') or (row.get('config_name') if isinstance(row, dict) else '')
    if isinstance(cn, str) and 'dpep' in cn.lower():
        return True
    return False


def _is_report_arch_skipped(row, run_config):
    """True when this row's architecture or TP was disabled for the run."""
    if not run_config:
        return False
    try:
        arch = ''
        if hasattr(row, 'architecture'):
            arch = (getattr(row, 'architecture', '') or '')
        elif isinstance(row, dict):
            arch = row.get('architecture', '') or row.get('arch', '')
        arch = str(arch).lower()
        if arch == 'aggregated' and run_config.get('skip_aggregated'):
            return True
        if arch == 'pd' and run_config.get('skip_pd'):
            return True
        if arch == 'ep' and run_config.get('skip_ep'):
            return True
        if arch == 'dpep' and run_config.get('skip_dpep'):
            return True
        if arch == 'pp' and run_config.get('skip_pp'):
            return True
        # PP / D-EP are stored as aggregated/ep rows with extra markers
        if run_config.get('skip_pp') and _row_is_pp(row):
            return True
        if run_config.get('skip_dpep') and _row_is_dpep(row):
            return True
        if run_config.get('skip_tp16'):
            # Direct model fields (TestResult / dict) — include PP aliases for completeness
            for k in ('tensor_parallelism', 'prefill_tp', 'decode_tp', 'tp', 'pipeline_parallelism', 'pipeline_parallel', 'pipeline_parallel_size'):
                try:
                    v = getattr(row, k, None) if hasattr(row, k) else (row.get(k) if isinstance(row, dict) else None)
                    if v == 16 or v == '16':
                        return True
                except Exception:
                    pass
            # Embedded test_config_json may carry TP even when model field is null
            tc = getattr(row, 'test_config_json', None)
            if tc is None and isinstance(row, dict):
                tc = row.get('test_config_json')
            if tc:
                try:
                    d = json.loads(tc) if isinstance(tc, str) else tc
                    if isinstance(d, dict):
                        for kk in ('tensor_parallelism', 'prefill_tp', 'decode_tp', 'tp', 'pipeline_parallelism', 'pipeline_parallel', 'pipeline_parallel_size'):
                            if d.get(kk) in (16, '16'):
                                return True
                except Exception:
                    pass
    except Exception:
        pass
    return False


def _report_row_usable(row):
    """Exclude BLIS results that lack zero-failure/horizon evidence from rankings."""
    if not row.is_successful:
        return False
    if getattr(row, 'status', '') == 'skipped':
        return False
    if getattr(row, 'quality', 'ok') == 'discard':
        return False
    # Use cached dicts when available (ReportDataLoader rows have _test_config_dict)
    try:
        cfg = getattr(row, '_test_config_dict', None)
        if cfg is None:
            cfg = json.loads(row.test_config_json) if isinstance(row.test_config_json, str) else row.test_config_json
            if not isinstance(cfg, dict):
                cfg = {}
    except (ValueError, TypeError):
        cfg = {}
    if isinstance(cfg, dict) and _is_blis_truthy(cfg.get('use_blis')):
        from core.blis import blis_evidence_trusted
        arch = (cfg.get('architecture') or '').lower()
        is_ep = arch in ('ep', 'dpep')
        # Non-EP must not have DBO; EP may or may not (D-EP via enable_dbo)
        if not is_ep and _is_blis_truthy(cfg.get('enable_dbo')):
            return False
        # Pass cached dicts to avoid re-parsing 400KB blobs
        m = getattr(row, '_metrics_dict', None)
        c = getattr(row, '_test_config_dict', None)
        return blis_evidence_trusted(
            m if m is not None else row.metrics_json,
            c if c is not None else row.test_config_json)
    try:
        metrics = getattr(row, '_metrics_dict', None)
        if metrics is None:
            metrics = json.loads(row.metrics_json) if isinstance(row.metrics_json, str) else row.metrics_json
    except (ValueError, TypeError, AttributeError):
        return False
    if not isinstance(metrics, dict):
        return False
    extra = metrics.get('additional_metrics') or {}
    if not isinstance(extra, dict):
        return False
    if 'fate' in extra:
        from core.blis import blis_evidence_trusted
        m = getattr(row, '_metrics_dict', None)
        c = getattr(row, '_test_config_dict', None)
        return blis_evidence_trusted(m if m is not None else metrics, c if c is not None else row.test_config_json)
    return True


def _attention_category(config_name: str) -> str:
    """Human category for the Attention tab grouping."""
    if not config_name:
        return 'Other'
    cn = str(config_name)
    if cn.startswith('step2-') or cn.startswith('step3-'):
        return 'TP Sweep'
    if cn.startswith('step6-'):
        return 'Architecture Sweep – Aggregated'
    if cn.startswith('step7-ep-'):
        return 'Architecture Sweep – EP'
    if cn.startswith('step7-dpep-'):
        return 'Architecture Sweep – DPEP'
    if cn.startswith('step7-'):
        return 'Architecture Sweep – PD'
    if cn.startswith('step8'):
        return 'Architecture Sweep – Aggregated (alt)'
    if cn.startswith('step9-') or cn.startswith('step10'):
        return 'Calibrated Load'
    if cn.startswith('step11-epp-'):
        return 'EPP Tuning'
    if cn.startswith('step11-sweep-'):
        return 'Concurrency Sweep'
    if cn.startswith('step12-'):
        return 'Speculative Decoding'
    if cn.startswith('step13-'):
        return 'Cache Sweep'
    if cn.startswith('step14-'):
        return 'LoRA Sweep'
    if cn.startswith('single-'):
        return 'Single Test'
    if cn.startswith('long-'):
        return 'Long Run'
    if cn.startswith('step11-'):
        return 'Concurrency Sweep'
    return 'Other'


def _validated_epp_winner(entry, manifest, current, percentile='p90'):
    """Only full-duration final evaluations may expose a deployable router."""
    if percentile == 'throughput':
        throughput = entry.get('throughput_p90')
        objective = -float(throughput) if throughput and throughput > 0 else None
    else:
        latency = entry.get(f'ttft_{percentile}')
        objective = float(latency) if latency and latency > 0 else None
    if (entry.get('phase') != 'final' or not entry.get('validated')
            or objective is None or not manifest):
        return current
    import json
    import yaml
    try:
        configmap = json.loads(manifest).get('epp-configmap', '')
        document = yaml.safe_load(configmap) or {}
        data = document.get('data') or {}
        body = yaml.safe_load(next(iter(data.values())))
        if not isinstance(body, dict):
            return current
        if current is None or objective < current[0]:
            return (objective, body, entry['name'])
    except (ValueError, TypeError, StopIteration, yaml.YAMLError, AttributeError):
        pass
    return current


class ReportAnalyzer:
    """Analyze optimization test results."""

    def __init__(self):
        self._sweep_config_keys: list = []

    def calculate_pareto_frontier(self,
                                  results: List[TestResult],
                                  metric: str = 'ttft_p99',
                                  throughput_metric: str = 'throughput_p90') -> List[ParetoPoint]:
        """
        Calculate Pareto frontier for optimization results.

        A configuration is on the Pareto frontier if no other configuration
        is strictly better in all objectives (lower latency, higher throughput, lower cost).
        """
        successful = [r for r in results if _report_ranking_ok(r)]

        if not successful:
            logger.warning("No successful test results for Pareto analysis")
            return []

        candidates = []
        for config in successful:
            ttft = getattr(config, metric)
            throughput = getattr(config, throughput_metric)
            cost = config.total_gpus

            if ttft is None or throughput is None or cost == 0 or ttft <= 0:
                continue

            efficiency = throughput / cost
            candidates.append(ParetoPoint(
                config=config,
                ttft=ttft,
                throughput=throughput,
                cost=cost,
                efficiency=efficiency
            ))

        if not candidates:
            return []

        pareto_frontier = []
        for i, point in enumerate(candidates):
            dominated = False
            for j, other in enumerate(candidates):
                if i == j:
                    continue
                better_ttft = other.ttft <= point.ttft
                better_throughput = other.throughput >= point.throughput
                better_cost = other.cost <= point.cost
                strictly_better = (
                    (other.ttft < point.ttft) or
                    (other.throughput > point.throughput) or
                    (other.cost < point.cost)
                )
                if better_ttft and better_throughput and better_cost and strictly_better:
                    dominated = True
                    break
            if not dominated:
                pareto_frontier.append(point)

        pareto_frontier.sort(key=lambda p: p.cost)
        return pareto_frontier

    def get_summary_statistics(self, results: List[TestResult]) -> Dict[str, Any]:
        """Calculate summary statistics across all tests."""
        successful = [r for r in results if _report_ranking_ok(r)]
        completed = [r for r in results if r.is_successful]
        broken = [r for r in results if r.status == 'completed' and not r.is_successful]

        if not completed:
            return {
                'total_tests': len(results),
                'successful_tests': 0,
                'failed_tests': len([r for r in results if r.status == 'failed']),
                'discarded_tests': sum(1 for r in results if r.quality == 'discard' or r.status == 'failed' or r.status == 'skipped'),
                'broken_tests': len(broken),
                'error': 'No successful tests'
            }

        # Core results: step6/7 for architecture averages, all non-calibration for best configs
        core_results = [r for r in successful if not r.config_name.startswith(('step2', 'step3', 'step9', 'step10', 'step11', 'step12', 'step13'))]
        if not core_results:
            core_results = successful
        # Include sweep results for best-of comparisons (sweep often finds better operating points)
        all_valid = [r for r in successful if not r.config_name.startswith(('step2', 'step3'))]

        by_arch = {}
        for arch in ['aggregated', 'pd', 'ep']:
            arch_results = [r for r in core_results if r.architecture == arch]
            if arch_results:
                by_arch[arch] = {
                    'count': len(arch_results),
                    'avg_ttft_p90': (sum(r.ttft_p90 for r in arch_results if r.ttft_p90 and r.ttft_p90 > 0) /
                                     max(1, sum(1 for r in arch_results if r.ttft_p90 and r.ttft_p90 > 0))),
                    'avg_throughput_p90': (sum(r.throughput_p90 for r in arch_results if r.throughput_p90 is not None) /
                                           max(1, sum(1 for r in arch_results if r.throughput_p90 is not None))),
                    'avg_throughput_mean': (sum((r.throughput_mean or r.throughput_p90 or 0) for r in arch_results if (r.throughput_mean is not None or r.throughput_p90 is not None)) /
                                            max(1, sum(1 for r in arch_results if (r.throughput_mean is not None or r.throughput_p90 is not None)))),
                    'avg_gpus': sum(r.total_gpus for r in arch_results) / len(arch_results),
                    'best_ttft': (min(r.ttft_p90 for r in arch_results if r.ttft_p90 and r.ttft_p90 > 0)
                                  if any(r.ttft_p90 and r.ttft_p90 > 0 for r in arch_results) else None),
                    'best_throughput': (max((r.throughput_mean or r.throughput_p90 or 0) for r in arch_results)
                                        if any((r.throughput_mean is not None or r.throughput_p90 is not None) for r in arch_results)
                                        else None),
                }

        best_ttft_config = min((r for r in all_valid if r.ttft_p90 and r.ttft_p90 > 0), key=lambda r: r.ttft_p90, default=None)
        best_itl_valid = [r for r in all_valid if r.itl_p90 and r.itl_p90 > 0]
        best_itl_config = min(best_itl_valid, key=lambda r: r.itl_p90) if best_itl_valid else None
        best_throughput_config = max((r for r in all_valid if r.throughput_mean is not None or r.throughput_p90 is not None), key=lambda r: r.throughput_mean or r.throughput_p90 or 0, default=None)
        best_efficiency_config = max((r for r in all_valid if r.throughput_mean is not None or r.throughput_p90 is not None), key=lambda r: (r.throughput_mean or r.throughput_p90 or 0) / max(r.total_gpus, 1), default=None)
        if best_ttft_config is None or best_throughput_config is None:
            return {
                'total_tests': len(results),
                'successful_tests': len(completed),
                'failed_tests': len([r for r in results if r.status == 'failed']),
                'discarded_tests': sum(1 for r in results if r.quality == 'discard' or r.status == 'failed' or r.status == 'skipped'),
                'broken_tests': len(broken),
                'by_architecture': {},
                'best_configs': {},
                'discarded_only': True,
            }

        return {
            'total_tests': len(results),
            'successful_tests': len(completed),
            'failed_tests': len([r for r in results if r.status == 'failed']),
            'discarded_tests': sum(1 for r in results if r.quality == 'discard' or r.status == 'failed' or r.status == 'skipped'),
            'broken_tests': len(broken),
            'by_architecture': by_arch,
            'best_configs': {
                'lowest_latency': {
                    'name': best_ttft_config.display_label,
                    'architecture': best_ttft_config.architecture,
                    'ttft_p90': best_ttft_config.ttft_p90,
                    'ttft_p95': best_ttft_config.ttft_p95,
                    'ttft_p99': best_ttft_config.ttft_p99,
                    'throughput_mean': best_ttft_config.throughput_mean,
                    'throughput_p90': best_ttft_config.throughput_p90,
                    'gpus': best_ttft_config.total_gpus,
                },
                'highest_throughput': {
                    'name': best_throughput_config.display_label,
                    'architecture': best_throughput_config.architecture,
                    'ttft_p90': best_throughput_config.ttft_p90,
                    'throughput_mean': best_throughput_config.throughput_mean,
                    'throughput_p90': best_throughput_config.throughput_p90,
                    'throughput_p95': best_throughput_config.throughput_p95,
                    'throughput_p99': best_throughput_config.throughput_p99,
                    'gpus': best_throughput_config.total_gpus,
                },
                'lowest_itl': {
                    'name': best_itl_config.display_label,
                    'architecture': best_itl_config.architecture,
                    'itl_p90': best_itl_config.itl_p90,
                    'itl_p95': best_itl_config.itl_p95,
                    'itl_p99': best_itl_config.itl_p99,
                    'gpus': best_itl_config.total_gpus,
                } if best_itl_config else None,
                'most_efficient': {
                    'name': best_efficiency_config.display_label,
                    'architecture': best_efficiency_config.architecture,
                    'ttft_p90': best_efficiency_config.ttft_p90,
                    'throughput_p90': best_efficiency_config.throughput_p90,
                    'gpus': best_efficiency_config.total_gpus,
                    'efficiency': (best_efficiency_config.throughput_mean or best_efficiency_config.throughput_p90 or 0) / max(best_efficiency_config.total_gpus, 1),
                },
                'by_architecture': {arch.upper(): {
                    'best_ttft_p90': (min((r.ttft_p90 for r in arch_rs if r.ttft_p90 and r.ttft_p90 > 0), default=None)),
                    'best_ttft_p95': (min((r.ttft_p95 for r in arch_rs if r.ttft_p95 and r.ttft_p95 > 0), default=None)),
                    'best_ttft_p99': (min((r.ttft_p99 for r in arch_rs if r.ttft_p99 and r.ttft_p99 > 0), default=None)),
                    'best_throughput_mean': max((r.throughput_mean or 0) for r in arch_rs),
                    'best_name_ttft': (min(arch_rs, key=lambda r: r.ttft_p90 if r.ttft_p90 and r.ttft_p90 > 0 else float('inf')).display_label
                                       if any(r.ttft_p90 and r.ttft_p90 > 0 for r in arch_rs) else None),
                    'best_name_tput': max(arch_rs, key=lambda r: r.throughput_mean or 0).display_label,
                } for arch in ['aggregated', 'pd', 'ep']
                  for arch_rs in [[r for r in all_valid if r.architecture == arch]]
                  if arch_rs},
            },
            # Calibrated recommendations from sweep (step11) — realistic production performance
            'calibrated_best': self._build_calibrated_best(successful),
            # Cache sweep recommendations (step13)
            'cache_sweep_best': self._build_cache_sweep_best(successful),
        }

    def _build_calibrated_best(self, successful, user_concurrency=None):
        """Build best configs from calibrated sweep (step11) results.

        Uses the same 4-category selection as the main recommendations:
        balanced, lowest TTFT, highest throughput, most efficient.
        For TTFT recommendation, only considers results at ≥50% of user concurrency
        to avoid recommending unrealistically low-load configs.
        """
        all_sweep = [r for r in successful if r.config_name.startswith('step11-sweep-') and r.ttft_p90 and r.ttft_p90 > 0 and r.quality != 'discard']
        if not all_sweep:
            return None
        # Only use results from configs in concurrency_sweep (the selected configs)
        sweep_keys = self._sweep_config_keys or []
        if sweep_keys:
            sweep = [r for r in all_sweep if any(r.config_name.startswith(f"step11-sweep-{sk}") for sk in sweep_keys)]
        else:
            sweep = all_sweep
        if not sweep:
            sweep = all_sweep

        import json as _cj
        def _get_conc(r):
            if r.test_config_json:
                try:
                    return _cj.loads(r.test_config_json).get('num_users')
                except Exception:
                    pass
            return None

        def _to_dict(r):
            conc = _get_conc(r)
            ptp = r.prefill_tp or r.tensor_parallelism
            dtp = r.decode_tp or r.tensor_parallelism
            # Extract vLLM tok/s from prometheus_metrics
            pm = {}
            if r.metrics_json:
                try:
                    mj = _cj.loads(r.metrics_json) if isinstance(r.metrics_json, str) else r.metrics_json
                    pm = mj.get('prometheus_metrics', {}) if isinstance(mj, dict) else {}
                except Exception:
                    pass
            vllm_prompt = (pm.get('vllm_prompt_tokens_rate') or {}).get('avg', 0)
            vllm_gen = (pm.get('vllm_generation_tokens_rate') or {}).get('avg', 0)
            vllm_tps = round(vllm_prompt + vllm_gen) if (vllm_prompt + vllm_gen) > 0 else None
            workloads = None
            if r.metrics_json:
                try:
                    _mj = _cj.loads(r.metrics_json) if isinstance(r.metrics_json, str) else r.metrics_json
                    workloads = (_mj or {}).get('workloads') if isinstance(_mj, dict) else None
                except Exception:
                    workloads = None

            entry = {
                'workloads': workloads,
                'name': r.display_label, 'architecture': r.architecture,
                'config_name': r.config_name, 'test_id': r.config_name,
                'ttft_p50': round(r.ttft_p50, 1) if getattr(r, 'ttft_p50', None) else None,
                'ttft_p90': round(r.ttft_p90, 1),
                'ttft_p95': round(r.ttft_p95, 1) if r.ttft_p95 else None,
                'ttft_p99': round(r.ttft_p99, 1) if r.ttft_p99 else None,
                'e2e_p50': round(r.e2e_latency_p50 * 1000, 1) if getattr(r, 'e2e_latency_p50', None) else None,
                'e2e_p90': round(r.e2e_latency_p90 * 1000, 1) if getattr(r, 'e2e_latency_p90', None) else None,
                'e2e_p95': round(r.e2e_latency_p95 * 1000, 1) if getattr(r, 'e2e_latency_p95', None) else None,
                'e2e_p99': round(r.e2e_latency_p99 * 1000, 1) if getattr(r, 'e2e_latency_p99', None) else None,
                'itl_p50': round(r.itl_p50, 2) if getattr(r, 'itl_p50', None) else None,
                'itl_p90': round(r.itl_p90, 2) if r.itl_p90 else None,
                'itl_p95': round(r.itl_p95, 2) if r.itl_p95 else None,
                'itl_p99': round(r.itl_p99, 2) if r.itl_p99 else None,
                'throughput_mean': round(r.throughput_mean, 2) if r.throughput_mean else None,
                'throughput_p90': round(r.throughput_p90, 2) if r.throughput_p90 else None,
                'gpus': r.total_gpus, 'concurrency': conc,
                'tp': r.tensor_parallelism if r.architecture == 'aggregated' else ptp,
                'pp': None,
                'vllm_tps': vllm_tps,
            }
            if r.architecture == 'aggregated' and r.test_config_json:
                try:
                    entry['pp'] = _cj.loads(r.test_config_json).get('pipeline_parallel_size')
                except Exception:
                    pass
            if r.architecture != 'aggregated':
                entry.update({
                    'prefill_pods': r.prefill_pods, 'decode_pods': r.decode_pods,
                    'prefill_tp': ptp, 'decode_tp': dtp,
                })
            return entry

        balanced = min(sweep, key=lambda r: (r.ttft_p90 or 1e9) / (r.throughput_mean or 0.001))
        lowest_ttft = min(sweep, key=lambda r: r.ttft_p90 or 1e9)
        itl_valid = [r for r in sweep if r.itl_p90 and r.itl_p90 > 0]
        lowest_itl = min(itl_valid, key=lambda r: r.itl_p90) if itl_valid else None
        highest_tput = max(sweep, key=lambda r: r.throughput_mean or 0)
        most_eff = max(sweep, key=lambda r: (r.throughput_mean or 0) / max(r.total_gpus, 1))

        result = {
            'balanced': _to_dict(balanced),
            'lowest_ttft': _to_dict(lowest_ttft),
            'lowest_itl': _to_dict(lowest_itl) if lowest_itl else None,
            'highest_tput': _to_dict(highest_tput),
            'most_efficient': {**_to_dict(most_eff), 'efficiency': round((most_eff.throughput_mean or 0) / max(most_eff.total_gpus, 1), 4)},
        }
        return result

    def _build_cache_sweep_best(self, successful):
        """Build best configs from cache sweep (step13) results."""
        cache_results = [r for r in successful if r.config_name.startswith('step13-') and r.ttft_p90 and r.ttft_p90 > 0 and r.quality != 'discard']
        if not cache_results:
            return None

        import json as _cj

        def _to_dict(r):
            conc = None
            if r.test_config_json:
                try:
                    conc = _cj.loads(r.test_config_json).get('num_users')
                except Exception:
                    pass
            ptp = r.prefill_tp or r.tensor_parallelism
            dtp = r.decode_tp or r.tensor_parallelism
            pm = {}
            if r.metrics_json:
                try:
                    mj = _cj.loads(r.metrics_json) if isinstance(r.metrics_json, str) else r.metrics_json
                    pm = mj.get('prometheus_metrics', {}) if isinstance(mj, dict) else {}
                except Exception:
                    pass
            vllm_prompt = (pm.get('vllm_prompt_tokens_rate') or {}).get('avg', 0)
            vllm_gen = (pm.get('vllm_generation_tokens_rate') or {}).get('avg', 0)
            vllm_tps = round(vllm_prompt + vllm_gen) if (vllm_prompt + vllm_gen) > 0 else None
            from core.cache_hit_ratio import prom_cache_hit_pct
            cache_hit_pct = prom_cache_hit_pct(pm)

            entry = {
                'name': r.display_label, 'architecture': r.architecture,
                'config_name': r.config_name, 'test_id': r.config_name,
                'ttft_p50': round(r.ttft_p50, 1) if getattr(r, 'ttft_p50', None) else None,
                'ttft_p90': round(r.ttft_p90, 1),
                'ttft_p95': round(r.ttft_p95, 1) if r.ttft_p95 else None,
                'ttft_p99': round(r.ttft_p99, 1) if r.ttft_p99 else None,
                'e2e_p50': round(r.e2e_latency_p50 * 1000, 1) if getattr(r, 'e2e_latency_p50', None) else None,
                'e2e_p90': round(r.e2e_latency_p90 * 1000, 1) if getattr(r, 'e2e_latency_p90', None) else None,
                'e2e_p95': round(r.e2e_latency_p95 * 1000, 1) if getattr(r, 'e2e_latency_p95', None) else None,
                'e2e_p99': round(r.e2e_latency_p99 * 1000, 1) if getattr(r, 'e2e_latency_p99', None) else None,
                'itl_p50': round(r.itl_p50, 2) if getattr(r, 'itl_p50', None) else None,
                'itl_p90': round(r.itl_p90, 2) if r.itl_p90 else None,
                'itl_p95': round(r.itl_p95, 2) if r.itl_p95 else None,
                'itl_p99': round(r.itl_p99, 2) if r.itl_p99 else None,
                'throughput_mean': round(r.throughput_mean, 2) if r.throughput_mean else None,
                'throughput_p90': round(r.throughput_p90, 2) if r.throughput_p90 else None,
                'gpus': r.total_gpus, 'concurrency': conc,
                'tp': r.tensor_parallelism if r.architecture == 'aggregated' else ptp,
                'vllm_tps': vllm_tps, 'cache_hit_pct': cache_hit_pct,
            }
            if r.architecture != 'aggregated':
                entry.update({
                    'prefill_pods': r.prefill_pods, 'decode_pods': r.decode_pods,
                    'prefill_tp': ptp, 'decode_tp': dtp,
                })
            return entry

        balanced = min(cache_results, key=lambda r: (r.ttft_p90 or 1e9) / (r.throughput_mean or 0.001))
        highest_tput = max(cache_results, key=lambda r: r.throughput_mean or 0)
        lowest_ttft = min(cache_results, key=lambda r: r.ttft_p90 or 1e9)
        itl_valid = [r for r in cache_results if r.itl_p90 and r.itl_p90 > 0]
        lowest_itl = min(itl_valid, key=lambda r: r.itl_p90) if itl_valid else None
        most_eff = max(cache_results, key=lambda r: (r.throughput_mean or 0) / max(r.total_gpus, 1))

        result = {
            'balanced': _to_dict(balanced),
            'lowest_ttft': _to_dict(lowest_ttft),
            'highest_tput': _to_dict(highest_tput),
            'most_efficient': {**_to_dict(most_eff), 'efficiency': round((most_eff.throughput_mean or 0) / max(most_eff.total_gpus, 1), 4)},
        }
        if lowest_itl:
            result['lowest_itl'] = _to_dict(lowest_itl)
        return result

    def build_recommendation(self, run_id, results, conn):
        """
        Build deployment recommendation from test results.

        Analyzes step2 (decode TP sweep), step3 (prefill TP sweep), and step7
        (PD split tests) to produce a concrete deployment recommendation.
        """
        run_row = conn.execute(
            'SELECT model, isl, osl, num_users, goal, constraint_notes, created_at, completed_at, isl_stdev, osl_stdev FROM optimization_runs WHERE id = ?',
            (run_id,)
        ).fetchone()
        if not run_row:
            return None

        run_meta = dict(run_row)
        isl = run_meta['isl']
        osl = run_meta['osl']

        run_config = {}
        try:
            rc_row = conn.execute('SELECT config_json FROM optimization_runs WHERE id = ?', (run_id,)).fetchone()
            if rc_row and rc_row['config_json']:
                import json as _jrc
                run_config = _jrc.loads(rc_row['config_json'])
        except Exception:
            pass

        # Respect per-architecture/TP opt-outs — never recommend or
        # surface a disabled architecture or TP16 configuration.
        _gated_in = results
        if run_config and any(run_config.get(k) for k in ('skip_aggregated', 'skip_pd', 'skip_ep', 'skip_dpep', 'skip_pp', 'skip_tp16')):
            _gated_in = [r for r in results if not _is_report_arch_skipped(r, run_config)]
            results = _gated_in

        goal = run_meta.get('goal') or run_meta.get('optimization_goal')
        if not goal:
            has_step7 = any(r.config_name.startswith('step7') for r in results)
            if has_step7:
                goal = 'ttft'
            else:
                goal = 'throughput'

        goal_info = {
            'ttft': {
                'name': 'Full Coverage',
                'description': ('Legacy alias for Full Coverage — previously minimized time-to-first-token; '
                                'now compared architectures end to end (Aggregated, PD, EP).'),
            },
            'throughput': {
                'name': 'Full Coverage',
                'description': ('Legacy alias for Full Coverage — previously maximized throughput; '
                                'now compared architectures end to end (Aggregated, PD, EP).'),
            },
            'full_coverage': {
                'name': 'Full Coverage',
                'description': ('Compared the architectures end to end — Aggregated, PD '
                                'disaggregation and EP — across TP values, the P/D split search, '
                                'EPP routing tuning and concurrency calibration.'),
            },
            'aggregated_only': {
                'name': 'Aggregated Only',
                'description': ('Tested only the standard Aggregated architecture — all GPUs '
                                'share the same workload with no architecture comparison, '
                                'searching TP values for the best configuration.'),
            },
            'pd_only': {
                'name': 'PD Only',
                'description': ('Tested only Prefill/Decode disaggregation — separate GPU '
                                'groups handle input processing and text generation, searching '
                                'P/D splits for the optimal ratio.'),
            },
            'ep_only': {
                'name': 'EP Only',
                'description': ('Tested only Expert Parallelism — a pool of independent pods '
                                'with expert-level load balancing, searching TP values and '
                                'replica counts for the best EP configuration.'),
            },
            'single_test': {
                'name': 'Single Test',
                'description': ('Benchmarked one exact architecture, TP and pod count — '
                                'no search, just the requested configuration measured end to end.'),
            },
            'long_run': {
                'name': 'Soak Test',
                'description': ('Ran one deployment for several cycles against the same '
                                'workload to catch leaks and drift over time.'),
            },
            'config_gen': {
                'name': 'Generate Configs',
                'description': ('Rendered deployable configurations for this model and cluster — '
                                'nothing was deployed or benchmarked.'),
            },
        }
        goal_info['balanced'] = goal_info['full_coverage']

        # Categorize tests by step
        step2_tests = []
        step3_tests = []
        step7_pd_tests = []   # step7-{p}p{d}d-... (PD splits)
        step7_ep_tests = []   # step7-ep-tp{tp}-{r}r (EP configs)
        step6_agg_tests = []
        step8_tests = []
        # All eligible results for recommendation (excludes step2/3 calibration and step13 cache sweep)
        all_agg_tests = []
        all_pd_tests = []
        all_ep_tests = []
        for r in results:
            if not _report_ranking_ok(r):
                continue
            if r.config_name.startswith('step2'):
                step2_tests.append(r)
            elif r.config_name.startswith('step3'):
                step3_tests.append(r)
            elif r.config_name.startswith('step7-ep-'):
                step7_ep_tests.append(r)
            elif r.config_name.startswith('step7'):
                step7_pd_tests.append(r)
            elif r.config_name.startswith('step6-agg'):
                step6_agg_tests.append(r)
            elif r.config_name.startswith('step8'):
                step8_tests.append(r)
            # Build comprehensive pools: step6/7/8/9 results only (exclude calibration, sweep, cache sweep)
            if r.config_name.startswith(('step2', 'step3', 'step11', 'step13')):
                continue
            if r.architecture == 'aggregated':
                all_agg_tests.append(r)
            elif r.architecture == 'ep':
                all_ep_tests.append(r)
            elif r.architecture == 'pd':
                all_pd_tests.append(r)

        # Backward compatibility: combine PD tests for existing code
        step7_tests = step7_pd_tests

        # --- Optimal Decode TP (from step 2) ---
        decode_tp_results = []
        for r in step2_tests:
            tput = r.throughput_p90 or r.throughput_p50 or 0
            if tput > 0:
                tpsg = (tput * osl) / r.tensor_parallelism
                tcfg = r.test_config_json if hasattr(r, 'test_config_json') else None
                if isinstance(tcfg, str):
                    import json as _tcj
                    try:
                        tcfg = _tcj.loads(tcfg)
                    except Exception:
                        tcfg = {}
                tcfg = tcfg or {}
                decode_tp_results.append({
                    'tp': r.tensor_parallelism,
                    'tpsg': round(tpsg, 1),
                    'itl_p90': round(r.itl_p90, 2) if r.itl_p90 else None,
                    'ttft_p90': round(r.ttft_p90, 2) if r.ttft_p90 else None,
                    'cal_isl': tcfg.get('isl'),
                    'cal_osl': tcfg.get('osl'),
                    'cal_concurrency': tcfg.get('num_users'),
                    'cal_max_requests': tcfg.get('max_requests'),
                })

        optimal_decode = None
        if decode_tp_results:
            if goal == 'ttft':
                # Response Time Priority: select by lowest TTFT
                candidates = [x for x in decode_tp_results if x['ttft_p90'] is not None]
                if candidates:
                    optimal_decode = min(candidates, key=lambda x: x['ttft_p90'])
            if not optimal_decode:
                optimal_decode = max(decode_tp_results, key=lambda x: x['tpsg'])

        # --- Optimal Prefill TP (from step 3) ---
        prefill_tp_results = []
        for r in step3_tests:
            tput = r.throughput_p90 or r.throughput_p50 or 0
            if tput > 0:
                tpsg = (tput * isl) / r.tensor_parallelism
                tcfg = r.test_config_json if hasattr(r, 'test_config_json') else None
                if isinstance(tcfg, str):
                    import json as _tcj
                    try:
                        tcfg = _tcj.loads(tcfg)
                    except Exception:
                        tcfg = {}
                tcfg = tcfg or {}
                prefill_tp_results.append({
                    'tp': r.tensor_parallelism,
                    'tpsg': round(tpsg, 1),
                    'ttft_p90': round(r.ttft_p90, 2) if r.ttft_p90 else None,
                    'cal_isl': tcfg.get('isl'),
                    'cal_osl': tcfg.get('osl'),
                    'cal_concurrency': tcfg.get('num_users'),
                    'cal_max_requests': tcfg.get('max_requests'),
                })

        optimal_prefill = None
        if prefill_tp_results:
            if goal == 'ttft':
                candidates = [x for x in prefill_tp_results if x['ttft_p90'] is not None]
                if candidates:
                    optimal_prefill = min(candidates, key=lambda x: x['ttft_p90'])
            if not optimal_prefill:
                optimal_prefill = max(prefill_tp_results, key=lambda x: x['tpsg'])

        # --- Helper to extract full percentile data ---
        def _percentiles(r):
            return {
                'ttft': {
                    'p50': round(r.ttft_p50, 1) if r.ttft_p50 else None,
                    'p90': round(r.ttft_p90, 1) if r.ttft_p90 else None,
                    'p95': round(r.ttft_p95, 1) if r.ttft_p95 else None,
                    'p99': round(r.ttft_p99, 1) if r.ttft_p99 else None,
                },
                'itl': {
                    'p50': round(r.itl_p50, 2) if r.itl_p50 else None,
                    'p90': round(r.itl_p90, 2) if r.itl_p90 else None,
                    'p95': round(r.itl_p95, 2) if r.itl_p95 else None,
                    'p99': round(r.itl_p99, 2) if r.itl_p99 else None,
                },
                'throughput': {
                    'p50': round(r.throughput_p50, 2) if r.throughput_p50 else None,
                    'p90': round(r.throughput_p90, 2) if r.throughput_p90 else None,
                    'p95': round(r.throughput_p95, 2) if r.throughput_p95 else None,
                    'p99': round(r.throughput_p99, 2) if r.throughput_p99 else None,
                },
            }

        def _config_dict(r, include_eff=False):
            c = None
            if r.test_config_json:
                try:
                    import json as _jc
                    c = _jc.loads(r.test_config_json).get('num_users')
                except Exception:
                    pass
            if c is None and r.metrics_json:
                try:
                    import json as _jc
                    mj = _jc.loads(r.metrics_json)
                    c = int(mj.get('concurrency_mean') or mj.get('concurrency_p50') or 0) or None
                except Exception:
                    pass
            test_settings = {}
            if r.test_config_json:
                try:
                    import json as _jtc
                    test_settings = _jtc.loads(r.test_config_json)
                except Exception:
                    pass
            d = {
                'config_name': r.display_label,
                'test_id': r.config_name,
                'prefill_pods': r.prefill_pods,
                'decode_pods': r.decode_pods,
                'tp': r.tensor_parallelism,
                'prefill_tp': test_settings.get('prefill_tp') or r.tensor_parallelism,
                'decode_tp': test_settings.get('decode_tp') or r.tensor_parallelism,
                'ttft_p50': round(r.ttft_p50, 1) if r.ttft_p50 else None,
                'ttft_p90': round(r.ttft_p90, 1) if r.ttft_p90 is not None else None,
                'ttft_p95': round(r.ttft_p95, 1) if r.ttft_p95 else None,
                'ttft_p99': round(r.ttft_p99, 1) if r.ttft_p99 else None,
                'itl_p90': round(r.itl_p90, 2) if r.itl_p90 else None,
                'throughput_mean': round(r.throughput_mean, 2) if r.throughput_mean else None,
                'throughput_p50': round(r.throughput_p50, 2) if r.throughput_p50 else None,
                'throughput_p90': round(r.throughput_p90, 2) if r.throughput_p90 is not None else None,
                'throughput_p95': round(r.throughput_p95, 2) if r.throughput_p95 else None,
                'throughput_p99': round(r.throughput_p99, 2) if r.throughput_p99 else None,
                'gpus': r.total_gpus,
                'ratio': f"{r.prefill_pods}:{r.decode_pods}",
                'percentiles': _percentiles(r),
                'concurrency': c,
                'epp_config': test_settings.get('epp_config'),
                'test_settings': {
                    'image': test_settings.get('image') or run_config.get('image'),
                    'isl': test_settings.get('isl'),
                    'osl': test_settings.get('osl'),
                    'isl_stdev': test_settings.get('isl_stdev') or run_config.get('isl_stdev'),
                    'osl_stdev': test_settings.get('osl_stdev') or run_config.get('osl_stdev'),
                    'num_users': test_settings.get('num_users'),
                    'turns': test_settings.get('turns'),
                    'rate_type': test_settings.get('request_type') or run_config.get('rate_type'),
                    'test_duration': test_settings.get('test_duration'),
                    'stop_mode': test_settings.get('stop_mode'),
                    'max_requests': test_settings.get('max_requests'),
                    'workload_mode': test_settings.get('workload_mode') or run_config.get('workload_mode'),
                    'dataset_source': test_settings.get('dataset_source') or run_config.get('dataset_source'),
                    'dataset_column': test_settings.get('dataset_column') or run_config.get('dataset_column'),
                    'dataset_max_output': test_settings.get('dataset_max_output') or run_config.get('dataset_max_output'),
                    'prefix_cache_hit_pct': run_config.get('prefix_cache_hit_pct', 0),
                    'prefix_cache_mode': run_config.get('prefix_cache_mode'),
                    'prefix_cache_groups': run_config.get('prefix_cache_groups'),
                    'advanced_vllm': run_config.get('advanced_vllm'),
                    'advanced_vllm_custom_enabled': run_config.get('advanced_vllm_custom_enabled'),
                    'tp_pair_top_n': run_config.get('tp_pair_top_n'),
                    'pd_search_mode': run_config.get('pd_search_mode'),
                    'use_achievable_qps': run_config.get('use_achievable_qps'),
                    'latency_constraint_enabled': run_config.get('latency_constraint_enabled'),
                    'latency_constraint_ms': run_config.get('latency_constraint_ms'),
                    'latency_constraint_percentile': run_config.get('latency_constraint_percentile'),
                    'allow_asymmetric_tp': run_config.get('allow_asymmetric_tp'),
                    'headroom': run_config.get('headroom'),
                    'epp_preset': run_config.get('epp_preset'),
                    'epp_benchmark': run_config.get('epp_benchmark'),
                    'epp_custom_enabled': run_config.get('epp_custom_enabled'),
                },
            }
            if include_eff:
                d['efficiency'] = round(r.throughput_p90 / r.total_gpus, 3)
            return d

        # --- Best PD configuration (across all PD results) ---
        best_pd_ttft = None
        best_pd_throughput = None
        best_pd_balanced = None

        pd_pool = all_pd_tests if all_pd_tests else step7_tests
        if pd_pool:
            by_ttft = min(pd_pool, key=lambda r: r.ttft_p99 or r.ttft_p90 or 1e9)
            best_pd_ttft = _config_dict(by_ttft)

            by_tput = max(pd_pool, key=lambda r: r.throughput_mean or r.throughput_p90 or 0)
            best_pd_throughput = _config_dict(by_tput)

            by_balanced = min(pd_pool, key=lambda r: (r.ttft_p90 or 1e9) / (r.throughput_mean or 0.001))
            best_pd_balanced = _config_dict(by_balanced)

        # --- Best EP configuration (from step7-ep tests) ---
        best_ep_throughput = None
        best_ep_ttft = None
        ep_all_configs = []

        ep_pool = all_ep_tests if all_ep_tests else step7_ep_tests
        if ep_pool:
            def _ep_entry(r):
                ptp = r.prefill_tp or r.tensor_parallelism
                dtp = r.decode_tp or r.tensor_parallelism
                return {
                    'config_name': r.display_label,
                    'test_id': r.config_name,
                    'tp': ptp,
                    'prefill_tp': ptp,
                    'decode_tp': dtp,
                    'replicas': r.prefill_pods + r.decode_pods,
                    'prefill_pods': r.prefill_pods,
                    'decode_pods': r.decode_pods,
                    'ttft_p90': round(r.ttft_p90, 1) if r.ttft_p90 else None,
                    'throughput_p90': round(r.throughput_p90, 2) if r.throughput_p90 else None,
                    'throughput_mean': round(r.throughput_mean, 2) if r.throughput_mean else None,
                    'gpus': r.total_gpus,
                    'percentiles': _percentiles(r),
                }

            for r in ep_pool:
                ep_all_configs.append(_ep_entry(r))

            by_tput = max(ep_pool, key=lambda r: r.throughput_mean or r.throughput_p90 or 0)
            best_ep_throughput = _ep_entry(by_tput)

            by_ttft = min(ep_pool, key=lambda r: r.ttft_p90 if r.ttft_p90 else 1000000.0)
            best_ep_ttft = _ep_entry(by_ttft)

        # --- Aggregated baseline (best across all aggregated results) ---
        aggregated_baseline = None
        aggregated_throughput = None
        agg_tests = all_agg_tests if all_agg_tests else (step6_agg_tests if step6_agg_tests else step8_tests)
        if agg_tests:
            agg = min(agg_tests, key=lambda r: r.ttft_p90 if r.ttft_p90 else 1000000.0)
            aggregated_baseline = _config_dict(agg)
            aggregated_baseline['replicas'] = agg.total_gpus // agg.tensor_parallelism
            # Throughput recommendation needs the HIGHEST-throughput config,
            # not the lowest-TTFT one (16×TP1 at 9.87 req/s loses to 4×TP4
            # at 6.63 req/s when TTFT is the selection key)
            agg_tput = max(agg_tests, key=lambda r: (r.throughput_mean or r.throughput_p90 or 0))
            aggregated_throughput = _config_dict(agg_tput)
            aggregated_throughput['replicas'] = agg_tput.total_gpus // agg_tput.tensor_parallelism

        # --- Best config per percentile per architecture ---
        def _pctl_entry(r, ttft_field, tput_field):
            """Build a percentile entry dict from a result row."""
            concurrency = None
            try:
                concurrency = getattr(r, '_test_config_dict', {}).get('num_users') if hasattr(r, '_test_config_dict') else None
                if concurrency is None and r.test_config_json:
                    import json as _pj
                    concurrency = _pj.loads(r.test_config_json).get('num_users')
            except Exception:
                pass
            manifest_types = []
            try:
                md = getattr(r, '_manifests_dict', None)
                if md is not None:
                    manifest_types = list(md.keys())
                elif r.manifests_yaml:
                    import json as _pj2
                    manifest_types = list(_pj2.loads(r.manifests_yaml).keys())
            except Exception:
                pass
            ptp = r.prefill_tp or r.tensor_parallelism
            dtp = r.decode_tp or r.tensor_parallelism
            itl_field = ttft_field.replace('ttft_', 'itl_')
            entry = {
                'config_name': r.display_label,
                'test_id': r.config_name,
                'ttft': round(getattr(r, ttft_field), 1),
                'itl': round(getattr(r, itl_field), 2) if getattr(r, itl_field, None) else None,
                'e2e_p90': round(r.e2e_latency_p90 * 1000, 1) if getattr(r, 'e2e_latency_p90', None) else None,
                'e2e_p95': round(r.e2e_latency_p95 * 1000, 1) if getattr(r, 'e2e_latency_p95', None) else None,
                'e2e_p99': round(r.e2e_latency_p99 * 1000, 1) if getattr(r, 'e2e_latency_p99', None) else None,
                'throughput_mean': round(r.throughput_mean, 2) if r.throughput_mean else None,
                'throughput': round(getattr(r, tput_field, 0) or 0, 2),
                'gpus': r.total_gpus,
                'tp': r.tensor_parallelism if r.architecture == 'aggregated' else ptp,
                'concurrency': concurrency,
                'manifest_types': manifest_types,
            }
            if r.architecture != 'aggregated':
                entry.update({
                    'prefill_pods': r.prefill_pods,
                    'decode_pods': r.decode_pods,
                    'prefill_tp': ptp,
                    'decode_tp': dtp,
                })
            return entry

        def _select_3(valid, ttft_field, tput_field):
            """Select 5 best configs: balanced, lowest_ttft, lowest_itl, highest_tput, most_efficient."""
            itl_field = ttft_field.replace('ttft_', 'itl_')
            by_balanced = min(valid, key=lambda r: (getattr(r, ttft_field) or 1e9) / (r.throughput_mean or 0.001))
            by_ttft = min(valid, key=lambda r: getattr(r, ttft_field) or 1e9)
            itl_valid = [r for r in valid if getattr(r, itl_field, None) and getattr(r, itl_field) > 0]
            by_itl = min(itl_valid, key=lambda r: getattr(r, itl_field)) if itl_valid else None
            by_tput = max(valid, key=lambda r: r.throughput_mean or 0)
            by_eff = max(valid, key=lambda r: (r.throughput_mean or 0) / max(r.total_gpus, 1))
            result = {
                'balanced': _pctl_entry(by_balanced, ttft_field, tput_field),
                'lowest_ttft': _pctl_entry(by_ttft, ttft_field, tput_field),
                'lowest_itl': _pctl_entry(by_itl, ttft_field, tput_field) if by_itl else None,
                'highest_tput': _pctl_entry(by_tput, ttft_field, tput_field),
                'most_efficient': _pctl_entry(by_eff, ttft_field, tput_field),
            }
            return result

        best_by_percentile = {}
        for pctl in ('p90', 'p95', 'p99'):
            ttft_field = f'ttft_{pctl}'
            tput_field = f'throughput_{pctl}'
            pctl_data = {}
            # Use comprehensive pools (all results except calibration/cache sweep)
            valid_agg = [r for r in all_agg_tests if (getattr(r, ttft_field, None) or 0) > 0]
            if valid_agg:
                pctl_data['aggregated'] = _select_3(valid_agg, ttft_field, tput_field)
            valid_pd = [r for r in all_pd_tests if (getattr(r, ttft_field, None) or 0) > 0]
            if valid_pd:
                pctl_data['pd'] = _select_3(valid_pd, ttft_field, tput_field)
            valid_ep = [r for r in all_ep_tests if (getattr(r, ttft_field, None) or 0) > 0]
            if valid_ep:
                pctl_data['ep'] = _select_3(valid_ep, ttft_field, tput_field)
            if pctl_data:
                best_by_percentile[pctl] = pctl_data

        # --- Build recommendation for each goal ---
        recommendations = {}

        best_pd_primary = best_pd_balanced or best_pd_ttft
        pd_is_better_ttft = True
        if best_pd_primary and aggregated_baseline:
            agg_p99 = aggregated_baseline.get('ttft_p99') or aggregated_baseline['ttft_p90']
            pd_p99 = best_pd_primary.get('ttft_p99') or best_pd_primary['ttft_p90']
            if agg_p99 < pd_p99:
                pd_is_better_ttft = False

        if best_pd_primary:
            if pd_is_better_ttft or not aggregated_baseline:
                recommendations['response_time'] = {
                    'goal': 'Response Time (best TTFT-to-throughput ratio)',
                    'config': best_pd_primary,
                    'deploy': f"{best_pd_primary['prefill_pods']} Prefill + {best_pd_primary['decode_pods']} Decode pods, TP={best_pd_primary['tp']}",
                    'metric_value': f"{best_pd_primary['ttft_p90']} ms",
                    'metric_name': 'TTFT P90',
                    'architecture': 'PD',
                }
            else:
                recommendations['response_time'] = {
                    'goal': 'Response Time (minimize TTFT)',
                    'config': aggregated_baseline,
                    'deploy': f"{aggregated_baseline['replicas']} Aggregated pods, TP={aggregated_baseline['tp']}",
                    'metric_value': f"{aggregated_baseline['ttft_p90']} ms",
                    'metric_name': 'TTFT P90',
                    'architecture': 'Aggregated',
                }
        elif aggregated_baseline:
            recommendations['response_time'] = {
                'goal': 'Response Time (minimize TTFT)',
                'config': aggregated_baseline,
                'deploy': f"{aggregated_baseline['replicas']} Aggregated pods, TP={aggregated_baseline['tp']}",
                'metric_value': f"{aggregated_baseline['ttft_p90']} ms",
                'metric_name': 'TTFT P90',
                'architecture': 'Aggregated',
            }

        # Throughput recommendation: consider PD, EP, and Aggregated (select by mean throughput)
        throughput_candidates = []
        if best_pd_throughput:
            tput_mean = best_pd_throughput.get('throughput_mean') or best_pd_throughput['throughput_p90']
            throughput_candidates.append(('PD', tput_mean, {
                'goal': 'Throughput (maximize req/s)',
                'config': best_pd_throughput,
                'deploy': f"{best_pd_throughput['prefill_pods']} Prefill + {best_pd_throughput['decode_pods']} Decode pods, TP={best_pd_throughput['tp']}",
                'metric_value': f"{tput_mean} req/s",
                'metric_name': 'Throughput Mean',
                'architecture': 'PD',
            }))
        if best_ep_throughput:
            tput_mean = best_ep_throughput.get('throughput_mean') or best_ep_throughput['throughput_p90']
            throughput_candidates.append(('EP', tput_mean, {
                'goal': 'Throughput (maximize req/s)',
                'config': best_ep_throughput,
                'deploy': f"{best_ep_throughput['prefill_pods']}P+{best_ep_throughput['decode_pods']}D PTP={best_ep_throughput['prefill_tp']} DTP={best_ep_throughput['decode_tp']} ({best_ep_throughput['gpus']} GPUs)",
                'metric_value': f"{tput_mean} req/s",
                'metric_name': 'Throughput Mean',
                'architecture': 'EP',
            }))
        if aggregated_throughput:
            tput_mean = aggregated_throughput.get('throughput_mean') or aggregated_throughput['throughput_p90']
            throughput_candidates.append(('Aggregated', tput_mean, {
                'goal': 'Throughput (maximize req/s)',
                'config': aggregated_throughput,
                'deploy': f"{aggregated_throughput['replicas']} Aggregated pods, TP={aggregated_throughput['tp']}",
                'metric_value': f"{tput_mean} req/s",
                'metric_name': 'Throughput Mean',
                'architecture': 'Aggregated',
            }))

        if throughput_candidates:
            _, _, best_rec = max(throughput_candidates, key=lambda x: x[1] or 0)
            recommendations['throughput'] = best_rec

        # --- PD vs Aggregated comparison data ---
        pd_vs_agg = None
        if best_pd_ttft and aggregated_baseline:
            pd_ttft = best_pd_ttft['ttft_p90']
            agg_ttft = aggregated_baseline['ttft_p90']
            pd_tput = best_pd_ttft['throughput_p90']
            agg_tput = aggregated_baseline['throughput_p90']
            pd_p99 = best_pd_ttft.get('ttft_p99') or pd_ttft
            agg_p99 = aggregated_baseline.get('ttft_p99') or agg_ttft
            pd_vs_agg = {
                'pd': best_pd_ttft,
                'aggregated': aggregated_baseline,
                'ttft_winner': 'PD' if pd_ttft <= agg_ttft else 'Aggregated',
                'ttft_diff_pct': round(abs(pd_ttft - agg_ttft) / max(agg_ttft, 0.01) * 100, 1),
                'throughput_winner': 'PD' if pd_tput >= agg_tput else 'Aggregated',
                'throughput_diff_pct': round(abs(pd_tput - agg_tput) / max(agg_tput, 0.01) * 100, 1),
                'ttft_p99_winner': 'PD' if pd_p99 <= agg_p99 else 'Aggregated',
                'ttft_p99_diff_pct': round(abs(pd_p99 - agg_p99) / max(agg_p99, 0.01) * 100, 1),
            }

        # --- EP vs Aggregated comparison data ---
        ep_vs_agg = None
        if best_ep_throughput and aggregated_baseline:
            best_ep_ttft = min((r for r in all_ep_tests if r.ttft_p90 and r.ttft_p90 > 0),
                               key=lambda r: r.ttft_p90, default=None)
            agg_ep_ttft = aggregated_throughput if aggregated_throughput else aggregated_baseline
            ep_ttft = (best_ep_ttft.ttft_p90 if best_ep_ttft else None)
            agg_ttft_better = agg_ep_ttft['ttft_p90'] or 0
            ep_tput = best_ep_throughput['throughput_p90'] or 0
            agg_tput = agg_ep_ttft['throughput_p90'] or 0
            if best_ep_ttft:
                diff_pct = round(abs(ep_ttft - agg_ttft_better) / max(agg_ttft_better, 0.01) * 100, 1)
                ep_vs_agg = {
                    'ep': best_ep_throughput,
                    'aggregated': agg_ep_ttft,
                    'ttft_winner': 'EP' if ep_ttft <= agg_ttft_better else 'Aggregated',
                    'ttft_diff_pct': diff_pct,
                    'throughput_winner': 'EP' if ep_tput >= agg_tput else 'Aggregated',
                    'throughput_diff_pct': round(abs(ep_tput - agg_tput) / max(agg_tput, 0.01) * 100, 1),
                }

        # --- Constraint notes (from DB) ---
        # Asymmetric TP / NIXL constraints only apply to PD architecture.
        # Suppress them when the primary recommendation is Aggregated or EP.
        constraint_notes = []
        primary_key = 'response_time' if goal in ('ttft', 'pd_only', 'full_coverage') else 'throughput'
        primary_arch = (recommendations.get(primary_key, {}).get('architecture') or '').upper()
        if primary_arch == 'PD':
            raw_notes = run_meta.get('constraint_notes')
            if raw_notes:
                import json
                try:
                    constraint_notes = json.loads(raw_notes)
                except (json.JSONDecodeError, TypeError):
                    pass

        # Calculate total testing duration
        total_duration_str = None
        created_at = run_meta.get('created_at')
        completed_at = run_meta.get('completed_at')
        if created_at and completed_at:
            from datetime import datetime
            try:
                t0 = datetime.fromisoformat(created_at)
                t1 = datetime.fromisoformat(completed_at)
                delta = t1 - t0
                total_secs = int(delta.total_seconds())
                hours, remainder = divmod(total_secs, 3600)
                minutes, secs = divmod(remainder, 60)
                if hours > 0:
                    total_duration_str = f"{hours}h {minutes}m"
                else:
                    total_duration_str = f"{minutes}m {secs}s"
            except (ValueError, TypeError):
                pass

        # Single-test fallback: the requested config IS the recommendation.
        # When TTFT filtering or ranking leaves recommendations empty (e.g. huge
        # WekaTrace queue on DeepSeek), surface the sole completed row instead
        # of an empty panel.
        if goal == 'single_test' and not recommendations:
            _raw_single = [r for r in results if r.status == 'completed' and r.ttft_p90 and r.throughput_p90]
            if _raw_single:
                _fallback = min(_raw_single, key=lambda r: r.ttft_p90 or 1e12)
                _fb_cfg = _config_dict(_fallback)
                _fb_cfg['replicas'] = getattr(_fallback, 'total_gpus', 0) // max(getattr(_fallback, 'tensor_parallelism', 1), 1) if _fallback.architecture == 'aggregated' else 1
                _arch = (_fallback.architecture or 'aggregated').upper()
                recommendations['throughput'] = {
                    'goal': 'Measured Configuration',
                    'config': _fb_cfg,
                    'deploy': f"{_fb_cfg.get('replicas', '?')}×TP{_fb_cfg.get('tp', '?')} ({_arch}) — the requested deployment",
                    'metric_value': f"{_fb_cfg.get('throughput_mean') or _fb_cfg.get('throughput_p90', '?')} req/s",
                    'metric_name': 'Throughput Mean',
                    'architecture': _arch,
                }
                if not aggregated_baseline and _fallback.architecture == 'aggregated':
                    aggregated_baseline = _fb_cfg

        return {
            'model': run_meta['model'],
            'workload': {
                'isl': isl, 'osl': osl, 'users': run_meta['num_users'],
                'isl_stdev': run_meta.get('isl_stdev'), 'osl_stdev': run_meta.get('osl_stdev'),
                'turns': run_meta.get('turns', 1),
                'length_unit': run_config.get('length_unit', 'tokens'),
                'isl_original_chars': run_config.get('isl_original_chars'),
                'osl_original_chars': run_config.get('osl_original_chars'),
                'chars_per_token': run_config.get('chars_per_token'),
            },
            'total_duration': total_duration_str,
            'goal': goal,
            'goal_info': goal_info.get(goal) or {
                'name': str(goal or 'Run').replace('_', ' ').title(),
                'description': 'Ran the requested test type.',
            },
            'optimal_decode_tp': optimal_decode,
            'optimal_prefill_tp': optimal_prefill,
            'decode_tp_all': sorted(decode_tp_results, key=lambda x: x['tp']),
            'prefill_tp_all': sorted(prefill_tp_results, key=lambda x: x['tp']),
            'best_pd': {
                'for_response_time': best_pd_ttft,
                'for_throughput': best_pd_throughput,
            },
            'best_ep': {
                'for_throughput': best_ep_throughput,
                'for_response_time': best_ep_ttft,
            },
            'ep_all_configs': ep_all_configs,
            'aggregated_baseline': aggregated_baseline,
            'pd_vs_agg': pd_vs_agg,
            'ep_vs_agg': ep_vs_agg,
            'recommendations': recommendations,
            'best_by_percentile': best_by_percentile,
            'constraint_notes': constraint_notes,
            'pd_tests_count': len(step7_pd_tests),
            'ep_tests_count': len(step7_ep_tests),
            'total_tests': len([r for r in results if r.is_successful]),
        }

    def build_chart_data(self, results, pareto, stats,
                         calibration_results=None):
        """Build chart data dicts for the frontend (no Plotly dependency)."""
        successful = [r for r in results if _report_ranking_ok(r)]
        arch_colors = {
            'aggregated': '#1f77b4',
            'pd': '#ff7f0e',
            'ep': '#2ca02c',
        }

        charts = {}

        # --- TP Calibration Chart (Step 2 Decode / Step 3 Prefill) ---
        def _fmt(v, fmt): return format(v, fmt) if v is not None else 'N/A'
        pareto_data = {'traces': [], 'pareto_table': []}
        if calibration_results:
            role_config = {
                'step2': ('Decode', '#3b82f6'),
                'step3': ('Prefill', '#f59e0b'),
            }
            for prefix, (label, color) in role_config.items():
                pts = sorted(
                    [r for r in calibration_results
                     if r.config_name.startswith(prefix)],
                    key=lambda r: r.total_gpus
                )
                if not pts:
                    continue
                hover = [
                    f"{r.display_label}<br>"
                    f"TP: {r.tensor_parallelism}<br>"
                    f"TTFT: {_fmt(r.ttft_p90, '.1f')}ms<br>"
                    f"Throughput: {_fmt(r.throughput_p90, '.2f')} req/s"
                    + (f"<br>ITL: {r.itl_p90:.2f}ms" if r.itl_p90 else "")
                    for r in pts
                ]
                pareto_data['traces'].append({
                    'x': [r.total_gpus for r in pts],
                    'y': [r.ttft_p90 for r in pts],
                    'text': hover,
                    'name': f'{label} TTFT',
                    'color': color,
                    'yaxis': 'y',
                })
                itl_vals = [r.itl_p90 for r in pts if r.itl_p90]
                if itl_vals:
                    itl_color = '#ef4444' if prefix == 'step2' else '#f97316'
                    pareto_data['traces'].append({
                        'x': [r.total_gpus for r in pts if r.itl_p90],
                        'y': itl_vals,
                        'text': [f"ITL P90: {v:.2f}ms" for v in itl_vals],
                        'name': f'{label} ITL',
                        'color': itl_color,
                        'yaxis': 'y2',
                    })

        # Pareto table still uses real test results
        for p in pareto:
            pareto_data['pareto_table'].append({
                'config_name': p.config.display_label,
                'test_id': p.config.config_name,
                'architecture': (p.config.architecture or 'unknown').upper(),
                'ttft_p50': round(p.config.ttft_p50, 2) if p.config.ttft_p50 else None,
                'ttft_p90': round(p.config.ttft_p90, 2) if p.config.ttft_p90 else None,
                'ttft_p95': round(p.config.ttft_p95, 2) if p.config.ttft_p95 else None,
                'ttft_p99': round(p.config.ttft_p99, 2) if p.config.ttft_p99 else None,
                'throughput_p50': round(p.config.throughput_p50, 2) if p.config.throughput_p50 else None,
                'throughput_p90': round(p.config.throughput_p90, 2) if p.config.throughput_p90 else None,
                'throughput_p95': round(p.config.throughput_p95, 2) if p.config.throughput_p95 else None,
                'throughput_p99': round(p.config.throughput_p99, 2) if p.config.throughput_p99 else None,
                'itl_p50': round(p.config.itl_p50, 2) if p.config.itl_p50 else None,
                'itl_p90': round(p.config.itl_p90, 2) if p.config.itl_p90 else None,
                'itl_p95': round(p.config.itl_p95, 2) if p.config.itl_p95 else None,
                'itl_p99': round(p.config.itl_p99, 2) if p.config.itl_p99 else None,
                'gpus': p.cost,
                'efficiency': round(p.efficiency, 3),
            })
        charts['pareto'] = pareto_data

        # --- Throughput vs Latency scatter ---
        scatter_data = {'traces': []}
        for arch, color in arch_colors.items():
            arch_res = [r for r in successful if r.architecture == arch]
            if not arch_res:
                continue
            scatter_data['traces'].append({
                'x': [r.ttft_p90 for r in arch_res],
                'y': [(r.throughput_mean or r.throughput_p90) for r in arch_res],
                'sizes': [r.total_gpus * 3 for r in arch_res],
                'text': [
                    f"{r.display_label}<br>"
                    f"TTFT: {_fmt(r.ttft_p90, '.1f')}ms<br>"
                    f"Throughput Mean: {_fmt(r.throughput_mean or r.throughput_p90, '.2f')} req/s<br>"
                    f"GPUs: {r.total_gpus}"
                    for r in arch_res
                ],
                'test_ids': [r.config_name for r in arch_res],
                'name': arch.upper(),
                'color': color,
            })
        charts['scatter'] = scatter_data

        # --- Efficiency bar chart ---
        eff_data = {'configs': [], 'values': [], 'colors': [], 'test_ids': []}
        if successful:
            core_successful = [r for r in successful if not r.config_name.startswith(('step11-', 'step12-', 'step13-'))]
            with_eff = sorted(
                [(r.display_label, (r.throughput_mean or r.throughput_p90) / r.total_gpus, r.architecture, r.config_name) for r in core_successful],
                key=lambda x: x[1], reverse=True
            )[:200]
            eff_data['configs'] = [label for label, _, _, _ in with_eff]
            eff_data['values'] = [round(eff, 3) for _, eff, _, _ in with_eff]
            eff_data['colors'] = [arch_colors.get(arch, '#999') for _, _, arch, _ in with_eff]
            eff_data['test_ids'] = [tid for _, _, _, tid in with_eff]
        charts['efficiency'] = eff_data

        # --- Per-user token throughput bar chart ---
        per_user_data = {'configs': [], 'values': [], 'colors': [], 'test_ids': []}
        if successful:
            core_successful = [r for r in successful if not r.config_name.startswith(('step11-', 'step12-', 'step13-'))]
            def _get_num_users(r):
                try:
                    import json as _j
                    return _j.loads(r.test_config_json).get('num_users', 1) if r.test_config_json else 1
                except Exception:
                    return 1
            with_pu = sorted(
                [(r.display_label,
                  (self._get_output_tps(r) or 0) / max(_get_num_users(r), 1),
                  r.architecture, r.config_name)
                 for r in core_successful if self._get_output_tps(r)],
                key=lambda x: x[1], reverse=True
            )[:200]
            per_user_data['configs'] = [label for label, _, _, _ in with_pu]
            per_user_data['values'] = [round(eff, 2) for _, eff, _, _ in with_pu]
            per_user_data['colors'] = [arch_colors.get(arch, '#999') for _, _, arch, _ in with_pu]
            per_user_data['test_ids'] = [tid for _, _, _, tid in with_pu]
        charts['per_user_efficiency'] = per_user_data

        # --- Architecture comparison ---
        arch_comp = {'architectures': [], 'avg_ttft': [], 'avg_throughput': [],
                     'avg_gpus': [], 'best_ttft': [], 'colors': []}
        if 'by_architecture' in stats and stats['by_architecture']:
            for arch, data in stats['by_architecture'].items():
                arch_comp['architectures'].append(arch.upper())
                arch_comp['avg_ttft'].append(round(data['avg_ttft_p90'], 2))
                arch_comp['avg_throughput'].append(round(data.get('avg_throughput_mean', data['avg_throughput_p90']), 2))
                arch_comp['avg_gpus'].append(round(data['avg_gpus'], 1))
                arch_comp['best_ttft'].append(round(data['best_ttft'], 2) if data.get('best_ttft') is not None else None)
                arch_comp['colors'].append(arch_colors.get(arch, '#999'))
        charts['architecture'] = arch_comp

        # --- vLLM Engine Metrics ---
        charts['vllm'] = self._build_vllm_metrics(successful)

        return charts

    def _build_vllm_metrics(self, successful):
        """Extract vLLM Prometheus metrics from each test for charting."""
        import json
        successful = [r for r in successful
                      if getattr(r, 'quality', 'ok') != 'discard'
                      and not r.config_name.startswith(('step2-', 'step3-', 'step12-', 'step13-'))
                      and not (r.config_name.startswith('step11-') and not r.config_name.startswith('step11-epp-'))]

        configs = []
        ttft = {'p50': [], 'p90': [], 'p95': [], 'p99': []}
        itl = {'p50': [], 'p90': [], 'p95': [], 'p99': []}
        e2e = {'p50': [], 'p90': [], 'p95': [], 'p99': []}
        token_rates = {'prompt': [], 'generation': []}
        request_state = {'running': [], 'waiting': [], 'kv_cache': []}
        time_breakdown = {'prefill': [], 'decode': [], 'queue': [], 'preemptions': [], 'waiting': []}
        network = {'pod_tx': [], 'pod_rx': [], 'ib_rx': [], 'nixl_tx': []}
        # LoRA / hot-pod routing signals (0 when LoRA not in use)
        lora = {'ttft_p99_pod_spread_ms': [], 'adapter_churn': [], 'adapters_per_pod': [],
                'waiting_cv': []}
        # Per-pod LoRA residency detail (vllm:lora_requests_info summaries),
        # aligned with configs — None entries for tests without LoRA data
        lora_pod_details = []

        for r in successful:
            if not r.metrics_json:
                continue
            try:
                metrics = json.loads(r.metrics_json)
                prom = metrics.get('prometheus_metrics', {})
            except (json.JSONDecodeError, TypeError):
                continue

            if not prom or not any(
                k.startswith('vllm_') and prom.get(k) for k in prom
            ):
                continue

            configs.append(r.display_label)

            # Per-pod LoRA residency detail (aligned with configs)
            lora_info = prom.get('vllm_lora_adapter_info')
            if isinstance(lora_info, dict) and lora_info.get('pods'):
                aff = lora_info.get('adapter_pod_affinity') or {}
                # Request-aware stats: single/multi-pod counted only over
                # adapters with >= 2 request episodes, so the numbers are
                # not trivially "single-pod" when each adapter gets one
                # request (high adapter counts with a fixed request budget).
                st = lora_info.get('affinity_stats') or {}
                if st.get('adapters_measured'):
                    entry = {
                        'config': r.display_label,
                        'test_id': r.config_name,
                        'pods': lora_info['pods'],
                        'concentrated': st.get('single_pod', 0),
                        'scattered': st.get('multi_pod', 0),
                        'total_adapters': st.get('adapters_measured', 0),
                        'adapters_seen': st.get('adapters_total', len(aff)),
                        'top_pod_share': st.get('top_pod_share_mean'),
                    }
                else:
                    entry = {
                        'config': r.display_label,
                        'test_id': r.config_name,
                        'pods': lora_info['pods'],
                        'concentrated': sum(1 for v in aff.values() if len(v) == 1),
                        'scattered': sum(1 for v in aff.values() if len(v) > 1),
                        'total_adapters': len(aff),
                        'adapters_seen': len(aff),
                        'top_pod_share': None,
                    }
                lora_pod_details.append(entry)
            else:
                lora_pod_details.append(None)

            def get_avg(key, multiplier=1):
                val = prom.get(key)
                if val and isinstance(val, dict) and val.get('avg') is not None:
                    return round(val['avg'] * multiplier, 2)
                return 0

            # TTFT percentiles (seconds → ms)
            for p in ['p50', 'p90', 'p95', 'p99']:
                ttft[p].append(get_avg(f'vllm_ttft_{p}', 1000))

            # ITL percentiles (seconds → ms)
            for p in ['p50', 'p90', 'p95', 'p99']:
                itl[p].append(get_avg(f'vllm_itl_{p}', 1000))

            # E2E latency (seconds)
            for p in ['p50', 'p90', 'p95', 'p99']:
                e2e[p].append(get_avg(f'vllm_e2e_{p}'))

            # Token rates (tokens/sec)
            token_rates['prompt'].append(get_avg('vllm_prompt_tokens_rate'))
            token_rates['generation'].append(get_avg('vllm_generation_tokens_rate'))

            # Request state
            request_state['running'].append(get_avg('vllm_requests_running'))
            request_state['waiting'].append(get_avg('vllm_requests_waiting'))
            request_state['kv_cache'].append(
                round(get_avg('vllm_kv_cache_pct') * 100, 1)
            )

            # Time breakdown (rate values)
            time_breakdown['prefill'].append(get_avg('vllm_prefill_time_rate'))
            time_breakdown['decode'].append(get_avg('vllm_decode_time_rate'))
            time_breakdown['queue'].append(get_avg('vllm_queue_time_rate'))
            time_breakdown['preemptions'].append(get_avg('vllm_preemptions_rate'))
            time_breakdown['waiting'].append(get_avg('vllm_requests_waiting'))

            # Network throughput (bytes/s → MB/s)
            network['pod_tx'].append(
                round(get_avg('pod_network_tx_rate') / 1_000_000, 2)
            )
            network['pod_rx'].append(
                round(get_avg('pod_network_rx_rate') / 1_000_000, 2)
            )
            # InfiniBand RX (bytes/s → GB/s), only if value looks
            # like a rate (< 100 GB/s) rather than a cumulative counter
            ib_rx_raw = get_avg('ib_rx_rate')
            ib_rx_gbps = round(ib_rx_raw / 1_000_000_000, 2) if ib_rx_raw else 0
            network['ib_rx'].append(ib_rx_gbps if ib_rx_gbps < 100 else 0)

            # NIXL KV transfer: RDMA network TX for PD/EP configs (GB/s)
            rdma_tx_raw = get_avg('rdma_network_tx_rate')
            if rdma_tx_raw:
                nixl_gbps = round(rdma_tx_raw / 1_000_000_000, 2)
            else:
                is_pd_ep = r.architecture in ('pd', 'ep')
                pod_tx_raw = get_avg('pod_network_tx_rate')
                nixl_gbps = round(pod_tx_raw / 1_000_000_000, 2) if (is_pd_ep and pod_tx_raw) else 0
            network['nixl_tx'].append(nixl_gbps)

            # LoRA / routing signals: TTFT p99 spread across pods (hot-hit vs
            # cold-swap delta in ms), adapter churn, adapters per pod, queue CV
            per_pod_p99 = prom.get('vllm_ttft_p99_per_pod')
            if (isinstance(per_pod_p99, dict)
                    and per_pod_p99.get('max') is not None
                    and per_pod_p99.get('min') is not None):
                lora['ttft_p99_pod_spread_ms'].append(
                    round((per_pod_p99['max'] - per_pod_p99['min']) * 1000, 2))
            else:
                lora['ttft_p99_pod_spread_ms'].append(0)

            lora_info = prom.get('vllm_lora_adapter_info')
            if isinstance(lora_info, dict) and lora_info.get('pods'):
                pods_info = lora_info['pods']
                lora['adapter_churn'].append(
                    sum(p.get('residency_set_changes', 0) for p in pods_info.values()))
                counts = [len(p.get('running_adapters_distinct', [])) for p in pods_info.values()]
                lora['adapters_per_pod'].append(
                    round(sum(counts) / len(counts), 1) if counts else 0)
            else:
                lora['adapter_churn'].append(0)
                lora['adapters_per_pod'].append(0)

            lora['waiting_cv'].append(get_avg('vllm_waiting_cv'))

        if not configs:
            return None

        return {
            'configs': configs,
            'ttft': ttft,
            'itl': itl,
            'e2e': e2e,
            'token_rates': token_rates,
            'request_state': request_state,
            'time_breakdown': time_breakdown,
            'network': network,
            'lora': lora,
            'lora_pod_details': lora_pod_details,
        }

    def _build_calibrated_qps_data(self, step10_results, recommendation,
                                    calibrated_qps_value=None, concurrency=None,
                                    total_gpus_available=None,
                                    gpu_sizing=None):
        """Build Step 11 calibrated QPS comparison data for the report.

        Step 11 re-tests the best configs at a sustainable QPS when the cluster
        was overloaded. Handles PD, EP, and Aggregated results.
        """
        if not step10_results:
            return None

        step10_pd = None
        step10_ep = None
        step10_agg = None
        epp_pd = None
        epp_agg = None
        # First pass: prefer step10-epp (calibrated load) over step11-epp (full load)
        for r in step10_results:
            if r.config_name.startswith('step10-epp-aggregated') and epp_agg is None:
                epp_agg = r
            elif r.config_name.startswith('step10-epp-') and epp_pd is None:
                epp_pd = r
        # Fallback: step11-epp (only if no step10-epp exists)
        for r in step10_results:
            if r.config_name.startswith('step11-epp-') and 'aggregated' in r.config_name and epp_agg is None:
                epp_agg = r
            elif r.config_name.startswith('step11-epp-') and epp_pd is None:
                epp_pd = r
        for r in step10_results:
            if r.config_name.startswith(('step10-epp-', 'step11-epp-')):
                continue
            if (r.config_name.startswith('step10-ep-') or r.config_name.startswith('step9-ep-')) and step10_ep is None:
                step10_ep = r
            elif r.architecture.lower() in ('pd', 'ep') and not r.config_name.startswith('step9-ep-') and step10_pd is None:
                step10_pd = r
            elif (r.config_name.startswith('step10-aggregated') or r.config_name.startswith('step9-aggregated')) and step10_agg is None:
                step10_agg = r

        if not step10_pd and not step10_ep:
            return None

        data = {}

        if calibrated_qps_value is not None:
            data['requested_rps'] = round(calibrated_qps_value, 2)
        if concurrency is not None:
            data['concurrency'] = concurrency
        if total_gpus_available is not None:
            data['total_gpus_available'] = total_gpus_available
        if gpu_sizing is not None:
            data['gpu_sizing'] = gpu_sizing

        # Get overloaded results from recommendation for comparison
        overloaded_pd = recommendation.get('best_pd', {}).get('for_response_time') if recommendation else None
        overloaded_agg = recommendation.get('aggregated_baseline') if recommendation else None
        overloaded_ep = recommendation.get('best_ep', {}).get('for_throughput') if recommendation else None

        def _step9_entry(r):
            return {
                'config_name': r.display_label,
                'test_id': r.config_name,
                'ttft_p50': round(r.ttft_p50, 1) if r.ttft_p50 else None,
                'ttft_p90': round(r.ttft_p90, 1) if r.ttft_p90 else None,
                'ttft_p95': round(r.ttft_p95, 1) if r.ttft_p95 else None,
                'ttft_p99': round(r.ttft_p99, 1) if r.ttft_p99 else None,
                'throughput_p50': round(r.throughput_p50, 2) if r.throughput_p50 else None,
                'throughput_p90': round(r.throughput_p90, 2) if r.throughput_p90 else None,
                'throughput_p95': round(r.throughput_p95, 2) if r.throughput_p95 else None,
                'throughput_p99': round(r.throughput_p99, 2) if r.throughput_p99 else None,
                'itl_p50': round(r.itl_p50, 2) if r.itl_p50 else None,
                'itl_p90': round(r.itl_p90, 2) if r.itl_p90 else None,
                'itl_p95': round(r.itl_p95, 2) if r.itl_p95 else None,
                'itl_p99': round(r.itl_p99, 2) if r.itl_p99 else None,
                'gpus': r.total_gpus,
            }

        if step10_pd:
            data['pd'] = _step9_entry(step10_pd)

        if step10_ep:
            data['ep'] = _step9_entry(step10_ep)

        if step10_agg:
            data['aggregated'] = _step9_entry(step10_agg)

        if epp_pd:
            data['epp_pd'] = _step9_entry(epp_pd)
        if epp_agg:
            data['epp_agg'] = _step9_entry(epp_agg)

        # Add overloaded comparison if available
        if overloaded_pd and step10_pd:
            data['overloaded_pd'] = {
                'ttft_p90': overloaded_pd.get('ttft_p90'),
                'throughput_p90': overloaded_pd.get('throughput_p90'),
                'throughput_mean': overloaded_pd.get('throughput_mean'),
            }
            if data['pd']['ttft_p90'] and overloaded_pd.get('ttft_p90'):
                old = overloaded_pd['ttft_p90']
                new = data['pd']['ttft_p90']
                data['ttft_improvement_pct'] = round((old - new) / old * 100, 1)

        if overloaded_ep and step10_ep:
            data['overloaded_ep'] = {
                'ttft_p90': overloaded_ep.get('ttft_p90'),
                'throughput_p90': overloaded_ep.get('throughput_p90'),
            }

        if overloaded_agg and step10_agg:
            data['overloaded_agg'] = {
                'ttft_p90': overloaded_agg.get('ttft_p90'),
                'throughput_p90': overloaded_agg.get('throughput_p90'),
                'throughput_mean': overloaded_agg.get('throughput_mean'),
            }

        # Winner comparison at calibrated QPS — pick the primary comparison
        # For TTFT goal: PD vs Agg. For throughput goal: EP vs Agg. For balanced: all.
        primary = step10_pd or step10_ep
        primary_key = 'pd' if step10_pd else 'ep'

        if step10_agg and primary and data[primary_key]['ttft_p90'] and data['aggregated']['ttft_p90']:
            p_ttft = data[primary_key]['ttft_p90']
            agg_ttft = data['aggregated']['ttft_p90']
            p_tput = data[primary_key]['throughput_p90'] or 0
            agg_tput = data['aggregated']['throughput_p90'] or 0
            arch_label = 'PD' if primary_key == 'pd' else 'EP'
            data['ttft_winner'] = arch_label if p_ttft <= agg_ttft else 'Aggregated'
            data['ttft_diff_pct'] = round(abs(p_ttft - agg_ttft) / max(agg_ttft, 0.01) * 100, 1)
            data['throughput_winner'] = arch_label if p_tput >= agg_tput else 'Aggregated'
            data['throughput_diff_pct'] = round(abs(p_tput - agg_tput) / max(agg_tput, 0.01) * 100, 1)

        return data

    def _get_concurrency(self, r):
        """Extract concurrency from metrics_json fallback."""
        try:
            mj = getattr(r, '_metrics_dict', None)
            if mj is None and r.metrics_json:
                import json as _jc
                mj = _jc.loads(r.metrics_json) if isinstance(r.metrics_json, str) else r.metrics_json
            if isinstance(mj, dict):
                return int(mj.get('concurrency_mean') or mj.get('concurrency_p50') or 0) or None
        except Exception:
            pass
        return None

    def _get_output_tps(self, r):
        """Extract output_tps_mean from result object or metrics_json."""
        if getattr(r, 'output_tps_mean', None):
            return round(r.output_tps_mean, 2)
        try:
            mj = getattr(r, '_metrics_dict', None)
            if mj is None and r.metrics_json:
                import json as _j
                mj = _j.loads(r.metrics_json) if isinstance(r.metrics_json, str) else r.metrics_json
            if isinstance(mj, dict):
                v = mj.get('output_tps_mean')
                if v:
                    return round(v, 2)
        except Exception:
            pass
        return None

    def build_all_results_table(self, results):
        """Build the all-results table data for the frontend.

        Only successful rows are included; config_gen rows carry no
        metrics by design and are rendered by the Generated Configs tab
        from the embedded index instead.
        """
        import json
        def _r2(v):
            return round(v, 2) if v is not None else None
        successful = [r for r in results if r.is_successful]
        all_results = []
        # Preserve test-execution order (DB id order from the loader) —
        # charts and tables should follow the run sequence, not metric rank
        for r in successful:
            # Parse manifest types available for download — use cached dicts
            manifests_data = getattr(r, '_manifests_dict', {}) or {}
            if not manifests_data and r.manifests_yaml:
                try:
                    manifests_data = json.loads(r.manifests_yaml)
                except (json.JSONDecodeError, TypeError):
                    manifests_data = {}
            manifest_types = list(manifests_data.keys()) if isinstance(manifests_data, dict) else []
            test_config = getattr(r, '_test_config_dict', None)
            if test_config is None and r.test_config_json:
                try:
                    test_config = json.loads(r.test_config_json)
                except (json.JSONDecodeError, TypeError):
                    test_config = None

            # Parse EPP weights from the archived configmap for display — use cached manifests dict
            epp_deployed = None
            try:
                import yaml as _yaml3
                _m = manifests_data if isinstance(manifests_data, dict) else {}
                _cm = _m.get('epp-configmap', '')
                if _cm:
                    _doc = _yaml3.safe_load(_cm)
                    _cfg = _yaml3.safe_load(_doc['data'][list(_doc['data'].keys())[0]])
                    _w = {}
                    _w_decode = {}
                    for _prof in _cfg.get('schedulingProfiles', []):
                        _target = _w_decode if _prof.get('name') == 'decode' else _w
                        for _p in _prof.get('plugins', []):
                            if _p.get('weight') is not None:
                                _target[_p['pluginRef']] = _p['weight']
                    epp_deployed = {
                        'prefix_cache_weight': _w.get('prefix-cache-scorer'),
                        'kv_cache_weight': _w.get('kv-cache-utilization-scorer'),
                        'queue_weight': _w.get('queue-scorer'),
                        'active_request_weight': _w.get('active-request-scorer'),
                        'decode_prefix_cache_weight': _w_decode.get('prefix-cache-scorer', _w.get('prefix-cache-scorer')),
                        'decode_active_request_weight': _w_decode.get('active-request-scorer', _w.get('active-request-scorer')),
                        'lora_affinity_weight': _w.get('lora-affinity-scorer'),
                        'session_affinity': ('filter' if any(p.get('type') == 'session-affinity-filter' for p in _cfg.get('plugins', []))
                                             else _w.get('session-affinity-scorer')),
                    }
            except Exception:
                pass

            all_results.append({
                'config_name': r.display_label,
                'test_id': r.config_name,
                'architecture': (r.architecture or 'unknown').upper(),
                'epp_deployed': epp_deployed,
                'ttft_p50': _r2(r.ttft_p50),
                'ttft_p90': _r2(r.ttft_p90),
                'ttft_p95': _r2(r.ttft_p95),
                'ttft_p99': _r2(r.ttft_p99),
                'e2e_latency_p90': round(r.e2e_latency_p90 * 1000, 1) if getattr(r, 'e2e_latency_p90', None) else None,
                'itl_p90': _r2(r.itl_p90),
                'itl_p95': _r2(r.itl_p95),
                'itl_p99': _r2(r.itl_p99),
                'throughput_p50': _r2(r.throughput_p50),
                'throughput_mean': _r2(r.throughput_mean),
                'throughput_p90': _r2(r.throughput_p90),
                'throughput_p95': _r2(r.throughput_p95),
                'throughput_p99': _r2(r.throughput_p99),
                'gpus': r.total_gpus,
                'efficiency': (round(r.throughput_p90 / r.total_gpus, 3)
                               if (r.throughput_p90 and r.total_gpus) else None),
                'output_tps_mean': self._get_output_tps(r),
                'prefill_pods': r.prefill_pods,
                'decode_pods': r.decode_pods,
                'tp': r.tensor_parallelism,
                'prefill_tp': r.prefill_tp or r.tensor_parallelism,
                'decode_tp': r.decode_tp or r.tensor_parallelism,
                'pp': (test_config.get('pipeline_parallel_size') if test_config and r.architecture == 'aggregated' else None) or getattr(r, 'pipeline_parallelism', None),
                'dp': (test_config.get('data_parallel_size') if test_config and r.architecture == 'aggregated' else None) or getattr(r, 'data_parallelism', None),
                'gpus_per_pod': (test_config.get('gpus_per_pod') if test_config else None) or getattr(r, 'gpus_per_pod', None),
                'lws_size': (test_config.get('lws_size') if test_config else None) or getattr(r, 'lws_group_size', None),
                'concurrency': (test_config.get('num_users') if test_config else None) or self._get_concurrency(r),
                'manifest_types': manifest_types,
                'manifests': manifests_data,
                'test_config': test_config,
                'metrics_json': r.metrics_json,
                'request_total': None,
                'request_errored': None,
                'nixl_errors': 0,
                'nixl_degraded': False,
                'cache_hit_pct': None,
                'quality': getattr(r, 'quality', 'ok') or 'ok',
                'usable': _report_ranking_ok(r),
                'deploy_timing': None,
            })
            try:
                _mj = getattr(r, '_metrics_dict', None)
                if _mj is None and r.metrics_json:
                    _mj = json.loads(r.metrics_json) if isinstance(r.metrics_json, str) else r.metrics_json
                if isinstance(_mj, dict):
                    all_results[-1]['request_total'] = _mj.get('request_total')
                    if _mj.get('workloads'):
                        all_results[-1]['workloads'] = _mj['workloads']
                    all_results[-1]['request_errored'] = _mj.get('request_errored')
                    all_results[-1]['nixl_errors'] = _mj.get('nixl_errors', 0)
                    all_results[-1]['nixl_degraded'] = _mj.get('nixl_degraded', False)
                    all_results[-1]['nixl_warning'] = _mj.get('nixl_warning', False)
                    all_results[-1]['nixl_error_rate'] = _mj.get('nixl_error_rate', 0)
                    _mlt = _mj.get('model_load_time_s')
                    _pt = _mj.get('pod_timings')
                    if _mlt is not None:
                        pod_s = 0
                        model_s = _mlt
                        if _pt and isinstance(_pt, dict):
                            load_times = [v.get('model_load_s', 0) for v in _pt.values() if isinstance(v, dict) and v.get('model_load_s')]
                            if load_times:
                                model_s = max(load_times)
                                pod_s = max(0, _mlt - model_s)
                        all_results[-1]['deploy_timing'] = {
                            'pod_creation_s': pod_s,
                            'model_load_s': model_s,
                        }
                    _pm = _mj.get('prometheus_metrics', {})
                    from core.cache_hit_ratio import prom_cache_hit_pct
                    _hit_pct = prom_cache_hit_pct(_pm)
                    if _hit_pct is not None:
                        all_results[-1]['cache_hit_pct'] = _hit_pct
                    if _mj.get('pprof'):
                        _pp = _mj['pprof']
                        _pp_lite = json.loads(json.dumps(_pp))
                        for _entry in ([_pp_lite.get('epp')] if _pp_lite.get('epp') else []) + (_pp_lite.get('vllm') or []):
                            if _entry and 'blob' in _entry:
                                _entry.pop('blob')
                        for _fentry in _pp_lite.get('files') or []:
                            if _fentry and 'blob' in _fentry:
                                _fentry.pop('blob')
                        all_results[-1]['pprof'] = _pp_lite
            except Exception:
                pass
            # profiles_blob (raw base64 pprof) is deliberately not copied:
            # no tab renders it and both exporters delete it on read
        return all_results

    def _attention_duration_s(self, r) -> int | None:
        """Total duration for the Attention table (seconds)."""
        try:
            mj = getattr(r, '_metrics_dict', None)
            if mj is None and getattr(r, 'metrics_json', None):
                import json as _j
                mj = _j.loads(r.metrics_json) if isinstance(r.metrics_json, str) else r.metrics_json
            if isinstance(mj, dict):
                for k in ('configured_duration_s', 'benchmark_duration_s'):
                    v = mj.get(k)
                    if v is not None:
                        try:
                            return int(round(float(v)))
                        except Exception:
                            pass
            tc = getattr(r, '_test_config_dict', None)
            if tc is None and getattr(r, 'test_config_json', None):
                import json as _j2
                tc = _j2.loads(r.test_config_json) if isinstance(r.test_config_json, str) else r.test_config_json
            if isinstance(tc, dict):
                v = tc.get('test_duration') or tc.get('duration')
                if v is not None:
                    try:
                        return int(v)
                    except Exception:
                        pass
        except Exception:
            pass
        return None

    def build_attention_data(self, results):
        """Build the Attention (error-rate) table grouped by category.

        Covers ALL tests in the run (not just the pre-test), returns only
        those with request_errored > 0. Groups by _attention_category so
        TP sweep / Architecture / EPP tuning / cache sweep appear as
        separate sections in the report tab.
        """
        import json as _json
        grouped: dict[str, list[dict]] = {}
        order_seen: list[str] = []
        total_requests = 0
        total_errors = 0
        error_tests = 0
        total_tests = len(results) if results else 0

        for r in (results or []):
            # Parse error counts from metrics_json (works for completed + failed)
            mj = getattr(r, '_metrics_dict', None)
            if mj is None:
                try:
                    mj = _json.loads(r.metrics_json) if isinstance(r.metrics_json, str) and r.metrics_json else {}
                except Exception:
                    mj = {}
            if not isinstance(mj, dict):
                mj = {}
            req_total = mj.get('request_total')
            req_err = mj.get('request_errored')
            # Also fall back to direct fields if present (DB-joined future)
            if req_total is None:
                req_total = getattr(r, 'request_total', None)
            if req_err is None:
                req_err = getattr(r, 'request_errored', None)
            try:
                req_total_i = int(req_total) if req_total is not None else None
            except Exception:
                req_total_i = None
            try:
                req_err_i = int(req_err) if req_err is not None else 0
            except Exception:
                req_err_i = 0
            if not req_err_i or req_err_i <= 0:
                continue
            # Percentage
            pct = round(req_err_i / req_total_i * 100, 2) if req_total_i and req_total_i > 0 else None

            cat = _attention_category(getattr(r, 'config_name', '') or '')
            if cat not in grouped:
                grouped[cat] = []
                order_seen.append(cat)

            # Config detail string (matches display_label logic)
            try:
                arch = (getattr(r, 'architecture', '') or 'unknown').upper()
            except Exception:
                arch = 'UNKNOWN'
            try:
                label = getattr(r, 'display_label', None) or getattr(r, 'config_name', '')
            except Exception:
                label = getattr(r, 'config_name', '') or ''
            dur = self._attention_duration_s(r)
            grouped[cat].append({
                'test_id': getattr(r, 'config_name', '') or '',
                'display_label': label,
                'architecture': arch,
                'category': cat,
                'gpus': getattr(r, 'total_gpus', None),
                'tp': getattr(r, 'tensor_parallelism', None),
                'prefill_pods': getattr(r, 'prefill_pods', None),
                'decode_pods': getattr(r, 'decode_pods', None),
                'prefill_tp': getattr(r, 'prefill_tp', None),
                'decode_tp': getattr(r, 'decode_tp', None),
                'duration_s': dur,
                'request_total': req_total_i,
                'request_errored': req_err_i,
                'error_pct': pct,
                'status': getattr(r, 'status', '') or '',
                'quality': getattr(r, 'quality', 'ok') or 'ok',
            })
            error_tests += 1
            if req_total_i:
                total_requests += req_total_i
            total_errors += req_err_i

        # Stable display order: use the pipeline's logical order, not
        # insertion order, so every report looks the same.
        preferred = [
            'TP Sweep',
            'Architecture Sweep – Aggregated',
            'Architecture Sweep – PD',
            'Architecture Sweep – EP',
            'Architecture Sweep – DPEP',
            'Architecture Sweep – Aggregated (alt)',
            'Calibrated Load',
            'EPP Tuning',
            'Concurrency Sweep',
            'Speculative Decoding',
            'Cache Sweep',
            'LoRA Sweep',
            'Single Test',
            'Long Run',
            'Other',
        ]
        groups = []
        # First emit preferred order for any present category
        for cat in preferred:
            if cat in grouped:
                groups.append({'category': cat, 'entries': grouped[cat]})
        # Then any unexpected categories in original order
        for cat in order_seen:
            if cat not in preferred:
                groups.append({'category': cat, 'entries': grouped[cat]})

        overall_pct = round(total_errors / total_requests * 100, 2) if total_requests > 0 else None
        return {
            'groups': groups,
            'summary': {
                'total_tests': total_tests,
                'error_tests': error_tests,
                'total_requests': total_requests,
                'total_errors': total_errors,
                'overall_pct': overall_pct,
            },
        }

    def build_full_report_data(self, run_id, loader):
        """
        Build all data needed for the /api/runs/<id>/charts endpoint.

        Returns a dict with charts, summary, all_results, and recommendation.
        """
        self._sweep_config_keys = []
        self._skipped_tests = 0
        try:
            _skip_row = loader.conn.execute(
                'SELECT optimal_config FROM optimization_runs WHERE id = ?', (run_id,)
            ).fetchone()
            if _skip_row and _skip_row['optimal_config']:
                import json as _json
                self._skipped_tests = int((_json.loads(_skip_row['optimal_config']) or {}).get('skipped_tests') or 0)
        except Exception:
            pass
        results = loader.get_all_test_results(run_id)
        if not results:
            return None

        # Fetch run config early so skip_* gating can filter every
        # downstream view consistently (charts, Pareto, tables, sweeps).
        import json as _json
        _run_row = loader.conn.execute(
            'SELECT goal, config_json FROM optimization_runs WHERE id = ?', (run_id,)
        ).fetchone()
        _run_goal = _run_row[0] if _run_row else None
        _run_cfg = {}
        try:
            if _run_row and _run_row[1]:
                _run_cfg = _json.loads(_run_row[1])
        except (ValueError, TypeError):
            _run_cfg = {}
        _report_goal = (_run_cfg.get('objective') or _run_cfg.get('goal') or _run_goal)
        # One resolved goal drives both the config_gen gating and the
        # emitted run_config.goal (they previously diverged)
        _run_goal = _report_goal or _run_goal

        def _gated(results_list):
            """Filter rows whose arch/TP was disabled for this run."""
            if not _run_cfg or not any(_run_cfg.get(k) for k in ('skip_aggregated', 'skip_pd', 'skip_ep', 'skip_dpep', 'skip_pp', 'skip_tp16')):
                return results_list
            return [r for r in results_list if not _is_report_arch_skipped(r, _run_cfg)]

        # Step 2/3 are TP calibration trials, not real workload tests.
        # Step 10 re-tests best config at calibrated QPS — shown separately.
        # Exclude both from main charts/tables/pareto.
        test_results = _gated([
            r for r in results
            if not r.config_name.startswith(('step2', 'step3', 'step9', 'step10'))
        ])

        # Step 2/3 calibration results for the TP sweep Pareto chart
        calibration_results = _gated([
            r for r in results
            if r.config_name.startswith(('step2', 'step3')) and _report_ranking_ok(r)
        ])

        # Step 10 calibrated QPS results + Step 11 EPP results (separate section)
        step10_results = _gated([
            r for r in results
            if (r.config_name.startswith('step9-') or r.config_name.startswith('step10') or r.config_name.startswith('step11-epp-'))
            and _report_ranking_ok(r)
        ])

        pareto = self.calculate_pareto_frontier(test_results)
        stats = self.get_summary_statistics(test_results)
        stats['discarded_tests'] = stats.get('discarded_tests', 0) + getattr(self, '_skipped_tests', 0)
        charts = self.build_chart_data(
            test_results, pareto, stats, calibration_results
        )
        # config_gen rows carry no metrics — they are shown by the
        # Generated Configs tab from the embedded index, not as a results
        # table (rows would render with every metric null)
        all_results = self.build_all_results_table(_gated(results))

        # Embed generated configs so downloaded (offline) reports render too
        # Filter by skip_* gates — disabled arch/TP must not surface in offline report
        _generated_configs = []
        if str(_run_goal).lower() == 'config_gen':
            import os as _os
            import json as _json
            _cg_dir = f'/mnt/storage/generated-configs/{run_id}'
            try:
                for _nm in sorted(_os.listdir(_cg_dir)):
                    _sp = _os.path.join(_cg_dir, _nm, 'config-summary.json')
                    if _os.path.isfile(_sp):
                        with open(_sp) as _f:
                            _gen = _json.load(_f)
                            if _is_report_arch_skipped(_gen, _run_cfg):
                                continue
                            _generated_configs.append(_gen)
            except (OSError, ValueError):
                _generated_configs = []
        recommendation = self.build_recommendation(run_id, results, loader.conn)

        # Load calibrated concurrency and capacity info from optimal_config JSON
        calibrated_qps_value = None
        total_gpus_available = None
        gpu_sizing = None
        concurrency = recommendation.get('workload', {}).get('users') if recommendation else None
        try:
            row = loader.conn.execute(
                'SELECT optimal_config, max_gpus FROM optimization_runs WHERE id = ?', (run_id,)
            ).fetchone()
            if row:
                if row['optimal_config']:
                    import json as _json
                    opt = _json.loads(row['optimal_config'])
                    # Prefer calibrated_concurrency (concurrent users), fall back to
                    # calibrated_qps (req/s, from older runs) for backwards compat
                    calibrated_qps_value = opt.get('calibrated_concurrency') or opt.get('calibrated_qps')
                    total_gpus_available = opt.get('total_gpus_available')
                    gpu_sizing = opt.get('gpu_sizing')
                    calibration_analysis = opt.get('calibration_analysis')
                    if concurrency is None:
                        concurrency = opt.get('concurrency') or opt.get('original_qps')

                # Fallback: recalculate from TPSG and capacity
                if calibrated_qps_value is None and recommendation:
                    max_gpus = row['max_gpus']
                    if max_gpus:
                        total_gpus_available = total_gpus_available or max_gpus
                        headroom = 1.3
                        calibrated_qps_value = max(1, int(max_gpus / headroom))
        except Exception:
            pass

        # Build Step 10 calibrated QPS comparison data
        calibration_analysis = locals().get('calibration_analysis')
        calibrated_qps_data = self._build_calibrated_qps_data(
            step10_results, recommendation,
            calibrated_qps_value=calibrated_qps_value,
            concurrency=concurrency,
            total_gpus_available=total_gpus_available,
            gpu_sizing=gpu_sizing
        )
        if calibrated_qps_data and calibration_analysis:
            calibrated_qps_data['calibration_analysis'] = calibration_analysis

        # Infrastructure versions from latest hardware scan
        infra_versions = {}
        try:
            vr = loader.conn.execute('SELECT versions_json FROM hardware_scans WHERE versions_json IS NOT NULL ORDER BY id DESC LIMIT 1').fetchone()
            if vr and vr['versions_json']:
                import json as _jv2
                infra_versions = _jv2.loads(vr['versions_json'])
        except Exception:
            pass

        # Concurrency sweep data (Step 11)
        concurrency_sweep = None
        cache_sweep = None
        try:
            if row and row['optimal_config']:
                import json as _json
                opt = _json.loads(row['optimal_config'])
                concurrency_sweep = opt.get('concurrency_sweep')
                cache_sweep = opt.get('cache_sweep')
                self._skipped_tests = opt.get('skipped_tests', 0)
                if concurrency_sweep:
                    self._sweep_config_keys = list(concurrency_sweep.keys())
        except Exception:
            pass

        # LoRA adapter sweep (Step 14) — from optimal_config when the run
        # completed, otherwise rebuilt from the step14 test rows
        lora_sweep = None
        try:
            if row and row['optimal_config']:
                import json as _json
                lora_sweep = _json.loads(row['optimal_config']).get('lora_sweep')
        except Exception:
            pass
        if not lora_sweep:
            lora_sweep = self._build_lora_sweep_from_results(results)

        # Load latency search trials (Step 9) if any
        latency_search_data = None
        try:
            trials = loader.conn.execute('''
                SELECT * FROM latency_search_trials
                WHERE run_id = ?
                ORDER BY architecture, trial_number ASC
            ''', (run_id,)).fetchall()
            if trials:
                by_arch = {}
                for t in trials:
                    t = dict(t)
                    arch = t['architecture']
                    by_arch.setdefault(arch, []).append(t)

                # Look up the deployment config and manifests for each trial
                arch_configs = {}
                manifest_lookup = {}
                for arch in by_arch:
                    first_test_id = by_arch[arch][0].get('test_id', '')
                    cfg_row = loader.conn.execute('''
                        SELECT config_name, architecture, prefill_pods, decode_pods,
                               tensor_parallelism
                        FROM test_configurations
                        WHERE run_id = ? AND config_name = ?
                    ''', (run_id, first_test_id)).fetchone()
                    if cfg_row:
                        r = dict(cfg_row)
                        if r['architecture'] == 'pd':
                            arch_configs[arch] = f"{r['prefill_pods']}P + {r['decode_pods']}D ×TP{r['tensor_parallelism']}"
                        else:
                            total = r['prefill_pods'] + r['decode_pods']
                            arch_configs[arch] = f"{total}×TP{r['tensor_parallelism']}"

                # Load manifest types and throughput_mean for each step9 test
                for trial_list in by_arch.values():
                    for trial in trial_list:
                        tid = trial.get('test_id', '')
                        if tid:
                            m_row = loader.conn.execute(
                                'SELECT manifests_yaml, metrics_json FROM test_configurations WHERE run_id=? AND config_name=?',
                                (run_id, tid)
                            ).fetchone()
                            if m_row:
                                if m_row['manifests_yaml']:
                                    try:
                                        import json as _json
                                        trial['manifest_types'] = list(_json.loads(m_row['manifests_yaml']).keys())
                                    except Exception:
                                        pass
                                if m_row['metrics_json']:
                                    try:
                                        import json as _json3
                                        mj = _json3.loads(m_row['metrics_json'])
                                        trial['throughput_mean'] = round(mj.get('throughput_mean', 0), 2) if mj.get('throughput_mean') else None
                                    except Exception:
                                        pass

                all_trials = []
                for arch_trials in by_arch.values():
                    all_trials.extend(arch_trials)
                latency_search_data = {
                    'trials': all_trials,
                    'by_architecture': by_arch,
                    'arch_configs': arch_configs,
                }
        except Exception:
            pass

        run_config = None
        recipe_request_yaml = None
        try:
            import json as _json
            try:
                row = loader.conn.execute(
                    'SELECT config_json, recipe_request_yaml FROM optimization_runs WHERE id = ?', (run_id,)
                ).fetchone()
                if row:
                    if row[0]:
                        run_config = _json.loads(row[0])
                        run_config.pop('hf_token', None)
                    try:
                        recipe_request_yaml = row[1]
                    except (IndexError, KeyError):
                        recipe_request_yaml = None
                else:
                    row = None
            except Exception as _e:
                if 'no such column' in str(_e).lower():
                    row = loader.conn.execute(
                        'SELECT config_json FROM optimization_runs WHERE id = ?', (run_id,)
                    ).fetchone()
                    if row and row[0]:
                        run_config = _json.loads(row[0])
                        run_config.pop('hf_token', None)
                else:
                    raise
            # Enrich with resolved auto values from first step7 test config
            tc_row = loader.conn.execute(
                "SELECT test_config_json FROM test_configurations WHERE run_id = ? AND config_name LIKE 'step7%' AND status = 'completed' LIMIT 1",
                (run_id,)
            ).fetchone()
            if not tc_row:
                tc_row = loader.conn.execute(
                    "SELECT test_config_json FROM test_configurations WHERE run_id = ? AND config_name LIKE 'step6%' AND status = 'completed' LIMIT 1",
                    (run_id,)
                ).fetchone()
            if not tc_row:
                tc_row = loader.conn.execute(
                    "SELECT test_config_json FROM test_configurations WHERE run_id = ? AND (config_name LIKE 'single-%' OR config_name LIKE 'long-%') AND status = 'completed' LIMIT 1",
                    (run_id,)
                ).fetchone()
            if not tc_row:
                tc_row = loader.conn.execute(
                    "SELECT test_config_json FROM test_configurations WHERE run_id = ? AND status = 'completed' LIMIT 1",
                    (run_id,)
                ).fetchone()
            if tc_row and tc_row[0] and run_config:
                tc = _json.loads(tc_row[0])
                run_config['_resolved'] = {
                    'block_size': tc.get('block_size'),
                    'max_num_seqs': tc.get('max_num_seqs') or tc.get('prefill_max_num_seqs'),
                    'decode_max_num_seqs': tc.get('decode_max_num_seqs'),
                    'max_num_batched_tokens': tc.get('max_num_batched_tokens'),
                    'gpu_memory_utilization': tc.get('gpu_memory_utilization'),
                    'prefill_gpu_memory_utilization': tc.get('prefill_gpu_memory_utilization'),
                    'decode_gpu_memory_utilization': tc.get('decode_gpu_memory_utilization'),
                    'max_model_len': tc.get('max_model_len'),
                    'enable_prefix_caching': tc.get('enable_prefix_caching'),
                    'enable_expert_parallel': tc.get('enable_expert_parallel'),
                    'moe_dp_chunk_size': tc.get('moe_dp_chunk_size'),
                    'all2all_backend': tc.get('all2all_backend'),
                    'trust_remote_code': tc.get('trust_remote_code'),
                    'disable_custom_all_reduce': tc.get('disable_custom_all_reduce'),
                    'disable_log_requests': tc.get('disable_log_requests'),
                    'gpu_vram_gb': tc.get('gpu_vram_gb'),
                }
        except Exception as e:
            import logging
            logging.getLogger(__name__).warning(f"Failed to load run config: {e}")

        # Step 11: EPP tuning results (grouped by architecture)
        epp_tuning_data = None
        from core.orchestrator.parser import objective_percentile
        _winner_percentile = objective_percentile(_run_cfg)
        has_post_step9 = any(r.config_name.startswith(('step10', 'step11', 'step12', 'step13')) for r in results)
        epp_results = [r for r in results if r.config_name.startswith('step11-epp-') and _report_ranking_ok(r)]
        # Respect skip_* gating for EPP variants (e.g. skip_pd must hide PD EPP rows)
        if _run_cfg and any(_run_cfg.get(k) for k in ('skip_aggregated', 'skip_pd', 'skip_ep', 'skip_dpep', 'skip_pp', 'skip_tp16')):
            epp_results = [r for r in epp_results if not _is_report_arch_skipped(r, _run_cfg)]
        def _prom_tokens_per_second(prom_dict):
            pt = prom_dict.get('vllm_prompt_tokens_rate')
            gn = prom_dict.get('vllm_generation_tokens_rate')
            pt = pt.get('avg', 0) if isinstance(pt, dict) else (pt or 0)
            gn = gn.get('avg', 0) if isinstance(gn, dict) else (gn or 0)
            total = pt + gn
            return round(total) if total > 0 else None

        def _metric_tokens_per_second(metrics_json_str):
            """Window-exact guidellm tok/s (total tokens ÷ elapsed). Prefers
            this over Prometheus window averages, which dilute by deploy/
            model-load idle time and aren't comparable across tests."""
            if not metrics_json_str:
                return None
            try:
                v = _json2.loads(metrics_json_str).get('tokens_per_second')
                return round(v) if v and v > 0 else None
            except Exception:
                return None

        if epp_results:
            import json as _json2
            by_arch = {}
            winner_specs = {}
            for r in sorted(epp_results, key=lambda x: x.ttft_p90 or float('inf')):
                full_name = r.config_name.replace('step11-epp-', '')
                # Parse arch from name: "pd-cache-heavy" → arch="pd", name="cache-heavy"
                parts = full_name.split('-', 1)
                arch = parts[0] if len(parts) > 1 else 'unknown'
                name = parts[1] if len(parts) > 1 else full_name
                manifest_types = []
                if r.manifests_yaml:
                    try:
                        manifest_types = list(_json2.loads(r.manifests_yaml).keys())
                    except (_json2.JSONDecodeError, TypeError):
                        pass
                # Parse weights from the ARCHIVED configmap (what actually
                # ran), not the stored config dict (which has placeholder
                # values for disabled scorers). Falls back to test_config_json.
                weights = {}
                weights_source = 'config'
                structure = {}
                try:
                    import yaml as _yaml4
                    _mans_v = _json2.loads(r.manifests_yaml) if r.manifests_yaml else {}
                    _cm_v = _mans_v.get('epp-configmap', '')
                    if _cm_v:
                        _cm_doc = _yaml4.safe_load(_cm_v)
                        _cfg_v = _yaml4.safe_load(_cm_doc['data'][list(_cm_doc['data'].keys())[0]])
                        _w_v = {}
                        _plugins_v = set()
                        for _p in _cfg_v.get('plugins', []):
                            _plugins_v.add(_p.get('type'))
                        for _prof in _cfg_v.get('schedulingProfiles', []):
                            for _p in _prof.get('plugins', []):
                                if _p.get('weight') is not None:
                                    _w_v[_p['pluginRef']] = _p['weight']
                        weights = {
                            'prefix_cache': _w_v.get('prefix-cache-scorer', 0),
                            'kv_cache': _w_v.get('kv-cache-utilization-scorer', 0),
                            'queue': _w_v.get('queue-scorer', 0),
                            'active_request': _w_v.get('active-request-scorer', 0),
                            'token_load': _w_v.get('token-load-scorer', 0),
                            'lora_affinity': _w_v.get('lora-affinity-scorer', 0),
                            'session_affinity': ('filter' if 'session-affinity-filter' in _plugins_v
                                                 else _w_v.get('session-affinity-scorer', 0)),
                        }
                        structure = {
                            'picker': ('weighted-random-picker' if 'weighted-random-picker' in _plugins_v
                                       else 'max-score-picker'),
                            'affinity_filter': 'prefix-cache-affinity-filter' in _plugins_v,
                        }
                        # tokens/s: window-exact guidellm value first, then
                        # Prometheus rates as a fallback
                        _pr = _json2.loads(r.metrics_json).get('prometheus_metrics', {}) if r.metrics_json else {}
                        _pt_rate = (_pr.get('vllm_prompt_tokens_rate') or {}).get('avg', 0) if isinstance(_pr.get('vllm_prompt_tokens_rate'), dict) else (_pr.get('vllm_prompt_tokens_rate') or 0)
                        _gn_rate = (_pr.get('vllm_generation_tokens_rate') or {}).get('avg', 0) if isinstance(_pr.get('vllm_generation_tokens_rate'), dict) else (_pr.get('vllm_generation_tokens_rate') or 0)
                        structure['tokens_per_second'] = (
                            _metric_tokens_per_second(r.metrics_json)
                            or (round(_pt_rate + _gn_rate) if (_pt_rate + _gn_rate) > 0 else None)
                        )
                        weights_source = 'as-run'
                except Exception:
                    pass
                if weights_source == 'config' and r.test_config_json:
                    try:
                        tc = _json2.loads(r.test_config_json)
                        epp = tc.get('epp_config') or {}
                        if epp.get('spec'):
                            structure = {
                                'picker': epp['spec'].get('picker', 'max-score-picker'),
                                'affinity_filter': bool(epp['spec'].get('affinity_filter')),
                            }
                        plugins = epp.get('plugins') or {}
                        if plugins:
                            weights = {
                                'prefix_cache': plugins.get('prefix_cache', {}).get('weight', 'off'),
                                'kv_cache': plugins.get('kv_cache', {}).get('weight', 'off'),
                                'queue': plugins.get('queue', {}).get('weight', 'off'),
                                'active_request': plugins.get('active_request', {}).get('weight', 0),
                                'token_load': plugins.get('token_load', {}).get('weight', 0),
                                'lora_affinity': plugins.get('lora_affinity', {}).get('weight', 0),
                                'session_affinity': plugins.get('session_aware', {}).get('weight', 0),
                            }
                    except (_json2.JSONDecodeError, TypeError):
                        pass
                phase = 'screen'
                if name.startswith('abl-'):
                    phase = 'ablate'
                elif name.startswith('w-'):
                    phase = 'weight'
                elif name.startswith('final-'):
                    phase = 'final'
                # Prometheus TTFT fallback: guidellm's TTFT measurement
                # is broken for some EPP configs (count=0). Use Prometheus
                # vllm_ttft_p90 (seconds→ms) when the guidellm value is 0.
                _prom_ttft = {}
                try:
                    import json as _prj
                    _prom_ttft = _prj.loads(r.metrics_json).get('prometheus_metrics', {}) if r.metrics_json else {}
                except Exception:
                    pass
                def _prom_ttft_ms(percentile):
                    val = _prom_ttft.get(f'vllm_ttft_{percentile}')
                    val = val.get('avg') if isinstance(val, dict) else val
                    return round(val * 1000, 2) if val and val > 0 else None
                def _ttft(value, percentile):
                    return round(value, 2) if value else _prom_ttft_ms(percentile)
                try:
                    from core.optimizer.epp_search import epp_friendly_info as _epp_friendly
                    _fi = _epp_friendly(name)
                except Exception:
                    _fi = {'label': name, 'desc': '', 'kind': phase, 'code': name}
                entry = {
                    'name': name,
                    'display_name': _fi.get('label', name),
                    'display_desc': _fi.get('desc', ''),
                    'display_kind': _fi.get('kind', phase),
                    'phase': phase,
                    'structure': structure,
                    'test_id': r.config_name,
                    'config_name': r.display_label,
                    'ttft_p50': _ttft(r.ttft_p50, 'p50'),
                    'ttft_p90': _ttft(r.ttft_p90, 'p90'),
                    'ttft_p95': _ttft(r.ttft_p95, 'p95'),
                    'ttft_p99': _ttft(r.ttft_p99, 'p99'),
                    'throughput_mean': round(r.throughput_mean, 2) if r.throughput_mean else None,
                    'throughput_p50': round(r.throughput_p50, 2) if r.throughput_p50 else None,
                    'throughput_p90': round(r.throughput_p90, 2) if r.throughput_p90 else None,
                    'throughput_p95': round(r.throughput_p95, 2) if r.throughput_p95 else None,
                    'throughput_p99': round(r.throughput_p99, 2) if r.throughput_p99 else None,
                    'itl_p90': round(r.itl_p90, 2) if r.itl_p90 else None,
                    # E2E request latency (stored in seconds — charted in ms)
                    'e2e_p50': round(r.e2e_latency_p50 * 1000, 1) if getattr(r, 'e2e_latency_p50', None) else None,
                    'e2e_p90': round(r.e2e_latency_p90 * 1000, 1) if getattr(r, 'e2e_latency_p90', None) else None,
                    'e2e_p95': round(r.e2e_latency_p95 * 1000, 1) if getattr(r, 'e2e_latency_p95', None) else None,
                    'e2e_p99': round(r.e2e_latency_p99 * 1000, 1) if getattr(r, 'e2e_latency_p99', None) else None,
                    'manifest_types': manifest_types,
                    'weights': weights,
                }
                if r.test_config_json:
                    try:
                        _tc = _json2.loads(r.test_config_json)
                        entry['concurrency'] = _tc.get('num_users')
                        entry['duration'] = _tc.get('test_duration')
                        entry['epp_config'] = _tc.get('epp_config')
                        entry['baseline_test_id'] = _tc.get('epp_baseline_test_id')
                        entry['tp'] = _tc.get('tensor_parallelism')
                        entry['prefill_tp'] = _tc.get('prefill_tp')
                        entry['decode_tp'] = _tc.get('decode_tp')
                        entry['prefill_pods'] = _tc.get('prefill_replicas')
                        entry['decode_pods'] = _tc.get('decode_replicas')
                        entry['replicas'] = _tc.get('replicas')
                        entry['gpus'] = r.total_gpus
                        # per-workload stats for parallel (mixed-shape) runs
                        if r.metrics_json:
                            try:
                                _mjj = _json2.loads(r.metrics_json) if isinstance(r.metrics_json, str) else r.metrics_json
                                if _mjj.get('workloads'):
                                    entry['workloads'] = _mjj['workloads']
                            except Exception:
                                pass
                    except Exception:
                        pass
                entry['validated'] = False
                if getattr(r, 'quality', 'ok') == 'discard':
                    entry['validated'] = False
                elif phase == 'final' and (_is_blis_truthy(_run_cfg.get('use_blis')) or
                                         (r.metrics_json and 'blis_simulation' in str(r.metrics_json))):
                    from core.blis import blis_evidence_trusted
                    entry['validated'] = blis_evidence_trusted(r.metrics_json, r.test_config_json)
                elif phase == 'final':
                    from core.orchestrator.parser import full_duration_evidence
                    entry['validated'] = full_duration_evidence(r.metrics_json, r.test_config_json)
                by_arch.setdefault(arch, []).append(entry)
                # Track the winner's as-run configmap for a deployable spec
                winner = _validated_epp_winner(entry, r.manifests_yaml, winner_specs.get(arch), _winner_percentile)
                if winner is not None:
                    winner_specs[arch] = winner

            # Get run config for SLA target info
            target_ms = None
            target_pct = None
            if run_config:
                if run_config.get('latency_constraint_enabled'):
                    target_ms = run_config.get('latency_constraint_ms')
                    target_pct = run_config.get('latency_constraint_percentile', 'p99')

            # Find baseline results (best main-config test) and add as
            # comparison row. Sweep levels (step12/13/14) are excluded —
            # e.g. the n=0 adapter level has no LoRA requests and would
            # masquerade as an implausibly fast "baseline".
            baselines = {}
            non_epp = [r for r in results if not r.config_name.startswith('step11-epp-')
                       and not r.config_name.startswith(('step2', 'step3', 'step9', 'step10',
                                                         'step12', 'step13', 'step14'))
                       and _report_ranking_ok(r)]
            for arch_key in by_arch:
                candidates = [r for r in non_epp if r.architecture == arch_key]
                baseline_ids = {e['baseline_test_id'] for e in by_arch[arch_key] if e.get('baseline_test_id')}
                if baseline_ids:
                    candidates = [r for r in candidates if r.config_name in baseline_ids]
                if candidates:
                    best = (max(candidates, key=lambda r: r.throughput_p90 or 0)
                            if _run_goal == 'throughput'
                            else min(candidates, key=lambda r: getattr(r, f'ttft_{_winner_percentile}', None) or float('inf')))
                    baselines[arch_key] = {
                        'config_name': best.display_label,
                        'ttft_p50': round(best.ttft_p50, 2) if best.ttft_p50 else None,
                        'ttft_p90': round(best.ttft_p90, 2) if best.ttft_p90 else None,
                        'ttft_p95': round(best.ttft_p95, 2) if best.ttft_p95 else None,
                        'ttft_p99': round(best.ttft_p99, 2) if best.ttft_p99 else None,
                        'throughput_p90': round(best.throughput_p90, 2) if best.throughput_p90 else None,
                        'throughput_p95': round(best.throughput_p95, 2) if best.throughput_p95 else None,
                        'throughput_p99': round(best.throughput_p99, 2) if best.throughput_p99 else None,
                    }
                    # Insert baseline as first row in EPP table for comparison.
                    # Weights: parsed from the baseline's archived EPP
                    # configmap (what actually ran), then its stored
                    # epp_config, then legacy preset defaults.
                    baseline_weights = {'prefix_cache': 3, 'kv_cache': 2, 'queue': 2, 'active_request': 2}
                    baseline_structure = {}
                    weights_source = 'default'
                    try:
                        import yaml as _yaml
                        _mans = _json2.loads(best.manifests_yaml) if best.manifests_yaml else {}
                        _cm_text = _mans.get('epp-configmap', '')
                        if _cm_text:
                            _cm = _yaml.safe_load(_cm_text)
                            _cfg = _yaml.safe_load(_cm['data'][list(_cm['data'].keys())[0]])
                            _w = {}
                            _types = set()
                            for _p in (_cfg or {}).get('plugins', []):
                                _types.add(_p.get('type'))
                            for _prof in (_cfg or {}).get('schedulingProfiles', []):
                                for _p in _prof.get('plugins', []):
                                    if _p.get('weight') is not None:
                                        _w[_p.get('pluginRef')] = _p['weight']
                            if _w or _types:
                                baseline_weights = {
                                    'prefix_cache': _w.get('prefix-cache-scorer', 0),
                                    'kv_cache': _w.get('kv-cache-utilization-scorer', 0),
                                    'queue': _w.get('queue-scorer', 0),
                                    'active_request': _w.get('active-request-scorer', 0),
                                    'token_load': _w.get('token-load-scorer', 0),
                                    'lora_affinity': _w.get('lora-affinity-scorer', 0),
                                    'session_affinity': _w.get('session-affinity-scorer', 0),
                                }
                                baseline_structure = {
                                    'picker': ('weighted-random-picker' if 'weighted-random-picker' in _types
                                               else 'max-score-picker'),
                                    'affinity_filter': 'prefix-cache-affinity-filter' in _types,
                                }
                                weights_source = 'as-run'
                    except Exception:
                        pass
                    if weights_source == 'default' and best.test_config_json:
                        try:
                            _tc = _json2.loads(best.test_config_json)
                            _epp = _tc.get('epp_config') or {}
                            if _epp.get('spec'):
                                _spec = _epp['spec']
                                baseline_structure = {
                                    'picker': _spec.get('picker', 'max-score-picker'),
                                    'affinity_filter': bool(_spec.get('affinity_filter')),
                                }
                            elif _epp.get('prefixCacheAffinityEnabled'):
                                # flat custom config: the filter is structural
                                baseline_structure = {
                                    'picker': _epp.get('picker', 'max-score-picker'),
                                    'affinity_filter': True,
                                }
                            _plugins = _epp.get('plugins') or {}
                            if _plugins:
                                baseline_weights = {
                                    'prefix_cache': _plugins.get('prefix_cache', {}).get('weight', 0),
                                    'kv_cache': _plugins.get('kv_cache', {}).get('weight', 0),
                                    'queue': _plugins.get('queue', {}).get('weight', 0),
                                    'active_request': _plugins.get('active_request', {}).get('weight', 0),
                                    'token_load': _plugins.get('token_load', {}).get('weight', 0),
                                    'lora_affinity': _plugins.get('lora_affinity', {}).get('weight', 0),
                                    'session_affinity': _plugins.get('session_aware', {}).get('weight', 0),
                                }
                                weights_source = 'as-run'
                        except Exception:
                            pass
                    if weights_source == 'default' and best.test_config_json:
                        try:
                            _tc = _json2.loads(best.test_config_json)
                            _plugins = (_tc.get('epp_config') or {}).get('plugins') or {}
                            if _plugins:
                                baseline_weights = {
                                    'prefix_cache': _plugins.get('prefix_cache', {}).get('weight', 3),
                                    'kv_cache': _plugins.get('kv_cache', {}).get('weight', 2),
                                    'queue': _plugins.get('queue', {}).get('weight', 2),
                                    'active_request': _plugins.get('active_request', {}).get('weight', 2),
                                    'lora_affinity': _plugins.get('lora_affinity', {}).get('weight', 0),
                                    'session_affinity': _plugins.get('session_aware', {}).get('weight', 0),
                                }
                                weights_source = 'as-run'
                        except Exception:
                            pass
                    _bl_prom = {}
                    try:
                        import json as _blj
                        _bl_prom = _blj.loads(best.metrics_json).get('prometheus_metrics', {}) if best.metrics_json else {}
                    except Exception:
                        pass
                    _baseline_manifest_types = []
                    if getattr(best, 'manifests_yaml', None):
                        try:
                            import json as _bmj
                            _baseline_manifest_types = list(_bmj.loads(best.manifests_yaml).keys())
                        except Exception:
                            pass
                    try:
                        from core.optimizer.epp_search import epp_friendly_info as _epp_friendly2
                        _bfi = _epp_friendly2(f'baseline ({weights_source})')
                    except Exception:
                        _bfi = {'label': f'Baseline ({weights_source})', 'desc': '', 'kind': 'baseline', 'code': f'baseline ({weights_source})'}
                    baseline_entry = {
                        'name': f'baseline ({weights_source})',
                        'display_name': _bfi.get('label', 'Baseline'),
                        'display_desc': _bfi.get('desc', ''),
                        'display_kind': 'baseline',
                        'test_id': best.config_name,
                        'config_name': best.display_label,
                        'ttft_p50': round(best.ttft_p50, 2) if best.ttft_p50 else None,
                        'ttft_p90': round(best.ttft_p90, 2) if best.ttft_p90 else None,
                        'ttft_p95': round(best.ttft_p95, 2) if best.ttft_p95 else None,
                        'ttft_p99': round(best.ttft_p99, 2) if best.ttft_p99 else None,
                        'throughput_mean': round(best.throughput_mean, 2) if best.throughput_mean else None,
                        'throughput_p50': round(best.throughput_p50, 2) if best.throughput_p50 else None,
                        'throughput_p90': round(best.throughput_p90, 2) if best.throughput_p90 else None,
                        'throughput_p95': round(best.throughput_p95, 2) if best.throughput_p95 else None,
                        'throughput_p99': round(best.throughput_p99, 2) if best.throughput_p99 else None,
                        'itl_p90': round(best.itl_p90, 2) if best.itl_p90 else None,
                        # E2E request latency (stored in seconds — charted in ms)
                        'e2e_p50': round(best.e2e_latency_p50 * 1000, 1) if getattr(best, 'e2e_latency_p50', None) else None,
                        'e2e_p90': round(best.e2e_latency_p90 * 1000, 1) if getattr(best, 'e2e_latency_p90', None) else None,
                        'e2e_p95': round(best.e2e_latency_p95 * 1000, 1) if getattr(best, 'e2e_latency_p95', None) else None,
                        'e2e_p99': round(best.e2e_latency_p99 * 1000, 1) if getattr(best, 'e2e_latency_p99', None) else None,
                        'weights': baseline_weights,
                        'structure': {
                            **baseline_structure,
                            'tokens_per_second': (
                                _metric_tokens_per_second(getattr(best, 'metrics_json', None))
                                or _prom_tokens_per_second(_bl_prom)
                            ),
                        },
                        'manifest_types': _baseline_manifest_types,
                        'is_baseline': True,
                        'prefill_pods': best.prefill_pods,
                        'decode_pods': best.decode_pods,
                        'tp': best.tensor_parallelism,
                        'replicas': best.total_gpus // best.tensor_parallelism if best.tensor_parallelism else None,
                        'gpus': best.total_gpus,
                    }
                    try:
                        _bmj = _json2.loads(best.metrics_json) if getattr(best, 'metrics_json', None) else {}
                        if _bmj.get('workloads'):
                            baseline_entry['workloads'] = _bmj['workloads']
                    except Exception:
                        pass
                    by_arch[arch_key].insert(0, baseline_entry)
                    # 'what changed' diff for every variant vs the baseline
                    try:
                        from core.optimizer.epp_search import describe_config_delta
                        for _entry in by_arch[arch_key]:
                            if _entry.get('is_baseline'):
                                continue
                            _entry['delta_vs_baseline'] = describe_config_delta(
                                baseline_entry.get('weights'), baseline_entry.get('structure'),
                                _entry.get('weights'), _entry.get('structure'))
                    except Exception:
                        pass

            # Detect skipped architectures — only if pipeline reached past Step 9
            skipped = []
            if run_config and run_config.get('epp_benchmark') and has_post_step9:
                for arch_key in ['pd', 'aggregated', 'ep']:
                    if arch_key not in by_arch:
                        has_configs = any(r.architecture.lower() == arch_key for r in non_epp)
                        if has_configs:
                            # Determine skip reason from optimal_config
                            reason = 'not_tested'
                            try:
                                if row and row['optimal_config']:
                                    import json as _rj
                                    opt = _rj.loads(row['optimal_config'])
                                    epp_data = opt.get('epp_tuning', {}) or {}
                                    arch_epp = epp_data.get(arch_key, [])
                                    if arch_epp and len(arch_epp) == 1:
                                        entry = arch_epp[0]
                                        if isinstance(entry, dict) and entry.get('name') == '_skipped_single_pod':
                                            reason = 'single_pod'
                                        elif isinstance(entry, dict) and entry.get('name') == '_skipped_weights_match':
                                            reason = 'weights_match'
                            except Exception:
                                pass
                            # Determine reason from best config's pod count and metrics availability
                            if reason == 'not_tested':
                                arch_results_for_key = [r for r in non_epp if r.architecture.lower() == arch_key]
                                if arch_results_for_key:
                                    best = min(arch_results_for_key, key=lambda r: r.ttft_p90 if r.ttft_p90 else 1e9)
                                    total_pods = 1
                                    if arch_key == 'aggregated' and best.tensor_parallelism:
                                        total_pods = (best.total_gpus or 8) // best.tensor_parallelism
                                    elif arch_key in ('pd', 'ep'):
                                        total_pods = (best.prefill_pods or 0) + (best.decode_pods or 0)
                                    if total_pods <= 1:
                                        reason = 'single_pod'
                                    else:
                                        # Check if Prometheus metrics exist for this arch
                                        has_metrics = False
                                        try:
                                            step_prefix = 'step6-' if arch_key == 'aggregated' else 'step7-'
                                            mrow = loader.conn.execute('''
                                                SELECT metrics_json FROM test_configurations
                                                WHERE run_id = ? AND config_name LIKE ? AND status = 'completed'
                                                ORDER BY ttft_p90 ASC LIMIT 1
                                            ''', (run_id, f'{step_prefix}%')).fetchone()
                                            if mrow and mrow[0]:
                                                import json as _mj
                                                prom = _mj.loads(mrow[0]).get('prometheus_metrics', {})
                                                has_metrics = any(v is not None for k, v in prom.items() if k.startswith('vllm_'))
                                        except Exception:
                                            pass
                                        reason = 'weights_match' if has_metrics else 'no_metrics'
                            skipped.append({'arch': arch_key, 'reason': reason})

            epp_tuning_data = {
                'by_architecture': by_arch,
                'skipped_architectures': skipped,
                'baselines': baselines,
                'target_ms': target_ms,
                'target_percentile': target_pct,
                'winner_percentile': _winner_percentile,
                'winner_specs': {
                    arch: {'name': w[2], 'ttft_objective': w[0], 'percentile': _winner_percentile, 'spec': w[1]}
                    for arch, w in winner_specs.items()
                },
            }
        elif run_config and run_config.get('epp_benchmark') and has_post_step9:
            skipped = []
            successful = [r for r in results if _report_ranking_ok(r) and not r.config_name.startswith(('step2', 'step3', 'step9', 'step10', 'step11'))]
            for arch_key in ['pd', 'aggregated', 'ep']:
                if any(r.architecture.lower() == arch_key for r in successful):
                    arch_results_for_key = [r for r in successful if r.architecture.lower() == arch_key]
                    reason = 'not_tested'
                    if arch_results_for_key:
                        best = min(arch_results_for_key, key=lambda r: r.ttft_p90 if r.ttft_p90 else 1e9)
                        total_pods = 1
                        if arch_key == 'aggregated' and best.tensor_parallelism:
                            total_pods = (best.total_gpus or 8) // best.tensor_parallelism
                        elif arch_key in ('pd', 'ep'):
                            total_pods = (best.prefill_pods or 0) + (best.decode_pods or 0)
                        if total_pods <= 1:
                            reason = 'single_pod'
                        else:
                            has_metrics = False
                            try:
                                step_prefix = 'step6-' if arch_key == 'aggregated' else 'step7-'
                                mrow = loader.conn.execute('''
                                    SELECT metrics_json FROM test_configurations
                                    WHERE run_id = ? AND config_name LIKE ? AND status = 'completed'
                                    ORDER BY ttft_p90 ASC LIMIT 1
                                ''', (run_id, f'{step_prefix}%')).fetchone()
                                if mrow and mrow[0]:
                                    import json as _mj2
                                    prom = _mj2.loads(mrow[0]).get('prometheus_metrics', {})
                                    has_metrics = any(v is not None for k, v in prom.items() if k.startswith('vllm_'))
                            except Exception:
                                pass
                            reason = 'weights_match' if has_metrics else 'no_metrics'
                    skipped.append({'arch': arch_key, 'reason': reason})
            if skipped:
                epp_tuning_data = {
                    'by_architecture': {},
                    'skipped_architectures': skipped,
                    'baselines': {},
                    'target_ms': None,
                    'target_percentile': None,
                }

        # Attention (error-rate) tab: every test with request_errored > 0, grouped
        attention_data = None
        try:
            attention_data = self.build_attention_data(_gated(results))
        except Exception:
            attention_data = {'groups': [], 'summary': {'total_tests': len(results) if results else 0, 'error_tests': 0, 'total_requests': 0, 'total_errors': 0, 'overall_pct': None}}

        return {
            'charts': charts,
            'summary': stats,
            'all_results': all_results,
            'recommendation': recommendation,
            'calibrated_qps': calibrated_qps_data,
            'latency_search': latency_search_data,
            'gpu_sizing': gpu_sizing,
            'run_config': {**(run_config or {}), 'goal': _report_goal, 'recipe_request_yaml': recipe_request_yaml} if recipe_request_yaml else {**(run_config or {}), 'goal': _report_goal},
            'recipe_request_yaml': recipe_request_yaml,
            'generated_configs': _generated_configs,
            'infra_versions': infra_versions,
            'epp_tuning': epp_tuning_data,
            'concurrency_sweep': concurrency_sweep,
            'cache_sweep': cache_sweep,
            'lora_sweep': lora_sweep,
            'attention': attention_data,
        }

    def _build_lora_sweep_from_results(self, results):
        """Rebuild the LoRA adapter-sweep series from step14 test rows.

        Matches the shape the pipeline stores in optimal_config.lora_sweep
        (and charts.js renders): { sweep_key: [points sorted by count] }.
        Used when optimal_config wasn't written (interrupted runs) or lacks
        the sweep — the test rows carry the same metrics.
        """
        import re
        sweep = {}
        for r in results:
            m = re.match(r'step14-lora-(.+)-n(\d+)$', r.config_name or '')
            if not m or not _report_ranking_ok(r):
                continue
            skey, n = m.group(1), int(m.group(2))
            gpu_resident = None
            replicas = None
            try:
                import json as _j
                if r.test_config_json:
                    _tc = _j.loads(r.test_config_json)
                    gpu_resident = _tc.get('lora_max_loras')
                    replicas = _tc.get('replicas')
            except Exception:
                pass
            # Total pool residency: pods x slots per pod. LRU swapping only
            # begins when the adapter working set exceeds it — comparing n
            # against per-pod slots flags every level past the first.
            total_slots = (gpu_resident or 0) * (replicas or 0)
            # Estimated adapter evictions per level: replayed vLLM LRU over
            # the pod in-flight sequences (see metrics_analyzer).
            evictions = 0
            adapter_loads = 0
            cache_hit_pct = None
            try:
                import json as _j
                _prom = (_j.loads(r.metrics_json or '{}')
                         .get('prometheus_metrics') or {})
                _pods = ((_prom.get('vllm_lora_adapter_info') or {})
                         .get('pods') or {})
                evictions = sum(int(p.get('estimated_adapter_evictions') or 0)
                                for p in _pods.values())
                adapter_loads = sum(int(p.get('estimated_adapter_loads') or 0)
                                    for p in _pods.values())
                # Prefix-cache hit rate: hits/queries rate ratio. The cache
                # is keyed by (prefix, adapter), so adapter-targeted traffic
                # multiplies the key space — this is the dominant TTFT
                # factor, more than adapter swap costs.
                from core.cache_hit_ratio import prom_cache_hit_pct
                _hit_pct = prom_cache_hit_pct(_prom)
                if _hit_pct is not None:
                    cache_hit_pct = _hit_pct
            except Exception:
                pass
            sweep.setdefault(skey, []).append({
                'adapter_count': n,
                'gpu_resident': gpu_resident,
                'lru_swapping': bool(total_slots and n > total_slots),
                'total_slots': total_slots or None,
                'adapter_evictions': evictions,
                'adapter_loads': adapter_loads,
                'cache_hit_pct': cache_hit_pct,
                'throughput_mean': round(r.throughput_mean or r.throughput_p90 or 0, 3),
                'output_tps_mean': round(self._get_output_tps(r) or 0, 1),
                'ttft_p50': round(r.ttft_p50 or 0, 1),
                'ttft_p90': round(r.ttft_p90 or 0, 1),
                'itl_p90': round(r.itl_p90 or 0, 1),
                'gpus': r.total_gpus,
                'config_label': skey.replace('-', ' ').upper(),
                'test_id': r.config_name,
            })
        for pts in sweep.values():
            pts.sort(key=lambda p: p['adapter_count'])
        return sweep or None
