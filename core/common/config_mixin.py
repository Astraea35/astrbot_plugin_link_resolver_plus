# core/common/config_mixin.py
import os
import re
import shutil
from pathlib import Path
from astrbot.api import logger
from .card_renderer import find_default_font, find_emoji_font
from .font_manager import (
    get_managed_font_paths,
    get_user_font_paths,
    set_managed_fonts_enabled,
    set_user_font_paths,
)
from .paths import (
    get_bili_cookies_file,
    get_default_animejanai_models_path,
    get_default_hat_models_path,
    get_default_span_bin_path,
    get_default_span_models_path,
    get_default_upscayl_bin_path,
    get_default_upscayl_models_path,
    get_plugin_data_animejanai_models_path,
    get_persistent_animejanai_models_path,
    get_persistent_span_bin_path,
    get_persistent_span_models_path,
    get_persistent_upscayl_bin_path,
    get_persistent_upscayl_models_path,
)
from ..xiaohongshu.render import XiaohongshuCardRenderer
from ..extended_platforms import EXTENDED_PLATFORM_LABELS

SUMMARY_MODE_TEXT = "文字摘要"
SUMMARY_MODE_CARD = "渲染卡片"
DEFAULT_UPSCAYL_BIN_PATH = "%ProgramFiles%/Upscayl/resources/bin/upscayl-bin.exe"
DEFAULT_UPSCAYL_MODELS_PATH = "%ProgramFiles%/Upscayl/resources/models"

GENERAL_SETTING_SECTIONS = {
    "upscayl_bin_path": "ai_upscale",
    "upscayl_models_path": "ai_upscale",
    "upscayl_double_pass": "ai_upscale",
    "upscayl_scale": "ai_upscale",
    "low_quality_threshold": "ai_upscale",
    "upscayl_enable_taa": "ai_upscale",
    "span_bin_path": "ai_upscale",
    "span_models_path": "ai_upscale",
    "auto_upscale_max_long_edge": "ai_upscale",
    "animejanai_auto_min_long_edge": "ai_upscale",
    "animejanai_auto_max_passes": "ai_upscale",
    "animejanai_bin_path": "ai_upscale",
    "animejanai_models_path": "ai_upscale",
    "animejanai_command_template": "ai_upscale",
    "hat_bin_path": "ai_upscale",
    "hat_models_path": "ai_upscale",
    "hat_command_template": "ai_upscale",
    "hybrid_classifier_enabled": "image_classifier",
    "classifier_provider": "image_classifier",
    "classifier_models_path": "image_classifier",
    "classifier_auto_download": "image_classifier",
    "classifier_release_base_url": "image_classifier",
    "classifier_idle_unload_seconds": "image_classifier",
    "retry_count": "message_behavior",
    "reaction_emoji_enabled": "message_behavior",
    "reaction_emoji_list": "message_behavior",
    "reaction_emoji_strategy": "message_behavior",
    "auto_install_fonts": "font_rendering",
    "custom_font_path": "font_rendering",
    "custom_emoji_font_path": "font_rendering",
    "max_video_size_mb": "media_delivery",
    "napcat_media_share_path": "media_delivery",
    "napcat_media_container_path": "media_delivery",
    "merge_send_as_sender": "media_delivery",
    "error_notify_mode": "runtime_behavior",
    "progress_report_interval": "runtime_behavior",
    "enable_ffmpeg_compress": "runtime_behavior",
    "image_compress_format": "runtime_behavior",
    "jxl_distance": "runtime_behavior",
    "preserve_image_metadata": "runtime_behavior",
    "ffmpeg_bin_path": "runtime_behavior",
    "debounce_seconds": "runtime_behavior",
    "allow_ai_upscale_ffmpeg_concurrent": "concurrency",
    "ai_upscale_max_concurrent": "concurrency",
    "ffmpeg_max_concurrent": "concurrency",
    "remote_worker_enabled": "remote_worker",
    "remote_worker_url": "remote_worker",
    "remote_worker_token": "remote_worker",
    "remote_worker_timeout": "remote_worker",
    "remote_worker_fallback_policy": "remote_worker",
}


class ConfigMixin:
    """配置读取与设置管理 Mixin"""

    def _get_config_value(self, key: str, default):
        keys = key.split(".")
        val = getattr(self, "config", {})
        for k in keys:
            if isinstance(val, dict):
                val = val.get(k)
            else:
                return default
            if val is None:
                return default
        return val

    def _get_general_config_value(self, key: str, default):
        general_settings = self._get_config_value("general_settings", {})
        if not isinstance(general_settings, dict):
            return default

        section = GENERAL_SETTING_SECTIONS.get(key)
        if section:
            section_settings = general_settings.get(section)
            if isinstance(section_settings, dict):
                value = section_settings.get(key)
                if value is not None:
                    return value

        legacy_value = general_settings.get(key)
        return default if legacy_value is None else legacy_value

    def _read_summary_mode(self, key: str) -> str:
        mode = str(self._get_config_value(key, SUMMARY_MODE_TEXT)).strip()
        if mode not in (SUMMARY_MODE_TEXT, SUMMARY_MODE_CARD):
            return SUMMARY_MODE_TEXT
        return mode

    def _configure_managed_fonts(self) -> None:
        """根据配置决定是否启用用户字体和自动安装插件字体。"""
        custom_primary_font = str(
            self._get_general_config_value("custom_font_path", "")
        ).strip()
        custom_emoji_font = str(
            self._get_general_config_value("custom_emoji_font_path", "")
        ).strip()
        self.custom_primary_font_path = custom_primary_font or None
        self.custom_emoji_font_path = custom_emoji_font or None
        set_user_font_paths(custom_primary_font, custom_emoji_font)

        self.font_auto_install_enabled = bool(
            self._get_general_config_value("auto_install_fonts", False)
        )
        set_managed_fonts_enabled(self.font_auto_install_enabled)
        if not self.font_auto_install_enabled:
            self.managed_primary_font_ready = False
            self.managed_emoji_font_ready = False

    def _refresh_xhs_login(self) -> None:
        session = getattr(self, "_xhs_session", None)
        manual = str(self._get_config_value("xhs_settings.cookies", "") or "")
        self.xhs_extractor.set_cookie(session.cookies if session and not session.expired else manual)
        self.xhs_cookie_enabled = self.xhs_extractor.has_user_cookie()

    def _refresh_config(self) -> None:
        self.download_proxy = str(self._get_config_value("download_proxy", "") or "").strip()
        self._configure_managed_fonts()
        user_font_paths = get_user_font_paths()
        managed_font_paths = get_managed_font_paths()
        self.managed_primary_font_ready = managed_font_paths.primary is not None
        self.managed_emoji_font_ready = managed_font_paths.emoji is not None
        self.default_primary_font = find_default_font()
        self.default_emoji_font = find_emoji_font()
        self.user_primary_font_ready = bool(
            user_font_paths.primary
            and self.default_primary_font == user_font_paths.primary
        )
        self.user_emoji_font_ready = bool(
            user_font_paths.emoji and self.default_emoji_font == user_font_paths.emoji
        )

        # 平台启用列表
        enable_platforms = self._get_config_value(
            "enable_platforms", ["B站", "抖音", "小红书", "微博", "X"]
        )
        if not isinstance(enable_platforms, list):
            enable_platforms = ["B站", "抖音", "小红书", "微博", "X"]
        self.bili_enabled = "B站" in enable_platforms
        self.douyin_enabled = "抖音" in enable_platforms
        self.xhs_enabled = "小红书" in enable_platforms
        self.weibo_enabled = "微博" in enable_platforms
        self.twitter_enabled = "X" in enable_platforms

        if self._get_config_value('enable_platforms', None) is None:
            enable_platforms.extend(EXTENDED_PLATFORM_LABELS)
        self.enabled_platforms = {str(item).strip() for item in enable_platforms}

        # B站配置
        self.quality_label = str(
            self._get_config_value("bili_settings.video_quality", "1080P高帧率")
        )
        self.codecs_label = str(
            self._get_config_value("bili_settings.video_codecs", "AVC")
        )
        self.allow_hdr = bool(self._get_config_value("bili_settings.allow_hdr", False))
        self.allow_dolby = bool(
            self._get_config_value("bili_settings.allow_dolby", False)
        )
        self.bili_merge_send = bool(
            self._get_config_value("bili_settings.merge_send", False)
        )
        self.bili_summary_mode = self._read_summary_mode("bili_settings.summary_mode")
        self.bili_render_card = self.bili_summary_mode == SUMMARY_MODE_CARD
        self.enable_multi_page = bool(
            self._get_config_value("bili_settings.enable_multi_page", True)
        )
        self.multi_page_max = max(
            1, int(self._get_config_value("bili_settings.multi_page_max", 3))
        )
        self.bili_max_duration_seconds = max(
            0, int(self._get_config_value("bili_settings.max_duration_seconds", 300))
        )
        self.allow_quality_fallback = bool(
            self._get_config_value("bili_settings.allow_quality_fallback", True)
        )
        self.bili_enable_auto_download = bool(
            self._get_config_value("bili_settings.enable_auto_download", True)
        )

        # 读取 B站 Cookie 写入文件
        bili_cookies_str = str(
            self._get_config_value("bili_settings.cookies", "")
        ).strip()
        if bili_cookies_str:
            try:
                cookies_file = get_bili_cookies_file()
                cookies_file.parent.mkdir(parents=True, exist_ok=True)
                if "\n" not in bili_cookies_str and ".bilibili.com" in bili_cookies_str:
                    bili_cookies_str = re.sub(
                        r"\s+(\.(?:www\.)?bilibili\.com\s)",
                        r"\n\1",
                        bili_cookies_str,
                    )
                    bili_cookies_str = bili_cookies_str.replace("# ", "\n# ").strip()
                cookies_file.write_text(bili_cookies_str, encoding="utf-8")
                logger.info("🍪 B站 Cookie 已从配置写入文件")
            except Exception as exc:
                logger.warning("⚠️ 写入 B站 Cookie 文件失败: %s", str(exc))

        # 抖音配置
        self.douyin_max_media = max(
            1, int(self._get_config_value("douyin_settings.max_media", 99))
        )
        self.douyin_merge_send = bool(
            self._get_config_value("douyin_settings.merge_send", False)
        )
        self.douyin_summary_mode = self._read_summary_mode(
            "douyin_settings.summary_mode"
        )
        self.douyin_render_card = self.douyin_summary_mode == SUMMARY_MODE_CARD
        self.douyin_enable_ai_upscale = bool(
            self._get_config_value(
                "douyin_settings.enable_ai_upscale",
                self._get_config_value("general_settings.enable_ai_upscale", True),
            )
        )
        self.douyin_upscayl_model_name = str(self._get_config_value("douyin_settings.upscayl_model_name", "自动 (CV特征识别)")).strip()

        # 微博配置
        self.weibo_max_media = max(
            1, int(self._get_config_value("weibo_settings.max_media", 99))
        )
        self.weibo_merge_send = bool(
            self._get_config_value("weibo_settings.merge_send", False)
        )
        self.weibo_download_original = bool(
            self._get_config_value("weibo_settings.download_original", True)
        )
        weibo_cookies_str = str(
            self._get_config_value("weibo_settings.cookies", "")
        ).strip()
        if hasattr(self, "weibo_extractor"):
            self.weibo_extractor.set_cookie(weibo_cookies_str)
            self.weibo_extractor.download_original = self.weibo_download_original
            self.weibo_cookie_enabled = self.weibo_extractor.has_user_cookie()
        self.weibo_enable_ai_upscale = bool(
            self._get_config_value(
                "weibo_settings.enable_ai_upscale",
                self._get_config_value("general_settings.enable_ai_upscale", True),
            )
        )
        self.weibo_upscayl_model_name = str(self._get_config_value("weibo_settings.upscayl_model_name", "自动 (CV特征识别)")).strip()

        # X 配置
        self.twitter_max_media = max(
            1, int(self._get_config_value("twitter_settings.max_media", 99))
        )
        self.twitter_merge_send = bool(
            self._get_config_value("twitter_settings.merge_send", False)
        )
        self.twitter_enable_ai_upscale = bool(
            self._get_config_value(
                "twitter_settings.enable_ai_upscale",
                self._get_config_value("general_settings.enable_ai_upscale", True),
            )
        )
        self.twitter_upscayl_model_name = str(self._get_config_value("twitter_settings.upscayl_model_name", "自动 (CV特征识别)")).strip()

        # 小红书配置
        self.xhs_max_media = max(
            1, int(self._get_config_value("xhs_settings.max_media", 99))
        )
        self.xhs_merge_send = bool(
            self._get_config_value("xhs_settings.merge_send", False)
        )
        self.xhs_summary_mode = self._read_summary_mode("xhs_settings.summary_mode")
        self.xhs_render_card = self.xhs_summary_mode == SUMMARY_MODE_CARD
        self.xhs_download_original = bool(
            self._get_config_value("xhs_settings.download_original", True)
        )
        self.xhs_prefer_ci_png = bool(
            self._get_config_value("xhs_settings.prefer_ci_png", True)
        )
        self.xhs_auto_unmerge_threshold_mb = int(
            self._get_config_value("xhs_settings.auto_unmerge_threshold_mb", 50)
        )
        self.xhs_qq_image_size_limit_mb = max(
            0, int(self._get_config_value("xhs_settings.qq_image_size_limit_mb", 30))
        )
        self.xhs_concurrent_download = bool(
            self._get_config_value("xhs_settings.concurrent_download", True)
        )
        self.xhs_image_merge_send = bool(self._get_config_value("xhs_settings.image_merge_send", False))
        if hasattr(self, "xhs_extractor"):
            self._refresh_xhs_login()
        self.xhs_enable_live_photo_video = bool(self._get_config_value("xhs_settings.enable_live_photo_video", True))
        self.xhs_remove_watermark = bool(self._get_config_value("xhs_settings.remove_watermark", True))
        self.xhs_enable_ai_upscale = bool(
            self._get_config_value(
                "xhs_settings.enable_ai_upscale",
                self._get_config_value("general_settings.enable_ai_upscale", True),
            )
        )
        self.xhs_upscayl_model_name = str(self._get_config_value("xhs_settings.upscayl_model_name", "自动 (CV特征识别)")).strip()
        self.upscayl_model_name = self.xhs_upscayl_model_name
        self.upscayl_double_pass = bool(
            self._get_general_config_value("upscayl_double_pass",
                self._get_config_value("xhs_settings.upscayl_double_pass", True),
            )
        )
        self.image_tool_enabled = bool(self._get_config_value("image_tool_settings.enabled", True))
        self.image_tool_model_name = str(
            self._get_config_value("image_tool_settings.model_name", self.upscayl_model_name)
        ).strip()
        self.image_tool_upscayl_double_pass = bool(
            self._get_config_value("image_tool_settings.upscayl_double_pass", True)
        )
        self.image_tool_upscayl_enable_taa = bool(
            self._get_config_value("image_tool_settings.upscayl_enable_taa", True)
        )
        self.image_tool_upscayl_scale = min(
            4, max(1, int(self._get_config_value("image_tool_settings.upscayl_scale", 2)))
        )
        self.image_tool_upscayl_max_resolution = max(
            0, int(self._get_config_value("image_tool_settings.upscayl_max_resolution", 3840))
        )
        
        # Upscayl 资源路径统一由通用设置管理；无有效设置时回退到插件 resources 目录。
        user_bin = str(
            self._get_general_config_value("upscayl_bin_path", DEFAULT_UPSCAYL_BIN_PATH
            )
        ).strip().strip('"').strip("'")
        user_models = str(
            self._get_general_config_value("upscayl_models_path", DEFAULT_UPSCAYL_MODELS_PATH
            )
        ).strip().strip('"').strip("'")
        user_bin = os.path.expandvars(user_bin)
        user_models = os.path.expandvars(user_models)
        user_span_bin = str(self._get_general_config_value("span_bin_path", "")).strip().strip('"').strip("'")
        user_span_models = str(self._get_general_config_value("span_models_path", "")).strip().strip('"').strip("'")
        user_animejanai_bin = str(self._get_general_config_value("animejanai_bin_path", "")).strip().strip('"').strip("'")
        user_animejanai_models = str(self._get_general_config_value("animejanai_models_path", "")).strip().strip('"').strip("'")
        user_hat_bin = str(self._get_general_config_value("hat_bin_path", "")).strip().strip('"').strip("'")
        user_hat_models = str(self._get_general_config_value("hat_models_path", "")).strip().strip('"').strip("'")
        self.low_quality_threshold = max(
            100,
            int(
                self._get_general_config_value("low_quality_threshold",
                    self._get_config_value("xhs_settings.low_quality_threshold", 2160),
                )
            ),
        )
        self.upscayl_enable_taa = bool(
            self._get_general_config_value("upscayl_enable_taa",
                self._get_config_value("xhs_settings.upscayl_enable_taa", True),
            )
        )
        self.upscayl_scale = min(
            4,
            max(
                1,
                int(
                    self._get_general_config_value("upscayl_scale",
                        self._get_config_value("xhs_settings.upscayl_scale", 2),
                    )
                ),
            ),
        )
        self.auto_upscale_max_long_edge = max(
            512, min(16384, int(self._get_general_config_value("auto_upscale_max_long_edge", 3840)))
        )
        self.animejanai_auto_min_long_edge = max(
            512,
            min(16384, int(self._get_general_config_value("animejanai_auto_min_long_edge", 3840))),
        )
        self.animejanai_auto_max_passes = max(
            1,
            min(6, int(self._get_general_config_value("animejanai_auto_max_passes", 6))),
        )
        self.animejanai_command_template = str(
            self._get_general_config_value("animejanai_command_template", "")
        ).strip()
        self.hat_command_template = str(
            self._get_general_config_value("hat_command_template", "")
        ).strip()
        self.hybrid_classifier_enabled = bool(
            self._get_general_config_value("hybrid_classifier_enabled", True)
        )
        self.classifier_provider = str(
            self._get_general_config_value("classifier_provider", "DirectML")
        ).strip()
        self.classifier_models_path = str(
            self._get_general_config_value("classifier_models_path", "")
        ).strip().strip('"').strip("'")
        self.classifier_auto_download = bool(
            self._get_general_config_value("classifier_auto_download", True)
        )
        self.classifier_release_base_url = str(
            self._get_general_config_value("classifier_release_base_url", "")
        ).strip()
        self.classifier_idle_unload_seconds = max(
            0,
            min(
                600,
                int(self._get_general_config_value("classifier_idle_unload_seconds", 30)),
            ),
        )
        self.classifier_clip_min_probability = 0.60
        self.classifier_clip_min_margin = 0.10
        self.classifier_clip_logit_scale = 100.0

        builtin_bin = get_default_upscayl_bin_path()
        builtin_models = get_default_upscayl_models_path()
        builtin_span_bin = get_default_span_bin_path()
        builtin_span_models = get_default_span_models_path()
        builtin_animejanai_models = get_default_animejanai_models_path()
        persistent_upscayl_bin = get_persistent_upscayl_bin_path()
        persistent_upscayl_models = get_persistent_upscayl_models_path()
        persistent_span_bin = get_persistent_span_bin_path()
        persistent_span_models = get_persistent_span_models_path()
        persistent_animejanai_models = get_persistent_animejanai_models_path()
        legacy_animejanai_models = get_plugin_data_animejanai_models_path()
        builtin_hat_models = get_default_hat_models_path()

        if not persistent_upscayl_bin.is_file() and builtin_bin.is_file():
            try:
                shutil.copytree(builtin_bin.parent, persistent_upscayl_bin.parent, dirs_exist_ok=True)
                logger.info("📦 已迁移 Upscayl 运行器到实例目录: %s", persistent_upscayl_bin.parent)
            except OSError as exc:
                logger.warning("⚠️ Upscayl 运行器迁移失败: %s", exc)
        if not any(persistent_upscayl_models.glob("*.param")) and builtin_models.is_dir():
            try:
                shutil.copytree(builtin_models, persistent_upscayl_models, dirs_exist_ok=True)
                logger.info("📦 已迁移 Upscayl 模型到实例目录: %s", persistent_upscayl_models)
            except OSError as exc:
                logger.warning("⚠️ Upscayl 模型迁移失败: %s", exc)
        if not persistent_span_bin.is_file() and builtin_span_bin.is_file():
            try:
                shutil.copytree(builtin_span_bin.parent, persistent_span_bin.parent, dirs_exist_ok=True)
                logger.info("📦 已迁移 SPAN 运行器到实例目录: %s", persistent_span_bin.parent)
            except OSError as exc:
                logger.warning("⚠️ SPAN 运行器迁移失败: %s", exc)
        if not any(persistent_span_models.glob("*.param")) and builtin_span_models.is_dir():
            try:
                shutil.copytree(builtin_span_models, persistent_span_models, dirs_exist_ok=True)
                logger.info("📦 已迁移 SPAN 模型到实例目录: %s", persistent_span_models)
            except OSError as exc:
                logger.warning("⚠️ SPAN 模型迁移失败: %s", exc)

        if user_bin and Path(user_bin).is_file():
            self.upscayl_bin_path = user_bin
        elif persistent_upscayl_bin.is_file():
            self.upscayl_bin_path = str(persistent_upscayl_bin.resolve())
        elif builtin_bin.is_file():
            self.upscayl_bin_path = str(builtin_bin.resolve())
        else:
            self.upscayl_bin_path = user_bin or DEFAULT_UPSCAYL_BIN_PATH

        if user_models and Path(user_models).is_dir():
            self.upscayl_models_path = user_models
        elif any(persistent_upscayl_models.glob("*.param")):
            self.upscayl_models_path = str(persistent_upscayl_models.resolve())
        elif builtin_models.is_dir():
            self.upscayl_models_path = str(builtin_models.resolve())
        else:
            self.upscayl_models_path = user_models or DEFAULT_UPSCAYL_MODELS_PATH

        self.span_bin_path = str(
            Path(user_span_bin).resolve()
            if user_span_bin and Path(user_span_bin).is_file()
            else persistent_span_bin.resolve()
            if persistent_span_bin.is_file()
            else builtin_span_bin.resolve() if builtin_span_bin.is_file() else user_span_bin
        )
        self.span_models_path = str(
            Path(user_span_models).resolve()
            if user_span_models and Path(user_span_models).is_dir()
            else persistent_span_models.resolve()
            if any(persistent_span_models.glob("*.param"))
            else builtin_span_models.resolve() if builtin_span_models.is_dir() else user_span_models
        )
        self.animejanai_bin_path = user_animejanai_bin
        if not any(persistent_animejanai_models.glob("*.onnx")):
            for source_dir in (legacy_animejanai_models, builtin_animejanai_models):
                if not source_dir.is_dir():
                    continue
                for source_model in source_dir.glob("*.onnx"):
                    destination_model = persistent_animejanai_models / source_model.name
                    try:
                        shutil.copy2(source_model, destination_model)
                        logger.info("📦 已迁移 AnimeJaNai 模型到实例目录: %s", destination_model)
                    except OSError as exc:
                        logger.warning("⚠️ AnimeJaNai 模型迁移失败 %s: %s", source_model.name, exc)
                if any(persistent_animejanai_models.glob("*.onnx")):
                    break
        self.animejanai_models_path = str(
            Path(user_animejanai_models).resolve()
            if user_animejanai_models and Path(user_animejanai_models).is_dir()
            else persistent_animejanai_models.resolve()
        )
        self.hat_bin_path = user_hat_bin
        self.hat_models_path = str(
            Path(user_hat_models).resolve()
            if user_hat_models and Path(user_hat_models).is_dir()
            else builtin_hat_models.resolve() if builtin_hat_models.is_dir() else user_hat_models
        )

        # 通用设置
        self.enable_global_ffmpeg_compress = bool(self._get_general_config_value("enable_ffmpeg_compress", True))
        image_compress_format = str(
            self._get_general_config_value("image_compress_format", "AVIF（高压缩度）")
        ).strip()
        self.image_compress_format = (
            "JXL" if image_compress_format.upper().startswith("JXL") else "AVIF"
        )
        self.jxl_distance = str(
            self._get_general_config_value("jxl_distance", "1.0")
        ).strip()
        self.preserve_image_metadata = bool(
            self._get_general_config_value("preserve_image_metadata", True)
        )
        self.ffmpeg_bin_path = str(self._get_general_config_value("ffmpeg_bin_path", "ffmpeg")).strip()
        # 全局并发设置：AI 升图与 FFmpeg 是否可同时运行、各自并行任务数
        self.allow_ai_upscale_ffmpeg_concurrent = bool(
            self._get_general_config_value("allow_ai_upscale_ffmpeg_concurrent", False)
        )
        self.ai_upscale_max_concurrent = max(
            1, int(self._get_general_config_value("ai_upscale_max_concurrent", 1))
        )
        self.ffmpeg_max_concurrent = max(
            1, int(self._get_general_config_value("ffmpeg_max_concurrent", 1))
        )

        # 远程算力节点 (Remote Worker) 配置
        self.remote_worker_enabled = bool(
            self._get_general_config_value("remote_worker_enabled", False)
        )
        self.remote_worker_url = str(
            self._get_general_config_value("remote_worker_url", "")
        ).strip().rstrip("/")
        self.remote_worker_token = str(
            self._get_general_config_value("remote_worker_token", "")
        ).strip()
        self.remote_worker_timeout = max(
            10,
            int(self._get_general_config_value("remote_worker_timeout", 180)),
        )
        fallback_policy_raw = str(
            self._get_general_config_value("remote_worker_fallback_policy", "优雅容错 (降级发送原图)")
        ).strip()
        self.remote_worker_fallback_policy = (
            "raise_error"
            if ("报错" in fallback_policy_raw or "raise" in fallback_policy_raw.lower())
            else "send_original"
        )
        self.progress_report_interval = max(1, min(100, int(self._get_general_config_value("progress_report_interval", 1))))
        self.retry_count = max(
            0, int(self._get_general_config_value("retry_count", 3))
        )
        self.reaction_emoji_enabled = bool(
            self._get_general_config_value("reaction_emoji_enabled", True)
        )
        _raw_list = self._get_general_config_value("reaction_emoji_list", [127827]
        )
        _emoji_list: list[int] = []
        if isinstance(_raw_list, list):
            for item in _raw_list[:5]:
                coerced = self._coerce_positive_int(item, 0)
                if coerced > 0:
                    _emoji_list.append(coerced)
        self.reaction_emoji_list = _emoji_list
        _strategy = str(
            self._get_general_config_value("reaction_emoji_strategy", "随机")
        ).strip()
        self.reaction_emoji_strategy = (
            _strategy if _strategy in ("随机", "顺序循环") else "随机"
        )
        self.reaction_emoji_type = "1"
        self.max_video_size_mb = int(
            self._get_general_config_value("max_video_size_mb", 200)
        )
        self.napcat_media_share_path = str(
            self._get_general_config_value("napcat_media_share_path", "")
        ).strip().strip('"').strip("'")
        self.napcat_media_container_path = str(
            self._get_general_config_value("napcat_media_container_path", "")
        ).strip().strip('"').strip("'")
        self.merge_send_as_sender = bool(
            self._get_general_config_value("merge_send_as_sender", False)
        )
        _mode = str(
            self._get_general_config_value("error_notify_mode", "静默")
        ).strip()
        self.error_notify_mode = _mode if _mode in ("静默", "脱敏", "报错") else "静默"

        self.debounce_seconds = max(
            0, min(3600, int(self._get_general_config_value("debounce_seconds", 30)))
        )
        self.session_control_enabled = bool(
            self._get_config_value('session_control.enabled', True)
        )
        self.generic_enabled = "通用解析" in self.enabled_platforms
        self.generic_max_height = {"原画 (最高画质)": 0, "1080P": 1080, "480P": 480}.get(
            self._get_config_value("generic_settings.max_height", "720P"), 720
        )
        self.generic_max_duration_seconds = max(
            0, int(self._get_config_value("generic_settings.max_duration_seconds", 300))
        )
        self.generic_merge_send = bool(self._get_config_value("generic_settings.merge_send", False))
        self.generic_cookies = str(self._get_config_value("generic_settings.cookies", "") or "").strip()
        self.extended_proxy_url = str(
            self._get_config_value('extended_platforms_settings.proxy_url', '')
        ).strip()
        if self.generic_enabled:
            blocked = self._get_config_value("generic_settings.blocked_domains", [])
            self.generic_extractor.set_blocked_domains(blocked if isinstance(blocked, list) else [])
            self.generic_extractor.proxy = self.extended_proxy_url
            self.generic_extractor.ffmpeg_location = self.ffmpeg_bin_path if self.ffmpeg_bin_path != "ffmpeg" else ""
        self.extended_cookies_file = str(
            self._get_config_value('extended_platforms_settings.cookies_file', '')
        ).strip().strip('"').strip("'")
        self.extended_download_timeout = max(
            30,
            min(900, int(self._get_config_value('extended_platforms_settings.download_timeout', 120))),
        )
        self.extended_max_media = max(
            1, min(99, int(self._get_config_value('extended_platforms_settings.max_media', 10)))
        )
        self.extended_gallery_dl_fallback = bool(
            self._get_config_value('extended_platforms_settings.gallery_dl_fallback', True)
        )
        self.extended_send_summary = bool(
            self._get_config_value('extended_platforms_settings.send_summary', True)
        )

        # 群过滤
        _gf_mode = str(self._get_config_value("group_filter.mode", "黑名单")).strip()
        self.group_filter_mode = (
            _gf_mode if _gf_mode in ("黑名单", "白名单") else "黑名单"
        )
        _gf_list = self._get_config_value("group_filter.group_list", [])
        self.group_filter_list = [
            str(item).strip() for item in _gf_list if str(item).strip()
        ] if isinstance(_gf_list, list) else []

        _pf_mode = str(self._get_config_value("private_filter.mode", "黑名单")).strip()
        self.private_filter_mode = (
            _pf_mode if _pf_mode in ("黑名单", "白名单") else "黑名单"
        )
        _pf_list = self._get_config_value("private_filter.user_list", [])
        self.private_filter_list = [
            str(item).strip() for item in _pf_list if str(item).strip()
        ] if isinstance(_pf_list, list) else []

        alias = self._normalize_quality_alias(self.quality_label)
        if alias == "HDR":
            self.allow_hdr = True
        if alias == "DOLBY":
            self.allow_dolby = True

        self.quality_enum_name, self.video_quality = self._resolve_quality(alias)
        self.codecs_enum_name, self.video_codecs = self._resolve_codecs(
            self.codecs_label
        )

        # 重新实例化小红书卡片渲染器
        self.xhs_renderer = XiaohongshuCardRenderer(self.default_primary_font)
