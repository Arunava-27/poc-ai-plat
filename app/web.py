"""Fetch one web page as plain text.

Only http and https, only public addresses (never this machine or the local network), no cookies,
no stored credentials, no system proxy. The address that was checked is the address connected to.
"""
import http.client
import ipaddress
import re
import socket
import ssl
import time
import urllib.parse
from html.parser import HTMLParser

MAX_BYTES = 2_000_000
MAX_REDIRECTS = 5
MAX_LINKS = 25
TIMEOUT = 20
HEADERS = {"User-Agent": "text-fetcher/1.0", "Accept": "text/html,text/plain,application/json;q=0.9,*/*;q=0.5",
           "Accept-Encoding": "identity", "Connection": "close"}
TEXT_TYPES = ("text/", "application/json", "application/xml", "application/xhtml", "application/javascript")


class FetchError(Exception):
    pass


def tidy_url(url):
    """The address as it will be requested, which is also what the user is asked to approve."""
    url = url.strip()
    if "://" not in url:
        url = "https://" + url
    if any(c.isspace() or not c.isprintable() for c in url):
        raise FetchError("An address cannot contain spaces or control characters.")
    try:
        parts = urllib.parse.urlsplit(url)
        parts.port  # raises if the port is nonsense
    except ValueError as e:
        raise FetchError(f"Not a valid address: {e}") from e
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise FetchError("Only http and https addresses can be fetched.")
    if parts.username is not None or parts.password is not None:
        raise FetchError("Addresses containing a user name or password are not fetched.")
    return urllib.parse.urlunsplit(parts._replace(fragment=""))


def is_public(address):
    ip = ipaddress.ip_address(address.split("%")[0])
    if ip.version == 6:
        inner = ip.ipv4_mapped or ip.sixtofour
        if not inner and ip in ipaddress.ip_network("64:ff9b::/96"):
            inner = ipaddress.ip_address(int(ip) & 0xFFFFFFFF)
        if inner:
            ip = inner
    return ip.is_global and not ip.is_multicast


def connect_public(host, port, timeout):
    """A socket to host, refused if any of its addresses is not a public one."""
    found = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    if not all(is_public(entry[4][0]) for entry in found):
        raise FetchError(f"{host} is on this machine or the local network, so it is not fetched.")
    error = OSError(f"no address for {host}")
    for family, kind, protocol, _, address in found:
        sock = socket.socket(family, kind, protocol)
        sock.settimeout(timeout)
        try:
            sock.connect(address)
            return sock
        except OSError as e:
            sock.close()
            error = e
    raise error


class _Plain(http.client.HTTPConnection):
    def connect(self):
        self.sock = connect_public(self.host, self.port, self.timeout)


class _Secure(http.client.HTTPSConnection):
    def connect(self):
        sock = connect_public(self.host, self.port, self.timeout)
        self.sock = ssl.create_default_context().wrap_socket(sock, server_hostname=self.host)


def request(url):
    """One request, without following redirects. Returns (status, headers, body, cut short)."""
    parts = urllib.parse.urlsplit(url)
    connection = (_Secure if parts.scheme == "https" else _Plain)(parts.hostname, parts.port, timeout=TIMEOUT)
    path = urllib.parse.quote(parts.path or "/", safe="/%:@!$&'()*+,;=-._~")
    if parts.query:
        path += "?" + urllib.parse.quote(parts.query, safe="/%:@!$&'()*+,;=-._~?")
    deadline = time.monotonic() + TIMEOUT
    try:
        connection.request("GET", path, headers=HEADERS)
        response = connection.getresponse()
        body = b""
        while len(body) <= MAX_BYTES:
            if time.monotonic() > deadline:
                raise FetchError("The page took too long to arrive.")
            piece = response.read1(65536)
            if not piece:
                break
            body += piece
        return response.status, response.headers, body[:MAX_BYTES], len(body) > MAX_BYTES
    except (OSError, ValueError, http.client.HTTPException) as e:
        raise FetchError(f"Could not fetch {parts.hostname}: {e}") from e
    finally:
        connection.close()


def fetch(url, may_follow):
    """The page at url as text. may_follow(new_url) is asked before a redirect to another site."""
    url = tidy_url(url)
    for _ in range(MAX_REDIRECTS + 1):
        status, headers, body, cut = request(url)
        target = headers.get("Location")
        if status in (301, 302, 303, 307, 308) and target:
            new = tidy_url(urllib.parse.urljoin(url, target))
            old_host, new_host = (urllib.parse.urlsplit(u).hostname for u in (url, new))
            if old_host != new_host and not may_follow(new):
                raise FetchError(f"Not followed: the page redirects to {new}")
            url = new
            continue
        if status >= 400:
            raise FetchError(f"The site answered with HTTP {status}.")
        kind = headers.get_content_type()
        if not kind.startswith(TEXT_TYPES):
            raise FetchError(f"Not a text page (it is {kind}).")
        text = decode(body, headers.get_content_charset())
        if "html" in kind:
            text = html_to_text(text, url)
        if cut:
            text += "\n[the page was longer than the download limit]"
        return text.strip() or "(the page has no readable text; it may need JavaScript)"
    raise FetchError("Too many redirects.")


def decode(body, charset):
    try:
        return body.decode(charset or "utf-8", errors="replace")
    except LookupError:
        return body.decode("utf-8", errors="replace")


class _Reader(HTMLParser):
    HIDDEN = {"script", "style", "noscript", "svg", "template", "iframe", "nav", "aside"}
    BLOCKS = {"p", "div", "br", "li", "tr", "table", "ul", "ol", "section", "article", "header", "footer",
              "main", "pre", "blockquote", "title", "h1", "h2", "h3", "h4", "h5", "h6", "dt", "dd"}

    def __init__(self, base):
        super().__init__(convert_charrefs=True)
        self.base, self.parts, self.links = base, [], {}
        self.hidden = self.pre = 0
        self.href, self.label = None, []
        self.main_tag, self.depth, self.main_from, self.main_to = None, 0, 0, None

    def handle_starttag(self, tag, attrs):
        if self.main_tag is None and (tag == "main" or dict(attrs).get("role") == "main"):
            self.main_tag, self.main_from = tag, len(self.parts)
        self.depth += tag == self.main_tag
        if tag in self.HIDDEN:
            self.hidden += 1
        elif tag in self.BLOCKS:
            self.parts.append("\n")
            self.pre += tag == "pre"
            if tag == "li":
                self.parts.append("- ")
            elif len(tag) == 2 and tag[0] == "h" and tag[1].isdigit():
                self.parts.append("#" * int(tag[1]) + " ")
        elif tag == "a":
            self.href, self.label = dict(attrs).get("href"), []
        elif tag in ("td", "th"):
            self.parts.append("  ")

    def handle_endtag(self, tag):
        if tag == self.main_tag and self.main_to is None:
            self.depth -= 1
            if not self.depth:
                self.main_to = len(self.parts)
        if tag in self.HIDDEN:
            self.hidden = max(0, self.hidden - 1)
        elif tag in self.BLOCKS:
            self.parts.append("\n")
            self.pre = max(0, self.pre - (tag == "pre"))
        elif tag == "a" and self.href:
            label = " ".join("".join(self.label).split())
            try:
                link = urllib.parse.urljoin(self.base, self.href).split("#")[0]
            except ValueError:
                link = ""
            if label and link.startswith(("http://", "https://")) and link != self.base:
                self.links.setdefault(link, label[:80])
            self.href = None

    def handle_data(self, data):
        if self.hidden:
            return
        if not self.pre:
            data = re.sub(r"\s+", " ", data)
        self.parts.append(data)
        if self.href:
            self.label.append(data)


def tidy(parts):
    lines = (line.rstrip() for line in "".join(parts).split("\n"))
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def html_to_text(html, base):
    reader = _Reader(base)
    reader.feed(html)
    reader.close()
    text = tidy(reader.parts)
    if reader.main_tag:  # where a page marks its content, leave out the menus around it
        content = tidy(reader.parts[reader.main_from:reader.main_to])
        if len(content) > 200:
            text = content
    if reader.links:
        text += "\n\nLinks on this page:\n" + "\n".join(
            f"- {label}: {link}" for link, label in list(reader.links.items())[:MAX_LINKS])
    return text
