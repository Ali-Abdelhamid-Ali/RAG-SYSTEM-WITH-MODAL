"""Portable Response double; native SPA/CSP acceptance remains a separate check."""
import importlib
from types import SimpleNamespace

import pytest

from bridge.tests.v2_double import site as site  # noqa: F401


class Response:
    def __init__(self, body=b'<html><body>native SPA</body></html>'):
        self.response = [body]
        self.headers = {'Content-Length': str(len(body)), 'ETag': 'old', 'Last-Modified': 'old',
                        'Content-Security-Policy': "default-src 'self'; script-src 'self'", 'Vary': 'Accept-Encoding'}
        self.status_code = 200
        self.mimetype = 'text/html'
        self.mimetype_params = {'charset': 'utf-8'}
        self.is_streamed = False
        self.direct_passthrough = False
    def get_data(self):
        return b''.join(value.encode() if isinstance(value, str) else value for value in self.response)
    def set_data(self, body):
        self.response = [body]
        self.headers['Content-Length'] = str(len(body))


def invoke(site, path='/raven', response=None, method='GET'):
    module = importlib.import_module('raven_chat_bridge.ui_bootstrap')
    response = response or Response()
    module.after_request(response, SimpleNamespace(path=path, method=method))
    return module, response


@pytest.mark.parametrize('path', ['/raven', '/raven/dm-channel/one', '/lms', '/lms/courses/C'])
def test_authenticated_spa_get_injects_once_without_csp_change(site, path):
    module, response = invoke(site, path)
    assert response.get_data().count(module.ASSET.encode()) == 1
    assert int(response.headers['Content-Length']) == len(response.get_data())
    assert response.headers['Content-Security-Policy'] == "default-src 'self'; script-src 'self'"
    assert response.headers['Cache-Control'] == 'private, no-store'
    assert response.headers['Pragma'] == 'no-cache' and response.headers['Vary'] == 'Accept-Encoding, Cookie'
    assert 'ETag' not in response.headers and 'Last-Modified' not in response.headers
    before = response.get_data()
    module.after_request(response, SimpleNamespace(path=path, method='GET'))
    assert response.get_data() == before
    assert not any(call[0] in ('insert', 'doc', 'enqueue', 'commit', 'sql') for call in site.trace)


@pytest.mark.parametrize('path', ['/ravenous', '/lms-other', '/api/method/x', '/app', '/'])
def test_other_pages_untouched(site, path):
    response = Response();before = response.get_data()
    invoke(site, path, response)
    assert response.get_data() == before and response.headers['ETag'] == 'old'


@pytest.mark.parametrize('method', ['HEAD', 'POST', 'PUT'])
def test_non_get_untouched(site, method):
    response = Response();before = response.get_data()
    invoke(site, response=response, method=method)
    assert response.get_data() == before


@pytest.mark.parametrize('attribute,value', [('status_code', 302), ('status_code', 500), ('mimetype', 'application/json'),
    ('is_streamed', True), ('direct_passthrough', True), ('mimetype_params', {'charset': 'iso-8859-1'})])
def test_non_html_or_unbuffered_untouched(site, attribute, value):
    response = Response();before = response.get_data();setattr(response, attribute, value)
    invoke(site, response=response)
    assert response.get_data() == before


@pytest.mark.parametrize('header', ['Content-Encoding', 'Content-Disposition'])
def test_compressed_or_download_untouched(site, header):
    response = Response();response.headers[header] = 'present';before = response.get_data()
    invoke(site, response=response)
    assert response.get_data() == before


@pytest.mark.parametrize('flag,value', [('raven_chat_bridge_enabled', 'true'), ('assistant_view_enabled', 'true')])
def test_invalid_flag_is_not_truthy(site, flag, value):
    site.f.conf[flag] = value
    response = Response();before = response.get_data();invoke(site, response=response)
    assert response.get_data() == before


def test_guest_and_both_switches_off_untouched(site):
    response = Response();before = response.get_data()
    site.f.session.user = 'Guest';invoke(site, response=response);assert response.get_data() == before
    site.f.session.user = 'student-a@example.invalid'
    site.f.conf.update(raven_chat_bridge_enabled=False, assistant_view_enabled=False)
    invoke(site, response=response);assert response.get_data() == before


def test_view_only_can_load_without_generation_or_master(site):
    site.f.conf.update(raven_chat_bridge_enabled=False, assistant_generation_enabled=False, assistant_view_enabled=True)
    module, response = invoke(site)
    assert module.ASSET.encode() in response.get_data()


def test_size_cap_invalid_bytes_and_missing_body_untouched(site):
    module = importlib.import_module('raven_chat_bridge.ui_bootstrap')
    for body in (b'x'*(module.MAX_HTML_BYTES+1), b'<body>\xff</body>', b'<div>no closing body</div>'):
        response = Response(body);invoke(site, response=response);assert response.get_data() == body


def test_only_real_exact_script_src_dedupes(site):
    module = importlib.import_module('raven_chat_bridge.ui_bootstrap')
    response = Response(('<body><script src="'+module.ASSET+'"></script></body>').encode())
    before=response.get_data();invoke(site,response=response);assert response.get_data()==before
    response=Response(('<body><!-- <script src="'+module.ASSET+'"></script> --></body>').encode())
    invoke(site,response=response)
    assert response.get_data().count(b'data-raven-assistant="a0"')==1



@pytest.mark.parametrize('trailer', ['<!-- trailer </body> -->', '<script>const marker="</body>";</script>'])
def test_insertion_uses_actual_body_end_not_comment_or_script_marker(site, trailer):
    body=('<html>\n<body>native SPA</body>'+trailer+'</html>').encode()
    module=importlib.import_module('raven_chat_bridge.ui_bootstrap')
    response=Response(body);invoke(site,response=response)
    position=body.index(b'</body>')
    assert response.get_data()==body[:position]+module.SCRIPT.encode()+body[position:]


@pytest.mark.parametrize('body', [b'<body>one</body><body>two</body>', b'<div>x</div></body>', b'<body>x</body></body>', b'<body/>'])
def test_ambiguous_body_structure_is_not_rewritten(site, body):
    response=Response(body);invoke(site,response=response)
    assert response.get_data()==body
