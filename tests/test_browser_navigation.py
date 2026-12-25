import ast
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.fixture
def navigation_javascript():
    import playwright
    from litefupzl.browser import navigation

    tree = ast.parse(Path(navigation.__file__).read_text(encoding="utf-8"))
    scripts = [
        node.args[0].value
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "evaluate"
        and node.args
        and isinstance(node.args[0], ast.Constant)
        and isinstance(node.args[0].value, str)
    ]
    assert scripts
    driver = Path(playwright.__file__).parent / "driver" / ("node.exe" if sys.platform == "win32" else "node")
    return driver, scripts


def test_navigation_evaluate_scripts_are_valid_javascript(navigation_javascript):
    driver, scripts = navigation_javascript
    result = subprocess.run(
        [str(driver), "--check"],
        input="\n".join(f"{{ const evaluate = ({script}); }}" for script in scripts),
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("visible_success", [False, True])
def test_challenge_waiting_state_uses_visible_text(navigation_javascript, visible_success):
    driver, scripts = navigation_javascript
    script = next(script for script in scripts if "hasWaitingText:" in script)
    message = "Verification successful. Waiting..."
    body = {"innerText": message if visible_success else "Verify you are human", "textContent": message}
    program = (
        f"global.document = {{ body: {json.dumps(body)}, querySelectorAll: () => [], querySelector: () => null }};\n"
        "global.window = {};\n"
        f"console.log(JSON.stringify(({script})()));"
    )
    result = subprocess.run([str(driver)], input=program, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["hasWaitingText"] is visible_success


def test_turnstile_checkbox_target_uses_left_control_not_wide_label_center():
    from litefupzl.browser.navigation import _turnstile_checkbox_target

    assert _turnstile_checkbox_target(
        {"x": 521.0, "y": 324.5, "width": 174.9, "height": 24.0}
    ) == (533.0, 336.5)
    assert _turnstile_checkbox_target(
        {"x": 10.0, "y": 20.0, "width": 20.0, "height": 20.0}
    ) == (20.0, 30.0)


def test_turnstile_pixel_targets_cover_current_checkbox_center():
    from litefupzl.browser.navigation import (
        TURNSTILE_POST_CLICK_WAIT_SECONDS,
        _TURNSTILE_PIXEL_TARGETS,
        _is_usable_turnstile_box,
    )

    assert _TURNSTILE_PIXEL_TARGETS[0] == (0.07, 0.50)
    assert all(0.42 <= y_ratio <= 0.58 for _, y_ratio in _TURNSTILE_PIXEL_TARGETS)
    assert TURNSTILE_POST_CLICK_WAIT_SECONDS >= 8.0
    assert _is_usable_turnstile_box({"width": 300, "height": 65}) is True
    assert _is_usable_turnstile_box({"width": 960, "height": 284}) is False


def test_challenge_return_url_removes_only_transient_cf_tokens():
    from litefupzl.browser.navigation import _challenge_return_url

    assert _challenge_return_url(
        "https://aapl.eu.cc/?foo=1&__cf_chl_rt_tk=secret&bar=2#fragment"
    ) == "https://aapl.eu.cc/?foo=1&bar=2"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body_text",
    [
        "Verification successful. Waiting...",
        "Verification succeeded. Waiting...",
    ],
)
async def test_waiting_verification_text_overrides_challenge_error(
    monkeypatch,
    body_text,
):
    from litefupzl.browser import navigation

    class Context:
        async def cookies(self, _urls):
            return []

    class Page:
        url = "https://linux.do/challenge"
        frames = []
        context = Context()

        async def title(self):
            return "Just a moment..."

        async def query_selector(self, _selector):
            return None

        async def evaluate(self, script):
            waiting_pattern = re.search(
                r"hasWaitingText:\s*/([^/]+)/i\.test\(text\)",
                script,
            )
            assert waiting_pattern is not None
            return {
                "cType": "managed",
                "hasChallengeError": True,
                "hasVisibleChallengeIframe": True,
                "hasTurnstileInput": True,
                "hasVisibleInteractiveControl": True,
                "hasWaitingText": bool(
                    re.search(waiting_pattern.group(1), body_text, re.IGNORECASE)
                ),
                "hasChallengeText": False,
            }

    page = Page()
    state = await navigation.classify_cf_challenge(page)

    assert state["kind"] == "waiting"


@pytest.mark.asyncio
async def test_handle_waiting_challenge_does_not_click_turnstile(monkeypatch):
    from types import SimpleNamespace

    from litefupzl.browser import navigation

    waiting = {
        "active": True,
        "kind": "waiting",
        "url": "https://linux.do/challenge",
    }
    clicks = []

    async def fake_classify(_page):
        return waiting

    async def unexpected_click(_page):
        clicks.append(True)
        return True

    async def no_sleep(_seconds):
        return None

    async def recovered(_page, _url):
        return True

    monkeypatch.setattr(navigation, "classify_cf_challenge", fake_classify)
    monkeypatch.setattr(navigation, "_attempt_turnstile_click", unexpected_click)
    monkeypatch.setattr(navigation, "_recover_after_challenge_timeout", recovered)
    monkeypatch.setattr(navigation.asyncio, "sleep", no_sleep)

    page = SimpleNamespace(url="https://linux.do/challenge")
    await navigation.handle_cf_challenge(page, timeout_seconds=1)

    assert clicks == []


@pytest.mark.asyncio
async def test_handle_cf_challenge_allows_automatic_navigation_after_clearance(monkeypatch):
    from litefupzl.browser import navigation

    states = iter(
        [
            {"active": True, "kind": "clearance_pending", "url": "https://aapl.eu.cc/?__cf_chl_rt_tk=x"},
            {"active": True, "kind": "clearance_pending", "url": "https://aapl.eu.cc/?__cf_chl_rt_tk=x"},
            {"active": False, "kind": "not_challenge", "url": "https://aapl.eu.cc/"},
            {"active": False, "kind": "not_challenge", "url": "https://aapl.eu.cc/"},
            {"active": False, "kind": "not_challenge", "url": "https://aapl.eu.cc/"},
        ]
    )
    resumed = []

    async def fake_classify(_page):
        return next(states)

    async def fake_resume(_page, url):
        resumed.append(url)

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(navigation, "classify_cf_challenge", fake_classify)
    monkeypatch.setattr(navigation, "_resume_after_clearance", fake_resume)
    monkeypatch.setattr(navigation.asyncio, "sleep", no_sleep)

    await navigation.handle_cf_challenge(object(), timeout_seconds=10)

    assert resumed == []


@pytest.mark.asyncio
async def test_handle_cf_challenge_tries_final_navigation_without_visible_clearance(monkeypatch):
    from types import SimpleNamespace

    from litefupzl.browser import navigation

    states = iter(
        [
            {"active": True, "kind": "managed", "url": "https://linux.do/challenge?__cf_chl_rt_tk=x"},
            {"active": True, "kind": "managed", "url": "https://linux.do/challenge?__cf_chl_rt_tk=x"},
            {"active": True, "kind": "waiting", "url": "https://linux.do/challenge"},
            {"active": False, "kind": "not_challenge", "url": "https://linux.do/challenge"},
        ]
    )
    resumed = []

    async def fake_classify(_page):
        return next(states)

    async def fake_resume(_page, url):
        resumed.append(url)

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(navigation, "classify_cf_challenge", fake_classify)
    monkeypatch.setattr(navigation, "_resume_after_clearance", fake_resume)
    monkeypatch.setattr(navigation.asyncio, "sleep", no_sleep)

    page = SimpleNamespace(url="https://linux.do/challenge?__cf_chl_rt_tk=x")
    await navigation.handle_cf_challenge(page, timeout_seconds=1)

    assert resumed == ["https://linux.do/challenge"]


@pytest.mark.asyncio
async def test_final_challenge_recovery_can_require_second_target_request(monkeypatch):
    from litefupzl.browser import navigation

    resumed = []
    exit_results = iter([False, True])

    async def fake_resume(_page, url):
        resumed.append(url)

    async def fake_wait(_page, *, timeout_seconds):
        assert timeout_seconds == 20
        return next(exit_results)

    monkeypatch.setattr(navigation, "_resume_after_clearance", fake_resume)
    monkeypatch.setattr(navigation, "_wait_for_challenge_exit", fake_wait)

    recovered = await navigation._recover_after_challenge_timeout(
        object(),
        "https://linux.do/challenge",
    )

    assert recovered is True
    assert resumed == ["https://linux.do/challenge", "https://linux.do/challenge"]


@pytest.mark.asyncio
async def test_prime_cf_uses_final_recovery_after_repeated_clearance_navigation(monkeypatch):
    from litefupzl.browser import navigation

    active = {"active": True, "kind": "clearance_pending", "url": "https://linux.do/challenge"}
    states = iter([active, active, active, active, active])
    recovered = []

    class Page:
        url = "https://linux.do/challenge"

        async def goto(self, *_args, **_kwargs):
            return None

        async def title(self):
            return "Just a moment..."

    async def fake_classify(_page):
        return next(states)

    async def has_clearance(_page, _base_url):
        return True

    async def fake_resume(_page, _url):
        return None

    async def fake_recover(_page, url):
        recovered.append(url)
        return True

    async def still_waiting(_page, *, timeout_seconds):
        assert timeout_seconds == navigation.TURNSTILE_CLEARANCE_WAIT_SECONDS
        return False

    monkeypatch.setattr(navigation, "classify_cf_challenge", fake_classify)
    monkeypatch.setattr(navigation, "_has_cf_clearance", has_clearance)
    monkeypatch.setattr(navigation, "_resume_after_clearance", fake_resume)
    monkeypatch.setattr(navigation, "_recover_after_challenge_timeout", fake_recover)
    monkeypatch.setattr(navigation, "_wait_for_challenge_exit", still_waiting)

    assert await navigation.prime_cf_challenge(Page(), "https://linux.do", timeout_seconds=30)
    assert recovered == ["https://linux.do/challenge"]


@pytest.mark.asyncio
async def test_prime_cf_preserves_all_cookies_while_waiting_for_automatic_navigation(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from litefupzl.browser import navigation

    page = SimpleNamespace(
        goto=AsyncMock(),
        title=AsyncMock(return_value="Just a moment..."),
        context=SimpleNamespace(clear_cookies=AsyncMock(), add_cookies=AsyncMock()),
    )
    monkeypatch.setattr(navigation, "classify_cf_challenge", AsyncMock(return_value={"active": True, "kind": "clearance_pending"}))
    monkeypatch.setattr(navigation, "_has_cf_clearance", AsyncMock(return_value=True))
    automatic_navigation = AsyncMock(return_value=True)
    resumed = AsyncMock()
    monkeypatch.setattr(navigation, "_wait_for_challenge_exit", automatic_navigation)
    monkeypatch.setattr(navigation, "_resume_after_clearance", resumed)

    assert await navigation.prime_cf_challenge(page, "https://linux.do")

    automatic_navigation.assert_awaited_once_with(page, timeout_seconds=navigation.TURNSTILE_CLEARANCE_WAIT_SECONDS)
    page.goto.assert_awaited_once_with("https://linux.do/challenge", timeout=30_000, wait_until="domcontentloaded")
    resumed.assert_not_awaited()
    page.context.clear_cookies.assert_not_awaited()
    page.context.add_cookies.assert_not_awaited()
