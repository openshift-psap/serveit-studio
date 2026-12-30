"""Remote registration permission reviews reject missing or unverified access."""

import json
import subprocess

import pytest

from launcher import cluster_permissions, instance_manager


def test_access_reviews_cover_cluster_and_workload_permissions(monkeypatch):
    seen = []
    def run(cmd, **kwargs):
        body = json.loads(kwargs['input'])
        attrs = body['spec']['resourceAttributes']
        seen.append(attrs)
        allowed = not (attrs['resource'] == 'nodes' and attrs['verb'] == 'list')
        return subprocess.CompletedProcess(cmd, 0, json.dumps({'status': {'allowed': allowed}}), '')
    monkeypatch.setattr(cluster_permissions.subprocess, 'run', run)
    report = cluster_permissions.check_cluster_permissions('apiVersion: v1')
    assert report['missing'] == [{'group': '', 'resource': 'nodes', 'verb': 'list', 'status': 'denied'}]
    assert any(x.get('resource') == 'pods' and x.get('subresource') == 'exec' for x in seen)
    assert any(x.get('resource') == 'securitycontextconstraints' for x in seen)
    assert all('namespace' not in x for x in seen)


def test_unverified_review_fails_closed(monkeypatch):
    monkeypatch.setattr(cluster_permissions.subprocess, 'run',
        lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 1, '', 'forbidden'))
    with pytest.raises(cluster_permissions.PermissionCheckError) as exc:
        cluster_permissions.require_cluster_permissions('apiVersion: v1')
    assert all(item['status'] == 'unverified' for item in exc.value.report['missing'])


def test_registration_does_not_create_secret_when_permissions_missing(monkeypatch):
    monkeypatch.setattr(instance_manager, '_validate_kubeconfig', lambda *a, **k: ('https://cluster', 'config'))
    monkeypatch.setattr(cluster_permissions, 'require_cluster_permissions', lambda *a, **k: (_ for _ in ()).throw(
        cluster_permissions.PermissionCheckError({'missing': [{'resource': 'nodes', 'verb': 'list'}]})))
    monkeypatch.setattr(cluster_permissions, 'discover_workload_namespaces', lambda *a, **k: {'namespaces': [{'name': 'dedicated'}]})
    calls = []
    monkeypatch.setattr(instance_manager, '_kubectl', lambda *a, **k: calls.append(a))
    with pytest.raises(cluster_permissions.PermissionCheckError):
        instance_manager.create_cluster(1, 'test', kubeconfig_data='config')
    assert calls == []


def test_scoped_reviews_limit_secret_and_mutating_permissions_to_namespace(monkeypatch):
    seen = []
    def run(cmd, **kwargs):
        attrs = json.loads(kwargs['input'])['spec']['resourceAttributes']
        seen.append(attrs)
        return subprocess.CompletedProcess(cmd, 0, json.dumps({'status': {'allowed': True}}), '')
    monkeypatch.setattr(cluster_permissions.subprocess, 'run', run)
    report = cluster_permissions.check_cluster_permissions('apiVersion: v1', workload_namespace='dedicated')
    assert not report['missing']
    assert all(x.get('namespace') == 'dedicated' for x in seen if x['resource'] == 'secrets')
    assert all(x.get('namespace') in ('dedicated', 'openshift-monitoring') for x in seen if x['verb'] in ('create', 'delete', 'patch', 'update'))
    # the only mutations outside the workload namespace are the read-only monitoring grant
    assert {x['resource'] for x in seen if x.get('namespace') == 'openshift-monitoring'} == {'services', 'endpoints', 'pods'}
    assert all(x['verb'] in ('get', 'list', 'create') for x in seen if x.get('namespace') == 'openshift-monitoring')
    assert not any(x['resource'] in ('clusterrolebindings', 'securitycontextconstraints') for x in seen)
    assert any(x['resource'] == 'network-attachment-definitions' and x.get('namespace') == 'dedicated' for x in seen)
    assert any(x['resource'] == 'routes' and x.get('namespace') == 'dedicated' for x in seen)
    assert any(x['resource'] == 'serviceaccounts' and x.get('subresource') == 'token' and x.get('namespace') == 'dedicated' for x in seen)
    assert {x['name'] for x in seen if x.get('subresource') == 'token'} == set(cluster_permissions.SCOPED_TOKEN_ACCOUNTS)


def test_scoped_rbac_has_no_cluster_secret_or_privilege_escalation():
    items = cluster_permissions.scoped_rbac_manifest('alice', 'dedicated')['items']
    cluster = next(x for x in items if x['kind'] == 'ClusterRole')
    role = next(x for x in items if x['kind'] == 'Role')
    assert role['metadata']['namespace'] == 'dedicated'
    assert all(set(rule['verbs']) <= {'get', 'list'} for rule in cluster['rules'])
    assert all('secrets' not in rule['resources'] for rule in cluster['rules'])
    assert any('daemonsets' in rule['resources'] and 'create' in rule['verbs'] for rule in role['rules'])
    assert all('create' not in rule['verbs'] for rule in cluster['rules'] if 'daemonsets' in rule['resources'])
    assert not any(v in ('bind', 'escalate') for rule in cluster['rules'] + role['rules'] for v in rule['verbs'])
    token_rules = [rule for rule in role['rules'] if 'serviceaccounts/token' in rule['resources']]
    assert token_rules and all(rule.get('resourceNames') for rule in token_rules)
    assert set(token_rules[0]['resourceNames']) == set(cluster_permissions.SCOPED_TOKEN_ACCOUNTS)


def test_hardware_discovery_daemon_uses_namespace_scoped_service_account():
    from core.web_deployer import PrerequisiteGenerator
    daemon = PrerequisiteGenerator()._generate_hardware_discovery('dedicated')
    pod = daemon['spec']['template']['spec']
    assert daemon['metadata']['namespace'] == 'dedicated'
    assert pod['serviceAccountName'] == 'llm-d-modelserver'
    assert pod['automountServiceAccountToken'] is False
    assert not pod.get('hostNetwork')


def test_scoped_service_account_can_renew_only_its_named_token():
    items = cluster_permissions.scoped_rbac_manifest('system:serviceaccount:dedicated:client', 'dedicated')['items']
    role = next(item for item in items if item['kind'] == 'Role')
    names = {name for rule in role['rules'] if 'serviceaccounts/token' in rule['resources']
             for name in rule.get('resourceNames', [])}
    assert names == set(cluster_permissions.SCOPED_TOKEN_ACCOUNTS) | {'client'}
    assert 'llm-d-modelserver' not in names


def test_namespace_discovery_uses_projects_and_verifies_full_permissions(monkeypatch):
    import yaml
    config = yaml.safe_dump({'current-context': 'test', 'contexts': [{'name': 'test', 'context': {'namespace': 'team-c'}}]})
    def run(cmd, **kwargs):
        if 'projects.project.openshift.io' in cmd:
            return subprocess.CompletedProcess(cmd, 0, json.dumps({'items': [{'metadata': {'name': 'team-a'}}, {'metadata': {'name': 'team-b'}}]}), '')
        raise AssertionError(cmd)
    monkeypatch.setattr(cluster_permissions.subprocess, 'run', run)
    monkeypatch.setattr(cluster_permissions, 'check_cluster_permissions',
        lambda config, proxy, ns: {'checked': 10, 'missing': [] if ns == 'team-b' else [{'status': 'denied'}]})
    result = cluster_permissions.discover_workload_namespaces(config)
    assert result['namespaces'] == [{'name': 'team-b', 'checked': 10}]
    assert result['candidates_checked'] == 3


def test_namespace_discovery_explains_inaccessible_listing(monkeypatch):
    import yaml
    config = yaml.safe_dump({'current-context': 'test', 'contexts': [{'name': 'test', 'context': {}}]})
    monkeypatch.setattr(cluster_permissions.subprocess, 'run', lambda cmd, **kwargs:
                        subprocess.CompletedProcess(cmd, 1, '', 'forbidden'))
    with pytest.raises(ValueError, match='Unable to list projects or namespaces'):
        cluster_permissions.discover_workload_namespaces(config)


def test_launcher_discovers_namespaces_from_uploaded_kubeconfig(monkeypatch, tmp_path):
    import launcher.auth as auth
    import launcher.database as database
    from launcher.app import create_app
    monkeypatch.setattr(database, 'DB_PATH', str(tmp_path / 'launcher.db'))
    monkeypatch.setattr(auth, 'DB_PATH', database.DB_PATH)
    monkeypatch.setenv('HOME_STORAGE_DIR', str(tmp_path))
    database.init_db()
    with database.get_db() as conn:
        conn.execute("INSERT INTO users (id,username,password_hash,created_at) VALUES (1,'alice','x','now')")
    calls = []
    monkeypatch.setattr(instance_manager, '_validate_kubeconfig', lambda config, **kwargs:
                        calls.append((config, kwargs)) or ('https://cluster.example', 'cleaned-config'))
    monkeypatch.setattr(cluster_permissions, 'discover_workload_namespaces', lambda config, proxy:
                        {'namespaces': [{'name': 'team', 'checked': 42}], 'candidates_checked': 1, 'source': 'context'})
    app = create_app()
    app.config['TESTING'] = True
    client = app.test_client()
    with client.session_transaction() as session:
        session.update(user_id=1, username='alice', is_admin=False, session_epoch=0)
    response = client.post('/api/clusters/discover-namespaces',
        json={'kubeconfig': 'uploaded-config', 'login': None, 'proxy': None, 'api_server_ip': None},
        headers={'Origin': 'http://localhost'})
    assert response.status_code == 200
    assert response.json['namespaces'][0]['name'] == 'team'
    assert calls[0][0] == 'uploaded-config'


def test_namespace_picker_waits_for_file_and_sends_its_content():
    from pathlib import Path
    script = r'''
const fs = require('fs'), vm = require('vm'), assert = require('assert');
const html = fs.readFileSync('launcher/templates/dashboard.html', 'utf8');
const discovery = html.slice(html.indexOf('function discoverClusterNamespaces(){'), html.indexOf('function saveCluster(){'));
const uploader = html.slice(html.indexOf('var kubeconfigContent=null;'), html.indexOf('function createInstance(e){'));
const nodes = {};
function node(id) { return nodes[id] ||= {value:'', style:{}, disabled:false, textContent:'', files:[],
  listeners:{}, classList:{add(){},remove(){}}, addEventListener(event, cb){this.listeners[event]=cb},
  replaceChildren(...children){this.options = children}, add(option){this.options.push(option)}, click(){}}; }
class Option { constructor(text, value) {this.text=text;this.value=value;} }
let reader, sent;
class FileReader { constructor(){reader=this} readAsText(file){this.file=file} }
const document = {getElementById:node};
const fetch = async (url, args) => {sent=JSON.parse(args.body); return {ok:true,json:async()=>({namespaces:[{name:'team'}],candidates_checked:1})}};
const context = {document,FileReader,Option,fetch,console};
vm.createContext(context); vm.runInContext(discovery + uploader, context);
(async () => {
  node('cluster-auth-method').value='kubeconfig';
  node('kubeconfig-input').files=[{name:'config'}];
  node('kubeconfig-input').listeners.change.call(node('kubeconfig-input'));
  assert(node('cluster-discover-namespaces').disabled);
  reader.onload({target:{result:'uploaded-kubeconfig'}});
  assert(!node('cluster-discover-namespaces').disabled);
  context.discoverClusterNamespaces();
  await new Promise(resolve=>setTimeout(resolve,0));
  assert.strictEqual(sent.kubeconfig,'uploaded-kubeconfig');
  assert.strictEqual(sent.login,null);
  assert(node('cluster-namespace-status').textContent.includes('1 eligible'));
})().catch(error => {console.error(error);process.exit(1)});
'''
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(['node', '-e', script], cwd=root, capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr


def test_namespace_discovery_does_not_fall_back_to_broad_access(monkeypatch):
    monkeypatch.setattr(instance_manager, '_validate_kubeconfig', lambda *a, **k: ('https://cluster', 'config'))
    monkeypatch.setattr(cluster_permissions, 'discover_workload_namespaces',
                        lambda *a, **k: {'namespaces': [], 'candidates_checked': 1, 'source': 'projects'})
    calls = []
    monkeypatch.setattr(instance_manager, '_kubectl', lambda *a, **k: calls.append(a))
    with pytest.raises(instance_manager.NamespaceSelectionRequired):
        instance_manager.create_cluster(1, 'test', kubeconfig_data='config')
    assert calls == []


def test_disconnected_cluster_reconnect_requires_scoped_namespace(monkeypatch, tmp_path):
    import launcher.database as database
    path = str(tmp_path / 'launcher.db')
    monkeypatch.setattr(database, 'DB_PATH', path)
    database.init_db()
    with database.get_db() as conn:
        conn.execute("INSERT INTO users (id,username,password_hash,created_at) VALUES (1,'alice','x','now')")
        conn.execute("INSERT INTO clusters (id,name,owner_id,target_cluster,created_at) VALUES (1,'test',1,'https://api.example','now')")
    calls = []
    monkeypatch.setattr(instance_manager, '_password_login_kubeconfig', lambda *a, **k: 'config')
    monkeypatch.setattr(instance_manager, '_validate_kubeconfig', lambda *a, **k: ('https://api.example', 'config'))
    monkeypatch.setattr(cluster_permissions, 'require_cluster_permissions', lambda config, proxy, ns: calls.append(('review', ns)) or {'missing': []})
    monkeypatch.setattr('launcher.thanos_check.check_thanos',
        lambda *a, **k: {'reachable': True, 'service': 'openshift-monitoring/thanos-querier:9091',
                         'error': None, 'warnings': [], 'checked_at': '2026-12-28T00:00:00'})
    monkeypatch.setattr(instance_manager, '_kubectl', lambda args, **kw: calls.append(('secret', args)) or subprocess.CompletedProcess(args, 0, '', ''))
    with pytest.raises(ValueError, match='namespace'):
        instance_manager.reconnect_cluster(1, 1, 'management', {'username': 'alice', 'password': 'pass'})
    report = instance_manager.reconnect_cluster(1, 1, 'management', {'username': 'alice', 'password': 'pass', 'workload_namespace': 'dedicated'})
    assert report['missing'] == [] and calls[0] == ('review', 'dedicated')
    with database.get_db() as conn:
        row = conn.execute('SELECT kubeconfig_secret, workload_namespace FROM clusters WHERE id=1').fetchone()
    assert row['kubeconfig_secret'].startswith('serveit-kubeconfig-1-') and row['workload_namespace'] == 'dedicated'


def test_documented_rbac_example_matches_generated_permissions():
    from pathlib import Path
    import yaml
    example = yaml.safe_load((Path(__file__).resolve().parents[1] / 'docs/cluster-setup/serveit-scoped-rbac-example.yaml').read_text())
    generated = cluster_permissions.scoped_rbac_manifest('alice', 'serveit-alice')
    def normalize(items, kind):
        role = next(x for x in items if x['kind'] == kind)
        return {(group, resource, tuple(sorted(rule['verbs'])), tuple(sorted(rule.get('resourceNames', []))))
                for rule in role['rules'] for group in rule['apiGroups'] for resource in rule['resources']}
    assert normalize(example['items'], 'ClusterRole') == normalize(generated['items'], 'ClusterRole')
    assert normalize(example['items'], 'Role') == normalize(generated['items'], 'Role')


def test_scoped_reviews_cover_monitoring_namespace(monkeypatch):
    seen = []
    def run(cmd, **kwargs):
        attrs = json.loads(kwargs['input'])['spec']['resourceAttributes']
        seen.append(attrs)
        return subprocess.CompletedProcess(cmd, 0, json.dumps({'status': {'allowed': True}}), '')
    monkeypatch.setattr(cluster_permissions.subprocess, 'run', run)
    report = cluster_permissions.check_cluster_permissions('apiVersion: v1', workload_namespace='dedicated')
    assert not report['missing']
    mon = [x for x in seen if x.get('namespace') == 'openshift-monitoring']
    assert {x['resource'] for x in mon} == {'services', 'endpoints', 'pods'}
    assert any(x['resource'] == 'pods' and x.get('subresource') == 'portforward' and x['verb'] == 'create' for x in mon)
    assert all(x['verb'] in ('get', 'list', 'create') for x in mon)


def test_scoped_manifest_grants_read_only_monitoring_access():
    items = cluster_permissions.scoped_rbac_manifest('system:serviceaccount:dedicated:client', 'dedicated')['items']
    roles = [i for i in items if i['kind'] == 'Role' and i['metadata']['namespace'] == 'openshift-monitoring']
    assert len(roles) == 1
    rules = roles[0]['rules']
    assert all('secrets' not in r['resources'] for r in rules)
    assert any(r['resources'] == ['pods/portforward'] and r['verbs'] == ['create'] for r in rules)
    assert all(set(r['verbs']) <= {'get', 'list', 'create'} for r in rules)
    bindings = [i for i in items if i['kind'] == 'RoleBinding' and i['metadata']['namespace'] == 'openshift-monitoring']
    assert len(bindings) == 1
    assert bindings[0]['roleRef']['name'] == roles[0]['metadata']['name']
    assert bindings[0]['subjects'][0]['name'] == 'system:serviceaccount:dedicated:client'
    # the rest of the manifest is unchanged in shape
    assert sum(1 for i in items if i['kind'] == 'ClusterRoleBinding') == 1


def test_monitoring_discovery_falls_back_to_namespace_scope(monkeypatch):
    import json as _json
    from core.orchestrator import runner as runner_mod

    calls = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        if '-A' in cmd:
            return subprocess.CompletedProcess(cmd, 1, '', 'forbidden cluster-scope')
        payload = {'items': [
            {'metadata': {'name': 'thanos-querier', 'namespace': 'openshift-monitoring'},
             'spec': {'ports': [{'port': 9091, 'name': 'https'}]}},
            {'metadata': {'name': 'prometheus-user-workload', 'namespace': 'openshift-user-workload-monitoring'},
             'spec': {'ports': [{'port': 9090, 'name': 'web'}]}},
        ]}
        return subprocess.CompletedProcess(cmd, 0, _json.dumps(payload), '')

    monkeypatch.setattr(runner_mod.subprocess, 'run', run)
    services, warnings = runner_mod._discover_monitoring_services({})
    assert ('openshift-monitoring', 'thanos-querier', 9091, 'https') in services
    assert ('openshift-user-workload-monitoring', 'prometheus-user-workload', 9090, 'web') in services
    assert any('falling back' in w for w in warnings)
    assert '-A' in calls[0] and any('-n' in c and 'openshift-monitoring' in c for c in calls[1:])


def test_monitoring_discovery_prefers_cluster_scope(monkeypatch):
    import json as _json
    from core.orchestrator import runner as runner_mod

    calls = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        payload = {'items': [
            {'metadata': {'name': 'thanos-querier', 'namespace': 'openshift-monitoring'},
             'spec': {'ports': [{'port': 9091, 'name': 'https'}]}},
        ]}
        return subprocess.CompletedProcess(cmd, 0, _json.dumps(payload), '')

    monkeypatch.setattr(runner_mod.subprocess, 'run', run)
    services, warnings = runner_mod._discover_monitoring_services({})
    assert services == [('openshift-monitoring', 'thanos-querier', 9091, 'https')]
    assert warnings == []
    assert len(calls) == 1 and '-A' in calls[0]
