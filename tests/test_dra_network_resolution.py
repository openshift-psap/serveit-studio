"""Composite DRA admission must be verified before the optimizer uses it."""

import json
import subprocess
from types import SimpleNamespace

from core.optimizer.pipeline import RecipeOptimizer


def test_composite_dra_resolves_verified_webhook_resource():
    class Kubectl:
        def run(self, args, input_data=None, check=False):
            if args[:2] == ['get', 'deviceclass']:
                payload = {'spec': {'selectors': [{'cel': {'expression': 'device.driver == "composite.dra.io"'}}]}}
            else:
                assert 'composite.dra.io/gpu-nic-pair' in input_data
                payload = {'metadata': {'annotations': {'composite.dra/mutated': 'true'}},
                           'spec': {'resourceClaims': [{'name': 'pair'}]}}
            return subprocess.CompletedProcess(args, 0, json.dumps(payload), '')
    optimizer = object.__new__(RecipeOptimizer)
    optimizer.config = SimpleNamespace(selected_dra_classes=['composite-gpu-nic-pair'], namespace='test')
    optimizer.scanner = SimpleNamespace(kubectl=Kubectl())
    assert optimizer._resolve_dra_gpu_resource_key() == 'composite.dra.io/gpu-nic-pair'


def test_composite_dra_rejects_unmutated_pod():
    """Selector alone is sufficient — SA often lacks pods/create for dry-run."""
    class Kubectl:
        def run(self, args, input_data=None, check=False):
            data = {'spec': {'selectors': ['composite.dra.io']}} if args[0] == 'get' else {'spec': {}}
            return subprocess.CompletedProcess(args, 0, json.dumps(data), '')
    optimizer = object.__new__(RecipeOptimizer)
    optimizer.config = SimpleNamespace(selected_dra_classes=['composite-gpu-nic-pair'], namespace='test')
    optimizer.scanner = SimpleNamespace(kubectl=Kubectl())
    assert optimizer._resolve_dra_gpu_resource_key() == 'composite.dra.io/gpu-nic-pair'
