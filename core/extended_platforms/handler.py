'''AstrBot event handling for media sites outside the native five platforms.'''

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import uuid

import astrbot.api.message_components as Comp
from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain

from ..common.base_mixin import BaseUtilsMixin
from ..common.media_tasks import bind_task, current_task, deliver_media, record_media
from ..common.paths import get_extended_media_path
from .downloader import ExtendedDownloadError, ExtendedMediaDownloader
from .specs import ExtendedPlatform, find_extended_platform


_IMAGE_SUFFIXES = {'.gif', '.jpeg', '.jpg', '.png', '.webp'}
_VIDEO_SUFFIXES = {'.3gp', '.avi', '.m4v', '.mkv', '.mov', '.mp4', '.webm'}


class ExtendedPlatformsMixin:
    '''Shared handler for the platforms backed by generic download engines.'''

    def _get_extended_downloader(self) -> ExtendedMediaDownloader:
        downloader = getattr(self, '_extended_media_downloader', None)
        if downloader is None:
            downloader = ExtendedMediaDownloader(get_extended_media_path())
            self._extended_media_downloader = downloader
        return downloader

    def _extract_extended_urls_from_event(self, event: AstrMessageEvent) -> list[str]:
        payloads: list[str] = []
        for source in (event, getattr(event, 'message_obj', None)):
            if source is None:
                continue
            for attr in ('message_str', 'message', 'raw_message'):
                value = getattr(source, attr, None)
                if isinstance(value, str):
                    payloads.append(value)
                elif isinstance(value, dict):
                    payloads.append(json.dumps(value, ensure_ascii=False))

        links: list[str] = []
        for payload in payloads:
            links.extend(self._extract_urls_from_text(payload))
        return list(dict.fromkeys(links))

    async def _process_extended_event(self, event: AstrMessageEvent) -> None:
        await self._process_extended_urls(
            event,
            self._extract_extended_urls_from_event(event),
            is_from_card=False,
        )

    async def _process_extended_urls(
        self,
        event: AstrMessageEvent,
        urls: list[str],
        *,
        is_from_card: bool,
    ) -> bool:
        for url in urls:
            platform = find_extended_platform(url)
            if platform is None or not self._is_extended_platform_enabled(platform):
                continue
            with record_media(self, event, platform.key) as task, bind_task(task):
                await self._process_extended_url(event, platform, url, is_from_card)
            return True
        return False

    def _is_extended_platform_enabled(self, platform: ExtendedPlatform) -> bool:
        return platform.label in getattr(self, 'enabled_platforms', set())

    async def _process_extended_url(
        self,
        event: AstrMessageEvent,
        platform: ExtendedPlatform,
        url: str,
        is_from_card: bool,
    ) -> None:
        source_tag = '（来自卡片）' if is_from_card else ''
        request_id = uuid.uuid4().hex[:10]
        notify_id = await self._send_notify(event, f'⏳ 正在解析 {platform.label} 媒体，请稍候...')
        self._register_parse_task(f'extended-{platform.key}', event)
        await self._send_reaction_emoji(event, source_tag)
        task = current_task()
        if task:
            task.done()
            task.begin("download")
        try:
            result = await self._get_extended_downloader().download(
                url,
                platform,
                request_id,
                proxy_url=getattr(self, 'extended_proxy_url', ''),
                cookies_file=getattr(self, 'extended_cookies_file', ''),
                timeout_seconds=getattr(self, 'extended_download_timeout', 120),
                gallery_dl_fallback=getattr(self, 'extended_gallery_dl_fallback', True),
            )
            if task and result.files:
                task.done(len(result.files))
            await self._send_extended_result(event, platform, result.title, result.author, result.files)
        except asyncio.CancelledError:
            raise
        except (ExtendedDownloadError, asyncio.TimeoutError) as exc:
            if task and not task.stages[task.stage]["failed"]:
                task.fail(exc)
            logger.warning('⚠️ %s 解析失败%s: %s', platform.label, source_tag, exc)
            await self._send_extended_error(event, platform.label, str(exc))
        except Exception as exc:
            if task and not task.stages[task.stage]["failed"]:
                task.fail(exc)
            logger.exception('❌ %s 扩展解析异常%s', platform.label, source_tag)
            await self._send_extended_error(event, platform.label, str(exc))
        finally:
            await self._recall_notify(event, notify_id)

    async def _send_extended_result(
        self,
        event: AstrMessageEvent,
        platform: ExtendedPlatform,
        title: str,
        author: str,
        files: list[Path],
    ) -> None:
        media_files = self._select_sendable_files(files)
        task = current_task()
        if task and media_files:
            task.outputs = len(media_files)
            task.begin("send", task.outputs)
        if getattr(self, 'extended_send_summary', True):
            lines = [f'📎 {platform.label} 解析完成']
            if title:
                lines.append(f'标题：{title}')
            if author:
                lines.append(f'作者：{author}')
            lines.append(f'媒体：{len(media_files)} 个')
            await event.send(MessageChain([Comp.Plain('\n'.join(lines))]))

        if not media_files:
            if task:
                task.fail(reason="size" if files else "download")
            await event.send(MessageChain([Comp.Plain('未获得可发送的媒体文件。')]))
            return

        components = []
        for path in media_files:
            suffix = path.suffix.lower()
            if suffix in _IMAGE_SUFFIXES:
                components.append(Comp.Image.fromFileSystem(str(path.resolve())))
            elif suffix in _VIDEO_SUFFIXES:
                components.append(await self._video_component_from_path(path))
            else:
                components.append(Comp.File(name=path.name, file=str(path.resolve())))
        if (
            any(isinstance(c, Comp.Video) for c in components)
            and any(isinstance(c, Comp.File) for c in components)
            and event.get_platform_name() == 'aiocqhttp'
        ):
            for component in components:
                await deliver_media(BaseUtilsMixin._send_with_video_fallback(
                    event, MessageChain([component]), [component]
                ))
                await asyncio.sleep(0.5)
        else:
            await deliver_media(BaseUtilsMixin._send_with_video_fallback(
                event, MessageChain(components), components
            ), len(components))

    def _select_sendable_files(self, files: list[Path]) -> list[Path]:
        max_media = max(1, int(getattr(self, 'extended_max_media', 10)))
        max_video_size = max(0, int(getattr(self, 'max_video_size_mb', 0)))
        selected: list[Path] = []
        for path in files:
            if path.suffix.lower() in _VIDEO_SUFFIXES and max_video_size:
                if path.stat().st_size > max_video_size * 1024 * 1024:
                    logger.warning('⚠️ 扩展平台视频超过大小限制，跳过发送: %s', path.name)
                    continue
            selected.append(path)
            if len(selected) >= max_media:
                break
        return selected

    async def _send_extended_error(
        self,
        event: AstrMessageEvent,
        platform_label: str,
        detail: str,
    ) -> None:
        mode = getattr(self, 'error_notify_mode', '静默')
        if mode == '静默':
            return
        message = f'❌ {platform_label} 解析失败，请检查链接、Cookie 或代理设置。'
        if mode == '报错' and detail:
            message = f'{message}\n{detail[:300]}'
        await event.send(MessageChain([Comp.Plain(message)]))


__all__ = ['ExtendedPlatformsMixin']
