"""SocketIO event handlers — real-time browser communication."""

import dataclasses
import os
import re
import sys
import json
import time
import sqlite3
import logging
import subprocess
from datetime import datetime
from typing import Optional, Dict

from flask import session, request, jsonify, has_request_context
from flask_socketio import emit as _socketio_emit
from gevent import spawn, sleep as gsleep



# Cluster policy: tolerate ALL node taints (incl. tenant reservations) for
# per-node model-download jobs. Set DOWNLOAD_TOLERATE_ALL_TAINTS=true on the
# server for shared clusters where caches must be staged on tainted nodes.
_DOWNLOAD_TOLERATE_ALL = os.environ.get('DOWNLOAD_TOLERATE_ALL_TAINTS', '').lower() in ('1', 'true', 'yes')

def emit(event, *args, **kwargs):
    """Emit a Socket.IO event. Uses flask_socketio.emit when in a Socket.IO request context,
    falls back to socketio.emit (broadcast) when called from REST or background tasks."""
    try:
        if has_request_context():
            return _socketio_emit(event, *args, **kwargs)
    except RuntimeError:
        pass
    from web.app_context import socketio
    kwargs.pop('room', None)
    kwargs.pop('to', None)
    return socketio.emit(event, *args, **kwargs)

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from web.app_context import (
    app, socketio, get_db, DB_PATH, TARGET_NAMESPACE,
    STATE_FILE,
    state, state_lock, APP_PATH,
    _session_lock, _SESSION_TIMEOUT_SECS
)

from core import SystemScanner
from core.k8s_utils import KubectlRunner
from core.token_secret import stage_user_token_secret, link_user_token_secret, delete_user_token_secret
from core.config_redaction import redact_config

from web.optimization import log_to_ui, run_optimization_background, stream_job_logs, reset_optimization_state, mark_jobs_abandoned
from web.database import save_state, save_deployment_template, get_resumable_run

logger = logging.getLogger(__name__)

def _backup_socket_allowed(operation='backup_socket'):
    """Socket.IO counterpart of web.auth._require_backup_auth.

    The /api/backup_* and /api/download_* HTTP routes are token-gated in the
    Flask before_request hook, but Socket.IO handlers never pass through it —
    so the compression entry points check the same predicate here.
    """
    import hmac
    expected = os.environ.get('SERVEIT_BACKUP_TOKEN') or os.environ.get('AUTO_LOGIN_TOKEN', '')
    auth = request.authorization if request else None
    if (expected and auth and auth.type.lower() == 'bearer' and auth.token
            and hmac.compare_digest(auth.token.encode(), expected.encode())):
        return True
    from web.auth import instance_session_valid
    allowed = 'user' in session and instance_session_valid()
    try:
        from core.security_audit import audit
        audit('instance.backup_access', actor=session.get('user') or 'service',
              outcome='success' if allowed else 'denied', operation=operation)
    except Exception:
        pass
    return allowed


# --- SocketIO Events ---

from core.lru_ttl_cache import TtlCache, token_fingerprint as _token_fp

WIZARD_SCHEMA = 8  # current wizard step numbering (post-renumber)
# Legacy (pre-renumber) wizard had 7 steps in this order:
#   1 Goal → 2 Model → 3 Workload → 4 Test Config → 5 Infrastructure → 6 EPP → 7 Review
LEGACY_STEP_MAP = {1: 1, 2: 3, 3: 5, 4: 6, 5: 2, 6: 7, 7: 8}


def remap_legacy_step(step, config):
    """Remap a pre-renumber wizard step index; mutates+returns config."""
    try:
        parsed = int(step or 1)
    except (TypeError, ValueError):
        parsed = 1
    remapped = LEGACY_STEP_MAP.get(parsed, max(1, min(WIZARD_SCHEMA, parsed)))
    if isinstance(config, dict):
        config = dict(config)
        config['wizard_step_schema'] = WIZARD_SCHEMA
    return remapped, config

_PREVIEW_SCAN_CACHE = TtlCache(1, 120)  # namespace -> ClusterResources snapshot
_PREVIEW_MODEL_CACHE = TtlCache(32, 300)
_PREVIEW_RESULT_CACHE = TtlCache(64, 120)

@socketio.on('connect')
def handle_connect():
    """Handle client connection — enforce single active UI tab."""
    import time as _time
    from flask import request as flask_request
    from web.auth import _auth_bypass_effective, instance_session_valid
    proxy_identity = request.environ.get('serveit.proxy_identity')
    # Use bypass helper: AUTH_DISABLED alone does not bypass if sensitive env present
    if not _auth_bypass_effective() and not proxy_identity and (not session.get('user') or not instance_session_valid()):
        return False
    sid = flask_request.sid
    username = proxy_identity['user'] if proxy_identity else session.get('user', 'unknown')
    tab_id = flask_request.args.get('tab_id', '')

    with _session_lock:
        # Check if existing session is stale (no heartbeat)
        if state['active_ui_session'] and state['active_ui_session']['sid'] != sid:
            elapsed = _time.time() - state['active_ui_session'].get('last_heartbeat', 0)
            if elapsed > _SESSION_TIMEOUT_SECS:
                print(f"Stale session from {state['active_ui_session']['username']} (no heartbeat for {elapsed:.0f}s) — clearing")
                state['active_ui_session'] = None

        if state['active_ui_session'] and state['active_ui_session']['sid'] != sid:
            # Same tab reconnecting after socket drop — update the SID
            if tab_id and state['active_ui_session'].get('tab_id') == tab_id:
                state['active_ui_session']['sid'] = sid
                state['active_ui_session']['last_heartbeat'] = _time.time()
                print(f'Client {sid} ({username}) reconnected same tab')
                _replay_state_to_client()
                return

            emit('session_locked', {
                'username': state['active_ui_session']['username'],
                'connected_at': state['active_ui_session']['connected_at'],
            })
            print(f"Client {sid} ({username}) blocked — UI in use by {state['active_ui_session']['username']}")
            return

        state['active_ui_session'] = {
            'sid': sid,
            'tab_id': tab_id,
            'username': username,
            'connected_at': datetime.now().strftime('%H:%M:%S'),
            'last_heartbeat': _time.time(),
        }
    print(f'Client {sid} ({username}) is now the active UI session')
    emit('session_granted')
    _replay_state_to_client()


def _run_greenlet_alive():
    """True if the optimization run is provably still alive.

    The state entry (_optimization_greenlet) is the fast path, but it can go
    stale while the actual work greenlet is still running (a second spawn
    overwriting the entry, an in-memory state reset, or a bookkeeping race).
    Before force-stopping a run we also look for recent run activity in
    console_logs — an actively working run writes logs at least every ~35s
    (pod waits, load polls, benchmark monitor).

    Only run-phase logs count. Model downloads / staging stream through the
    same console_logs table but tag every line with job_name (stream_job_logs);
    treating those as run activity resurrected dead runs as "running" after a
    browser refresh mid-download (Step 8 + Stop Optimization with nothing
    executing). Optimization phases log without job_name.

    The recency window scales with the latest run's status: a 'running' run
    can go quiet for minutes during cold model loads, image pulls and
    CUDA-graph capture, so it gets 10 minutes; anything else (stopped/empty)
    keeps the short 2-minute window so a stopped run does not linger as
    running on refresh.

    A run whose latest DB row is 'completed' is definitively finished — its
    completion logs are recent but must NOT keep the UI in the running state.
    """
    greenlet = state.get('_optimization_greenlet')
    if greenlet is not None and not greenlet.dead:
        return True
    try:
        with get_db() as conn:
            run_row = conn.execute(
                'SELECT status FROM optimization_runs ORDER BY id DESC LIMIT 1'
            ).fetchone()
            window_minutes = 10 if (run_row and run_row['status'] == 'running') else 2
            if run_row and run_row['status'] in ('completed', 'interrupted', 'failed'):
                return False
            # Only run-phase logs prove a run is alive — staging/download
            # streaming tags every line with job_name.
            row = conn.execute(
                'SELECT timestamp FROM console_logs WHERE job_name IS NULL ORDER BY id DESC LIMIT 1'
            ).fetchone()
        if row and row['timestamp']:
            from datetime import datetime, timedelta
            ts = datetime.fromisoformat(row['timestamp'])
            if (datetime.now() - ts) < timedelta(minutes=window_minutes):
                return True
    except Exception:
        # DB unreadable — do NOT report "not alive": callers force-stop the
        # run and rewrite its DB row on a False verdict, and a transient DB
        # error must never kill a healthy run. Fail toward non-destructive.
        return True
    return False


def _replay_state_to_client():
    """Send current optimization status and recent logs to the calling client."""
    optimization_running = state['optimization_running']
    try:
        with get_db() as conn:
            row = conn.execute('''
                SELECT optimization_running
                FROM ui_session_state
                WHERE id = 1
            ''').fetchone()
            if row:
                optimization_running = bool(row['optimization_running'])
    except Exception as e:
        print(f"Warning: Could not load optimization_running from database: {e}")

    if optimization_running:
        if not _run_greenlet_alive():
            optimization_running = False
            with state_lock:
                state['optimization_running'] = False
                save_state()
            try:
                with get_db() as conn:
                    conn.execute('UPDATE ui_session_state SET optimization_running = 0 WHERE id = 1')
                    conn.execute("UPDATE optimization_runs SET status = 'stopped' WHERE status = 'running'")
            except Exception:
                pass
    elif _run_greenlet_alive():
        # Flag says stopped but the run is provably alive (stale flag from a
        # bookkeeping race) — report the true state so the UI shows Stop.
        optimization_running = True

    emit('status_update', {
        'running': optimization_running,
        'config': redact_config(state['current_config'] or {})
    })

    try:
        with get_db() as conn:
            logs = conn.execute(
                '''SELECT timestamp, log_type, message
                   FROM console_logs
                   ORDER BY id DESC
                   LIMIT 100'''
            ).fetchall()
            for log in reversed(logs):
                emit('console_log', {
                    'type': log['log_type'],
                    'message': log['message'],
                    'replayed': True,
                })
            if len(logs) > 0:
                emit('console_log', {
                    'type': 'info',
                    'message': f'Replayed {len(logs)} recent log messages',
                    'replayed': False,
                })
    except Exception as e:
        print(f"Warning: Could not replay logs: {e}")


@socketio.on('take_over')
def handle_take_over():
    """New client takes over — kick old session, keep optimization running."""
    import time as _time
    from flask import request as flask_request
    sid = flask_request.sid
    username = session.get('user') or flask_request.args.get('username') or 'API client'
    tab_id = flask_request.args.get('tab_id', '')

    with _session_lock:
        if state['active_ui_session'] and state['active_ui_session']['sid'] != sid:
            old_sid = state['active_ui_session']['sid']
            old_user = state['active_ui_session']['username']
            socketio.emit('session_kicked', {
                'taken_by': username,
            }, to=old_sid)
            try:
                socketio.server.disconnect(old_sid, namespace='/')
            except Exception:
                pass
            print(f'Session takeover: {username} kicked {old_user}')

        state['active_ui_session'] = {
            'sid': sid,
            'tab_id': tab_id,
            'username': username,
            'connected_at': datetime.now().strftime('%H:%M:%S'),
            'last_heartbeat': _time.time(),
        }

    emit('session_granted')
    _replay_state_to_client()


@socketio.on('disconnect')
def handle_disconnect():
    """Clear active session if the disconnecting client was the active one."""
    from flask import request as flask_request
    sid = flask_request.sid
    with _session_lock:
        if state['active_ui_session'] and state['active_ui_session']['sid'] == sid:
            print(f"Active UI session disconnected ({state['active_ui_session']['username']})")
            state['active_ui_session'] = None
        else:
            print(f'Non-active client disconnected ({sid})')


@socketio.on('heartbeat')
def handle_heartbeat():
    """Update last heartbeat timestamp for the active session."""
    from web.auth import instance_session_valid
    if not instance_session_valid():
        from flask_socketio import disconnect
        disconnect()
        return
    import time as _time
    from flask import request as flask_request
    sid = flask_request.sid
    with _session_lock:
        if state['active_ui_session'] and state['active_ui_session']['sid'] == sid:
            state['active_ui_session']['last_heartbeat'] = _time.time()

@socketio.on('save_config')
def handle_save_config(data):
    """Save UI configuration and step to database.

    Args:
        data: Dictionary containing:
            - config: User configuration (model, isl, osl, etc.)
            - current_step: Current wizard step (1-8)
    """
    try:
        config = dict(data.get('config', {}))
        if 'namespace' in config:
            from web.app_context import workload_namespace
            try:
                workload_namespace(config['namespace'])
            except ValueError as e:
                emit('error', {'message': str(e)})
                return
            config.pop('namespace', None)
        config['wizard_step_schema'] = WIZARD_SCHEMA
        current_step = data.get('current_step', 0)

        # If config is locked by REST/API, skip all DB writes — API controls state
        with state_lock:
            config_locked = state.get('config_locked', False)

        if config_locked:
            emit('save_config_result', {'success': True})
            return

        with get_db() as conn:
            # BLIS guard: never persist a stale model that the simulator can't price.
            # A previous non-BLIS gallery (695 models) can leave quantized/FP8-dynamic
            # ids like RedHatAI/Llama-3.2-1B-Instruct-FP8-dynamic in the saved config;
            # when the user flips to BLIS mode without re-picking, the stale id
            # would otherwise travel to the optimizer and spam "can't simulate".
            # Clear it server-side so the wizard forces a gallery pick.
            if config.get('use_blis') and config.get('model'):
                try:
                    _blis_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'web', 'static', 'blis-models.json')
                    if not os.path.isfile(_blis_path):
                        _blis_path = os.path.join(APP_PATH, 'web', 'static', 'blis-models.json')
                    if os.path.isfile(_blis_path):
                        with open(_blis_path) as _bf:
                            _blis_ids = {m.get('id') for m in json.load(_bf)}
                        if config.get('model') not in _blis_ids:
                            print(f"BLIS guard: clearing stale model {config.get('model')!r} not in {len(_blis_ids)} simulatable models")
                            config['model'] = None
                            config['model_cache_verified'] = False
                            config['model_cache_verified_for'] = None
                            config['model_cache_verified_dest'] = None
                            config['model_cache_ready'] = False
                except Exception as e:
                    print(f"BLIS guard check failed: {e}")
            # Preserve a server-persisted verified flag against stale client
            # overwrites: a download that just succeeded persists verified=true
            # server-side; a concurrent save_config from a tab that still has
            # verified=false must not clobber it (otherwise Step 3 wedges with
            # "Download the model to continue" even though the PVC already has
            # the files). Only preserve when the model and storage destination
            # haven't changed — an intentional storage change must invalidate.
            try:
                _existing_row = conn.execute('SELECT config_json FROM ui_session_state WHERE id = 1').fetchone()
                _existing = json.loads(_existing_row['config_json']) if _existing_row and _existing_row['config_json'] else {}
                if _existing.get('model_cache_verified') and not config.get('model_cache_verified'):
                    if _existing.get('model_cache_verified_for') == config.get('model') and _existing.get('model_cache_verified_dest'):
                        _storage_keys = ('pvc_name', 'pvc_size', 'storage_class', 'use_existing_pvc',
                                         'existing_pvc_name', 'existing_pvc', 'per_node_storage',
                                         'node_nfs_pvcs', 'local_disk_path')
                        _same_storage = all(_existing.get(k) == config.get(k) for k in _storage_keys)
                        if _same_storage:
                            config['model_cache_verified'] = True
                            config['model_cache_verified_for'] = _existing['model_cache_verified_for']
                            config['model_cache_verified_dest'] = _existing['model_cache_verified_dest']
                            config['model_cache_ready'] = True
            except Exception:
                pass
            conn.execute('''
                INSERT INTO ui_session_state (id, config_json, current_step, optimization_running, updated_at)
                VALUES (1, ?, ?, 0, ?)
                ON CONFLICT(id) DO UPDATE SET
                    config_json = excluded.config_json,
                    current_step = excluded.current_step,
                    updated_at = excluded.updated_at
            ''', (json.dumps(redact_config(config)), current_step, datetime.now().isoformat()))

        # Broadcast config update to all connected clients (except sender)
        socketio.emit('config_updated', {
            'config': redact_config(config),
            'current_step': current_step
        }, skip_sid=request.sid)

        emit('save_config_result', {'success': True})

    except Exception as e:
        print(f"Error saving config: {e}")
        emit('save_config_result', {'success': False, 'error': str(e)})

@socketio.on('load_config')
def handle_load_config():
    """Load UI configuration and step from database."""
    try:
        with get_db() as conn:
            row = conn.execute('''
                SELECT config_json, current_step, optimization_running
                FROM ui_session_state
                WHERE id = 1
            ''').fetchone()

            # Check if there's a running optimization
            running_opt = conn.execute('''
                SELECT id FROM optimization_runs
                WHERE status = 'running'
                LIMIT 1
            ''').fetchone()

            is_running = bool(running_opt)

            if is_running:
                if not _run_greenlet_alive():
                    is_running = False
                    with state_lock:
                        state['optimization_running'] = False
                        save_state()
                    conn.execute('UPDATE ui_session_state SET optimization_running = 0 WHERE id = 1')
                    conn.execute("UPDATE optimization_runs SET status = 'stopped' WHERE status = 'running'")
            elif _run_greenlet_alive():
                # No 'running' row but the work greenlet is provably alive
                # (run row wrongly marked stopped mid-run) — show the true
                # state so the UI offers Stop instead of a Start that would
                # kill the live run.
                is_running = True

            if row:
                config = json.loads(row['config_json']) if row['config_json'] else {}
                current_step = row['current_step']
                # Wizard was renumbered 7→8 steps in ecefe58. Sessions carrying the
                # wizard_step_schema marker use new numbering; anything without it is
                # pre-renumber and gets remapped once here (then stamped).
                # Gate solely on the wizard_step_schema marker: marker present ⇒ new
                # numbering (step unchanged); marker missing ⇒ legacy pre-renumber
                # session (remap once, then stamp).
                if config.get('wizard_step_schema') != WIZARD_SCHEMA:
                    current_step, config = remap_legacy_step(current_step, config)
                    try:
                        conn.execute(
                            'UPDATE ui_session_state SET config_json = ?, current_step = ?, updated_at = ? WHERE id = 1',
                            (json.dumps(config), current_step, datetime.now().isoformat()))
                    except Exception as e:
                        print(f'Warning: failed to stamp wizard_step_schema=8: {e}')

                # If there's a running optimization, force step to Review (monitoring)
                if is_running:
                    current_step = 8

                emit('load_config_result', {
                    'success': True,
                    'config': redact_config(config),
                    'current_step': current_step,
                    'optimization_running': is_running,
                    'namespace': TARGET_NAMESPACE
                })
            else:
                # No saved session - check if there's a running optimization
                current_step = 8 if is_running else 1

                emit('load_config_result', {
                    'success': True,
                    'config': {},
                    'current_step': current_step,
                    'optimization_running': is_running,
                    'namespace': TARGET_NAMESPACE
                })

            # Emit button state update to ensure UI is in sync
            emit('status_update', {
                'running': is_running,
                'message': 'Optimization running' if is_running else 'Ready to start'
            })

    except Exception as e:
        print(f"Error loading config: {e}")
        emit('load_config_result', {'success': False, 'error': str(e)})

def _kill_existing_run():
    """Kill any running optimization greenlet and clean up state.
    NOTE: caller must NOT hold state_lock when calling this."""
    # Fleet leak fix: label-based cleanup of ALL ServeIt workloads via DeploymentManager
    # This ensures half-deployed or previous-step workloads do not leak when a new run kills the old one.
    try:
        from core.deployment_manager import DeploymentManager
        from web.app_context import TARGET_NAMESPACE as _NS
        ns = _NS
        DeploymentManager(namespace=ns).cleanup_all_serveit_workloads(
            log_callback=lambda msg: emit('console_log', {'type': 'info', 'message': msg}) if 'emit' in globals() else None)
    except Exception:
        pass
    greenlet = state.get('_optimization_greenlet')
    if not greenlet or greenlet.dead:
        state['optimization_running'] = False
        return
    socketio.emit('console_log', {'type': 'warning', 'message': '🛑 Stopping previous run before starting new one...'})
    state['_stop_requested'] = True
    state['optimization_running'] = False
    save_state()
    # Kill kubectl subprocesses (except port-forward) to unblock the greenlet
    try:
        subprocess.run(['bash', '-c', "ps aux | grep kubectl | grep -v port-forward | grep -v grep | awk '{print $2}' | xargs -r kill -9"],
                       capture_output=True, timeout=5, check=False)
    except Exception:
        pass
    for _ in range(10):
        gsleep(0.2)
        if greenlet.dead:
            break
    if not greenlet.dead:
        greenlet.kill()
        gsleep(0.1)
    try:
        with get_db() as conn:
            conn.execute('''
                UPDATE optimization_runs SET status = 'stopped', completed_at = ?
                WHERE status = 'running'
            ''', (datetime.now().isoformat(),))
    except Exception:
        pass
    state['_stop_requested'] = False
    state['_optimization_greenlet'] = None


# Buckets a HF client exception belongs to the "repo is gone or this token
# may not see it" class — mirrors web/routes_api._classify_model_info_error's
# not_accessible set (keep in sync if huggingface_hub renames these).
_HF_NOT_ACCESSIBLE = {'GatedRepoError', 'RepositoryNotFoundError',
                      'RevisionNotFoundError', 'EntryNotFoundError',
                      'RepoNotFoundError', 'AccessDeniedError',
                      'AuthorizationError'}


def _probe_hf_access(model, token):
    """Probe the repo the same way the download job will.

    'ok'             — some usable credential read it
    'not_accessible' — every credential the job could use got a definitive
                       repo/access answer (404/401/403 class)
    'unknown'        — transient/infrastructure failure; never block on this
    """
    try:
        from huggingface_hub import HfApi
    except Exception:
        return 'unknown'
    try_tokens = [token] if token else []
    try:
        from web.routes_api import _get_hf_token_fallback
        try:
            fallback = _get_hf_token_fallback()
        except Exception:
            fallback = None
        if fallback and fallback not in try_tokens:
            try_tokens.append(fallback)
    except Exception:
        pass
    if not try_tokens:
        # No credential anywhere — the job's own error path reports it.
        return 'unknown'
    definite = 0
    for t in try_tokens:
        try:
            HfApi(token=t).model_info(model)
            return 'ok'
        except Exception as e:
            if type(e).__name__ in _HF_NOT_ACCESSIBLE:
                definite += 1
            else:
                # A network/hub hiccup on any path — don't block the click.
                return 'unknown'
    return 'not_accessible' if definite == len(try_tokens) else 'unknown'


def _emit_download_rejection(model):
    """Sender-scoped in-flight rejection — the clicking tab goes 'blocked';
    the owning downloading tab keeps its lock, watchdog and auto-advance
    untouched (a rejection must never reach it)."""
    emit('model_download_result', {'model': model, 'success': False,
                                   'mode': 'in_flight',
                                   'pvcs': [],
                                   'jobs': [],
                                   'job_name': None,
                                   'reason': 'A model download is already in progress',
                                   'auto_start': False,
                                   'storage_setup': False,
                                   'error': 'A model download is already in progress'})


@app.route('/api/model-download/status')
def model_download_status():
    """Is a model download in flight right now?

    The hard-refresh resume path keys off this: a persisted 'downloading'
    record in the browser must not re-lock the step when the server already
    knows the download is over (terminal failure consumed by no live tab).
    """
    with state_lock:
        in_flight = bool(state.get('_model_download_in_flight'))
    return jsonify({'in_flight': in_flight})


@socketio.on('download_model_now')
def handle_download_model_now(data):
    """Stage the selected model into the Step-2 storage (PVC or hostPath).

    Selection-time staging: jobs are created for the chosen destination and
    HF snapshot_download skips files already present. Failures surface as
    model_download_result{success: false, error: ...}; never hangs silently.
    """
    with state_lock:
        if state.get('_model_download_in_flight'):
            # Requester-only — the other tab is mid-download and must not see this.
            _emit_download_rejection((data or {}).get('model') if isinstance(data, dict) else '')
            return
        state['_model_download_in_flight'] = True

    try:
        try:
            return _download_model_now_inner(data)
        except Exception:
            import traceback
            tb = traceback.format_exc()
            logger.exception('model download crashed')
            # The dest-key source is the ui_session_state row, not state —
            # we don't know it here, so omit it rather than guess wrong.
            _emit_download_failure((data or {}).get('model') if isinstance(data, dict) else '',
                                   f'Model download failed internally: {tb.splitlines()[-1][:200]} — see server logs')
    finally:
        with state_lock:
            state['_model_download_in_flight'] = False


def _download_model_now_inner(data):
    data = data or {}
    model = (data.get('model') or '').strip()
    if not model:
        cfg = (state.get('current_config') or {})
        model = (cfg.get('model') or '').strip()
    if not model:
        emit('error', {'message': 'No model selected'})
        _emit_download_failure(model, 'No model selected',
                                mode=_mode_or_none(state.get('current_config') or {}))
        return
    if len(model) > 512:
        emit('error', {'message': 'Model name too long'})
        _emit_download_failure(model[:64], f'Model name too long ({len(model)} chars > 512)',
                                mode=_mode_or_none(state.get('current_config') or {}))
        return
    if not _validate_model_id(model):
        err = f'Invalid model id {model!r} — expected org/name (e.g. meta-llama/Llama-3.1-8B-Instruct)'
        emit('error', {'message': err})
        _emit_download_failure(model, err,
                                mode=_mode_or_none(state.get('current_config') or {}))
        return
    from web.benchmark_jobs import active_handoff
    if active_handoff():
        emit('error', {'message': 'A benchmark handoff is already running'})
        _emit_download_failure(model, 'Benchmark handoff in progress — wait for it to finish',
                                mode=_mode_or_none(state.get('current_config') or {}))
        return
    hf_token = (data.get('hf_token') or '').strip()
    if not hf_token:
        hf_token = (state.get('current_config') or {}).get('hf_token') or os.environ.get('HF_TOKEN')
    # None ⇒ the job renders secretKeyRef: llm-d-hf-token (cluster secret fallback)

    # Fail fast on repos HF says definitively don't exist / aren't readable —
    # one cheap model_info probe per credential the job could use, before any
    # pod is created. Transient answers never block; the jobs handle those.
    if _probe_hf_access(model, hf_token) == 'not_accessible':
        msg = (f'{model} is not accessible on Hugging Face — the repo was removed, renamed, '
               f'or your token lacks access. Pick a different model, or add/update a working '
               f'Hugging Face token in Settings, then re-select the model.')
        log_to_ui(f'❌ {msg}', 'error')
        _emit_download_failure(model, msg, mode=_mode_or_none(state.get('current_config') or {}))
        return

    # No byte-level pre-flight: the download jobs skip files already present
    # (HF snapshot_download verifies etags/sizes), so re-running is cheap and
    # avoids the flaky per-PVC verify pods (kubectl timeouts on a busy cluster).
    # Destination honors the Step-2 storage decision — the payload carries the
    # user's latest choices because save_config is async and the DB may lag.
    saved_cfg = _load_saved_config_from_db()
    payload_storage = {k: data.get(k) for k in
                       ('use_existing_pvc', 'existing_pvc_name', 'per_node_storage',
                        'node_nfs_pvcs', 'local_disk_path', 'pvc_name', 'pvc_size',
                        'storage_class')
                       if data.get(k) is not None}
    saved_cfg = {**saved_cfg, **payload_storage}
    # Stage LoRA adapters and the speculative draft model too when the user
    # enabled them — selection-time staging must produce a run-ready cache.
    lora_gen = lora_template_args(saved_cfg)
    _draft = _pick_draft_model(saved_cfg, model)
    _draft_warning = None

    existing_pvc = _existing_pvc_target(saved_cfg)
    if saved_cfg.get('use_existing_pvc') and not saved_cfg.get('existing_pvc_name') and existing_pvc:
        log_to_ui(f'📦 "Use existing PVC" is ticked with no existing PVC chosen — using {existing_pvc} (the PVC field) as the destination', 'info')
    mode = _storage_mode(saved_cfg)
    if mode == 'existing':
        if not _wait_for_pvc_bound(existing_pvc, TARGET_NAMESPACE, timeout_s=10, poll_s=1):
            log_to_ui(f'❌ Existing PVC {existing_pvc} is missing or not Bound — pick a Ready PVC in Step 2', 'error')
            _emit_download_failure(model, 'existing PVC is not Bound — pick a Ready PVC in Step 2',
                                    mode='existing', pvcs=[existing_pvc])
            return
        pvcs = [existing_pvc]
        log_to_ui(f'📦 Downloading {model} into existing PVC {existing_pvc}… (already-present files are skipped)', 'info')
    elif mode == 'local_disk':
        log_to_ui(f'📦 Local NVMe selected — the model will be downloaded to {saved_cfg["local_disk_path"]}/model-cache on each GPU node at storage setup', 'info')
        socketio.emit('model_download_result', {'model': model, 'success': True, 'staged': False, 'mode': 'local_disk'})
        return
    elif mode == 'per_node':
        try:
            pvcs = _node_cache_pvcs(TARGET_NAMESPACE)
        except Exception as e:
            logger.exception('could not list per-node model-cache PVCs')
            log_to_ui(f'❌ Could not list per-node model-cache PVCs: {e}', 'error')
            _emit_download_failure(model, f'could not list per-node model-cache PVCs: {e}', mode='per_node')
            return
        configured = saved_cfg.get('node_nfs_pvcs') or []
        configured_names = [e.get('pvc_name') for e in configured if e.get('pvc_name')]
        pvcs = [n for n in pvcs if n in set(configured_names)]
        bound_names = set(pvcs)
        missing = [n for n in configured_names if n not in bound_names]
        if missing:
            node_pvcs_ready = _ensure_node_cache_pvcs(saved_cfg, TARGET_NAMESPACE)
            if node_pvcs_ready:
                pvcs = [n for n in _node_cache_pvcs(TARGET_NAMESPACE) if n in set(configured_names)]
                bound_names = set(pvcs)
                missing = [n for n in configured_names if n not in bound_names]
        if missing:
            log_to_ui(f'❌ Per-node cache PVCs not Ready: {missing} — those nodes would never get the model', 'error')
            _emit_download_failure(model, 'per-node cache PVC(s) not Ready — fix the NFS storage classes (names above)',
                                    mode='per_node', pvcs=sorted(missing))
            return
        if not pvcs:
            log_to_ui('❌ Could not create per-node model-cache PVCs — see console', 'error')
            _emit_download_failure(model, 'could not create per-node model-cache PVCs — fix the NFS storage classes or storage setup',
                                    mode='per_node')
            return
        log_to_ui(f'📦 Downloading {model} to {len(pvcs)} node cache PVC(s)… (already-present files are skipped)', 'info')
    if mode == 'shared':
        if saved_cfg.get('per_node_storage') and not (saved_cfg.get('node_nfs_pvcs') or []):
            log_to_ui('ℹ️ Per-node storage requested but no NFS classes configured — staging into the shared serveit-cache PVC instead', 'info')
        pvc_name = saved_cfg.get('pvc_name') or 'serveit-cache'
        if not _ensure_shared_pvc(pvc_name, TARGET_NAMESPACE,
                                  saved_cfg.get('storage_class') or '',
                                  saved_cfg.get('pvc_size') or '256'):
            _emit_download_failure(model, 'shared PVC is not Ready — stage at storage setup or fix the PVC',
                                    mode='shared', pvcs=[pvc_name])
            return
        pvcs = [pvc_name]
        mode = 'shared'
        log_to_ui(f'📦 Downloading {model} into shared PVC {pvc_name}… (already-present files are skipped)', 'info')
    try:
        # Selection-time staging forwards the same LoRA args as the storage
        # flow — adapters are generated into the shared/PVC cache in the same
        # job that downloads the weights (snapshot skip makes re-runs cheap).
        # Token fallback is handled inside _download_model_to_pvcs (one bounded retry).
        ok, failed_pvcs = _download_model_to_pvcs(model, pvcs, TARGET_NAMESPACE, hf_token, mode=mode, storage_setup=False, **lora_gen)
        if ok and _draft:
            log_to_ui(f'📥 Also staging speculative draft model: {_draft}', 'info')
            _draft_ok, _draft_failed = _download_model_to_pvcs(_draft, pvcs, TARGET_NAMESPACE, hf_token, mode=mode, storage_setup=False)
            if not _draft_ok:
                # Non-fatal at selection time: the main model staged fine.
                # Surfaced as a warning; the verified fast-path re-ensures the
                # draft (and hard-fails there) before any run is launched.
                _draft_warning = f'Draft model {_draft} failed to stage on: {", ".join(_draft_failed)} — the main model is staged, but speculative decoding needs the draft; storage setup re-stages it (and aborts the run if it still fails)'
                log_to_ui(f'⚠️ {_draft_warning}', 'warning')
    except Exception as e:
        logger.exception('model download crashed')
        log_to_ui(f'❌ Model download crashed: {e}', 'error')
        try:
            _pvcs = list(pvcs)
        except Exception:
            _pvcs = []
        _emit_download_failure(model, f'Download crashed: {e} — see server logs for the full traceback',
                                mode=_mode_or_none(saved_cfg), pvcs=_pvcs,
                                jobs=[_job_name(p) for p in _pvcs])
        return
    if not ok:
        failed_list = failed_pvcs or pvcs
        _emit_download_failure(model, 'Model download failed — see console for the job logs (job names above)',
                                mode=mode, pvcs=failed_list,
                                jobs=[_job_name(p) for p in failed_list])
        return
    # Build dest from the PVCs we just staged (not a re-query of saved_cfg
    # which may be stale or carry a different mode); retry the uid fetch
    # so a transient apiserver hiccup doesn't wedge the wizard on Step 3.
    try:
        # Prefer the pvcs/mode we already resolved; fall back to _dest_key
        # for local-disk and edge cases where pvcs is synthetic.
        if mode in ('shared', 'existing', 'per_node') and pvcs:
            # Direct uid-keyed dest from the staged pvcs
            dest_parts = []
            for pvc in sorted(pvcs):
                uid = _pvc_uid(pvc, TARGET_NAMESPACE)
                if not uid:
                    raise ValueError(f'destination PVC uid unresolvable for {pvc} — treat as unverifiable')
                # per_node dest encodes pvc:uid per entry, shared/existing just uid
                if mode == 'per_node':
                    dest_parts.append(f'{pvc}:{uid}')
                else:
                    dest_parts.append(uid)
            dest = f"{mode}:{','.join(dest_parts)}"
        else:
            dest = _dest_key({**saved_cfg, **data})
    except Exception:
        logger.warning('dest-key resolution failed after a successful download — client will re-stage at storage setup', exc_info=True)
        dest = None
    # Persist verified flag server-side so a disconnected client or a stale
    # save_config overwrite cannot wedge the wizard on Step 3 with validated
    # files already on the PVC.
    if dest:
        try:
            with get_db() as conn:
                row = conn.execute('SELECT config_json, current_step FROM ui_session_state WHERE id = 1').fetchone()
                cur_cfg = json.loads(row['config_json']) if row and row['config_json'] else dict(saved_cfg)
                cur_step = row['current_step'] if row and row['current_step'] is not None else 3
                cur_cfg['model_cache_verified'] = True
                cur_cfg['model_cache_verified_for'] = model
                cur_cfg['model_cache_verified_dest'] = dest
                cur_cfg['model_cache_ready'] = True
                cur_cfg['wizard_step_schema'] = WIZARD_SCHEMA
                conn.execute('UPDATE ui_session_state SET config_json = ?, updated_at = ? WHERE id = 1',
                             (json.dumps(redact_config(cur_cfg)), datetime.now().isoformat()))
                # Broadcast to all clients so the UI re-derives without waiting
                # for the downloading tab's save_config round-trip.
                socketio.emit('config_updated', {'config': redact_config(cur_cfg), 'current_step': cur_step})
        except Exception:
            logger.warning('failed to persist verified flag server-side', exc_info=True)
    socketio.emit('model_download_result', {'model': model, 'success': True, 'pvcs': pvcs, 'mode': mode, 'dest': dest,
                                            **({'warning': _draft_warning} if _draft_warning else {})})


@socketio.on('start_optimization')
def handle_start_optimization(data):
    """Start an optimization run."""

    # The wizard spelling wins when both aliases are present: run-setting
    # snapshots may contain a stale num_users alongside an edited users value.
    data = dict(data or {})
    if 'namespace' in data:
        from web.app_context import workload_namespace
        try:
            workload_namespace(data['namespace'])
        except ValueError as e:
            emit('error', {'message': str(e)})
            return
        data.pop('namespace', None)
    if 'users' in data:
        data['num_users'] = data['users']

    # Don't clobber a selection-time staging job — the client blocks the UI,
    # but REST/CLI can still call Start mid-download.
    if state.get('_model_download_in_flight'):
        emit('error', {'message': 'A model download is in progress — wait for it to complete, then try Start'})
        return

    from web.benchmark_jobs import active_handoff
    if active_handoff():
        emit('error', {'message': 'A benchmark handoff is already running'})
        return
    # Snapshot running state under lock, kill outside lock (save_state() re-enters state_lock)
    _need_kill = False
    with state_lock:
        _gl = state.get('_optimization_greenlet')
        if state['optimization_running'] or (_gl and not _gl.dead):
            _need_kill = True
    if _need_kill:
        _kill_existing_run()
        with state_lock:
            _gl2 = state.get('_optimization_greenlet')
            if state['optimization_running'] or (_gl2 and not _gl2.dead):
                emit('error', {'message': 'Another optimization is still shutting down — retry in a moment'})
                return

    # Sync the wizard state to the config this run actually uses. REST/API
    # starts pass the full config in the payload; without this the UI's
    # Review screen and wizard steps keep showing the last-saved browser
    # state (stale defaults) while the run uses entirely different values.
    # Merge payload over the saved state so omitted fields keep their
    # current values; normalize model_name -> model; never persist tokens.
    try:
        with get_db() as conn:
            row = conn.execute('SELECT config_json FROM ui_session_state WHERE id = 1').fetchone()
            saved = json.loads(row['config_json']) if row and row['config_json'] else {}
        _sync = {**saved, **{k: v for k, v in data.items() if k not in ('hf_token', 'run_id', 'resume_run_id')}}
        _sync['wizard_step_schema'] = WIZARD_SCHEMA
        if data.get('model') and not data.get('model_name'):
            _sync['model'] = data['model']
        elif data.get('model_name'):
            _sync['model'] = data['model_name']
        with get_db() as conn:
            conn.execute('''
                INSERT INTO ui_session_state (id, config_json, current_step, optimization_running, updated_at)
                VALUES (1, ?, 8, 1, ?)
                ON CONFLICT(id) DO UPDATE SET
                    config_json = excluded.config_json,
                    current_step = excluded.current_step,
                    updated_at = excluded.updated_at
            ''', (json.dumps(redact_config(_sync)), datetime.now().isoformat()))
        socketio.emit('config_updated', {'config': redact_config(_sync), 'current_step': 8})
    except Exception as e:
        print(f"Warning: session-state sync on start failed: {e}")

    # Guard: a run without a model silently skips the model download and
    # crash-loops at deploy with LocalEntryNotFoundError (vLLM is offline,
    # HF_HUB_OFFLINE=1). Fail fast with an actionable message.
    _start_model = None
    with state_lock:
        _start_model = (state.get('current_config') or {}).get('model') or data.get('model')
    if not _start_model:
        _saved_model = None
        try:
            with get_db() as conn:
                row = conn.execute('SELECT config_json FROM ui_session_state WHERE id = 1').fetchone()
                if row and row['config_json']:
                    _saved_model = json.loads(row['config_json']).get('model')
        except Exception:
            pass
        _start_model = _start_model or _saved_model
    if not _start_model:
        log_to_ui('❌ Cannot start: no model selected. Choose a model on Step 1 before starting.', 'error')
        socketio.emit('status_update', {'running': False, 'message': 'No model selected'})
        return

    with state_lock:
        # Always regenerate the test plan — a cached plan from a previous
        # run carries stale parameters (ISL/OSL/QPS/goal), silently running
        # the wrong workload even when the user changed every field in the UI.
        # The plan is cheap to regenerate from the current saved config.
        if state.get('current_test_plan'):
            state['current_test_plan'] = None
            log_to_ui('🔄 Test plan regenerated from current config (cached plan cleared)', 'info')
        # If no test plan, auto-generate one if network/storage are already configured
        if not state['current_test_plan'] or not state['current_test_plan'].can_proceed:
            saved_cfg = _load_saved_config_from_db()
            merged = {**saved_cfg, **data}
            has_model = merged.get('model')
            has_infra = merged.get('use_blis') or merged.get('storage_class') or merged.get('existing_pvc_name')

            if has_model and has_infra:
                log_to_ui('🔄 No test plan found — auto-generating (cluster scan + test plan)...', 'info')
                try:
                    handle_generate_test_plan(merged)
                    import gevent
                    for _ in range(60):
                        if state['current_test_plan'] and state['current_test_plan'].can_proceed:
                            break
                        gevent.sleep(1)
                except Exception as e:
                    log_to_ui(f'❌ Auto-scan failed: {e}', 'error')

            if not state['current_test_plan'] or not state['current_test_plan'].can_proceed:
                missing = []
                if not has_model:
                    missing.append('model name')
                if not has_infra:
                    missing.append('storage class')
                if not merged.get('network_type'):
                    missing.append('network type')
                if missing:
                    error_msg = f"Cannot start: missing configuration — {', '.join(missing)}. Please complete the setup wizard (Steps 1-2) first."
                else:
                    error_msg = 'Cannot start: test plan generation failed. Check the console for details.'
                if state.get('current_test_plan') and state['current_test_plan'].error_message:
                    error_msg = f"Cannot start: {state['current_test_plan'].error_message}"
                log_to_ui(f'❌ {error_msg}', 'error')
                emit('error', {'message': error_msg})
                return

        state['optimization_running'] = True
        # Merge over the existing config — a start payload that only carries
        # a subset (e.g. REST {model}) must not wipe the rest
        state['current_config'] = {**(state.get('current_config') or {}), **(data or {})}
        save_state()

        # Update database to reflect optimization running
        try:
            with get_db() as conn:
                conn.execute('''
                    UPDATE ui_session_state
                    SET optimization_running = 1,
                        updated_at = ?
                    WHERE id = 1
                ''', (datetime.now().isoformat(),))
        except Exception as e:
            print(f"Warning: Failed to update optimization_running in database: {e}")

    # Broadcast to all clients that optimization started
    socketio.emit('status_update', {'running': True, 'message': 'Optimization started'})

    # Start optimization in background greenlet
    state['_optimization_greenlet'] = spawn(run_optimization_background, data)

@socketio.on('resume_optimization')
def handle_resume_optimization(data):
    """Resume a previous optimization run directly from DB state."""

    from web.benchmark_jobs import active_handoff
    if active_handoff():
        emit('error', {'message': 'A benchmark handoff is already running'})
        return
    _need_kill = False
    with state_lock:
        _gl = state.get('_optimization_greenlet')
        if state['optimization_running'] or (_gl and not _gl.dead):
            _need_kill = True
    if _need_kill:
        _kill_existing_run()
        with state_lock:
            _gl2 = state.get('_optimization_greenlet')
            if state['optimization_running'] or (_gl2 and not _gl2.dead):
                emit('error', {'message': 'Another optimization is still shutting down — retry in a moment'})
                return

    _raw_run_id = data.get('run_id')
    if _raw_run_id is None:
        emit('error', {'message': 'No run_id provided for resume'})
        return
    try:
        run_id = int(_raw_run_id)
        if run_id <= 0 or run_id > 1_000_000_000:
            raise ValueError
    except (TypeError, ValueError):
        emit('error', {'message': f'Invalid run_id: {_raw_run_id!r}'})
        return

    try:
        # Load run info from database
        with get_db() as conn:
            run = conn.execute(
                'SELECT * FROM optimization_runs WHERE id = ?', (run_id,)
            ).fetchone()

        if not run:
            log_to_ui(f'❌ Run #{run_id} not found in database', 'error')
            emit('status_update', {'running': False})
            return

        run = dict(run)

        # Set optimization as running
        with state_lock:
            state['optimization_running'] = True
            save_state()

        # Update database to reflect optimization running
        try:
            with get_db() as conn:
                conn.execute('''
                    UPDATE ui_session_state
                    SET optimization_running = 1,
                        updated_at = ?
                    WHERE id = 1
                ''', (datetime.now().isoformat(),))
        except Exception as e:
            print(f"Warning: Failed to update optimization_running in database: {e}")

        socketio.emit('status_update', {'running': True, 'message': 'Optimization resumed'})

        log_to_ui(f'📦 Resuming optimization run #{run_id}...', 'info')
        log_to_ui(f'   Model: {run["model"]}', 'info')
        isl_str = f'ISL: {run["isl"]}' + (f' (σ={run["isl_stdev"]})' if run.get("isl_stdev") else '')
        osl_str = f'OSL: {run["osl"]}' + (f' (σ={run["osl_stdev"]})' if run.get("osl_stdev") else '')
        turns_str = f', Turns: {run["turns"]}' if run.get("turns", 1) > 1 else ''
        log_to_ui(f'   {isl_str}, {osl_str}, Users: {run["num_users"]}{turns_str}', 'info')
        if run.get('workload_mode') == 'dataset' and run.get('dataset_source'):
            log_to_ui(f'   Dataset: {run["dataset_source"]}', 'info')

        # Restore selected_nodes and advanced settings from saved config_json
        saved_selected_nodes = []
        saved_advanced_vllm = None
        saved_pd_search_mode = 'smart'
        saved_advanced_vllm_custom_enabled = True
        saved_epp_custom_enabled = False
        saved_epp_preset = 'balanced'
        saved_epp_benchmark = False
        saved_epp_calibrate = False
        saved_epp_max_evals = 12
        saved_epp_config = None
        saved_prefix_cache_mode = 'identical'
        saved_prefix_cache_groups = 5
        saved_cfg = None  # initialize before conditional so line 548 `if saved_cfg` works
        if run.get('config_json'):
            try:
                import json as _json
                saved_cfg = _json.loads(run['config_json'])
                saved_selected_nodes = saved_cfg.get('selected_nodes', [])
                saved_advanced_vllm = saved_cfg.get('advanced_vllm')
                saved_pd_search_mode = saved_cfg.get('pd_search_mode', 'smart')
                saved_advanced_vllm_custom_enabled = saved_cfg.get('advanced_vllm_custom_enabled', True)
                saved_epp_custom_enabled = saved_cfg.get('epp_custom_enabled', False)
                saved_epp_preset = saved_cfg.get('epp_preset', 'balanced')
                saved_epp_benchmark = saved_cfg.get('epp_benchmark', False)
                saved_epp_calibrate = saved_cfg.get('epp_calibrate_affinity', True)
                saved_epp_max_evals = saved_cfg.get('epp_max_evals', 12)
                saved_epp_config = saved_cfg.get('epp_config')
                saved_prefix_cache_mode = saved_cfg.get('prefix_cache_mode', 'identical')
                saved_prefix_cache_groups = saved_cfg.get('prefix_cache_groups', 5)
            except Exception:
                pass

        # Read dataset fields from dedicated columns (fall back to config_json for old runs)
        saved_workload_mode = run.get('workload_mode') or 'synthetic'
        saved_dataset_source = run.get('dataset_source')
        saved_dataset_column = run.get('dataset_column')
        saved_dataset_max_output = run.get('dataset_max_output') or 256

        # Build optimization data from DB run record
        optimization_data = {
            'model': run['model'],
            'isl': run['isl'],
            'osl': run['osl'],
            'isl_stdev': run.get('isl_stdev'),
            'osl_stdev': run.get('osl_stdev'),
            'turns': run.get('turns', 1),
            'num_users': run['num_users'],
            'optimization_metric': run.get('goal') or 'full_coverage',
            'test_duration': run.get('test_duration') or 300,
            'stop_mode': run.get('stop_mode', 'duration'),
            'max_requests': run.get('max_requests'),
            'hf_token': data.get('hf_token'),
            'max_gpus': run.get('max_gpus') or 16,
            'use_achievable_qps': bool(run.get('use_achievable_qps', 0)),
            'selected_nodes': saved_selected_nodes,
            'workload_mode': saved_workload_mode,
            'dataset_source': saved_dataset_source,
            'dataset_column': saved_dataset_column,
            'dataset_max_output': saved_dataset_max_output,
            'rate_type': run.get('rate_type') or 'concurrent',
            'prefix_cache_hit_pct': run.get('prefix_cache_hit_pct') or 0,
            'prefix_cache_mode': saved_prefix_cache_mode,
            'prefix_cache_groups': saved_prefix_cache_groups,
            'prefix_cache_seed': run.get('prefix_cache_seed'),
            'use_corpus': bool(saved_cfg.get('use_corpus', False)) if saved_cfg else False,
            'latency_constraint_enabled': bool(run.get('latency_constraint_enabled', 0)),
            'latency_constraint_ms': run.get('latency_constraint_ms', 500),
            'latency_constraint_percentile': run.get('latency_constraint_percentile', 'p90'),
            'pd_search_mode': saved_pd_search_mode,
            'advanced_vllm_custom_enabled': saved_advanced_vllm_custom_enabled,
            'epp_custom_enabled': saved_epp_custom_enabled,
            'epp_preset': saved_epp_preset,
            'epp_benchmark': saved_epp_benchmark,
            'epp_calibrate_affinity': saved_epp_calibrate,
            'epp_max_evals': saved_epp_max_evals,
            'epp_config': saved_epp_config,
            'advanced_vllm': saved_advanced_vllm,
            # Storage fields are owned by the run row — never silently drop
            # them on resume or pods revert to stale ui_session_state.
            'pvc_name': saved_cfg.get('pvc_name') if saved_cfg else None,
            'storage_class': saved_cfg.get('storage_class') if saved_cfg else None,
            'per_node_storage': saved_cfg.get('per_node_storage') if saved_cfg else None,
            'node_nfs_pvcs': saved_cfg.get('node_nfs_pvcs') if saved_cfg else None,
            'pvc_size': saved_cfg.get('pvc_size') if saved_cfg else None,
            'local_disk_path': saved_cfg.get('local_disk_path') if saved_cfg else None,
            'existing_pvc_name': saved_cfg.get('existing_pvc_name') if saved_cfg else None,
            # Network/DRA fields — must survive resume; cluster probe needs no perms
            'network_type': saved_cfg.get('network_type') if saved_cfg else None,
            'selected_dra_classes': saved_cfg.get('selected_dra_classes') if saved_cfg else None,
            'dra_gpu_resource_key': saved_cfg.get('dra_gpu_resource_key') if saved_cfg else None,
            'selected_shared_device': saved_cfg.get('selected_shared_device') if saved_cfg else None,
            'rdma_nics_per_node': saved_cfg.get('rdma_nics_per_node') if saved_cfg else None,
            'rdma_network_annotation': saved_cfg.get('rdma_network_annotation') if saved_cfg else None,
            'resume_run_id': run_id
        }
        try:
            _lc = int(float(optimization_data.get('latency_constraint_ms', 500) or 500))
        except (TypeError, ValueError):
            _lc = 500
        optimization_data['latency_constraint_ms'] = max(1, min(_lc, 60000))
        if optimization_data.get('latency_constraint_percentile') not in ('p50', 'p90', 'p95', 'p99'):
            optimization_data['latency_constraint_percentile'] = 'p90'
        # max_model_len read-through on resume (saved_cfg holds wizard value)
        try:
            _mml_r = (saved_cfg.get('max_model_len') if saved_cfg else None) or 8192
            _mml_v = int(float(_mml_r)) if _mml_r not in (None, '') else 8192
        except (TypeError, ValueError):
            _mml_v = 8192
        optimization_data['max_model_len'] = max(1, min(_mml_v, 131072))

        # Start optimization in background
        state['_optimization_greenlet'] = spawn(run_optimization_background, optimization_data)

    except Exception as e:
        log_to_ui(f'❌ Failed to resume run #{run_id}: {str(e)}', 'error')
        reset_optimization_state('Resume failed')


@socketio.on('stop_optimization')
def handle_stop_optimization():
    """Stop the running optimization. Idempotent — always resets state and notifies UI."""

    with get_db() as conn:
        handoff = conn.execute("SELECT 1 FROM benchmark_jobs WHERE status='running' LIMIT 1").fetchone()
    if handoff:
        with state_lock:
            state['optimization_running'] = False
        socketio.emit('status_update', {'running': True, 'message': 'Benchmark handoff stopping'})
        return

    # 1. Set stop flag and update DB (quick, release lock fast) — idempotent
    with state_lock:
        already_stopped = bool(state.get('_stop_requested')) and not state.get('optimization_running')
        if already_stopped and not state.get('_optimization_greenlet'):
            return
        # If Stop already requested but greenlet still alive, don't re-emit banner
        was_already_requested = bool(state.get('_stop_requested'))
        state['_stop_requested'] = True
        state['optimization_running'] = False
        state['config_locked'] = False
        greenlet = state.get('_optimization_greenlet')
        save_state()
        _suppress_banner = was_already_requested

    # 2. Kill remote guidellm (stop the benchmark; keep test pods running)
    ns = TARGET_NAMESPACE
    try:
        r = subprocess.run(
            ['kubectl', 'get', 'pod', '-l', 'app=serveit-workload', '-n', ns,
             '-o', 'jsonpath={.items[0].metadata.name}'],
            capture_output=True, text=True, timeout=10, check=False)
        wl_pod = r.stdout.strip()
        if wl_pod:
            subprocess.run(
                ['kubectl', 'exec', wl_pod, '-n', ns, '--', 'pkill', '-9', '-f', 'guidellm'],
                capture_output=True, timeout=10, check=False)
    except Exception:
        pass
    # Respect run.cleanup (default false): only delete fleet on stop when the
    # running run requested cleanup. Otherwise leave pods for resume/debug.
    _should_cleanup = False
    try:
        import json as _jc
        with get_db() as _c:
            _r = _c.execute("SELECT config_json FROM optimization_runs WHERE status='running' ORDER BY id DESC LIMIT 1").fetchone()
            if _r and _r[0]:
                _cfg = _jc.loads(_r[0]) if isinstance(_r[0], str) else _r[0]
                _should_cleanup = bool(_cfg.get('cleanup', False))
    except Exception:
        pass
    if _should_cleanup:
        try:
            from core.deployment_manager import DeploymentManager
            DeploymentManager(namespace=ns).cleanup_all_serveit_workloads(
                log_callback=lambda msg: emit('console_log', {'type': 'info', 'message': msg}) if 'emit' in globals() else log_to_ui(msg, 'info'))
        except Exception as _e:
            try:
                subprocess.run(['kubectl', 'delete', 'leaderworkerset', '-l', 'app=serveit-workload', '-n', ns, '--ignore-not-found=true'],
                               capture_output=True, timeout=15, check=False)
            except Exception:
                pass
    else:
        try:
            emit('console_log', {'type': 'info', 'message': 'ℹ️  Stop: run.cleanup=false — fleet left running (resume/debug); set run.cleanup=true to delete on stop'})
        except Exception:
            try:
                log_to_ui('ℹ️  Stop: run.cleanup=false — fleet left running', 'info')
            except Exception:
                pass
    # Previous comment about leaving pods running is now superseded by fleet cleanup above.
    # 3. Kill local kubectl subprocesses (except port-forward)
    def _kill_kubectl():
        try:
            subprocess.run(['bash', '-c', "ps aux | grep kubectl | grep -v port-forward | grep -v grep | awk '{print $2}' | xargs -r kill -9"],
                           capture_output=True, timeout=5, check=False)
        except Exception:
            pass

    if greenlet and not greenlet.dead:
        _kill_kubectl()
        gsleep(0.1)
        greenlet.kill(block=False)
        gsleep(0.5)
        if not greenlet.dead:
            _kill_kubectl()
            greenlet.kill(block=False)
            gsleep(0.5)
        if not greenlet.dead:
            greenlet.kill(block=False)
            gsleep(1)
    else:
        _kill_kubectl()

    with state_lock:
        state['_optimization_greenlet'] = None

    # 4. Update DB — mark all running runs as stopped
    try:
        with get_db() as conn:
            conn.execute('''
                UPDATE ui_session_state
                SET optimization_running = 0, updated_at = ?
                WHERE id = 1
            ''', (datetime.now().isoformat(),))
            conn.execute('''
                UPDATE optimization_runs
                SET status = 'stopped', completed_at = ?
                WHERE status = 'running'
            ''', (datetime.now().isoformat(),))
    except Exception as e:
        print(f"Warning: Failed to update optimization state in database: {e}")


    socketio.emit('status_update', {'running': False, 'message': 'Optimization stopped'})
    # Single banner: suppress duplicate if this Stop was already handled (e.g. REST + socket double-tap)
    if not locals().get('_suppress_banner'):
        socketio.emit('console_log', {'type': 'warning', 'message': '🛑 Optimization stopped by user'})
    socketio.emit('console_log', {'type': 'info',
                                  'message': 'ℹ️  Test pods left running — Resume will reuse them if serving'})

@socketio.on('cleanup_deployment')
def handle_cleanup_deployment(data):
    """Clean up last deployed test configuration."""
    try:
        log_to_ui('🧹 Checking for deployments to clean up...', 'info')

        # Get resumable run to find what to clean up
        run = get_resumable_run()
        if not run:
            log_to_ui('ℹ️  No previous deployments found to clean up', 'info')
            emit('cleanup_result', {'success': True, 'message': 'Nothing to clean up'})
            return

        log_to_ui(f'✅ Found deployment to clean up: {run["run_name"]}', 'success')

        # Get pods to clean up
        pods_to_cleanup = []
        if run['pods_deployed']:
            pods_to_cleanup = json.loads(run['pods_deployed'])
            log_to_ui(f'   Pods to remove: {len(pods_to_cleanup)}', 'info')

        if run['last_deployed_config']:
            config_dict = json.loads(run['last_deployed_config'])
            log_to_ui(f'   Configuration: {config_dict.get("architecture")} (TP={config_dict.get("tensor_parallelism")})', 'info')

        # Perform cleanup
        from core import CleanupManager
        cleanup_mgr = CleanupManager(namespace=TARGET_NAMESPACE)

        def cleanup_log(msg):
            log_to_ui(f'   {msg}', 'info')

        if pods_to_cleanup:
            success = cleanup_mgr.cleanup_last_deployment(pods_to_cleanup, log_callback=cleanup_log)
        else:
            # No specific pods, try cleaning up all ServeIt Studio test deployments
            success = cleanup_mgr.cleanup_all_test_deployments(log_callback=cleanup_log)

        if success:
            # Update database to mark as cleaned up
            with get_db() as conn:
                conn.execute('''
                    UPDATE optimization_runs
                    SET deployment_status = 'cleaned_up',
                        pods_deployed = NULL
                    WHERE id = ?
                ''', (run['id'],))

            log_to_ui('', 'info')
            log_to_ui('✅ Cleanup completed successfully!', 'success')
            emit('cleanup_result', {'success': True, 'message': 'Cleanup successful'})
        else:
            log_to_ui('⚠️  Cleanup completed with warnings', 'warning')
            emit('cleanup_result', {'success': False, 'error': 'Cleanup had warnings'})

    except Exception as e:
        error_msg = f"Cleanup failed: {str(e)}"
        log_to_ui(f'❌ {error_msg}', 'error')
        logger.exception('model-cache cleanup failed')
        emit('cleanup_result', {'success': False, 'error': error_msg})


def _detect_gateway_class(scanner):
    """Detect the best available GatewayClass. Prefers 'istio', falls back to any accepted class."""
    try:
        r = scanner.kubectl.run(['get', 'gatewayclass', '-o',
                                 'jsonpath={range .items[*]}{.metadata.name}{"\\t"}'
                                 '{.status.conditions[0].status}{"\\n"}{end}'], check=False)
        if r.returncode == 0 and r.stdout.strip():
            classes = {}
            for line in r.stdout.strip().splitlines():
                parts = line.strip().split('\t')
                if len(parts) == 2:
                    classes[parts[0]] = parts[1]
            # Prefer istio, then any accepted class
            for preferred in ('istio', 'data-science-gateway-class', 'openshift-default'):
                if classes.get(preferred) == 'True':
                    return preferred
            # Any accepted class
            for name, accepted in classes.items():
                if accepted == 'True':
                    return name
    except Exception:
        pass
    return 'istio'  # fallback default


def _check_lws_vct(scanner):
    """Check if LWS CRD supports volumeClaimTemplates (v0.8.0+)."""
    try:
        r = scanner.kubectl.run(
            ['explain', 'leaderworkersets.spec.leaderWorkerTemplate.volumeClaimTemplates'],
            check=False)
        if r.returncode == 0 and 'volumeClaimTemplates' in r.stdout:
            return True
    except Exception:
        pass
    return False

from core.model_staging import node_suffix

def _detect_node_nfs_classes(scanner, resources):
    """Detect storage classes suitable for per-node (RWX) model caching.

    Per-node staging creates one PVC per GPU node (model-cache-<suffix>); the
    inference/benchmark pods mount ALL of them and symlink the node's own, so
    the backing class MUST be multi-attach (RWX-capable): NFS / CephFS or a
    similar shared filesystem. Node-local block classes (TopoLVM, local-path,
    is_local) are NOT eligible — a pod on node A cannot attach node B's RWO,
    node-pinned volume. Those clusters use the local-disk (hostPath) path
    instead.

    Priority:
    1. Purpose-built nfs-<suffix> classes matched to GPU node names.
    2. Any shared RWX-capable distributed filesystem (nfs-* class first,
       then CephFS/EFS/AzureFile/Filestore by provisioner) — one class
       backs every unmatched node's per-node PVC.
    3. Otherwise [] — the UI disables the per-node toggle (fail closed).

    Every entry carries its storage class (sc_name) so downstream creation
    paths never fabricate one. Entries missing a class are not emitted.
    """
    try:
        gpu_nodes = [n.name for n in resources.nodes if n.gpus > 0]
        if not gpu_nodes:
            return []
        sc_list = list(resources.storage_classes or [])

        def _is_local(sc):
            return bool(getattr(sc, 'is_local', False))

        # Multi-attach requirement: eligibility needs the scanner's inferred
        # access mode to say RWX (or, as a fallback, a known RWX provisioner
        # when access_mode is absent). An nfs-*-named class inferred RWO is
        # not eligible.
        def _is_rwx(sc):
            am = getattr(sc, 'access_mode', None)
            if am is not None:
                return str(am).lower() in ('readwritemany', 'rwx')
            return any(p in (getattr(sc, 'provisioner', '') or '').lower()
                       for p in ('cephfs', 'nfs', 'efs', 'azurefile', 'filestore', 'vast', 'weka'))

        # Purpose-built nfs-<suffix> classes only (never is_local, RWX only).
        nfs_classes = {}
        for sc in sc_list:
            if sc.name.startswith('nfs-') and sc.name != 'nfs' and not _is_local(sc) and _is_rwx(sc):
                nfs_classes[sc.name[4:]] = sc.name

        chosen = {}  # node -> (sc_name, kind)
        matched = set()
        remaining = []
        for node in sorted(gpu_nodes):
            hit = next((s for s in sorted(nfs_classes) if node.split('.')[0].split('-')[-1] == s), None)
            if hit:
                chosen[node] = (nfs_classes[hit], 'nfs-dedicated')
                matched.add(hit)
            else:
                remaining.append(node)

        if remaining:
            from core.model_staging import RWX_PROVISIONERS as distributed
            taken = {nfs_classes[s] for s in matched}
            # Shared candidates: nfs-* classes that are not dedicated to a
            # matched node (e.g. 'rwx') — never reuse a node-named class for
            # a different node.
            shared_nfs = sorted({sc for sfx, sc in nfs_classes.items() if sfx not in matched})
            shared_sc = shared_nfs[0] if shared_nfs else next(
                (sc.name for sc in sorted(sc_list, key=lambda s: s.name)
                 if not _is_local(sc) and _is_rwx(sc) and sc.name not in taken
                 and any(p in (getattr(sc, 'provisioner', '') or '').lower() for p in distributed)),
                None)
            if not shared_sc:
                # A GPU node we cannot serve would leave pods referencing a
                # PVC that can never exist — report nothing (toggle stays off).
                return []
            for node in remaining:
                chosen[node] = (shared_sc, 'shared-rwx')

        return [{'suffix': node_suffix(n),
                 'pvc_name': f'model-cache-{node_suffix(n)}',
                 'sc_name': chosen[n][0],
                 'kind': chosen[n][1],
                 'node': n}
                for n in gpu_nodes]
    except Exception:
        return []


def _scan_networks(scanner, namespace=None):
    """Scan available network types using the scanner's kubectl runner."""
    try:
        from core.networking import scan_available_networks
        return scan_available_networks(scanner.kubectl, namespace=namespace or scanner.namespace)
    except Exception as e:
        print(f"Network scan error: {e}")
        return [{'id': 'eth0', 'name': 'Pod Network (TCP)', 'description': 'Standard pod networking',
                 'available': True, 'reason': '', 'rdma': False}]


@socketio.on('scan_cluster')
def handle_scan_cluster(data):
    """Scan cluster resources (GPUs, CPUs, RAM, storage classes)."""
    try:
        log_to_ui('🔍 Scanning cluster resources...', 'info')

        # Initialize system scanner
        scanner = SystemScanner(namespace=TARGET_NAMESPACE)

        # Scan cluster
        resources = scanner.scan_cluster()

        # Calculate currently used GPUs — shared with the launcher scanner
        # (device-plugin pod requests + DRA ResourceClaims; the old inline
        # version missed DRA and undercounted on DRA clusters)
        from core.cluster_scan_service import count_gpus_in_use
        gpus_in_use = count_gpus_in_use(scanner.kubectl)

        # Detect provider and network type from actual cluster resources
        provider_name = 'unknown'
        network_type = 'eth0'  # default
        dranet_available = False
        available_networks = _scan_networks(scanner)

        try:
            from core.providers import ProviderRegistry

            provider = ProviderRegistry.detect_provider(kubectl_runner=scanner.kubectl)
            provider_name = provider.get_provider_id()
            log_to_ui(f'   Provider: {provider.get_display_name()}', 'info')
        except Exception as e:
            print(f"Could not detect provider: {e}")

        # Real network detection based on cluster resources (DRA/RDMA/NAD/SR-IOV),
        # not a provider-name heuristic.
        try:
            from core.networking import pick_best_network_type
            network_type = pick_best_network_type(available_networks)
            dranet_available = (network_type == 'dra')
            log_to_ui(f'   Network type: {network_type.upper()}', 'info')
        except Exception as e:
            print(f"Could not detect network type: {e}")

        # Build per-node NIC details for database and UI
        nodes_detail = []
        all_nics_detail = []
        for node in resources.nodes:
            node_nics = []
            for nic in node.network_interfaces:
                nic_entry = {
                    'name': nic.name,
                    'type': nic.type,
                    'vendor': nic.vendor,
                    'model': nic.model,
                    'speed_gbps': nic.speed_gbps,
                    'count': nic.count,
                }
                node_nics.append(nic_entry)
                all_nics_detail.append({**nic_entry, 'node': node.name})
            nodes_detail.append({
                'name': node.name,
                'gpus': node.gpus,
                'gpu_vendor': node.gpu_vendor,
                'gpu_model': node.gpu_model,
                'gpu_memory_mb': node.gpu_memory_mb,
                'cpu_cores': node.cpu_cores,
                'cpu_model': node.cpu_model,
                'memory_gb': node.memory_gb,
                'has_rdma': node.has_rdma,
                'nics': node_nics
            })

        # Scan infrastructure component versions — shared with the launcher scanner
        from core.cluster_scan_service import scan_versions_safe
        infra_versions = scan_versions_safe(scanner.kubectl)
        if infra_versions:
            ver_summary = ', '.join(f'{k}={v}' for k, v in sorted(infra_versions.items()))
            log_to_ui(f'🔍 Infrastructure versions: {ver_summary}', 'info')

        # Save hardware scan to database
        try:
            with get_db() as conn:
                conn.execute('''
                    INSERT INTO hardware_scans
                    (scan_timestamp, cloud_provider, node_count, gpu_node_count,
                     total_gpus, gpu_vendor, gpu_model, gpu_memory_per_gpu_mb,
                     total_gpu_memory_gb, max_gpus_per_node, total_cpu_cores,
                     total_memory_gb, cpu_model, host_model, has_rdma,
                     rdma_capable_nodes, total_nics, nodes_json, nics_json,
                     versions_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ''', (
                    datetime.now().isoformat(),
                    provider_name,
                    resources.node_count,
                    resources.gpu_node_count,
                    resources.total_gpus,
                    resources.gpu_vendor,
                    resources.gpu_model,
                    resources.gpu_memory_per_gpu_mb,
                    resources.total_gpu_memory_gb,
                    resources.max_gpus_per_node,
                    resources.total_cpu_cores,
                    resources.total_memory_gb,
                    resources.cpu_model,
                    resources.host_model,
                    1 if resources.has_rdma else 0,
                    resources.rdma_capable_nodes,
                    resources.total_network_interfaces,
                    json.dumps(nodes_detail),
                    json.dumps(all_nics_detail),
                    json.dumps(infra_versions) if infra_versions else None,
                ))
            log_to_ui('💾 Hardware scan saved to database', 'info')
        except Exception as db_err:
            log_to_ui(f'⚠️ Could not save hardware scan to database: {db_err}', 'warning')
            print(f"Hardware DB save error: {db_err}")

        # Convert to dict for JSON serialization
        result = {
            'total_gpus': resources.total_gpus,
            'gpus_in_use': gpus_in_use,
            'gpus_available': max(0, resources.total_gpus - gpus_in_use) if gpus_in_use is not None else None,
            'gpus_per_node': resources.gpus_per_node,
            'max_gpus_per_node': resources.max_gpus_per_node,
            'min_gpus_per_node': resources.min_gpus_per_node,
            'total_gpu_memory_gb': resources.total_gpu_memory_gb,
            'gpu_memory_per_gpu_mb': resources.gpu_memory_per_gpu_mb,
            'total_cpu_cores': resources.total_cpu_cores,
            'total_memory_gb': resources.total_memory_gb,
            'node_count': resources.node_count,
            'gpu_node_count': resources.gpu_node_count,
            'has_rdma': resources.has_rdma,
            'rdma_capable_nodes': resources.rdma_capable_nodes,
            'gpu_type': resources.gpu_type,
            'gpu_vendor': resources.gpu_vendor,
            'gpu_model': resources.gpu_model,
            'total_network_interfaces': resources.total_network_interfaces,
            'network_interfaces_by_type': resources.network_interfaces_by_type,
            'network_interfaces_by_vendor': resources.network_interfaces_by_vendor,
            'tp_options': resources.get_tp_options(),
            'cpu_model': resources.cpu_model,
            'host_model': resources.host_model,
            'nic_models': resources.nic_models if resources.nic_models else [],
            'nic_speeds': resources.nic_speeds if resources.nic_speeds else {},
            'nodes_detail': nodes_detail,
            'storage_classes': [
                {
                    'name': sc.name,
                    'provisioner': sc.provisioner,
                    'reclaim_policy': sc.reclaim_policy,
                    'volume_binding_mode': sc.volume_binding_mode,
                    'allow_volume_expansion': sc.allow_volume_expansion,
                    'is_local': getattr(sc, 'is_local', False),
                    'gpu_nodes_covered': getattr(sc, 'gpu_nodes_covered', 0),
                    'access_mode': getattr(sc, 'access_mode', 'ReadWriteOnce'),
                    'local_path': getattr(sc, 'local_path', ''),
                }
                for sc in resources.storage_classes
                if not any(blk in sc.name.lower() for blk in ('block', 'raw', 'iscsi-block'))
                and (sc.provisioner != 'kubernetes.io/no-provisioner' or sc.gpu_nodes_covered > 0)
            ],
            # Provider and network information
            'provider': provider_name,
            'network_type': network_type,
            'dranet_available': dranet_available,
            # All available network options for user selection
            'available_networks': available_networks,
            # LWS volumeClaimTemplates support (v0.8.0+)
            'lws_supports_vct': _check_lws_vct(scanner),
            # Per-node NFS storage classes (nfs-<suffix> matching GPU nodes)
            'node_nfs_classes': _detect_node_nfs_classes(scanner, resources),
            # Gateway class to use for inference gateway
            'gateway_class': _detect_gateway_class(scanner),
            'scanned_at': datetime.now().isoformat(),
            # Preset values from launcher (empty when running standalone)
            'preset_max_gpus': int(os.environ.get('PRESET_MAX_GPUS', 0)) or None,
            'preset_nodes': os.environ.get('PRESET_NODES', '').split(',') if os.environ.get('PRESET_NODES') else None,
        }

        if resources.total_gpus == 0:
            if infra_versions.get('gpu_operator'):
                result['gpu_warning'] = (
                    f"GPU Operator {infra_versions['gpu_operator']} is installed but no GPUs are reported. "
                    f"The ClusterPolicy may need to be applied or the device plugin pods may not be running."
                )
                log_to_ui(f'⚠️ GPU Operator detected ({infra_versions["gpu_operator"]}) but 0 GPUs reported — '
                          f'check ClusterPolicy and device plugin pods', 'warning')
            else:
                result['gpu_warning'] = (
                    "No GPU Operator installed. Install the NVIDIA GPU Operator to enable GPU resources on this cluster."
                )
                log_to_ui('⚠️ No GPU Operator detected — GPU resources will not be available', 'warning')

        _PREVIEW_SCAN_CACHE.clear()
        _PREVIEW_RESULT_CACHE.clear()
        _PREVIEW_MODEL_CACHE.clear()
        emit('cluster_scan_result', result)
        log_to_ui('✅ Cluster scan complete', 'success')

    except Exception as e:
        error_msg = f"Cluster scan failed: {str(e)}"
        log_to_ui(f'❌ {error_msg}', 'error')
        logger.exception(error_msg)
        emit('error', {'message': error_msg})

def read_config_from_pvc(pvc_name: str, model_name: str, namespace: Optional[str] = None,
                         quiet: bool = False) -> Optional[Dict]:
    """Read model config.json from existing PVC by deploying a temporary pod.

    quiet=True is used by the auto-scan loop that probes every PVC: misses
    are expected there and must not surface as noise in the UI. Genuine
    failures (pod cannot be created or never becomes ready) are still
    reported — they mean "could not check", not "not cached".

    Args:
        pvc_name: Name of the PVC containing the model
        model_name: HuggingFace model name (e.g., "Qwen/Qwen2.5-72B-Instruct")
        namespace: Kubernetes namespace

    Returns:
        Model config dict, or None if read fails
    """
    def _log(msg, level='info'):
        # Quiet mode suppresses expected misses; errors are always shown
        if not quiet or level == 'error':
            log_to_ui(msg, level)
    if namespace is None:
        namespace = TARGET_NAMESPACE
    from core.k8s_utils import require_k8s_name
    try:
        require_k8s_name(namespace, 'namespace')
        require_k8s_name(pvc_name, 'pvc', subdomain=True)
    except ValueError as exc:
        _log(f'❌ {exc}', 'error')
        return None
    import json

    kubectl = KubectlRunner(namespace=namespace)
    pod_name = f"config-reader-{int(time.time())}"

    try:
        _log(f'📖 Reading model config from PVC: {pvc_name}', 'info')

        # Create temporary pod manifest
        pod_manifest = f"""
apiVersion: v1
kind: Pod
metadata:
  name: {pod_name}
  namespace: {namespace}
spec:
  restartPolicy: Never
  containers:
  - name: reader
    image: registry.access.redhat.com/ubi9/ubi:9.4
    command: ['sh', '-c', 'sleep 3600']
    volumeMounts:
    - name: model-storage
      mountPath: /models
      readOnly: true
  volumes:
  - name: model-storage
    persistentVolumeClaim:
      claimName: {pvc_name}
"""

        # Deploy pod
        result = kubectl.run(['apply', '-f', '-', '-n', namespace], input_data=pod_manifest)
        if result.returncode != 0:
            _log(f'❌ Failed to create config reader pod: {result.stderr}', 'error')
            return None

        _log('⏳ Waiting for config reader pod to be ready...', 'info')

        # Wait for pod to be ready (max 180 seconds)
        pod_ready = False
        for i in range(180):
            result = kubectl.run_json(['get', 'pod', pod_name, '-n', namespace])
            status = result.get('status', {})
            phase = status.get('phase')

            # Check container ready state, not just pod phase
            container_statuses = status.get('containerStatuses', [])
            if phase == 'Running' and container_statuses:
                if all(cs.get('ready', False) for cs in container_statuses):
                    _log('✅ Config reader pod ready', 'success')
                    pod_ready = True
                    break
            time.sleep(1)

        if not pod_ready:
            _log('❌ Config reader pod did not become ready', 'error')
            kubectl.run(['delete', 'pod', pod_name, '-n', namespace], check=False)
            return None

        # Give filesystem a moment to fully mount
        time.sleep(2)

        # First check what's in /models directory
        ls_result = kubectl.run(
            ['exec', pod_name, '-n', namespace, '--', 'ls', '-la', '/models'],
            check=False
        )
        if ls_result.returncode == 0 and not quiet:
            log_to_ui('📂 /models directory contents:', 'info')
            for line in ls_result.stdout.strip().split('\n')[:10]:  # Show first 10 items
                log_to_ui(f'   {line}', 'info')

        # Search for config.json files in the PVC with retry logic
        find_result = None
        for attempt in range(3):
            # /models/tmp holds root-owned pip-temp dirs from the download
            # job: find as the reader user hits EACCES there and exits 1,
            # which would discard the matches it already printed. Prune that
            # subtree, silence stderr, and print a sentinel so a genuine
            # exec failure (no sentinel) stays distinguishable from an
            # empty PVC (sentinel, no paths).
            find_result = kubectl.run(
                ['exec', pod_name, '-n', namespace, '--', 'sh', '-c',
                 "find /models -path /models/tmp -prune -o "
                 "-name config.json -print 2>/dev/null; "
                 "echo __SERVEIT_FIND_DONE__"],
                check=False
            )

            _found = (find_result.stdout or '').replace('__SERVEIT_FIND_DONE__', '').strip()
            if find_result.returncode == 0 and _found:
                break

            if attempt < 2:
                _log(f'   Retry {attempt + 1}/3: Searching for config.json files...', 'info')
                time.sleep(2)

        _out = (find_result.stdout or '') if find_result else ''
        _exec_ok = '__SERVEIT_FIND_DONE__' in _out
        _paths = [ln for ln in _out.replace('__SERVEIT_FIND_DONE__', '').split('\n') if ln.strip()]

        if not _exec_ok:
            # Could not even run find — this is a failure to inspect the
            # PVC, not evidence that the model is absent
            _log(f'❌ Could not search PVC {pvc_name}: '
                 f'{(find_result.stderr or "exec failed").strip()[:200]}', 'error')
            kubectl.run(['delete', 'pod', pod_name, '-n', namespace], check=False)
            return None

        if not _paths:
            # An empty PVC is a normal outcome when probing every PVC
            _log(f'   No config.json files in PVC {pvc_name}', 'info')
            kubectl.run(['delete', 'pod', pod_name, '-n', namespace], check=False)
            return None

        # Get all config.json paths
        all_config_paths = _paths

        # Filter for paths containing the model name
        # Support both formats: "RedHatAI/Model-Name" and "RedHatAI--Model-Name"
        model_name_normalized = model_name.replace('/', '--')
        model_name_parts = model_name.split('/')

        matching_paths = []
        for path in all_config_paths:
            # Check if path contains model name in any format
            if (model_name in path or
                model_name_normalized in path or
                all(part in path for part in model_name_parts)):
                matching_paths.append(path)

        if not matching_paths:
            # Expected while scanning PVCs — only surfaced when the caller
            # explicitly asks about this PVC (quiet=False)
            _log(f'   Model "{model_name}" is not cached in {pvc_name}', 'info')
            if not quiet:
                log_to_ui(f'   Available configs: {", ".join(all_config_paths)}', 'info')
            kubectl.run(['delete', 'pod', pod_name, '-n', namespace], check=False)
            return None

        # Use the first matching path
        config_path = matching_paths[0]
        _log(f'✅ Found config.json for {model_name}', 'success')

        # Read the config file
        config_content = None
        result = kubectl.run(
            ['exec', pod_name, '-n', namespace, '--', 'cat', config_path],
            check=False
        )
        if result.returncode == 0:
            config_content = result.stdout
            _log('✅ Successfully read config.json', 'success')
        else:
            _log(f'❌ Failed to read {config_path}', 'error')

        # Cleanup pod
        _log('🧹 Cleaning up config reader pod...', 'info')
        kubectl.run(['delete', 'pod', pod_name, '-n', namespace], check=False)

        if not config_content:
            _log('❌ Could not read config.json from PVC', 'error')
            return None

        # Parse JSON
        config = json.loads(config_content)
        _log('✅ Successfully read model config from PVC', 'success')
        return config

    except Exception as e:
        _log(f'❌ Failed to read config from PVC: {str(e)}', 'error')
        # Cleanup pod if it exists
        kubectl.run(['delete', 'pod', pod_name, '-n', namespace], check=False)
        return None

def _pvc_uid(name, namespace):
    """kubectl-get a PVC's uid; None if it doesn't exist / is unreadable.

    None is returned (not a sentinel string) so an unresolved destination can
    never masquerade as a stable verified one — callers treat None as
    'unverifiable' and refuse to reuse a staged flag.

    Retries 3× with 1s backoff to tolerate transient apiserver hiccups
    (the download-success path depends on this; a fleeting timeout must
    not wedge the wizard on Step 3 with dest:null).
    """
    from core.k8s_utils import require_k8s_name
    require_k8s_name(name, kind='PVC name', subdomain=True)
    require_k8s_name(namespace, kind='namespace')
    for attempt in range(3):
        r = KubectlRunner(namespace=namespace).run(
            ['get', 'pvc', name, '-o', 'jsonpath={.metadata.uid}'], check=False, timeout=10)
        uid = (r.stdout or '').strip()
        if uid:
            return uid
        if attempt < 2:
            gsleep(1)
    return None


_MODEL_ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,95}/[A-Za-z0-9][A-Za-z0-9._-]{0,95}$')


def _validate_model_id(model):
    """HF hub repo ids (org/name). Enforced before the value is injected into
    the download-job template (YAML + bash + Python)."""
    return bool(model) and bool(_MODEL_ID_RE.match(model))


def _render_download_job(tm, namespace, test_id, model_name, job_name, hf_token, **render_kwargs):
    """Render the download Job with any user HF token staged in a job-scoped
    Secret (core/token_secret.py) — the Job object never carries the raw
    token (`kubectl get job -o yaml` is cluster-wide). Returns
    (job_yaml, secret_name, error): on success error is None and secret_name
    is set only when a user token was staged; on failure job_yaml/secret_name
    are None and error is a short WHY (the user token, if any, is never echoed)."""
    secret_name, tok_err = stage_user_token_secret(namespace, job_name, hf_token)
    if tok_err:
        return None, None, tok_err
    # NFS download jobs run as the namespace uid-range start with the export
    # tree's gid as a supplemental group — the same pin the recipe-run staging
    # path uses (docs/nfs-model-cache-ownership.md). Local-disk jobs render
    # privileged uid 0 and are never pinned.
    if 'local_disk_path' not in render_kwargs and render_kwargs.get('run_as_uid') is None:
        try:
            from core.model_staging import download_job_pin
            pin = download_job_pin(KubectlRunner(namespace=namespace))
            if pin:
                render_kwargs = dict(render_kwargs, **pin)
                log_to_ui(f'🔒 Download job {job_name} pinned to uid {pin["run_as_uid"]} (namespace uid-range start)', 'info')
            else:
                log_to_ui(f'⚠️ Could not read the namespace uid-range annotation — download job {job_name} will run as a random uid (NFS exports must then be world-writable)', 'info')
        except Exception:
            logger.warning('could not compute the download-job uid pin', exc_info=True)
    try:
        job_yaml = tm.render_template(
            'prereq/model-download-job.yaml.j2',
            job_name=job_name, namespace=namespace, test_id=test_id,
            model_name=model_name, hf_token_secret=secret_name,
            tolerate_all_taints=_DOWNLOAD_TOLERATE_ALL, **render_kwargs)
    except Exception as e:
        # The Job can't be applied now — don't strand the staged Secret.
        delete_user_token_secret(namespace, secret_name)
        return None, None, f'could not render the download job: {str(e)[:150]}'
    return job_yaml, secret_name, None


from core.k8s_utils import bounded_name as _bounded_name  # noqa: F401 — re-exported for local callers

def _job_name(pvc):
    """Job name for a PVC download — ≤63 chars, hash-tagged on overflow."""
    return _bounded_name(f'model-download-{pvc}')


def _existing_pvc_target(cfg):
    """Destination when 'Use Existing PVC' is ticked: the named PVC, or the PVC
    field as fallback (disclosed to the user). Unticked ⇒ None — the Step-2
    decision is new storage, and any stale existing_pvc_name in the DB must not
    hijack the destination."""
    cfg = cfg or {}
    if not cfg.get('use_existing_pvc'):
        return None
    # 'existing_pvc' is what the client actually bound and sent with the
    # storage-setup request — prefer it over the DB name when both are present
    # (a stale DB tick direction can't hijack the destination).
    return cfg.get('existing_pvc') or cfg.get('existing_pvc_name') or cfg.get('pvc_name')


def _mode_or_none(cfg):
    try:
        return _storage_mode(cfg)
    except Exception:
        return None


def _storage_mode(cfg):
    """Storage-destination decision for a (merged) config — single source of
    truth shared by the selection-time download and the verified-dest check.
    Returns 'existing' | 'local_disk' | 'per_node' | 'shared'.

    'per_node' with no configured NFS PVCs resolves to 'shared' (the RWX
    fallback both flows use), and 'local_disk' defers staging to storage setup.
    """
    cfg = cfg or {}
    if _existing_pvc_target(cfg):
        return 'existing'
    if cfg.get('local_disk_path'):
        return 'local_disk'
    if cfg.get('per_node_storage'):
        configured = cfg.get('node_nfs_pvcs') or []
        if any(e.get('pvc_name') for e in configured):
            return 'per_node'
    return 'shared'


def _staging_destination(cfg):
    """(mode, sorted-pvc-list) for the Step-2 storage decision — the mode comes
    from _storage_mode (shared with the selection-time download); only the
    UID-keyed destination resolution lives here. Used to enforce that the
    verification flag only holds for the destination it was staged for."""
    cfg = cfg or {}
    mode = _storage_mode(cfg)
    if mode == 'existing':
        existing = _existing_pvc_target(cfg)
        return 'existing', [_pvc_uid(existing, TARGET_NAMESPACE)]
    if mode == 'local_disk':
        # Path-keyed, NOT attestable: a wiped hostPath directory keeps the same
        # path, so the verified skip deliberately never applies here — storage
        # setup re-stages (snapshot skip makes re-runs cheap).
        return 'local_disk', [f'local_disk:{cfg["local_disk_path"]}']
    if mode == 'per_node':
        # Destination = the CONFIGURED NFS caches, UID-keyed by exact name —
        # deterministic regardless of other Bound model-cache-* PVCs elsewhere.
        # A re-created PVC keeps its name but not its uid → flag invalidated.
        configured_names = {e.get('pvc_name') for e in (cfg.get('node_nfs_pvcs') or []) if isinstance(e, dict)}
        configured_names.discard(None)
        pvcs = sorted(f'{n}:{_pvc_uid(n, TARGET_NAMESPACE)}'
                      for n in _node_cache_pvcs(TARGET_NAMESPACE) if n in configured_names)
        if len(pvcs) != len(configured_names):
            missing = sorted(configured_names - {p.split(':', 1)[0] for p in pvcs})
            raise ValueError(f'per-node cache PVC(s) not Bound: {", ".join(missing)}')
        return 'per_node', pvcs
    name = cfg.get('pvc_name') or 'serveit-cache'
    return 'shared', [_pvc_uid(name, TARGET_NAMESPACE)]


def _dest_key(cfg):
    mode, pvcs = _staging_destination(cfg)
    if any(p is None or p.endswith(':None') for p in pvcs) and mode != 'local_disk':
        raise ValueError('destination PVC uid unresolvable — treat as unverifiable')
    return f"{mode}:{','.join(pvcs)}"


def _model_staging_verified(data, saved, model):
    """True when the exact model was staged for the exact destination this session.

    Destination is part of the check — switching Step 2 storage after staging
    (or wiping the PVCs) invalidates the flag instead of crash-looping.
    """
    saved = saved or {}
    data = data or {}
    verified = bool(data.get('model_cache_verified')) or bool(saved.get('model_cache_verified'))
    for_src = data if data.get('model_cache_verified_for') is not None else saved
    if not (verified and for_src.get('model_cache_verified_for') == model):
        return False
    dest_src = data if data.get('model_cache_verified_dest') is not None else saved
    stored_dest = dest_src.get('model_cache_verified_dest')
    if not stored_dest:
        # Legacy flag without a destination — distrust (forces re-stage once)
        return False
    if str(stored_dest).startswith('local_disk:'):
        # Spec §6: local-disk staging ALWAYS re-stages on storage setup — a
        # persisted local_disk dest must never satisfy the verified skip.
        return False
    try:
        expected = _dest_key({**saved, **data})
    except Exception:
        return False
    return stored_dest == expected

def _normalize_pvc_size(value, default='256'):
    size = str(value or default).replace('Gi', '').replace('gi', '')
    if not size.isdigit():
        logger.warning('Unparsable PVC size %r — defaulting to %sGi', value, default)
    return size if size.isdigit() else default

def _wait_for_pvc_bound(name, namespace, timeout_s=120, poll_s=3):
    """Poll until the PVC reports phase Bound (or timeout). Returns True if Bound."""
    from core.k8s_utils import require_k8s_name
    require_k8s_name(name, kind='PVC name', subdomain=True)
    require_k8s_name(namespace, kind='namespace')
    for _ in range(int(timeout_s // poll_s)):
        r = KubectlRunner(namespace=namespace).run(
            ['get', 'pvc', name, '-o', 'jsonpath={.status.phase}'], check=False, timeout=10)
        if (r.stdout or '').strip() == 'Bound':
            return True
        gsleep(poll_s)
    return False

def _load_saved_config_from_db():
    """Read the persisted wizard config (ui_session_state), {} if unreadable."""
    try:
        with get_db() as conn:
            row = conn.execute('SELECT config_json FROM ui_session_state WHERE id = 1').fetchone()
            return json.loads(row['config_json']) if row and row['config_json'] else {}
    except Exception:
        logger.warning('ui_session_state unreadable — falling back to client-sent config', exc_info=True)
        return {}

def lora_template_args(cfg, saved_cfg=None):
    """LoRA adapter-generation args for the model-download job template.

    cfg wins; missing keys fall back to saved_cfg. The adapters-enabled flag is
    only True when both lora_enabled is set and the adapter count is positive.
    """
    d = cfg or {}
    s = saved_cfg or {}
    n = int(d.get('lora_num_adapters') or s.get('lora_num_adapters') or 0)
    return {
        'lora_generate_adapters': bool(d.get('lora_enabled', s.get('lora_enabled'))) and n > 0,
        'lora_num_adapters': n,
        'lora_rank': int(d.get('lora_max_rank') or s.get('lora_max_rank') or 16),
    }


def _pick_draft_model(saved_cfg, model):
    """Speculative draft model to stage alongside the main model, if any."""
    adv = (saved_cfg or {}).get('advanced_vllm') or {}
    spec = adv.get('speculative_model')
    draft = spec.get('value') if isinstance(spec, dict) else spec
    if draft and draft != model:
        if not _validate_model_id(draft):
            logger.warning('unsafe speculative draft model id %r — skipping draft download', draft)
            log_to_ui(f'⚠️ Draft model id {draft!r} is unsafe — skipping draft download', 'warning')
            return None
        return draft
    return None


def _ensure_staged_extras(model, dest_pvcs, namespace, hf_token, lora_gen, draft, dest_desc, mode=None):
    """Re-ensure the speculative draft model and LoRA adapters are staged.

    Used by the verified-skip paths at storage setup: the model weights are
    trusted (this session staged them) but the draft/adapters may post-date
    the staging or be targeted at a different PVC list.
    Returns (ok, lean-error, failed-pvcs) — the error text never embeds the
    PVC/job names; the caller puts them in the payload (mode/pvcs/jobs).
    """
    if draft:
        log_to_ui(f'📥 Also re-ensuring speculative draft model: {draft}', 'info')
        ok_d, failed_d = _download_model_to_pvcs(draft, dest_pvcs, namespace, hf_token, mode=mode, storage_setup=True)
        if not ok_d:
            return False, f'Draft model {draft} failed to stage — see console for the job logs', failed_d or list(dest_pvcs)
    if lora_gen.get('lora_generate_adapters'):
        log_to_ui(f'🧩 LoRA adapters enabled — ensuring they are staged on {dest_desc}', 'info')
        ok_l, failed_l = _download_model_to_pvcs(model, dest_pvcs, namespace, hf_token, mode=mode, storage_setup=True, **lora_gen)
        if not ok_l:
            return False, 'LoRA adapter staging failed — see console for the job logs', failed_l or list(dest_pvcs)
    return True, None, []

def _detect_pvc_access_mode(storage_class):
    """Detect the access mode supported by the storage class.

    Queries the target cluster (via the server pod's kubectl, which
    has the target cluster's kubeconfig) for the SC's provisioner.
    TopoLVM/LVMS provisioners only support ReadWriteOnce (RWO).
    NFS and shared filesystems support ReadWriteMany (RWX).
    """
    if not storage_class:
        return 'ReadWriteMany'
    rwo_provisioners = ('topolvm.io', 'rancher.io/local-path',
                        'kubernetes.io/no-provisioner',
                        'ebs.csi', 'disk.csi', 'vpc.block',
                        'pd.csi', 'cinder.csi', 'rbd.csi')
    try:
        r = KubectlRunner(namespace=TARGET_NAMESPACE).run(
            ['get', 'sc', storage_class, '-o', 'jsonpath={.provisioner}'],
            check=False, timeout=10)
        if r.returncode == 0:
            provisioner = r.stdout.strip()
            for p in rwo_provisioners:
                if p in provisioner:
                    return 'ReadWriteOnce'
    except Exception:
        pass
    return 'ReadWriteMany'


@socketio.on('generate_test_plan')
def handle_generate_test_plan(data):
    """Generate test plan based on model and resources."""

    try:
        from core import TestPlanner
        from core.system_scanner import SystemScanner

        # Fall back to saved config for any missing fields
        saved_cfg = {}
        try:
            with get_db() as conn:
                row = conn.execute('SELECT config_json FROM ui_session_state WHERE id = 1').fetchone()
                if row and row['config_json']:
                    saved_cfg = json.loads(row['config_json'])
        except Exception:
            pass
        _cfg = lambda k, default=None: data.get(k) or saved_cfg.get(k) or (state.get('current_config') or {}).get(k) or default

        model = _cfg('model')
        optimization_goal = _cfg('optimization_goal', _cfg('goal', 'full_coverage'))
        max_gpus = _cfg('max_gpus')
        isl = _cfg('isl', 2048)
        osl = _cfg('osl', 512)
        try:
            _mml_raw = _cfg('max_model_len', 8192)
            max_model_len = int(float(_mml_raw)) if _mml_raw not in (None, '') else 8192
        except (TypeError, ValueError):
            max_model_len = 8192
        max_model_len = max(1, min(max_model_len, 131072))
        num_users = _cfg('num_users', _cfg('users', 100))
        use_existing_pvc = data.get('use_existing_pvc', False)
        existing_pvc_name = data.get('existing_pvc_name')
        use_blis = bool(data.get('use_blis', saved_cfg.get('use_blis', False)))
        hf_token = data.get('hf_token') or os.environ.get('HF_TOKEN')

        if not model:
            log_to_ui('❌ Cannot generate test plan: no model specified. Please run a cluster scan first.', 'error')
            return

        # Get cluster info to cap TP at max_gpus_per_node
        scanner = SystemScanner(namespace=TARGET_NAMESPACE)
        cluster_resources = scanner.scan_cluster()
        max_gpus_per_node = cluster_resources.max_gpus_per_node

        # Use VRAM from cluster scan instead of UI default
        gpu_vram_gb = cluster_resources.gpu_memory_per_gpu_mb / 1024 if cluster_resources.gpu_memory_per_gpu_mb > 0 else 80
        if use_blis:
            from core.blis_cluster import resolve_cluster_profile
            profile = resolve_cluster_profile(cluster_resources, _cfg('selected_nodes', []))
            memory_mb = profile.get('gpu_memory_per_gpu_mb')
            if not memory_mb:
                raise ValueError('BLIS GPU nodes lack verified per-GPU memory')
            gpu_vram_gb = memory_mb / 1024
            max_gpus_per_node = profile['gpus_per_node']
        log_to_ui(f'   GPU VRAM per GPU: {gpu_vram_gb:.0f} GB (from cluster scan)', 'info')

        log_to_ui(f'🧪 Generating test plan for {model}...', 'info')
        if hf_token:
            log_to_ui('🔑 HuggingFace token provided for authentication', 'info')

        # ALWAYS try to read config from PVC first (if available)
        # This ensures we use accurate architecture details for gpu_memory_utilization
        model_config = None

        # Priority 1: Use explicitly specified PVC
        if not use_blis and use_existing_pvc and existing_pvc_name:
            log_to_ui(f'📦 Checking existing PVC: {existing_pvc_name}', 'info')
            model_config = read_config_from_pvc(existing_pvc_name, model, quiet=True)
            if model_config:
                log_to_ui('✅ Model config loaded from PVC', 'success')
            else:
                log_to_ui(f'ℹ️  Model not cached in {existing_pvc_name} — checking other caches', 'info')

        # Priority 2: Auto-detect PVC from session state
        if not use_blis and not model_config:
            try:
                with get_db() as conn:
                    row = conn.execute('SELECT config_json FROM ui_session_state WHERE id = 1').fetchone()
                    if row and row['config_json']:
                        session_config = json.loads(row['config_json'])
                        pvc_name = session_config.get('pvc_name') or session_config.get('existing_pvc_name')
                        # Skip fake display summaries emitted for per-node storage
                        # ("Nx local-disk", "Nx per-node") — they are not PVC names,
                        # and mounting them leaves the config reader Pending forever
                        if pvc_name and ('local-disk' in str(pvc_name) or 'per-node' in str(pvc_name)):
                            pvc_name = None
                        if pvc_name and not session_config.get('local_disk_path'):
                            model_config = read_config_from_pvc(pvc_name, model, quiet=True)
                            if model_config:
                                log_to_ui(f'✅ Model config loaded from PVC: {pvc_name}', 'success')
            except Exception as _e:
                # If PVC auto-detection fails, continue without it
                pass

        # Priority 3: List all PVCs and try to find one with the model
        if not use_blis and not model_config:
            try:
                log_to_ui('📦 Searching for PVCs with model cache...', 'info')
                scanner_ns = TARGET_NAMESPACE
                pvcs = scanner.kubectl.run(['get', 'pvc', '-n', scanner_ns, '-o', 'name'], check=False)
                if pvcs.returncode == 0 and pvcs.stdout:
                    for pvc_line in pvcs.stdout.strip().split('\n'):
                        pvc_name = pvc_line.replace('persistentvolumeclaim/', '').strip()
                        if pvc_name:
                            # Try to read config from this PVC
                            temp_config = read_config_from_pvc(
                                pvc_name, model, namespace=scanner_ns, quiet=True)
                            if temp_config:
                                log_to_ui(f'📦 Found model in PVC: {pvc_name}', 'info')
                                model_config = temp_config
                                log_to_ui('✅ Model config loaded from PVC', 'success')
                                break
            except Exception as _e:
                # If PVC listing fails, continue without it
                pass

        # If still no model_config, proceed with HuggingFace fallback
        if not model_config:
            log_to_ui('ℹ️  No PVC with model found - will use HuggingFace config', 'info')

        # Check if test plan parameters have changed (avoid duplicate generation)
        test_plan_params = {
            'model': model,
            'optimization_goal': optimization_goal,
            'max_gpus': max_gpus,
            'gpu_vram_gb': gpu_vram_gb,
            'isl': isl,
            'osl': osl,
            'num_users': num_users,
            'has_model_config': bool(model_config),
            'model_config_vram': model_config.get('vram_gb') if model_config else None
        }

        # Check if we already have a cached test plan with same parameters
        with state_lock:
            if state['current_test_plan'] is not None:
                cached_params = getattr(state['current_test_plan'], '_params', None)
                if cached_params == test_plan_params:
                    log_to_ui('✅ Using cached test plan (parameters unchanged)', 'success')
                    socketio.emit('test_plan_ready', {
                        'test_plan': dataclasses.asdict(state['current_test_plan']),
                        'can_proceed': state['current_test_plan'].can_proceed,
                        'estimated_total_tests': state['current_test_plan'].estimated_total_tests,
                        'model_requirements': state['current_test_plan'].model_requirements.__dict__
                    })
                    return

        log_to_ui('🔧 Calculating VRAM requirements and planning tests...', 'info')

        planner = TestPlanner()

        # Pass model_config to planner if available
        if model_config:
            # We need to pass this to calculate_model_requirements
            # For now, we'll set it on the planner instance
            planner._pvc_model_config = model_config

        test_plan = planner.plan_tests(
            model_name=model,
            optimization_goal=optimization_goal,
            max_gpus_to_use=max_gpus,
            gpu_vram_gb=gpu_vram_gb,
            isl=isl,
            osl=osl,
            num_users=num_users,
            hf_token=hf_token,
            max_gpus_per_node=max_gpus_per_node,
            cloud_provider=cluster_resources.cloud_provider,
            node_count=cluster_resources.gpu_node_count,
            has_rdma=cluster_resources.has_rdma,
            kubectl_runner=scanner.kubectl,
            skip_pp=bool(_cfg('skip_pp', False)),
            allow_intra_node_pp=bool(_cfg('allow_intra_node_pp', False)),
            use_blis=use_blis,
        )

        if test_plan.can_proceed:
            # Log VRAM calculation breakdown to console FIRST (before showing tests)
            req = test_plan.model_requirements
            bytes_per_param = {'fp16': 2, 'fp8': 1, 'int8': 1, 'int4': 0.5, 'fp32': 4}
            bytes = bytes_per_param.get(req.dtype, 2)
            model_weights_gb = (req.model_size_b * 1e9 * bytes) / (1024**3)
            kv_cache_percent = (req.kv_cache_gb / model_weights_gb * 100) if model_weights_gb > 0 else 0
            activations_percent = (req.activations_gb / model_weights_gb * 100) if model_weights_gb > 0 else 0
            cuda_percent = (req.cuda_overhead_gb / model_weights_gb * 100) if model_weights_gb > 0 else 0

            log_to_ui('', 'info')  # Empty line for spacing
            log_to_ui('═══════════════════════════════════════════════════════════', 'info')
            log_to_ui('📊 VRAM CALCULATION BREAKDOWN', 'info')
            log_to_ui('═══════════════════════════════════════════════════════════', 'info')
            log_to_ui('', 'info')

            # Section 1: Model Information
            log_to_ui('🔹 MODEL INFORMATION', 'info')
            log_to_ui(f'   Model Name: {req.model_name}', 'info')
            log_to_ui(f'   Total Parameters: {req.model_size_b}B ({req.model_size_b * 1e9:,.0f})', 'info')
            log_to_ui(f'   Data Type: {req.dtype.upper()} ({bytes} bytes per parameter)', 'info')
            log_to_ui(f'   Why {req.dtype.upper()}? Detected from model name/config', 'info')
            log_to_ui('', 'info')

            # Section 2: Workload Configuration
            log_to_ui('🔹 WORKLOAD CONFIGURATION', 'info')
            log_to_ui(f'   Input Sequence Length (ISL): {req.isl} tokens', 'info')
            log_to_ui(f'   Output Sequence Length (OSL): {req.osl} tokens', 'info')
            log_to_ui(f'   Total Sequence Length: {req.isl + req.osl} tokens', 'info')
            log_to_ui('   Why this matters? KV cache scales with sequence length', 'info')
            log_to_ui('', 'info')

            # Section 3: Architecture Details (if config was loaded)
            # Check both PVC config and HuggingFace config
            actual_config = model_config or getattr(planner, '_last_model_config', None)
            if actual_config:
                num_layers = actual_config.get('num_hidden_layers', 'unknown')
                num_kv_heads = actual_config.get('num_key_value_heads', actual_config.get('num_attention_heads', 'unknown'))
                num_attn_heads = actual_config.get('num_attention_heads', 'unknown')
                hidden_size = actual_config.get('hidden_size', 'unknown')
                config_source = 'PVC' if model_config else 'HuggingFace'

                log_to_ui(f'🔹 MODEL ARCHITECTURE (from {config_source})', 'info')
                log_to_ui(f'   Layers: {num_layers} (transformer blocks stacked sequentially)', 'info')
                log_to_ui(f'   Attention Heads: {num_attn_heads} (parallel attention computations)', 'info')
                log_to_ui(f'   KV Heads: {num_kv_heads} (cached key/value attention heads)', 'info')
                if num_kv_heads != 'unknown' and num_attn_heads != 'unknown':
                    if num_kv_heads < num_attn_heads:
                        log_to_ui('   Strategy: GQA (Grouped Query Attention)', 'info')
                        log_to_ui(f'   Efficiency: {num_attn_heads // num_kv_heads} queries share 1 KV head = Lower memory', 'info')
                    else:
                        log_to_ui('   Strategy: MHA (Multi-Head Attention)', 'info')
                        log_to_ui('   Efficiency: 1:1 query to KV ratio = Higher memory', 'info')
                log_to_ui(f'   Hidden Size: {hidden_size} (dimension of internal representations)', 'info')
                log_to_ui('', 'info')
            else:
                log_to_ui('🔹 MODEL ARCHITECTURE', 'warning')
                log_to_ui('   ⚠️  WARNING: Could not fetch model config!', 'error')
                log_to_ui('', 'warning')

                # Get specific error from planner
                fetch_error = getattr(planner, '_config_fetch_error', 'unknown')

                if fetch_error == 'auth':
                    log_to_ui('   Reason: Authentication required (401/403)', 'error')
                    log_to_ui('   This is a PRIVATE model requiring HuggingFace token', 'error')
                    log_to_ui('', 'warning')
                    log_to_ui('   💡 Solution:', 'warning')
                    log_to_ui('   1. Go back to Step 2', 'warning')
                    log_to_ui('   2. Enter your HuggingFace token (HF_TOKEN)', 'warning')
                    log_to_ui('   3. Get token from: https://huggingface.co/settings/tokens', 'warning')
                elif fetch_error == 'connection':
                    log_to_ui('   Reason: No internet connectivity', 'error')
                    log_to_ui('   Cannot reach HuggingFace servers', 'error')
                    log_to_ui('', 'warning')
                    log_to_ui('   💡 Solution:', 'warning')
                    log_to_ui('   1. Check network connectivity', 'warning')
                    log_to_ui('   2. OR use "Existing PVC" mode in Step 5 (air-gapped)', 'warning')
                elif fetch_error == 'timeout':
                    log_to_ui('   Reason: Request timeout (>10 seconds)', 'error')
                    log_to_ui('   HuggingFace may be slow or unreachable', 'error')
                    log_to_ui('', 'warning')
                    log_to_ui('   💡 Solution:', 'warning')
                    log_to_ui('   1. Try again in a few moments', 'warning')
                    log_to_ui('   2. Check network connectivity', 'warning')
                elif fetch_error == 'not_found':
                    log_to_ui('   Reason: Model or config.json not found (404)', 'error')
                    log_to_ui('   Model name may be incorrect', 'error')
                    log_to_ui('', 'warning')
                    log_to_ui('   💡 Solution:', 'warning')
                    log_to_ui('   1. Verify model name in Step 2', 'warning')
                    log_to_ui('   2. Check model exists at: https://huggingface.co/{model}', 'warning')
                else:
                    log_to_ui(f'   Reason: {fetch_error}', 'error')
                    log_to_ui('', 'warning')
                    log_to_ui('   💡 Possible solutions:', 'warning')
                    log_to_ui('   1. If private model: Set HF_TOKEN in Step 2', 'warning')
                    log_to_ui('   2. If air-gapped: Use "Existing PVC" mode in Step 5', 'warning')
                    log_to_ui('   3. Check internet connectivity', 'warning')

                log_to_ui('', 'warning')
                log_to_ui('   Using FALLBACK estimates (may be inaccurate):', 'warning')
                log_to_ui('   Layers: ~40 (transformer blocks stacked sequentially)', 'warning')
                log_to_ui('   KV Heads: ~8 (cached key/value attention heads)', 'warning')
                log_to_ui('   Head Dim: ~128 (dimension of each attention head)', 'warning')
                log_to_ui('', 'warning')
                log_to_ui('   ⚠️  VRAM calculation may be INACCURATE!', 'error')
                log_to_ui('   Real model architecture may differ significantly.', 'error')
                log_to_ui('', 'info')

            # Section 4: VRAM Components
            log_to_ui('🔹 VRAM COMPONENTS', 'info')
            log_to_ui('', 'info')
            log_to_ui(f'   1️⃣  MODEL WEIGHTS: {model_weights_gb:.1f} GB', 'info')
            log_to_ui(f'       Formula: {req.model_size_b}B params × {bytes} bytes/param ÷ 1024³', 'info')
            log_to_ui('       Purpose: Store model parameters in GPU memory', 'info')
            log_to_ui('', 'info')

            log_to_ui(f'   2️⃣  KV CACHE (per request): {req.kv_cache_gb:.1f} GB ({kv_cache_percent:.1f}% of weights)', 'info')
            log_to_ui('       Formula: 2 × layers × kv_heads × head_dim × seq_len × bytes', 'info')
            log_to_ui('       Purpose: Store attention key/value tensors for ONE request', 'info')
            log_to_ui(f'       Note: Scales with sequence length ({req.isl + req.osl} tokens)', 'info')
            log_to_ui(f'       Note: Actual cache = {req.kv_cache_gb:.1f} GB × concurrent users', 'info')
            log_to_ui('', 'info')

            log_to_ui(f'   3️⃣  ACTIVATIONS: {req.activations_gb:.1f} GB ({activations_percent:.1f}% of weights)', 'info')
            log_to_ui('       Formula: Model weights × 15%', 'info')
            log_to_ui('       Purpose: Intermediate computations during inference', 'info')
            log_to_ui('       Note: Conservative estimate for batch inference', 'info')
            log_to_ui('', 'info')

            log_to_ui(f'   4️⃣  CUDA OVERHEAD: {req.cuda_overhead_gb:.1f} GB ({cuda_percent:.1f}% of weights)', 'info')
            log_to_ui('       Formula: Model weights × 5%', 'info')
            log_to_ui('       Purpose: CUDA kernels, framework overhead, buffers', 'info')
            log_to_ui('', 'info')

            log_to_ui('   ─────────────────────────────────────────────────────', 'info')
            log_to_ui(f'   TOTAL VRAM REQUIRED: {req.total_vram_gb:.1f} GB', 'info')
            log_to_ui(f'   Breakdown: {model_weights_gb:.1f} + {req.kv_cache_gb:.1f} + {req.activations_gb:.1f} + {req.cuda_overhead_gb:.1f} GB', 'info')
            log_to_ui('', 'info')

            # Section 5: GPU Requirements
            log_to_ui('🔹 GPU REQUIREMENTS', 'info')
            log_to_ui(f'   Available VRAM per GPU: {req.gpu_vram_gb:.0f} GB', 'info')
            log_to_ui(f'   Total VRAM Needed: {req.total_vram_gb:.1f} GB', 'info')
            log_to_ui('', 'info')
            log_to_ui(f'   Minimum GPUs = ⌈{req.total_vram_gb:.1f} ÷ {req.gpu_vram_gb:.0f}⌉ = {req.min_gpus} GPUs', 'info')
            log_to_ui('   Why? Model won\'t fit on fewer GPUs', 'info')
            log_to_ui('', 'info')

            # Section 6: Tensor Parallelism
            log_to_ui('🔹 TENSOR PARALLELISM (TP)', 'info')
            log_to_ui(f'   Minimum TP: {req.min_tp}', 'info')
            log_to_ui(f'   Why {req.min_tp}? TP must be power of 2 (≥ min GPUs)', 'info')
            if req.min_tp != req.min_gpus:
                log_to_ui(f'   Note: Rounded up from {req.min_gpus} to nearest power of 2', 'info')
            log_to_ui(f'   Recommended TP options: {", ".join(map(str, req.recommended_tp_options))}', 'info')
            log_to_ui('', 'info')

            # Section 7: GPU Memory Utilization
            log_to_ui('🔹 GPU MEMORY UTILIZATION (vLLM Setting)', 'info')

            # Calculate components for display
            base_gb = model_weights_gb + req.cuda_overhead_gb + req.activations_gb
            safety_buffer_gb = req.gpu_vram_gb * 0.05
            concurrent_users = num_users  # Get from user input
            total_cache_gb = concurrent_users * req.kv_cache_gb
            _total_target_gb = base_gb + total_cache_gb + safety_buffer_gb
            gpu_mem_util = req.gpu_memory_utilization

            log_to_ui('   Dynamic Setting (Capacity-Based Formula):', 'info')
            log_to_ui(f'   gpu_memory_utilization = {gpu_mem_util:.2f} ({gpu_mem_util*100:.0f}%)', 'info')
            log_to_ui('', 'info')
            log_to_ui('   Formula Breakdown:', 'info')
            log_to_ui('   Setting = (Base + Cache + Buffer) / Total_VRAM', 'info')
            log_to_ui('', 'info')
            log_to_ui('   Components:', 'info')
            log_to_ui(f'   • Base (weights + overhead + activations): {base_gb:.1f} GB', 'info')
            log_to_ui(f'   • Cache (per request): {req.kv_cache_gb:.2f} GB', 'info')
            log_to_ui(f'   • Concurrent users: {concurrent_users}', 'info')
            log_to_ui(f'   • Total cache ({concurrent_users} users × {req.kv_cache_gb:.2f}): {total_cache_gb:.1f} GB', 'info')
            log_to_ui(f'   • Safety buffer (5% of {req.gpu_vram_gb:.0f}GB): {safety_buffer_gb:.1f} GB', 'info')
            log_to_ui('', 'info')
            log_to_ui('   Calculation:', 'info')
            log_to_ui(f'   ({base_gb:.1f} + {total_cache_gb:.1f} + {safety_buffer_gb:.1f}) / {req.gpu_vram_gb:.0f} = {gpu_mem_util:.2f}', 'info')
            log_to_ui('', 'info')
            log_to_ui('   Why this matters?', 'info')
            log_to_ui('   This tells vLLM what % of GPU memory to use for the model.', 'info')
            log_to_ui('   Setting too high → OOM errors with concurrent requests', 'info')
            log_to_ui('   Setting too low → Wasted GPU memory capacity', 'info')
            log_to_ui('', 'info')

            # Section 8: Final Allocation
            log_to_ui('🔹 MINIMUM RESOURCE REQUIREMENTS', 'info')
            log_to_ui(f'   Minimum Configuration: TP={req.min_tp} (using {req.min_tp} GPUs)', 'info')
            log_to_ui(f'   VRAM per GPU: {req.estimated_vram_gb:.1f} GB / {req.gpu_vram_gb:.0f} GB available', 'info')
            utilization = (req.estimated_vram_gb / req.gpu_vram_gb * 100) if req.gpu_vram_gb > 0 else 0
            log_to_ui(f'   GPU Memory Utilization: {utilization:.1f}%', 'info')
            log_to_ui('', 'info')
            log_to_ui('🔹 OPTIMIZATION STRATEGY', 'info')
            log_to_ui('   ServeIt Studio will now test multiple configurations:', 'info')
            log_to_ui('   • Different GPU counts (scaling up from minimum)', 'info')
            log_to_ui('   • Different architectures (Aggregated, EP, PD)', 'info')
            log_to_ui('   • Different pod ratios (prefill/decode balance)', 'info')
            log_to_ui('   The optimal configuration will be determined through actual', 'info')
            log_to_ui('   performance testing, not just memory calculations.', 'info')
            log_to_ui('', 'info')
            log_to_ui('═══════════════════════════════════════════════════════════', 'info')
            log_to_ui('', 'info')
            log_to_ui(f'✅ Test plan ready: {len(test_plan.tests)} tests planned', 'success')
            log_to_ui('', 'info')

            # Display cloud provider constraint warning if tests were filtered
            if test_plan.cloud_filtered_count > 0:
                total_generated = len(test_plan.tests) + test_plan.cloud_filtered_count
                log_to_ui('=' * 80, 'warning')
                log_to_ui(f'⚠️  CLOUD PROVIDER CONSTRAINT: {test_plan.cloud_provider.upper()}', 'warning')
                log_to_ui('=' * 80, 'warning')
                log_to_ui(f'{total_generated} tests were generated, but {test_plan.cloud_filtered_count} tests', 'warning')
                log_to_ui('were FILTERED OUT due to cloud provider constraints:', 'warning')
                log_to_ui('', 'warning')
                log_to_ui(f'  {test_plan.cloud_filter_reason}', 'warning')
                log_to_ui('', 'warning')
                log_to_ui(f'Tests after filtering: {len(test_plan.tests)}', 'warning')
                log_to_ui('=' * 80, 'warning')
                log_to_ui('', 'info')

            # Display detailed test plan in console
            log_to_ui('📋 Planned Tests', 'info')
            log_to_ui('', 'info')
            for idx, test in enumerate(test_plan.tests, 1):
                first_test_label = ' (First Test)' if idx == 1 else ''
                log_to_ui(f'{idx}. {test.test_name}{first_test_label}', 'info')
                log_to_ui(f'   {test.description}', 'info')
                log_to_ui(f'   Architecture: {test.architecture.value.upper()} | GPUs: {test.gpus_required} | TP: {test.tp}', 'info')
                log_to_ui('', 'info')

            log_to_ui(f'📝 Preparing test configurations with gpu_memory_utilization={req.gpu_memory_utilization:.2f}...', 'info')
            log_to_ui('', 'info')
        else:
            log_to_ui('❌ Resource validation failed', 'error')

        # Convert to dict for JSON serialization
        result = {
            'model_name': test_plan.model_name,
            'total_gpus_available': test_plan.total_gpus_available,
            'max_gpus_to_use': test_plan.max_gpus_to_use,
            'optimization_goal': test_plan.optimization_goal,
            'can_proceed': test_plan.can_proceed,
            'error_message': test_plan.error_message,
            'model_requirements': {
                'model_name': test_plan.model_requirements.model_name,
                'estimated_vram_gb': test_plan.model_requirements.estimated_vram_gb,
                'min_gpus': test_plan.model_requirements.min_gpus,
                'min_tp': test_plan.model_requirements.min_tp,
                'recommended_tp_options': test_plan.model_requirements.recommended_tp_options,
                'model_size_b': test_plan.model_requirements.model_size_b,
                'dtype': test_plan.model_requirements.dtype,
                'total_vram_gb': test_plan.model_requirements.total_vram_gb,
                'gpu_vram_gb': test_plan.model_requirements.gpu_vram_gb,
                'kv_cache_gb': test_plan.model_requirements.kv_cache_gb,
                'activations_gb': test_plan.model_requirements.activations_gb,
                'cuda_overhead_gb': test_plan.model_requirements.cuda_overhead_gb,
                'isl': test_plan.model_requirements.isl,
                'osl': test_plan.model_requirements.osl,
                'gpu_memory_utilization': test_plan.model_requirements.gpu_memory_utilization
            },
            'tests': [
                {
                    'test_name': test.test_name,
                    'architecture': test.architecture.value,
                    'gpus_required': test.gpus_required,
                    'tp': test.tp,
                    'pp': getattr(test, 'pipeline_parallelism', 1),
                    'prefill_pods': test.prefill_pods,
                    'decode_pods': test.decode_pods,
                    'ep_pods': test.ep_pods,
                    'description': test.description
                }
                for test in test_plan.tests
            ]
        }

        # Store test plan globally for later use during deployment
        with state_lock:
            state['current_test_plan'] = test_plan
            # Cache parameters to avoid duplicate generation
            state['current_test_plan']._params = test_plan_params

        # Persist test plan to database so it survives server restarts
        try:
            with get_db() as conn:
                # Get current config
                row = conn.execute('SELECT config_json FROM ui_session_state WHERE id = 1').fetchone()
                config = json.loads(row['config_json']) if row and row['config_json'] else {}

                # Add test plan to config
                config['test_plan'] = result

                # Save back to database
                conn.execute('''
                    UPDATE ui_session_state
                    SET config_json = ?, updated_at = ?
                    WHERE id = 1
                ''', (json.dumps(redact_config(config)), datetime.now().isoformat()))

                print("✅ Test plan persisted to database")
        except Exception as e:
            print(f"Warning: Failed to persist test plan to database: {e}")

        # Emit test plan result early so UI can display structure
        emit('test_plan_result', result)

        # Save deployment templates to database
        if test_plan.can_proceed:
            log_to_ui('', 'info')
            log_to_ui('💾 Saving deployment templates to database...', 'info')

            # Scan cluster to get resource information
            from core import SystemScanner
            scanner = SystemScanner(namespace=TARGET_NAMESPACE)
            cluster_resources = scanner.scan_cluster()

            # Calculate per-node resources based on cluster scan
            max_gpus_per_node = cluster_resources.max_gpus_per_node

            # Get CPU info from GPU nodes only (not all cluster nodes)
            gpu_nodes_list = [n for n in cluster_resources.nodes if n.gpus > 0]
            if gpu_nodes_list:
                # Use average from actual GPU nodes
                avg_memory_per_gpu_node_gb = sum(n.memory_gb for n in gpu_nodes_list) / len(gpu_nodes_list)
                avg_cpu_per_gpu_node = sum(n.cpu_cores for n in gpu_nodes_list) / len(gpu_nodes_list)
            else:
                # Fallback if no GPU nodes detected
                avg_memory_per_gpu_node_gb = 512
                avg_cpu_per_gpu_node = 48

            for test in test_plan.tests:
                # Skip placeholder tests (TP=0 or gpus_required=0)
                if test.tp == 0 or test.gpus_required == 0:
                    continue

                arch = test.architecture.value

                # Calculate resource requests PER POD based on how many pods fit on one node
                # Max pods per node = GPUs per node / TP
                max_pods_per_node = max_gpus_per_node / test.tp

                # Usable resources per node (leave headroom for system)
                usable_memory_gb = avg_memory_per_gpu_node_gb * 0.80  # 80% usable
                usable_cpus = int(avg_cpu_per_gpu_node * 0.70)  # 70% usable

                # Resources per pod = node resources / pods per node
                memory_request_gb = int(usable_memory_gb / max_pods_per_node)
                cpu_request = max(1, int(usable_cpus / max_pods_per_node))

                memory_limit = f'{memory_request_gb}Gi'
                cpu_request_str = str(cpu_request)

                if arch == 'aggregated' or arch == 'ep':
                    # Single template for aggregated/EP
                    save_deployment_template(
                        model_name=test_plan.model_name,
                        architecture=arch,
                        role=None,
                        tensor_parallelism=test.tp,
                        replicas=1,  # Single replica for initial deployment
                        pipeline_parallelism=getattr(test, 'pipeline_parallelism', 1) or 1,
                        max_model_len=max_model_len,
                        gpu_memory_utilization=0.95,
                        isl=test_plan.model_requirements.isl,
                        osl=test_plan.model_requirements.osl,
                        gpus_per_pod=test.tp,
                        memory_limit=memory_limit,
                        cpu_request=cpu_request_str
                    )
                    pp_str = f"xPP={test.pipeline_parallelism} " if getattr(test, 'pipeline_parallelism', 1) and test.pipeline_parallelism > 1 else ""
                    log_to_ui(f'   ✅ Saved {arch.upper()} template (TP={test.tp}{pp_str}, CPU={cpu_request}, Memory={memory_limit})', 'success')

                elif arch == 'pd':
                    # Two templates for PD: prefill and decode
                    # Prefill template
                    save_deployment_template(
                        model_name=test_plan.model_name,
                        architecture='pd',
                        role='prefill',
                        tensor_parallelism=test.tp,
                        replicas=test.prefill_pods,
                        max_model_len=max_model_len,
                        gpu_memory_utilization=0.95,
                        isl=test_plan.model_requirements.isl,
                        osl=test_plan.model_requirements.osl,
                        gpus_per_pod=test.tp,
                        memory_limit=memory_limit,
                        cpu_request=cpu_request_str
                    )

                    # Decode template (with max_num_batched_tokens)
                    save_deployment_template(
                        model_name=test_plan.model_name,
                        architecture='pd',
                        role='decode',
                        tensor_parallelism=test.tp,
                        replicas=test.decode_pods,
                        max_model_len=max_model_len,
                        gpu_memory_utilization=0.95,
                        isl=test_plan.model_requirements.isl,
                        osl=test_plan.model_requirements.osl,
                        max_num_batched_tokens=8192,  # Decode-specific
                        gpus_per_pod=test.tp,
                        memory_limit=memory_limit,
                        cpu_request=cpu_request_str
                    )
                    log_to_ui(f'   ✅ Saved PD templates (TP={test.tp}, Prefill={test.prefill_pods}, Decode={test.decode_pods}, CPU={cpu_request}, Memory={memory_limit})', 'success')

            log_to_ui('', 'info')
            log_to_ui('🚀 All deployment templates saved - ready to deploy!', 'success')
            log_to_ui('', 'info')

            # Signal that everything is ready
            emit('test_plan_ready', {'ready': True})

    except Exception as e:
        error_msg = f"Failed to generate test plan: {str(e)}"
        log_to_ui(f'❌ {error_msg}', 'error')
        logger.exception(error_msg)
        emit('test_plan_result', {
            'can_proceed': False,
            'error_message': error_msg
        })

@socketio.on('preview_test_plan')
def handle_preview_test_plan(data):
    """Compute the grouped test-plan preview (read-only). Emits
    'preview_test_plan_result'. Never blocks the UI on failure."""
    try:
        payload = dict(data or {})
        from core.system_scanner import SystemScanner
        from core.recipe_executor import build_optimizer_config
        from core.recipe_request import RecipeRequest
        from core.test_plan_preview import build_preview
        from core.model_estimate import estimate_weight_memory_gb
        from core.model_config import load_model_config

        # Cache the whole preview by config hash + scan; debounce absorbs keystroke storms.
        ns = TARGET_NAMESPACE
        now = time.time()

        # Prefer the caller's own token (browser wizard holds it in memory).
        # Fallback to the instance token trusts the instance to read anything
        # it can reach — fine for a single-admin instance.
        hf_token = (payload.get('hf_token') or '').strip() or os.environ.get('HF_TOKEN') or None
        def _norm_cache_val(v):
            # Light normalization so semantically identical payloads hash the
            # same: strip strings, collapse integral floats to ints, recurse
            # into lists. Enum case/whitespace differences from hand-crafted
            # callers still fragment the cache — harmless (misses, never
            # wrong hits).
            if isinstance(v, str):
                return v.strip()
            if isinstance(v, float) and v.is_integer():
                return int(v)
            if isinstance(v, list):
                return [_norm_cache_val(x) for x in v]
            if isinstance(v, dict):
                return {str(k2).strip(): _norm_cache_val(v2) for k2, v2 in sorted(v.items())}
            return v
        cache_key = json.dumps({k: _norm_cache_val(payload.get(k)) for k in (
            'model', 'isl', 'osl', 'isl_stdev', 'osl_stdev', 'isl_min', 'isl_max',
            'osl_min', 'osl_max', 'turns', 'users', 'num_users', 'duration',
            'workload_mode', 'goal', 'max_gpus', 'tp_pair_top_n', 'pd_search_mode',
            'allow_asymmetric_tp', 'skip_tp16', 'skip_aggregated', 'skip_pd', 'skip_ep', 'skip_dpep', 'skip_pp',
            'allow_intra_node_pp', 'allow_partial_sweep', 'image', 'scheduler_image',
            'epp_benchmark', 'epp_max_evals', 'epp_calibrate_affinity', 'epp_preset',
            'single_test_architecture', 'single_test_tp', 'single_test_replicas',
            'single_test_pipeline_parallelism', 'single_test_prefill_tp', 'single_test_decode_tp',
            'single_test_prefill_pods', 'single_test_decode_pods', 'long_run_cycles',
            'lora_sweep_enabled', 'lora_sweep_count', 'lora_sweep_levels',
            'inferencex_sweep_enabled', 'concurrency_sweep_enabled',
            'concurrency_sweep_count', 'concurrency_sweep_levels',
            'cache_sweep_enabled', 'cache_sweep_count', 'cache_sweep_levels', 'cache_sweep_use_calibrated',
            'advanced_vllm',
            'prefix_tokens', 'prefix_count', 'prefix_cache_hit_pct',
            'prefix_cache_mode', 'prefix_cache_groups',
            'latency_constraint_enabled', 'latency_constraint_ms', 'latency_constraint_percentile',
            'lora_enabled', 'lora_benchmark_mode',
            # BLIS simulation state — toggling must invalidate cached previews
            'use_blis', 'blis_manual', 'blis_cluster_nodes', 'blis_gpus_per_node',
            'blis_gpu_model', 'blis_host_memory_gb', 'blis_fabric')},
            sort_keys=True, default=str) + f'|tok:{_token_fp(hf_token)}'
        from types import SimpleNamespace
        from core.optimizer.pipeline import _synthetic_blis_resources

        # Manual BLIS mode simulates a cluster the user described — the
        # server's own scan is irrelevant and would (a) size the plan against
        # the wrong cluster, or (b) drag in PD/EP stages the simulation
        # doesn't support. Build the synthetic cluster instead; scan nothing.
        manual_blis = bool(payload.get('use_blis')) and bool(payload.get('blis_manual'))
        cached_scan = None if manual_blis else _PREVIEW_SCAN_CACHE.get(ns)
        scan_key = bool(cached_scan) or manual_blis
        cached = _PREVIEW_RESULT_CACHE.get(cache_key)
        if cached and scan_key:
            emit('preview_test_plan_result', cached)
            return

        if manual_blis:
            resources = _synthetic_blis_resources(SimpleNamespace(**{
                k: v for k, v in (payload or {}).items()
                if k.startswith('blis_') or k == 'use_blis'}))
        elif scan_key:
            resources = cached_scan
        else:
            resources = SystemScanner(namespace=ns).scan_cluster()
            _PREVIEW_SCAN_CACHE.put(ns, resources)

        # Model config cache is token-fingerprinted — never share a gated-repo
        # resolution across callers holding different tokens
        model_name = payload.get('model') or (payload.get('model_name') if isinstance(payload, dict) else None)
        _model_cache_key = f"{model_name}#{_token_fp(hf_token)}" if model_name else None
        model_config = None
        if model_name:
            cached_cfg = _PREVIEW_MODEL_CACHE.get(_model_cache_key)
            if cached_cfg == 'NEGATIVE':
                model_config = None
            elif cached_cfg is not None:
                model_config = cached_cfg
            else:
                try:
                    model_config = load_model_config(model_name, token=hf_token)
                    _PREVIEW_MODEL_CACHE.put(_model_cache_key, model_config)
                except Exception as e:
                    # Short negative cache (30s): prevents a hot loop from
                    # hammering the HF API; does not wedge the wizard
                    print(f"preview_test_plan: model config unavailable for {model_name}: {e}")
                    _PREVIEW_MODEL_CACHE.put(_model_cache_key, 'NEGATIVE', ttl=30)
                    model_config = None

        # Recipe config wants total_gpus from the cluster, not the wizard default
        if resources and resources.total_gpus:
            payload['max_gpus'] = resources.total_gpus

        req = RecipeRequest(request_id=f'preview-{int(now)}',
                            target={'namespace': ns},
                            run={'mode': 'optimization',
                                 'objective': str(payload.get('goal') or 'full_coverage'),
                                 'max_gpus': payload.get('max_gpus'),
                                 'cleanup': False, 'dry_run': True,
                                 'max_duration': None},
                            requires={},
                            wizard=payload,
                            raw=payload)
        cfg = build_optimizer_config(req, namespace=ns, kubeconfig=None)

        # Model traits for sizing/enumeration
        num_experts = 0
        is_moe = False
        model_dtype = 'fp16'
        model_size_gb = 8.0
        if model_config:
            flat = model_config
            if isinstance(flat.get('text_config'), dict):
                flat = dict(flat, **flat['text_config'])
            num_experts = (flat.get('n_routed_experts')
                           or flat.get('num_local_experts')
                           or flat.get('num_experts')
                           or 0)
            is_moe = num_experts > 1
            qcfg = (flat.get('quantization_config') or {}) if isinstance(flat.get('quantization_config'), dict) else {}
            quant = str(qcfg.get('quant_method') or '').lower()
            if 'fp8' in quant:
                model_dtype = 'fp8'
            elif any(x in quant for x in ('nvfp4', 'fp4', 'w4a4', 'int4')):
                model_dtype = 'int4'
            try:
                model_size_gb = estimate_weight_memory_gb(flat)
            except Exception as e:
                print(f"preview_test_plan: weight estimate failed for {model_name} ({e}); using 8 GB floor")
                model_size_gb = 8.0

        preview = build_preview(
            cfg=cfg, resources=resources, model_config=model_config,
            model_size_gb=model_size_gb, model_dtype=model_dtype,
            is_moe=is_moe, num_experts=num_experts, model_name=model_name or '')
        _PREVIEW_RESULT_CACHE.put(cache_key, preview)
        emit('preview_test_plan_result', preview)
    except Exception:
        logger.exception('preview_test_plan failed')
        emit('preview_test_plan_result',
             {'stages': None, 'error': 'Test plan unavailable (the server could not compute the plan). Start is unaffected.'})


@socketio.on('list_pvcs')
def handle_list_pvcs(data):
    """List all PVCs in the namespace."""
    try:

        namespace = TARGET_NAMESPACE
        kubectl = KubectlRunner(namespace=namespace)

        logger.debug(f'Listing PVCs in namespace: {namespace}')

        # Get PVCs as JSON
        result = kubectl.run_json(['get', 'pvc', '-n', namespace])

        pvcs = []
        if result and 'items' in result:
            for pvc in result['items']:
                metadata = pvc.get('metadata', {})
                spec = pvc.get('spec', {})
                status = pvc.get('status', {})

                pvc_info = {
                    'name': metadata.get('name', 'unknown'),
                    'size': status.get('capacity', {}).get('storage', 'unknown'),
                    'storage_class': spec.get('storageClassName', 'unknown'),
                    'status': status.get('phase', 'unknown')
                }
                pvcs.append(pvc_info)

        # Log PVC names
        pvc_names = ', '.join([p['name'] for p in pvcs])
        logger.debug(f'Found {len(pvcs)} PVC(s): {pvc_names}')

        emit('pvc_list_result', {
            'success': True,
            'pvcs': pvcs
        })

    except Exception as e:
        error_msg = f'Failed to list PVCs: {str(e)}'
        log_to_ui(f'❌ {error_msg}', 'error')
        emit('pvc_list_result', {
            'success': False,
            'error': error_msg,
            'pvcs': []
        })

@socketio.on('fetch_image_tags')
def handle_fetch_image_tags(data):
    """Fetch available container image tags from a registry."""
    target = data.get('target', 'engine')
    # Map target to default repo
    target_repos = {
        'engine': 'ghcr.io/llm-d/llm-d-cuda',
        'vllm': 'docker.io/vllm/vllm-openai',
        'scheduler': 'ghcr.io/llm-d/llm-d-router-endpoint-picker',
        'sidecar': 'ghcr.io/llm-d/llm-d-router-disagg-sidecar',
    }
    repo = data.get('repo', target_repos.get(target, 'ghcr.io/llm-d/llm-d-cuda')).strip()
    if repo in target_repos.values():
        pass
    elif '/' not in repo:
        repo = target_repos.get(target, repo)
    try:
        import requests as _req

        parts = repo.split('/')
        if len(parts) >= 2:
            registry = parts[0]
            image_path = '/'.join(parts[1:])
        else:
            emit('image_tags_result', {'error': 'Invalid repo format', 'target': target})
            return

        # Host allowlist + strict charset: block SSRF to arbitrary internal hosts
        import re as _re2
        _reg_lc = (registry or '').lower()
        if not _reg_lc or not _re2.fullmatch(r'[a-z0-9.-]+', _reg_lc):
            emit('image_tags_result', {'error': 'Invalid registry host', 'target': target})
            return
        _allowed = {'quay.io', 'ghcr.io', 'registry.access.redhat.com', 'registry.connect.redhat.com', 'docker.io', 'registry-1.docker.io'}
        _allowed_suffixes = ('.quay.io', '.ghcr.io', '.docker.io', '.access.redhat.com', '.connect.redhat.com')
        if _reg_lc not in _allowed and not any(_reg_lc.endswith(s) for s in _allowed_suffixes):
            # Also allow docker.io library shorthand (no dot) already handled above
            emit('image_tags_result', {'error': f'Registry {registry!r} not in allowlist', 'target': target})
            return

        # Docker Hub uses library/ prefix for official images
        if registry in ('docker.io', 'registry-1.docker.io') and '/' not in image_path:
            image_path = f'library/{image_path}'

        token = None
        if 'ghcr.io' in registry:
            r = _req.get(f'https://ghcr.io/token?scope=repository:{image_path}:pull', timeout=10)
            if r.ok:
                token = r.json().get('token')
            api_url = f'https://ghcr.io/v2/{image_path}/tags/list'
        elif 'quay.io' in registry:
            api_url = f'https://quay.io/v2/{image_path}/tags/list'
        elif registry in ('docker.io', 'registry-1.docker.io') or '.' not in registry:
            r = _req.get(f'https://auth.docker.io/token?service=registry.docker.io&scope=repository:{image_path}:pull', timeout=10)
            if r.ok:
                token = r.json().get('token')
            api_url = f'https://registry-1.docker.io/v2/{image_path}/tags/list'
        else:
            api_url = f'https://{registry}/v2/{image_path}/tags/list'

        headers = {}
        if token:
            headers['Authorization'] = f'Bearer {token}'

        r = _req.get(api_url, headers=headers, timeout=15)
        if not r.ok:
            emit('image_tags_result', {'error': f'Registry returned {r.status_code}', 'target': target})
            return

        tags = r.json().get('tags', [])
        import re
        def tag_sort_key(t):
            if re.match(r'^v\d+\.\d+\.\d+$', t):
                return (0, t)
            elif 'rc' in t:
                return (1, t)
            else:
                return (2, t)
        tags = sorted(tags, key=tag_sort_key, reverse=True)

        emit('image_tags_result', {'tags': tags, 'repo': repo, 'target': target})
    except Exception as e:
        emit('image_tags_result', {'error': str(e)[:200], 'target': target})


@socketio.on('recreate_storage')
def handle_recreate_storage(data):
    """Recreate PVCs and download model for a resumed run."""
    import json as _json
    _raw = data.get('run_id')
    if _raw is None:
        _recreate_done_failure(None, 'No run_id provided', None, [], [])
        return
    try:
        run_id = int(_raw)
        if run_id <= 0 or run_id > 1_000_000_000:
            raise ValueError
    except (TypeError, ValueError):
        _recreate_done_failure(None, f'Invalid run_id: {_raw!r}', None, [], [])
        return
    hf_token = data.get('hf_token')

    try:
        with get_db() as conn:
            row = conn.execute('SELECT config_json, model FROM optimization_runs WHERE id = ?', (run_id,)).fetchone()
        if not row or not row[0]:
            _recreate_done_failure(run_id, 'Run not found or no config', None, [], [])
            return

        cfg = _json.loads(row[0])
        model_name = cfg.get('model_name') or row[1]
        if not _validate_model_id(model_name):
            _recreate_done_failure(run_id, f'unsafe model id {model_name!r} stored on this run — fix the model in Step 1 and retry', None, [], [])
            return
        from web.app_context import workload_namespace
        namespace = workload_namespace(cfg.get('namespace'))
        storage_class = cfg.get('storage_class') or ''
        pvc_size = _normalize_pvc_size(cfg.get('pvc_size') or '256')
        pvc_name = cfg.get('pvc_name') or 'serveit-cache'
        per_node_storage = cfg.get('per_node_storage', False)
        node_nfs_pvcs = cfg.get('node_nfs_pvcs') or []

        # LoRA adapter staging params for the download jobs (same PVCs as the model)
        lora_gen = lora_template_args(cfg)
        # Use storage class from frontend if user selected one
        if data.get('storage_class'):
            storage_class = data['storage_class']

        if not storage_class and not data.get('storage_class'):
            # Ask user to provide storage class
            r = KubectlRunner(namespace=namespace).run(
                ['get', 'sc', '-o', 'jsonpath={.items[*].metadata.name}'],
                check=False, timeout=10)
            available = r.stdout.strip().split() if r.returncode == 0 else []
            emit('recreate_storage_done', {
                'run_id': run_id,
                'need_storage_class': True,
                'available_classes': available,
                'mode': None,
                'pvcs': [],
                'jobs': [],
            })
            return

        # Try config_json first (new runs store it unredacted)
        cfg_token = cfg.get('hf_token')
        if cfg_token and cfg_token != '***':
            hf_token = cfg_token
        # Fallback to ui_session_state
        if not hf_token or hf_token == '***':
            try:
                with get_db() as conn:
                    ss = conn.execute('SELECT config_json FROM ui_session_state WHERE id = 1').fetchone()
                    if ss and ss[0]:
                        ui_cfg = _json.loads(ss[0])
                        hf_token = ui_cfg.get('hf_token') or hf_token
            except Exception:
                pass

        if not hf_token or hf_token == '***':
            hf_token = os.environ.get('HF_TOKEN') or hf_token
        if not hf_token or hf_token == '***':
            _recreate_done_failure(run_id, 'HuggingFace token not available. Set it in the config page first.',
                                       ('per_node' if node_nfs_pvcs else 'shared'),
                                       ([e.get('pvc_name') for e in node_nfs_pvcs] or [pvc_name]) or [], [])
            return

        log_to_ui(f"💾 Recreating storage for run #{run_id} ({model_name})", 'info')
        # Inherit per-node config from other runs in same namespace if this run doesn't have it
        if not per_node_storage or not node_nfs_pvcs:
            try:
                with get_db() as conn:
                    other_rows = conn.execute(
                        'SELECT id, config_json FROM optimization_runs WHERE id != ? ORDER BY id DESC', (run_id,)
                    ).fetchall()
                for other in other_rows:
                    if not other[1]:
                        continue
                    other_cfg = _json.loads(other[1])
                    if other_cfg.get('namespace') == namespace and other_cfg.get('per_node_storage') and other_cfg.get('node_nfs_pvcs'):
                        per_node_storage = True
                        node_nfs_pvcs = other_cfg['node_nfs_pvcs']
                        if not pvc_size or pvc_size == '256':
                            pvc_size = _normalize_pvc_size(other_cfg.get('pvc_size', '256'))
                        log_to_ui(f"   Inherited per-node storage config from run #{other[0]}", 'info')
                        break
            except Exception:
                pass

        log_to_ui(f"   Namespace: {namespace}", 'info')
        log_to_ui(f"   Storage: {'per-node NFS' if per_node_storage else 'shared PVC'} ({storage_class})", 'info')

        from core.template_manager import TemplateManager
        tm = TemplateManager()
        test_id = f'storage-recreate-run{run_id}'

        if per_node_storage and node_nfs_pvcs:
            from core import PrereqManager
            prereq = PrereqManager(namespace=namespace, kubectl_runner=KubectlRunner(namespace=namespace))
            # Build a simple config object with the attrs _ensure_per_node_pvcs needs
            class _Cfg:
                pass
            _cfg = _Cfg()
            _cfg.storage_class = storage_class
            _cfg.pvc_size = pvc_size
            _cfg.node_nfs_pvcs = node_nfs_pvcs
            prereq._ensure_per_node_pvcs(_cfg, log_callback=lambda msg: log_to_ui(msg, 'info'))

            # Create serveit-cache PVC for benchmark results
            r = KubectlRunner(namespace=namespace).run(
                ['get', 'pvc', pvc_name, '-o', 'jsonpath={.status.phase}'], check=False, timeout=10)
            pvc_phase = r.stdout.strip() if r.returncode == 0 else ''
            if pvc_phase == 'Pending':
                r_sc = KubectlRunner(namespace=namespace).run(
                    ['get', 'pvc', pvc_name, '-o', 'jsonpath={.spec.storageClassName}'], check=False, timeout=10)
                existing_sc = r_sc.stdout.strip() if r_sc.returncode == 0 else 'unknown'
                log_to_ui(f"   ❌ PVC {pvc_name} exists but is Pending (storage class: {existing_sc})", 'error')
                log_to_ui(f"   Delete it manually first: kubectl delete pvc {pvc_name} -n {namespace}", 'error')
                _recreate_done_failure(run_id, f'PVC stuck in Pending state (storage class: {existing_sc}). Delete it manually and retry.', 'per_node', [pvc_name], [])
                return
            if not pvc_phase or r.returncode != 0:
                pvc_yaml = tm.render_template('prereq/model-cache-pvc.yaml.j2',
                    pvc_name=pvc_name, namespace=namespace, test_id=test_id,
                    model_name=model_name, storage_class=storage_class,
                    storage_size=pvc_size, pvc_access_mode=_detect_pvc_access_mode(storage_class))
                r_pvc = KubectlRunner(namespace=namespace).run(
                    ['apply', '-f', '-'], input_data=pvc_yaml, check=False, timeout=30)
                if r_pvc.returncode == 0:
                    log_to_ui(f"   ✅ Created PVC {pvc_name}", 'info')
                else:
                    log_to_ui(f"   ❌ Failed to create PVC {pvc_name}: {r_pvc.stderr.strip()[:200]}", 'error')
            else:
                log_to_ui(f"   ✓ PVC {pvc_name} already exists", 'info')

            # Download model to each per-node PVC independently (parallel jobs)
            download_jobs = []
            download_job_pvcs = []
            for nfs in node_nfs_pvcs:
                job_name = _bounded_name(f'model-download-{nfs["suffix"]}-{run_id}')
                job_yaml, secret_name, tok_err = _render_download_job(
                    tm, namespace, test_id, model_name, job_name, hf_token,
                    pvc_name=nfs['pvc_name'], **lora_gen)
                if tok_err:
                    log_to_ui(f"   ❌ {tok_err}", 'error')
                    _abandon_and_note(namespace, download_jobs)
                    _recreate_done_failure(run_id, tok_err, 'per_node',
                                           [nfs['pvc_name']] + download_job_pvcs, [job_name] + download_jobs)
                    return
                KubectlRunner(namespace=namespace).run(
                    ['delete', 'job', job_name, '--ignore-not-found'], check=False, timeout=15)
                _apply = KubectlRunner(namespace=namespace).run(
                    ['apply', '-f', '-'], input_data=job_yaml, check=False, timeout=30)
                if _apply.returncode != 0:
                    delete_user_token_secret(namespace, secret_name)
                    _abandon_and_note(namespace, download_jobs)
                    log_to_ui(f"   ❌ Failed to start download job on {nfs['suffix']}: {_apply.stderr.strip()[:150]}", 'error')
                    _recreate_done_failure(run_id,
                                            f"Model download job failed to start: {_redact_objects(_apply.stderr.strip()[:150], job_name, secret_name, nfs['pvc_name'], *download_jobs)}",
                                            'per_node', [nfs['pvc_name']] + download_job_pvcs, [job_name] + download_jobs)
                    return
                link_user_token_secret(namespace, job_name, secret_name)
                download_jobs.append(job_name)
                download_job_pvcs.append(nfs['pvc_name'])
            log_to_ui(f"   🚀 {len(download_jobs)} parallel download jobs started (one per node)", 'info')
            def _wait_for_job():
                try:
                    log_to_ui(f"   ⏳ Waiting for {len(download_jobs)} download jobs to complete...", 'info')
                    remaining = set(download_jobs)
                    for _ in range(3600):
                        gsleep(5)
                        done = set()
                        for jn in remaining:
                            r = KubectlRunner(namespace=namespace).run(
                                ['get', 'job', jn, '-o', 'jsonpath={.status.succeeded},{.status.failed}'],
                                check=False, timeout=10)
                            parts = r.stdout.strip().split(',') if r.stdout else []
                            succeeded = parts[0] if parts else ''
                            failed = parts[1] if len(parts) > 1 else ''
                            try:
                                failed_n = int(failed) if failed not in ('', 'None') else 0
                            except ValueError:
                                failed_n = 0
                            if succeeded == '1':
                                done.add(jn)
                            elif failed_n > 0:
                                log_to_ui(f"   ❌ Download job {jn} failed", 'error')
                                _recreate_done_failure(run_id, 'A download job failed — see Job(s)/PVC(s) below', 'per_node',
                                                           [e.get('pvc_name') for e in node_nfs_pvcs], [jn])
                                return
                        remaining -= done
                        if not remaining:
                            log_to_ui(f"   ✅ All {len(download_jobs)} model downloads completed", 'success')
                            socketio.emit('recreate_storage_done', {'run_id': run_id})
                            return
                    log_to_ui("   ⚠️  Model download timed out (~5h)", 'warning')
                    _recreate_done_failure(run_id, 'Timed out waiting for the download jobs to complete', 'per_node',
                                           [e.get('pvc_name') for e in node_nfs_pvcs], list(download_jobs))
                except Exception as e:
                    log_to_ui(f"❌ Storage watchdog crashed: {e}", 'error')
                    _recreate_done_failure(run_id, f'storage watchdog crashed: {e}', 'per_node',
                                           [e.get('pvc_name') for e in node_nfs_pvcs], list(download_jobs))
            spawn(_wait_for_job)
            return
        else:
            # Regular shared PVC
            r = KubectlRunner(namespace=namespace).run(
                ['get', 'pvc', pvc_name, '-o', 'jsonpath={.status.phase}'], check=False, timeout=10)
            pvc_phase = r.stdout.strip() if r.returncode == 0 else ''
            if pvc_phase == 'Pending':
                r_sc = KubectlRunner(namespace=namespace).run(
                    ['get', 'pvc', pvc_name, '-o', 'jsonpath={.spec.storageClassName}'], check=False, timeout=10)
                existing_sc = r_sc.stdout.strip() if r_sc.returncode == 0 else 'unknown'
                log_to_ui(f"   ❌ PVC {pvc_name} exists but is Pending (storage class: {existing_sc})", 'error')
                log_to_ui(f"   Delete it manually first: kubectl delete pvc {pvc_name} -n {namespace}", 'error')
                _recreate_done_failure(run_id, f'PVC stuck in Pending state (storage class: {existing_sc}). Delete it manually and retry.', 'shared', [pvc_name], [])
                return
            if not pvc_phase or r.returncode != 0:
                pvc_yaml = tm.render_template('prereq/model-cache-pvc.yaml.j2',
                    pvc_name=pvc_name, namespace=namespace, test_id=test_id,
                    model_name=model_name, storage_class=storage_class,
                    storage_size=pvc_size, pvc_access_mode=_detect_pvc_access_mode(storage_class))
                r_pvc = KubectlRunner(namespace=namespace).run(
                    ['apply', '-f', '-'], input_data=pvc_yaml, check=False, timeout=30)
                if r_pvc.returncode == 0:
                    log_to_ui(f"   ✅ Created PVC {pvc_name}", 'info')
                else:
                    log_to_ui(f"   ❌ Failed to create PVC {pvc_name}: {r_pvc.stderr.strip()[:200]}", 'error')
            else:
                log_to_ui(f"   ✓ PVC {pvc_name} already exists", 'info')

            # Download model
            job_name = _bounded_name(f'model-download-recreate-{run_id}')
            job_yaml, secret_name, tok_err = _render_download_job(
                tm, namespace, test_id, model_name, job_name, hf_token,
                pvc_name=pvc_name, **lora_gen)
            if tok_err:
                log_to_ui(f'❌ {tok_err}', 'error')
                _recreate_done_failure(run_id, tok_err, 'shared', [pvc_name], [job_name])
                return
            KubectlRunner(namespace=namespace).run(
                ['delete', 'job', job_name, '--ignore-not-found'], check=False, timeout=15)
            _apply = KubectlRunner(namespace=namespace).run(
                ['apply', '-f', '-'], input_data=job_yaml, check=False, timeout=30)
            if _apply.returncode != 0:
                delete_user_token_secret(namespace, secret_name)
                log_to_ui(f"   ❌ Failed to start model download job: {_apply.stderr.strip()[:150]}", 'error')
                _recreate_done_failure(run_id,
                                        f'Model download job failed to start: {_redact_objects(_apply.stderr.strip()[:150], job_name, secret_name, pvc_name)}',
                                        'shared', [pvc_name], [job_name])
                return
            link_user_token_secret(namespace, job_name, secret_name)
            log_to_ui(f"   🚀 Model download job started ({job_name})", 'info')
            def _wait_for_job():
                try:
                    log_to_ui("   ⏳ Waiting for model download to complete...", 'info')
                    for _ in range(3600):
                        gsleep(5)
                        r = KubectlRunner(namespace=namespace).run(
                            ['get', 'job', job_name, '-o', 'jsonpath={.status.succeeded},{.status.failed}'],
                            check=False, timeout=10)
                        parts = r.stdout.strip().split(',') if r.stdout else []
                        succeeded = parts[0] if parts else ''
                        failed = parts[1] if len(parts) > 1 else ''
                        try:
                            failed_n = int(failed) if failed not in ('', 'None') else 0
                        except ValueError:
                            failed_n = 0
                        if succeeded == '1':
                            log_to_ui("   ✅ Model download completed", 'success')
                            socketio.emit('recreate_storage_done', {'run_id': run_id})
                            return
                        if failed_n > 0:
                            log_to_ui("   ❌ Model download failed", 'error')
                            _recreate_done_failure(run_id, 'Download job failed — see console for its pod status', 'shared',
                                                    [pvc_name], [job_name])
                            return
                    log_to_ui("   ⚠️  Model download timed out (~5h)", 'warning')
                    _recreate_done_failure(run_id, 'Timed out waiting for the download job to complete', 'shared',
                                            [pvc_name], [job_name])
                except Exception as e:
                    log_to_ui(f"❌ Storage watchdog crashed: {e}", 'error')
                    _recreate_done_failure(run_id, f'storage watchdog crashed: {e}', 'shared',
                                            [pvc_name], [job_name])
            spawn(_wait_for_job)
            return

    except Exception as e:
        log_to_ui(f"❌ Failed to recreate storage: {e}", 'error')
        _recreate_done_failure(run_id, str(e), None, [], [])


def _ensure_node_cache_pvcs(saved_cfg, namespace):
    """Create any missing per-node model-cache PVCs, mirroring the storage step.

    Returns True when every per-node PVC exists afterwards (so the selection-time
    download can stream into them).
    """
    from core import TemplateManager
    nfs = saved_cfg.get('node_nfs_pvcs') or []
    if not nfs:
        return False
    from core.model_staging import find_rwx_class, is_node_local_class
    kc = KubectlRunner(namespace=namespace)
    # Resolve one storage class per entry — sc_name from the UI scan wins,
    # then the derived storage_class key, then live-cluster discovery
    # (exact nfs-<suffix>, else the shared RWX class). Never invent a name.
    entries = []
    for entry in nfs:
        name = entry.get('pvc_name') if isinstance(entry, dict) else None
        suffix = entry.get('suffix') if isinstance(entry, dict) else None
        if not name or not suffix:
            log_to_ui('❌ Per-node NFS entry missing suffix/pvc_name — cannot create the node cache PVC', 'error')
            return False
        sc = (entry.get('sc_name') or entry.get('storage_class')
              or find_rwx_class(kc, suffix,
                                [e.get('suffix') for e in nfs if isinstance(e, dict)]))
        if not sc:
            log_to_ui(f'❌ No RWX storage class for per-node cache PVC {name} (suffix {suffix}) — '
                      f'fix Step 2 (rescan) or create an nfs-{suffix} class', 'error')
            return False
        chk = kc.run(['get', 'sc', sc, '-o', 'name'], check=False, timeout=10)
        if chk.returncode != 0:
            log_to_ui(f'❌ Storage class {sc} for per-node cache PVC {name} does not exist — '
                      f'fix Step 2 (rescan) or ask your admin to create it', 'error')
            return False
        local_prov = is_node_local_class(kc, sc)
        if local_prov:
            log_to_ui(f'❌ Storage class {sc} is node-local ({local_prov}) — the per-node cache '
                      f'requires multi-attach RWX storage; pick a different class in Step 2', 'error')
            return False
        entries.append({'pvc_name': name, 'suffix': suffix, 'sc': sc})
    tm = TemplateManager()
    size = _normalize_pvc_size(saved_cfg.get('pvc_size'))
    for entry in entries:
        name, suffix, storage_class = entry['pvc_name'], entry['suffix'], entry['sc']
        r = kc.run(['get', 'pvc', name, '-o', 'jsonpath={.status.phase},{.spec.storageClassName}'],
                   check=False, timeout=10)
        if r.returncode == 0 and r.stdout.strip():
            phase, _, cur_sc = r.stdout.strip().partition(',')
            if phase == 'Bound':
                continue
            # A stale PVC (Pending/Terminating, often on a class that never
            # existed) must fail fast with the WHY — otherwise the wait loop
            # burns 2 minutes and reports an opaque timeout.
            log_to_ui(f'❌ PVC {name} exists but is {phase or "Unknown"} (class: {cur_sc or "unknown"}) — '
                      f'it must be deleted before Step 2/Save can create a healthy one '
                      f'(or fix it to bind on an RWX class, e.g. nfs-rwx)', 'error')
            return False
        pvc_yaml = tm.render_template(
            'prereq/model-cache-pvc.yaml.j2',
            pvc_name=name, namespace=namespace,
            test_id='model-select', model_name='selection',
            storage_class=storage_class,
            storage_size=size,
            pvc_access_mode=_detect_pvc_access_mode(storage_class),
        )
        r = kc.run(['apply', '-f', '-'], input_data=pvc_yaml, check=False, timeout=60)
        if r.returncode != 0:
            log_to_ui(f'❌ Could not create PVC {name} ({storage_class}): {r.stderr.strip()[:150]}', 'error')
            return False
        log_to_ui(f'✅ Created per-node PVC {name} ({storage_class})', 'success')
    for entry in entries:
        from core.k8s_utils import require_k8s_name
        require_k8s_name(entry['pvc_name'], kind='PVC name', subdomain=True)
        require_k8s_name(namespace, kind='namespace')
        name = entry['pvc_name']
        if not _wait_for_pvc_bound(name, namespace, timeout_s=120, poll_s=3):
            log_to_ui(f'❌ PVC {name} ({entry["sc"]}) did not become Bound within 2 minutes', 'error')
            return False
    return True


def _ensure_shared_pvc(name, namespace, storage_class, pvc_size):
    """Create the shared model-cache PVC if missing (mirrors the storage-step
    behavior). Returns True when the PVC exists afterwards."""
    from core.k8s_utils import require_k8s_name
    require_k8s_name(name, kind='PVC name', subdomain=True)
    require_k8s_name(namespace, kind='namespace')
    from core import TemplateManager
    r = KubectlRunner(namespace=namespace).run(
        ['get', 'pvc', name, '-o', 'jsonpath={.status.phase}'], check=False, timeout=15)
    phase = (r.stdout or '').strip()
    if r.returncode == 0 and phase == 'Bound':
        log_to_ui(f'✅ Using existing PVC {name} ({phase})', 'success')
        return True
    if r.returncode == 0:
        log_to_ui(f'⚠️ PVC {name} exists but is {phase or "not Bound"} — it can\'t hold the model until it\'s Ready; fix it or pick other storage in Step 2', 'error')
        return False
    try:
        size = _normalize_pvc_size(pvc_size)
        access_mode = _detect_pvc_access_mode(storage_class)
        tm = TemplateManager()
        pvc_yaml = tm.render_template(
            'prereq/model-cache-pvc.yaml.j2',
            pvc_name=name, namespace=namespace,
            test_id=f'model-select-{datetime.now().strftime("%Y%m%d-%H%M%S")}',
            model_name='selection',
            storage_class=storage_class,
            storage_size=size,
            pvc_access_mode=access_mode,
        )
        r = KubectlRunner(namespace=namespace).run(
            ['apply', '-f', '-'], input_data=pvc_yaml, check=False, timeout=60)
        if r.returncode != 0:
            log_to_ui(f'❌ Could not create PVC {name}: {(r.stderr or r.stdout).strip()[:200]}', 'error')
            return False
        log_to_ui(f'✅ Applied PVC {name} ({size}Gi) — waiting for Bound…', 'info')
        if _wait_for_pvc_bound(name, namespace, timeout_s=120, poll_s=3):
            log_to_ui(f'✅ PVC {name} is Bound', 'success')
            return True
        log_to_ui(f'❌ PVC {name} did not become Bound within 2 minutes — download jobs would sit Pending', 'error')
        return False
    except Exception as e:
        log_to_ui(f'❌ PVC check/create failed: {e}', 'error')
        return False


def _node_cache_pvcs(namespace):
    """Bound per-node model-cache PVCs (model-cache-<node>)."""
    # -o json, never a jsonpath with quotes/escapes: Python's regular strings
    # turn {"\t"} into a literal TAB inside the expression, which kubectl's
    # jsonpath parser rejects ("unterminated quoted string") — that silently
    # returned an empty list for every call.
    r = KubectlRunner(namespace=namespace).run(['get', 'pvc', '-o', 'json'], check=False, timeout=15)
    if r.returncode != 0:
        logger.error('could not list PVCs in %s: %s', namespace, (r.stderr or '').strip()[:200])
        return []
    try:
        items = (json.loads(r.stdout or '{}') or {}).get('items', [])
    except ValueError:
        logger.error('could not parse PVC list in %s', namespace)
        return []
    pvcs = []
    for it in items:
        name = ((it.get('metadata') or {}).get('name')) or ''
        phase = ((it.get('status') or {}).get('phase')) or ''
        if name.startswith('model-cache-') and phase == 'Bound':
            pvcs.append(name)
    return pvcs


def _abandon_and_note(namespace, jobs):
    """Abandon sibling download jobs and log the WHY — shared tail for the
    fan-out failure branches (they all emit the same line)."""
    abandoned = _abandon_remaining_jobs(namespace, list(jobs or []))
    if abandoned:
        log_to_ui(f'   🧹 Abandoned already-started download job(s): {", ".join(abandoned)}', 'info')
    return abandoned


def _abandon_remaining_jobs(namespace, remaining):
    """Best-effort cleanup of jobs that are still running when one fails fast —
    they'd otherwise linger until TTL. Returns the job names it deleted so the
    caller can surface them in the failure WHY."""
    abandoned = list(remaining)
    mark_jobs_abandoned(namespace, abandoned)  # their streamers must stay silent
    for jn in abandoned:
        KubectlRunner(namespace=namespace).run(
            ['delete', 'job', jn, '--ignore-not-found'], check=False, timeout=10)
        # NOTE: we deliberately do NOT delete the derived hf-token-<name>
        # Secret here — a retry reuses the same deterministic name, staged
        # (stage → apply → link) possibly while this cleanup runs; a
        # name-based delete could land in that window and silently drop the
        # user's token from the new job. If the job's ownerReference link
        # failed (warning-only), the Secret remains labelled
        # serveit.io/temporary for manual reaping — say so, loudly.
        logger.warning('abandoned download job %s: its hf-token Secret, if it '
                       'was never owner-referenced, remains as serveit.io/temporary — reap manually', jn)
    return abandoned


def _download_model_to_pvcs(model, pvcs, namespace, hf_token, mode=None, storage_setup=False, **render_kwargs):
    """Download the model into the given model-cache PVCs (jobs).

    Raises ValueError on an unsafe model id — callers must surface it.
    If the download fails and a primary HF token was used, retry ONCE with the
    cluster-level llm-d-hf-token secret (get -> decode -> retry) — the same
    fallback the model-info path uses. Snapshot skip makes the re-run cheap.
    """
    ok, failed = _download_model_to_pvcs_once(model, pvcs, namespace, hf_token, mode=mode, storage_setup=storage_setup, **render_kwargs)
    if not ok and hf_token:
        try:
            from web.routes_api import _get_hf_token_fallback
            fb = _get_hf_token_fallback()
        except Exception:
            logger.warning('llm-d-hf-token fallback unavailable', exc_info=True)
            fb = None
        if fb and fb != hf_token:
            log_to_ui('🔁 Download failed — retrying once with the cluster llm-d-hf-token', 'info')
            ok, failed = _download_model_to_pvcs_once(model, pvcs, namespace, fb, mode=mode, storage_setup=storage_setup, **render_kwargs)
    return ok, failed


def _download_model_to_pvcs_once(model, pvcs, namespace, hf_token, mode=None, storage_setup=False, **render_kwargs):
    """Download the model into the given model-cache PVCs (jobs).

    Extra keyword arguments are forwarded to the job template render
    (e.g. lora_generate_adapters / lora_num_adapters / lora_rank).

    Returns (ok, failed_pvcs): ok is True only when every destination job
    completed successfully; failed_pvcs lists the destinations whose jobs
    could not be created or exhausted retries.
    """

    if not _validate_model_id(model):
        raise ValueError(f'unsafe model id {model!r} — expected org/name from the Hugging Face hub')
    from core import TemplateManager
    tm = TemplateManager()
    jobs = []            # job names, in order
    job_pvc = {}         # job_name -> pvc
    for pvc in pvcs:
        job_name = _job_name(pvc)
        job_pvc[job_name] = pvc
        job_yaml, secret_name, tok_err = _render_download_job(
            tm, namespace, 'model-select', model, job_name, hf_token,
            pvc_name=pvc, **render_kwargs)
        if tok_err:
            log_to_ui(f'❌ {tok_err}', 'error')
            failed = [job_pvc[j] for j in jobs] + [pvc]
            if jobs:
                _abandon_remaining_jobs(namespace, jobs)
                log_to_ui(f'   🧹 Abandoned already-started download jobs: {", ".join(jobs)}', 'info')
            return False, failed
        KubectlRunner(namespace=namespace).run(
            ['delete', 'job', job_name, '--ignore-not-found'], check=False, timeout=15)
        r = KubectlRunner(namespace=namespace).run(
            ['apply', '-f', '-'], input_data=job_yaml, check=False, timeout=30)
        if r.returncode == 0:
            link_user_token_secret(namespace, job_name, secret_name)
            jobs.append(job_name)
            spawn(stream_job_logs, job_name, namespace, hf_token, auto_start=False, mode=mode, pvcs=[pvc], storage_setup=storage_setup, model=model)
        else:
            delete_user_token_secret(namespace, secret_name)
            log_to_ui(f'   ❌ download job failed to start on {pvc}: {r.stderr.strip()[:150]}', 'error')
    if len(jobs) != len(pvcs):
        failed = [p for p in pvcs if _job_name(p) not in jobs]
        log_to_ui(f'❌ Download aborted — could not start jobs on: {failed}; cleaning up partial jobs', 'error')
        _abandon_remaining_jobs(namespace, jobs)
        log_to_ui(f'   🧹 Abandoned partial download jobs: {", ".join(jobs)}', 'info')
        return False, failed
    # Poll all jobs in one loop under a single deadline — a big model on a slow
    # link can legitimately take most of an hour.
    remaining = set(jobs)
    pending_since = {}
    not_found = {}
    for _ in range(720):  # ~60 min total
        gsleep(5)
        now = time.time()
        for job_name in list(remaining):
            r = KubectlRunner(namespace=namespace).run(
                ['get', 'job', job_name, '-o', 'jsonpath={.status.succeeded},{.status.failed}'],
                check=False, timeout=10)
            if r.returncode != 0 and 'not found' in (r.stderr or '').lower():
                # Literal NotFound only — a vanished job never reaches
                # Succeeded, so streak to a fail-fast instead of spinning to
                # the 60-min deadline with no WHY. Transient API/RBAC errors
                # keep polling without counting. 60 consecutive misses (5 min)
                # tolerates brief apiserver blips while still failing fast on
                # a job that was never created (e.g. TTL already reaped it or
                # apply truly failed).
                not_found[job_name] = not_found.get(job_name, 0) + 1
                if not_found[job_name] >= 60:
                    log_to_ui(f'❌ {job_name} does not exist (its apply likely failed or it was GC’d) — stopping the wait for it', 'error')
                    abandoned = _abandon_remaining_jobs(namespace, remaining - {job_name})
                    return False, [job_pvc.get(j, j) for j in [job_name] + abandoned]
            elif r.returncode == 0:
                not_found[job_name] = 0
            parts = (r.stdout or '').strip().split(',')
            if parts and parts[0] == '1':
                log_to_ui(f'   ✅ {job_name} completed', 'success')
                remaining.discard(job_name)
                pending_since.pop(job_name, None)
                not_found.pop(job_name, None)
                continue
            # backoffLimit=3 — keep polling while pods retry; only a job that
            # exhausted its retries means real failure.
            try:
                failed_count = int(parts[1]) if len(parts) > 1 and parts[1] not in ('', 'None') else 0
            except ValueError:
                failed_count = 0
            if failed_count >= 3:
                log_to_ui(f'   ❌ {job_name} exhausted retries (pod failures: {failed_count})', 'error')
                abandoned = _abandon_remaining_jobs(namespace, remaining - {job_name})
                return False, [job_pvc.get(j, j) for j in [job_name] + abandoned]
            # Detect unschedulable / image-pull-backoff pods early — the job
            # never increments failed and pending pods never succeed.
            pods_r = KubectlRunner(namespace=namespace).run(
                ['get', 'pods', '-l', f'job-name={job_name}',
                 '-o', 'jsonpath={.items[*].status.phase}:{.items[*].status.containerStatuses[?(@.state.waiting.reason)].state.waiting.reason}{.items[*].status.containerStatuses[?(@.state.terminated.reason)].state.terminated.reason}{.items[*].status.reason}'],
                check=False, timeout=10)
            pods_out = (pods_r.stdout or '').strip()
            if pods_out:
                phase = pods_out.split(':', 1)[0].split()[0] if pods_out.split(':', 1)[0].split() else ''
                # Waiting reason + terminated reason + pod-level reason — OOMKilled/Evicted land here.
                all_reasons = [w for w in pods_out.replace(':', ' ').split() if w and w != phase]
                bad_reasons = [w for w in all_reasons if w in ('ImagePullBackOff', 'ErrImagePull', 'CreateContainerConfigError', 'CrashLoopBackOff', 'RunContainerError', 'OOMKilled', 'Evicted', 'DeadlineExceeded', 'Error', 'ContainerCannotRun')]
                if bad_reasons:
                    reason = sorted(set(bad_reasons))[0]
                    log_to_ui(f'   ❌ {job_name} pod wedged ({reason}) — failing fast instead of hanging for an hour', 'error')
                    abandoned = _abandon_remaining_jobs(namespace, remaining - {job_name})
                    return False, [job_pvc.get(j, j) for j in [job_name] + abandoned]
                # Pending pods with no progress for 5 minutes are stuck (no
                # schedulable node / GPU capacity) — don't wait an hour for nothing.
                if phase == 'Pending' and 'Running' not in pods_out:
                    pending_since.setdefault(job_name, now)
                    if now - pending_since[job_name] > 300:
                        log_to_ui(f'   ❌ {job_name} pod stuck Pending for >5 min (no schedulable GPU node) — failing fast', 'error')
                        abandoned = _abandon_remaining_jobs(namespace, remaining - {job_name})
                        return False, [job_pvc.get(j, j) for j in [job_name] + abandoned]
                else:
                    pending_since.pop(job_name, None)
        if not remaining:
            return True, []
    log_to_ui(f'❌ Model download did not complete within 60 minutes (jobs still pending: {sorted(remaining)})', 'error')
    return False, [job_pvc.get(jn, jn) for jn in remaining]



def _emit_download_failure(model, error, mode=None, pvcs=None, jobs=None):
    """One failure shape for model_download_result — mode/pvcs/jobs always present.

    Broadcast: blocked/pending tabs waiting on this exact model must learn the
    WHY (spec 8/10) — the client already distinguishes foreign-model results
    and ignores them, so only the tabs tracking this model react. The error
    text carries the reason so a blocked tab never sits silently for an hour.
    In-flight REJECTIONS are not failures — see _emit_download_rejection.
    """
    pvcs = list(pvcs or [])
    _jobs = list(jobs or [])
    error = _redact_objects(error, *pvcs, *_jobs)
    socketio.emit('model_download_result', {'model': model, 'success': False,
                                            'mode': mode,
                                            'pvcs': pvcs,
                                            'jobs': _jobs,
                                            'job_name': None,
                                            'reason': error,
                                            'auto_start': False,
                                            'storage_setup': False,
                                            'error': error})


def _emit_staging_failure(mode, pvcs, jobs, error, job_name=None, auto_start=False, storage_setup=True, **extra):
    """One failure shape for storage_setup_result failures — the same keys
    the streamer failures carry (Spec: EVERY failure emit says WHY: which
    mode, which PVCs, which job to inspect). `error` is kept for the
    existing clients; `reason` is the same text for the spec contract."""
    _jobs = list(jobs or [])
    pvcs = list(pvcs or [])
    error = _redact_objects(error, *pvcs, *_jobs, *([job_name] if job_name else []))
    payload = {'success': False,
               'mode': mode,
               'pvcs': pvcs,
               'jobs': _jobs,
               'job_name': job_name if job_name is not None else (_jobs[0] if _jobs else None),
               'reason': error,
               'auto_start': bool(auto_start),
               'storage_setup': bool(storage_setup),
               'error': error}
    if extra:
        payload.update(extra)
    emit('storage_setup_result', payload)


def _redact_objects(text, *names):
    """Strip known Kubernetes object names from a stderr-derived string.
    The failure payload carries pvcs[]/jobs[] — the error text must not
    duplicate them (the payload and the banner/error print once each)."""
    out = str(text)
    for n in names:
        # Minimum length guard — short/common names ('cache', 'data') must
        # not mangle benign error text; object names are ≥6 chars in practice.
        if n and len(str(n)) >= 6:
            out = out.replace(str(n), '<redacted>')
    return out


def _recreate_done_failure(run_id, error, mode, pvcs, jobs):
    """Spec-8 failure shape for the recreate_storage_done channel — the same
    keys the storage_setup_result failures carry (success/job_name/reason/
    auto_start/storage_setup alongside mode/pvcs/jobs and error), so the
    client can render mode/jobs/PVCs exactly once and decide WHY by flow."""
    _jobs = list(jobs or [])
    pvcs = list(pvcs or [])
    error = _redact_objects(error, *pvcs, *_jobs)
    emit('recreate_storage_done', {
        'run_id': run_id,
        'success': False,
        'error': error,
        'mode': mode,
        'pvcs': pvcs,
        'jobs': _jobs,
        'job_name': _jobs[0] if _jobs else None,
        'reason': error,
        'auto_start': False,
        'storage_setup': True,
    })


def _fail_job_start(namespace, failed_job, started_jobs, mode, pvcs, msg, reason):
    """Shared tail for 'download job failed to apply': the failed job name is
    surfaced (the pod to go look at), any already-started siblings are
    abandoned, the running state is retracted, and a WHY-rich result is
    emitted. One shape everywhere."""
    jobs = ([failed_job] if failed_job else []) + [j for j in (started_jobs or [])]
    msg = _redact_objects(msg, failed_job, *(pvcs or []), *(started_jobs or []))
    if started_jobs:
        _abandon_remaining_jobs(namespace, started_jobs)
        log_to_ui(f'🧹 Abandoned already-started download job(s): {", ".join(started_jobs)}', 'info')
    reset_optimization_state(reason)
    _emit_staging_failure(mode, pvcs, jobs, msg, job_name=failed_job)


def _launch_or_fail(data, saved, model, hf_token):
    """Launch the optimization after a staged model; on failure emit the
    storage_setup_result error and return False so the caller returns."""
    try:
        _launch_optimization_from_config(data, saved, model, hf_token)
        return True
    except Exception as e:
        # Every sibling failure path retracts the running state — do the same
        # here or the client toggle stays in "running" forever.
        reset_optimization_state('Optimization launch failed')
        _emit_staging_failure(_mode_or_none({**(saved or {}), **(data or {})}), [], [],
                              f'Model staged, but the optimization could not start: {e}',
                              dest=(data or {}).get('model_cache_verified_dest'))
        return False

def _launch_optimization_from_config(data, saved, model, hf_token):
    """Build the optimization_data payload from the client config and launch
    the run in a background greenlet. Shared by the verified-skip paths and
    the fresh-staging path — a staged model must never leave the user in a
    'storage done, nothing started' state."""
    resume_run_id = data.get('resume_run_id')
    # P2-DF: clamp latency + validate percentile before building payload
    try:
        _lc_raw = data.get('latency_constraint_ms') if data.get('latency_constraint_ms') is not None else saved.get('latency_constraint_ms', 500)
        _lc_ms = int(float(_lc_raw)) if _lc_raw not in (None, "") else 500
    except (TypeError, ValueError):
        _lc_ms = 500
    _lc_ms = max(1, min(_lc_ms, 60000))
    _lc_pctl = data.get('latency_constraint_percentile') or saved.get('latency_constraint_percentile', 'p90')
    if _lc_pctl not in ('p50', 'p90', 'p95', 'p99'):
        _lc_pctl = 'p90'
    try:
        _mml_raw = data.get('max_model_len') if data.get('max_model_len') is not None else saved.get('max_model_len', 8192)
        _max_model_len = int(float(_mml_raw)) if _mml_raw not in (None, "") else 8192
    except (TypeError, ValueError):
        _max_model_len = 8192
    _max_model_len = max(1, min(_max_model_len, 131072))
    # CG9: constant-rate dead path — qps overrides num_users when rate_type is constant/poisson
    _rate_type_raw = str(data.get('rate_type') or saved.get('rate_type') or 'concurrent').lower()
    _num_users_raw = data.get('num_users') if data.get('num_users') is not None else saved.get('users', 100)
    if _rate_type_raw in ('constant', 'poisson'):
        _qps_val = data.get('qps') if data.get('qps') is not None else saved.get('qps')
        if _qps_val is not None:
            try:
                _num_users_raw = int(float(_qps_val))
            except (TypeError, ValueError):
                pass
    optimization_data = {
        'model': model,
        'isl': data.get('isl') or saved.get('isl', 2000),
        'osl': data.get('osl') or saved.get('osl', 2000),
        'isl_stdev': data.get('isl_stdev') or saved.get('isl_stdev'),
        'osl_stdev': data.get('osl_stdev') or saved.get('osl_stdev'),
        'isl_min': data.get('isl_min') or saved.get('isl_min'),
        'isl_max': data.get('isl_max') or saved.get('isl_max'),
        'osl_min': data.get('osl_min') or saved.get('osl_min'),
        'osl_max': data.get('osl_max') or saved.get('osl_max'),
        'turns': data.get('turns') or saved.get('turns', 1),
        'num_users': _num_users_raw,
        'optimization_metric': data.get('optimization_goal') or saved.get('goal', 'full_coverage'),
        'test_duration': data.get('duration') or saved.get('duration', 300),
        'stop_mode': data.get('stop_mode') or saved.get('stop_mode', 'duration'),
        'max_requests': (lambda v: int(v) if v not in (None, '', 0, '0') else None)(data.get('max_requests') if data.get('max_requests') is not None else saved.get('max_requests')),
        'hf_token': hf_token,
        'max_gpus': data.get('max_gpus') or saved.get('max_gpus', 16),
        'use_achievable_qps': data.get('use_achievable_qps', False),
        'latency_constraint_enabled': data.get('latency_constraint_enabled', False),
        'latency_constraint_ms': _lc_ms,
        'latency_constraint_percentile': _lc_pctl,
        'tp_pair_top_n': data.get('tp_pair_top_n', 4),
        'pd_search_mode': data.get('pd_search_mode', 'smart'),
        'run_description': data.get('run_description', ''),
        'advanced_vllm_custom_enabled': data.get('advanced_vllm_custom_enabled', True),
        'epp_custom_enabled': data.get('epp_custom_enabled', False),
        'epp_preset': data.get('epp_preset', 'balanced'),
        'epp_benchmark': data.get('epp_benchmark', False),
        'epp_max_evals': max(1, int(data.get('epp_max_evals', 12) or 12)),
        'epp_config': data.get('epp_config') or saved.get('epp_config'),
        'epp_apply_tuned': data.get('epp_apply_tuned') if data.get('epp_apply_tuned') is not None else saved.get('epp_apply_tuned', True),
        'concurrency_sweep_mode': data.get('concurrency_sweep_mode') or saved.get('concurrency_sweep_mode', 'architecture_aware'),
        'selected_nodes': data.get('selected_nodes') or [],
        'workload_mode': data.get('workload_mode', 'synthetic'),
        'dataset_source': data.get('dataset_source'),
        'dataset_column': data.get('dataset_column'),
        'dataset_max_output': int(data.get('dataset_max_output', 256)),
        'rate_type': _rate_type_raw,
        'max_model_len': _max_model_len,
        'qps': data.get('qps') if data.get('qps') is not None else saved.get('qps'),
        'prefix_cache_hit_pct': max(0, min(100, int(data.get('prefix_cache_hit_pct', 0) or 0))),
        'prefix_cache_mode': data.get('prefix_cache_mode', 'identical'),
        'prefix_cache_groups': data.get('prefix_cache_groups', 5),
        'use_corpus': bool(data.get('use_corpus', False)),
        'advanced_vllm': data.get('advanced_vllm'),
        'image': data.get('image') or saved.get('image'),
        'scheduler_image': data.get('scheduler_image') or saved.get('scheduler_image'),
        'skip_tp16': data.get('skip_tp16'),
        'allow_partial_sweep': data.get('allow_partial_sweep'),
        'skip_aggregated': data.get('skip_aggregated'),
        'skip_pd': data.get('skip_pd'),
        'skip_ep': data.get('skip_ep'),
        'skip_dpep': data.get('skip_dpep'),
        'skip_pp': data.get('skip_pp'),
        'allow_intra_node_pp': data.get('allow_intra_node_pp'),
        'lora_enabled': data.get('lora_enabled'),
        'lora_num_adapters': data.get('lora_num_adapters'),
        'single_test_architecture': data.get('single_test_architecture'),
        'single_test_tp': data.get('single_test_tp'),
        'single_test_replicas': data.get('single_test_replicas'),
        'single_test_pipeline_parallelism': data.get('single_test_pipeline_parallelism'),
        'single_test_prefill_tp': data.get('single_test_prefill_tp'),
        'single_test_decode_tp': data.get('single_test_decode_tp'),
        'single_test_prefill_pods': data.get('single_test_prefill_pods'),
        'single_test_decode_pods': data.get('single_test_decode_pods'),
        'use_blis': bool(data.get('use_blis', False)),
        'blis_cluster_nodes': int(data.get('blis_cluster_nodes', 0) or 0),
        'blis_fabric': data.get('blis_fabric'),
        'blis_manual': bool(data.get('blis_manual', False)),
        'blis_gpu_model': data.get('blis_gpu_model'),
        'blis_gpus_per_node': int(data.get('blis_gpus_per_node', 0) or 0),
        'blis_host_memory_gb': int(data.get('blis_host_memory_gb', 0) or 0),
    }
    if resume_run_id:
        optimization_data['resume_run_id'] = resume_run_id

    _goal = str(optimization_data.get('optimization_metric') or '').lower()
    if _goal == 'config_gen':
        _dep_vals = [
            optimization_data.get('single_test_architecture'),
            optimization_data.get('single_test_tp'),
            optimization_data.get('single_test_replicas'),
            optimization_data.get('single_test_pipeline_parallelism'),
            optimization_data.get('single_test_prefill_tp'),
            optimization_data.get('single_test_decode_tp'),
            optimization_data.get('single_test_prefill_pods'),
            optimization_data.get('single_test_decode_pods'),
        ]
        if any(v not in (None, '', 0, '0') for v in _dep_vals):
            try:
                from web.optimization import log_to_ui
                log_to_ui(
                    '⚠️ config_gen ignores deployment Single Test settings — YAMLs are rendered but no pods are deployed',
                    'warning',
                )
            except Exception:
                pass

    # Start optimization in background (kill any existing run first).
    # The whole check→kill→claim→spawn is one critical section so two
    # concurrent starts can't both pass the check and both spawn an untracked
    # greenlet. _kill_existing_run uses its own short locks and gsleep's, so
    # holding state_lock through it is safe (it re-enters via RLock).
    with state_lock:
        _gl = state.get('_optimization_greenlet')
        if state['optimization_running'] or (_gl and not _gl.dead):
            _kill_existing_run()
        state['optimization_running'] = True
        state['_optimization_greenlet'] = spawn(run_optimization_background, optimization_data)


@socketio.on('setup_storage')
def handle_setup_storage(data):
    """Create PVC and start model download job."""

    from web.benchmark_jobs import active_handoff
    if state.get('_model_download_in_flight'):
        emit('error', {'message': 'A model download is in progress — wait for it to complete, then retry'})
        _emit_staging_failure('unknown', [], [], 'model download in progress — wait for it to complete')
        return
    if active_handoff():
        emit('error', {'message': 'A benchmark handoff is already running'})
        return

    if data.get('use_blis'):
        log_to_ui('🔬 BLIS: skipping model storage and download setup', 'info')
        optimization_data = dict(data)
        if data.get('optimization_goal') is not None:
            optimization_data['optimization_metric'] = data['optimization_goal']
        if data.get('duration') is not None:
            optimization_data['test_duration'] = data['duration']
        handle_start_optimization(optimization_data)
        return

    try:
        from core import TemplateManager

        # Persist optimization params from the request to DB so auto-start picks them up
        _opt_keys = ['model', 'isl', 'osl', 'isl_stdev', 'osl_stdev',
                     'isl_min', 'isl_max', 'osl_min', 'osl_max',
                     'users', 'num_users', 'qps', 'rate_type',
                     'goal', 'optimization_goal', 'max_gpus', 'duration', 'stop_mode',
                     'warmup_enabled', 'warmup_duration_s',
                     'storage_class', 'per_node_storage', 'local_disk_path',
                     'advanced_vllm_custom_enabled', 'epp_custom_enabled', 'epp_preset',
                     'epp_benchmark', 'epp_max_evals', 'parallel_workloads',
                     'parallel_workloads_enabled',
                     'image', 'scheduler_image', 'network_type', 'selected_dra_classes',
                     'prefix_cache_hit_pct', 'prefix_cache_mode', 'prefix_cache_groups',
                     'tp_pair_top_n', 'pd_search_mode', 'calibrated_load_enabled',
                     'inferencex_sweep_enabled', 'concurrency_sweep_count',
                     'concurrency_sweep_all_configs',
                     'concurrency_sweep_step_pct', 'concurrency_sweep_use_epp_tuned',
                     'max_requests']
        _opt_data = {k: data[k] for k in _opt_keys if k in data and data[k] is not None}
        if _opt_data:
            try:
                with get_db() as conn:
                    row = conn.execute('SELECT config_json FROM ui_session_state WHERE id = 1').fetchone()
                    existing = json.loads(row['config_json']) if row and row['config_json'] else {}
                    existing.update(_opt_data)
                    existing = redact_config(existing)
                    conn.execute('UPDATE ui_session_state SET config_json = ?, updated_at = ? WHERE id = 1',
                                 (json.dumps(existing), datetime.now().isoformat()))
            except Exception as e:
                print(f"Warning: Could not persist setup_storage params to DB: {e}")

        existing_pvc = data.get('existing_pvc') if data.get('use_existing_pvc') else None
        storage_class = data.get('storage_class')
        pvc_size = _normalize_pvc_size(data.get('pvc_size', 256))
        model = data.get('model')

        # Calculate minimum PVC size from model size estimate (skip for local disk — no PVC needed)
        if model and not data.get('local_disk_path'):
            try:
                from core.test_planner import TestPlanner
                planner = TestPlanner()
                model_size_b = planner.extract_model_size_from_name(model)
                if model_size_b:
                    min_pvc_gb = int(model_size_b * 1.5) + 5
                    if pvc_size < min_pvc_gb:
                        log_to_ui(f'⚠️ PVC size {pvc_size}Gi is too small for {model} (~{int(model_size_b)}B params = ~{int(model_size_b)}GB weights). Increasing to {min_pvc_gb}Gi.', 'warning')
                        pvc_size = min_pvc_gb
            except Exception:
                pass
        hf_token = data.get('hf_token')
        namespace = TARGET_NAMESPACE

        # Load saved config for fallbacks
        saved = {}
        try:
            with get_db() as conn:
                row = conn.execute('SELECT config_json FROM ui_session_state WHERE id = 1').fetchone()
                if row and row['config_json']:
                    saved = json.loads(row['config_json'])
        except Exception:
            pass

        if not model and saved.get('model'):
            model = saved['model']

        # Guard: without a model the download is silently skipped and every
        # vLLM pod crash-loops with LocalEntryNotFoundError (HF_HUB_OFFLINE=1
        # prevents the fallback download). Fail fast before any PVC work.
        if not model:
            log_to_ui('❌ Cannot set up storage: no model selected. '
                      'Choose a model on Step 1 before starting.', 'error')
            reset_optimization_state('No model selected')
            _emit_staging_failure(_mode_or_none(state.get('current_config') or {}), [], [],
                                  'No model selected — choose a model on Step 1 before starting.')
            return

        if not _validate_model_id(model):
            log_to_ui(f'❌ Cannot set up storage: unsafe model id {model!r} — expected org/name from the Hugging Face hub', 'error')
            reset_optimization_state('Unsafe model id')
            _emit_staging_failure(_mode_or_none(state.get('current_config') or {}), [], [],
                                  f'unsafe model id {model!r} — expected org/name from the Hugging Face hub')
            return

        # Per-node storage check BEFORE existing_pvc (per-node has its own download flow)
        per_node_storage = data.get('per_node_storage') or saved.get('per_node_storage', False)
        local_disk_path = data.get('local_disk_path') or saved.get('local_disk_path')

        # LoRA adapter staging — generated by the download jobs onto the same
        # PVC(s) the user's storage selection produced (per-node NFS or single
        # shared PVC), so every serving pod reads them from its own storage
        lora_gen = lora_template_args(data, saved)
        _draft = _pick_draft_model(saved, model)

        if local_disk_path and not per_node_storage:
            per_node_storage = True

        # Fallback to saved config if frontend didn't send existing_pvc.
        # The client tick governs: an explicit untick must not be resurrected
        # from the DB (a stale use_existing_pvc=true there used to re-select
        # the old PVC). Only when the client omits the tick does the DB decide.
        if not existing_pvc and not per_node_storage:
            try:
                _client_tick = data.get('use_existing_pvc')
                _tick_ok = _client_tick if _client_tick is not None else saved.get('use_existing_pvc', False)
                if _tick_ok and _existing_pvc_target(saved):
                    existing_pvc = _existing_pvc_target(saved)
                    log_to_ui(f'📦 Using saved PVC config: {existing_pvc}', 'info')
            except Exception:
                pass

        log_to_ui('📦 Setting up persistent model cache...', 'info')

        # Set optimization as running
        with state_lock:
            state['optimization_running'] = True
            save_state()

        # Update database to reflect optimization running
        try:
            with get_db() as conn:
                conn.execute('''
                    UPDATE ui_session_state
                    SET optimization_running = 1,
                        updated_at = ?
                    WHERE id = 1
                ''', (datetime.now().isoformat(),))
        except Exception as e:
            print(f"Warning: Failed to update optimization_running in database: {e}")

        socketio.emit('status_update', {'running': True})

        # Check if user specified an existing PVC — fail fast with WHY when it
        # isn't Bound instead of letting the download job sit Pending.
        if existing_pvc:
            if not _wait_for_pvc_bound(existing_pvc, namespace, timeout_s=10, poll_s=1):
                log_to_ui(f'❌ Existing PVC {existing_pvc} is missing or not Bound — fix it or pick another storage option in Step 2', 'error')
                reset_optimization_state('Existing PVC not Bound')
                _emit_staging_failure('existing', [existing_pvc], [],
                                      'existing PVC is missing or not Bound — fix it or pick another storage option in Step 2')
                return
            log_to_ui(f'✅ Using existing PVC: {existing_pvc} (Bound)', 'success')

            # Skip the download only for the exact model staged this session.
            # Unverified → (re)download into the PVC — HF snapshot_download
            # skips files already present, so this is cheap even for big models.
            _verified = _model_staging_verified(data, saved, model)
            if _verified:
                log_to_ui('✅ Model staged this session — skipping re-download', 'info')
                _ok_extras, _err_extras, _failed_extras = _ensure_staged_extras(
                    model, [existing_pvc], namespace, hf_token, lora_gen, _draft,
                    dest_desc=f'the existing PVC {existing_pvc}', mode='existing')
                if not _ok_extras:
                    _fe = _failed_extras or [existing_pvc]
                    _emit_staging_failure('existing', _fe, [_job_name(p) for p in _fe], _err_extras)
                    reset_optimization_state('Model staging failed')
                    return
            else:
                log_to_ui(f'📦 Ensuring model files on {existing_pvc} (already-present files are skipped)...', 'info')
                _ok, _failed_pvcs = _download_model_to_pvcs(model, [existing_pvc], namespace, hf_token, mode='existing', storage_setup=True, **lora_gen)
                if _ok and (_draft or lora_gen.get('lora_generate_adapters')):
                    _ok_extras, _err_extras, _failed_extras = _ensure_staged_extras(
                        model, [existing_pvc], namespace, hf_token, lora_gen, _draft,
                        dest_desc=f'the existing PVC {existing_pvc}', mode='existing')
                    if not _ok_extras:
                        _fe = _failed_extras or [existing_pvc]
                        _emit_staging_failure('existing', _fe, [_job_name(p) for p in _fe], _err_extras)
                        reset_optimization_state('Model staging failed')
                        return
                if not _ok:
                    _fp = _failed_pvcs or [existing_pvc]
                    _emit_staging_failure('existing', _fp, [_job_name(p) for p in _fp],
                                          'Model download failed — see console for the job logs (job names above)')
                    reset_optimization_state('Model staging failed')
                    return
            log_to_ui('✅ Model available on node caches', 'success')
            log_to_ui('', 'info')
            log_to_ui('🚀 Starting optimization...', 'info')

            if not _launch_or_fail(data, saved, model, hf_token):
                return
            emit('storage_setup_result', {
                'success': True,
                'pvc_name': existing_pvc,
                'pvc_size': 'existing',
                'storage_class': 'existing',
                'model': model,
                'existing': True,
                'job_name': '',
            })
            return

        if local_disk_path and per_node_storage:
            # Local disk (hostPath) — download directly to each GPU node's local NVMe
            log_to_ui(f'📦 Local disk storage: {local_disk_path}/model-cache on each GPU node', 'info')

            from core import TemplateManager
    
            # Ensure llm-d-modelserver SA and SCC exist (needed for privileged hostPath access)
            try:
                kubectl_setup = KubectlRunner(namespace=namespace)
                kubectl_setup.run(['create', 'sa', 'llm-d-modelserver', '-n', namespace], check=False)
                scc_name = f'llm-d-modelserver-scc-{namespace}'
                scc_yaml = json.dumps({
                    "apiVersion": "security.openshift.io/v1",
                    "kind": "SecurityContextConstraints",
                    "metadata": {"name": scc_name,
                                 "labels": {"component": "serveit-prereq",
                                            "serveit.io/workload-namespace": namespace}},
                    "allowHostDirVolumePlugin": True,
                    "allowPrivilegedContainer": True,
                    "allowedCapabilities": ["IPC_LOCK", "SYS_RAWIO", "SYS_RESOURCE"],
                    "fsGroup": {"type": "RunAsAny"},
                    "runAsUser": {"type": "RunAsAny"},
                    "seLinuxContext": {"type": "RunAsAny"},
                    "supplementalGroups": {"type": "RunAsAny"},
                    "users": [f"system:serviceaccount:{namespace}:llm-d-modelserver"],
                    "volumes": ["*"]
                })
                if os.environ.get('SERVEIT_PREPROVISIONED_NAMESPACE', '').lower() != 'true':
                    kubectl_setup.run(['apply', '-f', '-'], input_data=scc_yaml, check=False)
            except Exception:
                pass

            # Get GPU node names for per-node download jobs
            # Prefer user-selected nodes; fall back to all GPU nodes
            selected_nodes = data.get('selected_nodes') or saved.get('selected_nodes', [])
            gpu_nodes = []
            if selected_nodes:
                # Filter out cordoned nodes from user selection
                try:
                    kubectl_tmp = KubectlRunner(namespace=namespace)
                    r_tmp = kubectl_tmp.run([
                        'get', 'nodes',
                        '-o', 'jsonpath={range .items[*]}{.metadata.name}{"\\t"}{.spec.unschedulable}{"\\n"}{end}'
                    ], check=False)
                    cordoned = set()
                    if r_tmp.returncode == 0:
                        for line in r_tmp.stdout.strip().splitlines():
                            parts = line.strip().split('\t')
                            if len(parts) > 1 and parts[1].strip().lower() == 'true':
                                cordoned.add(parts[0].strip())
                except Exception:
                    cordoned = set()
                gpu_nodes = [n for n in selected_nodes if n and n not in cordoned]
                skipped = [n for n in selected_nodes if n in cordoned]
                if skipped:
                    log_to_ui(f'   ⚠️ Skipping {len(skipped)} cordoned node(s): {", ".join(skipped)}', 'warning')
                log_to_ui(f'   Using {len(gpu_nodes)} schedulable selected nodes', 'info')
            if not gpu_nodes:
                try:
                    kubectl = KubectlRunner(namespace=namespace)
                    r = kubectl.run([
                        'get', 'nodes', '-l', 'nvidia.com/gpu.present=true',
                        '-o', 'jsonpath={range .items[*]}{.metadata.name}{"\\t"}{.spec.unschedulable}{"\\n"}{end}'
                    ], check=False)
                    if r.returncode == 0:
                        for line in r.stdout.strip().splitlines():
                            parts = line.strip().split('\t')
                            name = parts[0].strip()
                            cordoned = parts[1].strip().lower() == 'true' if len(parts) > 1 else False
                            if name and not cordoned:
                                gpu_nodes.append(name)
                except Exception:
                    pass

            if not gpu_nodes:
                raise Exception('No GPU nodes found for local disk download')

            log_to_ui(f'   Found {len(gpu_nodes)} GPU nodes', 'info')

            # Create serveit-cache PVC for benchmark results (workload pod needs it)
            proc = KubectlRunner(namespace=namespace).run(
                ['get', 'pvc', 'serveit-cache'], check=False, timeout=10)
            if proc.returncode != 0:
                if not namespace or not str(namespace).strip():
                    log_to_ui('   ⚠️ Benchmark results PVC not created: namespace is empty — skipping stray PVC', 'warning')
                elif not storage_class or not str(storage_class).strip():
                    log_to_ui('   ⚠️ Benchmark results PVC not created: no storage class known — Stage will re-create it via the shared path', 'info')
                else:
                    _tm = TemplateManager()
                    _pvc_yaml = _tm.render_template(
                        'prereq/model-cache-pvc.yaml.j2',
                        pvc_name='serveit-cache', namespace=namespace,
                        test_id='serveit-cache', model_name=model,
                        storage_class=storage_class,
                        storage_size=50,
                        pvc_access_mode=_detect_pvc_access_mode(storage_class),
                    )
                    _rc = KubectlRunner(namespace=namespace).run(
                        ['apply', '-f', '-'], input_data=_pvc_yaml, check=False, timeout=30)
                    if _rc.returncode != 0:
                        log_to_ui(f'   ❌ Benchmark results PVC serveit-cache apply failed: {_rc.stderr.strip()[:150]}', 'error')
                    else:
                        log_to_ui('   ✅ Created serveit-cache PVC (benchmark results)', 'info')

            timestamp = datetime.now().strftime('%Y%m%d-%H%M%S')
            test_id = f'serveit-setup-{timestamp}'
            template_mgr = TemplateManager()

            # Determine if a draft model also needs downloading (e.g. DSpark)
            _draft_model = _pick_draft_model(saved, model)
            _models_to_download = [model] + ([_draft_model] if _draft_model else [])

            # Launch one download job per GPU node per model using hostPath
            download_job_names = []
            _draft_job_names = []
            for dl_model in _models_to_download:
                if dl_model != model:
                    log_to_ui(f'📥 Also downloading draft model: {dl_model}', 'info')
                for node in gpu_nodes:
                    short = node.split('.')[-1] if '.' in node else node[-5:]
                    mdl_suffix = 'draft' if dl_model != model else 'main'
                    jn = _bounded_name(f'serveit-download-{short}-{mdl_suffix}-{timestamp}')
                    job_yaml, secret_name, tok_err = _render_download_job(
                        template_mgr, namespace, test_id, dl_model, jn, hf_token,
                        local_disk_path=local_disk_path, target_node=node,
                        **(lora_gen if dl_model == model else {}))
                    if tok_err:
                        log_to_ui(f'   ❌ {tok_err}', 'error')
                        _fail_job_start(namespace, jn, download_job_names, 'local_disk', [],
                                        f'{tok_err} ({dl_model})',
                                        'Could not stage the HF token for the download job')
                        return
                    proc = KubectlRunner(namespace=namespace).run(
                        ['apply', '-f', '-'], input_data=job_yaml, check=False, timeout=30)
                    if proc.returncode == 0:
                        link_user_token_secret(namespace, jn, secret_name)
                        download_job_names.append(jn)
                        if dl_model != model:
                            _draft_job_names.append(jn)
                        if dl_model == model:
                            log_to_ui(f'   ✅ Download job started on {node}', 'info')
                    else:
                        delete_user_token_secret(namespace, secret_name)
                        log_to_ui(f'   ❌ Failed to start download on {node}: {proc.stderr[:100]}', 'error')
                        _fail_job_start(namespace, jn, download_job_names, 'local_disk', [],
                                        f'Job failed to start ({dl_model}): {proc.stderr[:150]}',
                                        'Download job failed to start')
                        return

            if download_job_names:
                log_to_ui(f'✅ {len(download_job_names)} parallel download jobs started (one per GPU node{" + draft model" if _draft_model else ""})', 'success')
                log_to_ui('⏳ Each node downloads the model independently to local NVMe...', 'info')

                emit('storage_setup_result', {
                    'success': True,
                    'pvc_name': f'{len(gpu_nodes)}x local-disk',
                    'pvc_size': 'local',
                    'storage_class': storage_class or 'hostpath',
                    'model': model,
                    'existing': False,
                    'per_node': True,
                    'local_disk_path': local_disk_path,
                    'job_name': download_job_names[0] if download_job_names else '',
                })

                # Exactly one streamer auto-starts the run — node 0's main job.
                # The other caches still stage, but their streamers must not
                # each launch (or kill/relaunch) the benchmark. Node 0 waits
                # for every sibling node job AND any draft job, so a multi-node
                # serving run never launches onto cold caches; sibling failures
                # surface as a WHY-carrying failure payload and abort the launch.
                main_jobs = [djn for djn in download_job_names if djn not in (_draft_job_names or [])]
                main0 = main_jobs[0] if main_jobs else None
                for djn in download_job_names:
                    if djn == main0:
                        siblings = [j for j in download_job_names if j != djn] + list(_draft_job_names or [])
                        spawn(stream_job_logs, djn, namespace, hf_token,
                              auto_start=True,
                              wait_for=siblings or None,
                              mode='local_disk', storage_setup=True, model=model)
                    else:
                        spawn(stream_job_logs, djn, namespace, hf_token,
                              auto_start=False, mode='local_disk', storage_setup=True, model=model)
                return
            else:
                reset_optimization_state('Model download failed to start')
                _emit_staging_failure('local_disk', [], [],
                                      'Model download could not start on any GPU node — see console for kubectl errors')
                return

        if per_node_storage:
            node_nfs_pvcs = data.get('node_nfs_pvcs') or saved.get('node_nfs_pvcs', [])

            if not node_nfs_pvcs:
                # No NFS per-node mapping — shared RWX storage (VAST, CephFS, Weka, etc.).
                # Fall through to the single shared PVC path below.
                log_to_ui(f'📦 Per-node storage was requested but no NFS per-node PVCs are configured — falling back to a single shared RWX PVC visible from all nodes (storage class: {storage_class})', 'info')
                per_node_storage = False

        # Compute the model-scoped staging flag once for all paths.
        _verified = _model_staging_verified(data, saved, model)
        if _verified:
            log_to_ui('✅ Model staged this session — skipping re-download', 'info')

        if per_node_storage:
            # NFS per-node path — only when node_nfs_pvcs is populated
            if _verified:
                node_nfs_pvcs = data.get('node_nfs_pvcs') or saved.get('node_nfs_pvcs', [])
                dest_pvcs = [e.get('pvc_name') for e in (node_nfs_pvcs or []) if e.get('pvc_name')]
                _ok_extras, _err_extras, _failed_extras = _ensure_staged_extras(
                    model, dest_pvcs, namespace, hf_token, lora_gen, _draft,
                    dest_desc='the node caches', mode='per_node')
                if not _ok_extras:
                    _fe = _failed_extras or dest_pvcs
                    _emit_staging_failure('per_node', _fe, [_job_name(p) for p in _fe], _err_extras)
                    reset_optimization_state('Model staging failed')
                    return
                if not _launch_or_fail(data, saved, model, hf_token):
                    return
                emit('storage_setup_result', {
                    'success': True,
                    'pvc_name': (node_nfs_pvcs[0].get('pvc_name') if node_nfs_pvcs else ''),
                    'pvc_display': f'{len(node_nfs_pvcs)}x per-node',
                    'pvc_size': str(pvc_size),
                    'storage_class': storage_class or next((e.get('sc_name') for e in (node_nfs_pvcs or [])
                                                             if isinstance(e, dict) and e.get('sc_name')), 'unknown'),
                    'model': model,
                    'existing': True,   # client: only 'existing' verified-skip paths skip the storage_download_complete wait
                    'job_name': '',
                })
                return
            log_to_ui(f'📦 Per-node NFS storage: downloading model to {len(node_nfs_pvcs)} nodes', 'info')

            # Create per-node NFS PVCs before launching download job
            from core.prereq_manager import PrereqManager
            from core import TemplateManager

            prereq_kubectl = KubectlRunner(namespace=namespace)
            if prereq_kubectl:
                pm = PrereqManager(namespace=namespace, kubectl_runner=prereq_kubectl)
                class _PvcCfg:
                    per_node_storage = True
                    node_nfs_pvcs = node_nfs_pvcs
                _pvc_cfg = _PvcCfg()
                _pvc_cfg.pvc_size = str(pvc_size) + 'Gi' if str(pvc_size).isdigit() else str(pvc_size)
                _pvc_cfg.storage_class = storage_class
                created_pvcs = pm._ensure_per_node_pvcs(_pvc_cfg, log_callback=lambda msg: log_to_ui(msg, 'info'))
                if created_pvcs:
                    node_nfs_pvcs = created_pvcs
                else:
                    # Refresh failed — abort instead of applying pods/jobs
                    # that reference PVC refs that don't exist.
                    _pending = [e.get('pvc_name') for e in (node_nfs_pvcs or [])
                                if isinstance(e, dict) and e.get('pvc_name')]
                    log_to_ui('❌ Per-node storage could not be provisioned — see console; '
                              'fix the per-node storage classes (Step 2) and try again', 'error')
                    _emit_staging_failure('per_node', _pending, [],
                                          'per-node cache PVCs could not be provisioned — fix the storage classes and try again')
                    reset_optimization_state('Per-node storage setup failed')
                    return

            # Create serveit-cache PVC for benchmark results (workload pod needs it)
            proc = KubectlRunner(namespace=namespace).run(
                ['get', 'pvc', 'serveit-cache'], check=False, timeout=10)
            if proc.returncode != 0:
                from core import TemplateManager as _TM
                _tm = _TM()
                _entry_sc = next((e.get('sc_name') for e in node_nfs_pvcs
                                  if isinstance(e, dict) and e.get('sc_name')), None)
                _sc = storage_class or _entry_sc
                _sc_ok = False
                if _sc:
                    _chk = KubectlRunner(namespace=namespace).run(
                        ['get', 'sc', _sc, '-o', 'name'], check=False, timeout=10)
                    _sc_ok = _chk.returncode == 0
                if _sc and not _sc_ok:
                    log_to_ui(f'   ❌ Benchmark results PVC not created: storage class {_sc} does not exist', 'error')
                elif _sc:
                    _pvc_yaml = _tm.render_template(
                        'prereq/model-cache-pvc.yaml.j2',
                        pvc_name='serveit-cache', namespace=namespace,
                        test_id='serveit-cache', model_name=model,
                        storage_class=_sc, storage_size=50,
                        pvc_access_mode=_detect_pvc_access_mode(_sc),
                    )
                    _rc = KubectlRunner(namespace=namespace).run(
                        ['apply', '-f', '-'], input_data=_pvc_yaml, check=False, timeout=30)
                    if _rc.returncode != 0:
                        log_to_ui(f'   ❌ Benchmark results PVC serveit-cache apply failed: {_rc.stderr.strip()[:150]}', 'error')
                    else:
                        log_to_ui('   ✅ Created serveit-cache PVC (benchmark results)', 'info')
                else:
                    log_to_ui('   ⚠️ Benchmark results PVC not created: no storage class known — Stage will re-create it via the shared path', 'info')

            timestamp = datetime.now().strftime('%Y%m%d-%H%M%S')
            test_id = f'serveit-setup-{timestamp}'

            template_mgr = TemplateManager()

            # Launch parallel download jobs — one per PVC, each downloads independently
            download_job_names = []
            download_job_pvcs = []
            for nfs in node_nfs_pvcs:
                jn = _bounded_name(f'serveit-download-{nfs["suffix"]}-{timestamp}')
                this_pvc = nfs.get('pvc_name')
                all_pvcs = (download_job_pvcs + [this_pvc]) if this_pvc else list(download_job_pvcs)
                job_yaml, secret_name, tok_err = _render_download_job(
                    template_mgr, namespace, test_id, model, jn, hf_token,
                    pvc_name=this_pvc, **lora_gen)
                if tok_err:
                    log_to_ui(f'   ❌ {tok_err}', 'error')
                    _fail_job_start(namespace, jn, download_job_names, 'per_node',
                                    all_pvcs, tok_err,
                                    'Could not stage the HF token for the download job')
                    return
                proc = KubectlRunner(namespace=namespace).run(
                    ['apply', '-f', '-'], input_data=job_yaml, check=False, timeout=30)
                if proc.returncode == 0:
                    link_user_token_secret(namespace, jn, secret_name)
                    download_job_names.append(jn)
                    download_job_pvcs.append(this_pvc)
                else:
                    delete_user_token_secret(namespace, secret_name)
                    log_to_ui(f'   ❌ Failed to start download on {nfs["suffix"]}: {proc.stderr[:100]}', 'error')
                    _fail_job_start(namespace, jn, download_job_names, 'per_node',
                                    all_pvcs,
                                    f'Download job failed to start: {proc.stderr[:150]}',
                                    'Download job failed to start')
                    return

            # Draft fan-out is staged asynchronously (mirrors the shared path):
            # blocking here would leave the already-created main jobs unstreamed
            # while they finish (TTL'd, then 'pod not found' when streamers
            # attach) and would stall storage_setup_result for the whole draft
            # download. Node 0's streamer waits on the draft jobs via wait_for
            # before auto-starting — the run never launches onto a missing draft.
            _draft_model = _pick_draft_model(saved, model)
            _draft_pvcs = [e.get('pvc_name') for e in node_nfs_pvcs if e.get('pvc_name')] if _draft_model else []
            _draft_job_names = [_job_name(_p) for _p in _draft_pvcs]
            if _draft_pvcs:
                log_to_ui(f'📥 Also staging speculative draft model on every node: {_draft_model}', 'info')

                def _stage_draft_async():
                    try:
                        _dok, _dfailed = _download_model_to_pvcs(_draft_model, _draft_pvcs, namespace, hf_token,
                                                                 mode='per_node', storage_setup=True)
                    except Exception as _e:
                        _emit_staging_failure('per_node', _draft_pvcs, [_job_name(p) for p in _draft_pvcs],
                                              f'Draft model {_draft_model} staging raised: {_e}')
                        reset_optimization_state('Draft model staging failed')
                        return
                    if not _dok:
                        _fp = _dfailed or _draft_pvcs
                        _emit_staging_failure('per_node', _fp, [_job_name(p) for p in _fp],
                                              f'Draft model {_draft_model} failed to stage — see console for the job logs')
                        reset_optimization_state('Draft model staging failed')

                spawn(_stage_draft_async)

            if download_job_names:

                _sc_display = storage_class or next((e.get('sc_name') for e in node_nfs_pvcs
                                                     if isinstance(e, dict) and e.get('sc_name')), 'unknown')
                emit('storage_setup_result', {
                    'success': True,
                    'pvc_name': (node_nfs_pvcs[0].get('pvc_name') if node_nfs_pvcs else ''),
                    'pvc_display': f'{len(node_nfs_pvcs)}x per-node',
                    'pvc_size': pvc_size,
                    'storage_class': _sc_display,
                    'model': model,
                    'existing': False,
                    'per_node': True,
                    'job_name': download_job_names[0],
                })

                # Exactly one streamer auto-starts the run — node 0's. The
                # other caches still stage, but their streamers must not each
                # launch (or kill/relaunch) the benchmark. Node 0 waits for
                # every sibling node job and for the draft jobs so a
                # multi-node serving run never launches onto cold caches or a
                # missing draft; sibling failures surface as a WHY-carrying
                # failure payload and abort the launch.
                for _idx, djn in enumerate(download_job_names):
                    _dest = [node_nfs_pvcs[_idx].get('pvc_name')] if _idx < len(node_nfs_pvcs) else []
                    if _idx == 0:
                        spawn(stream_job_logs, djn, namespace, hf_token,
                              auto_start=True,
                              wait_for=((download_job_names[1:] + _draft_job_names) or None),
                              mode='per_node', pvcs=_dest, storage_setup=True, model=model)
                    else:
                        spawn(stream_job_logs, djn, namespace, hf_token, auto_start=False,
                              mode='per_node', pvcs=_dest, storage_setup=True, model=model)
                return
            else:
                reset_optimization_state('Model download failed to start')
                _emit_staging_failure('per_node',
                                      [e.get('pvc_name') for e in (node_nfs_pvcs or []) if isinstance(e, dict)],
                                      [],
                                      'Model download could not start on any node — see console for kubectl errors')
                return

        # Create new PVC and download model
        pvc_name = saved.get('pvc_name') or 'serveit-cache'
        if _verified:
            if not _wait_for_pvc_bound(pvc_name, namespace, timeout_s=10, poll_s=1):
                log_to_ui(f'❌ PVC {pvc_name} is missing or not Bound — it cannot hold the model until Ready; fix it or pick other storage in Step 2', 'error')
                _emit_staging_failure('shared', [pvc_name], [],
                                      'shared cache PVC is missing or not Bound — fix storage and retry')
                reset_optimization_state('Shared PVC not Bound')
                return
            _ok_extras, _err_extras, _failed_extras = _ensure_staged_extras(
                model, [pvc_name], namespace, hf_token, lora_gen, _draft,
                dest_desc='the shared cache', mode='shared')
            if not _ok_extras:
                _fe = _failed_extras or [pvc_name]
                _emit_staging_failure('shared', _fe, [_job_name(p) for p in _fe], _err_extras)
                reset_optimization_state('Model staging failed')
                return
            if not _launch_or_fail(data, saved, model, hf_token):
                return
            emit('storage_setup_result', {
                'success': True,
                'pvc_name': pvc_name,
                'pvc_size': str(pvc_size),
                'storage_class': storage_class or 'unknown',
                'model': model,
                'existing': True,
                'job_name': '',
            })
            return
        timestamp = datetime.now().strftime('%Y%m%d-%H%M%S')
        job_name = f'serveit-model-download-{timestamp}'
        test_id = f'serveit-setup-{timestamp}'

        # Initialize TemplateManager
        template_mgr = TemplateManager()

        # Check if PVC already exists
        proc = KubectlRunner(namespace=namespace).run(
            ['get', 'pvc', pvc_name], check=False, timeout=10)
        pvc_exists = proc.returncode == 0

        if not pvc_exists:
            log_to_ui(f'📦 Creating PVC {pvc_name} ({pvc_size}Gi)...', 'info')

            # Access mode: RWO-only classes (TopoLVM/EBS/local-path/no-provisioner)
            # get RWO, everything else (NFS/CephFS) RWX — single source of truth.
            pvc_access_mode = _detect_pvc_access_mode(storage_class)

            # Render PVC template
            pvc_yaml = template_mgr.render_template(
                'prereq/model-cache-pvc.yaml.j2',
                pvc_name=pvc_name,
                namespace=namespace,
                test_id=test_id,
                model_name=model,
                storage_class=storage_class,
                storage_size=pvc_size,
                pvc_access_mode=pvc_access_mode,
            )

            proc = KubectlRunner(namespace=namespace).run(
                ['apply', '-f', '-'], input_data=pvc_yaml, check=False, timeout=30)

            if proc.returncode != 0:
                raise Exception(f"PVC creation failed: {proc.stderr[:200]}")

            if not _wait_for_pvc_bound(pvc_name, namespace, timeout_s=60, poll_s=3):
                raise Exception(f"PVC {pvc_name} did not become Bound within 60s — download jobs would sit Pending")
            log_to_ui(f'✅ PVC {pvc_name} created and Bound', 'success')
        else:
            if not _wait_for_pvc_bound(pvc_name, namespace, timeout_s=10, poll_s=1):
                log_to_ui(f'❌ PVC {pvc_name} exists but is not Bound — it cannot hold the model until Ready; fix it or pick other storage in Step 2', 'error')
                _emit_staging_failure('shared', [pvc_name], [],
                                      'shared cache PVC is not Bound — fix storage and retry')
                reset_optimization_state('Shared PVC not Bound')
                return
            log_to_ui(f'✅ PVC {pvc_name} already exists and is Bound (reusing)', 'success')

        # Determine if a draft model also needs downloading (e.g. DSpark)
        _draft_model = _pick_draft_model(saved, model)
        draft_job_name = None

        # Create model download job(s)
        log_to_ui(f'📥 Starting model download: {model}', 'info')
        all_download_jobs = [job_name]

        # Render job template (uses lightweight Red Hat UBI Python image by default)
        job_yaml, secret_name, tok_err = _render_download_job(
            template_mgr, namespace, test_id, model, job_name, hf_token,
            pvc_name=pvc_name, **lora_gen)
        if tok_err:
            log_to_ui(f'   ❌ {tok_err}', 'error')
            _fail_job_start(namespace, job_name, [], 'shared', [pvc_name],
                            tok_err,
                            'Could not stage the HF token for the download job')
            return

        proc = KubectlRunner(namespace=namespace).run(
            ['apply', '-f', '-'], input_data=job_yaml, check=False, timeout=30)
        if proc.returncode == 0:
            link_user_token_secret(namespace, job_name, secret_name)

        if proc.returncode != 0:
            delete_user_token_secret(namespace, secret_name)
            log_to_ui(f'   ❌ Failed to start model download job: {proc.stderr[:100]}', 'error')
            _fail_job_start(namespace, job_name, [], 'shared', [pvc_name],
                            f'Model download job failed to start: {proc.stderr[:150]}',
                            'Model download job failed to start')
            return

        log_to_ui(f'✅ Model download job {job_name} started', 'success')

        # Download draft model if DSpark (or other methods with separate draft)
        if _draft_model:
            draft_job_name = _bounded_name(f'{job_name}-draft')
            log_to_ui(f'📥 Also downloading draft model: {_draft_model}', 'info')
            draft_yaml, draft_secret_name, draft_tok_err = _render_download_job(
                template_mgr, namespace, test_id, _draft_model, draft_job_name, hf_token,
                pvc_name=pvc_name)
            if draft_tok_err:
                log_to_ui(f'   ❌ {draft_tok_err}', 'error')
                _fail_job_start(namespace, draft_job_name, all_download_jobs, 'shared', [pvc_name],
                                draft_tok_err,
                                'Could not stage the HF token for the draft download job')
                return
            dp = KubectlRunner(namespace=namespace).run(
                ['apply', '-f', '-'], input_data=draft_yaml, check=False, timeout=30)
            if dp.returncode == 0:
                link_user_token_secret(namespace, draft_job_name, draft_secret_name)
                all_download_jobs.append(draft_job_name)
                log_to_ui(f'✅ Draft model download job {draft_job_name} started', 'success')
            else:
                delete_user_token_secret(namespace, draft_secret_name)
                log_to_ui(f'❌ Draft model download failed: {dp.stderr[:100]}', 'error')
                _fail_job_start(namespace, draft_job_name, all_download_jobs, 'shared', [pvc_name],
                                f'Draft model download failed to start: {dp.stderr[:150]}',
                                'Draft model download failed to start')
                return

        log_to_ui('⏳ Streaming download progress...', 'info')

        emit('storage_setup_result', {
            'success': True,
            'pvc_name': pvc_name,
            'pvc_size': pvc_size,
            'storage_class': storage_class,
            'model': model,
            'job_name': job_name,
            'existing': False
        })

        # Start background task to stream job logs (target + draft if applicable).
        # The draft job must never auto-start the run — its job metadata names
        # the draft model, and whoever reaches Succeeded first would win the
        # greenlet slot and launch serving the draft with the main plan.
        # The main job auto-starts only after the draft has Succeeded.
        for _djn in all_download_jobs:
            spawn(stream_job_logs, _djn, namespace, hf_token,
                  auto_start=(_djn != draft_job_name),
                  wait_for=([draft_job_name] if _djn == job_name and draft_job_name else None),
                  mode='shared', pvcs=[pvc_name], storage_setup=True, model=model)

    except Exception as e:
        error_msg = f"Storage setup failed: {str(e)}"
        log_to_ui(f'❌ {error_msg}', 'error')
        logger.exception(error_msg)

        # Reset optimization state on error
        reset_optimization_state('Storage setup failed')
        _emit_staging_failure(_mode_or_none(state.get('current_config') or {}),
                              [pvc_name] if 'pvc_name' in locals() else [],
                              list(all_download_jobs) if 'all_download_jobs' in locals() else [],
                              str(e))

@socketio.on('reset_database')
def handle_reset_database(data):
    """Reset database and all settings."""
    if not _backup_socket_allowed('reset_database'):
        emit('reset_complete', {'success': False, 'error': 'authentication_required'})
        return
    try:
        log_to_ui('🔄 Resetting database...', 'warning')

        # Close all existing database connections
        conn = sqlite3.connect(DB_PATH)
        cursor = conn.cursor()

        # Delete all data from tables
        cursor.execute('DELETE FROM console_logs')
        cursor.execute('DELETE FROM test_configurations')
        cursor.execute('DELETE FROM optimization_runs')
        cursor.execute('DELETE FROM deployment_templates')
        cursor.execute('DELETE FROM ui_session_state')

        conn.commit()
        conn.close()

        # Clear state file
        if os.path.exists(STATE_FILE):
            os.remove(STATE_FILE)

        # Reset global variables
        with state_lock:
            state['optimization_running'] = False
            state['current_config'] = {}
            state['current_test_plan'] = None
            save_state()

        log_to_ui('✅ Database reset complete', 'success')
        emit('reset_complete', {'success': True})

    except Exception as e:
        error_msg = f"Reset failed: {str(e)}"
        log_to_ui(f'❌ {error_msg}', 'error')
        logger.exception(error_msg)
        emit('reset_complete', {'success': False, 'error': str(e)})

@app.route('/api/optuna_trials/<int:run_id>')
def get_optuna_trials(run_id):
    """Get Optuna trial history for a run."""
    try:
        step = request.args.get('step', 'step9_latency_bounded')
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()

        cursor.execute('''
            SELECT * FROM optuna_trials
            WHERE run_id = ? AND optimization_step = ?
            ORDER BY trial_number ASC
        ''', (run_id, step))
        trials = [dict(row) for row in cursor.fetchall()]

        cursor.execute('''
            SELECT * FROM optuna_studies
            WHERE run_id = ? AND optimization_step = ?
        ''', (run_id, step))
        study_row = cursor.fetchone()
        study = dict(study_row) if study_row else None

        conn.close()
        return jsonify({'trials': trials, 'study': study})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/latency_search/<int:run_id>')
def get_latency_search_trials(run_id):
    """Get latency binary search trials for a run — used for cost-of-latency charting."""
    try:
        arch_filter = request.args.get('architecture')
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()

        if arch_filter:
            cursor.execute('''
                SELECT * FROM latency_search_trials
                WHERE run_id = ? AND architecture = ?
                ORDER BY trial_number ASC
            ''', (run_id, arch_filter))
        else:
            cursor.execute('''
                SELECT * FROM latency_search_trials
                WHERE run_id = ?
                ORDER BY architecture, trial_number ASC
            ''', (run_id,))

        trials = [dict(row) for row in cursor.fetchall()]
        conn.close()

        # Group by architecture for charting
        by_arch = {}
        for t in trials:
            arch = t['architecture']
            by_arch.setdefault(arch, []).append(t)

        return jsonify({'trials': trials, 'by_architecture': by_arch})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@socketio.on('compress_database')
def handle_compress_database():
    """Compress the database file and emit progress events."""
    if not _backup_socket_allowed('compress_database'):
        emit('compression_error', {'error': 'authentication_required'})
        return
    try:
        import gzip as gzip_mod
        import sqlite3
        import tempfile

        if not os.path.exists(DB_PATH):
            emit('compression_error', {'error': 'Database file not found'})
            return

        compressed_path = '/tmp/serveit-optimizer.db.gz'

        # Export a scrubbed snapshot — never the raw live file. Mirrors
        # /api/backup/database: consistent backup + credential scrub.
        with tempfile.TemporaryDirectory(prefix='serveit-db-export-') as tmpdir:
            snapshot = os.path.join(tmpdir, 'serveit.db')
            with sqlite3.connect(f'file:{DB_PATH}?mode=ro', uri=True) as source:
                with sqlite3.connect(snapshot) as dest:
                    source.backup(dest)
                    from core.credential_scrub import scrub_config_snapshots
                    scrubbed = scrub_config_snapshots(dest)
                    if dest.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='mlflow_config'").fetchone():
                        dest.execute('PRAGMA secure_delete = ON')
                        dest.execute('UPDATE mlflow_config SET password = NULL')
                        scrubbed += 1
                    if scrubbed:
                        dest.commit()
                        dest.execute('VACUUM')

            total_size = os.path.getsize(snapshot)
            emit('compression_progress', {'percent': 0, 'status': 'Compressing...',
                 'original_size': total_size})

            chunk_size = 256 * 1024
            bytes_read = 0

            with open(snapshot, 'rb') as f_in, gzip_mod.open(compressed_path, 'wb', compresslevel=6) as f_out:
                while True:
                    chunk = f_in.read(chunk_size)
                    if not chunk:
                        break
                    f_out.write(chunk)
                    bytes_read += len(chunk)
                    percent = min(int((bytes_read / total_size) * 100), 99)
                    emit('compression_progress', {'percent': percent, 'status': 'Compressing...'})
                    socketio.sleep(0)

        compressed_size = os.path.getsize(compressed_path)
        ratio = ((total_size - compressed_size) / total_size) * 100

        emit('compression_progress', {'percent': 100, 'status': 'Done!'})
        emit('compression_complete', {
            'original_size': total_size,
            'compressed_size': compressed_size,
            'ratio': round(ratio, 1)
        })

    except Exception as e:
        logger.exception('compressing database failed')
        emit('compression_error', {'error': str(e)})

@app.route('/api/download_database')
def download_database():
    """Download the compressed database file."""
    try:
        from flask import send_file, after_this_request

        instance_name = os.environ.get('INSTANCE_NAME', 'serveit')
        download_filename = f'{instance_name}.db.gz'

        compressed_path = '/tmp/serveit-optimizer.db.gz'
        if os.path.exists(compressed_path):
            @after_this_request
            def cleanup(response):
                try:
                    os.remove(compressed_path)
                except Exception:
                    pass
                return response

            return send_file(
                compressed_path,
                mimetype='application/gzip',
                as_attachment=True,
                download_name=download_filename
            )

        if not os.path.exists(DB_PATH):
            return jsonify({'error': 'Database file not found'}), 404

        return send_file(
            DB_PATH,
            mimetype='application/x-sqlite3',
            as_attachment=True,
            download_name=f'{instance_name}.db'
        )
    except Exception as e:
        logger.exception('downloading database failed')
        return jsonify({'error': str(e)}), 500

@socketio.on('compress_raw_data')
def handle_compress_raw_data():
    """Compress test artifacts and results into a tar.gz archive."""
    if not _backup_socket_allowed('compress_raw_data'):
        emit('raw_compression_error', {'error': 'authentication_required'})
        return
    try:
        import tarfile

        artifacts_dir = '/mnt/storage/test-artifacts'
        results_dir = '/mnt/storage/results'
        compressed_path = '/tmp/serveit-raw-data.tar.gz'

        dirs_to_pack = []
        if os.path.isdir(artifacts_dir):
            dirs_to_pack.append(('test-artifacts', artifacts_dir))
        if os.path.isdir(results_dir):
            dirs_to_pack.append(('results', results_dir))

        if not dirs_to_pack:
            emit('raw_compression_error', {'error': 'No test data found'})
            return

        total_size = 0
        for _, d in dirs_to_pack:
            for root, _, files in os.walk(d):
                for f in files:
                    total_size += os.path.getsize(os.path.join(root, f))

        if total_size == 0:
            emit('raw_compression_error', {'error': 'No test data found'})
            return

        emit('raw_compression_progress', {'percent': 0, 'status': 'Compressing...',
             'original_size': total_size})

        bytes_written = 0
        with tarfile.open(compressed_path, 'w:gz', compresslevel=6) as tar:
            for arcname, d in dirs_to_pack:
                for root, _, files in os.walk(d):
                    for f in files:
                        fpath = os.path.join(root, f)
                        rel = os.path.relpath(fpath, os.path.dirname(d))
                        tar.add(fpath, arcname=rel)
                        bytes_written += os.path.getsize(fpath)
                        percent = min(int((bytes_written / total_size) * 100), 99)
                        emit('raw_compression_progress', {'percent': percent, 'status': 'Compressing...'})
                        socketio.sleep(0)

        compressed_size = os.path.getsize(compressed_path)
        ratio = ((total_size - compressed_size) / total_size) * 100

        emit('raw_compression_progress', {'percent': 100, 'status': 'Done!'})
        emit('raw_compression_complete', {
            'original_size': total_size,
            'compressed_size': compressed_size,
            'ratio': round(ratio, 1)
        })

    except Exception as e:
        logger.exception('compressing raw data failed')
        emit('raw_compression_error', {'error': str(e)})


@app.route('/api/download_raw_data')
def download_raw_data():
    """Download the compressed raw test data archive."""
    try:
        from flask import send_file, after_this_request

        instance_name = os.environ.get('INSTANCE_NAME', 'serveit')
        compressed_path = '/tmp/serveit-raw-data.tar.gz'

        if not os.path.exists(compressed_path):
            return jsonify({'error': 'Raw data archive not found. Compress first.'}), 404

        @after_this_request
        def cleanup(response):
            try:
                os.remove(compressed_path)
            except Exception:
                pass
            return response

        return send_file(
            compressed_path,
            mimetype='application/gzip',
            as_attachment=True,
            download_name=f'{instance_name}-raw-data.tar.gz'
        )
    except Exception as e:
        logger.exception('downloading raw data failed')
        return jsonify({'error': str(e)}), 500


@app.route('/api/upload-dataset', methods=['POST'])
def upload_dataset():
    """Upload a custom dataset file for benchmarking."""
    try:
        if (request.content_length or 0) > 256 * 1024 * 1024:
            return jsonify({'success': False, 'error': 'Dataset file exceeds 256MB'}), 413
        if 'file' not in request.files:
            return jsonify({'success': False, 'error': 'No file provided'}), 400
        f = request.files['file']
        if not f.filename:
            return jsonify({'success': False, 'error': 'Empty filename'}), 400
        allowed = {'.csv', '.json', '.jsonl', '.txt'}
        ext = os.path.splitext(f.filename)[1].lower()
        if ext not in allowed:
            return jsonify({'success': False, 'error': f'Unsupported file type: {ext}'}), 400
        dataset_dir = os.path.join(APP_PATH, 'data', 'datasets')
        os.makedirs(dataset_dir, exist_ok=True)
        safe_name = re.sub(r'[^A-Za-z0-9._-]', '_', os.path.basename(f.filename))
        dest = os.path.join(dataset_dir, safe_name)
        f.save(dest)
        return jsonify({'success': True, 'path': dest, 'filename': safe_name})
    except Exception as e:
        logger.exception('dataset upload failed')
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/upload_database', methods=['POST'])
def upload_database():
    """Import optimization runs and test results from an uploaded database file."""
    import tempfile
    try:
        if 'database' not in request.files:
            return jsonify({'success': False, 'error': 'No database file provided'}), 400
        if (request.content_length or 0) > 256 * 1024 * 1024:
            return jsonify({'success': False, 'error': 'Database file exceeds 256MB'}), 413

        file = request.files['database']
        if not file.filename:
            return jsonify({'success': False, 'error': 'Empty filename'}), 400

        with tempfile.NamedTemporaryFile(suffix='.db', delete=False) as tmp:
            tmp_path = tmp.name
            file.save(tmp_path)

        # Decompress .gz files
        if file.filename.endswith('.gz'):
            import gzip as gzip_mod
            decompressed_path = tmp_path + '.decompressed.db'
            try:
                decompressed = 0
                DECOMPRESSED_CAP = 1024 * 1024 * 1024  # 1 GiB — gzip-bomb guard
                with gzip_mod.open(tmp_path, 'rb') as gz_in, open(decompressed_path, 'wb') as db_out:
                    while True:
                        chunk = gz_in.read(256 * 1024)
                        if not chunk:
                            break
                        decompressed += len(chunk)
                        if decompressed > DECOMPRESSED_CAP:
                            raise ValueError('Decompressed database exceeds 1 GiB')
                        db_out.write(chunk)
                os.remove(tmp_path)
                tmp_path = decompressed_path
            except Exception as e:
                os.remove(tmp_path)
                if os.path.exists(decompressed_path):
                    os.remove(decompressed_path)
                return jsonify({'success': False, 'error': f'Failed to decompress .gz file: {e}'}), 400

        try:
            src_conn = sqlite3.connect(tmp_path)
            src_conn.row_factory = sqlite3.Row

            src_tables = [r[0] for r in src_conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()]
            if 'optimization_runs' not in src_tables or 'test_configurations' not in src_tables:
                src_conn.close()
                return jsonify({'success': False, 'error': 'Not a valid ServeIt Studio database (missing required tables)'}), 400

            has_history = 'test_configurations_history' in src_tables

            src_runs = src_conn.execute('SELECT * FROM optimization_runs ORDER BY id').fetchall()
            if not src_runs:
                src_conn.close()
                return jsonify({'success': False, 'error': 'Database contains no optimization runs'}), 400

            imported_runs = 0
            imported_tests = 0
            skipped_runs = 0

            source_label = os.path.splitext(file.filename)[0]

            with get_db() as dst_conn:
                dst_cols = [r[1] for r in dst_conn.execute('PRAGMA table_info(optimization_runs)').fetchall()]
                src_cols = [r['name'] for r in src_conn.execute('PRAGMA table_info(optimization_runs)').fetchall()]
                common_run_cols = [c for c in src_cols if c in dst_cols and c != 'id']

                dst_test_cols = [r[1] for r in dst_conn.execute('PRAGMA table_info(test_configurations)').fetchall()]
                src_test_cols = [r['name'] for r in src_conn.execute('PRAGMA table_info(test_configurations)').fetchall()]
                common_test_cols = [c for c in src_test_cols if c in dst_test_cols and c not in ('id', 'run_id')]

                # Column names from an uploaded database are interpolated into
                # INSERT statements below — reject anything that isn't a plain identifier.
                import re as _re
                _ident = _re.compile(r'^[A-Za-z_][A-Za-z0-9_]*$')
                if (any(not _ident.match(c) for c in common_run_cols)
                        or any(not _ident.match(c) for c in common_test_cols)):
                    src_conn.close()
                    return jsonify({'success': False, 'error': 'Unsafe column name in uploaded database'}), 400

                for src_run in src_runs:
                    src_run_dict = dict(src_run)
                    old_run_id = src_run_dict['id']

                    orig_name = src_run_dict.get('run_name', f'run-{old_run_id}')
                    new_name = f"[{source_label}] {orig_name}"

                    existing = dst_conn.execute(
                        'SELECT id FROM optimization_runs WHERE run_name = ?', (new_name,)
                    ).fetchone()
                    if existing:
                        skipped_runs += 1
                        continue

                    col_names = [c for c in common_run_cols if c != 'run_name']
                    placeholders = ', '.join(['?'] * (len(col_names) + 1))
                    col_str = 'run_name, ' + ', '.join(col_names)
                    values = [new_name] + [src_run_dict.get(c) for c in col_names]

                    cursor = dst_conn.execute(
                        f'INSERT INTO optimization_runs ({col_str}) VALUES ({placeholders})',
                        values
                    )
                    new_run_id = cursor.lastrowid
                    imported_runs += 1

                    src_tests = src_conn.execute(
                        'SELECT * FROM test_configurations WHERE run_id = ? ORDER BY id',
                        (old_run_id,)
                    ).fetchall()

                    for src_test in src_tests:
                        src_test_dict = dict(src_test)
                        test_col_str = 'run_id, ' + ', '.join(common_test_cols)
                        test_placeholders = ', '.join(['?'] * (len(common_test_cols) + 1))
                        test_values = [new_run_id] + [src_test_dict.get(c) for c in common_test_cols]

                        dst_conn.execute(
                            f'INSERT INTO test_configurations ({test_col_str}) VALUES ({test_placeholders})',
                            test_values
                        )
                        imported_tests += 1

                    if has_history:
                        _ident = _re.compile(r'^[A-Za-z_][A-Za-z0-9_]*$')

                        def _quote_ident(name: str) -> str:
                            if not _ident.match(name):
                                raise ValueError(f'unsafe column name in history table: {name!r}')
                            return f'"{name}"'

                        # Ensure the destination history table exists with the
                        # live schema so migrated history rows land intact.
                        dst_conn.execute(
                            """
                            CREATE TABLE IF NOT EXISTS test_configurations_history AS
                            SELECT datetime('now') AS archived_at, * FROM test_configurations WHERE 0
                            """
                        )
                        history_dst_cols = [r[1] for r in dst_conn.execute(
                            'PRAGMA table_info(test_configurations_history)').fetchall()]
                        for col in dst_conn.execute('PRAGMA table_info(test_configurations)').fetchall():
                            if col[1] not in history_dst_cols:
                                declared = col[2] if col[2] else 'TEXT'
                                dst_conn.execute(
                                    f'ALTER TABLE test_configurations_history ADD COLUMN {_quote_ident(col[1])} {declared}'
                                )
                        history_src_cols = [r['name'] for r in src_conn.execute(
                            'PRAGMA table_info(test_configurations_history)').fetchall()]
                        history_dst_cols = [r[1] for r in dst_conn.execute(
                            'PRAGMA table_info(test_configurations_history)').fetchall()]
                        common_hist_cols = [c for c in history_src_cols
                                            if c in history_dst_cols and c not in ('id', 'run_id')]
                        src_history = src_conn.execute(
                            'SELECT * FROM test_configurations_history WHERE run_id = ? ORDER BY id',
                            (old_run_id,)
                        ).fetchall()
                        for src_hist in src_history:
                            src_hist_dict = dict(src_hist)
                            hist_values = [new_run_id] + [src_hist_dict.get(c) for c in common_hist_cols]
                            hist_col_str = ', '.join(_quote_ident(c) for c in ['run_id', *common_hist_cols])
                            hist_placeholders = ', '.join(['?'] * (len(common_hist_cols) + 1))
                            dst_conn.execute(
                                f'INSERT INTO test_configurations_history ({hist_col_str}) VALUES ({hist_placeholders})',
                                hist_values
                            )

            src_conn.close()
            return jsonify({
                'success': True,
                'imported_runs': imported_runs,
                'imported_tests': imported_tests,
                'skipped_runs': skipped_runs,
                'source': file.filename,
            })

        finally:
            os.unlink(tmp_path)

    except Exception as e:
        logger.exception('uploading database failed')
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/run/<int:run_id>/config/<config_name>/manifest/<manifest_type>')
def download_manifest(run_id, config_name, manifest_type):
    """Download a rendered LWS YAML manifest for a specific test configuration.

    Args:
        run_id: Optimization run ID
        config_name: Test config name (e.g. step7-pd-p2d6-ptp4-dtp2)
        manifest_type: Manifest key (e.g. lws, service, prefill, decode, prefill-service, decode-service)
    """
    try:
        import json
        from flask import Response

        with get_db() as conn:
            row = conn.execute(
                'SELECT manifests_yaml FROM test_configurations WHERE run_id = ? AND config_name = ?',
                (run_id, config_name)
            ).fetchone()

        if not row or not row['manifests_yaml']:
            return jsonify({'error': 'No manifests found for this configuration'}), 404

        manifests = json.loads(row['manifests_yaml'])

        if manifest_type not in manifests:
            return jsonify({
                'error': f'Manifest type "{manifest_type}" not found',
                'available': list(manifests.keys())
            }), 404

        yaml_content = manifests[manifest_type]
        from web.app_context import safe_download_filename
        filename = safe_download_filename(f"{config_name}-{manifest_type}.yaml", 'manifest.yaml')

        return Response(
            yaml_content,
            mimetype='application/x-yaml',
            headers={'Content-Disposition': f'attachment; filename="{filename}"'}
        )

    except Exception as e:
        print(f"ERROR downloading manifest: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/run/<int:run_id>/config/<config_name>/profile/<path:profile_name>')
def download_profile(run_id, config_name, profile_name):
    """Download a raw pprof profile file for a specific test configuration.

    Args:
        run_id: Optimization run ID
        config_name: Test config name (test_id)
        profile_name: Profile file key (e.g. "gaie-aggregated-epp-xxxx-cpu.prof")
    """
    try:
        import json
        import base64
        from flask import Response

        with get_db() as conn:
            row = conn.execute(
                'SELECT profiles_blob FROM test_configurations WHERE run_id = ? AND config_name = ?',
                (run_id, config_name)
            ).fetchone()

        if not row or not row['profiles_blob']:
            return jsonify({'error': 'No profiles found for this configuration'}), 404

        profiles = json.loads(row['profiles_blob'])

        if profile_name not in profiles:
            return jsonify({
                'error': f'Profile "{profile_name}" not found',
                'available': list(profiles.keys())
            }), 404

        data = base64.b64decode(profiles[profile_name])
        from web.app_context import safe_download_filename
        filename = safe_download_filename(f"{config_name}-{profile_name}", 'profile.bin')

        return Response(
            data,
            mimetype='application/octet-stream',
            headers={'Content-Disposition': f'attachment; filename="{filename}"'}
        )

    except Exception as e:
        print(f"ERROR downloading profile: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/run/<int:run_id>/config/<config_name>/manifests')
def get_manifest_list(run_id, config_name):
    """List available manifests for a test configuration."""
    try:
        import json

        with get_db() as conn:
            row = conn.execute(
                'SELECT manifests_yaml FROM test_configurations WHERE run_id = ? AND config_name = ?',
                (run_id, config_name)
            ).fetchone()

        if not row or not row['manifests_yaml']:
            return jsonify({'available': []})

        manifests = json.loads(row['manifests_yaml'])
        return jsonify({'available': list(manifests.keys())})

    except Exception as e:
        return jsonify({'error': str(e)}), 500


# --- Application Entry Point ---
