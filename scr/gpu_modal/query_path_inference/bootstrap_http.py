"""Non-serving bootstrap listener: every request is refused, with no access log."""
from http.server import BaseHTTPRequestHandler, HTTPServer


class BootstrapHandler(BaseHTTPRequestHandler):
    def send_error(self, code, message=None, explain=None):  # noqa: ARG002 - BaseHTTPRequestHandler override
        # Unsupported methods also get the same empty 503; never echo a path.
        self.send_response(503)
        self.send_header('Content-Length', '0')
        self.send_header('Connection', 'close')
        self.end_headers()
        self.close_connection = True

    def do_GET(self):
        self.send_error(503)

    do_HEAD = do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = do_GET

    def log_message(self, format, *args):
        pass


if __name__ == '__main__':
    HTTPServer(('0.0.0.0', 8080), BootstrapHandler).serve_forever()
