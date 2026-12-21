"""A full benchmark job handoff must survive intake without silently starting work."""

import copy
import hashlib
import json
import sqlite3

import pytest
from flask import Flask

from core.benchmark_contract import ContractError, ROLE_FIELDS, assess_job, validate_job


@pytest.fixture
def document():
    values = {name: {'value': 1, 'source': 'evaluated'} for name in ROLE_FIELDS}
    values.update({
        'max_model_len': {'value': 160, 'source': 'evaluated'},
        'max_num_seqs': {'value': 2, 'source': 'evaluated'},
        'max_num_batched_tokens': {'value': 8192, 'source': 'evaluated'},
        'block_size': {'value': 16, 'source': 'evaluated'},
        'gpu_memory_utilization': {'value': None, 'source': 'backend-default'},
        'enable_prefix_caching': {'value': None, 'source': 'backend-default'},
        'enable_chunked_prefill': {'value': None, 'source': 'not-modeled'},
        'kv_cache_dtype': {'value': None, 'source': 'backend-default'},
        'quantization': {'value': None, 'source': 'backend-default'},
        'extra_args': [], 'env': {},
    })
    router = 'apiVersion: inference.networking.x-k8s.io/v1alpha1\nkind: EndpointPickerConfig\nplugins: []\n'
    return {
        'contract': 'serveit.benchmark-job', 'version': 1, 'request_id': 'benchmark-123',
        'mode': 'exact_validation',
        'engine': {'model': 'Qwen/Qwen2.5-0.5B-Instruct', 'backend': 'vllm',
                   'backend_version': '0.31.0', 'mode': 'agg', 'agg': values, 'prefill': None, 'decode': None,
                   'router': {'policy': 'baseline', 'path': 'guides/baseline.yaml',
                              'sha256': hashlib.sha256(router.encode()).hexdigest(), 'version': 'v1'}},
        'router_config': {'content': router},
        'workload': {'kind': 'synthetic', 'input_tokens': 128, 'output_tokens': 32,
                     'rate_type': 'concurrent', 'concurrency': 2, 'duration_seconds': 20},
        'runtime': {'model_image': 'registry.example/vllm@sha256:' + 'a' * 64,
                    'scheduler_image': 'registry.example/epp@sha256:' + 'b' * 64},
        'prediction': {'ttft_ms': 44.8},
        'provenance': {'simulator': 'blis', 'simulator_version': '0.22.0'},
        'requirements': {'gpu_model': 'H200', 'min_gpus': 1},
    }


@pytest.fixture
def instance_client(monkeypatch, tmp_path):
    monkeypatch.setenv('DB_PATH', str(tmp_path / 'instance.db'))
    monkeypatch.setenv('SERVEIT_MCP_TOKEN', 'instance-key')
    monkeypatch.setenv('SERVEIT_ALLOW_LEGACY_MCP_TOKEN', 'true')
    import web.app_context as context
    import web.auth as auth
    import web.benchmark_jobs as jobs
    app = Flask(__name__)
    app.secret_key = 'test'
    monkeypatch.setattr(auth, 'app', app)
    monkeypatch.setattr(auth, 'DB_PATH', str(tmp_path / 'instance.db'))
    monkeypatch.setattr(context, 'DB_PATH', str(tmp_path / 'instance.db'))
    app.add_url_rule('/', 'index', lambda: 'ok')
    auth.register_auth_routes()
    app.register_blueprint(jobs.blueprint)
    app.config['TESTING'] = True
    return app.test_client()


def test_full_contract_round_trip_and_idempotency(instance_client, document):
    headers = {'Authorization': 'Bearer instance-key'}
    assert instance_client.post('/api/benchmark-jobs', json=document).status_code == 302
    response = instance_client.post('/api/benchmark-jobs', json=document, headers=headers)
    assert response.status_code == 201
    assert response.json['status'] == 'prepared'
    assert not response.json['assessment']['ready_to_execute']
    assert any(x['field'] == 'requirements' for x in response.json['assessment']['blockers'])
    retrieved = instance_client.get('/api/benchmark-jobs/benchmark-123', headers=headers)
    assert retrieved.json['document'] == document
    assert instance_client.post('/api/benchmark-jobs', json=document, headers=headers).status_code == 200
    changed = copy.deepcopy(document)
    changed['engine']['agg']['block_size']['value'] = 64
    assert instance_client.post('/api/benchmark-jobs', json=changed, headers=headers).status_code == 409
    response = instance_client.post('/api/benchmark-jobs/benchmark-123/start', json={}, headers=headers)
    assert response.status_code == 409
    assert response.json['assessment']['execution_supported'] is True
    assert instance_client.delete('/api/benchmark-jobs/benchmark-123', headers=headers).status_code == 200
    assert instance_client.get('/api/benchmark-jobs/benchmark-123', headers=headers).status_code == 404


def test_preserves_disaggregated_roles_and_reports_fidelity_blockers(document):
    doc = copy.deepcopy(document)
    doc['engine']['mode'] = 'disagg'
    doc['engine']['prefill'] = doc['engine'].pop('agg')
    doc['engine']['decode'] = copy.deepcopy(doc['engine']['prefill'])
    doc['engine']['decode']['tensor_parallel_size']['value'] = 2
    doc['workload']['prefix_tokens'] = 64
    assert validate_job(doc) == doc
    result = assess_job(doc)
    assert any(item['field'] == 'runtime.sidecar_image' for item in result['blockers'])
    assert any(item['field'] == 'workload.prefix_tokens' for item in result['blockers'])


def test_router_digest_provenance_and_credentials_are_validated(document):
    missing = copy.deepcopy(document)
    missing.pop('router_config')
    assert any(item['field'] == 'router_config' for item in assess_job(missing)['blockers'])
    bad = copy.deepcopy(document)
    bad['router_config']['content'] += 'changed: true\n'
    with pytest.raises(ContractError, match='does not match'):
        validate_job(bad)
    bad = copy.deepcopy(document)
    bad['engine']['agg']['max_num_seqs'] = {'value': None, 'source': 'evaluated'}
    with pytest.raises(ContractError, match='requires a value'):
        validate_job(bad)
    bad = copy.deepcopy(document)
    bad['engine']['agg']['env']['HF_TOKEN'] = 'secret'
    with pytest.raises(ContractError, match='cannot contain credentials'):
        validate_job(bad)
    bad = copy.deepcopy(document)
    bad['router_config']['content'] += 'one: &ref [1]\ntwo: *ref\n'
    bad['engine']['router']['sha256'] = hashlib.sha256(bad['router_config']['content'].encode()).hexdigest()
    with pytest.raises(ContractError, match='cannot contain YAML aliases'):
        validate_job(bad)
    bad = copy.deepcopy(document)
    bad['router_config']['content'] += 'plugins: []\n'
    bad['engine']['router']['sha256'] = hashlib.sha256(bad['router_config']['content'].encode()).hexdigest()
    with pytest.raises(ContractError, match='duplicate mapping keys'):
        validate_job(bad)


def test_rejects_invalid_unicode_without_server_error(instance_client, document):
    doc = copy.deepcopy(document)
    doc['provenance']['invalid'] = '\ud800'
    response = instance_client.post('/api/benchmark-jobs/validate', json=doc,
                                    headers={'Authorization': 'Bearer instance-key'})
    assert response.status_code == 400
    assert 'valid Unicode' in response.json['error']


def test_duplicate_json_keys_are_rejected(instance_client, document):
    text = json.dumps(document).replace('"version": 1', '"version": 1, "version": 2', 1)
    response = instance_client.post('/api/benchmark-jobs', data=text,
        headers={'Authorization': 'Bearer instance-key', 'Content-Type': 'application/json'})
    assert response.status_code == 400
    bad = copy.deepcopy(document)
    bad['router_config']['content'] += 'params:\n  api_key: dangerous\n'
    bad['engine']['router']['sha256'] = hashlib.sha256(bad['router_config']['content'].encode()).hexdigest()
    with pytest.raises(ContractError, match='cannot contain credentials'):
        validate_job(bad)


def test_unsupported_and_conflicting_workload_is_rejected(document):
    bad = copy.deepcopy(document)
    bad['workload']['requests_per_second'] = 5
    with pytest.raises(ContractError, match='cannot also'):
        validate_job(bad)


def executable_document(document):
    doc = copy.deepcopy(document)
    doc.pop('requirements')
    doc['runtime']['network_type'] = 'eth0'
    for name, value in [('gpu_memory_utilization', 0.9), ('enable_prefix_caching', True),
                        ('enable_chunked_prefill', True)]:
        doc['engine']['agg'][name] = {'value': value, 'source': 'evaluated'}
    return doc


def test_exact_adapter_preserves_router_and_engine(document, monkeypatch):
    import yaml
    from core.prereq_manager import PrereqManager
    from core.template_manager import TemplateManager
    from web.exact_benchmark import build_test_config
    doc = executable_document(document)
    assert assess_job(doc)['ready_to_execute']
    monkeypatch.setenv('PRESET_NODES', 'node-a')
    cfg = build_test_config(doc)
    manifest = TemplateManager().render_config(cfg)['lws']
    assert '--max-model-len 160' in manifest
    assert '--max-num-seqs 2' in manifest
    assert '--block-size 16' in manifest
    assert 'node-a' in manifest
    content = doc['router_config']['content']
    cm = TemplateManager().render_template('prereq/gaie-configmap-aggregated.yaml.j2',
        namespace='test', gaie_name='gaie-aggregated-epp', exact_router_json=json.dumps(content))
    assert yaml.safe_load(cm)['data']['aggregated-config.yaml'] == content
    assert PrereqManager is not None


def test_exact_split_preserves_role_specific_limits(document, monkeypatch):
    import yaml
    from core.template_manager import TemplateManager
    from web.exact_benchmark import build_test_config
    doc = executable_document(document)
    doc['engine']['mode'] = 'disagg'
    doc['engine']['prefill'] = doc['engine'].pop('agg')
    doc['engine']['decode'] = copy.deepcopy(doc['engine']['prefill'])
    doc['engine']['decode']['tensor_parallel_size']['value'] = 2
    doc['engine']['decode']['moe_expert_parallel_size']['value'] = 2
    doc['engine']['decode']['max_num_seqs']['value'] = 6
    doc['engine']['decode']['max_num_batched_tokens']['value'] = 4096
    doc['engine']['decode']['gpu_memory_utilization']['value'] = 0.8
    doc['runtime']['kv_connector'] = 'NixlConnector'
    doc['runtime']['sidecar_image'] = 'registry.example/sidecar@sha256:' + 'c' * 64
    assert assess_job(doc)['ready_to_execute']
    monkeypatch.setenv('PRESET_NODES', 'node-a')
    monkeypatch.setenv('PRESET_MAX_GPUS', '3')
    cfg = build_test_config(doc)
    assert cfg.architecture == 'ep' and cfg.prefill_tp == 1 and cfg.decode_tp == 2
    manifests = TemplateManager().render_config(cfg)
    assert '--max-num-seqs 2' in manifests['prefill']
    assert '--max-num-seqs 6' in manifests['decode']
    assert '--gpu-memory-utilization 0.8' in manifests['decode']
    assert '--enable-expert-parallel' not in manifests['prefill']
    assert '--enable-expert-parallel' in manifests['decode']
    assert 'FATAL: RDMA env vars' not in manifests['decode']
    for role in ('prefill', 'decode'):
        assert 'export UCX_NET_DEVICES=eth0' in manifests[role]
        assert 'export UCX_TLS=tcp,cuda_copy,cuda_ipc,self,sm' in manifests[role]
    assert doc['runtime']['sidecar_image'] in manifests['decode']
    for arch in ('pd','ep'):
        cm = TemplateManager().render_template(f'prereq/gaie-configmap-{arch}.yaml.j2',
            namespace='test', exact_router_json=json.dumps(doc['router_config']['content']))
        assert yaml.safe_load(cm)['data'][f'{arch}-config.yaml'] == doc['router_config']['content']
    monkeypatch.setenv('PRESET_MAX_GPUS', '2')
    with pytest.raises(ValueError, match='exceeds'):
        build_test_config(doc)


def test_exact_split_leaves_unknown_role_flags_to_backend(document, monkeypatch):
    from core.template_manager import TemplateManager
    from web.exact_benchmark import build_test_config
    doc = executable_document(document)
    doc['engine']['mode'] = 'disagg'
    doc['engine']['prefill'] = doc['engine'].pop('agg')
    doc['engine']['decode'] = copy.deepcopy(doc['engine']['prefill'])
    doc['engine']['prefill']['enable_prefix_caching'] = {'value': None, 'source': 'not-modeled'}
    doc['engine']['decode']['enable_chunked_prefill'] = {'value': None, 'source': 'not-modeled'}
    doc['engine']['decode']['gpu_memory_utilization'] = {'value': None, 'source': 'backend-default'}
    doc['runtime'].update(kv_connector='NixlConnector', sidecar_image='registry.example/sidecar@sha256:' + 'c' * 64)
    assessment = assess_job(doc)
    assert assessment['ready_to_execute']
    assert any(item['field'] == 'engine.prefill.enable_prefix_caching' for item in assessment['warnings'])
    monkeypatch.setenv('PRESET_NODES', 'node-a')
    manifests = TemplateManager().render_config(build_test_config(doc))
    assert '--enable-prefix-caching' not in manifests['prefill']
    assert '--enable-prefix-caching' in manifests['decode']
    assert '--enable-chunked-prefill' in manifests['prefill']
    assert '--enable-chunked-prefill' not in manifests['decode']
    assert '--gpu-memory-utilization 0.9' in manifests['prefill']
    assert '--gpu-memory-utilization' not in manifests['decode']


def test_aggregate_expert_parallel_preserves_topology(document, monkeypatch):
    from core.template_manager import TemplateManager
    from web.exact_benchmark import build_test_config
    doc = executable_document(document)
    doc['engine']['agg']['tensor_parallel_size']['value'] = 2
    doc['engine']['agg']['moe_expert_parallel_size']['value'] = 2
    assert assess_job(doc)['ready_to_execute']
    monkeypatch.setenv('PRESET_NODES', 'node-a')
    cfg = build_test_config(doc)
    assert cfg.architecture == 'aggregated' and cfg.enable_expert_parallel
    assert '--enable-expert-parallel' in TemplateManager().render_config(cfg)['lws']


def test_split_data_expert_parallel_allocates_all_ranks(document, monkeypatch):
    from core.template_manager import TemplateManager
    from web.exact_benchmark import build_test_config
    doc = executable_document(document)
    doc['engine']['mode'] = 'disagg'
    doc['engine']['prefill'] = doc['engine'].pop('agg')
    doc['engine']['decode'] = copy.deepcopy(doc['engine']['prefill'])
    for role in ('prefill', 'decode'):
        doc['engine'][role]['data_parallel_size']['value'] = 2
        doc['engine'][role]['moe_expert_parallel_size']['value'] = 2
    doc['runtime'].update(kv_connector='NixlConnector', sidecar_image='registry.example/sidecar@sha256:' + 'c'*64)
    assert assess_job(doc)['ready_to_execute']
    monkeypatch.setenv('PRESET_NODES','node-a')
    monkeypatch.setenv('PRESET_MAX_GPUS','4')
    cfg = build_test_config(doc)
    manifests = TemplateManager().render_config(cfg)
    assert cfg.architecture == 'ep' and cfg.gpus_per_pod == 2 and cfg.data_parallel_size == 2
    for role in ('prefill','decode'):
        assert '--enable-expert-parallel' in manifests[role]
        assert 'nvidia.com/gpu: "2"' in manifests[role]
    monkeypatch.setenv('PRESET_MAX_GPUS','3')
    with pytest.raises(ValueError, match='exceeds'):
        build_test_config(doc)


def test_exact_dra_handoff_requires_and_renders_gpu_nic_allocation(document, monkeypatch):
    from core.template_manager import TemplateManager
    from web.exact_benchmark import build_test_config
    doc = executable_document(document)
    doc['runtime']['network_type'] = 'dra'
    assert any(item['field'] == 'runtime.dra_resource_key' for item in assess_job(doc)['blockers'])
    doc['runtime'].update(dra_device_class='composite-gpu-nic-pair',
                          dra_resource_key='composite.dra.io/gpu-nic-pair')
    assert assess_job(doc)['ready_to_execute']
    monkeypatch.setenv('PRESET_NODES', 'node-a')
    manifest = TemplateManager().render_config(build_test_config(doc))['lws']
    assert 'composite.dra.io/gpu-nic-pair: "1"' in manifest
    assert 'name: RDMA_NETWORK_MODE' in manifest


def test_split_unsupported_settings_are_blocked(document):
    doc = executable_document(document)
    doc['engine']['mode'] = 'disagg'
    doc['engine']['prefill'] = doc['engine'].pop('agg')
    doc['engine']['decode'] = copy.deepcopy(doc['engine']['prefill'])
    doc['engine']['decode']['max_model_len']['value'] = 200
    doc['engine']['prefill']['moe_expert_parallel_size']['value'] = 3
    assessment = assess_job(doc)
    fields = {item['field'] for item in assessment['blockers']}
    assert {'runtime.kv_connector','runtime.sidecar_image','engine.max_model_len',
            'engine.prefill.moe_expert_parallel_size'} <= fields


def test_split_manifest_image_provenance():
    from core.measurement_exporter import _deployed_engine_image
    manifest = 'spec:\n  containers:\n  - name: vllm\n    image: example.com/vllm@sha256:' + 'a' * 64
    assert _deployed_engine_image(json.dumps({'prefill': manifest, 'decode': manifest})) == 'example.com/vllm@sha256:' + 'a' * 64
    assert _deployed_engine_image(json.dumps({'prefill': manifest, 'decode': manifest.replace('a' * 64, 'b' * 64)})) is None


def test_exact_start_idempotency_and_exclusive_reservation(instance_client, document, monkeypatch):
    import gevent
    from web.app_context import get_db, state
    from web.database import init_db
    doc = executable_document(document)
    monkeypatch.setattr('web.database.DB_PATH', str(instance_client.application.config.get('DB_PATH',
                         __import__('web.app_context', fromlist=['DB_PATH']).DB_PATH)))
    init_db()
    class Pending:
        dead = False
    monkeypatch.setattr(gevent, 'spawn', lambda *args: Pending())
    headers = {'Authorization': 'Bearer instance-key'}
    try:
        assert instance_client.post('/api/benchmark-jobs', json=doc, headers=headers).status_code == 201
        start = instance_client.post('/api/benchmark-jobs/benchmark-123/start', headers=headers)
        assert start.status_code == 202
        assert start.json['run_id']
        retry = instance_client.post('/api/benchmark-jobs/benchmark-123/start', headers=headers)
        assert retry.status_code == 200 and retry.json['run_id'] == start.json['run_id']
        assert instance_client.delete('/api/benchmark-jobs/benchmark-123', headers=headers).status_code == 409
        second = copy.deepcopy(doc)
        second['request_id'] = 'second'
        assert instance_client.post('/api/benchmark-jobs', json=second, headers=headers).status_code == 201
        assert instance_client.post('/api/benchmark-jobs/second/start', headers=headers).status_code == 409
        with get_db() as conn:
            assert conn.execute('SELECT COUNT(*) FROM optimization_runs').fetchone()[0] == 1
    finally:
        state['optimization_running'] = False
        state.pop('_optimization_greenlet', None)
    bad = copy.deepcopy(document)
    bad['engine']['agg']['unknown_knob'] = {'value': 2, 'source': 'evaluated'}
    with pytest.raises(ContractError, match='unsupported fields'):
        validate_job(bad)


@pytest.mark.parametrize('successful,errored,expected', [(19, 1, 'completed'), (0, 20, 'failed')])
def test_exact_job_persists_real_parser_metrics_and_measurement_bundle(
        instance_client, document, monkeypatch, successful, errored, expected):
    import gevent
    import web.app_context as context
    import web.database as database
    import web.exact_benchmark as executor
    import web.optimization as optimization
    from core.orchestrator.parser import ParserMixin
    from core.orchestrator.result import TestResult as Result

    path = context.DB_PATH
    monkeypatch.setattr(database, 'DB_PATH', path)
    monkeypatch.setattr(executor, 'DB_PATH', path)
    monkeypatch.setenv('PRESET_NODES', 'node-a')
    monkeypatch.setattr(optimization, 'log_to_ui', lambda *args, **kwargs: None)
    database.init_db()
    class Pending:
        dead = False
    monkeypatch.setattr(gevent, 'spawn', lambda *args: Pending())

    class Orchestrator:
        def __init__(self, **kwargs):
            pass

        def run_test(self, config, **kwargs):
            result = Result(test_id=config.test_id, architecture=config.architecture,
                            deployment_success=True, deployment_ready=True, guidellm_success=True,
                            metrics_collected=False, deployment_start_time='now')
            dist = {'successful': {'count': successful, 'mean': 40, 'percentiles': {'p50': 30, 'p90': 50, 'p99': 70, 'p999': 90}}}
            bench = {'duration': 20, 'configured_duration_s': 20, 'duration_exceeded': True,
                     'metrics': {'time_to_first_token_ms': dist,
                     'time_per_output_token_ms': dist, 'inter_token_latency_ms': dist,
                     'requests_per_second': {'successful': {'mean': 1.9}},
                     'output_tokens_per_second': {'successful': {'mean': 100}},
                     'request_totals': {'total': 20, 'successful': successful, 'errored': errored, 'incomplete': 0}}}
            ParserMixin._parse_single_benchmark(bench, result)
            return result

    monkeypatch.setattr(executor, 'TestOrchestrator', Orchestrator)
    doc = executable_document(document)
    headers = {'Authorization': 'Bearer instance-key'}
    try:
        assert instance_client.post('/api/benchmark-jobs', json=doc, headers=headers).status_code == 201
        run_id = instance_client.post('/api/benchmark-jobs/benchmark-123/start', headers=headers).json['run_id']
        executor.execute_benchmark_job(doc, run_id)
        status = instance_client.get('/api/benchmark-jobs/benchmark-123', headers=headers).json
        assert status['status'] == expected
        response = instance_client.get('/api/benchmark-jobs/benchmark-123/measurements', headers=headers).json
        assert response['run_id'] == run_id
        record = response['bundle']['records'][0]
        assert record['source']['status'] == expected
        assert record['measurements']['requests'] == {'total': 20, 'successful': successful, 'errored': errored, 'incomplete': 0}
        assert record['measurements']['request_throughput_rps'] == 1.9
        assert record['workload']['concurrency_requested'] == doc['workload']['concurrency']
        assert record['effective_config'] is None
        if successful:
            assert record['measurements']['ttft_ms']['p99'] == 70
            from core.report_analysis import ReportAnalyzer
            from core.report_data import ReportDataLoader
            with ReportDataLoader(path) as loader:
                report = ReportAnalyzer().build_full_report_data(run_id, loader)
            assert report
            assert any(item['ttft_p99'] == 70 for item in report['all_results'])
    finally:
        context.state['optimization_running'] = False
        context.state.pop('_optimization_greenlet', None)


def test_launcher_forwards_to_authorized_instance_without_exposing_key(monkeypatch, tmp_path, document):
    import launcher.auth as auth
    import launcher.database as database
    import launcher.instance_manager as manager
    import requests
    from launcher.app import create_app
    db = str(tmp_path / 'launcher.db')
    monkeypatch.setattr(database, 'DB_PATH', db)
    monkeypatch.setattr(auth, 'DB_PATH', db)
    monkeypatch.setenv('HOME_STORAGE_DIR', str(tmp_path))
    database.init_db()
    with sqlite3.connect(db) as conn:
        conn.execute("INSERT INTO users (id,username,password_hash,created_at) VALUES (1,'owner','x','now'),(2,'shared','x','now'),(3,'other','x','now')")
        conn.execute("""INSERT INTO instances (id,name,owner_id,status,namespace,workload_namespace,
                     deployment_name,pvc_name,service_name,created_at) VALUES
                     (7,'test',1,'running','management','work','test','pvc','test-ui','now')""")
        conn.execute("INSERT INTO instance_access VALUES (2,7,'now',1)")
    monkeypatch.setattr(manager, '_instance_token', lambda instance, scope='token': 'private-key')
    calls = []
    def forward(self, method, url, **kwargs):
        calls.append((method, url, kwargs))
        response = requests.Response()
        response.status_code = 201
        response.headers['Content-Type'] = 'application/json'
        response._content = b'{"status":"prepared"}'
        return response
    monkeypatch.setattr(requests.Session, 'request', forward)
    app = create_app()
    app.config['TESTING'] = True
    client = app.test_client()
    with client.session_transaction() as session:
        session.update(user_id=2, username='shared', is_admin=False, session_epoch=0)
    response = client.post('/api/instances/7/benchmark-jobs', json=document, headers={'Origin': 'http://localhost'})
    assert response.status_code == 201
    assert calls[0][1] == 'http://test-ui.management.svc.cluster.local:5000/api/benchmark-jobs'
    from core.mcp_credentials import verify_mcp_credential
    assert verify_mcp_credential('private-key', calls[0][2]['headers']['Authorization'].removeprefix('Bearer ')) == 'benchmark'
    assert 'private-key' not in response.get_data(as_text=True)
    with client.session_transaction() as session:
        session.update(user_id=3, username='other', is_admin=False, session_epoch=0)
    assert client.post('/api/instances/7/benchmark-jobs', json=document, headers={'Origin': 'http://localhost'}).status_code == 404
    assert len(calls) == 1


def test_launcher_to_instance_preparation_round_trip(monkeypatch, tmp_path, document):
    import launcher.auth as auth
    import launcher.database as database
    import launcher.instance_manager as manager
    import requests
    import web.app_context as context
    import web.auth as instance_auth
    import web.benchmark_jobs as jobs
    from launcher.app import create_app
    instance_db = str(tmp_path / 'instance.db')
    monkeypatch.setattr(context, 'DB_PATH', instance_db)
    monkeypatch.setattr(instance_auth, 'DB_PATH', instance_db)
    monkeypatch.setenv('SERVEIT_MCP_TOKEN', 'instance-key')
    monkeypatch.setenv('SERVEIT_ALLOW_LEGACY_MCP_TOKEN', 'true')
    instance_app = Flask('instance')
    instance_app.secret_key = 'instance'
    instance_app.add_url_rule('/', 'index', lambda: 'ok')
    monkeypatch.setattr(instance_auth, 'app', instance_app)
    instance_auth.register_auth_routes()
    instance_app.register_blueprint(jobs.blueprint)
    downstream = instance_app.test_client()

    launcher_db = str(tmp_path / 'launcher.db')
    monkeypatch.setattr(database, 'DB_PATH', launcher_db)
    monkeypatch.setattr(auth, 'DB_PATH', launcher_db)
    monkeypatch.setenv('HOME_STORAGE_DIR', str(tmp_path))
    database.init_db()
    with sqlite3.connect(launcher_db) as conn:
        conn.execute("INSERT INTO users (id,username,password_hash,created_at) VALUES (1,'owner','x','now')")
        conn.execute("""INSERT INTO instances (id,name,owner_id,status,namespace,workload_namespace,
                     deployment_name,pvc_name,service_name,created_at) VALUES
                     (7,'test',1,'running','management','work','test','pvc','test-ui','now')""")
    monkeypatch.setattr(manager, '_instance_token', lambda instance, scope='token': 'instance-key')
    def forward(self, method, url, **kwargs):
        from urllib.parse import urlsplit
        path = urlsplit(url).path
        reply = downstream.open(path, method=method, data=kwargs.get('data'), headers=kwargs['headers'])
        response = requests.Response()
        response.status_code = reply.status_code
        response.headers['Content-Type'] = reply.headers.get('Content-Type', '')
        response._content = reply.get_data()
        return response
    monkeypatch.setattr(requests.Session, 'request', forward)
    launcher = create_app()
    launcher.config['TESTING'] = True
    client = launcher.test_client()
    with client.session_transaction() as session:
        session.update(user_id=1, username='owner', is_admin=False, session_epoch=0)
    assert client.post('/api/instances/7/benchmark-jobs/validate', json=document, headers={'Origin': 'http://localhost'}).json['accepted']
    assert client.post('/api/instances/7/benchmark-jobs', json=document, headers={'Origin': 'http://localhost'}).status_code == 201
    assert client.get('/api/instances/7/benchmark-jobs/benchmark-123').json['document'] == document
    assert client.post('/api/instances/7/benchmark-jobs/benchmark-123/start', json={}, headers={'Origin': 'http://localhost'}).status_code == 409
    assert client.delete('/api/instances/7/benchmark-jobs/benchmark-123', headers={'Origin': 'http://localhost'}).status_code == 200
