"""Scoped credentials for externally hosted instance MCP."""

import re
import secrets
import time

from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

SALT = 'serveit-instance-mcp-v1'
MIN_TTL = 86400
DEFAULT_TTL = MIN_TTL
SCOPES = {'read', 'benchmark', 'operate', 'configiq'}


def issue_mcp_credential(key, scope='read', ttl=DEFAULT_TTL, now=None):
    if (not key or not isinstance(scope, str) or scope not in SCOPES
            or (ttl is not None and (type(ttl) is not int or ttl < MIN_TTL))):
        raise ValueError('Invalid MCP credential parameters')
    now = int(time.time() if now is None else now)
    return URLSafeTimedSerializer(key, salt=SALT).dumps({
        'scope': scope, 'expires_at': None if ttl is None else now + ttl, 'id': secrets.token_urlsafe(16),
    })


def verify_mcp_credential(key, token, now=None):
    if not key or not isinstance(token, str) or len(token) > 2048:
        return None
    try:
        payload = URLSafeTimedSerializer(key, salt=SALT).loads(token)
        if not isinstance(payload, dict):
            return None
        expires = payload.get('expires_at')
        if ('expires_at' not in payload or payload.get('scope') not in SCOPES
                or (expires is not None and (type(expires) is not int
                    or expires <= int(time.time() if now is None else now)))):
            return None
        return payload['scope']
    except (BadSignature, SignatureExpired, ValueError, TypeError, AttributeError):
        return None


def _read_get_allowed(path):
    return (path in {'/api/version', '/api/status', '/api/config', '/api/runs',
                     '/api/logs', '/api/recipes', '/api/engine-options'}
            or bool(re.fullmatch(r'/api/runs/\d+/(?:measurements|charts)', path))
            or bool(re.fullmatch(r'/api/benchmark-jobs/[A-Za-z0-9._:-]+(?:/measurements)?', path)))


def _benchmark_write_allowed(method, path):
    return (method in ('POST', 'DELETE')
            and bool(re.fullmatch(
                r'/api/benchmark-jobs(?:/validate|/[A-Za-z0-9._:-]+(?:/start)?)?', path)))


def api_allowed(scope, method, path):
    if scope == 'operate':
        return path.startswith('/api/')
    if scope in ('read', 'benchmark', 'configiq') and method == 'GET':
        return _read_get_allowed(path)
    if scope == 'benchmark':
        return _benchmark_write_allowed(method, path)
    if scope == 'configiq':
        if method == 'POST':
            return path in ('/api/scan', '/api/recipe/apply',
                            '/api/resume_optimization', '/api/stop_optimization') \
                or _benchmark_write_allowed('POST', path)
        if method == 'DELETE':
            return _benchmark_write_allowed('DELETE', path)
        return False
    return False


def mcp_tool_allowed(scope, tool):
    read = {'version', 'status', 'get_config', 'list_runs', 'get_logs', 'get_measurements',
            'get_report', 'list_recipes', 'get_benchmark_job', 'get_benchmark_job_measurements',
            'list_engine_options'}
    benchmark = {'validate_benchmark_job', 'prepare_benchmark_job', 'start_benchmark_job', 'delete_benchmark_job'}
    if scope == 'operate':
        return True
    if scope in ('read', 'benchmark', 'configiq') and tool in read:
        return True
    if scope in ('benchmark', 'configiq') and tool in benchmark:
        return True
    return scope == 'configiq' and tool in {'scan_cluster', 'apply_recipe',
                                            'resume_optimization', 'stop_optimization'}
