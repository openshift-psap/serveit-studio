"""Cluster GPU availability includes device-plugin and allocated DRA GPUs."""

import json
import subprocess

from core.cluster_scan_service import count_gpus_in_use


class Kubectl:
    def __init__(self, pods, claims):
        self.pods = pods
        self.claims = claims

    def run(self, args, check=False, timeout=None):
        response = self.pods if args[1] == 'pods' else self.claims
        if isinstance(response, str):
            return subprocess.CompletedProcess(args, 1, '', response)
        return subprocess.CompletedProcess(args, 0, json.dumps(response), '')


def test_counts_running_device_plugin_requests_and_allocated_dra():
    pods = {'items': [
        {'status': {'phase': 'Running'}, 'spec': {'containers': [{'resources': {'requests': {'nvidia.com/gpu': '2'}}}]}},
        {'status': {'phase': 'Succeeded'}, 'spec': {'containers': [{'resources': {'requests': {'nvidia.com/gpu': '8'}}}]}},
    ]}
    claims = {'items': [{'status': {'allocation': {'devices': {'results': [
        {'driver': 'gpu.nvidia.com'}, {'driver': 'gpu.nvidia.com'}, {'driver': 'nic.example.com'},
    ]}}}}]}
    assert count_gpus_in_use(Kubectl(pods, claims)) == 4


def test_failed_allocation_lookup_is_unknown():
    assert count_gpus_in_use(Kubectl('Forbidden', {'items': []})) is None
    assert count_gpus_in_use(Kubectl({'items': []}, 'Forbidden')) is None


def test_cluster_without_dra_resource_type():
    assert count_gpus_in_use(Kubectl({'items': []}, "the server doesn't have a resource type 'resourceclaim'")) == 0


def test_composite_gpu_claim_counts_once_with_shadow_claims():
    claims = {'items': [
        {'metadata': {}, 'status': {'allocation': {'devices': {'results': [
            {'driver': 'composite.dra.io', 'device': 'gpu-0--pci-1', 'pool': 'gpu-nic-pair'}]}}}},
        {'metadata': {'labels': {'composite-claim-uid': 'parent'}}, 'status': {'allocation': {'devices': {'results': [
            {'driver': 'gpu.nvidia.com', 'device': 'gpu-0'}]}}}},
        {'metadata': {'labels': {'composite-claim-uid': 'parent'}}, 'status': {'allocation': {'devices': {'results': [
            {'driver': 'dra.net', 'device': 'nic-0'}]}}}},
    ]}
    assert count_gpus_in_use(Kubectl({'items': []}, claims)) == 1
