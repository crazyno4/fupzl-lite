from __future__ import annotations

import asyncio
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http.cookiejar import Cookie, CookieJar
from threading import Thread
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest


class _CookieRotationHandler(BaseHTTPRequestHandler):
    observed_cookies: list[tuple[str, str | None]] = []

    def do_GET(self):
        self.observed_cookies.append((self.path, self.headers.get("Cookie")))
        if self.path == "/rotate":
            body = json.dumps({"rotated": True}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Set-Cookie", "_t=rotated; Path=/; HttpOnly; SameSite=Lax")
        elif self.path == "/delete":
            body = json.dumps({"deleted": True}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Set-Cookie", "_t=; Max-Age=0; Path=/")
        elif self.path == "/reject-delete":
            body = json.dumps({"error": "request rejected"}).encode()
            self.send_response(403)
            self.send_header("Content-Type", "application/json")
            self.send_header("Set-Cookie", "_t=; Max-Age=0; Path=/")
        else:
            body = b"cookie observed"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, _format, *_args):
        return


def test_http_helpers_reuse_set_cookie_rotation_between_requests():
    from litefupzl.discourse import http_bypass
    from curl_cffi import requests

    _CookieRotationHandler.observed_cookies = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _CookieRotationHandler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    session = requests.Session()
    session.cookies.set("_t", "initial", domain="127.0.0.1", path="/")
    base_url = f"http://127.0.0.1:{server.server_port}"
    session.cookies.jar.set_cookie(
        http_bypass._http_cookie_from_browser(
            {"name": "_t", "value": "initial", "domain": "127.0.0.1", "path": "/"}
        )
    )

    try:
        assert http_bypass.fetch_json([], f"{base_url}/rotate", http_session=session) == {"rotated": True}
        rotated_cookie = next(
            cookie
            for cookie in session.cookies.jar
            if cookie.name == "_t"
        )
        assert "HttpOnly" in rotated_cookie._rest
        assert rotated_cookie._rest["SameSite"] == "Lax"
        assert http_bypass.fetch_json([], f"{base_url}/delete", http_session=session) == {"deleted": True}
        assert http_bypass.fetch_html([], f"{base_url}/verify", http_session=session) == "cookie observed"
    finally:
        session.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    assert _CookieRotationHandler.observed_cookies == [
        ("/rotate", "_t=initial"),
        ("/delete", "_t=rotated"),
        ("/verify", None),
    ]


def test_rejected_http_cookie_deletion_preserves_authenticated_login_cookie(monkeypatch):
    from curl_cffi import requests
    from litefupzl.discourse import http_bypass

    monkeypatch.setattr(
        http_bypass,
        "_cookie_domain_matches_linux_do",
        lambda domain: domain == "127.0.0.1" or (domain or "").endswith(".linux.do"),
    )

    _CookieRotationHandler.observed_cookies = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _CookieRotationHandler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    session = requests.Session()
    session.cookies.jar.set_cookie(
        http_bypass._http_cookie_from_browser(
            {"name": "_t", "value": "initial", "domain": "127.0.0.1", "path": "/"}
        )
    )
    base_url = f"http://127.0.0.1:{server.server_port}"

    try:
        with pytest.raises(RuntimeError, match="HTTP 403"):
            http_bypass.fetch_json([], f"{base_url}/reject-delete", http_session=session)
        assert http_bypass.fetch_html([], f"{base_url}/verify", http_session=session) == "cookie observed"
    finally:
        session.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    assert _CookieRotationHandler.observed_cookies == [
        ("/reject-delete", "_t=initial"),
        ("/verify", "_t=initial"),
    ]


class _BrowserCookieContext:
    def __init__(self, cookies: list[dict]):
        self._cookies = [dict(cookie) for cookie in cookies]

    async def cookies(self):
        return [dict(cookie) for cookie in self._cookies]

    async def clear_cookies(self, *, name=None, domain=None, path=None):
        self._cookies = [
            cookie
            for cookie in self._cookies
            if not (
                cookie.get("name") == name
                and cookie.get("domain") == domain
                and (cookie.get("path") or "/") == path
            )
        ]

    async def add_cookies(self, cookies: list[dict]):
        for cookie in cookies:
            cookie = dict(cookie)
            if "url" in cookie:
                assert "domain" not in cookie and "path" not in cookie
                parsed = urlsplit(cookie.pop("url"))
                cookie["domain"] = parsed.hostname
                cookie.setdefault("path", parsed.path or "/")
            identity = (cookie.get("name"), cookie.get("domain"), cookie.get("path") or "/")
            self._cookies = [
                existing
                for existing in self._cookies
                if (existing.get("name"), existing.get("domain"), existing.get("path") or "/") != identity
            ]
            self._cookies.append(dict(cookie))


@pytest.mark.asyncio
async def test_cancelled_topic_refill_stops_pagination_after_rotating_cookie(monkeypatch):
    from threading import Event

    from litefupzl.discourse import http_bypass
    from litefupzl.oneshot import session

    started = Event()
    release = Event()
    requested = []
    stop_events = []
    cookies = [{"name": "_t", "value": "initial", "domain": "linux.do", "path": "/"}]
    context = _BrowserCookieContext(cookies)
    http_session = http_bypass.create_authenticated_session(cookies)

    def fetch(_cookies, url, *, http_session, **kwargs):
        requested.append(url)
        started.set()
        assert release.wait(2)
        http_session.cookies.jar.set_cookie(http_bypass._http_cookie_from_browser(
            {"name": "_t", "value": "rotated", "domain": "linux.do", "path": "/"},
        ))
        return {"topic_list": {"topics": [{
            "id": 42, "title": "redacted", "slug": "topic", "unseen": True, "unread_posts": 1,
        }]}}

    def pages(*args, stop_event=None, **kwargs):
        stop_events.append(stop_event)
        return http_bypass.get_latest_topics_pages_via_http(*args, stop_event=stop_event, **kwargs)

    monkeypatch.setattr(http_bypass, "fetch_json", fetch)
    monkeypatch.setattr(session, "get_latest_topics_pages_via_http", pages)
    task = asyncio.create_task(session._build_topic_queue(
        cookies, SimpleNamespace(duration_minutes=1), browser_context=context, http_session=http_session,
    ))
    try:
        assert await asyncio.to_thread(started.wait, 1)
        task.cancel()
        await asyncio.sleep(0)
        assert stop_events[0].is_set()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert requested == ["https://linux.do/latest.json"]
        assert next(cookie["value"] for cookie in await context.cookies() if cookie["name"] == "_t") == "rotated"
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        http_session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("http_change", ["unchanged", "replace", "delete"])
async def test_http_sync_preserves_browser_session_and_challenge_cookies(http_change):
    from litefupzl.discourse.http_bypass import create_authenticated_session
    from litefupzl.oneshot.session import _run_http_with_cookie_sync

    cookies = [
        {"name": "_t", "value": "login", "domain": "linux.do", "path": "/"},
        {"name": "_forum_session", "value": "browser-csrf-session", "domain": "linux.do", "path": "/"},
        {"name": "cf_clearance", "value": "browser-challenge", "domain": ".linux.do", "path": "/"},
    ]
    context = _BrowserCookieContext(cookies)
    session = create_authenticated_session(cookies)

    def http_request(_cookies, _base_url, *, http_session):
        assert http_session.cookies.get("_forum_session", domain="linux.do", path="/") == "browser-csrf-session"
        if http_change == "replace":
            http_session.cookies.set("_forum_session", "http-csrf-session", domain="linux.do", path="/")
            http_session.cookies.set("cf_clearance", "http-challenge", domain=".linux.do", path="/")
        elif http_change == "delete":
            for cookie in list(http_session.cookies.jar):
                if cookie.name in {"_forum_session", "cf_clearance"}:
                    http_session.cookies.jar.clear(cookie.domain, cookie.path, cookie.name)

    try:
        await _run_http_with_cookie_sync(context, session, http_request, [], "https://linux.do")
        remaining = await context.cookies()
        actual = {cookie["name"]: cookie["value"] for cookie in remaining}
    finally:
        session.close()

    assert actual == {cookie["name"]: cookie["value"] for cookie in cookies}
    assert [cookie for cookie in remaining if cookie["name"] != "_t"] == cookies[1:]


@pytest.mark.asyncio
async def test_host_only_login_cookie_rotation_reaches_the_browser():
    from litefupzl.discourse.http_bypass import create_authenticated_session
    from litefupzl.oneshot.session import _run_http_with_cookie_sync

    cookies = [{"name": "_t", "value": "initial", "domain": "linux.do", "path": "/"}]
    context = _BrowserCookieContext(cookies)
    session = create_authenticated_session(cookies)

    def rotate_cookie(_cookies, _base_url, *, http_session):
        cookie = next(cookie for cookie in http_session.cookies.jar if cookie.name == "_t")
        cookie.value = "rotated"

    try:
        await _run_http_with_cookie_sync(context, session, rotate_cookie, [], "https://linux.do")
        assert (await context.cookies())[0]["value"] == "rotated"
    finally:
        session.close()


@pytest.mark.asyncio
async def test_http_cookie_rotation_is_synced_back_before_the_next_phase():
    from litefupzl.discourse.http_bypass import create_authenticated_session
    from litefupzl.oneshot.session import _run_http_with_cookie_sync

    browser_cookies = [
        {
            "name": "_t",
            "value": "initial",
            "domain": ".linux.do",
            "path": "/",
            "secure": True,
            "httpOnly": True,
            "sameSite": "Lax",
        }
    ]
    context = _BrowserCookieContext(browser_cookies)
    context._cookies.append(
        {"name": "keep", "value": "unrelated", "domain": ".other.example", "path": "/"}
    )
    session = create_authenticated_session(browser_cookies)

    def rotate_cookie(_cookies, _base_url, *, http_session):
        assert http_session.cookies.get("_t", domain=".linux.do", path="/") == "initial"
        http_session.cookies.set("_t", "rotated", domain=".linux.do", path="/")

    def verify_cookie(_cookies, _base_url, *, http_session):
        assert http_session.cookies.get("_t", domain=".linux.do", path="/") == "rotated"
        return True

    try:
        await _run_http_with_cookie_sync(context, session, rotate_cookie, [], "https://linux.do")
        browser_after_rotation = await context.cookies()
        assert {cookie["name"]: cookie["value"] for cookie in browser_after_rotation} == {
            "_t": "rotated",
            "keep": "unrelated",
        }

        assert await _run_http_with_cookie_sync(context, session, verify_cookie, [], "https://linux.do")
    finally:
        session.close()


@pytest.mark.asyncio
async def test_http_cookie_sync_preserves_a_newer_rotation_from_browser():
    from threading import Event

    from litefupzl.discourse.http_bypass import create_authenticated_session
    from litefupzl.oneshot.session import _run_http_with_cookie_sync

    initial = {"name": "_t", "value": "initial", "domain": ".linux.do", "path": "/"}
    context = _BrowserCookieContext([initial])
    session = create_authenticated_session([initial])
    started = Event()
    release = Event()

    def delayed_http_rotation(_cookies, _base_url, *, http_session):
        started.set()
        assert release.wait(timeout=3)
        http_session.cookies.set("_t", "http-older", domain=".linux.do", path="/")

    try:
        task = asyncio.create_task(
            _run_http_with_cookie_sync(
                context, session, delayed_http_rotation, [], "https://linux.do"
            )
        )
        assert await asyncio.to_thread(started.wait, 1)
        await context.add_cookies(
            [{"name": "_t", "value": "browser-latest", "domain": ".linux.do", "path": "/"}]
        )
        release.set()
        await task
        assert (await context.cookies())[0]["value"] == "browser-latest"
    finally:
        release.set()
        session.close()


@pytest.mark.asyncio
async def test_http_cookie_deletion_preserves_valid_browser_login_cookie():
    from litefupzl.discourse.http_bypass import create_authenticated_session
    from litefupzl.oneshot.session import _run_http_with_cookie_sync

    cookies = [
        {"name": "_t", "value": "initial", "domain": ".linux.do", "path": "/"},
        {"name": "cf_clearance", "value": "clearance", "domain": ".linux.do", "path": "/"},
    ]
    context = _BrowserCookieContext(cookies)
    context._cookies.append(
        {"name": "keep", "value": "unrelated", "domain": ".other.example", "path": "/"}
    )
    session = create_authenticated_session(cookies)

    def delete_login_cookie(_cookies, _base_url, *, http_session):
        for cookie in list(http_session.cookies.jar):
            if cookie.name == "_t":
                http_session.cookies.jar.clear(cookie.domain, cookie.path, cookie.name)

    try:
        await _run_http_with_cookie_sync(context, session, delete_login_cookie, [], "https://linux.do")
        browser_cookies = await context.cookies()
    finally:
        session.close()

    assert any(cookie["name"] == "_t" and cookie["value"] == "initial" for cookie in browser_cookies)
    assert any(cookie["name"] == "cf_clearance" for cookie in browser_cookies)
    assert any(cookie["name"] == "keep" for cookie in browser_cookies)


@pytest.mark.asyncio
async def test_browser_login_cookie_deletion_is_not_restored_from_http_session():
    from litefupzl.discourse.http_bypass import create_authenticated_session
    from litefupzl.oneshot.session import _run_http_with_cookie_sync

    cookies = [{"name": "_t", "value": "initial", "domain": ".linux.do", "path": "/"}]
    context = _BrowserCookieContext(cookies)
    session = create_authenticated_session(cookies)

    def delete_browser_login_cookie(_cookies, _base_url, *, http_session):
        context._cookies = [cookie for cookie in context._cookies if cookie["name"] != "_t"]
        assert http_session.cookies.get("_t", domain=".linux.do", path="/") == "initial"

    try:
        await _run_http_with_cookie_sync(
            context, session, delete_browser_login_cookie, [], "https://linux.do"
        )
        assert not any(cookie["name"] == "_t" for cookie in await context.cookies())
    finally:
        session.close()


def test_browser_cookie_session_preserves_host_scope_and_session_expiry():
    from litefupzl.discourse.http_bypass import create_authenticated_session, current_login_cookie

    session = create_authenticated_session(
        [
            {
                "name": "_t",
                "value": "synthetic",
                "domain": "linux.do",
                "path": "/",
                "expires": None,
                "secure": True,
                "httpOnly": True,
            }
        ]
    )
    try:
        cookie = current_login_cookie(session)
        assert cookie is not None
        assert cookie["value"] == "synthetic"
        assert cookie["domain"] == "linux.do"
        assert cookie["path"] == "/"
        assert "url" not in cookie
        stored = next(cookie for cookie in session.cookies.jar if cookie.name == "_t")
        assert stored.discard is True
        assert stored.expires is None
        assert stored.secure is True
        assert "HttpOnly" in stored._rest
    finally:
        session.close()


@pytest.mark.parametrize("path", ["/", "/private", "/private/"])
@pytest.mark.parametrize("domain", ["linux.do", ".linux.do"])
def test_browser_cookie_export_preserves_host_scope_and_exact_path(domain, path):
    from litefupzl.discourse.http_bypass import cookies_for_browser, create_authenticated_session

    session = create_authenticated_session(
        [{"name": "_t", "value": "synthetic", "domain": domain, "path": path, "secure": False}]
    )
    try:
        cookie = cookies_for_browser(session)[0]
        assert cookie["domain"] == domain
        assert cookie["path"] == path
        assert cookie["secure"] is False
        assert "url" not in cookie
    finally:
        session.close()


def test_response_cookie_updates_only_the_matching_root_cookie_scope():
    from curl_cffi import requests

    from litefupzl.discourse.http_bypass import _normalize_login_cookie_after_response

    session = requests.Session()
    session.cookies.set("_t", "root", domain="127.0.0.1", path="/")
    session.cookies.set("_t", "subpath", domain="127.0.0.1", path="/private")
    session.cookies.set("_t", "sibling", domain="forum.127.0.0.1", path="/")

    response_jar = CookieJar()
    response_jar.set_cookie(
        Cookie(
            version=0,
            name="_t",
            value="",
            port=None,
            port_specified=False,
            domain="",
            domain_specified=False,
            domain_initial_dot=False,
            path="/",
            path_specified=True,
            secure=False,
            expires=0,
            discard=False,
            comment=None,
            comment_url=None,
            rest={},
            rfc2109=False,
        )
    )
    response = SimpleNamespace(cookies=SimpleNamespace(jar=response_jar), url="https://127.0.0.1/")

    try:
        _normalize_login_cookie_after_response(session, response)
        remaining = {(cookie.value, cookie.path, cookie.domain) for cookie in session.cookies.jar}
    finally:
        session.close()

    assert ("root", "/", ".127.0.0.1") not in remaining
    assert ("subpath", "/private", "127.0.0.1") in remaining
    assert ("sibling", "/", "forum.127.0.0.1") in remaining


@pytest.mark.asyncio
async def test_cancelled_http_phase_waits_for_worker_before_syncing_cookies():
    from threading import Event

    from litefupzl.discourse.http_bypass import create_authenticated_session
    from litefupzl.oneshot.session import _run_http_with_cookie_sync

    cookies = [{"name": "_t", "value": "initial", "domain": ".linux.do", "path": "/"}]
    context = _BrowserCookieContext(cookies)
    session = create_authenticated_session(cookies)
    started = Event()
    release = Event()

    def delayed_rotation(_cookies, _base_url, *, http_session):
        started.set()
        release.wait(timeout=3)
        http_session.cookies.set("_t", "rotated", domain=".linux.do", path="/")

    try:
        task = asyncio.create_task(
            _run_http_with_cookie_sync(context, session, delayed_rotation, [], "https://linux.do")
        )
        assert await asyncio.to_thread(started.wait, 1)
        task.cancel()
        await asyncio.sleep(0.02)
        assert not task.done()
        task.cancel()
        await asyncio.sleep(0.02)
        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert (await context.cookies())[0]["value"] == "rotated"
    finally:
        release.set()
        session.close()


@pytest.mark.asyncio
async def test_login_http_probe_keeps_the_browser_user_agent():
    from litefupzl.discourse.http_bypass import create_authenticated_session
    from litefupzl.oneshot.session import _probe_cookie_login_state_http

    cookies = [{"name": "_t", "value": "initial", "domain": ".linux.do", "path": "/"}]
    context = _BrowserCookieContext(cookies)
    session = create_authenticated_session(cookies, user_agent="Browser/123")
    observed = {}

    def probe(_cookies, _base_url, *, http_session, user_agent):
        observed["session"] = http_session
        observed["user_agent"] = user_agent
        return "ok"

    try:
        result = await _probe_cookie_login_state_http(
            context,
            session,
            probe,
            cookies,
            "https://linux.do",
            user_agent="Browser/123",
        )
    finally:
        session.close()

    assert result == "ok"
    assert observed == {"session": session, "user_agent": "Browser/123"}


@pytest.mark.asyncio
async def test_cancelled_mutual_like_finishes_active_post_but_stops_next_post():
    from threading import Event

    from litefupzl.actions import mutual_like
    from litefupzl.discourse.http_bypass import PostActionResult, create_authenticated_session
    from litefupzl.oneshot.session import _run_http_with_cookie_sync

    now = __import__("datetime").datetime(2026, 12, 23, tzinfo=__import__("datetime").timezone.utc)
    cookies = [{"name": "_t", "value": "synthetic", "domain": ".linux.do", "path": "/"}]
    context = _BrowserCookieContext(cookies)
    session = create_authenticated_session(cookies)
    started = Event()
    release = Event()
    liked_posts = []
    candidates = [
        mutual_like.MutualLikeCandidate("target-001", "candidate-0001", "reply", now, 1, 11, "one"),
        mutual_like.MutualLikeCandidate("target-001", "candidate-0002", "reply", now, 2, 22, "two"),
    ]

    def fake_collect(*_args, **_kwargs):
        yield candidates

    def fake_state(*_args, **_kwargs):
        return mutual_like.PostLikeState(already_liked=False, likeable=True, status_code=200)

    def fake_like(*_args, post_id, **_kwargs):
        started.set()
        assert release.wait(timeout=3)
        liked_posts.append(post_id)
        return PostActionResult(ok=True, already_acted=False, status_code=200)

    previous_collect = mutual_like._iter_candidate_pages_for_target
    previous_state = mutual_like.get_post_like_state_via_http
    previous_like = mutual_like.like_post_via_post_actions
    mutual_like._iter_candidate_pages_for_target = fake_collect
    mutual_like.get_post_like_state_via_http = fake_state
    mutual_like.like_post_via_post_actions = fake_like

    try:
        task = asyncio.create_task(
            _run_http_with_cookie_sync(
                context,
                session,
                mutual_like.run_mutual_like_pass,
                cookies,
                "https://linux.do",
                ["alice"],
                actor_username="reader",
                recorder=None,
                slot_alias="slot-001",
                now=now,
                cooperative_cancel=True,
            )
        )
        assert await asyncio.to_thread(started.wait, 1)
        task.cancel()
        await asyncio.sleep(0.02)
        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        release.set()
        mutual_like._iter_candidate_pages_for_target = previous_collect
        mutual_like.get_post_like_state_via_http = previous_state
        mutual_like.like_post_via_post_actions = previous_like
        session.close()

    assert liked_posts == [1]


def test_sibling_subdomain_cookie_deletion_keeps_linux_do_root_cookie():
    from types import SimpleNamespace

    from curl_cffi import requests

    from litefupzl.discourse.http_bypass import _normalize_login_cookie_after_response

    session = requests.Session()
    session.cookies.set("_t", "root", domain=".linux.do", path="/")
    response_jar = CookieJar()
    response_jar.set_cookie(
        Cookie(
            version=0,
            name="_t",
            value="",
            port=None,
            port_specified=False,
            domain="forum.linux.do",
            domain_specified=False,
            domain_initial_dot=False,
            path="/",
            path_specified=True,
            secure=False,
            expires=0,
            discard=False,
            comment=None,
            comment_url=None,
            rest={},
            rfc2109=False,
        )
    )
    response = SimpleNamespace(cookies=SimpleNamespace(jar=response_jar), url="https://forum.linux.do/")

    try:
        _normalize_login_cookie_after_response(session, response)
        root_values = [cookie.value for cookie in session.cookies.jar if cookie.name == "_t"]
    finally:
        session.close()

    assert root_values == ["root"]


def test_host_only_and_domain_cookies_at_same_host_path_have_separate_identity():
    from types import SimpleNamespace

    from curl_cffi import requests

    from litefupzl.discourse.http_bypass import _normalize_login_cookie_after_response

    session = requests.Session()
    from litefupzl.discourse.http_bypass import _http_cookie_from_browser

    session.cookies.jar.set_cookie(
        _http_cookie_from_browser({"name": "_t", "value": "host-only", "domain": "linux.do", "path": "/"})
    )
    session.cookies.jar.set_cookie(
        _http_cookie_from_browser({"name": "_t", "value": "domain-cookie", "domain": ".linux.do", "path": "/"})
    )
    session.cookies.jar.set_cookie(
        _http_cookie_from_browser({"name": "_t", "value": "rotated-host", "domain": "linux.do", "path": "/"})
    )
    response_jar = CookieJar()
    response_jar.set_cookie(
        Cookie(
            version=0,
            name="_t",
            value="rotated-host",
            port=None,
            port_specified=False,
            domain="linux.do",
            domain_specified=False,
            domain_initial_dot=False,
            path="/",
            path_specified=True,
            secure=False,
            expires=None,
            discard=True,
            comment=None,
            comment_url=None,
            rest={},
            rfc2109=False,
        )
    )
    response = SimpleNamespace(
        cookies=SimpleNamespace(jar=response_jar),
        url="https://linux.do/",
        headers=SimpleNamespace(get_list=lambda _name: [], get=lambda _name: None),
    )

    try:
        _normalize_login_cookie_after_response(session, response)
        found = {
            (cookie.value, cookie.domain, cookie.domain_specified)
            for cookie in session.cookies.jar
            if cookie.name == "_t"
        }
    finally:
        session.close()

    assert found == {("rotated-host", "linux.do", False), ("domain-cookie", ".linux.do", True)}


def test_domain_cookie_update_keeps_host_only_cookie_at_same_host_path():
    from types import SimpleNamespace

    from curl_cffi import requests

    from litefupzl.discourse.http_bypass import _normalize_login_cookie_after_response

    session = requests.Session()
    from litefupzl.discourse.http_bypass import _http_cookie_from_browser

    session.cookies.jar.set_cookie(
        _http_cookie_from_browser({"name": "_t", "value": "host-only", "domain": "linux.do", "path": "/"})
    )
    session.cookies.jar.set_cookie(
        _http_cookie_from_browser({"name": "_t", "value": "domain-cookie", "domain": ".linux.do", "path": "/"})
    )
    session.cookies.jar.set_cookie(
        _http_cookie_from_browser({"name": "_t", "value": "rotated-domain", "domain": ".linux.do", "path": "/"})
    )
    response_jar = CookieJar()
    response_jar.set_cookie(
        Cookie(
            version=0,
            name="_t",
            value="rotated-domain",
            port=None,
            port_specified=False,
            domain=".linux.do",
            domain_specified=True,
            domain_initial_dot=True,
            path="/",
            path_specified=True,
            secure=False,
            expires=None,
            discard=True,
            comment=None,
            comment_url=None,
            rest={},
            rfc2109=False,
        )
    )
    response = SimpleNamespace(
        cookies=SimpleNamespace(jar=response_jar),
        url="https://linux.do/",
        headers=SimpleNamespace(get_list=lambda _name: [], get=lambda _name: None),
    )

    try:
        _normalize_login_cookie_after_response(session, response)
        found = {
            (cookie.value, cookie.domain, cookie.domain_specified)
            for cookie in session.cookies.jar
            if cookie.name == "_t"
        }
    finally:
        session.close()

    assert found == {("host-only", "linux.do", False), ("rotated-domain", ".linux.do", True)}


def test_response_same_site_attribute_is_preserved_for_playwright():
    from curl_cffi import requests

    from litefupzl.discourse.http_bypass import _normalize_login_cookie_after_response, cookies_for_browser

    cookie = Cookie(
        version=0,
        name="_t",
        value="rotated",
        port=None,
        port_specified=False,
        domain=".linux.do",
        domain_specified=True,
        domain_initial_dot=True,
        path="/",
        path_specified=True,
        secure=True,
        expires=None,
        discard=True,
        comment=None,
        comment_url=None,
        rest={"HttpOnly": None},
        rfc2109=False,
    )
    session = requests.Session()
    session.cookies.jar.set_cookie(cookie)
    response_jar = CookieJar()
    response_jar.set_cookie(cookie)
    response = SimpleNamespace(
        cookies=SimpleNamespace(jar=response_jar),
        headers=SimpleNamespace(
            get_list=lambda _name: ["_t=rotated; Domain=linux.do; Path=/; Secure; HttpOnly; SameSite=none"]
        ),
        url="https://linux.do/",
    )

    try:
        _normalize_login_cookie_after_response(session, response)
        browser_cookie = next(cookie for cookie in cookies_for_browser(session) if cookie["name"] == "_t")
    finally:
        session.close()

    assert browser_cookie["sameSite"] == "None"
    assert browser_cookie["httpOnly"] is True
    assert browser_cookie["secure"] is True


def test_browser_sync_preserves_distinct_login_cookie_scopes():
    from curl_cffi import requests

    from litefupzl.discourse.http_bypass import sync_cookies_from_browser

    cookies = [
        {"name": "_t", "value": "domain", "domain": ".linux.do", "path": "/"},
        {"name": "_t", "value": "host", "domain": "linux.do", "path": "/"},
        {"name": "_t", "value": "subpath", "domain": "linux.do", "path": "/session"},
    ]
    session = requests.Session()

    try:
        sync_cookies_from_browser(session, cookies)
        observed = {
            (cookie.value, cookie.domain.lstrip("."), cookie.path)
            for cookie in session.cookies.jar
        }
    finally:
        session.close()

    assert observed == {
        ("domain", "linux.do", "/"),
        ("host", "linux.do", "/"),
        ("subpath", "linux.do", "/session"),
    }
