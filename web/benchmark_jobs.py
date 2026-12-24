"""Durable benchmark handoff preparation for instance REST and MCP clients."""

import hashlib
import json
from datetime import datetime, timezone

from flask import Blueprint, jsonify, request

from core.benchmark_contract import ContractError, assess_job, canonical_json, validate_job
from core.security_audit import audit
from web.app_context import get_db, state, state_lock

blueprint = Blueprint('benchmark_jobs', __name__)
MAX_BODY = 1024 * 1024


def active_handoff():
    with get_db() as conn:
        init_benchmark_jobs(conn)
        return conn.execute("SELECT 1 FROM benchmark_jobs WHERE status='running' LIMIT 1").fetchone() is not None


def init_benchmark_jobs(conn):
    conn.execute('''CREATE TABLE IF NOT EXISTS benchmark_jobs (
        request_id TEXT PRIMARY KEY,
        document_sha256 TEXT NOT NULL,
        document_json TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )''')
    columns = {row[1] for row in conn.execute('PRAGMA table_info(benchmark_jobs)')}
    for name, kind in (('status', "TEXT NOT NULL DEFAULT 'prepared'"), ('run_id', 'INTEGER'),
                       ('error', 'TEXT')):
        if name not in columns:
            conn.execute(f'ALTER TABLE benchmark_jobs ADD COLUMN {name} {kind}')


def _read_document():
    if request.content_length is not None and request.content_length > MAX_BODY:
        raise ContractError('Job document exceeds 1 MiB')
    raw = request.stream.read(MAX_BODY + 1)
    if len(raw) > MAX_BODY:
        raise ContractError('Job document exceeds 1 MiB')
    try:
        def object_without_duplicates(pairs):
            result = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError('Duplicate object key')
                result[key] = value
            return result
        return json.loads(raw, object_pairs_hook=object_without_duplicates,
                          parse_constant=lambda _: (_ for _ in ()).throw(ValueError('Nonfinite value')))
    except (ValueError, UnicodeDecodeError, RecursionError, OverflowError) as exc:
        raise ContractError('Job document must be valid JSON') from exc


@blueprint.post('/api/benchmark-jobs/validate')
def validate_benchmark_job():
    try:
        return jsonify(assess_job(_read_document()))
    except ContractError as exc:
        return jsonify({'error': str(exc)}), 400


@blueprint.post('/api/benchmark-jobs')
def create_benchmark_job():
    try:
        document = validate_job(_read_document())
        text = canonical_json(document)
        digest = hashlib.sha256(text.encode()).hexdigest()
        now = datetime.now(timezone.utc).isoformat()
        with get_db() as conn:
            init_benchmark_jobs(conn)
            conn.execute('BEGIN IMMEDIATE')
            existing = conn.execute('SELECT document_sha256, status FROM benchmark_jobs WHERE request_id = ?',
                                    (document['request_id'],)).fetchone()
            if existing and existing['document_sha256'] != digest:
                return jsonify({'error': 'request_id is already associated with a different job'}), 409
            created = not existing
            if created:
                conn.execute('INSERT INTO benchmark_jobs (request_id, document_sha256, document_json, created_at, updated_at) VALUES (?, ?, ?, ?, ?)',
                             (document['request_id'], digest, text, now, now))
        if created:
            audit('instance.benchmark_job_prepared', request_id=document['request_id'], document_sha256=digest)
        return jsonify({'request_id': document['request_id'], 'status': 'prepared' if created else existing['status'],
                        'document_sha256': digest, 'assessment': assess_job(document)}), 201 if created else 200
    except ContractError as exc:
        return jsonify({'error': str(exc)}), 400


@blueprint.get('/api/benchmark-jobs/<request_id>')
def get_benchmark_job(request_id):
    with get_db() as conn:
        init_benchmark_jobs(conn)
        row = conn.execute('SELECT * FROM benchmark_jobs WHERE request_id = ?', (request_id,)).fetchone()
    if not row:
        return jsonify({'error': 'benchmark job not found'}), 404
    document = json.loads(row['document_json'])
    return jsonify({'request_id': request_id, 'status': row['status'], 'run_id': row['run_id'],
                    'error': row['error'], 'created_at': row['created_at'],
                    'updated_at': row['updated_at'], 'document_sha256': row['document_sha256'],
                    'document': document, 'assessment': assess_job(document)})


@blueprint.delete('/api/benchmark-jobs/<request_id>')
def delete_benchmark_job(request_id):
    with get_db() as conn:
        init_benchmark_jobs(conn)
        row = conn.execute('SELECT status FROM benchmark_jobs WHERE request_id = ?', (request_id,)).fetchone()
        if row and row['status'] == 'running':
            return jsonify({'error': 'cannot delete a running benchmark job'}), 409
        result = conn.execute('DELETE FROM benchmark_jobs WHERE request_id = ?', (request_id,))
    if not result.rowcount:
        return jsonify({'error': 'benchmark job not found'}), 404
    audit('instance.benchmark_job_deleted', request_id=request_id)
    return jsonify({'request_id': request_id, 'deleted': True})


@blueprint.get('/api/benchmark-jobs/<request_id>/measurements')
def benchmark_job_measurements(request_id):
    from core.measurement_exporter import export_run
    with get_db() as conn:
        init_benchmark_jobs(conn)
        row = conn.execute('SELECT run_id, status FROM benchmark_jobs WHERE request_id=?', (request_id,)).fetchone()
        if not row:
            return jsonify({'error': 'benchmark job not found'}), 404
        if not row['run_id']:
            return jsonify({'error': 'benchmark job has not started'}), 409
        bundle = export_run(conn, row['run_id'], include_simulated=request.args.get('include_simulated') == 'true')
    if bundle is None:
        return jsonify({'error': 'benchmark run not found'}), 404
    return jsonify({'request_id': request_id, 'status': row['status'], 'run_id': row['run_id'], 'bundle': bundle})


@blueprint.post('/api/benchmark-jobs/<request_id>/start')
def start_benchmark_job(request_id):
    from gevent import spawn
    from web.exact_benchmark import execute_benchmark_job

    with state_lock:
        with get_db() as conn:
            init_benchmark_jobs(conn)
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute('SELECT * FROM benchmark_jobs WHERE request_id = ?', (request_id,)).fetchone()
            if not row:
                return jsonify({'error': 'benchmark job not found'}), 404
            if row['status'] != 'prepared':
                return jsonify({'request_id': request_id, 'status': row['status'], 'run_id': row['run_id']}), 200
            assessment = assess_job(json.loads(row['document_json']))
            if not assessment['ready_to_execute']:
                return jsonify({'error': 'benchmark handoff is not executable', 'assessment': assessment}), 409
            greenlet = state.get('_optimization_greenlet')
            active = conn.execute("SELECT request_id FROM benchmark_jobs WHERE status = 'running' LIMIT 1").fetchone()
            if state.get('optimization_running') or (greenlet and not greenlet.dead) or active:
                return jsonify({'error': 'instance already has an active run'}), 409
            document = json.loads(row['document_json'])
            workload = document['workload']
            now = datetime.now(timezone.utc).isoformat()
            run_name = 'handoff-' + hashlib.sha256(request_id.encode()).hexdigest()[:24]
            run = conn.execute('''INSERT INTO optimization_runs
                (run_name, model, isl, osl, num_users, status, created_at, config_json)
                VALUES (?, ?, ?, ?, ?, 'running', ?, ?)''',
                (run_name, document['engine']['model'], workload['input_tokens'], workload['output_tokens'],
                 workload['concurrency'], now, json.dumps({'benchmark_request_id': request_id})))
            run_id = run.lastrowid
            conn.execute("UPDATE benchmark_jobs SET status='running', run_id=?, updated_at=? WHERE request_id=?",
                         (run_id, now, request_id))
        state['optimization_running'] = True
        state['_optimization_greenlet'] = spawn(execute_benchmark_job, document, run_id)
    try:
        from web.app_context import socketio
        socketio.emit('status_update', {'running': True, 'message': 'Benchmark job started'})
    except Exception:
        pass
    audit('instance.benchmark_job_started', request_id=request_id, run_id=run_id)
    return jsonify({'request_id': request_id, 'status': 'running', 'run_id': run_id}), 202
