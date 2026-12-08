"""Check concurrent command progress, failures, and history at the task boundary."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from core.common.base_mixin import BaseUtilsMixin
from core.common.commands_mixin import CommandsMixin
from core.common.image_tool_mixin import ImageToolMixin
from core.common.media_tasks import MediaTaskStore, current_task, tracked_media
from core.common.task_page import TaskPageMixin


class FileEvent:
    unified_msg_origin = "test-conversation"
    message_str = "/avif"
    message_obj = SimpleNamespace(group_id="1")

    def __init__(self, reject=False):
        error = RuntimeError("opaque adapter diagnostics") if reject else None
        self.bot = SimpleNamespace(call_action=AsyncMock(side_effect=error))
        self.send = AsyncMock(side_effect=error)

    def get_platform_name(self):
        return "aiocqhttp"

    def plain_result(self, text):
        return text


class Tool(ImageToolMixin, BaseUtilsMixin, CommandsMixin, TaskPageMixin):
    preserve_image_metadata = False
    image_tool_enabled = True
    enabled_platforms = {"B站", "小红书"}
    extended_cookies_file = ""
    allow_ai_upscale_ffmpeg_concurrent = True

    def __init__(self, root):
        self.media_tasks = MediaTaskStore(root / "history.json")
        self.input = root / "image.png"
        self.input.write_bytes(b"test input")
        self.output = root / "image.avif"
        self._extract_image_urls_for_tool = AsyncMock(return_value=["local-fixture"])
        self._download_tool_image = AsyncMock(return_value=self.input)
        self.encoder = SimpleNamespace(compress_avif=AsyncMock(side_effect=self.encode))

    async def encode(self, path, request_id):
        self.output.write_bytes(b"encoded output")
        return self.output


async def drain(results):
    return [result async for result in results]


@pytest.mark.asyncio
async def test_parallel_commands_and_file_delivery_failure(tmp_path):
    tool = Tool(tmp_path)
    held = asyncio.Event()
    release = asyncio.Event()
    first, second = FileEvent(), FileEvent(reject=True)
    reached = asyncio.Event()

    async def download(url):
        if url == "hold":
            held.set()
            await release.wait()
        return tool.input

    async def encode(path, request_id):
        reached.set()
        await asyncio.sleep(0)
        return await Tool.encode(tool, path, request_id)

    tool._download_tool_image.side_effect = download
    tool.encoder.compress_avif.side_effect = encode
    commands = [
        asyncio.create_task(drain(tool._process_tool_images(first, ["hold"], "", False)))
    ]
    try:
        await held.wait()
        commands.append(asyncio.create_task(
            drain(tool._process_tool_images(second, ["ready"], "", False))
        ))
        await reached.wait()
        active = tool.media_tasks.list()
        assert {task["stage"] for task in active} == {"download", "transcode"}
        assert len({task["id"] for task in active}) == 2
        assert all(task["stages"][task["stage"]]["completed"] == 0 for task in active)
        progress, = await drain(tool._do_query_xhs_progress(first))
        assert all(task["id"][:8] in progress for task in active)
        assert current_task() is None
    finally:
        release.set()
        await asyncio.gather(*commands)

    rows = {row["status"]: row for row in tool.media_tasks.list()}
    failed = rows["send_failed"]
    assert rows["succeeded"]["stages"]["send"]["completed"] == 1
    assert failed["outputs"] == 1 and failed["failed_stage"] == "send"
    assert failed["stages"]["transcode"]["completed"] == 1
    assert second.bot.call_action.await_args.args == ("upload_group_file",)
    assert second.send.await_count == 1
    assert tool.output.read_bytes() == b"encoded output"


@pytest.mark.asyncio
async def test_failures_are_sanitized_and_reads_do_not_write(tmp_path):
    tool = Tool(tmp_path)
    event = FileEvent()
    confidential = "deliberately private synthetic content"
    tool._download_tool_image.side_effect = TimeoutError(confidential)
    await drain(tool.cmd_image_tool_avif(event))
    download = tool.media_tasks.list()[0]
    assert (download["status"], download["failed_stage"]) == ("failed", "download")
    assert "超时" in download["stages"]["download"]["reason"]

    tool._download_tool_image.side_effect = None
    tool.encoder.compress_avif.side_effect = RuntimeError(confidential)
    await drain(tool.cmd_image_tool_avif(event))
    transcode = tool.media_tasks.list()[0]
    assert (transcode["status"], transcode["failed_stage"]) == ("failed", "transcode")
    assert transcode["outputs"] == 0
    assert "FFmpeg" in transcode["stages"]["transcode"]["reason"]
    event.bot.call_action.assert_not_awaited()

    def contents(path: Path):
        return path.read_bytes(), path.stat().st_mtime_ns

    before = contents(tool.media_tasks.path)
    for response in (await tool._list_media_tasks(), await tool._get_media_task(transcode["id"]),
                     await tool._list_media_platforms()):
        assert response.status_code == 200
        assert confidential.encode() not in response.body
        assert event.unified_msg_origin.encode() not in response.body
    missing = await tool._get_media_task("missing")
    assert missing.status_code == 404
    assert contents(tool.media_tasks.path) == before
    assert confidential.encode() not in before[0]
    assert event.unified_msg_origin.encode() not in before[0]


@pytest.mark.asyncio
async def test_framework_handoff_cancel_reload_and_retention(tmp_path):
    path = tmp_path / "history.json"
    store = MediaTaskStore(path)
    plugin = SimpleNamespace(media_tasks=store)
    event = FileEvent()

    @tracked_media("xhs")
    async def chain(plugin, event):
        task = current_task()
        task.done()
        task.outputs = 1
        task.begin("send", 1)
        task.handed_to_astrbot(1)
        yield task.id

    results = chain(plugin, event)
    task_id = await asyncio.create_task(anext(results))
    assert current_task() is None
    await results.aclose()
    assert store.get(task_id)["status"] == "cancelled"
    finished_id, = await drain(chain(plugin, event))
    assert store.get(finished_id)["status"] == "submitted"

    unfinished = store.start("bili", event.unified_msg_origin)
    unfinished.begin("download")
    unfinished.progress("download", 35)
    assert store.get(unfinished.id)["stages"]["download"]["percent"] == 35
    assert json.loads(path.read_bytes())[0]["stage"] == "resolve"

    store.closed = True
    reloaded = MediaTaskStore(path)
    assert reloaded.instance != store.instance
    row = reloaded.get(unfinished.id)
    assert row["instance"] == store.instance
    assert row["status"] == "unknown"
    assert row["ended_at"] is None
    unfinished.finish()
    assert MediaTaskStore(path).get(unfinished.id)["status"] == "unknown"

    reloaded.HISTORY_LIMIT = 2
    active = reloaded.start("weibo", event.unified_msg_origin)
    for _ in range(3):
        reloaded.start("image_tool", "").finish()
    assert len(json.loads(path.read_bytes())) == 3
    assert len(reloaded.active) == 1 and active.id in reloaded.active
    assert reloaded.get(task_id) is None
