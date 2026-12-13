"""Keep the desktop WSGI service private to the launched window."""

from hmac import compare_digest
from http.cookies import CookieError, SimpleCookie
from secrets import token_urlsafe
from threading import Lock


class WindowAccess:
    cookie_name = 'lexizx_window'
    probe_ready_header = 'X-Lexizx-Window-Ready'

    def __init__(self):
        self.start_path = '/_window/' + token_urlsafe(32)
        self._credential = token_urlsafe(32)
        self._probe = token_urlsafe(32)
        self._opened = False
        self._lock = Lock()

    def probe_headers(self):
        return {'X-Lexizx-Probe': self._probe}

    def protect(self, application):
        def private_app(environ, start_response):
            if environ.get('REQUEST_METHOD') == 'GET':
                if compare_digest(environ.get('PATH_INFO', '').encode('utf-8'), self.start_path.encode('ascii')):
                    with self._lock:
                        if not self._opened:
                            self._opened = True
                            # A redirect from the splash page can keep its cross-site
                            # context. Start the next navigation from a local document.
                            start_response('200 OK', [
                                ('Content-Type', 'text/html; charset=utf-8'),
                                ('Set-Cookie', f'{self.cookie_name}={self._credential}; Path=/; HttpOnly; SameSite=Strict'),
                                ('Cache-Control', 'no-store'),
                                ('Referrer-Policy', 'no-referrer'),
                                ('Content-Security-Policy', "default-src 'none'; base-uri 'none'; frame-ancestors 'none'"),
                            ])
                            return [b'<!doctype html><meta http-equiv="refresh" content="0; url=/">']
                probe = environ.get('HTTP_X_LEXIZX_PROBE', '').encode('utf-8')
                if compare_digest(probe, self._probe.encode('ascii')):
                    def mark_probe_response(status, headers, exc_info=None):
                        return start_response(status, [*headers, (self.probe_ready_header, '1')], exc_info)

                    return application(environ, mark_probe_response)

            cookies = SimpleCookie()
            try:
                cookies.load(environ.get('HTTP_COOKIE', ''))
            except CookieError:
                cookies.clear()
            token = cookies.get(self.cookie_name)
            if token and compare_digest(token.value.encode('utf-8'), self._credential.encode('ascii')):
                return application(environ, start_response)
            start_response('403 Forbidden', [
                ('Content-Type', 'text/plain; charset=utf-8'),
                ('Cache-Control', 'no-store'),
            ])
            return ['请从驻留集桌面窗口打开。'.encode('utf-8')]
        return private_app
