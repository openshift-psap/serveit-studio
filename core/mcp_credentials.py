"""Short-lived, scoped credentials for externally hosted instance MCP."""

import re
import secrets
import time

from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

SALT = 'serveit-instance-mcp-v1'
MAX_TTL = 3600
SCOPES = {'read', 'benchmark', 'operate'}


def issue_mcp_credential(key, scope='read', ttl=MAX_TTL, now=None):
    if not key or not isinstance(scope, str) or scope not in SCOPES or type(ttl) is not int or not 60 <= ttl <= MAX_TTL:
        raise ValueError('Invalid MCP credential parameters')
    now = int(time.time() if now is None else now)
    return URLSafeTimedSerializer(key, salt=SALT).dumps({
        'scope': scope, 'expires_at': now + ttl, 'id': secrets.token_urlsafe(16),
    })


def verify_mcp_credential(key, token, now=None):
    if not key or not isinstance(token, str) or len(token) > 2048:
        return None
    try:
        payload = URLSafeTimedSerializer(key, salt=SALT).loads(token, max_age=MAX_TTL)
        expires = payload.get('expires_at')
        if (payload.get('scope') not in SCOPES or type(expires) is not int
                or expires <= int(time.time() if now is None else now)):
            return None
        return payload['scope']
    except (BadSignature, SignatureExpired, ValueError, TypeError, AttributeError):
        return None


def api_allowed(scope, method, path):
    if scope == 'operate':
        return path.startswith('/api/')
    if scope == 'read' and method == 'GET':
        return path in {'/api/version', '/api/status', '/api/config', '/api/runs', '/api/logs', '/api/recipes'} or bool(
            re.fullmatch(r'/api/runs/\d+/(?:measurements|charts)', path)) or bool(
            re.fullmatch(r'/api/benchmark-jobs/[A-Za-z0-9._:-]+(?:/measurements)?', path))
    if scope == 'benchmark':
        return api_allowed('read', method, path) or bool(re.fullmatch(
            r'/api/benchmark-jobs(?:/validate|/[A-Za-z0-9._:-]+(?:/start)?)?', path)
            and method in ('POST', 'DELETE'))
    return False


def mcp_tool_allowed(scope, tool):
    read = {'version', 'status', 'get_config', 'list_runs', 'get_logs', 'get_measurements',
            'get_report', 'list_recipes', 'get_benchmark_job', 'get_benchmark_job_measurements'}
    benchmark = {'validate_benchmark_job', 'prepare_benchmark_job', 'start_benchmark_job', 'delete_benchmark_job'}
    return scope == 'operate' or tool in read or (scope == 'benchmark' and tool in benchmark)
