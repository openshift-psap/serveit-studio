"""Branch selection must survive launcher-created instance deployments."""

import json
import subprocess

import pytest
import yaml

from deployment import deploy
from launcher import instance_manager


def test_deployment_yaml_selects_branch():
    text = deploy.generate_yaml('test', 'image', 'pvc', '', '10Gi', False,
                                False, False, False, mode='launcher', git_branch='feature/test')
    deployment = next(item for item in yaml.safe_load_all(text) if item and item.get('kind') == 'Deployment')
    env = {e['name']: e.get('value') for e in deployment['spec']['template']['spec']['containers'][0]['env']}
    assert env['GIT_BRANCH'] == 'feature/test'


@pytest.mark.parametrize('branch', ['', '-bad', '../escape', 'bad;touch/x', 'foo..bar', 'foo.lock'])
def test_invalid_branch_rejected(branch):
    with pytest.raises(ValueError):
        deploy.validate_branch(branch)


def test_instance_template_inherits_launcher_branch():
    rendered = instance_manager._render('instance-deployment.yaml.j2', name='test', namespace='control',
        image='image', pvc_name='pvc', workload_namespace='work', git_branch='feature/test')
    deployment = yaml.safe_load(rendered)
    env = {e['name']: e.get('value') for e in deployment['spec']['template']['spec']['containers'][0]['env']}
    assert env['GIT_BRANCH'] == 'feature/test'


def test_pinned_instance_bootstraps_from_exact_commit():
    commit = 'a' * 40
    rendered = instance_manager._render('instance-deployment.yaml.j2', name='test', namespace='control',
        image='image', pvc_name='pvc', workload_namespace='work', git_commit=commit)
    container = yaml.safe_load(rendered)['spec']['template']['spec']['containers'][0]
    assert any(e['name'] == 'GIT_COMMIT' and e['value'] == commit for e in container['env'])
    assert 'git reset --hard ' + commit in container['command'][2]
    assert 'exec bash docker/entrypoint.sh' in container['command'][2]


def test_launcher_cluster_privileges_are_opt_in():
    kwargs = dict(namespace='test', image='image', pvc_name='pvc', storage_class='',
                  storage_size='10Gi', create_pvc=False, dev_mode=False, force_nad=False,
                  openshift=True, mode='launcher')
    default = list(yaml.safe_load_all(deploy.generate_yaml(**kwargs)))
    elevated = list(yaml.safe_load_all(deploy.generate_yaml(**kwargs, allow_local_provisioning=True)))
    assert not any('local-provisioner' in x.get('metadata', {}).get('name', '') for x in default if x)
    assert any('local-provisioner' in x.get('metadata', {}).get('name', '') for x in elevated if x)
    roles = [x for x in default if x and x.get('kind') == 'ClusterRole']
    assert not any('escalate' in rule.get('verbs', []) for role in roles for rule in role['rules'])
    assert not any('namespaces' in rule.get('resources', []) and 'create' in rule.get('verbs', [])
                   for role in roles for rule in role['rules'])


def test_scanner_role_read_only_and_instance_mount():
    role = yaml.safe_load(instance_manager._render('rbac-cluster-scanner.yaml.j2', role_name='scan'))
    for rule in role['rules']:
        assert set(rule['verbs']) <= {'get', 'list'}
        assert 'secrets' not in rule['resources']
        assert 'pods/exec' not in rule['resources']
    rendered = instance_manager._render('instance-deployment.yaml.j2', name='test', namespace='control',
        image='image', pvc_name='pvc', workload_namespace='work', scan_kubeconfig_secret='readonly-scan')
    pod = yaml.safe_load(rendered)['spec']['template']['spec']
    assert any(v.get('secret', {}).get('secretName') == 'readonly-scan' for v in pod['volumes'])
    assert any(e['name'] == 'SERVEIT_SCAN_KUBECONFIG' for e in pod['containers'][0]['env'])


def test_scanner_prefers_read_only_config(monkeypatch):
    from core.system_scanner import SystemScanner
    monkeypatch.setenv('SERVEIT_SCAN_KUBECONFIG', '/readonly')
    monkeypatch.setenv('KUBECONFIG', '/write')
    assert SystemScanner(namespace='test').kubectl.kubeconfig == '/readonly'
    assert SystemScanner(namespace='test', kubeconfig='/explicit').kubectl.kubeconfig == '/explicit'


def test_egress_policy_allows_openshift_dns_and_selected_ports():
    rendered = instance_manager._render('management-egress-policy.yaml.j2',
        name='test', namespace='control', tcp_ports=[443, 6443])
    policy = yaml.safe_load(rendered)
    rules = policy['spec']['egress']
    assert {'protocol': 'UDP', 'port': 5353} in rules[0]['ports']
    assert {'protocol': 'TCP', 'port': 443} in rules[1]['ports']
    assert {'protocol': 'TCP', 'port': 6443} in rules[1]['ports']
    assert {'protocol': 'TCP', 'port': 22} not in rules[1]['ports']


def test_deployer_renders_explicit_egress_destinations():
    text = deploy.generate_yaml('test', 'image', 'pvc', '', '10Gi', False, False, False, True,
                                mode='launcher', egress_tcp_ports='443,6443',
                                egress_tcp_cidrs='10.0.0.0/8,192.0.2.4/32')
    items = [x for x in yaml.safe_load_all(text) if x]
    policy = next(x for x in items if x['kind'] == 'NetworkPolicy')
    assert [x['ipBlock']['cidr'] for x in policy['spec']['egress'][1]['to']] == ['10.0.0.0/8', '192.0.2.4/32']
    deployment = next(x for x in items if x['kind'] == 'Deployment')
    env = {e['name']: e.get('value') for e in deployment['spec']['template']['spec']['containers'][0]['env']}
    assert env['SERVEIT_EGRESS_TCP_CIDRS'] == '10.0.0.0/8,192.0.2.4/32'


def _sync_branch_harness(monkeypatch, deployment_env):
    calls = []
    def run(cmd, args, **kwargs):
        calls.append(args)
        if args[:2] == ['get', 'pod']:
            return subprocess.CompletedProcess(args, 0, json.dumps({'metadata': {'ownerReferences': [{'kind': 'ReplicaSet', 'name': 'rs'}]}}), '')
        if args[:2] == ['get', 'replicaset']:
            return subprocess.CompletedProcess(args, 0, json.dumps({'metadata': {'ownerReferences': [{'kind': 'Deployment', 'name': 'instance'}]}}), '')
        if args[:2] == ['get', 'pods']:
            return subprocess.CompletedProcess(args, 0, json.dumps({'items': [{'metadata': {'name': 'new-pod'}, 'status': {'phase': 'Running'}}]}), '')
        if args[:2] == ['get', 'deployment']:
            return subprocess.CompletedProcess(args, 0, json.dumps({
                'spec': {'template': {'spec': {'containers': [{'env': deployment_env}]}}}}), '')
        if args[:2] == ['exec', '-n'] and 'rev-parse' in args:
            return subprocess.CompletedProcess(args, 0, 'a' * 40 + '\n', '')
        return subprocess.CompletedProcess(args, 0, '', '')
    monkeypatch.setattr(deploy, 'kubectl_run', run)
    monkeypatch.setattr(deploy.time, 'sleep', lambda _: None)
    real_run = subprocess.run
    def subprocess_run(args, **kwargs):
        if args[:2] == ['git', 'check-ref-format']:
            return real_run(args, **kwargs)
        return subprocess.CompletedProcess(args, 0, '', '')
    monkeypatch.setattr(deploy.subprocess, 'run', subprocess_run)
    return calls


def test_sync_branch_drops_stale_commit_pin_and_tracks_branch(monkeypatch):
    calls = _sync_branch_harness(monkeypatch, [
        {'name': 'GIT_BRANCH', 'value': 'main'},
        {'name': 'GIT_COMMIT', 'value': 'c' * 40},
    ])
    deploy.sync_code('kubectl', 'ns', 'old-pod', 'feature/test')
    set_env = next(args for args in calls if args[:2] == ['set', 'env'])
    assert 'GIT_BRANCH=feature/test' in set_env
    assert 'GIT_COMMIT-' in set_env
    # Never writes a new commit pin
    assert not any(a.startswith('GIT_COMMIT=') for a in set_env)
    # Fetches/resets the PVC to the requested branch and verifies against the local ref
    assert any('refs/heads/feature/test' in ' '.join(args) for args in calls)
    assert any('reset --hard' in ' '.join(args) and 'refs/remotes/origin/feature/test' in ' '.join(args) for args in calls)
    assert any('new-pod' in args and 'git rev-parse HEAD' in ' '.join(args) for args in calls)


def test_sync_branch_without_pin_leaves_no_git_commit_arg(monkeypatch):
    calls = _sync_branch_harness(monkeypatch, [{'name': 'GIT_BRANCH', 'value': 'main'}])
    deploy.sync_code('kubectl', 'ns', 'old-pod', 'feature/test')
    set_env = next(args for args in calls if args[:2] == ['set', 'env'])
    assert 'GIT_BRANCH=feature/test' in set_env
    assert not any(a.startswith('GIT_COMMIT') for a in set_env)
