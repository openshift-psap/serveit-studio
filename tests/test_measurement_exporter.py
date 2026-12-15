"""Measurement export preserves provenance while projecting only safe fields."""

import json
import sqlite3
from pathlib import Path

import jsonschema

from core.measurement_exporter import export_run


def _db():
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    conn.executescript('''
        CREATE TABLE optimization_runs (id INTEGER PRIMARY KEY, model TEXT, config_json TEXT,
            isl INTEGER, osl INTEGER, turns INTEGER, prefix_cache_hit_pct INTEGER,
            stop_mode TEXT, max_requests INTEGER, rate_type TEXT);
        CREATE TABLE test_configurations (id INTEGER PRIMARY KEY, run_id INTEGER, config_name TEXT,
            architecture TEXT, tensor_parallelism INTEGER, prefill_pods INTEGER, decode_pods INTEGER,
            decode_tp INTEGER, status TEXT, metrics_json TEXT, test_config_json TEXT, manifests_yaml TEXT);
    ''')
    return conn


def _insert(conn, run_config, test_config, metrics):
    conn.execute('INSERT INTO optimization_runs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                 (1, 'model/test', json.dumps(run_config), 2048, 128, 1, 0, 'duration', None, 'concurrent'))
    conn.execute('INSERT INTO test_configurations VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                 (11, 1, 'longrun-agg-c003', 'pd', 4, 2, 1, 8, 'completed',
                  json.dumps(metrics), json.dumps(test_config), None))


def test_export_schema_provenance_missingness_and_secret_exclusion():
    conn = _db()
    _insert(conn, {'hf_token': 'hf_secret', 'dataset_source_mode': 'wekatrace'},
            {'num_users': 64, 'request_type': 'concurrent', 'request_rate': 32, 'prefill_tp': 4, 'epp_deployed_config': 'private-token-value',
             'epp_deployed_plugins': ['max-score-picker'], 'hf_token': 'hf_secret',
             'selected_nodes': ['private-hostname'], 'max_num_seqs': 256},
            {'ttft_p50': 10, 'requests_exhausted': True, 'configured_duration_s': 300,
             'benchmark_duration_s': 55, 'measurement_end_reason': 'requests_exhausted',
             'concurrency_mean': 63, 'request_successful': 359})
    bundle = export_run(conn, 1)
    schema = json.loads((Path(__file__).resolve().parent.parent / 'schemas/serving-measurement-v1.schema.json').read_text())
    jsonschema.validate(bundle, schema)
    record = bundle['records'][0]
    assert record['source']['kind'] == 'measured'
    assert record['identity']['cycle_index'] == 3
    assert record['termination']['benchmark_duration_s'] == 55
    assert record['termination']['requests_exhausted'] is True
    assert record['workload']['concurrency_requested'] == 32
    assert record['workload']['concurrency_observed_mean'] == 63
    assert record['runtime']['epp_plugins'] == ['max-score-picker']
    assert record['runtime']['epp_config_sha256'].startswith('sha256:')
    assert record['requested_config']['max_num_seqs'] == 256
    assert record['effective_config'] is None
    assert record['environment']['gpu_model'] is None
    assert record['topology']['decode_tp'] == 8
    assert record['measurements']['tpot_ms']['p50'] is None
    assert 'hf_secret' not in json.dumps(bundle)
    assert 'private-hostname' not in json.dumps(bundle)
    assert 'private-token-value' not in json.dumps(bundle)


def test_simulated_rows_excluded_by_default_and_can_be_inspected():
    conn = _db()
    _insert(conn, {'use_blis': True}, {}, {'measurement_end_reason': 'blis_simulation'})
    bundle = export_run(conn, 1)
    assert bundle['records'] == []
    assert bundle['source']['simulated_rows_excluded'] == 1
    bundle = export_run(conn, 1, include_simulated=True)
    assert bundle['records'][0]['source']['kind'] == 'simulated'
    assert bundle['source']['simulated_rows_excluded'] == 0
    assert export_run(conn, 99) is None


def test_constant_rate_does_not_become_concurrency():
    conn = _db()
    _insert(conn, {}, {'num_users': 64, 'request_type': 'constant', 'request_rate': 8}, {})
    workload = export_run(conn, 1)['records'][0]['workload']
    assert workload['concurrency_requested'] is None
    assert workload['request_rate_requested'] == 8


def test_engine_image_comes_only_from_deployed_manifest():
    conn = _db()
    _insert(conn, {}, {'image': 'requested/image:latest'}, {})
    conn.execute('UPDATE test_configurations SET manifests_yaml = ?',
        (json.dumps({'lws': 'spec:\n  containers:\n  - name: vllm\n    image: registry.example/vllm:1.0\n'}),))
    assert export_run(conn, 1)['records'][0]['runtime']['image'] == 'registry.example/vllm:1.0'
    conn.execute('UPDATE test_configurations SET manifests_yaml = NULL')
    assert export_run(conn, 1)['records'][0]['runtime']['image'] is None


def test_database_captures_router_document_bytes_and_epp_image(tmp_path, monkeypatch):
    import hashlib
    import yaml
    from core.config_generator import TestConfig as Config
    from core.database_manager import DatabaseManager
    from core.orchestrator.result import TestResult as Result

    monkeypatch.setenv('SECRET_KEY', 'test')
    import web.database as web_database
    import web.app_context as app_context
    path = str(tmp_path / 'db.sqlite')
    monkeypatch.setattr(web_database, 'DB_PATH', path)
    monkeypatch.setattr(app_context, 'DB_PATH', path)
    web_database.init_db()
    manager = DatabaseManager(path)
    config = Config(test_id='t', architecture='aggregated', model_name='model/test', namespace='n',
                    isl=128, osl=32, num_users=2, tensor_parallelism=1, replicas=1)
    result = Result(test_id='t', architecture='aggregated', deployment_success=True,
                    deployment_ready=True, guidellm_success=True, metrics_collected=False,
                    deployment_start_time='now')
    router = 'apiVersion: llm-d.ai/v1\nkind: EndpointPickerConfig\nplugins:\n- type: max-score-picker\n'
    cm = yaml.safe_dump({'kind': 'ConfigMap', 'data': {'aggregated-config.yaml': router}})
    deployment = json.dumps({'spec': {'template': {'spec': {'containers': [
        {'name': 'epp', 'image': 'registry.example/router@sha256:' + 'a' * 64}]}}}})
    with manager.get_connection() as conn:
        conn.execute("INSERT INTO optimization_runs (id,run_name,model,isl,osl,num_users,status,created_at) VALUES (1,'t','model/test',128,32,2,'running','now')")
    manager.insert_test_result(1, config, result, manifests_yaml=json.dumps({'epp-configmap': cm, 'epp-deployment': deployment}))
    with manager.get_connection() as conn:
        record = export_run(conn, 1)['records'][0]
    assert record['runtime']['epp_config_sha256'] == 'sha256:' + hashlib.sha256(router.encode()).hexdigest()
    assert record['runtime']['epp_image'] == 'registry.example/router@sha256:' + 'a' * 64
    assert record['runtime']['epp_plugins'] == ['max-score-picker']
