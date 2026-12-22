"""Tests for the serveit.recipe-request v1 validator and feasibility gate."""

import pytest

from core.recipe_request import (
    CONTRACT, VERSION, RequestError,
    load_request, parse_request, check_feasibility, scan_summary,
    reserved_namespace,
)


def _doc(**overrides):
    doc = {
        'contract': CONTRACT,
        'version': VERSION,
        'request_id': 'req-abc123',
        'target': {'cluster': 12, 'namespace': 'serveit'},
        'run': {'mode': 'single_test', 'objective': 'ttft', 'max_gpus': 8,
                'cleanup': True, 'dry_run': True},
        'requires': {'min_gpus': 8, 'gpu_memory_gb': 40, 'network': ['rdma']},
        'recipe': {'model': 'zai-org/GLM-5.3', 'goal': 'pd_only',
                   'isl': 4096, 'osl': 512, 'num_users': 16},
    }
    doc.update(overrides)
    return doc


def _resources(**over):
    res = {
        'total_gpus': 16, 'gpu_node_count': 2, 'node_count': 2,
        'max_gpus_per_node': 8, 'min_gpus_per_node': 8,
        'total_gpu_memory_gb': 1280, 'gpu_memory_per_gpu_mb': 81920,
        'total_cpu_cores': 192, 'total_memory_gb': 2048,
        'has_rdma': True, 'gpu_model': 'H100-80GB-HBM3', 'gpu_vendor': 'NVIDIA',
    }
    res.update(over)
    return res


class _Res:
    """Dataclass-like stand-in for ClusterResources."""
    def __init__(self, **kw):
        self.__dict__.update(kw)


def test_valid_document_parses():
    req = parse_request(_doc())
    assert req.mode == 'single_test'
    assert req.namespace == 'serveit'
    assert req.dry_run is True
    assert req.wizard['model'] == 'zai-org/GLM-5.3'
    assert req.request_id == 'req-abc123'


def test_request_id_generated_when_missing():
    doc = _doc()
    del doc['request_id']
    req = parse_request(doc)
    assert req.request_id and isinstance(req.request_id, str)


def test_contract_and_version_enforced():
    with pytest.raises(RequestError) as exc:
        parse_request(_doc(contract='serveit.benchmark-job'))
    assert exc.value.code == 'contract_mismatch'
    with pytest.raises(RequestError) as exc:
        parse_request(_doc(version=2))
    assert exc.value.code == 'version_mismatch'


def test_unknown_top_level_key_rejected():
    with pytest.raises(RequestError) as exc:
        parse_request(_doc(cluster_resources={'x': 1}))
    assert exc.value.code == 'unknown_key'


def test_target_at_most_one_binding():
    # neither binding = local/self cluster with default auth — allowed
    req = parse_request(_doc(target={'namespace': 'serveit'}))
    assert req.target.get('cluster') is None and req.target.get('kubeconfig') is None
    # both bindings = ambiguous — refused
    with pytest.raises(RequestError):
        parse_request(_doc(target={'cluster': 12, 'kubeconfig': '/tmp/kc',
                                   'namespace': 'serveit'}))


def test_inline_kubeconfig_rejected_everywhere():
    inline = 'apiVersion: v1\nclusters:\n- cluster: {}\n'
    with pytest.raises(RequestError) as exc:
        parse_request(_doc(target={'kubeconfig': inline, 'namespace': 'serveit'}))
    assert exc.value.code == 'credential_in_request'
    with pytest.raises(RequestError) as exc:
        parse_request(_doc(recipe={'model': 'm/m', 'client-key-data': 'c2VjcmV0'}))
    assert exc.value.code == 'credential_in_request'
    with pytest.raises(RequestError) as exc:
        parse_request(_doc(recipe={'model': 'm/m', 'epp_config': {'tls': {'secret': 'x'}}}))
    assert exc.value.code == 'credential_in_request'


def test_kubeconfig_path_accepted():
    req = parse_request(_doc(target={'kubeconfig': '/etc/serveit/target.kubeconfig'}))
    assert req.target['kubeconfig'] == '/etc/serveit/target.kubeconfig'


def test_reserved_namespaces_rejected():
    for ns in ('default', 'kube-system', 'openshift-config', 'monitoring'):
        with pytest.raises(RequestError) as exc:
            parse_request(_doc(target={'cluster': 1, 'namespace': ns}))
        assert exc.value.code == 'reserved_namespace'
    assert reserved_namespace('openshift-monitoring')
    assert not reserved_namespace('serveit-work')


def test_namespace_defaults_to_serveit():
    req = parse_request(_doc(target={'cluster': 1}))
    assert req.namespace == 'serveit'


def test_requires_validation():
    with pytest.raises(RequestError):
        parse_request(_doc(requires={'min_gpus': 'eight'}))
    with pytest.raises(RequestError):
        parse_request(_doc(requires={'network': ['ib']}))
    with pytest.raises(RequestError):
        parse_request(_doc(requires={'bogus': 1}))
    req = parse_request(_doc(requires={'min_gpus': 4, 'gpu_model': 'H100'}))
    assert req.requires['min_gpus'] == 4


def test_recipe_model_required_and_normalized():
    with pytest.raises(RequestError) as exc:
        parse_request(_doc(recipe={'goal': 'pd_only'}))
    assert exc.value.code == 'invalid_recipe'
    req = parse_request(_doc(recipe={'model_name': 'm/x', 'objective': 'ttft'}))
    assert req.wizard['model'] == 'm/x'
    assert req.wizard['goal'] == 'ttft'


def test_mode_required_and_validated():
    with pytest.raises(RequestError):
        parse_request(_doc(run={'objective': 'ttft'}))
    with pytest.raises(RequestError):
        parse_request(_doc(run={'mode': 'full_sweep'}))
    req = parse_request(_doc(run={'mode': 'optimization'}))
    assert req.mode == 'optimization'


def test_yaml_roundtrip():
    import yaml
    doc = _doc()
    req = load_request(yaml.safe_dump(doc))
    assert req.mode == 'single_test'
    with pytest.raises(RequestError):
        load_request('{{{not yaml')


def test_feasibility_ok():
    req = parse_request(_doc())
    blockers = check_feasibility(req, _resources())
    assert blockers == []


def test_feasibility_no_gpus():
    req = parse_request(_doc())
    blockers = check_feasibility(req, _resources(total_gpus=0, gpu_node_count=0))
    assert any(b.code == 'no_gpus' for b in blockers)


def test_feasibility_insufficient_gpus_and_budget():
    req = parse_request(_doc())
    blockers = check_feasibility(req, _resources(total_gpus=4, gpu_node_count=1))
    assert any(b.code == 'insufficient_gpus' for b in blockers)
    blockers = check_feasibility(req, _resources())
    assert all(b.code != 'insufficient_gpus' for b in blockers)


def test_feasibility_max_gpus_exceeds_cluster():
    doc = _doc(run={'mode': 'optimization', 'max_gpus': 64})
    req = parse_request(doc)
    blockers = check_feasibility(req, _resources())
    assert any(b.code == 'max_gpus_exceeds_cluster' for b in blockers)


def test_feasibility_vram_and_model():
    req = parse_request(_doc(requires={'gpu_memory_gb': 200}))
    blockers = check_feasibility(req, _resources())
    assert any(b.code == 'gpu_memory_insufficient' for b in blockers)
    req = parse_request(_doc(requires={'gpu_model': 'B200'}))
    blockers = check_feasibility(req, _resources())
    assert any(b.code == 'gpu_model_mismatch' for b in blockers)
    req = parse_request(_doc(requires={'gpu_model': 'H100'}))
    blockers = check_feasibility(req, _resources())
    assert not any(b.code == 'gpu_model_mismatch' for b in blockers)


def test_feasibility_rdma_required():
    req = parse_request(_doc(requires={'network': ['rdma']}))
    blockers = check_feasibility(req, _resources(has_rdma=False))
    assert any(b.code == 'rdma_required' for b in blockers)
    # PD/EP goals require RDMA even without an explicit requirement
    req = parse_request(_doc(requires=None, recipe={'model': 'm/m', 'goal': 'pd_only'}))
    blockers = check_feasibility(req, _resources(has_rdma=False))
    assert any(b.code == 'rdma_required' for b in blockers)
    req = parse_request(_doc(requires=None, recipe={'model': 'm/m', 'goal': 'aggregated_only'}))
    blockers = check_feasibility(req, _resources(has_rdma=False))
    assert not any(b.code == 'rdma_required' for b in blockers)


def test_feasibility_accepts_cluster_scan_document():
    req = parse_request(_doc())
    doc = {
        'contract': 'serveit.cluster-scan', 'version': 1,
        'totals': {'total_gpus': 16, 'gpu_memory_per_gpu_mb': 81920, 'gpu_node_count': 2},
        'gpu': {'model': 'H100-80GB-HBM3'},
        'rdma': {'has_rdma': True},
        'gpus_available': 12,
    }
    blockers = check_feasibility(req, doc)
    assert blockers == []


def test_scan_summary_dataclass_like():
    res = _Res(total_gpus=16, gpu_node_count=2, gpu_memory_per_gpu_mb=81920,
               gpu_model='H100', has_rdma=True)
    summary = scan_summary(res)
    assert summary['total_gpus'] == 16
    assert summary['has_rdma'] is True
