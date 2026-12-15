# core/common/base_mixin.py
import asyncio
import base64
import hashlib
import json
import re
import shutil
import time
from contextlib import asynccontextmanager
from pathlib import Path, PurePosixPath
from random import choice
from urllib.parse import urlparse

import httpx
import astrbot.api.message_components as Comp
from aiocqhttp.exceptions import ActionFailed
from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain

from .exceptions import SizeLimitExceeded
from .media import ClassificationResult, ImageMetadataStore, monitor_process_percentage
from .media_tasks import current_task, media_step
from .paths import (
    get_extended_media_path,
    get_xhs_card_path,
    get_xhs_image_path,
    get_xhs_video_path,
)

TASK_NAME_PREFIX = "link-resolver-parse"


class _OneBotVideo(Comp.Video):
    """Pass a NapCat file URI or Base64 video directly to OneBot."""

    def toDict(self) -> dict:
        return {"type": "video", "data": {"file": self.file}}

    async def to_dict(self) -> dict:
        return self.toDict()

    async def convert_to_file_path(self) -> str:
        # Other adapters and Base64 retries still need the original local file.
        return self.path or await super().convert_to_file_path()


class MediaConcurrencyController:
    """AI 升图与 FFmpeg 任务的全局并发调度器。

    - ai_upscale_slot / ffmpeg_slot：分别限制两类重任务的并行数；
    - whole_job：整条处理流程（如图片工具）占用全局互斥或两类槽位；
    - 配置在获取槽位时实时读取，修改后立即生效，无需重建。
    """

    def __init__(self, plugin_instance) -> None:
        self.plugin = plugin_instance
        self._condition = asyncio.Condition()
        self._active = {"ai_upscale": 0, "ffmpeg": 0, "job": 0}

    @staticmethod
    def _read_limit(plugin: object, group: str) -> int:
        if group == "ai_upscale":
            return max(1, int(getattr(plugin, "ai_upscale_max_concurrent", 1)))
        return max(1, int(getattr(plugin, "ffmpeg_max_concurrent", 1)))

    @staticmethod
    def _allow_together(plugin: object) -> bool:
        return bool(getattr(plugin, "allow_ai_upscale_ffmpeg_concurrent", False))

    async def _acquire(self, group: str) -> None:
        other = "ffmpeg" if group == "ai_upscale" else "ai_upscale"
        async with self._condition:
            while True:
                if self._active["job"] > 0:
                    await self._condition.wait()
                    continue
                if self._active[group] >= self._read_limit(self.plugin, group):
                    await self._condition.wait()
                    continue
                if not self._allow_together(self.plugin) and self._active[other] > 0:
                    await self._condition.wait()
                    continue
                self._active[group] += 1
                return

    async def _release(self, group: str) -> None:
        async with self._condition:
            self._active[group] = max(0, self._active[group] - 1)
            self._condition.notify_all()

    @asynccontextmanager
    async def ai_upscale_slot(self):
        await self._acquire("ai_upscale")
        try:
            yield
        finally:
            await self._release("ai_upscale")

    @asynccontextmanager
    async def ffmpeg_slot(self):
        await self._acquire("ffmpeg")
        try:
            yield
        finally:
            await self._release("ffmpeg")

    @asynccontextmanager
    async def whole_job(self):
        if self._allow_together(self.plugin):
            yield
            return

        async with self._condition:
            while True:
                if self._active["job"] > 0:
                    await self._condition.wait()
                    continue
                if self._allow_together(self.plugin):
                    if self._active["ai_upscale"] >= self._read_limit(self.plugin, "ai_upscale"):
                        await self._condition.wait()
                        continue
                    if self._active["ffmpeg"] >= self._read_limit(self.plugin, "ffmpeg"):
                        await self._condition.wait()
                        continue
                elif self._active["ai_upscale"] > 0 or self._active["ffmpeg"] > 0:
                    await self._condition.wait()
                    continue
                self._active["job"] = 1
                break
        try:
            yield
        finally:
            await self._release("job")


class BaseUtilsMixin:
    """基础工具与底层交互 Mixin"""

    # region 基础解析任务与缓存
    def _register_parse_task(
        self, kind: str, event: AstrMessageEvent | None = None
    ) -> None:
        task = asyncio.current_task()
        if task is None:
            return
        message_id = None
        if event is not None:
            message_id = self._extract_reaction_message_id(event)
        tag = f"{kind}:{message_id or 'unknown'}"
        try:
            task.set_name(f"{TASK_NAME_PREFIX}:{tag}:{int(time.time() * 1000)}")
        except Exception:
            pass
        self._active_parse_tasks.add(task)
        task.add_done_callback(lambda t: self._active_parse_tasks.discard(t))

    def _cancel_previous_parse_tasks(self) -> None:
        cancelled: list[str] = []
        candidates: set[asyncio.Task] = set()

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            try:
                loop = asyncio.get_event_loop()
            except RuntimeError:
                loop = None

        if loop:
            try:
                current_task = asyncio.current_task(loop=loop)
            except Exception:
                current_task = None
            try:
                tasks = asyncio.all_tasks(loop)
            except Exception:
                tasks = set()
            for task in tasks:
                if task is current_task:
                    continue
                name = task.get_name() if hasattr(task, "get_name") else ""
                if isinstance(name, str) and name.startswith(TASK_NAME_PREFIX):
                    candidates.add(task)
                    continue
                try:
                    qualname = getattr(task.get_coro(), "__qualname__", "")
                except Exception:
                    qualname = ""
                if any(
                    token in qualname
                    for token in (
                        "handle_xhs", "handle_weibo", "handle_douyin",
                        "handle_bili_video", "handle_twitter",
                        "_process_xhs", "_process_weibo", "_process_douyin",
                        "_process_bili_video", "_process_twitter",
                    )
                ):
                    candidates.add(task)

        for task in candidates:
            if task.done():
                continue
            try:
                task.cancel()
                name = task.get_name() if hasattr(task, "get_name") else ""
                if name:
                    cancelled.append(name)
            except Exception:
                continue

        if cancelled:
            logger.info("♻️ 插件重载，已中断旧解析任务 %d 个", len(cancelled))

    async def _auto_clean_expired_cache(self):
        """自动清理超过 7 天的本地图片/视频/卡片缓存"""
        ttl_seconds = 7 * 24 * 3600
        while True:
            try:
                def _scan_and_clean():
                    cleaned_count = 0
                    now = time.time()
                    dirs = [
                        get_xhs_image_path(),
                        get_xhs_video_path(),
                        get_xhs_card_path(),
                        get_extended_media_path(),
                    ]
                    for d in dirs:
                        if d.exists():
                            for file in d.glob("*"):
                                if file.is_file():
                                    try:
                                        if now - file.stat().st_mtime > ttl_seconds:
                                            file.unlink(missing_ok=True)
                                            cleaned_count += 1
                                    except Exception:
                                        pass
                    return cleaned_count

                count = await asyncio.to_thread(_scan_and_clean)
                if count > 0:
                    logger.info("🧹 缓存清理完成: 已清除 %d 个过期缓存文件", count)
            except Exception as e:
                logger.warning("⚠️ 缓存清理出错: %s", str(e))
            await asyncio.sleep(12 * 3600)
    # endregion

    # region 常用底层格式化与校验
    def _has_json_component(self, event: AstrMessageEvent) -> bool:
        if not hasattr(event, "message_obj") or not hasattr(event.message_obj, "message"):
            return False
        for component in event.message_obj.message:
            if isinstance(component, dict):
                comp_type = component.get("type")
                if comp_type == "reply":
                    continue
                if comp_type and "json" in str(comp_type).lower():
                    return True
                continue
            if isinstance(component, Comp.Json):
                return True
            comp_type = getattr(component, "type", None)
            if comp_type and "json" in str(comp_type).lower():
                return True
        return False

    @staticmethod
    def _coerce_positive_int(value: object, default: int) -> int:
        if value is None or isinstance(value, bool):
            return default
        try:
            if isinstance(value, (int, float)):
                parsed = int(value)
                return parsed if parsed > 0 else default
            text = str(value).strip()
            if text.isdigit():
                parsed = int(text)
                return parsed if parsed > 0 else default
        except Exception:
            return default
        return default

    @staticmethod
    def _format_duration(duration_seconds: int | None) -> str | None:
        if not duration_seconds:
            return None
        minutes = int(duration_seconds) // 60
        seconds = int(duration_seconds) % 60
        return f"{minutes}:{seconds:02d}"

    @staticmethod
    def _hash_url(url: str) -> str:
        return hashlib.md5(url.encode()).hexdigest()[:16]

    @staticmethod
    def _guess_media_suffix(url: str, default: str) -> str:
        try:
            suffix = Path(urlparse(url).path).suffix
        except Exception:
            suffix = ""
        return suffix if (suffix and len(suffix) <= 5) else default

    @staticmethod
    def _extract_urls_from_text(text: str) -> list[str]:
        return re.findall(r"https?://[^\s'\"<>]+", text) if text else []

    def _coerce_json_payload(self, json_component) -> dict | None:
        def unwrap(value, depth: int = 0) -> dict | None:
            if depth > 4 or value is None:
                return None
            if isinstance(value, str):
                value = value.strip()
                if not value:
                    return None
                try:
                    return unwrap(json.loads(value), depth + 1)
                except Exception:
                    return None
            if isinstance(value, dict):
                if any(key in value for key in ("meta", "prompt", "ver", "app", "view", "config")):
                    return value
                if "data" in value:
                    return unwrap(value["data"], depth + 1)
                return value
            if isinstance(value, list):
                for item in value:
                    payload = unwrap(item, depth + 1)
                    if payload:
                        return payload
            return None

        if hasattr(json_component, "data"):
            return unwrap(json_component.data)
        return unwrap(json_component)

    def extract_links_from_json(self, json_component) -> list[str]:
        links: list[str] = []
        try:
            json_data = self._coerce_json_payload(json_component)
            if not json_data:
                return links

            def search_json_for_links(obj):
                found: list[str] = []
                if isinstance(obj, dict):
                    for value in obj.values():
                        if isinstance(value, str):
                            found.extend(self._extract_urls_from_text(value))
                        elif isinstance(value, (dict, list)):
                            found.extend(search_json_for_links(value))
                elif isinstance(obj, list):
                    for item in obj:
                        if isinstance(item, str):
                            found.extend(self._extract_urls_from_text(item))
                        elif isinstance(item, (dict, list)):
                            found.extend(search_json_for_links(item))
                return found

            links.extend(search_json_for_links(json_data))
            if isinstance(json_data, dict):
                meta = json_data.get("meta", {})
                detail = meta.get("detail_1", {}) if meta else {}
                if detail:
                    for key in ("qqdocurl", "url"):
                        value = detail.get(key, "")
                        if value:
                            links.extend(self._extract_urls_from_text(value))
        except Exception as exc:
            logger.warning("⚠️ 解析 JSON 消息组件失败: %s", str(exc))
        return links

    @staticmethod
    def _is_self_message(event: AstrMessageEvent) -> bool:
        try:
            return str(event.get_sender_id()) == str(event.get_self_id())
        except Exception:
            return False

    async def _is_bot_muted(self, event: AstrMessageEvent) -> bool:
        group_id = event.get_group_id()
        if not group_id:
            return False
        bot = getattr(event, "bot", None)
        if bot is None or not hasattr(bot, "call_action"):
            return False
        self_id = event.get_self_id()
        if not self_id:
            return False
        try:
            member_info = await bot.call_action(
                "get_group_member_info", group_id=int(group_id), user_id=int(self_id), no_cache=True
            )
            shut_up_timestamp = member_info.get("shut_up_timestamp", 0)
            if shut_up_timestamp and shut_up_timestamp > time.time():
                logger.info("🔇 Bot 在群 %s 中被禁言，跳过处理", group_id)
                return True
        except Exception as exc:
            logger.debug("检测禁言状态失败: %s", str(exc))
        return False

    def _get_session_key(self, event: AstrMessageEvent) -> str:
        try:
            group_id = event.get_group_id()
        except Exception:
            group_id = None
        if group_id:
            return f'group:{group_id}'
        try:
            sender_id = event.get_sender_id()
        except Exception:
            sender_id = None
        return f'private:{sender_id or 'unknown'}'

    def _is_session_enabled(self, event: AstrMessageEvent) -> bool:
        if not getattr(self, 'session_control_enabled', True):
            return True
        disabled = getattr(self, '_disabled_parse_sessions', set())
        return self._get_session_key(event) not in disabled

    def _set_session_enabled(self, event: AstrMessageEvent, enabled: bool) -> bool:
        if not getattr(self, 'session_control_enabled', True):
            return False
        if not hasattr(self, '_disabled_parse_sessions'):
            self._disabled_parse_sessions: set[str] = set()
        key = self._get_session_key(event)
        if enabled:
            self._disabled_parse_sessions.discard(key)
        else:
            self._disabled_parse_sessions.add(key)
        return True

    def _event_text_for_debounce(self, event: AstrMessageEvent) -> str:
        payloads: list[str] = []
        for source in (event, getattr(event, 'message_obj', None)):
            if source is None:
                continue
            for attr in ('message_str', 'message', 'raw_message'):
                value = getattr(source, attr, None)
                if isinstance(value, str):
                    payloads.append(value)
                elif isinstance(value, dict):
                    try:
                        payloads.append(json.dumps(value, ensure_ascii=False, sort_keys=True))
                    except (TypeError, ValueError):
                        payloads.append(str(value))
        return '\n'.join(payloads).strip()

    def _is_event_debounced(self, event: AstrMessageEvent, platform: str) -> bool:
        debounce_seconds = max(0, int(getattr(self, 'debounce_seconds', 0)))
        if debounce_seconds == 0:
            return False

        text = self._event_text_for_debounce(event)
        if not text:
            return False
        now = time.monotonic()
        if not hasattr(self, '_link_debounce_cache'):
            self._link_debounce_cache: dict[str, float] = {}
        cache = self._link_debounce_cache
        expired = [key for key, stamp in cache.items() if now - stamp >= debounce_seconds]
        for key in expired:
            cache.pop(key, None)

        digest = hashlib.sha1(text.encode('utf-8')).hexdigest()
        key = f'{self._get_session_key(event)}:{platform}:{digest}'
        if key in cache:
            logger.info('⏭️ %s 链接命中 %s 秒防抖，跳过重复解析', platform, debounce_seconds)
            return True
        cache[key] = now
        return False

    def _can_process_event(self, event: AstrMessageEvent, platform: str) -> bool:
        if not self._is_message_allowed(event):
            return False
        if not self._is_session_enabled(event):
            logger.debug('⏭️ 当前会话已关闭链接解析，跳过 %s', platform)
            return False
        return not self._is_event_debounced(event, platform)

    def _is_group_allowed(self, event: AstrMessageEvent) -> bool:
        group_id = event.get_group_id()
        if not group_id:
            return True
        gid = str(group_id)
        if getattr(self, "group_filter_mode", "黑名单") == "白名单":
            return gid in getattr(self, "group_filter_list", [])
        return gid not in getattr(self, "group_filter_list", [])

    def _is_private_allowed(self, event: AstrMessageEvent) -> bool:
        """Return whether a private message sender passes the configured filter."""
        try:
            sender_id = event.get_sender_id()
        except Exception:
            sender_id = None
        if not sender_id:
            return getattr(self, "private_filter_mode", "黑名单") != "白名单"
        uid = str(sender_id)
        if getattr(self, "private_filter_mode", "黑名单") == "白名单":
            return uid in getattr(self, "private_filter_list", [])
        return uid not in getattr(self, "private_filter_list", [])

    def _is_message_allowed(self, event: AstrMessageEvent) -> bool:
        """Apply group filtering to groups and private filtering to direct messages."""
        try:
            is_group_message = bool(event.get_group_id())
        except Exception:
            is_group_message = False
        if is_group_message:
            return self._is_group_allowed(event)
        return self._is_private_allowed(event)

    def _extract_reaction_message_id(self, event: AstrMessageEvent) -> int | None:
        raw = getattr(event.message_obj, "raw_message", None)
        candidates = []
        if isinstance(raw, dict):
            candidates.append(raw.get("message_id"))
        elif raw is not None and hasattr(raw, "message_id"):
            candidates.append(getattr(raw, "message_id", None))
        candidates.append(getattr(event.message_obj, "message_id", None))
        for value in candidates:
            if value is None:
                continue
            try:
                mid = int(value)
                if mid > 0:
                    return mid
            except Exception:
                continue
        return None

    async def _send_reaction_emoji(self, event: AstrMessageEvent, source_tag: str) -> None:
        if not self.reaction_emoji_enabled or not self.reaction_emoji_list or not event.get_group_id():
            return
        bot = getattr(event, "bot", None)
        if bot is None or not hasattr(bot, "set_msg_emoji_like"):
            return
        message_id = self._extract_reaction_message_id(event)
        if message_id is None:
            return
        emoji_ids = list(self.reaction_emoji_list) if self.reaction_emoji_strategy == "顺序循环" else [choice(self.reaction_emoji_list)]
        for emoji_id in emoji_ids:
            try:
                await bot.set_msg_emoji_like(
                    message_id=message_id, emoji_id=emoji_id, emoji_type=self.reaction_emoji_type, set=True
                )
            except Exception as exc:
                logger.warning("⚠️ 表情回应失败%s: %s", source_tag, str(exc))
            if len(emoji_ids) > 1:
                await asyncio.sleep(0.5)
    # endregion

    # region 下载与网络流工具
    async def _probe_stream_size(self, url: str, cookies: dict = None, headers: dict = None) -> int | None:
        try:
            async with httpx.AsyncClient(
                timeout=10.0, headers=headers or {}, cookies=cookies or {},
                proxy=getattr(self, "download_proxy", "") or None,
                trust_env=not bool(getattr(self, "download_proxy", "")),
            ) as client:
                response = await client.head(url, follow_redirects=True)
                if response.status_code >= 400:
                    return None
                length = response.headers.get("Content-Length")
                if length:
                    return int(length)
                response = await client.get(url, headers={**(headers or {}), "Range": "bytes=0-0"})
                content_range = response.headers.get("Content-Range", "")
                if "/" in content_range:
                    return int(content_range.split("/")[-1])
        except Exception:
            return None
        return None

    async def _estimate_total_size_mb(self, video_url: str, audio_url: str | None, cookies: dict = None, headers: dict = None) -> float | None:
        total = 0
        unknown = False
        for url in (video_url, audio_url):
            if not url:
                continue
            size = await self._probe_stream_size(url, cookies=cookies, headers=headers)
            if size is None:
                unknown = True
                continue
            total += size
        if total == 0 and unknown:
            return None
        return total / 1024 / 1024

    async def _download_stream(self, url: str, output_path: Path, cookies: dict = None, max_bytes: int = None, headers: dict = None, retries: int = 3) -> int:
        temp_path = output_path.with_suffix(output_path.suffix + ".part")
        last_error = None
        for attempt in range(retries):
            try:
                async with httpx.AsyncClient(
                    timeout=None, headers=headers or {}, cookies=cookies or {},
                    proxy=getattr(self, "download_proxy", "") or None,
                    trust_env=not bool(getattr(self, "download_proxy", "")),
                ) as client:
                    async with client.stream("GET", url, follow_redirects=True) as response:
                        response.raise_for_status()
                        content_length = response.headers.get("Content-Length")
                        if content_length and max_bytes and int(content_length) > max_bytes:
                            raise SizeLimitExceeded("超过大小限制")
                        bytes_written = 0
                        with open(temp_path, "wb") as file:
                            async for chunk in response.aiter_bytes(1024 * 1024):
                                if not chunk:
                                    continue
                                bytes_written += len(chunk)
                                if max_bytes and bytes_written > max_bytes:
                                    raise SizeLimitExceeded("超过大小限制")
                                await asyncio.to_thread(file.write, chunk)
                await asyncio.to_thread(temp_path.replace, output_path)
                return bytes_written
            except asyncio.CancelledError:
                await asyncio.to_thread(temp_path.unlink, missing_ok=True)
                raise
            except Exception as exc:
                last_error = exc
                if temp_path.exists():
                    await asyncio.to_thread(temp_path.unlink, missing_ok=True)
                if isinstance(exc, SizeLimitExceeded):
                    raise
                if isinstance(exc, httpx.HTTPStatusError):
                    status = exc.response.status_code
                    if 400 <= status < 500 and status not in (408, 429):
                        raise  # 让调用方直接尝试下一个 CDN 地址
                if attempt < retries - 1:
                    await asyncio.sleep(2**attempt)
        if last_error:
            raise last_error
        raise RuntimeError("下载失败")

    async def _merge_av(self, v_path: Path, a_path: Path, output_path: Path) -> None:
        cmd = ["ffmpeg", "-y", "-i", str(v_path), "-i", str(a_path), "-c", "copy", "-map", "0:v:0", "-map", "1:a:0", str(output_path)]
        try:
            process = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            _, stderr = await process.communicate()
            if process.returncode != 0:
                raise RuntimeError(stderr.decode().strip())
        finally:
            await asyncio.to_thread(v_path.unlink, missing_ok=True)
            await asyncio.to_thread(a_path.unlink, missing_ok=True)

    async def download_thumbnail(self, url: str, save_path: Path) -> bool:
        try:
            async with httpx.AsyncClient(
                timeout=10.0,
                proxy=getattr(self, "download_proxy", "") or None,
                trust_env=not bool(getattr(self, "download_proxy", "")),
            ) as client:
                response = await client.get(url)
                if response.status_code == 200:
                    await asyncio.to_thread(save_path.write_bytes, response.content)
                    return True
        except Exception:
            pass
        return False

    async def calculate_md5(self, file_path: Path) -> str:
        def _sync_md5():
            hasher = hashlib.md5()
            with open(file_path, "rb") as file:
                while chunk := file.read(8192):
                    hasher.update(chunk)
            return hasher.hexdigest()
        return await asyncio.to_thread(_sync_md5)

    async def cleanup_files(self, video_paths: list[Path], thumbnail_paths: list[Path]) -> None:
        for video_path in video_paths:
            await asyncio.to_thread(video_path.unlink, missing_ok=True)
        for thumb_path in thumbnail_paths:
            await asyncio.to_thread(thumb_path.unlink, missing_ok=True)

    async def _prepare_napcat_media_path(self, source_path: Path) -> str:
        """Copy media to a shared folder and return its path inside the NapCat container."""
        share_dir = getattr(self, "napcat_media_share_path", "")
        container_dir = getattr(self, "napcat_media_container_path", "")
        if not share_dir and not container_dir:
            return str(source_path.resolve())
        if not share_dir or not container_dir:
            raise RuntimeError(
                "NapCat shared-media settings require both the SMB path and container path"
            )
        if not source_path.is_file():
            raise FileNotFoundError(f"Media file does not exist: {source_path}")

        destination_dir = Path(share_dir)
        destination = destination_dir / source_path.name
        temporary = destination.with_suffix(destination.suffix + ".part")

        def _copy() -> None:
            destination_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source_path, temporary)
            temporary.replace(destination)

        try:
            await asyncio.to_thread(_copy)
        except Exception as exc:
            raise RuntimeError(
                f"Failed to copy media to NapCat shared directory {destination_dir}: {exc}"
            ) from exc

        if destination.stat().st_size != source_path.stat().st_size:
            raise RuntimeError(f"NapCat shared media copy is incomplete: {destination}")

        return str(PurePosixPath(container_dir) / source_path.name)

    async def _video_component_from_path(self, video_path: Path) -> Comp.Video:
        file_ref = await self._prepare_napcat_media_path(video_path)
        if getattr(self, "napcat_media_container_path", ""):
            return _OneBotVideo(
                file=PurePosixPath(file_ref).as_uri(),
                path=str(video_path.resolve()),
            )
        return Comp.Video.fromFileSystem(file_ref)

    def _get_merge_sender_uin(self, event: AstrMessageEvent) -> str:
        if self.merge_send_as_sender:
            sender_id = event.get_sender_id()
            if sender_id:
                return str(sender_id)
        return str(event.get_self_id())

    async def _prepare_component_for_merge_send(self, component: Comp.BaseMessageComponent) -> Comp.BaseMessageComponent:
        if not isinstance(component, Comp.Video) or isinstance(component, _OneBotVideo):
            return component
        file_ref = str(getattr(component, "file", "") or "").strip()
        if not file_ref or file_ref.startswith(("http://", "https://", "base64://")):
            return component
        container_dir = str(
            getattr(self, "napcat_media_container_path", "") or ""
        ).rstrip("/")
        if container_dir and file_ref.startswith(f"{container_dir}/"):
            return component
        try:
            callback_url = await component.register_to_file_service()
        except Exception:
            return component
        return Comp.Video.fromURL(callback_url, cover=getattr(component, "cover", ""), c=getattr(component, "c", 2))

    @staticmethod
    async def _send_with_video_fallback(event, message: MessageChain, source_media) -> None:
        """Retry a rejected OneBot video message with its local files encoded as Base64."""
        try:
            await event.send(message)
            return
        except ActionFailed:
            if event.get_platform_name() != "aiocqhttp":
                raise
            if len(message.chain) > 1 and any(
                isinstance(item, (Comp.File, Comp.Node, Comp.Nodes))
                for item in message.chain
            ):
                raise

            def videos_in(component):
                if isinstance(component, Comp.Video):
                    yield component
                elif isinstance(component, Comp.Node):
                    for child in component.content:
                        yield from videos_in(child)
                elif isinstance(component, Comp.Nodes):
                    for child in component.nodes:
                        yield from videos_in(child)

            videos = [video for item in message.chain for video in videos_in(item)]
            sources = [
                item for item in source_media
                if isinstance(item, (Comp.Video, Path))
            ]
            if not videos or len(videos) != len(sources):
                raise

            paths = []
            for video, source in zip(videos, sources):
                if str(video.file).startswith("base64://"):
                    paths.append(None)
                    continue
                source_path = source if isinstance(source, Path) else getattr(source, "path", "")
                if not source_path or not Path(source_path).is_file():
                    raise
                paths.append(Path(source_path))
            if not any(paths):
                raise

            path_iter = iter(paths)

            async def replace(component):
                if isinstance(component, Comp.Video):
                    path = next(path_iter)
                    if path is None:
                        return component
                    encoded = await asyncio.to_thread(
                        lambda: base64.b64encode(path.read_bytes()).decode("ascii")
                    )
                    return _OneBotVideo(file=f"base64://{encoded}")
                if isinstance(component, Comp.Node):
                    content = [await replace(child) for child in component.content]
                    return component.copy(update={"content": content})
                if isinstance(component, Comp.Nodes):
                    nodes = [await replace(child) for child in component.nodes]
                    return component.copy(update={"nodes": nodes})
                return component

            fallback = [await replace(item) for item in message.chain]
            logger.warning("OneBot rejected video delivery; retrying with Base64")
            await event.send(MessageChain(fallback))

    async def _send_notify(self, event: AstrMessageEvent, text: str) -> str | None:
        if event.get_platform_name() == "telegram":
            event.set_extra("nas_bridge_status", True)
            try:
                await event.send(MessageChain([Comp.Plain(text)]))
            finally:
                event.set_extra("nas_bridge_status", False)
            return str(getattr(event, "request_id", "") or event.message_obj.message_id)
        try:
            bot = getattr(event, "bot", None)
            call_action = getattr(bot, "call_action", None) or getattr(getattr(bot, "api", None), "call_action", None)
            if call_action:
                params = {"message": text}
                group_id = getattr(event.message_obj, 'group_id', None) or getattr(event, 'group_id', None)
                if group_id:
                    params["group_id"] = int(group_id)
                else:
                    user_id = event.get_sender_id()
                    if user_id:
                        params["user_id"] = int(user_id)
                res = await call_action("send_msg", **params)
                if isinstance(res, dict) and "message_id" in res:
                    return res["message_id"]
        except Exception as e:
            logger.warning(f"[LinkResolver] 发送提示消息失败: {e}")
        return None

    async def _recall_notify(self, event: AstrMessageEvent, msg_id: str | None):
        if event.get_platform_name() == "telegram":
            return
        if not msg_id:
            return
        try:
            bot = getattr(event, "bot", None)
            call_action = getattr(bot, "call_action", None) or getattr(getattr(bot, "api", None), "call_action", None)
            if call_action:
                await call_action("delete_msg", message_id=msg_id)
        except Exception as e:
            logger.debug(f"[LinkResolver] 撤回提示消息失败 (常见于私聊提示): {e}")

    async def _send_file_via_api(self, event: AstrMessageEvent, file_path: Path) -> bool:
        """通过 OneBot API 上传文件 (采用 Base64 数据流格式 100% 解决跨机器/异机部署 NapCat 识别绝对路径失败的问题)"""
        try:
            if not file_path.exists():
                logger.warning("⚠️ 文件不存在: %s", file_path)
                return False
            if event.get_platform_name() == "telegram":
                await event.send(MessageChain([Comp.File(name=file_path.name, file=str(file_path))]))
                return True

            bot = getattr(event, "bot", None)
            call_action = getattr(bot, "call_action", None) or getattr(getattr(bot, "api", None), "call_action", None)
            file_name = file_path.name

            # 1. 核心改进：读取文件二进制流并转为 base64:// 格式，确保跨机器传输 100% 成功
            file_bytes = await asyncio.to_thread(file_path.read_bytes)
            b64_str = base64.b64encode(file_bytes).decode("ascii")
            base64_uri = f"base64://{b64_str}"

            group_id = getattr(event.message_obj, 'group_id', None) or getattr(event, 'group_id', None)

            if call_action:
                try:
                    if group_id:
                        await call_action('upload_group_file', group_id=int(group_id), file=base64_uri, name=file_name)
                    else:
                        user_id = event.get_sender_id()
                        if not user_id:
                            raise ValueError("缺少私聊接收方")
                        await call_action('upload_private_file', user_id=int(user_id), file=base64_uri, name=file_name)
                    logger.info("📁 图片转码文件已通过 Base64 API 成功发送: %s (%.1fKB)", file_name, len(file_bytes) / 1024)
                    return True
                except Exception as e_api:
                    logger.warning("⚠️ 通过 Base64 API 发送文件失败，改用 MessageChain 降级发送: %s", str(e_api))

            # 2. 降级方案：使用 MessageChain (从 astrbot.api.event 正确导入)
            await event.send(MessageChain([Comp.File(name=file_name, file=str(file_path.resolve()))]))
            logger.info("📁 图片转码文件已通过 MessageChain 降级发送: %s", file_name)
            return True

        except Exception as e:
            logger.error("❌ 文件发送全线失败 (%s): %s", file_path.name, str(e))
            return False

    @property
    def media_concurrency(self) -> MediaConcurrencyController:
        if not hasattr(self, "_media_concurrency_obj"):
            self._media_concurrency_obj = MediaConcurrencyController(self)
        return self._media_concurrency_obj

    @property
    def ai_upscale_slot(self):
        return self.media_concurrency.ai_upscale_slot()

    @property
    def ffmpeg_slot(self):
        return self.media_concurrency.ffmpeg_slot()

    @property
    def media_whole_job(self):
        return self.media_concurrency.whole_job()

    @property
    def image_metadata_store(self) -> ImageMetadataStore:
        if not hasattr(self, "_image_metadata_store"):
            self._image_metadata_store = ImageMetadataStore()
        return self._image_metadata_store

    async def _prepare_image_metadata(self, image_path: Path, context: dict | None = None) -> None:
        if not getattr(self, "preserve_image_metadata", True):
            return
        await asyncio.to_thread(self.image_metadata_store.ensure, Path(image_path), context)

    async def _propagate_image_metadata(
        self,
        source_path: Path,
        target_path: Path,
        processing: dict | None = None,
    ) -> None:
        if not getattr(self, "preserve_image_metadata", True):
            return
        await asyncio.to_thread(
            self.image_metadata_store.propagate,
            Path(source_path),
            Path(target_path),
            processing,
        )

    async def _monitor_process_percentage(self, proc: asyncio.subprocess.Process, stage_prefix: str) -> None:
        await monitor_process_percentage(proc, stage_prefix, self)

    async def _ai_upscale_platform_image_with_metadata(
        self,
        image_path,
        request_id,
        enable_flag,
        threshold_attr,
        model_attr=None,
        classification_hint: ClassificationResult | None = None,
        upscale_decision: tuple[bool, str, str | None] | None = None,
    ):
        """Apply AI upscaling and retain metadata for the shared result annotation."""
        if not getattr(self, enable_flag, True):
            return image_path, False, "未检测", None, 0.0
        threshold = getattr(self, threshold_attr, 1080)
        model_setting = getattr(self, model_attr, "自动 (CV特征识别)") if model_attr else "自动 (CV特征识别)"
        try:
            if upscale_decision is None:
                upscale_decision = await self.upscaler.check_is_low_quality(
                    image_path,
                    threshold=threshold,
                    model_setting=model_setting,
                    classification_hint=classification_hint,
                )
            need_upscale, img_type, recommended_model = upscale_decision
            if not need_upscale or recommended_model is None:
                return image_path, False, img_type, recommended_model, 0.0

            upscale_start = time.perf_counter()
            classifier = getattr(self, "image_classifier", None)
            if classifier is not None:
                await classifier.release_before_upscale()
            async with self.ai_upscale_slot:
                upscaled_path = await self.upscaler.upscale_image(image_path, request_id, override_model=recommended_model)
                upscale_duration = time.perf_counter() - upscale_start
                if upscaled_path != image_path and upscaled_path.exists():
                    await self._propagate_image_metadata(
                        image_path,
                        upscaled_path,
                        {
                            "operation": "ai_upscale",
                            "model": recommended_model,
                            "scale": getattr(self, "upscayl_scale", None),
                            "double_pass": getattr(self, "upscayl_double_pass", None),
                            "taa": getattr(self, "upscayl_enable_taa", None),
                        },
                    )
                    return upscaled_path, True, img_type, recommended_model, upscale_duration
        except Exception as e:
            logger.warning("⚠️ AI 升图处理异常: %s", str(e))
            if (task := current_task()) is not None:
                task.fail(e)
        return image_path, False, "未检测", None, 0.0

    async def _ai_upscale_platform_image(self, image_path, request_id, enable_flag, threshold_attr, model_attr=None):
        """Backward-compatible path-only interface for platform handlers."""
        processed_path, _, _, _, _ = await self._ai_upscale_platform_image_with_metadata(
            image_path, request_id, enable_flag, threshold_attr, model_attr
        )
        return processed_path

    async def _process_image_file(
        self,
        image_path: Path,
        request_id: str,
        *,
        auto_upscale: tuple[str, str, str] | None = None,
        force_upscale_model: str | None = None,
        force_upscale_type: str = "未检测",
        force_upscale_options: tuple[int, bool, bool] | None = None,
        classification_hint: ClassificationResult | None = None,
        auto_upscale_decision: tuple[bool, str, str | None] | None = None,
        compress_avif: bool = True,
        generate_preview: bool = True,
        manage_lock: bool = True,
    ) -> tuple[
        Path | None,
        Path | None,
        bool,
        str,
        str | None,
        Path | None,
        dict[str, float],
    ]:
        """Run the shared image pipeline while keeping caller-specific choices explicit.

        ``auto_upscale`` is used by platform handlers and contains the enable,
        threshold, and model attribute names. ``force_upscale_model`` is used by
        manual commands. AVIF preview generation is optional for file-only tools.
        """
        processing_start = time.perf_counter()
        processing_timing = {
            'ai_upscale': 0.0,
            'transcode': 0.0,
            'elapsed': 0.0,
        }
        current_path = image_path
        preview_path: Path | None = None
        was_upscaled = False
        image_type = force_upscale_type
        target_model = force_upscale_model
        upscaled_path: Path | None = None

        if force_upscale_model is not None:
            async def _run_forced_upscale() -> None:
                nonlocal current_path, upscaled_path, was_upscaled
                candidate_path = await self.upscaler.upscale_image(
                    current_path,
                    request_id,
                    override_model=force_upscale_model,
                    scale=force_upscale_options[0] if force_upscale_options else None,
                    enable_taa=force_upscale_options[1] if force_upscale_options else None,
                    double_pass=force_upscale_options[2] if force_upscale_options else None,
                )
                if candidate_path != current_path and candidate_path.exists():
                    await self._propagate_image_metadata(
                        current_path,
                        candidate_path,
                        {
                            "operation": "ai_upscale",
                            "model": force_upscale_model,
                            "scale": force_upscale_options[0] if force_upscale_options else getattr(self, "upscayl_scale", None),
                            "double_pass": force_upscale_options[2] if force_upscale_options else getattr(self, "upscayl_double_pass", None),
                            "taa": force_upscale_options[1] if force_upscale_options else getattr(self, "upscayl_enable_taa", None),
                        },
                    )
                    current_path = candidate_path
                    upscaled_path = candidate_path
                    was_upscaled = True

            upscale_start = time.perf_counter()
            with media_step("classify") as task:
                if manage_lock:
                    async with self.ai_upscale_slot:
                        await _run_forced_upscale()
                else:
                    await _run_forced_upscale()
                if task:
                    task.done() if was_upscaled else task.fail()
            processing_timing['ai_upscale'] = time.perf_counter() - upscale_start
        elif auto_upscale is not None:
            enable_attr, threshold_attr, model_attr = auto_upscale
            if getattr(self, enable_attr, True):
                with media_step("classify") as task:
                    (
                        current_path,
                        was_upscaled,
                        image_type,
                        target_model,
                        upscale_duration,
                    ) = await self._ai_upscale_platform_image_with_metadata(
                        current_path,
                        request_id,
                        enable_attr,
                        threshold_attr,
                        model_attr,
                        classification_hint,
                        auto_upscale_decision,
                    )
                    if task:
                        task.done()
                processing_timing['ai_upscale'] = upscale_duration
                if was_upscaled:
                    upscaled_path = current_path

        if compress_avif:
            transcode_start = time.perf_counter()
            with media_step("transcode") as task:
                if generate_preview:
                    if manage_lock:
                        avif_path, preview_path = await self._convert_to_avif_with_preview(
                            current_path, request_id
                        )
                    else:
                        avif_path, preview_path = await self.encoder.convert_to_avif_with_preview(
                            current_path, request_id
                        )
                elif manage_lock:
                    avif_path = await self._ffmpeg_compress_av1(current_path, request_id)
                else:
                    avif_path = await self.encoder.compress_avif(current_path, request_id)

                if avif_path is not None and avif_path != current_path:
                    current_path = avif_path
                    if task:
                        task.done()
                elif task:
                    task.fail()
            processing_timing['transcode'] = time.perf_counter() - transcode_start
        else:
            preview_path = current_path

        processing_timing['elapsed'] = time.perf_counter() - processing_start
        return (
            current_path,
            preview_path,
            was_upscaled,
            image_type,
            target_model,
            upscaled_path,
            processing_timing,
        )

    async def _process_image_collection(
        self,
        image_paths: list[Path],
        media_paths: list[Path],
        media_components: list[object],
        request_id: str,
        *,
        auto_upscale: tuple[str, str, str] | None = None,
        compress_avif: bool = True,
    ) -> tuple[
        list[Path],
        list[tuple[bool, str, str | None, Path | None, dict[str, float]]],
        list[Path],
    ]:
        """Process a platform image collection and update its message components."""
        processed_paths: list[Path] = []
        annotations: list[
            tuple[bool, str, str | None, Path | None, dict[str, float]]
        ] = []
        avif_files: list[Path] = []

        classification_hints: list[ClassificationResult | None] = [
            None for _ in image_paths
        ]
        upscale_decisions: list[tuple[bool, str, str | None] | None] = [
            None for _ in image_paths
        ]
        if auto_upscale is not None and image_paths:
            enable_attr, threshold_attr, model_attr = auto_upscale
            model_setting = getattr(self, model_attr, "自动 (CV特征识别)")
            is_auto = model_setting in ("自动 (CV特征识别)", "auto") or "Auto" in str(model_setting)
            classifier = getattr(self, "image_classifier", None)
            if getattr(self, enable_attr, True) and is_auto and classifier is not None:
                if (task := current_task()) is not None:
                    task.begin("classify", len(image_paths))
                classification_hints = await classifier.classify_many(image_paths)
                threshold = getattr(self, threshold_attr, 1080)
                for index, image_path in enumerate(image_paths):
                    upscale_decisions[index] = await self.upscaler.check_is_low_quality(
                        image_path,
                        threshold=threshold,
                        model_setting=model_setting,
                        classification_hint=classification_hints[index],
                    )

        for image_index, image_path in enumerate(image_paths):
            (
                processed_path,
                preview_path,
                was_upscaled,
                image_type,
                target_model,
                upscaled_path,
                processing_timing,
            ) = await self._process_image_file(
                image_path,
                request_id,
                auto_upscale=auto_upscale,
                classification_hint=classification_hints[image_index],
                auto_upscale_decision=upscale_decisions[image_index],
                compress_avif=compress_avif,
            )
            processed_path = processed_path or image_path
            processed_paths.append(processed_path)
            annotations.append(
                (
                    was_upscaled,
                    image_type,
                    target_model,
                    upscaled_path,
                    processing_timing,
                )
            )

            if processed_path != image_path:
                for index, media_path in enumerate(media_paths):
                    if str(media_path) == str(image_path):
                        media_paths[index] = processed_path

            display_path = preview_path or processed_path
            if display_path != image_path:
                for index, component in enumerate(media_components):
                    component_path = str(
                        getattr(component, "file", "") or getattr(component, "path", "")
                    )
                    if isinstance(component, Comp.Image) and component_path == str(image_path):
                        media_components[index] = Comp.Image.fromFileSystem(
                            str(display_path.resolve())
                        )

            if processed_path.suffix.lower() in (".avif", ".jxl") and processed_path != image_path:
                avif_files.append(processed_path)

        media_components[:] = [component for component in media_components if component is not None]
        return processed_paths, annotations, avif_files

    async def _ffmpeg_compress_av1(self, input_path: Path, request_id: str) -> Path | None:
        async with self.ffmpeg_slot:
            return await self.encoder.compress_avif(input_path, request_id)

    async def _generate_jpg_preview(self, image_path: Path, request_id: str) -> Path | None:
        async with self.ffmpeg_slot:
            return await self.encoder.generate_jpg_preview(image_path, request_id)

    async def _convert_to_avif_with_preview(self, image_path: Path, request_id: str) -> tuple[Path | None, Path | None]:
        async with self.ffmpeg_slot:
            return await self.encoder.convert_to_avif_with_preview(image_path, request_id)
    # endregion
