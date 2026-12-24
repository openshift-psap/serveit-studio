"""Per-session expiration for signed Flask cookies."""

import time
from datetime import datetime, timedelta, timezone

from flask.sessions import SecureCookieSessionInterface
from itsdangerous import BadSignature


MIN_LIFETIME = 86400
DEFAULT_LIFETIME = MIN_LIFETIME
UNLIMITED = 'unlimited'


def parse_lifetime(value):
    if value == UNLIMITED:
        return None
    if type(value) is not int or value < MIN_LIFETIME:
        raise ValueError('Lifetime must be at least one day or unlimited')
    return value


class UserSessionInterface(SecureCookieSessionInterface):
    """Keep the lifetime in the signed session, without a global max-age."""

    def open_session(self, app, request):
        serializer = self.get_signing_serializer(app)
        if serializer is None:
            return None
        value = request.cookies.get(self.get_cookie_name(app))
        if not value:
            return self.session_class()
        try:
            data, issued = serializer.loads(value, return_timestamp=True)
            if not isinstance(data, dict):
                return self.session_class()
            expiry = data.get('_serveit_expires_at', 'legacy')
            if expiry == 'legacy':
                expiry = issued.timestamp() + DEFAULT_LIFETIME
            if expiry is not None and (type(expiry) not in (int, float) or expiry <= time.time()):
                return self.session_class()
            return self.session_class(data)
        except (BadSignature, ValueError, TypeError, OverflowError):
            return self.session_class()

    def get_expiration_time(self, app, session):
        if not session.permanent:
            return None
        expiry = session.get('_serveit_expires_at', 'legacy')
        if expiry == 'legacy':
            return super().get_expiration_time(app, session)
        # Browser cookies need a finite date even for server-side unlimited sessions.
        if expiry is None:
            return datetime.now(timezone.utc) + timedelta(days=365 * 400)
        try:
            return datetime.fromtimestamp(expiry, timezone.utc)
        except (ValueError, OverflowError, OSError):
            return datetime.max.replace(tzinfo=timezone.utc)


def set_session_lifetime(session, seconds):
    session['_serveit_expires_at'] = None if seconds is None else int(time.time()) + seconds
    session.permanent = True
