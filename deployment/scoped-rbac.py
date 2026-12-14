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
    args = parser.parse_args()
    if len(args.namespace) > 63 or not re.fullmatch(r'[a-z0-9](?:[-a-z0-9]*[a-z0-9])?', args.namespace):
        parser.error('namespace must be a Kubernetes DNS label')
    print(json.dumps(scoped_rbac_manifest(args.user, args.namespace), indent=2))


if __name__ == '__main__':
    main()
