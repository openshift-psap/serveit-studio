"""MLflow exporter for ServeIt Studio test results."""

import os
import json
import logging
from pathlib import Path
from typing import List, Optional, Dict

logger = logging.getLogger(__name__)


def _register_workspace_header(workspace):
    """Register a request header provider that injects X-Mlflow-Workspace into all SDK calls."""
    from mlflow.tracking.request_header.abstract_request_header_provider import RequestHeaderProvider
    from mlflow.tracking.request_header.registry import _request_header_provider_registry

    for p in _request_header_provider_registry:
        if getattr(p, '_serveit_workspace', False):
            p._workspace = workspace
            return

    class _Provider(RequestHeaderProvider):
        _serveit_workspace = True
        def __init__(self):
            self._workspace = workspace
        def in_context(self):
            return True
        def request_headers(self):
            # without these two methods the registry's in_context() call
            # returns None (falsy) and the provider is SILENTLY SKIPPED —
            # the workspace header never reached SDK requests and every
            # run-create failed with RESOURCE_DOES_NOT_EXIST
            return {'X-Mlflow-Workspace': self._workspace}
    _request_header_provider_registry.register(_Provider)


def _get_or_create_experiment(tracking_uri, name, workspace, username, password, insecure_tls):
    """Create or find an MLflow experiment in the target workspace via REST API."""
    import requests
    headers = {'Content-Type': 'application/json', 'X-Mlflow-Workspace': workspace}
    auth = (username, password) if username else None
    verify = not insecure_tls

    resp = requests.get(
        f'{tracking_uri}/api/2.0/mlflow/experiments/get-by-name',
        params={'experiment_name': name},
        headers=headers, auth=auth, verify=verify,
    )
    if resp.ok:
        exp = resp.json()['experiment']
        if exp.get('lifecycle_stage') == 'deleted':
            requests.post(
                f'{tracking_uri}/api/2.0/mlflow/experiments/restore',
                json={'experiment_id': exp['experiment_id']},
                headers=headers, auth=auth, verify=verify,
            )
        return exp['experiment_id']

    if resp.status_code not in (404,):
        # Do not turn authentication, permission, or server errors into a
        # create attempt; that masks the real failure and can create duplicates.
        resp.raise_for_status()

    resp = requests.post(
        f'{tracking_uri}/api/2.0/mlflow/experiments/create',
        json={'name': name},
        headers=headers, auth=auth, verify=verify,
    )
    resp.raise_for_status()
    return resp.json()['experiment_id']


def _pod_node_map(namespace):
    """Best-effort pod -> node mapping via kubectl (pods may be gone)."""
    import subprocess
    try:
        r = subprocess.run(
            ['kubectl', 'get', 'pods', '-n', namespace, '-o',
             'custom-columns=NAME:.metadata.name,NODE:.spec.nodeName,PHASE:.status.phase'],
            capture_output=True, text=True, timeout=30, check=False)
        if r.returncode != 0:
            return {}
        out = {}
        for line in (r.stdout or '').splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 2:
                out[parts[0]] = {'node': parts[1], 'phase': parts[2] if len(parts) > 2 else ''}
        return out
    except Exception:
        return {}



_SHAPE_NAMES = {
    "W1-chat": "chat (1k/512)",
    "W1-long": "long prompt (16k/800)",
    "W1-long-distinct": "long prompt, distinct prefixes",
    "W1-big-prefix": "mixed W1 (12k/1k)",
    "W2-mid-cached": "mixed W2 (6k/300, 1.5k prefix)",
    "W3-tiny": "mixed W3 (256/64)",
    "W1-burst": "burst shape",
}


def _friendly_shape(name):
    if not name:
        return ""
    if name in _SHAPE_NAMES:
        return _SHAPE_NAMES[name]
    return name.replace("W1-", "").replace("W2-", "").replace("W3-", "").replace("-", " ")


_CATALOG = None

def _run_catalog():
    """Optional {run_id: {phase, workload, ...}} from scripts/run_catalog.json.

    Generated from deck/RUN-INVENTORY.md so the MLflow description carries the
    same phase/workload labels the team uses when reading results.
    """
    global _CATALOG
    if _CATALOG is not None:
        return _CATALOG
    import os
    path = os.environ.get("SERVIT_RUN_CATALOG") or os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts", "run_catalog.json")
    try:
        with open(path) as f:
            _CATALOG = json.load(f)
    except Exception:
        _CATALOG = {}
    return _CATALOG



def archive_run_artifacts(run_id, tests, artifact_dir="/mnt/storage/test-artifacts",
                         include_disk=True):
    """Bundle an entire run's artifacts into a single .tar.gz.

    Layout:
      tests.csv
      tests/<test_id>/manifests.yaml
      tests/<test_id>/guidellm-result.json
      tests/<test_id>/files/...            (on-disk artifacts, newest copy)
      tests/<test_id>/blis/...             (scenario + trace header)

    Returns a temp path, or None when there is nothing to archive.
    """
    import csv
    import io
    import tarfile
    import tempfile

    tests = [dict(t) for t in tests]
    if not tests:
        return None

    fields = ['config_name', 'architecture', 'tensor_parallelism', 'prefill_pods',
              'decode_pods', 'status', 'ttft_p50', 'ttft_p90', 'ttft_p95', 'ttft_p99',
              'itl_p50', 'itl_p90', 'itl_p95', 'itl_p99', 'throughput_p50',
              'throughput_p90', 'throughput_p95', 'throughput_p99',
              'gpu_utilization', 'kv_cache_usage', 'lora_num_adapters', 'lora_max_loras']
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(fields)
    for t in tests:
        writer.writerow([t.get(f) if t.get(f) is not None else '' for f in fields])

    def add_bytes(tar, name, text):
        data = text.encode()
        info = tarfile.TarInfo(name)
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))

    def disk_dir_for(test_id):
        candidates = [Path(artifact_dir) / f"run-{run_id}" / test_id,
                      Path(artifact_dir) / test_id,
                      Path("/mnt/storage/results") / test_id]
        try:
            archived = sorted(
                (Path("/mnt/storage/test-artifacts").glob(f"run-archive-*/{test_id}")),
                key=lambda p: p.stat().st_mtime, reverse=True)
            candidates.append(archived[0] if archived else None)
        except OSError:
            pass
        return next((c for c in candidates if c and c.is_dir()), None)

    tmpdir = tempfile.mkdtemp(prefix="mlflow-arc-")
    tmp_path = os.path.join(tmpdir, f"run-{run_id}-artifacts.tar.gz")
    blis_dir = Path(f"/mnt/storage/blis/runs/{run_id}")
    with tarfile.open(tmp_path, "w:gz", compresslevel=6) as tar:
        add_bytes(tar, "tests.csv", buf.getvalue())
        for t in tests:
            test_id = t.get("config_name") or "test"
            base = f"tests/{test_id}"
            if t.get("manifests_yaml"):
                add_bytes(tar, f"{base}/manifests.yaml", t["manifests_yaml"])
            if t.get("guidellm_raw_json"):
                add_bytes(tar, f"{base}/guidellm-result.json", t["guidellm_raw_json"])
            if include_disk:
                d = disk_dir_for(test_id)
                if d:
                    tar.add(str(d), arcname=f"{base}/files")
                if blis_dir.is_dir():
                    for f in (list(blis_dir.glob(f"{test_id}.yaml"))
                              + list(blis_dir.glob(f"{test_id}*.trace-header.yaml"))):
                        tar.add(str(f), arcname=f"{base}/blis/{f.name}")
    return tmp_path

def _describe_run(run_dict, run_config, tests):
    """Build a human-readable MLflow run name, description and extra tags.

    The name answers "what is this run?" at a glance: model, real vs
    simulation, workload class, router version, exploration setting, fleet
    size and date. The description expands the same facts, plus schedule and
    the best configuration if the optimizer recorded one.
    """
    cfg = run_config or {}
    model = run_dict.get("model") or "unknown"
    model_short = model.split("/")[-1]
    blis = bool(cfg.get("use_blis"))
    kind = "BLIS" if blis else "Real"
    trace = (cfg.get("dataset_source_mode") or "").lower() == "wekatrace"
    lora = bool(cfg.get("lora_enabled"))
    epp = cfg.get("epp_default_version") or "3.6"
    if epp == "auto":
        epp = "3.6"
    alpha = None
    ecfg = cfg.get("epp_config")
    if isinstance(ecfg, dict):
        alpha = ecfg.get("explorationProbability")

    if trace:
        workload = "AgentX recording"
        workload_class = "agentx"
    elif lora:
        n = cfg.get("lora_num_adapters")
        mode = cfg.get("lora_benchmark_mode") or "round-robin"
        levels = cfg.get("lora_sweep_levels") or []
        workload = f"LoRA {n} adapters ({mode}{', ' + str(len(levels)) + ' levels' if levels else ''})"
        workload_class = "lora"
    elif cfg.get("parallel_workloads"):
        pws = cfg.get("parallel_workloads") or []
        workload = " + ".join(_friendly_shape(w.get("name") or f"W{i+1}") for i, w in enumerate(pws))
        if len(pws) == 1:
            raw = (pws[0].get("name") or "").lower()
            workload_class = "chat" if "chat" in raw else ("long_prompt" if "long" in raw else "single")
        else:
            workload_class = "mixed"
    elif run_dict.get("is_single_test"):
        workload = f"ISL {run_dict.get('isl')} / OSL {run_dict.get('osl')}"
        workload_class = "single"
    else:
        workload = f"ISL {run_dict.get('isl')} / OSL {run_dict.get('osl')}"
        workload_class = "single"
    if run_dict.get("turns") and run_dict["turns"] > 1:
        workload += f", {run_dict['turns']} turns"

    if blis:
        nodes = cfg.get("blis_cluster_nodes") or 1
        instances = cfg.get("single_test_replicas")
    else:
        nodes = len(cfg.get("selected_nodes") or []) or 1
        instances = cfg.get("single_test_replicas")

    created = (run_dict.get("created_at") or "")[:10]
    cat = _run_catalog().get(str(run_dict.get("id") or ""))
    if cat and cat.get("nodes") and " / " in cat["nodes"]:
        _n, _i = cat["nodes"].split(" / ", 1)
        _pinned = "pinned" in _n
        try:
            nodes = int(_n.split()[0])
        except ValueError:
            pass
        try:
            instances = int(_i.split()[0])
        except ValueError:
            pass
    else:
        _pinned = False
    if cat:
        name_bits = [str(run_dict.get("id")), cat.get("phase") or kind, model_short]
        run_name = " · ".join(str(b) for b in name_bits)
        if len(run_name) > 150:
            run_name = run_name[:149] + "…"
    else:
        name_bits = [model_short, kind, workload, f"EPP {epp}"]
    if not cat:
        if alpha:
            name_bits.append(f"α={alpha:g}")
        if nodes:
            name_bits.append(f"{nodes}n" + (f"/{instances}i" if instances else ""))
        if created:
            name_bits.append(created[5:])
        run_name = " · ".join(str(b) for b in name_bits)
        if len(run_name) > 150:
            run_name = run_name[:149] + "…"

    lines = [f"**{kind} run — {workload}**", ""]
    if cat:
        lines.append(f"- **Phase:** {cat.get('phase', '')}")
        lines.append(f"- **Inventory workload:** {cat.get('workload', '')}")
        fleet = cat.get("nodes", "")
        if " / " in fleet:
            n, i = fleet.split(" / ", 1)
            fleet = f"{n} node(s) · {i} instances"
        router = cat.get("epp", "")
        bits = [fleet]
        if router and router not in ("—", "-"):
            bits.append(f"EPP {router}")
        if cat.get("alpha"):
            bits.append(f"α={cat['alpha']}")
        lines.append("- **Fleet / router:** " + " · ".join(b for b in bits if b))
        if cat.get("schedule"):
            lines.append(f"- **Schedule:** {cat['schedule']}")
        if cat.get("used"):
            lines.append(f"- **Used in:** {cat['used']}")
        lines.append("")
    lines.append(f"- **Model:** {model}")
    if blis:
        lines.append(f"- **Target:** BLIS simulation, {nodes} node(s), {instances or '?'} instances")
    else:
        lines.append(f"- **Target:** real hardware, {nodes} node(s){' (pinned)' if _pinned else ''}, "
                     f"{instances or run_dict.get('max_gpus')} replicas")
    _epp_shown = epp if epp and epp != "auto" else (cat.get("epp") if cat and cat.get("epp") not in ("—", "") else None)
    if _epp_shown:
        lines.append(f"- **Router:** EPP {_epp_shown}" + (f", exploration α={alpha:g}" if alpha else ", exploration off"))
    if run_dict.get("goal"):
        goal_h = {"long_run": "long-run stability", "full_coverage": "full coverage"}.get(run_dict["goal"], run_dict["goal"])
        lines.append(f"- **Goal:** {goal_h} · status {run_dict.get('status')}")
    dur = run_dict.get("test_duration")
    cycles = run_dict.get("long_run_cycles") or cfg.get("long_run_cycles")
    if dur and not (cat and cat.get("schedule")):
        lines.append(f"- **Schedule:** {dur} s per test" + (f" × {cycles} cycles" if cycles else ""))
    try:
        _durs, _exh, _dexc = [], 0, 0
        for t in tests:
            m = json.loads(t.get("metrics_json") or "{}")
            if m.get("benchmark_duration_s") is not None:
                _durs.append(float(m["benchmark_duration_s"]))
            if m.get("requests_exhausted"):
                _exh += 1
            if m.get("duration_exceeded"):
                _dexc += 1
        if _durs:
            lines.append(
                f"- **Actual runs:** {min(_durs):.1f}–{max(_durs):.1f} s "
                f"({_exh}/{len(_durs)} ended with requests_exhausted, "
                f"{_dexc}/{len(_durs)} hit duration_exceeded)"
            )
    except Exception:
        pass
    if cfg.get("parallel_workloads"):
        lines.append("- **Shapes:**")
        for w in cfg["parallel_workloads"]:
            bits = [_friendly_shape(w.get("name", "shape")), f"ISL {w.get('isl')}", f"OSL {w.get('osl')}"]
            if w.get("prefix_tokens"):
                bits.append(f"prefix {w['prefix_tokens']}")
            if w.get("concurrency"):
                bits.append(f"{w['concurrency']} clients")
            lines.append("  - " + " · ".join(str(b) for b in bits))
    if trace:
        lines.append(f"- **Recording:** {cfg.get('wekatrace_source') or 'AgentX trace'} "
                     f"(max {cfg.get('wekatrace_max_traces') or 'all'} traces)")
    if lora:
        lines.append(f"- **LoRA:** {cfg.get('lora_num_adapters')} adapters, mode {cfg.get('lora_benchmark_mode')}, "
                     f"sweep {cfg.get('lora_sweep_levels') or 'none'}")
    if cfg.get("speculative_method"):
        lines.append(f"- **Speculative:** {cfg.get('speculative_method')} ({cfg.get('speculative_config_num_tokens')} tokens)")
    if run_dict.get("turns") and run_dict["turns"] > 1:
        lines.append(f"- **Conversation:** {run_dict['turns']} turns")
    names = sorted({(t.get("config_name") or "") for t in tests if t.get("config_name")})
    if names:
        import re as _re
        bases = {}
        for n in names:
            base = _re.sub(r"-c\d+$", "", n)
            bases.setdefault(base, 0)
            bases[base] += 1
        if len(bases) <= 3:
            summary = "; ".join(f"{b} ({c} cycle{'s' if c > 1 else ''})" for b, c in bases.items())
        else:
            summary = ", ".join(list(bases)[:6]) + ("…" if len(bases) > 6 else "")
        lines.append(f"- **Tests ({len(names)}):** {summary}")
    opt = run_dict.get("optimal_config")
    if opt:
        try:
            o = json.loads(opt) if isinstance(opt, str) else opt
            keep = ("optimal_decode_tp", "optimal_prefill_tp", "optimal_tp",
                    "concurrency", "sustainable_throughput_rps", "total_tests_run")
            best = ", ".join(f"{k}={v}" for k, v in o.items()
                             if k in keep and v not in (None, 0, 0.0, False)
                             and not isinstance(v, (dict, list)))
            if best:
                lines.append(f"- **Recorded optimum:** {best}")
        except (json.JSONDecodeError, TypeError):
            pass
    if run_dict.get("notes"):
        lines.append("")
        lines.append(f"**Notes:** {run_dict['notes']}")

    tags = {
        "serveit.kind": kind.lower(),
        "serveit.workload_class": workload_class,
        "serveit.epp_version": str(epp),
        "serveit.nodes": str(nodes or ""),
    }
    if instances:
        tags["serveit.instances"] = str(instances)
    if alpha:
        tags["serveit.alpha"] = f"{alpha:g}"
    if lora:
        tags["serveit.lora_adapters"] = str(cfg.get("lora_num_adapters") or "")
        tags["serveit.lora_mode"] = str(cfg.get("lora_benchmark_mode") or "")
    if trace:
        tags["serveit.trace"] = "wekatrace"
    if cat and cat.get("phase"):
        tags["serveit.phase"] = cat["phase"][:250]
        if cat.get("used"):
            tags["serveit.used_in"] = cat["used"][:150]
    return run_name, "\n".join(lines), tags


def export_to_mlflow(
    db_path: str,
    tracking_uri: str,
    username: Optional[str],
    password: Optional[str],
    experiment_name: str,
    run_id: int,
    test_ids: Optional[List[str]] = None,
    artifact_dir: str = '/mnt/storage/test-artifacts',
    insecure_tls: bool = False,
    project_name: Optional[str] = None,
    include_artifacts: bool = True,
    include_tests: bool = True,
) -> Dict:
    """Export test results to MLflow.

    Args:
        db_path: Path to SQLite database
        tracking_uri: MLflow tracking server URI
        username: MLflow username (optional)
        password: MLflow password (optional)
        experiment_name: MLflow experiment name
        run_id: Database run ID to export
        test_ids: Specific test IDs to export (None = all)
        artifact_dir: Base directory for test artifacts

    Returns:
        Dict with export results
    """
    try:
        import mlflow
    except ImportError:
        return {'success': False, 'error': 'mlflow package not installed. Run: pip install mlflow'}

    import sqlite3

    workspace = os.environ.get('SERVEIT_MLFLOW_WORKSPACE') or username or 'default'
    if username:
        os.environ['MLFLOW_TRACKING_USERNAME'] = username
    if password:
        os.environ['MLFLOW_TRACKING_PASSWORD'] = password
    if insecure_tls:
        os.environ['MLFLOW_TRACKING_INSECURE_TLS'] = 'true'
    else:
        os.environ.pop('MLFLOW_TRACKING_INSECURE_TLS', None)

    _register_workspace_header(workspace)
    mlflow.set_tracking_uri(tracking_uri)

    experiment_id = _get_or_create_experiment(
        tracking_uri, experiment_name, workspace, username, password, insecure_tls,
    )
    mlflow.set_experiment(experiment_id=experiment_id)

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row

    # Get run info
    run_row = conn.execute(
        'SELECT * FROM optimization_runs WHERE id = ?', (run_id,)
    ).fetchone()
    if not run_row:
        conn.close()
        return {'success': False, 'error': f'Run {run_id} not found'}

    # Get tests
    query = 'SELECT * FROM test_configurations WHERE run_id = ?'
    params = [run_id]
    if test_ids:
        placeholders = ','.join('?' for _ in test_ids)
        query += f' AND config_name IN ({placeholders})'
        params.extend(test_ids)
    query += ' ORDER BY id'

    tests = conn.execute(query, params).fetchall()
    if not tests:
        conn.close()
        return {'success': False, 'error': 'No tests found for this run'}

    exported = []
    errors = []

    run_dict = dict(run_row)
    model = run_dict['model']
    model_short = model.split('/')[-1] if model else 'unknown'
    run_config = json.loads(run_dict['config_json']) if run_dict['config_json'] else {}
    goal = run_dict['goal'] or 'ttft'
    notes = run_dict.get('notes') or ''

    mlflow_run_name, description, describe_tags = _describe_run(run_dict, run_config, [dict(t) for t in tests])

    with mlflow.start_run(run_name=mlflow_run_name, description=description) as parent_run:
        mlflow.log_params({
            'model': model,
            'isl': run_dict['isl'],
            'osl': run_dict['osl'],
            'num_users': run_dict['num_users'],
            'goal': goal,
            'test_duration': run_dict['test_duration'],
            'max_gpus': run_dict['max_gpus'],
        })
        extra_params = {}
        if run_dict.get('workload_mode'):
            extra_params['workload_mode'] = run_dict['workload_mode']
        if run_dict.get('rate_type'):
            extra_params['rate_type'] = run_dict['rate_type']
        if run_dict.get('prefix_cache_hit_pct'):
            extra_params['prefix_cache_hit_pct'] = run_dict['prefix_cache_hit_pct']
        if run_dict.get('turns') and run_dict['turns'] > 1:
            extra_params['turns'] = run_dict['turns']
        if run_dict.get('speculative_method'):
            extra_params['speculative_method'] = run_dict['speculative_method']
        if extra_params:
            mlflow.log_params(extra_params)
        llmd_image = run_config.get('image', '')
        llmd_version = llmd_image.split(':')[-1] if ':' in llmd_image else ''
        scheduler_image = run_config.get('scheduler_image', '')
        scheduler_version = scheduler_image.split(':')[-1] if ':' in scheduler_image else ''

        tags = {
            **describe_tags,
            'mlflow.source.name': 'serveit-studio',
            'mlflow.source.type': 'LOCAL',
            'serveit.model': model,
            'serveit.model_short': model_short,
            'serveit.status': run_dict['status'],
            'serveit.goal': goal,
            'serveit.run_id': str(run_id),
            'serveit.total_gpus': str(run_dict['max_gpus']),
        }
        if project_name:
            tags['serveit.project'] = project_name
            mlflow.log_param('project', project_name)
        # node correlation: capture the live pod -> node mapping for the
        # run's namespace (pods still up post-run); logged per test below
        _namespace = run_config.get('namespace') or ''
        _pod_nodes = _pod_node_map(_namespace) if _namespace else {}
        if llmd_version:
            tags['serveit.llmd_version'] = llmd_version
        if scheduler_version:
            tags['serveit.scheduler_version'] = scheduler_version
        if run_config.get('gpu_type'):
            tags['serveit.gpu_model'] = run_config['gpu_type']
        if notes:
            tags['serveit.notes'] = notes[:250]
        if run_config.get('cluster_name'):
            tags['serveit.cluster'] = run_config['cluster_name']
        if run_config.get('namespace'):
            tags['serveit.namespace'] = run_config['namespace']
        mlflow.set_tags(tags)

        if include_artifacts:
            _arc = archive_run_artifacts(run_id, [dict(t) for t in tests], artifact_dir)
            if _arc:
                mlflow.log_artifact(_arc)
                try:
                    os.unlink(_arc)
                    os.rmdir(os.path.dirname(_arc))
                except OSError:
                    pass

        if not include_tests:
            # Compact mode: one MLflow run per ServeIt run, with averaged
            # metrics on the parent and the single run-level archive above.
            numeric = {}
            for t in tests:
                d = dict(t)
                for f in ('ttft_p50', 'ttft_p90', 'ttft_p95', 'ttft_p99',
                          'itl_p50', 'itl_p90', 'itl_p95', 'itl_p99',
                          'throughput_p50', 'throughput_p90', 'throughput_p95',
                          'throughput_p99', 'gpu_utilization', 'kv_cache_usage',
                          'lora_num_adapters', 'lora_max_loras'):
                    v = d.get(f)
                    if isinstance(v, (int, float)):
                        numeric.setdefault(f, []).append(float(v))
            agg = {f'{k}_mean': sum(v) / len(v) for k, v in numeric.items() if v}
            agg['tests_total'] = float(len(tests))
            mlflow.log_metrics(agg)
            mlflow.set_tag('serveit.tests_exported', 'archive')
            exported.append(run_dict.get('id'))
            return {'success': True, 'parent_run_id': parent_run.info.run_id,
                    'exported': [run_dict.get('id')], 'errors': [], 'total': 1}

        for test in tests:
            test_id = test['config_name']
            status = test['status']

            if status not in ('completed', 'passed'):
                continue

            try:
                tc = json.loads(test['test_config_json']) if test['test_config_json'] else {}
                test_dict = dict(test)
                arch = test_dict.get('architecture') or tc.get('architecture', '')
                tp = test_dict['tensor_parallelism']
                child_name = f"{test_id} ({arch} TP{tp})" if arch else f"{test_id} (TP{tp})"

                with mlflow.start_run(run_name=child_name, nested=True) as child_run:
                    child_tags = {
                        'mlflow.source.name': 'serveit-studio',
                        'serveit.model_short': model_short,
                        'serveit.architecture': arch,
                        'serveit.tp': str(tp),
                        'serveit.total_gpus': str(run_dict['max_gpus']),
                        'serveit.prefill_pods': str(test_dict['prefill_pods']),
                        'serveit.decode_pods': str(test_dict['decode_pods']),
                    }
                    if test_dict.get('decode_tp'):
                        child_tags['serveit.decode_tp'] = str(test_dict['decode_tp'])
                    if llmd_version:
                        child_tags['serveit.llmd_version'] = llmd_version
                    if run_config.get('gpu_type'):
                        child_tags['serveit.gpu_model'] = run_config['gpu_type']
                    if project_name:
                        child_tags['serveit.project'] = project_name
                    mlflow.set_tags(child_tags)

                    # ── Node correlation ──────────────────────────────
                    # Per-pod metrics keyed by pod AND node so MLflow
                    # searches can slice by either. Sources: torch profile
                    # summaries + resource snapshots (real runs), engine
                    # report instances (BLIS runs).
                    mj = {}
                    if test_dict.get('metrics_json'):
                        try:
                            mj = json.loads(test_dict['metrics_json'])
                        except (json.JSONDecodeError, TypeError):
                            mj = {}
                    node_metrics = {}
                    node_pods = {}
                    torch = ((mj.get('pprof') or {}).get('torch') or [])
                    for t in torch:
                        pod = t.get('pod') or ''
                        if not pod:
                            continue
                        node = (_pod_nodes.get(pod) or {}).get('node') or 'unknown'
                        node_pods.setdefault(node, []).append(pod)
                        if t.get('kernel_count'):
                            node_metrics[f'pod.{pod}.cuda_ms'] = float(t.get('total_cuda_ms') or 0)
                            node_metrics[f'pod.{pod}.kernels'] = float(t['kernel_count'])
                            node_metrics[f'node.{node}.cuda_ms'] = node_metrics.get(f'node.{node}.cuda_ms', 0) + float(t.get('total_cuda_ms') or 0)
                    snap = mj.get('resource_snapshot') or {}
                    for pod, s in snap.items():
                        node = (_pod_nodes.get(pod) or {}).get('node') or 'unknown'
                        node_pods.setdefault(node, []).append(pod)
                        if s.get('rss_mb'):
                            node_metrics[f'pod.{pod}.rss_mb'] = float(s['rss_mb'])
                        if s.get('cpu_m'):
                            node_metrics[f'pod.{pod}.cpu_m'] = float(s['cpu_m'])
                    am = mj.get('additional_metrics') or {}
                    if am.get('blis'):
                        for inst, rep in (am.get('instance_report') or {}).items():
                            node_metrics[f'instance.{inst}.completed'] = float(rep.get('completed_requests') or 0)
                            if rep.get('e2e_mean_ms') is not None:
                                node_metrics[f'instance.{inst}.e2e_mean_ms'] = float(rep['e2e_mean_ms'])
                        node_pods['simulation'] = sorted((am.get('instances') or {}).keys())
                    if node_metrics:
                        mlflow.log_metrics(node_metrics)
                    if node_pods:
                        mlflow.log_dict({'namespace': _namespace, 'nodes': node_pods,
                                         'pod_nodes': _pod_nodes}, 'pod-node-map.json')


                    # Log params
                    params = {
                        'architecture': test_dict.get('architecture') or tc.get('architecture', ''),
                        'tensor_parallelism': test_dict['tensor_parallelism'],
                        'prefill_pods': test_dict['prefill_pods'],
                        'decode_pods': test_dict['decode_pods'],
                        'gpu_memory_utilization': tc.get('gpu_memory_utilization', ''),
                        'max_num_seqs': tc.get('max_num_seqs', ''),
                        'block_size': tc.get('block_size', ''),
                        'max_model_len': tc.get('max_model_len', ''),
                        'network_type': tc.get('network_type', ''),
                        'enable_prefix_caching': tc.get('enable_prefix_caching', ''),
                    }
                    if test_dict.get('decode_tp'):
                        params['decode_tp'] = test_dict['decode_tp']
                    mlflow.log_params({k: v for k, v in params.items() if v != '' and v is not None})

                    # Log metrics
                    metrics = {}
                    for field in ['ttft_p50', 'ttft_p90', 'ttft_p95', 'ttft_p99',
                                  'itl_p50', 'itl_p90', 'itl_p95', 'itl_p99',
                                  'throughput_p50', 'throughput_p90', 'throughput_p95', 'throughput_p99',
                                  'gpu_utilization', 'kv_cache_usage']:
                        val = test_dict.get(field)
                        if val is not None:
                            metrics[field] = float(val)

                    # Add metrics from metrics_json if available
                    if test_dict.get('metrics_json'):
                        try:
                            mj = json.loads(test_dict['metrics_json'])
                            for k, v in mj.items():
                                if isinstance(v, (int, float)) and k not in metrics:
                                    metrics[k] = float(v)
                        except (json.JSONDecodeError, TypeError):
                            pass

                    if metrics:
                        mlflow.log_metrics(metrics)

                    exported.append(test_id)
                    logger.info(f"Exported {test_id} to MLflow run {child_run.info.run_id}")

            except Exception as e:
                errors.append({'test_id': test_id, 'error': str(e)})
                logger.error(f"Failed to export {test_id}: {e}")

    conn.close()

    return {
        'success': True,
        'parent_run_id': parent_run.info.run_id,
        'exported': exported,
        'errors': errors,
        'total': len(exported),
    }

def export_all_to_mlflow(
    db_path: str,
    tracking_uri: str,
    username: Optional[str],
    password: Optional[str],
    experiment_name: str,
    artifact_dir: str = '/mnt/storage/test-artifacts',
    insecure_tls: bool = False,
    project_name: Optional[str] = None,
    run_ids: Optional[List[int]] = None,
    limit: Optional[int] = None,
    dry_run: bool = False,
    include_artifacts: bool = True,
    include_tests: bool = True,
) -> Dict:
    """Export every run that has completed tests (or a given subset).

    Returns a summary with per-run results. In dry-run mode it only builds
    the run names/descriptions and touches nothing.
    """
    import sqlite3
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    if run_ids:
        placeholders = ','.join('?' for _ in run_ids)
        rows = conn.execute(
            f'SELECT * FROM optimization_runs WHERE id IN ({placeholders}) ORDER BY id',
            list(run_ids)).fetchall()
    else:
        rows = conn.execute(
            """SELECT r.* FROM optimization_runs r
               WHERE EXISTS (SELECT 1 FROM test_configurations t
                             WHERE t.run_id=r.id AND t.status IN ('completed','passed'))
               ORDER BY r.id""").fetchall()
    conn.close()

    results = []
    for run in rows[:limit] if limit else rows:
        rd = dict(run)
        tests = [{'config_name': rd.get('id')}]
        try:
            cfg = json.loads(rd.get('config_json') or '{}')
        except (json.JSONDecodeError, TypeError):
            cfg = {}
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        tests = conn.execute(
            "SELECT * FROM test_configurations WHERE run_id=? ORDER BY id", (rd['id'],)).fetchall()
        conn.close()
        if not tests:
            continue
        name, desc, _ = _describe_run(rd, cfg, [dict(t) for t in tests])
        if dry_run:
            results.append({'run_id': rd['id'], 'name': name, 'tests': len(tests)})
            print(f"[{rd['id']}] {name}  ({len(tests)} tests)")
            continue
        try:
            res = export_to_mlflow(
                db_path=db_path, tracking_uri=tracking_uri, username=username,
                password=password, experiment_name=experiment_name, run_id=rd['id'],
                artifact_dir=artifact_dir, insecure_tls=insecure_tls, project_name=project_name,
                include_artifacts=include_artifacts, include_tests=include_tests)
            results.append({'run_id': rd['id'], 'name': name, 'result': res})
        except Exception as e:
            logger.error("export failed for run %s: %s", rd['id'], e)
            results.append({'run_id': rd['id'], 'name': name, 'error': str(e)})
    ok = sum(1 for r in results if r.get('result', {}).get('success') or r.get('name') and dry_run)
    return {'success': True, 'runs': len(results), 'exported': ok, 'details': results}
