"""Scanned hardware must control BLIS without inventing network capacity."""

from types import SimpleNamespace

import pytest
import yaml

from core.blis_cluster import resolve_cluster_profile, resolve_simulation_nodes, validate_gpu_resource_selection
from core.system_scanner import SystemScanner, ClusterResources
from tests.test_blis_latest_compatibility import _config, _runner


def test_selected_node_profile_uses_scanned_resources():
    node = SimpleNamespace(name='gpu1', gpus=8, gpu_model='NVIDIA H200', memory_gb=1762,
                           gpu_memory_mb=8 * 143771, gpu_memory_source='nvidia-label',
                           network_interfaces=[SimpleNamespace(type='RoCE', speed_gbps=200)])
    profile = resolve_cluster_profile(SimpleNamespace(nodes=[node]), ['gpu1'])
    assert profile['hardware'] == 'h200'
    assert profile['gpus_per_node'] == 8
    assert profile['host_memory_gib'] == 1762
    assert profile['fabric'] == 'roce-200g'


def test_partitioned_gpu_is_not_simulated_as_full_gpu():
    node = {'name': 'gpu', 'gpus': 1, 'gpu_model': 'NVIDIA H100 MIG 1g.10gb',
            'gpu_memory_mb': 10240, 'gpu_memory_source': 'nvidia-label'}
    with pytest.raises(ValueError, match='unknown, unsupported'):
        resolve_cluster_profile({'nodes': [node]})
    node['gpu_model'] = 'NVIDIA H100'
    node['labels'] = {'nvidia.com/mig-1g.10gb.count': '7'}
    with pytest.raises(ValueError, match='partitions'):
        resolve_cluster_profile({'nodes': [node]})


def test_unknown_speed_is_not_guessed():
    resources = {'nodes': [{'name': 'gpu', 'gpus': 4, 'gpu_model': 'H100', 'memory_gb': 500,
                            'gpu_memory_mb': 4 * 80000, 'gpu_memory_source': 'nvidia-label',
                            'network_interfaces': [{'type': 'RoCE', 'speed_gbps': 0}]}]}
    profile = resolve_cluster_profile(resources)
    assert profile['fabric'] is None
    assert profile['warnings']
    with pytest.raises(ValueError, match='selected GPU nodes'):
        resolve_cluster_profile(resources, ['missing'])


def test_rdma_fabric_ignores_unrelated_management_network():
    resources = {'nodes': [{'name': 'gpu', 'gpus': 8, 'gpu_model': 'H200', 'memory_gb': 500,
                            'gpu_memory_mb': 8 * 143771, 'gpu_memory_source': 'nvidia-label',
                            'network_interfaces': [{'type': 'RoCE', 'speed_gbps': 200},
                                                   {'type': 'Ethernet', 'speed_gbps': 0}]}]}
    assert resolve_cluster_profile(resources)['fabric'] == 'roce-200g'
    assert resolve_cluster_profile(resources, network_type='eth0')['fabric'] is None


def test_selected_gpu_memory_and_network_drive_profile():
    resources = {'nodes': [
        {'name': 'h200', 'gpus': 8, 'gpu_model': 'H200', 'gpu_memory_mb': 8 * 143771, 'gpu_memory_source': 'nvidia-label',
         'network_interfaces': [{'name': 'roce0', 'type': 'RoCE', 'speed_gbps': 200},
                                {'name': 'eth0', 'type': 'Ethernet', 'speed_gbps': 100}]},
        {'name': 'l40s', 'gpus': 8, 'gpu_model': 'L40S', 'gpu_memory_mb': 8 * 48000, 'gpu_memory_source': 'nvidia-label',
         'network_interfaces': []},
    ]}
    profile = resolve_cluster_profile(resources, ['h200'], network_type='eth0')
    assert profile['gpu_memory_per_gpu_mb'] == 143771
    assert profile['hardware'] == 'h200'
    assert profile['fabric'] == 'ethernet-100gbe'
    assert resolve_cluster_profile(resources, ['h200'], network_type='shared_device',
                                   selected_rdma_resources=['other'])['fabric'] is None
    assert resolve_cluster_profile(resources, ['h200'], network_type='shared_device',
                                   selected_rdma_resources=['roce0'])['fabric'] == 'roce-200g'
    assert resolve_cluster_profile(resources, ['h200'], network_type='sriov_multinic')['fabric'] is None
    resources['nodes'][0]['gpu_memory_source'] = 'estimated'
    with pytest.raises(ValueError, match='estimated or unknown'):
        resolve_cluster_profile(resources, ['h200'])


def test_tp_requirement_uses_selected_vram_not_fleet_average():
    cluster = object.__new__(ClusterResources)
    cluster.gpu_memory_per_gpu_mb = 80 * 1024
    cluster.max_gpus_per_node = 8
    default = cluster.estimate_model_gpu_requirement(100, gpu_memory_utilization=.9)
    selected = cluster.estimate_model_gpu_requirement(100, gpu_memory_utilization=.9,
                                                       gpu_memory_per_gpu_mb=141 * 1024)
    assert default == 2
    assert selected == 1


def test_scenario_requires_known_fabric_for_cross_node(tmp_path):
    runner = _runner(tmp_path)
    config = _config('pd')
    assert runner.generate_scenario(config, 'missing', str(tmp_path), cluster_nodes=2) is None
    path = runner.generate_scenario(config, 'known', str(tmp_path), fabric='roce-200g', host_memory_gib=1762)
    scenario, _ = list(yaml.safe_load_all(open(path)))
    assert scenario['cluster']['fabric'] == 'roce-200g'
    assert scenario['cluster']['host_memory_gib'] == 1762
    assert 'cost-model-fabric' in scenario['coefficients']


def test_selected_nodes_limit_both_pd_and_aggregated_capacity(tmp_path):
    resources = {'nodes': [{'name': 'node-a', 'gpus': 8}, {'name': 'node-b', 'gpus': 8}]}
    assert resolve_simulation_nodes(resources, ['node-a']) == 1
    assert resolve_simulation_nodes(resources, None, 4) == 4  # explicit planning fleet
    with pytest.raises(ValueError, match='exceeds'):
        resolve_simulation_nodes(resources, ['node-a'], 2)
    with pytest.raises(ValueError, match='missing'):
        resolve_simulation_nodes(resources, ['absent'])
    runner = _runner(tmp_path)
    agg = _config('aggregated')
    agg.replicas = 9
    assert runner.generate_scenario(agg, 'too-many', str(tmp_path), cluster_nodes=1) is None
    pd = _config('pd')
    pd.prefill_replicas, pd.decode_replicas = 4, 5
    assert runner.generate_scenario(pd, 'too-many-pd', str(tmp_path), cluster_nodes=1) is None


def test_dra_gpu_class_must_match_verified_composite_inventory():
    resources = {'nodes': [{'name': 'gpu', 'gpus': 8, 'labels': {'nvidia.com/gpu.count': '8',
                                                                   'nvidia.com/mig.strategy': 'single'}}]}
    validate_gpu_resource_selection(resources, ['gpu'], 'dra', 'composite.dra.io/gpu-nic-pair',
                                    ['composite-gpu-nic-pair'])
    with pytest.raises(ValueError, match='cannot verify'):
        validate_gpu_resource_selection(resources, ['gpu'], 'dra', 'other/class', ['other-class'])
    resources['nodes'][0]['labels']['nvidia.com/mig.count'] = '7'
    with pytest.raises(ValueError, match='cannot verify'):
        validate_gpu_resource_selection(resources, ['gpu'], 'dra', 'composite.dra.io/gpu-nic-pair',
                                        ['composite-gpu-nic-pair'])


def test_scan_port_rates_from_running_agents():
    scanner = object.__new__(SystemScanner)
    scanner.namespace = 'gpu'
    scanner.kubectl = SimpleNamespace(
        run_json=lambda args: {'items': [{'metadata': {'name': 'workload', 'namespace': 'gpu',
                                                       'labels': {'app': 'serveit-workload'}},
                                          'spec': {'nodeName': 'node-a'},
                                          'status': {'phase': 'Running'}}]},
        run=lambda *args, **kwargs: SimpleNamespace(returncode=0,
                    stdout='200 Gb/sec (4X HDR)\n200 Gb/sec (4X HDR)\n'))
    rates = scanner._rdma_port_rates()
    assert rates['node-a'][0] == [200.0, 200.0]
