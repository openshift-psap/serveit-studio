"""Build a conservative, run-scoped serving-measurement bundle.

Only explicitly selected scalar fields leave the database. Historic rows may
lack deployment evidence: requested values are never labelled as deployed.
"""

import hashlib
import json
import math
import re
from datetime import datetime, timezone


def _object(raw):
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
        return value if isinstance(value, dict) else {}
    except (ValueError, TypeError):
        return {}


def _number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) else None


def _scalar(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return _number(value)
    return value if isinstance(value, bool) else _identifier(value)


def _select(source, fields):
    return {key: _scalar(source.get(key)) for key in fields}


def _identifier(value, pattern=r'[A-Za-z0-9][A-Za-z0-9._/-]{0,255}'):
    return value if isinstance(value, str) and re.fullmatch(pattern, value) else None


def _enum(value, allowed):
    return value if isinstance(value, str) and value in allowed else None


def _image(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._/@:-]{0,255}', value):
        return None
    # A registry port is numeric; a user:password@registry URL is not an image reference.
    if '@' in value and not re.fullmatch(r'[^@]+@sha256:[0-9a-fA-F]{64}', value):
        return None
    return value


def _is_simulated(run_config, test_config, metrics):
    def enabled(value):
        return value is True or value == 1
    return (metrics.get('measurement_end_reason') == 'blis_simulation'
            or enabled(run_config.get('use_blis')) or enabled(test_config.get('use_blis')))


def _deployed_engine_image(manifests_raw):
    """Read only the explicit vLLM container image from a captured LWS manifest."""
    import yaml

    manifests = _object(manifests_raw)
    candidates = []
    for name, body in manifests.items():
        if 'lws' not in name.lower() and name not in ('prefill', 'decode'):
            continue
        try:
            documents = list(yaml.safe_load_all(body)) if isinstance(body, str) else [body]
        except yaml.YAMLError:
            continue
        def visit(value):
            if isinstance(value, dict):
                if value.get('name') == 'vllm' and isinstance(value.get('image'), str):
                    candidates.append(_image(value['image']))
                for child in value.values():
                    visit(child)
            elif isinstance(value, list):
                for child in value:
                    visit(child)
        for doc in documents:
            visit(doc)
    unique = set(candidates)
    return unique.pop() if len(unique) == 1 and None not in unique else None


def _test_row(run, row, run_config):
    config = _object(row.get('test_config_json'))
    metrics = _object(row.get('metrics_json'))
    test_name = row.get('config_name') or ''
    cycle = re.search(r'-c(\d+)$', test_name)
    kind = 'simulated' if _is_simulated(run_config, config, metrics) else 'measured'
    plugin_names = config.get('epp_deployed_plugins')
    if isinstance(plugin_names, list):
        plugin_names = [name for name in plugin_names
                        if isinstance(name, str) and re.fullmatch(r'[A-Za-z0-9._-]+', name)]
    else:
        plugin_names = None
    epp_config = config.get('epp_deployed_config')
    epp_hash = ('sha256:' + hashlib.sha256(epp_config.encode()).hexdigest()
                if isinstance(epp_config, str) else None)

    workload = _select(config, ('isl', 'osl', 'isl_stdev', 'osl_stdev', 'turns',
                                'prefix_tokens', 'prefix_count', 'prefix_cache_hit_pct',
                                'prefix_cache_mode', 'dataset_source_mode', 'stop_mode',
                                'max_requests', 'wekatrace_native', 'wekatrace_max_context_len',
                                'wekatrace_max_traces', 'wekatrace_copies',
                                'wekatrace_schedule_turn', 'wekatrace_max_wait',
                                'wekatrace_min_concurrent_sessions', 'wekatrace_time_scale'))
    for key in workload:
        if workload[key] is None:
            workload[key] = _scalar(run_config.get(key))
    for key in ('isl', 'osl', 'turns', 'prefix_cache_hit_pct', 'stop_mode', 'max_requests'):
        if workload[key] is None:
            workload[key] = _scalar(run.get(key))
    workload['concurrency_observed_mean'] = _number(metrics.get('concurrency_mean'))
    workload['rate_type'] = _identifier(config.get('request_type') or run.get('rate_type'))
    workload['cycle_index'] = int(cycle.group(1)) if cycle else None
    workload['rate_type'] = _enum(workload['rate_type'], {'concurrent', 'constant', 'poisson', 'throughput'})
    workload['concurrency_requested'] = (_number(config.get('request_rate'))
        if workload['rate_type'] == 'concurrent' else None)
    if workload['concurrency_requested'] is None and workload['rate_type'] == 'concurrent':
        workload['concurrency_requested'] = _number(config.get('num_users'))
    workload['request_rate_requested'] = (_number(config.get('request_rate'))
        if workload['rate_type'] in ('constant', 'poisson') else None)
    workload['prefix_cache_mode'] = _enum(workload['prefix_cache_mode'], {'identical', 'shared_prefix', 'multi_group'})
    workload['stop_mode'] = _enum(workload['stop_mode'], {'duration', 'max_requests'})
    workload['wekatrace_schedule_turn'] = _enum(workload['wekatrace_schedule_turn'], {'idle_gap', 'timestamp'})
    if workload['dataset_source_mode'] not in ('synthetic', 'corpus', 'wekatrace'):
        workload['dataset_source_mode'] = None
    parallel = config.get('parallel_workloads') or run_config.get('parallel_workloads')
    workload['parallel_workloads'] = [
        _select(entry, ('isl', 'osl', 'isl_stdev', 'osl_stdev', 'isl_min', 'isl_max',
                        'osl_min', 'osl_max', 'concurrency', 'rate_type'))
        for entry in parallel if isinstance(entry, dict)
    ] if isinstance(parallel, list) else None
    if workload['parallel_workloads'] is not None:
        for entry in workload['parallel_workloads']:
            entry['rate_type'] = _enum(entry['rate_type'], {'concurrent', 'constant', 'poisson', 'throughput'})

    numbers = {}
    for metric in ('ttft', 'tpot', 'itl'):
        numbers[metric + '_ms'] = {p: _number(metrics.get(metric + '_' + p))
                                    for p in ('p50', 'p90', 'p95', 'p99', 'mean')}
    numbers.update({
        'request_throughput_rps': _number(metrics.get('throughput_mean')),
        'output_tokens_per_second': _number(metrics.get('output_tps_mean')),
        'total_tokens_per_second': _number(metrics.get('tokens_per_second')),
        'gpu_utilization': _number(metrics.get('gpu_utilization')),
        'kv_cache_usage': _number(metrics.get('kv_cache_usage')),
        'cache_hit_pct': _number(metrics.get('cache_hit_pct')),
        'requests': {name: _number(metrics.get('request_' + name))
                     for name in ('total', 'successful', 'errored', 'incomplete')},
    })
    termination = _select(metrics, ('configured_duration_s', 'benchmark_duration_s',
                                   'warmup_duration_s', 'requests_exhausted', 'duration_exceeded',
                                   'created_requests', 'measurement_end_reason', 'end_conditions_inferred'))
    termination['measurement_end_reason'] = _enum(termination['measurement_end_reason'],
        {'duration_exceeded', 'requests_exhausted', 'blis_simulation', 'artifact_missing', 'completed', 'failed'})
    requested = _select(config, ('max_model_len', 'max_num_seqs', 'max_num_batched_tokens',
                                  'gpu_memory_utilization', 'block_size', 'enable_prefix_caching',
                                  'enable_chunked_prefill', 'prefill_max_num_seqs', 'decode_max_num_seqs',
                                  'prefill_max_num_batched_tokens', 'decode_max_num_batched_tokens',
                                  'prefill_gpu_memory_utilization', 'decode_gpu_memory_utilization',
                                  'prefill_enable_prefix_caching', 'decode_enable_prefix_caching',
                                  'prefill_enable_chunked_prefill', 'decode_enable_chunked_prefill',
                                  'prefill_kv_cache_dtype', 'decode_kv_cache_dtype', 'enable_expert_parallel',
                                  'prefill_expert_parallel', 'decode_expert_parallel', 'lora_enabled', 'lora_num_adapters',
                                  'lora_max_loras', 'lora_benchmark_mode', 'speculative_method'))
    requested['lora_benchmark_mode'] = _enum(requested['lora_benchmark_mode'], {'round_robin', 'base_only', 'off'})
    requested['speculative_method'] = _enum(requested['speculative_method'], {'mtp', 'draft', 'eagle', 'eagle3', 'ngram', 'dflash'})
    return {
        'source': {'kind': kind, 'measurement_kind': 'aggregate', 'status': _enum(row.get('status'), {'completed', 'failed', 'running', 'stopped', 'pending'})},
        'identity': {'run_id': run['id'], 'test_row_id': row.get('id'), 'cycle_index': workload['cycle_index']},
        'model': {'id': _identifier(run.get('model'))},
        'environment': {'gpu_model': None, 'network_type': _enum(config.get('network_type'), {'dra', 'nad', 'shared_device', 'sriov_multinic', 'eth0'})},
        'runtime': {'image': _deployed_engine_image(row.get('manifests_yaml')), 'epp_image': _image(config.get('epp_deployed_image')),
                    'epp_plugins': plugin_names, 'epp_config_sha256': epp_hash},
        'workload': workload,
        'topology': {'architecture': _enum(row.get('architecture'), {'aggregated', 'pd', 'ep', 'dpep'}), 'tp': _number(row.get('tensor_parallelism')),
                     'prefill_tp': _number(config.get('prefill_tp')), 'decode_tp': _number(row.get('decode_tp')),
                     'prefill_pods': _number(row.get('prefill_pods')), 'decode_pods': _number(row.get('decode_pods')),
                     'replicas_requested': _number(config.get('replicas'))},
        'requested_config': requested,
        'effective_config': None,
        'measurements': numbers,
        'termination': termination,
    }


def export_run(conn, run_id, include_simulated=False):
    """Return one bundle or None if the run does not exist; never modify data."""
    run_row = conn.execute('SELECT * FROM optimization_runs WHERE id = ?', (run_id,)).fetchone()
    if run_row is None:
        return None
    run = dict(run_row)
    run_config = _object(run.get('config_json'))
    rows = conn.execute('SELECT * FROM test_configurations WHERE run_id = ? ORDER BY id', (run_id,)).fetchall()
    records = [_test_row(run, dict(row), run_config) for row in rows]
    excluded = sum(record['source']['kind'] == 'simulated' for record in records)
    if not include_simulated:
        records = [record for record in records if record['source']['kind'] != 'simulated']
    return {'schema_version': 1, 'source': {'kind': 'serveit',
            'exported_at': datetime.now(timezone.utc).isoformat(),
            'simulated_rows_excluded': 0 if include_simulated else excluded}, 'records': records}
