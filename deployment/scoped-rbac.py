#!/usr/bin/env python3
"""Print administrator-applied RBAC for one user and dedicated namespace."""

import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from launcher.cluster_permissions import scoped_rbac_manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--user', required=True, help='OpenShift username')
    parser.add_argument('--namespace', required=True, help='Pre-created dedicated workload namespace')
    parser.add_argument('--enable-inference-prereqs', action='store_true',
                        help='Also grant namespace modelserver SCC and EPP delegated authentication (OpenShift admin)')
    args = parser.parse_args()
    if len(args.namespace) > 63 or not re.fullmatch(r'[a-z0-9](?:[-a-z0-9]*[a-z0-9])?', args.namespace):
        parser.error('namespace must be a Kubernetes DNS label')
    manifest = scoped_rbac_manifest(args.user, args.namespace)
    # P1-D2 RBAC scope-down warning: deployment templates now use minimal ClusterRole
    # (nodes/storageclasses/deviceclasses/sriovnetworknodepolicies/customresourcedefinitions get/list only).
    # This manifest retains broader scoped permissions for backward compat. If the
    # deployment ClusterRole is too restrictive for local instance provisioning
    # (e.g. namespaces create, SCC use), use this scoped manifest or the launcher
    # --allow-local-provisioning flag. Documented minimal set is in
    # deployment/templates/rbac.yaml.j2 and rbac-launcher.yaml.j2 comments.
    print(
        "WARNING: deployment RBAC has been scoped to minimal cluster reads "
        "(nodes/storageclasses/deviceclasses/sriovnetworknodepolicies/customresourcedefinitions get/list only); "
        "secrets/SCCs/persistentvolumes with create/delete removed. "
        "If local provisioning fails, extend ClusterRole or use launcher mode with "
        "--allow-local-provisioning. See docs/cluster-setup/serveit-scoped-rbac-example.yaml.",
        file=sys.stderr,
    )
    if args.enable_inference_prereqs:
        namespace = args.namespace
        suffix = manifest['items'][0]['metadata']['name'].removeprefix('serveit-scoped-')
        manifest['items'].append({
            'apiVersion': 'security.openshift.io/v1', 'kind': 'SecurityContextConstraints',
            'metadata': {'name': 'serveit-modelserver-' + suffix},
            'allowHostDirVolumePlugin': True, 'allowHostIPC': False,
            'allowHostNetwork': False, 'allowHostPID': True, 'allowHostPorts': False,
            'allowPrivilegedContainer': True,
            'allowedCapabilities': ['IPC_LOCK', 'SYS_RAWIO', 'SYS_RESOURCE'],
            'fsGroup': {'type': 'RunAsAny'}, 'runAsUser': {'type': 'RunAsAny'},
            'seLinuxContext': {'type': 'RunAsAny'}, 'supplementalGroups': {'type': 'RunAsAny'},
            'users': ['system:serviceaccount:' + namespace + ':llm-d-modelserver'], 'volumes': ['*'],
        })
        manifest['items'].append({
            'apiVersion': 'rbac.authorization.k8s.io/v1', 'kind': 'ClusterRoleBinding',
            'metadata': {'name': 'serveit-epp-auth-' + suffix},
            'roleRef': {'apiGroup': 'rbac.authorization.k8s.io', 'kind': 'ClusterRole', 'name': 'system:auth-delegator'},
            'subjects': [{'kind': 'ServiceAccount', 'name': 'gaie-' + arch + '-epp', 'namespace': namespace}
                         for arch in ('aggregated', 'ep', 'pd')],
        })
    print(json.dumps(manifest, indent=2))


if __name__ == '__main__':
    main()
