from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest


@pytest.mark.asyncio
@pytest.mark.parametrize("proxy_server", [None, "http://127.0.0.1:1080"])
async def test_chrome_uses_system_channel_and_one_persistent_context(monkeypatch, tmp_path, proxy_server):
    import patchright.async_api
    from litefupzl.oneshot import session
    from litefupzl.oneshot.env_schema import OneShotEnvConfig

    config = OneShotEnvConfig(
        cookies=["_t=synthetic"], browser_name="chrome", headless=False,
        proxy_server=proxy_server,
    )
    first_page, second_page = object(), object()
    context = SimpleNamespace(new_page=AsyncMock(side_effect=[first_page, second_page]))
    chromium = SimpleNamespace(
        launch=AsyncMock(), launch_persistent_context=AsyncMock(return_value=context),
    )
    controller = SimpleNamespace(chromium=chromium)
    monkeypatch.setattr(
        patchright.async_api, "async_playwright",
        lambda: SimpleNamespace(start=AsyncMock(return_value=controller)),
    )
    monkeypatch.setattr(session.platform, "system", lambda: "Windows")
    monkeypatch.setattr(session, "_start_virtual_display_if_needed", Mock(return_value=None))

    actual = await session._create_browser_context(temp_profile=tmp_path, config=config)

    expected = {
        "channel": "chrome",
        "no_viewport": True,
        "timezone_id": "Asia/Shanghai",
        "headless": False,
    }
    if proxy_server:
        expected["proxy"] = {"server": proxy_server}
    chromium.launch_persistent_context.assert_awaited_once_with(str(tmp_path), **expected)
    chromium.launch.assert_not_awaited()
    assert actual == (controller, context, first_page, second_page)


@pytest.mark.parametrize(
    "system,display_active,expected",
    [("Windows", False, False), ("Darwin", False, False), ("Linux", False, True), ("Linux", True, False)],
)
def test_headed_desktop_browser_requires_virtual_display_only_on_linux(
    monkeypatch, system, display_active, expected,
):
    from litefupzl.oneshot import session

    monkeypatch.setattr(session.platform, "system", lambda: system)
    config = SimpleNamespace(headless=False, virtual_display=True)

    assert session._effective_headless(config, virtual_display_active=display_active) is expected
