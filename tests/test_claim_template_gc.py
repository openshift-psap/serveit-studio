"""Composite DRA webhook claim templates must be collected by name.

The webhook names per-pod claim templates '<pod-name>-composite-gpu-nic-pair'
and reuses an existing template with the same name instead of minting a fresh
one — a stale template left by an earlier deployment (e.g. 1 GPU pair vs TP=4)
is silently inherited by the next deployment with the same pod names, and the
engines crash at startup (run 505). The templates carry only
'app.kubernetes.io/managed-by=composite-dra-webhook' — never our test-id
labels — so label-based cleanup never collected them.
"""

import json
from types import SimpleNamespace

from core.deployment_manager import DeploymentManager


def _manager(items, run_calls):
    mgr = object.__new__(DeploymentManager)
    mgr.namespace = 'ns'

    def fake_run(cmd, check=False, timeout=None, input_data=None):
        run_calls.append(list(cmd))
        if cmd[:2] == ['get', 'resourceclaimtemplate']:
            return SimpleNamespace(returncode=0, stdout=json.dumps({'items': items}), stderr='')
        return SimpleNamespace(returncode=0, stdout='deleted', stderr='')

    mgr.kubectl = SimpleNamespace(run=fake_run)
    return mgr


def _tmpl(name, managed_by='composite-dra-webhook'):
    labels = {'app.kubernetes.io/managed-by': managed_by} if managed_by else {}
    return {'metadata': {'name': name, 'labels': labels}}


def test_prefix_scoped_delete_collects_only_matching_webhook_templates():
    items = [
        _tmpl('step11-epp-pd-weighted-max-prefill-0-composite-gpu-nic-pair'),  # stale, ours
        _tmpl('step11-epp-pd-weighted-max-decode-1-composite-gpu-nic-pair'),   # stale, ours
        _tmpl('step11-epp-pd-weighted-max-prefill-9-composite-gpu-nic-pair',
              managed_by='someone-else'),                                     # not webhook-managed
        _tmpl('step11-epp-pd-weighted-max-prefill-2-other-suffix'),           # wrong suffix
        _tmpl('step7-2p2d-ptp4-dtp4-prefill-0-composite-gpu-nic-pair'),       # different test
        _tmpl('other-template'),                                              # unrelated
    ]
    calls = []
    mgr = _manager(items, calls)
    assert mgr.delete_webhook_claim_templates('step11-epp-pd-weighted-max') is True
    deletes = [c for c in calls if c[0] == 'delete']
    assert len(deletes) == 1
    assert deletes[0][1] == 'resourceclaimtemplate'
    assert sorted(n for n in deletes[0][2:] if n.startswith('step11-epp-pd-weighted-max')
                  and n.endswith('-composite-gpu-nic-pair')) == [
        'step11-epp-pd-weighted-max-decode-1-composite-gpu-nic-pair',
        'step11-epp-pd-weighted-max-prefill-0-composite-gpu-nic-pair',
    ]
    assert '--ignore-not-found=true' in deletes[0]


def test_prefix_none_deletes_all_webhook_templates_only():
    items = [
        _tmpl('a-prefill-0-composite-gpu-nic-pair'),
        _tmpl('b-decode-0-composite-gpu-nic-pair'),
        _tmpl('c-prefill-0-composite-gpu-nic-pair', managed_by='someone-else'),
        _tmpl('d-prefill-0-wrong-suffix'),
    ]
    calls = []
    mgr = _manager(items, calls)
    assert mgr.delete_webhook_claim_templates(None) is True
    deletes = [c for c in calls if c[0] == 'delete']
    assert len(deletes) == 1
    assert 'a-prefill-0-composite-gpu-nic-pair' in deletes[0]
    assert 'b-decode-0-composite-gpu-nic-pair' in deletes[0]
    assert not any('someone-else' in n for n in deletes[0])
    assert 'd-prefill-0-wrong-suffix' not in deletes[0]


def test_no_matching_templates_means_no_delete_call():
    items = [_tmpl('step7-2p2d-prefill-0-composite-gpu-nic-pair')]
    calls = []
    mgr = _manager(items, calls)
    assert mgr.delete_webhook_claim_templates('step11-epp-pd-weighted-max') is True
    assert not any(c[0] == 'delete' for c in calls)


def test_list_failure_returns_false_without_deleting():
    mgr = object.__new__(DeploymentManager)
    mgr.namespace = 'ns'
    calls = []

    def fake_run(cmd, check=False, timeout=None, input_data=None):
        calls.append(list(cmd))
        return SimpleNamespace(returncode=1, stdout='', stderr='forbidden')

    mgr.kubectl = SimpleNamespace(run=fake_run)
    assert mgr.delete_webhook_claim_templates('x') is False
    assert not any(c[0] == 'delete' for c in calls)
