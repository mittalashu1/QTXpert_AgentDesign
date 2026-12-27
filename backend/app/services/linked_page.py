"""Read the text of a page that a person links to in Test Design.

Only pages that anyone can open are read. A page behind a sign-in, a page that
needs a browser to show its text, and an address inside a private network are
refused with a message that says what to do instead, so that test cases are
never designed from the address alone.
"""
import asyncio
import html
import ipaddress
import json
import re
import socket
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import parse_qs, urljoin, urlsplit

import httpx

MAX_PAGE_BYTES = 3 * 1024 * 1024
MAX_REDIRECTS = 5
# Less text than this is a loading screen or an empty shell, not a requirement.
MIN_PAGE_CHARS = 120
_TIMEOUT = httpx.Timeout(15.0, connect=6.0)
# The limits above apply to each piece of data. This one applies to the whole link.
MAX_READ_SECONDS = 40
# IPv6 ranges that carry an IPv4 address, which may be a private one.
_IPV4_IN_IPV6 = tuple(ipaddress.ip_network(value) for value in ("::/96", "64:ff9b::/96", "2002::/16"))
_HEADERS = {"User-Agent": "QTXpert/1.0 (requirement import)", "Accept": "text/html,application/json,text/plain;q=0.9"}
_ISSUE_KEY = re.compile(r"^[A-Za-z][A-Za-z0-9_]+-\d+$")
_SIGN_IN_PATH = re.compile(r"/(?:log-?in|sign-?in|sso|saml2?|oauth2?)(?:[/.?]|$)", re.IGNORECASE)
_BLOCK_TAGS = {
    "address", "article", "blockquote", "br", "dd", "div", "dl", "dt", "footer", "form", "h1", "h2", "h3", "h4", "h5",
    "h6", "header", "hr", "li", "main", "nav", "ol", "p", "pre", "section", "table", "td", "th", "tr", "ul",
}
_HIDDEN_TAGS = {"script", "style", "noscript", "template", "svg"}

_UPLOAD_INSTEAD = {
    "jira": "Export the issue from Jira, for example as Word, CSV or JSON, and add it under Documents, or paste its text into Test focus.",
    "confluence": "Export the page from Confluence as Word or PDF and add it under Documents, or paste its text into Test focus.",
    "website": "Describe the flow in Test focus, or use Autopilot to explore the website.",
}
_NAMES = {"jira": "Jira issue", "confluence": "Confluence page", "website": "website page"}


class LinkedPageError(ValueError):
    """The link cannot be used. The text is written for the person who pasted it."""


@dataclass(frozen=True)
class LinkedPage:
    title: str
    text: str
    url: str


class _TextParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title = ""
        self.parts: list[str] = []
        self.asks_for_password = False
        self._hidden = 0
        self._in_title = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _HIDDEN_TAGS:
            self._hidden += 1
        elif tag == "title":
            self._in_title = True
        elif tag == "input" and (dict(attrs).get("type") or "").lower() == "password":
            self.asks_for_password = True
        if tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in _HIDDEN_TAGS:
            self._hidden = max(0, self._hidden - 1)
        elif tag == "title":
            self._in_title = False
        if tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title += data
        elif not self._hidden:
            self.parts.append(data)


def _tidy(text: str) -> str:
    lines = (re.sub(r"\s+", " ", line).strip() for line in text.splitlines())
    return "\n".join(line for line in lines if line)


def _html_text(markup: str) -> tuple[str, str, bool]:
    parser = _TextParser()
    parser.feed(markup)
    parser.close()
    return _tidy(parser.title), _tidy("".join(parser.parts)), parser.asks_for_password


def _is_public(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return address.is_global and not address.is_multicast and not any(address in network for network in _IPV4_IN_IPV6)


async def _public_address(url: str) -> tuple[httpx.URL, str]:
    """Return the address to connect to and its host name, or refuse the link."""
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").rstrip(".").lower()
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError as exc:
        raise LinkedPageError("This link is not a valid web address.") from exc
    if parsed.scheme not in {"http", "https"} or not host:
        raise LinkedPageError("Paste a full web address that starts with https://.")
    if parsed.username or parsed.password:
        raise LinkedPageError("Remove the user name and password from the link.")
    try:
        found = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as exc:
        raise LinkedPageError(f"The address {host} could not be found. Check the link for a typing mistake.") from exc
    addresses = [ipaddress.ip_address(item[4][0]) for item in found]
    if not addresses or not all(_is_public(address) for address in addresses):
        raise LinkedPageError(f"{host} is inside a private network, so QTXpert cannot open it.")
    # Connect to the address that was checked, so that a second lookup cannot lead elsewhere.
    return httpx.URL(url).copy_with(host=str(addresses[0]), fragment=None), host


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=_TIMEOUT, follow_redirects=False, trust_env=False)


async def _get(client: httpx.AsyncClient, url: str) -> tuple[int, str, bytes, str, str]:
    """Follow redirects one by one, and check every address on the way."""
    for _ in range(MAX_REDIRECTS + 1):
        target, host = await _public_address(url)
        original = httpx.URL(url)
        headers = {**_HEADERS, "Host": original.netloc.decode("ascii")}
        async with client.stream("GET", target, headers=headers, extensions={"sni_hostname": host}) as response:
            if response.is_redirect:
                url = urljoin(url, response.headers["location"])
                continue
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body.extend(chunk)
                if len(body) > MAX_PAGE_BYTES:
                    raise LinkedPageError("This page is too large to read. Upload the part you need as a document.")
            content_type = response.headers.get("content-type", "").split(";")[0].strip().lower()
            return response.status_code, content_type, bytes(body), response.charset_encoding or "utf-8", url
    raise LinkedPageError("This link redirects too many times to be opened.")


def _decode(body: bytes, encoding: str) -> str:
    try:
        return body.decode(encoding, errors="replace")
    except LookupError:
        return body.decode("utf-8", errors="replace")


def _rich_text(value: object) -> str:
    """Jira sends text as a string, or as a nested document with text leaves."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        inner = "".join(_rich_text(item) for item in value.get("content") or [])
        text = str(value.get("text") or "") + inner
        return text if value.get("type") == "text" else f"{text}\n"
    return ""


def _jira_api_url(url: str) -> str | None:
    parsed = urlsplit(url)
    selected = (parse_qs(parsed.query).get("selectedIssue") or [""])[0]
    before, found, rest = parsed.path.partition("/browse/")
    key = rest.split("/")[0] if found else selected
    if not _ISSUE_KEY.match(key):
        return None
    base = before if found else ""
    return f"{parsed.scheme}://{parsed.netloc}{base}/rest/api/2/issue/{key.upper()}?fields=summary,description,issuetype,labels,comment"


def _confluence_api_url(url: str) -> str | None:
    parsed = urlsplit(url)
    match = re.search(r"/pages/(\d+)", parsed.path)
    page_id = match.group(1) if match else (parse_qs(parsed.query).get("pageId") or [""])[0]
    if not page_id.isdigit():
        return None
    base = "/wiki" if parsed.path.startswith("/wiki/") else ""
    return f"{parsed.scheme}://{parsed.netloc}{base}/rest/api/content/{page_id}?expand=body.storage"


def _jira_page(payload: dict, url: str) -> LinkedPage | None:
    fields = payload.get("fields")
    if not isinstance(fields, dict) or not fields.get("summary"):
        return None
    title = f"{payload.get('key', '')} {fields['summary']}".strip()
    comments = fields.get("comment")
    notes = [
        _tidy(_rich_text(item.get("body"))) for item in (comments.get("comments") or [])[:50] if isinstance(item, dict)
    ] if isinstance(comments, dict) else []
    parts = [
        f"Jira issue: {title}",
        f"Type: {(fields.get('issuetype') or {}).get('name', '')}",
        f"Labels: {', '.join(map(str, fields.get('labels') or []))}",
        f"Description:\n{_tidy(_rich_text(fields.get('description'))) or 'No description'}",
        *(f"Comment:\n{note}" for note in notes if note),
    ]
    return LinkedPage(title=title, text="\n\n".join(parts), url=url)


def _confluence_page(payload: dict, url: str) -> LinkedPage | None:
    storage = ((payload.get("body") or {}).get("storage") or {}).get("value")
    if not isinstance(storage, str):
        return None
    _, text, _ = _html_text(storage)
    title = str(payload.get("title") or "Confluence page")
    return LinkedPage(title=title, text=f"Confluence page: {title}\n\n{text}", url=url) if text else None


def _needs_sign_in(kind: str) -> LinkedPageError:
    return LinkedPageError(
        f"This {_NAMES[kind]} asks for a sign-in, and QTXpert cannot sign in to it. {_UPLOAD_INSTEAD[kind]}"
    )


async def read_linked_page(url: str, kind: str) -> LinkedPage:
    """Return the text of a public page, or raise `LinkedPageError`."""
    url = url.strip()
    try:
        async with asyncio.timeout(MAX_READ_SECONDS), _client() as client:
            api_url = {"jira": _jira_api_url, "confluence": _confluence_api_url}.get(kind, lambda _: None)(url)
            if api_url:
                status, content_type, body, encoding, _ = await _get(client, api_url)
                if status == 200 and content_type == "application/json":
                    try:
                        payload = json.loads(_decode(body, encoding))
                    except ValueError:
                        payload = None
                    if isinstance(payload, dict):
                        page = _jira_page(payload, url) if kind == "jira" else _confluence_page(payload, url)
                        if page:
                            return page
            status, content_type, body, encoding, final_url = await _get(client, url)
    except (httpx.HTTPError, TimeoutError) as exc:
        raise LinkedPageError(
            f"This {_NAMES[kind]} did not answer. Check the link and try again. {_UPLOAD_INSTEAD[kind]}"
        ) from exc

    final = urlsplit(final_url)
    if status == 401 or final.hostname == "id.atlassian.com" or _SIGN_IN_PATH.search(final.path):
        raise _needs_sign_in(kind)
    if status == 404 and kind != "website":
        # Atlassian answers "not found" for a page that exists but needs a sign-in.
        raise LinkedPageError(
            f"This {_NAMES[kind]} was not found, or it needs a sign-in that QTXpert does not have. {_UPLOAD_INSTEAD[kind]}"
        )
    if status in {403, 429}:
        raise LinkedPageError(f"This {_NAMES[kind]} refused to be read (HTTP {status}). {_UPLOAD_INSTEAD[kind]}")
    if status >= 400:
        raise LinkedPageError(f"This {_NAMES[kind]} could not be opened (HTTP {status}). Check the link.")

    markup = _decode(body, encoding)
    if content_type in {"text/plain", "text/markdown"}:
        title, text, asks_for_password = "", _tidy(markup), False
    elif content_type in {"text/html", "application/xhtml+xml", ""}:
        title, text, asks_for_password = _html_text(markup)
    else:
        raise LinkedPageError("This link opens a file, not a page. Download the file and add it under Documents.")
    if asks_for_password:
        raise _needs_sign_in(kind)
    if kind != "website" and (final.hostname or "").endswith(".atlassian.net"):
        # Atlassian answers with an empty shell here. A public item was already read above.
        raise LinkedPageError(
            f"QTXpert can only read a {_NAMES[kind]} that is open to everyone, and this one is not. {_UPLOAD_INSTEAD[kind]}"
        )
    if len(text) < MIN_PAGE_CHARS:
        raise LinkedPageError(
            f"QTXpert opened this {_NAMES[kind]} but found no readable text in it. {_UPLOAD_INSTEAD[kind]}"
        )
    title = html.unescape(title) or final.hostname or "Linked page"
    return LinkedPage(title=title, text=f"{title}\n\n{text}", url=final_url)
