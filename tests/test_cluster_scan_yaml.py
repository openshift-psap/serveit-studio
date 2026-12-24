"""Tests for the serveit.cluster-scan v1 YAML document."""

import yaml

from core.cluster_scan_yaml import (
    SCAN_CONTRACT, SCAN_VERSION, build_cluster_scan_document,
    cluster_scan_yaml, cluster_scan_json,
)
from core.system_scanner import (
    ClusterResources, NodeResources, NetworkInterface, StorageClassInfo,
)
from core.cloud_constraints import CloudProvider


def _nic(name='mlx5_0', speed=200.0):
    return NetworkInterface(name=name, type='roce', vendor='mellanox',
                            model='ConnectX-7', count=1, pool_size=8,
                            speed_gbps=speed)


def _node(name, gpus=8, gpu_model='H100-80GB-HBM3', vram_mb=81920):
    return NodeResources(
        name=name, gpus=gpus, gpu_type='nvidia.com/gpu', gpu_vendor='NVIDIA',
        gpu_model=gpu_model, gpu_memory_mb=gpus * vram_mb,
        cpu_cores=96, cpu_model='AMD EPYC', memory_gb=1024,
        has_rdma=True, rdma_devices=['mlx5_0'],
        network_interfaces=[_nic()],
        labels={'topology.kubernetes.io/zone': 'a'},
        status='Ready', numa_nodes=2, gpu_memory_source='nvidia-label',
    )


def _sc(name='fast-nvme'):
    return StorageClassInfo(
        name=name, provisioner='kubernetes.io/no-provisioner',
        reclaim_policy='Delete', volume_binding_mode='WaitForFirstConsumer',
        allow_volume_expansion=False, is_local=True, gpu_nodes_covered=2,
        access_mode='ReadWriteOnce', local_path='/var/hpvolumes/local-nvme')


def _resources():
    nodes = [_node('gpu-001'), _node('gpu-002')]
    return ClusterResources(
        total_gpus=16, gpus_per_node={'gpu-001': 8, 'gpu-002': 8},
        max_gpus_per_node=8, min_gpus_per_node=8,
        total_gpu_memory_gb=16 * 80, gpu_memory_per_gpu_mb=81920,
        total_cpu_cores=192, total_memory_gb=2048,
        node_count=2, gpu_node_count=2,
        has_rdma=True, rdma_capable_nodes=2,
        gpu_type='nvidia.com/gpu', gpu_vendor='NVIDIA', gpu_model='H100-80GB-HBM3',
        total_network_interfaces=2,
        network_interfaces_by_type={'roce': 2},
        network_interfaces_by_vendor={'mellanox': 2},
        storage_classes=[_sc()],
        nodes=nodes,
        cloud_provider=CloudProvider.COREWEAVE,
        cpu_model='AMD EPYC', host_model='CoreWeave HGX',
        nic_models=['ConnectX-7'], nic_speeds={'mlx5_0': 200.0},
    )


def test_document_has_contract_and_version():
    doc = build_cluster_scan_document(_resources(), target={'cluster': 'prod', 'namespace': 'serveit'})
    assert doc['contract'] == SCAN_CONTRACT
    assert doc['version'] == SCAN_VERSION
    assert doc['target']['cluster'] == 'prod'
    assert doc['provider']['cloud'] == 'coreweave'


def test_document_roundtrip_yaml():
    text = cluster_scan_yaml(_resources(), target={'cluster': 'prod', 'namespace': 'serveit'})
    doc = yaml.safe_load(text)
    assert doc['contract'] == SCAN_CONTRACT
    assert doc['totals']['total_gpus'] == 16
    assert doc['gpu']['tp_options'] == [1, 2, 4, 8]
    assert doc['gpu']['multi_node_tp_options'] == [16]
    assert len(doc['nodes']) == 2
    assert doc['nodes'][0]['network_interfaces'][0]['speed_gbps'] == 200.0
    assert doc['storage_classes'][0]['name'] == 'fast-nvme'
    assert doc['storage_classes'][0]['is_local'] is True
    assert doc['pvcs']['namespace'] == 'serveit'
    assert doc['pvcs']['total'] == 0
    assert doc['rdma']['network_interfaces_by_type'] == {'roce': 2}
    assert doc['provider']['cloud'] == 'coreweave'


def test_flat_and_nested_envelope_shapes_both_work():
    env_flat = {'gpus_in_use': 4, 'gpus_available': 12, 'gpu_warning': 'w'}
    doc = build_cluster_scan_document(_resources(), envelope=env_flat,
                                      target={'cluster': 'prod', 'namespace': 'serveit'})
    assert doc['gpus_in_use'] == 4
    assert doc['gpus_available'] == 12
    assert doc['gpu_warning'] == 'w'
    env_nested = {'summary': {'gpus_in_use': 4, 'gpus_available': 12, 'gpu_warning': 'w'}}
    doc2 = build_cluster_scan_document(_resources(), envelope=env_nested,
                                       target={'cluster': 'prod', 'namespace': 'serveit'})
    assert doc2['gpus_in_use'] == 4
    assert doc2['gpus_available'] == 12
    assert doc2['gpu_warning'] == 'w'


def test_pvcs_from_resources():
    resources = _resources()
    resources.persistent_volume_claims = {
        'namespace': 'serveit', 'total': 1, 'by_phase': {'Bound': 1},
        'by_storage_class': {'local': 1}, 'total_capacity_gib': 256,
        'items': [{'name': 'model-cache', 'phase': 'Bound', 'capacity': '256Gi',
                   'capacity_gib': 256, 'storage_class': 'local',
                   'volume': 'pvc-abc', 'access_modes': ['ReadWriteMany']}],
    }
    doc = build_cluster_scan_document(resources,
                                      target={'cluster': 'prod', 'namespace': 'serveit'})
    assert doc['pvcs']['total'] == 1
    assert doc['pvcs']['total_capacity_gib'] == 256
    assert doc['pvcs']['items'][0]['name'] == 'model-cache'


def test_document_json_roundtrip():
    text = cluster_scan_json(_resources())
    import json
    doc = json.loads(text)
    assert doc['contract'] == SCAN_CONTRACT


def test_envelope_merges_gpus_in_use_and_versions():
    envelope = {
        'summary': {'gpus_in_use': 4, 'gpus_available': 12,
                    'gpu_warning': 'GPU operator reports 0 GPUs'},
        'infra_versions': {'ocp': '4.18.0', 'gpu_operator': '24.6.0'},
        'infra_warnings': ['Istio CRDs not found'],
        'scan_warning': 'partial inventory',
    }
    doc = build_cluster_scan_document(_resources(), envelope=envelope)
    assert doc['gpus_in_use'] == 4
    assert doc['gpus_available'] == 12
    assert doc['infra_versions']['ocp'] == '4.18.0'
    assert doc['infra_warnings'] == ['Istio CRDs not found']
    assert doc['gpu_warning'] == 'GPU operator reports 0 GPUs'
    assert doc['scan_warning'] == 'partial inventory'


def test_envelope_optional():
    doc = build_cluster_scan_document(_resources())
    assert doc['gpus_in_use'] is None
    assert 'infra_versions' not in doc
    assert 'infra_warnings' not in doc


def test_enum_never_leaks_into_yaml():
    text = cluster_scan_yaml(_resources())
    assert 'CloudProvider' not in text
    doc = yaml.safe_load(text)
    assert isinstance(doc['provider']['cloud'], str)


def test_yaml_is_parseable_by_validator_shape():
    """The emitted document must round-trip through a strict schema pass."""
    doc = yaml.safe_load(cluster_scan_yaml(_resources(),
                                           target={'cluster': 'prod', 'namespace': 'serveit'}))
    for key in ('contract', 'version', 'scanned_at', 'target', 'provider',
                'totals', 'rdma', 'gpu', 'fabric', 'storage_classes', 'nodes'):
        assert key in doc, key
    for key in ('total_gpus', 'gpu_node_count', 'node_count', 'max_gpus_per_node',
                'total_cpu_cores', 'total_memory_gb', 'gpu_memory_per_gpu_mb'):
        assert isinstance(doc['totals'][key], int), key
    assert doc['gpu']['max_tp'] == doc['totals']['max_gpus_per_node']


def test_gpu_catalog_matches_and_rejects():
    from core.gpu_catalog import match_gpu
    assert match_gpu('NVIDIA H200').id == 'h200_sxm'
    assert match_gpu('NVIDIA-H200-SXM').id == 'h200_sxm'
    assert match_gpu('NVIDIA H100 80GB HBM3').id == 'h100_sxm'
    assert match_gpu('NVIDIA A100-SXM4-80GB').id == 'a100_sxm'
    assert match_gpu('NVIDIA L40S').id == 'l40s'
    assert match_gpu('NVIDIA B200').id == 'b200_sxm'
    assert match_gpu('NVIDIA RTX PRO 6000 Blackwell Server Edition').id == 'rtx_pro_6000_server'
    assert match_gpu('AMD Instinct MI300X').id == 'mi300x'
    assert match_gpu('NVIDIA H100 NVL').id == 'h100_nvl'
    assert match_gpu('NVIDIA H100') is None        # SKU-precise: no false SXM match
    assert match_gpu('Some Random GPU') is None
    assert match_gpu('') is None


def test_catalog_vram_is_derived_not_hand_typed():
    """aisim vram_mb must equal memory_bytes // 2**20 for every catalog entry."""
    from core.gpu_catalog import _SKUS
    for sku in _SKUS:
        assert sku.vram_mb == sku.memory_bytes // 2**20, sku.id
