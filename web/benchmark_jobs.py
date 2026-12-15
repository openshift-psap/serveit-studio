"""Durable benchmark handoff preparation for instance REST and MCP clients."""

import hashlib
import json
from datetime import datetime, timezone

from flask import Blueprint, jsonify, request

from core.benchmark_contract import ContractError, assess_job, canonical_json, validate_job
from core.security_audit import audit
from web.app_context import get_db

blueprint = Blueprint('benchmark_jobs', __name__)
MAX_BODY = 1024 * 1024


def init_benchmark_jobs(conn):
    conn.execute('''CREATE TABLE IF NOT EXISTS benchmark_jobs (
        request_id TEXT PRIMARY KEY,
        document_sha256 TEXT NOT NULL,
        document_json TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )''')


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
    except (ValueError, UnicodeDecodeError, RecursionError) as exc:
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
            existing = conn.execute('SELECT document_sha256 FROM benchmark_jobs WHERE request_id = ?',
                                    (document['request_id'],)).fetchone()
            if existing and existing['document_sha256'] != digest:
                return jsonify({'error': 'request_id is already associated with a different job'}), 409
            created = not existing
            if created:
                conn.execute('INSERT INTO benchmark_jobs VALUES (?, ?, ?, ?, ?)',
                             (document['request_id'], digest, text, now, now))
        if created:
            audit('instance.benchmark_job_prepared', request_id=document['request_id'], document_sha256=digest)
        return jsonify({'request_id': document['request_id'], 'status': 'prepared',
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
    return jsonify({'request_id': request_id, 'status': 'prepared', 'created_at': row['created_at'],
                    'updated_at': row['updated_at'], 'document_sha256': row['document_sha256'],
                    'document': document, 'assessment': assess_job(document)})


@blueprint.delete('/api/benchmark-jobs/<request_id>')
def delete_benchmark_job(request_id):
    with get_db() as conn:
        init_benchmark_jobs(conn)
        result = conn.execute('DELETE FROM benchmark_jobs WHERE request_id = ?', (request_id,))
    if not result.rowcount:
        return jsonify({'error': 'benchmark job not found'}), 404
    audit('instance.benchmark_job_deleted', request_id=request_id)
    return jsonify({'request_id': request_id, 'deleted': True})


@blueprint.post('/api/benchmark-jobs/<request_id>/start')
def start_benchmark_job(request_id):
    with get_db() as conn:
        init_benchmark_jobs(conn)
        row = conn.execute('SELECT document_json FROM benchmark_jobs WHERE request_id = ?', (request_id,)).fetchone()
    if not row:
        return jsonify({'error': 'benchmark job not found'}), 404
    return jsonify({'error': 'exact benchmark execution is not yet supported',
                    'assessment': assess_job(json.loads(row['document_json']))}), 409
