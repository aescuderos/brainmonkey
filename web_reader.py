"""Read approved public web pages without allowing access to local networks."""

import http.client
import ipaddress
import socket
import ssl
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit, urlunsplit


MAX_BYTES = 4_000_000
MAX_TEXT = 6000
MAX_REDIRECTS = 5


class HttpStatusError(ValueError):
    def __init__(self, status, host, *, previously_blocked=False):
        self.status = status
        self.host = host
        message = (f"The domain returned HTTP {status} earlier in this request; not retried."
                   if previously_blocked else f"The page returned HTTP {status}.")
        super().__init__(message)


def parse_public_url(url):
    if not isinstance(url, str) or not url or len(url) > 2048:
        raise ValueError("The URL must contain 1 to 2048 characters.")
    if any(ord(c) < 32 or ord(c) == 127 for c in url):
        raise ValueError("The URL contains control characters.")
    try:
        parsed = urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError("Only HTTP and HTTPS URLs are supported.")
        if parsed.username is not None or parsed.password is not None:
            raise ValueError("Credentials in URLs are not supported.")
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        if port != (443 if parsed.scheme == "https" else 80):
            raise ValueError("Only standard web ports are supported.")
        host = parsed.hostname.rstrip(".").encode("idna").decode("ascii").lower()
        if not host or host == "localhost" or host.endswith((".localhost", ".local")):
            raise ValueError("Local addresses are not allowed.")
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            if not address.is_global:
                raise ValueError("Private or reserved addresses are not allowed.")
        return parsed, host, port
    except (UnicodeError, ValueError) as exc:
        raise ValueError(f"URL not allowed: {exc}") from exc


def public_addresses(host, port):
    addresses = []
    for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM):
        address = info[4][0]
        if not ipaddress.ip_address(address).is_global:
            raise ValueError("The domain resolves to a private or reserved address.")
        if address not in addresses:
            addresses.append(address)
    if not addresses:
        raise ValueError("No addresses are available for this domain.")
    return addresses


def request_page(parsed, host, port):
    addresses = public_addresses(host, port)
    target = urlunsplit(("", "", parsed.path or "/", parsed.query, ""))
    host_header = f"[{host}]" if ":" in host else host
    last_error = None
    for address in addresses:
        connection = http.client.HTTPConnection(host, port, timeout=15)
        try:
            connection.sock = socket.create_connection((address, port), timeout=15)
            if parsed.scheme == "https":
                connection.sock = ssl.create_default_context().wrap_socket(
                    connection.sock, server_hostname=host
                )
            connection.request("GET", target, headers={
                "Host": host_header,
                "User-Agent": "Mozilla/5.0 (compatible; BrainMonkey/1.0)",
                "Accept": "text/html,application/xhtml+xml,text/plain",
                "Connection": "close",
            })
            response = connection.getresponse()
            status, headers = response.status, response.headers
            if status in (301, 302, 303, 307, 308):
                return status, headers, b""
            if status != 200:
                raise HttpStatusError(status, host)
            content_type = headers.get_content_type()
            if content_type not in ("text/html", "application/xhtml+xml", "text/plain"):
                raise ValueError(f"Unsupported page format: {content_type}.")
            body = response.read(MAX_BYTES + 1)
            return status, headers, body
        except (OSError, http.client.HTTPException) as exc:
            last_error = exc
        finally:
            connection.close()
    raise OSError(f"Could not connect to {host}: {last_error}")


class PageText(HTMLParser):
    IGNORED = {"script", "style", "noscript", "svg", "nav", "footer", "header", "form"}
    BREAKS = {"p", "div", "br", "li", "h1", "h2", "h3", "h4", "article", "section"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.ignored = []
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag in self.IGNORED:
            self.ignored.append(tag)
        elif not self.ignored and tag in self.BREAKS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if self.ignored and tag == self.ignored[-1]:
            self.ignored.pop()
        elif not self.ignored and tag in self.BREAKS:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.ignored:
            self.parts.append(data)

    def text(self):
        return "\n".join(line for line in (
            " ".join(line.split()) for line in "".join(self.parts).splitlines()
        ) if line)


def read_page(url, authorize):
    """Fetch a page, asking for permission for each new redirect domain."""
    approved = set()
    for _ in range(MAX_REDIRECTS + 1):
        parsed, host, port = parse_public_url(url)
        if host not in approved:
            if not authorize(host, url):
                raise PermissionError(f"Access denied for {host}.")
            approved.add(host)
        status, headers, body = request_page(parsed, host, port)
        if status in (301, 302, 303, 307, 308):
            location = headers.get("Location")
            if not location:
                raise ValueError("The redirect has no destination URL.")
            url = urljoin(url, location)
            continue
        byte_limit_reached = len(body) > MAX_BYTES
        charset = headers.get_content_charset() or "utf-8"
        text = body[:MAX_BYTES].decode(charset, errors="replace")
        if headers.get_content_type() != "text/plain":
            parser = PageText()
            parser.feed(text)
            text = parser.text()
        if not text.strip():
            suffix = " within the read limit" if byte_limit_reached else ""
            raise ValueError(f"The page contains no readable text{suffix}.")
        return {
            "url": url, "content": text[:MAX_TEXT],
            "truncated": byte_limit_reached or len(text) > MAX_TEXT,
            "byte_limit_reached": byte_limit_reached,
        }
    raise ValueError("The page exceeded the redirect limit.")
