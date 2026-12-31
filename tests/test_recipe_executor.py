"""Tests for the recipe-request executor mapping and dry-run path."""


import core.recipe_executor as executor
from core.recipe_request import load_request
from core.system_scanner import ClusterResources, NodeResources, StorageClassInfo
from core.cloud_constraints import CloudProvider


def _resources():
    nodes = [
        NodeResources(
            name='gpu-001', gpus=8, gpu_type='nvidia.com/gpu', gpu_vendor='NVIDIA',
            gpu_model='H100-80GB-HBM3', gpu_memory_mb=8 * 81920,
            cpu_cores=96, cpu_model='AMD EPYC', memory_gb=1024,
            has_rdma=True, rdma_devices=['mlx5_0'], network_interfaces=[],
            labels={}, status='Ready', gpu_memory_source='nvidia-label'),
    ]
    return ClusterResources(
        total_gpus=16, gpus_per_node={'gpu-001': 8, 'gpu-002': 8},
        max_gpus_per_node=8, min_gpus_per_node=8,
        total_gpu_memory_gb=1280, gpu_memory_per_gpu_mb=81920,
        total_cpu_cores=192, total_memory_gb=2048,
        node_count=2, gpu_node_count=2,
        has_rdma=True, rdma_capable_nodes=2,
        gpu_type='nvidia.com/gpu', gpu_vendor='NVIDIA', gpu_model='H100-80GB-HBM3',
        total_network_interfaces=2, network_interfaces_by_type={'roce': 2},
        network_interfaces_by_vendor={'mellanox': 2},
        storage_classes=[StorageClassInfo(name='sc', provisioner='p',
                                          reclaim_policy='Delete',
                                          volume_binding_mode='WaitForFirstConsumer',
                                          allow_volume_expansion=True)],
        nodes=nodes, cloud_provider=CloudProvider.COREWEAVE)


def _doc(mode='single_test', **run_extra):
    run = {'mode': mode, 'dry_run': True, 'max_gpus': 8}
    run.update(run_extra)
    return {
        'contract': 'serveit.recipe-request', 'version': 1, 'request_id': 'req-test-1',
        'target': {'cluster': 12},
        'run': run,
        'recipe': {'model': 'zai-org/GLM-5.3', 'goal': 'pd_only', 'isl': 4096, 'osl': 512,
                   'num_users': 32, 'single_test_architecture': 'pd',
                   'single_test_prefill_tp': 4, 'single_test_decode_tp': 8,
                   'single_test_prefill_pods': 1, 'single_test_decode_pods': 2},
    }


def test_build_optimizer_config_single_test(monkeypatch):
    monkeypatch.setenv('TARGET_NAMESPACE', 'serveit')
    req = load_request(_doc())
    cfg = executor.build_optimizer_config(req, tp_options=[1, 2, 4, 8])
    assert cfg.objective == 'single_test'
    assert cfg.model_name == 'zai-org/GLM-5.3'
    assert cfg.namespace == 'serveit'
    assert cfg.qps == 32
    assert cfg.total_gpus == 8
    assert cfg.single_test_architecture == 'pd'
    assert cfg.single_test_prefill_tp == 4 and cfg.single_test_decode_tp == 8
    assert cfg.single_test_prefill_pods == 1 and cfg.single_test_decode_pods == 2
    assert cfg.tp_options == [1, 2, 4, 8]


def test_build_optimizer_config_optimization_mode():
    req = load_request(_doc(mode='optimization'))
    cfg = executor.build_optimizer_config(req, tp_options=[1, 2, 4, 8])
    assert cfg.objective == 'pd_only'
    assert cfg.isl == 4096 and cfg.osl == 512


def test_constant_rate_uses_qps():
    doc = _doc()
    doc['recipe']['rate_type'] = 'constant'
    doc['recipe']['qps'] = '12'
    req = load_request(doc)
    cfg = executor.build_optimizer_config(req)
    assert cfg.qps == 12 and cfg.rate_type == 'constant'


def test_engine_block_node_nfs_pvcs_rejected_without_pvc_name():
    import pytest
    from core.recipe_request import RequestError
    doc = _doc()
    doc['recipe']['engine'] = {'node_nfs_pvcs': [{'suffix': 'x'}]}
    with pytest.raises(RequestError) as excinfo:
        load_request(doc)
    assert 'node_nfs_pvcs' in str(excinfo.value)


def test_engine_block_warmup_applied():
    doc = _doc()
    doc['recipe']['engine'] = {'warmup_enabled': False, 'warmup_duration_s': 45}
    req = load_request(doc)
    cfg = executor.build_optimizer_config(req)
    assert cfg.warmup_enabled is False
    assert cfg.warmup_duration_s == 45
    assert not [w for w in req.warnings if 'warmup' in w]


def test_top_level_warmup_keys_applied():
    doc = _doc()
    doc['recipe']['warmup_enabled'] = False
    doc['recipe']['warmup_duration_s'] = 0
    req = load_request(doc)
    cfg = executor.build_optimizer_config(req)
    assert cfg.warmup_enabled is False
    assert cfg.warmup_duration_s == 0


def test_engine_block_per_node_storage_applied():
    doc = _doc()
    doc['recipe']['engine'] = {
        'per_node_storage': True,
        'node_nfs_pvcs': [{'suffix': '66lrw', 'pvc_name': 'model-cache-66lrw'},
                          {'suffix': 'k6qsd', 'pvc_name': 'model-cache-k6qsd'}],
    }
    req = load_request(doc)
    cfg = executor.build_optimizer_config(req)
    assert cfg.per_node_storage is True
    assert cfg.node_nfs_pvcs == [{'suffix': '66lrw', 'pvc_name': 'model-cache-66lrw'},
                                 {'suffix': 'k6qsd', 'pvc_name': 'model-cache-k6qsd'}]
    assert not [w for w in req.warnings if 'per_node_storage' in w or 'node_nfs_pvcs' in w]


def test_advanced_vllm_headroom_applied():
    doc = _doc()
    doc['recipe']['advanced_vllm'] = {
        'headroom': {'mode': 'custom', 'value': 1.75},
        'memory-reserve-pct': {'mode': 'custom', 'value': 0.2},
    }
    req = load_request(doc)
    cfg = executor.build_optimizer_config(req)
    assert cfg.headroom == 1.75
    assert cfg.memory_reserve_pct == 0.2


def test_dry_run_reports_feasibility(monkeypatch):
    monkeypatch.setattr(executor, 'scan_target', lambda target, kubeconfig=None: (_resources(), None))
    req = load_request(_doc())
    report = executor.execute_recipe_request(req, db_path='/nonexistent/test.db')
    assert report['status'] == 'ok'
    assert report['dry_run'] is True
    assert report['blockers'] == []
    assert report['hardware']['total_gpus'] == 16


def test_dry_run_reports_blockers(monkeypatch):
    monkeypatch.setattr(executor, 'scan_target',
                        lambda target, kubeconfig=None: (_resources(), 'scan blew up'))
    req = load_request(_doc())
    report = executor.execute_recipe_request(req, db_path='/nonexistent/test.db')
    assert report['status'] == 'failed'
    assert report['stage'] == 'scan'


def test_dry_run_scan_failure(monkeypatch):
    monkeypatch.setattr(executor, 'scan_target',
                        lambda target, kubeconfig=None: (None, 'permission denied'))
    req = load_request(_doc())
    report = executor.execute_recipe_request(req, db_path='/nonexistent/test.db')
    assert report['status'] == 'failed'
    assert 'permission denied' in report['error']


def test_execute_blocked_before_run_row(monkeypatch, tmp_path):
    """A blocked request must not create a run row or touch a database."""
    resources = _resources()
    resources.has_rdma = False  # pd_only requires RDMA
    monkeypatch.setattr(executor, 'scan_target', lambda target, kubeconfig=None: (resources, None))
    req = load_request(_doc('optimization'))
    result = executor.execute_recipe_request(req, db_path=str(tmp_path / 'runs.db'))
    assert result['status'] == 'blocked'
    assert any(b['code'] == 'rdma_required' for b in result['blockers'])
    assert not (tmp_path / 'runs.db').exists()
