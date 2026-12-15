"""Dashboard API for sanitized task and platform snapshots."""

import time

from .media_tasks import PLATFORMS
from .paths import PLUGIN_NAME


class TaskPageMixin:
    def _register_task_page_api(self):
        register = getattr(getattr(self, "context", None), "register_web_api", None)
        if register is None:
            return
        try:
            from astrbot.api import web  # noqa: F401
        except ImportError:
            return  # Chat commands and task history also work on older AstrBot versions.
        for endpoint, handler in (
            ("media-tasks", self._list_media_tasks),
            ("media-tasks/<task_id>", self._get_media_task),
            ("media-platforms", self._list_media_platforms),
        ):
            register(f"/{PLUGIN_NAME}/{endpoint}", handler, ["GET"], "媒体处理任务")

    async def _list_media_tasks(self):
        from astrbot.api.web import json_response

        return json_response({
            "tasks": [
                {key: value for key, value in row.items() if key not in ("stages", "instance")}
                | {
                    "stages": list(row["stages"]),
                    "phase": row["stages"].get(row["stage"]),
                }
                for row in self.media_tasks.list()
            ],
            "active": len(self.media_tasks.active),
        })

    async def _get_media_task(self, task_id: str):
        from astrbot.api.web import error_response, json_response

        task = self.media_tasks.get(task_id)
        return json_response(task) if task else error_response("任务不存在或已清理", status_code=404)

    def _observe_bili_login(self, status: str, source: str):
        self._bili_login_observation = (status, source, time.time())

    def _platform_status(self):
        observed_at = time.time()
        statuses = []
        for key, label in PLATFORMS.items():
            enabled = self.image_tool_enabled if key == "image_tool" else label in self.enabled_platforms
            status, source, updated_at = "unknown", "插件配置 · 未检测登录", observed_at
            if key == "bili":
                status, source, updated_at = getattr(
                    self, "_bili_login_observation",
                    ("unknown", "等待 B站 下载或扫码结果", observed_at),
                )
            elif key == "weibo" and getattr(self, "weibo_cookie_enabled", False):
                source = "插件配置 · 已填写微博凭证，未验证登录"
            elif key == "xhs":
                session = getattr(self, "_xhs_session", None)
                if session and not session.expired:
                    status, source, updated_at = "logged_in", "小红书扫码确认", session.confirmed
                elif session:
                    source = "小红书扫码记录已过期"
                    if self._get_config_value("xhs_settings.cookies", ""):
                        source += "，已回退至手动凭证（未验证）"
                    else:
                        status = "needs_login"
                elif getattr(self, "xhs_cookie_enabled", False):
                    source = "插件配置 · 已填写小红书凭证，未验证登录"
            elif key == "generic":
                if getattr(self, "generic_cookies", ""):
                    source = "插件配置 · 已填写通用站点凭证，未验证登录"
            elif key == "image_tool":
                status, source = "not_applicable", "插件配置 · 本地图片工具"
            elif key not in ("xhs", "douyin", "weibo", "twitter") and self.extended_cookies_file:
                source = "插件配置 · 已设置共用凭证文件，未验证此平台登录"
            statuses.append({
                "key": key, "label": label, "enabled": enabled, "status": status,
                "source": source, "updated_at": updated_at,
            })
        return statuses

    async def _list_media_platforms(self):
        from astrbot.api.web import json_response

        return json_response({"platforms": self._platform_status()})
