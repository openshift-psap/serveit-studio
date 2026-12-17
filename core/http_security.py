"""Security headers and browser-origin checks shared by Flask applications."""

import ipaddress
from urllib.parse import urlsplit

from flask import jsonify, request
from flask.sessions import SecureCookieSessionInterface


def _loopback(host):
    try:
        return host == 'localhost' or ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _request_host():
    try:
        return (urlsplit('//' + request.host).hostname or '').lower()
    except ValueError:
        return ''


def init_http_security(app):
    class RouteAwareSessionInterface(SecureCookieSessionInterface):
        def get_cookie_secure(self, app):
            return not _loopback(_request_host())

    app.session_interface = RouteAwareSessionInterface()

    @app.before_request
    def block_cross_origin_writes():
        # Instance auto-login is an intentional cross-origin POST from the
        # launcher. Its unguessable token is the authentication credential.
        if request.endpoint in ('auto_login', 'validate_instance_session'):
            return
        # The Launcher already checked the public origin before issuing the
        # signed proxy identity. The internal service request has no browser
        # Origin, including for authenticated multipart API uploads.
        if request.environ.get('serveit.proxy_identity'):
            return
        if request.method not in ('POST', 'PUT', 'PATCH', 'DELETE'):
            return
        if request.endpoint == 'proxy_mcp':
            auth = request.authorization
            if not auth or auth.type.lower() != 'bearer' or not auth.token:
                return jsonify({'error': 'authentication_required'}), 401
            if request.content_length is not None and request.content_length > 1024 * 1024:
                return jsonify({'error': 'request_too_large'}), 413
            body = request.stream.read(1024 * 1024 + 1)
            if len(body) > 1024 * 1024:
                return jsonify({'error': 'request_too_large'}), 413
            request._cached_data = body
        if request.mimetype in ('application/x-www-form-urlencoded', 'multipart/form-data', 'text/plain') and request.path.startswith('/api/'):
            # File uploads are accepted only with an explicit same-origin
            # browser Origin; non-browser clients can use bearer auth.
            auth = request.authorization
            if not request.headers.get('Origin') and not (auth and auth.type.lower() == 'bearer' and auth.token):
                return jsonify({'error': 'origin_required'}), 403
        origin = request.headers.get('Origin')
        if origin == 'null' and request.headers.get('Sec-Fetch-Site', '').lower() == 'same-origin':
            # Strict no-referrer policy can cause Chromium form submissions to
            # send an opaque Origin even for same-origin navigation. Fetch
            # Metadata is browser-controlled and distinguishes cross-site forms.
            return
        if not origin:
            # Modern browsers send Fetch Metadata on form submissions even
            # when Origin is omitted. Non-browser API clients remain supported.
            if request.headers.get('Sec-Fetch-Site', '').lower() in ('cross-site', 'same-site'):
                return jsonify({'error': 'cross_origin_request_denied'}), 403
            # Browser cookies are ambient credentials. Non-browser clients
            # without Origin must authenticate explicitly with a bearer key.
            auth = request.authorization
            if request.headers.get('Cookie') and not (auth and auth.type.lower() == 'bearer' and auth.token):
                return jsonify({'error': 'origin_required'}), 403
            return
        try:
            parsed = urlsplit(origin)
            target = urlsplit('//' + request.host)
            origin_host = (parsed.hostname or '').lower()
            origin_port = parsed.port or (443 if parsed.scheme == 'https' else 80)
            target_port = target.port or (443 if parsed.scheme == 'https' else 80)
        except ValueError:
            return jsonify({'error': 'cross_origin_request_denied'}), 403
        # A remote browser must use the TLS route. Ignore forwarded scheme
        # headers here: they are not trusted without proxy normalization.
        scheme_ok = parsed.scheme in ('http', 'https') if _loopback(origin_host) else parsed.scheme == 'https'
        if (not scheme_ok or not origin_host or origin_host != _request_host() or origin_port != target_port
                or parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment):
            return jsonify({'error': 'cross_origin_request_denied'}), 403

    @app.after_request
    def security_headers(response):
        response.headers.setdefault('X-Content-Type-Options', 'nosniff')
        response.headers.setdefault('X-Frame-Options', 'DENY')
        response.headers.setdefault('Referrer-Policy', 'no-referrer')
        response.headers.setdefault('Cache-Control', 'no-store')
        # The existing UI uses inline scripts and event handlers; keep those
        # working while restricting remote scripts to the two known UI CDNs.
        response.headers.setdefault('Content-Security-Policy',
            "default-src 'self'; script-src 'self' 'unsafe-inline' https://cdn.socket.io https://cdn.plot.ly; "
            "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
            "font-src 'self' https://fonts.gstatic.com data:; img-src 'self' data: blob:; "
            "connect-src 'self'; object-src 'none'; base-uri 'self'; frame-ancestors 'none'; form-action 'self' https: http://localhost:*")
        # TLS terminates at the OpenShift router. Loopback port-forward sessions
        # remain usable; non-loopback route cookies are always Secure.
        host = _request_host()
        if not _loopback(host):
            response.headers.setdefault('Strict-Transport-Security', 'max-age=31536000')
        return response
