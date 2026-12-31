"""
Kubernetes Utilities

Shared utilities for interacting with Kubernetes/OpenShift clusters.
Eliminates code duplication across deployment_manager and system_scanner.
"""

import os
import json
import subprocess
import logging
from typing import Dict, List, Optional, Callable

logger = logging.getLogger(__name__)

_cached_kubectl_cmd: Optional[str] = None


def _run_stoppable(cmd, input_data, check, timeout, env, stop_check):
    """Run a command with the same result shape as subprocess.run, but stop promptly on request."""
    import threading
    import time
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE if input_data is not None else None,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            env=env or os.environ.copy())
    stdout_parts = []
    stderr_parts = []

    def drain(stream, target):
        while True:
            chunk = stream.read(65536)
            if not chunk:
                break
            target.append(chunk)

    def feed_stdin():
        if input_data is None:
            return
        try:
            proc.stdin.write(input_data.encode('utf-8'))
            proc.stdin.close()
        except (BrokenPipeError, ValueError):
            pass

    threads = [threading.Thread(target=drain, args=(proc.stdout, stdout_parts), daemon=True),
               threading.Thread(target=drain, args=(proc.stderr, stderr_parts), daemon=True),
               threading.Thread(target=feed_stdin, daemon=True)]
    for thread in threads:
        thread.start()
    deadline = time.monotonic() + timeout
    timed_out = False
    stopped = False
    stop_failed = False
    while proc.poll() is None:
        try:
            stop_requested = stop_check()
        except Exception as exc:
            stop_failed = True
            stop_requested = True
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
            stderr_parts.append(f'\nStop check failed: {exc}\n'.encode())
            stopped = True
            break
        if stop_requested:
            stopped = True
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
            break
        if time.monotonic() >= deadline:
            timed_out = True
            proc.kill()
            break
        time.sleep(0.1)
    proc.wait()
    for thread in threads:
        thread.join(timeout=1)
    stdout = b''.join(stdout_parts).decode('utf-8', 'replace')
    stderr = b''.join(stderr_parts).decode('utf-8', 'replace')
    if stopped:
        stderr += '\nStopped by user' if not stop_failed else '\nStop check failed'
        if check:
            raise subprocess.CalledProcessError(125 if stop_failed else 130, cmd, stdout, stderr)
        return subprocess.CompletedProcess(cmd, 125 if stop_failed else 130, stdout, stderr)
    if timed_out:
        logger.error(f"kubectl command timed out: {' '.join(cmd)}")
        stderr = stderr or 'Command timed out'
        if check:
            raise subprocess.TimeoutExpired(cmd, timeout)
        return subprocess.CompletedProcess(cmd, 124, stdout, stderr)
    if check and proc.returncode:
        raise subprocess.CalledProcessError(proc.returncode, cmd, stdout, stderr)
    return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)


class KubectlRunner:
    """Shared kubectl/oc command executor with consistent error handling."""

    def __init__(self, kubeconfig: Optional[str] = None, namespace: str = 'default'):
        """Initialize KubectlRunner.

        Args:
            kubeconfig: Path to kubeconfig file (uses default if None)
            namespace: Default namespace for commands
        """
        self.namespace = namespace
        self.kubeconfig = kubeconfig or os.environ.get('KUBECONFIG')
        if not self.kubeconfig and not os.environ.get('KUBERNETES_SERVICE_HOST'):
            # No explicit config and not in-cluster — let kubectl use its defaults
            # (in-cluster token or default kubeconfig search). Don't synthesize ~/.kube.
            self.kubeconfig = None
            logger.warning("KubectlRunner: no kubeconfig and not in-cluster; using kubectl defaults")
        self.kubectl_cmd = 'kubectl'

        # Prepare environment once (avoid copying on every call)
        self._env = os.environ.copy()
        if self.kubeconfig:
            self._env['KUBECONFIG'] = os.path.expanduser(self.kubeconfig)
        else:
            self._env.pop('KUBECONFIG', None)

    @property
    def env(self):
        """Environment for kubectl subprocesses (KUBECONFIG resolved)."""
        return dict(self._env)

    def run(
        self,
        args: List[str],
        input_data: Optional[str] = None,
        check: bool = True,
        timeout: int = 60,
        stop_check: Optional[Callable[[], bool]] = None
    ) -> subprocess.CompletedProcess:
        """Run kubectl command and return result.

        Args:
            args: Command arguments (without kubectl/oc prefix)
            input_data: Optional stdin data for the command
            check: Whether to raise exception on non-zero exit
            timeout: Command timeout in seconds (default 60)

        Returns:
            CompletedProcess result

        Raises:
            subprocess.CalledProcessError: If check=True and command fails
        """
        cmd = [self.kubectl_cmd] + list(args)
        # Honor the runner's default namespace — append -n only for namespaced
        # resources. Cluster-scoped resources (nodes/pv/sc/gatewayclass) must
        # not get -n (breaks get_live_gpu_budget node listing on some kubectl).
        _cluster_scoped = {'nodes', 'node', 'pv', 'persistentvolume', 'persistentvolumes',
                           'sc', 'storageclass', 'storageclasses', 'gatewayclass', 'gatewayclasses',
                           'clusterrole', 'clusterroles', 'clusterrolebinding', 'clusterrolebindings',
                           'namespaces', 'namespace', 'cs', 'componentstatuses'}
        _is_cluster_scoped = any(a.lower() in _cluster_scoped for a in args)
        if self.namespace and '-n' not in cmd and '--namespace' not in cmd and not _is_cluster_scoped:
            cmd += ['-n', self.namespace]
        if stop_check is not None:
            return _run_stoppable(cmd, input_data, check, timeout, self._env, stop_check)

        try:
            result = subprocess.run(
                cmd,
                input=input_data,
                capture_output=True,
                text=True,
                check=check,
                env=self._env,
                timeout=timeout
            )
            return result
        except subprocess.TimeoutExpired:
            logger.error(f"kubectl command timed out: {' '.join(cmd)}")
            return subprocess.CompletedProcess(cmd, 1, stdout='', stderr='Command timed out')
        except subprocess.CalledProcessError as e:
            logger.error(f"kubectl command failed: {e.stderr}")
            raise

    def run_json(self, args: List[str]) -> Dict:
        """Run kubectl command with JSON output and parse result.

        Args:
            args: Command arguments (without -o json, will be added)

        Returns:
            Parsed JSON response

        Raises:
            subprocess.CalledProcessError: If command fails
            json.JSONDecodeError: If output is not valid JSON
        """
        # Add -o json if not already present
        if '-o' not in args:
            args = args + ['-o', 'json']

        result = self.run(args, check=True)

        try:
            return json.loads(result.stdout)
        except json.JSONDecodeError as e:
            logger.error(f"Failed to parse kubectl JSON output: {e}")
            logger.error(f"Output was: {result.stdout[:500]}")
            raise

    def apply(self, manifest: str, namespace: Optional[str] = None) -> bool:
        """Apply a Kubernetes manifest.

        Args:
            manifest: YAML manifest content
            namespace: Namespace (uses default if None)

        Returns:
            True if successful, False otherwise
        """
        ns = namespace or self.namespace
        result = self.run(
            ['apply', '-f', '-', '-n', ns],
            input_data=manifest,
            check=False
        )
        return result.returncode == 0

    def delete(
        self,
        resource_type: str,
        name: str,
        namespace: Optional[str] = None,
        wait: bool = False
    ) -> bool:
        """Delete a Kubernetes resource.

        Args:
            resource_type: Resource type
            name: Resource name
            namespace: Namespace (uses default if None)
            wait: Whether to wait for deletion

        Returns:
            True if successful, False otherwise
        """
        ns = namespace or self.namespace
        args = ['delete', resource_type, name, '-n', ns]
        if wait:
            args.append('--wait')

        result = self.run(args, check=False)
        return result.returncode == 0
def bounded_name(name, limit=63):
    """Cap a generated job name at the 63-char k8s label limit. On overflow
    keep the head (the readable prefix) plus a SHA-1 tag of the full name —
    two long names sharing a prefix/suffix cannot collide on one job name."""
    import hashlib
    if len(name) <= limit:
        return name
    digest = hashlib.sha1(name.encode()).hexdigest()[:8]
    return f'{name[:limit - 9]}-{digest}'

import re as _re

_K8S_LABEL_RE = _re.compile(r'^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$')
_K8S_SUBDOMAIN_RE = _re.compile(r'^[a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?$')


def is_valid_k8s_label(value):
    """True for RFC 1123 DNS labels (namespaces, most resource kinds)."""
    return isinstance(value, str) and bool(_K8S_LABEL_RE.match(value))


def is_valid_k8s_subdomain(value):
    """True for RFC 1123 DNS subdomains (PVCs, storage classes, secrets)."""
    return isinstance(value, str) and len(value) <= 253 and bool(_K8S_SUBDOMAIN_RE.match(value))


def require_k8s_name(value, kind='name', subdomain=False):
    """Return value if it is a safe k8s name for manifest interpolation; else raise.

    Names are interpolated into raw YAML manifests in several places — never
    trust caller-supplied strings (config API, MCP credentials) without this.
    """
    ok = is_valid_k8s_subdomain(value) if subdomain else is_valid_k8s_label(value)
    if not ok:
        raise ValueError(f'invalid Kubernetes {kind}: {value!r}')
    return value
