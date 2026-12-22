from types import SimpleNamespace

import pytest


class Recorder:
    def __init__(self):
        self.events = []

    def emit(self, slot, step, status, **kwargs):
        self.events.append((slot, step, status, kwargs))


def test_login_diagnostics_only_publish_fixed_phases_and_states():
    from litefupzl.oneshot import session

    recorder = Recorder()
    session._emit_login_probe(recorder, "slot-001", "bootstrap", "proof_failed")
    session._emit_login_probe(recorder, "slot-001", "identity", "private-cookie-value")
    session._emit_login_probe(recorder, "slot-001", "private-username", "ok")

    assert recorder.events == [
        ("slot-001", "login-bootstrap", "observed", {"code": "PROOF_FAILED"}),
        ("slot-001", "login-identity", "observed", {"code": "UNKNOWN"}),
    ]


@pytest.mark.asyncio
async def test_proof_failure_and_cleared_cookie_are_separate_observations(monkeypatch):
    from litefupzl.oneshot import session

    async def bootstrap(*_args, **_kwargs):
        return "ok"

    async def require_proof(*_args, **_kwargs):
        return "proof_failed"

    async def has_cookie(_page):
        return False

    monkeypatch.setattr(session, "_bootstrap_cookie_session", bootstrap)
    monkeypatch.setattr(session, "_require_authenticated_login_proof", require_proof)
    monkeypatch.setattr(session, "_browser_has_login_cookie", has_cookie)
    recorder = Recorder()

    state = await session._ensure_logged_in(
        SimpleNamespace(),
        SimpleNamespace(),
        "_t=synthetic",
        recorder=recorder,
        slot_alias="slot-001",
    )

    assert state == "cookie_invalid"
    assert recorder.events == [
        ("slot-001", "login-bootstrap", "observed", {"code": "PROOF_FAILED"}),
        ("slot-001", "login-cookie-rejected", "observed", {"code": "MISSING"}),
    ]


@pytest.mark.asyncio
async def test_missing_repository_cannot_be_reported_as_unchanged(monkeypatch):
    from litefupzl.oneshot import session
    from litefupzl.oneshot.github_sync import CookieRefreshError

    monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)
    config = SimpleNamespace(cookie_refresh_enabled=True, actions_admin_token="synthetic")

    with pytest.raises(CookieRefreshError, match="COOKIE_REFRESH_CONFIG_MISSING"):
        await session._maybe_refresh_cookie_secret(None, SimpleNamespace(), config)
