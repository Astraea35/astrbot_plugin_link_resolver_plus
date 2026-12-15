"""Task progress shared by the chat commands and the read-only plugin page."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from inspect import isasyncgenfunction
from pathlib import Path
from uuid import uuid4

from ..extended_platforms.specs import EXTENDED_PLATFORMS
from .exceptions import SizeLimitExceeded

PLATFORMS = {
    "xhs": "小红书", "bili": "B站", "douyin": "抖音", "weibo": "微博",
    "twitter": "X", "generic": "通用解析", "image_tool": "图片工具",
    **{platform.key: platform.label for platform in EXTENDED_PLATFORMS},
}
STAGES = {
    "resolve": "解析", "download": "下载", "queue": "等待处理",
    "classify": "分类／升图", "transcode": "转码", "send": "发送",
}
REASONS = {
    "resolve": "无法解析媒体。检查链接是否完整、公开，或确认平台登录状态。",
    "download": "未能下载媒体。检查原内容是否可访问、网络和代理设置。",
    "queue": "未能进入处理队列。稍后重试。",
    "classify": "分类或升图未完成。检查升图模型、运行设备或远程算力节点。",
    "transcode": "转码未生成预期文件。检查 FFmpeg、编码器或远程算力节点。",
    "send": "适配器未确认发送成功。检查会话权限、协议端连接与文件大小。",
    "size": "媒体超过限制。选择较小的文件，或检查插件的大小与时长限制。",
    "access": "平台拒绝访问媒体。检查内容权限、登录状态或地址是否过期。",
    "timeout": "操作超时。检查网络、代理或远程服务后重试。",
}
TERMINAL = {"succeeded", "submitted", "partial", "failed", "send_failed", "cancelled", "unknown"}
_ID = re.compile(r"[a-f0-9]{32}")
_current: ContextVar[MediaTask | None] = ContextVar("link_resolver_media_task", default=None)
_logger = logging.getLogger(__name__)


def current_task() -> MediaTask | None:
    task = _current.get()
    return task if task and task.status == "running" and not task.store.closed else None


def _reason(stage: str, exc: Exception | None) -> str:
    if isinstance(exc, SizeLimitExceeded):
        return "size"
    if isinstance(exc, TimeoutError) or type(exc).__name__.endswith("Timeout"):
        return "timeout" if stage != "send" else "send"
    status = getattr(exc, "status", None) or getattr(getattr(exc, "response", None), "status_code", None)
    if status in (401, 403, 410) and stage in ("resolve", "download"):
        return "access"
    return stage


class MediaTask:
    def __init__(self, store: MediaTaskStore, platform: str, session: str):
        self.store = store
        self.id = uuid4().hex
        self.platform = platform
        self.session = session
        self.started_at = time.time()
        self._start = self._stage_start = time.monotonic()
        self.stages: dict[str, dict] = {}
        self.stage = ""
        self.status = "running"
        self.outputs = 0
        self.begin("resolve")

    def _stop_clock(self) -> None:
        self.stages[self.stage]["elapsed"] += time.monotonic() - self._stage_start

    def begin(self, stage: str, total: int | None = None) -> None:
        if self.stage != stage:
            if self.stage:
                self._stop_clock()
            self.stage = stage
            self._stage_start = time.monotonic()
            self.stages.setdefault(stage, {
                "started_at": time.time(), "elapsed": 0.0, "completed": 0,
                "total": None, "failed": 0, "submitted": 0, "reason": None, "percent": None,
            })
        self.stages[stage]["percent"] = None
        if total is not None:
            self.stages[stage]["total"] = total

    def done(self, count: int = 1) -> None:
        stage = self.stages[self.stage]
        stage["completed"] += count
        stage["percent"] = None

    def fail(self, exc: Exception | None = None, *, reason: str | None = None) -> None:
        stage = self.stages[self.stage]
        stage["failed"] += 1
        stage["reason"] = reason if reason in REASONS else _reason(self.stage, exc)
        stage["percent"] = None

    def handed_to_astrbot(self, count: int) -> None:
        self.stages["send"]["submitted"] += count

    def progress(self, stage: str, value: float) -> None:
        if self.status == "running" and not self.store.closed and self.stage == stage:
            self.stages[stage]["percent"] = round(min(100.0, max(0.0, value)), 1)

    def snapshot(self) -> dict:
        now = time.monotonic()
        stages = {}
        for name, data in self.stages.items():
            row = data.copy()
            if self.status == "running" and name == self.stage:
                row["elapsed"] += now - self._stage_start
                row["result"] = "running"
            elif row["failed"]:
                row["result"] = "partial" if row["completed"] or row["submitted"] else "failed"
            elif row["submitted"]:
                row["result"] = "submitted"
            else:
                row["result"] = "succeeded" if row["completed"] else "skipped"
            trouble = row["reason"]
            row["reason"] = REASONS.get(trouble)
            row["elapsed"] = round(row["elapsed"], 2)
            stages[name] = row
        failed_stage = next((key for key in reversed(STAGES) if stages.get(key, {}).get("failed")), None)
        return {
            "id": self.id, "instance": self.store.instance, "platform": self.platform,
            "started_at": self.started_at, "ended_at": getattr(self, "ended_at", None),
            "elapsed": round(getattr(self, "_elapsed", now - self._start), 2),
            "stage": self.stage, "status": self.status, "outputs": self.outputs,
            "failed_stage": failed_stage, "stages": stages,
        }

    def finish(self, *, cancelled: bool = False, exc: Exception | None = None) -> None:
        if self.store.closed or self.status != "running":
            return
        send = self.stages.get("send", {})
        if exc is not None and not self.stages[self.stage]["failed"]:
            self.fail(exc)
        sent = send.get("completed") or send.get("submitted")
        if not cancelled and not sent and not any(s["failed"] for s in self.stages.values()):
            self.fail()
        failed = any(stage["failed"] for stage in self.stages.values())
        if cancelled:
            self.status = "cancelled"
        elif send.get("failed") and self.outputs:
            self.status = "send_failed"
        elif sent:
            self.status = "partial" if failed else ("submitted" if send.get("submitted") else "succeeded")
        else:
            self.status = "failed"
        self._stop_clock()
        self.ended_at = time.time()
        self._elapsed = time.monotonic() - self._start
        self.store.finished(self)


def _history_row(row: dict) -> dict:
    """Project disk history onto the same allowlist as live records."""
    def number(value, default=0):
        return value if type(value) in (int, float) and 0 <= value < 1e12 else default

    task_id, instance, platform = row["id"], row["instance"], row["platform"]
    if not _ID.fullmatch(task_id) or not _ID.fullmatch(instance) or platform not in PLATFORMS:
        raise ValueError("invalid task identity")
    status = row["status"]
    stage = row["stage"]
    if stage not in STAGES or status not in TERMINAL | {"running"}:
        raise ValueError("invalid task state")
    stages = {}
    for key, item in row["stages"].items():
        if key not in STAGES:
            continue
        result = item.get("result")
        reason = item.get("reason")
        stages[key] = {
            "started_at": number(item.get("started_at")),
            "elapsed": number(item.get("elapsed")),
            "completed": number(item.get("completed")),
            "total": number(item.get("total"), None),
            "failed": number(item.get("failed")),
            "submitted": number(item.get("submitted")),
            "percent": number(item.get("percent"), None),
            "reason": reason if reason in REASONS.values() else None,
            "result": result if result in ("succeeded", "submitted", "partial", "failed", "skipped") else "unknown",
        }
    failed_stage = row.get("failed_stage")
    return {
        "id": task_id, "instance": instance, "platform": platform,
        "started_at": number(row["started_at"]), "ended_at": number(row.get("ended_at"), None),
        "elapsed": number(row.get("elapsed")), "stage": stage, "outputs": number(row.get("outputs")),
        "status": "unknown" if status == "running" else status,
        "failed_stage": failed_stage if failed_stage in STAGES else None, "stages": stages,
    }


class MediaTaskStore:
    HISTORY_LIMIT = 100

    def __init__(self, path: Path):
        self.path = path
        self.instance = uuid4().hex
        self.closed = False
        self.active: dict[str, MediaTask] = {}
        self.starts: dict[str, dict] = {}
        self.history: dict[str, dict] = {}
        try:
            rows = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError):
            _logger.warning("Could not read media task history")
            return
        if isinstance(rows, list):
            for row in rows:
                try:
                    clean = _history_row(row)
                except (AttributeError, KeyError, TypeError, ValueError):
                    continue
                self.history[clean["id"]] = clean
        self._prune()
        self._save()

    def _prune(self) -> None:
        newest = sorted(
            self.history.values(), key=lambda row: row["ended_at"] or row["started_at"], reverse=True
        )
        self.history = {row["id"]: row for row in newest[:self.HISTORY_LIMIT]}

    def _save(self) -> None:
        temporary = self.path.with_name(f".{self.path.name}.{self.instance}.tmp")
        try:
            temporary.write_text(
                json.dumps([*self.starts.values(), *self.history.values()], ensure_ascii=False),
                encoding="utf-8",
            )
            temporary.replace(self.path)
        except OSError:
            _logger.warning("Could not persist media task history")
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass

    def start(self, platform: str, session: str) -> MediaTask:
        task = MediaTask(self, platform, session)
        self.active[task.id] = task
        self.starts[task.id] = task.snapshot()
        self._save()
        return task

    def finished(self, task: MediaTask) -> None:
        self.active.pop(task.id)
        self.starts.pop(task.id)
        self.history[task.id] = task.snapshot()
        self._prune()
        self._save()

    def list(self, *, session: str | None = None) -> list[dict]:
        active = [
            task.snapshot() for task in reversed(self.active.values())
            if session is None or task.session == session
        ]
        return [*active, *self.history.values()] if session is None else active

    def get(self, task_id: str) -> dict | None:
        task = self.active.get(task_id)
        return task.snapshot() if task else self.history.get(task_id)


@contextmanager
def bind_task(task: MediaTask | None):
    token = _current.set(task)
    try:
        yield
    finally:
        _current.reset(token)


@contextmanager
def record_media(plugin, event, platform: str):
    store = getattr(plugin, "media_tasks", None)
    task = None
    if store is not None and not store.closed:
        task = store.start(platform, getattr(event, "unified_msg_origin", ""))
    try:
        yield task
    except (asyncio.CancelledError, GeneratorExit):
        if task:
            task.finish(cancelled=True)
        raise
    except Exception as exc:
        if task:
            task.finish(exc=exc)
        raise
    finally:
        if task:
            task.finish()


def tracked_media(platform: str):
    def decorate(handler):
        if isasyncgenfunction(handler):
            @wraps(handler)
            async def iterate(plugin, event, *args, **kwargs):
                with record_media(plugin, event, platform) as task:
                    results = handler(plugin, event, *args, **kwargs)
                    try:
                        while True:
                            with bind_task(task):
                                result = await anext(results)
                            yield result
                    except StopAsyncIteration:
                        pass
                    finally:
                        # The framework may advance an async generator in different asyncio tasks.
                        with bind_task(task):
                            await results.aclose()
            return iterate

        @wraps(handler)
        async def run(plugin, event, *args, **kwargs):
            with record_media(plugin, event, platform) as task, bind_task(task):
                return await handler(plugin, event, *args, **kwargs)
        return run
    return decorate


@contextmanager
def media_step(stage: str, total: int | None = None):
    task = current_task()
    if task:
        task.begin(stage, total)
    try:
        yield task
    except Exception as exc:
        if task:
            task.fail(exc)
        raise


async def deliver_media(operation, count: int = 1):
    with media_step("send") as task:
        result = await operation
        if task:
            if result is False:
                task.fail()
            else:
                task.done(count)
        return result
