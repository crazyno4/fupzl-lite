from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from litefupzl.oneshot.models import SlotConfig, SlotResult, SlotStatus, WarningCode, utc_now_iso


def test_cookie_refresh_probe_metadata_transport_rejects_redirects():
    from apps.litefupzl import cookie_refresh_probe

    handler = next(
        item
        for item in cookie_refresh_probe._URL_OPENER.handlers
        if isinstance(item, cookie_refresh_probe._RejectRedirect)
    )

    assert handler.redirect_request(None, None, 302, "", {}, "https://untrusted.invalid") is None


@pytest.mark.asyncio
async def test_schedule_does_not_bypass_runtime_cookie_refresh_when_enabled(monkeypatch):
    from litefupzl.oneshot import session

    calls = []

    async def fake_refresh_slot_cookie_secret_from_context(*args, **kwargs):
        calls.append(kwargs)
        return True

    monkeypatch.setenv("GITHUB_EVENT_NAME", "schedule")
    monkeypatch.setenv("LITEFUPZL_ACTIONS_ADMIN_TOKEN", "redacted-token")
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    monkeypatch.setattr(session, "refresh_slot_cookie_secret_from_context", fake_refresh_slot_cookie_secret_from_context)

    config = SimpleNamespace(cookie_refresh_enabled=True, cookies=["_t=old"], browser_name="chromium")
    slot = SlotConfig(slot_index=1, slot_alias="slot-001", cookie="_t=old", duration_minutes=1)

    refreshed = await session._maybe_refresh_cookie_secret(object(), slot, config)

    assert refreshed is True
    assert len(calls) == 1
    assert calls[0]["slot_index"] == 1
    assert calls[0]["repository"] == "owner/repo"
    assert "validate_cookie_string" not in calls[0]


@pytest.mark.asyncio
async def test_cookie_refresh_runtime_still_requires_enabled_flag(monkeypatch):
    from litefupzl.oneshot import session

    async def fail_if_called(*args, **kwargs):  # pragma: no cover - must not run
        raise AssertionError("refresh should not be called when disabled")

    monkeypatch.setenv("GITHUB_EVENT_NAME", "schedule")
    monkeypatch.setenv("LITEFUPZL_ACTIONS_ADMIN_TOKEN", "redacted-token")
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    monkeypatch.setattr(session, "refresh_slot_cookie_secret_from_context", fail_if_called)

    config = SimpleNamespace(cookie_refresh_enabled=False, cookies=["_t=old"], browser_name="chromium")
    slot = SlotConfig(slot_index=1, slot_alias="slot-001", cookie="_t=old", duration_minutes=1)

    refreshed = await session._maybe_refresh_cookie_secret(object(), slot, config)

    assert refreshed is False


@pytest.mark.asyncio
async def test_enabled_cookie_refresh_requires_admin_token_in_actions(monkeypatch):
    from litefupzl.oneshot import session

    monkeypatch.delenv("LITEFUPZL_ACTIONS_ADMIN_TOKEN", raising=False)
    monkeypatch.delenv("FUCKPZL_ACTIONS_ADMIN_TOKEN", raising=False)
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")

    config = SimpleNamespace(cookie_refresh_enabled=True, cookies=["_t=old"], browser_name="chromium")
    slot = SlotConfig(slot_index=1, slot_alias="slot-001", cookie="_t=old", duration_minutes=1)

    with pytest.raises(session.CookieRefreshError, match="COOKIE_REFRESH_CONFIG_MISSING"):
        await session._maybe_refresh_cookie_secret(object(), slot, config)


@pytest.mark.asyncio
async def test_enabled_cookie_refresh_requires_github_repository(monkeypatch):
    from litefupzl.oneshot import session

    monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)
    monkeypatch.delenv("LITEFUPZL_ACTIONS_ADMIN_TOKEN", raising=False)
    monkeypatch.delenv("FUCKPZL_ACTIONS_ADMIN_TOKEN", raising=False)

    config = SimpleNamespace(cookie_refresh_enabled=True, cookies=["_t=old"], actions_admin_token="redacted")
    slot = SlotConfig(slot_index=1, slot_alias="slot-001", cookie="_t=old", duration_minutes=1)

    with pytest.raises(session.CookieRefreshError, match="COOKIE_REFRESH_CONFIG_MISSING"):
        await session._maybe_refresh_cookie_secret(object(), slot, config)


def test_cookie_refresh_failure_escalates_successful_slot_to_warning():
    from litefupzl.oneshot.session import _mark_cookie_refresh_failure

    result = SlotResult(
        slot_index=1,
        slot_alias="slot-001",
        started_at=utc_now_iso(),
        status=SlotStatus.SUCCESS,
    )

    _mark_cookie_refresh_failure(result)

    assert result.status is SlotStatus.WARNING
    assert result.warning_codes == [WarningCode.COOKIE_REFRESH_FAILED.value]


@pytest.mark.asyncio
async def test_final_cookie_refresh_updates_slot_source(monkeypatch):
    from litefupzl.oneshot import session

    class Recorder:
        def __init__(self):
            self.events = []

        def emit(self, slot, step, status, **kwargs):
            self.events.append((slot, step, status, kwargs))

    config = SimpleNamespace(cookie_refresh_enabled=True, cookies=["_t=old"])
    slot = SlotConfig(slot_index=1, slot_alias="slot-001", cookie="_t=old", duration_minutes=1)
    result = SlotResult(slot_index=1, slot_alias="slot-001", started_at=utc_now_iso())
    recorder = Recorder()

    async def refreshed(*_args, **_kwargs):
        config.cookies[0] = "_t=new"
        return True

    monkeypatch.setattr(session, "_maybe_refresh_cookie_secret", refreshed)

    assert await session._finalize_cookie_refresh(object(), slot, config, result, recorder) is True
    assert slot.cookie == "_t=new"
    assert result.cookie_refresh_ok is True
    assert any(event[1:3] == ("cookie-refresh", "ok") for event in recorder.events)


@pytest.mark.asyncio
async def test_final_cookie_refresh_failure_marks_slot_warning(monkeypatch):
    from litefupzl.oneshot import session

    class Recorder:
        def __init__(self):
            self.events = []

        def emit(self, slot, step, status, **kwargs):
            self.events.append((slot, step, status, kwargs))

    config = SimpleNamespace(cookie_refresh_enabled=True, cookies=["_t=old"])
    slot = SlotConfig(slot_index=1, slot_alias="slot-001", cookie="_t=old", duration_minutes=1)
    result = SlotResult(slot_index=1, slot_alias="slot-001", started_at=utc_now_iso())
    recorder = Recorder()

    async def rejected(*_args, **_kwargs):
        raise session.CookieRefreshError("COOKIE_REFRESH_HTTP_401")

    monkeypatch.setattr(session, "_maybe_refresh_cookie_secret", rejected)

    assert await session._finalize_cookie_refresh(object(), slot, config, result, recorder) is False
    assert WarningCode.COOKIE_REFRESH_FAILED.value in result.warning_codes
    assert any(event[3].get("code") == "COOKIE_REFRESH_HTTP_401" for event in recorder.events)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("browser_cookies", "safe_code"),
    [
        pytest.param([], "COOKIE_REFRESH_LOGIN_COOKIE_MISSING", id="missing"),
        pytest.param(
            [{"name": "_forum_session", "value": "session-only"}],
            "COOKIE_REFRESH_LOGIN_COOKIE_MISSING",
            id="forum-session-only",
        ),
        pytest.param(
            [{"name": "locale", "value": "zh"}],
            "COOKIE_REFRESH_LOGIN_COOKIE_MISSING",
            id="missing-with-other-cookie-changed",
        ),
        pytest.param([{"name": "_t", "value": None}], "COOKIE_REFRESH_LOGIN_COOKIE_MISSING", id="null"),
        pytest.param([{"name": "_t", "value": ""}], "COOKIE_REFRESH_LOGIN_COOKIE_EMPTY", id="empty"),
        pytest.param(
            [{"name": "_t", "value": " \t\r\n "}],
            "COOKIE_REFRESH_LOGIN_COOKIE_EMPTY",
            id="whitespace",
        ),
    ],
)
async def test_final_cookie_refresh_rejects_invalid_context_login_cookie_without_writing(
    monkeypatch, browser_cookies, safe_code
):
    from litefupzl.oneshot import github_sync, session

    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    secret_writer = Mock()
    monkeypatch.setattr(github_sync, "update_repository_secret", secret_writer)
    original_cookie = "_t=old-token; locale=en"
    cookie_strings = [original_cookie, "_t=second-token"]
    config = SimpleNamespace(cookie_refresh_enabled=True, cookies=cookie_strings, actions_admin_token="redacted")
    slot = SlotConfig(slot_index=1, slot_alias="slot-001", cookie=original_cookie, duration_minutes=1)
    result = SlotResult(
        slot_index=1,
        slot_alias="slot-001",
        started_at=utc_now_iso(),
        status=SlotStatus.SUCCESS,
    )
    recorder = SimpleNamespace(emit=Mock())
    context = SimpleNamespace(cookies=AsyncMock(return_value=browser_cookies))

    assert await session._finalize_cookie_refresh(context, slot, config, result, recorder) is False

    context.cookies.assert_awaited_once_with(["https://linux.do"])
    secret_writer.assert_not_called()
    assert config.cookies is cookie_strings
    assert config.cookies == [original_cookie, "_t=second-token"]
    assert slot.cookie == original_cookie
    assert result.status is SlotStatus.WARNING
    assert WarningCode.COOKIE_REFRESH_FAILED.value in result.warning_codes
    recorder.emit.assert_called_once_with(
        slot.slot_alias, "cookie-refresh", "warning", level="warning", code=safe_code
    )


@pytest.mark.asyncio
async def test_final_cookie_refresh_context_failure_keeps_secret_and_config_cookies(monkeypatch):
    from litefupzl.oneshot import github_sync, session

    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    secret_writer = Mock()
    monkeypatch.setattr(github_sync, "update_repository_secret", secret_writer)
    config = SimpleNamespace(cookie_refresh_enabled=True, cookies=["_t=old"], actions_admin_token="redacted")
    slot = SlotConfig(slot_index=1, slot_alias="slot-001", cookie="_t=old", duration_minutes=1)
    result = SlotResult(slot_index=1, slot_alias="slot-001", started_at=utc_now_iso())
    recorder = SimpleNamespace(emit=Mock())
    context = SimpleNamespace(cookies=AsyncMock(side_effect=RuntimeError("sensitive context details")))

    assert await session._finalize_cookie_refresh(context, slot, config, result, recorder) is False

    context.cookies.assert_awaited_once_with(["https://linux.do"])
    secret_writer.assert_not_called()
    assert config.cookies == ["_t=old"]
    assert slot.cookie == "_t=old"
    recorder.emit.assert_called_once_with(
        slot.slot_alias, "cookie-refresh", "warning", level="warning", code="COOKIE_REFRESH_CONTEXT_RUNTIMEERROR"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("context_token", "expected_cookie", "expected_status", "expected_writes"),
    [
        ("current", "_t=current", "unchanged", 0),
        ("rotated", "_t=rotated", "ok", 1),
    ],
)
async def test_final_cookie_refresh_emits_login_cookie_present_after_context_check(
    monkeypatch, context_token, expected_cookie, expected_status, expected_writes
):
    from litefupzl.oneshot import github_sync, session

    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    secret_writer = Mock()
    monkeypatch.setattr(github_sync, "update_repository_secret", secret_writer)
    config = SimpleNamespace(cookie_refresh_enabled=True, cookies=["_t=current"], actions_admin_token="redacted")
    slot = SlotConfig(slot_index=1, slot_alias="slot-001", cookie="_t=current", duration_minutes=1)
    result = SlotResult(slot_index=1, slot_alias="slot-001", started_at=utc_now_iso())
    recorder = SimpleNamespace(emit=Mock())
    context = SimpleNamespace(cookies=AsyncMock(return_value=[{"name": "_t", "value": context_token}]))

    assert await session._finalize_cookie_refresh(context, slot, config, result, recorder) is True

    context.cookies.assert_awaited_once_with(["https://linux.do"])
    assert secret_writer.call_count == expected_writes
    assert config.cookies == [expected_cookie]
    assert slot.cookie == expected_cookie
    recorder.emit.assert_called_once_with(
        slot.slot_alias, "cookie-refresh", expected_status, code="COOKIE_REFRESH_LOGIN_COOKIE_PRESENT"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "warning_codes", "reading_confirmed", "expected_exit", "expected_summary"),
    [
        pytest.param(
            SlotStatus.WARNING,
            [WarningCode.COOKIE_REFRESH_FAILED.value],
            True,
            2,
            "runtime_error",
            id="persistence-failure-fails-oneshot",
        ),
        pytest.param(
            SlotStatus.WARNING,
            [WarningCode.TIMINGS_REJECTED.value],
            True,
            2,
            "runtime_error",
            id="timings-rejection-fails-oneshot",
        ),
        pytest.param(
            SlotStatus.WARNING,
            [WarningCode.TOPIC_FETCH_FAILED.value],
            False,
            2,
            "runtime_error",
            id="missing-topic-queue-fails-oneshot",
        ),
        pytest.param(
            SlotStatus.WARNING,
            [WarningCode.NEW_TOPIC_TARGET_UNMET.value],
            True,
            0,
            "success",
            id="unrelated-warning-keeps-compatible-exit-code",
        ),
        pytest.param(
            SlotStatus.COOKIE_INVALID,
            [],
            False,
            1,
            "auth_failed",
            id="login-failure-keeps-auth-exit-code",
        ),
    ],
)
async def test_cookie_refresh_failure_is_not_reported_as_successful_oneshot(
    monkeypatch, tmp_path, status, warning_codes, reading_confirmed, expected_exit, expected_summary
):
    from litefupzl.oneshot import orchestrator

    config = SimpleNamespace(output_dir=tmp_path, cookies=["_t=synthetic"], duration_minutes=1)
    monkeypatch.setattr(orchestrator, "load_oneshot_env", lambda: config)

    async def fake_session_runner(slot, _config, _recorder):
        return SlotResult(
            slot_index=slot.slot_index,
            slot_alias=slot.slot_alias,
            started_at=utc_now_iso(),
            finished_at=utc_now_iso(),
            status=status,
            login_ok=status is SlotStatus.WARNING,
            read_ok=reading_confirmed,
            timings_success_count=int(reading_confirmed),
            warning_codes=list(warning_codes),
        )

    exit_code = await orchestrator.run_oneshot(session_runner=fake_session_runner)

    assert exit_code == expected_exit
    summary = __import__("json").loads((tmp_path / "oneshot_summary.json").read_text(encoding="utf-8"))
    assert summary["final_status"] == expected_summary
