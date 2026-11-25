"""Pinned-DNS, bounded web fetching for user-supplied web imports."""

from __future__ import annotations

import http.client
import ipaddress
import math
import os
import threading
import socket
import ssl
from dataclasses import dataclass
from time import monotonic
from urllib.parse import urlparse

from bs4 import BeautifulSoup
from langchain_core.documents import Document

from scr.helper import MAX_WEB_RESPONSE_BYTES, WEB_FETCH_TIMEOUT_SECONDS


MAX_WEB_PINNED_ADDRESSES = 4
_WEB_READ_CHUNK_BYTES = 64 * 1024
_WEB_MAX_BLOCKING_OPERATIONS = 8
_dns_slots = threading.BoundedSemaphore(_WEB_MAX_BLOCKING_OPERATIONS)
_header_slots = threading.BoundedSemaphore(_WEB_MAX_BLOCKING_OPERATIONS)
_body_slots = threading.BoundedSemaphore(_WEB_MAX_BLOCKING_OPERATIONS)


class SafeWebFetchError(ValueError):
    """A safe client-facing error; never include a fetched document body."""


@dataclass(frozen=True, slots=True)
class SafeWebSettings:
    total_timeout_seconds: float = WEB_FETCH_TIMEOUT_SECONDS
    dns_timeout_seconds: float = WEB_FETCH_TIMEOUT_SECONDS
    header_timeout_seconds: float = WEB_FETCH_TIMEOUT_SECONDS

    def __post_init__(self):
        for value in (self.total_timeout_seconds, self.dns_timeout_seconds, self.header_timeout_seconds):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not 0 < value <= WEB_FETCH_TIMEOUT_SECONDS:
                raise ValueError("invalid web fetch timeout")

    @classmethod
    def from_environment(cls):
        default = str(WEB_FETCH_TIMEOUT_SECONDS)
        return cls(total_timeout_seconds=float(os.getenv("RAG_WEB_TOTAL_TIMEOUT_SECONDS", default)),
                   dns_timeout_seconds=float(os.getenv("RAG_WEB_DNS_TIMEOUT_SECONDS", default)),
                   header_timeout_seconds=float(os.getenv("RAG_WEB_HEADER_TIMEOUT_SECONDS", default)))


def _bounded_blocking(operation, *, timeout: float, slots, stage: str):
    # DNS and HTTP header parsers can block despite a socket idle timeout.
    # Bound orphaned OS calls as well as elapsed time: a stuck call retains a
    # slot until it really exits, and later calls fail closed when saturated.
    if not slots.acquire(blocking=False):
        raise SafeWebFetchError(f"Web {stage} capacity exhausted")
    completed = threading.Event()
    result = []
    def invoke():
        try:
            result.append((True, operation()))
        except BaseException as error:
            result.append((False, error))
        finally:
            slots.release()
            completed.set()
    try:
        threading.Thread(target=invoke, daemon=True).start()
    except BaseException:
        slots.release()
        raise
    if not completed.wait(timeout):
        raise SafeWebFetchError(f"Web {stage} timeout")
    ok, value = result[0]
    if not ok:
        raise value
    return value


@dataclass(frozen=True)
class PublicUrl:
    scheme: str
    hostname: str
    port: int
    path_and_query: str
    host_header: str
    addresses: tuple[str, ...]


def validate_public_url(url: str) -> PublicUrl:
    if not isinstance(url, str) or not url or any(
        ord(character) < 32 or 0xD800 <= ord(character) <= 0xDFFF for character in url
    ):
        raise SafeWebFetchError("Web input must be an absolute http:// or https:// URL")
    try:
        parsed = urlparse(url)
        hostname = parsed.hostname
    except (ValueError, UnicodeError) as error:
        raise SafeWebFetchError("Web input must be an absolute http:// or https:// URL") from error
    if parsed.scheme not in {"http", "https"} or not hostname:
        raise SafeWebFetchError("Web input must be an absolute http:// or https:// URL")
    path_and_query = (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")
    try:
        hostname.encode("ascii")
        path_and_query.encode("ascii")
    except UnicodeEncodeError as error:
        raise SafeWebFetchError("Web URL must use an ASCII-encoded host and path") from error
    if parsed.username or parsed.password or hostname.lower() == "localhost":
        raise SafeWebFetchError("Local or credentialed URLs are not allowed")
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError as error:
        raise SafeWebFetchError("Web URL has an invalid port") from error
    if port not in {80, 443}:
        raise SafeWebFetchError("Web URLs may use only ports 80 or 443")
    try:
        resolved = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError, ValueError) as error:
        raise SafeWebFetchError("Web host cannot be resolved") from error
    addresses: list[str] = []
    for item in resolved:
        address = item[4][0]
        try:
            ip = ipaddress.ip_address(address)
        except ValueError as error:
            raise SafeWebFetchError("Web host resolved to an invalid IP address") from error
        if not ip.is_global:
            raise SafeWebFetchError("Web URL must resolve only to public IP addresses")
        if address not in addresses:
            addresses.append(address)
    if not addresses:
        raise SafeWebFetchError("Web host cannot be resolved")
    host_header = hostname
    if (parsed.scheme == "http" and port != 80) or (parsed.scheme == "https" and port != 443):
        host_header = f"{host_header}:{port}"
    # A DNS answer can legitimately contain several public records, but trying
    # an unbounded list multiplies the network budget.
    return PublicUrl(
        scheme=parsed.scheme,
        hostname=hostname,
        port=port,
        path_and_query=path_and_query,
        host_header=host_header,
        addresses=tuple(addresses[:MAX_WEB_PINNED_ADDRESSES]),
    )


class _PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, *, hostname: str, connect_ip: str, port: int, timeout: float) -> None:
        super().__init__(hostname, port=port, timeout=timeout)
        self._connect_ip = connect_ip

    def connect(self) -> None:
        self.sock = socket.create_connection((self._connect_ip, self.port), self.timeout)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, *, hostname: str, connect_ip: str, port: int, timeout: float) -> None:
        super().__init__(hostname, port=port, timeout=timeout, context=ssl.create_default_context())
        self._connect_ip = connect_ip
        self._server_hostname = hostname

    def connect(self) -> None:
        raw_socket = socket.create_connection((self._connect_ip, self.port), self.timeout)
        # The TCP target is the previously validated IP, while TLS SNI and
        # certificate validation still use the original hostname.
        self.sock = self._context.wrap_socket(raw_socket, server_hostname=self._server_hostname)


def _remaining_fetch_seconds(*, deadline: float) -> float:
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise SafeWebFetchError("Web fetch exceeded its total timeout")
    return remaining


def _set_connection_timeout(connection: object, *, timeout: float) -> None:
    """Tighten socket reads to the remaining whole-fetch deadline when possible."""

    sock = getattr(connection, "sock", None)
    settimeout = getattr(sock, "settimeout", None)
    if callable(settimeout):
        settimeout(timeout)


def _read_bounded_body(*, response: object, connection: object, deadline: float) -> bytes:
    """Read a finite response in chunks without resetting the total deadline."""

    chunks: list[bytes] = []
    remaining_bytes = MAX_WEB_RESPONSE_BYTES + 1
    while remaining_bytes:
        timeout = _remaining_fetch_seconds(deadline=deadline)
        _set_connection_timeout(connection, timeout=timeout)
        read_available = getattr(response, "read1", None) or response.read
        chunk = read_available(min(_WEB_READ_CHUNK_BYTES, remaining_bytes))
        if not isinstance(chunk, bytes):
            raise SafeWebFetchError("Web response body is invalid")
        if not chunk:
            break
        chunks.append(chunk)
        remaining_bytes -= len(chunk)
    body = b"".join(chunks)
    if len(body) > MAX_WEB_RESPONSE_BYTES:
        raise SafeWebFetchError("Web response exceeds MAX_WEB_RESPONSE_BYTES")
    return body


def load_public_webpage(url: str, *, settings: SafeWebSettings | None = None) -> list[Document]:
    """Fetch one public page without redirects and with a pinned DNS result."""
    policy = settings or SafeWebSettings.from_environment()
    deadline = monotonic() + policy.total_timeout_seconds
    target = _bounded_blocking(lambda: validate_public_url(url), timeout=min(policy.dns_timeout_seconds,
        _remaining_fetch_seconds(deadline=deadline)), slots=_dns_slots, stage="DNS")
    last_error: Exception | None = None
    for address in target.addresses:
        timeout = _remaining_fetch_seconds(deadline=deadline)
        connection: http.client.HTTPConnection
        if target.scheme == "https":
            connection = _PinnedHTTPSConnection(
                hostname=target.hostname,
                connect_ip=address,
                port=target.port,
                timeout=timeout,
            )
        else:
            connection = _PinnedHTTPConnection(
                hostname=target.hostname,
                connect_ip=address,
                port=target.port,
                timeout=timeout,
            )
        try:
            connection.request(
                "GET",
                target.path_and_query,
                headers={
                    "Host": target.host_header,
                    "Accept": "text/html, text/plain;q=0.9",
                    "User-Agent": "RAG-System-Web-Importer/1.0",
                },
            )
            response = _bounded_blocking(connection.getresponse, timeout=min(policy.header_timeout_seconds,
                _remaining_fetch_seconds(deadline=deadline)), slots=_header_slots, stage="headers")
            if 300 <= response.status < 400:
                # Redirects are rejected rather than followed; this prevents a
                # public URL from redirecting the importer to a private service.
                raise SafeWebFetchError("Web redirects are not allowed")
            if response.status < 200 or response.status >= 300:
                raise SafeWebFetchError("Web server returned an unsuccessful response")
            content_length = response.getheader("Content-Length")
            if content_length:
                try:
                    declared_size = int(content_length)
                except ValueError as error:
                    raise SafeWebFetchError("Web response has an invalid Content-Length") from error
                if declared_size > MAX_WEB_RESPONSE_BYTES:
                    raise SafeWebFetchError("Web response exceeds MAX_WEB_RESPONSE_BYTES")
            disposition = (response.getheader("Content-Disposition") or "").lower()
            if "attachment" in disposition:
                raise SafeWebFetchError("Web downloads are not allowed")
            content_type = (response.getheader("Content-Type") or "").split(";", 1)[0].strip().lower()
            if content_type not in {"text/html", "text/plain"}:
                raise SafeWebFetchError("Web response is not a text or HTML document")
            body = _bounded_blocking(
                lambda: _read_bounded_body(response=response, connection=connection, deadline=deadline),
                timeout=_remaining_fetch_seconds(deadline=deadline), slots=_body_slots, stage="body",
            )
            encoding = response.headers.get_content_charset() or "utf-8"
            try:
                html = body.decode(encoding, errors="replace")
            except LookupError:
                html = body.decode("utf-8", errors="replace")
            soup = BeautifulSoup(html, "html.parser")
            for element in soup(["script", "style", "noscript", "template"]):
                element.decompose()
            text = soup.get_text("\n", strip=True)
            if not text:
                raise SafeWebFetchError("Web page did not contain indexable text")
            return [Document(page_content=text, metadata={"source": url, "pinned_ip": address})]
        except SafeWebFetchError:
            raise
        except (OSError, ssl.SSLError, http.client.HTTPException, UnicodeError) as error:
            last_error = error
        finally:
            connection.close()
    raise SafeWebFetchError("Web page could not be fetched from a public address") from last_error
