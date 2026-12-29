"""Recipe runs must stage their model BEFORE any GPU workload exists.

The vLLM pods run HF_HUB_OFFLINE=1 against the model cache; without this
stage an unstaged model meant a LocalEntryNotFoundError crash-loop on GPUs
that were already allocated. These tests pin the contract of
core/model_staging.ensure_model_staged and its wiring in run_prepared:

- BLIS/aisim runs skip staging entirely (no weights involved)
- the recipe's PVC(s) are selected and auto-created when missing
- staging failure aborts the run at stage ``model-download`` with the WHY —
  the optimizer is never constructed
- success flows into the optimizer unchanged
"""

import sys
import types
import pytest

import core.model_staging as staging


class FakeResult:
    def __init__(self, rc=0, stdout='', stderr=''):
        self.returncode = rc
        self.stdout = stdout
        self.stderr = stderr


class FakeKubectl:
    """Records calls; args are dispatched to a test-provided handler."""

    def __init__(self, handler):
        self.handler = handler
        self.calls = []
        self.kubeconfig = None
        self.namespace = 'default'

    def run(self, args, check=False, timeout=None, input_data=None):
        self.calls.append({'args': list(args), 'input_data': input_data})
        return self.handler(args, input_data)


def _cfg(**kw):
    base = dict(model_name='meta-llama/Llama-3.1-70B-Instruct',
                use_blis=False, namespace='serveit-admin-66lrw-psap-fire-athena',
                kubeconfig='/etc/kubeconfig/kubeconfig',
                storage_class='nfs-rwx', pvc_size='1024',
                pvc_name='model-cache-66lrw', local_disk_path=None,
                per_node_storage=False, node_nfs_pvcs=[],
                hf_token=None,
                lora_enabled=False, lora_num_adapters=0, lora_max_rank=16)
    base.update(kw)
    return types.SimpleNamespace(**base)


def _install(monkeypatch, handler):
    holder = {}

    def factory(kubeconfig=None, namespace='default'):
        holder['kc'] = FakeKubectl(handler)
        holder['kc'].kubeconfig = kubeconfig
        holder['kc'].namespace = namespace
        return holder['kc']

    monkeypatch.setattr(staging, 'KubectlRunner', factory)
    monkeypatch.setattr(staging.time, 'sleep', lambda *_: None)
    monkeypatch.setattr(staging, 'POLL_SECONDS', 0)
    monkeypatch.setattr(staging, 'PVC_BOUND_POLL_SECONDS', 1)
    return holder


def _pvc_get_phase(phase):
    def h(args, input_data=None):
        if args[:2] == ['get', 'namespace']:
            return FakeResult(1)
        if args[:2] == ['get', 'pvc'] and 'jsonpath={.status.phase}' in args:
            return FakeResult(0, stdout=phase)
        if args[:2] == ['get', 'namespace']:
            return FakeResult(1)
        if args[:2] == ['get', 'pvc'] and 'jsonpath={.spec.storageClassName}' in args:
            return FakeResult(0, stdout='nfs-rwx')
        if args[:2] == ['get', 'sc', 'nfs-rwx', '-o', 'jsonpath={.provisioner}']:
            return FakeResult(0, stdout='nfs.csi.k8s.io')
        if args[:2] == ['apply', '-f']:
            return FakeResult(0)
        if args[:2] == ['delete', 'job']:
            return FakeResult(0)
        if args[:2] == ['get', 'job']:
            return FakeResult(0, stdout='1,')
        raise AssertionError(f'unexpected call: {args}')
    return h


def test_blis_skips_staging(monkeypatch):
    holder = _install(monkeypatch, lambda *_: pytest.fail('kubectl must not be called'))
    out = staging.ensure_model_staged(config=_cfg(use_blis=True), log=lambda *_: None)
    assert out['status'] == 'skipped'
    assert 'kc' not in holder


def test_unsafe_model_id_rejected_before_cluster_work(monkeypatch):
    _install(monkeypatch, lambda *_: pytest.fail('kubectl must not be called'))
    out = staging.ensure_model_staged(config=_cfg(model_name='evil; rm -rf /'), log=lambda *_: None)
    assert out['status'] == 'failed'
    assert out['stage'] == 'model-download'


def test_bound_shared_pvc_stages_and_succeeds(monkeypatch):
    holder = _install(monkeypatch, _pvc_get_phase('Bound'))
    out = staging.ensure_model_staged(config=_cfg(), log=lambda *_: None, run_id=42)
    assert out['status'] == 'ok'
    jobs = [c for c in holder['kc'].calls if c['args'][:2] == ['apply', '-f']
            and c['input_data'] and 'kind: Job' in c['input_data']]
    assert len(jobs) == 1
    body = jobs[0]['input_data']
    assert 'meta-llama/Llama-3.1-70B-Instruct' in body
    assert 'model-cache-66lrw' in body


def test_missing_pvc_is_created_then_staged(monkeypatch):
    state = {'pvc': 'missing'}

    def h(args, input_data=None):
        if args[:2] == ['get', 'namespace']:
            return FakeResult(1)
        if args[:2] == ['get', 'pvc'] and 'jsonpath={.status.phase}' in args:
            return FakeResult(0, 'Bound') if state['pvc'] == 'bound' else FakeResult(1)
        if args[:2] == ['get', 'namespace']:
            return FakeResult(1)
        if args[:2] == ['get', 'pvc'] and 'jsonpath={.spec.storageClassName}' in args:
            return FakeResult(0, stdout='nfs-rwx')
        if args[:2] == ['apply', '-f'] and input_data and 'kind: PersistentVolumeClaim' in input_data:
            state['pvc'] = 'bound'
            return FakeResult(0)
        if args[:2] == ['apply', '-f']:
            return FakeResult(0)
        if args[:2] == ['get', 'sc']:
            return FakeResult(0, stdout='nfs.csi.k8s.io')
        if args[:2] == ['delete', 'job']:
            return FakeResult(0)
        if args[:2] == ['get', 'job']:
            return FakeResult(0, stdout='1,')
        raise AssertionError(f'unexpected call: {args}')

    holder = _install(monkeypatch, h)
    out = staging.ensure_model_staged(config=_cfg(), log=lambda *_: None, run_id=43)
    assert out['status'] == 'ok'
    pvc_applies = [c for c in holder['kc'].calls
                   if c['input_data'] and 'kind: PersistentVolumeClaim' in c['input_data']]
    assert len(pvc_applies) == 1
    assert 'nfs-rwx' in pvc_applies[0]['input_data']
    assert 'model-cache-66lrw' in pvc_applies[0]['input_data']


def test_pending_pvc_fails_closed(monkeypatch):
    holder = _install(monkeypatch, _pvc_get_phase('Pending'))
    out = staging.ensure_model_staged(config=_cfg(), log=lambda *_: None, run_id=44)
    assert out['status'] == 'failed'
    assert out['stage'] == 'model-download'
    assert 'Pending' in out['error']
    assert not [c for c in holder['kc'].calls
                if c['input_data'] and 'kind: Job' in c['input_data']]


def test_missing_pvc_without_storage_class_fails_with_why(monkeypatch):
    _install(monkeypatch, lambda args, input_data=None: FakeResult(1))
    out = staging.ensure_model_staged(config=_cfg(storage_class=''), log=lambda *_: None)
    assert out['status'] == 'failed'
    assert 'storage_class' in out['error']


def test_job_failure_aborts_with_log_tail(monkeypatch):
    def h(args, input_data=None):
        if args[:2] == ['get', 'namespace']:
            return FakeResult(1)
        if args[:2] == ['get', 'pvc']:
            return FakeResult(0, stdout='Bound')
        if args[:2] == ['apply', '-f']:
            return FakeResult(0)
        if args[:2] == ['delete', 'job']:
            return FakeResult(0)
        if args[:2] == ['get', 'job'] and args[-1].startswith('jsonpath={.status.succeeded}'):
            return FakeResult(0, stdout=',1')   # failed=1
        if args[:2] == ['get', 'job'] and 'conditions' in args[-1]:
            return FakeResult(0, stdout='Job has reached the specified backoff limit')
        if args[:2] == ['logs', 'job/model-download-shared-run45']:
            return FakeResult(0, stdout='Downloading…\nPermissionError: [Errno 13] Permission denied: /model-cache/.locks\n')
        raise AssertionError(f'unexpected call: {args}')

    holder = _install(monkeypatch, h)
    out = staging.ensure_model_staged(config=_cfg(), log=lambda *_: None, run_id=45)
    assert out['status'] == 'failed'
    assert out['stage'] == 'model-download'
    assert 'PermissionError' in out['error']
    assert 'backoff limit' in out['error']


def test_stop_check_deletes_staging_jobs(monkeypatch):
    holder = _install(monkeypatch, _pvc_get_phase('Bound'))
    out = staging.ensure_model_staged(config=_cfg(), log=lambda *_: None,
                                      run_id=46, stop_check=lambda: True)
    assert out['status'] == 'stopped'
    deletes = [c for c in holder['kc'].calls if c['args'][:2] == ['delete', 'job']]
    assert deletes


def test_per_node_pvcs_created_and_dispatched(monkeypatch):
    state = {'k6qsd': 'missing'}

    def h(args, input_data=None):
        if args[:2] == ['get', 'namespace']:
            return FakeResult(1)
        if args[:2] == ['get', 'pvc'] and 'jsonpath={.status.phase}' in args:
            name = args[2]
            if name == 'model-cache-k6qsd' and state['k6qsd'] == 'missing':
                return FakeResult(1)
            return FakeResult(0, 'Bound')
        if args[:2] == ['get', 'namespace']:
            return FakeResult(1)
        if args[:2] == ['get', 'pvc'] and 'jsonpath={.spec.storageClassName}' in args:
            return FakeResult(0, stdout='nfs-rwx')
        if args[:2] == ['apply', '-f'] and input_data and 'kind: PersistentVolumeClaim' in input_data:
            if 'model-cache-k6qsd' in input_data:
                state['k6qsd'] = 'bound'
            return FakeResult(0)
        if args[:2] == ['apply', '-f']:
            return FakeResult(0)
        if args[:2] == ['get', 'sc']:
            return FakeResult(0, stdout='nfs.csi.k8s.io')
        if args[:2] == ['delete', 'job']:
            return FakeResult(0)
        if args[:2] == ['get', 'job']:
            return FakeResult(0, stdout='1,')
        raise AssertionError(f'unexpected call: {args}')

    holder = _install(monkeypatch, h)
    cfg = _cfg(per_node_storage=True, pvc_name='serveit-cache', storage_class='nfs-rwx',
               node_nfs_pvcs=[{'pvc_name': 'model-cache-66lrw', 'suffix': '66lrw'},
                              {'pvc_name': 'model-cache-k6qsd', 'suffix': 'k6qsd'}])
    out = staging.ensure_model_staged(config=cfg, log=lambda *_: None, run_id=47)
    assert out['status'] == 'ok'
    job_applies = [c for c in holder['kc'].calls
                   if c['input_data'] and 'kind: Job' in c['input_data']]
    assert len(job_applies) == 2
    pvc_applies = [c for c in holder['kc'].calls
                   if c['input_data'] and 'PersistentVolumeClaim' in c['input_data']]
    # The stated storage_class wins for created PVCs (prereq_manager semantics) —
    # the nfs-<suffix> classes are only the no-stated-class fallback.
    assert any('"nfs-rwx"' in c['input_data'] for c in pvc_applies)


def _stateful_pvc_cluster():
    """Fake cluster where PVCs appear Bound once applied."""
    state = {}

    def h(args, input_data=None):
        if args[:2] == ['get', 'namespace']:
            return FakeResult(1)
        if args[:2] == ['get', 'pvc'] and 'jsonpath={.status.phase}' in args:
            return FakeResult(0, stdout='Bound') if state.get(args[2]) else FakeResult(1)
        if args[:2] == ['get', 'pvc'] and 'jsonpath={.spec.storageClassName}' in args:
            return FakeResult(0, stdout='nfs-rwx') if state.get(args[2]) else FakeResult(1)
        if args[:2] == ['get', 'sc'] and 'json' in args:
            return FakeResult(0, stdout='{"items":[{"metadata":{"name":"nfs-rwx"},"provisioner":"example.com/nfs"}]}')
        if args[:2] == ['get', 'sc']:
            return FakeResult(0, stdout='nfs.csi.k8s.io')
        if args[:2] == ['apply', '-f']:
            if input_data and 'PersistentVolumeClaim' in input_data:
                import json as _json
                # extract name from the rendered yaml text
                for line in input_data.splitlines():
                    if line.strip().startswith('name:'):
                        state[line.split(':', 1)[1].strip().strip('"')] = True
                        break
            return FakeResult(0)
        if args[:2] == ['delete', 'job']:
            return FakeResult(0)
        if args[:2] == ['get', 'job']:
            return FakeResult(0, stdout='1,')
        raise AssertionError(f'unexpected call: {args}')
    return h, state


def test_per_node_pvcs_derived_from_stated_storage_class(monkeypatch):
    h, state = _stateful_pvc_cluster()
    holder = _install(monkeypatch, h)
    logs = []
    cfg = _cfg(per_node_storage=True, storage_class='nfs-rwx', pvc_name='serveit-cache',
               node_nfs_pvcs=[])
    out = staging.ensure_model_staged(config=cfg, log=logs.append, run_id=52,
                                      gpu_nodes=['h200-node-66lrw', 'h200-node-k6qsd'])
    assert out['status'] == 'ok'
    job_applies = [c for c in holder['kc'].calls
                   if c['input_data'] and 'kind: Job' in c['input_data']]
    bodies = [c['input_data'] for c in job_applies]
    assert any('model-cache-66lrw' in b for b in bodies)
    assert any('model-cache-k6qsd' in b for b in bodies)
    assert len(bodies) == 2
    pvc_applies = [c['input_data'] for c in holder['kc'].calls
                   if c['input_data'] and 'PersistentVolumeClaim' in c['input_data']]
    assert any('storageClassName: "nfs-rwx"' in b for b in pvc_applies)
    assert state.get('model-cache-66lrw') and state.get('model-cache-k6qsd')


def test_per_node_pvcs_derived_from_nfs_sc_discovery(monkeypatch):
    h, state = _stateful_pvc_cluster()
    holder = _install(monkeypatch, h)
    # The cluster ships serveit-cache (RWO, topolvm) — pre-bound, as in reality.
    state['serveit-cache'] = True
    cfg = _cfg(per_node_storage=True, storage_class=None, pvc_name='serveit-cache',
               node_nfs_pvcs=[])
    out = staging.ensure_model_staged(config=cfg, log=lambda *_: None, run_id=53,
                                      gpu_nodes=['h200-node-66lrw', 'h200-node-k6qsd'])
    assert out['status'] == 'ok'
    discovery_calls = [c for c in holder['kc'].calls if c['args'] == ['get', 'sc', '-o', 'json']]
    assert discovery_calls, 'expected storage-class discovery'
    job_applies = [c for c in holder['kc'].calls
                   if c['input_data'] and 'kind: Job' in c['input_data']]
    bodies = [c['input_data'] for c in job_applies]
    assert any('model-cache-66lrw' in b for b in bodies)
    assert any('model-cache-k6qsd' in b for b in bodies)


def test_per_node_derivation_failure_falls_back_to_shared(monkeypatch):
    def h(args, input_data=None):
        if args[:2] == ['get', 'namespace']:
            return FakeResult(1)
        if args[:2] == ['get', 'pvc'] and 'jsonpath={.status.phase}' in args:
            return FakeResult(0, stdout='Bound')   # shared PVC exists
        if args[:2] == ['get', 'pvc'] and 'jsonpath={.spec.storageClassName}' in args:
            return FakeResult(0, stdout='lvms')
        if args[:2] == ['get', 'sc'] and 'json' in args:
            return FakeResult(1)                  # discovery impossible
        if args[:2] == ['apply', '-f']:
            return FakeResult(0)
        if args[:2] == ['delete', 'job']:
            return FakeResult(0)
        if args[:2] == ['get', 'job']:
            return FakeResult(0, stdout='1,')
        raise AssertionError(f'unexpected call: {args}')

    holder = _install(monkeypatch, h)
    logs = []
    cfg = _cfg(per_node_storage=True, storage_class=None, pvc_name='serveit-cache',
               node_nfs_pvcs=[])
    out = staging.ensure_model_staged(config=cfg, log=logs.append, run_id=54,
                                      gpu_nodes=['h200-node-66lrw'])
    assert out['status'] == 'ok'
    assert any('shared PVC serveit-cache instead' in m for m in logs)
    job_applies = [c for c in holder['kc'].calls
                   if c['input_data'] and 'kind: Job' in c['input_data']]
    assert len(job_applies) == 1
    assert 'serveit-cache' in job_applies[0]['input_data']


def test_per_node_explicit_list_wins_over_derivation(monkeypatch):
    def h(args, input_data=None):
        if args[:2] == ['get', 'namespace']:
            return FakeResult(1)
        if args[:2] == ['get', 'sc'] and 'json' in args:
            raise AssertionError('derivation must not run when node_nfs_pvcs is given')
        if args[:2] == ['get', 'sc'] and args[2] == 'nfs-rwx':
            # eligibility probe (is_node_local_class) — not derivation
            return FakeResult(0, stdout='nfs.csi.k8s.io')
        if args[:2] == ['get', 'pvc'] and 'jsonpath={.status.phase}' in args:
            return FakeResult(0, stdout='Bound')
        if args[:2] == ['get', 'pvc'] and 'jsonpath={.spec.storageClassName}' in args:
            return FakeResult(0, stdout='nfs-rwx')
        if args[:2] == ['apply', '-f']:
            return FakeResult(0)
        if args[:2] == ['delete', 'job']:
            return FakeResult(0)
        if args[:2] == ['get', 'job']:
            return FakeResult(0, stdout='1,')
        raise AssertionError(f'unexpected call: {args}')

    holder = _install(monkeypatch, h)
    cfg = _cfg(per_node_storage=True, storage_class='nfs-rwx', pvc_name='serveit-cache',
               node_nfs_pvcs=[{'pvc_name': 'model-cache-explicit', 'suffix': 'explicit'}])
    out = staging.ensure_model_staged(config=cfg, log=lambda *_: None, run_id=55,
                                      gpu_nodes=['h200-node-66lrw'])
    assert out['status'] == 'ok'
    job_applies = [c for c in holder['kc'].calls
                   if c['input_data'] and 'kind: Job' in c['input_data']]
    assert len(job_applies) == 1
    assert 'model-cache-explicit' in job_applies[0]['input_data']


def test_nfs_job_pins_namespace_uid_range_start(monkeypatch):
    base = _pvc_get_phase('Bound')

    def h(args, input_data=None):
        if args[:2] == ['get', 'namespace']:
            return FakeResult(0, stdout='{"metadata":{"annotations":{"openshift.io/sa.scc.uid-range":"1001230000/10000"}}}')
        return base(args, input_data)

    holder = _install(monkeypatch, h)
    out = staging.ensure_model_staged(config=_cfg(), log=lambda *_: None, run_id=48)
    assert out['status'] == 'ok'
    job = [c for c in holder['kc'].calls
           if c['input_data'] and 'kind: Job' in c['input_data']][0]
    assert 'runAsUser: 1001230000' in job['input_data']
    assert 'runAsGroup: 1001230000' in job['input_data']


def test_local_disk_fans_out_per_gpu_node(monkeypatch):
    def h(args, input_data=None):
        if args[:2] == ['delete', 'job']:
            return FakeResult(0)
        if args[:2] == ['apply', '-f']:
            return FakeResult(0)
        if args[:2] == ['get', 'job']:
            return FakeResult(0, stdout='1,')
        raise AssertionError(f'unexpected call: {args}')

    holder = _install(monkeypatch, h)
    cfg = _cfg(local_disk_path='/mnt/local/serveit-model-cache')
    out = staging.ensure_model_staged(config=cfg, log=lambda *_: None, run_id=49,
                                      gpu_nodes=['gpu-node-a', 'gpu-node-b'])
    assert out['status'] == 'ok'
    jobs = [c for c in holder['kc'].calls
            if c['input_data'] and 'kind: Job' in c['input_data']]
    assert len(jobs) == 2
    bodies = [c['input_data'] for c in jobs]
    assert any('gpu-node-a' in b for b in bodies)
    assert any('gpu-node-b' in b for b in bodies)
    for b in bodies:
        assert 'llm-d-modelserver' in b
        assert 'nodeSelector' in b
        assert 'runAsUser: 0' in b      # privileged local-disk branch, not the NFS pin


def test_local_disk_unpinned_single_job_without_nodes(monkeypatch):
    def h(args, input_data=None):
        if args[:2] == ['delete', 'job']:
            return FakeResult(0)
        if args[:2] == ['apply', '-f']:
            return FakeResult(0)
        if args[:2] == ['get', 'job']:
            return FakeResult(0, stdout='1,')
        raise AssertionError(f'unexpected call: {args}')

    holder = _install(monkeypatch, h)
    cfg = _cfg(local_disk_path='/mnt/local/serveit-model-cache')
    out = staging.ensure_model_staged(config=cfg, log=lambda *_: None, run_id=50)
    assert out['status'] == 'ok'
    jobs = [c for c in holder['kc'].calls
            if c['input_data'] and 'kind: Job' in c['input_data']]
    assert len(jobs) == 1
    assert 'nodeSelector' not in jobs[0]['input_data']


def test_local_disk_drops_unsafe_node_names(monkeypatch):
    def h(args, input_data=None):
        if args[:2] == ['delete', 'job']:
            return FakeResult(0)
        if args[:2] == ['apply', '-f']:
            return FakeResult(0)
        if args[:2] == ['get', 'job']:
            return FakeResult(0, stdout='1,')
        raise AssertionError(f'unexpected call: {args}')

    holder = _install(monkeypatch, h)
    cfg = _cfg(local_disk_path='/mnt/local/serveit-model-cache')
    out = staging.ensure_model_staged(config=cfg, log=lambda *_: None, run_id=51,
                                      gpu_nodes=['bad;name', 'gpu-ok-1'])
    assert out['status'] == 'ok'
    jobs = [c for c in holder['kc'].calls
            if c['input_data'] and 'kind: Job' in c['input_data']]
    assert len(jobs) == 1
    assert 'gpu-ok-1' in jobs[0]['input_data']


def test_gpu_node_names_ready_gpu_filter():
    import core.recipe_executor as executor
    nodes = []
    for name, gpus, status in [('a', 8, 'Ready'), ('b', 0, 'Ready'), ('c', 8, 'NotReady')]:
        n = types.SimpleNamespace(name=name, gpus=gpus, status=status)
        nodes.append(n)
    res = types.SimpleNamespace(nodes=nodes)
    assert executor._gpu_node_names(res) == ['a']


def test_executor_aborts_before_optimizer_on_staging_failure(monkeypatch, tmp_path):
    import core.recipe_executor as executor
    import core.model_staging as ms

    monkeypatch.setattr(ms, 'ensure_model_staged',
                        lambda **kw: {'status': 'failed', 'stage': 'model-download',
                                      'error': 'pvc is Pending', 'jobs': []})

    class FakeCursor:
        def __init__(self):
            self.queries = []

        def execute(self, sql, params=()):
            self.queries.append((sql, params))

        def fetchone(self):
            return None

    class FakeDB:
        def __init__(self, db_path=None):
            self.cur = FakeCursor()

        def get_connection(self):
            outer = self

            class _Conn:
                def __enter__(self):
                    return outer.cur

                def __exit__(self, *a):
                    return False

            return _Conn()

    import core.database_manager as dbm
    monkeypatch.setattr(dbm, 'DatabaseManager', FakeDB)

    optimizer_constructed = []

    class ExplodingOptimizer:
        def __init__(self, **kw):
            optimizer_constructed.append(True)
            raise AssertionError('optimizer must not be constructed when staging fails')

    import core.recipe_optimizer as ro
    monkeypatch.setattr(ro, 'RecipeOptimizer', ExplodingOptimizer)

    prepared = {'status': 'prepared', 'request_id': 'req-test', 'run_id': 99,
                'config': _cfg(), 'db_path': str(tmp_path / 'db.sqlite')}
    out = executor.run_prepared(prepared, log=lambda *_: None)
    assert out['status'] == 'failed'
    assert out['stage'] == 'model-download'
    assert optimizer_constructed == []


def test_nfs_job_adds_default_supplemental_group(monkeypatch):
    monkeypatch.delenv('DOWNLOAD_JOB_SUPPLEMENTAL_GROUPS', raising=False)
    base = _pvc_get_phase('Bound')

    def h(args, input_data=None):
        if args[:2] == ['get', 'namespace']:
            return FakeResult(0, stdout='{"metadata":{"annotations":{"openshift.io/sa.scc.uid-range":"1001230000/10000"}}}')
        return base(args, input_data)

    holder = _install(monkeypatch, h)
    out = staging.ensure_model_staged(config=_cfg(), log=lambda *_: None, run_id=50)
    assert out['status'] == 'ok'
    job = [c for c in holder['kc'].calls
           if c['input_data'] and 'kind: Job' in c['input_data']][0]
    assert 'supplementalGroups: [1001020000]' in job['input_data']


def test_nfs_job_supplemental_groups_env_override_and_disable(monkeypatch):
    base = _pvc_get_phase('Bound')

    def h(args, input_data=None):
        if args[:2] == ['get', 'namespace']:
            return FakeResult(0, stdout='{"metadata":{"annotations":{"openshift.io/sa.scc.uid-range":"1001230000/10000"}}}')
        return base(args, input_data)

    # override: custom list
    monkeypatch.setenv('DOWNLOAD_JOB_SUPPLEMENTAL_GROUPS', '123, 456')
    holder = _install(monkeypatch, h)
    out = staging.ensure_model_staged(config=_cfg(), log=lambda *_: None, run_id=51)
    assert out['status'] == 'ok'
    job = [c for c in holder['kc'].calls
           if c['input_data'] and 'kind: Job' in c['input_data']][-1]
    assert 'supplementalGroups: [123, 456]' in job['input_data']

    # disable: empty string -> no supplementalGroups rendered
    monkeypatch.setenv('DOWNLOAD_JOB_SUPPLEMENTAL_GROUPS', '')
    holder = _install(monkeypatch, h)
    out = staging.ensure_model_staged(config=_cfg(), log=lambda *_: None, run_id=52)
    assert out['status'] == 'ok'
    job = [c for c in holder['kc'].calls
           if c['input_data'] and 'kind: Job' in c['input_data']][-1]
    assert 'supplementalGroups: [' not in job['input_data']


def test_supplemental_groups_parsing(monkeypatch):
    monkeypatch.setenv('DOWNLOAD_JOB_SUPPLEMENTAL_GROUPS', '1001020000, junk, -1, 99')
    assert staging._supplemental_groups() == [1001020000, 99]
    monkeypatch.setenv('DOWNLOAD_JOB_SUPPLEMENTAL_GROUPS', '')
    assert staging._supplemental_groups() == []
    monkeypatch.delenv('DOWNLOAD_JOB_SUPPLEMENTAL_GROUPS', raising=False)
    assert staging._supplemental_groups() == [1001020000]


def test_download_job_image_default_and_env_override(monkeypatch):
    monkeypatch.delenv('DOWNLOAD_JOB_IMAGE', raising=False)
    monkeypatch.delenv('DOWNLOAD_JOB_SUPPLEMENTAL_GROUPS', raising=False)
    base = _pvc_get_phase('Bound')

    def h(args, input_data=None):
        if args[:2] == ['get', 'namespace']:
            return FakeResult(1)
        return base(args, input_data)

    holder = _install(monkeypatch, h)
    out = staging.ensure_model_staged(config=_cfg(), log=lambda *_: None, run_id=53)
    assert out['status'] == 'ok'
    job = [c for c in holder['kc'].calls
           if c['input_data'] and 'kind: Job' in c['input_data']][0]
    assert 'quay.io/bbenshab/serveit-studio:workload-v9' in job['input_data']
    assert 'imagePullPolicy: IfNotPresent' in job['input_data']

    monkeypatch.setenv('DOWNLOAD_JOB_IMAGE', 'example.com/custom/downloader:v1')
    holder = _install(monkeypatch, h)
    out = staging.ensure_model_staged(config=_cfg(), log=lambda *_: None, run_id=54)
    assert out['status'] == 'ok'
    job = [c for c in holder['kc'].calls
           if c['input_data'] and 'kind: Job' in c['input_data']][-1]
    assert 'example.com/custom/downloader:v1' in job['input_data']
