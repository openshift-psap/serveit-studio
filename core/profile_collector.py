"""Per-pod pprof + torch profile collection for ServeIt tests.

Collects Go pprof profiles from the EPP (always available, port 9090)
and — when the run opts in — from vLLM pods (requires a vLLM image that
serves /debug/pprof on the API port: 8000 aggregated/prefill, 8200
decode; probed per pod) plus torch.profiler traces (CPU + CUDA).

CPU profiles are captured DURING the benchmark load: the blocking
?seconds=N fetch runs as a DETACHED SUBPROCESS started right before
guidellm launches. Torch profiling uses a similar background exec that
runs torch.profiler inside the vLLM container for a fixed window.

Heap and goroutine snapshots are fetched once the benchmark finishes.

All raw files land in /mnt/storage/test-artifacts/{test_id}/profiles/
(MLflow export picks them up automatically). A parsed summary is
attached to the TestResult for the report.
"""

import base64
import json
import logging
import os
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable, Dict, Optional

from core.pprof_parser import summarize_cpu_profile

logger = logging.getLogger(__name__)

# Cap the load-window CPU capture
MAX_CPU_WINDOW_S = 120
# Total embedded raw-profile budget per test (base64 in the DB)
MAX_EMBED_BYTES = 2 * 1024 * 1024

# Inline torch profiling script — runs inside vLLM pods.
# __DURATION__ is replaced with the actual profiling window in seconds.
# Inline torch profiler control script — runs inside vLLM pods.
# Uses vLLM's /start_profile and /stop_profile API endpoints, which are
# only mounted when --profiler-config is passed to vLLM serve.
# __DURATION__ is replaced with the actual profiling window in seconds.
# __ACTION__ is either 'start' or 'stop'.
# Inline torch profiler control script — runs inside vLLM pods.
# Uses vLLM's /start_profile and /stop_profile API endpoints.
# __ACTION__ is 'start' or 'stop'.
PYSPY_PROFILE_SCRIPT = """\
import os, json, subprocess, sys, time, urllib.request

def find_our_port():
    with open('/proc/self/cgroup') as f:
        our_cgroup = f.read().strip()
    for pid in os.listdir('/proc'):
        if not pid.isdigit():
            continue
        try:
            with open(f'/proc/{pid}/cgroup') as f:
                cg = f.read().strip()
            if cg == our_cgroup:
                with open(f'/proc/{pid}/cmdline') as f:
                    cmd = f.read()
                if 'vllm_patched' in cmd and pid != str(os.getpid()):
                    break
        except (OSError, IOError):
            pass
    for port in [8000, 8200]:
        try:
            req = urllib.request.Request(f'http://localhost:{port}/health')
            resp = urllib.request.urlopen(req, timeout=3)
            if resp.status == 200:
                return port
        except Exception:
            pass
    return 8000

port = find_our_port()
action = '__ACTION__'
output_dir = '/tmp/torch_traces'
os.makedirs(output_dir, exist_ok=True)

if action == 'start':
    try:
        req = urllib.request.Request(
            f'http://localhost:{port}/start_profile',
            method='POST', data=b'{}',
            headers={'Content-Type': 'application/json'})
        resp = urllib.request.urlopen(req, timeout=10)
        print(json.dumps({'status': 'started', 'port': port}))
    except Exception as e:
        print(json.dumps({'status': 'error', 'error': str(e), 'port': port}))

elif action == 'stop':
    try:
        req = urllib.request.Request(
            f'http://localhost:{port}/stop_profile',
            method='POST', data=b'{}',
            headers={'Content-Type': 'application/json'})
        resp = urllib.request.urlopen(req, timeout=60)
        # Brief wait for trace files to be written
        time.sleep(10)

        # List trace files (NO parsing — just sizes)
        trace_files = []
        if os.path.exists(output_dir):
            for f in sorted(os.listdir(output_dir)):
                if f.endswith('.json') or f.endswith('.gz') or f.endswith('.trace'):
                    fp = os.path.join(output_dir, f)
                    try:
                        trace_files.append({
                            'name': f,
                            'size': os.path.getsize(fp),
                            'path': fp
                        })
                    except OSError:
                        pass

        summary = {
            'profiler': 'torch',
            'status': 'stopped',
            'port': port,
            'trace_files': trace_files,
            'operators': [],
            'total_cpu_ms': 0,
            'total_cuda_ms': 0,
            'operator_count': 0,
        }

        # Save summary (without parsing)
        with open(os.path.join(output_dir, 'summary.json'), 'w') as f:
            json.dump(summary, f)
        print('SUMMARY_JSON:' + json.dumps(summary))

    except Exception as e:
        print(json.dumps({'status': 'error', 'error': str(e), 'port': port}))
"""




def _parse_ls_lh(output: str) -> list:
    """Parse `ls -lh` output into [{name, size, path}] entries.

    Only counts regular files with 9+ whitespace-separated columns
    (perms, links, owner, group, size, month, day, time, name).
    """
    files = []
    for line in output.split("\n"):
        parts = line.split()
        if len(parts) < 9 or parts[-1] == "total" or parts[0].startswith("d"):
            continue
        fname = parts[-1]
        # Skip the profiler's own text output — not a Chrome trace
        if fname.startswith("profiler_out"):
            continue
        size_str = parts[4]
        size = 0
        try:
            if size_str.endswith("G"):
                size = int(float(size_str[:-1]) * 1024 * 1024 * 1024)
            elif size_str.endswith("M"):
                size = int(float(size_str[:-1]) * 1024 * 1024)
            elif size_str.endswith("K"):
                size = int(float(size_str[:-1]) * 1024)
            else:
                size = int(size_str)
        except ValueError:
            pass
        files.append({"name": fname, "size": size,
                      "path": f"/tmp/torch_traces/{fname}"})
    return files


def _torch_parser_b64() -> str:
    """Base64 of core/torch_trace_summary.py for pushing into vLLM pods.

    The parser streams the Chrome trace (16MB peak RSS for a 1.3GB
    decompressed trace) and emits a compact SUMMARY_JSON — raw traces
    are never copied off the pod.
    """
    import base64 as _b64
    here = os.path.dirname(os.path.abspath(__file__))
    with open(os.path.join(here, "torch_trace_summary.py")) as f:
        return _b64.b64encode(f.read().encode()).decode()


class ProfileCollector:
    """Collects pprof profiles from EPP and vLLM pods for one test."""

    # Class-level cache: {pod_name: port_or_None} — avoids re-probing
    _pprof_port_cache = {}
    _pprof_warned_pods = set()
    _pprof_warned = False

    def __init__(self, kubectl, namespace: str, workload_pod: Optional[str] = None):
        self.kubectl = kubectl
        self.namespace = namespace
        self.workload_pod = workload_pod

    # ── subprocess plumbing ─────────────────────────────────────────────────

    def _kubectl_env(self):
        env = os.environ.copy()
        env["KUBECONFIG"] = os.path.expanduser(self.kubectl.kubeconfig)
        return env

    def _run_kubectl(self, args, timeout=30):
        return subprocess.run(
            ["kubectl"] + args,
            capture_output=True, text=True, timeout=timeout, check=False,
            env=self._kubectl_env(),
        )

    def _spawn_capture(self, cmd: list, timeout_s: int) -> Dict:
        fd, outfile = tempfile.mkstemp(prefix="serveit-pprof-", suffix=".bin")
        os.close(fd)
        fd, errfile = tempfile.mkstemp(prefix="serveit-pprof-err-", suffix=".txt")
        os.close(fd)
        out = open(outfile, "wb")
        errf = open(errfile, "wb")
        proc = subprocess.Popen(cmd, stdout=out, stderr=errf, env=self._kubectl_env())
        out.close()
        errf.close()
        return {"proc": proc, "outfile": outfile, "errfile": errfile,
                "timeout_s": timeout_s, "started": time.time()}

    def _reap_capture(self, cap: Dict, label: str = "") -> Optional[bytes]:
        try:
            elapsed = time.time() - cap["started"]
            remaining = cap["timeout_s"] + 60 - elapsed
            proc = cap["proc"]
            try:
                proc.wait(timeout=max(5, remaining))
            except subprocess.TimeoutExpired:
                proc.kill()
                logger.warning(f"profile capture {label}: timed out")
                return None
            size = 0
            try:
                size = Path(cap["outfile"]).stat().st_size
            except OSError:
                pass
            if proc.returncode != 0 or size == 0:
                # The capture is a `kubectl exec ... curl` subprocess. A
                # non-zero exit is almost always a dead exec stream (pod
                # restarted, network hop) or curl's own timeout, and the
                # old code discarded the reason. Keep it: stderr names the
                # exact failure (curl 28 = timeout, 7 = refused, 52 = empty
                # reply), and the EPP restart case is otherwise invisible.
                _err = ""
                try:
                    _err = Path(cap["errfile"]).read_text(errors="replace")[-400:]
                except OSError:
                    pass
                logger.warning(
                    f"profile capture {label}: no data (rc={proc.returncode}, "
                    f"bytes={size}, stderr={_err.strip() or '-'})")
                return None
            data = Path(cap["outfile"]).read_bytes()
            if data and data[:2] != b'\x1f\x8b':
                logger.warning(f"profile capture {label}: non-pprof response: {data[:120]!r}")
                return None
            return data if data else None
        except Exception as e:
            logger.warning(f"profile capture reap failed ({label}): {e}")
            return None
        finally:
            for f in ("outfile", "errfile"):
                try:
                    os.unlink(cap[f])
                except (OSError, KeyError):
                    pass

    def _capture_epp_cpu_once(self, epp: Optional[Dict], seconds: int = 30) -> Optional[Dict]:
        """One short EPP CPU capture, used when the long window returned nothing.

        The main capture spans the whole measurement window; if the EPP pod
        restarts during it (deploy/config patch), the exec stream dies and
        the profile is lost. A 30 s capture right after the load still gives
        a usable hotspot profile for the report.
        """
        if not epp or not self.workload_pod:
            return None
        url = (f"http://{epp['ip']}:{epp['port']}"
               f"/debug/pprof/profile?seconds={seconds}")
        cmd = ["kubectl", "exec", self.workload_pod, "-n", self.namespace, "--",
               "curl", "-s", "--max-time", str(seconds + 30), url]
        cap = self._spawn_capture(cmd, seconds + 30)
        data = self._reap_capture(cap, label="epp-cpu-retry")
        if not data:
            return None
        return {"kind": "epp", "pod": epp["name"], "node": epp.get("node"),
                "port": epp["port"], "ptype": "cpu", "data": data,
                "post_load": True}

    # ── pod discovery ───────────────────────────────────────────────────────

    def discover_epp_pod(self, architecture: str) -> Optional[Dict[str, str]]:
        arch = (architecture or "aggregated").lower()
        r = self._run_kubectl([
            "get", "pods", "-n", self.namespace,
            "-l", f"inferencepool=gaie-{arch}-epp",
            "-o",
            "jsonpath={range .items[*]}{.metadata.name}{\" \"}{.status.podIP}{\" \"}{.spec.nodeName}{\"\\n\"}{end}",
        ])
        if r.returncode != 0 or not r.stdout.strip():
            return None
        line = r.stdout.strip().splitlines()[0].split()
        if len(line) < 2 or not line[1]:
            return None
        return {"name": line[0], "ip": line[1], "port": 9090,
                "node": line[2] if len(line) > 2 else None}

    def discover_vllm_pods(self, test_id: str):
        r = self._run_kubectl([
            "get", "pods", "-n", self.namespace,
            "-l", f"llm-d.ai/test-id={test_id}",
            "-o",
            'jsonpath={range .items[*]}{.metadata.name}{" "}{.spec.nodeName}{"\\n"}{end}',
        ])
        if r.returncode != 0:
            return []
        pods = []
        for line in r.stdout.strip().splitlines():
            parts = line.split()
            if not parts:
                continue
            pods.append({"name": parts[0], "node": parts[1] if len(parts) > 1 else None})
        return pods

    def _probe_vllm_port(self, pod: str) -> Optional[int]:
        # Check cache — skip probing pods that already failed on a previous test
        if pod in ProfileCollector._pprof_port_cache:
            return ProfileCollector._pprof_port_cache[pod]
        for port in (8000, 8200):
            r = self._run_kubectl([
                "exec", pod, "-n", self.namespace, "-c", "vllm", "--",
                "python3", "-c",
                f"import urllib.request,sys;\n"
                f"req=urllib.request.Request('http://localhost:{port}/debug/pprof/');\n"
                f"sys.exit(0 if urllib.request.urlopen(req,timeout=5).status==200 else 1)",
            ], timeout=20)
            if r.returncode == 0:
                ProfileCollector._pprof_port_cache[pod] = port
                return port
        ProfileCollector._pprof_port_cache[pod] = None
        return None

    # ── collection lifecycle ────────────────────────────────────────────────

    def start_cpu_captures(self, config, log_callback: Optional[Callable[[str], None]] = None,
                           torch_delay_s: int = 0) -> Dict:
        test_id = config.test_id
        selector = config.deploy_selector_id
        window = min(MAX_CPU_WINDOW_S, max(30, getattr(config, "test_duration", 300) or 300))
        enable_vllm = bool(getattr(config, "enable_pprof", False))
        self._resolve_workload_pod()
        handle = {
            "test_id": test_id,
            "window_s": window,
            "enable_vllm": enable_vllm,
            "started": time.time(),
            "epp_spawn": None,
            "epp": None,
            "vllm_spawns": [],
            "torch_procs": None,
        }

        # EPP (toggle: enable_epp_profile, default on)
        enable_epp = getattr(config, 'enable_epp_profile', True)
        epp = self.discover_epp_pod(config.architecture) if enable_epp else None
        handle["epp"] = epp
        if epp and self.workload_pod:
            url = f"http://{epp['ip']}:{epp['port']}/debug/pprof/profile?seconds={window}"
            cmd = ["kubectl", "exec", self.workload_pod, "-n", self.namespace, "--",
                   "curl", "-s", "--max-time", str(window + 30), url]
            handle["epp_spawn"] = dict(
                self._spawn_capture(cmd, window + 30),
                kind="epp", pod=epp["name"], node=epp.get("node"),
                port=epp["port"], ptype="cpu")
            if log_callback:
                log_callback(f"   \U0001f52c EPP CPU profile capture started ({window}s window, pod {epp['name']})")
        else:
            if log_callback:
                log_callback("   \u26a0\ufe0f  EPP pod/workload pod not found — skipping EPP profile capture")

        # vLLM pods (opt-in)
        if enable_vllm:
            pods = self.discover_vllm_pods(selector)
            probed = 0
            for pod in pods:
                pod_name = pod["name"] if isinstance(pod, dict) else pod
                pod_node = pod.get("node") if isinstance(pod, dict) else None
                port = self._probe_vllm_port(pod_name)
                if not port:
                    # Standard vLLM images never serve Go pprof — a permanent
                    # condition, so warn once per pod ever instead of per test
                    if log_callback and pod_name not in ProfileCollector._pprof_warned_pods:
                        ProfileCollector._pprof_warned_pods.add(pod_name)
                        log_callback(
                            f"   \u2139\ufe0f  {pod_name}: no /debug/pprof in the vLLM image (expected) — "
                            f"torch profiler covers CPU+CUDA profiling"
                        )
                    continue
                probed += 1
                code = (
                    "import urllib.request,sys\n"
                    f"sys.stdout.buffer.write(urllib.request.urlopen('http://localhost:{port}/debug/pprof/profile?seconds={window}', timeout={window + 30}).read())\n"
                )
                cmd = ["kubectl", "exec", pod_name, "-n", self.namespace, "-c", "vllm", "--",
                       "python3", "-c", code]
                handle["vllm_spawns"].append(dict(
                    self._spawn_capture(cmd, window + 60),
                    kind="vllm", pod=pod_name, node=pod_node, port=port, ptype="cpu"))
            if log_callback:
                log_callback(f"   \U0001f52c vLLM CPU profile capture started on {probed}/{len(pods)} pod(s) ({window}s window)")

            # Torch profiling (same window, separate background process).
            # torch_delay_s > 0 defers the start into the load — see
            # start_torch_profiles for why starting before the load is
            # harmful.
            handle["torch_procs"] = self.start_torch_profiles(
                selector, window, log_callback, delay_s=torch_delay_s)

        return handle

    # ── torch profiler ──────────────────────────────────────────────────────

    def start_torch_profiles(self, selector_id, window_s, log_callback=None, delay_s=0):
        """Start torch profiler on all vLLM pods via /start_profile API.

        Uses curl from the workload pod (like Go pprof) — the endpoint
        responds slowly, so fire-and-forget with short timeout.

        delay_s > 0 starts the profiler from a background thread that
        sleeps first, landing mid-load. Starting BEFORE the load couples
        the recording window to the cold-start prefill storm: the
        200-step warmup delay elapses while idle, recording begins with
        the first heavy prefills, tracing overhead slows each engine
        step, the step budget stretches across the whole attempt, and
        the load collapses (observed: 4.5-minute traced windows, ~30
        completed requests vs ~350 unprofiled). Starting ~60-90s in —
        past the prefill storm, prefix cache warm, steps fast — bounds
        recording to a short steady-state slice.
        """
        results = []

        def _start_now():
            self._resolve_workload_pod()
            pods = self.discover_vllm_pods(selector_id)
            for pod in pods:
                pod_name = pod["name"] if isinstance(pod, dict) else pod
                if not self.workload_pod:
                    continue
                r = self._run_kubectl(["get", "pod", pod_name, "-n", self.namespace,
                                        "-o", "jsonpath={.status.podIP}"])
                if r.returncode != 0 or not r.stdout.strip():
                    continue
                pod_ip = r.stdout.strip()
                started = False
                started_port = None
                start_detail = ""
                for port in [8000, 8200]:
                    ok, code, body = self._post_in_pod(pod_name, port, "start_profile", 15)
                    if ok:
                        started = True
                        started_port = port
                        start_detail = f"HTTP {code}"
                        break
                if not started:
                    # One retry after a short backoff: under load the 15s
                    # POST timeout can miss healthy pods (observed 5/8
                    # starts on a fully-running fleet)
                    time.sleep(10)
                    for port in [8000, 8200]:
                        ok, code, body = self._post_in_pod(pod_name, port, "start_profile", 30)
                        if ok:
                            started = True
                            started_port = port
                            start_detail = f"HTTP {code}"
                            break
                # Do NOT verify "armed" here: vLLM logs profiler_start (and
                # creates the trace dir) only when the engine executes its
                # first profiled step. A pod with no request yet is armed but
                # silent. Verification happens at export time, using the
                # pod's request counter to distinguish "no sample" from a
                # genuine start failure.
                if log_callback and not started:
                    log_callback(
                        f"   \u274c {pod_name} ({pod_ip}:{started_port or 8000}): "
                        f"start_profile failed ({start_detail or 'no HTTP 2xx'})"
                    )
                if started:
                    self._run_kubectl(
                        ["exec", pod_name, "-n", self.namespace, "-c", "vllm",
                         "--", "touch", "/tmp/.torch_prof_mark"],
                        timeout=15)
                results.append({"pod": pod_name, "started": started, "ip": pod_ip,
                                "port": started_port or 8000, "detail": start_detail})
            if log_callback and results:
                n_started = sum(1 for r in results if r.get("started"))
                suffix = f" (delayed {delay_s}s)" if delay_s else ""
                log_callback(f"   \U0001f52c Torch profiler requested on {n_started}/{len(results)} pod(s){suffix}")

        if delay_s > 0:
            def _delayed():
                time.sleep(delay_s)
                _start_now()
            def _delayed_start():
                time.sleep(delay_s)
                _start_now()
            t = threading.Thread(target=_delayed_start, daemon=True)
            t.start()
            # results populate asynchronously; collection runs at test end
            # (minutes later), long after the thread finishes
            return results
        _start_now()
        return results

    def wait_for_torch_export(self, handle, timeout=900, log_callback=None, force_stop_after=300):
        """HARD BARRIER: wait until every started pod's torch trace export
        has fully completed before the measurement pass may run.

        When the 500-step recording budget completes, torch exports the
        trace SYNCHRONOUSLY ON THE ENGINE THREAD — the engine freezes for
        the export duration (~3 min for a 370k-event trace). The export
        is complete when a trace file newer than the start marker exists
        in the pod's /tmp/torch_traces AND its size is stable across two
        consecutive polls (torch writes the file at completion; the
        stability check guards against a mid-write sighting).

        Straggler handling: pods the EPP gave little/no traffic under the
        short profiling load may never reach their step budget, leaving
        their profilers ARMED — abandoned, they would auto-stop and
        export MID-MEASUREMENT once pass B makes their steps tick (the
        exact bug this gate exists to prevent). After force_stop_after
        seconds, stragglers get an explicit /stop_profile: it exports
        whatever was recorded (possibly nothing, for idle pods) and
        disarms them for good. A forced pod that produces no trace file
        within 2 minutes recorded nothing (idle) — accepted and logged.

        The timeout (15 min) is a fail-safe against a wedged export —
        pass B proceeds past it with a CRITICAL log rather than hanging
        the run forever; pass B's own retry logic handles a broken
        engine.
        """
        started = [e for e in (handle.get("torch_procs") or []) if e.get("started")]
        if not started:
            return
        entry_by_pod = {e["pod"]: e for e in started}
        pending = set(entry_by_pod)
        sizes = {}      # pod -> total size of new trace files at last poll
        forced_at = {}  # pod -> time its profiler was force-stopped
        deadline = time.time() + timeout
        force_at = time.time() + force_stop_after
        t0 = time.time()
        while pending and time.time() < deadline:
            time.sleep(15)
            if pending and time.time() >= force_at:
                # Fire all straggler stops in parallel — each call blocks
                # through that pod's partial-trace export (1-2.5 min each),
                # so sequential stops would stack into minutes of gate time
                _stop_threads = []

                def _force_stop(pod_name):
                    entry = entry_by_pod[pod_name]
                    url = f"http://{entry.get('ip')}:{entry.get('port') or 8000}/stop_profile"
                    if log_callback:
                        log_callback(
                            f"   \U0001f527 Force-stopping profiler on {pod_name} — "
                            f"step budget not reached under the short load, exporting partial trace"
                        )
                    self._post_via_workload_pod(url, 180)
                    forced_at[pod_name] = time.time()
                    # Stamp on the handle so the trace summary can mark the
                    # pod as force-stopped: its trace window includes post-load
                    # idle time from the export gate, so its raw duty cycle
                    # (cuda_ms / window_s) is diluted and NOT comparable to
                    # self-stopped pods — the report computes its utilization
                    # over the profiling-load window instead.
                    try:
                        handle.setdefault("_forced_pods", []).append(pod_name)
                    except Exception:
                        pass

                for pod_name in sorted(pending - set(forced_at)):
                    t = threading.Thread(target=_force_stop, args=(pod_name,), daemon=True)
                    t.start()
                    _stop_threads.append(t)
                for t in _stop_threads:
                    t.join()
                force_at = float("inf")
            for pod_name in list(pending):
                r = self._run_kubectl(
                    ["exec", pod_name, "-n", self.namespace, "-c", "vllm", "--",
                     "bash", "-c",
                     "find /tmp/torch_traces -type f -newer /tmp/.torch_prof_mark "
                     "-exec stat -c %s {} + 2>/dev/null | awk '{s+=$1} END {print s+0}'"],
                    timeout=30)
                if r.returncode != 0:
                    continue
                total = r.stdout.strip() or "0"
                if total in ("", "0"):
                    # Forced pod with no file after 2 min recorded nothing
                    if pod_name in forced_at and time.time() - forced_at[pod_name] > 120:
                        pending.discard(pod_name)
                        if log_callback:
                            _req = self._pod_request_total(pod_name)
                            _base = (entry_by_pod.get(pod_name) or {}).get("req_start", 0) or 0
                            _delta = (_req - _base) if _req is not None else None
                            _why = (f"{_delta} requests during profiler window — no trace"
                                    if _delta is not None and _delta > 0 else
                                    "no requests during profiler window" if _delta == 0 else
                                    "request count unavailable")
                            log_callback(f"   \u2139\ufe0f  {pod_name}: no trace produced ({_why})")
                    continue  # no new file yet — export still running
                prev = sizes.get(pod_name)
                sizes[pod_name] = total
                if prev is not None and prev == total:
                    # file present AND size stable across polls — done
                    pending.discard(pod_name)
            if log_callback and pending and int(time.time() - t0) % 60 < 15:
                log_callback(f"   \u23f3 Trace export: {len(started) - len(pending)}/{len(started)} pods done "
                             f"({int(time.time() - t0)}s elapsed)")
        if log_callback:
            if pending:
                log_callback(
                    f"   \U0001f6a8 Trace export NOT complete on {len(pending)} pod(s) after {timeout}s "
                    f"({', '.join(sorted(pending))}) — proceeding to measurement as fail-safe; "
                    f"the engine may be wedged"
                )
            else:
                log_callback(f"   \u2705 Trace export complete on all {len(started)} pod(s) "
                             f"({int(time.time() - t0)}s)")

    def collect_torch_profiles(self, results, log_callback=None, written=None, test_id=None, handle=None):
        """Stop torch profilers via /stop_profile and collect traces."""
        if written is None:
            written = []
        torch_results = []
        for entry in results:
            pod_name = entry.get("pod")
            if not pod_name or not entry.get("started"):
                continue
            if not self.workload_pod:
                continue

            # Call /stop_profile on the port that worked during start.
            # With max_iterations set, the worker auto-stops mid-benchmark
            # (traces already flushed); this call stops the frontend
            # (async_llm) profiler and is a no-op for an inactive worker.
            stop_url = f"http://{entry.get('ip')}:{entry.get('port') or 8000}/stop_profile"
            if not self._post_via_workload_pod(stop_url, 120):
                logger.warning(f"stop_profile non-2xx for {pod_name}")

            # List trace files — retry while empty. The flush can lag the
            # stop_profile response, but IDLE pods (never reached the
            # 700-step window) will never produce traces no matter how
            # long we wait. 3 attempts (~35s) balances flush lag against
            # wasted time on idle pods.
            trace_files = []
            for attempt_i in range(3):
                time.sleep(10 if attempt_i else 15)
                ls_result = self._run_kubectl(
                    ["exec", pod_name, "-n", self.namespace, "-c", "vllm",
                     "--", "ls", "-lh", "/tmp/torch_traces/"], timeout=30)
                if ls_result.returncode == 0:
                    trace_files = _parse_ls_lh(ls_result.stdout)
                    if trace_files:
                        break
            try:
                _forced = bool(handle and handle.get("_forced_pods") and pod_name in handle["_forced_pods"])
                _load_window = (handle or {}).get("window_s")
                summary = {
                    "profiler": "torch",
                    "pod": pod_name,
                    "status": "stopped",
                    # Force-stopped straggler: the trace window includes
                    # post-load idle time from the export gate, so the raw
                    # duty cycle is diluted. Reports compute utilization
                    # over the profiling-load window instead.
                    "forced_stop": _forced,
                    "load_window_s": _load_window if _forced else None,
                    "trace_files": trace_files,
                    "operators": [],
                    "total_cpu_ms": 0,
                    "total_cuda_ms": 0,
                    "operator_count": 0,
                }

                # Parse the trace IN-POD into a compact summary (~6KB) —
                # raw traces are 30-80MB each and are never copied off the
                # pod (kubectl binary copies proved unreliable anyway).
                summary.update({"parsed": False})
                try:
                    b64 = _torch_parser_b64()
                    parse_result = subprocess.run(
                        ["kubectl", "exec", pod_name, "-n", self.namespace, "-c", "vllm",
                         "--", "bash", "-c",
                         "echo " + b64 + " | base64 -d > /tmp/tts.py && "
                         "python3 /tmp/tts.py /tmp/torch_traces/"],
                        capture_output=True, text=True, timeout=300,
                        env=self._kubectl_env())
                    if parse_result.returncode == 0:
                        for line in parse_result.stdout.split("\n"):
                            if line.startswith("SUMMARY_JSON:"):
                                parsed = json.loads(line[len("SUMMARY_JSON:"):])
                                summary.update(parsed)
                                summary["parsed"] = True
                                break
                    if not summary.get("parsed"):
                        logger.warning(f"trace parse no-summary {pod_name}: "
                                       f"{parse_result.stderr[-200:] if parse_result.stderr else 'rc=' + str(parse_result.returncode)}")
                except Exception as e:
                    logger.warning(f"trace parse failed {pod_name}: {e}")

                # Free the pod's ephemeral trace storage
                try:
                    subprocess.run(
                        ["kubectl", "exec", pod_name, "-n", self.namespace, "-c", "vllm",
                         "--", "bash", "-c", "rm -f /tmp/torch_traces/*.gz"],
                        capture_output=True, timeout=30,
                        env=self._kubectl_env())
                except Exception:
                    pass

                torch_results.append(summary)
                if log_callback:
                    if summary.get("parsed"):
                        log_callback(f"   \U0001f52c {pod_name}: {summary.get('kernel_count', 0)} kernels, "
                                     f"{summary.get('total_cuda_ms', 0)}ms CUDA, {summary.get('total_cpu_ms', 0)}ms CPU")
                    else:
                        if not trace_files:
                            _req = self._pod_request_total(pod_name)
                            _why = (f"{_req} requests served — profiler wrote no trace"
                                    if _req else
                                    "no requests served" if _req == 0 else
                                    "request count unavailable")
                            log_callback(f"   \U0001f52c {pod_name}: no trace ({_why})")
                        else:
                            log_callback(f"   \U0001f52c {pod_name}: {len(trace_files)} trace file(s) (parse failed)")

            except Exception as e:
                logger.warning(f"torch profile collection failed for {pod_name}: {e}")

        if log_callback and torch_results:
            log_callback(f"   \U0001f52c Torch profiles collected from {len(torch_results)} pod(s)")
        return torch_results

    # ── resolve workload pod ────────────────────────────────────────────────

    def _resolve_workload_pod(self):
        # Validate the cached pod name still exists (it may carry a
        # per-instance suffix after the base "serveit-workload-").
        if self.workload_pod and self.workload_pod.startswith("serveit-workload-"):
            r = self._run_kubectl(["get", "pod", self.workload_pod, "-n", self.namespace, "-o", "name"])
            if r.returncode == 0:
                return
        r = self._run_kubectl([
            "get", "pods", "-l", "app=serveit-workload", "-n", self.namespace,
            "-o", "jsonpath={.items[0].metadata.name}",
        ])
        if r.returncode == 0 and r.stdout.strip():
            self.workload_pod = r.stdout.strip()

    # ── finish ──────────────────────────────────────────────────────────────

    def _fetch_via_workload_pod(self, url: str, timeout_s: int) -> Optional[bytes]:
        if not self.workload_pod:
            return None
        r = subprocess.run(
            ["kubectl", "exec", self.workload_pod, "-n", self.namespace, "--",
             "curl", "-s", "--max-time", str(timeout_s), url],
            capture_output=True, timeout=timeout_s + 30, check=False,
            env=self._kubectl_env(),
        )
        if r.returncode != 0 or not r.stdout:
            return None
        return r.stdout

    def _post_in_pod(self, pod_name: str, port: int, action: str, timeout_s: int = 15):
        """POST /<action> from INSIDE the target pod; return (ok, code, body).

        Starting the profiler from the workload pod over the pod network was
        unreliable: vLLM returned 200 for some pods while their engine never
        armed. Calling the pod's own localhost API removes that network path
        and guarantees the request reaches the intended engine.
        """
        code = (
            "import urllib.request,sys;"
            f"req=urllib.request.Request('http://localhost:{port}/{action}',"
            "method='POST',data=b'{}',headers={'Content-Type':'application/json'});"
            f"print(urllib.request.urlopen(req,timeout={int(timeout_s)}).status)"
        )
        r = self._run_kubectl(
            ["exec", pod_name, "-n", self.namespace, "-c", "vllm", "--",
             "python3", "-c", code], timeout=timeout_s + 20)
        out = (r.stdout or "").strip()
        try:
            c = int(out.splitlines()[-1])
        except (ValueError, IndexError):
            c = 0
        return r.returncode == 0 and 200 <= c < 300, c, out[-200:]

    def _post_via_workload_pod_detail(self, url: str, timeout_s: int):
        """POST {} through the workload pod; return (ok, http_code, body)."""
        if not self.workload_pod:
            return False, 0, "no workload pod"
        r = subprocess.run(
            ["kubectl", "exec", self.workload_pod, "-n", self.namespace, "--",
             "curl", "-s", "-w", "\n%{http_code}",
             "-X", "POST", "-H", "Content-Type: application/json",
             "-d", "{}", "--max-time", str(timeout_s), url],
            capture_output=True, timeout=timeout_s + 30, check=False,
            env=self._kubectl_env(),
        )
        if r.returncode != 0:
            return False, 0, r.stderr.decode("utf-8", "replace")[-300:]
        raw = r.stdout.decode("utf-8", "replace")
        lines = raw.rsplit("\n", 1)
        body = lines[0] if len(lines) == 2 else raw
        try:
            code = int(lines[-1].strip())
        except (ValueError, IndexError):
            return False, 0, body[-300:]
        return 200 <= code < 300, code, body[-500:]

    def ready_torch_profiles(self, handle, model_name: str, log_callback=None,
                             timeout_s: int = 45) -> int:
        """Arm every profiler and prove it before the workload starts.

        vLLM logs profiler_start on the first engine step. Send one minimal
        request directly to each pod after /start_profile, then wait until
        every pod logs the marker. The one-token probes are far below the
        profiler's wait_iterations, so the real trace still records the
        workload, not the probes.
        """
        results = [r for r in (handle.get("torch_procs") or []) if r.get("started")]
        if not results:
            return 0
        for r in results:
            r["req_start"] = self._pod_request_total(r["pod"])
            if r.get("req_start") is None:
                r["req_start"] = 0

        # /start_profile returns before the engine has necessarily armed the
        # profiler; a probe sent too early executes unprofiled. Give it a
        # moment, then keep probing until each pod logs profiler_start.
        time.sleep(2)
        pending = {r["pod"]: r for r in results}
        deadline = time.time() + max(5, timeout_s)
        while pending and time.time() < deadline:
            for pod, r in list(pending.items()):
                if self._profiler_armed(pod, timeout_s=1):
                    r["armed"] = True
                    pending.pop(pod, None)
                    continue
                self._probe_pod(pod, r.get("ip"), model_name)
            if pending:
                time.sleep(2)
        armed = len(results) - len(pending)
        if log_callback:
            log_callback(f"   \U0001f52c Torch profiler armed on {armed}/{len(results)} pod(s) before load")
            if pending:
                log_callback(
                    "   \u274c profiler_start missing on: " + ", ".join(sorted(pending))
                )
        return armed

    def _probe_pod(self, pod_name: str, pod_ip, model_name: str):
        """One 1-token completion inside the pod, to trigger profiler_start."""
        payload = json.dumps({
            "model": model_name,
            "messages": [{"role": "user", "content": "warmup"}],
            "max_tokens": 1,
            "temperature": 0,
        })
        code = (
            "import urllib.request;"
            f"req=urllib.request.Request('http://localhost:8000/v1/chat/completions',"
            "method='POST',data=" + repr(payload.encode()) + ","
            "headers={'Content-Type':'application/json'});"
            "urllib.request.urlopen(req,timeout=30).read()"
        )
        self._run_kubectl(
            ["exec", pod_name, "-n", self.namespace, "-c", "vllm", "--",
             "python3", "-c", code], timeout=45)

    def _pod_request_total(self, pod_name: str):
        """Return vLLM request_success_total for a pod, or None if unavailable."""
        if not self.workload_pod:
            return None
        r = self._run_kubectl(["get", "pod", pod_name, "-n", self.namespace,
                               "-o", "jsonpath={.status.podIP}"], timeout=15)
        if r.returncode != 0 or not r.stdout.strip():
            return None
        ip = r.stdout.strip()
        r = subprocess.run(
            ["kubectl", "exec", self.workload_pod, "-n", self.namespace, "--",
             "curl", "-s", "--max-time", "10", f"http://{ip}:8000/metrics"],
            capture_output=True, timeout=30, check=False,
            env=self._kubectl_env(),
        )
        if r.returncode != 0:
            return None
        total = 0.0
        found = False
        for line in r.stdout.decode("utf-8", "replace").splitlines():
            if line.startswith("vllm:request_success_total"):
                try:
                    total += float(line.rsplit(" ", 1)[1])
                    found = True
                except (ValueError, IndexError):
                    continue
        return int(total) if found else None

    def _profiler_armed(self, pod_name: str, timeout_s: int = 6) -> bool:
        """Check the pod log for a fresh torch profiler_start marker.

        vLLM's /start_profile returns 200 before the engine necessarily
        arms the torch profiler. Without this check ServeIt reported
        "started on 8/8" while some pods never logged profiler_start and
        produced no trace.
        """
        deadline = time.time() + max(1, timeout_s)
        while time.time() < deadline:
            r = self._run_kubectl(
                ["logs", pod_name, "-n", self.namespace, "-c", "vllm",
                 "--since=90s"],
                timeout=20,
            )
            if r.returncode == 0 and "profiler_start" in (r.stdout or ""):
                return True
            time.sleep(1)
        return False

    def _post_via_workload_pod(self, url: str, timeout_s: int) -> bool:
        """Backward-compatible bool wrapper for _post_via_workload_pod_detail."""
        ok, _code, _body = self._post_via_workload_pod_detail(url, timeout_s)
        return ok

    def finish_captures(self, handle: Dict, config, log_callback: Optional[Callable[[str], None]] = None) -> Optional[Dict]:
        if not handle:
            return None
        self._resolve_workload_pod()
        test_id = handle.get("test_id") or config.test_id
        artifact_dir = Path(f"/mnt/storage/test-artifacts/{test_id}/profiles")
        try:
            artifact_dir.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            logger.warning(f"cannot create profile artifact dir: {e}")
            return None

        cpu_captures = []

        # 1. Reap the EPP CPU capture subprocess
        spawn = handle.get("epp_spawn")
        if spawn:
            data = self._reap_capture(spawn, label="epp-cpu")
            if data:
                cpu_captures.append({"kind": "epp", "pod": spawn["pod"],
                                     "node": spawn.get("node"),
                                     "port": spawn["port"], "ptype": "cpu", "data": data})
            else:
                retry = self._capture_epp_cpu_once(handle.get("epp"), 30)
                if retry:
                    cpu_captures.append(retry)
                    if log_callback:
                        log_callback(
                            "   \u2139\ufe0f  EPP CPU profile capture fell back to a "
                            "30s post-load profile (the main window returned nothing)")
                elif log_callback:
                    log_callback("   \u26a0\ufe0f  EPP CPU profile capture returned no data")

        # 2. Reap vLLM CPU capture subprocesses
        for spawn in handle.get("vllm_spawns", []):
            data = self._reap_capture(spawn, label=f"vllm-cpu-{spawn['pod']}")
            if data:
                cpu_captures.append({"kind": "vllm", "pod": spawn["pod"],
                                     "node": spawn.get("node"),
                                     "port": spawn["port"], "ptype": "cpu", "data": data})

        if not cpu_captures and not handle.get("enable_vllm"):
            if log_callback:
                log_callback("   \u26a0\ufe0f  No CPU profiles captured")

        # 3. Collect torch profiler traces — collect_torch_profiles copies
        #    files to artifact_dir/torch/<pod>/ internally and appends entries
        #    to torch_written (kept separate so the capture zip below stays aligned)
        torch_results = []
        if handle.get("torch_procs"):
            torch_results = self.collect_torch_profiles(handle["torch_procs"], log_callback, None, test_id, handle=handle)

        # 4. Heap + goroutine snapshots (post-load, point-in-time).
        # embed_budget is shared: snapshot blobs first, then CPU-capture blobs.
        snapshots = []
        embed_budget = MAX_EMBED_BYTES
        epp = self.discover_epp_pod(config.architecture)
        if epp:
            for ptype in ("heap", "goroutine"):
                url = f"http://{epp['ip']}:{epp['port']}/debug/pprof/{ptype}"
                data = self._fetch_via_workload_pod(url, 30)
                if data:
                    snapshots.append({"kind": "epp", "pod": epp["name"],
                                     "node": epp.get("node"), "port": epp["port"],
                                     "ptype": ptype, "data": data})
                    # Carry the raw blob within the embed budget so the
                    # DB save persists it to profiles_blob (raw .prof files
                    # are downloadable from the report)
                    if embed_budget > 0:
                        _b = base64.b64encode(data).decode("ascii")
                        if len(_b) <= embed_budget:
                            snapshots[-1]["blob"] = _b
                            embed_budget -= len(_b)

        # 5. Write CPU capture files to the artifact dir
        all_captures = cpu_captures + snapshots
        cap_written = []
        for cap in all_captures:
            out = artifact_dir / cap["kind"] / cap["pod"] / f"{cap['ptype']}.prof"
            try:
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes(cap["data"])
                _fe = {
                    "kind": cap["kind"], "pod": cap["pod"], "port": cap["port"],
                    "node": cap.get("node"),
                    "ptype": cap["ptype"], "path": str(out.relative_to(artifact_dir)),
                    "size": len(cap["data"]),
                }
                if cap.get("blob"):
                    _fe["blob"] = cap["blob"]
                cap_written.append(_fe)
            except Exception as e:
                logger.warning(f"failed writing profile {out}: {e}")

        written = cap_written

        # 6. Build the report summary
        summary = {"files": [], "epp": None, "vllm": [], "torch": torch_results}

        # Parse the EPP heap snapshot — inuse bytes + top allocation sites,
        # trended across long-run cycles for leak detection
        for cap in snapshots:
            if cap.get("ptype") == "heap":
                try:
                    from core.pprof_parser import summarize_heap_profile
                    heap = summarize_heap_profile(cap["data"])
                    if heap:
                        heap["pod"] = cap.get("pod")
                        summary["epp_heap"] = heap
                except Exception as e:
                    logger.warning(f"heap parse failed: {e}")
        for cap, meta in zip(all_captures, cap_written):
            entry = dict(meta)
            if embed_budget > 0:
                entry["blob"] = base64.b64encode(cap["data"]).decode("ascii")
                embed_budget -= len(entry["blob"])
            summary["files"].append({k: v for k, v in entry.items() if k != "blob"})
            if cap["ptype"] == "cpu":
                try:
                    parsed = summarize_cpu_profile(cap["data"], top_n=25)
                    parsed["pod"] = cap["pod"]
                    parsed["node"] = cap.get("node")
                    parsed["port"] = cap["port"]
                    if "blob" in entry:
                        parsed["blob"] = entry["blob"]
                    if cap["kind"] == "epp":
                        summary["epp"] = parsed
                    else:
                        summary["vllm"].append(parsed)
                except Exception as e:
                    logger.warning(f"failed parsing CPU profile {cap['pod']}: {e}")

        # Torch traces are parsed in-pod — no artifact files, nothing to list

        if log_callback and written:
            total_kb = sum(w["size"] for w in written) // 1024
            n_cpu = sum(1 for w in written if w["ptype"] == "cpu")
            log_callback(f"   \U0001f52c Collected {len(written)} profile file(s) ({n_cpu} CPU, {total_kb} KB) + {len(torch_results)} torch profile(s) → {artifact_dir}")

        return summary if (summary.get("epp") or summary.get("vllm") or
                          summary.get("files") or summary.get("torch")) else None
