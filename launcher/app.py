"""ServeIt Studio Launcher — multi-user control plane."""

import logging
import os
import json
from datetime import timedelta
from functools import wraps
from flask import Flask, render_template, jsonify, request, Response, session

logger = logging.getLogger(__name__)

# Dry-run sanitization helper — mirrors web/routes_api sanitization
def _sanitize_dry_run_report(report: dict) -> dict:
    if not isinstance(report, dict):
        return report
    sanitized = dict(report)
    hw = sanitized.get('hardware')
    if isinstance(hw, dict):
        allowed_hw_keys = {'total_gpus', 'gpu_node_count', 'gpu_memory_per_gpu_mb', 'gpu_model', 'has_rdma', 'gpus_available'}
        sanitized['hardware'] = {k: v for k, v in hw.items() if k in allowed_hw_keys}
        for leak in list(sanitized['hardware'].keys()):
            if any(x in leak.lower() for x in ('node', 'ip', 'address', 'hostname', 'host')) and leak not in allowed_hw_keys:
                sanitized['hardware'].pop(leak, None)
    blockers = sanitized.get('blockers')
    if isinstance(blockers, list):
        for b in blockers:
            ev = b.get('evidence') if isinstance(b, dict) else None
            if isinstance(ev, dict):
                for leak in list(ev.keys()):
                    if any(x in leak.lower() for x in ('node', 'ip', 'address', 'hostname')):
                        ev[leak] = '[redacted]'
    return sanitized

# Kubeconfig allowlist for session users (launcher-managed only)
def _is_allowed_kubeconfig_path(path: str) -> bool:
    if not isinstance(path, str) or not path:
        return False
    if '\n' in path or '\r' in path or 'apiVersion' in path or path.lstrip().startswith('{'):
        return False
    if not os.path.isabs(path):
        return False
    normalized = os.path.normpath(path)
    if '..' in normalized.split(os.sep):
        return False
    allowlist_raw = os.environ.get('KUBECONFIG_ALLOWLIST', '')
    allowed_prefixes = [p.strip() for p in allowlist_raw.split(',') if p.strip()] if allowlist_raw else []
    kubeconfig_env = os.environ.get('KUBECONFIG', '')
    if kubeconfig_env:
        allowed_prefixes.append(kubeconfig_env)
        allowed_prefixes.append(os.path.dirname(kubeconfig_env) + '/')
    default_prefixes = ['/tmp/', '/var/run/', '/mnt/storage/', os.path.expanduser('~/.kube/')]
    allowed_prefixes.extend(default_prefixes)
    for prefix in allowed_prefixes:
        if not prefix:
            continue
        pref_n = os.path.normpath(prefix)
        if normalized == pref_n or normalized.startswith(pref_n.rstrip('/') + '/') or normalized.startswith(prefix):
            return True
    logger.warning("kubeconfig path not allowlisted: %s (allowed prefixes: %s)", path, allowed_prefixes)
    return False

from launcher.database import init_db, get_db
from launcher.auth import register_auth_routes, get_user_id, get_username, is_admin, create_user, reset_password, credential_lifetime
from launcher import instance_manager
from core.security_audit import audit
from core.session_lifetime import UserSessionInterface, parse_lifetime, set_session_lifetime, UNLIMITED


def admin_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not is_admin():
            return jsonify({'error': 'Admin access required'}), 403
        return f(*args, **kwargs)
    return decorated


def create_app():
    app = Flask(__name__, template_folder='templates', static_folder='static')
    app.session_interface = UserSessionInterface()

    key_file = os.path.join(os.environ.get('HOME_STORAGE_DIR', '/mnt/storage'), '.launcher_secret')
    if os.path.exists(key_file):
        os.chmod(key_file, 0o600)
        app.config['SECRET_KEY'] = open(key_file).read().strip()
    else:
        key = os.urandom(32).hex()
        os.makedirs(os.path.dirname(key_file), exist_ok=True)
        with open(key_file, 'w') as f:
            f.write(key)
        os.chmod(key_file, 0o600)
        app.config['SECRET_KEY'] = key

    app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(hours=24)
    app.config['SESSION_COOKIE_HTTPONLY'] = True
    app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
    from core.http_security import init_http_security
    init_http_security(app)

    register_auth_routes(app)

    @app.get('/healthz')
    def healthz():
        return jsonify({'ok': True})

    namespace = os.environ.get('TARGET_NAMESPACE', 'serveit')
    image = os.environ.get('INFTUNE_IMAGE', 'quay.io/bbenshab/serveit-studio:server')

    @app.route('/mcp', methods=['GET', 'POST', 'DELETE'])
    def proxy_mcp():
        import requests
        try:
            response = requests.request(request.method,
                f"http://127.0.0.1:{int(os.environ.get('SERVEIT_MCP_PORT', '8765'))}/mcp",
                data=request.get_data(), headers={k: v for k, v in request.headers.items()
                    if k.lower() in ('authorization', 'content-type', 'accept', 'mcp-protocol-version', 'mcp-session-id')},
                timeout=150, allow_redirects=False)
            headers = {k: v for k, v in response.headers.items()
                       if k.lower() in ('content-type', 'mcp-session-id', 'mcp-protocol-version', 'www-authenticate')}
            return Response(response.content, status=response.status_code, headers=headers)
        except requests.RequestException:
            return jsonify({'error': 'MCP service unavailable'}), 503

    # ── Dashboard ──

    @app.route('/')
    def dashboard():
        clusters = instance_manager.list_clusters(get_user_id())
        return render_template('dashboard.html',
                               username=get_username(),
                               is_admin=is_admin(),
                               clusters=clusters)

    # ── User API (admin only) ──

    @app.route('/api/users', methods=['GET'])
    @admin_required
    def api_list_users():
        return jsonify(instance_manager.list_users())

    @app.route('/api/users', methods=['POST'])
    @admin_required
    def api_create_user():
        data = request.get_json() or {}
        username = data.get('username', '').strip()
        password = data.get('password', '')
        if not username or len(username) < 3:
            return jsonify({'error': 'Username must be at least 3 characters'}), 400
        if not isinstance(password, str) or len(password) < 12:
            return jsonify({'error': 'Password must be at least 12 characters'}), 400
        try:
            create_user(username, password)
            audit('launcher.user_create', actor=get_username(), target_username=username)
            return jsonify({'ok': True, 'username': username})
        except Exception as e:
            if 'UNIQUE' in str(e):
                return jsonify({'error': f'User "{username}" already exists'}), 409
            return jsonify({'error': str(e)}), 500

    @app.route('/api/users/<int:user_id>', methods=['DELETE'])
    @admin_required
    def api_delete_user(user_id):
        if user_id == get_user_id():
            return jsonify({'error': 'Cannot delete yourself'}), 400
        success = instance_manager.delete_user(user_id, namespace=namespace)
        audit('launcher.user_delete', actor=get_username(), target_user_id=user_id,
              outcome='success' if success else 'denied')
        if success:
            return jsonify({'ok': True})
        return jsonify({'error': 'User not found or is admin'}), 404

    @app.route('/api/users/<int:user_id>/reset-password', methods=['POST'])
    @admin_required
    def api_reset_password(user_id):
        data = request.get_json() or {}
        password = data.get('password', '')
        if not isinstance(password, str) or len(password) < 12:
            return jsonify({'error': 'Password must be at least 12 characters'}), 400
        reset_password(user_id, password)
        audit('launcher.password_reset', actor=get_username(), target_user_id=user_id)
        return jsonify({'ok': True})

    # ── Cluster API ──

    @app.route('/api/clusters', methods=['GET'])
    def api_list_clusters():
        uid = request.args.get('user_id', type=int)
        if uid and is_admin():
            clusters = instance_manager.list_clusters(uid)
        else:
            clusters = instance_manager.list_clusters(get_user_id())
        return jsonify([{key: value for key, value in cluster.items()
                         if key not in ('scan_data', 'kubeconfig_secret', 'scan_kubeconfig_secret')}
                        for cluster in clusters])

    @app.get('/api/session/status')
    def api_session_status():
        return jsonify({'ok': True})

    @app.get('/api/status-refresh-settings')
    def api_status_refresh_settings():
        with get_db() as conn:
            rows = conn.execute("SELECT key, value FROM settings WHERE key IN ('status_refresh_enabled', 'status_refresh_sec')").fetchall()
        return jsonify({row['key']: row['value'] for row in rows})

    @app.route('/api/clusters', methods=['POST'])
    def api_create_cluster():
        data = request.get_json() or {}
        name = data.get('name', '').strip()
        icon = data.get('icon', '🖥️').strip()
        if not name:
            return jsonify({'error': 'Cluster name is required'}), 400

        kubeconfig_data = data.get('kubeconfig')
        remote = data.get('remote', bool(kubeconfig_data))
        login = data.get('login')
        storage_class = data.get('storage_class') or (os.environ.get('STORAGE_CLASS') if not remote else None)
        proxy = data.get('proxy') or None
        api_server_ip = data.get('api_server_ip') or None
        description = data.get('description') or None

        try:
            if not remote and not kubeconfig_data and not login and not is_admin():
                return jsonify({'error': 'Only administrators can register a local cluster'}), 403
            if remote and not kubeconfig_data and not login:
                return jsonify({'error': 'Remote clusters require a kubeconfig or OpenShift login'}), 400
            if kubeconfig_data and login:
                return jsonify({'error': 'Choose either kubeconfig or OpenShift login'}), 400
            if login:
                if not isinstance(login, dict) or not remote:
                    return jsonify({'error': 'Invalid remote login configuration'}), 400
                kubeconfig_data = instance_manager._password_login_kubeconfig(
                    login.get('server'), login.get('username'), login.get('password'),
                    ca_certificate=login.get('ca_certificate') or None,
                    proxy=proxy, insecure_tls=login.get('insecure_tls') is True)
            result = instance_manager.create_cluster(
                get_user_id(), name, icon,
                namespace=namespace,
                kubeconfig_data=kubeconfig_data,
                storage_class=storage_class,
                proxy=proxy,
                api_server_ip=api_server_ip,
                description=description,
                workload_namespace=data.get('workload_namespace') or None,
                allow_insecure_rewrite=not login or login.get('insecure_tls') is True,
                target_server=login.get('server') if login else None)
            audit('launcher.cluster_create', actor=get_username(), cluster_id=result.get('id'))
            return jsonify(result)
        except instance_manager.PermissionCheckError as e:
            return jsonify({'error': str(e), 'permission_check': e.report}), 403
        except instance_manager.NamespaceSelectionRequired as e:
            return jsonify({'error': str(e), 'namespace_discovery': e.discovery}), 400
        except ValueError as e:
            return jsonify({'error': str(e)}), 400
        except Exception as e:
            if 'UNIQUE' in str(e):
                return jsonify({'error': f'Cluster "{name}" already exists'}), 409
            return jsonify({'error': str(e)}), 500

    @app.route('/api/clusters/discover-namespaces', methods=['POST'])
    def api_discover_namespaces():
        from launcher.cluster_permissions import discover_workload_namespaces
        data = request.get_json(silent=True) or {}
        login, config, proxy = data.get('login'), data.get('kubeconfig'), data.get('proxy') or None
        try:
            if bool(login) == bool(config):
                raise ValueError('Choose either kubeconfig or OpenShift login')
            if login:
                if not isinstance(login, dict):
                    raise ValueError('Invalid remote login configuration')
                config = instance_manager._password_login_kubeconfig(
                    login.get('server'), login.get('username'), login.get('password'),
                    ca_certificate=login.get('ca_certificate') or None, proxy=proxy,
                    insecure_tls=login.get('insecure_tls') is True)
            _, config = instance_manager._validate_kubeconfig(
                config, proxy=proxy, api_server_ip=data.get('api_server_ip') or None,
                target_server=login.get('server') if login else None)
            return jsonify(discover_workload_namespaces(config, proxy))
        except ValueError as e:
            return jsonify({'error': str(e)}), 400
        except Exception as e:
            return jsonify({'error': str(e)}), 500

    @app.route('/api/clusters/<int:cluster_id>', methods=['DELETE'])
    def api_delete_cluster(cluster_id):
        user_id = get_user_id()
        success = instance_manager.delete_cluster(cluster_id, user_id, is_admin=is_admin(), namespace=namespace)
        audit('launcher.cluster_delete', actor=get_username(), cluster_id=cluster_id,
              outcome='success' if success else 'denied')
        if success:
            return jsonify({'ok': True})
        return jsonify({'error': 'Cluster not found'}), 404

    @app.route('/api/clusters/<int:cluster_id>', methods=['PUT'])
    def api_update_cluster(cluster_id):
        data = request.get_json() or {}
        success = instance_manager.update_cluster(
            cluster_id, get_user_id(),
            name=data.get('name'), icon=data.get('icon'),
            description=data.get('description'))
        if success:
            return jsonify({'ok': True})
        return jsonify({'error': 'Cluster not found'}), 404

    @app.route('/api/clusters/<int:cluster_id>/scan', methods=['GET'])
    def api_get_cluster_scan(cluster_id):
        """Get cached cluster scan results, or a live YAML document with ?format=yaml."""
        with get_db() as conn:
            row = conn.execute(
                'SELECT scan_data FROM clusters WHERE id = ? AND owner_id = ?',
                (cluster_id, get_user_id())
            ).fetchone()
        if not row:
            return jsonify({'error': 'Cluster not found'}), 404
        if request.args.get('format') == 'yaml':
            from launcher.cluster_scanner import scan_full_resources
            from core.cluster_scan_yaml import cluster_scan_yaml
            with get_db() as conn:
                cluster_row = conn.execute(
                    'SELECT * FROM clusters WHERE id = ? AND owner_id = ?',
                    (cluster_id, get_user_id())
                ).fetchone()
            if not cluster_row:
                return jsonify({'error': 'Cluster not found'}), 404
            cluster = dict(cluster_row)
            resources, envelope, error = scan_full_resources(cluster, namespace)
            if error:
                return jsonify({'error': f'Scan failed: {error}'}), 502
            yaml_doc = cluster_scan_yaml(
                resources, envelope=envelope,
                target={'cluster': cluster.get('name'), 'namespace': namespace},
                namespace=namespace)
            return Response(yaml_doc, mimetype='application/yaml')
        if row['scan_data']:
            return jsonify(json.loads(row['scan_data']))
        return jsonify({'not_scanned': True})

    # ── Recipe-request (external callers) ───────────────────────────────
    _apply_jobs = {}
    _apply_jobs_lock = __import__('threading').Lock()

    def _recipe_runs_db_path():
        return os.environ.get('RECIPE_DB_PATH', '/mnt/storage/recipe-runs.db')

    def _apply_worker(prepared, kubeconfig_path, cluster_id, request_id):
        from datetime import datetime, timezone

        from core.recipe_executor import run_prepared
        status = 'failed'
        error = None
        try:
            result = run_prepared(prepared,
                                  log=lambda message: logger_job(cluster_id, request_id, message))
            status = result.get('status', 'failed')
            error = result.get('error')
        except Exception as exc:
            logger.exception('apply-recipe worker crashed for %s', request_id)
            from core.database_manager import DatabaseManager
            try:
                db = DatabaseManager(db_path=_recipe_runs_db_path())
                with db.get_connection() as conn:
                    conn.execute('UPDATE optimization_runs SET status=?, completed_at=?, notes=? WHERE id=?',
                                 ('failed', datetime.now(timezone.utc).isoformat(),
                                  f'Failed: {exc}'[:1000], prepared['run_id']))
            except Exception:
                logger.exception('apply-recipe worker could not mark run failed')
            error = str(exc)[:1000]
        finally:
            try:
                os.unlink(kubeconfig_path)
            except OSError:
                pass
            with _apply_jobs_lock:
                job = _apply_jobs.get((cluster_id, request_id))
                if job is not None:
                    job['status'] = status
                    job['error'] = error
                    job['finished_at'] = datetime.now(timezone.utc).isoformat()

    def logger_job(cluster_id, request_id, message):
        with _apply_jobs_lock:
            job = _apply_jobs.get((cluster_id, request_id))
            if job is not None:
                lines = list(job.get('log') or [])
                lines.append(str(message))
                job['log'] = lines[-50:]
        logger.info('apply-recipe %s: %s', request_id, message)

    @app.route('/api/clusters/<int:cluster_id>/apply-recipe', methods=['POST'])
    def api_apply_recipe(cluster_id):
        """Apply a serveit.recipe-request document to a target cluster.

        Body: the YAML or JSON recipe request. ?dry_run=1 forces report-only.
        Real runs return 202 with a run_id; poll
        GET /api/clusters/<id>/apply-recipe/<request_id>.
        """
        import threading

        from launcher.cluster_scanner import resolve_kubeconfig
        from core.recipe_request import load_request, RequestError
        from core.recipe_executor import prepare_recipe_request
        from datetime import datetime, timezone

        body = request.get_data(as_text=True) or ''
        if len(body) > 512 * 1024:
            return jsonify({'error': 'request document exceeds 512KB'}), 413
        with get_db() as conn:
            cluster = conn.execute(
                'SELECT * FROM clusters WHERE id = ? AND owner_id = ?',
                (cluster_id, get_user_id())
            ).fetchone()
        if not cluster:
            return jsonify({'error': 'Cluster not found'}), 404
        try:
            recipe = load_request(body)
        except RequestError as exc:
            return jsonify({'error': str(exc), 'code': exc.code}), 400
        if request.args.get('dry_run') == '1':
            recipe.run['dry_run'] = True

        namespace = recipe.namespace
        # The target cluster comes from the URL; if the document also pins one,
        # it must agree or the request is ambiguous and refused.
        body_cluster = recipe.target.get('cluster')
        if body_cluster is not None:
            try:
                pinned = int(body_cluster) if str(body_cluster).isdigit() else None
            except ValueError:
                pinned = None
            if str(body_cluster) != str(cluster_id) and (pinned is None or pinned != cluster_id):
                return jsonify({'error': 'target.cluster in the document does not match the '
                                          'cluster in the URL path'}), 400
        kubeconfig_path = None
        try:
            kubeconfig_path = resolve_kubeconfig(dict(cluster), namespace)
        except RuntimeError as exc:
            return jsonify({'error': str(exc)}), 400

        # Fail fast on insufficient permissions before anything is deployed.
        # (Read-only scan surfaces don't need this gate.)
        from launcher.cluster_permissions import require_cluster_permissions, PermissionCheckError
        if not recipe.dry_run and str(cluster['target_cluster']) not in ('', 'local', 'None'):
            try:
                with open(kubeconfig_path) as handle:
                    require_cluster_permissions(handle.read(),
                                                workload_namespace=namespace,
                                                proxy=cluster['proxy'])
            except PermissionCheckError as exc:
                os.unlink(kubeconfig_path)
                return jsonify({'error': str(exc), 'permission_check': exc.report}), 403
            except Exception as exc:
                os.unlink(kubeconfig_path)
                return jsonify({'error': f'permission check failed: {exc}'}), 403

        # If request carried a kubeconfig path (should not happen — launcher resolves via cluster), enforce allowlist
        _req_kube = recipe.target.get('kubeconfig')
        if _req_kube:
            if not _is_allowed_kubeconfig_path(_req_kube):
                if kubeconfig_path:
                    try:
                        os.unlink(kubeconfig_path)
                    except Exception:
                        pass
                logger.warning("launcher recipe kubeconfig path rejected (not allowlisted): %s", _req_kube)
                return jsonify({'error': 'target.kubeconfig path not allowlisted'}), 403

        if recipe.dry_run:
            from core.recipe_executor import _dry_run_report
            try:
                report = _dry_run_report(recipe, kubeconfig_path)
                report = _sanitize_dry_run_report(report)
            finally:
                if kubeconfig_path:
                    os.unlink(kubeconfig_path)
            return jsonify(report)

        prepared = prepare_recipe_request(recipe, db_path=_recipe_runs_db_path(),
                                          kubeconfig=kubeconfig_path,
                                          log=lambda message: logger_job(cluster_id, recipe.request_id, message))
        if prepared.get('status') != 'prepared':
            if kubeconfig_path:
                os.unlink(kubeconfig_path)
            if prepared.get('status') == 'blocked':
                return jsonify(prepared), 409
            return jsonify(prepared), 502
        # Tag run with cluster ownership for later binding checks (status/measurements)
        try:
            from core.database_manager import DatabaseManager
            _db = DatabaseManager(db_path=_recipe_runs_db_path())
            with _db.get_connection() as _conn:
                _row = _conn.execute("SELECT notes FROM optimization_runs WHERE id=?", (prepared['run_id'],)).fetchone()
                if _row:
                    _notes = _row[0] or ""
                    if f"cluster:{cluster_id}" not in _notes:
                        _conn.execute("UPDATE optimization_runs SET notes=? WHERE id=?", (_notes + f" cluster:{cluster_id}", prepared['run_id']))
        except Exception:
            logger.warning("failed to tag run %s with cluster %s", prepared.get('run_id'), cluster_id)

        with _apply_jobs_lock:
            _apply_jobs[(cluster_id, recipe.request_id)] = {
                'run_id': prepared['run_id'],
                'status': 'running',
                'mode': prepared['mode'],
                'objective': prepared['objective'],
                'started_at': datetime.now(timezone.utc).isoformat(),
                'log': [],
            }
            while len(_apply_jobs) > 100:
                _apply_jobs.pop(next(iter(_apply_jobs)))

        worker = threading.Thread(
            target=_apply_worker,
            args=(prepared, kubeconfig_path, cluster_id, recipe.request_id),
            daemon=True,
        )
        worker.start()
        return jsonify({
            'run_id': prepared['run_id'],
            'run_name': prepared['run_name'],
            'request_id': recipe.request_id,
            'status': 'running',
            'poll': f'/api/clusters/{cluster_id}/apply-recipe/{recipe.request_id}',
        }), 202

    @app.route('/api/clusters/<int:cluster_id>/apply-recipe/<request_id>', methods=['GET'])
    def api_apply_recipe_status(cluster_id, request_id):
        with get_db() as conn:
            cluster = conn.execute(
                'SELECT id FROM clusters WHERE id = ? AND owner_id = ?',
                (cluster_id, get_user_id())).fetchone()
        if not cluster:
            return jsonify({'error': 'Cluster not found'}), 404
        with _apply_jobs_lock:
            job = dict(_apply_jobs.get((cluster_id, request_id)) or {})
        if not job:
            # Fall back to the database (e.g. after a launcher restart).
            from core.database_manager import DatabaseManager
            try:
                db = DatabaseManager(db_path=_recipe_runs_db_path())
                with db.get_connection() as conn:
                    row = conn.execute(
                        "SELECT id, status, notes FROM optimization_runs WHERE notes LIKE ? ORDER BY id DESC LIMIT 1",
                        (f'Recipe request {request_id}%',)).fetchone()
                if row:
                    _notes = row['notes'] or ''
                    # Bind to owned cluster: if run is tagged with a cluster, enforce match
                    if 'cluster:' in _notes and f'cluster:{cluster_id}' not in _notes:
                        job = {}
                    else:
                        job = {'run_id': row['id'], 'status': row['status'] or 'unknown',
                               'error': (_notes[:1000] if (row['status'] == 'failed') else None)}
            except Exception as e:
                logger.warning("apply-recipe status DB fallback failed for %s: %s", request_id, e)
                job = {}
        if not job:
            return jsonify({'error': 'unknown request_id'}), 404
        return jsonify({'request_id': request_id, **job})

    @app.route('/api/clusters/<int:cluster_id>/apply-recipe/<int:run_id>/measurements', methods=['GET'])
    def api_apply_recipe_measurements(cluster_id, run_id):
        with get_db() as conn:
            cluster = conn.execute(
                'SELECT id FROM clusters WHERE id = ? AND owner_id = ?',
                (cluster_id, get_user_id())).fetchone()
        if not cluster:
            return jsonify({'error': 'Cluster not found'}), 404
        from core.database_manager import DatabaseManager
        from core.measurement_exporter import export_run
        db = DatabaseManager(db_path=_recipe_runs_db_path())
        with db.get_connection() as conn:
            # Verify run ownership: tagged cluster must match requesting cluster
            _row = conn.execute("SELECT notes FROM optimization_runs WHERE id=?", (run_id,)).fetchone()
            if _row:
                _notes = _row[0] or ''
                if 'cluster:' in _notes and f'cluster:{cluster_id}' not in _notes:
                    return jsonify({'error': 'run not found'}), 404
            bundle = export_run(conn, run_id,
                                include_simulated=request.args.get('include_simulated') == 'true')
        if bundle is None:
            return jsonify({'error': 'run not found'}), 404
        return jsonify(bundle)

    @app.route('/api/clusters/<int:cluster_id>/reconnect', methods=['POST'])
    def api_reconnect_cluster(cluster_id):
        try:
            report = instance_manager.reconnect_cluster(cluster_id, get_user_id(), namespace, request.get_json() or {})
            audit('launcher.cluster_reconnect', actor=get_username(), cluster_id=cluster_id)
            return jsonify({'ok': True, 'permission_check': report})
        except instance_manager.PermissionCheckError as e:
            return jsonify({'error': str(e), 'permission_check': e.report}), 403
        except ValueError as e:
            return jsonify({'error': str(e)}), 400
        except Exception as e:
            return jsonify({'error': str(e)}), 500

    @app.route('/api/clusters/<int:cluster_id>/scan', methods=['POST'])
    def api_scan_cluster(cluster_id):
        """Scan cluster resources and save to DB. Accepts {"format": "yaml"} for the full YAML document."""
        from launcher.cluster_scanner import scan_cluster_resources, scan_full_resources
        from core.cluster_scan_yaml import cluster_scan_yaml
        from datetime import datetime
        want_yaml = ((request.get_json(silent=True) or {}).get('format') == 'yaml'
                     or request.args.get('format') == 'yaml')
        with get_db() as conn:
            cluster = conn.execute(
                'SELECT * FROM clusters WHERE id = ? AND owner_id = ?',
                (cluster_id, get_user_id())
            ).fetchone()
        if not cluster:
            return jsonify({'error': 'Cluster not found'}), 404
        try:
            cluster = dict(cluster)
            if want_yaml:
                resources, envelope, error = scan_full_resources(cluster, namespace)
                if error:
                    return jsonify({'error': f'Scan failed: {error}'}), 502
                scan_data = {
                    'nodes': [{'name': n.name, 'gpus': n.gpus, 'gpu_model': n.gpu_model,
                               'gpu_memory_gb': round(n.gpu_memory_mb / 1024, 1) if n.gpu_memory_mb else 0,
                               'cpu_cores': n.cpu_cores, 'memory_gb': n.memory_gb,
                               'has_rdma': n.has_rdma, 'status': n.status}
                              for n in resources.nodes],
                    'summary': {
                        **{k: envelope.get(k) for k in ('gpus_in_use', 'gpus_available') if k in envelope},
                        'total_gpus': resources.total_gpus,
                        'gpu_node_count': resources.gpu_node_count,
                        'node_count': resources.node_count,
                        'gpu_model': resources.gpu_model,
                        'gpu_vendor': resources.gpu_vendor,
                        'gpu_memory_per_gpu_mb': resources.gpu_memory_per_gpu_mb,
                        'total_cpu_cores': resources.total_cpu_cores,
                        'total_memory_gb': resources.total_memory_gb,
                        'has_rdma': resources.has_rdma,
                        'cloud_provider': resources.cloud_provider.value if resources.cloud_provider else 'unknown',
                        'cpu_model': resources.cpu_model,
                    },
                }
                if envelope.get('infra_warnings'):
                    scan_data['infra_warnings'] = envelope['infra_warnings']
                if envelope.get('infra_versions'):
                    scan_data['infra_versions'] = envelope['infra_versions']
                if envelope.get('gpu_warning'):
                    scan_data['summary']['gpu_warning'] = envelope['gpu_warning']
                with get_db() as conn:
                    conn.execute(
                        'UPDATE clusters SET scan_data = ?, scanned_at = ? WHERE id = ?',
                        (json.dumps(scan_data), datetime.now().isoformat(), cluster_id)
                    )
                yaml_doc = cluster_scan_yaml(
                    resources, envelope=envelope,
                    target={'cluster': cluster.get('name'), 'namespace': namespace},
                    namespace=namespace)
                return Response(yaml_doc, mimetype='application/yaml')
            result = scan_cluster_resources(cluster, namespace)
            with get_db() as conn:
                conn.execute(
                    'UPDATE clusters SET scan_data = ?, scanned_at = ? WHERE id = ?',
                    (json.dumps(result), datetime.now().isoformat(), cluster_id)
                )
            return jsonify(result)
        except Exception as e:
            return jsonify({'error': str(e)}), 500

    # ── Instance API ──

    @app.route('/api/instances', methods=['GET'])
    def api_list_instances():
        cluster_id = request.args.get('cluster_id', type=int)
        uid = request.args.get('user_id', type=int)
        nocache = request.args.get('nocache')
        owner = uid if (uid and is_admin()) else get_user_id()
        force_refresh = bool(nocache)
        if force_refresh and not is_admin():
            now = __import__('time').time()
            user_id = get_user_id()
            with _force_refresh_lock:
                if now - _force_refresh_last.get(user_id, 0) < 60:
                    return jsonify({'error': 'Refresh requested too frequently', 'retry_after': 60}), 429
                _force_refresh_last[user_id] = now
        return jsonify(instance_manager.list_instances(owner, cluster_id=cluster_id, force_refresh=force_refresh))

    def _authorized_instance(instance_id, owner_only=False):
        with get_db() as conn:
            row = conn.execute('''SELECT i.* FROM instances i
                WHERE i.id = ? AND (i.owner_id = ? OR (? = 0 AND EXISTS
                  (SELECT 1 FROM instance_access a WHERE a.instance_id = i.id AND a.user_id = ?)))''',
                (instance_id, get_user_id(), int(owner_only), get_user_id())).fetchone()
        return dict(row) if row else None

    @app.route('/instances/<int:instance_id>/', defaults={'path': ''}, methods=['GET','POST','PUT','PATCH','DELETE'])
    @app.route('/instances/<int:instance_id>/<path:path>', methods=['GET','POST','PUT','PATCH','DELETE'])
    def proxy_instance(instance_id, path):
        from core.mcp_credentials import verify_mcp_credential, api_allowed
        from launcher.instance_proxy import request_instance
        import requests
        upstream_path = '/' + path
        auth = request.authorization
        bearer = auth.token if auth and auth.type.lower() == 'bearer' else None
        if bearer:
            with get_db() as conn:
                row = conn.execute('SELECT * FROM instances WHERE id=? AND hosted_on=?', (instance_id,'target')).fetchone()
            instance = dict(row) if row else None
            key = instance_manager._instance_token(instance, 'mcp') if instance else ''
            scope = verify_mcp_credential(key, bearer)
            if not scope or not (upstream_path == '/mcp' or api_allowed(scope, request.method, upstream_path)):
                return jsonify({'error':'invalid_or_insufficient_credential'}), 403
            user = 'api'
        else:
            instance = _authorized_instance(instance_id)
            if not instance or instance.get('hosted_on') != 'target':
                return jsonify({'error':'Instance not found'}), 404
            user = get_username()
        if path.startswith('socket.io'):
            from urllib.parse import parse_qs
            params = parse_qs(request.query_string.decode('ascii', 'ignore'))
            if params.get('transport', ['polling']) != ['polling'] or 'j' in params:
                return jsonify({'error':'unsupported_socket_transport'}), 400
        token = instance_manager._instance_token(instance)
        if not token:
            return jsonify({'error':'Instance credential unavailable'}), 503
        max_body = 256 * 1024 * 1024
        if request.content_length is not None and request.content_length > max_body:
            return jsonify({'error':'request_too_large'}), 413
        body = request.stream.read(max_body + 1)
        if len(body) > max_body:
            return jsonify({'error':'request_too_large'}), 413
        headers = {k:v for k,v in request.headers.items() if k.lower() in
                   ('accept','content-type','mcp-protocol-version','mcp-session-id','authorization')}
        try:
            response = request_instance(instance, request.method, upstream_path, headers=headers,
                                        data=body, query=request.query_string.decode('ascii'),
                                        proxy_user=user)
            result_headers = [(k,v) for k,v in response.headers.items() if k.lower() in
                              ('content-type','content-disposition','mcp-session-id','mcp-protocol-version',
                               'www-authenticate','cache-control','x-md5')]
            return Response(response.content, status=response.status_code, headers=result_headers)
        except (requests.RequestException, RuntimeError, ValueError, KeyError, StopIteration):
            return jsonify({'error':'Instance unavailable'}), 503

    @app.route('/api/instances/<int:instance_id>/handoff', methods=['POST'])
    def api_instance_handoff(instance_id):
        from core.token_handoff import issue_handoff
        instance = _authorized_instance(instance_id)
        if not instance:
            return jsonify({'error': 'Instance not found'}), 404
        token = instance_manager._instance_token(instance)
        if not token:
            return jsonify({'error': 'Instance credential unavailable'}), 503
        import secrets
        import hashlib
        import time
        session_token = secrets.token_urlsafe(32)
        lifetime = credential_lifetime(get_user_id())
        expires_at = int(time.time()) + lifetime if lifetime is not None else None
        stored_expiry = min(expires_at, 9223372036854775807) if expires_at is not None else 9223372036854775807
        with get_db() as conn:
            conn.execute('DELETE FROM instance_sessions WHERE expires_at < strftime("%s", "now")')
            conn.execute('INSERT INTO instance_sessions (token_hash, user_id, instance_id, expires_at) VALUES (?, ?, ?, ?)',
                         (hashlib.sha256(session_token.encode()).hexdigest(), get_user_id(), instance_id, stored_expiry))
        audit('launcher.instance_handoff', actor=get_username(), instance_id=instance_id)
        enabled = bool(os.environ.get('SERVEIT_LAUNCHER_SESSION_URL'))
        return jsonify({'handoff': issue_handoff(token, get_user_id() if enabled else None,
                                                  session_token if enabled else None, expires_at), 'expires_in': 60})

    @app.route('/internal/instance-session/validate', methods=['POST'])
    def validate_instance_session():
        import hashlib
        import hmac
        data = request.get_json(silent=True) or {}
        instance_id, user_id, session_token = data.get('instance_id'), data.get('user_id'), data.get('session_token')
        if not isinstance(instance_id, int) or not isinstance(user_id, int) or not isinstance(session_token, str) or len(session_token) > 128:
            return jsonify({'error': 'invalid_session'}), 401
        with get_db() as conn:
            row = conn.execute('''SELECT i.* FROM instances i JOIN users u ON u.id = ?
                JOIN instance_sessions s ON s.instance_id = i.id AND s.user_id = u.id
                WHERE i.id = ? AND s.token_hash = ? AND s.expires_at > strftime('%s', 'now')
                AND (i.owner_id = u.id OR EXISTS (SELECT 1 FROM instance_access a WHERE a.instance_id = i.id AND a.user_id = u.id))''',
                (user_id, instance_id, hashlib.sha256(session_token.encode()).hexdigest())).fetchone()
        auth = request.authorization
        expected = instance_manager._instance_token(dict(row)) if row else ''
        if not expected or not auth or auth.type.lower() != 'bearer' or not auth.token or not hmac.compare_digest(auth.token, expected):
            return jsonify({'error': 'invalid_session'}), 401
        return jsonify({'ok': True})

    @app.route('/api/instances/<int:instance_id>/api-key', methods=['POST'])
    def api_instance_api_key(instance_id):
        instance = _authorized_instance(instance_id, owner_only=True)
        if not instance:
            return jsonify({'error': 'Instance not found'}), 404
        key = instance_manager._instance_token(instance, 'mcp')
        if not key:
            return jsonify({'error': 'Instance credential unavailable'}), 503
        from core.mcp_credentials import issue_mcp_credential
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            return jsonify({'error': 'Invalid MCP credential parameters'}), 400
        scope = data.get('scope', 'jobs')
        try:
            ttl = parse_lifetime(data['ttl_seconds']) if 'ttl_seconds' in data else credential_lifetime(get_user_id())
            token = issue_mcp_credential(key, scope, ttl)
        except ValueError as exc:
            return jsonify({'error': str(exc)}), 400
        audit('launcher.instance_api_key', actor=get_username(), instance_id=instance_id, scope=scope, ttl_seconds=ttl)
        return jsonify({'api_key': token, 'scope': scope, 'expires_in': ttl})

    def _forward_benchmark_job(instance_id, path):
        """Forward to an authorized instance over its management-cluster Service."""
        import requests
        instance = _authorized_instance(instance_id)
        if not instance:
            return jsonify({'error': 'Instance not found'}), 404
        key = instance_manager._instance_token(instance, 'mcp')
        if not key:
            return jsonify({'error': 'Instance credential unavailable'}), 503
        from core.mcp_credentials import issue_mcp_credential
        token = issue_mcp_credential(key, 'benchmark')
        if request.content_length is not None and request.content_length > 1024 * 1024:
            return jsonify({'error': 'Job document exceeds 1 MiB'}), 413
        body = request.stream.read(1024 * 1024 + 1) if request.method in ('POST', 'DELETE') else None
        if body is not None and len(body) > 1024 * 1024:
            return jsonify({'error': 'Job document exceeds 1 MiB'}), 413
        service = instance['service_name']
        instance_namespace = instance['namespace']
        if not all(__import__('re').fullmatch(r'[a-z0-9](?:[-a-z0-9]*[a-z0-9])?', x or '') for x in (service, instance_namespace)):
            return jsonify({'error': 'Invalid instance service configuration'}), 503
        url = f'http://{service}.{instance_namespace}.svc.cluster.local:5000' + path
        try:
            if instance.get('hosted_on') == 'target':
                from launcher.instance_proxy import request_instance
                response = request_instance(instance, request.method, path, data=body,
                    headers={'Authorization':'Bearer '+token, 'Content-Type':'application/json'},
                    proxy_user=get_username(), timeout=30)
            else:
                with requests.Session() as client:
                    client.trust_env = False
                    response = client.request(request.method, url, data=body,
                        headers={'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'},
                        timeout=30, allow_redirects=False)
            if 'application/json' not in response.headers.get('Content-Type', ''):
                return jsonify({'error': 'Instance returned an invalid response'}), 502
            if request.method != 'GET' and response.status_code < 400:
                audit('launcher.benchmark_job_forwarded', actor=get_username(),
                      instance_id=instance_id, method=request.method, operation=path)
            return Response(response.content, status=response.status_code, content_type='application/json')
        except (requests.RequestException, RuntimeError, ValueError, KeyError, StopIteration):
            return jsonify({'error': 'Instance unavailable'}), 503

    @app.route('/api/instances/<int:instance_id>/benchmark-jobs/validate', methods=['POST'])
    def api_validate_instance_benchmark_job(instance_id):
        return _forward_benchmark_job(instance_id, '/api/benchmark-jobs/validate')

    @app.route('/api/instances/<int:instance_id>/benchmark-jobs', methods=['POST'])
    def api_prepare_instance_benchmark_job(instance_id):
        return _forward_benchmark_job(instance_id, '/api/benchmark-jobs')

    @app.route('/api/instances/<int:instance_id>/benchmark-jobs/<request_id>', methods=['GET', 'DELETE'])
    def api_get_instance_benchmark_job(instance_id, request_id):
        from urllib.parse import quote
        return _forward_benchmark_job(instance_id, '/api/benchmark-jobs/' + quote(request_id, safe=''))

    @app.route('/api/instances/<int:instance_id>/benchmark-jobs/<request_id>/start', methods=['POST'])
    def api_start_instance_benchmark_job(instance_id, request_id):
        from urllib.parse import quote
        return _forward_benchmark_job(instance_id, '/api/benchmark-jobs/' + quote(request_id, safe='') + '/start')

    @app.route('/api/instances/<int:instance_id>/benchmark-jobs/<request_id>/measurements', methods=['GET'])
    def benchmark_job_measurements(instance_id, request_id):
        from urllib.parse import quote
        return _forward_benchmark_job(instance_id, '/api/benchmark-jobs/' + quote(request_id, safe='') + '/measurements')

    @app.route('/api/instances', methods=['POST'])
    def api_create_instance():
        data = request.get_json() or {}
        raw_name = data.get('name', '')
        if not isinstance(raw_name, str) or len(raw_name) > 100:
            return jsonify({'error': 'Invalid instance name'}), 400
        name = raw_name.strip()
        if '/' in name or '\\' in name or '..' in name:
            return jsonify({'error': 'Invalid instance name'}), 400
        # Never allow path-like or absolute names; backups write under BACKUP_ROOT.
        if not __import__('re').fullmatch(r'[A-Za-z0-9._-]{1,100}', name):
            return jsonify({'error': 'Instance name may contain letters, digits, dots, hyphens and underscores only'}), 400
        cluster_id = data.get('cluster_id')
        if not name:
            return jsonify({'error': 'Name is required'}), 400
        if not cluster_id:
            return jsonify({'error': 'Cluster is required'}), 400
        try:
            cluster_id = int(cluster_id)
        except (TypeError, ValueError):
            return jsonify({'error': 'Invalid cluster ID'}), 400
        preset_gpus = data.get('preset_gpus')
        preset_nodes = data.get('preset_nodes')
        storage_size = data.get('storage_size')
        storage_class = data.get('storage_class')
        if preset_gpus is not None and (type(preset_gpus) is not int or not 1 <= preset_gpus <= 1024):
            return jsonify({'error': 'GPU limit must be between 1 and 1024'}), 400
        if storage_size is not None and (type(storage_size) is not int or not 1 <= storage_size <= 500):
            return jsonify({'error': 'Storage size must be between 1 and 500 GiB'}), 400
        _node_re = __import__('re').compile(r'^[a-z0-9](?:[-a-z0-9]*[a-z0-9])?$')
        if preset_nodes is not None and (not isinstance(preset_nodes, list) or len(preset_nodes) > 100
                or any(not isinstance(node, str) or not node or len(node) > 63 or not _node_re.fullmatch(node) for node in preset_nodes)):
            return jsonify({'error': 'Invalid node selection'}), 400
        if storage_class is not None and (not isinstance(storage_class, str) or len(storage_class) > 253
                or not __import__('re').fullmatch(r'[a-z0-9](?:[-a-z0-9.]*[a-z0-9])?', storage_class)):
            return jsonify({'error': 'Invalid storage class'}), 400

        with get_db() as conn:
            owned = conn.execute('SELECT * FROM clusters WHERE id = ? AND owner_id = ?',
                                 (cluster_id, get_user_id())).fetchone()
        if not owned:
            return jsonify({'error': 'Cluster not found or not owned by you'}), 404
        selected_namespace = data.get('workload_namespace') or owned['workload_namespace'] or instance_manager.default_workload_namespace(get_username(), name)
        if not isinstance(selected_namespace, str) or not selected_namespace:
            return jsonify({'error': 'Select a dedicated workload namespace before creating an instance'}), 400
        if owned['workload_namespace'] and selected_namespace != owned['workload_namespace']:
            return jsonify({'error': 'Instance namespace must match the cluster dedicated namespace'}), 400
        import re
        if len(selected_namespace) > 63 or not re.fullmatch(r'[a-z0-9](?:[-a-z0-9]*[a-z0-9])?', selected_namespace):
            return jsonify({'error': 'Invalid workload namespace'}), 400
        if not owned['kubeconfig_secret']:
            return jsonify({'error': 'A dedicated workload namespace requires remote cluster credentials'}), 400
        with get_db() as conn:
            occupied = conn.execute('''SELECT i.id FROM instances i JOIN clusters c ON c.id = i.cluster_id
                                       WHERE c.target_cluster = ? AND i.workload_namespace = ?''',
                                    (owned['target_cluster'], selected_namespace)).fetchone()
        if occupied:
            return jsonify({'error': 'The dedicated workload namespace is already assigned to an instance'}), 409
        try:
            prepared = instance_manager.prepare_instance_namespace(get_user_id(), cluster_id, namespace, selected_namespace)
        except instance_manager.PermissionCheckError as e:
            return jsonify({'error': str(e), 'permission_check': e.report}), 403
        except (ValueError, PermissionError) as e:
            return jsonify({'error': str(e)}), 400
        except RuntimeError as e:
            return jsonify({'error': str(e)}), 503

        with get_db() as conn:
            existing = conn.execute(
                'SELECT id FROM instances WHERE owner_id = ? AND display_name = ? AND cluster_id = ?',
                (get_user_id(), name, cluster_id)
            ).fetchone()
            if existing:
                return jsonify({'error': f'You already have an instance named "{name}" on this cluster.'}), 409

        with get_db() as conn:
            user_row = conn.execute('SELECT password_hash FROM users WHERE id = ?', (get_user_id(),)).fetchone()
        pwd_hash = user_row['password_hash'] if user_row else None

        import threading

        owner_id = get_user_id()
        username = get_username()

        def _create():
            try:
                instance_manager.create_instance(
                    owner_id=owner_id,
                    username=username,
                    name=name,
                    cluster_id=int(cluster_id),
                    namespace=namespace,
                    image=image,
                    password_hash=pwd_hash,
                    preset_gpus=int(preset_gpus) if preset_gpus else None,
                    preset_nodes=preset_nodes if preset_nodes else None,
                    storage_size=int(storage_size) if storage_size else None,
                    storage_class_override=storage_class,
                    workload_namespace=selected_namespace,
                    prepared=prepared,
                )
            except Exception as e:
                print(f"Instance creation failed: {e}")
                with get_db() as conn:
                    conn.execute("UPDATE instances SET status = 'error', creation_error = ? WHERE display_name = ? AND owner_id = ? AND cluster_id = ?",
                                 (str(e)[:1000], name, owner_id, cluster_id))
                instance_manager._invalidate_user_instances_cache(owner_id)
            # Rescan cluster after instance creation to update GPU availability
            _rescan_cluster(int(cluster_id))

        threading.Thread(target=_create, daemon=True).start()
        return jsonify({'ok': True, 'status': 'creating', 'name': name})

    @app.route('/api/storage_classes', methods=['GET'])
    def api_storage_classes():
        # Storage class listing is cluster-sensitive — require auth unless bypass explicitly allowed
        # The global before_request handles AUTH_DISABLED; this ensures direct access is not silent open.
        import subprocess
        try:
            cmd = 'oc' if os.path.exists('/usr/local/bin/oc') else 'kubectl'
            r = subprocess.run([cmd, 'get', 'sc', '-o', 'json'],
                               capture_output=True, text=True, timeout=15)
            if r.returncode != 0:
                return jsonify([])
            import json as _json
            data = _json.loads(r.stdout)
            classes = []
            excluded_names = ('rbd', 'snapshot', 'rgw', 'noobaa', 's3', 'cos')
            excluded_provisioners = ('rbd', 'no-provisioner', '/obc', '/bucket')
            for item in data.get('items', []):
                sc_name = item['metadata']['name']
                provisioner = item.get('provisioner', '')
                if any(x in sc_name.lower() for x in excluded_names):
                    continue
                if any(x in provisioner.lower() for x in excluded_provisioners):
                    continue
                is_default = item['metadata'].get('annotations', {}).get(
                    'storageclass.kubernetes.io/is-default-class', 'false') == 'true'
                classes.append({'name': sc_name, 'provisioner': provisioner, 'is_default': is_default})
            classes.sort(key=lambda x: (not x['is_default'], x['name']))
            return jsonify(classes)
        except Exception:
            return jsonify([])

    @app.route('/api/clusters/<int:cluster_id>/storage_classes', methods=['GET'])
    def api_cluster_storage_classes(cluster_id):
        with get_db() as conn:
            row = conn.execute('SELECT * FROM clusters WHERE id = ? AND owner_id = ?',
                               (cluster_id, get_user_id())).fetchone()
        if not row:
            return jsonify({'error': 'Cluster not found'}), 404
        cluster = dict(row)
        try:
            if cluster.get('target_cluster') == 'local':
                result = instance_manager._kubectl(['get', 'storageclasses', '-o', 'json'])
            else:
                config = instance_manager._cluster_config(cluster, namespace)
                result = instance_manager._remote_kubectl(config, ['get', 'storageclasses', '-o', 'json'], cluster.get('proxy'))
            if result.returncode:
                return jsonify({'error': 'Unable to list storage classes'}), 503
            items = json.loads(result.stdout).get('items', [])
            classes = [{'name': item['metadata']['name'], 'provisioner': item.get('provisioner', ''),
                        'is_default': item['metadata'].get('annotations', {}).get('storageclass.kubernetes.io/is-default-class') == 'true'}
                       for item in items]
            return jsonify(sorted(classes, key=lambda x: (not x['is_default'], x['name'])))
        except (RuntimeError, ValueError, KeyError):
            return jsonify({'error': 'Unable to list storage classes'}), 503

    @app.route('/api/instances/<int:instance_id>', methods=['DELETE'])
    def api_delete_instance(instance_id):
        backup = request.args.get('backup', '1') == '1'
        # Get cluster_id before deletion for rescan
        del_cluster_id = None
        with get_db() as conn:
            row = conn.execute('SELECT cluster_id FROM instances WHERE id = ?', (instance_id,)).fetchone()
            if row:
                del_cluster_id = row['cluster_id']
        success = instance_manager.delete_instance(instance_id, get_user_id(), backup=backup)
        if success:
            if del_cluster_id:
                import threading
                threading.Thread(target=_rescan_cluster, args=(del_cluster_id,), daemon=True).start()
            return jsonify({'ok': True})
        with get_db() as conn:
            access = conn.execute(
                'SELECT 1 FROM instance_access WHERE instance_id = ? AND user_id = ?',
                (instance_id, get_user_id())
            ).fetchone()
        if access:
            return jsonify({'error': 'Only the instance owner can delete it'}), 403
        return jsonify({'error': 'Instance not found or not owned by you'}), 404

    @app.route('/api/instances/<int:instance_id>/cleanup', methods=['POST'])
    def api_cleanup_instance(instance_id):
        result = instance_manager.cleanup_workloads(instance_id, get_user_id(), namespace)
        if result.get('ok'):
            return jsonify(result)
        return jsonify(result), 400

    @app.route('/api/instances/<int:instance_id>/backup', methods=['POST'])
    @admin_required
    def api_backup_instance(instance_id):
        result = instance_manager.backup_instance(instance_id, get_user_id())
        audit('launcher.instance_backup', actor=get_username(), instance_id=instance_id,
              outcome='success' if result.get('ok') else 'failed')
        if result.get('ok'):
            return jsonify(result)
        return jsonify(result), 400

    @app.route('/api/backups', methods=['GET'])
    @admin_required
    def api_list_backups():
        backups = instance_manager.list_backups()
        # For backups without cluster_details in metadata, try live scan_data
        cluster_cache = {}
        for b in backups:
            if b.get('cluster_details'):
                continue
            cname = b.get('cluster', '')
            if not cname:
                continue
            if cname not in cluster_cache:
                try:
                    with get_db() as conn:
                        row = conn.execute('SELECT scan_data FROM clusters WHERE name = ?', (cname,)).fetchone()
                        if row and row['scan_data']:
                            sd = json.loads(row['scan_data'])
                            s = sd.get('summary', sd)
                            cluster_cache[cname] = {
                                'gpu_node_count': s.get('gpu_node_count'),
                                'total_gpus': s.get('total_gpus'),
                                'gpu_model': s.get('gpu_model'),
                                'ocp_version': s.get('ocp_version'),
                            }
                except Exception:
                    pass
            b['cluster_details'] = cluster_cache.get(cname)
        return jsonify(backups)

    @app.route('/api/backups/download')
    @admin_required
    def api_download_backup():
        import tarfile
        import io
        from flask import Response
        backup_path = request.args.get('path', '')
        try:
            backup_dir = instance_manager._validated_backup_path(backup_path)
        except (ValueError, OSError):
            return jsonify({'error': 'Invalid path'}), 400
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode='w:gz', compresslevel=6) as tar:
            for f in backup_dir.rglob('*'):
                if f.is_file() and not f.is_symlink() and f.resolve().is_relative_to(backup_dir):
                    tar.add(str(f), arcname=f.relative_to(backup_dir))
        data = buf.getvalue()
        name = f"{backup_dir.parent.name}-{backup_dir.name}.tar.gz"
        return Response(data, mimetype='application/gzip',
                        headers={'Content-Disposition': f'attachment; filename={name}',
                                 'Content-Length': str(len(data))})

    @app.route('/api/backups/delete', methods=['POST'])
    @admin_required
    def api_delete_backup():
        data = request.json or {}
        backup_path = data.get('path')
        if not backup_path:
            return jsonify({'ok': False, 'error': 'path required'}), 400
        result = instance_manager.delete_backup(backup_path)
        if result.get('ok'):
            return jsonify(result)
        return jsonify(result), 400

    @app.route('/api/backups/restore', methods=['POST'])
    @admin_required
    def api_restore_backup():
        data = request.json or {}
        backup_path = data.get('backup_path')
        target_instance_id = data.get('target_instance_id')
        restore_db = data.get('restore_db', True)
        restore_artifacts = data.get('restore_artifacts', True)
        if not backup_path or not target_instance_id:
            return jsonify({'ok': False, 'error': 'backup_path and target_instance_id required'}), 400
        result = instance_manager.restore_backup(backup_path, int(target_instance_id), get_user_id(),
                                                  restore_db=restore_db, restore_artifacts=restore_artifacts)
        audit('launcher.instance_restore', actor=get_username(), instance_id=int(target_instance_id),
              outcome='success' if result.get('ok') else 'failed')
        if result.get('ok'):
            return jsonify(result)
        return jsonify(result), 400

    # ── Instance access (assignment) endpoints ──

    @app.route('/api/instances/<int:instance_id>/users', methods=['GET'])
    @admin_required
    def api_list_instance_users(instance_id):
        users = instance_manager.list_instance_users(instance_id)
        return jsonify(users)

    @app.route('/api/instances/<int:instance_id>/users', methods=['POST'])
    @admin_required
    def api_assign_instance_users(instance_id):
        data = request.get_json() or {}
        user_ids = data.get('user_ids', [])
        if not user_ids:
            return jsonify({'error': 'No users specified'}), 400
        results = []
        for uid in user_ids:
            ok = instance_manager.assign_instance_user(instance_id, uid, get_user_id())
            audit('launcher.instance_access_grant', actor=get_username(), instance_id=instance_id,
                  target_user_id=uid, outcome='success' if ok else 'denied')
            results.append({'user_id': uid, 'assigned': ok})
        return jsonify({'ok': True, 'results': results})

    @app.route('/api/instances/<int:instance_id>/users/<int:user_id>', methods=['DELETE'])
    @admin_required
    def api_revoke_instance_user(instance_id, user_id):
        success = instance_manager.revoke_instance_user(instance_id, user_id)
        audit('launcher.instance_access_revoke', actor=get_username(), instance_id=instance_id,
              target_user_id=user_id, outcome='success' if success else 'denied')
        if success:
            return jsonify({'ok': True})
        return jsonify({'error': 'Assignment not found'}), 404

    @app.route('/api/users/<int:user_id>/assigned-instances', methods=['GET'])
    @admin_required
    def api_user_assigned_instances(user_id):
        instances = instance_manager.get_user_assigned_instances(user_id)
        return jsonify(instances)

    # ── Settings API ──

    @app.route('/api/user/settings', methods=['GET', 'POST'])
    def api_user_settings():
        if request.method == 'POST':
            data = request.get_json(silent=True)
            if not isinstance(data, dict) or set(data) != {'credential_lifetime'}:
                return jsonify({'error': 'Expected credential_lifetime'}), 400
            try:
                lifetime = parse_lifetime(data['credential_lifetime'])
            except ValueError as exc:
                return jsonify({'error': str(exc)}), 400
            value = UNLIMITED if lifetime is None else str(lifetime)
            with get_db() as conn:
                conn.execute('UPDATE users SET credential_lifetime = ? WHERE id = ?', (value, get_user_id()))
            set_session_lifetime(session, lifetime)
            audit('launcher.user_settings', actor=get_username(), credential_lifetime=value)
        lifetime = credential_lifetime(get_user_id())
        return jsonify({'credential_lifetime': UNLIMITED if lifetime is None else lifetime})

    @app.route('/api/settings', methods=['GET'])
    @admin_required
    def api_get_settings():
        with get_db() as conn:
            rows = conn.execute('SELECT key, value FROM settings').fetchall()
            return jsonify({r['key']: r['value'] for r in rows})

    @app.route('/api/settings', methods=['POST'])
    @admin_required
    def api_save_settings():
        data = request.get_json()
        with get_db() as conn:
            for key, value in data.items():
                conn.execute(
                    'INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)',
                    (key, str(value))
                )
        return jsonify({'success': True})

    def _rescan_cluster(cluster_id):
        """Background rescan of a single cluster after instance create/delete."""
        try:
            from launcher.cluster_scanner import scan_cluster_resources
            with get_db() as conn:
                cluster = conn.execute('SELECT * FROM clusters WHERE id = ?', (cluster_id,)).fetchone()
            if not cluster:
                return
            result = scan_cluster_resources(dict(cluster), namespace)
            with get_db() as conn:
                conn.execute(
                    'UPDATE clusters SET scan_data = ?, scanned_at = ? WHERE id = ?',
                    (json.dumps(result), __import__('datetime').datetime.now().isoformat(), cluster_id)
                )
        except Exception as e:
            print(f"  Post-action rescan failed for cluster {cluster_id}: {e}")

    return app


_scan_lock = __import__('threading').Lock()
_force_refresh_lock = __import__('threading').Lock()
_force_refresh_last = {}

def _auto_rescan_loop(app, namespace):
    """Background thread: periodically rescan all clusters."""
    import time
    from datetime import datetime
    from launcher.cluster_scanner import scan_cluster_resources

    with app.app_context():
        time.sleep(30)
        while True:
            try:
                with get_db() as conn:
                    rows = conn.execute('SELECT key, value FROM settings').fetchall()
                    settings = {r['key']: r['value'] for r in rows}

                enabled = settings.get('auto_rescan', 'true').lower() == 'true'
                interval = max(1, int(settings.get('rescan_interval_min', '10'))) * 60

                if not enabled:
                    time.sleep(60)
                    continue

                if not _scan_lock.acquire(blocking=False):
                    time.sleep(interval)
                    continue
                try:
                    with get_db() as conn:
                        clusters = conn.execute('SELECT * FROM clusters').fetchall()

                    for cluster in clusters:
                        try:
                            result = scan_cluster_resources(dict(cluster), namespace)
                            with get_db() as conn:
                                conn.execute(
                                    'UPDATE clusters SET scan_data = ?, scanned_at = ? WHERE id = ?',
                                    (json.dumps(result), datetime.now().isoformat(), cluster['id'])
                                )
                        except Exception as e:
                            print(f"  Auto-rescan failed for cluster {cluster['name']}: {e}")
                finally:
                    _scan_lock.release()

                time.sleep(interval)
            except Exception as e:
                print(f"  Auto-rescan loop error: {e}")
                time.sleep(60)


def main():
    print("=" * 60)
    print("ServeIt Studio Launcher — Multi-User Control Plane")
    print("=" * 60)

    init_db()

    from core.security_audit import configure_audit_storage
    from launcher.database import DB_PATH
    configure_audit_storage(DB_PATH, 'launcher')

    app = create_app()
    from core.mcp_supervisor import start_mcp_supervisor
    start_mcp_supervisor('launcher')
    instance_manager._start_deletion_sweeper()
    print("  Deletion sweeper started (default: every 15s for stalled deletions)")

    import threading
    namespace = os.environ.get('NAMESPACE', 'inftune')
    t = threading.Thread(target=_auto_rescan_loop, args=(app, namespace), daemon=True)
    t.start()
    print("  Auto-rescan thread started (default: every 10 min)")

    from launcher.credential_rotation import rotation_loop
    rotation = threading.Thread(target=rotation_loop, args=(namespace,), daemon=True)
    rotation.start()
    print("  Managed credential rotation thread started")

    from gevent.pywsgi import WSGIServer
    WSGIServer(('0.0.0.0', 5000), app).serve_forever()


if __name__ == '__main__':
    main()
