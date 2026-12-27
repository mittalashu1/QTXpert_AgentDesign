"""Reading a linked page for Test Design: public pages only, and never a guess."""
import asyncio
import socket

import httpx
import pytest

from app.services import linked_page
from app.services.linked_page import LinkedPageError, read_linked_page

STORY = "A customer can move money between their own accounts, up to 5000 a day. " * 3


@pytest.fixture
def web(monkeypatch):
    """Serve the given pages. Names resolve to a public address unless `hosts` says otherwise."""
    pages: dict[str, httpx.Response] = {}
    hosts: dict[str, str] = {}
    seen: list[httpx.Request] = []

    class Loop:
        async def getaddrinfo(self, host, port, **_):
            if hosts.get(host) == "missing":
                raise socket.gaierror(-2, "Name or service not known")
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (hosts.get(host, "93.184.215.14"), port))]

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return pages.get(f"{request.headers['host']}{request.url.path}", httpx.Response(404, html="<p>Not found</p>"))

    monkeypatch.setattr(linked_page.asyncio, "get_running_loop", lambda: Loop())
    monkeypatch.setattr(
        linked_page, "_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(answer), follow_redirects=False),
    )
    return pages, hosts, seen


async def test_a_public_page_is_read_without_scripts(web):
    pages, _, seen = web
    pages["shop.example/help"] = httpx.Response(
        200, html=f"<title>Transfers</title><script>var secret=1</script><h1>Rules</h1><p>{STORY}</p>",
    )
    page = await read_linked_page("https://shop.example/help", "website")
    assert page.title == "Transfers"
    assert "up to 5000 a day" in page.text and "secret" not in page.text
    # The connection goes to the checked address, with the real name kept for the certificate.
    assert seen[0].url.host == "93.184.215.14"
    assert seen[0].extensions["sni_hostname"] == "shop.example"


async def test_a_public_jira_issue_is_read_with_its_description(web):
    pages, _, _ = web
    pages["team.atlassian.net/rest/api/2/issue/QA-1"] = httpx.Response(200, json={
        "key": "QA-1", "fields": {
            "summary": "Transfer limit", "description": STORY, "issuetype": {"name": "Story"}, "labels": ["payments"],
            "comment": {"comments": [{"body": "The limit resets at midnight."}]},
        },
    })
    page = await read_linked_page("https://team.atlassian.net/browse/QA-1", "jira")
    assert page.title == "QA-1 Transfer limit"
    assert "up to 5000 a day" in page.text and "resets at midnight" in page.text


async def test_a_public_confluence_page_is_read(web):
    pages, _, _ = web
    pages["team.atlassian.net/wiki/rest/api/content/42"] = httpx.Response(
        200, json={"title": "Transfers", "body": {"storage": {"value": f"<p>{STORY}</p>"}}},
    )
    page = await read_linked_page("https://team.atlassian.net/wiki/spaces/QA/pages/42/Transfers", "confluence")
    assert "up to 5000 a day" in page.text


@pytest.mark.parametrize("response", [
    httpx.Response(401),
    httpx.Response(302, headers={"location": "https://id.atlassian.com/login"}),
    httpx.Response(200, html=f"<form><input type='password'></form><p>{STORY}</p>"),
])
async def test_an_issue_behind_a_sign_in_is_refused(web, response):
    pages, _, _ = web
    pages["team.atlassian.net/browse/QA-2"] = response
    pages["id.atlassian.com/login"] = httpx.Response(200, html=f"<p>{STORY}</p>")
    with pytest.raises(LinkedPageError, match="asks for a sign-in.*Export the issue"):
        await read_linked_page("https://team.atlassian.net/browse/QA-2", "jira")


async def test_a_page_without_readable_text_is_refused(web):
    pages, _, _ = web
    pages["app.example/"] = httpx.Response(200, html="<title>App</title><div id='root'></div>")
    with pytest.raises(LinkedPageError, match="no readable text"):
        await read_linked_page("https://app.example/", "website")


@pytest.mark.parametrize("address", [
    "127.0.0.1", "10.0.0.8", "169.254.169.254", "100.64.0.1", "::1",
    "::127.0.0.1", "::ffff:127.0.0.1", "64:ff9b::7f00:1", "2002:7f00:1::",
])
async def test_a_private_address_is_refused(web, address):
    _, hosts, seen = web
    hosts["inside.example"] = address
    with pytest.raises(LinkedPageError, match="private network"):
        await read_linked_page("https://inside.example/", "website")
    assert not seen


async def test_a_page_that_never_finishes_is_given_up(web, monkeypatch):
    pages, _, _ = web

    async def one_byte_at_a_time():
        while True:
            yield b"a"
            await asyncio.sleep(0.01)

    pages["slow.example/"] = httpx.Response(200, content=one_byte_at_a_time())
    monkeypatch.setattr("app.services.linked_page.MAX_READ_SECONDS", 0.1)
    with pytest.raises(LinkedPageError, match="did not answer"):
        await read_linked_page("https://slow.example/", "website")


async def test_a_redirect_to_a_private_address_is_refused(web):
    pages, hosts, seen = web
    hosts["metadata.internal"] = "169.254.169.254"
    pages["shop.example/go"] = httpx.Response(302, headers={"location": "http://metadata.internal/latest"})
    with pytest.raises(LinkedPageError, match="private network"):
        await read_linked_page("https://shop.example/go", "website")
    assert len(seen) == 1


@pytest.mark.parametrize(("url", "message"), [
    ("QA-1", "full web address"),
    ("ftp://shop.example/file", "full web address"),
    ("https://user:pass@shop.example/", "Remove the user name"),
    ("https://missing.example/", "could not be found"),
])
async def test_an_unusable_link_says_why(web, url, message):
    _, hosts, _ = web
    hosts["missing.example"] = "missing"
    with pytest.raises(LinkedPageError, match=message):
        await read_linked_page(url, "website")
