"""Actual isolated loopback TLS I/O plus bounded byte guards; not native proof."""
import ast
from contextlib import contextmanager
import _socket
import asyncio
from datetime import datetime, timedelta, timezone
import ipaddress
from pathlib import Path
import ssl
import socket
from types import SimpleNamespace as NS
import time

import httpx
import pytest
from full_academic_outbox_double import academic_site, sources_site, auth_site, site  # noqa: F401


def test_transport_and_service_activation_default_off(academic_site):
    assert httpx.__version__=='0.28.1'
    assert academic_site.transport.HTTP_SECONDS==12
    assert academic_site.transport.CONNECT_SECONDS==3
    assert 2*academic_site.transport.CONNECT_SECONDS<academic_site.transport.HTTP_SECONDS
    s=academic_site;s.f.conf.pop('assistant_full_academic_transport_enabled')
    assert s.transport.config.full_academic_transport_enabled() is False
    with pytest.raises(ValueError,match='disabled'):s.transport.enabled()
    assert 'assistant_full_service_gpu_enabled' not in s.f.conf


def fake_stream(s,monkeypatch,chunks,*,broken=False,headers=None):
    closed=[];requests=[]
    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            for chunk in chunks:yield chunk
            if broken:raise httpx.ReadError('synthetic read failure')
        async def aclose(self):closed.append(True)
    async def handle(request):
        assert request.extensions['timeout']=={'connect':s.transport.CONNECT_SECONDS,'read':None,'write':None,'pool':None}
        requests.append(request)
        return httpx.Response(200,headers=headers or {},stream=Stream())
    def factory(**kwargs):
        assert kwargs['retries']==0 and kwargs['trust_env'] is False and kwargs['verify'] is True
        assert kwargs['http1'] is True and kwargs['http2'] is False
        assert kwargs['limits'].max_connections==1 and kwargs['limits'].max_keepalive_connections==0
        return httpx.MockTransport(handle)
    monkeypatch.setattr(s.transport.httpx,'AsyncHTTPTransport',factory)
    monkeypatch.setattr(s.transport,'bridge_tls_verify',lambda:True)
    return closed,requests


@pytest.mark.parametrize('chunks',[[b'x'*16385],[b'x'*8192,b'y'*8193]])
def test_streaming_receipt_cap_applies_before_json_or_sdk(academic_site,monkeypatch,chunks):
    s=academic_site;closed,requests=fake_stream(s,monkeypatch,chunks)
    with pytest.raises(ValueError,match='^academic_transport_response_limit$'):
        s.transport._http('PUT','https://rag.invalid/path',b'{}',{},16384)
    assert len(closed)==len(requests)==1


def test_exact_receipt_cap_and_read_error_both_close_without_retry(academic_site,monkeypatch):
    s=academic_site;closed,requests=fake_stream(s,monkeypatch,[b'x'*16384])
    assert len(s.transport._http('PUT','https://rag.invalid/path',b'{}',{},16384)[1])==16384
    assert len(closed)==len(requests)==1
    closed,requests=fake_stream(s,monkeypatch,[b'x'],broken=True)
    with pytest.raises(httpx.ReadError):s.transport._http('PUT','https://rag.invalid/path',b'{}',{},16384)
    assert len(closed)==len(requests)==1


def test_raw_duplicate_headers_are_not_collapsed_before_verification(academic_site,monkeypatch):
    s=academic_site;closed,requests=fake_stream(s,monkeypatch,[b'{}'],headers=[('Signature','one'),('signature','one')])
    with pytest.raises(ValueError,match='^academic_transport_duplicate_header$'):
        s.transport._http('PUT','https://rag.invalid/path',b'{}',{},16384)
    assert len(closed)==len(requests)==1


@contextmanager
def owned_loopback_connect(monkeypatch,port):
    """Only this already-bound AF_INET listener; never undo the portable guard."""
    assert type(port) is int and 1<=port<=65535
    previous=socket.socket.connect
    untouched=(socket.socket.connect_ex,socket.socket.sendto,socket.getaddrinfo)
    original=_socket.socket.connect
    def bounded(sock,address):
        if (sock.family!=socket.AF_INET or sock.type!=socket.SOCK_STREAM
                or type(address) is not tuple or len(address)!=2 or address[0]!='127.0.0.1'
                or type(address[1]) is not int or address[1]!=port):
            raise AssertionError('only owned TLS loopback listener is permitted')
        return original(sock,address)
    try:
        with monkeypatch.context() as scoped:
            scoped.setattr(socket.socket,'connect',bounded)
            yield bounded
    finally:
        assert socket.socket.connect is previous
        assert (socket.socket.connect_ex,socket.socket.sendto,socket.getaddrinfo)==untouched


def test_owned_loopback_exception_cannot_enable_other_network_ports_or_dns(monkeypatch):
    previous=socket.socket.connect
    with socket.socket(socket.AF_INET,socket.SOCK_STREAM) as listener:
        listener.bind(('127.0.0.1',0));listener.listen(1)
        port=listener.getsockname()[1]
        fake=NS(family=socket.AF_INET,type=socket.SOCK_STREAM)
        with owned_loopback_connect(monkeypatch,port) as bounded:
            # Fake sockets make even a broken predicate unable to send packets;
            # only the actual TLS client below exercises the native descriptor.
            other=1 if port==65535 else port+1
            for address in [('192.0.2.1',port),('127.0.0.2',port),('localhost',port),
                    ('127.0.0.1',other),('127.0.0.1',str(port)),['127.0.0.1',port],('127.0.0.1',)]:
                with pytest.raises(AssertionError,match='^only owned TLS loopback listener is permitted$'):
                    bounded(fake,address)
            for candidate in [NS(family=socket.AF_INET6,type=socket.SOCK_STREAM),
                    NS(family=socket.AF_INET,type=socket.SOCK_DGRAM)]:
                with pytest.raises(AssertionError,match='^only owned TLS loopback listener is permitted$'):
                    bounded(candidate,('127.0.0.1',port))
            with pytest.raises(AssertionError,match='network disabled in portable bridge tests'):
                socket.socket.connect_ex(fake,('127.0.0.1',port))
            with pytest.raises(AssertionError,match='network disabled in portable bridge tests'):
                socket.socket.sendto(fake,b'x',('127.0.0.1',port))
            with pytest.raises(AssertionError,match='network disabled in portable bridge tests'):
                socket.getaddrinfo('localhost',port)
        assert socket.socket.connect is previous
        with pytest.raises(RuntimeError,match='^synthetic fixture unwind$'):
            with owned_loopback_connect(monkeypatch,port):
                raise RuntimeError('synthetic fixture unwind')
        assert socket.socket.connect is previous


def tls_contexts(tmp_path):
    # Ephemeral synthetic CA/key generated only inside Root's offline Compose.
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    key=ec.generate_private_key(ec.SECP256R1())
    subject=x509.Name([x509.NameAttribute(NameOID.COMMON_NAME,'localhost')])
    now=datetime.now(timezone.utc)
    cert=(x509.CertificateBuilder().subject_name(subject).issuer_name(subject)
        .public_key(key.public_key()).serial_number(x509.random_serial_number())
        .not_valid_before(now-timedelta(minutes=1)).not_valid_after(now+timedelta(hours=1))
        .add_extension(x509.BasicConstraints(ca=True,path_length=None),critical=True)
        .add_extension(x509.SubjectAlternativeName([x509.DNSName('localhost'),
            x509.IPAddress(ipaddress.ip_address('127.0.0.1'))]),critical=False).sign(key,hashes.SHA256()))
    ca=tmp_path/'synthetic-ca.pem';private=tmp_path/'synthetic-key.pem'
    ca.write_bytes(cert.public_bytes(serialization.Encoding.PEM));ca.chmod(0o600)
    private.write_bytes(key.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption()));private.chmod(0o600)
    server=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER);server.load_cert_chain(ca,private)
    client=ssl.create_default_context(cafile=str(ca))
    return server,client


@pytest.mark.parametrize('mode',['slow-headers','drip-body','handshake','positive','peer-close'])
def test_real_tls_cooperative_deadline_closes_socket_once_without_retry(academic_site,monkeypatch,tmp_path,mode):
    t=academic_site.transport;server_tls,client_tls=tls_contexts(tmp_path)
    monkeypatch.setattr(t,'HTTP_SECONDS',0.18)
    monkeypatch.setattr(t,'CONNECT_SECONDS',0.06)
    async def exercise():
        tasks=set();connections=[];closed=asyncio.Event();failures=[]
        async def serve(reader,writer):
            task=asyncio.current_task();tasks.add(task);connections.append(writer)
            drip=None
            try:
                if mode=='handshake':
                    # Plain TCP accepts ClientHello but never provides TLS handshake.
                    assert await reader.read(4096)
                    assert await reader.read()==b''
                else:
                    await reader.readuntil(b'\r\n\r\n')
                    if mode=='peer-close':return
                    if mode=='positive':
                        writer.write(b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}');await writer.drain()
                        assert await reader.read()==b''
                    else:
                        if mode=='slow-headers':
                            writer.write(b'HTTP/1.1 200 OK\r\nX-Slow: ');await writer.drain()
                        if mode=='drip-body':
                            writer.write(b'HTTP/1.1 200 OK\r\nContent-Length: 999999\r\n\r\n');await writer.drain()
                        async def send():
                            while True:
                                writer.write(b'x');await writer.drain();await asyncio.sleep(0.015)
                        drip=asyncio.create_task(send())
                        assert await reader.read()==b''
            except (ConnectionError,ssl.SSLError,asyncio.IncompleteReadError):
                # Cancellation may close TLS via reset rather than close_notify.
                pass
            except Exception as error:failures.append(type(error).__name__)
            finally:
                if drip:
                    drip.cancel();await asyncio.gather(drip,return_exceptions=True)
                writer.close()
                try:await writer.wait_closed()
                except (ConnectionError,ssl.SSLError):pass
                tasks.discard(task);closed.set()
        server=await asyncio.start_server(serve,'127.0.0.1',0,ssl=None if mode=='handshake' else server_tls)
        port=server.sockets[0].getsockname()[1]
        baseline_tasks=set(asyncio.all_tasks())
        with owned_loopback_connect(monkeypatch,port):
            start=time.monotonic();result=None
            try:
                if mode=='positive':
                    result=await t._http_async('GET',f'https://127.0.0.1:{port}/',b'',{},16384,tls_verify=client_tls)
                    assert result[0]==200 and result[1]==b'{}'
                else:
                    expected=(httpx.RemoteProtocolError if mode=='peer-close' else
                        httpx.ConnectTimeout if mode=='handshake' else TimeoutError)
                    with pytest.raises(expected):
                        await t._http_async('GET',f'https://127.0.0.1:{port}/',b'',{},16384,tls_verify=client_tls)
                    assert result is None  # no ACK or automatic resubmission
                elapsed=time.monotonic()-start
                await asyncio.wait_for(closed.wait(),1.5)
                assert len(connections)==1 and not tasks and not failures
                assert not(asyncio.all_tasks()-baseline_tasks)
                assert elapsed<2.0  # local cooperative I/O+cleanup, NOT arbitrary DNS hard bound
                if mode in {'slow-headers','drip-body'}:assert elapsed>=0.12
                if mode=='handshake':assert elapsed>=0.04  # exception type proves connect, not outer timeout
            finally:
                # Failure cleanup cannot run before the EOF/task assertions above
                # or turn a client leak into a passing test. Server.wait_closed
                # waits for ALL accepted clients on CPython 3.12: close them first.
                server.close()
                for writer in connections:
                    writer.close();writer.transport.abort()
                pending=tuple(tasks)
                for task in pending:task.cancel()
                if pending:
                    await asyncio.wait_for(asyncio.gather(*pending,return_exceptions=True),1.5)
                await asyncio.wait_for(server.wait_closed(),1.5)
    asyncio.run(exercise())


def test_sync_wrapper_refuses_existing_loop_before_creating_coroutine_or_http(academic_site,monkeypatch):
    t=academic_site.transport
    monkeypatch.setattr(t,'_http_async',lambda *a,**kw:pytest.fail('no coroutine or HTTP may start'))
    async def call():
        with pytest.raises(ValueError,match='^academic_transport_running_loop$'):
            t._http('PUT','https://rag.invalid/path',b'{}',{},16384)
    asyncio.run(call())


def test_core_auth_outbox_and_no_paid_or_impersonation_calls_are_preserved():
    root=Path(__file__).parents[1]/'raven_chat_bridge'
    for name in ('full_file_transport.py','full_academic_outbox.py'):
        tree=ast.parse((root/name).read_text())
        calls=[node.func.attr for node in ast.walk(tree) if isinstance(node,ast.Call) and isinstance(node.func,ast.Attribute)]
        assert not set(calls)&{'set_user','acknowledge_withdrawal','record_index_ready'}
        assert not any(isinstance(node,ast.ImportFrom) and node.module and node.module.startswith(('scr','modal')) for node in ast.walk(tree))
    source=(root/'full_file_transport.py').read_text()
    assert 'DNS/executor/cleanup' in source and 'trust_env=False' in source
    assert 'SIGALRM' not in source and 'Thread' not in source
