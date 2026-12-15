"""X/Twitter 消息处理器。

流程：
1. 从消息中提取 X / Twitter 链接并调用 extractor 解析。
2. 下载推文图片或视频，多媒体混合推文会同时保留图片和视频。
3. 纯文字、纯图片、多视频、图文混合推文始终合并转发；单视频推文按配置决定。
4. 非合并模式下只发单独视频，不发送摘要节点。
"""

from __future__ import annotations

import asyncio
import base64
import json
import shutil
from dataclasses import dataclass
import time
import uuid
from pathlib import Path

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain
from astrbot.api.message_components import (
    BaseMessageComponent,
    ComponentType,
    Image,
    Node,
    Nodes,
    Plain,
)

from ..common import SizeLimitExceeded, get_twitter_image_path, get_twitter_video_path
from ..common.base_mixin import BaseUtilsMixin
from ..common.media_tasks import current_task, deliver_media, tracked_media
from ..common.media import (
    build_image_processing_annotation_text,
    format_image_processing_annotation,
)
from . import (
    TWITTER_DOWNLOAD_HEADERS,
    TwitterParseError,
    TwitterResult,
    extract_twitter_links,
)


# region 正文分段
TWITTER_TEXT_CHUNK_SIZE = 1000


def split_twitter_text(text: str, limit: int = TWITTER_TEXT_CHUNK_SIZE) -> list[str]:
    """把正文切成不超过 limit 字的片段，优先在空行、换行、空格处断开，不丢任何字符。"""
    text = (text or "").strip()
    chunks: list[str] = []
    while len(text) > limit:
        window = text[:limit]
        cut = 0
        for sep in ("\n\n", "\n", " "):
            idx = window.rfind(sep)
            if idx > limit // 2:
                cut = idx + len(sep)
                break
        cut = cut or limit
        chunk = text[:cut].strip()
        if chunk:
            chunks.append(chunk)
        text = text[cut:].lstrip("\n")
    if text.strip():
        chunks.append(text.strip())
    return chunks


# endregion


# region OneBot 动画表情组件
class _OneBotGifImage(BaseMessageComponent):
    """透传 OneBot image 的 sub_type=1(动画表情), 避免 AstrBot 默认 Image 丢弃 sub_type."""

    type: ComponentType = ComponentType.Image
    file: str
    sub_type: int = 1


def _is_onebot_event(event: AstrMessageEvent) -> bool:
    """判断当前事件是否走 OneBot(aiocqhttp) 协议端."""
    bot = getattr(event, "bot", None)
    if bot is not None and hasattr(bot, "call_action"):
        return True
    get_platform = getattr(event, "get_platform_name", None)
    if callable(get_platform):
        try:
            return str(get_platform() or "").lower() == "aiocqhttp"
        except Exception:
            return False
    return False


async def _build_twitter_gif_component(
    event: AstrMessageEvent, gif_path: Path
) -> BaseMessageComponent:
    """构造 X GIF 发送组件: OneBot 平台带 sub_type=1, 其他平台使用标准 Image."""
    if _is_onebot_event(event):
        raw_bytes = await asyncio.to_thread(gif_path.read_bytes)
        b64 = base64.b64encode(raw_bytes).decode("ascii")
        logger.debug(
            "🎞️ X GIF 使用 OneBot 动画表情组件发送: sub_type=1, size=%.2fMB",
            len(raw_bytes) / (1024 * 1024),
        )
        return _OneBotGifImage(file=f"base64://{b64}", sub_type=1)
    return Image.fromFileSystem(str(gif_path.resolve()))


# endregion


# region X GIF 转码配置与辅助
TWITTER_GIF_MAX_BYTES = 1_000_000  # 1,000,000 字节(约 976.6KB), 稳低于 QQ 1MB 动图硬红线
TWITTER_GIF_MAX_DURATION_SEC = 15.0  # 超过 15 秒的伪 GIF 直接回退原 MP4
TWITTER_GIF_FFMPEG_TIMEOUT_SEC = 30.0  # 单档 ffmpeg 转码超时保护
TWITTER_GIF_PROBE_TIMEOUT_SEC = 10.0  # ffprobe 探针超时保护


@dataclass(frozen=True, slots=True)
class _GifPreset:
    name: str
    max_width: int
    max_fps: int
    max_colors: int
    dither: str = "bayer"
    bayer_scale: int = 3


# 面向 QQ 1MB 动图红线的质量优先四档阶梯:
# 1. 原画优先   (<=480px, <=15fps, 256色, bayer3) -> 适合 1~2s 短表情包
# 2. 轻度压缩   (<=360px, <=12fps, 128色, bayer4) -> 适合 2~4s 中等动图
# 3. 表情包实用 (<=280px, <=10fps,  96色, bayer5) -> 适合 3~6s 常见动图
# 4. 画质底线   (<=240px,  <=8fps,  64色, 无抖动) -> 手机表情包最低可用线; 仍超 1MB 则回退原 MP4
TWITTER_GIF_PRESETS: tuple[_GifPreset, ...] = (
    _GifPreset(
        name="tier1_480p_15fps_256c",
        max_width=480,
        max_fps=15,
        max_colors=256,
        dither="bayer",
        bayer_scale=3,
    ),
    _GifPreset(
        name="tier2_360p_12fps_128c",
        max_width=360,
        max_fps=12,
        max_colors=128,
        dither="bayer",
        bayer_scale=4,
    ),
    _GifPreset(
        name="tier3_280p_10fps_96c",
        max_width=280,
        max_fps=10,
        max_colors=96,
        dither="bayer",
        bayer_scale=5,
    ),
    _GifPreset(
        name="tier4_240p_8fps_64c",
        max_width=240,
        max_fps=8,
        max_colors=64,
        dither="none",
    ),
)


def _parse_frame_rate(raw: str | None) -> float | None:
    """解析 ffprobe 返回的帧率字符串(如 '15/1' 或 '10900/727')."""
    text = str(raw or "").strip()
    if not text or text in {"0/0", "N/A"}:
        return None
    if "/" in text:
        num_str, den_str = text.split("/", 1)
        try:
            num = float(num_str)
            den = float(den_str)
        except ValueError:
            return None
        if den <= 0 or num <= 0:
            return None
        return num / den
    try:
        value = float(text)
    except ValueError:
        return None
    return value if value > 0 else None


def _build_gif_filter_graph(preset: _GifPreset, src_fps: float | None) -> str:
    """构造保留低帧率不插帧、只缩不放大的 ffmpeg GIF 调色板滤镜链."""
    filters: list[str] = []
    if src_fps is None or src_fps > preset.max_fps:
        filters.append(f"fps={preset.max_fps}")
    filters.append(f"scale='min({preset.max_width},iw)':-1:flags=lanczos")
    prefix = ",".join(filters)
    if preset.dither == "bayer":
        paletteuse = (
            f"paletteuse=dither=bayer:bayer_scale={preset.bayer_scale}"
            ":diff_mode=rectangle"
        )
    else:
        paletteuse = f"paletteuse=dither={preset.dither}:diff_mode=rectangle"
    return (
        f"{prefix},split[s0][s1];"
        f"[s0]palettegen=max_colors={preset.max_colors}:stats_mode=diff[p];"
        f"[s1][p]{paletteuse}"
    )


# endregion


class TwitterMixin:
    def _build_twitter_path(self, url: str, is_video: bool, request_id: str) -> Path:
        base_dir = get_twitter_video_path() if is_video else get_twitter_image_path()
        default_suffix = ".mp4" if is_video else ".jpg"
        suffix = default_suffix if is_video else self._guess_media_suffix(url, ".jpg")
        return base_dir / f"{self._hash_url(url)}_{request_id}{suffix}"

    async def _download_twitter_video(self, url: str, request_id: str) -> Path:
        max_bytes = (
            self.max_video_size_mb * 1024 * 1024 if self.max_video_size_mb > 0 else None
        )
        size_mb = await self._estimate_total_size_mb(
            url,
            None,
            headers=TWITTER_DOWNLOAD_HEADERS,
        )
        logger.debug(
            "𝕏 估算视频大小: %s MB",
            f"{size_mb:.2f}" if size_mb is not None else "未知",
        )
        if size_mb is not None and max_bytes and size_mb * 1024 * 1024 > max_bytes:
            raise SizeLimitExceeded("超过大小限制")

        output_path = self._build_twitter_path(
            url, is_video=True, request_id=request_id
        )
        await self._download_stream(
            url,
            output_path,
            cookies=None,
            max_bytes=max_bytes,
            headers=TWITTER_DOWNLOAD_HEADERS,
        )
        return output_path

    async def _download_twitter_image(self, url: str, request_id: str) -> Path:
        output_path = self._build_twitter_path(
            url, is_video=False, request_id=request_id
        )
        await self._download_stream(
            url,
            output_path,
            cookies=None,
            max_bytes=None,
            headers=TWITTER_DOWNLOAD_HEADERS,
        )
        return output_path

    async def _probe_twitter_video_meta(
        self, video_path: Path
    ) -> tuple[float | None, float | None]:
        """用 ffprobe 读取原 MP4 的时长和帧率, 不可用或失败时返回 (None, None)."""
        binary = getattr(self, "ffmpeg_bin_path", "ffmpeg") or "ffmpeg"
        probe = Path(binary).with_name("ffprobe" + Path(binary).suffix)
        ffprobe = shutil.which(str(probe)) or shutil.which("ffprobe")
        if not ffprobe:
            return None, None

        cmd = [
            ffprobe,
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=avg_frame_rate,r_frame_rate,duration:format=duration",
            "-of",
            "json",
            str(video_path),
        ]
        process = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, _ = await asyncio.wait_for(
                process.communicate(),
                timeout=TWITTER_GIF_PROBE_TIMEOUT_SEC,
            )
        except asyncio.CancelledError:
            process.kill()
            await process.wait()
            raise
        except Exception as exc:
            if process.returncode is None:
                process.kill()
                await process.wait()
            logger.debug("⚠️ X GIF ffprobe 读取失败(忽略并继续): %s", str(exc))
            return None, None

        if process.returncode != 0:
            return None, None

        try:
            data = json.loads(stdout.decode("utf-8", errors="ignore"))
        except Exception:
            return None, None

        streams = data.get("streams") or []
        stream = streams[0] if streams and isinstance(streams[0], dict) else {}
        fmt = data.get("format") if isinstance(data.get("format"), dict) else {}

        duration: float | None = None
        for raw_dur in (stream.get("duration"), fmt.get("duration")):
            if raw_dur is None:
                continue
            try:
                val = float(raw_dur)
            except (TypeError, ValueError):
                continue
            if val > 0:
                duration = val
                break

        src_fps = _parse_frame_rate(stream.get("avg_frame_rate")) or _parse_frame_rate(
            stream.get("r_frame_rate")
        )
        return duration, src_fps

    async def _convert_twitter_gif(self, video_path: Path) -> Path | None:
        """按质量优先四档阶梯将 X GIF (MP4) 转码为 <= 1MB 的真 GIF; 失败或超限返回 None 回退原视频."""
        ffmpeg = shutil.which(getattr(self, "ffmpeg_bin_path", "ffmpeg") or "ffmpeg")
        if not ffmpeg:
            logger.debug("⏭️ 未检测到 ffmpeg, X GIF 回退原 MP4 发送")
            return None

        src_size = await asyncio.to_thread(
            lambda: video_path.stat().st_size if video_path.exists() else 0
        )
        duration, src_fps = await self._probe_twitter_video_meta(video_path)
        logger.debug(
            "🎞️ X GIF 准备转码: src=%.2fKB, duration=%s, fps=%s, limit=%.1fKB",
            src_size / 1024,
            f"{duration:.2f}s" if duration is not None else "未知",
            f"{src_fps:.2f}" if src_fps is not None else "未知",
            TWITTER_GIF_MAX_BYTES / 1024,
        )
        if duration is not None and duration > TWITTER_GIF_MAX_DURATION_SEC:
            logger.debug(
                "⏭️ X GIF 时长 %.2fs 超过 %.1fs 上限, 回退原 MP4 发送",
                duration,
                TWITTER_GIF_MAX_DURATION_SEC,
            )
            return None

        gif_path = video_path.with_name(f"{video_path.stem}.gif")
        if gif_path == video_path:
            gif_path = video_path.with_name(f"{video_path.stem}_converted.gif")

        for preset in TWITTER_GIF_PRESETS:
            vf = _build_gif_filter_graph(preset, src_fps)
            cmd = [
                ffmpeg,
                "-y",
                "-v",
                "error",
                "-i",
                str(video_path),
                "-vf",
                vf,
                "-loop",
                "0",
                str(gif_path),
            ]
            tier_start = time.perf_counter()
            process = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                _, stderr = await asyncio.wait_for(
                    process.communicate(),
                    timeout=TWITTER_GIF_FFMPEG_TIMEOUT_SEC,
                )
            except asyncio.CancelledError:
                process.kill()
                await process.wait()
                await asyncio.to_thread(gif_path.unlink, missing_ok=True)
                raise
            except asyncio.TimeoutError:
                process.kill()
                await process.wait()
                await asyncio.to_thread(gif_path.unlink, missing_ok=True)
                logger.warning(
                    "⚠️ X GIF 转码超时(档位=%s, >%.0fs), 回退原 MP4 发送",
                    preset.name,
                    TWITTER_GIF_FFMPEG_TIMEOUT_SEC,
                )
                return None

            tier_elapsed = time.perf_counter() - tier_start
            if process.returncode != 0:
                err_msg = stderr.decode("utf-8", errors="ignore").strip()
                await asyncio.to_thread(gif_path.unlink, missing_ok=True)
                logger.warning(
                    "⚠️ X GIF 转码失败(档位=%s, 耗时=%.2fs): %s, 回退原 MP4 发送",
                    preset.name,
                    tier_elapsed,
                    err_msg[:200],
                )
                return None

            gif_size = await asyncio.to_thread(
                lambda: gif_path.stat().st_size if gif_path.exists() else 0
            )
            if gif_size <= 0:
                await asyncio.to_thread(gif_path.unlink, missing_ok=True)
                logger.warning(
                    "⚠️ X GIF 转码输出为空(档位=%s, 耗时=%.2fs), 回退原 MP4 发送",
                    preset.name,
                    tier_elapsed,
                )
                return None

            logger.debug(
                "🎞️ X GIF 档位完成: preset=%s, size=%.1fKB/%.1fKB, 耗时=%.2fs",
                preset.name,
                gif_size / 1024,
                TWITTER_GIF_MAX_BYTES / 1024,
                tier_elapsed,
            )
            if gif_size <= TWITTER_GIF_MAX_BYTES:
                return gif_path

            # 超出上限, 删除当前产物继续尝试下一档
            await asyncio.to_thread(gif_path.unlink, missing_ok=True)

        logger.info(
            "⏭️ X GIF 全部 %d 档均超过 %.1fKB 上限, 回退原 MP4 发送",
            len(TWITTER_GIF_PRESETS),
            TWITTER_GIF_MAX_BYTES / 1024,
        )
        return None

    # endregion

    def _build_twitter_info(self, result: TwitterResult) -> str:
        header = [f"X @{result.author}" if result.author else "X"]
        if result.created_at:
            header.append(result.created_at)
        lines = [" | ".join(header)]
        if result.source_url:
            lines.append(f"链接: {result.source_url}")
        return "\n".join(lines)

    @tracked_media("twitter")
    async def _process_twitter(
        self, event: AstrMessageEvent, target_link: str, is_from_card: bool = False
    ) -> None:
        media_paths: list[Path] = []
        try:
            await TwitterMixin._process_twitter_inner(self, event, target_link, is_from_card, media_paths)
        finally:
            if media_paths:
                await self.cleanup_files(media_paths, [])

    async def _process_twitter_inner(self, event, target_link, is_from_card, media_paths):
        process_start = time.perf_counter()
        timing: dict[str, float] = {}

        self._refresh_config()
        if not self.twitter_enabled:
            return

        task = current_task()
        source_tag = "(来自卡片)" if is_from_card else ""
        request_id = uuid.uuid4().hex[:8]
        await self._send_reaction_emoji(event, source_tag)

        target_link = (target_link or "").strip()
        if not target_link:
            logger.warning("⚠️ X 链接为空%s", source_tag)
            return
        logger.info("𝕏 解析%s: %s", source_tag, target_link)

        parse_start = time.perf_counter()
        retry_count = getattr(self, "retry_count", 3)
        result: TwitterResult | None = None
        last_error = None

        for attempt in range(retry_count + 1):
            try:
                result = await asyncio.wait_for(
                    self.twitter_extractor.parse(target_link),
                    timeout=30.0,
                )
                break
            except asyncio.CancelledError:
                logger.info("♻️ X 解析任务已中断%s", source_tag)
                return
            except TwitterParseError as exc:
                last_error = str(exc)
                if attempt < retry_count:
                    logger.warning(
                        "⚠️ X 解析失败%s: %s，重试 %d/%d",
                        source_tag,
                        str(exc),
                        attempt + 1,
                        retry_count,
                    )
                    await asyncio.sleep(1.0)
                else:
                    logger.error(
                        "❌ X 解析失败%s: %s (已重试%d次)",
                        source_tag,
                        str(exc),
                        retry_count,
                    )
            except Exception as exc:
                last_error = str(exc)
                if attempt < retry_count:
                    logger.warning(
                        "⚠️ X 解析异常%s: %s，重试 %d/%d",
                        source_tag,
                        str(exc),
                        attempt + 1,
                        retry_count,
                    )
                    await asyncio.sleep(1.0)
                else:
                    logger.error(
                        "❌ X 解析异常%s: %s (已重试%d次)",
                        source_tag,
                        str(exc),
                        retry_count,
                    )

        timing["parse"] = time.perf_counter() - parse_start
        if result is None:
            if task:
                task.fail(last_error)
            logger.error(
                "❌ X 解析最终失败%s: %s, 解析耗时=%.2fs",
                source_tag,
                last_error,
                timing["parse"],
            )
            return

        text_chunks = split_twitter_text(result.text or "")
        if not result.has_media and not text_chunks:
            logger.warning("⚠️ X 推文既无正文也无媒体%s", source_tag)
            return
        info_text = self._build_twitter_info(result)
        media_components: list[object] = []
        avif_files_to_send: list[Path] = []
        failed_media = 0

        video_urls = (result.video_urls + result.gif_urls)[: self.twitter_max_media]
        remaining = max(self.twitter_max_media - len(video_urls), 0)
        image_urls = result.image_urls[:remaining]

        download_start = time.perf_counter()
        if task:
            task.done()
            if result.has_media:
                task.begin("download", len(video_urls) + len(image_urls))
        # 1. 先下载所有视频
        for url in video_urls:
            try:
                video_path = await self._download_twitter_video(url, request_id)
                media_paths.append(video_path)
                if task:
                    task.done()
                if url in result.gif_urls:
                    try:
                        async with self.ffmpeg_slot:
                            gif_path = await self._convert_twitter_gif(video_path)
                        if gif_path is not None:
                            media_paths.append(gif_path)
                            media_components.append(await _build_twitter_gif_component(event, gif_path))
                            continue
                    except Exception as exc:
                        logger.warning("X 动图转换失败，回退 MP4: %s", exc)
                media_components.append(await self._video_component_from_path(video_path))
            except asyncio.CancelledError:
                raise
            except SizeLimitExceeded:
                if task:
                    task.fail(reason="size")
                logger.warning(
                    "⚠️ X 视频超过大小限制%s (%dMB)",
                    source_tag,
                    self.max_video_size_mb,
                )
                failed_media += 1
            except Exception as exc:
                if task:
                    task.fail(exc)
                failed_media += 1
                logger.warning("⚠️ X 视频下载失败%s: %s", source_tag, str(exc))

        # 2. 独立下载所有图片（不在视频循环内部嵌套）
        for url in image_urls:
            try:
                image_path = await self._download_twitter_image(url, request_id)
                media_paths.append(image_path)
                if task:
                    task.done()
                media_components.append(Image.fromFileSystem(str(image_path.resolve())))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if task:
                    task.fail(exc)
                failed_media += 1
                logger.warning("⚠️ X 图片下载失败%s: %s", source_tag, str(exc))

        # 提取已成功下载的图片路径
        image_paths = [p for p in media_paths if p.suffix.lower() in ('.jpg', '.jpeg', '.png', '.webp')]
        source_image_paths = list(image_paths)
        image_processing_metadata = [(False, "未检测", None, None) for _ in image_paths]

        prepare_metadata = getattr(self, "_prepare_image_metadata", None)
        if prepare_metadata:
            for i, img_path in enumerate(image_paths):
                await prepare_metadata(
                    img_path,
                    {
                        "platform": "twitter",
                        "url": result.source_url,
                        "author": result.author,
                        "title": result.text[:80] if getattr(result, "text", None) else None,
                        "image_index": i + 1,
                        "image_count": len(image_paths),
                        "original_image_url": image_urls[i] if i < len(image_urls) else None,
                    },
                )

        # 3. 统一图片后处理：按平台配置决定是否升图和生成预览。
        if image_paths:
            if getattr(self, "twitter_enable_ai_upscale", True):
                logger.info("🎨 X 图片 AI 升图检测开始...")
            image_paths, image_processing_metadata, avif_files = (
                await BaseUtilsMixin._process_image_collection(
                    self,
                    image_paths,
                    media_paths,
                    media_components,
                    request_id,
                    auto_upscale=(
                        "twitter_enable_ai_upscale",
                        "low_quality_threshold",
                        "twitter_upscayl_model_name",
                    ),
                    compress_avif=getattr(self, "enable_global_ffmpeg_compress", True),
                )
            )
            avif_files_to_send.extend(avif_files)
            if not getattr(self, "enable_global_ffmpeg_compress", True):
                logger.info("ℹ️ X 全局图片压缩未启用，跳过转码文件生成与发送")

        annotation_lines = [
            format_image_processing_annotation(
                i + 1,
                source_path,
                processed_path,
                *image_processing_metadata[i],
            )
            for i, (source_path, processed_path) in enumerate(
                zip(source_image_paths, image_paths)
            )
        ]
        annotation_timings = [
            metadata[4]
            for metadata in image_processing_metadata[: len(annotation_lines)]
        ]
        annotation_text = build_image_processing_annotation_text(
            annotation_lines,
            annotation_timings,
        )
        if annotation_text:
            await event.send(MessageChain([Plain(annotation_text)]))

        timing["download"] = time.perf_counter() - download_start
        if result.has_media and not media_components:
            logger.warning(
                "⚠️ X 媒体下载全部失败%s, 下载耗时=%.2fs",
                source_tag,
                timing["download"],
            )
            return

        is_single_video = len(video_urls) == 1 and not image_urls
        enable_merge_send = not is_single_video or self.twitter_merge_send

        send_start = time.perf_counter()
        if task:
            task.outputs = max(1, len(media_components)) + len(avif_files_to_send)
            task.begin("send", task.outputs)
        if enable_merge_send:
            nodes = Nodes([])
            sender_uin = self._get_merge_sender_uin(event)
            for text in [info_text, *text_chunks]:
                nodes.nodes.append(Node(uin=sender_uin, content=[Plain(text)]))
            for component in media_components:
                merge_component = await self._prepare_component_for_merge_send(
                    component
                )
                nodes.nodes.append(Node(uin=sender_uin, content=[merge_component]))
            await deliver_media(
                BaseUtilsMixin._send_with_video_fallback(
                    event, MessageChain([nodes]), media_components
                ), max(1, len(media_components)),
            )
        else:
            direct_component = await self._prepare_component_for_merge_send(
                media_components[0]
            )
            await deliver_media(
                BaseUtilsMixin._send_with_video_fallback(
                    event, MessageChain([direct_component]), [media_components[0]]
                ),
            )

        # 合并转发只包含可直接预览的图片；高质量转码文件通过文件接口单独发送。
        if avif_files_to_send:
            logger.info("📁 X 准备独立发送 %d 个图片转码文件", len(avif_files_to_send))
        for avif_file in avif_files_to_send:
            try:
                if not await deliver_media(self._send_file_via_api(event, avif_file)):
                    logger.warning("⚠️ X 独立发送图片转码文件失败: %s", avif_file.name)
            except Exception as exc:
                logger.warning("⚠️ X 独立发送图片转码文件失败 (%s): %s", avif_file.name, str(exc))

        timing["send"] = time.perf_counter() - send_start
        total_elapsed = time.perf_counter() - process_start
        logger.info(
            "𝕏 处理完成%s: tweet=%s, 媒体=%d, 失败=%d | 耗时: 解析=%.2fs, 下载=%.2fs, 发送=%.2fs, 总计=%.2fs",
            source_tag,
            result.tweet_id or "未知",
            len(media_components),
            failed_media,
            timing.get("parse", 0),
            timing.get("download", 0),
            timing.get("send", 0),
            total_elapsed,
        )

    async def handle_twitter(self, event: AstrMessageEvent) -> None:
        if not self.twitter_enabled:
            return
        if self._is_self_message(event):
            return
        if await self._is_bot_muted(event):
            return
        event.should_call_llm(True)
        links = extract_twitter_links(event.message_str)
        logger.info("𝕏 匹配链接: %s", links)
        if not links:
            return
        try:
            await self._process_twitter(event, links[0], is_from_card=False)
        except asyncio.CancelledError:
            logger.info("♻️ X 解析任务已中断")
            return
