"""Capacity admission uses per-node device-plugin and DRA allocations."""

import json
from types import SimpleNamespace

import pytest

from core.gpu_availability import GPUAvailabilityError, fits_gpu_groups, gpu_groups, scan_gpu_availability, wait_for_gpu_capacity


def node(name, count=8):
    return {'metadata': {'name': name}, 'status': {'allocatable': {'nvidia.com/gpu': str(count)},
            'conditions': [{'type': 'Ready', 'status': 'True'}]}}


def pod(name, node_name, count, phase='Running', uid=None):
    return {'metadata': {'name': name, 'namespace': 'other', 'uid': uid or name},
            'spec': {'nodeName': node_name, 'containers': [{'resources': {'requests': {'nvidia.com/gpu': str(count)}}}]},
            'status': {'phase': phase}}


def claim(node_name, count, uid='other'):
    return {'metadata': {'name': 'claim'}, 'status': {'reservedFor': [{'resource': 'pods', 'uid': uid}],
            'allocation': {'devices': {'results': [{'driver': 'composite.dra.io', 'pool': node_name + '-gpu-nic-pair',
                                                     'device': f'gpu-{i}'} for i in range(count)]}}}}


def kubectl(data, failed=None):
    def run(args, **kwargs):
        resource = args[1]
        if resource == failed:
            return SimpleNamespace(returncode=1, stderr='forbidden', stdout='')
        return SimpleNamespace(returncode=0, stderr='', stdout=json.dumps({'items': data.get(resource, [])}))
    return SimpleNamespace(run=run)


def test_node_capacity_accounts_for_pending_and_running_other_workloads():
    data = {'nodes': [node('a'), node('b')],
            'pods': [pod('running', 'a', 5), pod('pending', 'a', 1, 'Pending'), pod('done', 'b', 8, 'Succeeded')]}
    assert scan_gpu_availability(kubectl(data)) == {'a': 2, 'b': 8}
    assert not fits_gpu_groups([2, 6], [8])
    assert fits_gpu_groups([2, 8], [8])


def test_dra_claim_counts_once_and_never_assumes_overlap_is_free():
    slices = [{'spec': {'nodeName': 'a', 'driver': 'composite.dra.io', 'pool': {'name': 'a-gpu-nic-pair'}}}]
    data = {'nodes': [node('a')], 'resourceslices': slices, 'resourceclaims': [claim('a', 4)]}
    assert scan_gpu_availability(kubectl(data)) == {'a': 4}
    data['pods'] = [pod('device-plugin', 'a', 1)]
    with pytest.raises(GPUAvailabilityError, match='both DRA and device-plugin'):
        scan_gpu_availability(kubectl(data))


def test_unknown_allocation_is_not_treated_as_free():
    data = {'nodes': [node('a')], 'resourceclaims': [claim('unknown', 1)]}
    with pytest.raises(GPUAvailabilityError, match='could not be mapped'):
        scan_gpu_availability(kubectl(data))
    with pytest.raises(GPUAvailabilityError, match='pods'):
        scan_gpu_availability(kubectl(data, failed='pods'))


def test_wait_resamples_until_selected_node_has_capacity_and_can_stop(monkeypatch):
    snapshots = iter([{'a': 2, 'b': 8}, {'a': 8, 'b': 8}])
    monkeypatch.setattr('core.gpu_availability.scan_gpu_availability', lambda *a: next(snapshots))
    cfg = SimpleNamespace(architecture='aggregated', tensor_parallelism=8, replicas=1,
                          selected_nodes=['a'], deploy_selector_id='test', namespace='ns')
    logs, sleeps = [], []
    assert wait_for_gpu_capacity(None, cfg, 10, log_callback=logs.append, sleep=sleeps.append)
    assert sleeps == [5, 5]
    assert 'currently in use' in logs[0]
    assert 'available' in logs[-1]
    monkeypatch.setattr('core.gpu_availability.scan_gpu_availability', lambda *a: {'a': 0})
    stopped = iter([False, False, True])
    assert not wait_for_gpu_capacity(None, cfg, 30, stop_check=lambda: next(stopped), sleep=lambda _: None)


def test_gpu_groups_support_disaggregated_and_multinode():
    cfg = SimpleNamespace(architecture='pd', tensor_parallelism=4, prefill_replicas=1,
                          decode_replicas=2, prefill_tp=16, decode_tp=4,
                          prefill_lws_size=2, decode_lws_size=1, gpus_per_pod=8)
    assert gpu_groups(cfg) == [8, 8, 4, 4]
