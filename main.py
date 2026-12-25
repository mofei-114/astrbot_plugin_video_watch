# -*- coding: utf-8 -*-
"""AstrBot plugin entry for astrbot_plugin_video_watch (Douyin + Bilibili unified plugin)."""

from __future__ import annotations

import asyncio
import base64
import inspect
import json
import math
import re
import time
import types
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import Image, Plain
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star, StarTools
from astrbot.core.message.message_event_result import MessageChain

if __package__:
    from .video_watch.companion.bridge import (
        CompanionBridge,
        CompanionBridgeConfig,
        VideoExtensionAPI,
        redact_identifier,
    )
    from .video_watch.companion.comment_interact import (
        BilibiliCommentInteractor,
        CommentInteractConfig,
    )
    from .video_watch.companion.proactive import (
        ChannelOverride,
        ProactiveBrowseOrchestrator,
        ProactiveConfig,
    )
    from .video_watch.companion.reactive import (
        CIRCUIT_BILI_AUTH_EXPIRED,
        CIRCUIT_BILI_RATE_LIMIT,
        CIRCUIT_BROWSER_CAPTCHA,
        CIRCUIT_BROWSER_LOGIN_WALL,
        ReactiveConfig,
        VideoWatchService,
        WatchResult,
    )
    from .video_watch.companion.role_gate import RoleBrowseGate, RoleGateConfig
    from .video_watch.companion.room_media import RoomMediaAccess
    from .video_watch.companion.cep_hub import CepMobileHubAdapter
    from .video_watch.companion.topic_digest import (
        TopicDigestConfig,
        TopicDigestSynthesizer,
    )
    from .video_watch.decision_client import (
        ALL_DECISION_SCENES,
        OFF_PROVIDER_SENTINELS,
        VALID_DECISION_SCENES,
        AstrBotDecisionClient,
    )
    from .video_watch.media import (
        LocalMediaCache,
        VideoUnderstandingEngine,
        async_media_workdir,
        configure_ffmpeg_concurrency,
        find_ffmpeg_tools,
        provider_supports_image,
    )
    from .video_watch.media.embedding import embed_text_fail_open
    from .video_watch.models import (
        DEFAULT_MAX_DOWNLOAD_MB,
        UNLIMITED_CAP,
        VALID_ANALYSIS_DEPTHS,
        AnalysisDepth,
        MediaRef,
        WatchConfig,
        format_cap_display,
        is_unlimited_cap,
        make_media_key,
        native_video_target_mb_to_bytes,
        parse_cap_int,
    )
    from .video_watch.provider_guard import host_chat_providers_ready
    from .video_watch.providers.base import (
        BrowserUnavailableError,
        CaptchaError,
        LoginWallError,
        RateLimitError,
        VideoTransportError,
    )
    from .video_watch.providers.bilibili import (
        BilibiliAuthManager,
        BilibiliHttpClient,
    )
    from .video_watch.providers.bilibili.comment_client import BilibiliCommentClient
    from .video_watch.providers.bilibili.comment_verify import CommentVisibilityVerifier
    from .video_watch.providers.bilibili.risk_hub import BilibiliRiskHub
    from .video_watch.providers.douyin import (
        BrowserXhrTransport,
        DouyinDmClient,
        HttpFastTransport,
        SharedBrowserManager,
    )
    from .video_watch.providers.douyin import (
        dm_adapter as _douyin_adapter_module,  # registers @register_platform_adapter("douyin")
    )
    from .video_watch.providers.douyin.dm_adapter import (
        bind_shared_runtime,
        get_active_douyin_adapter,
        unbind_shared_runtime,
    )
    from .video_watch.store import WatchStore, migrate_legacy_douyin_data
    from .video_watch.usage_tracker import (
        TokenUsageRecorder,
        get_active_usage_recorder,
        set_active_usage_recorder,
    )
    from .video_watch.url_parser import (
        extract_card_title_from_event,
        extract_media_refs_from_event,
        extract_media_refs_from_text,
        is_valid_avid,
        is_valid_aweme_id,
        is_valid_bvid,
    )
    from .video_watch.web import VideoWatchWebAPI
else:
    from video_watch.companion.bridge import (
        CompanionBridge,
        CompanionBridgeConfig,
        VideoExtensionAPI,
        redact_identifier,
    )
    from video_watch.companion.comment_interact import (
        BilibiliCommentInteractor,
        CommentInteractConfig,
    )
    from video_watch.companion.proactive import (
        ChannelOverride,
        ProactiveBrowseOrchestrator,
        ProactiveConfig,
    )
    from video_watch.companion.reactive import (
        CIRCUIT_BILI_AUTH_EXPIRED,
        CIRCUIT_BILI_RATE_LIMIT,
        CIRCUIT_BROWSER_CAPTCHA,
        CIRCUIT_BROWSER_LOGIN_WALL,
        ReactiveConfig,
        VideoWatchService,
        WatchResult,
    )
    from video_watch.companion.role_gate import RoleBrowseGate, RoleGateConfig
    from video_watch.companion.room_media import RoomMediaAccess
    from video_watch.companion.cep_hub import CepMobileHubAdapter
    from video_watch.companion.topic_digest import (
        TopicDigestConfig,
        TopicDigestSynthesizer,
    )
    from video_watch.decision_client import (
        ALL_DECISION_SCENES,
        OFF_PROVIDER_SENTINELS,
        VALID_DECISION_SCENES,
        AstrBotDecisionClient,
    )
    from video_watch.media import (
        LocalMediaCache,
        VideoUnderstandingEngine,
        async_media_workdir,
        configure_ffmpeg_concurrency,
        find_ffmpeg_tools,
        provider_supports_image,
    )
    from video_watch.media.embedding import embed_text_fail_open
    from video_watch.models import (
        DEFAULT_MAX_DOWNLOAD_MB,
        UNLIMITED_CAP,
        VALID_ANALYSIS_DEPTHS,
        AnalysisDepth,
        MediaRef,
        WatchConfig,
        format_cap_display,
        is_unlimited_cap,
        make_media_key,
        native_video_target_mb_to_bytes,
        parse_cap_int,
    )
    from video_watch.provider_guard import host_chat_providers_ready
    from video_watch.providers.base import (
        BrowserUnavailableError,
        CaptchaError,
        LoginWallError,
        RateLimitError,
        VideoTransportError,
    )
    from video_watch.providers.bilibili import (
        BilibiliAuthManager,
        BilibiliHttpClient,
    )
    from video_watch.providers.bilibili.comment_client import BilibiliCommentClient
    from video_watch.providers.bilibili.comment_verify import CommentVisibilityVerifier
    from video_watch.providers.bilibili.risk_hub import BilibiliRiskHub
    from video_watch.providers.douyin import (
        BrowserXhrTransport,
        DouyinDmClient,
        HttpFastTransport,
        SharedBrowserManager,
    )
    from video_watch.providers.douyin import (
        dm_adapter as _douyin_adapter_module,  # registers @register_platform_adapter("douyin")
    )
    from video_watch.providers.douyin.dm_adapter import (
        bind_shared_runtime,
        get_active_douyin_adapter,
        unbind_shared_runtime,
    )
    from video_watch.store import WatchStore, migrate_legacy_douyin_data
    from video_watch.usage_tracker import (
        TokenUsageRecorder,
        get_active_usage_recorder,
        set_active_usage_recorder,
    )
    from video_watch.url_parser import (
        extract_card_title_from_event,
        extract_media_refs_from_event,
        extract_media_refs_from_text,
        is_valid_avid,
        is_valid_aweme_id,
        is_valid_bvid,
    )
    from video_watch.web import VideoWatchWebAPI

# Keep explicit reference so static analyzers preserve Douyin adapter registration side effect.
# NOTE: Bilibili DM platform adapter is intentionally retired in v1.1.0+; all Bilibili watching
# and sharing happen directly in QQ while BilibiliAuthManager + BilibiliHttpClient stay active.
_ = _douyin_adapter_module


def _load_douyin_comment_classes() -> tuple[Any, Any]:
    """Defensively import Issue #22 `DouyinCommentClient` + `DouyinCommentInteractor` (fail-open)."""
    client_cls: Any = None
    interactor_cls: Any = None
    try:
        if __package__:
            from .video_watch.providers.douyin.comment_client import (
                DouyinCommentClient as client_cls,
            )
        else:
            from video_watch.providers.douyin.comment_client import (
                DouyinCommentClient as client_cls,
            )
    except Exception as exc:  # pragma: no cover - optional module during partial upgrades
        logger.debug("[video_watch] DouyinCommentClient unavailable: %s", exc)
        client_cls = None
    try:
        if __package__:
            from .video_watch.companion.comment_interact import (
                DouyinCommentInteractor as interactor_cls,
            )
        else:
            from video_watch.companion.comment_interact import (
                DouyinCommentInteractor as interactor_cls,
            )
    except Exception as exc:  # pragma: no cover - optional module during partial upgrades
        logger.debug("[video_watch] DouyinCommentInteractor unavailable: %s", exc)
        interactor_cls = None
    return client_cls, interactor_cls


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def _on_astrbot_loaded_hook() -> Any:
    """Apply `@filter.on_astrbot_loaded()` when exposed by AstrBot, else no-op for older hosts/stubs."""
    dec = getattr(filter, "on_astrbot_loaded", None)
    if callable(dec):
        return dec()
    return lambda fn: fn


def _on_message_all_hook(*, priority: int = 300000) -> Any:
    """Apply `@filter.event_message_type(EventMessageType.ALL, priority=...)` when exposed by AstrBot."""
    dec = getattr(filter, "event_message_type", None)
    msg_types = getattr(filter, "EventMessageType", None)
    all_type = getattr(msg_types, "ALL", None) if msg_types is not None else None
    if callable(dec) and all_type is not None:
        return dec(all_type, priority=priority)
    return lambda fn: fn


def _make_plain_component(text: str) -> Any:
    """Create a Plain message segment lazily compatible with both live AstrBot and test stubs."""
    comp: Any = None
    try:
        from astrbot.api.message_components import Plain as _HostPlain

        try:
            comp = _HostPlain(text=text)
        except TypeError:
            comp = _HostPlain(text)
    except Exception:
        comp = None
    if comp is None:
        try:
            comp = Plain(text=text)
        except TypeError:
            try:
                comp = Plain(text)
            except Exception:
                comp = types.SimpleNamespace(type="Plain", text=text)
        except Exception:
            comp = types.SimpleNamespace(type="Plain", text=text)
    if getattr(comp, "text", None) != text:
        try:
            setattr(comp, "text", text)
        except Exception:
            return types.SimpleNamespace(type="Plain", text=text)
    return comp


def _is_group_message_event(event: Any) -> bool:
    is_private = getattr(event, "is_private_chat", None)
    if callable(is_private):
        try:
            return not bool(is_private())
        except Exception:
            pass
    get_gid = getattr(event, "get_group_id", None)
    if callable(get_gid):
        try:
            gid = get_gid()
            if gid:
                return True
        except Exception:
            pass
    msg_obj = getattr(event, "message_obj", None)
    if msg_obj is not None and getattr(msg_obj, "group_id", None):
        return True
    umo = str(getattr(event, "unified_msg_origin", "") or "")
    return "GroupMessage" in umo


def _get_event_flag(event: Any, key: str) -> bool:
    getter = getattr(event, "get_extra", None)
    if callable(getter):
        try:
            return bool(getter(key))
        except Exception:
            pass
    return bool(getattr(event, key, False))


def _set_event_flag(event: Any, key: str, value: bool) -> None:
    setter = getattr(event, "set_extra", None)
    if callable(setter):
        try:
            setter(key, value)
            return
        except Exception:
            pass
    try:
        setattr(event, key, value)
    except Exception:
        pass

PLUGIN_NAME = "astrbot_plugin_video_watch"
LEGACY_PLUGIN_NAME = "astrbot_plugin_douyin_watch"
PLUGIN_VERSION = "1.5.5"


def build_watch_config(
    plugin_config: Mapping[str, Any] | None,
    *,
    data_dir: Path,
) -> WatchConfig:
    """Translate nested `_conf_schema.json` plugin config into unified `WatchConfig`."""
    cfg = plugin_config if isinstance(plugin_config, Mapping) else {}
    reac = cfg.get("reactive") if isinstance(cfg.get("reactive"), Mapping) else {}
    ext = cfg.get("extract") if isinstance(cfg.get("extract"), Mapping) else {}
    und = cfg.get("understanding") if isinstance(cfg.get("understanding"), Mapping) else {}
    brw = cfg.get("browser") if isinstance(cfg.get("browser"), Mapping) else {}
    pro = cfg.get("proactive") if isinstance(cfg.get("proactive"), Mapping) else {}
    rg = cfg.get("role_gate") if isinstance(cfg.get("role_gate"), Mapping) else {}
    mem = cfg.get("memory") if isinstance(cfg.get("memory"), Mapping) else {}
    dec = cfg.get("decision") if isinstance(cfg.get("decision"), Mapping) else {}
    dy_dm = (
        cfg.get("douyin_dm")
        if isinstance(cfg.get("douyin_dm"), Mapping)
        else (cfg.get("dm") if isinstance(cfg.get("dm"), Mapping) else {})
    )
    pol = cfg.get("policy") if isinstance(cfg.get("policy"), Mapping) else {}
    net = cfg.get("network") if isinstance(cfg.get("network"), Mapping) else {}
    bili_risk = cfg.get("bilibili_risk") if isinstance(cfg.get("bilibili_risk"), Mapping) else {}

    def _int(d: Mapping[str, Any], key: str, default: int, lo: int = 0) -> int:
        val = d.get(key, default)
        if isinstance(val, bool):
            return default
        try:
            return max(lo, int(val))
        except (TypeError, ValueError):
            return default

    def _float(d: Mapping[str, Any], key: str, default: float, lo: float = 0.0) -> float:
        val = d.get(key, default)
        if isinstance(val, bool):
            return default
        try:
            return max(lo, float(val))
        except (TypeError, ValueError):
            return default

    def _bool(d: Mapping[str, Any], key: str, default: bool) -> bool:
        val = d.get(key, default)
        if isinstance(val, bool):
            return val
        return str(val).strip().lower() in ("1", "true", "yes", "on")

    fetch_comments = _bool(ext, "fetch_comments", True)
    comments_count = _int(ext, "comments_count", 8, lo=0) if fetch_comments else 0
    daily_watch_limit = parse_cap_int(pro.get("daily_watch_limit"), 20, min_positive=1)
    daily_share_limit = parse_cap_int(pro.get("daily_share_limit"), 5, min_positive=0)
    max_video_mb = parse_cap_int(
        ext.get("max_video_bytes_mb"), DEFAULT_MAX_DOWNLOAD_MB, min_positive=1
    )
    max_duration_s = parse_cap_int(ext.get("max_duration_s"), 120, min_positive=10)
    cache_ttl_hours = _int(reac, "cache_ttl_hours", 24, lo=0)
    captcha_cooldown_min = _int(pol, "captcha_cooldown_minutes", 120, lo=1)
    watchlist_ttl_raw = pro.get("watchlist_ttl_hours", 72)
    watchlist_nudge_raw = pro.get("watchlist_nudge_lead_hours", 24)
    watchlist_ttl_hours = 0 if is_unlimited_cap(watchlist_ttl_raw) else _int(pro, "watchlist_ttl_hours", 72, lo=0)
    watchlist_nudge_lead_hours = (
        0 if is_unlimited_cap(watchlist_nudge_raw) else _int(pro, "watchlist_nudge_lead_hours", 24, lo=0)
    )

    flat: dict[str, Any] = {
        "analysis_depth": str(ext.get("analysis_depth") or "standard").strip().lower(),
        "enable_native_video": _bool(und, "try_native_video", True),
        "enable_native_audio": _bool(und, "try_native_audio", True),
        "stt_provider_id": str(und.get("stt_provider_id") or "").strip(),
        "taste_provider_id": str(und.get("taste_provider_id") or "").strip(),
        "use_stt_fallback": _bool(und, "use_stt_fallback", True),
        "enable_ad_filter": _bool(und, "enable_ad_filter", True),
        "enable_scene_keyframes": _bool(und, "enable_scene_keyframes", True),
        "enable_watch_heartbeat": _bool(pro, "enable_watch_heartbeat", False),
        "frames_target": _int(ext, "frames_target", 0, lo=0),
        "frame_max_edge": _int(ext, "frame_max_edge", 0, lo=0),
        "native_video_max_duration_s": (
            float(UNLIMITED_CAP) if is_unlimited_cap(max_duration_s) else float(max_duration_s)
        ),
        "native_video_target_bytes": native_video_target_mb_to_bytes(
            und.get("native_video_target_mb")
        ),
        "max_download_bytes": (
            UNLIMITED_CAP if is_unlimited_cap(max_video_mb) else max_video_mb * 1_000_000
        ),
        "max_video_duration_s": (
            float(UNLIMITED_CAP)
            if is_unlimited_cap(max_duration_s)
            else float(max(300, max_duration_s * 2))
        ),
        "max_note_images": parse_cap_int(ext.get("max_note_images"), 6, min_positive=1),
        "comment_count": comments_count,
        "prefer_lowbr": _bool(ext, "prefer_lowbr", True),
        "bili_include_subtitles": _bool(ext, "fetch_bilibili_subtitles", True),
        "bili_include_danmaku": _bool(ext, "fetch_bilibili_danmaku", True),
        "max_ffmpeg_concurrency": min(8, _int(ext, "max_ffmpeg_concurrency", 2, lo=1)),
        "http_timeout_s": min(120.0, _float(ext, "http_timeout_s", 15.0, lo=5.0)),
        "download_timeout_s": min(600.0, _float(ext, "download_timeout_s", 90.0, lo=15.0)),
        "download_concurrency": min(12, _int(ext, "download_concurrency", 4, lo=1)),
        "bilibili_preferred_qn": ext.get("bilibili_preferred_qn", 32),
        "browser_enabled": _bool(brw, "enable_browser_fallback", True),
        "browser_headless": _bool(brw, "headless", False),
        "browser_background_window": _bool(brw, "background_window", True),
        "browser_channel": str(brw.get("channel") or "msedge").strip() or "msedge",
        "browser_cdp_url": str(brw.get("cdp_url") or "").strip(),
        "browser_user_data_dir": str(data_dir / "browser_profile"),
        "browser_idle_close_s": float(_int(brw, "idle_close_seconds", 180, lo=15)),
        "browser_max_runs_before_restart": parse_cap_int(
            brw.get("max_runs_before_recycle"), 15, min_positive=1
        ),
        "browser_nav_timeout_s": float(_int(brw, "page_timeout_s", 25, lo=5)),
        "browser_xhr_wait_s": float(min(20, _int(brw, "page_timeout_s", 25, lo=5))),
        "provider_id": str(und.get("vision_provider_id") or "").strip(),
        "long_video_provider_id": str(und.get("long_video_provider_id") or "").strip(),
        "long_video_threshold_s": min(3600, _int(und, "long_video_threshold_s", 180, lo=30)),
        "fallback_provider_ids": und.get("fallback_provider_ids") or [],
        "thinking_mode": str(und.get("thinking_mode") or "inherit").strip().lower(),
        "max_output_tokens": max(2048, _int(und, "max_output_tokens", 4096, lo=2048)),
        "llm_timeout_s": float(min(300, _int(und, "understanding_timeout_s", 60, lo=10))),
        "digest_cache_ttl_s": cache_ttl_hours * 3600,
        "daily_watch_soft_cap": daily_watch_limit,
        "daily_watch_hard_cap": (
            UNLIMITED_CAP
            if is_unlimited_cap(daily_watch_limit)
            else max(40, daily_watch_limit * 2)
        ),
        "daily_share_cap": daily_share_limit,
        "circuit_breaker_cooldown_s": captcha_cooldown_min * 60,
        "temp_dir": str(data_dir / "tmp"),
        # Douyin DM settings
        "dm_watched_conversations": dy_dm.get("watched_conversations") or [],
        "dm_active_poll_seconds": _float(dy_dm, "active_poll_seconds", 4.0, lo=2.0),
        "dm_idle_poll_seconds": _float(dy_dm, "idle_poll_seconds", 18.0, lo=5.0),
        "dm_daily_recycle_hour": min(23, _int(dy_dm, "daily_recycle_hour", 4, lo=0)),
        "dm_inter_bubble_delay_min_s": _float(dy_dm, "inter_bubble_delay_min_s", 1.2, lo=0.0),
        "dm_inter_bubble_delay_max_s": _float(dy_dm, "inter_bubble_delay_max_s", 2.8, lo=0.0),
        "dm_login_timeout_s": _int(dy_dm, "login_timeout_s", 180, lo=30),
        "dm_share_friend_name": str(pro.get("douyin_target_friend_name") or "").strip(),
        "dm_card_fallback_to_link": _bool(pro, "douyin_card_fallback_to_link", True),
        # QQ-first Bilibili smart share, organic pacing & role-state gate
        "qq_share_mode": str(pro.get("qq_share_mode") or "message_only").strip(),
        "bilibili_qq_share_mode": str(
            pro.get("bilibili_qq_share_mode") or "smart_video_miniapp_link"
        ).strip(),
        "enable_qq_miniapp_card": _bool(pro, "enable_qq_miniapp_card", True),
        "qq_video_max_duration_s": parse_cap_int(
            pro.get("qq_video_max_duration_s"), 180, min_positive=15
        ),
        "max_bili_watch_duration_s": float(
            parse_cap_int(pro.get("max_bili_watch_duration_s"), 1200, min_positive=60)
        ),
        "douyin_share_mode": str(pro.get("douyin_share_mode") or "off").strip(),
        "browse_platforms": pro.get("browse_platforms") or ["douyin", "bilibili"],
        "max_shares_per_session": parse_cap_int(
            pro.get("max_shares_per_session"), 3, min_positive=1
        ),
        "multi_share_gap_min_s": _int(pro, "multi_share_gap_min_s", 90, lo=0),
        "multi_share_gap_max_s": _int(pro, "multi_share_gap_max_s", 360, lo=0),
        "pick_provider_id": str(pro.get("pick_provider_id") or "").strip(),
        "share_copy_provider_id": str(pro.get("share_copy_provider_id") or "").strip(),
        "role_gate_mode": str(rg.get("gate_mode") or "auto").strip(),
        "record_watch_to_companion": _bool(rg, "record_watch_to_companion", True),
        "daily_activity_cap": parse_cap_int(rg.get("daily_activity_cap"), 2, min_positive=0),
        "promote_score_soft_mode": _bool(rg, "promote_score_soft_mode", False),
        # Watchlist lifecycle (v1.3.0)
        "watchlist_ttl_hours": watchlist_ttl_hours,
        "watchlist_nudge_lead_hours": watchlist_nudge_lead_hours,
        "watchlist_soft_demote_expired": _bool(pro, "watchlist_soft_demote_expired", False),
        # Long-term memory & knowledge management (v1.3.0, all opt-in defaults False)
        "keep_rejected_digests": _bool(mem, "keep_rejected_digests", False),
        "enable_embedding_search": _bool(mem, "enable_embedding_search", False),
        "embedding_provider_id": str(mem.get("embedding_provider_id") or "").strip(),
        "enable_digest_refresh": _bool(mem, "enable_digest_refresh", False),
        "digest_refresh_ttl_hours": _int(mem, "digest_refresh_ttl_hours", 168, lo=1),
        "refresh_candidate_min_age_days": _int(mem, "refresh_candidate_min_age_days", 7, lo=0),
        "enable_topic_digest": _bool(mem, "enable_topic_digest", False),
        "topic_digest_every_n": _int(mem, "topic_digest_every_n", 20, lo=1),
        "topic_digest_provider_id": str(mem.get("topic_digest_provider_id") or "").strip(),
        "enable_video_archive": _bool(mem, "enable_video_archive", False),
        "archive_after_days": _int(mem, "archive_after_days", 90, lo=1),
        "archive_max_importance": min(1.0, _float(mem, "archive_max_importance", 0.35, lo=0.0)),
        # Domestic API proxy isolation
        "proxy_url": str(net.get("proxy_url") or "").strip(),
        "respect_env_proxy": _bool(net, "respect_env_proxy", False),
        # Decision model (AstrBot ProviderType.DECISION)
        "decision_provider_id": str(dec.get("provider_id") or "").strip(),
        # Bilibili risk governance (P0/P1/P2)
        "bilibili_risk": dict(bili_risk),
    }
    if "enabled_scenes" in dec:
        flat["decision_enabled_scenes"] = dec.get("enabled_scenes")
    return WatchConfig.from_mapping(flat)


def _extract_command_tail(
    event: AstrMessageEvent,
    groups: tuple[str, ...],
    subcommands: tuple[str, ...],
    fallback: str = "",
) -> str:
    """Recover full multi-word arguments (share copy, URLs, cookies) from message_str."""
    raw = str(getattr(event, "message_str", "") or "").strip()
    if raw:
        grp_alt = "|".join(re.escape(g) for g in groups)
        sub_alt = "|".join(re.escape(s) for s in subcommands)
        match = re.search(
            rf"(?:^|[/!！.\s])(?:{grp_alt})\s+(?:{sub_alt})(?:\s+([\s\S]+))?$",
            raw,
            flags=re.IGNORECASE,
        )
        if match and match.group(1):
            return match.group(1).strip()
    return (fallback or "").strip()


def _parse_share_target_and_channel(raw_args: str) -> tuple[str, ChannelOverride]:
    """Parse `<target> [all|qq|douyin|bilibili]` cleanly."""
    cleaned = (raw_args or "").strip()
    if not cleaned:
        return "", "all"
    tokens = cleaned.rsplit(None, 1)
    if len(tokens) == 2 and tokens[1].lower() in ("all", "qq", "douyin", "bilibili"):
        return tokens[0].strip(), tokens[1].lower()  # type: ignore[return-value]
    return cleaned, "all"


def _is_event_admin(event: AstrMessageEvent) -> bool:
    check = getattr(event, "is_admin", None)
    if callable(check):
        try:
            return bool(check())
        except Exception:
            return False
    return False


def _is_event_private_chat(event: AstrMessageEvent) -> bool:
    """Return True only when the message event comes from a private/direct chat (never group)."""
    priv_fn = getattr(event, "is_private_chat", None)
    if callable(priv_fn):
        try:
            return bool(priv_fn())
        except Exception:
            pass
    grp_fn = getattr(event, "get_group_id", None)
    if callable(grp_fn):
        try:
            gid = str(grp_fn() or "").strip()
            if gid:
                return False
        except Exception:
            pass
    umo = str(getattr(event, "unified_msg_origin", "") or "").lower()
    if "groupmessage" in umo or ":group:" in umo:
        return False
    if "friendmessage" in umo or "private" in umo:
        return True
    return callable(grp_fn)


_NON_PRIVATE_UMO_MARKERS: tuple[str, ...] = (
    "groupmessage",
    "guildmessage",
    "channelmessage",
    ":group:",
    ":guild:",
    ":channel:",
)
_VALID_PROACTIVE_BROWSE_PLATFORMS: frozenset[str] = frozenset(
    {"all", "douyin", "bilibili"}
)
_VALID_PROACTIVE_BROWSE_CHANNELS: frozenset[str] = frozenset(
    {"all", "qq", "douyin", "bilibili", "none"}
)
_OWNER_TOOL_DENY_MESSAGES: dict[str, str] = {
    "private_chat_required": "该操作仅限主人在私聊对话中触发，群聊或频道内不可执行。",
    "not_authorized_owner": "该操作仅限已绑定的主人本人在私聊中触发。",
    "owner_binding_required": "当前尚未配置或绑定主人私聊对象，仅管理员或已绑定主人可在私聊中触发。",
}


def _is_strict_private_chat(event: AstrMessageEvent) -> bool:
    """Strict fail-closed private-chat check for owner-only LLM tools."""
    grp_fn = getattr(event, "get_group_id", None)
    if callable(grp_fn):
        try:
            if str(grp_fn() or "").strip():
                return False
        except Exception:
            return False
    msg_obj = getattr(event, "message_obj", None)
    if msg_obj is not None and str(getattr(msg_obj, "group_id", "") or "").strip():
        return False
    umo = str(getattr(event, "unified_msg_origin", "") or "").strip().lower()
    if any(marker in umo for marker in _NON_PRIVATE_UMO_MARKERS):
        return False

    priv_fn = getattr(event, "is_private_chat", None)
    if callable(priv_fn):
        try:
            return bool(priv_fn())
        except Exception:
            return False
    return (
        ":friendmessage:" in umo
        or ":privatemessage:" in umo
        or ":private:" in umo
    )


def _extract_event_sender_id(event: AstrMessageEvent) -> str:
    """Extract sender user_id defensively from an AstrMessageEvent."""
    getter = getattr(event, "get_sender_id", None)
    if callable(getter):
        try:
            val = str(getter() or "").strip()
            if val:
                return val
        except Exception:
            pass
    msg_obj = getattr(event, "message_obj", None)
    sender = getattr(msg_obj, "sender", None) if msg_obj is not None else None
    if sender is not None:
        val = str(getattr(sender, "user_id", "") or "").strip()
        if val:
            return val
    return ""


def _coerce_tool_bool(raw: Any) -> bool:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        return bool(raw)
    if isinstance(raw, str):
        return raw.strip().lower() in ("1", "true", "yes", "on", "y")
    return False


_TS_COLON_RE = re.compile(r"^(\d{1,2})[:：](\d{1,2})(?:[:：](\d{1,2}))?$")
_TS_CN_RE = re.compile(r"^(?:(\d+)\s*时)?\s*(?:(\d+)\s*分)?\s*(?:(\d+(?:\.\d+)?)\s*(?:秒|s)?)?$", re.IGNORECASE)


def _parse_segment_timestamp(raw: Any) -> int | None:
    """Safely parse a timestamp (`int`, `float`, numeric string, `MM:SS`, `HH:MM:SS`, or `1分23秒`)."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        if not math.isfinite(val):
            return None
        return int(round(val))

    text = str(raw).strip()
    if not text:
        return None
    # Strip trailing unit "s"/"秒" for simple numbers like "45s" / "45秒"
    plain_num = text[:-1].strip() if text[-1:].lower() in ("s", "秒") else text
    try:
        val = float(plain_num)
        if math.isfinite(val):
            return int(round(val))
        return None
    except ValueError:
        pass

    m_colon = _TS_COLON_RE.match(text)
    if m_colon:
        p1, p2, p3 = m_colon.group(1), m_colon.group(2), m_colon.group(3)
        if p3 is not None:
            return int(p1) * 3600 + int(p2) * 60 + int(p3)
        return int(p1) * 60 + int(p2)

    m_cn = _TS_CN_RE.match(text)
    if m_cn and any(m_cn.groups()):
        hrs = int(m_cn.group(1) or 0)
        mins = int(m_cn.group(2) or 0)
        secs = float(m_cn.group(3) or 0.0)
        if math.isfinite(secs):
            return int(round(hrs * 3600 + mins * 60 + secs))

    return None


class VideoWatchPlugin(Star):
    """我会陪你刷视频（astrbot_plugin_video_watch）：抖音 + B站双平台视频理解、长期观看记忆、内置可视化中心与陪伴联动插件。"""

    PLUGIN_VERSION = PLUGIN_VERSION

    def __init__(
        self,
        context: Context,
        config: AstrBotConfig | Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(context)
        self.config: Mapping[str, Any] = config if config is not None else {}
        self._astrbot_loaded: bool = False
        self.data_dir: Path | None = None
        self.watch_config: WatchConfig | None = None
        self.reactive_config: ReactiveConfig = ReactiveConfig.from_plugin_config(self.config)
        self.proactive_config: ProactiveConfig = ProactiveConfig.from_plugin_config(self.config)
        self.bridge_config: CompanionBridgeConfig = CompanionBridgeConfig.from_plugin_config(
            self.config
        )
        self.role_gate_config: RoleGateConfig = RoleGateConfig.from_plugin_config(self.config)
        self.comment_interact_config: CommentInteractConfig = (
            CommentInteractConfig.from_plugin_config(self.config)
        )
        self.topic_digest_config: TopicDigestConfig = TopicDigestConfig.from_plugin_config(
            self.config
        )

        self.store: WatchStore | None = None
        self.usage_recorder: TokenUsageRecorder | None = None
        # Douyin stack
        self.http_transport: HttpFastTransport | None = None
        self.shared_browser: SharedBrowserManager | None = None
        self.dm_client: DouyinDmClient | None = None
        self.browser_transport: BrowserXhrTransport | None = None
        # Bilibili stack (100% pure HTTP for auth, HD video, AI subtitles, popular, search & comment @-interact; DM adapter retired)
        self.bili_auth: BilibiliAuthManager | None = None
        self.bili_risk_hub: BilibiliRiskHub | None = None
        self.bili_http_client: BilibiliHttpClient | None = None
        self._preview_client: BilibiliHttpClient | None = None
        self.bili_comment_client: BilibiliCommentClient | None = None
        self.comment_verifier: CommentVisibilityVerifier | None = None
        self.bili_dm_client: Any = None
        self.bili_dm_adapter: Any = None
        self._bili_cookie_task: asyncio.Task[Any] | None = None
        self._bili_cookie_startup_delay_s: float = 3.0
        self._bili_cookie_check_interval_s: float = 21600.0

        self.understand_engine: VideoUnderstandingEngine | None = None
        self.media_cache: LocalMediaCache | None = None
        self.decision_client: AstrBotDecisionClient | None = None
        self.bridge: CompanionBridge = CompanionBridge(self.context, self.bridge_config)
        self.room_media = RoomMediaAccess(self)
        self.role_gate: RoleBrowseGate | None = None
        self.topic_synthesizer: TopicDigestSynthesizer | None = None
        self.reactive: VideoWatchService | None = None
        self.proactive: ProactiveBrowseOrchestrator | None = None
        self.comment_interactor: BilibiliCommentInteractor | None = None
        self.douyin_comment_client: Any = None
        self.douyin_comment_interactor: Any = None
        self.web_api: VideoWatchWebAPI | None = None

        self.extension_api: VideoExtensionAPI = VideoExtensionAPI(PLUGIN_VERSION, self.bridge)
        self.cep_hub: CepMobileHubAdapter | None = None

    def _resolve_data_dir(self) -> Path:
        try:
            return StarTools.get_data_dir(PLUGIN_NAME)
        except Exception:
            fallback = Path("data") / "plugin_data" / PLUGIN_NAME
            fallback.mkdir(parents=True, exist_ok=True)
            return fallback

    def _reattach_live_platform_adapters(self) -> None:
        """Re-bind already-running Douyin/Bilibili platform adapters after plugin hot-reload."""
        if self.data_dir is None:
            return
        pm = getattr(self.context, "platform_manager", None)
        get_insts = getattr(pm, "get_insts", None) if pm is not None else None
        if not callable(get_insts):
            return
        try:
            insts = list(get_insts() or ())
        except Exception:
            return
        for inst in insts:
            meta_fn = getattr(inst, "meta", None)
            meta = meta_fn() if callable(meta_fn) else None
            pname = str(getattr(meta, "name", "") or "").strip().lower()
            attach_fn = getattr(inst, "attach_shared_runtime", None)
            if not callable(attach_fn):
                continue
            if pname == "douyin" and self.shared_browser is not None and self.dm_client is not None:
                try:
                    attach_fn(
                        self.shared_browser,
                        self.dm_client,
                        watch_config=self.watch_config,
                        temp_dir=self.data_dir / "tmp",
                        peer_map_path=self.data_dir / "dm_peer_map.json",
                    )
                except Exception as exc:
                    logger.warning("[%s] Failed to reattach live douyin adapter: %s", PLUGIN_NAME, exc)

    def _find_live_bili_dm_adapters(self) -> list[Any]:
        """Collect any live Bilibili DM adapter instances without registering retired adapters."""
        found: list[Any] = []
        seen: set[int] = set()

        def _add(inst: Any) -> None:
            if inst is not None and id(inst) not in seen:
                seen.add(id(inst))
                found.append(inst)

        _add(getattr(self, "bili_dm_adapter", None))

        ctx = getattr(self, "context", None)
        pm = getattr(ctx, "platform_manager", None) if ctx is not None else None
        get_insts = getattr(pm, "get_insts", None) if pm is not None else None
        if callable(get_insts):
            try:
                for inst in get_insts() or ():
                    meta_fn = getattr(inst, "meta", None)
                    meta = meta_fn() if callable(meta_fn) else None
                    pname = str(getattr(meta, "name", "") or "").strip().lower()
                    if pname == "bilibili" or type(inst).__name__ == "BilibiliPlatformAdapter":
                        _add(inst)
            except Exception:
                pass

        return found

    async def _send_bili_risk_owner_alert(
        self,
        kind: str,
        message: str,
        meta: dict[str, Any],
    ) -> None:
        """Fail-open owner QQ alert for severe Bilibili risk governance events (zero secrets)."""
        _ = (kind, meta)
        text = str(message or "").strip()
        if not text:
            return
        try:
            target_umo = ""
            web_api = getattr(self, "web_api", None)
            resolver = getattr(web_api, "_resolve_owner_qq_umo", None) if web_api is not None else None
            if callable(resolver):
                target_umo = str(resolver() or "").strip()
            if not target_umo and self.bridge is not None:
                res_fn = getattr(self.bridge, "resolve_target_umos", None)
                if callable(res_fn):
                    umos = [str(u).strip() for u in (res_fn() or ()) if str(u).strip()]
                    if umos:
                        target_umo = umos[0]
            if not target_umo:
                return
            send_fn = getattr(self.context, "send_message", None)
            if not callable(send_fn):
                return
            chain = MessageChain([_make_plain_component(f"【B站风控提醒】{text}")])
            res = send_fn(target_umo, chain)
            if inspect.isawaitable(res):
                await res
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("[%s] Bilibili risk owner alert skipped (fail-open): %s", PLUGIN_NAME, exc)

    def _attach_bili_risk_hub(self) -> None:
        """Attach the shared BilibiliRiskHub instance across all Bilibili transport & companion layers."""
        hub = getattr(self, "bili_risk_hub", None)
        if hub is None:
            return
        for attr in (
            "bili_http_client",
            "bili_comment_client",
            "comment_verifier",
            "bili_dm_client",
            "role_gate",
            "proactive",
            "comment_interactor",
        ):
            comp = getattr(self, attr, None)
            if comp is not None:
                try:
                    setattr(comp, "risk_hub", hub)
                except Exception:
                    pass
        for adapter in self._find_live_bili_dm_adapters():
            attach_fn = getattr(adapter, "attach_risk_hub", None)
            if callable(attach_fn):
                try:
                    attach_fn(hub)
                except Exception:
                    pass

    def reset_all_runtime_breakers(self) -> dict[str, bool]:
        """Clear in-memory transport cooldowns and captcha flags across all providers."""
        cleared = {
            "douyin_browser_captcha": False,
            "bili_http_risk_gate": False,
            "bili_comment_cooldowns": False,
            "bili_dm_rate_limit": False,
        }
        if self.shared_browser is not None:
            fn = getattr(self.shared_browser, "clear_captcha", None)
            if callable(fn):
                try:
                    fn()
                    cleared["douyin_browser_captcha"] = True
                except Exception as exc:
                    logger.debug("[%s] clear_captcha failed: %s", PLUGIN_NAME, exc)
        if self.bili_http_client is not None:
            risk_gate = getattr(self.bili_http_client, "risk_gate", None)
            clear_gate_fn = (
                (getattr(risk_gate, "clear_all", None) or getattr(risk_gate, "reset", None))
                if risk_gate is not None
                else None
            )
            if callable(clear_gate_fn):
                try:
                    clear_gate_fn()
                    cleared["bili_http_risk_gate"] = True
                except Exception as exc:
                    logger.debug("[%s] bili_http_client.risk_gate.clear_all failed: %s", PLUGIN_NAME, exc)
        if self.bili_comment_client is not None:
            clear_fn = getattr(self.bili_comment_client, "clear_cooldowns", None)
            if callable(clear_fn):
                try:
                    clear_fn()
                    cleared["bili_comment_cooldowns"] = True
                except Exception as exc:
                    logger.debug("[%s] bili_comment_client.clear_cooldowns failed: %s", PLUGIN_NAME, exc)
        for adapter in self._find_live_bili_dm_adapters():
            clear_dm = getattr(adapter, "clear_rate_limit", None)
            if callable(clear_dm):
                try:
                    clear_dm()
                    cleared["bili_dm_rate_limit"] = True
                except Exception as exc:
                    logger.debug("[%s] bili_dm_adapter.clear_rate_limit failed: %s", PLUGIN_NAME, exc)
        return cleared

    def clear_bilibili_adapter_breaker(self) -> None:
        """Backward-compatible wrapper that clears in-memory runtime breakers."""
        self.reset_all_runtime_breakers()

    # ------------------------------------------------------------------
    # Issue #22: Douyin comment @ / reply interaction lifecycle (default OFF)
    # ------------------------------------------------------------------

    def _douyin_comment_enabled(self) -> bool:
        ci_cfg = getattr(self, "comment_interact_config", None)
        val = getattr(ci_cfg, "douyin_enabled", None) if ci_cfg is not None else None
        if val is None:
            raw_cfg = getattr(self, "config", None)
            ci = raw_cfg.get("comment_interact") if isinstance(raw_cfg, Mapping) else None
            val = ci.get("douyin_enabled", False) if isinstance(ci, Mapping) else False
        return val is True

    def _build_douyin_comment_stack(self) -> None:
        """Construct the Douyin comment client + interactor on the shared browser (zero extra Edge)."""
        self.douyin_comment_client = None
        self.douyin_comment_interactor = None
        shared_browser = getattr(self, "shared_browser", None)
        store = getattr(self, "store", None)
        if shared_browser is None or store is None:
            return
        client_cls, interactor_cls = _load_douyin_comment_classes()
        if client_cls is None or interactor_cls is None:
            return
        try:
            self.douyin_comment_client = client_cls(
                shared_browser,
                getattr(self, "watch_config", None),
                store=store,
            )
            self.douyin_comment_interactor = interactor_cls(
                comment_client=self.douyin_comment_client,
                watch_service=getattr(self, "reactive", None),
                bridge=getattr(self, "bridge", None),
                role_gate=getattr(self, "role_gate", None),
                store=store,
                config=getattr(self, "comment_interact_config", None),
                context=getattr(self, "context", None),
                shared_browser=shared_browser,
            )
            dc = getattr(self, "decision_client", None)
            if dc is not None and self.douyin_comment_interactor is not None:
                setattr(self.douyin_comment_interactor, "decision_client", dc)
        except Exception as exc:
            logger.warning(
                "[%s] Douyin comment interactor init skipped: %s: %s",
                PLUGIN_NAME,
                type(exc).__name__,
                exc,
            )
            self.douyin_comment_client = None
            self.douyin_comment_interactor = None

    async def _sync_douyin_comment_interactor(self) -> None:
        """Push latest config and start/stop the Douyin comment loop (only runs when douyin_enabled)."""
        client = getattr(self, "douyin_comment_client", None)
        watch_cfg = getattr(self, "watch_config", None)
        if client is not None and hasattr(client, "config") and watch_cfg is not None:
            try:
                client.config = watch_cfg
            except Exception:
                pass
        interactor = getattr(self, "douyin_comment_interactor", None)
        if interactor is None:
            return
        upd = getattr(interactor, "update_config", None)
        if callable(upd):
            try:
                await _maybe_await(upd(getattr(self, "comment_interact_config", None)))
            except Exception as exc:
                logger.debug("[%s] douyin_comment_interactor.update_config failed: %s", PLUGIN_NAME, exc)
        try:
            if self._douyin_comment_enabled():
                start_fn = getattr(interactor, "start", None)
                if callable(start_fn):
                    await _maybe_await(start_fn())
            else:
                stop_fn = getattr(interactor, "stop", None)
                if callable(stop_fn):
                    await _maybe_await(stop_fn())
        except Exception as exc:
            logger.warning("[%s] Douyin comment interactor start/stop failed: %s", PLUGIN_NAME, exc)

    async def _stop_douyin_comment_interactor(self) -> None:
        interactor = getattr(self, "douyin_comment_interactor", None)
        stop_fn = getattr(interactor, "stop", None) if interactor is not None else None
        if callable(stop_fn):
            try:
                await _maybe_await(stop_fn())
            except Exception as exc:
                logger.warning("[%s] Error stopping Douyin comment interactor: %s", PLUGIN_NAME, exc)

    async def initialize(self) -> None:
        """Initialize legacy migration, SQLite store, Douyin + Bilibili stacks, adapters, and Web API."""
        self.data_dir = self._resolve_data_dir()
        self.data_dir.mkdir(parents=True, exist_ok=True)

        # Idempotent one-shot migration from legacy astrbot_plugin_douyin_watch
        try:
            legacy_dir = self.data_dir.parent / LEGACY_PLUGIN_NAME
            mig = migrate_legacy_douyin_data(legacy_dir, self.data_dir)
            if mig.get("migrated"):
                logger.info(
                    "[%s] Migrated legacy douyin_watch data: profile=%s peer_map=%s videos=%d",
                    PLUGIN_NAME,
                    mig.get("browser_profile_copied"),
                    mig.get("peer_map_copied"),
                    mig.get("videos_imported", 0),
                )
        except Exception as exc:
            logger.warning("[%s] Legacy douyin_watch migration warning: %s", PLUGIN_NAME, exc)

        self.watch_config = build_watch_config(self.config, data_dir=self.data_dir)
        configure_ffmpeg_concurrency(self.watch_config.max_ffmpeg_concurrency)
        self.reactive_config = ReactiveConfig.from_plugin_config(self.config)
        self.proactive_config = ProactiveConfig.from_plugin_config(self.config)
        self.bridge_config = CompanionBridgeConfig.from_plugin_config(self.config)
        self.role_gate_config = RoleGateConfig.from_plugin_config(self.config)

        db_path = self.data_dir / "video_watch.sqlite3"
        self.store = WatchStore(db_path)
        await self.store.initialize()
        self.usage_recorder = TokenUsageRecorder(self.store)
        set_active_usage_recorder(self.usage_recorder)
        try:
            await self.store.prune_and_rollup_token_usage()
            await self.usage_recorder.refresh_companion_summary()
        except Exception as exc:
            logger.debug(
                "[%s] Startup token usage rollup/summary warm skipped: %s",
                PLUGIN_NAME,
                exc,
            )

        # 1. Douyin stack (HTTP fast-path + ONE shared Patchright/Edge manager)
        self.http_transport = HttpFastTransport(self.watch_config)
        self.shared_browser = SharedBrowserManager(self.watch_config)
        try:
            await self.shared_browser.check_login_session(launch_if_needed=False)
        except Exception as exc:
            logger.debug(
                "[%s] Startup silent Douyin cookie cache restore skipped: %s",
                PLUGIN_NAME,
                exc,
            )
        self.dm_client = DouyinDmClient(self.shared_browser, self.watch_config)
        self.browser_transport = BrowserXhrTransport(
            self.watch_config, shared_browser=self.shared_browser
        )
        bind_shared_runtime(
            self.shared_browser,
            self.dm_client,
            watch_config=self.watch_config,
            temp_dir=self.data_dir / "tmp",
            peer_map_path=self.data_dir / "dm_peer_map.json",
        )

        # 2. Bilibili stack (100% pure HTTP for auth, HD video, AI subtitles, popular & search;
        #    Bilibili DM platform adapter retired in v1.1.0 so AstrBot never spawns bilibili_main)
        self.bili_risk_hub = BilibiliRiskHub(
            store=self.store,
            config=self.watch_config,
            alert_callback=self._send_bili_risk_owner_alert,
        )
        try:
            await self.bili_risk_hub.load_persisted_state()
        except Exception as exc:
            logger.debug("[%s] Startup BilibiliRiskHub state restore skipped: %s", PLUGIN_NAME, exc)
        self.bili_auth = BilibiliAuthManager(self.data_dir, config=self.watch_config)
        self.bili_http_client = BilibiliHttpClient(
            self.bili_auth,
            self.watch_config,
            risk_hub=self.bili_risk_hub,
        )
        self.bili_comment_client = BilibiliCommentClient(
            self.bili_auth,
            self.watch_config,
            risk_hub=self.bili_risk_hub,
        )
        self.bili_dm_client = None
        self._reattach_live_platform_adapters()

        # 3. Unified multimodal engine, decision client, companion bridge, role gate, topic synthesizer, reactive, proactive & comment interactor
        self.comment_interact_config = CommentInteractConfig.from_plugin_config(self.config)
        self.topic_digest_config = TopicDigestConfig.from_plugin_config(self.config)
        self.media_cache = LocalMediaCache(self.data_dir / "cache" / "media")
        self.decision_client = AstrBotDecisionClient(self.context, self.watch_config)
        self.understand_engine = VideoUnderstandingEngine(
            self.context, self.watch_config, media_cache=self.media_cache
        )
        self.bridge = CompanionBridge(self.context, self.bridge_config)
        role_gate_kwargs: dict[str, Any] = {
            "bridge": self.bridge,
            "context": self.context,
            "config": self.role_gate_config,
        }
        try:
            _rg_params = inspect.signature(RoleBrowseGate.__init__).parameters
            if "risk_hub" in _rg_params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in _rg_params.values()
            ):
                role_gate_kwargs["risk_hub"] = self.bili_risk_hub
        except (TypeError, ValueError):
            pass
        self.role_gate = RoleBrowseGate(**role_gate_kwargs)
        self.topic_synthesizer = TopicDigestSynthesizer(
            self.store,
            self.context,
            self.topic_digest_config,
        )
        self.extension_api = VideoExtensionAPI(PLUGIN_VERSION, self.bridge)

        self.reactive = VideoWatchService(
            context=self.context,
            http_transport=self.http_transport,
            browser_transport=self.browser_transport,
            bili_http_client=self.bili_http_client,
            understand_engine=self.understand_engine,
            store=self.store,
            watch_config=self.watch_config,
            reactive_config=self.reactive_config,
            thumb_cache_dir=self.data_dir / "cache" / "thumbs",
            media_cache=self.media_cache,
        )
        self.reactive.bridge = self.bridge  # type: ignore[attr-defined]
        self.reactive.topic_synthesizer = self.topic_synthesizer  # type: ignore[attr-defined]

        self.comment_verifier = CommentVisibilityVerifier(
            self.bili_comment_client,
            store=self.store,
            risk_hub=self.bili_risk_hub,
        )
        proactive_kwargs: dict[str, Any] = {
            "http_transport": self.http_transport,
            "browser_transport": self.browser_transport,
            "bili_http_client": self.bili_http_client,
            "watch_service": self.reactive,
            "bridge": self.bridge,
            "store": self.store,
            "watch_config": self.watch_config,
            "proactive_config": self.proactive_config,
            "dm_client": self.dm_client,
            "bili_dm_client": None,
            "bili_comment_client": self.bili_comment_client,
            "comment_verifier": self.comment_verifier,
            "role_gate": self.role_gate,
        }
        try:
            _pro_params = inspect.signature(ProactiveBrowseOrchestrator.__init__).parameters
            if "risk_hub" in _pro_params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in _pro_params.values()
            ):
                proactive_kwargs["risk_hub"] = self.bili_risk_hub
        except (TypeError, ValueError):
            pass
        self.proactive = ProactiveBrowseOrchestrator(**proactive_kwargs)
        self.proactive.topic_synthesizer = self.topic_synthesizer  # type: ignore[attr-defined]

        interactor_kwargs: dict[str, Any] = {
            "comment_client": self.bili_comment_client,
            "watch_service": self.reactive,
            "bridge": self.bridge,
            "role_gate": self.role_gate,
            "store": self.store,
            "config": self.comment_interact_config,
            "context": self.context,
        }
        try:
            _ci_params = inspect.signature(BilibiliCommentInteractor.__init__).parameters
            has_ci_varkw = any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in _ci_params.values()
            )
            if "comment_verifier" in _ci_params or has_ci_varkw:
                interactor_kwargs["comment_verifier"] = self.comment_verifier
            if "risk_hub" in _ci_params or has_ci_varkw:
                interactor_kwargs["risk_hub"] = self.bili_risk_hub
        except (TypeError, ValueError):
            interactor_kwargs["comment_verifier"] = self.comment_verifier
        self.comment_interactor = BilibiliCommentInteractor(**interactor_kwargs)
        if getattr(self.comment_interactor, "comment_verifier", None) is None:
            self.comment_interactor.comment_verifier = self.comment_verifier  # type: ignore[attr-defined]
        self._build_douyin_comment_stack()
        self._attach_decision_client()
        self._attach_bili_risk_hub()

        # 4. Mount built-in AstrBot Dashboard Web API
        self.web_api = VideoWatchWebAPI(self)
        mounted_routes = self.web_api.register()
        # Mobile preview is public. Never derive it from the dashboard owner's login.
        guest = BilibiliAuthManager(None, config=self.watch_config)
        self._preview_client = BilibiliHttpClient(guest, self.watch_config)
        self.cep_hub = CepMobileHubAdapter(
            self.bridge,
            bili_http_client=self._preview_client,
            http_transport=self.http_transport,
            is_active=lambda: self.store is not None,
        )
        if self.bridge_config.prefer_private_companion:
            self.cep_hub.register()
            self.cep_hub.schedule_retry_if_needed()

        if self.proactive_config.auto_browse_enabled:
            self.proactive.start()
        if self.comment_interact_config.enabled:
            self.comment_interactor.start()
        if self._douyin_comment_enabled():
            await self._sync_douyin_comment_interactor()
        self._start_bili_cookie_refresh_loop()

        logger.info(
            "[%s] v%s initialized (data_dir=%s, web_routes=%d, auto_browse=%s, comment_interact=%s, role_gate=%s, qq=%s, bili_qq=%s, douyin=%s)",
            PLUGIN_NAME,
            PLUGIN_VERSION,
            self.data_dir,
            mounted_routes,
            self.proactive_config.auto_browse_enabled,
            self.comment_interact_config.enabled,
            self.role_gate_config.gate_mode,
            self.proactive_config.qq_share_mode,
            self.proactive_config.bilibili_qq_share_mode,
            self.proactive_config.douyin_share_mode,
        )

    def _attach_decision_client(self) -> None:
        """Attach the shared AstrBotDecisionClient instance onto all Stage-2 consumer components."""
        dc = getattr(self, "decision_client", None)
        if dc is None:
            return
        for attr in (
            "role_gate",
            "proactive",
            "reactive",
            "understand_engine",
            "comment_interactor",
            "douyin_comment_interactor",
        ):
            comp = getattr(self, attr, None)
            if comp is not None:
                setattr(comp, "decision_client", dc)

    async def apply_config_update(self) -> None:
        """Hot-apply config edits saved via Dashboard Web API without restarting AstrBot."""
        if self.data_dir is None:
            return
        prev_proxy = (
            (self.watch_config.proxy_url, self.watch_config.respect_env_proxy)
            if self.watch_config is not None
            else None
        )
        prev_cdp_url = (
            str(self.watch_config.browser_cdp_url or "")
            if self.watch_config is not None
            else None
        )
        prev_bili_pool = (
            (
                self.watch_config.download_concurrency,
                self.watch_config.http_timeout_s,
                self.watch_config.download_timeout_s,
            )
            if self.watch_config is not None
            else None
        )
        self.watch_config = build_watch_config(self.config, data_dir=self.data_dir)
        proxy_changed = prev_proxy is not None and prev_proxy != (
            self.watch_config.proxy_url,
            self.watch_config.respect_env_proxy,
        )
        cdp_changed = prev_cdp_url is not None and prev_cdp_url != str(
            self.watch_config.browser_cdp_url or ""
        )
        browser_endpoint_changed = proxy_changed or cdp_changed
        bili_pool_changed = prev_bili_pool is not None and prev_bili_pool != (
            self.watch_config.download_concurrency,
            self.watch_config.http_timeout_s,
            self.watch_config.download_timeout_s,
        )
        self.reactive_config = ReactiveConfig.from_plugin_config(self.config)
        self.proactive_config = ProactiveConfig.from_plugin_config(self.config)
        self.bridge_config = CompanionBridgeConfig.from_plugin_config(self.config)
        self.role_gate_config = RoleGateConfig.from_plugin_config(self.config)
        self.comment_interact_config = CommentInteractConfig.from_plugin_config(self.config)
        self.topic_digest_config = TopicDigestConfig.from_plugin_config(self.config)

        self.bridge.config = self.bridge_config
        cep_hub = getattr(self, "cep_hub", None)
        if cep_hub is not None:
            if self.bridge_config.prefer_private_companion:
                cep_hub.register()
                cep_hub.schedule_retry_if_needed()
            else:
                cep_hub.unregister()
        if self.role_gate is not None:
            self.role_gate.update_config(self.role_gate_config)
        if self.topic_synthesizer is not None:
            self.topic_synthesizer.update_config(self.topic_digest_config)
        elif self.store is not None:
            self.topic_synthesizer = TopicDigestSynthesizer(
                self.store, self.context, self.topic_digest_config
            )
        if self.understand_engine is not None:
            self.understand_engine.config = self.watch_config
        dc = getattr(self, "decision_client", None)
        if dc is not None:
            dc.update_config(self.watch_config)
        else:
            self.decision_client = AstrBotDecisionClient(self.context, self.watch_config)
        self._attach_decision_client()
        configure_ffmpeg_concurrency(self.watch_config.max_ffmpeg_concurrency)
        if self.http_transport is not None:
            self.http_transport.config = self.watch_config
            if proxy_changed:
                await self.http_transport.close()
        if self.browser_transport is not None:
            self.browser_transport.config = self.watch_config
            if browser_endpoint_changed:
                try:
                    await self.browser_transport.close()
                except Exception as exc:
                    logger.debug(
                        "[%s] Error closing browser_transport after proxy/CDP change: %s",
                        PLUGIN_NAME,
                        exc,
                    )
        risk_hub = getattr(self, "bili_risk_hub", None)
        if risk_hub is not None:
            risk_hub.update_config(self.watch_config)
        elif getattr(self, "store", None) is not None:
            self.bili_risk_hub = BilibiliRiskHub(
                store=self.store,
                config=self.watch_config,
                alert_callback=self._send_bili_risk_owner_alert,
            )
        if self.bili_auth is not None:
            self.bili_auth.config = self.watch_config
            if proxy_changed:
                await self.bili_auth.close()
        if self.bili_http_client is not None:
            self.bili_http_client.config = self.watch_config
            if proxy_changed or bili_pool_changed:
                await self.bili_http_client.close()
        preview = getattr(self, "_preview_client", None)
        if preview is not None:
            preview.config = preview.auth.config = self.watch_config
            if proxy_changed or bili_pool_changed:
                await preview.close()
                await preview.auth.close()
        if self.bili_comment_client is not None:
            self.bili_comment_client.config = self.watch_config
            if proxy_changed:
                await self.bili_comment_client.close()
        self._attach_bili_risk_hub()
        if self.shared_browser is not None:
            self.shared_browser.config = self.watch_config
            if browser_endpoint_changed:
                recycle_fn = getattr(self.shared_browser, "recycle", None)
                close_fn = getattr(self.shared_browser, "close", None)
                try:
                    if callable(recycle_fn):
                        await recycle_fn()
                    elif callable(close_fn):
                        await close_fn()
                except Exception as exc:
                    logger.debug(
                        "[%s] Error recycling shared_browser after proxy/CDP change: %s",
                        PLUGIN_NAME,
                        exc,
                    )
            if self.dm_client is not None:
                self.dm_client.config = self.watch_config
                if browser_endpoint_changed:
                    await self.dm_client.close()
                bind_shared_runtime(
                    self.shared_browser,
                    self.dm_client,
                    watch_config=self.watch_config,
                    temp_dir=self.data_dir / "tmp",
                    peer_map_path=self.data_dir / "dm_peer_map.json",
                )
        self._reattach_live_platform_adapters()
        if self.reactive is not None:
            self.reactive.watch_config = self.watch_config
            self.reactive.reactive_config = self.reactive_config
            self.reactive.bridge = self.bridge  # type: ignore[attr-defined]
            self.reactive.topic_synthesizer = self.topic_synthesizer  # type: ignore[attr-defined]
        if self.proactive is not None:
            self.proactive.watch_config = self.watch_config
            self.proactive.proactive_config = self.proactive_config
            self.proactive.role_gate = self.role_gate
            self.proactive.topic_synthesizer = self.topic_synthesizer  # type: ignore[attr-defined]
            if self.proactive_config.auto_browse_enabled and not self.proactive.is_running:
                self.proactive.start()
            elif not self.proactive_config.auto_browse_enabled and self.proactive.is_running:
                await self.proactive.stop()
        if self.comment_interactor is not None:
            self.comment_interactor.update_config(self.comment_interact_config)
            if self.comment_interact_config.enabled:
                self.comment_interactor.start()
            else:
                await self.comment_interactor.stop()
        if getattr(self, "douyin_comment_interactor", None) is None and self._douyin_comment_enabled():
            self._build_douyin_comment_stack()
        await self._sync_douyin_comment_interactor()

    async def terminate(self) -> None:
        """Unregister Web API routes, stop proactive & comment loops, and close all transports & SQLite cleanly."""
        self.room_media.close()
        cep_hub = getattr(self, "cep_hub", None)
        if cep_hub is not None:
            try:
                aclose_fn = getattr(cep_hub, "aclose", None)
                if callable(aclose_fn):
                    await aclose_fn()
                else:
                    cep_hub.unregister()
            except Exception as exc:
                logger.warning("[%s] Error closing CEP hub hooks: %s", PLUGIN_NAME, exc)
            self.cep_hub = None

        if self.web_api is not None:
            try:
                self.web_api.unregister()
            except Exception as exc:
                logger.warning("[%s] Error unregistering web API routes: %s", PLUGIN_NAME, exc)

        unbind_shared_runtime()

        if self.proactive is not None:
            try:
                await self.proactive.stop()
            except Exception as exc:
                logger.warning("[%s] Error stopping proactive task: %s", PLUGIN_NAME, exc)

        if self.comment_interactor is not None:
            try:
                await self.comment_interactor.stop()
            except Exception as exc:
                logger.warning("[%s] Error stopping comment interactor: %s", PLUGIN_NAME, exc)

        await self._stop_douyin_comment_interactor()

        await self._stop_bili_cookie_refresh_loop()

        if self.usage_recorder is not None:
            if get_active_usage_recorder() is self.usage_recorder:
                set_active_usage_recorder(None)
            self.usage_recorder = None

        for label, obj in (
            ("Douyin comment client", getattr(self, "douyin_comment_client", None)),
            ("Douyin DM client", self.dm_client),
            ("Douyin browser transport", self.browser_transport),
            ("Douyin shared browser", self.shared_browser),
            ("Douyin HTTP transport", self.http_transport),
            ("Public preview", getattr(self, "_preview_client", None)),
            ("Public preview session", getattr(getattr(self, "_preview_client", None), "auth", None)),
            ("Bilibili comment verifier", self.comment_verifier),
            ("Bilibili comment client", self.bili_comment_client),
            ("Bilibili HTTP client", self.bili_http_client),
            ("Bilibili auth manager", self.bili_auth),
            ("Local media cache", getattr(self, "media_cache", None)),
            ("SQLite store", self.store),
        ):
            if obj is not None and callable(getattr(obj, "close", None)):
                try:
                    await _maybe_await(obj.close())
                except Exception as exc:
                    logger.warning("[%s] Error closing %s: %s", PLUGIN_NAME, label, exc)

        logger.info("[%s] terminated cleanly", PLUGIN_NAME)

    def get_token_usage_summary(self) -> dict[str, Any]:
        """Read-only cross-plugin token usage snapshot (compatible with companion token_sources)."""
        rec = getattr(self, "usage_recorder", None)
        if rec is not None and callable(getattr(rec, "get_cached_companion_summary", None)):
            return rec.get_cached_companion_summary()
        return {
            "available": False,
            "display_name": "我会陪你刷视频",
            "totals": {},
            "by_provider": [],
            "by_task": [],
            "by_day": [],
            "by_day_provider": {},
            "by_day_task": {},
            "by_hour": [],
            "recent": [],
        }

    async def _ensure_initialized(self) -> None:
        if self.reactive is None or self.store is None:
            await self.initialize()

    async def refresh_digest(
        self,
        media_key: str,
        *,
        reason: str = "manual",
        force: bool = False,
    ) -> dict[str, Any]:
        """Re-watch and refresh a cached video digest, delegating cleanly to `reactive.refresh_digest`."""
        await self._ensure_initialized()
        cleaned = str(media_key or "").strip()
        if not cleaned:
            return {
                "ok": False,
                "updated": False,
                "media_key": "",
                "reason": "empty_media_key",
            }
        reactive_fn = getattr(self.reactive, "refresh_digest", None)
        if not callable(reactive_fn):
            return {
                "ok": False,
                "updated": False,
                "media_key": cleaned,
                "reason": "refresh_unavailable",
            }
        kwargs: dict[str, Any] = {}
        try:
            sig = inspect.signature(reactive_fn)
            has_varkw = any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            )
            if has_varkw or "reason" in sig.parameters:
                kwargs["reason"] = reason
            if has_varkw or "force" in sig.parameters:
                kwargs["force"] = bool(force)
        except (TypeError, ValueError):
            kwargs = {"reason": reason, "force": bool(force)}
        result = await reactive_fn(cleaned, **kwargs)
        if isinstance(result, Mapping):
            return dict(result)
        return {
            "ok": bool(result),
            "updated": bool(result),
            "media_key": cleaned,
            "result": result,
        }

    async def refresh_low_quality_digests(
        self,
        *,
        min_age_days: int | None = None,
        ttl_seconds: int | None = None,
        platform: str | None = None,
        max_refresh: int = 3,
        reason: str = "background_refresh",
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Prioritize and refresh aged low-quality digests via `reactive.refresh_low_quality_digests`."""
        await self._ensure_initialized()
        reactive_fn = getattr(self.reactive, "refresh_low_quality_digests", None)
        if not callable(reactive_fn):
            return {
                "ok": False,
                "dry_run": bool(dry_run),
                "selected_count": 0,
                "refreshed_count": 0,
                "skipped_count": 0,
                "failed_count": 0,
                "items": [],
                "reason": "refresh_unavailable",
            }
        eff_age = (
            max(0, int(min_age_days))
            if min_age_days is not None
            else (
                max(0, int(getattr(self.watch_config, "refresh_candidate_min_age_days", 7)))
                if self.watch_config is not None
                else 7
            )
        )
        result = await reactive_fn(
            min_age_days=eff_age,
            ttl_seconds=ttl_seconds,
            platform=platform,
            max_refresh=max(1, int(max_refresh)),
            reason=reason,
            dry_run=bool(dry_run),
        )
        return dict(result) if isinstance(result, Mapping) else {"ok": bool(result), "items": []}

    # ------------------------------------------------------------------
    # Issue #38: Non-blocking Inbound Video Card Hydration (priority=300000)
    # ------------------------------------------------------------------

    def _reactive_card_hydration_flags(self) -> tuple[bool, bool, bool]:
        """Return `(enabled, auto_inject_on_link, ignore_groups)` from live reactive/watch config."""
        reac_cfg = getattr(self, "reactive_config", None)
        watch_cfg = getattr(self, "watch_config", None)
        watch_enabled = bool(getattr(watch_cfg, "enabled", True)) if watch_cfg is not None else True
        if reac_cfg is not None:
            return (
                bool(watch_enabled and getattr(reac_cfg, "enable", True)),
                bool(getattr(reac_cfg, "auto_inject_on_link", True)),
                bool(getattr(reac_cfg, "ignore_groups", False)),
            )
        raw_cfg = getattr(self, "config", None)
        reac = raw_cfg.get("reactive") if isinstance(raw_cfg, Mapping) else {}
        reac_map = reac if isinstance(reac, Mapping) else {}
        return (
            bool(watch_enabled and reac_map.get("enable", True)),
            bool(reac_map.get("auto_inject_on_link", True)),
            bool(reac_map.get("ignore_groups", False)),
        )

    @_on_message_all_hook(priority=300000)
    async def on_message_hydrate_video_card(
        self,
        event: AstrMessageEvent,
    ) -> None:
        """Hydrate pure QQ video share cards (empty `message_str`) so AstrBot & companion don't drop them.

        Strictly non-blocking: never calls `stop_event()`, never triggers `request_llm()`,
        never mutates `is_wake` / `is_at_or_wake_command`, and ignores non-video JSON cards.
        """
        if event is None:
            return
        enabled, auto_inject, ignore_groups = self._reactive_card_hydration_flags()
        if not enabled or not auto_inject:
            return
        if ignore_groups and _is_group_message_event(event):
            return
        if str(getattr(event, "message_str", "") or "").strip():
            return
        if _get_event_flag(event, "_vw_card_hydrated"):
            return

        refs = extract_media_refs_from_event(event)
        if not refs:
            return

        primary = refs[0]
        primary_url = str(primary.raw_url or "").strip()
        if not primary_url and primary.media_id:
            if primary.platform == "bilibili":
                primary_url = f"https://www.bilibili.com/video/{primary.media_id}"
            else:
                primary_url = f"https://www.douyin.com/video/{primary.media_id}"
        if not primary_url:
            return

        raw_title = extract_card_title_from_event(event, max_chars=80) or str(
            primary.title_hint or ""
        ).strip()
        clean_title = " ".join(raw_title.split()).strip()
        if len(clean_title) > 80:
            clean_title = clean_title[:79].rstrip() + "…"
        hydrated_text = (
            f"[分享视频卡片：{clean_title}] {primary_url}"
            if clean_title
            else f"[分享视频卡片] {primary_url}"
        )

        try:
            event.message_str = hydrated_text
        except Exception:
            return

        msg_obj = getattr(event, "message_obj", None)
        if msg_obj is not None:
            if hasattr(msg_obj, "message_str"):
                try:
                    msg_obj.message_str = hydrated_text
                except Exception:
                    pass
            msg_list = getattr(msg_obj, "message", None)
            if isinstance(msg_list, list):
                msg_list.append(_make_plain_component(hydrated_text))

        _set_event_flag(event, "_vw_card_hydrated", True)
        logger.debug(
            "[%s] Hydrated pure video share card (%s:%s) into event.message_str",
            PLUGIN_NAME,
            primary.platform,
            primary.media_id or "shortlink",
        )

    # ------------------------------------------------------------------
    # Reactive LLM Request Hook (priority=100000: after private_companion 250000)
    # ------------------------------------------------------------------

    @filter.on_llm_request(priority=100000)
    async def on_llm_request_video(
        self,
        event: AstrMessageEvent,
        req: ProviderRequest,
    ) -> None:
        """Automatically watch Douyin & Bilibili links/cards and inject grounded context."""
        if self.reactive is None:
            return
        await self.reactive.handle_llm_request(event, req)

    # ------------------------------------------------------------------
    # Unified LLM Tools
    # ------------------------------------------------------------------

    async def _build_watch_tool_result(
        self,
        event: AstrMessageEvent,
        result: WatchResult,
    ) -> Any:
        digest = result.digest
        canonical_url = digest.share_url or (
            f"https://www.bilibili.com/video/{digest.media_id}"
            if digest.platform == "bilibili"
            else f"https://www.douyin.com/video/{digest.media_id}"
        )
        text = (
            f"{digest.to_prompt_block(max_chars=2200)}\n"
            f"原链接：{canonical_url}"
            + ("（命中缓存）" if result.from_cache else "")
        )

        if (
            self.reactive_config.inject_keyframes_to_chat
            and result.thumb_paths
            and self._chat_supports_images(event)
        ):
            try:
                from mcp.types import CallToolResult, ImageContent, TextContent

                contents: list[Any] = [TextContent(type="text", text=text)]
                for thumb in result.thumb_paths[: min(2, self.reactive_config.max_chat_keyframes)]:
                    try:
                        raw = await asyncio.to_thread(thumb.read_bytes)
                        if raw:
                            contents.append(
                                ImageContent(
                                    type="image",
                                    data=base64.b64encode(raw).decode("ascii"),
                                    mimeType="image/jpeg",
                                )
                            )
                    except OSError:
                        continue
                if len(contents) > 1:
                    return CallToolResult(content=contents)
            except ImportError:
                pass
        return text

    @_on_astrbot_loaded_hook()
    async def on_astrbot_loaded(self) -> None:
        """Mark AstrBot core providers ready so lazy provider lookups can run without boot warnings."""
        self._astrbot_loaded = True

    def _chat_supports_images(self, event: AstrMessageEvent) -> bool:
        if not host_chat_providers_ready(self.context, astrbot_loaded=self._astrbot_loaded):
            return True
        umo = getattr(event, "unified_msg_origin", None)
        getter = getattr(self.context, "get_using_provider", None)
        if callable(getter):
            try:
                prov = getter(umo=umo)
                if prov is not None:
                    return provider_supports_image(prov)
            except Exception:
                pass
        return True

    @filter.llm_tool(name="video_watch")
    async def video_watch(
        self,
        event: AstrMessageEvent,
        url: str,
        depth: str = "standard",
    ) -> Any:
        """观看并解读一条指定的抖音或哔哩哔哩（B站）视频/图文作品（支持短链、长链、分享文案、BV号、av号或作品ID），返回真实看过的画面、口播/字幕、配乐、弹幕与热评摘要。

        Args:
            url(string): 抖音或 B 站视频/图文链接、分享文案、BV号（如 BV1...）或数字作品 ID
            depth(string): 分析深度，可选 lean（极速）、standard（默认均衡）、deep（深度细节）
        """
        await self._ensure_initialized()
        assert self.reactive is not None
        cleaned_depth: AnalysisDepth = (
            depth.strip().lower()
            if isinstance(depth, str) and depth.strip().lower() in VALID_ANALYSIS_DEPTHS
            else "standard"
        )  # type: ignore[assignment]
        try:
            result = await self.reactive.watch_ref(
                url,
                depth=cleaned_depth,
                source_channel="llm_tool",
                collect_thumbs=True,
            )
            return await self._build_watch_tool_result(event, result)
        except Exception as exc:
            logger.warning("[%s] video_watch tool failed: %s", PLUGIN_NAME, exc)
            return f"观看该视频作品失败：{exc}"

    @filter.llm_tool(name="video_hot")
    async def video_hot(
        self,
        event: AstrMessageEvent,
        platform: str = "all",
        limit: int = 10,
    ) -> str:
        """获取当前抖音实时热搜榜与/或哔哩哔哩（B站）热门榜（纯 HTTP 极速拉取，不依赖浏览器）。

        Args:
            platform(string): 平台范围，可选 all（双平台）、douyin（仅抖音）、bilibili（仅B站）
            limit(number): 每个平台返回的条数（1 到 20，默认 10）
        """
        await self._ensure_initialized()
        return await self._format_hot_report(platform=platform, limit=limit)

    @filter.llm_tool(name="video_browse")
    async def video_browse(
        self,
        event: AstrMessageEvent,
        keyword: str = "",
        platform: str = "all",
        limit: int = 5,
    ) -> str:
        """浏览抖音推荐流、B 站热门榜或按关键词跨平台搜索视频候选列表（B站纯 HTTP，抖音按需用隐身浏览器且受熔断保护）。

        Args:
            keyword(string): 可选搜索关键词；留空时拉取推荐流或热门榜
            platform(string): 平台范围，可选 all（双平台）、douyin（仅抖音）、bilibili（仅B站）
            limit(number): 返回的最大候选视频数（1 到 15，默认 5）
        """
        await self._ensure_initialized()
        return await self._format_browse_candidates(keyword=keyword, platform=platform, limit=limit)

    async def video_selftest(self, event: AstrMessageEvent | None = None) -> str:
        """运行视频观看插件双平台（抖音 + B站）全链路非破坏性自检（已移出常驻 LLM 工具以节省每轮 Tool Schema Token，保留 /video selftest 与面板按钮）。"""
        await self._ensure_initialized()
        data = await self.run_structured_selftest()
        return str(data["summary_text"])

    # ------------------------------------------------------------------
    # Read-Only Bilibili Media Headers & Cookie Facade (for Companion Together)
    # ------------------------------------------------------------------

    def _start_bili_cookie_refresh_loop(self) -> None:
        """Start lightweight background Bilibili RSA-OAEP cookie health & silent rotation loop."""
        if self._bili_cookie_task is not None and not self._bili_cookie_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._bili_cookie_task = loop.create_task(
            self._bili_cookie_refresh_loop(),
            name="video_watch_bili_cookie_refresh",
        )

    async def _stop_bili_cookie_refresh_loop(self) -> None:
        """Cancel and await the background Bilibili cookie refresh loop cleanly."""
        task = self._bili_cookie_task
        self._bili_cookie_task = None
        if task is None:
            return
        if not task.done():
            task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.debug(
                "[%s] Background Bilibili cookie refresh task shutdown warning: %s",
                PLUGIN_NAME,
                type(exc).__name__,
            )

    async def _bili_cookie_refresh_loop(self) -> None:
        """Periodically verify Bilibili cookie health and silently rotate via RSA-OAEP when needed."""
        try:
            auth = self.bili_auth
            base_delay = max(0.0, float(self._bili_cookie_startup_delay_s))
            need_now = bool(
                auth is not None
                and auth.is_logged_in()
                and auth.has_refresh_token()
                and auth.get_account_info().need_refresh
            )
            initial_delay = base_delay if need_now else (base_delay * 5.0)
            if initial_delay > 0.0:
                await asyncio.sleep(initial_delay)

            while True:
                auth = self.bili_auth
                interval_s = max(60.0, float(self._bili_cookie_check_interval_s))
                if auth is not None and auth.is_logged_in() and auth.has_refresh_token():
                    try:
                        res = await auth.maybe_auto_refresh(
                            force_probe=False,
                            probe_cooldown_s=interval_s,
                        )
                        if res.get("refreshed"):
                            logger.info(
                                "[%s] Bilibili cookie silently rotated via RSA-OAEP (need_refresh=False)",
                                PLUGIN_NAME,
                            )
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        logger.debug(
                            "[%s] Background Bilibili cookie health check failed softly: %s",
                            PLUGIN_NAME,
                            type(exc).__name__,
                        )
                await asyncio.sleep(interval_s)
        except asyncio.CancelledError:
            return

    def _headers(self) -> dict[str, str]:
        """Legacy consumers are anonymous. Only the provider can use login headers."""
        auth = self.bili_auth
        if auth is None:
            return {}
        public = auth.get_media_headers(include_auth=False)
        return {k: public[k] for k in ("User-Agent", "Referer", "Accept", "Accept-Language") if k in public}

    async def check_cookie(self, *, auto_refresh: bool = True) -> tuple[bool, str]:
        """Bilibili session health check facade with optional silent RSA-OAEP auto-refresh."""
        await self._ensure_initialized()
        auth = self.bili_auth
        if auth is None or not auth.is_logged_in():
            return False, "not_logged_in"
        try:
            health = await auth.check_cookie_health(
                auto_refresh=bool(auto_refresh and auth.has_refresh_token())
            )
        except Exception as exc:
            logger.debug("Bilibili cookie facade health check failed: %s", type(exc).__name__)
            return False, f"error:{type(exc).__name__}"
        if not health.get("ok"):
            return False, str(health.get("reason") or "invalid")
        if health.get("need_refresh") and auth.has_refresh_token():
            return False, "need_refresh"
        return True, str(health.get("reason") or "ok")

    async def refresh_cookie(self) -> tuple[bool, str]:
        """Silent Bilibili cookie rotation facade (never logs credentials)."""
        await self._ensure_initialized()
        auth = self.bili_auth
        if auth is None:
            return False, "auth_unavailable"
        try:
            res = await auth.refresh_cookies()
        except Exception as exc:
            logger.debug("Bilibili cookie facade refresh failed: %s", type(exc).__name__)
            return False, f"error:{type(exc).__name__}"
        return bool(res.get("ok")), str(res.get("reason") or "unknown")

    async def get_bilibili_media_headers(
        self,
        *,
        auto_refresh: bool = True,
    ) -> dict[str, str]:
        """Keep the old signature without transferring credentials or triggering login refresh."""
        return self._headers()

    def get_bilibili_room_binding(self, *, context: dict) -> dict | None:
        return self.room_media.binding(context)

    async def resolve_bilibili_room_playurl(
        self, *, context: dict, binding_id: str, revision: int, params: dict
    ) -> dict | None:
        return await self.room_media.resolve(
            context=context, binding_id=binding_id, revision=revision, params=params,
        )

    def laya_gate_status_snapshot(self) -> dict[str, Any]:
        """Read-only duck-typed snapshot for ``private_companion`` Laya Control Center.

        Strictly side-effect-free and secret-free; works even before full async boot.
        """
        raw_cfg = getattr(self, "config", None)
        cfg_map = raw_cfg if isinstance(raw_cfg, Mapping) else {}
        dec_cfg = cfg_map.get("decision") if isinstance(cfg_map.get("decision"), Mapping) else {}
        rg_cfg = cfg_map.get("role_gate") if isinstance(cfg_map.get("role_gate"), Mapping) else {}

        provider_id = str(dec_cfg.get("provider_id") or "").strip()
        raw_scenes = dec_cfg.get("enabled_scenes")
        if isinstance(raw_scenes, (list, tuple)):
            seen: set[str] = set()
            enabled_scenes: list[str] = []
            for item in raw_scenes:
                sc = str(item or "").strip().lower()
                if sc in VALID_DECISION_SCENES and sc not in seen:
                    seen.add(sc)
                    enabled_scenes.append(sc)
        else:
            enabled_scenes = list(ALL_DECISION_SCENES)

        dc = getattr(self, "decision_client", None)
        if dc is not None and not provider_id:
            provider_id = str(getattr(dc, "configured_provider_id", "") or "").strip()

        explicitly_off = provider_id.lower() in OFF_PROVIDER_SENTINELS
        effective_provider_id = ""
        if explicitly_off:
            provider_active = False
        elif provider_id:
            provider_active = True
            effective_provider_id = provider_id
        else:
            provider_active = False
            if dc is not None:
                resolve_fn = getattr(dc, "resolve_provider", None)
                inspect_fn = getattr(dc, "inspect_catalog", None)
                if callable(resolve_fn):
                    try:
                        resolved = resolve_fn()
                        if isinstance(resolved, tuple) and resolved:
                            eff_id = str(resolved[0] or "").strip()
                            eff_inst = resolved[1] if len(resolved) > 1 else None
                            info = (
                                resolved[2]
                                if len(resolved) > 2 and isinstance(resolved[2], Mapping)
                                else {}
                            )
                            if eff_id and (eff_inst is not None or bool(info.get("available", True))):
                                effective_provider_id = eff_id
                                provider_active = True
                            elif bool(info.get("available")):
                                effective_provider_id = str(
                                    info.get("effective_decision_provider_id") or ""
                                ).strip()
                                provider_active = True
                    except Exception:
                        pass
                if not provider_active and callable(inspect_fn):
                    try:
                        catalog = inspect_fn()
                        if isinstance(catalog, Mapping):
                            eff_id = str(
                                catalog.get("effective_decision_provider_id") or ""
                            ).strip()
                            if bool(catalog.get("available")) or eff_id:
                                effective_provider_id = eff_id
                                provider_active = True
                    except Exception:
                        pass

        gate_mode = str(rg_cfg.get("gate_mode") or "auto").strip().lower()
        if gate_mode not in ("auto", "llm", "off"):
            gate_mode = "auto"

        return {
            "detected": True,
            "plugin_id": PLUGIN_NAME,
            "source": "live_snapshot",
            "decision_provider_id": provider_id,
            "effective_decision_provider_id": effective_provider_id,
            "decision_enabled_scenes": enabled_scenes,
            "decision_available_scenes": list(ALL_DECISION_SCENES),
            "decision_enabled": bool(provider_active and enabled_scenes),
            "role_gate_mode": gate_mode,
            "allow_silent_browse": bool(rg_cfg.get("allow_silent_browse", True)),
            "browse_only_when_shareable": bool(rg_cfg.get("browse_only_when_shareable", False)),
            "config_path": "decision.provider_id",
            "deep_link": "?config_path=decision.provider_id",
        }

    async def update_laya_gate_settings(self, updates: Mapping[str, Any]) -> dict[str, Any]:
        """Safely update decision / role_gate Laya settings and return fresh status snapshot."""
        req = dict(updates or {})

        dec_patch: dict[str, Any] = {}
        rg_patch: dict[str, Any] = {}

        if "decision_provider_id" in req or "provider_id" in req:
            raw_pid = req.get("decision_provider_id", req.get("provider_id"))
            dec_patch["provider_id"] = str(raw_pid or "").strip()

        if "decision_enabled_scenes" in req or "enabled_scenes" in req:
            raw_scenes = req.get("decision_enabled_scenes", req.get("enabled_scenes"))
            if isinstance(raw_scenes, (list, tuple)):
                seen: set[str] = set()
                cleaned: list[str] = []
                for item in raw_scenes:
                    sc = str(item or "").strip().lower()
                    if sc in VALID_DECISION_SCENES and sc not in seen:
                        seen.add(sc)
                        cleaned.append(sc)
                dec_patch["enabled_scenes"] = cleaned

        if "role_gate_mode" in req or "gate_mode" in req:
            raw_mode = str(req.get("role_gate_mode", req.get("gate_mode")) or "").strip().lower()
            if raw_mode in ("auto", "llm", "off"):
                rg_patch["gate_mode"] = raw_mode

        if "allow_silent_browse" in req and isinstance(req["allow_silent_browse"], bool):
            rg_patch["allow_silent_browse"] = req["allow_silent_browse"]

        if "browse_only_when_shareable" in req and isinstance(req["browse_only_when_shareable"], bool):
            rg_patch["browse_only_when_shareable"] = req["browse_only_when_shareable"]

        patch: dict[str, dict[str, Any]] = {}
        if dec_patch:
            patch["decision"] = dec_patch
        if rg_patch:
            patch["role_gate"] = rg_patch

        if patch:
            web_api = getattr(self, "web_api", None)
            apply_patch = getattr(web_api, "_apply_config_patch", None) if web_api is not None else None
            if callable(apply_patch):
                await apply_patch(patch)
            else:
                target_cfg = getattr(self, "config", None)
                if not isinstance(target_cfg, Mapping):
                    target_cfg = {}
                    self.config = target_cfg
                for sec_name, sec_clean in patch.items():
                    existing = target_cfg.get(sec_name)
                    if not isinstance(existing, dict):
                        existing = {}
                        target_cfg[sec_name] = existing
                    existing.update(sec_clean)
                saver = getattr(target_cfg, "save_config", None)
                if callable(saver):
                    await asyncio.to_thread(saver)
                reloader = getattr(self, "apply_config_update", None)
                if callable(reloader):
                    res = reloader()
                    if inspect.isawaitable(res):
                        await res
        return self.laya_gate_status_snapshot()

    @filter.llm_tool(name="rewatch_video_segment")
    async def rewatch_video_segment(
        self,
        event: AstrMessageEvent,
        target: str,
        start_s: int | float | str,
        end_s: int | float | str,
        question: str,
    ) -> str:
        """回看并精查抖音或 B 站视频的指定时间片段（单次最多 180 秒），用于核实对方追问的画面细节或台词。

        Args:
            target(string): 抖音或 B 站视频链接、BV号、av号、作品ID或带平台前缀的标识（如 douyin:<id> / bilibili:<bvid>）
            start_s(number): 片段开始时间（支持秒数或 MM:SS，例如 30 或 00:30）
            end_s(number): 片段结束时间（支持秒数或 MM:SS，单次跨度上限 180 秒）
            question(string): 需要在这段画面/声音中确认的具体问题
        """
        await self._ensure_initialized()
        assert self.understand_engine is not None
        assert self.watch_config is not None

        cleaned = (target or "").strip()
        if not cleaned:
            return "请提供需要回看的抖音或 B 站视频链接、BV号或作品ID。"

        parsed_start = _parse_segment_timestamp(start_s)
        parsed_end = _parse_segment_timestamp(end_s)
        if parsed_start is None or parsed_end is None:
            return "时间片段参数格式无效（支持秒数或 MM:SS，例如 start_s=30、end_s=90 或 01:20），请重试。"

        raw_start = max(0, parsed_start)
        raw_end = max(0, parsed_end)
        if raw_start > raw_end:
            raw_start, raw_end = raw_end, raw_start
        s_sec = raw_start
        e_sec = max(s_sec + 1, raw_end)
        if e_sec - s_sec > 180:
            e_sec = s_sec + 180
        q_text = (question or "").strip() or "确认该片段的关键画面与声音细节"

        platform = "bilibili"
        lookup_target: Any = cleaned
        low_cleaned = cleaned.lower()

        if low_cleaned.startswith("douyin:"):
            raw_id = cleaned.split(":", 1)[1].strip()
            platform = "douyin"
            lookup_target = MediaRef(
                platform="douyin",
                media_id=raw_id if is_valid_aweme_id(raw_id) else None,
                raw_url=(
                    f"https://www.douyin.com/video/{raw_id}"
                    if is_valid_aweme_id(raw_id)
                    else raw_id
                ),
            )
        elif low_cleaned.startswith("bilibili:"):
            raw_id = cleaned.split(":", 1)[1].strip()
            platform = "bilibili"
            if is_valid_bvid(raw_id):
                lookup_target = MediaRef(
                    platform="bilibili",
                    media_id=raw_id,
                    raw_url=f"https://www.bilibili.com/video/{raw_id}",
                )
            elif is_valid_avid(raw_id):
                aid_val = int(raw_id[2:])
                lookup_target = MediaRef(
                    platform="bilibili",
                    media_id=f"av{aid_val}",
                    aid=aid_val,
                    raw_url=f"https://www.bilibili.com/video/av{aid_val}",
                )
            else:
                lookup_target = raw_id
        else:
            refs = extract_media_refs_from_text(cleaned)
            if refs:
                platform = refs[0].platform
                lookup_target = refs[0]
            elif is_valid_bvid(cleaned) or is_valid_avid(cleaned):
                platform = "bilibili"
            elif is_valid_aweme_id(cleaned):
                platform = "douyin"
                lookup_target = MediaRef(
                    platform="douyin",
                    media_id=cleaned,
                    raw_url=f"https://www.douyin.com/video/{cleaned}",
                )
            elif "douyin.com" in low_cleaned:
                platform = "douyin"
                lookup_target = MediaRef(platform="douyin", raw_url=cleaned)

        provider: Any = self.bili_http_client if platform == "bilibili" else self.http_transport
        if provider is None:
            return f"当前平台 {platform} 的视频拉取通道未就绪，无法回看片段。"

        try:
            if platform == "bilibili":
                media = await provider.fetch_media(
                    lookup_target,
                    include_comments=False,
                    include_subtitles=False,
                    include_danmaku=False,
                )
            else:
                resolved_ref: MediaRef
                if isinstance(lookup_target, MediaRef):
                    resolved_ref = lookup_target
                else:
                    resolved_ref = MediaRef(
                        platform="douyin",
                        media_id=cleaned if is_valid_aweme_id(cleaned) else "",
                        raw_url=cleaned,
                    )
                if not resolved_ref.media_id and callable(getattr(provider, "resolve_ref", None)):
                    try:
                        resolved_ref = await provider.resolve_ref(resolved_ref)
                    except Exception:
                        pass
                if self.reactive is not None and callable(
                    getattr(self.reactive, "_fetch_media_with_fallback", None)
                ):
                    media = await self.reactive._fetch_media_with_fallback(
                        resolved_ref,
                        include_comments=False,
                        comment_count=0,
                    )
                else:
                    media = await provider.fetch_media(
                        resolved_ref,
                        include_comments=False,
                        comment_count=0,
                    )
        except Exception as exc:
            logger.warning("[%s] rewatch_video_segment fetch_media failed: %s", PLUGIN_NAME, exc)
            return f"拉取视频信息失败，暂时无法回看该片段：{exc}"

        if media.media_type == "note":
            return "该作品是图文动态而非视频，无法按时间片段回看。"

        media_cache = getattr(self, "media_cache", None)
        cache_mkey = (
            make_media_key(
                media.platform,
                media.media_id,
                page=max(1, int(getattr(media, "page_num", 1) or 1)),
            )
            if media.media_id
            else media.media_key
        )
        rewatch_max_bytes = (
            -1
            if self.watch_config.max_download_bytes <= 0
            else max(self.watch_config.max_download_bytes, 40_000_000)
        )

        cached_video = media_cache.get(cache_mkey) if media_cache is not None else None
        if cached_video is not None:
            try:
                res = await self.understand_engine.inspect_video_segment(
                    cached_video,
                    media,
                    start_s=s_sec,
                    end_s=e_sec,
                    question=q_text,
                )
            except Exception as exc:
                logger.warning("[%s] rewatch_video_segment inspect failed: %s", PLUGIN_NAME, exc)
                return f"片段精查失败：{exc}"
        else:
            async with async_media_workdir(self.watch_config.temp_dir or None) as workdir:
                async def _do_rewatch_download(target_dir: Path) -> Path:
                    return await provider.download_video(
                        media,
                        target_dir / f"rewatch_{platform}_{media.media_id}.mp4",
                        max_bytes=rewatch_max_bytes,
                        prefer_lowbr=self.watch_config.prefer_lowbr,
                    )

                try:
                    if media_cache is not None:
                        video_path, _cache_hit = await media_cache.get_or_fetch(
                            cache_mkey,
                            _do_rewatch_download,
                            suffix=".mp4",
                            fallback_dir=workdir,
                        )
                    else:
                        video_path = await _do_rewatch_download(workdir)
                except Exception as exc:
                    logger.warning("[%s] rewatch_video_segment download failed: %s", PLUGIN_NAME, exc)
                    return f"下载视频流失败，无法回看 {s_sec}s-{e_sec}s 片段：{exc}"

                try:
                    res = await self.understand_engine.inspect_video_segment(
                        video_path,
                        media,
                        start_s=s_sec,
                        end_s=e_sec,
                        question=q_text,
                    )
                except Exception as exc:
                    logger.warning("[%s] rewatch_video_segment inspect failed: %s", PLUGIN_NAME, exc)
                    return f"片段精查失败：{exc}"

        finding = str(res.get("finding") or "uncertain")
        evidence = str(res.get("evidence") or "").strip()
        moments = res.get("moments") or []
        label_map = {
            "found": "已确认看到相关细节",
            "not_observed": "该片段内未观察到相关内容",
            "uncertain": "该片段内无法明确确认",
        }
        lines = [
            f"【视频片段回看 {s_sec}s-{e_sec}s】{media.title or media.media_id}",
            f"核实结果：{label_map.get(finding, finding)}",
        ]
        if evidence:
            lines.append(f"依据：{evidence}")
        for m in moments[:5]:
            if isinstance(m, Mapping):
                at_s = int(m.get("at") or 0)
                txt = str(m.get("text") or "").strip()
                if txt:
                    lines.append(f"- [{at_s // 60:02d}:{at_s % 60:02d}] {txt}")
        return "\n".join(lines)

    @filter.llm_tool(name="save_to_watchlist")
    async def save_to_watchlist(
        self,
        event: AstrMessageEvent,
        target: str,
        note: str = "",
    ) -> str:
        """将对方推荐的视频链接、BV号、UP主或主题存入待看备忘录（有效期可配置，支持设为永不过期），等有空刷视频时会优先观看。

        Args:
            target(string): 抖音/B站链接、BV号、av号、UP主昵称或想看的主题关键词
            note(string): 可选备注（记录对方为什么推荐、想重点看什么）
        """
        await self._ensure_initialized()
        assert self.store is not None

        cleaned = (target or "").strip()
        if not cleaned:
            return "请提供要存入待看备忘录的视频链接、BV号、UP主或主题。"

        platform = ""
        media_key = ""
        target_ref = cleaned
        title_hint = ""

        low_cleaned = cleaned.lower()
        if low_cleaned.startswith("douyin:"):
            raw_id = cleaned.split(":", 1)[1].strip()
            platform = "douyin"
            target_ref = f"https://www.douyin.com/video/{raw_id}" if is_valid_aweme_id(raw_id) else raw_id
            if is_valid_aweme_id(raw_id):
                media_key = make_media_key("douyin", raw_id)
        elif low_cleaned.startswith("bilibili:"):
            raw_id = cleaned.split(":", 1)[1].strip()
            platform = "bilibili"
            target_ref = (
                f"https://www.bilibili.com/video/{raw_id}"
                if (is_valid_bvid(raw_id) or is_valid_avid(raw_id))
                else raw_id
            )
            if is_valid_bvid(raw_id) or is_valid_avid(raw_id):
                media_key = make_media_key("bilibili", raw_id)
        else:
            refs = extract_media_refs_from_text(cleaned)
            if refs:
                ref = refs[0]
                platform = ref.platform
                target_ref = ref.canonical_url or ref.raw_url or cleaned
                if ref.media_id:
                    media_key = make_media_key(ref.platform, ref.media_id)
                title_hint = ref.title_hint or ""
            elif is_valid_bvid(cleaned) or is_valid_avid(cleaned):
                platform = "bilibili"
                media_key = make_media_key("bilibili", cleaned)
            elif is_valid_aweme_id(cleaned):
                platform = "douyin"
                media_key = make_media_key("douyin", cleaned)
            else:
                platform = "bilibili"
                title_hint = cleaned[:80]

        recommender = "user"
        get_name = getattr(event, "get_sender_name", None)
        if callable(get_name):
            try:
                nm = str(get_name() or "").strip()
                if nm:
                    recommender = nm[:40]
            except Exception:
                pass

        ttl_hours = (
            int(self.watch_config.watchlist_ttl_hours)
            if self.watch_config is not None
            else 72
        )
        ttl_seconds = 0 if ttl_hours <= 0 else ttl_hours * 3600
        if ttl_hours <= 0:
            ttl_label = "永不过期"
        elif ttl_hours % 24 == 0:
            ttl_label = f"{ttl_hours // 24} 天内有效"
        else:
            ttl_label = f"{ttl_hours} 小时内有效"

        item = await self.store.add_watchlist_item(
            target_ref,
            platform=platform,
            media_key=media_key,
            title_hint=title_hint,
            note=(note or "").strip()[:200],
            recommender=recommender,
            ttl_seconds=ttl_seconds,
        )
        return (
            f"已加入待看备忘录（#{item.id}，{ttl_label}）：{item.target_ref}"
            + (f"（备注：{item.note}）" if item.note else "")
            + "。下次有空刷视频时会优先看这条。"
        )

    @staticmethod
    def _match_topic_digests(
        topic_digests: list[dict[str, Any]],
        query: str,
        *,
        limit: int = 3,
    ) -> list[dict[str, Any]]:
        """Score and return stored cross-video topic digests matching `query`."""
        q_clean = " ".join(str(query or "").split()).strip().lower()
        if not q_clean or not topic_digests:
            return []
        tokens: set[str] = set()
        for tok in re.findall(r"[a-z0-9_]{2,}", q_clean):
            tokens.add(tok)
        for run in re.findall(r"[\u4e00-\u9fff]+", q_clean):
            if len(run) >= 2:
                tokens.add(run)
                for idx in range(len(run) - 1):
                    tokens.add(run[idx : idx + 2])
            elif len(run) == 1 and len(q_clean) == 1:
                tokens.add(run)

        scored: list[tuple[float, dict[str, Any]]] = []
        for td in topic_digests:
            topic = str(td.get("topic") or "").strip()
            summary = str(td.get("summary") or "").strip()
            bullets = [str(b).strip() for b in (td.get("bullets") or []) if str(b).strip()]
            topic_low = topic.lower()
            haystack = " ".join([topic_low, summary.lower(), " ".join(b.lower() for b in bullets)])
            score = 0.0
            if q_clean in topic_low or (topic_low and topic_low in q_clean):
                score += 3.0
            elif q_clean in haystack:
                score += 2.0
            if tokens:
                hits = sum(1 for tok in tokens if tok in haystack)
                if hits > 0:
                    score += hits / max(1, len(tokens))
            if score > 0.0:
                scored.append((score, td))
        scored.sort(key=lambda pair: (pair[0], float(pair[1].get("updated_at") or 0.0)), reverse=True)
        return [td for _, td in scored[: max(1, int(limit))]]

    @filter.llm_tool(name="search_watched")
    async def search_watched(
        self,
        event: AstrMessageEvent,
        query: str,
        platform: str = "all",
        top_k: int = 5,
    ) -> str:
        """从本地长期观看记忆（SQLite FTS5 全文索引、可选语义向量与跨视频主题整理）中检索以前看过的抖音或 B 站视频。

        Args:
            query(string): 要检索的关键词、主题、UP主昵称或视频里的画面/内容印象
            platform(string): 平台筛选，可选 all（双平台）、bilibili（仅B站）、douyin（仅抖音）
            top_k(number): 最多返回的相关视频条数（1 到 15，默认 5）
        """
        await self._ensure_initialized()
        assert self.store is not None

        cleaned_q = " ".join(str(query or "").split()).strip()
        if not cleaned_q:
            return "请提供要检索的关键词、主题、UP主或视频内容印象。"

        plat = str(platform or "all").strip().lower()
        if plat not in ("all", "bilibili", "douyin"):
            plat = "all"
        try:
            k = max(1, min(15, int(top_k or 5)))
        except (TypeError, ValueError):
            k = 5

        use_embedding = bool(
            self.watch_config is not None and self.watch_config.enable_embedding_search
        )
        emb_provider_id = (
            str(self.watch_config.embedding_provider_id or "").strip()
            if self.watch_config is not None
            else ""
        )
        embed_fn = (
            (
                lambda text: embed_text_fail_open(
                    self.context, text, provider_id=emb_provider_id
                )
            )
            if use_embedding
            else None
        )

        hits = await self.store.search_watched(
            cleaned_q,
            top_k=k,
            platform=plat,
            use_embedding=use_embedding,
            embed_fn=embed_fn,
        )

        matched_topics: list[dict[str, Any]] = []
        try:
            all_topics = await self.store.list_topic_digests(limit=15)
            matched_topics = self._match_topic_digests(all_topics, cleaned_q, limit=3)
        except Exception as exc:
            logger.debug("[%s] search_watched topic_digest lookup skipped: %s", PLUGIN_NAME, exc)

        if not hits and not matched_topics:
            return f"在已看视频记忆中暂未找到与「{cleaned_q}」相关的记录。"

        sections: list[str] = []
        if hits:
            lines = [f"【已看视频记忆检索：{cleaned_q}（命中 {len(hits)} 条）】"]
            for idx, item in enumerate(hits, start=1):
                plat_cn = "B站" if item.get("platform") == "bilibili" else "抖音"
                title = " ".join(str(item.get("title") or "").split()).strip() or item.get("media_id", "")
                author = str(item.get("author_name") or "").strip()
                meta_bits: list[str] = [plat_cn]
                if author:
                    meta_bits.append(f"@{author}")
                self_score = item.get("self_score")
                if self_score is not None:
                    try:
                        meta_bits.append(f"{float(self_score):.1f}分")
                    except (TypeError, ValueError):
                        pass
                if item.get("pinned"):
                    meta_bits.append("已置顶")
                lines.append(f"{idx}. [{' | '.join(meta_bits)}] 《{title[:90]}》")
                summary = " ".join(str(item.get("summary") or "").split()).strip()
                impression = " ".join(str(item.get("impression") or "").split()).strip()
                if summary:
                    lines.append(f"   摘要：{summary[:180]}")
                elif impression:
                    lines.append(f"   印象：{impression[:180]}")
                taste_reason = " ".join(str(item.get("taste_reason") or "").split()).strip()
                if taste_reason:
                    lines.append(f"   喜欢/印象理由：{taste_reason[:120]}")
                ref_bits = [str(item.get("media_key") or "")]
                share_url = str(item.get("share_url") or "").strip()
                if share_url:
                    ref_bits.append(share_url)
                lines.append("   参考：" + " | ".join(b for b in ref_bits if b))
            sections.append("\n".join(lines))

        if matched_topics:
            t_lines = ["【相关跨视频主题整理】"]
            for td in matched_topics:
                topic_name = str(td.get("topic") or "").strip()
                src_cnt = int(td.get("source_count") or len(td.get("media_keys") or []))
                t_sum = " ".join(str(td.get("summary") or "").split()).strip()
                t_lines.append(f"- 主题「{topic_name}」（综合 {src_cnt} 条视频）：{t_sum[:240]}")
                for bullet in (td.get("bullets") or [])[:3]:
                    b_txt = " ".join(str(bullet).split()).strip()
                    if b_txt:
                        t_lines.append(f"  · {b_txt[:140]}")
            sections.append("\n".join(t_lines))

        return "\n\n".join(sections)

    def _verify_owner_tool_event(self, event: AstrMessageEvent) -> tuple[bool, str]:
        """Verify that an owner-only LLM tool is invoked from the bound owner's private chat."""
        is_private = _is_strict_private_chat(event)
        sender_id = _extract_event_sender_id(event)
        umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
        is_admin = _is_event_admin(event)
        if not is_private:
            return False, "private_chat_required"
        if self.bridge is None:
            return False, "bridge_not_initialized"
        verify_fn = getattr(self.bridge, "verify_private_owner_access", None)
        if not callable(verify_fn):
            return False, "owner_verification_unavailable"
        try:
            allowed, reason = verify_fn(
                sender_id=sender_id,
                umo=umo,
                is_private=is_private,
                is_admin=is_admin,
            )
            return bool(allowed), str(reason or ("authorized" if allowed else "not_authorized_owner"))
        except Exception as exc:
            logger.warning("[%s] owner tool verification failed: %s", PLUGIN_NAME, exc)
            return False, "owner_verification_error"

    @staticmethod
    def _format_owner_denied_json(reason: str) -> str:
        clean_reason = str(reason or "not_authorized_owner").strip() or "not_authorized_owner"
        msg = _OWNER_TOOL_DENY_MESSAGES.get(
            clean_reason,
            "权限校验未通过，该操作仅限绑定主人在私聊中执行。",
        )
        return json.dumps(
            {
                "ok": False,
                "status": "denied",
                "reason": clean_reason,
                "message": msg,
            },
            ensure_ascii=False,
        )

    @filter.llm_tool(name="video_comment_at_owner")
    async def video_comment_at_owner(
        self,
        event: AstrMessageEvent,
        video: str = "",
        recent_days: int = 1,
        min_score: float = 0.0,
        comment: str = "",
        dry_run: bool = False,
    ) -> str:
        """从最近看过且喜欢的未分享 B 站视频中挑一条（或主人指定的已看 B 站视频），直接去 B 站评论区发表你的真实看法并真 @ 主人。仅限绑定主人的私聊对话中调用。

        Args:
            video(string): 可选，指定某条已看 B 站视频的 BV 号、链接、media_key 或标题关键词。显式指定时属于主人点名发评，默认不受配置自评分门槛限制（除非显式传入 min_score > 0），但仍严格校验真实已看、配额、去重与风控状态；留空则自动从最近看过且未分享的高分 B 站视频中挑选
            recent_days(number): 自动挑片时的时间范围天数（1 到 30，默认 1 表示本地今天）
            min_score(number): 最低喜好评分门槛（0 表示：自动挑片沿用插件配置门槛；显式指定 video 时默认不卡自评门槛，显式传正数则按该门槛严格校验）
            comment(string): 可选，直接指定要发在 B 站评论区的真实短评正文；留空则根据真实看片摘要自然生成（若想先预检资格避免白写短评，可先传 dry_run=true 且留空 comment）
            dry_run(boolean): 为 true 时仅试算挑片与拟发评论内容（也可用于前置校验资格），不真正调用 B 站发评接口
        """
        try:
            await self._ensure_initialized()
        except Exception as exc:
            logger.warning("[%s] video_comment_at_owner init failed: %s", PLUGIN_NAME, exc)
            return json.dumps(
                {
                    "ok": False,
                    "status": "error",
                    "reason": "init_failed",
                    "message": f"插件初始化失败：{exc}",
                },
                ensure_ascii=False,
            )

        allowed, deny_reason = self._verify_owner_tool_event(event)
        if not allowed:
            return self._format_owner_denied_json(deny_reason)

        if self.proactive is None:
            return json.dumps(
                {
                    "ok": False,
                    "status": "error",
                    "reason": "proactive_not_initialized",
                    "message": "主动刷片与分享模块尚未初始化。",
                },
                ensure_ascii=False,
            )

        cleaned_video = str(video or "").strip()
        try:
            days = max(1, min(30, int(float(recent_days))))
        except (TypeError, ValueError):
            days = 1
        eff_min_score: float | None
        try:
            parsed_score = float(min_score)
            eff_min_score = parsed_score if (math.isfinite(parsed_score) and parsed_score > 0.0) else None
        except (TypeError, ValueError):
            eff_min_score = None
        cleaned_comment = str(comment or "").strip()
        eff_dry_run = _coerce_tool_bool(dry_run)

        try:
            payload = await self.proactive.comment_at_owner_from_chat(
                video=cleaned_video,
                recent_days=days,
                min_score=eff_min_score,
                comment=cleaned_comment,
                dry_run=eff_dry_run,
                ignore_foreground_busy=True,
            )
            if isinstance(payload, Mapping):
                return json.dumps(dict(payload), ensure_ascii=False)
            return json.dumps(
                {"ok": True, "status": "ok", "result": str(payload)},
                ensure_ascii=False,
            )
        except Exception as exc:
            logger.warning("[%s] video_comment_at_owner failed: %s", PLUGIN_NAME, exc)
            return json.dumps(
                {
                    "ok": False,
                    "status": "error",
                    "reason": "tool_exception",
                    "message": f"B 站评论区 @ 主人失败：{exc}",
                },
                ensure_ascii=False,
            )

    @filter.llm_tool(name="video_proactive_browse")
    async def video_proactive_browse(
        self,
        event: AstrMessageEvent,
        keyword: str = "",
        platform: str = "all",
        channel: str = "all",
        dry_run: bool = False,
    ) -> str:
        """当主人在私聊里让你「去刷会儿视频 / 刷点喜欢的分享给我 / 去刷片并在 B 站评论区 @ 我」时立即调用，执行完整发现→看片→评分→按喜好门槛与角色门禁分享链路（支持 channel="none" 仅看片不分享，或 channel="bilibili" 仅走 B 站评论区 @）。仅限绑定主人的私聊对话中调用。

        Args:
            keyword(string): 可选，刷片主题或搜索关键词；留空则按角色兴趣与推荐流自然刷片
            platform(string): 刷片平台范围，可选 all（双平台）、bilibili（仅 B 站）、douyin（仅抖音）
            channel(string): 分享通道覆盖，可选 all（按配置）、qq（仅 QQ）、bilibili（仅 B 站/评论区 @）、douyin（仅抖音）、none（仅看片不外发分享）
            dry_run(boolean): 为 true 时演练运行（完成候选筛选与看片评分，不真正外发分享到任何通道）
        """
        try:
            await self._ensure_initialized()
        except Exception as exc:
            logger.warning("[%s] video_proactive_browse init failed: %s", PLUGIN_NAME, exc)
            return json.dumps(
                {
                    "ok": False,
                    "status": "error",
                    "reason": "init_failed",
                    "message": f"插件初始化失败：{exc}",
                },
                ensure_ascii=False,
            )

        allowed, deny_reason = self._verify_owner_tool_event(event)
        if not allowed:
            return self._format_owner_denied_json(deny_reason)

        if self.proactive is None:
            return json.dumps(
                {
                    "ok": False,
                    "status": "error",
                    "reason": "proactive_not_initialized",
                    "message": "主动刷片模块尚未初始化。",
                },
                ensure_ascii=False,
            )

        cleaned_kw = str(keyword or "").strip()
        cleaned_platform = str(platform or "all").strip().lower() or "all"
        if cleaned_platform not in _VALID_PROACTIVE_BROWSE_PLATFORMS:
            return json.dumps(
                {
                    "ok": False,
                    "status": "invalid_argument",
                    "reason": "invalid_platform",
                    "message": f"不支持的平台参数：{platform}（可选 all、bilibili、douyin）",
                },
                ensure_ascii=False,
            )
        cleaned_channel = str(channel or "all").strip().lower() or "all"
        if cleaned_channel not in _VALID_PROACTIVE_BROWSE_CHANNELS:
            return json.dumps(
                {
                    "ok": False,
                    "status": "invalid_argument",
                    "reason": "invalid_channel",
                    "message": f"不支持的分享通道参数：{channel}（可选 all、qq、bilibili、douyin、none）",
                },
                ensure_ascii=False,
            )
        eff_dry_run = _coerce_tool_bool(dry_run)

        try:
            result = await self.proactive.run_once(
                keyword=cleaned_kw,
                platform_filter=cleaned_platform,  # type: ignore[arg-type]
                channel_override=cleaned_channel,  # type: ignore[arg-type]
                dry_run=eff_dry_run,
                respect_min_gap=True,
                fail_fast_if_busy=True,
                bypass_browse_gate=True,
                ignore_foreground_busy=True,
                bypass_role_gate=False,
                is_background=False,
            )
            to_tool_dict = getattr(result, "to_tool_dict", None)
            if callable(to_tool_dict):
                payload = dict(to_tool_dict())
            elif callable(getattr(result, "to_dict", None)):
                payload = dict(result.to_dict())
            else:
                payload = {"ok": True, "status": "ok", "summary": str(result)}
            payload.setdefault("platform", cleaned_platform)
            payload.setdefault("keyword", cleaned_kw)
            payload.setdefault("channel", cleaned_channel)
            payload.setdefault("dry_run", eff_dry_run)
            return json.dumps(payload, ensure_ascii=False)
        except Exception as exc:
            logger.warning("[%s] video_proactive_browse failed: %s", PLUGIN_NAME, exc)
            return json.dumps(
                {
                    "ok": False,
                    "status": "error",
                    "reason": "tool_exception",
                    "message": f"主动刷片执行失败：{exc}",
                },
                ensure_ascii=False,
            )

    # ------------------------------------------------------------------
    # Shared Diagnostics, Hot & Browse Formatting
    # ------------------------------------------------------------------

    async def _format_hot_report(self, *, platform: str = "all", limit: int = 10) -> str:
        assert self.http_transport is not None
        plat = (platform or "all").strip().lower()
        if plat not in ("all", "douyin", "bilibili"):
            plat = "all"
        n = max(1, min(20, int(limit or 10)))
        sections: list[str] = []

        if plat in ("all", "douyin"):
            try:
                topics = await self.http_transport.fetch_hot_search(limit=n)
                if topics:
                    lines = ["【抖音实时热榜】"]
                    for idx, item in enumerate(topics, start=1):
                        hot_str = f"（热度 {item.hot_value:,}）" if item.hot_value > 0 else ""
                        label_str = f"[{item.label}] " if item.label else ""
                        lines.append(f"{idx}. {label_str}{item.word}{hot_str}")
                    sections.append("\n".join(lines))
            except Exception as exc:
                sections.append(f"【抖音实时热榜】获取失败：{exc}")

        if plat in ("all", "bilibili") and self.bili_http_client is not None:
            try:
                pop = await self.bili_http_client.fetch_popular(limit=n)
                if pop:
                    lines = ["【B站热门视频榜】"]
                    for idx, cand in enumerate(pop, start=1):
                        dur = f"{cand.duration_s:.0f}s" if cand.duration_s > 0 else "视频"
                        lines.append(
                            f"{idx}. [{dur}] @{cand.author_name}：{cand.title[:60]} | {cand.share_url}"
                        )
                    sections.append("\n".join(lines))
            except Exception as exc:
                sections.append(f"【B站热门视频榜】获取失败：{exc}")

        return "\n\n".join(sections) if sections else "当前未获取到热榜数据。"

    async def _format_browse_candidates(
        self,
        *,
        keyword: str = "",
        platform: str = "all",
        limit: int = 5,
    ) -> str:
        assert self.store is not None
        plat = (platform or "all").strip().lower()
        if plat not in ("all", "douyin", "bilibili"):
            plat = "all"
        n = max(1, min(15, int(limit or 5)))
        cleaned_kw = (keyword or "").strip()
        sections: list[str] = []

        if plat in ("all", "bilibili") and self.bili_http_client is not None:
            try:
                if cleaned_kw:
                    bili_cands = await self.bili_http_client.search_videos(cleaned_kw, limit=n)
                    header = f"【B站搜索候选：{cleaned_kw}】"
                else:
                    bili_cands = await self.bili_http_client.fetch_popular(limit=n)
                    header = "【B站热门视频候选】"
                if bili_cands:
                    lines = [header]
                    for idx, c in enumerate(bili_cands, start=1):
                        dur = f"{c.duration_s:.0f}s" if c.duration_s > 0 else c.media_type
                        title = (c.title or c.desc or "（无标题）").replace("\n", " ")[:85]
                        lines.append(f"{idx}. [{dur}] @{c.author_name}：{title} | {c.share_url}")
                    sections.append("\n".join(lines))
            except RateLimitError as exc:
                await self.store.open_circuit(
                    CIRCUIT_BILI_RATE_LIMIT,
                    str(exc),
                    cooldown_seconds=min(1800, self.proactive_config.captcha_cooldown_s),
                )
                sections.append(f"【B站】触发风控冷却：{exc}")
            except Exception as exc:
                sections.append(f"【B站】浏览暂不可用：{exc}")

        if plat in ("all", "douyin"):
            if self.browser_transport is None or self.watch_config is None or not self.watch_config.browser_enabled:
                if plat == "douyin":
                    sections.append("当前未启用抖音浏览器后端（browser.enable_browser_fallback=false）。")
            else:
                blocked = False
                for key in (CIRCUIT_BROWSER_CAPTCHA, CIRCUIT_BROWSER_LOGIN_WALL):
                    is_open, reason, remaining = await self.store.is_circuit_open(key)
                    if is_open:
                        sections.append(
                            f"【抖音】浏览器采集熔断冷却中（{key}，剩余约 {max(1, int(remaining // 60))} 分钟：{reason}）"
                        )
                        blocked = True
                        break
                if not blocked:
                    try:
                        if cleaned_kw:
                            dy_cands = await self.browser_transport.search_videos(cleaned_kw, limit=n)
                            header = f"【抖音搜索候选：{cleaned_kw}】"
                        else:
                            dy_cands = await self.browser_transport.browse_feed(limit=n)
                            header = "【抖音推荐流候选】"
                        if dy_cands:
                            lines = [header]
                            for idx, c in enumerate(dy_cands, start=1):
                                dur = f"{c.duration_s:.0f}s" if c.duration_s > 0 else c.media_type
                                title = (c.desc or c.title or "（无文案）").replace("\n", " ")[:85]
                                lines.append(
                                    f"{idx}. [{dur}] @{c.author_name or '未知作者'}：{title} | 赞 {c.stats.digg_count} | {c.share_url}"
                                )
                            sections.append("\n".join(lines))
                    except CaptchaError as exc:
                        await self.store.open_circuit(
                            CIRCUIT_BROWSER_CAPTCHA,
                            str(exc),
                            cooldown_seconds=self.proactive_config.captcha_cooldown_s,
                        )
                        sections.append(f"【抖音】触发安全验证，已自动熔断冷却（绝不绕过）：{exc}")
                    except LoginWallError as exc:
                        await self.store.open_circuit(
                            CIRCUIT_BROWSER_LOGIN_WALL,
                            str(exc),
                            cooldown_seconds=self.proactive_config.login_wall_cooldown_s,
                        )
                        sections.append(f"【抖音】触发登录墙拦截，已自动熔断冷却：{exc}")
                    except (BrowserUnavailableError, VideoTransportError) as exc:
                        sections.append(f"【抖音】浏览暂不可用：{exc}")

        if not sections:
            return "暂未获取到可用视频候选。"
        sections.append("提示：如需详细查看其中某条作品的画面与内容，请传入链接调用 video_watch。")
        return "\n\n".join(sections)

    async def run_structured_selftest(self) -> dict[str, Any]:
        """Run non-destructive health checks across Douyin, Bilibili, FFmpeg, VLM, Companion & SQLite."""
        assert self.http_transport is not None
        assert self.understand_engine is not None
        assert self.store is not None
        assert self.watch_config is not None

        checks: list[dict[str, Any]] = []
        lines: list[str] = [f"【{PLUGIN_NAME} v{PLUGIN_VERSION} 双平台全链路自检】"]

        # 1. Douyin HTTP fast-path
        dy_health = await self.http_transport.health_check()
        checks.append(
            {
                "name": "抖音 HTTP 极速通道",
                "ok": bool(dy_health.ok),
                "detail": dy_health.message,
                "latency_ms": round(float(dy_health.latency_ms), 1),
            }
        )
        lines.append(
            f"1. 抖音 HTTP 极速通道：[{'PASS' if dy_health.ok else 'FAIL'}] {dy_health.message} ({dy_health.latency_ms:.0f}ms)"
        )

        # 2. Bilibili HTTP fast-path (buvid + popular)
        if self.bili_http_client is not None:
            bi_health = await self.bili_http_client.health_check()
            checks.append(
                {
                    "name": "B站纯 HTTP 通道",
                    "ok": bool(bi_health.ok),
                    "detail": bi_health.message,
                    "latency_ms": round(float(bi_health.latency_ms), 1),
                }
            )
            lines.append(
                f"2. B站纯 HTTP 通道：[{'PASS' if bi_health.ok else 'FAIL'}] {bi_health.message} ({bi_health.latency_ms:.0f}ms)"
            )
        else:
            checks.append({"name": "B站纯 HTTP 通道", "ok": False, "detail": "未初始化", "latency_ms": 0.0})
            lines.append("2. B站纯 HTTP 通道：[WARN] 未初始化")

        # 3. FFmpeg / ffprobe
        t_ff = time.perf_counter()
        ffmpeg_bin, ffprobe_bin = find_ffmpeg_tools(
            self.watch_config.ffmpeg_path, self.watch_config.ffprobe_path
        )
        ff_ms = round((time.perf_counter() - t_ff) * 1000.0, 1)
        ff_ok = bool(ffmpeg_bin and ffprobe_bin)
        ff_detail = f"ffmpeg={'已找到' if ffmpeg_bin else '缺失'}, ffprobe={'已找到' if ffprobe_bin else '缺失'}"
        checks.append({"name": "FFmpeg 工具链", "ok": ff_ok, "detail": ff_detail, "latency_ms": ff_ms})
        lines.append(f"3. FFmpeg 工具链：[{'PASS' if ff_ok else 'WARN'}] {ff_detail}")

        # 4. Vision & Native Video providers
        vision_provs = self.understand_engine.select_vision_providers(require_audio=False)
        native_provs = self.understand_engine.select_native_video_providers()
        vision_ids = [pid for pid, _ in vision_provs[:5]]
        native_ids = [f"{pid}({kind})" for pid, _, kind in native_provs[:5]]
        v_ok = bool(vision_provs)
        v_detail = (
            f"视觉可用={len(vision_provs)} {vision_ids or '[]'} | "
            f"原生视频候选={len(native_provs)} {native_ids or '[]'} | "
            f"模式=非流式(总超时{self.watch_config.llm_timeout_s:.0f}s) | "
            f"STT={self.watch_config.stt_provider_id or '自动'}"
        )
        checks.append({"name": "多模态视频大脑", "ok": v_ok, "detail": v_detail, "latency_ms": 0.0})
        lines.append(f"4. 多模态视频大脑：[{'PASS' if v_ok else 'WARN'}] {v_detail}")

        # 5. Douyin shared browser backend (non-destructive)
        open_circuits = await self.store.list_open_circuits()
        circuit_keys = {c["key"] for c in open_circuits}
        if not self.watch_config.browser_enabled:
            br_detail = "已禁用（B站全功能纯HTTP不受影响）"
            checks.append({"name": "抖音共享浏览器", "ok": True, "detail": br_detail, "latency_ms": 0.0})
            lines.append(f"5. 抖音共享浏览器：[SKIP] {br_detail}")
        elif CIRCUIT_BROWSER_CAPTCHA in circuit_keys or CIRCUIT_BROWSER_LOGIN_WALL in circuit_keys:
            br_detail = f"熔断冷却中（{', '.join(sorted(circuit_keys))}）"
            checks.append({"name": "抖音共享浏览器", "ok": False, "detail": br_detail, "latency_ms": 0.0})
            lines.append(f"5. 抖音共享浏览器：[HOLD] {br_detail}")
        elif self.shared_browser is not None:
            br_health = await self.shared_browser.health_check()
            br_detail = f"{br_health.message} | DM登录={self.shared_browser.is_logged_in}"
            checks.append(
                {
                    "name": "抖音共享浏览器",
                    "ok": bool(br_health.ok),
                    "detail": br_detail,
                    "latency_ms": round(float(br_health.latency_ms), 1),
                }
            )
            lines.append(
                f"5. 抖音共享浏览器：[{'PASS' if br_health.ok else 'WARN'}] {br_detail} ({br_health.latency_ms:.0f}ms)"
            )

        # 6. Douyin login session verification (Issue #16: never false-PASS when Douyin configured & logged out)
        dy_dm_cfg = (
            self.config.get("douyin_dm")
            if isinstance(self.config.get("douyin_dm"), Mapping)
            else {}
        )
        dy_watched_convs = [
            str(x).strip()
            for x in (dy_dm_cfg.get("watched_conversations") or ())
            if str(x).strip()
        ]
        dy_platforms = [
            str(p).strip().lower()
            for p in (getattr(self.proactive_config, "browse_platforms", ()) or ())
        ]
        douyin_login_required = (
            str(getattr(self.proactive_config, "douyin_share_mode", "off") or "off").strip().lower() != "off"
            or bool(dy_watched_convs)
            or ("douyin" in dy_platforms)
        )
        has_persisted_douyin_cache = False
        if self.shared_browser is not None:
            cache_path_fn = getattr(self.shared_browser, "_cookie_cache_path", None)
            if callable(cache_path_fn):
                try:
                    has_persisted_douyin_cache = bool(cache_path_fn().is_file())
                except Exception:
                    has_persisted_douyin_cache = False
        dy_logged_in = bool(getattr(self.shared_browser, "is_logged_in", False))
        if not douyin_login_required and not has_persisted_douyin_cache:
            dy_login_ok = True
            dy_login_mark = "SKIP"
            dy_login_detail = "未启用抖音私信/刷片，跳过登录要求"
        elif dy_logged_in:
            dy_login_ok = True
            dy_login_mark = "PASS"
            dy_nick = str(getattr(self.shared_browser, "self_nickname", "") or "已登录抖音账号")
            dy_login_detail = f"已登录（{dy_nick}）"
        else:
            dy_login_ok = False
            dy_login_mark = "FAIL"
            dy_login_detail = "抖音登录态未生效或已失效，请重新扫码/复制链接或导入凭证"
        checks.append({"name": "抖音登录态", "ok": dy_login_ok, "detail": dy_login_detail, "latency_ms": 0.0})
        lines.append(f"6. 抖音登录态：[{dy_login_mark}] {dy_login_detail}")

        # 7. private_companion Bridge
        bstat = self.bridge.status()
        if bstat["path_1a_available"]:
            c_ok = True
            c_mark = "PASS"
            c_desc = (
                f"已联动 private_companion {bstat['private_companion_version']} "
                f"(平台分布={bstat['target_platforms']}, 目标={bstat['pairing_targets_count']}个)"
            )
        elif bstat["private_companion_loaded"]:
            c_ok = False
            c_mark = "WARN"
            c_desc = f"已发现 private_companion {bstat['private_companion_version']}，但 Path 1A 尚未配对目标"
        elif bstat["standalone_fallback_configured"]:
            c_ok = True
            c_mark = "PASS"
            c_desc = f"独立模式兜底推送已配置（{bstat['standalone_fallback_count']} 个）"
        else:
            c_ok = True
            c_mark = "INFO"
            c_desc = "未检测到 private_companion（被动看片、私信适配器与指令完全可用）"
        checks.append({"name": "陪伴插件联动", "ok": c_ok, "detail": c_desc, "latency_ms": 0.0})
        lines.append(f"7. 陪伴插件联动：[{c_mark}] {c_desc}")

        # 8. SQLite persistence
        usage = await self.store.get_daily_usage()
        db_detail = (
            f"今日观看={usage['watches']} / 分享={usage['shares']} / "
            f"估算tokens={usage['tokens_est']} | 活跃熔断={len(open_circuits)}"
        )
        checks.append({"name": "SQLite 持久化", "ok": True, "detail": db_detail, "latency_ms": 0.0})
        lines.append(f"8. SQLite 持久化：[PASS] {db_detail}")

        return {"summary_text": "\n".join(lines), "checks": checks}

    async def _run_selftest_report(self) -> str:
        data = await self.run_structured_selftest()
        return str(data["summary_text"])

    async def _build_status_report(self) -> str:
        assert self.store is not None
        assert self.proactive is not None

        usage = await self.store.get_daily_usage()
        open_circuits = await self.store.list_open_circuits()
        bstat = self.bridge.status()
        pstat = self.proactive.status()

        rgstat = self.role_gate.status() if self.role_gate is not None else {"gate_mode": "off"}
        ci_cfg = (
            self.config.get("comment_interact")
            if isinstance(self.config.get("comment_interact"), Mapping)
            else {}
        )
        ci_bindings = getattr(self.comment_interact_config, "whitelist_bindings", None)
        if ci_bindings is None:
            raw_bindings = ci_cfg.get("whitelist_bindings")
            ci_bindings = list(raw_bindings) if isinstance(raw_bindings, (list, tuple)) else []
        ci_reply_provider = (
            str(
                getattr(self.comment_interact_config, "reply_provider_id", "")
                or ci_cfg.get("reply_provider_id")
                or ""
            ).strip()
            or "跟随对话模型"
        )
        lines: list[str] = [
            f"【视频观看插件状态 v{PLUGIN_VERSION}】",
            f"- 今日计数：观看 {usage['watches']}/{format_cap_display(self.proactive_config.daily_watch_limit)} | "
            f"分享 {usage['shares']}/{format_cap_display(self.proactive_config.daily_share_limit)} | "
            f"估算 tokens {usage['tokens_est']}",
            f"- 被动注入：enable={self.reactive_config.enable}, auto_inject={self.reactive_config.auto_inject_on_link}, "
            f"keyframes={self.reactive_config.inject_keyframes_to_chat}(max={self.reactive_config.max_chat_keyframes}), "
            f"recent_browse_memory={self.reactive_config.inject_recent_browse_memory}, "
            f"timeout={self.reactive_config.request_timeout_s:.0f}s",
            f"- 角色状态门禁：mode={rgstat.get('gate_mode')}, silent_browse={pstat['allow_silent_browse']}, "
            f"write_back={pstat['record_watch_to_companion']}(W3 cap={format_cap_display(pstat['daily_activity_cap'])}), "
            f"next_recheck={pstat.get('next_recheck_minutes') or pstat['interval_minutes']}m",
            f"- 自主刷片：auto={pstat['auto_browse_enabled']}, running={pstat['loop_running']}, "
            f"platforms={pstat['browse_platforms']}, interval={pstat['interval_minutes']}m±{pstat['jitter_minutes']}m, "
            f"max_per_session={format_cap_display(pstat['max_shares_per_session'])}, dry_run={pstat['dry_run']}, last={pstat['last_status']}",
            f"- 评论互动：enabled={self.comment_interact_config.enabled}, scope={self.comment_interact_config.reply_scope}, "
            f"bindings={len(ci_bindings)}, reply_model={ci_reply_provider}",
            f"- 分享策略：B站→QQ={pstat['bilibili_qq_share_mode']}(miniapp={pstat['enable_qq_miniapp_card']}, "
            f"mp4≤{format_cap_display(pstat['qq_video_max_duration_s'])}{'s' if not is_unlimited_cap(pstat['qq_video_max_duration_s']) else ''}/"
            f"{format_cap_display(pstat['qq_video_max_mb'])}{'MB' if not is_unlimited_cap(pstat['qq_video_max_mb']) else ''}) | "
            f"通用QQ={pstat['qq_share_mode']} | 抖音私信={pstat['douyin_share_mode']}",
            f"- 陪伴联动：loaded={bstat['private_companion_loaded']}({bstat['private_companion_version']}), "
            f"path_1a={bstat['path_1a_available']}, platforms={bstat['target_platforms']}, "
            f"targets={bstat['pairing_targets_redacted']}, owner={bstat['source_owner']}",
        ]
        if open_circuits:
            cb_parts = [f"{c['key']}({c['reason']})" for c in open_circuits]
            lines.append("- 活跃熔断器：" + "；".join(cb_parts))
        else:
            lines.append("- 活跃熔断器：无")
        return "\n".join(lines)

    async def _build_dm_status_report(self) -> str:
        assert self.proactive is not None
        assert self.watch_config is not None

        mgr_snap = (
            self.shared_browser.status_snapshot()
            if self.shared_browser is not None
            else {"context_open": False, "is_logged_in": False, "captcha_tripped": False}
        )
        dy_adapter = get_active_douyin_adapter()
        bili_info = self.bili_auth.get_account_info() if self.bili_auth is not None else None
        pstat = self.proactive.status()

        dy_watched = (
            dy_adapter.get_watched_conversations()
            if dy_adapter is not None
            else list(self.watch_config.dm_watched_conversations)
        )

        lines: list[str] = [
            f"【双平台账号与 QQ 智能分享状态 v{PLUGIN_VERSION}】",
            f"- B站账号（用于高清视频/AI字幕/热门刷片与防风控，分享均在 QQ 进行）："
            f"logged_in={bool(bili_info and bili_info.logged_in)}, "
            f"nickname={redact_identifier(bili_info.nickname) if (bili_info and bili_info.nickname) else '-'}, "
            f"need_refresh={bool(bili_info and bili_info.need_refresh)}",
            f"- B站→QQ 智能策略：{pstat['bilibili_qq_share_mode']} "
            f"(MP4≤{pstat['qq_video_max_duration_s']}s/{pstat['qq_video_max_mb']}MB, "
            f"小程序卡片={pstat['enable_qq_miniapp_card']})",
            f"- 抖音账号：running={bool(mgr_snap.get('context_open', False))}, "
            f"logged_in={bool(mgr_snap.get('is_logged_in', False))}, "
            f"captcha={bool(mgr_snap.get('captcha_tripped', False))}",
            f"- 抖音私信适配器：{'已激活 ' + dy_adapter.meta().id if dy_adapter is not None else '未启动'} "
            f"| 白名单={len(dy_watched)}人 {[redact_identifier(w) for w in dy_watched]}",
            f"- 通用分享：QQ={pstat['qq_share_mode']} | 抖音={pstat['douyin_share_mode']} | "
            f"跨端语境={pstat['cross_channel_context_hint']}",
        ]
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # Shared Command Execution Helpers
    # ------------------------------------------------------------------

    async def _exec_watch_cmd(
        self, event: AstrMessageEvent, raw_target: str
    ) -> str:
        await self._ensure_initialized()
        assert self.reactive is not None
        target = raw_target.strip()
        if not target:
            refs = extract_media_refs_from_event(event)
            if refs:
                target = refs[0].raw_url
        if not target:
            return "用法：/video watch <抖音或B站链接、分享文案、BV号或作品ID>"
        try:
            res = await self.reactive.watch_ref(
                target, source_channel="command_watch", collect_thumbs=False
            )
            canonical = res.digest.share_url or (
                f"https://www.bilibili.com/video/{res.digest.media_id}"
                if res.digest.platform == "bilibili"
                else f"https://www.douyin.com/video/{res.digest.media_id}"
            )
            cache_note = "（缓存命中）" if res.from_cache else ""
            return f"{res.digest.to_prompt_block(max_chars=1800)}\n链接：{canonical}{cache_note}"
        except Exception as exc:
            logger.warning("[%s] watch command failed: %s", PLUGIN_NAME, exc)
            return f"观看失败：{exc}"

    async def _exec_douyin_login(self, event: AstrMessageEvent):
        if not _is_event_admin(event):
            yield event.plain_result("仅管理员可执行抖音扫码登录指令。")
            return
        await self._ensure_initialized()
        assert self.shared_browser is not None
        assert self.watch_config is not None
        assert self.store is not None

        if not self.watch_config.browser_enabled:
            yield event.plain_result("当前已禁用抖音浏览器后端，请先在「我会陪你刷视频」面板中开启。")
            return

        qr_dir = (self.data_dir or (Path("data") / "plugin_data" / PLUGIN_NAME)) / "tmp"
        qr_dir.mkdir(parents=True, exist_ok=True)
        qr_path = qr_dir / f"dm_login_qr_{id(event)}.png"

        try:
            qr_res = await self.shared_browser.capture_login_qr(qr_path)
        except CaptchaError as exc:
            await self.store.open_circuit(
                CIRCUIT_BROWSER_CAPTCHA,
                str(exc),
                cooldown_seconds=self.proactive_config.captcha_cooldown_s,
            )
            qr_path.unlink(missing_ok=True)
            yield event.plain_result(
                f"抖音登录页触发安全验证，已中止并记录熔断（绝不绕过验证码）：{exc}"
            )
            return
        except Exception as exc:
            qr_path.unlink(missing_ok=True)
            yield event.plain_result(f"获取抖音登录二维码失败：{exc}")
            return

        if qr_res.ok and not qr_res.qr_path:
            qr_path.unlink(missing_ok=True)
            yield event.plain_result("当前抖音账号已处于登录状态，无需重复扫码。")
            return

        if not qr_res.ok or not qr_path.is_file():
            qr_path.unlink(missing_ok=True)
            yield event.plain_result(f"未能截取抖音登录二维码：{qr_res.reason or '未知原因'}")
            return

        try:
            timeout_s = self.watch_config.dm_login_timeout_s
            await event.send(
                MessageChain(
                    [
                        Plain(f"请在手机上使用【抖音专用小号】扫码登录（最长等待 {timeout_s} 秒）："),
                        Image.fromFileSystem(str(qr_path)),
                    ]
                )
            )
        finally:
            qr_path.unlink(missing_ok=True)

        login_res = await self.shared_browser.wait_for_login_session(
            timeout_s=self.watch_config.dm_login_timeout_s
        )
        if login_res.ok:
            if self.dm_client is not None:
                try:
                    await self.dm_client.ensure_chat_ready()
                except Exception:
                    pass
            yield event.plain_result("抖音扫码登录成功！建议前往「我会陪你刷视频」面板点选私信好友。")
        else:
            yield event.plain_result(f"抖音扫码登录未完成（{login_res.reason}），可稍后重试或在「我会陪你刷视频」面板扫码。")

    async def _exec_bili_login(self, event: AstrMessageEvent):
        if not _is_event_admin(event):
            yield event.plain_result("仅管理员可执行 B 站扫码登录指令。")
            return
        await self._ensure_initialized()
        assert self.bili_auth is not None

        try:
            qr_data = await self.bili_auth.start_qr_login()
        except Exception as exc:
            yield event.plain_result(f"生成 B 站登录二维码失败：{exc}")
            return

        qr_url = str(qr_data.get("url") or "").strip()
        caption = "请使用【B站专用小号】哔哩哔哩 App 扫码并确认登录（有效期 180 秒，单手机可长按保存/识别下方二维码）："
        if qr_url:
            caption += f"\n授权链接（可复制到手机系统浏览器打开）：\n{qr_url}"

        qr_dir = (self.data_dir or (Path("data") / "plugin_data" / PLUGIN_NAME)) / "tmp"
        qr_dir.mkdir(parents=True, exist_ok=True)
        qr_path = qr_dir / f"bili_login_qr_{id(event)}.png"
        try:
            qr_path.write_bytes(bytes(qr_data["qr_png_bytes"]))
            await event.send(
                MessageChain(
                    [
                        Plain(caption),
                        Image.fromFileSystem(str(qr_path)),
                    ]
                )
            )
        finally:
            qr_path.unlink(missing_ok=True)

        qrcode_key = str(qr_data["qrcode_key"])
        deadline = time.monotonic() + 180.0
        while time.monotonic() < deadline:
            await asyncio.sleep(2.5)
            poll = await self.bili_auth.poll_qr_login(qrcode_key)
            st = str(poll.get("status") or "")
            if st == "logged_in":
                info = self.bili_auth.get_account_info()
                nick = info.nickname or "已验证B站账号"
                yield event.plain_result(
                    f"B 站扫码登录成功（账号：{nick}）！将用于高清视频、AI 字幕、热门刷片与防风控，所有 B 站视频分享均在 QQ 中自动完成。"
                )
                return
            if st == "expired":
                yield event.plain_result("B 站登录二维码已过期，请重试 /video bili_login 或在「我会陪你刷视频」面板扫码。")
                return
            if st == "error":
                yield event.plain_result(f"B 站扫码登录异常：{poll.get('message')}")
                return
        yield event.plain_result("B 站扫码等待超时，请重试 /video bili_login。")

    async def _exec_bili_cookie(self, event: AstrMessageEvent, raw_cookie: str) -> str:
        if not _is_event_admin(event):
            return "仅管理员可执行 B 站凭证导入指令。"
        if not _is_event_private_chat(event):
            return "为防凭证泄露，请在【私聊】中发送 /video bili_cookie，切勿在群聊粘贴！"
        await self._ensure_initialized()
        assert self.bili_auth is not None
        cleaned = (raw_cookie or "").strip()
        if not cleaned:
            return "请在私聊中传入 B 站网页登录凭证（支持 Cookie / cURL / Netscape / JSON），或直接在「我会陪你刷视频」面板导入。"
        try:
            res = await self.bili_auth.import_cookies(cleaned)
        except Exception as exc:
            return f"导入失败：{type(exc).__name__}"
        if isinstance(res, Mapping) and res.get("ok"):
            self.reset_all_runtime_breakers()
            if self.store is not None:
                for ck in ("bilibili_auth_expired", "bilibili_rate_limit"):
                    try:
                        await self.store.reset_circuit(ck)
                    except Exception:
                        pass
            nick = str(res.get("nickname") or "已验证B站账号")
            auto_hint = (
                "已开启自动续期"
                if res.get("auto_refresh_ready")
                else "未附带续期令牌，后续可在面板重新扫码或补充续期令牌"
            )
            return f"B 站登录凭证导入并核验成功（账号：{nick}，{auto_hint}，已隐藏敏感值）。"
        msg = str(res.get("message") if isinstance(res, Mapping) else "")
        reason = str(res.get("reason") if isinstance(res, Mapping) else "unknown")
        return msg or f"导入未生效（{reason}）。"

    async def _exec_reset_breaker(self, event: AstrMessageEvent) -> str:
        if not _is_event_admin(event):
            return "仅管理员可执行 reset_breaker 指令。"
        await self._ensure_initialized()
        assert self.store is not None
        open_before = await self.store.list_open_circuits()
        await self.store.reset_all_circuits()
        self.reset_all_runtime_breakers()
        return f"已解除所有冷却熔断（清除前活跃项：{len(open_before)} 个）。"

    # ------------------------------------------------------------------
    # Unified /video Command Group
    # ------------------------------------------------------------------

    @filter.command_group("video")
    def video(self):
        """抖音 + B站双平台视频观看、私信与陪伴联动指令组。"""

    @video.command("watch")
    async def cmd_video_watch(self, event: AstrMessageEvent, target: str = ""):
        """手动观看并解读抖音或 B 站视频/图文。"""
        raw_target = _extract_command_tail(event, ("video",), ("watch",), fallback=target)
        yield event.plain_result(await self._exec_watch_cmd(event, raw_target))

    @video.command("hot")
    async def cmd_video_hot(self, event: AstrMessageEvent, platform: str = "all", limit: int = 10):
        """查看抖音热搜与 B 站热门视频榜。"""
        await self._ensure_initialized()
        yield event.plain_result(await self._format_hot_report(platform=platform, limit=limit))

    @video.command("browse")
    async def cmd_video_browse(self, event: AstrMessageEvent, keyword: str = ""):
        """手动执行一次跨平台自主刷片发现。"""
        await self._ensure_initialized()
        assert self.proactive is not None
        kw = _extract_command_tail(event, ("video",), ("browse",), fallback=keyword)
        try:
            res = await self.proactive.run_once(keyword=kw, respect_min_gap=False, bypass_role_gate=True)
            yield event.plain_result(res.format_summary())
        except Exception as exc:
            yield event.plain_result(f"刷片执行失败：{exc}")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @video.command("share")
    async def cmd_video_share(self, event: AstrMessageEvent, target: str = ""):
        """[管理员] 按三端分享矩阵测试推送（支持尾缀 all|qq|douyin|bilibili）。"""
        if not _is_event_admin(event):
            yield event.plain_result("仅管理员可执行 /video share 指令。")
            return
        await self._ensure_initialized()
        assert self.proactive is not None
        raw_tail = _extract_command_tail(event, ("video",), ("share",), fallback=target)
        parsed_target, channel_override = _parse_share_target_and_channel(raw_tail)
        if not parsed_target:
            yield event.plain_result("用法：/video share <抖音或B站链接、BV号或关键词> [all|qq|douyin|bilibili]")
            return
        try:
            res = await self.proactive.share_url_or_keyword(
                parsed_target, channel_override=channel_override, administrator_test=False
            )
            yield event.plain_result(res.format_summary())
        except Exception as exc:
            yield event.plain_result(f"主动分享测试失败：{exc}")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @video.command("douyin_login")
    async def cmd_video_douyin_login(self, event: AstrMessageEvent):
        """[管理员] 扫码登录抖音专用小号。"""
        async for out in self._exec_douyin_login(event):
            yield out

    @filter.permission_type(filter.PermissionType.ADMIN)
    @video.command("bili_login")
    async def cmd_video_bili_login(self, event: AstrMessageEvent):
        """[管理员] 扫码登录 B 站专用小号。"""
        async for out in self._exec_bili_login(event):
            yield out

    @filter.permission_type(filter.PermissionType.ADMIN)
    @video.command("bili_cookie")
    async def cmd_video_bili_cookie(self, event: AstrMessageEvent, cookie_str: str = ""):
        """[管理员·仅私聊] 导入 B 站网页登录凭证（不回显敏感值）。"""
        raw_cookie = _extract_command_tail(event, ("video",), ("bili_cookie",), fallback=cookie_str)
        yield event.plain_result(await self._exec_bili_cookie(event, raw_cookie))

    @video.command("dm_status")
    async def cmd_video_dm_status(self, event: AstrMessageEvent):
        """查看双平台私信与三端矩阵状态。"""
        await self._ensure_initialized()
        yield event.plain_result(await self._build_dm_status_report())

    @video.command("selftest")
    async def cmd_video_selftest(self, event: AstrMessageEvent):
        """运行双平台全链路非破坏性自检。"""
        await self._ensure_initialized()
        yield event.plain_result(await self._run_selftest_report())

    @video.command("status")
    async def cmd_video_status(self, event: AstrMessageEvent):
        """查看每日计数、熔断器与陪伴联动状态。"""
        await self._ensure_initialized()
        yield event.plain_result(await self._build_status_report())

    @filter.permission_type(filter.PermissionType.ADMIN)
    @video.command("reset_breaker")
    async def cmd_video_reset_breaker(self, event: AstrMessageEvent):
        """[管理员] 解除冷却熔断保护。"""
        yield event.plain_result(await self._exec_reset_breaker(event))

    # ------------------------------------------------------------------
    # Convenience /douyin & /bili Command Groups (Backward Compatibility)
    # ------------------------------------------------------------------

    @filter.command_group("douyin")
    def douyin(self):
        """抖音快捷指令组（/video 别名）。"""

    @douyin.command("watch")
    async def cmd_dy_watch(self, event: AstrMessageEvent, target: str = ""):
        raw_target = _extract_command_tail(event, ("douyin",), ("watch",), fallback=target)
        yield event.plain_result(await self._exec_watch_cmd(event, raw_target))

    @douyin.command("hot")
    async def cmd_dy_hot(self, event: AstrMessageEvent, limit: int = 10):
        await self._ensure_initialized()
        yield event.plain_result(await self._format_hot_report(platform="douyin", limit=limit))

    @douyin.command("browse")
    async def cmd_dy_browse(self, event: AstrMessageEvent, keyword: str = ""):
        await self._ensure_initialized()
        assert self.proactive is not None
        kw = _extract_command_tail(event, ("douyin",), ("browse",), fallback=keyword)
        res = await self.proactive.run_once(keyword=kw, respect_min_gap=False, bypass_role_gate=True)
        yield event.plain_result(res.format_summary())

    @filter.permission_type(filter.PermissionType.ADMIN)
    @douyin.command("share", alias={"share_test"})
    async def cmd_dy_share(self, event: AstrMessageEvent, target: str = ""):
        if not _is_event_admin(event):
            yield event.plain_result("仅管理员可执行 /douyin share 指令。")
            return
        await self._ensure_initialized()
        assert self.proactive is not None
        raw_tail = _extract_command_tail(event, ("douyin",), ("share", "share_test"), fallback=target)
        parsed_target, channel_override = _parse_share_target_and_channel(raw_tail)
        if not parsed_target:
            yield event.plain_result("用法：/douyin share <链接或关键词> [all|qq|douyin|bilibili]")
            return
        res = await self.proactive.share_url_or_keyword(parsed_target, channel_override=channel_override)
        yield event.plain_result(res.format_summary())

    @filter.permission_type(filter.PermissionType.ADMIN)
    @douyin.command("dm_login")
    async def cmd_dy_login(self, event: AstrMessageEvent):
        async for out in self._exec_douyin_login(event):
            yield out

    @filter.permission_type(filter.PermissionType.ADMIN)
    @douyin.command("dm_cookie")
    async def cmd_dy_cookie(self, event: AstrMessageEvent, cookie_str: str = ""):
        """[管理员] 应急导入抖音登录态（不回显敏感值）。"""
        if not _is_event_admin(event):
            yield event.plain_result("仅管理员可执行 /douyin dm_cookie 指令。")
            return
        await self._ensure_initialized()
        assert self.shared_browser is not None
        raw_cookie = _extract_command_tail(event, ("douyin",), ("dm_cookie",), fallback=cookie_str)
        if not raw_cookie:
            yield event.plain_result("请在私聊中传入抖音登录凭证，或优先在「我会陪你刷视频」面板直接扫码登录。")
            return
        try:
            res = await self.shared_browser.import_cookies(raw_cookie)
        except Exception as exc:
            yield event.plain_result(f"导入失败：{type(exc).__name__}")
            return
        if res.ok:
            if self.dm_client is not None:
                try:
                    await self.dm_client.ensure_chat_ready()
                except Exception:
                    pass
            yield event.plain_result("抖音登录状态导入并核验成功（已隐藏敏感值）。")
        else:
            yield event.plain_result(f"导入未生效（{res.reason}）。")

    @douyin.command("dm_status")
    async def cmd_dy_dm_status(self, event: AstrMessageEvent):
        await self._ensure_initialized()
        yield event.plain_result(await self._build_dm_status_report())

    @douyin.command("selftest")
    async def cmd_dy_selftest(self, event: AstrMessageEvent):
        await self._ensure_initialized()
        yield event.plain_result(await self._run_selftest_report())

    @douyin.command("status")
    async def cmd_dy_status(self, event: AstrMessageEvent):
        await self._ensure_initialized()
        yield event.plain_result(await self._build_status_report())

    @filter.permission_type(filter.PermissionType.ADMIN)
    @douyin.command("reset_breaker")
    async def cmd_dy_reset_breaker(self, event: AstrMessageEvent):
        yield event.plain_result(await self._exec_reset_breaker(event))

    @filter.command_group("bili")
    def bili(self):
        """B 站快捷指令组（/video 别名）。"""

    @bili.command("watch")
    async def cmd_bili_watch(self, event: AstrMessageEvent, target: str = ""):
        raw_target = _extract_command_tail(event, ("bili",), ("watch",), fallback=target)
        yield event.plain_result(await self._exec_watch_cmd(event, raw_target))

    @bili.command("hot")
    async def cmd_bili_hot(self, event: AstrMessageEvent, limit: int = 10):
        await self._ensure_initialized()
        yield event.plain_result(await self._format_hot_report(platform="bilibili", limit=limit))

    @bili.command("browse")
    async def cmd_bili_browse(self, event: AstrMessageEvent, keyword: str = ""):
        await self._ensure_initialized()
        kw = _extract_command_tail(event, ("bili",), ("browse",), fallback=keyword)
        yield event.plain_result(await self._format_browse_candidates(keyword=kw, platform="bilibili"))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @bili.command("share")
    async def cmd_bili_share(self, event: AstrMessageEvent, target: str = ""):
        if not _is_event_admin(event):
            yield event.plain_result("仅管理员可执行 /bili share 指令。")
            return
        await self._ensure_initialized()
        assert self.proactive is not None
        raw_tail = _extract_command_tail(event, ("bili",), ("share",), fallback=target)
        parsed_target, channel_override = _parse_share_target_and_channel(raw_tail)
        if not parsed_target:
            yield event.plain_result("用法：/bili share <B站链接、BV号或关键词> [all|qq|douyin|bilibili]")
            return
        res = await self.proactive.share_url_or_keyword(parsed_target, channel_override=channel_override)
        yield event.plain_result(res.format_summary())

    @filter.permission_type(filter.PermissionType.ADMIN)
    @bili.command("login")
    async def cmd_bili_login(self, event: AstrMessageEvent):
        async for out in self._exec_bili_login(event):
            yield out

    @filter.permission_type(filter.PermissionType.ADMIN)
    @bili.command("cookie")
    async def cmd_bili_cookie(self, event: AstrMessageEvent, cookie_str: str = ""):
        """[管理员·仅私聊] 导入 B 站网页登录凭证（不回显敏感值）。"""
        raw_cookie = _extract_command_tail(event, ("bili",), ("cookie",), fallback=cookie_str)
        yield event.plain_result(await self._exec_bili_cookie(event, raw_cookie))

    @bili.command("status")
    async def cmd_bili_status(self, event: AstrMessageEvent):
        await self._ensure_initialized()
        yield event.plain_result(await self._build_dm_status_report())
