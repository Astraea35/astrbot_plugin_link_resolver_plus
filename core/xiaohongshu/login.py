"""小红书官网扫码。每次使用全新的独立浏览器会话。"""

from __future__ import annotations

import asyncio
import json
import re
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from ..common.paths import get_cookies_path

ORIGIN = "https://www.xiaohongshu.com"
LOGIN_PAGE = ORIGIN + "/explore"
QR_SELECTOR = (
    ":is(.login-container, .login-modal, .login-box, .login-wrapper, .qrcode-container, .qrcode-login) "
    ':is(img[class*="qrcode"], img[class*="qr-code"], .qrcode img, .qr-code img, canvas):visible, '
    ".qrcode-container img:visible, img.qrcode-img:visible"
)
PROFILE_SELECTOR = (
    '.side-bar a[href^="/user/profile/"]:visible, '
    ".user.side-bar-component:visible, .side-bar .user:visible, "
    'a[href^="/user/profile/"]:visible:text-is("我")'
)


class LoginError(Exception):
    """Only fixed, non-sensitive messages may be sent to the requesting admin."""


@dataclass(frozen=True)
class LoginSession:
    cookies: str = field(repr=False)
    confirmed: float
    expires: float

    @property
    def expired(self):
        return 0 < self.expires <= time.time()

    @classmethod
    def from_browser(cls, records):
        now = time.time()
        entries = []
        expires = None
        for item in records:
            domain = item["domain"].lower().lstrip(".")
            if domain not in ("www.xiaohongshu.com", "xiaohongshu.com"):
                continue
            expiry = float(item.get("expires", -1))
            if 0 < expiry <= now or not item["value"]:
                continue
            entries.append({"name": item["name"], "value": item["value"]})
            if item["name"] == "web_session":
                expires = expiry
        if expires is None:
            return None
        return cls(json.dumps(entries), now, expires)

    @staticmethod
    def path() -> Path:
        return get_cookies_path() / "xhs_login.json"

    @classmethod
    def load(cls):
        try:
            data = json.loads(cls.path().read_text("utf-8"))
            session = cls(
                data["cookies"], float(data["confirmed"]), float(data["expires"])
            )
            if not isinstance(session.cookies, str) or not isinstance(
                json.loads(session.cookies), list
            ):
                return None
            return session
        except (OSError, ValueError, TypeError, KeyError):
            return None

    def save(self):
        path = self.path()
        out = tempfile.NamedTemporaryFile(
            dir=path.parent, delete=False, mode="w", encoding="utf-8"
        )
        tmp = Path(out.name)
        try:
            with out:
                json.dump(
                    {
                        "cookies": self.cookies,
                        "confirmed": self.confirmed,
                        "expires": self.expires,
                    },
                    out,
                )
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


async def _check_page(page):
    url = urlsplit(page.url)
    if url.scheme != "https" or url.netloc != "www.xiaohongshu.com":
        raise LoginError("登录页面跳转到了非小红书官网，已停止。")
    if "/website-login/error" in url.path or "/website-login/captcha" in url.path:
        if "300012" in url.query or "300012" in await page.inner_text(
            "body", timeout=3000
        ):
            raise LoginError(
                "小红书提示当前网络受限（300012），暂时无法扫码。请稍后重试，或在插件设置中填写小红书 Cookie。"
            )
        raise LoginError("小红书要求安全验证，请先在官网确认访问是否正常。")


async def _scan(page, send_qr):
    await page.goto(LOGIN_PAGE, wait_until="domcontentloaded", timeout=20000)
    qr = page.locator(QR_SELECTOR).first
    login = (
        page.get_by_role("button", name="登录", exact=True)
        .or_(
            page.locator(".login-btn:visible").filter(
                has_text=re.compile(r"^\s*登录\s*$")
            )
        )
        .first
    )
    clicked = False
    for _ in range(30):
        await _check_page(page)
        if await qr.is_visible():
            ready = await qr.evaluate(
                'el => el.clientWidth >= 90 && el.clientHeight >= 90 && (el.tagName !== "IMG" || (el.complete && el.naturalWidth > 0))',
                timeout=2500,
            )
            if ready:
                break
        elif not clicked and await login.is_visible():
            await login.click(timeout=3000)
            clicked = True
        await asyncio.sleep(0.5)
    else:
        raise LoginError("小红书官网没有显示二维码，请稍后重试或使用手动 Cookie。")

    png = await qr.screenshot(type="png", timeout=5000)
    await _check_page(page)
    await send_qr(png)
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        await asyncio.sleep(1)
        await _check_page(page)
        if (
            await page.get_by_text("二维码已失效", exact=False).first.is_visible()
            or await page.get_by_text("二维码已过期", exact=False).first.is_visible()
        ):
            raise LoginError("二维码已过期，请重新发送「扫码登录小红书」。")
        if await qr.is_visible():
            continue
        # 访客也可能有 web_session；仅关闭登录框或仅出现 Cookie 均不能算成功。
        if (
            not await page.locator(PROFILE_SELECTOR)
            .filter(has_text=re.compile(r"^\s*我\s*$"))
            .first.is_visible()
        ):
            continue
        await _check_page(page)
        session = LoginSession.from_browser(await page.context.cookies([LOGIN_PAGE]))
        if session:
            return session
    raise LoginError("未在 2 分钟内确认登录，请重新发送「扫码登录小红书」。")


async def login(send_qr):
    try:
        from playwright.async_api import (
            async_playwright,
            Error,
            TimeoutError as PageTimeout,
        )
    except ImportError:
        raise LoginError("扫码需要 Playwright，请先安装插件依赖。") from None
    try:
        async with async_playwright() as pw:
            try:
                browser = await pw.chromium.launch(headless=True)
            except Error as exc:
                if "Executable doesn" in str(exc):
                    raise LoginError(
                        "未找到 Chromium，请在 AstrBot 的 Python 环境执行 python -m playwright install chromium。"
                    ) from None
                raise LoginError(
                    "无法启动扫码浏览器，请检查 Chromium 运行环境。"
                ) from None
            try:
                page = await browser.new_page(locale="zh-CN", device_scale_factor=2)
                return await _scan(page, send_qr)
            finally:
                await browser.close()
    except PageTimeout:
        raise LoginError("小红书登录页加载超时，请稍后重试。") from None
    except Error:
        raise LoginError("小红书登录页加载失败，请检查网络后重试。") from None
