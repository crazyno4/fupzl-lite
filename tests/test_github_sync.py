import asyncio
import json
from threading import Event
from unittest.mock import Mock

import pytest


class _CookieContext:
    def __init__(self, token="new-token"):
        self.token = token

    async def cookies(self, urls):
        assert urls == ["https://linux.do"]
        return [
            {"name": "_t", "value": self.token, "domain": "linux.do", "path": "/"},
            {"name": "cf_clearance", "value": "volatile", "domain": "linux.do", "path": "/"},
        ]


def test_secret_transport_has_a_finite_default_timeout(monkeypatch):
    from litefupzl.oneshot import github_sync

    request = object()
    open_request = Mock()
    monkeypatch.setattr(github_sync._URL_OPENER, "open", open_request)

    assert github_sync._open_request(request) is open_request.return_value

    open_request.assert_called_once_with(request, timeout=20)


@pytest.mark.asyncio
@pytest.mark.parametrize("write_fails", [False, True])
async def test_cancelled_secret_write_settles_worker_and_memory_before_propagating(monkeypatch, write_fails):
    from litefupzl.oneshot import github_sync

    started = Event()
    release = Event()
    finished = Event()
    writes = []
    cookies = ["_t=old-token", "_t=second-token"]

    def write(**kwargs):
        started.set()
        try:
            assert release.wait(2)
            if write_fails:
                raise github_sync.CookieRefreshError("COOKIE_REFRESH_HTTP_403")
            writes.append(json.loads(kwargs["secret_value"]))
        finally:
            finished.set()

    monkeypatch.setattr(github_sync, "update_repository_secret", write)
    task = asyncio.create_task(github_sync.refresh_slot_cookie_secret_from_context(
        _CookieContext(), original_cookie_string=cookies[0], cookie_strings=cookies, slot_index=1,
        admin_token="redacted", repository="owner/repo", base_url="https://linux.do",
    ))
    try:
        assert await asyncio.to_thread(started.wait, 1)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=1)
        assert finished.is_set()
        assert cookies == (["_t=old-token", "_t=second-token"] if write_fails else ["_t=new-token", "_t=second-token"])
        assert writes == ([] if write_fails else [["_t=new-token", "_t=second-token"]])
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)


def test_authenticated_secret_transport_rejects_redirects():
    from litefupzl.oneshot import github_sync

    handler = next(
        item for item in github_sync._URL_OPENER.handlers if isinstance(item, github_sync._RejectRedirect)
    )

    assert handler.redirect_request(None, None, 302, "", {}, "https://untrusted.invalid") is None


@pytest.mark.parametrize(
    ("browser_cookies", "safe_code"),
    [
        pytest.param([], "COOKIE_REFRESH_LOGIN_COOKIE_MISSING", id="missing"),
        pytest.param(
            [{"name": "_forum_session", "value": "session-only"}],
            "COOKIE_REFRESH_LOGIN_COOKIE_MISSING",
            id="forum-session-only",
        ),
        pytest.param([{"name": "_t"}], "COOKIE_REFRESH_LOGIN_COOKIE_MISSING", id="missing-value"),
        pytest.param([{"name": "_t", "value": None}], "COOKIE_REFRESH_LOGIN_COOKIE_MISSING", id="null"),
        pytest.param([{"name": "_t", "value": ""}], "COOKIE_REFRESH_LOGIN_COOKIE_EMPTY", id="empty"),
        pytest.param(
            [{"name": "_t", "value": " \t\r\n "}],
            "COOKIE_REFRESH_LOGIN_COOKIE_EMPTY",
            id="whitespace",
        ),
    ],
)
def test_build_refresh_cookie_string_requires_final_context_login_cookie(browser_cookies, safe_code):
    from litefupzl.oneshot import github_sync

    with pytest.raises(github_sync.CookieRefreshError) as exc_info:
        github_sync.build_refresh_cookie_string(browser_cookies, "_t=old-token; locale=en")

    assert exc_info.value.safe_code == safe_code
    assert str(exc_info.value) == safe_code


@pytest.mark.parametrize(
    ("browser_cookies", "original_cookie_string", "expected"),
    [
        ([{"name": "locale", "value": "zh"}], "locale=en; theme=dark", "locale=zh; theme=dark"),
        ([{"name": "_t", "value": ""}], "locale=en", "locale=en"),
        ([], "_forum_session=old-session; cf_clearance=old-clearance", None),
        ([{"name": "_t", "value": "new-token"}], "", None),
        (
            [
                {"name": "_t", "value": "new-token"},
                {"name": "_forum_session", "value": "new-session"},
                {"name": "cf_clearance", "value": "new-clearance"},
                {"name": "extra", "value": "browser-only"},
            ],
            "_t=old-token; _forum_session=old-session; cf_clearance=old-clearance; locale=en",
            "_t=new-token; locale=en",
        ),
    ],
)
def test_build_refresh_cookie_string_preserves_original_cookie_policy(browser_cookies, original_cookie_string, expected):
    from litefupzl.oneshot import github_sync

    assert github_sync.build_refresh_cookie_string(browser_cookies, original_cookie_string) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("context_token", "expected_cookie"),
    [
        ("new-token", "_t=new-token"),
        ("synthetic/value+plus==", "_t=synthetic%2Fvalue%2Bplus%3D%3D"),
        ("synthetic%2fvalue%2bplus%3d%3d", "_t=synthetic%2Fvalue%2Bplus%3D%3D"),
        ("%20", "_t=%20"),
        ("synthetic%252Fvalue", "_t=synthetic%252Fvalue"),
    ],
)
async def test_cookie_refresh_persists_latest_context_token_and_updates_slot_source(
    monkeypatch, context_token, expected_cookie
):
    from litefupzl.oneshot import github_sync

    writes = []

    def fake_update_repository_secret(**kwargs):
        writes.append(kwargs)

    monkeypatch.setattr(github_sync, "update_repository_secret", fake_update_repository_secret)
    cookie_strings = ["_t=old-token", "_t=second-token"]

    refreshed = await github_sync.refresh_slot_cookie_secret_from_context(
        _CookieContext(context_token),
        original_cookie_string=cookie_strings[0],
        cookie_strings=cookie_strings,
        slot_index=1,
        admin_token="redacted",
        repository="owner/repo",
        base_url="https://linux.do",
    )

    assert refreshed is True
    assert len(writes) == 1
    assert json.loads(writes[0]["secret_value"]) == [expected_cookie, "_t=second-token"]
    assert cookie_strings == [expected_cookie, "_t=second-token"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("original_cookie_string", "context_token"),
    [
        ("_t=old-token", "old-token"),
        ("_t=synthetic/value+plus==", "synthetic%2Fvalue%2Bplus%3D%3D"),
        ("_t=synthetic%2Fvalue%2Bplus%3D%3D", "synthetic/value+plus=="),
        ("_t=%20", "%20"),
    ],
)
async def test_cookie_refresh_accepts_unchanged_valid_context_token(monkeypatch, original_cookie_string, context_token):
    from litefupzl.oneshot import github_sync

    secret_writer = Mock()
    monkeypatch.setattr(github_sync, "update_repository_secret", secret_writer)
    cookie_strings = [original_cookie_string, "_t=second-token"]

    refreshed = await github_sync.refresh_slot_cookie_secret_from_context(
        _CookieContext(context_token),
        original_cookie_string=original_cookie_string,
        cookie_strings=cookie_strings,
        slot_index=1,
        admin_token="redacted",
        repository="owner/repo",
        base_url="https://linux.do",
    )

    assert refreshed is False
    secret_writer.assert_not_called()
    assert cookie_strings == [original_cookie_string, "_t=second-token"]


@pytest.mark.asyncio
async def test_failed_secret_update_does_not_mutate_slot_source(monkeypatch):
    from litefupzl.oneshot import github_sync

    secret_writer = Mock(side_effect=github_sync.CookieRefreshError("COOKIE_REFRESH_HTTP_403"))
    monkeypatch.setattr(github_sync, "update_repository_secret", secret_writer)
    cookie_strings = ["_t=old-token", "_t=second-token"]

    with pytest.raises(github_sync.CookieRefreshError, match="COOKIE_REFRESH_HTTP_403"):
        await github_sync.refresh_slot_cookie_secret_from_context(
            _CookieContext(),
            original_cookie_string=cookie_strings[0],
            cookie_strings=cookie_strings,
            slot_index=1,
            admin_token="redacted",
            repository="owner/repo",
            base_url="https://linux.do",
        )

    secret_writer.assert_called_once()
    assert cookie_strings == ["_t=old-token", "_t=second-token"]


@pytest.mark.asyncio
async def test_failed_cookie_validation_does_not_mutate_slot_source(monkeypatch):
    from litefupzl.oneshot import github_sync

    async def reject(_cookie_string):
        return False

    def fail_if_written(**_kwargs):  # pragma: no cover - must not run
        raise AssertionError("rejected cookie must not be persisted")

    monkeypatch.setattr(github_sync, "update_repository_secret", fail_if_written)
    cookie_strings = ["_t=old-token"]

    with pytest.raises(github_sync.CookieRefreshError, match="COOKIE_REFRESH_VALIDATION_FAILED"):
        await github_sync.refresh_slot_cookie_secret_from_context(
            _CookieContext(),
            original_cookie_string=cookie_strings[0],
            cookie_strings=cookie_strings,
            slot_index=1,
            admin_token="redacted",
            repository="owner/repo",
            base_url="https://linux.do",
            validate_cookie_string=reject,
        )

    assert cookie_strings == ["_t=old-token"]
