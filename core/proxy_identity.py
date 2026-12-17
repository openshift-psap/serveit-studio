"""Short-lived, request-bound assertions from the Launcher to an instance."""

import hmac
import hashlib
import time
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

SALT = 'serveit-launcher-proxy-v1'


def issue_proxy_identity(key, method, path, prefix, user, *, authorization='', query='', body=b'', content_type=''):
    if not key:
        raise ValueError('Proxy signing key is required')
    return URLSafeTimedSerializer(key, salt=SALT).dumps({
        'method': method, 'path': path, 'prefix': prefix, 'user': user,
        'authorization_sha256': hashlib.sha256(authorization.encode('utf-8')).hexdigest(),
        'query_sha256': hashlib.sha256(query.encode('utf-8')).hexdigest(),
        'body_sha256': hashlib.sha256(body).hexdigest(),
        'content_type_sha256': hashlib.sha256(content_type.encode('utf-8')).hexdigest(),
        'issued': int(time.time())})


def verify_proxy_identity(key, token, method, path, *, authorization='', query='', body_sha256=None, content_type='',
                          check_body=True):
    if not key or not token or len(token) > 4096:
        return None
    try:
        data = URLSafeTimedSerializer(key, salt=SALT).loads(token, max_age=30)
        prefix, user = data.get('prefix'), data.get('user')
        if body_sha256 is None:
            body_sha256 = hashlib.sha256(b'').hexdigest()
        expected = {
            'authorization_sha256': hashlib.sha256(authorization.encode('utf-8')).hexdigest(),
            'query_sha256': hashlib.sha256(query.encode('utf-8')).hexdigest(),
            'content_type_sha256': hashlib.sha256(content_type.encode('utf-8')).hexdigest(),
        }
        if check_body:
            expected['body_sha256'] = body_sha256
        if (not isinstance(prefix, str) or not __import__('re').fullmatch(r'/instances/[1-9][0-9]*', prefix)
                or not isinstance(user, str) or not user or len(user) > 200
                or not hmac.compare_digest(str(data.get('method', '')), method)
                or not hmac.compare_digest(str(data.get('path', '')), path)
                or any(not hmac.compare_digest(str(data.get(name, '')), digest) for name, digest in expected.items())):
            return None
        return data
    except (BadSignature, SignatureExpired, ValueError, TypeError, AttributeError):
        return None
