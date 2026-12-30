"""Per-node storage: detection, class resolution, fail-closed creation.

Regression lock for the 2026-12-29 Fire Athena incident: the scan reported
per-node storage from the shared nfs-rwx class while the UI dropped sc_name;
the creation paths then fabricated ``nfs-<suffix>`` classes that never
existed, so PVCs sat Pending forever and the download overlay could only
time out. These tests pin the fixed contract:

* the scan emits entries WITH the resolving storage class (sc_name) and a
  kind ('nfs-dedicated' | 'shared-rwx');
* node-local block classes (TopoLVM etc.) are never eligible — pods mount
  every per-node PVC, so multi-attach RWX is required;
* any GPU node that cannot be backed → [] (fail closed, toggle disabled);
* creation paths resolve the class per entry (sc_name > storage_class key >
  stated config > live-cluster discovery) and NEVER invent one;
* a nonexistent storage class aborts creation with the WHY, not a 2-minute hang.
"""

import os
import tempfile
import types

# Tests that import web.* must point the app DB at a writable tmp path first.
os.environ.setdefault('SECRET_KEY', 'test-secret')
os.environ.setdefault('DB_PATH', os.path.join(tempfile.mkdtemp(prefix='per-node-test-'), 'test.db'))

import core.model_staging as staging
from web.realtime import _detect_node_nfs_classes

NODES = ['psap-fire-athena-bnfx9-worker-gpu-h200-66lrw',
         'psap-fire-athena-bnfx9-worker-gpu-h200-k6qsd']


def _sc(name, provisioner='example.com/nfs', is_local=False, access_mode='ReadWriteMany'):
    return types.SimpleNamespace(name=name, provisioner=provisioner,
                                 reclaim_policy='Delete', volume_binding_mode='Immediate',
                                 allow_volume_expansion=False, is_local=is_local,
                                 gpu_nodes_covered=0, access_mode=access_mode,
                                 local_path='')


def _node(name, gpus=8):
    return types.SimpleNamespace(name=name, gpus=gpus)


def _resources(nodes, storage_classes):
    return types.SimpleNamespace(nodes=list(nodes), storage_classes=list(storage_classes))


# ── detector ────────────────────────────────────────────────────────────────

def test_dedicated_classes_matched_per_node():
    res = _resources([_node(n) for n in NODES], [_sc('nfs-66lrw'), _sc('nfs-k6qsd')])
    out = _detect_node_nfs_classes(None, res)
    by_suffix = {e['suffix']: e for e in out}
    assert by_suffix['66lrw']['sc_name'] == 'nfs-66lrw'
    assert by_suffix['k6qsd']['sc_name'] == 'nfs-k6qsd'
    assert all(e['kind'] == 'nfs-dedicated' for e in out)
    assert by_suffix['66lrw']['pvc_name'] == 'model-cache-66lrw'


def test_shared_rwx_class_backs_all_nodes():
    res = _resources([_node(n) for n in NODES], [_sc('nfs-rwx')])
    out = _detect_node_nfs_classes(None, res)
    assert len(out) == 2
    assert all(e['sc_name'] == 'nfs-rwx' for e in out)
    assert all(e['kind'] == 'shared-rwx' for e in out)


def test_distributed_fs_provisioner_is_eligible_shared_class():
    res = _resources([_node(n) for n in NODES],
                     [_sc('ceph-csi', provisioner='cephfs.csi.ceph.com')])
    out = _detect_node_nfs_classes(None, res)
    assert {e['sc_name'] for e in out} == {'ceph-csi'}
    assert all(e['kind'] == 'shared-rwx' for e in out)


def test_local_only_classes_disable_per_node():
    # TopoLVM is RWO + node-pinned — pods on node A cannot attach node B's
    # volume, so it is never eligible for the mount-all per-node pattern.
    res = _resources([_node(n) for n in NODES], [
        _sc('lvms-vg-gpu-node', provisioner='topolvm.io', is_local=True),
        _sc('lvms-vg-gpu-node-n2', provisioner='topolvm.io', is_local=True),
    ])
    assert _detect_node_nfs_classes(None, res) == []


def test_no_suitable_class_returns_empty():
    res = _resources([_node(n) for n in NODES],
                     [_sc('ibmc-vpc-block-5iops-tier', provisioner='vpc.block.csi.ibm.io')])
    assert _detect_node_nfs_classes(None, res) == []


def test_partial_dedicated_without_shared_class_fails_closed():
    # 66lrw matched; k6qsd unbackable → report nothing (toggle stays off).
    res = _resources([_node(n) for n in NODES], [_sc('nfs-66lrw')])
    assert _detect_node_nfs_classes(None, res) == []


def test_partial_dedicated_with_shared_rwx_backs_remainder():
    res = _resources([_node(n) for n in NODES], [_sc('nfs-66lrw'), _sc('nfs-rwx')])
    out = {e['suffix']: e for e in _detect_node_nfs_classes(None, res)}
    assert out['66lrw']['kind'] == 'nfs-dedicated'
    assert out['66lrw']['sc_name'] == 'nfs-66lrw'
    assert out['k6qsd']['kind'] == 'shared-rwx'
    assert out['k6qsd']['sc_name'] == 'nfs-rwx'


def test_dedicated_class_is_never_reused_for_other_nodes():
    res = _resources([_node(n) for n in NODES], [_sc('nfs-66lrw'), _sc('nfs-admin')])
    out = {e['suffix']: e for e in _detect_node_nfs_classes(None, res)}
    # k6qsd may take the non-node-named class, never 66lrw's dedicated one.
    assert out['k6qsd']['sc_name'] == 'nfs-admin'


def test_rwo_nfs_named_class_is_not_eligible():
    # An nfs-* class the scanner infers as RWO (e.g. misconfigured NFS
    # provisioner) must not enable per-node storage.
    res = _resources([_node(n) for n in NODES], [_sc('nfs-rwx', access_mode='ReadWriteOnce')])
    assert _detect_node_nfs_classes(None, res) == []


def test_entries_always_carry_sc_name_and_pvc_name():
    res = _resources([_node(n) for n in NODES], [_sc('nfs-rwx')])
    for e in _detect_node_nfs_classes(None, res):
        assert e['sc_name'] and e['pvc_name'].startswith('model-cache-')


# ── find_rwx_class / sc_exists ──────────────────────────────────────────────

class FakeResult:
    def __init__(self, rc=0, stdout='', stderr=''):
        self.returncode = rc
        self.stdout = stdout
        self.stderr = stderr


class FakeKubectl:
    def __init__(self, handler):
        self.handler = handler
        self.calls = []
        self.kubeconfig = None
        self.namespace = 'default'

    def run(self, args, check=False, timeout=None, input_data=None):
        self.calls.append({'args': list(args), 'input_data': input_data})
        return self.handler(args, input_data)


def _sc_json(*names):
    import json as _json
    items = [{'metadata': {'name': n}, 'provisioner': 'example.com/nfs'} for n in names]
    return _json.dumps({'items': items})


def test_find_rwx_class_prefers_exact_dedicated():
    kc = FakeKubectl(lambda a, i=None: FakeResult(0, _sc_json('nfs-rwx', 'nfs-66lrw')))
    assert staging.find_rwx_class(kc, '66lrw') == 'nfs-66lrw'


def test_find_rwx_class_falls_back_to_shared_nfs():
    kc = FakeKubectl(lambda a, i=None: FakeResult(0, _sc_json('nfs-rwx')))
    assert staging.find_rwx_class(kc, 'k6qsd') == 'nfs-rwx'


def test_find_rwx_class_none_when_no_rwx_class():
    kc = FakeKubectl(lambda a, i=None: FakeResult(0,
        '{"items":[{"metadata":{"name":"lvms-vg-gpu-node"},"provisioner":"topolvm.io"}]}'))
    assert staging.find_rwx_class(kc, '66lrw') is None


def test_sc_exists():
    kc_ok = FakeKubectl(lambda a, i=None: FakeResult(0, 'storageclass.storage.k8s.io/nfs-rwx'))
    kc_missing = FakeKubectl(lambda a, i=None: FakeResult(1, '', 'not found'))
    assert staging.sc_exists(kc_ok, 'nfs-rwx') is True
    assert staging.sc_exists(kc_missing, 'nfs-66lrw') is False
    assert staging.sc_exists(kc_ok, '') is False


# ── _ensure_pvc fail-fast on a nonexistent class ────────────────────────────

def test_ensure_pvc_fails_fast_when_class_missing(monkeypatch):
    def handler(args, input_data=None):
        if args[:2] == ['get', 'pvc']:
            return FakeResult(1)                      # PVC does not exist
        if args[:2] == ['get', 'sc']:
            return FakeResult(1, '', 'not found')     # class does not exist
        raise AssertionError(f'unexpected call: {args}')

    kc = FakeKubectl(handler)
    err = staging._ensure_pvc(kc, name='model-cache-66lrw', namespace='ns',
                              storage_class='nfs-66lrw', pvc_size='50',
                              test_id='t', model_name='m', log=lambda *_: None)
    assert 'does not exist' in err
    assert 'nfs-66lrw' in err
    assert not any(c['args'][:2] == ['apply', '-f'] for c in kc.calls)


# ── JS wiring contracts ─────────────────────────────────────────────────────

def test_ui_threads_sc_name_through_node_nfs_pvcs():
    src = open('web/static/js/modules/navigation.js').read()
    assert 'sc_name: c.sc_name' in src
    assert "kind: c.kind || 'shared-rwx'" in src
    assert 'on shared RWX class' in src
    # Disabled state clears the toggle and explains the requirement.
    assert 'RWX-capable' in src
    assert "classList.remove('active')" in src


def test_step2_toggle_describes_rwx_requirement():
    src = open('web/templates/partials/step2.html').read()
    assert 'RWX' in src


def test_realtime_creation_paths_never_fabricate_class():
    src = open('web/realtime.py').read()
    # The old fabrication is gone from both creation paths.
    assert "storage_class = f'nfs-{suffix}'" not in src
    src_staging = open('core/model_staging.py').read()
    assert "or f'nfs-{suffix}'" not in src_staging


# ── prereq_manager._ensure_per_node_pvcs (storage-setup path) ───────────────

def test_prereq_creates_pvcs_on_shared_rwx_class(monkeypatch):
    import core.prereq_manager as pm
    monkeypatch.setattr(pm.PrereqManager, '_detect_gateway_class', lambda self: 'egw')
    monkeypatch.setattr(pm.PrereqManager, '_ensure_nfs_mount_options',
                        lambda self, sc, log=None: None)
    monkeypatch.setattr(pm.time, 'sleep', lambda s: None)
    created = []

    def handler(args, input_data=None):
        if args[:2] == ['get', 'nodes']:
            return FakeResult(0, '\n'.join(NODES) + '\n')
        if args[:2] == ['get', 'sc'] and 'json' in args:
            return FakeResult(0, _sc_json('nfs-rwx'))
        if args[:2] == ['get', 'sc'] and args[2] == 'nfs-rwx':
            if 'jsonpath={.provisioner}' in args:
                return FakeResult(0, 'example.com/nfs')
            return FakeResult(0, 'storageclass.storage.k8s.io/nfs-rwx')
        if args[:2] == ['get', 'pvc'] and 'jsonpath={.status.phase}:{.spec.storageClassName}' in str(args):
            return FakeResult(1)   # existence check: not exists
        if args[:2] == ['get', 'pvc'] and 'jsonpath={.status.phase}' in str(args):
            # poll after create — simulate immediate Bound
            return FakeResult(0, 'Bound')
        if args[:2] == ['get', 'pvc']:
            return FakeResult(1)   # neither PVC exists yet
        if args[:2] == ['apply', '-f'] and input_data and 'PersistentVolumeClaim' in input_data:
            import json as _json
            created.append((_json.loads(input_data)['metadata']['name'], input_data))
            return FakeResult(0)
        if args[:2] == ['apply', '-f']:
            return FakeResult(0)
        raise AssertionError(f'unexpected call: {args}')

    kc = FakeKubectl(handler)
    logs = []
    mgr = pm.PrereqManager(namespace='ns', kubectl_runner=kc)
    cfg = types.SimpleNamespace(storage_class='', pvc_size='200Gi', node_nfs_pvcs=[])
    out = mgr._ensure_per_node_pvcs(cfg, logs.append)
    assert len(out) == 2
    assert {e['sc_name'] for e in out} == {'nfs-rwx'}
    assert len(created) == 2
    assert all('nfs-rwx' in body for _, body in created)


def test_prereq_fails_closed_when_entry_class_missing(monkeypatch):
    import core.prereq_manager as pm
    monkeypatch.setattr(pm.PrereqManager, '_detect_gateway_class', lambda self: 'egw')
    monkeypatch.setattr(pm.PrereqManager, '_ensure_nfs_mount_options',
                        lambda self, sc, log=None: None)

    def handler(args, input_data=None):
        if args[:2] == ['get', 'nodes']:
            return FakeResult(0, '\n'.join(NODES) + '\n')
        if args[:2] == ['get', 'sc']:
            return FakeResult(1, '', 'not found')   # nothing exists
        if args[:2] == ['get', 'pvc']:
            return FakeResult(1)
        raise AssertionError(f'unexpected call: {args} (apply must not happen)')

    kc = FakeKubectl(handler)
    logs = []
    mgr = pm.PrereqManager(namespace='ns', kubectl_runner=kc)
    cfg = types.SimpleNamespace(
        storage_class='', pvc_size='200Gi',
        node_nfs_pvcs=[{'suffix': '66lrw', 'pvc_name': 'model-cache-66lrw', 'sc_name': 'nfs-66lrw'},
                       {'suffix': 'k6qsd', 'pvc_name': 'model-cache-k6qsd', 'sc_name': 'nfs-k6qsd'}])
    out = mgr._ensure_per_node_pvcs(cfg, logs.append)
    assert out == []
    assert any('does not exist' in m for m in logs)
    assert not any(c['args'][:2] == ['apply', '-f'] for c in kc.calls)


def test_prereq_existing_pvc_is_reused_and_reported():
    import core.prereq_manager as pm
    def handler(args, input_data=None):
        if args[:2] == ['get', 'nodes']:
            return FakeResult(0, NODES[0] + '\n')
        if args[:2] == ['get', 'sc'] and 'json' in args:
            return FakeResult(0, _sc_json('nfs-rwx'))
        if args[:2] == ['get', 'sc'] and args[2] == 'nfs-rwx':
            if 'jsonpath={.provisioner}' in args:
                return FakeResult(0, 'example.com/nfs')
            return FakeResult(0, 'storageclass.storage.k8s.io/nfs-rwx')
        if args[:2] == ['get', 'pvc']:
            # new code checks phase:sc:accessModes
            return FakeResult(0, 'Bound:nfs-rwx:ReadWriteMany')
        raise AssertionError(f'unexpected call: {args}')

    monkey = pm.PrereqManager
    orig_detect = monkey._detect_gateway_class
    orig_mount = monkey._ensure_nfs_mount_options
    monkey._detect_gateway_class = lambda self: 'egw'
    monkey._ensure_nfs_mount_options = lambda self, sc, log=None: None
    try:
        kc = FakeKubectl(handler)
        mgr = pm.PrereqManager(namespace='ns', kubectl_runner=kc)
        cfg = types.SimpleNamespace(storage_class='', pvc_size='200Gi', node_nfs_pvcs=[])
        out = mgr._ensure_per_node_pvcs(cfg, lambda m: None)
        assert out == [{'suffix': '66lrw', 'pvc_name': 'model-cache-66lrw',
                        'sc_name': 'nfs-rwx', 'storage_class': 'nfs-rwx'}]
        assert not any(c['args'][:2] == ['apply', '-f'] for c in kc.calls)
    finally:
        monkey._detect_gateway_class = orig_detect
        monkey._ensure_nfs_mount_options = orig_mount


# ── cross-node dedicated-class exclusion (review findings) ───────────────────

def test_find_rwx_class_excludes_other_nodes_dedicated_class():
    kc = FakeKubectl(lambda a, i=None: FakeResult(0, _sc_json('nfs-66lrw')))
    assert staging.find_rwx_class(kc, 'k6qsd', ['66lrw', 'k6qsd']) is None


def test_find_rwx_class_prefers_shared_over_other_dedicated():
    kc = FakeKubectl(lambda a, i=None: FakeResult(0, _sc_json('nfs-66lrw', 'nfs-rwx')))
    assert staging.find_rwx_class(kc, 'k6qsd', ['66lrw', 'k6qsd']) == 'nfs-rwx'


def _derive(monkeypatch, sc_json, gpu_nodes, stated=''):
    kc = FakeKubectl(lambda a, i=None: FakeResult(0, sc_json))
    return staging._derive_per_node_pvcs(kc, gpu_nodes, stated, lambda *_: None)


NODES_SOLO = [NODES[0]]


def test_derive_dedicated_only_for_matching_node(monkeypatch):
    out = _derive(monkeypatch, _sc_json('nfs-66lrw'), NODES_SOLO)
    assert out == [{'suffix': '66lrw', 'pvc_name': 'model-cache-66lrw',
                    'storage_class': 'nfs-66lrw', 'sc_name': 'nfs-66lrw'}]


def test_derive_all_or_nothing_when_a_node_cannot_be_backed(monkeypatch):
    # 66lrw dedicated exists; k6qsd has no class at all → no partial set.
    out = _derive(monkeypatch, _sc_json('nfs-66lrw'), NODES)
    assert out == []


def test_derive_mixed_dedicated_and_shared(monkeypatch):
    out = _derive(monkeypatch, _sc_json('nfs-66lrw', 'nfs-rwx'), NODES)
    by_suffix = {e['suffix']: e for e in out}
    assert by_suffix['66lrw']['sc_name'] == 'nfs-66lrw'
    assert by_suffix['k6qsd']['sc_name'] == 'nfs-rwx'


def test_derive_distributed_fallback_skips_dedicated_classes(monkeypatch):
    import json as _json
    items = [{'metadata': {'name': 'nfs-66lrw'}, 'provisioner': 'example.com/nfs'},
             {'metadata': {'name': 'ceph-csi'}, 'provisioner': 'cephfs.csi.ceph.com'}]
    out = _derive(monkeypatch, _json.dumps({'items': items}), NODES)
    by_suffix = {e['suffix']: e for e in out}
    assert by_suffix['66lrw']['sc_name'] == 'nfs-66lrw'
    assert by_suffix['k6qsd']['sc_name'] == 'ceph-csi'


# ── prereq: node-local class is ineligible (fail closed, no RWO PVC) ─────────

def test_prereq_rejects_node_local_class(monkeypatch):
    import core.prereq_manager as pm
    monkeypatch.setattr(pm.PrereqManager, '_detect_gateway_class', lambda self: 'egw')
    monkeypatch.setattr(pm.PrereqManager, '_ensure_nfs_mount_options',
                        lambda self, sc, log=None: None)

    def handler(args, input_data=None):
        if args[:2] == ['get', 'nodes']:
            return FakeResult(0, NODES[0] + '\n')
        if args[:2] == ['get', 'sc'] and 'json' in args:
            return FakeResult(0, '{"items":[{"metadata":{"name":"lvms-vg-gpu-node"},"provisioner":"topolvm.io"}]}')
        if args[:2] == ['get', 'sc'] and args[2] == 'lvms-vg-gpu-node':
            if 'jsonpath={.provisioner}' in args:
                return FakeResult(0, 'topolvm.io')
            return FakeResult(0, 'storageclass.storage.k8s.io/lvms-vg-gpu-node')
        if args[:2] == ['get', 'pvc']:
            return FakeResult(1)
        raise AssertionError(f'unexpected call: {args}')

    kc = FakeKubectl(handler)
    logs = []
    mgr = pm.PrereqManager(namespace='ns', kubectl_runner=kc)
    cfg = types.SimpleNamespace(
        storage_class='', pvc_size='200Gi',
        node_nfs_pvcs=[{'suffix': '66lrw', 'pvc_name': 'model-cache-66lrw', 'sc_name': 'lvms-vg-gpu-node'}])
    out = mgr._ensure_per_node_pvcs(cfg, logs.append)
    assert out == []
    assert any('node-local' in m for m in logs)
    assert not any(c['args'][:2] == ['apply', '-f'] for c in kc.calls)


def test_prereq_rolls_back_pvcs_created_earlier_in_the_same_call(monkeypatch):
    import core.prereq_manager as pm
    monkeypatch.setattr(pm.PrereqManager, '_detect_gateway_class', lambda self: 'egw')
    monkeypatch.setattr(pm.PrereqManager, '_ensure_nfs_mount_options',
                        lambda self, sc, log=None: None)
    monkeypatch.setattr(pm.time, 'sleep', lambda s: None)

    def handler(args, input_data=None):
        if args[:2] == ['get', 'nodes']:
            return FakeResult(0, '\n'.join(NODES) + '\n')
        if args[:2] == ['get', 'sc'] and 'json' in args:
            return FakeResult(0, _sc_json('nfs-rwx', 'nfs-k6qsd'))
        if args[:2] == ['get', 'sc']:
            sc = args[2]
            if 'jsonpath={.provisioner}' in args:
                return FakeResult(0, 'example.com/nfs' if sc.startswith('nfs-') else '')
            # class exists only for nfs-rwx (66lrw backs via shared); nfs-k6qsd does NOT
            return FakeResult(0 if sc == 'nfs-rwx' else 1, 'x' if sc == 'nfs-rwx' else '')
        if args[:2] == ['get', 'pvc'] and 'jsonpath={.status.phase}:{.spec.storageClassName}' in str(args):
            return FakeResult(1)
        if args[:2] == ['get', 'pvc'] and 'jsonpath={.status.phase}' in str(args):
            return FakeResult(0, 'Bound')
        if args[:2] == ['get', 'pvc']:
            return FakeResult(1)
        if args[:2] == ['apply', '-f'] and input_data and 'PersistentVolumeClaim' in input_data:
            return FakeResult(0)
        if args[:2] == ['delete', 'pvc']:
            return FakeResult(0)
        raise AssertionError(f'unexpected call: {args}')

    kc = FakeKubectl(handler)
    mgr = pm.PrereqManager(namespace='ns', kubectl_runner=kc)
    cfg = types.SimpleNamespace(
        storage_class='', pvc_size='200Gi',
        node_nfs_pvcs=[{'suffix': '66lrw', 'pvc_name': 'model-cache-66lrw', 'sc_name': 'nfs-rwx'},
                       {'suffix': 'k6qsd', 'pvc_name': 'model-cache-k6qsd', 'sc_name': 'nfs-k6qsd'}])
    out = mgr._ensure_per_node_pvcs(cfg, lambda m: None)
    assert out == []
    deletes = [c['args'] for c in kc.calls if c['args'][:2] == ['delete', 'pvc']]
    assert deletes == [['delete', 'pvc', 'model-cache-66lrw', '-n', 'ns', '--ignore-not-found', '--wait=false']]


# ── engine_options validator keeps sc_name ───────────────────────────────────

def test_engine_options_nfs_pvcs_preserves_sc_name():
    from core.engine_options import normalize_engine_map
    out = normalize_engine_map({'node_nfs_pvcs': [
        {'suffix': '66lrw', 'pvc_name': 'model-cache-66lrw', 'sc_name': 'nfs-rwx',
         'kind': 'shared-rwx', 'storage_class': 'nfs-rwx'}]})
    entries = out['wizard']['node_nfs_pvcs']
    assert entries[0]['sc_name'] == 'nfs-rwx'
    assert entries[0]['storage_class'] == 'nfs-rwx'
    assert entries[0]['pvc_name'] == 'model-cache-66lrw'


# ── Step-2/Save stale-PVC fail-fast (per-node path) ──────────────────────────

def test_ensure_node_cache_pvcs_fails_fast_on_stale_pvc(monkeypatch):
    import web.realtime as rt

    monkeypatch.setattr(rt, 'KubectlRunner',
                        lambda namespace=None, **kw: FakeKubectl(lambda a, i=None: _stale_handler(a)))
    messages = []
    monkeypatch.setattr(rt, 'log_to_ui', lambda msg, kind='info', **kw: messages.append((kind, msg)))

    saved_cfg = {'node_nfs_pvcs': [
        {'suffix': '66lrw', 'pvc_name': 'model-cache-66lrw', 'sc_name': 'nfs-rwx'}],
        'pvc_size': '200Gi'}
    ok = rt._ensure_node_cache_pvcs(saved_cfg, 'ns')
    assert ok is False
    assert any('model-cache-66lrw' in m and 'Pending' in m for _, m in messages)


def _stale_handler(args):
    if args[:2] == ['get', 'sc'] and 'json' in args:
        return FakeResult(0, _sc_json('nfs-rwx'))
    if args[:2] == ['get', 'sc']:
        if 'jsonpath={.provisioner}' in args:
            return FakeResult(0, 'example.com/nfs')
        return FakeResult(0, 'storageclass.storage.k8s.io/nfs-rwx')
    if args[:2] == ['get', 'pvc']:
        return FakeResult(0, stdout='Pending,nfs-rwx')
    raise AssertionError(f'unexpected call: {args}')


def test_render_download_job_pins_uid(monkeypatch, tmp_path):
    import web.realtime as rt

    monkeypatch.setattr(rt, 'KubectlRunner',
                        lambda namespace=None, **kw: FakeKubectl(lambda a, i=None: FakeResult(0, '1001230000/10000')))
    import core.model_staging as staging
    monkeypatch.setattr(staging, '_namespace_uid_range_start', lambda kc: 1001230000)
    monkeypatch.setattr(staging, '_supplemental_groups', lambda: [1001020000])
    monkeypatch.setattr(rt, 'log_to_ui', lambda *a, **kw: None)
    monkeypatch.setattr(rt, 'stage_user_token_secret', lambda ns, name, tok: ('secret-x', None), raising=False)

    captured = {}

    class FakeTM:
        def render_template(self, template, **kwargs):
            captured.update(kwargs)
            return 'job-yaml'

    import core as core_module
    monkeypatch.setattr(core_module, 'TemplateManager', FakeTM, raising=False)
    monkeypatch.setattr(rt, 'TemplateManager', FakeTM, raising=False)

    out = rt._render_download_job(FakeTM(), 'ns', 'tid', 'org/model', 'job-x', None,
                                  pvc_name='model-cache-66lrw')
    assert out[2] is None
    assert captured['run_as_uid'] == 1001230000
    assert captured['run_as_supplemental_groups'] == [1001020000]
