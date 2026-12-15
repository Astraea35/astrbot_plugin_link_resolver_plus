import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot_plugin_link_resolver_plus.core.xiaohongshu import (
    login,
    XiaohongshuExtractor,
)
from astrbot_plugin_link_resolver_plus.main import LinkResolverPlugin


def event(*, admin=True, private=True):
    return SimpleNamespace(
        is_admin=lambda: admin,
        is_private_chat=lambda: private,
        send=AsyncMock(),
        plain_result=lambda text: text,
    )


@pytest.fixture
def plugin(tmp_path, monkeypatch):
    monkeypatch.setattr(login, "get_cookies_path", lambda: tmp_path)
    p = LinkResolverPlugin.__new__(LinkResolverPlugin)
    p._xhs_login_task = None
    p._xhs_session = None
    p.xhs_extractor = XiaohongshuExtractor()
    p.enabled_platforms = {"小红书"}
    p.extended_cookies_file = ""
    p.image_tool_enabled = False
    p.config = {"xhs_settings": {"cookies": "a1=manual"}}
    p._refresh_xhs_login()
    return p


@pytest.mark.asyncio
async def test_private_admin_only(plugin, monkeypatch):
    run = AsyncMock()
    monkeypatch.setattr(login, "login", run)
    for ev in (event(admin=False), event(private=False)):
        assert "管理员" in await plugin._login_xhs(ev)
        assert "管理员" in plugin._clear_xhs_login(ev)
        ev.send.assert_not_awaited()
    run.assert_not_awaited()


@pytest.mark.asyncio
async def test_confirm_reload_expiry_and_clear(plugin, monkeypatch):
    ev = event()

    async def confirm(send_qr):
        await send_qr(b"example")
        return login.LoginSession.from_browser(
            [
                dict(
                    name="web_session",
                    value="sensitive-fixture",
                    domain=".xiaohongshu.com",
                ),
                dict(name="irrelevant", value="other", domain="example.org"),
            ]
        )

    monkeypatch.setattr(login, "login", confirm)
    results = [r async for r in plugin.cmd_qrcode_login_xhs(ev)]
    assert "成功" in results[0]
    assert ev.send.await_count == 1
    plugin._xhs_session = login.LoginSession.load()
    plugin._refresh_config()
    assert plugin.xhs_extractor._get_request_cookies() == {
        "web_session": "sensitive-fixture"
    }
    statuses = plugin._platform_status()
    assert next(x for x in statuses if x["key"] == "xhs")["status"] == "logged_in"
    assert "sensitive-fixture" not in repr(
        (statuses, results, ev.send.call_args, plugin._xhs_session)
    )
    plugin._xhs_session = login.LoginSession(
        plugin._xhs_session.cookies, time.time() - 10, time.time() - 1
    )
    plugin._refresh_xhs_login()
    assert plugin.xhs_extractor._get_request_cookies() == {"a1": "manual"}
    assert "手动" in plugin._clear_xhs_login(ev)
    assert login.LoginSession.load() is None


@pytest.mark.asyncio
async def test_no_overwrite_on_failure_or_concurrent_login(plugin, monkeypatch):
    started = asyncio.Event()
    release = asyncio.Event()

    async def fail(send):
        started.set()
        await release.wait()
        raise login.LoginError("已过期")

    monkeypatch.setattr(login, "login", fail)
    previous = login.LoginSession(
        '[{"name":"web_session","value":"existing"}]', time.time(), -1
    )
    previous.save()
    plugin._xhs_session = previous
    task = asyncio.create_task(plugin._login_xhs(event()))
    await asyncio.wait_for(started.wait(), 3)
    assert "已有" in await plugin._login_xhs(event())
    assert "正在" in plugin._clear_xhs_login(event())
    release.set()
    assert "过期" in await task
    assert login.LoginSession.load() == previous
    assert plugin._xhs_login_task is None


@pytest.mark.asyncio
async def test_restricted_page_does_not_send_qr():
    page = SimpleNamespace(
        url=login.ORIGIN + "/website-login/error",
        inner_text=AsyncMock(return_value="安全限制 300012"),
    )
    with pytest.raises(login.LoginError, match="300012"):
        await login._check_page(page)
    page.url = "https://www.xiaohongshu.com.example.org/explore"
    with pytest.raises(login.LoginError, match="非小红书"):
        await login._check_page(page)


@pytest.mark.asyncio
async def test_browser_waits_for_profile_before_using_session():
    playwright = pytest.importorskip("playwright.async_api")
    async with playwright.async_playwright() as pw:
        try:
            browser = await pw.chromium.launch()
        except playwright.Error as exc:
            if "Executable doesn" in str(exc):
                pytest.skip("Chromium not installed")
            raise
        try:
            page = await browser.new_page()

            async def fixture(route):
                await route.fulfill(
                    content_type="text/html; charset=utf-8",
                    body="""
                    <button onclick="document.querySelector('div').hidden=false">登录</button>
                    <div hidden class="login-container"><canvas width="128" height="128"></canvas></div>
                """,
                )

            await page.route("**/*", fixture)
            sent = asyncio.Event()

            async def receive(png):
                assert png.startswith(b"\x89PNG")
                await page.context.add_cookies(
                    [dict(name="web_session", value="guest", url=login.ORIGIN)]
                )
                await page.set_content(
                    '<a href="/user/profile/somebody">我喜欢这篇笔记</a>'
                )
                sent.set()

            task = asyncio.create_task(login._scan(page, receive))
            await asyncio.wait_for(sent.wait(), 8)
            await asyncio.sleep(1.3)
            assert not task.done()
            await page.context.add_cookies(
                [dict(name="web_session", value="confirmed", url=login.ORIGIN)]
            )
            await page.set_content(
                '<div class="side-bar"><a href="/user/profile/owner">我</a></div>'
            )
            session = await asyncio.wait_for(task, 5)
            assert "confirmed" in session.cookies
        finally:
            await browser.close()
