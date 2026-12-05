"""Exercise the OneBot video fallback without sending real messages."""

import base64
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiocqhttp.exceptions import ActionFailed
import astrbot.core.message.components as components
from astrbot.api.event import MessageChain
from astrbot.api.message_components import File, Node, Nodes, Plain, Video
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
)

from core.common.base_mixin import BaseUtilsMixin
from core.bilibili.handler import BilibiliMixin, VideoRef
from core.douyin import DouyinResult
from core.douyin.handler import DouyinMixin
from core.extended_platforms.handler import ExtendedPlatformsMixin
from core.twitter import TwitterResult
from core.twitter.handler import TwitterMixin
from core.weibo import WeiboResult
from core.weibo.handler import WeiboMixin
from core.xiaohongshu import XiaohongshuResult
from core.xiaohongshu.handler import XiaohongshuMixin


def rejected():
    return ActionFailed({"status": "failed", "retcode": 100, "wording": "ENOENT"})


class FakeEvent:
    def __init__(self, errors=(), platform="aiocqhttp"):
        self.errors = list(errors)
        self.platform = platform
        self.messages = []

    def get_platform_name(self):
        return self.platform

    def chain_result(self, chain):
        return chain

    async def send(self, chain):
        if len(chain.chain) == 1 and isinstance(chain.chain[0], Nodes):
            payload = await chain.chain[0].to_dict()
        else:
            payload = await AiocqhttpMessageEvent._parse_onebot_json(chain)
        self.messages.append(payload)
        if self.errors:
            error = self.errors.pop(0)
            if error:
                raise error


class TestVideoFallback(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.video_path = Path(self.tmp.name) / "video.mp4"
        self.video_path.write_bytes(b"diagnostic video content")
        self.source = Video.fromFileSystem(str(self.video_path))

    def tearDown(self):
        self.tmp.cleanup()

    async def test_success_does_not_encode_or_retry(self):
        event = FakeEvent()
        with patch.object(components, "astrbot_config", {"callback_api_base": ""}):
            await BaseUtilsMixin._send_with_video_fallback(
                event, MessageChain([self.source]), [self.source]
            )
        self.assertEqual(len(event.messages), 1)
        self.assertTrue(event.messages[0][0]["data"]["file"].startswith("file:"))

    async def test_napcat_shared_video_keeps_container_uri_and_local_fallback(self):
        plugin = BaseUtilsMixin()
        shared = self.video_path.parent / "shared"
        plugin.napcat_media_share_path = str(shared)
        plugin.napcat_media_container_path = "/media/astrbot"
        source = self.video_path.with_name("sample clip.mp4")
        source.write_bytes(self.video_path.read_bytes())

        with (
            patch.object(components, "astrbot_config", {"callback_api_base": "http://example:6185"}),
            patch.object(components.file_token_service, "register_file", new_callable=AsyncMock) as register,
        ):
            video = await plugin._video_component_from_path(source)
            self.assertEqual((shared / source.name).read_bytes(), source.read_bytes())
            self.assertEqual(await video.convert_to_file_path(), str(source.resolve()))
            self.assertIs(await plugin._prepare_component_for_merge_send(video), video)

            uri = "file:///media/astrbot/sample%20clip.mp4"
            expected = "base64://" + base64.b64encode(source.read_bytes()).decode()
            direct = FakeEvent([rejected()])
            await plugin._send_with_video_fallback(direct, MessageChain([video]), [video])
            self.assertEqual(direct.messages[0][0]["data"]["file"], uri)
            self.assertEqual(direct.messages[1][0]["data"]["file"], expected)

            forward = FakeEvent([rejected()])
            nodes = Nodes([Node(content=[video])])
            await plugin._send_with_video_fallback(forward, MessageChain([nodes]), [video])
            self.assertEqual(forward.messages[0]["messages"][0]["data"]["content"][0]["data"]["file"], uri)
            self.assertEqual(forward.messages[1]["messages"][0]["data"]["content"][0]["data"]["file"], expected)
            register.assert_not_awaited()

    async def test_rejected_video_retries_with_base64_even_with_callback(self):
        event = FakeEvent([rejected()])
        fake_service = type(
            "TokenService", (), {"register_file": AsyncMock(return_value="token")}
        )()
        with (
            patch.object(
                components,
                "astrbot_config",
                {"callback_api_base": "http://example:6185"},
            ),
            patch.object(components, "file_token_service", fake_service),
        ):
            await BaseUtilsMixin._send_with_video_fallback(
                event, MessageChain([self.source]), [self.source]
            )
        self.assertEqual(len(event.messages), 2)
        self.assertTrue(event.messages[0][0]["data"]["file"].startswith("http://"))
        fallback = event.messages[1][0]["data"]["file"]
        self.assertTrue(fallback.startswith("base64://"))
        self.assertEqual(
            base64.b64decode(fallback.removeprefix("base64://")),
            self.video_path.read_bytes(),
        )

    async def test_forward_retry_preserves_nodes_and_source(self):
        event = FakeEvent([rejected()])
        nodes = Nodes(
            [Node(uin="123", name="bot", content=[Plain("title"), self.source])]
        )
        with patch.object(components, "astrbot_config", {"callback_api_base": ""}):
            await BaseUtilsMixin._send_with_video_fallback(
                event, MessageChain([nodes]), [self.source]
            )
        self.assertEqual(len(event.messages), 2)
        node = event.messages[1]["messages"][0]["data"]
        self.assertEqual(node["user_id"], "123")
        self.assertEqual(node["content"][0]["data"]["text"], "title")
        self.assertTrue(node["content"][1]["data"]["file"].startswith("base64://"))
        self.assertTrue(nodes.nodes[0].content[1].file.startswith("file:"))

    async def test_timeout_and_other_platform_are_not_retried(self):
        for event, error in (
            (FakeEvent([TimeoutError()]), TimeoutError),
            (FakeEvent([rejected()], "telegram"), ActionFailed),
        ):
            with (
                patch.object(components, "astrbot_config", {"callback_api_base": ""}),
                self.assertRaises(error),
            ):
                await BaseUtilsMixin._send_with_video_fallback(
                    event, MessageChain([self.source]), [self.source]
                )
            self.assertEqual(len(event.messages), 1)

    async def test_missing_source_and_already_base64_are_not_retried(self):
        for video, source in (
            (
                self.source,
                Video.fromFileSystem(str(self.video_path.parent / "missing.mp4")),
            ),
            (Video.fromBase64("dGVzdA=="), self.source),
        ):
            event = FakeEvent([rejected()])
            with (
                patch.object(components, "astrbot_config", {"callback_api_base": ""}),
                self.assertRaises(ActionFailed),
            ):
                await BaseUtilsMixin._send_with_video_fallback(
                    event, MessageChain([video]), [source]
                )
            self.assertEqual(len(event.messages), 1)

    async def test_ambiguous_multi_action_chain_is_not_retried(self):
        event = FakeEvent([rejected()])
        chain = MessageChain(
            [self.source, File(name="test", file=str(self.video_path))]
        )
        with (
            patch.object(components, "astrbot_config", {"callback_api_base": ""}),
            self.assertRaises(ActionFailed),
        ):
            await BaseUtilsMixin._send_with_video_fallback(event, chain, [self.source])
        self.assertEqual(len(event.messages), 1)

    async def test_failed_retry_is_reported_without_a_third_send(self):
        event = FakeEvent([rejected(), rejected()])
        with (
            patch.object(components, "astrbot_config", {"callback_api_base": ""}),
            self.assertRaises(ActionFailed),
        ):
            await BaseUtilsMixin._send_with_video_fallback(
                event, MessageChain([self.source]), [self.source]
            )
        self.assertEqual(len(event.messages), 2)

    async def test_douyin_handler_retries_direct_and_forwarded_videos(self):
        for merged in (False, True):
            event = FakeEvent([rejected()])
            result = DouyinResult(
                title="video",
                author="author",
                author_avatar=None,
                duration=1,
                video_url="https://example.com/video.mp4",
                cover_url=None,
                image_urls=[],
                dynamic_urls=[],
                source_url="https://example.com/item",
            )
            plugin = SimpleNamespace(
                douyin_enabled=True,
                douyin_render_card=False,
                douyin_merge_send=merged,
                douyin_max_media=10,
                retry_count=0,
                max_video_size_mb=200,
                douyin_extractor=SimpleNamespace(parse=AsyncMock(return_value=result)),
                _refresh_config=lambda: None,
                _send_reaction_emoji=AsyncMock(),
                _download_douyin_video=AsyncMock(return_value=self.video_path),
                _video_component_from_path=AsyncMock(return_value=self.source),
                _prepare_component_for_merge_send=AsyncMock(side_effect=lambda c: c),
                _get_merge_sender_uin=lambda event: "123",
                _build_douyin_summary=lambda *args, **kwargs: "summary",
                cleanup_files=AsyncMock(),
            )
            with patch.object(components, "astrbot_config", {"callback_api_base": ""}):
                await DouyinMixin._process_douyin(plugin, event, result.source_url)
            self.assertEqual(len(event.messages), 2)
            if merged:
                encoded = event.messages[1]["messages"][1]["data"]["content"][0][
                    "data"
                ]["file"]
            else:
                encoded = event.messages[1][0]["data"]["file"]
            self.assertEqual(
                base64.b64decode(encoded.removeprefix("base64://")),
                self.video_path.read_bytes(),
            )
            plugin.cleanup_files.assert_awaited_once_with([self.video_path], [])

    async def test_xhs_video_fallback_preserves_non_onebot_yield(self):
        for platform, merged in (
            ("aiocqhttp", False),
            ("aiocqhttp", True),
            ("telegram", False),
            ("telegram", True),
        ):
            event = FakeEvent([rejected()] if platform == "aiocqhttp" else [], platform)
            result = XiaohongshuResult(
                title="video",
                author="author",
                text="",
                image_urls=[],
                file_ids=[],
                video_url="https://example.com/video.mp4",
                cover_url=None,
                source_url="https://example.com/item",
            )
            plugin = SimpleNamespace(
                xhs_enabled=True,
                xhs_render_card=False,
                xhs_merge_send=merged,
                xhs_auto_unmerge_threshold_mb=0,
                retry_count=0,
                max_video_size_mb=200,
                xhs_extractor=SimpleNamespace(parse=AsyncMock(return_value=result)),
                _refresh_config=lambda: None,
                _send_reaction_emoji=AsyncMock(),
                _download_xhs_video=AsyncMock(return_value=self.video_path),
                _video_component_from_path=AsyncMock(return_value=self.source),
                _prepare_component_for_merge_send=AsyncMock(side_effect=lambda c: c),
                _get_merge_sender_uin=lambda event: "123",
                _build_xhs_summary=lambda *args, **kwargs: "summary",
                cleanup_files=AsyncMock(),
            )
            with patch.object(components, "astrbot_config", {"callback_api_base": ""}):
                results = [
                    r
                    async for r in XiaohongshuMixin._process_xhs(
                        plugin, event, result.source_url
                    )
                ]
            if platform == "aiocqhttp":
                self.assertEqual(results, [])
                self.assertEqual(len(event.messages), 2)
                if merged:
                    encoded = event.messages[1]["messages"][1]["data"]["content"][0][
                        "data"
                    ]["file"]
                else:
                    encoded = event.messages[1][0]["data"]["file"]
                self.assertTrue(encoded.startswith("base64://"))
            else:
                self.assertEqual(len(results), 1)
                self.assertEqual(event.messages, [])
            plugin.cleanup_files.assert_awaited_once_with([self.video_path], [])

    async def test_extended_mixed_file_send_does_not_repeat_prior_file(self):
        file_path = Path(self.tmp.name) / "document.txt"
        file_path.write_text("test", encoding="utf-8")
        event = FakeEvent([None, rejected()])
        plugin = SimpleNamespace(
            extended_send_summary=False,
            _select_sendable_files=lambda files: files,
            _video_component_from_path=AsyncMock(return_value=self.source),
        )
        platform = SimpleNamespace(label="test")
        with (
            patch.object(components, "astrbot_config", {"callback_api_base": ""}),
            patch("core.extended_platforms.handler.asyncio.sleep", new=AsyncMock()),
            patch.object(
                File,
                "fromFileSystem",
                create=True,
                side_effect=lambda path: File(name=Path(path).name, file=path),
            ),
        ):
            await ExtendedPlatformsMixin._send_extended_result(
                plugin, event, platform, "", "", [file_path, self.video_path]
            )
        self.assertEqual(len(event.messages), 3)
        self.assertEqual(event.messages[0][0]["type"], "file")
        self.assertEqual(event.messages[1][0]["type"], "video")
        self.assertTrue(event.messages[2][0]["data"]["file"].startswith("base64://"))

    async def test_weibo_and_twitter_video_fallback(self):
        for platform, merged in (
            ("weibo", False),
            ("weibo", True),
            ("twitter", False),
            ("twitter", True),
        ):
            event = FakeEvent([rejected()])
            if platform == "weibo":
                result = WeiboResult(
                    title="video",
                    author="author",
                    text="",
                    image_urls=[],
                    video_url="https://example.com/video.mp4",
                    cover_url=None,
                    source_url="https://example.com/item",
                )
                handler = WeiboMixin._process_weibo
                settings = {
                    "weibo_enabled": True,
                    "weibo_merge_send": merged,
                    "weibo_extractor": SimpleNamespace(
                        parse=AsyncMock(return_value=result)
                    ),
                    "_download_weibo_video": AsyncMock(return_value=self.video_path),
                    "_build_weibo_summary": lambda result: "summary",
                }
            else:
                result = TwitterResult(
                    text="video",
                    author="author",
                    created_at=None,
                    image_urls=[],
                    video_urls=["https://example.com/video.mp4"],
                    source_url="https://example.com/item",
                )
                handler = TwitterMixin._process_twitter
                settings = {
                    "twitter_enabled": True,
                    "twitter_merge_send": merged,
                    "twitter_max_media": 10,
                    "twitter_extractor": SimpleNamespace(
                        parse=AsyncMock(return_value=result)
                    ),
                    "_download_twitter_video": AsyncMock(return_value=self.video_path),
                    "_build_twitter_summary": lambda result: "summary",
                }
            plugin = SimpleNamespace(
                retry_count=0,
                max_video_size_mb=200,
                _refresh_config=lambda: None,
                _send_reaction_emoji=AsyncMock(),
                _video_component_from_path=AsyncMock(return_value=self.source),
                _prepare_component_for_merge_send=AsyncMock(side_effect=lambda c: c),
                _get_merge_sender_uin=lambda event: "123",
                cleanup_files=AsyncMock(),
                **settings,
            )
            with patch.object(components, "astrbot_config", {"callback_api_base": ""}):
                await handler(plugin, event, result.source_url)
            self.assertEqual(len(event.messages), 2, (platform, merged))
            if merged:
                encoded = event.messages[1]["messages"][1]["data"]["content"][0][
                    "data"
                ]["file"]
            else:
                encoded = event.messages[1][0]["data"]["file"]
            self.assertEqual(
                base64.b64decode(encoded.removeprefix("base64://")),
                self.video_path.read_bytes(),
            )

    async def test_bilibili_multi_page_fallback_keeps_each_video(self):
        other_path = Path(self.tmp.name) / "other.mp4"
        other_path.write_bytes(b"second diagnostic video")
        event = FakeEvent([rejected()])
        info = {
            "bvid": "BV1xx411c7mD",
            "title": "video",
            "owner": {"name": "author"},
            "duration": 2,
            "stat": {},
            "pages": [{"part": "one", "duration": 1}, {"part": "two", "duration": 1}],
        }
        plugin = SimpleNamespace(
            bili_enabled=True,
            bili_render_card=False,
            bili_merge_send=True,
            enable_multi_page=True,
            multi_page_max=2,
            bili_max_duration_seconds=0,
            quality_label="720P",
            retry_count=0,
            error_notify_mode="静默",
            _refresh_config=lambda: None,
            _send_reaction_emoji=AsyncMock(),
            _load_cookies=lambda: None,
            _build_credential=lambda cookies: object(),
            _check_cookie_status=AsyncMock(
                return_value=SimpleNamespace(
                    is_login=False,
                    is_vip=False,
                    vip_type=0,
                    message="guest",
                )
            ),
            _get_video_info=AsyncMock(return_value=info),
            _download_video=AsyncMock(
                side_effect=[(self.video_path, "720P"), (other_path, "720P")]
            ),
            _assert_video_file_ready=lambda path, *_: path.stat().st_size,
            _video_component_from_path=AsyncMock(
                side_effect=lambda path: Video.fromFileSystem(str(path))
            ),
            _prepare_component_for_merge_send=AsyncMock(side_effect=lambda c: c),
            _get_merge_sender_uin=lambda event: "123",
            cleanup_files=AsyncMock(),
        )
        ref = VideoRef(
            bvid=info["bvid"],
            avid=None,
            page_index=0,
            source_url="https://example.com/item",
        )
        with (
            patch.object(components, "astrbot_config", {"callback_api_base": ""}),
            patch("core.bilibili.handler.video.Video", return_value=object()),
            patch("core.bilibili.handler.BILI_QQ_THUMB_PATH", ""),
        ):
            await BilibiliMixin._process_bili_video(plugin, event, ref)
        self.assertEqual(len(event.messages), 2)
        nodes = event.messages[1]["messages"]
        encoded = [
            node["data"]["content"][0]["data"]["file"]
            for node in nodes
            if node["data"]["content"][0]["type"] == "video"
        ]
        self.assertEqual(
            [base64.b64decode(value.removeprefix("base64://")) for value in encoded],
            [self.video_path.read_bytes(), other_path.read_bytes()],
        )


if __name__ == "__main__":
    unittest.main()
