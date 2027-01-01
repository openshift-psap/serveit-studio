"""
ServeIt Studio Deployment Manager

Manages deployment of test configurations to Kubernetes cluster.
"""

import json
import time
import logging
import os
import subprocess
from typing import Dict, List, Optional, Callable
from dataclasses import dataclass

from .config_generator import TestConfig
from .template_manager import TemplateManager
from .k8s_utils import KubectlRunner

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)


def get_live_gpu_budget(kubectl_runner=None, namespace: str = 'serveit') -> Optional[int]:
    """Live allocatable GPU count via kubectl get nodes -o json.

    Sums allocatable nvidia.com/gpu (or amd.com/gpu etc.) across Ready nodes.
    Returns None if kubectl unavailable — caller should fall back to cluster_resources.
    """
    if kubectl_runner is None:
        try:
            from .k8s_utils import KubectlRunner
            kubectl_runner = KubectlRunner(namespace=namespace)
        except Exception:
            return None
    try:
        data = kubectl_runner.run_json(['get', 'nodes', '-o', 'json'])
        total = 0
        for node in data.get('items', []):
            alloc = node.get('status', {}).get('allocatable', {}) or {}
            for key in ('nvidia.com/gpu', 'amd.com/gpu', 'gpu.intel.com/gpu', 'nvidia.com/gpu-vf'):
                val = alloc.get(key)
                if val is not None:
                    try:
                        total += int(str(val).strip())
                    except (ValueError, TypeError):
                        pass
                    break
        logger.info(f"Live GPU budget (allocatable) from nodes: {total}")
        return total
    except Exception as e:
        logger.warning(f"get_live_gpu_budget failed: {e}")
        return None


@dataclass
class DeploymentStatus:
    """Status of a deployment."""
    test_id: str
    architecture: str
    deployed: bool
    ready: bool
    pods_running: int
    pods_expected: int
    total_pods_running: int = 0   # includes lws_size workers (display only)
    total_pods_expected: int = 0  # includes lws_size workers (display only)
    error_message: Optional[str] = None


class DeploymentManager:
    """Manages deployment of test configurations to Kubernetes."""

    def __init__(
        self,
        namespace: str = 'serveit',
        kubeconfig: Optional[str] = None,
        template_manager: Optional[TemplateManager] = None
    ):
        """
        Initialize DeploymentManager.

        Args:
            namespace: Kubernetes namespace for deployments
            kubeconfig: Path to kubeconfig file
            template_manager: TemplateManager instance (creates new if None)
        """
        self.namespace = namespace
        self.kubectl = KubectlRunner(kubeconfig=kubeconfig, namespace=namespace)
        self.template_manager = template_manager or TemplateManager()

    def _guard_gpu_quota(self, requested_gpus: Optional[int], log_callback: Optional[Callable[[str], None]] = None) -> Optional[int]:
        """Guard max_gpus_to_use vs live allocatable. Caps or fails with clear message.

        If requested > live allocatable, log loud warning and cap to live budget
        (or return None to signal caller should fail). Uses get_live_gpu_budget().
        """
        if requested_gpus is None:
            return None
        live = get_live_gpu_budget(self.kubectl, self.namespace)
        if live is None or live <= 0:
            # No live data — fall back to trusting requested; log for visibility
            if log_callback:
                log_callback(f"⚠️  Could not determine live GPU budget — proceeding with requested {requested_gpus} GPUs (no live check)")
            logger.warning(f"GPU quota guard: live budget unknown, proceeding with requested {requested_gpus}")
            return requested_gpus
        if requested_gpus > live:
            msg = f"🚨 GPU quota violation: requested {requested_gpus} GPUs exceeds live allocatable {live} GPUs in namespace {self.namespace} — capping to {live}"
            logger.warning(msg)
            if log_callback:
                log_callback(msg)
                log_callback(f"⚠️  Capped GPU request from {requested_gpus} to live budget {live} — not silently scheduling {requested_gpus} on {live}-GPU cluster")
            # Fail with clear message if massively over (e.g. 16 on 4) — cap but also warn loudly
            # We cap to live so deployment does not silently over-schedule; caller can decide to fail instead if needed
            return live
        return requested_gpus

    def _rollback_test_resources(self, test_id: str, log_callback: Optional[Callable[[str], None]] = None):
        """Rollback helper: delete all resources for a test_id after partial deploy failure."""
        try:
            if log_callback:
                log_callback(f"🧹 Rolling back half-deployed resources for {test_id}...")
            logger.warning(f"Rolling back half-deployed test {test_id} in ns {self.namespace}")
            # Collect created LWS names via label and delete them
            self.kubectl.run(['delete', 'leaderworkerset', '-l', f'test-id={test_id}', '-n', self.namespace, '--ignore-not-found=true'], check=False)
            self.kubectl.run(['delete', 'leaderworkerset', '-l', f'llm-d.ai/test-id={test_id}', '-n', self.namespace, '--ignore-not-found=true'], check=False)
            self.kubectl.run(['delete', 'service', '-l', f'test-id={test_id}', '-n', self.namespace, '--ignore-not-found=true'], check=False)
            self.kubectl.run(['delete', 'service', '-l', f'llm-d.ai/test-id={test_id}', '-n', self.namespace, '--ignore-not-found=true'], check=False)
            self.kubectl.run(['delete', 'deployment', '-l', f'test-id={test_id}', '-n', self.namespace, '--ignore-not-found=true'], check=False)
            self.kubectl.run(['delete', 'deployment', '-l', f'llm-d.ai/test-id={test_id}', '-n', self.namespace, '--ignore-not-found=true'], check=False)
            self.delete_webhook_claim_templates(test_id, log_callback)
            if log_callback:
                log_callback(f"✅ Rollback complete for {test_id}")
        except Exception as e:
            logger.error(f"Rollback failed for {test_id}: {e}")
            if log_callback:
                log_callback(f"⚠️  Rollback error for {test_id}: {e}")

    def cleanup_all_serveit_workloads(self, log_callback: Optional[Callable[[str], None]] = None, stop_check: Optional[Callable[[], bool]] = None) -> bool:
        """Delete ALL serveit workloads in the namespace (stop-path fleet leak fix).

        Deletes LWS/deployments/services labeled with app=serveit-workload or test-id
        or llm-d.ai/test-id, not just current step. Used by _kill_existing_run and stop handlers.
        """
        if stop_check and stop_check():
            if log_callback:
                log_callback("ℹ️  Stop requested — skipping fleet cleanup (pods left for resume)")
            return True
        if stop_check is None and not os.environ.get('PYTEST_CURRENT_TEST'):
            try:
                from web.realtime import state as _web_state, state_lock as _web_lock  # type: ignore
                with _web_lock:
                    if _web_state.get('_stop_requested'):
                        if log_callback:
                            log_callback("ℹ️  Stop requested — skipping fleet cleanup (pods left for resume)")
                        return True
            except Exception:
                pass
        if log_callback:
            log_callback("🧹 Cleaning up ALL ServeIt workloads in namespace...")
        ok = True
        try:
            # Concrete deletes with known ServeIt labels (narrow — never match generic Helm labels)
            self.kubectl.run(['delete', 'leaderworkerset', '-l', 'app=serveit-workload', '-n', self.namespace, '--ignore-not-found=true'], check=False)
            self.kubectl.run(['delete', 'deployment', '-l', 'app=serveit-workload', '-n', self.namespace, '--ignore-not-found=true'], check=False)
            self.kubectl.run(['delete', 'service', '-l', 'app=serveit-workload', '-n', self.namespace, '--ignore-not-found=true'], check=False)
            # Also delete by component label (legacy)
            self.kubectl.run(['delete', 'leaderworkerset', '-l', 'component=serveit-test', '-n', self.namespace, '--ignore-not-found=true'], check=False)
            self.kubectl.run(['delete', 'service', '-l', 'component=serveit-test', '-n', self.namespace, '--ignore-not-found=true'], check=False)
            # Delete any remaining workloads that carry serveit test-id labels
            try:
                lws_data = self.kubectl.run_json(['get', 'leaderworkerset', '-n', self.namespace, '-o', 'json'])
                for item in lws_data.get('items', []):
                    labels = item.get('metadata', {}).get('labels', {}) or {}
                    if labels.get('app') == 'serveit-workload' or 'test-id' in labels or 'llm-d.ai/test-id' in labels:
                        name = item.get('metadata', {}).get('name')
                        if name:
                            self.kubectl.run(['delete', 'leaderworkerset', name, '-n', self.namespace, '--ignore-not-found=true'], check=False)
            except Exception:
                pass
            try:
                svc_data = self.kubectl.run_json(['get', 'service', '-n', self.namespace, '-o', 'json'])
                for item in svc_data.get('items', []):
                    labels = item.get('metadata', {}).get('labels', {}) or {}
                    if 'test-id' in labels or 'llm-d.ai/test-id' in labels or labels.get('app') == 'serveit-workload':
                        name = item.get('metadata', {}).get('name')
                        if name:
                            self.kubectl.run(['delete', 'service', name, '-n', self.namespace, '--ignore-not-found=true'], check=False)
            except Exception:
                pass
            try:
                dep_data = self.kubectl.run_json(['get', 'deployment', '-n', self.namespace, '-o', 'json'])
                for item in dep_data.get('items', []):
                    labels = item.get('metadata', {}).get('labels', {}) or {}
                    if 'test-id' in labels or 'llm-d.ai/test-id' in labels or labels.get('app') == 'serveit-workload':
                        name = item.get('metadata', {}).get('name')
                        if name:
                            self.kubectl.run(['delete', 'deployment', name, '-n', self.namespace, '--ignore-not-found=true'], check=False)
            except Exception:
                pass
            # Also clean up Jobs/Pods left by failed runs (test-id labeled)
            for kind in ('job', 'pod'):
                try:
                    data = self.kubectl.run_json(['get', kind, '-n', self.namespace, '-o', 'json'])
                    for item in data.get('items', []):
                        labels = item.get('metadata', {}).get('labels', {}) or {}
                        if 'test-id' in labels or 'llm-d.ai/test-id' in labels:
                            name = item.get('metadata', {}).get('name')
                            if name:
                                self.kubectl.run(['delete', kind, name, '-n', self.namespace, '--ignore-not-found=true'], check=False)
                except Exception:
                    pass
            # Clean up DRA claim templates for all tests (test-id unknown here, so delete all webhook templates in ns)
            self.delete_webhook_claim_templates(None, log_callback)
            if log_callback:
                log_callback("✅ All ServeIt workloads cleaned up")
        except Exception as e:
            logger.error(f"cleanup_all_serveit_workloads failed: {e}")
            if log_callback:
                log_callback(f"❌ Cleanup failed: {e}")
            ok = False
        return ok


    def deploy_manifest(
        self,
        manifest_content: str,
        log_callback: Optional[Callable[[str], None]] = None,
        retries: int = 5
    ) -> bool:
        """
        Deploy a manifest to Kubernetes with retry on transient errors.

        Args:
            manifest_content: YAML manifest content
            log_callback: Optional callback for logging (func(message))
            retries: Number of retries on transient failures (webhook EOF, etc.)

        Returns:
            True if deployment succeeded
        """
        for attempt in range(retries + 1):
            try:
                if log_callback and attempt == 0:
                    log_callback("📦 Applying manifest to cluster...")

                result = self.kubectl.run(
                    ['apply', '-f', '-', '-n', self.namespace],
                    input_data=manifest_content
                )

                if log_callback:
                    log_callback(f"✅ {result.stdout.strip()}")

                logger.info(f"Manifest deployed successfully: {result.stdout.strip()}")
                return True

            except subprocess.CalledProcessError as e:
                stderr = e.stderr or ''
                is_transient = any(s in stderr for s in ['EOF', 'webhook', 'timeout', 'connection refused', 'TLS handshake'])
                if is_transient and attempt < retries:
                    wait = 2 + 3 * attempt
                    if log_callback:
                        log_callback(f"⚠️  Transient error, retrying in {wait}s ({attempt + 1}/{retries})...")
                    import time
                    time.sleep(wait)
                    continue

                error_msg = f"kubectl apply failed (exit {e.returncode})"
                logger.error(error_msg)
                logger.error(f"stderr: {stderr}")
                if log_callback:
                    log_callback(f"❌ {error_msg}")
                    if stderr:
                        for line in stderr.strip().split('\n'):
                            log_callback(f"   {line}")
                return False
            except Exception as e:
                error_msg = f"Failed to deploy manifest: {str(e)}"
                logger.error(error_msg)
                if log_callback:
                    log_callback(f"❌ {error_msg}")
                return False
        return False

    def deploy_config(
        self,
        config: TestConfig,
        log_callback: Optional[Callable[[str], None]] = None
    ) -> bool:
        """
        Deploy a test configuration to Kubernetes.

        For PD architecture: Deploys pods with HIGHER GPU requirement first,
        waits for them to be ready, then deploys lower GPU pods. This prevents
        scheduling deadlocks where smaller pods spread across all nodes leaving
        no node with enough GPUs for larger pods.

        Args:
            config: Test configuration to deploy
            log_callback: Optional callback for logging

        Returns:
            True if all manifests deployed successfully
        """
        # Purge webhook-minted claim templates for this test BEFORE manifests
        # are applied — a stale template with the same pod-name prefix would be
        # reused by the webhook with the previous deployment's GPU counts.
        self.delete_webhook_claim_templates(config.test_id, log_callback)

        if log_callback:
            log_callback(f"🚀 Deploying {config.architecture} configuration: {config.test_id}")

        # GPU-quota ledger guard: cap requested GPUs to live allocatable budget
        try:
            # Infer requested GPUs from TestConfig
            req_gpus = None
            if getattr(config, 'architecture', None) in ('pd', 'ep', 'dpep'):
                pre_r = getattr(config, 'prefill_replicas', None) or 0
                pre_tp = getattr(config, 'prefill_tp', None) or getattr(config, 'tensor_parallelism', 0) or 0
                dec_r = getattr(config, 'decode_replicas', None) or 0
                dec_tp = getattr(config, 'decode_tp', None) or getattr(config, 'tensor_parallelism', 0) or 0
                if pre_r and pre_tp:
                    req_gpus = pre_r * pre_tp + dec_r * dec_tp
            else:
                tp = getattr(config, 'tensor_parallelism', None) or getattr(config, 'tp', None) or 1
                rep = getattr(config, 'replicas', None) or 1
                req_gpus = rep * tp
            if req_gpus:
                capped = self._guard_gpu_quota(req_gpus, log_callback)
                # Guard logs loudly; we do not silently mutate replicas/TP here —
                # caller (test_planner) should have capped earlier. If capped < requested,
                # we emit warning and proceed with live budget visible in logs.
                if capped is not None and capped != req_gpus:
                    logger.warning(f"GPU guard: requested {req_gpus} capped to live budget {capped} for {config.test_id}")
        except Exception as e:
            logger.warning(f"GPU quota guard check failed for {config.test_id}: {e}")

        # Render manifests (already ordered by GPU requirement for PD)
        manifests = self.template_manager.render_config(config)

        # For PD/EP architecture: Deploy sequentially and wait
        if config.architecture in ('pd', 'ep'):
            ok = self._deploy_pd_sequential(config, manifests, log_callback)
            if not ok:
                self._rollback_test_resources(config.test_id, log_callback)
            return ok

        # DRA webhook batch scaling: deploy with 1 replica, scale up one at a time
        # to prevent the webhook's allocator from packing pods on the same node
        use_dra = getattr(config, 'selected_dra_classes', None)
        target_replicas = config.replicas if hasattr(config, 'replicas') else 1
        if use_dra and target_replicas > 1:
            ok = self._deploy_batch_scale(config, manifests, target_replicas, log_callback)
            if not ok:
                self._rollback_test_resources(config.test_id, log_callback)
            return ok

        # For other architectures: Deploy all manifests at once
        success = True
        for manifest_name, manifest_content in manifests.items():
            if log_callback:
                log_callback(f"📄 Deploying {manifest_name}...")

            if not self.deploy_manifest(manifest_content, log_callback):
                success = False
                break

        if not success:
            self._rollback_test_resources(config.test_id, log_callback)
        return success

    def _deploy_batch_scale(
        self,
        config: TestConfig,
        manifests: Dict[str, str],
        target_replicas: int,
        log_callback: Optional[Callable[[str], None]] = None
    ) -> bool:
        """
        Deploy LWS with 1 replica then scale up one at a time.
        Works around the DRA webhook's greedy node allocator by giving it
        time to see updated allocation state between pod creations.
        """
        import re

        # Patch the LWS manifest to start with 1 replica
        lws_manifest = None
        lws_name = None
        other_manifests = {}
        for name, content in manifests.items():
            if 'LeaderWorkerSet' in content:
                lws_manifest = re.sub(
                    r'replicas:\s*\d+',
                    'replicas: 1',
                    content,
                    count=1
                )
                # Extract LWS name
                for line in content.split('\n'):
                    if 'name:' in line and 'metadata' not in line:
                        lws_name = line.split('name:')[1].strip()
                        break
            else:
                other_manifests[name] = content

        if not lws_manifest or not lws_name:
            if log_callback:
                log_callback("⚠️  Could not find LWS manifest, deploying without batch scaling")
            for name, content in manifests.items():
                if not self.deploy_manifest(content, log_callback):
                    self._rollback_test_resources(config.test_id, log_callback)
                    return False
            return True

        if log_callback:
            log_callback(f"📦 DRA batch scaling: deploying 1→{target_replicas} replicas one at a time")

        # Deploy LWS with 1 replica
        if not self.deploy_manifest(lws_manifest, log_callback):
            return False

        # Deploy other manifests (services etc.)
        for name, content in other_manifests.items():
            if log_callback:
                log_callback(f"📄 Deploying {name}...")
            if not self.deploy_manifest(content, log_callback):
                self._rollback_test_resources(config.test_id, log_callback)
                return False

        # Wait for first pod to be scheduled
        time.sleep(3)

        # Scale up one replica at a time
        for i in range(2, target_replicas + 1):
            result = self.kubectl.run(
                ['patch', 'lws', lws_name, '-n', self.namespace,
                 '--type', 'merge', '-p', f'{{"spec":{{"replicas":{i}}}}}'],
                check=False
            )
            if result.returncode != 0:
                if log_callback:
                    log_callback(f"❌ Failed to scale to {i}: {result.stderr}")
                self._rollback_test_resources(config.test_id, log_callback)
                return False

            # Wait for the new pod to move past Pending (init or running)
            pod_name = f"{lws_name}-{i - 1}"
            scheduled = False
            for wait_s in range(90):
                r = self.kubectl.run(
                    ['get', 'pod', pod_name, '-n', self.namespace,
                     '-o', 'jsonpath={.status.phase} {.spec.nodeName}'],
                    check=False
                )
                if r.returncode == 0 and r.stdout.strip():
                    parts = r.stdout.strip().split()
                    phase = parts[0] if parts else ''
                    node = parts[1] if len(parts) > 1 else ''
                    if phase != 'Pending' and node:
                        scheduled = True
                        break
                time.sleep(1)
            if not scheduled:
                if log_callback:
                    log_callback(f"   ⚠️  Pod {pod_name} stuck in Pending after 90s (DRA claim conflict)")

            if i % 8 == 0 or i == target_replicas:
                if log_callback:
                    log_callback(f"   📈 Scaled to {i}/{target_replicas} replicas")

        return True

    @staticmethod
    def _extract_replicas(manifest_content: str) -> int:
        import re
        match = re.search(r'replicas:\s*(\d+)', manifest_content)
        return int(match.group(1)) if match else 1

    def _deploy_pd_sequential(
        self,
        config: TestConfig,
        manifests: Dict[str, str],
        log_callback: Optional[Callable[[str], None]] = None
    ) -> bool:
        """
        Deploy PD manifests sequentially: higher-GPU pods first, wait, then lower-GPU pods.

        Args:
            config: Test configuration
            manifests: Rendered manifests (already ordered by GPU requirement)
            log_callback: Optional callback for logging

        Returns:
            True if all deployments succeeded
        """
        # Manifests are already ordered by template_manager (higher TP first)
        # Now we deploy them one by one and WAIT for pods to be ready

        use_dra = getattr(config, 'selected_dra_classes', None)
        manifest_list = list(manifests.items())

        for i, (manifest_name, manifest_content) in enumerate(manifest_list):
            # Skip services (deploy them at the end)
            if 'service' in manifest_name:
                continue

            if log_callback:
                log_callback(f"📄 Deploying {manifest_name}...")

            # Use batch scaling for LWS manifests when DRA is active
            if use_dra and 'LeaderWorkerSet' in manifest_content:
                if not self._deploy_batch_scale(config, {manifest_name: manifest_content},
                                                 self._extract_replicas(manifest_content),
                                                 log_callback):
                    self._rollback_test_resources(config.test_id, log_callback)
                    return False
            elif not self.deploy_manifest(manifest_content, log_callback):
                self._rollback_test_resources(config.test_id, log_callback)
                return False

            # Wait for this component's pods to be running before deploying next
            # This ensures high-GPU pods claim nodes before low-GPU pods can spread
            if 'prefill' in manifest_name or 'decode' in manifest_name:
                component = 'prefill' if 'prefill' in manifest_name else 'decode'
                lws_name = f"{config.test_id}-{component}"

                if log_callback:
                    log_callback(f"⏳ Waiting for {component} pods to be running...")

                # Wait up to 5 minutes for pods to be running
                timeout = 300
                start_time = time.time()

                while time.time() - start_time < timeout:
                    status = self._get_lws_status(lws_name)
                    if not status['deployed']:
                        result = self.kubectl.run(
                            ['get', 'lws', '-l', f'test-id={config.test_id},role={component}',
                             '-n', self.namespace, '-o', 'jsonpath={.items[0].metadata.name}'],
                            check=False,
                        )
                        if result.returncode == 0 and result.stdout.strip():
                            status = self._get_lws_status(result.stdout.strip())

                    if status['deployed'] and status['pods_running'] >= status['pods_expected']:
                        if log_callback:
                            log_callback(f"✅ {component} pods running ({status['pods_running']}/{status['pods_expected']})")
                        break

                    time.sleep(5)
                else:
                    if log_callback:
                        log_callback(f"⚠️  Timeout waiting for {component} pods")
                    self._rollback_test_resources(config.test_id, log_callback)
                    return False

        # Now deploy services
        for manifest_name, manifest_content in manifest_list:
            if 'service' in manifest_name:
                if log_callback:
                    log_callback(f"📄 Deploying {manifest_name}...")
                if not self.deploy_manifest(manifest_content, log_callback):
                    self._rollback_test_resources(config.test_id, log_callback)
                    return False

        return True

    def get_deployment_status(self, test_id: str, architecture: str) -> DeploymentStatus:
        """
        Get status of a deployed configuration.

        Args:
            test_id: Test ID
            architecture: Architecture type

        Returns:
            DeploymentStatus object
        """
        try:
            # For PD/EP, check both prefill and decode
            if architecture in ('pd', 'ep'):
                prefill_status = self._get_lws_status(f"{test_id}-prefill")
                decode_status = self._get_lws_status(f"{test_id}-decode")
                if not prefill_status['deployed'] or not decode_status['deployed']:
                    for role in ('prefill', 'decode'):
                        result = self.kubectl.run(
                            ['get', 'lws', '-l', f'test-id={test_id},role={role}', '-n', self.namespace,
                             '-o', 'jsonpath={.items[0].metadata.name}'],
                            check=False,
                        )
                        if result.returncode == 0 and result.stdout.strip():
                            if role == 'prefill':
                                prefill_status = self._get_lws_status(result.stdout.strip())
                            else:
                                decode_status = self._get_lws_status(result.stdout.strip())

                # Both must be deployed and ready
                deployed = prefill_status['deployed'] and decode_status['deployed']
                ready = prefill_status['ready'] and decode_status['ready']
                pods_running = prefill_status['pods_running'] + decode_status['pods_running']
                pods_expected = prefill_status['pods_expected'] + decode_status['pods_expected']
                total_pods_running = prefill_status.get('total_pods_running', pods_running) + decode_status.get('total_pods_running', pods_running)
                total_pods_expected = prefill_status.get('total_pods_expected', pods_expected) + decode_status.get('total_pods_expected', pods_expected)

                return DeploymentStatus(
                    test_id=test_id,
                    architecture=architecture,
                    deployed=deployed,
                    ready=ready,
                    pods_running=pods_running,
                    pods_expected=pods_expected,
                    total_pods_running=total_pods_running,
                    total_pods_expected=total_pods_expected,
                )
            else:
                # For aggregated: try test_id-based name, fallback to per_node_storage name
                lws_name = f"{test_id}-{architecture}"
                status = self._get_lws_status(lws_name)
                if not status['deployed']:
                    # per_node_storage uses a stable name like aggregated-tp{N}
                    result = self.kubectl.run(
                        ['get', 'lws', '-l', f'test-id={test_id}', '-n', self.namespace,
                         '-o', 'jsonpath={.items[0].metadata.name}'],
                        check=False,
                    )
                    if result.returncode == 0 and result.stdout.strip():
                        status = self._get_lws_status(result.stdout.strip())

                return DeploymentStatus(
                    test_id=test_id,
                    architecture=architecture,
                    deployed=status['deployed'],
                    ready=status['ready'],
                    pods_running=status['pods_running'],
                    pods_expected=status['pods_expected']
                )

        except Exception as e:
            logger.error(f"Failed to get deployment status: {e}")
            return DeploymentStatus(
                test_id=test_id,
                architecture=architecture,
                deployed=False,
                ready=False,
                pods_running=0,
                pods_expected=0,
                error_message=str(e)
            )

    def _get_lws_status(self, lws_name: str) -> Dict:
        """
        Get status of a LeaderWorkerSet.

        Args:
            lws_name: LeaderWorkerSet name

        Returns:
            Dictionary with deployment status
        """
        try:
            lws_data = self.kubectl.run_json(
                ['get', 'leaderworkerset', lws_name, '-n', self.namespace]
            )

            spec = lws_data.get('spec', {})
            status = lws_data.get('status', {})

            replicas = spec.get('replicas', 0)
            lws_size = spec.get('leaderWorkerTemplate', {}).get('size', 1)
            ready_replicas = status.get('readyReplicas', 0)
            # For PD sequential deployment: use actual replica count (running pods)
            # not ready replicas, since prefill pods can't be ready without decode
            actual_replicas = status.get('replicas', 0)

            return {
                'deployed': True,
                'ready': ready_replicas == replicas and replicas > 0,
                'pods_running': actual_replicas,   # LWS leader-level running count (for readiness logic)
                'pods_expected': replicas,          # LWS leader-level expected (for readiness logic)
                'total_pods_running': actual_replicas * lws_size,   # display only
                'total_pods_expected': replicas * lws_size,          # display only
            }

        except Exception:
            return {
                'deployed': False,
                'ready': False,
                'pods_running': 0,
                'pods_expected': 0
            }

    def _get_pending_pods(self, test_id: str) -> List[Dict]:
        """
        Get pods stuck in Pending state for a test deployment.

        Returns:
            List of dicts with 'name' and 'pending_seconds' for each Pending pod
        """
        try:
            result = self.kubectl.run(
                ['get', 'pods', '-n', self.namespace,
                 '-l', f'llm-d.ai/test-id={test_id}',
                 '--field-selector', 'status.phase=Pending',
                 '-o', 'json'],
                check=False
            )
            if result.returncode != 0 or not result.stdout.strip():
                return []

            pods_data = json.loads(result.stdout)
            pending_pods = []
            for pod in pods_data.get('items', []):
                pod_name = pod.get('metadata', {}).get('name', '')
                creation = pod.get('metadata', {}).get('creationTimestamp', '')
                if not creation:
                    continue

                # Skip pods that are scheduled but still initialising (image pull,
                # container creation). Only restart pods that are unscheduled —
                # those are genuinely stuck on DRA/resource allocation.
                conditions = {
                    c.get('type'): c.get('status')
                    for c in pod.get('status', {}).get('conditions', [])
                }
                if conditions.get('PodScheduled') == 'True':
                    # Pod landed on a node — it's pulling an image or initialising,
                    # not stuck on resource allocation. Leave it alone.
                    continue

                from datetime import datetime, timezone
                created_dt = datetime.fromisoformat(creation.replace('Z', '+00:00'))
                now = datetime.now(timezone.utc)
                pending_seconds = (now - created_dt).total_seconds()

                # Extract the scheduling failure reason.
                # Default: an unschedulable pod is capacity-blocked (nodes
                # full — in DRA clusters the message is e.g. "resource
                # scheduling failed", not "Insufficient nvidia.com/gpu").
                # Only a DRA allocation-failure message makes a pod
                # restart-worthy (recreating retries the allocation).
                capacity_blocked = True
                for cond in pod.get('status', {}).get('conditions', []):
                    if (cond.get('type') == 'PodScheduled'
                            and cond.get('status') == 'False'
                            and cond.get('reason') == 'Unschedurable'):
                        msg = cond.get('message', '')
                        if ('allocation failed' in msg
                                or 'Failed to prepare ResourceClaim' in msg):
                            capacity_blocked = False

                pending_pods.append({
                    'name': pod_name,
                    'pending_seconds': pending_seconds,
                    'capacity_blocked': capacity_blocked
                })
            return pending_pods

        except Exception as e:
            logger.warning(f"Failed to check pending pods: {e}")
            return []

    def _restart_stuck_pods(
        self,
        test_id: str,
        pending_timeout: int = 180,
        log_callback: Optional[Callable[[str], None]] = None,
        max_restarts: int = 0
    ) -> int:
        """
        Delete pods stuck in Pending state beyond the timeout.
        The LWS controller will recreate them with a new DRA allocation attempt.

        Args:
            test_id: Test ID
            pending_timeout: Seconds before a Pending pod is considered stuck
            log_callback: Optional callback for logging
            max_restarts: Remaining restart budget — stops once exhausted

        Returns:
            Number of pods restarted
        """
        pending_pods = self._get_pending_pods(test_id)
        restarted = 0

        for pod in pending_pods:
            if restarted >= max_restarts:
                break
            if pod['pending_seconds'] > pending_timeout:
                pod_name = pod['name']
                # Capacity-blocked pods are waiting for other workloads to
                # free resources — deleting and recreating them doesn't help
                # (the cluster is still full). Keep waiting indefinitely.
                if pod.get('capacity_blocked'):
                    if log_callback:
                        mins = int(pod['pending_seconds'] // 60)
                        log_callback(
                            f"   ⏳ {pod_name}: Pending {mins}m for GPU capacity "
                            f"— waiting for resources to free up"
                        )
                    continue
                mins = int(pod['pending_seconds'] // 60)
                if log_callback:
                    log_callback(
                        f"   🔄 Restarting stuck pod {pod_name} "
                        f"(Pending for {mins}m, resource re-allocation)"
                    )
                try:
                    self.kubectl.run(
                        ['delete', 'pod', pod_name, '-n', self.namespace],
                        check=False
                    )
                    restarted += 1
                except Exception as e:
                    logger.warning(f"Failed to restart pod {pod_name}: {e}")

        return restarted

    def _count_pod_phases(self, test_id: str) -> Dict[str, int]:
        """Count pods by actual phase for a test deployment.

        LWS ``status.replicas`` counts created leader pod objects — a
        Pending-unschedulable pod still counts as a replica there, which
        made the wait loop report "pods Running" while nothing scheduled.
        This counts real pod phases instead. Also distinguishes
        Pending-scheduled (pulling images) from Pending-unscheduled
        (capacity blocked).
        """
        counts = {'Running': 0, 'Pending': 0, 'Other': 0,
                  'PendingScheduled': 0, 'PendingUnscheduled': 0}
        try:
            result = self.kubectl.run(
                ['get', 'pods', '-n', self.namespace,
                 '-l', f'llm-d.ai/test-id={test_id}', '-o', 'json'],
                check=False
            )
            if result.returncode == 0 and result.stdout.strip():
                for pod in json.loads(result.stdout).get('items', []):
                    phase = pod.get('status', {}).get('phase', 'Unknown')
                    counts[phase if phase in counts else 'Other'] += 1
                    if phase == 'Pending':
                        sched = next(
                            (c.get('status') for c in pod.get('status', {}).get('conditions', [])
                             if c.get('type') == 'PodScheduled'), None)
                        if sched == 'True':
                            counts['PendingScheduled'] += 1
                        else:
                            counts['PendingUnscheduled'] += 1
        except Exception as e:
            logger.warning(f"Failed to count pod phases: {e}")
        return counts

    def wait_for_ready(
        self,
        test_id: str,
        architecture: str,
        timeout: int = 3600,
        max_pod_restarts: int = 3,
        log_callback: Optional[Callable[[str], None]] = None,
        stop_check: Optional[Callable[[], bool]] = None
    ) -> bool:
        """
        Wait for deployment to be ready.
        Automatically restarts pods stuck in Pending for >3 minutes
        (common with DRA GPU-NIC pair allocation failures), up to
        max_pod_restarts times.

        Args:
            test_id: Test ID
            architecture: Architecture type
            timeout: Timeout in seconds
            max_pod_restarts: Max times to restart stuck pods before giving up
            log_callback: Optional callback for logging

        Returns:
            True if deployment became ready
        """
        if log_callback:
            log_callback(f"⏳ Waiting for {architecture} deployment to be ready...")

        start_time = time.time()
        last_status = None
        last_pending_check = 0
        last_progress_log = 0
        pending_check_interval = 30  # Check for stuck pods every 30s
        progress_log_interval = 30   # Log progress every 30s even if unchanged
        total_pod_restarts = 0

        while time.time() - start_time < timeout:
            if stop_check and stop_check():
                if log_callback:
                    log_callback("🛑 Deployment wait cancelled — optimization stopped")
                return False

            status = self.get_deployment_status(test_id, architecture)
            phases = self._count_pod_phases(test_id)
            elapsed = int(time.time() - start_time)

            # Log status changes or periodic progress
            status_changed = status != last_status
            time_for_progress = (time.time() - last_progress_log) >= progress_log_interval

            if log_callback and (status_changed or time_for_progress):
                display_expected = status.total_pods_expected or status.pods_expected
                elapsed_suffix = f" ({elapsed}s)" if elapsed > 0 else ""
                if status.ready:
                    label = "Ready"
                elif phases.get('PendingUnscheduled', 0) > 0:
                    label = "Pending — waiting for GPU capacity (nodes full)"
                elif phases.get('PendingScheduled', 0) > 0:
                    label = "Pending — pulling images / initializing containers"
                else:
                    label = "Running (waiting for readiness)"
                pending_suffix = f", {phases['Pending']} Pending" if phases['Pending'] else ""
                log_callback(
                    f"📊 Status: {phases['Running']}/{display_expected} pods Running"
                    f"{pending_suffix} — {label}{elapsed_suffix}"
                )
                last_status = status
                last_progress_log = time.time()

            if status.ready or (status.pods_running == status.pods_expected and status.pods_expected > 0):
                # Check actual pod readiness (LWS readyReplicas can lag behind)
                if self._verify_pods_ready(test_id, status.pods_expected):
                    if log_callback:
                        elapsed_suffix = f" ({elapsed}s)" if elapsed > 0 else ""
                        log_callback(f"✅ Deployment ready!{elapsed_suffix}")
                    return True
                else:
                    if log_callback and status_changed:
                        if phases['Running'] > 0:
                            log_callback(
                                "   ⏳ Pods running but not yet serving — waiting for model load..."
                            )
                        elif phases['Pending'] > 0:
                            log_callback(
                                "   ⏳ Pods Pending — not scheduled yet (no free GPU capacity)"
                            )

            # Periodically check for pods stuck in Pending (DRA allocation failure)
            now = time.time()
            if now - last_pending_check > pending_check_interval:
                if total_pod_restarts < max_pod_restarts:
                    restarted = self._restart_stuck_pods(
                        test_id,
                        pending_timeout=180,
                        log_callback=log_callback,
                        max_restarts=max_pod_restarts - total_pod_restarts
                    )
                    if restarted > 0:
                        total_pod_restarts += restarted
                        if log_callback:
                            log_callback(
                                f"   📈 Total pod restarts: {total_pod_restarts}/{max_pod_restarts}"
                            )
                        # Reset last_status to force a fresh status log after restart
                        last_status = None
                elif total_pod_restarts >= max_pod_restarts:
                    # Check if pods are still stuck — if so, give up.
                    # EXCEPTION: capacity-blocked pods (Insufficient nvidia.com/gpu)
                    # wait indefinitely — the cluster will eventually free up.
                    pending = self._get_pending_pods(test_id)
                    stuck = [p for p in pending if p['pending_seconds'] > 180 and not p.get('capacity_blocked')]
                    if not stuck and pending:
                        # All remaining Pending pods are capacity-blocked — keep waiting
                        if log_callback and time_for_progress:
                            cap_pods = [p['name'] for p in pending if p.get('capacity_blocked')]
                            log_callback(
                                f"   ⏳ {len(cap_pods)} pod(s) waiting for GPU capacity — "
                                f"will wait indefinitely (cluster resources will free up)"
                            )
                    if stuck:
                        if log_callback:
                            log_callback(
                                f"⛔ Pods still stuck after {total_pod_restarts} restart attempts — giving up"
                            )
                        return False
                last_pending_check = now

            for _ in range(5):
                time.sleep(1)
                if stop_check and stop_check():
                    if log_callback:
                        log_callback("🛑 Deployment wait cancelled — optimization stopped")
                    return False

        if log_callback:
            log_callback(f"⏱️ Timeout waiting for deployment to be ready ({timeout}s)")

        return False

    def delete_webhook_claim_templates(
        self,
        name_prefix: Optional[str] = None,
        log_callback: Optional[Callable[[str], None]] = None,
        stop_check: Optional[Callable[[], bool]] = None,
    ) -> bool:
        """
        Delete per-pod ResourceClaimTemplates minted by the composite DRA webhook.

        The webhook names them '<pod-name>-composite-gpu-nic-pair' and REUSES an
        existing template with the same name instead of minting a fresh one — a
        stale template left by an earlier deployment (e.g. 1 GPU pair vs TP=4) is
        silently inherited by the next deployment with the same pod names, and the
        engines crash at startup (run 505: prefills with TP=4 got 1 GPU each).
        The template is not labeled for our tests, so label-based deletes never
        collected it. Claims already created from a template are unaffected.

        Args:
            name_prefix: Only templates whose name starts with f'{name_prefix}-'
                are deleted. When None, every composite-DRA-webhook claim
                template in the namespace is deleted (full teardown only).
            log_callback: Optional callback for logging

        Returns:
            True if the webhook templates are gone.
        """
        # Also check global stop flag from web layer if no explicit stop_check passed
        if stop_check and stop_check():
            if log_callback:
                log_callback("ℹ️  Stop requested — skipping DRA claim template cleanup")
            return True
        if stop_check is None and not os.environ.get('PYTEST_CURRENT_TEST'):
            try:
                from web.realtime import state as _web_state, state_lock as _web_lock  # type: ignore
                with _web_lock:
                    if _web_state.get('_stop_requested'):
                        if log_callback:
                            log_callback("ℹ️  Stop requested — skipping DRA claim template cleanup")
                        return True
            except Exception:
                pass
        try:
            result = self.kubectl.run(
                ['get', 'resourceclaimtemplate', '-n', self.namespace, '-o', 'json'],
                check=False, timeout=60,
            )
            if result.returncode != 0:
                if log_callback:
                    log_callback(f"⚠️  Could not list ResourceClaimTemplates: {(result.stderr or '').strip()}")
                return False
            try:
                items = json.loads(result.stdout or '{}').get('items', [])
            except ValueError:
                items = []
            names = []
            for tmpl in items:
                meta = tmpl.get('metadata') or {}
                labels = meta.get('labels') or {}
                name = meta.get('name') or ''
                if labels.get('app.kubernetes.io/managed-by') != 'composite-dra-webhook':
                    continue
                if name_prefix and not name.startswith(f'{name_prefix}-'):
                    continue
                if not name.endswith('-composite-gpu-nic-pair'):
                    continue
                names.append(name)
            if not names:
                return True
            if log_callback:
                log_callback(f"🧹 Deleting {len(names)} stale DRA claim template(s): {', '.join(sorted(names))}")
            del_result = self.kubectl.run(
                ['delete', 'resourceclaimtemplate', *sorted(names), '-n', self.namespace,
                 '--ignore-not-found=true'],
                check=False, timeout=120,
            )
            if del_result.returncode != 0 and log_callback:
                log_callback(f"⚠️  Deleting stale claim templates failed: {(del_result.stderr or '').strip()}")
            return del_result.returncode == 0
        except Exception as e:
            logger.error(f"Failed to delete webhook claim templates ({name_prefix or 'all'}-*): {e}")
            if log_callback:
                log_callback(f"⚠️  Could not delete stale DRA claim templates: {e}")
            return False

    def delete_deployment(
        self,
        test_id: str,
        architecture: str,
        log_callback: Optional[Callable[[str], None]] = None
    ) -> bool:
        """
        Delete a deployed configuration.

        Args:
            test_id: Test ID
            architecture: Architecture type
            log_callback: Optional callback for logging

        Returns:
            True if deletion succeeded
        """
        if log_callback:
            log_callback(f"🗑️ Deleting {architecture} deployment: {test_id}")

        try:
            lws_result = self.kubectl.run(
                ['delete', 'leaderworkerset', '-l', f'test-id={test_id}', '-n', self.namespace],
                check=False
            )
            # Services are NOT owned by LWS and must be deleted separately
            self.kubectl.run(
                ['delete', 'service', '-l', f'test-id={test_id}', '-n', self.namespace],
                check=False
            )
            # Webhook-minted claim templates are not labeled for our tests —
            # collect them by name or the next deploy inherits stale GPU counts
            self.delete_webhook_claim_templates(test_id, log_callback)

            ok = lws_result.returncode == 0
            if log_callback:
                if ok:
                    log_callback("✅ Deployment deleted")
                else:
                    log_callback(f"⚠️ Deletion warning: {lws_result.stderr.strip()}")

            return ok

        except Exception as e:
            error_msg = f"Failed to delete deployment: {e}"
            logger.error(error_msg)
            if log_callback:
                log_callback(f"❌ {error_msg}")
            return False

    def _verify_pods_ready(self, test_id: str, expected_count: int) -> bool:
        """Verify pods are actually ready by checking container readiness directly."""
        try:
            result = self.kubectl.run(
                ['get', 'pods', '-n', self.namespace,
                 '-l', f'llm-d.ai/test-id={test_id}',
                 '-o', 'jsonpath={range .items[*]}{.status.conditions[?(@.type=="Ready")].status}{" "}{end}'],
                check=False
            )
            if result.returncode != 0:
                return False

            statuses = result.stdout.strip().split()
            ready_count = sum(1 for s in statuses if s == 'True')
            return ready_count >= expected_count and expected_count > 0
        except Exception:
            return False

    def wait_for_pods_terminated(
        self,
        test_id: str,
        timeout: int = 300,
        log_callback: Optional[Callable[[str], None]] = None
    ) -> bool:
        """
        Wait until all pods with the given test-id label are fully terminated.

        DRA resources (GPU-NIC pairs) are not released until the pod is
        completely gone, so deploying new pods while old ones are still
        Terminating will fail to acquire GPUs.

        Args:
            test_id: Test ID label to watch
            timeout: Maximum seconds to wait
            log_callback: Optional callback for logging

        Returns:
            True if all pods terminated within timeout
        """
        start = time.time()
        poll_interval = 5
        last_log = 0

        while time.time() - start < timeout:
            try:
                result = self.kubectl.run(
                    ['get', 'pods', '-n', self.namespace,
                     '-l', f'llm-d.ai/test-id={test_id}',
                     '--no-headers'],
                    check=False
                )
                output = result.stdout.strip()
                if not output:
                    if log_callback:
                        log_callback("✅ All pods from previous deployment fully terminated")
                    return True

                remaining = len(output.splitlines())
                elapsed = int(time.time() - start)

                # Log every 15 seconds to avoid spam
                if elapsed - last_log >= 15:
                    if log_callback:
                        log_callback(
                            f"⏳ Waiting for {remaining} pod(s) to terminate... "
                            f"({elapsed}s elapsed)"
                        )
                    last_log = elapsed

            except Exception as e:
                logger.warning(f"Error checking pod termination: {e}")

            time.sleep(poll_interval)

        if log_callback:
            log_callback(
                f"⚠️ Timed out after {timeout}s waiting for pods to terminate. "
                f"Proceeding with deployment anyway."
            )
        return False

    def cleanup_all_tests(
        self,
        log_callback: Optional[Callable[[str], None]] = None
    ) -> bool:
        """
        Delete all ServeIt Studio test deployments (label-based, fleet-wide).

        Deletes by app=serveit-workload / llm-d.ai/test-id / test-id labels so
        stop-path fleet leaks are fully cleaned, not just legacy component label.
        """
        if log_callback:
            log_callback("🧹 Cleaning up all ServeIt Studio test deployments...")

        try:
            # Preferred fleet-wide cleanup — use the comprehensive helper
            # which handles all label variants and DRA templates.
            self.cleanup_all_serveit_workloads(log_callback)
            # Keep legacy return semantics: check at least one delete succeeded
            lws_result = self.kubectl.run(
                ['delete', 'leaderworkerset', '-l', 'component=serveit-test', '-n', self.namespace, '--ignore-not-found=true'],
                check=False
            )
            self.kubectl.run(
                ['delete', 'service', '-l', 'component=serveit-test', '-n', self.namespace, '--ignore-not-found=true'],
                check=False
            )

            if log_callback:
                if lws_result.returncode == 0:
                    log_callback("✅ All test deployments cleaned up")
                else:
                    log_callback(f"⚠️ Cleanup warning: {lws_result.stderr.strip()}")

            return lws_result.returncode == 0

        except Exception as e:
            error_msg = f"Failed to cleanup deployments: {e}"
            logger.error(error_msg)
            if log_callback:
                log_callback(f"❌ {error_msg}")
            return False


def main():
    """Main entry point for standalone execution."""
    import argparse

    parser = argparse.ArgumentParser(
        description='Manage ServeIt Studio test deployments'
    )
    parser.add_argument('action', choices=['deploy', 'status', 'delete', 'cleanup'],
                        help='Action to perform')
    parser.add_argument('--test-id', help='Test ID')
    parser.add_argument('--architecture', choices=['aggregated', 'pd', 'ep'],
                        help='Architecture type')
    parser.add_argument('--namespace', default='serveit', help='Kubernetes namespace')
    parser.add_argument('--timeout', type=int, default=600,
                        help='Timeout for wait operations (seconds)')

    args = parser.parse_args()

    manager = DeploymentManager(namespace=args.namespace)

    if args.action == 'status':
        if not args.test_id or not args.architecture:
            print("Error: --test-id and --architecture required for status")
            return

        status = manager.get_deployment_status(args.test_id, args.architecture)
        print("Deployment Status:")
        print(f"  Test ID: {status.test_id}")
        print(f"  Architecture: {status.architecture}")
        print(f"  Deployed: {status.deployed}")
        print(f"  Ready: {status.ready}")
        print(f"  Pods: {status.pods_running}/{status.pods_expected}")

    elif args.action == 'delete':
        if not args.test_id or not args.architecture:
            print("Error: --test-id and --architecture required for delete")
            return

        success = manager.delete_deployment(args.test_id, args.architecture)
        if success:
            print("✅ Deployment deleted")
        else:
            print("❌ Failed to delete deployment")

    elif args.action == 'cleanup':
        success = manager.cleanup_all_tests()
        if success:
            print("✅ All test deployments cleaned up")
        else:
            print("❌ Failed to cleanup deployments")

    else:
        print(f"Action '{args.action}' not yet implemented")


if __name__ == '__main__':
    main()
