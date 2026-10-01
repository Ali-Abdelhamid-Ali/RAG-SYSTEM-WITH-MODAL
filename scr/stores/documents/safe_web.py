"""Pinned-DNS, bounded web fetching for user-supplied web imports."""

from __future__ import annotations

import http.client
import ipaddress
import socket
import ssl
from dataclasses import dataclass
from urllib.parse import urlparse

from bs4 import BeautifulSoup
from langchain_core.documents import Document

from scr.helper import MAX_WEB_RESPONSE_BYTES, WEB_FETCH_TIMEOUT_SECONDS


class SafeWebFetchError(ValueError):
    """A safe client-facing error; never include a fetched document body."""


@dataclass(frozen=True)
class PublicUrl:
    scheme: str
    hostname: str
    port: int
    path_and_query: str
    host_header: str
    addresses: tuple[str, ...]


def validate_public_url(url: str) -> PublicUrl:
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise SafeWebFetchError("Web input must be an absolute http:// or https:// URL")
    if parsed.username or parsed.password or parsed.hostname.lower() == "localhost":
        raise SafeWebFetchError("Local or credentialed URLs are not allowed")
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError as error:
        raise SafeWebFetchError("Web URL has an invalid port") from error
    if port not in {80, 443}:
        raise SafeWebFetchError("Web URLs may use only ports 80 or 443")
    try:
        resolved = socket.getaddrinfo(parsed.hostname, port, type=socket.SOCK_STREAM)
    except socket.gaierror as error:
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
    host_header = parsed.hostname
    if (parsed.scheme == "http" and port != 80) or (parsed.scheme == "https" and port != 443):
        host_header = f"{host_header}:{port}"
    return PublicUrl(
        scheme=parsed.scheme,
        hostname=parsed.hostname,
        port=port,
        path_and_query=(parsed.path or "/") + (f"?{parsed.query}" if parsed.query else ""),
        host_header=host_header,
        addresses=tuple(addresses),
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


def load_public_webpage(url: str) -> list[Document]:
    """Fetch one public page without redirects and with a pinned DNS result."""
    target = validate_public_url(url)
    last_error: Exception | None = None
    for address in target.addresses:
        connection: http.client.HTTPConnection
        if target.scheme == "https":
            connection = _PinnedHTTPSConnection(
                hostname=target.hostname,
                connect_ip=address,
                port=target.port,
                timeout=WEB_FETCH_TIMEOUT_SECONDS,
            )
        else:
            connection = _PinnedHTTPConnection(
                hostname=target.hostname,
                connect_ip=address,
                port=target.port,
                timeout=WEB_FETCH_TIMEOUT_SECONDS,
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
            response = connection.getresponse()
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
            content_type = (response.getheader("Content-Type") or "").lower()
            if content_type and not (content_type.startswith("text/") or "html" in content_type):
                raise SafeWebFetchError("Web response is not a text or HTML document")
            body = response.read(MAX_WEB_RESPONSE_BYTES + 1)
            if len(body) > MAX_WEB_RESPONSE_BYTES:
                raise SafeWebFetchError("Web response exceeds MAX_WEB_RESPONSE_BYTES")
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
        except (OSError, ssl.SSLError, http.client.HTTPException) as error:
            last_error = error
        finally:
            connection.close()
    raise SafeWebFetchError("Web page could not be fetched from a public address") from last_error
