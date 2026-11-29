"""Export only public certificate expiry; certificate/private key contents never leave the pod."""
from __future__ import annotations

import hmac
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
import ssl


def expiry(path):
    return ssl.cert_time_to_seconds(ssl._ssl._test_decode_cert(str(path))['notAfter'])


def serve():
    token=Path('/run/metrics/token').read_text().strip().encode()
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path=='/healthz':
                self.send_response(200);self.end_headers();return
            if self.path!='/metrics' or not hmac.compare_digest(self.headers.get('Authorization','').encode(),b'Bearer '+token):
                self.send_response(403);self.end_headers();return
            try:
                values=[('api',expiry('/run/certificates/api/tls.crt')),('gateway',expiry('/run/certificates/gateway/tls.crt'))]
            except (ValueError,OSError,ssl.SSLError):
                self.send_response(503);self.end_headers();return
            body=''.join('rag_certificate_not_after_timestamp_seconds{service="'+name+'"} '+str(value)+'\n' for name,value in values).encode()
            self.send_response(200);self.send_header('Content-Type','text/plain; version=0.0.4')
            self.send_header('Content-Length',str(len(body)));self.end_headers();self.wfile.write(body)
        def log_message(self,*args):
            pass
    HTTPServer(('0.0.0.0',9108),Handler).serve_forever()


if __name__=='__main__':
    serve()
