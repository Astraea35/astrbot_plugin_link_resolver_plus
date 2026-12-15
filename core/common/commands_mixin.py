# core/common/commands_mixin.py
import asyncio
import re
import time
from pathlib import Path
import httpx
from bilibili_api.login_v2 import QrCodeLogin, QrCodeLoginEvents

import astrbot.api.message_components as Comp
from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain

from ..xiaohongshu import login as xhs_login

from .paths import get_bili_cookies_file
from .media_tasks import PLATFORMS, STAGES


class CommandsMixin:
    """用户指令的处理逻辑，由 main.py 注册。"""

    async def cmd_enable_session_parser(self, event: AstrMessageEvent):
        if not self._set_session_enabled(event, True):
            yield event.plain_result('会话级解析开关未启用，请在插件设置中开启。')
            return
        yield event.plain_result('✅ 当前会话已开启链接解析。')

    async def cmd_disable_session_parser(self, event: AstrMessageEvent):
        if not self._set_session_enabled(event, False):
            yield event.plain_result('会话级解析开关未启用，请在插件设置中开启。')
            return
        yield event.plain_result('⏸️ 当前会话已关闭链接解析；发送“开启解析”可恢复。')

    async def cmd_session_parser_status(self, event: AstrMessageEvent):
        if not getattr(self, 'session_control_enabled', True):
            yield event.plain_result('会话级解析开关未启用，当前解析状态由全局平台设置决定。')
            return
        status = '已开启' if self._is_session_enabled(event) else '已关闭'
        yield event.plain_result(f'当前会话的链接解析：{status}。')

    # region 进度查询命令
    async def cmd_query_xhs_progress_3(self, event: AstrMessageEvent):
        async for res in self._do_query_xhs_progress(event):
            yield res

    async def cmd_query_avif_progress(self, event: AstrMessageEvent):
        async for res in self._do_query_xhs_progress(event):
            yield res

    async def _do_query_xhs_progress(self, event: AstrMessageEvent):
        store = getattr(self, "media_tasks", None)
        tasks = store.list(session=event.unified_msg_origin) if store is not None else []
        if not tasks:
            yield event.plain_result("🟢 当前没有正在执行的解析、生图或转码任务。")
            return

        lines = ["⚙️ 当前会话的媒体处理进度"]
        for task in tasks[:10]:
            phase = task["stages"][task["stage"]]
            detail = f"{STAGES[task['stage']]} · 已用 {int(phase['elapsed'])} 秒"
            if phase["total"] is not None:
                detail += f" · 已完成 {phase['completed']}/{phase['total']}"
            if phase["percent"] is not None:
                detail += f" · 当前项目 {phase['percent']:.1f}%"
            lines.append(f"{PLATFORMS[task['platform']]} #{task['id'][:8]} · {detail}")
        if len(tasks) > 10:
            lines.append(f"另有 {len(tasks) - 10} 个任务，可在管理面板查看。")
        yield event.plain_result("\n".join(lines))
    # endregion

    async def _login_xhs(self, event: AstrMessageEvent) -> str:
        if not event.is_admin() or not event.is_private_chat():
            return "请由 AstrBot 管理员私聊机器人发送「扫码登录小红书」。"
        if self._xhs_login_task is not None:
            return "已有小红书扫码正在进行，请等待完成或超时。"

        async def send_qr(png: bytes):
            await event.send(MessageChain([
                Comp.Image.fromBytes(png),
                Comp.Plain("请用小红书 App 扫码并确认登录。此账号将供本机器人解析小红书链接使用，请勿转发二维码。"),
            ]))

        task = asyncio.create_task(xhs_login.login(send_qr), name="xhs-login")
        self._xhs_login_task = task
        try:
            session = await asyncio.wait_for(task, timeout=180)
            session.save()
            self._xhs_session = session
            self._refresh_xhs_login()
            return "✅ 小红书扫码登录成功，已保存并生效。发送「清除小红书扫码」可移除本机扫码记录。"
        except xhs_login.LoginError as exc:
            return str(exc)
        except asyncio.TimeoutError:
            return "小红书扫码超时，原登录状态未变。请重新发送「扫码登录小红书」。"
        except Exception as exc:
            logger.warning("小红书扫码失败：%s", type(exc).__name__)
            return "小红书扫码未完成，请检查浏览器环境、消息发送及数据目录权限。"
        finally:
            self._xhs_login_task = None

    def _clear_xhs_login(self, event: AstrMessageEvent) -> str:
        if not event.is_admin() or not event.is_private_chat():
            return "仅允许 AstrBot 管理员私聊清除扫码记录。"
        if self._xhs_login_task is not None:
            return "正在扫码，请等待完成或超时后再清除。"
        try:
            xhs_login.LoginSession.path().unlink(missing_ok=True)
        except OSError:
            return "清除失败，请检查插件数据目录权限。"
        self._xhs_session = None
        self._refresh_xhs_login()
        mode = "手动 Cookie" if self.xhs_cookie_enabled else "游客模式"
        return f"已清除本机小红书扫码记录，当前使用{mode}。"

    # region B站扫码登录
    async def cmd_qrcode_login_bilibili(self, event: AstrMessageEvent):
        try:
            yield event.plain_result("🔄 正在生成 B站 扫码登录二维码，请稍候...")
            qr_login = QrCodeLogin()
            await qr_login.generate_qrcode()
            
            if not qr_login.has_qrcode():
                yield event.plain_result("❌ 生成二维码失败，请稍后重试")
                return
            
            qr_pic = qr_login.get_qrcode_picture()
            qr_url = qr_pic.url
            
            try:
                async with httpx.AsyncClient(timeout=10.0) as client:
                    resp = await client.get(qr_url, headers={"User-Agent": "Mozilla/5.0"})
                    qr_path = Path(get_bili_cookies_file().parent) / "qrcode_login.png"
                    qr_path.write_bytes(resp.content)
                    yield event.chain_result([
                        Comp.Image.fromFileSystem(str(qr_path.resolve())),
                        Comp.Plain("📱 请使用 B站 App 扫描上方二维码登录\n⏱️ 二维码有效期为 3 分钟\n✅ 扫码并确认后自动保存 Cookie")
                    ])
            except Exception as e:
                yield event.plain_result(f"📱 请手动打开链接扫码登录: {qr_url}\n(下载二维码图片失败: {e})")
            
            poll_count = 0
            while poll_count < 90:
                await asyncio.sleep(2)
                poll_count += 1
                try:
                    status = await qr_login.check_state()
                    if status == QrCodeLoginEvents.DONE:
                        credential = qr_login.get_credential()
                        cookies_file = get_bili_cookies_file()
                        cookies_file.parent.mkdir(parents=True, exist_ok=True)
                        expire_ts = int(time.time()) + 180 * 86400
                        cookie_lines = [
                            "# Netscape HTTP Cookie File",
                            f".bilibili.com\tTRUE\t/\tFALSE\t{expire_ts}\tSESSDATA\t{credential.sessdata}",
                            f".bilibili.com\tTRUE\t/\tFALSE\t{expire_ts}\tbili_jct\t{credential.bili_jct}",
                            f".bilibili.com\tTRUE\t/\tFALSE\t{expire_ts}\tDedeUserID\t{credential.dedeuserid}",
                        ]
                        cookies_file.write_text("\n".join(cookie_lines), encoding="utf-8")
                        self._observe_bili_login("logged_in", "B站扫码确认")
                        yield event.plain_result(
                            f"✅ B站扫码登录成功！\n"
                            f"📄 Cookie 已保存至: {cookies_file.name}\n"
                            f"✨ Cookie 已实时生效，无需重启"
                        )
                        try:
                            qr_path.unlink(missing_ok=True)
                        except Exception:
                            pass
                        return
                    elif status == QrCodeLoginEvents.TIMEOUT:
                        yield event.plain_result("⏰ 二维码已过期，请重新发送「扫码登录B站」命令")
                        return
                except Exception as e:
                    logger.warning("⚠️ 轮询 B站 扫码状态异常: %s", str(e))
            yield event.plain_result("⏰ 扫码超时（3分钟），请重新发送「扫码登录B站」命令")
        except Exception as e:
            logger.error("❌ B站扫码登录失败: %s", str(e))
            yield event.plain_result(f"❌ B站扫码登录失败: {str(e)[:100]}")
    # endregion

    # region B站手动下载
    async def cmd_download_bili(self, event: AstrMessageEvent):
        text = event.message_str.strip()
        for prefix in ("下载B站", "下载b站", "下载bilibili", "下载Bilibili"):
            if text.lower().startswith(prefix.lower()):
                text = text[len(prefix):].strip()
                break
        from ..bilibili.handler import BILI_MESSAGE_PATTERN, BilibiliMixin
        if not text or not re.search(BILI_MESSAGE_PATTERN, text):
            yield event.plain_result("❌ 请提供 B站 视频链接，例如：下载B站 https://www.bilibili.com/video/BV1xx411c7mD")
            return
        if not getattr(self, "bili_enabled", True):
            yield event.plain_result("❌ B站 平台未启用，请先在插件配置中勾选 B站")
            return
        notify_id = await self._send_notify(event, "⏳ 正在手动下载 B站 视频，请稍候...")
        try:
            self._register_parse_task("bili-manual", event)
            await BilibiliMixin.handle_bili_video(self, event)
        finally:
            await self._recall_notify(event, notify_id)
    # endregion
