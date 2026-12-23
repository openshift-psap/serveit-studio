"""Check remote-cluster permissions without creating workload resources."""

import json
import os
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone


# These permissions cover the current remote provisioner and its namespaced
# runner Role. Namespaced permissions are checked cluster-wide because the
# workload namespace has not been created yet. OpenShift privilege-escalation
# checks and admission policies can still reject individual operations.
CLUSTER_CHECKS = {
    ('', 'namespaces'): ('get', 'list', 'create', 'delete', 'patch'),
    ('', 'nodes'): ('get', 'list'),
    ('', 'persistentvolumes'): ('get', 'list'),
    ('storage.k8s.io', 'storageclasses'): ('get', 'list'),
    ('apiextensions.k8s.io', 'customresourcedefinitions'): ('get', 'list'),
    ('rbac.authorization.k8s.io', 'clusterrolebindings'): ('get', 'create', 'patch', 'delete'),
    ('rbac.authorization.k8s.io', 'clusterroles'): ('get',),
    ('security.openshift.io', 'securitycontextconstraints'): ('get', 'create', 'patch', 'delete', 'use'),
}

NAMESPACE_CHECKS = {
    ('', 'pods'): ('get', 'list', 'create', 'delete', 'patch', 'watch'),
    ('', 'pods/log'): ('get',),
    ('', 'pods/exec'): ('create',),
    ('', 'pods/portforward'): ('create',),
    ('', 'services'): ('get', 'list', 'create', 'delete', 'patch'),
    ('', 'services/proxy'): ('get', 'create'),
    ('', 'persistentvolumeclaims'): ('get', 'list', 'create', 'delete', 'patch'),
    ('', 'serviceaccounts'): ('get', 'list', 'create', 'delete', 'patch'),
    ('', 'serviceaccounts/token'): ('create',),
    ('', 'configmaps'): ('get', 'list', 'create', 'delete', 'patch'),
    ('', 'secrets'): ('get', 'list', 'create', 'delete', 'patch'),
    ('', 'endpoints'): ('get', 'list'),
    ('apps', 'deployments'): ('get', 'list', 'create', 'delete', 'patch', 'update'),
    ('apps', 'daemonsets'): ('get', 'list', 'create', 'delete', 'patch', 'update'),
    ('apps', 'statefulsets'): ('get', 'list', 'create', 'delete', 'patch', 'update'),
    ('batch', 'jobs'): ('get', 'list', 'create', 'delete', 'patch', 'watch'),
    ('rbac.authorization.k8s.io', 'roles'): ('get', 'list', 'create', 'delete', 'patch'),
    ('rbac.authorization.k8s.io', 'rolebindings'): ('get', 'list', 'create', 'delete', 'patch'),
    ('leaderworkerset.x-k8s.io', 'leaderworkersets'): ('get', 'list', 'create', 'delete', 'patch', 'update'),
    ('inference.networking.k8s.io', 'inferencepools'): ('get', 'list', 'create', 'delete', 'patch', 'watch'),
    ('gateway.networking.k8s.io', 'gateways'): ('get', 'list', 'create', 'delete', 'patch'),
    ('gateway.networking.k8s.io', 'httproutes'): ('get', 'list', 'create', 'delete', 'patch'),
    ('networking.istio.io', 'destinationrules'): ('get', 'list', 'create', 'delete', 'patch'),
    ('resource.k8s.io', 'resourceclaims'): ('get', 'list', 'create', 'delete', 'patch', 'update'),
    ('resource.k8s.io', 'resourceclaimtemplates'): ('get', 'list', 'create', 'delete', 'patch', 'update'),
    ('resource.k8s.io', 'deviceclasses'): ('get', 'list'),
    ('k8s.cni.cncf.io', 'network-attachment-definitions'): ('get', 'list'),
    ('sriov.openshift.io', 'sriovnetworknodepolicies'): ('get', 'list'),
    ('monitoring.coreos.com', 'podmonitors'): ('get', 'list', 'create', 'delete', 'patch'),
    ('monitoring.coreos.com', 'servicemonitors'): ('get', 'list', 'create', 'delete', 'patch'),
}

# Scoped mode uses a pre-provisioned, dedicated namespace. Cluster-wide reads
# are limited to inventory data; all workload writes are namespace-bound.
SCOPED_CLUSTER_CHECKS = {
    ('', 'nodes'): ('list',),
    ('', 'pods'): ('list',),
    ('', 'persistentvolumes'): ('list',),
    ('', 'persistentvolumeclaims'): ('list',),
    ('', 'configmaps'): ('get',),
    ('apps', 'daemonsets'): ('list',),
    ('apps', 'deployments'): ('list',),
    ('storage.k8s.io', 'storageclasses'): ('list',),
    ('resource.k8s.io', 'resourceclaims'): ('list',),
    ('apiextensions.k8s.io', 'customresourcedefinitions'): ('get',),
    ('resource.k8s.io', 'deviceclasses'): ('list',),
}

SCOPED_NAMESPACE_CHECKS = {
    ('', 'pods'): ('get', 'list', 'create', 'delete', 'patch', 'watch'),
    ('', 'pods/log'): ('get',),
    ('', 'pods/exec'): ('create',),
    ('', 'services'): ('get', 'list', 'create', 'delete', 'patch'),
    ('', 'services/proxy'): ('get', 'create'),
    ('', 'persistentvolumeclaims'): ('get', 'list', 'create', 'delete', 'patch'),
    ('', 'serviceaccounts'): ('get', 'list', 'create', 'delete', 'patch'),
    ('', 'configmaps'): ('get', 'list', 'create', 'delete', 'patch'),
    ('', 'secrets'): ('get', 'list', 'create', 'delete', 'patch'),
    ('', 'endpoints'): ('get', 'list'),
    ('apps', 'deployments'): ('get', 'list', 'create', 'delete', 'patch', 'update'),
    ('apps', 'daemonsets'): ('get', 'list', 'create', 'delete', 'patch', 'update'),
    ('apps', 'statefulsets'): ('get', 'list', 'create', 'delete', 'patch', 'update'),
    ('batch', 'jobs'): ('get', 'list', 'create', 'delete', 'patch', 'watch'),
    ('rbac.authorization.k8s.io', 'roles'): ('get', 'list', 'create', 'delete', 'patch'),
    ('rbac.authorization.k8s.io', 'rolebindings'): ('get', 'list', 'create', 'delete', 'patch'),
    ('leaderworkerset.x-k8s.io', 'leaderworkersets'): ('get', 'list', 'create', 'delete', 'patch', 'update'),
    ('inference.networking.k8s.io', 'inferencepools'): ('get', 'list', 'create', 'delete', 'patch', 'watch'),
    ('gateway.networking.k8s.io', 'gateways'): ('get', 'list', 'create', 'delete', 'patch'),
    ('gateway.networking.k8s.io', 'httproutes'): ('get', 'list', 'create', 'delete', 'patch'),
    ('route.openshift.io', 'routes'): ('get', 'list', 'create', 'delete', 'patch'),
    ('networking.istio.io', 'destinationrules'): ('get', 'list', 'create', 'delete', 'patch'),
    ('resource.k8s.io', 'resourceclaims'): ('get', 'list', 'create', 'delete', 'patch', 'update'),
    ('resource.k8s.io', 'resourceclaimtemplates'): ('get', 'list', 'create', 'delete', 'patch', 'update'),
    ('monitoring.coreos.com', 'podmonitors'): ('get', 'list', 'create', 'delete', 'patch'),
    ('k8s.cni.cncf.io', 'network-attachment-definitions'): ('get', 'list'),
}

# EPP profiling and monitoring require tokens for these known identities;
# service-account based deployments also need to renew their own token.
SCOPED_TOKEN_ACCOUNTS = ('default', 'gaie-aggregated-epp', 'gaie-ep-epp', 'gaie-pd-epp')

# Metrics collection (vLLM Metrics tab, EPP tuning, DCGM panels) reads the
# platform monitoring stack on the target cluster. Scoped instances get a
# namespace-scoped grant in openshift-monitoring — discover thanos-querier /
# prometheus-k8s, port-forward to them, and read metrics — nothing else.
SCOPED_MONITORING_NAMESPACE = 'openshift-monitoring'
SCOPED_MONITORING_CHECKS = {
    ('', 'services'): ('get', 'list'),
    ('', 'endpoints'): ('get', 'list'),
    ('', 'pods'): ('get', 'list'),
    ('', 'pods/portforward'): ('create',),
}


class PermissionCheckError(ValueError):
    def __init__(self, report):
        self.report = report
        missing = report['missing']
        super().__init__(f"Cluster permission check failed: {len(missing)} required permissions are missing or unverified")


def reserved_namespace(name: str) -> bool:
    """OpenShift / Kubernetes system and shared infra namespaces users must not select."""
    if not name:
        return False
    if name == 'openshift' or name.startswith('openshift-'):
        return True
    return name in ('default', 'kube-system', 'kube-public', 'kube-node-lease',
                    'kube-dns', 'kube-proxy', 'kube-flannel', 'kube-apiserver',
                    'kube-controller-manager', 'kube-scheduler', 'local-path-storage',
                    'cert-manager', 'metallb-system', 'longhorn-system', 'istio-system',
                    'ingress-nginx', 'monitoring', 'cattle-system', 'redhat-operators',
                    'rook-ceph', 'keda', 'operators', 'redhat-operators-managed',
                    'kube-storage', 'tigera-operator', 'calico-system', 'flux-system',
                    'argo', 'argo-rollouts', 'tekton-pipelines', 'velero')


def check_cluster_permissions(kubeconfig_data: str, proxy: str = None, workload_namespace: str = None) -> dict:
    """Check each required verb, returning every denial and review failure."""
    cluster_checks = SCOPED_CLUSTER_CHECKS if workload_namespace else CLUSTER_CHECKS
    namespace_checks = SCOPED_NAMESPACE_CHECKS if workload_namespace else NAMESPACE_CHECKS
    checks = [(group, resource, verb, None) for group, resource in cluster_checks
              for verb in cluster_checks[(group, resource)]]
    checks += [(group, resource, verb, workload_namespace) for group, resource in namespace_checks
               for verb in namespace_checks[(group, resource)]]
    if workload_namespace:
        checks += [(group, resource, verb, SCOPED_MONITORING_NAMESPACE)
                   for (group, resource), verbs in SCOPED_MONITORING_CHECKS.items()
                   for verb in verbs]
    if workload_namespace:
        checks += [('', 'serviceaccounts/token', 'create', workload_namespace, name)
                   for name in SCOPED_TOKEN_ACCOUNTS]
    env = os.environ.copy()
    if proxy:
        env['HTTPS_PROXY'] = proxy
        env['https_proxy'] = proxy
    with tempfile.NamedTemporaryFile(mode='w', suffix='.kubeconfig') as tmp:
        tmp.write(kubeconfig_data)
        tmp.flush()

        def review(check):
            group, resource, verb, namespace, *name = check
            identity = {'group': group, 'resource': resource, 'verb': verb,
                        **({'namespace': namespace} if namespace else {}),
                        **({'name': name[0]} if name else {})}
            base, _, subresource = resource.partition('/')
            attrs = {'group': group, 'resource': base, 'verb': verb}
            if namespace:
                attrs['namespace'] = namespace
            if subresource:
                attrs['subresource'] = subresource
            if name:
                attrs['name'] = name[0]
            body = {'apiVersion': 'authorization.k8s.io/v1', 'kind': 'SelfSubjectAccessReview',
                    'spec': {'resourceAttributes': attrs}}
            try:
                response = subprocess.run(['kubectl', '--kubeconfig', tmp.name, 'create', '--validate=false', '-f', '-', '-o', 'json',
                                           '--request-timeout=15s'], input=json.dumps(body), capture_output=True,
                                          text=True, timeout=20, env=env)
                if response.returncode != 0:
                    return {**identity, 'status': 'unverified'}
                status = json.loads(response.stdout).get('status', {})
                if status.get('allowed') is True and not status.get('evaluationError'):
                    return None
                return {**identity, 'status': 'unverified' if status.get('evaluationError') else 'denied'}
            except (OSError, ValueError, subprocess.TimeoutExpired):
                return {**identity, 'status': 'unverified'}

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = [future.result() for future in as_completed([pool.submit(review, check) for check in checks])]
    missing = sorted((item for item in results if item), key=lambda x: (x['group'], x['resource'], x['verb']))
    return {'checked_at': datetime.now(timezone.utc).isoformat(), 'checked': len(checks),
            'allowed': len(checks) - len(missing), 'missing': missing,
            'scope': f'cluster inventory and namespace {workload_namespace}' if workload_namespace else 'cluster-wide and all workload namespaces'}


def require_cluster_permissions(kubeconfig_data: str, proxy: str = None, workload_namespace: str = None) -> dict:
    if workload_namespace and reserved_namespace(workload_namespace):
        raise PermissionCheckError({'missing': [{'resource': 'namespace',
                                                  'namespace': workload_namespace,
                                                  'status': 'reserved'}],
                                    'scope': 'dedicated namespace'})
    report = check_cluster_permissions(kubeconfig_data, proxy, workload_namespace)
    if report['missing']:
        raise PermissionCheckError(report)
    return report


def discover_workload_namespaces(kubeconfig_data: str, proxy: str = None, max_candidates: int = 200,
                                   launcher_namespace: str = None) -> dict:
    """Discover visible projects and verify every required scoped permission.

    Openshift project listing is already filtered by authorization. A standard
    namespace list is a fallback for non-OpenShift clusters; the kubeconfig's
    selected namespace remains usable if listing is not granted.
    """
    import re
    import yaml
    try:
        cfg = yaml.safe_load(kubeconfig_data) or {}
        context = next((x for x in cfg.get('contexts', []) if x.get('name') == cfg.get('current-context')), {})
        configured = (context.get('context') or {}).get('namespace')
    except (ValueError, TypeError, yaml.YAMLError):
        configured = None
    env = os.environ.copy()
    if proxy:
        env['HTTPS_PROXY'] = env['https_proxy'] = proxy
    candidates = set()
    if configured:
        candidates.add(configured)
    source = 'context'
    listing_succeeded = False
    with tempfile.NamedTemporaryFile(mode='w', suffix='.kubeconfig') as tmp:
        tmp.write(kubeconfig_data)
        tmp.flush()
        for resource in ('projects.project.openshift.io', 'namespaces'):
            try:
                response = subprocess.run(['kubectl', '--kubeconfig', tmp.name, 'get', resource,
                    '-o', 'json', '--request-timeout=10s'], capture_output=True, text=True, timeout=15, env=env)
                if response.returncode == 0:
                    payload = json.loads(response.stdout)
                    candidates.update(item.get('metadata', {}).get('name', '') for item in payload.get('items', []))
                    if payload.get('metadata', {}).get('continue'):
                        raise ValueError('Namespace discovery returned a partial list; specify workload_namespace explicitly')
                    source = 'projects' if resource.startswith('projects') else 'namespaces'
                    listing_succeeded = True
                    break
            except (OSError, json.JSONDecodeError, subprocess.TimeoutExpired):
                continue
    candidates = sorted(n for n in candidates if isinstance(n, str) and len(n) <= 63
                        and re.fullmatch(r'[a-z0-9](?:[-a-z0-9]*[a-z0-9])?', n)
                        and not reserved_namespace(n)
                        and (not launcher_namespace or n != launcher_namespace))
    if not candidates and not listing_succeeded:
        raise ValueError('Unable to list projects or namespaces and the kubeconfig has no current namespace. Enter a dedicated namespace manually or ask your administrator for listing access.')
    if len(candidates) > max_candidates:
        raise ValueError(f'Too many visible namespaces ({len(candidates)}); provide workload_namespace explicitly')
    eligible = []
    with ThreadPoolExecutor(max_workers=min(4, max(1, len(candidates)))) as pool:
        futures = {pool.submit(check_cluster_permissions, kubeconfig_data, proxy, n): n for n in candidates}
        for future in as_completed(futures):
            result = future.result()
            if not result['missing']:
                eligible.append({'name': futures[future], 'checked': result['checked']})
    return {'namespaces': sorted(eligible, key=lambda x: x['name']), 'candidates_checked': len(candidates),
            'source': source}


def scoped_rbac_manifest(username: str, namespace: str) -> dict:
    """Administrator-applied RBAC for a dedicated workload namespace.

    Workload pod creation/exec is intentionally limited to this namespace and
    remains powerful there. Cluster inventory access does not include Secrets.
    """
    import hashlib
    if not username or not namespace:
        raise ValueError('Username and namespace are required')
    suffix = hashlib.sha256((username + '\0' + namespace).encode()).hexdigest()[:12]
    name = 'serveit-scoped-' + suffix
    cluster_rules = [
        {'apiGroups': [''], 'resources': ['nodes', 'pods', 'persistentvolumes', 'persistentvolumeclaims', 'configmaps'], 'verbs': ['get', 'list']},
        {'apiGroups': ['apps'], 'resources': ['daemonsets', 'deployments'], 'verbs': ['get', 'list']},
        {'apiGroups': ['storage.k8s.io'], 'resources': ['storageclasses'], 'verbs': ['get', 'list']},
        {'apiGroups': ['resource.k8s.io'], 'resources': ['resourceclaims', 'resourceclaimtemplates', 'deviceclasses', 'resourceslices'], 'verbs': ['get', 'list']},
        {'apiGroups': ['apiextensions.k8s.io'], 'resources': ['customresourcedefinitions'], 'verbs': ['get', 'list']},
        {'apiGroups': ['operators.coreos.com'], 'resources': ['clusterserviceversions'], 'verbs': ['get', 'list']},
        {'apiGroups': ['mellanox.com'], 'resources': ['nicclusterpolicies'], 'verbs': ['get', 'list']},
        {'apiGroups': ['operator.istio.io'], 'resources': ['istios'], 'verbs': ['get', 'list']},
        {'apiGroups': ['config.openshift.io'], 'resources': ['infrastructures', 'clusterversions'], 'verbs': ['get', 'list']},
        {'apiGroups': ['sriov.openshift.io'], 'resources': ['sriovnetworknodepolicies'], 'verbs': ['get', 'list']},
    ]
    scoped_rules = [{'apiGroups': [group], 'resources': [resource], 'verbs': list(verbs)}
                    for (group, resource), verbs in SCOPED_NAMESPACE_CHECKS.items()]
    # The application creates narrowly scoped Roles/RoleBindings for its EPP
    # and modelserver. Admission requires the caller already holds their verbs.
    scoped_rules += [
        {'apiGroups': [''], 'resources': ['serviceaccounts/token'], 'verbs': ['create'],
         'resourceNames': list(SCOPED_TOKEN_ACCOUNTS)},
        # OpenShift's project API only lists namespaces for which the user can
        # get the corresponding Project; this is read-only and namespace-bound.
        {'apiGroups': ['project.openshift.io'], 'resources': ['projects'], 'verbs': ['get']},
        {'apiGroups': [''], 'resources': ['namespaces'], 'verbs': ['get']},
        {'apiGroups': ['inference.networking.x-k8s.io', 'llm-d.ai'],
         'resources': ['inferenceobjectives', 'inferencemodelrewrites'], 'verbs': ['get', 'list', 'watch']},
    ]
    prefix = 'system:serviceaccount:' + namespace + ':'
    if username.startswith(prefix):
        account = username[len(prefix):]
        if account and account not in SCOPED_TOKEN_ACCOUNTS:
            scoped_rules.append({'apiGroups': [''], 'resources': ['serviceaccounts/token'],
                                 'resourceNames': [account], 'verbs': ['create']})
    monitoring_name = 'serveit-monitoring-' + suffix
    monitoring_rules = [{'apiGroups': [group], 'resources': [resource], 'verbs': list(verbs)}
                        for (group, resource), verbs in SCOPED_MONITORING_CHECKS.items()]
    subject = [{'kind': 'User', 'name': username, 'apiGroup': 'rbac.authorization.k8s.io'}]
    return {'apiVersion': 'v1', 'kind': 'List', 'items': [
        {'apiVersion': 'rbac.authorization.k8s.io/v1', 'kind': 'ClusterRole',
         'metadata': {'name': name}, 'rules': cluster_rules},
        {'apiVersion': 'rbac.authorization.k8s.io/v1', 'kind': 'ClusterRoleBinding',
         'metadata': {'name': name}, 'subjects': subject,
         'roleRef': {'apiGroup': 'rbac.authorization.k8s.io', 'kind': 'ClusterRole', 'name': name}},
        {'apiVersion': 'rbac.authorization.k8s.io/v1', 'kind': 'Role',
         'metadata': {'name': name, 'namespace': namespace}, 'rules': scoped_rules},
        {'apiVersion': 'rbac.authorization.k8s.io/v1', 'kind': 'RoleBinding',
         'metadata': {'name': name, 'namespace': namespace}, 'subjects': subject,
         'roleRef': {'apiGroup': 'rbac.authorization.k8s.io', 'kind': 'Role', 'name': name}},
        # Namespace-scoped read access to the platform monitoring stack for
        # metrics collection (thanos-querier / prometheus-k8s discovery and
        # port-forward). No write access, no Secret access.
        {'apiVersion': 'rbac.authorization.k8s.io/v1', 'kind': 'Role',
         'metadata': {'name': monitoring_name, 'namespace': SCOPED_MONITORING_NAMESPACE},
         'rules': monitoring_rules},
        {'apiVersion': 'rbac.authorization.k8s.io/v1', 'kind': 'RoleBinding',
         'metadata': {'name': monitoring_name, 'namespace': SCOPED_MONITORING_NAMESPACE},
         'subjects': subject,
         'roleRef': {'apiGroup': 'rbac.authorization.k8s.io', 'kind': 'Role',
                     'name': monitoring_name}},
    ]}
