from hashlib import sha256
from pathlib import Path

BASE=Path(__file__).resolve().parents[1]/'raven_chat_bridge/public/js'
def test_isolated_socket_vendor_retains_exact_reviewed_original_bytes():
    raw=(BASE/'socket_client.js').read_bytes()
    original=raw.split(b'const exports=module.exports;\n',1)[1].rsplit(b'\nObject.defineProperty(root,',1)[0]
    assert sha256(original).hexdigest()=='83df4abc7eec941f1d29ae254e80bac0bb82d398fbe2e8ee4ea2a7efc8e704f1'
    assert b'4.7.2' in original
    assert b'MIT License' in (BASE/'SOCKET_IO_LICENSE.txt').read_bytes()
    assert b'"ravenChatBridgeSocketIO"' in raw
