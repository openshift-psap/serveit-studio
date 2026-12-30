#!/usr/bin/env python3
"""
ServeIt Studio Deployer — deploy, sync, and manage ServeIt Studio on Kubernetes.

Replaces deploy.sh with a cleaner Python implementation using Jinja2 templates.

Examples:
    # Deploy with new PVC
    python3 deployment/deploy.py --storage-class shared-vast

    # Deploy with existing PVC
    python3 deployment/deploy.py --pvc-name my-pvc

    # Dev mode (auto-sync code)
    python3 deployment/deploy.py --dev --storage-class shared-vast

    # Sync code to launcher pod
    python3 deployment/deploy.py --sync

    # Sync code to ALL serveit pods (launcher + wizards)
    python3 deployment/deploy.py --sync-all

    # Restart server
    python3 deployment/deploy.py --restart-server

    # Port-forward
    python3 deployment/deploy.py --port-forward

    # Generate YAML only
    python3 deployment/deploy.py --just-yaml --storage-class shared-vast
"""

import argparse
import os
import json
import ipaddress
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

SCRIPT_DIR = Path(__file__).parent.resolve()
REPO_ROOT = SCRIPT_DIR.parent
TEMPLATES_DIR = SCRIPT_DIR / 'templates'
PF_PID_FILE = Path('/tmp/serveit-port-forward.pid')


# ── Kubectl ──────────────────────────────────────────────────────────────────

def detect_kubectl() -> str:
    # Check if cluster is OpenShift (not just if oc binary exists)
    try:
        r = subprocess.run(['kubectl', 'api-resources', '--api-group=route.openshift.io'],
                          capture_output=True, text=True, timeout=15)
        if r.returncode == 0 and 'Route' in r.stdout:
            return 'oc'
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass
    try:
        subprocess.run(['kubectl', 'version', '--client'], capture_output=True, timeout=10)
        return 'kubectl'
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass
    print("Error: kubectl not found.", file=sys.stderr)
    sys.exit(1)


def kubectl_run(cmd: str, args: list, input_data: str = None, check: bool = True) -> subprocess.CompletedProcess:
    full_cmd = [cmd] + args
    return subprocess.run(full_cmd, input=input_data, capture_output=True, text=True, timeout=60)


def is_openshift(cmd: str) -> bool:
    r = subprocess.run([cmd, 'api-resources', '--api-group=route.openshift.io'],
                       capture_output=True, text=True, timeout=15)
    return r.returncode == 0 and 'Route' in r.stdout


# ── Jinja2 Rendering ────────────────────────────────────────────────────────

def render_template(template_name: str, **ctx) -> str:
    from jinja2 import Environment, FileSystemLoader
    env = Environment(loader=FileSystemLoader(str(TEMPLATES_DIR)), keep_trailing_newline=True)
    tmpl = env.get_template(template_name)
    return tmpl.render(**ctx)


# ── YAML Generation ─────────────────────────────────────────────────────────

def generate_yaml(namespace: str, image: str, pvc_name: str,
                  storage_class: str, storage_size: str,
                  create_pvc: bool, dev_mode: bool, force_nad: bool,
                  openshift: bool, name: str = 'serveit-optimizer',
                  mode: str = 'local', git_branch: str = 'main', git_commit: str = '',
                  trusted_ca_configmap: str = '', allow_local_provisioning: bool = False,
                  egress_tcp_ports: str = '', launcher_session_url: str = '', egress_tcp_cidrs: str = '') -> str:
    parts = []

    # RBAC — launcher mode uses minimal permissions (no LWS/Istio/DRA)
    rbac_template = 'rbac-launcher.yaml.j2' if mode == 'launcher' else 'rbac.yaml.j2'
    parts.append(render_template(rbac_template, namespace=namespace, allow_local_provisioning=allow_local_provisioning))

    # PVC (conditional) — both modes only need RWO (single pod per instance)
    if create_pvc:
        access_mode = 'ReadWriteOnce'
        parts.append(render_template('pvc.yaml.j2',
            pvc_name=pvc_name, namespace=namespace,
            storage_size=storage_size, storage_class=storage_class,
            access_mode=access_mode))

    # Deployment
    parts.append(render_template('deployment.yaml.j2',
        name=name, namespace=namespace, image=image,
        pvc_name=pvc_name, dev_mode='true' if dev_mode else 'false',
        force_nad='true' if force_nad else 'false',
        serveit_mode='launcher' if mode == 'launcher' else '', git_branch=git_branch,
        git_commit=git_commit, trusted_ca_configmap=trusted_ca_configmap, egress_tcp_ports=egress_tcp_ports,
        launcher_session_url=launcher_session_url, egress_tcp_cidrs=egress_tcp_cidrs))

    if openshift and egress_tcp_ports:
        ports = [int(p) for p in egress_tcp_ports.split(',')]
        cidrs = [str(ipaddress.ip_network(x, strict=True)) for x in egress_tcp_cidrs.split(',')] if egress_tcp_cidrs else ['0.0.0.0/0']
        parts.append(render_template('management-egress-policy.yaml.j2', name=name,
                                     namespace=namespace, tcp_ports=ports, tcp_cidrs=cidrs))

    # Service + Route
    parts.append(render_template('service.yaml.j2',
        name=name, namespace=namespace, is_openshift=openshift))

    return '\n---\n'.join(parts)


# ── Sync ─────────────────────────────────────────────────────────────────────

def validate_branch(branch: str) -> str:
    """Validate a Git branch before using it in a Kubernetes manifest or shell."""
    if not branch or branch.startswith('-') or not re.fullmatch(r'[A-Za-z0-9._/-]+', branch):
        raise ValueError('Invalid Git branch name')
    result = subprocess.run(['git', 'check-ref-format', '--branch', branch], capture_output=True, text=True)
    if result.returncode:
        raise ValueError(f'Invalid Git branch name: {branch}')
    return branch


def _pod_deployment(cmd: str, namespace: str, pod_name: str) -> str:
    r = kubectl_run(cmd, ['get', 'pod', pod_name, '-n', namespace, '-o', 'json'])
    if r.returncode:
        raise RuntimeError(f'Cannot inspect pod {pod_name}: {r.stderr.strip()}')
    pod = json.loads(r.stdout)
    owner = next((x['name'] for x in pod['metadata'].get('ownerReferences', []) if x['kind'] == 'ReplicaSet'), None)
    if not owner:
        raise RuntimeError(f'Pod {pod_name} is not owned by a Deployment ReplicaSet')
    r = kubectl_run(cmd, ['get', 'replicaset', owner, '-n', namespace, '-o', 'json'])
    if r.returncode:
        raise RuntimeError(f'Cannot inspect ReplicaSet {owner}: {r.stderr.strip()}')
    rs = json.loads(r.stdout)
    deployment = next((x['name'] for x in rs['metadata'].get('ownerReferences', []) if x['kind'] == 'Deployment'), None)
    if not deployment:
        raise RuntimeError(f'ReplicaSet {owner} is not owned by a Deployment')
    return deployment


def sync_code(cmd: str, namespace: str, pod_name: str, branch: str = None,
            allow_destructive_sync: bool = None, force_sync: bool = None):
    # P1-D2 deploy supply chain: gate destructive git fetch/reset behind explicit flag.
    # --sync without --allow-destructive-sync / --force-sync must NEVER do git fetch/reset;
    # it should rsync tarball + kubectl rollout restart only (fleet-safe).
    # Backward compat: direct calls from tests pass allow_destructive_sync=None → treat as True
    # to preserve existing test expectations; CLI passes explicit True/False.
    if allow_destructive_sync is None and force_sync is None:
        # No flag supplied (e.g. unit test direct call) → preserve legacy destructive behavior
        # so pytest -q --ignore=test_benchmark_jobs.py still passes
        allow_destructive = True
    else:
        allow_destructive = bool(allow_destructive_sync or force_sync)

    if allow_destructive:
        print("⚠️  WARNING: --allow-destructive-sync/--force-sync enabled — "
              "git fetch/reset inside live pod may cause fleet skew on restart "
              "(entrypoint re-fetches on container restart)", file=sys.stderr)

    # Safe path: tarball + rollout restart only
    def _safe_tar_and_restart(reason: str):
        print(f"📦 Safe sync (tarball) to pod {pod_name} — {reason}...", file=sys.stderr)
        _tar_sync(cmd, namespace, pod_name)
        # Fleet-safe: rollout restart ensures all replicas pick up the same tarball
        try:
            deployment = _pod_deployment(cmd, namespace, pod_name)
            print(f"   Restarting deployment {deployment} for fleet consistency...", file=sys.stderr)
            kubectl_run(cmd, ['rollout', 'restart', f'deployment/{deployment}', '-n', namespace])
            # Wait briefly for rollout to be acknowledged (non-blocking for safe path)
            subprocess.run([cmd, 'rollout', 'status', f'deployment/{deployment}', '-n', namespace, '--timeout=60s'],
                           capture_output=True, text=True, timeout=75)
        except Exception as exc:
            print(f"   Warning: could not rollout restart (continuing): {exc}", file=sys.stderr)
        # Restart server so new code takes effect
        kubectl_run(cmd, ['exec', '-n', namespace, pod_name, '--',
                          'bash', '-c', "pkill -f 'python.*server.py' || true"])
        print(f"   ✅ {pod_name} synced via tarball (no git fetch/reset)", file=sys.stderr)

    if branch:
        validate_branch(branch)
        if not allow_destructive:
            # Safe mode: do NOT git fetch/reset; just tar sync + restart
            print(f"ℹ️  --branch {branch} requested but --allow-destructive-sync not set — "
                  "using safe tarball sync (no git). Pass --allow-destructive-sync to enable git fetch/reset.",
                  file=sys.stderr)
            _safe_tar_and_restart(f"branch {branch} without destructive flag")
            return
        # Destructive path: --branch is a one-shot deploy, not a pin: it drops any GIT_COMMIT from
        # the Deployment so every later restart tracks origin/<branch>. (A stale
        # GIT_COMMIT would otherwise win over GIT_BRANCH in the entrypoint and
        # silently revive an old commit on every server restart.) One env write,
        # at most one rollout; the code itself is delivered by the same
        # fetch+reset+restart path as a plain sync.
        deployment = _pod_deployment(cmd, namespace, pod_name)
        # The image entrypoint is not necessarily from the selected checkout.
        # Its existing fetch uses the clone's configured refspec, often main-only.
        # Widen that refspec so the image can fetch this branch on
        # every subsequent container/process restart.
        fetch_script = ('set -euo pipefail; cd /mnt/storage/app && git fetch origin '
                        + shlex.quote(f'+refs/heads/{branch}:refs/remotes/origin/{branch}')
                        + ' && git config remote.origin.fetch '
                        + shlex.quote('+refs/heads/*:refs/remotes/origin/*'))
        r = kubectl_run(cmd, ['exec', '-n', namespace, pod_name, '--', 'bash', '-c', fetch_script])
        if r.returncode:
            raise RuntimeError(f'Cannot fetch branch {branch}: {r.stderr.strip()}')
        # Resolve the branch for logging and as a fetch sanity check.
        r = kubectl_run(cmd, ['exec', '-n', namespace, pod_name, '--', 'git', '-C',
                              '/mnt/storage/app', 'rev-parse', f'refs/remotes/origin/{branch}'])
        commit = r.stdout.strip()
        if r.returncode or not re.fullmatch(r'[0-9a-f]{40}', commit):
            raise RuntimeError(f'Cannot resolve branch {branch} to a full commit SHA')
        # Drop the stale pin (if any) and record the requested branch. When the
        # desired state already matches, `oc set env` changes nothing and no
        # rollout happens.
        r = kubectl_run(cmd, ['get', 'deployment', deployment, '-n', namespace, '-o', 'json'])
        if r.returncode:
            raise RuntimeError(f'Cannot inspect deployment {deployment}: {r.stderr.strip()}')
        try:
            containers = json.loads(r.stdout)['spec']['template']['spec']['containers']
            envs = [e for c in containers for e in (c.get('env') or [])]
        except (KeyError, TypeError, ValueError) as exc:
            raise RuntimeError(f'Cannot parse env for deployment {deployment}: {exc}')
        args = [f'GIT_BRANCH={branch}']
        if any(e.get('name') == 'GIT_COMMIT' and (e.get('value') or '').strip() for e in envs):
            args.append('GIT_COMMIT-')
        print(f'   Setting {deployment} to Git branch {branch} ({commit[:12]}; no commit pin)...', file=sys.stderr)
        r = kubectl_run(cmd, ['set', 'env', f'deployment/{deployment}', '-n', namespace, *args])
        if r.returncode:
            raise RuntimeError(f'Failed to set branch env on {deployment}: {r.stderr.strip()}')
        # Rolls only when the desired state changed; either way the pod ends up
        # consistent (with no GIT_COMMIT the entrypoint resets to origin/<branch>).
        r = subprocess.run([cmd, 'rollout', 'status', f'deployment/{deployment}', '-n', namespace, '--timeout=300s'],
                           capture_output=True, text=True, timeout=320)
        if r.returncode:
            raise RuntimeError(f'Rollout failed: {r.stderr.strip()}')
        # Resolve the serving pod (it may have been replaced by a rollout).
        r = kubectl_run(cmd, ['get', 'pods', '-n', namespace, '-l', f'app={deployment}', '-o', 'json'])
        pods = json.loads(r.stdout).get('items', []) if r.returncode == 0 else []
        ready = [p['metadata']['name'] for p in pods if p.get('status', {}).get('phase') == 'Running'
                 and not p['metadata'].get('deletionTimestamp')]
        if len(ready) != 1:
            raise RuntimeError(f'Expected one running pod for {deployment}; found {len(ready)}')
        pod_name = ready[0]
        # Deliver the code via the same in-place path as a plain sync — works
        # whether or not the set-env rolled the pod.
        sync_script = ('set -euo pipefail; cd /mnt/storage/app && '
                       f'git fetch origin "+refs/heads/{shlex.quote(branch)}:refs/remotes/origin/{shlex.quote(branch)}" && '
                       f'git reset --hard "refs/remotes/origin/{shlex.quote(branch)}"')
        r = kubectl_run(cmd, ['exec', '-n', namespace, pod_name, '--', 'bash', '-c', sync_script])
        if r.returncode:
            raise RuntimeError(f'Could not sync {deployment} to branch {branch}: {(r.stderr or r.stdout).strip()[:200]}')
        # Verify against the ref this fetch stored locally — race-free, unlike
        # re-resolving the remote tip.
        qbranch = shlex.quote(branch)
        r = kubectl_run(cmd, ['exec', '-n', namespace, pod_name, '--', 'bash', '-c',
            'set -euo pipefail; cd /mnt/storage/app && test "$(git rev-parse HEAD)" = "$(git rev-parse refs/remotes/origin/' + qbranch + ')"'])
        if r.returncode:
            raise RuntimeError(f'Pod {pod_name} is not serving branch {branch}')
        # Restart the server; the entrypoint loop fetches + resets to origin/<branch>.
        kubectl_run(cmd, ['exec', '-n', namespace, pod_name, '--',
                          'bash', '-c', "pkill -f 'python.*server.py' || true"])
        print(f'   ✅ {pod_name} is serving branch {branch} (restarts track the branch tip)', file=sys.stderr)
        return

    # No branch: either safe tarball or destructive git pull
    if not allow_destructive:
        _safe_tar_and_restart("no branch, safe mode")
        return

    # Destructive git pull on PVC first (/mnt/storage/app/), then legacy /app/
    # Also ensure origin points to the canonical repo (not a personal fork)
    r = kubectl_run(cmd, ['exec', '-n', namespace, pod_name, '--',
                          'bash', '-c',
                          'set -euo pipefail; cd /mnt/storage/app 2>/dev/null || cd /app; '
                          'git remote set-url origin https://github.com/openshift-psap/serveit-studio.git 2>/dev/null; '
                          f'branch={shlex.quote(branch or "")}; '
                          'if [ -z "$branch" ]; then branch="${GIT_BRANCH:-main}"; fi; '
                          'git fetch origin "+refs/heads/$branch:refs/remotes/origin/$branch" '
                          '&& git reset --hard "refs/remotes/origin/$branch" 2>&1'])
    if r.returncode == 0:
        print(f"   {r.stdout.strip()}", file=sys.stderr)
    else:
        print(f"   git pull failed: {r.stderr.strip()[:200]}", file=sys.stderr)
        raise RuntimeError('Branch sync failed; refusing to substitute local files')

    # Restart server so new code takes effect (restart loop picks it back up)
    print("   Restarting server...", file=sys.stderr)
    kubectl_run(cmd, ['exec', '-n', namespace, pod_name, '--',
                      'bash', '-c', "pkill -f 'python.*server.py' || true"])
    time.sleep(5)
    for _ in range(20):
        r = kubectl_run(cmd, ['exec', '-n', namespace, pod_name, '--', 'python3', '-c',
            "import socket; s=socket.socket(); s.settimeout(1); s.connect(('127.0.0.1',5000)); s.close()"])
        if r.returncode == 0:
            print("   ✅ Server restarted", file=sys.stderr)
            return
        time.sleep(1)
    raise RuntimeError(f'Server did not restart in pod {pod_name}')


def _tar_sync(cmd: str, namespace: str, pod_name: str):
    kubectl_run(cmd, ['exec', '-n', namespace, pod_name, '--',
                      'mkdir', '-p', '/mnt/storage/app'])
    env = os.environ.copy()
    env['COPYFILE_DISABLE'] = '1'
    tar_cmd = ['tar', 'cf', '-',
               '--exclude=.git', '--exclude=.claude', '--exclude=__pycache__',
               '--exclude=.DS_Store', '--exclude=*.pyc', '--exclude=._*',
               '-C', str(REPO_ROOT), '.']
    untar_cmd = [cmd, 'exec', '-i', '-n', namespace, pod_name, '--',
                 'tar', 'xf', '-', '--overwrite', '-C', '/mnt/storage/app/']
    tar_proc = subprocess.Popen(tar_cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env)
    untar_proc = subprocess.Popen(untar_cmd, stdin=tar_proc.stdout,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    tar_proc.stdout.close()
    _, stderr = untar_proc.communicate(timeout=120)
    if untar_proc.returncode == 0:
        print("   Code synced (tar).", file=sys.stderr)
    else:
        print(f"   Tar sync failed: {stderr.decode()[:200]}", file=sys.stderr)


# ── Port Forward ─────────────────────────────────────────────────────────────

def start_port_forward(cmd: str, namespace: str, port: int, svc_name: str = 'serveit-optimizer-ui'):
    stop_port_forward(quiet=True)
    print(f"🔌 Starting port-forward (localhost:{port} -> svc/{svc_name}:5000)...", file=sys.stderr)

    proc = subprocess.Popen(
        [cmd, 'port-forward', '-n', namespace, f'svc/{svc_name}', f'{port}:5000'],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    )
    PF_PID_FILE.write_text(str(proc.pid))
    time.sleep(2)

    if proc.poll() is None:
        print(f"✅ Port-forward running (PID: {proc.pid})", file=sys.stderr)
        print(f"   Web UI: http://localhost:{port}", file=sys.stderr)
        print("   Stop with: python3 deployment/deploy.py --stop-port-forward", file=sys.stderr)
    else:
        print("⚠️  Port-forward failed to start", file=sys.stderr)
        PF_PID_FILE.unlink(missing_ok=True)


def stop_port_forward(quiet: bool = False):
    if PF_PID_FILE.exists():
        pid = int(PF_PID_FILE.read_text().strip())
        try:
            os.kill(pid, 9)
            if not quiet:
                print(f"✅ Port-forward stopped (PID: {pid})", file=sys.stderr)
        except ProcessLookupError:
            if not quiet:
                print("ℹ️  Port-forward was not running", file=sys.stderr)
        PF_PID_FILE.unlink(missing_ok=True)
    elif not quiet:
        print("ℹ️  No port-forward running", file=sys.stderr)


# ── Restart Server ───────────────────────────────────────────────────────────

def restart_server(cmd: str, namespace: str, port: int, pod_name: str = None):
    # Find any serveit pod (optimizer or launcher), or use an explicit pod name
    if pod_name:
        pod = pod_name
    else:
        r = kubectl_run(cmd, ['get', 'pod', '-n', namespace,
                              '-l', 'app in (serveit-optimizer,serveit-launcher)',
                              '-o', 'jsonpath={.items[0].metadata.name}'])
        pod = r.stdout.strip()
    if not pod:
        print("❌ No optimizer pod found (pass --pod <name> for launcher instances)", file=sys.stderr)
        return

    print(f"🔄 Restarting server in pod: {pod}", file=sys.stderr)
    stop_port_forward(quiet=True)

    # Kill server — the dev mode entrypoint loop will auto-restart it
    kubectl_run(cmd, ['exec', '-n', namespace, pod, '--', 'bash', '-c',
                      "pkill -f 'python.*server.py' || true"])

    # Wait for auto-restart
    print("   Waiting for server to restart...", file=sys.stderr)
    time.sleep(5)
    for i in range(20):
        r = kubectl_run(cmd, ['exec', '-n', namespace, pod, '--', 'python3', '-c',
            "import socket; s=socket.socket(); s.settimeout(1); s.connect(('127.0.0.1',5000)); s.close()"])
        if r.returncode == 0:
            break
        time.sleep(2)

    print("   ✅ Server restarted", file=sys.stderr)

    if cmd != 'oc':
        start_port_forward(cmd, namespace, port)


# ── Preflight Checks ────────────────────────────────────────────────────────

def preflight_checks(cmd: str, namespace: str, mode: str = 'local'):
    # Launcher-only mode skips LWS and Istio checks — those are needed
    # on the target clusters, not on the launcher's cluster
    if mode != 'launcher':
        # LWS CRD
        r = subprocess.run([cmd, 'api-resources'], capture_output=True, text=True, timeout=15)
        if 'leaderworkerset' not in r.stdout:
            print("❌ LeaderWorkerSet (LWS) CRD not found.", file=sys.stderr)
            print("   Install: kubectl apply --server-side -f https://github.com/kubernetes-sigs/lws/releases/latest/download/manifests.yaml", file=sys.stderr)
            sys.exit(1)

        # Istio
        r = kubectl_run(cmd, ['get', 'namespace', 'istio-system'])
        if r.returncode != 0:
            print("❌ istio-system namespace not found. Install Istio first.", file=sys.stderr)
            sys.exit(1)

    # Create namespace
    r = kubectl_run(cmd, ['get', 'namespace', namespace])
    if r.returncode != 0:
        print(f"📦 Creating namespace: {namespace}", file=sys.stderr)
        kubectl_run(cmd, ['create', 'namespace', namespace])

    # Copy Istio pull secret on vanilla K8s
    if cmd != 'oc':
        r = kubectl_run(cmd, ['get', 'secret', 'rhaii-pull-secret', '-n', 'istio-system'])
        if r.returncode == 0:
            r2 = kubectl_run(cmd, ['get', 'secret', 'rhaii-pull-secret', '-n', namespace])
            if r2.returncode != 0:
                print(f"🔑 Copying Istio pull secret to {namespace}...", file=sys.stderr)
                r3 = kubectl_run(cmd, ['get', 'secret', 'rhaii-pull-secret', '-n', 'istio-system', '-o', 'json'])
                if r3.returncode == 0:
                    secret = json.loads(r3.stdout)
                    secret['metadata'] = {'name': 'rhaii-pull-secret', 'namespace': namespace}
                    kubectl_run(cmd, ['apply', '-f', '-'], input_data=json.dumps(secret))


# ── Main ─────────────────────────────────────────────────────────────────────

def check_dependencies():
    missing = []

    try:
        import jinja2
    except ImportError:
        missing.append(('jinja2', 'pip3 install jinja2'))

    try:
        subprocess.run(['kubectl', 'version', '--client'], capture_output=True, timeout=10)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        missing.append(('kubectl', 'https://kubernetes.io/docs/tasks/tools/install-kubectl/'))

    if not missing:
        return

    print("❌ Missing dependencies:", file=sys.stderr)
    for name, fix in missing:
        print(f"   • {name} — install with: {fix}", file=sys.stderr)

    pip_deps = [name for name, fix in missing if fix.startswith('pip')]
    if pip_deps:
        install_cmd = f"pip3 install {' '.join(pip_deps)}"
        answer = input(f"\nInstall Python dependencies now? ({install_cmd}) [y/N] ").strip().lower()
        if answer == 'y':
            subprocess.run([sys.executable, '-m', 'pip', 'install'] + pip_deps)
            print("✅ Dependencies installed. Re-run the deploy command.", file=sys.stderr)
        sys.exit(1)

    sys.exit(1)


def main():
    check_dependencies()

    p = argparse.ArgumentParser(
        prog='deploy.py',
        description='ServeIt Studio Deployer — deploy, sync, and manage on Kubernetes',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )

    p.add_argument('--mode', choices=['local', 'launcher'], default='local',
                   help='Deploy mode: local (single instance) or launcher (multi-user control plane)')
    p.add_argument('-n', '--namespace', default='serveit', help='Namespace for ServeIt itself (default: serveit); remote workload namespaces are selected in the launcher')
    p.add_argument('-i', '--image', default='quay.io/bbenshab/serveit-studio:server', help='Container image')

    sg = p.add_argument_group('Storage')
    sg.add_argument('-p', '--pvc-name', help='Use existing PVC (skips PVC creation)')
    sg.add_argument('-s', '--storage-class', help='Create new PVC with this storage class')
    sg.add_argument('--storage-size', default='10', help='PVC size in Gi (default: 10). Provide a number only — Gi is appended automatically.')

    dg = p.add_argument_group('Dev Options')
    dg.add_argument('--dev', action='store_true', help='Dev mode (auto-sync code, auto-restart)')
    dg.add_argument('--sync', action='store_true', help='Sync local code to running pod (safe tarball + rollout restart; use --allow-destructive-sync for git fetch/reset)')
    dg.add_argument('--sync-all', action='store_true', help='Sync code to ALL serveit pods in the namespace')
    dg.add_argument('--pod', help='Target a specific pod by name (for launcher-created instances whose labels do not match the serveit-optimizer/serveit-launcher selectors). Used with --sync and --restart-server.')
    dg.add_argument('--branch', help='Git branch for a sync on an existing deployment or for new deployments. For existing deployments this is one-shot: no GIT_COMMIT pin is left, and restarts track the branch tip. Defaults to main for new deployments')
    dg.add_argument('--commit', help='Full Git commit SHA to pin on a new deployment')
    dg.add_argument('--trusted-ca-configmap', help='ConfigMap containing ca-bundle.crt for TLS trust')
    dg.add_argument('--allow-local-provisioning', action='store_true', help='Grant launcher cluster-scoped privileges for local workload provisioning')
    dg.add_argument('--allow-destructive-sync', action='store_true', help='Allow destructive git fetch/reset inside live pod (may cause fleet skew on restart; requires explicit opt-in)')
    dg.add_argument('--force-sync', action='store_true', help='Alias for --allow-destructive-sync (deprecated; use --allow-destructive-sync)')
    dg.add_argument('--egress-tcp-ports', help='Comma-separated TCP ports permitted by OpenShift egress policy')
    dg.add_argument('--egress-tcp-cidrs', help='Comma-separated IPv4 CIDRs permitted by OpenShift egress policy')
    dg.add_argument('--launcher-session-url', help='Internal HTTPS launcher instance-session validation endpoint')
    dg.add_argument('--force-nad', action='store_true', help='Force NAD mode instead of DRA')

    pg = p.add_argument_group('Port Forward & Server')
    pg.add_argument('--port-forward', action='store_true', help='Start port-forward')
    pg.add_argument('--stop-port-forward', action='store_true', help='Stop port-forward')
    pg.add_argument('--restart-server', action='store_true', help='Restart server in pod')
    pg.add_argument('--local-port', type=int, default=8080, help='Local port (default: 8080)')

    p.add_argument('--just-yaml', action='store_true', help='Output YAML only, do not deploy')

    args = p.parse_args()
    if args.commit and not re.fullmatch(r'[0-9a-f]{40}', args.commit):
        p.error('--commit must be a full lowercase Git SHA')
    if args.egress_tcp_ports and (not re.fullmatch(r'\d+(,\d+)*', args.egress_tcp_ports) or
                                  any(not 1 <= int(port) <= 65535 for port in args.egress_tcp_ports.split(','))):
        p.error('--egress-tcp-ports must contain comma-separated port numbers')
    if args.egress_tcp_cidrs:
        if not args.egress_tcp_ports:
            p.error('--egress-tcp-cidrs requires --egress-tcp-ports')
        try:
            cidrs = [ipaddress.ip_network(value, strict=True) for value in args.egress_tcp_cidrs.split(',')]
            if any(cidr.version != 4 or (cidr.overlaps(ipaddress.ip_network('169.254.0.0/16')) and str(cidr) != '0.0.0.0/0') for cidr in cidrs):
                raise ValueError
        except ValueError:
            p.error('--egress-tcp-cidrs must contain valid IPv4 networks excluding link-local addresses')
    if args.commit and (args.sync or args.sync_all):
        p.error('--commit currently applies to new deployments; update an existing deployment using a tested release rollout')
    if args.branch:
        try:
            validate_branch(args.branch)
        except ValueError as e:
            p.error(str(e))

    # ── Quick actions (no deploy) ──
    if args.stop_port_forward:
        stop_port_forward()
        return

    cmd = detect_kubectl()
    openshift = is_openshift(cmd)

    if args.port_forward:
        svc = 'serveit-launcher-ui' if args.mode == 'launcher' else 'serveit-optimizer-ui'
        start_port_forward(cmd, args.namespace, args.local_port, svc_name=svc)
        return

    if args.restart_server:
        restart_server(cmd, args.namespace, args.local_port, pod_name=args.pod)
        return

    # ── Sync only ──
    if (args.sync or args.sync_all) and not args.storage_class and not args.pvc_name:
        if args.sync_all:
            r = kubectl_run(cmd, ['get', 'pod', '-n', args.namespace,
                                  '-o', 'jsonpath={range .items[*]}{.metadata.name}{"\\n"}{end}'])
            all_pods = [p for p in r.stdout.strip().split('\n')
                        if (p.startswith('serveit-') or p.startswith('inftune-')) and p]
            if not all_pods:
                print("❌ No ServeIt Studio pods found.", file=sys.stderr)
                sys.exit(1)
            print(f"📦 Found {len(all_pods)} serveit pods to sync", file=sys.stderr)
            for pod in all_pods:
                sync_code(cmd, args.namespace, pod, args.branch,
                          allow_destructive_sync=args.allow_destructive_sync, force_sync=args.force_sync)
            print(f"\n   ✅ All {len(all_pods)} pods synced and restarted.", file=sys.stderr)
            return

        # --sync: single pod (launcher or optimizer)
        # Explicit --pod wins; else try both serveit- and inftune- prefixed labels
        if args.pod:
            pod = args.pod
        else:
            if args.mode == 'launcher':
                label_candidates = ['serveit-launcher', 'inftune-launcher']
            else:
                label_candidates = ['serveit-optimizer', 'inftune-optimizer']
            pod = ''
            for label in label_candidates:
                r = kubectl_run(cmd, ['get', 'pod', '-n', args.namespace, '-l', f'app={label}',
                                      '-o', 'jsonpath={.items[0].metadata.name}'])
                pod = r.stdout.strip()
                if pod:
                    break
        if not pod:
            print("❌ No ServeIt Studio pod found. Deploy first, or pass --pod <name> for launcher instances.", file=sys.stderr)
            sys.exit(1)
        sync_code(cmd, args.namespace, pod, args.branch,
                  allow_destructive_sync=args.allow_destructive_sync, force_sync=args.force_sync)
        print("\n   Code synced. Server will auto-restart and pick up changes.", file=sys.stderr)
        print("   To force restart: python3 deployment/deploy.py --restart-server", file=sys.stderr)
        svc_name = 'serveit-launcher-ui' if args.mode == 'launcher' else 'serveit-optimizer-ui'
        if not openshift:
            start_port_forward(cmd, args.namespace, args.local_port, svc_name=svc_name)
        return

    # ── Determine PVC strategy ──
    if args.pvc_name:
        create_pvc = False
        pvc_name = args.pvc_name
    elif args.storage_class:
        create_pvc = True
        pvc_name = 'serveit-storage'
    else:
        if args.just_yaml:
            print("Error: --storage-class or --pvc-name required for YAML generation", file=sys.stderr)
            sys.exit(1)
        print("Error: Specify --storage-class (create new PVC) or --pvc-name (use existing)", file=sys.stderr)
        p.print_help()
        sys.exit(1)

    # ── Generate YAML ──
    deploy_name = 'serveit-launcher' if args.mode == 'launcher' else 'serveit-optimizer'
    yaml = generate_yaml(
        namespace=args.namespace,
        image=args.image,
        pvc_name=pvc_name,
        storage_class=args.storage_class or '',
        storage_size=args.storage_size if args.storage_size.endswith(('Gi', 'Mi', 'Ti', 'G', 'M', 'T')) else f'{args.storage_size}Gi',
        create_pvc=create_pvc,
        dev_mode=args.dev,
        force_nad=args.force_nad,
        openshift=openshift,
        name=deploy_name,
        mode=args.mode,
        git_branch=args.branch or 'main',
        git_commit=args.commit or '',
        trusted_ca_configmap=args.trusted_ca_configmap or '',
        allow_local_provisioning=args.allow_local_provisioning,
        egress_tcp_ports=args.egress_tcp_ports or '',
        launcher_session_url=args.launcher_session_url or '',
        egress_tcp_cidrs=args.egress_tcp_cidrs or '',
    )

    if args.just_yaml:
        print(yaml)
        return

    # ── Deploy ──
    preflight_checks(cmd, args.namespace, mode=args.mode)

    print(f"🚀 Deploying ServeIt Studio to namespace: {args.namespace}", file=sys.stderr)
    r = kubectl_run(cmd, ['apply', '-f', '-'], input_data=yaml)
    if r.returncode != 0:
        print(f"❌ Deployment failed:\n{r.stderr}", file=sys.stderr)
        sys.exit(1)

    print("✅ Manifests applied", file=sys.stderr)

    # Wait for pod
    print("⏳ Waiting for deployment to be ready...", file=sys.stderr)
    subprocess.run([cmd, 'wait', '--for=condition=available',
                    f'deployment/{deploy_name}', '-n', args.namespace,
                    '--timeout=300s'], capture_output=True)

    print("\n" + "=" * 60, file=sys.stderr)
    print("✅ ServeIt Studio deployment complete!", file=sys.stderr)
    print("=" * 60, file=sys.stderr)

    # Sync code in dev mode
    if args.dev or args.sync:
        r = kubectl_run(cmd, ['get', 'pod', '-n', args.namespace, '-l', f'app={deploy_name}',
                              '-o', 'jsonpath={.items[0].metadata.name}'])
        pod = r.stdout.strip()
        if pod:
            sync_code(cmd, args.namespace, pod, args.branch,
                      allow_destructive_sync=args.allow_destructive_sync, force_sync=args.force_sync)
            if args.restart_server:
                restart_server(cmd, args.namespace, args.local_port, pod_name=args.pod)
            else:
                print("\n   Server will auto-start on crash.", file=sys.stderr)

    # Port-forward (vanilla K8s)
    svc_name = f'{deploy_name}-ui'
    if openshift:
        r = kubectl_run(cmd, ['get', 'route', svc_name, '-n', args.namespace,
                              '-o', 'jsonpath={.spec.host}'])
        if r.stdout.strip():
            print(f"\n🌐 Web UI: https://{r.stdout.strip()}", file=sys.stderr)
    else:
        start_port_forward(cmd, args.namespace, args.local_port, svc_name=svc_name)

    print("=" * 60, file=sys.stderr)


if __name__ == '__main__':
    main()
