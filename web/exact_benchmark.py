"""Isolated executor for the supported aggregate benchmark handoff subset."""

import hashlib
import json
import logging
import os
from dataclasses import asdict
from datetime import datetime, timezone

from core.config_generator import TestConfig
from core.database_manager import DatabaseManager
from core.template_manager import TemplateManager
from core.test_orchestrator import TestOrchestrator
from web.app_context import DB_PATH, TARGET_NAMESPACE, get_db, state, state_lock

logger = logging.getLogger(__name__)


def build_test_config(job):
    """Map only assessed fields; no saved wizard state or optimizer is consulted."""
    engine, workload, runtime = job['engine'], job['workload'], job['runtime']
    role = engine['agg']
    value = lambda key: role[key]['value']
    replicas, tp = value('replicas'), value('tensor_parallel_size')
    limit = os.environ.get('PRESET_MAX_GPUS')
    if limit and replicas * tp > int(limit):
        raise ValueError('Requested GPU count exceeds this instance allocation')
    if not os.environ.get('PRESET_NODES'):
        raise ValueError('Exact execution requires an instance with an explicitly assigned GPU node')
    stop_mode = 'duration' if workload.get('duration_seconds') else 'max_requests'
    config = TestConfig(
        test_id='handoff-' + hashlib.sha256(job['request_id'].encode()).hexdigest()[:16],
        architecture='aggregated', model_name=engine['model'], namespace=TARGET_NAMESPACE,
        isl=workload['input_tokens'], osl=workload['output_tokens'],
        num_users=workload['concurrency'], tensor_parallelism=tp, replicas=replicas,
        max_model_len=value('max_model_len'), max_num_seqs=value('max_num_seqs'),
        max_num_batched_tokens=value('max_num_batched_tokens'), block_size=value('block_size'),
        gpu_memory_utilization=value('gpu_memory_utilization'),
        enable_prefix_caching=value('enable_prefix_caching'),
        enable_chunked_prefill=value('enable_chunked_prefill'), kv_cache_dtype=value('kv_cache_dtype'),
        image=runtime['model_image'], scheduler_image=runtime['scheduler_image'],
        network_type='eth0', pvc_name='serveit-cache',
        selected_nodes=[n for n in os.environ.get('PRESET_NODES', '').split(',') if n],
        request_type='concurrent', request_rate=workload['concurrency'],
        test_duration=workload.get('duration_seconds') or 300, stop_mode=stop_mode,
        max_requests=workload.get('max_requests'), epp_config={'preset': 'custom'},
        exact_router_content=job['router_config']['content'],
        exact_backend_version=engine['backend_version'], enable_epp_profile=False,
    )
    return config


def execute_benchmark_job(job, run_id):
    """Execute one job and persist its correlated run, including failures."""
    from web.optimization import log_to_ui

    request_id = job['request_id']
    config = None
    status, error = 'failed', None
    try:
        config = build_test_config(job)
        log = lambda message: log_to_ui(message, run_id=run_id)
        log(f'Starting ConfigIQ handoff {request_id}')
        orchestrator = TestOrchestrator(namespace=TARGET_NAMESPACE, run_id=run_id)
        orchestrator.enable_epp_profile = False
        result = orchestrator.run_test(config, log_callback=log, cleanup=True,
                                       stop_check=lambda: not state.get('optimization_running'))
        manifests = TemplateManager().render_config(config)
        if getattr(config, '_epp_configmap_yaml', None):
            manifests['epp-configmap'] = config._epp_configmap_yaml
        if getattr(config, '_epp_deployment_json', None):
            manifests['epp-deployment'] = config._epp_deployment_json
        DatabaseManager(DB_PATH).insert_test_result(run_id, config, result, manifests_yaml=json.dumps(manifests))
        if result.guidellm_success and (result.request_successful or 0) > 0:
            status = 'completed'
        else:
            error = result.error_message or 'Benchmark produced no successful requests'
            if not state.get('optimization_running'):
                status = 'stopped'
        log(f'ConfigIQ handoff {request_id}: {status}' + (f' ({error})' if error else ''))
    except Exception as exc:
        logger.exception('Benchmark handoff %s failed', request_id)
        error = str(exc)[:1000]
    finally:
        now = datetime.now(timezone.utc).isoformat()
        with get_db() as conn:
            conn.execute('UPDATE optimization_runs SET status=?, completed_at=?, config_json=? WHERE id=?',
                         (status, now, json.dumps({'benchmark_request_id': request_id,
                                                  'test_config': asdict(config) if config else None}), run_id))
            conn.execute('UPDATE benchmark_jobs SET status=?, error=?, updated_at=? WHERE request_id=?',
                         (status, error, now, request_id))
        with state_lock:
            state['optimization_running'] = False
