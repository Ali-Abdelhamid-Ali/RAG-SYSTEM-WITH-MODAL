"""Pinned handler source branch with an explicit Response dependency double."""
import ast
from hashlib import sha256
import json
from pathlib import Path
from types import SimpleNamespace as NS
from response_double import ResponseDouble as Response


def test_pinned_native_handler_preserves_binary_headers_without_json_wrapper():
    path=Path(__file__).with_name('fixtures')/'pinned_response_handle.py.fixture'
    manifest=json.loads(path.with_suffix('.manifest.json').read_text())
    assert sha256(path.read_bytes()).hexdigest()==manifest['fixture_sha256']
    node=next(n for n in ast.parse(path.read_text()).body if isinstance(n,ast.FunctionDef))
    assert sha256((ast.get_source_segment(path.read_text(),node)+'\n').encode()).hexdigest()==manifest['function_source_sha256']
    response=Response(b'%PDF-synthetic',mimetype='application/pdf',headers={'X-Raven-File-SHA256':'a'*64})
    native=NS(local=NS(form_dict=NS(cmd='raven_chat_bridge.api.read_browser_private_pdf')),response={})
    namespace={'frappe':native,'Response':Response,'execute_cmd':lambda cmd:response}
    exec(compile(path.read_text(),str(path),'exec'),namespace)
    assert namespace['handle']() is response
    assert response.headers['X-Raven-File-SHA256']=='a'*64 and native.response=={}
