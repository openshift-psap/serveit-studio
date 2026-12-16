"""Short-lived, request-bound assertions from the Launcher to an instance."""

import hmac
import time
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

SALT = 'serveit-launcher-proxy-v1'


def issue_proxy_identity(key, method, path, prefix, user):
    return URLSafeTimedSerializer(key, salt=SALT).dumps({
        'method': method, 'path': path, 'prefix': prefix, 'user': user,
        'issued': int(time.time())})


def verify_proxy_identity(key, token, method, path):
    if not key or not token or len(token) > 4096:
        return None
    try:
        data = URLSafeTimedSerializer(key, salt=SALT).loads(token, max_age=30)
        prefix, user = data.get('prefix'), data.get('user')
        if (not isinstance(prefix, str) or not __import__('re').fullmatch(r'/instances/[1-9][0-9]*', prefix)
                or not isinstance(user, str) or not user or len(user) > 200
                or not hmac.compare_digest(str(data.get('method', '')), method)
                or not hmac.compare_digest(str(data.get('path', '')), path)):
            return None
        return data
    except (BadSignature, SignatureExpired, ValueError, TypeError, AttributeError):
        return None
