import pytest


class Recorder:
    def __init__(self):
        self.events = []

    def emit(self, slot, step, status, **kwargs):
        self.events.append((slot, step, status, kwargs))


@pytest.mark.asyncio
@pytest.mark.parametrize("prewarm_timeout", [False, True])
async def test_cf_prewarm_page_is_closed_before_fresh_login_page(monkeypatch, prewarm_timeout):
    from litefupzl.oneshot import session

    class Page:
        def __init__(self):
            self.closed = False

        async def close(self):
            self.closed = True

    class Context:
        def __init__(self, login_page):
            self.login_page = login_page
            self.new_page_calls = 0

        async def new_page(self):
            self.new_page_calls += 1
            return self.login_page

    prewarm_page = Page()
    login_page = Page()
    context = Context(login_page)
    recorder = Recorder()

    async def fake_prime(page, base_url, timeout_seconds):
        assert page is prewarm_page
        assert base_url == "https://linux.do"
        assert timeout_seconds == 60
        return True

    monkeypatch.setattr(session, "prime_cf_challenge", fake_prime)
    monkeypatch.setattr(session, "_attach_session_current_observer", lambda _page: None)
    if prewarm_timeout:
        async def timed_out(coroutine, *, timeout):
            assert timeout == 120
            coroutine.close()
            raise TimeoutError

        monkeypatch.setattr(session.asyncio, "wait_for", timed_out)

    returned_page, ready = await session._prewarm_and_replace_login_page(
        context,
        prewarm_page,
        recorder=recorder,
        slot_alias="slot-001",
    )

    assert ready is not prewarm_timeout
    assert prewarm_page.closed is True
    assert returned_page is login_page
    assert context.new_page_calls == 1
    expected_events = [
        ("login-prewarm", "started"),
        ("login-prewarm", "finished"),
    ]
    if prewarm_timeout:
        expected_events.insert(1, ("login-prewarm", "warning"))
        assert recorder.events[1][3]["code"] == "CF_PREWARM_TIMEOUT"
    assert [(step, status) for _, step, status, _ in recorder.events] == expected_events


@pytest.mark.asyncio
async def test_cookie_bootstrap_injects_then_navigates_home_once_without_reload(monkeypatch):
    from litefupzl.oneshot import session

    calls = []
    recorder = Recorder()

    class Page:
        def __init__(self):
            self.response_listener = None

        def on(self, event, listener):
            assert event == "response"
            self.response_listener = listener

        def remove_listener(self, event, listener):
            assert event == "response"
            assert self.response_listener is listener
            self.response_listener = None

    class Context:
        async def add_cookies(self, cookies):
            calls.append(("add_cookies", cookies))

        async def cookies(self, urls):
            assert urls == ["https://linux.do"]
            return [{"name": "_t", "value": "context-cookie-secret", "domain": "linux.do", "path": "/"}]

    class Request:
        headers = {}

        def __init__(self, headers):
            self.complete_headers = headers
            self.all_headers_calls = 0

        async def all_headers(self):
            self.all_headers_calls += 1
            return self.complete_headers

    class Response:
        headers = {}

        def __init__(self, url, status, request, headers):
            self.url = url
            self.status = status
            self.request = request
            self.complete_headers = headers
            self.headers_array_calls = 0

        async def headers_array(self):
            self.headers_array_calls += 1
            return self.complete_headers

    page = Page()
    responses = []

    async def fake_goto(current_page, url, **kwargs):
        calls.append(("goto", current_page, url, kwargs))
        response = Response(
            "https://linux.do/?query=url-secret",
            200,
            Request({"COOKIE": "_t=request-cookie-secret; other=private"}),
            [
                {
                    "name": "Set-Cookie",
                    "value": "_t=navigation-cookie-secret; Path=/; Domain=linux.do; Secure; HttpOnly",
                },
                {"name": "set-cookie", "value": "_forum_session=private-session; Path=/"},
            ],
        )
        responses.append(response)
        current_page.response_listener(response)

    async def fail_reload(*args, **kwargs):  # pragma: no cover - must not run
        raise AssertionError("fresh auth page must not be reloaded")

    async def fake_wait(current_page, *, timeout_seconds):
        assert current_page is page
        assert timeout_seconds == 20
        assert current_page.response_listener is not None
        response = Response(
            "https://linux.do/session/current.json?query=url-secret",
            200,
            Request({"cookie": "other=private"}),
            [],
        )
        responses.append(response)
        current_page.response_listener(response)
        return "ok"

    monkeypatch.setattr(session, "safe_goto", fake_goto)
    monkeypatch.setattr(session, "safe_reload", fail_reload)
    monkeypatch.setattr(session, "_wait_for_browser_login", fake_wait)

    cookies = [{"name": "_t", "value": "redacted", "domain": "linux.do", "path": "/"}]
    state = await session._bootstrap_cookie_session(
        page,
        Context(),
        cookies,
        recorder=recorder,
        slot_alias="slot-001",
    )

    assert state == "ok"
    assert calls == [
        ("add_cookies", cookies),
        ("goto", page, "https://linux.do/", {"timeout": 90_000}),
    ]
    lifecycle_events = [
        (step, status)
        for _, step, status, _ in recorder.events
        if step in {"login-cookie-injection", "login-auth-navigation", "login-cookie-state"}
    ]
    assert lifecycle_events == [
        ("login-cookie-injection", "started"),
        ("login-cookie-injection", "finished"),
        ("login-cookie-state", "observed"),
        ("login-auth-navigation", "started"),
        ("login-auth-navigation", "finished"),
        ("login-cookie-state", "observed"),
        ("login-cookie-state", "observed"),
    ]
    observations = [
        event[3]["code"]
        for event in recorder.events
        if event[1] == "login-http-observation"
    ]
    assert observations == [
        "HOME_HTTP_200_REQ_T_SENT_SET_T_ROOT",
        "SESSION_HTTP_200_REQ_T_ABSENT_NO_SET_T",
    ]
    assert [response.request.all_headers_calls for response in responses] == [1, 1]
    assert [response.headers_array_calls for response in responses] == [1, 1]
    assert page.response_listener is None

    recorded_events = repr(recorder.events)
    for secret in (
        "context-cookie-secret",
        "request-cookie-secret",
        "navigation-cookie-secret",
        "private-session",
        "url-secret",
        "other=private",
    ):
        assert secret not in recorded_events


def test_login_cookie_response_observer_handles_scopes_expiration_and_default_path():
    from litefupzl.oneshot.session import _login_cookie_response_code

    root_default_path = _login_cookie_response_code(
        200,
        {"Cookie": "_t=synthetic"},
        [{"name": "Set-Cookie", "value": "_t=current"}],
        response_url="https://linux.do/index.html",
    )
    deleted_by_expires = _login_cookie_response_code(
        200,
        {"Cookie": "_t=synthetic"},
        [{"name": "Set-Cookie", "value": "_t=old; Expires=Wed, 21 Oct 2015 07:28:00 GMT; Path=/"}],
        response_url="https://linux.do/",
    )
    latest_scope_wins = _login_cookie_response_code(
        200,
        {"Cookie": "_t=synthetic"},
        [
            {"name": "Set-Cookie", "value": "_t=old; Path=/; Domain=linux.do"},
            {"name": "Set-Cookie", "value": "_t=; Max-Age=0; Path=/; Domain=linux.do"},
            {"name": "Set-Cookie", "value": "_t=other-scope; Path=/session; Domain=linux.do"},
        ],
        response_url="https://linux.do/session/current.json",
    )

    assert root_default_path.endswith("SET_T_ROOT")
    assert deleted_by_expires.endswith("DELETE_T_ROOT")
    assert latest_scope_wins.endswith("DELETE_T_ROOT+SET_T_OTHER_SCOPE")
