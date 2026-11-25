"""Offline contracts for the bounded public-web document loader."""

from __future__ import annotations

from email.message import Message
import pytest

from scr.stores.documents import safe_web


class _Response:
    def __init__(self, status: int, body: bytes, headers: dict[str, str] | None = None) -> None:
        self.status = status
        self._body = body
        self._headers = headers if headers is not None else {"Content-Type": "text/html; charset=utf-8"}
        self.headers = Message()
        for key, value in self._headers.items():
            self.headers[key] = value
        self.read_limits: list[int] = []
        self._offset = 0

    def getheader(self, name: str) -> str | None:
        return self._headers.get(name)

    def read(self, limit: int) -> bytes:
        self.read_limits.append(limit)
        chunk = self._body[self._offset:self._offset + limit]
        self._offset += len(chunk)
        return chunk


class _Connection:
    instances: list["_Connection"] = []
    response: _Response | None = None
    connect_error: OSError | None = None

    def __init__(self, **kwargs: object) -> None:
        self.kwargs = kwargs
        self.requests: list[tuple[str, str, dict[str, str]]] = []
        self.closed = False
        self.socket_timeouts: list[float] = []
        self.sock = type("Socket", (), {"settimeout": lambda inner, value: self.socket_timeouts.append(value)})()
        self.__class__.instances.append(self)

    def request(self, method: str, path: str, headers: dict[str, str]) -> None:
        self.requests.append((method, path, headers))
        if self.__class__.connect_error:
            raise self.__class__.connect_error

    def getresponse(self) -> _Response:
        assert self.__class__.response is not None
        return self.__class__.response

    def close(self) -> None:
        self.closed = True


@pytest.fixture(autouse=True)
def _reset_connection() -> None:
    _Connection.instances.clear()
    _Connection.response = None
    _Connection.connect_error = None


def _public_target(*addresses: str) -> safe_web.PublicUrl:
    return safe_web.PublicUrl(
        scheme="http",
        hostname="public.example",
        port=80,
        path_and_query="/course?topic=heart",
        host_header="public.example",
        addresses=addresses,
    )


def test_validate_public_url_rejects_private_and_mixed_dns_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        safe_web.socket,
        "getaddrinfo",
        lambda *_args, **_kwargs: [(None, None, None, None, ("93.184.216.34", 80)), (None, None, None, None, ("127.0.0.1", 80))],
    )

    with pytest.raises(safe_web.SafeWebFetchError, match="public IP"):
        safe_web.validate_public_url("https://public.example/lesson")


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "https://user:pass@public.example/lesson",
        "http://localhost/lesson",
        "https://public.example:8443/lesson",
    ],
)
def test_validate_public_url_rejects_non_public_url_forms(url: str) -> None:
    with pytest.raises(safe_web.SafeWebFetchError):
        safe_web.validate_public_url(url)


@pytest.mark.parametrize(
    "url",
    [
        "https://[broken",
        "https://public.example/\ud800",
        "https://public.example/\x00notes",
        "https://public.example/مادة",
    ],
)
def test_validate_public_url_turns_malformed_or_surrogate_input_into_a_safe_error(url: str) -> None:
    """Malformed request targets must not leak a parser or resolver exception."""

    with pytest.raises(safe_web.SafeWebFetchError):
        safe_web.validate_public_url(url)


def test_validate_public_url_pins_all_public_dns_addresses(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        safe_web.socket,
        "getaddrinfo",
        lambda *_args, **_kwargs: [
            (None, None, None, None, ("93.184.216.34", 443)),
            (None, None, None, None, ("2606:2800:220:1:248:1893:25c8:1946", 443)),
            (None, None, None, None, ("93.184.216.34", 443)),
        ],
    )

    target = safe_web.validate_public_url("https://public.example/course?q=1")

    assert target.addresses == ("93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946")
    assert target.host_header == "public.example"
    assert target.path_and_query == "/course?q=1"


def test_load_public_webpage_uses_pinned_address_bounded_read_and_extracts_text(monkeypatch: pytest.MonkeyPatch) -> None:
    response = _Response(
        200,
        b"<html><head><style>hidden</style><script>unsafe()</script></head><body><h1>Heart lesson</h1><p>Red cells carry oxygen.</p></body></html>",
        {"Content-Type": "text/html; charset=utf-8"},
    )
    _Connection.response = response
    monkeypatch.setattr(safe_web, "validate_public_url", lambda _url: _public_target("93.184.216.34"))
    monkeypatch.setattr(safe_web, "_PinnedHTTPConnection", _Connection)

    documents = safe_web.load_public_webpage("http://public.example/course?topic=heart")

    assert len(documents) == 1
    assert documents[0].metadata == {"source": "http://public.example/course?topic=heart", "pinned_ip": "93.184.216.34"}
    assert "Heart lesson" in documents[0].page_content
    assert "Red cells carry oxygen." in documents[0].page_content
    assert "unsafe" not in documents[0].page_content
    assert response.read_limits == [safe_web._WEB_READ_CHUNK_BYTES, safe_web._WEB_READ_CHUNK_BYTES]
    connection = _Connection.instances[0]
    assert connection.kwargs["connect_ip"] == "93.184.216.34"
    assert connection.requests == [("GET", "/course?topic=heart", {"Host": "public.example", "Accept": "text/html, text/plain;q=0.9", "User-Agent": "RAG-System-Web-Importer/1.0"})]
    assert connection.closed


@pytest.mark.parametrize(
    ("status", "headers", "body", "message"),
    [
        (302, {}, b"", "redirects"),
        (200, {"Content-Type": "application/pdf"}, b"%PDF", "not a text"),
        (200, {}, b"plain but undeclared", "not a text"),
        (200, {"Content-Type": "text/css"}, b"body { color: red; }", "not a text"),
        (200, {"Content-Type": "text/plain", "Content-Disposition": "attachment; filename=notes.txt"}, b"download", "downloads"),
        (200, {"Content-Type": "text/plain", "Content-Length": "not-a-size"}, b"text", "invalid Content-Length"),
        (200, {"Content-Type": "text/plain", "Content-Length": str(safe_web.MAX_WEB_RESPONSE_BYTES + 1)}, b"", "exceeds"),
        (200, {"Content-Type": "text/plain"}, b"x" * (safe_web.MAX_WEB_RESPONSE_BYTES + 1), "exceeds"),
    ],
)
def test_load_public_webpage_rejects_redirects_invalid_types_and_oversized_responses(
    monkeypatch: pytest.MonkeyPatch, status: int, headers: dict[str, str], body: bytes, message: str
) -> None:
    _Connection.response = _Response(status, body, headers)
    monkeypatch.setattr(safe_web, "validate_public_url", lambda _url: _public_target("93.184.216.34"))
    monkeypatch.setattr(safe_web, "_PinnedHTTPConnection", _Connection)

    with pytest.raises(safe_web.SafeWebFetchError, match=message):
        safe_web.load_public_webpage("http://public.example/course")

    assert _Connection.instances[0].closed


def test_load_public_webpage_tries_next_pinned_public_address_after_transport_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FailFirstConnection(_Connection):
        def request(self, method: str, path: str, headers: dict[str, str]) -> None:
            super().request(method, path, headers)
            if self.kwargs["connect_ip"] == "93.184.216.34":
                raise OSError("synthetic connection failure")

    _FailFirstConnection.response = _Response(200, b"<p>Public lesson</p>")
    monkeypatch.setattr(safe_web, "validate_public_url", lambda _url: _public_target("93.184.216.34", "93.184.216.35"))
    monkeypatch.setattr(safe_web, "_PinnedHTTPConnection", _FailFirstConnection)

    documents = safe_web.load_public_webpage("http://public.example/course")

    assert documents[0].metadata["pinned_ip"] == "93.184.216.35"
    assert [item.kwargs["connect_ip"] for item in _FailFirstConnection.instances] == ["93.184.216.34", "93.184.216.35"]
    assert all(item.closed for item in _FailFirstConnection.instances)


def test_load_public_webpage_uses_one_decreasing_deadline_across_chunked_body_reads(
    monkeypatch: pytest.MonkeyPatch
) -> None:
    _Connection.response = _Response(200, b"<p>" + b"x" * (safe_web._WEB_READ_CHUNK_BYTES + 4) + b"</p>")
    times = iter((0.0, 0.0, 0.0, 0.0, 0.0, 1.0, 3.0, 4.0))
    monkeypatch.setattr(safe_web, "monotonic", lambda: next(times))
    monkeypatch.setattr(safe_web, "validate_public_url", lambda _url: _public_target("93.184.216.34"))
    monkeypatch.setattr(safe_web, "_PinnedHTTPConnection", _Connection)

    safe_web.load_public_webpage("http://public.example/course")

    # The first two body reads receive the shrinking total budget, rather
    # than each slow chunk resetting a ten-second socket timeout.
    assert _Connection.instances[0].socket_timeouts[:2] == [9.0, 7.0]


def test_load_public_webpage_rejects_a_slow_chunked_body_at_the_total_deadline(
    monkeypatch: pytest.MonkeyPatch
) -> None:
    _Connection.response = _Response(200, b"<p>" + b"x" * (safe_web._WEB_READ_CHUNK_BYTES + 4) + b"</p>")
    times = iter((0.0, 0.0, 9.9, 10.1))
    monkeypatch.setattr(safe_web, "monotonic", lambda: next(times))
    monkeypatch.setattr(safe_web, "validate_public_url", lambda _url: _public_target("93.184.216.34"))
    monkeypatch.setattr(safe_web, "_PinnedHTTPConnection", _Connection)

    with pytest.raises(safe_web.SafeWebFetchError, match="total timeout"):
        safe_web.load_public_webpage("http://public.example/course")
    assert _Connection.instances[0].closed


def test_body_reads_available_bytes_without_waiting_for_chunk_fill(monkeypatch):
    class PartialResponse(_Response):
        def read(self, limit):
            raise AssertionError("buffer-filling read may exceed deadline")
        def read1(self, limit):
            return super().read(min(limit, 1))
    response = PartialResponse(200, b"abc")
    connection = _Connection()
    assert safe_web._read_bounded_body(response=response, connection=connection, deadline=safe_web.monotonic() + 10) == b"abc"


def test_dns_resolution_respects_independent_timeout(monkeypatch):
    import threading
    gate = threading.Event()
    monkeypatch.setattr(safe_web, "validate_public_url", lambda _url: gate.wait(1) or _public_target("93.184.216.34"))
    settings = safe_web.SafeWebSettings(dns_timeout_seconds=0.01, header_timeout_seconds=1, total_timeout_seconds=1)
    try:
        with pytest.raises(safe_web.SafeWebFetchError, match="DNS"):
            safe_web.load_public_webpage("http://public.example", settings=settings)
    finally:
        gate.set()


def test_headers_respect_independent_timeout(monkeypatch):
    import threading
    gate = threading.Event()
    class SlowHeaders(_Connection):
        def getresponse(self):
            gate.wait(1)
            return _Response(200, b"ok")
    monkeypatch.setattr(safe_web, "validate_public_url", lambda _url: _public_target("93.184.216.34"))
    monkeypatch.setattr(safe_web, "_PinnedHTTPConnection", SlowHeaders)
    settings = safe_web.SafeWebSettings(dns_timeout_seconds=1, header_timeout_seconds=0.01, total_timeout_seconds=1)
    try:
        with pytest.raises(safe_web.SafeWebFetchError, match="headers"):
            safe_web.load_public_webpage("http://public.example", settings=settings)
    finally:
        gate.set()


def test_slow_single_body_read_cannot_outlive_total_fetch_deadline(monkeypatch):
    import threading
    gate = threading.Event()
    class SlowBody(_Response):
        def read1(self, _limit):
            gate.wait(0.3)
            return b''
    _Connection.response = SlowBody(200, b'<p>content</p>')
    monkeypatch.setattr(safe_web, 'validate_public_url', lambda _url: _public_target('93.184.216.34'))
    monkeypatch.setattr(safe_web, '_PinnedHTTPConnection', _Connection)
    policy = safe_web.SafeWebSettings(total_timeout_seconds=0.01, dns_timeout_seconds=0.01, header_timeout_seconds=0.01)
    try:
        with pytest.raises(safe_web.SafeWebFetchError, match='body'):
            safe_web.load_public_webpage('http://public.example', settings=policy)
    finally:
        gate.set()
