"""AstrBot built-in Dashboard Web API backend for astrbot_plugin_video_watch.

Implements all 44 REST routes under `/astrbot_plugin_video_watch/<subpath>` matching the
AstrBot 4.29.4 PluginView iframe bridge (`window.AstrBotPluginView.apiGet/apiPost`) contract:
- Every route verifies an authenticated AstrBot Dashboard operator (`request.username`).
- Every route returns the standard JSON envelope `{"status": "ok"|"error", "message": ..., "data": ...}`.
- Never exposes `SESSDATA`, `bili_jct`, raw cookies, or API secrets in responses or logs.
- Cleanly removes owned routes from `context.registered_web_apis` inside `unregister()`.
"""

from __future__ import annotations

import asyncio
import base64
import copy
import functools
import inspect
import json
import math
import re
import time
import urllib.parse
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from astrbot.api import logger

from ..decision_client import inspect_decision_providers
from ..media.understand import (
    infer_provider_modalities,
    provider_is_vision_recommended,
)
from ..models import (
    ALL_DECISION_SCENES,
    UNLIMITED_CAP,
    VALID_BILIBILI_QQ_SHARE_MODES,
    VALID_DECISION_SCENES,
    is_unlimited_cap,
)
from ..network import validate_cdp_url, validate_proxy_url
from ..provider_guard import host_chat_providers_ready, host_stt_providers_ready
from ..providers.bilibili.risk_hub import (
    ACCOUNT_RISK_BREAKER_KEY,
    BilibiliRiskHub,
    validate_local_quiet_hours,
)
from .cover_helper import CoverBackfillManager, CoverProxyFetcher

PLUGIN_NAME = "astrbot_plugin_video_watch"
API_PREFIX = f"/{PLUGIN_NAME}"

QR_SESSION_TTL_S = 180.0
MAX_QR_SESSIONS = 16
DOUYIN_QR_START_TIMEOUT_S = 45.0
_COMPANION_TARGET_IDS_MAX = 64
_COMPANION_TARGET_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")


def redact_identifier(raw: str | None) -> str:
    """Mask sensitive user IDs or session tails (avoids circular top-level companion import)."""
    text = str(raw or "").strip()
    if not text:
        return ""
    if ":" in text:
        prefix, tail = text.rsplit(":", 1)
        return f"{prefix}:{redact_identifier(tail)}"
    if len(text) <= 4:
        return "***"
    return f"{text[:2]}***{text[-2:]}"

_SCHEMA_PATH = Path(__file__).resolve().parent.parent.parent / "_conf_schema.json"

PRESET_DEFINITIONS: dict[str, dict[str, Any]] = {
    "qq_watch_only": {
        "summary": "已切换为「QQ 轻体验」：聊天发抖音/B站链接自动看懂，不开启定时刷片与主动推送。",
        "patch": {
            "reactive": {
                "enable": True,
                "auto_inject_on_link": True,
                "inject_recent_browse_memory": True,
            },
            "proactive": {
                "auto_browse_enabled": False,
                "qq_share_mode": "off",
                "bilibili_qq_share_mode": "off",
                "enable_qq_miniapp_card": True,
                "qq_message_include_url": True,
                "douyin_share_mode": "off",
                "cross_channel_context_hint": True,
            },
            "role_gate": {
                "gate_mode": "auto",
                "allow_silent_browse": True,
                "record_watch_to_companion": True,
            },
        },
    },
    "qq_smart_bili": {
        "summary": "已切换为「QQ 陪伴主力」：B 站视频按短片 MP4 → QQ 小程序卡片 → 纯净链接智能发到 QQ，并启用角色状态门禁。",
        "patch": {
            "reactive": {
                "enable": True,
                "auto_inject_on_link": True,
                "inject_recent_browse_memory": True,
            },
            "proactive": {
                "auto_browse_enabled": False,
                "qq_share_mode": "message_only",
                "bilibili_qq_share_mode": "smart_video_miniapp_link",
                "enable_qq_miniapp_card": True,
                "qq_message_include_url": True,
                "douyin_share_mode": "off",
                "cross_channel_context_hint": True,
            },
            "role_gate": {
                "gate_mode": "auto",
                "allow_silent_browse": True,
                "browse_only_when_shareable": False,
                "record_watch_to_companion": True,
            },
        },
    },
    "card_dm_chat_qq": {
        "summary": "已切换为「跨端默契」：抖音私信发送原生视频卡片，B 站视频直发 QQ（短片/小程序卡片/链接），并在 QQ 自然聊感想。",
        "patch": {
            "reactive": {
                "enable": True,
                "auto_inject_on_link": True,
                "inject_recent_browse_memory": True,
            },
            "proactive": {
                "auto_browse_enabled": False,
                "qq_share_mode": "message_only",
                "bilibili_qq_share_mode": "smart_video_miniapp_link",
                "enable_qq_miniapp_card": True,
                "qq_message_include_url": False,
                "douyin_share_mode": "card_only",
                "cross_channel_context_hint": True,
            },
            "role_gate": {
                "gate_mode": "auto",
                "allow_silent_browse": True,
                "record_watch_to_companion": True,
            },
        },
    },
    "full_auto": {
        "summary": "已切换为「全自动角色节奏陪伴」：开启双平台定时刷片与角色状态门禁，B 站智能三级发到 QQ，按自然节奏动态分享。",
        "patch": {
            "reactive": {
                "enable": True,
                "auto_inject_on_link": True,
                "inject_recent_browse_memory": True,
            },
            "proactive": {
                "auto_browse_enabled": True,
                "qq_share_mode": "message_only",
                "bilibili_qq_share_mode": "smart_video_miniapp_link",
                "enable_qq_miniapp_card": True,
                "qq_message_include_url": False,
                "douyin_share_mode": "card_and_message",
                "cross_channel_context_hint": True,
            },
            "role_gate": {
                "gate_mode": "auto",
                "allow_silent_browse": True,
                "browse_only_when_shareable": False,
                "record_watch_to_companion": True,
            },
        },
    },
}

_LEGACY_PRESET_ALIASES: dict[str, str] = {
    "dual_dm_companion": "card_dm_chat_qq",
}


def _format_provider_label(pid: Any, model: Any = "", *, include_plain_source: bool = False) -> str:
    """Format a provider label following AstrBot's `<channel>/<model>` convention."""
    pid_s = str(pid or "").strip()
    model_s = str(model or "").strip()
    if "/" in pid_s:
        if model_s and model_s.lower() not in pid_s.lower():
            return f"{pid_s} ({model_s})"
        return pid_s
    if pid_s and model_s and pid_s.lower() != model_s.lower():
        if include_plain_source or "/" in model_s:
            return f"{pid_s}/{model_s}"
        return model_s
    return pid_s or model_s


def _safe_int(
    value: Any,
    default: int = 0,
    *,
    lo: int | None = None,
    hi: int | None = None,
) -> int:
    if value is None or isinstance(value, bool):
        num = default
    else:
        try:
            f = float(value)
            num = int(f) if math.isfinite(f) else default
        except (TypeError, ValueError):
            num = default
    if lo is not None:
        num = max(lo, num)
    if hi is not None:
        num = min(hi, num)
    return num


def _safe_float(
    value: Any,
    default: float = 0.0,
    *,
    lo: float | None = None,
    hi: float | None = None,
) -> float:
    if value is None or isinstance(value, bool):
        num = default
    else:
        try:
            f = float(value)
            num = f if math.isfinite(f) else default
        except (TypeError, ValueError):
            num = default
    if lo is not None:
        num = max(lo, num)
    if hi is not None:
        num = min(hi, num)
    return num


def _load_schema_defaults() -> tuple[
    dict[str, dict[str, Any]],
    dict[str, set[str]],
    dict[str, dict[str, dict[str, Any]]],
]:
    """Load default config values, whitelisted leaf keys, and type/option metadata from _conf_schema.json."""
    try:
        raw = json.loads(_SCHEMA_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}, {}, {}
    defaults: dict[str, dict[str, Any]] = {}
    allowed: dict[str, set[str]] = {}
    meta_map: dict[str, dict[str, dict[str, Any]]] = {}
    if isinstance(raw, Mapping):
        for sec_name, sec_obj in raw.items():
            if not isinstance(sec_obj, Mapping):
                continue
            items = sec_obj.get("items")
            if not isinstance(items, Mapping):
                continue
            sec_defaults: dict[str, Any] = {}
            sec_keys: set[str] = set()
            sec_meta: dict[str, dict[str, Any]] = {}
            for key, meta in items.items():
                if not isinstance(meta, Mapping):
                    continue
                k_str = str(key)
                sec_keys.add(k_str)
                sec_defaults[k_str] = copy.deepcopy(meta.get("default"))
                opts = meta.get("options")
                sec_meta[k_str] = {
                    "type": str(meta.get("type") or "").strip().lower(),
                    "options": list(opts) if isinstance(opts, list) else None,
                    "default": copy.deepcopy(meta.get("default")),
                }
            s_str = str(sec_name)
            defaults[s_str] = sec_defaults
            allowed[s_str] = sec_keys
            meta_map[s_str] = sec_meta
    pro_meta = meta_map.setdefault("proactive", {})
    bili_qq_meta = pro_meta.get("bilibili_qq_share_mode")
    if isinstance(bili_qq_meta, dict):
        existing_opts = list(bili_qq_meta.get("options") or [])
        for mode in VALID_BILIBILI_QQ_SHARE_MODES:
            if mode not in existing_opts:
                existing_opts.append(mode)
        bili_qq_meta["options"] = existing_opts
    dec_defaults = defaults.setdefault("decision", {})
    dec_allowed = allowed.setdefault("decision", set())
    dec_meta = meta_map.setdefault("decision", {})
    if "provider_id" not in dec_allowed:
        dec_allowed.add("provider_id")
        dec_defaults["provider_id"] = ""
        dec_meta["provider_id"] = {"type": "string", "options": None, "default": ""}
    if "enabled_scenes" not in dec_allowed:
        dec_allowed.add("enabled_scenes")
        dec_defaults["enabled_scenes"] = list(ALL_DECISION_SCENES)
        dec_meta["enabled_scenes"] = {
            "type": "list",
            "options": None,
            "default": list(ALL_DECISION_SCENES),
        }
    return defaults, allowed, meta_map


_CONFIG_NUMERIC_BOUNDS: dict[tuple[str, str], tuple[int | float | None, int | float | None]] = {
    ("extract", "max_ffmpeg_concurrency"): (1, 8),
    ("extract", "download_timeout_s"): (15, 600),
    ("extract", "http_timeout_s"): (5, 120),
    ("extract", "download_concurrency"): (1, 12),
    ("understanding", "native_video_target_mb"): (2.0, 14.0),
    ("understanding", "long_video_threshold_s"): (30, 3600),
    ("comment_interact", "web_search_timeout_s"): (3, 25),
    ("comment_interact", "watch_video_timeout_s"): (15, 300),
    ("memory", "digest_refresh_ttl_hours"): (1, 8760),
    ("memory", "refresh_candidate_min_age_days"): (0, 3650),
    ("memory", "topic_digest_every_n"): (1, 500),
    ("memory", "archive_after_days"): (1, 3650),
    ("memory", "archive_max_importance"): (0.0, 2.0),
    ("proactive", "watchlist_ttl_hours"): (0, 8760),
    ("proactive", "watchlist_nudge_lead_hours"): (0, 720),
    ("proactive", "bili_comment_at_min_score"): (1.0, 10.0),
    ("role_gate", "min_promote_score"): (0.0, 10.0),
    ("proactive", "owner_taste_bias_weight"): (0.0, 3.0),
    ("comment_interact", "douyin_poll_interval_minutes"): (10, 240),
    ("comment_interact", "douyin_min_reply_interval_s"): (60, 1800),
    ("bilibili_risk", "shadow_hidden_pause_threshold"): (1, 10),
    ("bilibili_risk", "write_max_per_minute"): (1, 30),
}

_UNLIMITED_CAP_KEYS: dict[tuple[str, str], tuple[int, int | None]] = {
    ("proactive", "daily_watch_limit"): (1, None),
    ("proactive", "daily_share_limit"): (0, None),
    ("proactive", "bili_comment_at_daily_limit"): (0, 20),
    ("comment_interact", "daily_reply_limit"): (0, None),
    ("role_gate", "daily_activity_cap"): (0, 50),
    ("proactive", "max_shares_per_session"): (1, None),
    ("proactive", "max_bili_gets_per_run"): (1, None),
    ("proactive", "max_candidates_per_run"): (1, None),
    ("proactive", "max_bili_watch_duration_s"): (60, None),
    ("extract", "max_video_bytes_mb"): (1, None),
    ("extract", "max_duration_s"): (10, None),
    ("proactive", "qq_video_max_mb"): (1, None),
    ("proactive", "qq_video_max_duration_s"): (15, None),
    ("extract", "max_note_images"): (1, None),
    ("comment_interact", "max_item_age_hours"): (1, 168),
    ("comment_interact", "web_search_daily_limit"): (0, None),
    ("comment_interact", "douyin_daily_reply_limit"): (0, 50),
    ("browser", "max_runs_before_recycle"): (1, None),
}

_ZERO_UNLIMITED_NORMALIZE_KEYS: frozenset[tuple[str, str]] = frozenset(
    {
        ("proactive", "watchlist_ttl_hours"),
        ("proactive", "watchlist_nudge_lead_hours"),
    }
)


_BILI_PURE_MID_RE = re.compile(r"^\d{1,20}$")
_DOUYIN_ID_MAX_CHARS = 80
_DOUYIN_ID_LIST_MAX = 50
_DOUYIN_BINDING_MAX_CHARS = 400
DOUYIN_REPLY_SCOPES: tuple[str, ...] = ("owner_only", "whitelist")
COMMENT_RUN_PLATFORMS: tuple[str, ...] = ("bilibili", "douyin", "all")


def _clean_douyin_identifier(raw: Any, *, full_key: str) -> str:
    """Normalize a Douyin owner/whitelist identifier (numeric uid / 抖音号 / sec_uid / exact nickname)."""
    if isinstance(raw, (bool, list, tuple, dict)):
        raise ValueError(f"配置项 {full_key} 必须为文本")
    text = "" if raw is None else " ".join(str(raw).split()).strip()
    if not text:
        return ""
    if any(ch in text for ch in ("=", "|", "<", ">")):
        raise ValueError(f"配置项 {full_key} 不能包含 = | < > 等特殊字符：{text[:40]}")
    if len(text) > _DOUYIN_ID_MAX_CHARS:
        raise ValueError(f"配置项 {full_key} 长度不能超过 {_DOUYIN_ID_MAX_CHARS} 个字符")
    return text


def _validate_douyin_binding_line(raw: Any, *, full_key: str) -> str:
    """Validate `<douyin_id>=<companion_umo>|<label>|<douyin_name>|<note>` binding strings."""
    if isinstance(raw, Mapping):
        left = raw.get("douyin_id") or raw.get("uid") or raw.get("id") or ""
        target = raw.get("companion_umo") or raw.get("companion_user_id") or raw.get("companion_target") or ""
        segs = [
            _clean_binding_seg(raw.get("user_label") or raw.get("label")),
            _clean_binding_seg(raw.get("douyin_name")),
            _clean_binding_seg(raw.get("note")),
        ]
    elif isinstance(raw, str):
        line = raw.strip()
        if not line:
            return ""
        pipe_idx = line.find("|")
        head = line if pipe_idx < 0 else line[:pipe_idx]
        tail = "" if pipe_idx < 0 else line[pipe_idx + 1 :]
        if "=" not in head:
            raise ValueError(f"抖音白名单绑定格式应为「抖音标识=陪伴对象」：{line[:60]}")
        left, target = head.split("=", 1)
        segs = [_clean_binding_seg(s) for s in (tail.split("|") if tail else [])][:3]
    else:
        raise ValueError(f"配置项 {full_key} 列表项必须为文本或绑定对象")
    douyin_id = _clean_douyin_identifier(left, full_key=full_key)
    target_clean = " ".join(str(target or "").split()).strip()
    if not douyin_id:
        raise ValueError(f"抖音白名单绑定缺少抖音标识：{str(raw)[:60]}")
    if not target_clean or "|" in target_clean or "=" in target_clean:
        raise ValueError(f"请为抖音标识 {douyin_id} 填写有效的陪伴私聊对象")
    while segs and not segs[-1]:
        segs.pop()
    line_out = f"{douyin_id}={'|'.join([target_clean[:160], *segs])}"
    if len(line_out) > _DOUYIN_BINDING_MAX_CHARS:
        raise ValueError(f"配置项 {full_key} 单条绑定过长")
    return line_out
_BILI_SPACE_MID_RE = re.compile(r"space\.bilibili\.com/(\d{1,20})", re.IGNORECASE)
_BILI_PREFIX_MID_RE = re.compile(r"(?:^|\b)(?:uid|mid)\s*[:=：]\s*(\d{1,20})\b", re.IGNORECASE)
_BINDING_DELIM_RE = re.compile(r"[|=\r\n]+")


def _normalize_bili_mid(raw: Any) -> str:
    """Extract a canonical numeric Bilibili UID from digits, UID:123, mid=123, or space.bilibili.com/123."""
    if raw is None or isinstance(raw, bool):
        return ""
    if isinstance(raw, int):
        return str(raw) if raw > 0 else ""
    text = str(raw).strip()
    if not text:
        return ""
    if _BILI_PURE_MID_RE.match(text):
        val = text.lstrip("0")
        return val if val else ""
    m = _BILI_SPACE_MID_RE.search(text)
    if m:
        val = m.group(1).lstrip("0")
        return val if val else ""
    m2 = _BILI_PREFIX_MID_RE.search(text)
    if m2:
        val = m2.group(1).lstrip("0")
        return val if val else ""
    return ""


def _clean_binding_seg(raw: Any, *, max_chars: int = 80) -> str:
    text = _BINDING_DELIM_RE.sub(" ", str(raw or ""))
    text = " ".join(text.split()).strip()
    return text[:max_chars].rstrip()


def _format_binding_str(entry: Mapping[str, Any]) -> str:
    mid = str(entry.get("bili_mid") or "").strip()
    target = str(entry.get("companion_umo") or entry.get("companion_user_id") or "").strip()
    parts = [
        target,
        _clean_binding_seg(entry.get("user_label")),
        _clean_binding_seg(entry.get("bili_name")),
        _clean_binding_seg(entry.get("note")),
    ]
    while len(parts) > 1 and not parts[-1]:
        parts.pop()
    return f"{mid}={'|'.join(parts)}"


def _parse_binding_entry(raw: Any, *, strict: bool = False) -> dict[str, str] | None:
    """Parse a whitelist binding from either a dict (Dashboard) or normalized string."""
    bili_mid = ""
    companion_user_id = ""
    companion_umo = ""
    user_label = ""
    bili_name = ""
    note = ""

    if isinstance(raw, Mapping):
        raw_mid = raw.get("bili_mid") or raw.get("mid") or raw.get("uid") or ""
        bili_mid = _normalize_bili_mid(raw_mid)
        if not bili_mid:
            if strict:
                raise ValueError(f"B 站 UID 格式无效（支持纯数字或个人空间链接）：{raw_mid}")
            return None
        companion_umo = str(raw.get("companion_umo") or "").strip()
        companion_user_id = str(raw.get("companion_user_id") or "").strip()
        target_raw = str(raw.get("companion_target") or "").strip()
        if target_raw and not companion_umo and not companion_user_id:
            if ":" in target_raw:
                companion_umo = target_raw
            else:
                companion_user_id = target_raw
        if companion_umo and not companion_user_id and ":" in companion_umo:
            companion_user_id = companion_umo.rsplit(":", 1)[-1].strip()
        user_label = _clean_binding_seg(raw.get("user_label") or raw.get("label"))
        bili_name = _clean_binding_seg(raw.get("bili_name"))
        note = _clean_binding_seg(raw.get("note"))
    elif isinstance(raw, str):
        line = raw.strip()
        if not line:
            return None
        if "=" not in line:
            if strict:
                raise ValueError(f"白名单绑定格式应为「B站UID=陪伴对象」：{line}")
            return None
        # Split on the LAST '=' before any '|' so URLs with query params stay safe
        pipe_idx = line.find("|")
        head = line if pipe_idx < 0 else line[:pipe_idx]
        tail = "" if pipe_idx < 0 else line[pipe_idx + 1 :]
        if "=" not in head:
            if strict:
                raise ValueError(f"白名单绑定格式应为「B站UID=陪伴对象」：{line}")
            return None
        left_raw, target_raw = head.rsplit("=", 1)
        bili_mid = _normalize_bili_mid(left_raw)
        if not bili_mid:
            if strict:
                raise ValueError(f"B 站 UID 格式无效（支持纯数字或个人空间链接）：{left_raw.strip()}")
            return None
        target_clean = target_raw.strip()
        if ":" in target_clean:
            companion_umo = target_clean
            companion_user_id = target_clean.rsplit(":", 1)[-1].strip()
        else:
            companion_user_id = target_clean
        segs = tail.split("|") if tail else []
        if len(segs) >= 1:
            user_label = _clean_binding_seg(segs[0])
        if len(segs) >= 2:
            bili_name = _clean_binding_seg(segs[1])
        if len(segs) >= 3:
            note = _clean_binding_seg(segs[2])
    else:
        if strict:
            raise ValueError("白名单绑定项必须为文本或绑定对象")
        return None

    if not companion_umo and not companion_user_id:
        if strict:
            raise ValueError(f"请为 B 站 UID {bili_mid} 选择对应的陪伴私聊对象")
        return None

    return {
        "bili_mid": bili_mid,
        "companion_user_id": companion_user_id,
        "companion_umo": companion_umo,
        "user_label": user_label,
        "bili_name": bili_name,
        "note": note,
    }


def _parse_whitelist_bindings_list(raw_list: Any, *, strict: bool = False) -> list[dict[str, str]]:
    if raw_list is None:
        return []
    if not isinstance(raw_list, (list, tuple)):
        if strict:
            raise ValueError("配置项 comment_interact.whitelist_bindings 必须为列表")
        return []
    dedup: dict[str, dict[str, str]] = {}
    order: list[str] = []
    for item in raw_list:
        if item is None:
            continue
        parsed = _parse_binding_entry(item, strict=strict)
        if parsed is None:
            continue
        mid = parsed["bili_mid"]
        if mid not in dedup:
            order.append(mid)
        dedup[mid] = parsed
    return [dedup[m] for m in order]


def _validate_config_value(
    sec_name: str,
    key: str,
    value: Any,
    meta: Mapping[str, Any],
) -> Any:
    """Strictly validate and coerce a single config leaf value against `_conf_schema.json` metadata."""
    full_key = f"{sec_name}.{key}"
    vtype = str(meta.get("type") or "").strip().lower()
    options = meta.get("options")

    if (sec_name, key) == ("decision", "provider_id"):
        if value is None:
            return ""
        if not isinstance(value, str):
            raise ValueError(f"配置项 {full_key} 必须为文本字符串")
        cleaned_pid = _COMPANION_TARGET_CTRL_RE.sub("", value).strip()
        if len(cleaned_pid) > 128:
            raise ValueError(f"配置项 {full_key} 长度不能超过 128 字符")
        return cleaned_pid

    if (sec_name, key) == ("decision", "enabled_scenes"):
        if not isinstance(value, (list, tuple)):
            raise ValueError(f"配置项 {full_key} 必须为列表")
        out_scenes: list[str] = []
        seen_scenes: set[str] = set()
        for item in value:
            if item is None:
                continue
            if not isinstance(item, str):
                raise ValueError(f"配置项 {full_key} 列表项必须为场景名称文本")
            sc = _COMPANION_TARGET_CTRL_RE.sub("", item).strip().lower()
            if not sc:
                continue
            if sc not in VALID_DECISION_SCENES:
                raise ValueError(
                    f"配置项 {full_key} 包含不支持的场景：{sc}（支持：{list(ALL_DECISION_SCENES)}）"
                )
            if sc not in seen_scenes:
                seen_scenes.add(sc)
                out_scenes.append(sc)
        return out_scenes

    if (sec_name, key) == ("companion", "target_user_ids"):
        if not isinstance(value, (list, tuple)):
            raise ValueError(f"配置项 {full_key} 必须为列表")
        out_tids: list[str] = []
        seen_tids: set[str] = set()
        for item in value:
            if item is None:
                continue
            if not isinstance(item, str):
                raise ValueError(f"配置项 {full_key} 列表项必须为文本字符串")
            cleaned_tid = _COMPANION_TARGET_CTRL_RE.sub("", item).strip()
            if not cleaned_tid:
                continue
            if len(cleaned_tid) > 160:
                raise ValueError(f"配置项 {full_key} 单项长度过长")
            if cleaned_tid not in seen_tids:
                seen_tids.add(cleaned_tid)
                out_tids.append(cleaned_tid)
        if len(out_tids) > _COMPANION_TARGET_IDS_MAX:
            raise ValueError(f"配置项 {full_key} 最多支持 {_COMPANION_TARGET_IDS_MAX} 个分享对象")
        return out_tids

    if (sec_name, key) == ("comment_interact", "whitelist_bindings"):
        parsed_bindings = _parse_whitelist_bindings_list(value, strict=True)
        return [_format_binding_str(b) for b in parsed_bindings]

    if (sec_name, key) == ("comment_interact", "owner_mid"):
        if isinstance(value, (bool, list, tuple, dict)):
            raise ValueError(f"配置项 {full_key} 必须为文本")
        sval = "" if value is None else str(value).strip()
        if not sval:
            return ""
        norm = _normalize_bili_mid(sval)
        if not norm:
            raise ValueError(f"主人 B 站 UID 格式无效（支持纯数字或空间链接）：{sval}")
        return norm

    if (sec_name, key) == ("comment_interact", "whitelist_mids"):
        if not isinstance(value, (list, tuple)):
            raise ValueError(f"配置项 {full_key} 必须为列表")
        out_mids: list[str] = []
        seen_mids: set[str] = set()
        for item in value:
            if item is None:
                continue
            if isinstance(item, (dict, list, tuple, bool)):
                raise ValueError(f"配置项 {full_key} 列表项必须为 B 站 UID 或空间链接")
            raw_s = str(item).strip()
            if not raw_s:
                continue
            norm = _normalize_bili_mid(raw_s)
            if not norm:
                raise ValueError(f"白名单 B 站 UID 格式无效：{raw_s}")
            if norm not in seen_mids:
                seen_mids.add(norm)
                out_mids.append(norm)
        return out_mids

    if (sec_name, key) == ("comment_interact", "douyin_owner_id"):
        return _clean_douyin_identifier(value, full_key=full_key)

    if (sec_name, key) == ("comment_interact", "douyin_reply_scope"):
        if isinstance(value, (bool, list, tuple, dict)):
            raise ValueError(f"配置项 {full_key} 必须为文本")
        scope_val = "owner_only" if value is None else str(value).strip().lower()
        if scope_val not in DOUYIN_REPLY_SCOPES:
            raise ValueError(f"配置项 {full_key} 仅支持以下选项：{list(DOUYIN_REPLY_SCOPES)}")
        return scope_val

    if (sec_name, key) == ("comment_interact", "douyin_whitelist_ids"):
        if not isinstance(value, (list, tuple)):
            raise ValueError(f"配置项 {full_key} 必须为列表")
        out_ids: list[str] = []
        seen_ids: set[str] = set()
        for item in value:
            if item is None:
                continue
            cleaned_id = _clean_douyin_identifier(item, full_key=full_key)
            if cleaned_id and cleaned_id not in seen_ids:
                seen_ids.add(cleaned_id)
                out_ids.append(cleaned_id)
        if len(out_ids) > _DOUYIN_ID_LIST_MAX:
            raise ValueError(f"配置项 {full_key} 最多支持 {_DOUYIN_ID_LIST_MAX} 个标识")
        return out_ids

    if (sec_name, key) == ("comment_interact", "douyin_whitelist_bindings"):
        if not isinstance(value, (list, tuple)):
            raise ValueError(f"配置项 {full_key} 必须为列表")
        dedup_bind: dict[str, str] = {}
        for item in value:
            if item is None:
                continue
            line_ok = _validate_douyin_binding_line(item, full_key=full_key)
            if line_ok:
                dedup_bind[line_ok.split("=", 1)[0]] = line_ok
        if len(dedup_bind) > _DOUYIN_ID_LIST_MAX:
            raise ValueError(f"配置项 {full_key} 最多支持 {_DOUYIN_ID_LIST_MAX} 条绑定")
        return list(dedup_bind.values())

    if vtype == "bool":
        if isinstance(value, bool):
            return value
        raise ValueError(f"配置项 {full_key} 必须为布尔值（true/false）")

    if vtype == "int":
        if isinstance(value, bool) or value is None:
            raise ValueError(f"配置项 {full_key} 必须为整数")
        if isinstance(value, int):
            num = value
        elif isinstance(value, float):
            if not math.isfinite(value) or not value.is_integer():
                raise ValueError(f"配置项 {full_key} 必须为整数")
            num = int(value)
        elif isinstance(value, str):
            cleaned = value.strip()
            if not cleaned:
                raise ValueError(f"配置项 {full_key} 必须为整数")
            try:
                num = int(cleaned, 10)
            except ValueError as exc:
                raise ValueError(f"配置项 {full_key} 必须为有效整数") from exc
        else:
            raise ValueError(f"配置项 {full_key} 必须为整数")
        if isinstance(options, list) and options and num not in options:
            raise ValueError(f"配置项 {full_key} 仅支持以下取值：{options}")
        if (sec_name, key) == ("extract", "bilibili_preferred_qn") and num not in (16, 32, 64, 80):
            raise ValueError(f"配置项 {full_key} 仅支持以下取值：[16, 32, 64, 80]")
        if (sec_name, key) == ("bilibili_risk", "write_max_per_day"):
            if num == UNLIMITED_CAP:
                return UNLIMITED_CAP
            if num < 1:
                raise ValueError(f"配置项 {full_key} 仅支持 -1（无上限）或不小于 1 的整数")
            return num
        if (sec_name, key) in _ZERO_UNLIMITED_NORMALIZE_KEYS and num == UNLIMITED_CAP:
            num = 0
        cap_bounds = _UNLIMITED_CAP_KEYS.get((sec_name, key))
        if cap_bounds is not None:
            lo, hi = cap_bounds
            if num == UNLIMITED_CAP:
                return UNLIMITED_CAP
            if num < lo:
                raise ValueError(f"配置项 {full_key} 仅支持 -1（无上限）或不小于 {lo} 的整数")
            if hi is not None and num > hi:
                raise ValueError(f"配置项 {full_key} 不能大于 {hi}")
            return num
        bounds = _CONFIG_NUMERIC_BOUNDS.get((sec_name, key))
        if bounds is not None:
            lo, hi = bounds
            if lo is not None and num < lo:
                raise ValueError(f"配置项 {full_key} 不能小于 {lo}")
            if hi is not None and num > hi:
                raise ValueError(f"配置项 {full_key} 不能大于 {hi}")
        return num

    if vtype == "float":
        if isinstance(value, bool) or value is None:
            raise ValueError(f"配置项 {full_key} 必须为数字")
        if isinstance(value, (int, float)):
            fval = float(value)
        elif isinstance(value, str):
            cleaned = value.strip()
            if not cleaned:
                raise ValueError(f"配置项 {full_key} 必须为数字")
            try:
                fval = float(cleaned)
            except ValueError as exc:
                raise ValueError(f"配置项 {full_key} 必须为有效数字") from exc
        else:
            raise ValueError(f"配置项 {full_key} 必须为数字")
        if not math.isfinite(fval):
            raise ValueError(f"配置项 {full_key} 不能为 NaN 或无穷大")
        bounds = _CONFIG_NUMERIC_BOUNDS.get((sec_name, key))
        if bounds is not None:
            lo, hi = bounds
            if lo is not None and fval < lo:
                raise ValueError(f"配置项 {full_key} 不能小于 {lo}")
            if hi is not None and fval > hi:
                raise ValueError(f"配置项 {full_key} 不能大于 {hi}")
        return fval

    if vtype == "list":
        if not isinstance(value, (list, tuple)):
            raise ValueError(f"配置项 {full_key} 必须为列表")
        is_provider_list = key.endswith("_provider_ids")
        out: list[str] = []
        seen_items: set[str] = set()
        for item in value:
            if item is None:
                continue
            if isinstance(item, (dict, list, tuple)) or (is_provider_list and isinstance(item, (bool, int, float))):
                raise ValueError(f"配置项 {full_key} 列表项必须为文本")
            s = str(item).strip()
            if not s:
                continue
            if is_provider_list:
                if s in seen_items:
                    continue
                seen_items.add(s)
            out.append(s)
        return out

    if vtype == "string":
        is_provider_slot = str(meta.get("_special") or "").startswith("select_provider") or key.endswith("_provider_id")
        if isinstance(value, (bool, list, tuple, dict)) or (is_provider_slot and isinstance(value, (int, float))):
            raise ValueError(f"配置项 {full_key} 必须为文本")
        sval = "" if value is None else str(value).strip()
        if isinstance(options, list) and options and sval not in options:
            raise ValueError(f"配置项 {full_key} 仅支持以下选项：{options}")
        if full_key == "network.proxy_url" and sval:
            sval = validate_proxy_url(sval)
        elif full_key == "browser.cdp_url":
            sval = validate_cdp_url(sval)
        elif full_key == "bilibili_risk.local_quiet_hours":
            sval = validate_local_quiet_hours(sval)
        return sval

    return copy.deepcopy(value)


def _get_astrbot_web_request() -> Any:
    """Resolve AstrBot's context-local `request` proxy lazily (testable without AstrBot)."""
    try:
        from astrbot.api.web import request as web_request

        return web_request
    except ImportError:
        return None


def _ok(data: Any, *, message: str = "") -> dict[str, Any]:
    return {"status": "ok", "message": message, "data": data}


def _err(message: str, *, code: str = "error", data: dict[str, Any] | None = None) -> dict[str, Any]:
    payload = dict(data or {})
    payload.setdefault("code", code)
    return {"status": "error", "message": message, "data": payload}


def _wrap_handler(handler: Callable[..., Any]) -> Callable[..., Any]:
    """Ensure every route returns a clean JSON envelope and never leaks raw 500 tracebacks."""

    @functools.wraps(handler)
    async def _wrapped(*args: Any, **kwargs: Any) -> dict[str, Any]:
        try:
            result = handler(*args, **kwargs)
            if inspect.isawaitable(result):
                result = await result
            return result
        except PermissionError as exc:
            return _err(str(exc) or "未授权访问", code="unauthorized")
        except ValueError as exc:
            return _err(str(exc) or "参数无效", code="invalid_argument")
        except Exception as exc:
            logger.warning(
                "[%s] Web API handler %s failed: %s: %s",
                PLUGIN_NAME,
                getattr(handler, "__name__", "unknown"),
                type(exc).__name__,
                exc,
            )
            return _err(f"操作失败：{exc}", code="internal_error")

    owner = getattr(handler, "__self__", None)
    if owner is not None:
        try:
            _wrapped.__self__ = owner  # type: ignore[attr-defined]
        except Exception:
            pass
    return _wrapped


def _read_provider_modalities(prov: Any) -> list[str]:
    """Delegate modality inspection to `understand.infer_provider_modalities` (single source of truth)."""
    return infer_provider_modalities(prov)


def _extract_provider_info(prov: Any, *, active_id: str = "") -> dict[str, Any]:
    meta = prov.meta() if callable(getattr(prov, "meta", None)) else None
    cfg = getattr(prov, "provider_config", None)
    cfg_map = cfg if isinstance(cfg, Mapping) else {}
    model_cfg = cfg_map.get("model_config") if isinstance(cfg_map.get("model_config"), Mapping) else {}
    pid = str(getattr(meta, "id", "") or cfg_map.get("id") or "").strip()
    ptype = str(getattr(meta, "type", "") or cfg_map.get("type") or "").strip()
    model = str(
        getattr(meta, "model", "")
        or getattr(prov, "model_name", "")
        or model_cfg.get("model", "")
        or cfg_map.get("model", "")
        or ""
    ).strip()
    modalities = _read_provider_modalities(prov)
    recommended = provider_is_vision_recommended(prov)
    return {
        "id": pid,
        "model": model,
        "type": ptype,
        "modalities": modalities,
        "is_active": bool(pid and active_id and pid == active_id),
        "recommended": recommended,
    }


class VideoWatchWebAPI:
    """Owns and registers all 44 Dashboard Web API routes for `astrbot_plugin_video_watch`."""

    def __init__(
        self,
        plugin: Any,
        *,
        request_getter: Callable[[], Any] | None = None,
    ) -> None:
        self.plugin = plugin
        self._request_getter = request_getter or _get_astrbot_web_request
        self._config_lock = asyncio.Lock()
        self._registered_routes: list[tuple[str, object]] = []
        self._bili_qr_sessions: dict[str, dict[str, Any]] = {}
        self._douyin_qr_sessions: dict[str, dict[str, Any]] = {}
        self._ui_theme_fallback: dict[str, str] = {}
        self._cover_proxy = CoverProxyFetcher()
        self._cover_backfill = CoverBackfillManager()
        self._schema_defaults, self._allowed_keys, self._schema_meta = _load_schema_defaults()

    # ------------------------------------------------------------------
    # Route Registration & Hot-Reload Cleanup
    # ------------------------------------------------------------------

    def route_specs(self) -> list[tuple[str, Callable[..., Any], list[str], str]]:
        return [
            (f"{API_PREFIX}/status", self.api_status, ["GET"], "Video watch overview status"),
            (f"{API_PREFIX}/providers", self.api_providers, ["GET"], "List available AstrBot LLM & STT providers"),
            (f"{API_PREFIX}/config", self.api_get_config, ["GET"], "Read structured plugin configuration"),
            (f"{API_PREFIX}/config", self.api_save_config, ["POST"], "Update and hot-apply plugin configuration"),
            (f"{API_PREFIX}/preset", self.api_apply_preset, ["POST"], "Apply guided setup scene preset"),
            (f"{API_PREFIX}/auth/bilibili/qr/start", self.api_bili_qr_start, ["POST"], "Start Bilibili QR login"),
            (f"{API_PREFIX}/auth/bilibili/qr/poll", self.api_bili_qr_poll, ["GET"], "Poll Bilibili QR login"),
            (f"{API_PREFIX}/auth/bilibili/logout", self.api_bili_logout, ["POST"], "Logout Bilibili account"),
            (f"{API_PREFIX}/bilibili/room-access", self.api_room_media, ["POST"], "Manage Watch Together private Bilibili room playback access"),
            (f"{API_PREFIX}/auth/bilibili/cookie", self.api_bili_cookie_import, ["POST"], "Import Bilibili credentials"),
            (f"{API_PREFIX}/auth/douyin/qr/start", self.api_douyin_qr_start, ["POST"], "Start Douyin QR login"),
            (f"{API_PREFIX}/auth/douyin/qr/poll", self.api_douyin_qr_poll, ["GET"], "Poll Douyin QR login"),
            (f"{API_PREFIX}/auth/douyin/logout", self.api_douyin_logout, ["POST"], "Logout Douyin account"),
            (f"{API_PREFIX}/auth/douyin/cookie", self.api_douyin_cookie, ["POST"], "Emergency Douyin cookie import"),
            (f"{API_PREFIX}/auth/qr/push-qq", self.api_qr_push_to_qq, ["POST"], "Push active login QR and link to paired QQ"),
            (f"{API_PREFIX}/friends", self.api_friends, ["GET"], "List Douyin recent friends and companion targets"),
            (f"{API_PREFIX}/platform/toggle", self.api_platform_toggle, ["POST"], "Create or toggle Douyin DM platform instance"),
            (f"{API_PREFIX}/test/watch", self.api_test_watch, ["POST"], "Live video watch sandbox"),
            (f"{API_PREFIX}/test/selftest", self.api_test_selftest, ["POST"], "Run structured plugin selftest"),
            (f"{API_PREFIX}/test/role-gate", self.api_test_role_gate, ["POST"], "Preview LLM role-state browse gate judgment"),
            (f"{API_PREFIX}/breaker/reset", self.api_breaker_reset, ["POST"], "Reset circuit breaker"),
            (f"{API_PREFIX}/history", self.api_history, ["GET"], "List watched/shared video history"),
            (f"{API_PREFIX}/history/cover-proxy", self.api_history_cover_proxy, ["GET"], "Fetch allowlisted video cover thumbnail via same-origin proxy"),
            (f"{API_PREFIX}/history/search", self.api_history_search, ["GET"], "Search watched video memory via FTS5 & optional embeddings"),
            (f"{API_PREFIX}/history/pin", self.api_history_pin, ["POST"], "Pin or unpin a watched video memory"),
            (f"{API_PREFIX}/history/refresh-candidates", self.api_history_refresh_candidates, ["GET"], "List aged low-quality video memories eligible for refresh"),
            (f"{API_PREFIX}/history/refresh", self.api_history_refresh, ["POST"], "Re-fetch and refresh a single video memory digest"),
            (f"{API_PREFIX}/history/retry", self.api_history_retry, ["POST"], "One-click retry a failed or watched video record with live timing"),
            (f"{API_PREFIX}/history/rejected", self.api_history_rejected, ["GET"], "List gate-rejected video memories and dual-gate audit trail"),
            (f"{API_PREFIX}/history/restore", self.api_history_restore, ["POST"], "Restore a retained gate-rejected video memory"),
            (f"{API_PREFIX}/history/archive", self.api_history_archive, ["POST"], "Preview or archive cold low-importance video memories"),
            (f"{API_PREFIX}/topics", self.api_topics, ["GET"], "List synthesized cross-video topic digests"),
            (f"{API_PREFIX}/topics/synthesize", self.api_topics_synthesize, ["POST"], "Synthesize cross-video topic digests on demand"),
            (f"{API_PREFIX}/watchlist", self.api_watchlist, ["GET"], "List user-recommended watchlist items"),
            (f"{API_PREFIX}/watchlist/add", self.api_watchlist_add, ["POST"], "Add URL, BV ID, or topic to watchlist"),
            (f"{API_PREFIX}/watchlist/delete", self.api_watchlist_delete, ["POST"], "Delete a watchlist item by ID"),
            (f"{API_PREFIX}/taste", self.api_taste, ["GET"], "Read 7-day watch taste profile and 30-day skipped UPs"),
            (f"{API_PREFIX}/taste/profile", self.api_get_interest_profile, ["GET"], "Read editable persona-driven interest profile"),
            (f"{API_PREFIX}/taste/profile", self.api_save_interest_profile, ["POST"], "Save or merge editable persona-driven interest profile"),
            (f"{API_PREFIX}/taste/profile/draft", self.api_draft_interest_profile, ["POST"], "Generate candidate interest entries from active persona"),
            (f"{API_PREFIX}/comment-interact/status", self.api_comment_interact_status, ["GET"], "Read Bilibili comment @-interact status and history"),
            (f"{API_PREFIX}/comment-interact/run", self.api_comment_interact_run, ["POST"], "Trigger one-shot Bilibili comment @-interact poll or dry-run"),
            (f"{API_PREFIX}/ui/theme", self.api_set_ui_theme, ["POST"], "Persist dashboard UI theme preference"),
            (f"{API_PREFIX}/token-usage", self._handle_token_usage, ["GET"], "Read token usage analytics and recent model call history"),
        ]

    def register(self) -> int:
        """Register all 44 routes on `plugin.context.register_web_api()`."""
        ctx = getattr(self.plugin, "context", None)
        register_fn = getattr(ctx, "register_web_api", None) if ctx is not None else None
        if not callable(register_fn):
            logger.info("[%s] Host does not expose register_web_api(); skipping Web API mount.", PLUGIN_NAME)
            return 0

        self.unregister()
        registered_list = getattr(ctx, "registered_web_apis", None)
        snapshot = list(registered_list) if isinstance(registered_list, list) else None
        try:
            for route, handler, methods, desc in self.route_specs():
                wrapped = _wrap_handler(handler)
                register_fn(route, wrapped, methods, desc)
                self._registered_routes.append((route, wrapped))
        except Exception:
            if snapshot is not None and isinstance(registered_list, list):
                registered_list[:] = snapshot
                self._registered_routes.clear()
            else:
                self.unregister()
            raise
        return len(self._registered_routes)

    def unregister(self) -> int:
        """Remove owned routes from `context.registered_web_apis` for clean hot-reload."""
        self._cover_backfill.cancel_all()
        if not self._registered_routes:
            return 0
        ctx = getattr(self.plugin, "context", None)
        registered_list = getattr(ctx, "registered_web_apis", None) if ctx is not None else None
        owned = {(route, id(handler)) for route, handler in self._registered_routes}
        removed = 0
        if isinstance(registered_list, list):
            before = len(registered_list)
            registered_list[:] = [
                item
                for item in registered_list
                if not (
                    isinstance(item, tuple)
                    and len(item) >= 2
                    and (item[0], id(item[1])) in owned
                )
            ]
            removed = before - len(registered_list)
        self._registered_routes.clear()
        return removed

    # ------------------------------------------------------------------
    # Request Helpers & Auth Guard
    # ------------------------------------------------------------------

    def _current_request(self) -> Any:
        return self._request_getter()

    def _require_operator(self) -> str:
        req = self._current_request()
        username = str(getattr(req, "username", "") or "").strip() if req is not None else ""
        if not username:
            raise PermissionError("未授权：请先登录 AstrBot 管理后台")
        return username

    async def _read_json_body(self) -> dict[str, Any]:
        req = self._current_request()
        if req is None:
            return {}
        json_fn = getattr(req, "json", None)
        if callable(json_fn):
            raw = json_fn(default={})
            if inspect.isawaitable(raw):
                raw = await raw
            if isinstance(raw, Mapping):
                return dict(raw)
        return {}

    def _query_param(self, key: str, default: str = "") -> str:
        req = self._current_request()
        if req is None:
            return default
        query = getattr(req, "query", None)
        if query is None:
            return default
        getter = getattr(query, "get", None)
        if callable(getter):
            val = getter(key, default)
            return str(val) if val is not None else default
        return default

    def _prune_qr_sessions(self, bucket: dict[str, dict[str, Any]]) -> None:
        now = time.time()
        expired_keys = [k for k, v in bucket.items() if now - float(v.get("created_at", 0)) > QR_SESSION_TTL_S * 2]
        for k in expired_keys:
            bucket.pop(k, None)
        while len(bucket) > MAX_QR_SESSIONS:
            oldest = min(bucket.items(), key=lambda kv: float(kv[1].get("created_at", 0)))[0]
            bucket.pop(oldest, None)

    # ------------------------------------------------------------------
    # Config Merge & Introspection Helpers
    # ------------------------------------------------------------------

    def _build_full_config_view(self) -> dict[str, Any]:
        raw_cfg = getattr(self.plugin, "config", None)
        cfg_map = raw_cfg if isinstance(raw_cfg, Mapping) else {}
        merged: dict[str, Any] = {}
        for sec_name, sec_defaults in self._schema_defaults.items():
            current_sec = cfg_map.get(sec_name)
            sec_out = copy.deepcopy(sec_defaults)
            if isinstance(current_sec, Mapping):
                allowed = self._allowed_keys.get(sec_name, set())
                for k, v in current_sec.items():
                    if k in allowed:
                        sec_out[k] = copy.deepcopy(v)
            merged[sec_name] = sec_out
        return merged

    def _sync_douyin_platform_config(
        self,
        douyin_dm_cfg: Mapping[str, Any],
        *,
        save_sync: bool = True,
    ) -> Callable[[], Any] | None:
        """Sync `douyin_dm` settings to AstrBot's `platform` `douyin` entry and live adapter config."""
        watched = [
            str(x).strip()
            for x in (douyin_dm_cfg.get("watched_conversations") or [])
            if str(x).strip()
        ]
        active_poll = _safe_int(douyin_dm_cfg.get("active_poll_seconds"), 4, lo=1, hi=300)
        idle_poll = _safe_int(douyin_dm_cfg.get("idle_poll_seconds"), 18, lo=2, hi=600)

        pending_core_saver: Callable[[], Any] | None = None
        ctx = getattr(self.plugin, "context", None)
        get_cfg = getattr(ctx, "get_config", None) if ctx is not None else None
        if callable(get_cfg):
            try:
                core_cfg = get_cfg()
                platforms = core_cfg.get("platform") if isinstance(core_cfg, Mapping) else None
                if isinstance(platforms, list):
                    changed = False
                    for entry in platforms:
                        if isinstance(entry, dict) and str(entry.get("type", "")).strip() == "douyin":
                            entry["watched_conversations"] = list(watched)
                            entry["active_poll_seconds"] = active_poll
                            entry["idle_poll_seconds"] = idle_poll
                            changed = True
                    if changed:
                        save_core = getattr(core_cfg, "save_config", None)
                        if callable(save_core):
                            if save_sync:
                                save_core()
                            else:
                                pending_core_saver = save_core
            except Exception as exc:
                logger.debug("Syncing douyin_dm to core platform config skipped: %s", exc)

        # Also update any live running Douyin adapter's config dict immediately
        adapters: list[Any] = []
        pm = getattr(ctx, "platform_manager", None) if ctx is not None else None
        get_insts = getattr(pm, "get_insts", None) if pm is not None else None
        if callable(get_insts):
            try:
                for inst in get_insts() or ():
                    meta = inst.meta() if callable(getattr(inst, "meta", None)) else None
                    if getattr(meta, "name", "") == "douyin":
                        adapters.append(inst)
            except Exception:
                pass
        try:
            from ..providers.douyin.dm_adapter import get_active_douyin_adapter

            act = get_active_douyin_adapter()
            if act is not None and act not in adapters:
                adapters.append(act)
        except Exception:
            pass
        for inst in adapters:
            inst_cfg = getattr(inst, "config", None)
            if isinstance(inst_cfg, dict):
                inst_cfg["watched_conversations"] = list(watched)
                inst_cfg["active_poll_seconds"] = active_poll
                inst_cfg["idle_poll_seconds"] = idle_poll
        return pending_core_saver

    async def _apply_config_patch(self, patch: Mapping[str, Any]) -> dict[str, Any]:
        async with self._config_lock:
            return await self._apply_config_patch_unlocked(patch)

    async def _apply_config_patch_unlocked(self, patch: Mapping[str, Any]) -> dict[str, Any]:
        # Phase 1: strictly validate and coerce ALL incoming values BEFORE mutating plugin.config
        validated: dict[str, dict[str, Any]] = {}
        for sec_name, sec_patch in patch.items():
            if sec_name not in self._allowed_keys:
                continue
            if not isinstance(sec_patch, Mapping):
                raise ValueError(f"配置分组 {sec_name} 必须为对象")
            allowed = self._allowed_keys[sec_name]
            sec_meta = self._schema_meta.get(sec_name, {})
            sec_clean: dict[str, Any] = {}
            for k, v in sec_patch.items():
                if k in allowed:
                    sec_clean[k] = _validate_config_value(sec_name, k, v, sec_meta.get(k, {}))
            if sec_clean:
                validated[sec_name] = sec_clean

        # Phase 2: apply validated values atomically
        target_cfg = getattr(self.plugin, "config", None)
        if not isinstance(target_cfg, Mapping):
            target_cfg = {}
            self.plugin.config = target_cfg

        for sec_name, sec_clean in validated.items():
            existing = target_cfg.get(sec_name)
            if not isinstance(existing, dict):
                existing = copy.deepcopy(self._schema_defaults.get(sec_name, {}))
                target_cfg[sec_name] = existing
            for k, v in sec_clean.items():
                existing[k] = copy.deepcopy(v)

        saver = getattr(target_cfg, "save_config", None)
        if callable(saver):
            await asyncio.to_thread(saver)

        if "douyin_dm" in validated:
            merged_now = self._build_full_config_view()
            core_saver = self._sync_douyin_platform_config(
                merged_now.get("douyin_dm", {}), save_sync=False
            )
            if callable(core_saver):
                await asyncio.to_thread(core_saver)

        reloader = getattr(self.plugin, "apply_config_update", None)
        if callable(reloader):
            res = reloader()
            if inspect.isawaitable(res):
                await res

        # Also ensure live runtime modules hot-sync when plugin tests stub apply_config_update
        merged_after = self._build_full_config_view()
        if "comment_interact" in validated:
            ci_obj = getattr(self.plugin, "comment_interactor", None)
            upd_ci = getattr(ci_obj, "update_config", None) if ci_obj is not None else None
            if callable(upd_ci):
                try:
                    upd_ci(merged_after)
                except Exception:
                    pass
            dy_ci_obj = getattr(self.plugin, "douyin_comment_interactor", None)
            upd_dy = getattr(dy_ci_obj, "update_config", None) if dy_ci_obj is not None else None
            if callable(upd_dy):
                try:
                    upd_dy(merged_after)
                except Exception:
                    pass
        if "memory" in validated:
            ts_obj = getattr(self.plugin, "topic_synthesizer", None)
            upd_ts = getattr(ts_obj, "update_config", None) if ts_obj is not None else None
            if callable(upd_ts):
                try:
                    upd_ts(merged_after)
                except Exception:
                    pass
        if "proactive" in validated:
            pro_obj = getattr(self.plugin, "proactive", None)
            if pro_obj is not None:
                try:
                    from ..companion.proactive import ProactiveConfig

                    pro_obj.proactive_config = ProactiveConfig.from_plugin_config(merged_after)
                except Exception:
                    pass
        if "decision" in validated:
            dc_obj = getattr(self.plugin, "decision_client", None)
            upd_dc = getattr(dc_obj, "update_config", None) if dc_obj is not None else None
            if callable(upd_dc):
                try:
                    upd_dc(merged_after)
                except Exception:
                    pass
        if "companion" in validated:
            bridge_obj = getattr(self.plugin, "bridge", None)
            if bridge_obj is not None:
                try:
                    from ..companion.bridge import CompanionBridgeConfig

                    cur_bcfg = getattr(bridge_obj, "config", None)
                    if cur_bcfg is None or isinstance(cur_bcfg, CompanionBridgeConfig):
                        bridge_obj.config = CompanionBridgeConfig.from_plugin_config(merged_after)
                    elif isinstance(cur_bcfg, dict):
                        comp_after = merged_after.get("companion", {})
                        if isinstance(comp_after, Mapping):
                            cur_bcfg.update(comp_after)
                    else:
                        new_bcfg = CompanionBridgeConfig.from_plugin_config(merged_after)
                        for attr in (
                            "prefer_private_companion",
                            "source_owner",
                            "contact_purpose",
                            "target_user_ids",
                        ):
                            setattr(cur_bcfg, attr, getattr(new_bcfg, attr))
                except Exception:
                    pass

        return merged_after

    def _inspect_platform_status(self, platform_type: str, default_id: str, label: str) -> dict[str, Any]:
        ctx = getattr(self.plugin, "context", None)
        exists = False
        plat_id = default_id
        enabled = False
        running = False

        # 1. Check core config platform list
        get_cfg = getattr(ctx, "get_config", None) if ctx is not None else None
        if callable(get_cfg):
            try:
                core_cfg = get_cfg()
                platforms = core_cfg.get("platform") if isinstance(core_cfg, Mapping) else None
                if isinstance(platforms, list):
                    for entry in platforms:
                        if isinstance(entry, Mapping) and str(entry.get("type", "")).strip() == platform_type:
                            exists = True
                            plat_id = str(entry.get("id") or default_id)
                            enabled = bool(entry.get("enable", False))
                            break
            except Exception:
                pass

        # 2. Check live running status via platform_manager
        pm = getattr(ctx, "platform_manager", None) if ctx is not None else None
        live_inst: Any = None
        if pm is not None:
            get_stats = getattr(pm, "get_all_stats", None)
            if callable(get_stats):
                try:
                    stats = get_stats()
                    items = stats.get("platforms", []) if isinstance(stats, Mapping) else []
                    for item in items:
                        if not isinstance(item, Mapping):
                            continue
                        if (
                            str(item.get("type", "")).strip() == platform_type
                            or str(item.get("id", "")).strip() == plat_id
                        ):
                            exists = True
                            if item.get("id"):
                                plat_id = str(item["id"])
                            st = str(item.get("status", "")).lower()
                            if st == "running":
                                running = True
                                enabled = True
                except Exception:
                    pass
            get_insts = getattr(pm, "get_insts", None)
            if callable(get_insts):
                try:
                    for inst in get_insts() or ():
                        meta = inst.meta() if callable(getattr(inst, "meta", None)) else None
                        if getattr(meta, "name", "") == platform_type:
                            live_inst = inst
                            exists = True
                            plat_id = str(getattr(meta, "id", "") or plat_id)
                            st = str(getattr(getattr(inst, "status", ""), "value", getattr(inst, "status", ""))).lower()
                            if st == "running":
                                running = True
                                enabled = True
                except Exception:
                    pass

        client_healthy: bool | None = None
        poll_state = ""
        rate_limited = False
        last_error = ""
        act: Any = live_inst if callable(getattr(live_inst, "status_snapshot", None)) else None
        if act is None and platform_type == "douyin":
            try:
                from ..providers.douyin.dm_adapter import get_active_douyin_adapter

                act = get_active_douyin_adapter()
            except Exception:
                act = None
        if act is not None and callable(getattr(act, "status_snapshot", None)):
            try:
                snap = act.status_snapshot()
                client_healthy = bool(snap.get("client_healthy", False))
                poll_state = str(snap.get("poll_state") or "")
                rate_limited = bool(snap.get("rate_limited", False))
                last_error = str(snap.get("last_error") or "")
            except Exception:
                pass

        return {
            "exists": exists,
            "id": plat_id,
            "enabled": enabled,
            "running": running,
            "client_healthy": client_healthy,
            "poll_state": poll_state,
            "rate_limited": rate_limited,
            "last_error": last_error,
            "label": label,
        }

    def _active_chat_provider_id(self, umo: str = "") -> str:
        ctx = getattr(self.plugin, "context", None)
        if not host_chat_providers_ready(
            ctx, astrbot_loaded=getattr(self.plugin, "_astrbot_loaded", None)
        ):
            return ""
        getter = getattr(ctx, "get_using_provider", None) if ctx is not None else None
        if callable(getter):
            prov = None
            target_umo = str(umo or "").strip()
            if target_umo:
                try:
                    prov = getter(umo=target_umo)
                except TypeError:
                    try:
                        prov = getter(target_umo)
                    except TypeError:
                        prov = None
                except Exception:
                    prov = None
            if prov is None:
                try:
                    prov = getter()
                except Exception:
                    prov = None
            if prov is not None:
                try:
                    meta = prov.meta() if callable(getattr(prov, "meta", None)) else None
                    pid = str(getattr(meta, "id", "") or "").strip()
                    if pid:
                        return pid
                except Exception:
                    pass
        return ""

    def _inspect_stt_status(self, configured_stt_id: str = "") -> dict[str, Any]:
        """Probe AstrBot's configured STT providers without raising on older/test hosts."""
        ctx = getattr(self.plugin, "context", None)
        stt_items: list[dict[str, Any]] = []
        active_stt_id = ""
        active_stt_model = ""

        get_using_stt = (
            getattr(ctx, "get_using_stt_provider", None)
            if ctx is not None
            and host_stt_providers_ready(
                ctx, astrbot_loaded=getattr(self.plugin, "_astrbot_loaded", None)
            )
            else None
        )
        if callable(get_using_stt):
            try:
                using_prov = get_using_stt()
                if using_prov is not None:
                    info = _extract_provider_info(using_prov)
                    active_stt_id = str(info.get("id") or "").strip()
                    active_stt_model = str(info.get("model") or active_stt_id).strip()
            except Exception as exc:
                logger.debug("get_using_stt_provider failed: %s", exc)

        get_all_stt = getattr(ctx, "get_all_stt_providers", None) if ctx is not None else None
        if callable(get_all_stt):
            try:
                for prov in get_all_stt() or ():
                    info = _extract_provider_info(prov, active_id=active_stt_id)
                    if info["id"]:
                        stt_items.append(
                            {
                                "id": info["id"],
                                "model": info["model"],
                                "type": info["type"],
                                "is_active": bool(active_stt_id and info["id"] == active_stt_id),
                            }
                        )
            except Exception as exc:
                logger.debug("get_all_stt_providers failed: %s", exc)

        configured = str(configured_stt_id or "").strip()
        effective_id = configured or active_stt_id or (stt_items[0]["id"] if stt_items else "")
        effective_label = ""
        if effective_id:
            for item in stt_items:
                if item["id"] == effective_id:
                    effective_label = _format_provider_label(item["id"], item["model"])
                    break
            if not effective_label:
                effective_label = (
                    _format_provider_label(effective_id, active_stt_model)
                    if effective_id == active_stt_id
                    else effective_id
                )

        available = bool(stt_items or active_stt_id)
        return {
            "available": available,
            "configured_id": configured,
            "active_id": active_stt_id,
            "effective_id": effective_id,
            "effective_label": effective_label,
            "count": len(stt_items) if stt_items else (1 if active_stt_id else 0),
            "providers": stt_items,
        }

    async def _inspect_embedding_status(self, configured_embedding_id: str = "") -> dict[str, Any]:
        """Probe AstrBot's configured embedding providers safely (fail-open across 4.27-4.30)."""
        ctx = getattr(self.plugin, "context", None)
        items: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        active_id = ""
        active_model = ""

        # Optional active/default embedding provider lookup if host exposes one
        if ctx is not None:
            for attr_name in ("get_using_embedding_provider_async", "get_using_embedding_provider"):
                fn = getattr(ctx, attr_name, None)
                if not callable(fn):
                    continue
                try:
                    raw_active = fn()
                    if inspect.isawaitable(raw_active):
                        raw_active = await raw_active
                    if raw_active is not None:
                        meta = raw_active.meta() if callable(getattr(raw_active, "meta", None)) else None
                        p_cfg = getattr(raw_active, "provider_config", None)
                        p_cfg_map = p_cfg if isinstance(p_cfg, Mapping) else {}
                        aid = str(
                            getattr(meta, "id", "")
                            or getattr(raw_active, "id", "")
                            or p_cfg_map.get("id")
                            or ""
                        ).strip()
                        if aid:
                            active_id = aid
                            active_model = str(
                                getattr(raw_active, "model", "")
                                or p_cfg_map.get("embedding_model")
                                or p_cfg_map.get("model")
                                or getattr(meta, "model", "")
                                or aid
                            ).strip()
                            break
                except Exception as exc:
                    logger.debug("%s failed: %s", attr_name, exc)

        raw_providers: list[Any] = []
        if ctx is not None:
            get_all_emb = getattr(ctx, "get_all_embedding_providers", None)
            if callable(get_all_emb):
                try:
                    raw_providers = list(get_all_emb() or ())
                except Exception as exc:
                    logger.debug("get_all_embedding_providers failed: %s", exc)
            if not raw_providers:
                pm = getattr(ctx, "provider_manager", None)
                pm_insts = getattr(pm, "embedding_provider_insts", None) if pm is not None else None
                if isinstance(pm_insts, (list, tuple)):
                    raw_providers = list(pm_insts)

        for prov in raw_providers:
            if prov is None:
                continue
            try:
                meta = prov.meta() if callable(getattr(prov, "meta", None)) else None
                p_cfg = getattr(prov, "provider_config", None)
                p_cfg_map = p_cfg if isinstance(p_cfg, Mapping) else {}
                pid = str(
                    getattr(meta, "id", "")
                    or getattr(prov, "id", "")
                    or p_cfg_map.get("id")
                    or ""
                ).strip()
                if not pid or pid in seen_ids:
                    continue
                seen_ids.add(pid)
                model_name = str(
                    getattr(prov, "model", "")
                    or p_cfg_map.get("embedding_model")
                    or p_cfg_map.get("model")
                    or getattr(meta, "model", "")
                    or ""
                ).strip()
                ptype = str(
                    getattr(meta, "type", "")
                    or p_cfg_map.get("type")
                    or ""
                ).strip()
                dim = 0
                get_dim = getattr(prov, "get_dim", None)
                if callable(get_dim):
                    try:
                        dim = _safe_int(get_dim(), 0, lo=0)
                    except Exception:
                        dim = 0
                items.append(
                    {
                        "id": pid,
                        "model": model_name,
                        "type": ptype,
                        "dim": dim,
                        "is_active": bool(active_id and pid == active_id),
                    }
                )
            except Exception as exc:
                logger.debug("Inspecting embedding provider skipped: %s", exc)

        configured = str(configured_embedding_id or "").strip()
        effective_id = configured or active_id or (items[0]["id"] if items else "")
        effective_label = ""
        if effective_id:
            for item in items:
                if item["id"] == effective_id:
                    effective_label = _format_provider_label(item["id"], item["model"])
                    break
            if not effective_label:
                effective_label = (
                    _format_provider_label(effective_id, active_model)
                    if effective_id == active_id
                    else effective_id
                )

        available = bool(items or active_id)
        return {
            "items": items,
            "available": available,
            "configured_id": configured,
            "active_id": active_id,
            "effective_id": effective_id,
            "effective_label": effective_label,
            "count": len(items) if items else (1 if active_id else 0),
        }

    def _inspect_decision_status(self, configured_decision_id: str = "") -> dict[str, Any]:
        """Probe AstrBot's configured `ProviderType.DECISION` providers silently (fail-open across 4.27-4.30)."""
        ctx = getattr(self.plugin, "context", None)
        dc = getattr(self.plugin, "decision_client", None)
        rtypes = getattr(dc, "_injected_types", None) if dc is not None else None
        extra_provs = getattr(dc, "_mock_providers", ()) if dc is not None else ()
        return inspect_decision_providers(
            ctx,
            configured_provider_id=configured_decision_id,
            runtime_types=rtypes,
            extra_providers=extra_provs,
        )

    def _captcha_cooldown_seconds(self) -> int:
        cfg = self._build_full_config_view()
        mins = _safe_int(cfg.get("policy", {}).get("captcha_cooldown_minutes", 120), 120, lo=1)
        return max(60, mins * 60)

    def _reset_bili_runtime_breakers(self) -> None:
        """Reset in-memory Bilibili risk gate, comment cooldowns, and live DM adapter cooldowns."""
        clear_bili = getattr(self.plugin, "clear_bilibili_adapter_breaker", None)
        if callable(clear_bili):
            try:
                clear_bili()
            except Exception:
                pass
        bili_http = getattr(self.plugin, "bili_http_client", None)
        risk_gate = getattr(bili_http, "risk_gate", None) if bili_http is not None else None
        reset_gate = (
            (getattr(risk_gate, "clear_all", None) or getattr(risk_gate, "reset", None))
            if risk_gate is not None
            else None
        )
        if callable(reset_gate):
            try:
                reset_gate()
            except Exception:
                pass
        bili_comment = getattr(self.plugin, "bili_comment_client", None)
        clear_cd = getattr(bili_comment, "clear_cooldowns", None) if bili_comment is not None else None
        if callable(clear_cd):
            try:
                clear_cd()
            except Exception:
                pass
        dm_adapter = self._find_primary_bili_dm_adapter()
        clear_dm = getattr(dm_adapter, "clear_rate_limit", None) if dm_adapter is not None else None
        if callable(clear_dm):
            try:
                clear_dm()
            except Exception:
                pass

    def _find_primary_bili_dm_adapter(self) -> Any:
        finder = getattr(self.plugin, "_find_live_bili_dm_adapters", None)
        if callable(finder):
            try:
                items = list(finder() or ())
                if items:
                    return items[0]
            except Exception:
                pass
        return getattr(self.plugin, "bili_dm_adapter", None)

    def _get_or_init_bili_risk_hub(self, cfg: Mapping[str, Any] | None = None) -> BilibiliRiskHub | None:
        hub = getattr(self.plugin, "bili_risk_hub", None)
        if hub is not None:
            return hub
        store = getattr(self.plugin, "store", None)
        watch_cfg = getattr(self.plugin, "watch_config", None)
        if store is None and watch_cfg is None and cfg is None:
            return None
        hub = BilibiliRiskHub(store=store, config=(watch_cfg or cfg))
        try:
            setattr(self.plugin, "bili_risk_hub", hub)
        except Exception:
            pass
        return hub

    async def _build_bili_risk_snapshot(self, cfg: Mapping[str, Any]) -> dict[str, Any]:
        """Build the locked `bili_risk` projection for `GET /status` and `POST /breaker/reset`."""
        risk_cfg = cfg.get("bilibili_risk", {}) if isinstance(cfg.get("bilibili_risk"), Mapping) else {}
        store = getattr(self.plugin, "store", None)
        hub = getattr(self.plugin, "bili_risk_hub", None)
        dm_adapter = self._find_primary_bili_dm_adapter()
        if hub is not None and callable(getattr(hub, "get_snapshot", None)):
            try:
                snap = await hub.get_snapshot(
                    store=store,
                    comment_client=getattr(self.plugin, "bili_comment_client", None),
                    http_client=getattr(self.plugin, "bili_http_client", None),
                    dm_adapter=dm_adapter,
                )
                if isinstance(snap, Mapping):
                    return dict(snap)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("[%s] bili_risk snapshot degraded softly: %s", PLUGIN_NAME, exc)

        fallback_hub = BilibiliRiskHub(store=store, config=risk_cfg)
        return await fallback_hub.get_snapshot(
            store=store,
            comment_client=getattr(self.plugin, "bili_comment_client", None),
            http_client=getattr(self.plugin, "bili_http_client", None),
            dm_adapter=dm_adapter,
        )

    # ------------------------------------------------------------------
    # 1. GET /status
    # ------------------------------------------------------------------

    @staticmethod
    def _normalize_ui_theme(raw: Any) -> str:
        val = str(raw or "").strip().lower()
        aliases = {"system": "auto", "light": "courtyard", "dark": "night"}
        val = aliases.get(val, val)
        if val in ("auto", "courtyard", "dawn", "dusk", "night", "walnut", "contrast"):
            return val
        return ""

    async def _load_ui_theme(self, username: str) -> str:
        store = getattr(self.plugin, "store", None)
        get_pref = getattr(store, "get_ui_pref", None) if store is not None else None
        if callable(get_pref):
            for pref_key in (f"theme:{username}", "theme"):
                try:
                    raw = await get_pref(pref_key, "")
                    norm = self._normalize_ui_theme(raw)
                    if norm:
                        return norm
                except Exception:
                    pass
        for fb_key in (username, "__default__"):
            norm = self._normalize_ui_theme(self._ui_theme_fallback.get(fb_key, ""))
            if norm:
                return norm
        return ""

    async def api_set_ui_theme(self) -> dict[str, Any]:
        username = self._require_operator()
        ensure = getattr(self.plugin, "_ensure_initialized", None)
        if callable(ensure):
            await ensure()

        body = await self._read_json_body()
        theme = self._normalize_ui_theme(body.get("theme"))
        if not theme:
            return _err(
                "无效的主题名称（支持 auto/courtyard/dawn/dusk/night/walnut/contrast）",
                code="invalid_argument",
            )

        self._ui_theme_fallback[username] = theme
        self._ui_theme_fallback["__default__"] = theme
        store = getattr(self.plugin, "store", None)
        set_pref = getattr(store, "set_ui_pref", None) if store is not None else None
        if callable(set_pref):
            try:
                await set_pref(f"theme:{username}", theme)
                await set_pref("theme", theme)
            except Exception as exc:
                logger.warning("[%s] Failed to persist ui theme preference: %s", PLUGIN_NAME, exc)
                return _err(f"保存主题偏好失败：{exc}", code="store_error")

        return _ok({"theme": theme}, message="主题偏好已保存")

    async def api_status(self) -> dict[str, Any]:
        username = self._require_operator()
        ensure = getattr(self.plugin, "_ensure_initialized", None)
        if callable(ensure):
            await ensure()

        cfg = self._build_full_config_view()
        pro = cfg.get("proactive", {})
        und = cfg.get("understanding", {})
        dy_dm = cfg.get("douyin_dm", {})
        rg_cfg = cfg.get("role_gate", {})
        ci_cfg = cfg.get("comment_interact", {})
        mem_cfg = cfg.get("memory", {})
        net_cfg = cfg.get("network", {})

        # Douyin account snapshot
        shared_browser = getattr(self.plugin, "shared_browser", None)
        dm_client = getattr(self.plugin, "dm_client", None)
        dy_snap = shared_browser.status_snapshot() if shared_browser is not None else {}
        dy_logged = bool(dy_snap.get("is_logged_in", False))
        dy_captcha = bool(dy_snap.get("captcha_tripped", False))
        dy_effective_headless = self._effective_douyin_headless(shared_browser, dy_snap)
        watch_cfg_obj = getattr(self.plugin, "watch_config", None)
        browser_cfg = cfg.get("browser", {}) if isinstance(cfg.get("browser"), Mapping) else {}
        dy_cdp_mode = (
            bool(dy_snap.get("cdp_mode"))
            if "cdp_mode" in dy_snap
            else bool(
                str(
                    browser_cfg.get("cdp_url")
                    or getattr(watch_cfg_obj, "browser_cdp_url", "")
                    or ""
                ).strip()
            )
        )
        dy_cdp_connected = bool(dy_snap.get("cdp_connected", False))
        dy_snap_captcha_rem = max(
            0,
            int(math.ceil(_safe_float(dy_snap.get("captcha_remaining_s", 0), 0.0, lo=0.0))),
        )
        dy_uid = str(
            (getattr(dm_client, "self_uid", "") if dm_client is not None else "")
            or dy_snap.get("self_uid", "")
            or ""
        ).strip()
        dy_nick_real = str(
            (getattr(dm_client, "self_nickname", "") if dm_client is not None else "")
            or dy_snap.get("self_nickname", "")
            or ""
        ).strip()
        dy_avatar = str(
            (getattr(dm_client, "self_avatar", "") if dm_client is not None else "")
            or dy_snap.get("self_avatar", "")
            or ""
        ).strip()
        dy_verified = bool(
            dy_logged
            and (
                getattr(shared_browser, "account_verified", False)
                or dy_snap.get("account_verified", False)
                or dy_uid
                or dy_nick_real
            )
        )
        dy_nick = dy_nick_real if dy_logged else ""

        # Bilibili account snapshot (never exposes SESSDATA/bili_jct!)
        bili_auth = getattr(self.plugin, "bili_auth", None)
        bili_info = bili_auth.get_account_info() if (bili_auth is not None and callable(getattr(bili_auth, "get_account_info", None))) else None
        if (
            bili_auth is not None
            and bili_info is not None
            and bool(getattr(bili_info, "is_logged_in", False))
            and bool(getattr(bili_info, "need_refresh", False))
            and callable(getattr(bili_auth, "has_refresh_token", None))
            and bili_auth.has_refresh_token()
            and callable(getattr(bili_auth, "maybe_auto_refresh", None))
        ):
            try:
                await asyncio.wait_for(
                    bili_auth.maybe_auto_refresh(force_probe=False),
                    timeout=8.0,
                )
            except Exception as exc:
                logger.debug(
                    "[%s] Overview Bilibili silent cookie refresh skipped softly: %s",
                    PLUGIN_NAME,
                    type(exc).__name__,
                )
            bili_info = bili_auth.get_account_info()
        bili_logged = bool(getattr(bili_info, "is_logged_in", False)) if bili_info is not None else False
        bili_uid = str(getattr(bili_info, "mid", "") or "") if bili_logged else ""
        bili_nick = str(getattr(bili_info, "uname", "") or "") if bili_logged else ""
        bili_avatar = str(getattr(bili_info, "face", "") or "") if bili_logged else ""
        bili_level = _safe_int(getattr(bili_info, "level", 0), 0, lo=0) if bili_logged else 0
        bili_need_refresh = bool(getattr(bili_info, "need_refresh", False)) if bili_logged else False
        bili_auto_refresh_fn = getattr(bili_auth, "get_auto_refresh_status", None) if bili_auth is not None else None
        if callable(bili_auto_refresh_fn):
            bili_ar = dict(bili_auto_refresh_fn() or {})
        else:
            has_rt = bool(
                bili_auth is not None
                and callable(getattr(bili_auth, "has_refresh_token", None))
                and bili_auth.has_refresh_token()
            )
            bili_ar = {
                "auto_refresh_supported": bili_auth is not None,
                "has_refresh_token": has_rt,
                "auto_refresh_ready": bool(bili_logged and has_rt),
                "last_refreshed_at": 0.0,
                "status_code": (
                    "logged_out"
                    if not bili_logged
                    else ("missing_refresh_token" if not has_rt else ("pending_refresh" if bili_need_refresh else "ready"))
                ),
                "status_label": (
                    "扫码登录后自动开启"
                    if not bili_logged
                    else ("旧登录缺续期凭证 · 建议重扫开启" if not has_rt else ("待静默续期 · 自动续期就绪" if bili_need_refresh else "自动续期正常"))
                ),
            }
        bili_status_text = (
            (
                "登录即将过期，已开启自动静默续期（若持续提示可重新扫码）"
                if bili_ar.get("auto_refresh_ready")
                else "登录即将过期，建议重新扫码（用于高清视频 / AI 字幕与防风控）"
            )
            if (bili_logged and bili_need_refresh)
            else (
                "已登录 · 用于高清视频 / AI 字幕 / 热门刷片与防风控（分享均在 QQ 进行）"
                if bili_logged
                else "未登录（扫码可解锁高清视频、AI 字幕与防风控；免登录也可基础看片）"
            )
        )

        # Platform adapter statuses (Bilibili DM adapter retired; only Douyin DM channel exposed)
        dy_plat = self._inspect_platform_status("douyin", "douyin_main", "抖音私信")

        # Companion bridge status
        bridge = getattr(self.plugin, "bridge", None)
        bstat = bridge.status() if bridge is not None else {}

        # Role-state browse gate status
        role_gate = getattr(self.plugin, "role_gate", None)
        rg_status: dict[str, Any] = (
            dict(role_gate.status())
            if (role_gate is not None and callable(getattr(role_gate, "status", None)))
            else {
                "gate_mode": str(rg_cfg.get("gate_mode", "auto")),
                "judge_provider_id": str(rg_cfg.get("judge_provider_id", "")),
                "allow_silent_browse": bool(rg_cfg.get("allow_silent_browse", True))
                and not bool(rg_cfg.get("browse_only_when_shareable", False)),
                "fail_closed": bool(rg_cfg.get("fail_closed_when_companion_connected", True)),
                "consecutive_errors": 0,
                "cache_active": False,
                "cache_remaining_s": 0.0,
                "last_decision": None,
            }
        )
        rg_status.setdefault("record_watch_to_companion", bool(rg_cfg.get("record_watch_to_companion", True)))
        rg_status.setdefault("promote_score_soft_mode", bool(rg_cfg.get("promote_score_soft_mode", False)))
        rg_status.setdefault("min_promote_score", _safe_float(rg_cfg.get("min_promote_score", 6.5), 6.5, lo=0.0, hi=10.0))
        rg_status["daily_activity_cap"] = _safe_int(
            rg_status.get("daily_activity_cap", rg_cfg.get("daily_activity_cap", 2)),
            2,
            lo=-1,
        )
        proactive = getattr(self.plugin, "proactive", None)
        if proactive is not None and callable(getattr(proactive, "status", None)):
            try:
                pstat = proactive.status()
                if isinstance(pstat, Mapping) and pstat.get("next_recheck_minutes") is not None:
                    rg_status["next_recheck_minutes"] = pstat.get("next_recheck_minutes")
            except Exception:
                pass

        # Daily usage, breakers & pending watchlist count from SQLite store
        store = getattr(self.plugin, "store", None)
        today_str = datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d")
        usage = await store.get_daily_usage() if store is not None else {"watches": 0, "shares": 0, "tokens_est": 0}
        raw_breakers = await store.list_open_circuits() if store is not None else []
        breakers = [
            {
                "key": str(item.get("key", "")),
                "reason": str(item.get("reason", "")),
                "remaining_s": _safe_int(item.get("remaining_s", 0), 0, lo=0),
            }
            for item in raw_breakers
        ]
        dy_store_captcha_rem = max(
            (
                int(item.get("remaining_s", 0))
                for item in breakers
                if item.get("key") == "browser_captcha"
            ),
            default=0,
        )
        dy_captcha_remaining_s = max(dy_snap_captcha_rem, dy_store_captcha_rem)
        dy_captcha = bool(dy_captcha or dy_captcha_remaining_s > 0)
        if dy_captcha:
            dy_status_text = (
                "安全冷却保护中（仅暂停抖音自动刷片与抖音私信；粘贴抖音链接看片、抖音热榜与 B 站均正常可用）"
            )
        elif dy_cdp_mode and dy_cdp_connected and dy_logged and dy_verified:
            dy_status_text = "已接管本机浏览器并在线核验（账号在线，可用于刷抖音与私信）"
        elif dy_logged and dy_verified:
            dy_status_text = "已在线核验（账号在线，可用于刷抖音与私信）"
        elif dy_logged:
            dy_status_text = "已导入登录凭证（尚未在线核验用户名，可点「刷新状态」复核或点「退出登录」清除）"
        elif dy_cdp_mode and dy_cdp_connected:
            dy_status_text = "已接管本机浏览器（尚未检测到抖音登录，请在本机浏览器登录抖音后刷新状态）"
        else:
            dy_status_text = "未登录（免登录也可直接看链接）"
        watchlist_pending_count = 0
        if store is not None and callable(getattr(store, "list_watchlist", None)):
            try:
                expire_fn = getattr(store, "expire_stale_watchlist", None)
                if callable(expire_fn):
                    await expire_fn()
                pending_items = await store.list_watchlist(state="pending", limit=50)
                watchlist_pending_count = len(pending_items)
            except Exception:
                watchlist_pending_count = 0

        ci_today_replies = 0
        if store is not None and callable(getattr(store, "count_comment_replies_today", None)):
            try:
                ci_today_replies = _safe_int(await store.count_comment_replies_today(), 0, lo=0)
            except Exception:
                ci_today_replies = 0
        ci_obj = getattr(self.plugin, "comment_interactor", None)
        ci_live = (
            dict(ci_obj.status())
            if (ci_obj is not None and callable(getattr(ci_obj, "status", None)))
            else {}
        )
        comment_interact_summary = {
            "enabled": bool(ci_live.get("enabled", ci_cfg.get("enabled", False))),
            "running": bool(ci_live.get("running", False)),
            "reply_scope": str(ci_live.get("reply_scope", ci_cfg.get("reply_scope", "all")) or "all"),
            "daily_reply_limit": _safe_int(
                ci_live.get("daily_reply_limit", ci_cfg.get("daily_reply_limit", 10)),
                10,
                lo=-1,
            ),
            "today_replies": _safe_int(ci_live.get("today_replies", ci_today_replies), 0, lo=0),
            "handle_at": bool(ci_cfg.get("handle_at", True)),
            "handle_reply": bool(ci_cfg.get("handle_reply", True)),
        }
        dy_ci_today = 0
        if store is not None and callable(getattr(store, "count_douyin_comment_replies_today", None)):
            try:
                dy_ci_today = _safe_int(await store.count_douyin_comment_replies_today(), 0, lo=0)
            except Exception:
                dy_ci_today = 0
        dy_ci_obj = getattr(self.plugin, "douyin_comment_interactor", None)
        dy_ci_live: dict[str, Any] = {}
        if dy_ci_obj is not None and callable(getattr(dy_ci_obj, "status", None)):
            try:
                raw_dy_live = dy_ci_obj.status()
                if inspect.isawaitable(raw_dy_live):
                    raw_dy_live = await raw_dy_live
                if isinstance(raw_dy_live, Mapping):
                    dy_ci_live = dict(raw_dy_live)
            except Exception:
                dy_ci_live = {}
        dy_scope_raw = str(ci_cfg.get("douyin_reply_scope", "owner_only") or "owner_only").strip().lower()
        comment_interact_summary["douyin"] = {
            "available": dy_ci_obj is not None,
            "enabled": bool(ci_cfg.get("douyin_enabled", False) is True),
            "running": bool(dy_ci_live.get("running", False)),
            "reply_scope": dy_scope_raw if dy_scope_raw in DOUYIN_REPLY_SCOPES else "owner_only",
            "owner_configured": bool(str(ci_cfg.get("douyin_owner_id", "") or "").strip()),
            "poll_interval_minutes": _safe_int(ci_cfg.get("douyin_poll_interval_minutes", 20), 20, lo=10, hi=240),
            "min_reply_interval_s": _safe_int(ci_cfg.get("douyin_min_reply_interval_s", 180), 180, lo=60, hi=1800),
            "daily_reply_limit": _safe_int(ci_cfg.get("douyin_daily_reply_limit", 3), 3, lo=-1, hi=50),
            "today_replies": dy_ci_today,
        }
        social_watch_summary = {
            "exempt_social_watch_from_limit": bool(pro.get("exempt_social_watch_from_limit", True) is not False),
            "owner_taste_bias_weight": _safe_float(
                pro.get("owner_taste_bias_weight", 0.8), 0.8, lo=0.0, hi=3.0
            ),
        }

        active_provider_id = self._active_chat_provider_id()
        vision_provider_id = str(und.get("vision_provider_id") or "")
        configured_stt_id = str(und.get("stt_provider_id") or "")
        stt_info = self._inspect_stt_status(configured_stt_id)
        use_stt_fallback = bool(
            und.get(
                "use_stt_fallback",
                getattr(getattr(self.plugin, "watch_config", None), "use_stt_fallback", True),
            )
        )
        model_ready = bool(vision_provider_id or active_provider_id)
        account_ready = dy_logged or bili_logged
        friend_ready = bool(
            (dy_dm.get("watched_conversations") or [])
            or pro.get("douyin_target_friend_name")
            or bstat.get("pairing_targets_count", 0) > 0
        )
        dm_ready = dy_plat["enabled"]
        share_ready = any(
            str(pro.get(k, "off")) != "off"
            for k in ("qq_share_mode", "bilibili_qq_share_mode", "douyin_share_mode")
        )

        # Memory & knowledge governance summary (v1.3.0, fail-open)
        topic_count = 0
        archived_count = 0
        rejected_count = 0
        pinned_count = 0
        refresh_candidate_count = 0
        if store is not None:
            if callable(getattr(store, "list_topic_digests", None)):
                try:
                    topic_count = len(await store.list_topic_digests(limit=100))
                except Exception:
                    topic_count = 0
            if callable(getattr(store, "list_archived_videos", None)):
                try:
                    archived_count = len(await store.list_archived_videos(limit=500))
                except Exception:
                    archived_count = 0
            if callable(getattr(store, "list_rejected_videos", None)):
                try:
                    rejected_count = len(await store.list_rejected_videos(limit=100))
                except Exception:
                    rejected_count = 0
            if callable(getattr(store, "list_videos", None)):
                try:
                    try:
                        ranked_vids = await store.list_videos(limit=200, order_by="ranked")
                    except TypeError:
                        ranked_vids = await store.list_videos(limit=200)
                    pinned_count = sum(1 for row in (ranked_vids or ()) if bool(row.get("pinned")))
                except Exception:
                    pinned_count = 0
            if callable(getattr(store, "list_refresh_candidates", None)):
                try:
                    min_age_d = _safe_int(mem_cfg.get("refresh_candidate_min_age_days", 7), 7, lo=0, hi=3650)
                    ttl_h = _safe_int(mem_cfg.get("digest_refresh_ttl_hours", 168), 168, lo=0, hi=8760)
                    cands = await store.list_refresh_candidates(
                        min_age_days=min_age_d,
                        ttl_seconds=ttl_h * 3600,
                        limit=100,
                    )
                    refresh_candidate_count = len(cands)
                except Exception:
                    refresh_candidate_count = 0

        configured_emb_id = str(mem_cfg.get("embedding_provider_id") or "").strip()
        emb_info = await self._inspect_embedding_status(configured_embedding_id=configured_emb_id)
        dec_cfg = cfg.get("decision", {}) if isinstance(cfg.get("decision"), Mapping) else {}
        configured_decision_id = str(dec_cfg.get("provider_id") or "").strip()
        dec_info = self._inspect_decision_status(configured_decision_id=configured_decision_id)

        memory_summary = {
            "fts5_enabled": bool(getattr(store, "_fts5_enabled", False)) if store is not None else False,
            "topic_count": topic_count,
            "archived_count": archived_count,
            "rejected_count": rejected_count,
            "pinned_count": pinned_count,
            "refresh_candidate_count": refresh_candidate_count,
            "keep_rejected_digests": bool(mem_cfg.get("keep_rejected_digests", False)),
            "enable_embedding_search": bool(mem_cfg.get("enable_embedding_search", False)),
            "embedding_available": emb_info["available"],
            "embedding_provider_id": emb_info["configured_id"],
            "effective_embedding_provider_id": emb_info["effective_id"],
            "embedding_provider_label": emb_info["effective_label"],
            "enable_digest_refresh": bool(mem_cfg.get("enable_digest_refresh", False)),
            "enable_topic_digest": bool(mem_cfg.get("enable_topic_digest", False)),
            "enable_video_archive": bool(mem_cfg.get("enable_video_archive", False)),
        }

        ui_theme = await self._load_ui_theme(username)
        bili_risk_snapshot = await self._build_bili_risk_snapshot(cfg)

        return _ok(
            {
                "plugin_version": str(getattr(self.plugin, "PLUGIN_VERSION", "1.5.6")),
                "ui": {
                    "theme": ui_theme,
                },
                "bili_risk": bili_risk_snapshot,
                "stt_available": stt_info["available"],
                "stt_provider_id": stt_info["effective_id"],
                "watchlist_pending_count": watchlist_pending_count,
                "memory": memory_summary,
                "accounts": {
                    "douyin": {
                        "logged_in": dy_logged,
                        "verified": dy_verified,
                        "nickname": dy_nick,
                        "uid": dy_uid if dy_logged else "",
                        "avatar": dy_avatar if dy_logged else "",
                        "status_text": dy_status_text,
                        "captcha_tripped": dy_captcha,
                        "effective_headless": dy_effective_headless,
                        "cdp_mode": dy_cdp_mode,
                        "cdp_connected": dy_cdp_connected,
                        "captcha_remaining_s": dy_captcha_remaining_s,
                        "http_watch_available": True,
                    },
                    "bilibili": {
                        "logged_in": bili_logged,
                        "nickname": bili_nick,
                        "uid": bili_uid,
                        "avatar": bili_avatar,
                        "level": bili_level,
                        "status_text": bili_status_text,
                        "need_refresh": bili_need_refresh,
                        "auto_refresh_supported": bool(bili_ar.get("auto_refresh_supported", True)),
                        "has_refresh_token": bool(bili_ar.get("has_refresh_token", False)),
                        "auto_refresh_ready": bool(bili_ar.get("auto_refresh_ready", False)),
                        "last_refreshed_at": _safe_float(bili_ar.get("last_refreshed_at", 0.0), 0.0, lo=0.0),
                        "auto_refresh_status": str(bili_ar.get("status_code") or "logged_out"),
                        "auto_refresh_label": str(bili_ar.get("status_label") or ""),
                    },
                },
                "platforms": {
                    "douyin": dy_plat,
                },
                "companion": {
                    "detected": bool(bstat.get("private_companion_loaded", False)),
                    "version": str(bstat.get("private_companion_version", "") or ""),
                    "paired_count": _safe_int(bstat.get("pairing_targets_count", 0), 0, lo=0),
                    "path_1a_ready": bool(bstat.get("path_1a_available", False)),
                },
                "role_gate": rg_status,
                "comment_interact": comment_interact_summary,
                "social_watch": social_watch_summary,
                "model": {
                    "vision_provider_id": vision_provider_id,
                    "long_video_provider_id": str(und.get("long_video_provider_id") or "").strip(),
                    "long_video_threshold_s": _safe_int(
                        und.get("long_video_threshold_s", 180),
                        180,
                        lo=30,
                        hi=3600,
                    ),
                    "active_provider_id": active_provider_id,
                    "native_video_target_mb": round(
                        _safe_float(
                            und.get("native_video_target_mb", 9.5),
                            9.5,
                            lo=2.0,
                            hi=14.0,
                        ),
                        2,
                    ),
                    "understanding_timeout_s": _safe_int(und.get("understanding_timeout_s", 60), 60, lo=5),
                    "stt_available": stt_info["available"],
                    "stt_provider_id": stt_info["effective_id"],
                    "configured_stt_provider_id": configured_stt_id,
                    "active_stt_provider_id": stt_info["active_id"],
                    "stt_provider_label": stt_info["effective_label"],
                    "stt_provider_count": stt_info["count"],
                    "use_stt_fallback": use_stt_fallback,
                    "enable_ad_filter": bool(und.get("enable_ad_filter", True)),
                    "enable_scene_keyframes": bool(und.get("enable_scene_keyframes", True)),
                    "decision_supported": dec_info["decision_supported"],
                    "decision_available": dec_info["available"],
                    "decision_provider_id": dec_info["effective_decision_provider_id"],
                    "decision_provider_label": dec_info["effective_decision_provider_label"],
                    "decision_supports_multimodal": dec_info["effective_decision_supports_multimodal"],
                },
                "usage": {
                    "date": str(usage.get("date", "") or today_str),
                    "watches": _safe_int(usage.get("watches", 0), 0, lo=0),
                    "shares": _safe_int(usage.get("shares", 0), 0, lo=0),
                    "daily_watch_limit": _safe_int(pro.get("daily_watch_limit", 20), 20, lo=-1),
                    "daily_share_limit": _safe_int(pro.get("daily_share_limit", 5), 5, lo=-1),
                    "tokens_est": _safe_int(usage.get("tokens_est", 0), 0, lo=0),
                },
                "breakers": breakers,
                "checklist": {
                    "account_ready": account_ready,
                    "model_ready": model_ready,
                    "friend_ready": friend_ready,
                    "dm_ready": dm_ready,
                    "share_ready": share_ready,
                },
                "config_summary": {
                    "qq_share_mode": str(pro.get("qq_share_mode", "message_only")),
                    "bilibili_qq_share_mode": str(pro.get("bilibili_qq_share_mode", "smart_video_miniapp_link")),
                    "enable_qq_miniapp_card": bool(pro.get("enable_qq_miniapp_card", True)),
                    "douyin_share_mode": str(pro.get("douyin_share_mode", "off")),
                    "auto_browse_enabled": bool(pro.get("auto_browse_enabled", False)),
                    "bili_zone_names": list(pro.get("bili_zone_names") or []),
                    "enable_bili_rcmd": bool(pro.get("enable_bili_rcmd", True)),
                    "enable_frequent_up_follow": bool(pro.get("enable_frequent_up_follow", True)),
                    "explore_rate": _safe_float(pro.get("explore_rate", 0.2), 0.2, lo=0.0, hi=1.0),
                    "share_min_score": _safe_float(pro.get("share_min_score", 7.0), 7.0, lo=0.0, hi=10.0),
                    "enable_watch_heartbeat": bool(pro.get("enable_watch_heartbeat", False)),
                    "proxy_configured": bool(str(net_cfg.get("proxy_url") or "").strip()),
                    "respect_env_proxy": bool(net_cfg.get("respect_env_proxy", False)),
                },
            }
        )

    def _provider_display_name(self, provider_id: str, providers: list[dict[str, Any]] | None = None) -> str:
        pid = str(provider_id or "").strip()
        if not pid:
            return ""
        plist = providers if providers is not None else self._list_chat_providers_raw()
        for p in plist:
            if str(p.get("id") or "").strip() == pid:
                return _format_provider_label(p.get("id") or pid, p.get("model") or "")
        ctx = getattr(self.plugin, "context", None)
        if not host_chat_providers_ready(
            ctx, astrbot_loaded=getattr(self.plugin, "_astrbot_loaded", None)
        ):
            return pid
        getter = getattr(ctx, "get_using_provider", None) if ctx is not None else None
        if callable(getter):
            try:
                prov = getter()
                if prov is not None:
                    info = _extract_provider_info(prov)
                    if info.get("id") == pid:
                        return _format_provider_label(info.get("id") or pid, info.get("model") or "")
            except Exception:
                pass
        return pid

    def _list_chat_providers_raw(self, active_id: str = "") -> list[dict[str, Any]]:
        ctx = getattr(self.plugin, "context", None)
        chat_providers: list[dict[str, Any]] = []
        get_all = getattr(ctx, "get_all_providers", None) if ctx is not None else None
        if callable(get_all):
            try:
                for prov in get_all() or ():
                    info = _extract_provider_info(prov, active_id=active_id)
                    if info["id"]:
                        chat_providers.append(info)
            except Exception as exc:
                logger.debug("get_all_providers failed: %s", exc)
        return chat_providers

    async def _resolve_active_chat_provider(
        self,
        *,
        umo: str = "",
        slot_value: str = "",
        providers: list[dict[str, Any]] | None = None,
    ) -> tuple[str, str, str]:
        """Resolve conversation LLM (provider_id, provider_name, source) via bridge or host context."""
        bridge = getattr(self.plugin, "bridge", None)
        pid = ""
        source = "default_chat"
        if bridge is not None:
            resolve_slot = getattr(bridge, "resolve_slot_provider_id_async", None)
            resolve_conv = getattr(bridge, "resolve_conversation_provider_id_async", None)
            try:
                if callable(resolve_slot):
                    res = await resolve_slot(
                        str(slot_value or ""),
                        umo=str(umo or ""),
                        default_policy="conversation",
                    )
                    if isinstance(res, tuple) and len(res) >= 2:
                        pid, source = str(res[0] or ""), str(res[1] or "conversation")
                elif callable(resolve_conv):
                    res = await resolve_conv(
                        umo=str(umo or ""),
                        preferred_provider_id=str(slot_value or ""),
                    )
                    if isinstance(res, tuple) and len(res) >= 2:
                        pid, source = str(res[0] or ""), str(res[1] or "conversation")
            except Exception as exc:
                logger.debug("Bridge conversation provider lookup skipped: %s", exc)
        if not pid:
            explicit = str(slot_value or "").strip()
            if explicit and explicit != "__chat__":
                pid = explicit
                source = "explicit_slot_provider"
            else:
                pid = self._active_chat_provider_id(umo=str(umo or ""))
                source = ("session_chat" if str(umo or "").strip() else "host_active_chat") if pid else "unconfigured"
        pname = self._provider_display_name(pid, providers=providers)
        return pid, pname, source

    def _list_companion_targets_rich(self) -> list[dict[str, Any]]:
        """Read rich private_companion target metadata cleanly (falling back to basic targets)."""
        bridge = getattr(self.plugin, "bridge", None)
        if bridge is None:
            return []
        raw_items: list[Any] = []
        rich_fn = getattr(bridge, "list_companion_targets_rich", None)
        if callable(rich_fn):
            try:
                raw_items = list(rich_fn() or ())
            except Exception:
                raw_items = []
        if not raw_items:
            basic_fn = getattr(bridge, "list_companion_targets", None)
            if callable(basic_fn):
                try:
                    raw_items = list(basic_fn() or ())
                except Exception:
                    raw_items = []
        out: list[dict[str, Any]] = []
        for item in raw_items:
            if not isinstance(item, Mapping):
                continue
            tid = str(item.get("id") or item.get("user_id") or "").strip()
            umo = str(item.get("umo") or "").strip()
            if not tid and umo and ":" in umo:
                tid = umo.rsplit(":", 1)[-1].strip()
            platform = str(item.get("platform") or "").strip()
            call_name = str(item.get("call_name") or "").strip()
            display_name = str(item.get("display_name") or "").strip()
            role_name = str(item.get("role_name") or "").strip()
            role_relation = str(item.get("role_relation") or "").strip()
            persona_id = str(item.get("persona_id") or "").strip()
            label = str(item.get("label") or call_name or display_name or tid or umo).strip()
            note = str(item.get("note") or "").strip()
            raw_auth = item.get("proactive_authorized")
            raw_auth_status = str(item.get("auth_status") or "").strip().lower()
            umo_parts = [p.strip() for p in umo.split(":")] if umo else []
            raw_scope_kind = str(item.get("scope_kind") or item.get("kind") or "").strip().lower()
            is_non_private_umo = (
                len(umo_parts) >= 3
                and bool(umo_parts[1])
                and umo_parts[1].lower() not in {"friendmessage", "private", "dm", "directmessage"}
            ) or (
                bool(raw_scope_kind)
                and raw_scope_kind not in {"private", "dm", "friend", "direct"}
            )
            if is_non_private_umo or raw_auth_status == "proactive_denied":
                proactive_authorized = False
            elif raw_auth is None:
                proactive_authorized = True
            else:
                proactive_authorized = bool(raw_auth)
            is_core = bool(item.get("is_core", False))
            eff_id = tid or umo
            raw_id_masked = str(item.get("id_masked") or "").strip()
            id_masked = raw_id_masked or (redact_identifier(eff_id) if eff_id else "")
            raw_umo_masked = str(item.get("umo_masked") or "").strip()
            umo_masked = raw_umo_masked or (redact_identifier(umo) if umo else "")
            auth_status = "authorized" if proactive_authorized else "proactive_denied"
            out.append(
                {
                    "id": eff_id,
                    "id_masked": id_masked,
                    "umo": umo,
                    "umo_masked": umo_masked,
                    "platform": platform,
                    "display_name": display_name,
                    "call_name": call_name,
                    "role_name": role_name,
                    "role_relation": role_relation,
                    "persona_id": persona_id,
                    "label": label,
                    "note": note,
                    "proactive_authorized": proactive_authorized,
                    "auth_status": auth_status,
                    "is_core": is_core,
                }
            )
        return out

    def _is_companion_connected(self, companion_targets: list[dict[str, Any]]) -> bool:
        """Detect whether private_companion is actively loaded across real bridge & lightweight stubs."""
        bridge = getattr(self.plugin, "bridge", None)
        if bridge is None:
            return False
        status_fn = getattr(bridge, "status", None)
        if callable(status_fn):
            try:
                bstat = status_fn()
                if isinstance(bstat, Mapping) and "private_companion_loaded" in bstat:
                    return bool(bstat.get("private_companion_loaded", False))
            except Exception:
                pass
        disc_fn = getattr(bridge, "discover_api", None)
        if callable(disc_fn):
            try:
                triple = disc_fn()
                if isinstance(triple, tuple) and len(triple) >= 1:
                    return triple[0] is not None
            except Exception:
                pass
        det_fn = getattr(bridge, "detect", None)
        if callable(det_fn):
            try:
                return bool(det_fn())
            except Exception:
                pass
        return bool(companion_targets)

    def _build_companion_share_summary(
        self,
        *,
        cfg: Mapping[str, Any],
        companion_targets: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Build read-only summary of effective proactive video share targets (Issue #34)."""
        raw_plugin_cfg = getattr(self.plugin, "config", None)
        raw_comp = (
            raw_plugin_cfg.get("companion")
            if isinstance(raw_plugin_cfg, Mapping) and isinstance(raw_plugin_cfg.get("companion"), Mapping)
            else {}
        )
        comp_view = cfg.get("companion") if isinstance(cfg.get("companion"), Mapping) else {}
        bridge_cfg = getattr(getattr(self.plugin, "bridge", None), "config", None)

        if "prefer_private_companion" in raw_comp:
            prefer_pc = bool(comp_view.get("prefer_private_companion", True))
        elif bridge_cfg is not None:
            raw_pref = (
                bridge_cfg.get("prefer_private_companion", True)
                if isinstance(bridge_cfg, Mapping)
                else getattr(bridge_cfg, "prefer_private_companion", True)
            )
            prefer_pc = (
                raw_pref
                if isinstance(raw_pref, bool)
                else str(raw_pref).strip().lower() in ("1", "true", "yes", "on")
            )
        else:
            prefer_pc = bool(comp_view.get("prefer_private_companion", True))

        if "target_user_ids" in raw_comp:
            raw_target_ids = comp_view.get("target_user_ids") or []
        elif bridge_cfg is not None:
            b_ids = (
                bridge_cfg.get("target_user_ids")
                if isinstance(bridge_cfg, Mapping)
                else getattr(bridge_cfg, "target_user_ids", None)
            )
            raw_target_ids = b_ids if b_ids is not None else (comp_view.get("target_user_ids") or [])
        else:
            raw_target_ids = comp_view.get("target_user_ids") or []

        configured_ids: list[str] = []
        seen_cfg: set[str] = set()
        if isinstance(raw_target_ids, (list, tuple)):
            for item in raw_target_ids:
                if not isinstance(item, str):
                    continue
                cid = _COMPANION_TARGET_CTRL_RE.sub("", item).strip()
                if cid and cid not in seen_cfg:
                    seen_cfg.add(cid)
                    configured_ids.append(cid)
                    if len(configured_ids) >= _COMPANION_TARGET_IDS_MAX:
                        break

        companion_connected = self._is_companion_connected(companion_targets)

        by_id: dict[str, dict[str, Any]] = {}
        by_umo: dict[str, dict[str, Any]] = {}
        for t in companion_targets:
            tid = str(t.get("id") or "").strip()
            tumo = str(t.get("umo") or "").strip()
            if tid and tid not in by_id:
                by_id[tid] = t
            if tumo and tumo not in by_umo:
                by_umo[tumo] = t

        def _to_effective_item(t: Mapping[str, Any]) -> dict[str, Any]:
            tid = str(t.get("id") or "").strip()
            auth = bool(t.get("proactive_authorized", True))
            return {
                "id": tid,
                "id_masked": str(t.get("id_masked") or redact_identifier(tid)),
                "label": str(t.get("label") or "").strip(),
                "display_name": str(t.get("display_name") or "").strip(),
                "call_name": str(t.get("call_name") or "").strip(),
                "role_name": str(t.get("role_name") or "").strip(),
                "platform": str(t.get("platform") or "").strip(),
                "is_core": bool(t.get("is_core", False)),
                "proactive_authorized": auth,
                "auth_status": str(
                    t.get("auth_status") or ("authorized" if auth else "proactive_denied")
                ),
            }

        invalid_configured_targets: list[dict[str, Any]] = []
        if companion_connected and configured_ids:
            for cid in configured_ids:
                cand = by_id.get(cid) or by_umo.get(cid)
                if cand is None:
                    mid = redact_identifier(cid)
                    invalid_configured_targets.append(
                        {
                            "id": cid,
                            "id_masked": mid,
                            "label": mid,
                            "reason": "not_in_candidates",
                        }
                    )
                elif not bool(cand.get("proactive_authorized", True)):
                    mid = str(cand.get("id_masked") or redact_identifier(cid))
                    lbl = str(cand.get("label") or mid).strip() or mid
                    invalid_configured_targets.append(
                        {
                            "id": cid,
                            "id_masked": mid,
                            "label": lbl,
                            "reason": "proactive_denied",
                        }
                    )

        effective_targets: list[dict[str, Any]] = []
        if not prefer_pc or not companion_connected:
            mode = "standalone_only"
            status_reason = "standalone_only"
        elif configured_ids:
            mode = "explicit"
            seen_eff: set[str] = set()
            for cid in configured_ids:
                cand = by_id.get(cid) or by_umo.get(cid)
                if cand is not None and bool(cand.get("proactive_authorized", True)):
                    eff_key = str(cand.get("id") or cid)
                    if eff_key not in seen_eff:
                        seen_eff.add(eff_key)
                        effective_targets.append(_to_effective_item(cand))
            if effective_targets:
                status_reason = "ok"
            elif not companion_targets:
                status_reason = "no_candidates"
            else:
                status_reason = "no_authorized_target"
        else:
            mode = "auto_authorized"
            auth_cands = [
                (idx, t)
                for idx, t in enumerate(companion_targets)
                if bool(t.get("proactive_authorized", True))
            ]
            auth_cands.sort(key=lambda pair: (0 if bool(pair[1].get("is_core", False)) else 1, pair[0]))
            effective_targets = [_to_effective_item(t) for _idx, t in auth_cands]
            if effective_targets:
                status_reason = "ok"
            elif companion_targets:
                status_reason = "no_authorized_target"
            else:
                status_reason = "no_candidates"

        return {
            "prefer_private_companion": prefer_pc,
            "companion_connected": companion_connected,
            "mode": mode,
            "status_reason": status_reason,
            "configured_ids": configured_ids,
            "effective_targets": effective_targets,
            "invalid_configured_targets": invalid_configured_targets,
        }

    # ------------------------------------------------------------------
    # 2. GET /providers
    # ------------------------------------------------------------------

    async def api_providers(self) -> dict[str, Any]:
        self._require_operator()
        active_id = self._active_chat_provider_id()
        chat_providers = self._list_chat_providers_raw(active_id=active_id)
        resolved_chat_id, resolved_chat_name, _ = await self._resolve_active_chat_provider(
            providers=chat_providers
        )
        effective_chat_id = resolved_chat_id or active_id
        effective_chat_name = resolved_chat_name or self._provider_display_name(
            effective_chat_id, providers=chat_providers
        )

        stt_info = self._inspect_stt_status()
        stt_providers = list(stt_info["providers"])
        cfg = self._build_full_config_view()
        und_cfg = cfg.get("understanding", {}) if isinstance(cfg.get("understanding"), Mapping) else {}
        configured_vision_id = str(und_cfg.get("vision_provider_id") or "").strip()
        configured_long_video_id = str(und_cfg.get("long_video_provider_id") or "").strip()
        long_video_threshold_s = _safe_int(
            und_cfg.get("long_video_threshold_s", 180),
            180,
            lo=30,
            hi=3600,
        )
        configured_emb_id = str(cfg.get("memory", {}).get("embedding_provider_id") or "").strip()
        emb_info = await self._inspect_embedding_status(configured_embedding_id=configured_emb_id)
        dec_cfg = cfg.get("decision", {}) if isinstance(cfg.get("decision"), Mapping) else {}
        configured_decision_id = str(dec_cfg.get("provider_id") or "").strip()
        dec_info = self._inspect_decision_status(configured_decision_id=configured_decision_id)
        return _ok(
            {
                "chat_providers": chat_providers,
                "stt_providers": stt_providers,
                "active_stt_provider_id": stt_info["active_id"],
                "active_chat_provider_id": effective_chat_id,
                "active_chat_provider_name": effective_chat_name,
                "configured_vision_provider_id": configured_vision_id,
                "configured_long_video_provider_id": configured_long_video_id,
                "long_video_threshold_s": long_video_threshold_s,
                "embedding_providers": list(emb_info["items"]),
                "active_embedding_provider_id": emb_info["active_id"],
                "effective_embedding_provider_id": emb_info["effective_id"],
                "decision_supported": dec_info["decision_supported"],
                "decision_providers": list(dec_info["decision_providers"]),
                "active_decision_provider_id": dec_info["active_decision_provider_id"],
                "configured_decision_provider_id": dec_info["configured_decision_provider_id"],
                "effective_decision_provider_id": dec_info["effective_decision_provider_id"],
                "effective_decision_supports_multimodal": dec_info["effective_decision_supports_multimodal"],
            }
        )

    # ------------------------------------------------------------------
    # 3 & 4. GET / POST /config
    # ------------------------------------------------------------------

    async def api_get_config(self) -> dict[str, Any]:
        self._require_operator()
        return _ok(self._build_full_config_view())

    async def api_save_config(self) -> dict[str, Any]:
        self._require_operator()
        ensure = getattr(self.plugin, "_ensure_initialized", None)
        if callable(ensure):
            await ensure()
        body = await self._read_json_body()
        if not body:
            raise ValueError("配置更新内容不能为空")
        updated = await self._apply_config_patch(body)
        return _ok({"saved": True, "config": updated}, message="配置已保存并立即生效")

    # ------------------------------------------------------------------
    # 5. POST /preset
    # ------------------------------------------------------------------

    async def api_apply_preset(self) -> dict[str, Any]:
        self._require_operator()
        ensure = getattr(self.plugin, "_ensure_initialized", None)
        if callable(ensure):
            await ensure()
        body = await self._read_json_body()
        raw_preset = str(body.get("preset") or "").strip()
        preset_key = _LEGACY_PRESET_ALIASES.get(raw_preset, raw_preset)
        if preset_key not in PRESET_DEFINITIONS:
            raise ValueError(f"不支持的场景预设：{raw_preset}")
        spec = PRESET_DEFINITIONS[preset_key]
        updated = await self._apply_config_patch(spec["patch"])
        return _ok(
            {"preset": preset_key, "summary": spec["summary"], "config": updated},
            message=spec["summary"],
        )

    # ------------------------------------------------------------------
    # 6, 7, 8. Bilibili QR Auth & Logout
    # ------------------------------------------------------------------

    async def api_bili_qr_start(self) -> dict[str, Any]:
        self._require_operator()
        ensure = getattr(self.plugin, "_ensure_initialized", None)
        if callable(ensure):
            await ensure()
        bili_auth = getattr(self.plugin, "bili_auth", None)
        if bili_auth is None:
            return _err("B 站登录模块尚未初始化", code="bili_auth_unavailable")

        qr_data = await bili_auth.start_qr_login()
        qrcode_key = str(qr_data.get("qrcode_key") or "")
        qr_png_bytes = qr_data.get("qr_png_bytes") or b""
        qr_url = str(qr_data.get("url") or "").strip()
        app_deep_link = (
            f"bilibili://browser/?url={urllib.parse.quote(qr_url, safe='')}"
            if qr_url
            else ""
        )
        expires_at = float(qr_data.get("expires_at") or (time.time() + QR_SESSION_TTL_S))
        if not qrcode_key or not qr_png_bytes:
            return _err("未能生成 B 站登录二维码，请稍后重试", code="bili_qr_failed")

        session_id = f"bili_{uuid4().hex[:16]}"
        self._prune_qr_sessions(self._bili_qr_sessions)
        self._bili_qr_sessions[session_id] = {
            "qrcode_key": qrcode_key,
            "qr_png_bytes": bytes(qr_png_bytes),
            "qr_url": qr_url,
            "app_deep_link": app_deep_link,
            "created_at": time.time(),
            "expires_at": expires_at,
        }
        b64_png = base64.b64encode(bytes(qr_png_bytes)).decode("ascii")
        return _ok(
            {
                "session_id": session_id,
                "qr_data_uri": f"data:image/png;base64,{b64_png}",
                "qr_url": qr_url,
                "app_deep_link": app_deep_link,
                "expires_in_s": max(10, int(expires_at - time.time())),
                "status": "waiting",
            }
        )

    async def api_bili_qr_poll(self) -> dict[str, Any]:
        self._require_operator()
        session_id = self._query_param("session_id").strip()
        sess = self._bili_qr_sessions.get(session_id)
        if not sess:
            return _ok({"status": "expired", "message": "二维码会话已失效，请重新获取二维码"})
        bili_auth = getattr(self.plugin, "bili_auth", None)
        if bili_auth is None:
            return _err("B 站登录模块尚未初始化", code="bili_auth_unavailable")

        res = await bili_auth.poll_qr_login(sess["qrcode_key"])
        status = str(res.get("status") or "error")
        message = str(res.get("message") or "")
        payload: dict[str, Any] = {"status": status, "message": message}
        if status == "logged_in":
            self._bili_qr_sessions.pop(session_id, None)
            self._reset_bili_runtime_breakers()
            store = getattr(self.plugin, "store", None)
            if store is not None and callable(getattr(store, "reset_circuit", None)):
                for ck in ("bilibili_auth_expired", "bilibili_rate_limit", ACCOUNT_RISK_BREAKER_KEY):
                    try:
                        await store.reset_circuit(ck)
                    except Exception:
                        pass
            bili_hub = getattr(self.plugin, "bili_risk_hub", None)
            if bili_hub is not None and callable(getattr(bili_hub, "reset_all", None)):
                try:
                    await bili_hub.reset_all(clear_emergency_read_only=False)
                except Exception:
                    pass
            info = bili_auth.get_account_info() if callable(getattr(bili_auth, "get_account_info", None)) else None
            if info is not None:
                payload["account"] = {
                    "uid": str(getattr(info, "mid", "") or ""),
                    "nickname": str(getattr(info, "uname", "") or ""),
                    "avatar": str(getattr(info, "face", "") or ""),
                    "level": _safe_int(getattr(info, "level", 0), 0, lo=0),
                }
        elif status == "expired":
            self._bili_qr_sessions.pop(session_id, None)
        return _ok(payload)

    async def api_room_media(self) -> dict[str, Any]:
        self._require_operator()
        ensure = getattr(self.plugin, "_ensure_initialized", None)
        if callable(ensure):
            await ensure()
        body = await self._read_json_body()
        result = self.plugin.room_media.dashboard(
            body.get("action"),
            body.get("selector"),
            body.get("duration"),
        )
        if result is None:
            return _err("登录账号或窗口已变更，请刷新后再选择。", code="room_access_changed")
        return _ok(result)

    async def api_bili_logout(self) -> dict[str, Any]:
        self._require_operator()
        ensure = getattr(self.plugin, "_ensure_initialized", None)
        if callable(ensure):
            await ensure()
        bili_auth = getattr(self.plugin, "bili_auth", None)
        if bili_auth is not None:
            res = bili_auth.logout()
            if inspect.isawaitable(res):
                await res
        self._bili_qr_sessions.clear()
        return _ok({"logged_out": True}, message="已退出 B 站登录")

    async def api_bili_cookie_import(self) -> dict[str, Any]:
        self._require_operator()
        ensure = getattr(self.plugin, "_ensure_initialized", None)
        if callable(ensure):
            await ensure()
        body = await self._read_json_body()
        raw_cookie = str(body.get("cookie_str") or body.get("raw_cookie") or "").strip()
        refresh_token = str(body.get("refresh_token") or body.get("ac_time_value") or "").strip()
        if not raw_cookie:
            raise ValueError("导入内容不能为空")

        bili_auth = getattr(self.plugin, "bili_auth", None)
        if bili_auth is None:
            return _err("B 站登录模块尚未初始化", code="bili_auth_unavailable")

        import_fn = getattr(bili_auth, "import_cookies", None)
        if not callable(import_fn):
            return _err("当前版本暂不支持 B 站凭证导入", code="bili_import_unavailable")

        try:
            res = await import_fn(raw_cookie, refresh_token=refresh_token)
        except Exception as exc:
            return _err(f"导入失败：{type(exc).__name__}", code="cookie_import_failed")

        if isinstance(res, Mapping) and res.get("ok"):
            self._bili_qr_sessions.clear()
            self._reset_bili_runtime_breakers()
            store = getattr(self.plugin, "store", None)
            if store is not None and callable(getattr(store, "reset_circuit", None)):
                for ck in ("bilibili_auth_expired", "bilibili_rate_limit", ACCOUNT_RISK_BREAKER_KEY):
                    try:
                        await store.reset_circuit(ck)
                    except Exception:
                        pass
            bili_hub = getattr(self.plugin, "bili_risk_hub", None)
            if bili_hub is not None and callable(getattr(bili_hub, "reset_all", None)):
                try:
                    await bili_hub.reset_all(clear_emergency_read_only=False)
                except Exception:
                    pass
            acct = res.get("account") if isinstance(res.get("account"), Mapping) else {}
            account_out = {
                "uid": str(res.get("uid") or acct.get("uid") or ""),
                "nickname": str(res.get("nickname") or acct.get("nickname") or "已验证B站账号"),
                "avatar": str(res.get("avatar") or acct.get("avatar") or ""),
                "level": _safe_int(res.get("level", acct.get("level", 0)), 0, lo=0),
            }
            return _ok(
                {
                    "ok": True,
                    "account": account_out,
                    "auto_refresh_ready": bool(res.get("auto_refresh_ready", False)),
                    "format": str(res.get("format") or ""),
                    "message": str(
                        res.get("message") or "B 站登录凭证已导入并核验成功（已隐藏敏感信息）"
                    ),
                }
            )

        err_reason = str(res.get("reason") if isinstance(res, Mapping) else "") or "cookie_import_failed"
        err_msg = (
            str(res.get("message") if isinstance(res, Mapping) else "")
            or "未能核验有效 B 站登录凭证，请确认导出自已登录的哔哩哔哩网页"
        )
        return _err(err_msg, code=err_reason)

    # ------------------------------------------------------------------
    # 9, 10, 11, 12. Douyin QR Auth, Logout & Emergency Cookie Import
    # ------------------------------------------------------------------

    @staticmethod
    def _callable_accepts_kwarg(fn: Callable[..., Any], kwarg: str) -> bool:
        """Return True iff `fn` accepts `kwarg` directly or via **kwargs."""
        try:
            sig = inspect.signature(fn)
        except (TypeError, ValueError):
            return False
        if kwarg in sig.parameters:
            return True
        return any(
            param.kind == inspect.Parameter.VAR_KEYWORD
            for param in sig.parameters.values()
        )

    def _effective_douyin_headless(
        self,
        shared_browser: Any,
        dy_snap: Mapping[str, Any] | None = None,
    ) -> bool:
        if isinstance(dy_snap, Mapping) and dy_snap.get("effective_headless") is not None:
            return bool(dy_snap.get("effective_headless"))
        if shared_browser is not None:
            snap_fn = getattr(shared_browser, "status_snapshot", None)
            if callable(snap_fn):
                try:
                    snap = snap_fn()
                    if isinstance(snap, Mapping) and snap.get("effective_headless") is not None:
                        return bool(snap.get("effective_headless"))
                except Exception:
                    pass
            eff = getattr(shared_browser, "_effective_headless", None)
            if eff is not None:
                return bool(eff)
        watch_cfg = getattr(self.plugin, "watch_config", None)
        return bool(getattr(watch_cfg, "browser_headless", False))

    def _is_douyin_dm_enabled(self) -> bool:
        try:
            info = self._inspect_platform_status("douyin", "douyin_main", "抖音私信")
            return bool(info.get("enabled", False))
        except Exception:
            return False

    async def _reset_douyin_auth_breakers(self, *, clear_memory_captcha: bool = True) -> None:
        store = getattr(self.plugin, "store", None)
        if store is not None and callable(getattr(store, "reset_circuit", None)):
            for key in ("browser_captcha", "browser_login_wall"):
                try:
                    await store.reset_circuit(key)
                except Exception as exc:
                    logger.debug(
                        "[%s] Failed resetting Douyin circuit %s: %s",
                        PLUGIN_NAME,
                        key,
                        exc,
                    )
        if clear_memory_captcha:
            shared_browser = getattr(self.plugin, "shared_browser", None)
            clear_fn = getattr(shared_browser, "clear_captcha", None) if shared_browser is not None else None
            if callable(clear_fn):
                try:
                    clear_fn()
                except Exception as exc:
                    logger.debug(
                        "[%s] shared_browser.clear_captcha failed: %s",
                        PLUGIN_NAME,
                        exc,
                    )

    async def _safe_hydrate_douyin_dm(self, shared_browser: Any) -> tuple[str, bool]:
        """Hydrate Douyin DM chat page ONLY when Douyin DM adapter is enabled; never swallow errors."""
        if not self._is_douyin_dm_enabled():
            return "", False
        dm_client = getattr(self.plugin, "dm_client", None)
        if dm_client is None:
            return "", False
        ensure_chat = getattr(dm_client, "ensure_chat_ready", None)
        if not callable(ensure_chat):
            return "", False
        try:
            await asyncio.wait_for(ensure_chat(), timeout=6.0)
        except Exception as exc:
            err_name = type(exc).__name__
            is_captcha = (
                "captcha" in err_name.lower()
                or "captcha" in str(exc).lower()
                or bool(getattr(shared_browser, "captcha_tripped", False))
            )
            logger.warning(
                "[%s] Douyin DM ensure_chat_ready after login failed (%s, captcha=%s)",
                PLUGIN_NAME,
                err_name,
                is_captcha,
            )
            if is_captcha:
                return (
                    "抖音登录已生效，但初始化抖音私信页时触发了平台安全验证，私信功能已暂停保护（不影响粘贴链接看片与热榜）。",
                    True,
                )
            return (
                f"抖音登录已生效，但抖音私信通道暂未就绪（{err_name}），不影响粘贴抖音链接看片与热榜。",
                False,
            )
        if bool(getattr(shared_browser, "captcha_tripped", False)):
            return (
                "抖音登录已生效，但私信页触发了平台安全验证，私信功能已暂时保护暂停（不影响粘贴链接看片与热榜）。",
                True,
            )
        return "", False

    async def api_douyin_qr_start(self) -> dict[str, Any]:
        self._require_operator()
        ensure = getattr(self.plugin, "_ensure_initialized", None)
        if callable(ensure):
            await ensure()
        shared_browser = getattr(self.plugin, "shared_browser", None)
        watch_cfg = getattr(self.plugin, "watch_config", None)
        if shared_browser is None or (watch_cfg is not None and not getattr(watch_cfg, "browser_enabled", True)):
            return _err("抖音共享浏览器后端已关闭，请先开启浏览器支持", code="browser_disabled")

        qr_bytes: bytes | None = None
        login_res: Any = None
        try:
            cap_bytes = getattr(shared_browser, "capture_login_qr_bytes", None)
            if callable(cap_bytes):
                cap_coro = (
                    cap_bytes(allow_manual_verify=True)
                    if self._callable_accepts_kwarg(cap_bytes, "allow_manual_verify")
                    else cap_bytes()
                )
                qr_bytes, login_res = await asyncio.wait_for(
                    cap_coro,
                    timeout=DOUYIN_QR_START_TIMEOUT_S,
                )
            else:
                qr_base = (
                    getattr(self.plugin, "data_dir", None)
                    or (Path("data") / "plugin_data" / PLUGIN_NAME)
                ) / "tmp"
                qr_base.mkdir(parents=True, exist_ok=True)
                tmp_path = qr_base / f"vw_dy_qr_{uuid4().hex[:10]}.png"
                try:
                    cap_file = shared_browser.capture_login_qr
                    cap_coro = (
                        cap_file(tmp_path, allow_manual_verify=True)
                        if self._callable_accepts_kwarg(cap_file, "allow_manual_verify")
                        else cap_file(tmp_path)
                    )
                    login_res = await asyncio.wait_for(
                        cap_coro,
                        timeout=DOUYIN_QR_START_TIMEOUT_S,
                    )
                    if tmp_path.is_file():
                        qr_bytes = tmp_path.read_bytes()
                finally:
                    tmp_path.unlink(missing_ok=True)
        except asyncio.TimeoutError:
            cancel_fn = getattr(shared_browser, "cancel_active_qr_capture", None)
            if callable(cancel_fn):
                try:
                    c_res = cancel_fn()
                    if inspect.isawaitable(c_res):
                        await c_res
                except Exception as exc:
                    logger.debug(
                        "[%s] cancel_active_qr_capture on QR timeout failed: %s",
                        PLUGIN_NAME,
                        exc,
                    )
            return _err(
                "获取抖音登录二维码超时（已等待 45 秒），可能因网络缓慢或浏览器初始化受阻。请点击重试，或展开下方「应急导入」粘贴登录凭证。",
                code="douyin_qr_timeout",
            )
        except Exception as exc:
            err_name = type(exc).__name__.lower()
            if "captcha" in err_name or "captcha" in str(exc).lower():
                store = getattr(self.plugin, "store", None)
                if store is not None:
                    await store.open_circuit(
                        "browser_captcha",
                        str(exc),
                        cooldown_seconds=self._captcha_cooldown_seconds(),
                    )
                return _ok(
                    {
                        "session_id": "",
                        "qr_data_uri": "",
                        "expires_in_s": 0,
                        "status": "captcha",
                        "effective_headless": self._effective_douyin_headless(shared_browser),
                        "message": "抖音登录页触发安全验证，已中止保护（绝不绕过验证码）。请稍后重试或使用凭证导入。",
                    }
                )
            return _err(f"获取抖音登录二维码失败：{exc}", code="douyin_qr_failed")

        login_reason = str(getattr(login_res, "reason", "") or "").strip() if login_res is not None else ""
        res_headless = getattr(login_res, "effective_headless", None) if login_res is not None else None
        eff_headless = (
            bool(res_headless)
            if res_headless is not None
            else self._effective_douyin_headless(shared_browser)
        )

        if login_reason == "manual_verify_required":
            session_id = f"dy_{uuid4().hex[:16]}"
            self._prune_qr_sessions(self._douyin_qr_sessions)
            expires_at = time.time() + QR_SESSION_TTL_S
            qr_url = str(getattr(login_res, "qr_url", "") or "").strip()
            self._douyin_qr_sessions[session_id] = {
                "qr_png_bytes": bytes(qr_bytes) if qr_bytes else b"",
                "qr_url": qr_url,
                "created_at": time.time(),
                "expires_at": expires_at,
                "manual_verify": True,
            }
            qr_uri = (
                f"data:image/png;base64,{base64.b64encode(bytes(qr_bytes)).decode('ascii')}"
                if qr_bytes
                else ""
            )
            return _ok(
                {
                    "session_id": session_id,
                    "qr_data_uri": qr_uri,
                    "qr_url": qr_url,
                    "expires_in_s": int(QR_SESSION_TTL_S),
                    "status": "manual_verify_required",
                    "effective_headless": False,
                    "captcha_triggered": True,
                    "message": "抖音浏览器窗口已弹出官方安全验证，请切到弹出的本机窗口手动完成验证并扫码登录，本页将自动检测登录状态（绝不自动绕过验证码）。",
                }
            )

        if login_reason == "headless_captcha":
            store = getattr(self.plugin, "store", None)
            if store is not None:
                await store.open_circuit(
                    "browser_captcha",
                    "headless_captcha",
                    cooldown_seconds=self._captcha_cooldown_seconds(),
                )
            return _ok(
                {
                    "session_id": "",
                    "qr_data_uri": "",
                    "qr_url": "",
                    "expires_in_s": 0,
                    "status": "headless_captcha",
                    "effective_headless": True,
                    "captcha_triggered": True,
                    "message": "当前运行在无头/服务器环境，抖音触发了官方图形验证且无法弹窗操作。请切换「凭证 / 文件导入」：在本机桌面浏览器登录抖音后复制 cURL 或导出完整凭证文件导入（或在桌面环境配置本机浏览器接管）。",
                }
            )

        if login_res is not None and getattr(login_res, "ok", False) and not qr_bytes:
            await self._reset_douyin_auth_breakers()
            return _ok(
                {
                    "session_id": "",
                    "qr_data_uri": "",
                    "expires_in_s": 0,
                    "status": "logged_in",
                    "effective_headless": eff_headless,
                    "message": "抖音账号已处于登录状态，无需重复扫码",
                }
            )

        if not qr_bytes:
            reason = login_reason or "未能截取二维码画面"
            return _err(f"获取抖音登录二维码失败：{reason}", code="douyin_qr_empty")

        session_id = f"dy_{uuid4().hex[:16]}"
        self._prune_qr_sessions(self._douyin_qr_sessions)
        expires_at = time.time() + QR_SESSION_TTL_S
        qr_url = str(getattr(login_res, "qr_url", "") or "").strip()
        self._douyin_qr_sessions[session_id] = {
            "qr_png_bytes": bytes(qr_bytes),
            "qr_url": qr_url,
            "created_at": time.time(),
            "expires_at": expires_at,
            "manual_verify": False,
        }
        b64_png = base64.b64encode(bytes(qr_bytes)).decode("ascii")
        return _ok(
            {
                "session_id": session_id,
                "qr_data_uri": f"data:image/png;base64,{b64_png}",
                "qr_url": qr_url,
                "expires_in_s": int(QR_SESSION_TTL_S),
                "status": "waiting",
                "effective_headless": eff_headless,
                "message": "请使用抖音专用小号 App 扫描二维码",
            }
        )

    async def api_douyin_qr_poll(self) -> dict[str, Any]:
        self._require_operator()
        session_id = self._query_param("session_id").strip()
        sess = self._douyin_qr_sessions.get(session_id)
        if not sess:
            return _ok({"status": "expired", "message": "二维码会话已失效，请重新获取"})

        shared_browser = getattr(self.plugin, "shared_browser", None)
        if shared_browser is None:
            return _err("抖音共享浏览器未初始化", code="browser_unavailable")

        if getattr(shared_browser, "captcha_tripped", False) and not sess.get("manual_verify"):
            self._douyin_qr_sessions.pop(session_id, None)
            return _ok({"status": "captcha", "message": "登录过程触发安全验证，已暂停保护"})

        if time.time() > float(sess.get("expires_at", 0)):
            self._douyin_qr_sessions.pop(session_id, None)
            return _ok({"status": "expired", "message": "二维码已过期，请点击刷新重新扫码"})

        poll_res: Any = None
        logged = False
        try:
            poll_once = getattr(shared_browser, "poll_login_once", None)
            if callable(poll_once):
                poll_res = (
                    await poll_once(allow_manual_verify=True)
                    if self._callable_accepts_kwarg(poll_once, "allow_manual_verify")
                    else await poll_once()
                )
                logged = bool(getattr(poll_res, "ok", False))
                poll_reason = str(getattr(poll_res, "reason", "") or "").strip()
                if not logged and poll_reason == "browser_closed":
                    self._douyin_qr_sessions.pop(session_id, None)
                    return _ok({"status": "expired", "message": "登录窗口已关闭，请重新获取二维码"})
                if not logged and poll_reason == "manual_verify_required":
                    sess["manual_verify"] = True
                    return _ok(
                        {
                            "status": "manual_verify_required",
                            "session_id": session_id,
                            "effective_headless": False,
                            "captcha_triggered": True,
                            "message": "抖音浏览器窗口已弹出官方安全验证，请在弹出的本机窗口手动完成验证并扫码登录，完成后本页会自动检测同步。",
                        }
                    )
                if not logged and poll_reason == "headless_captcha":
                    self._douyin_qr_sessions.pop(session_id, None)
                    store = getattr(self.plugin, "store", None)
                    if store is not None:
                        await store.open_circuit(
                            "browser_captcha",
                            "headless_captcha",
                            cooldown_seconds=self._captcha_cooldown_seconds(),
                        )
                    return _ok(
                        {
                            "status": "headless_captcha",
                            "effective_headless": True,
                            "captcha_triggered": True,
                            "message": "当前运行在无头/服务器环境，抖音触发了官方图形验证且无法弹窗操作。请切换「凭证 / 文件导入」粘贴本机已登录浏览器的 cURL 或凭证文件。",
                        }
                    )
            else:
                try:
                    logged = await shared_browser.check_login_session(launch_if_needed=False)
                except TypeError:
                    logged = await shared_browser.check_login_session()
        except Exception as exc:
            err_name = type(exc).__name__.lower()
            if "captcha" in err_name or "captcha" in str(exc).lower():
                self._douyin_qr_sessions.pop(session_id, None)
                store = getattr(self.plugin, "store", None)
                if store is not None:
                    await store.open_circuit(
                        "browser_captcha",
                        str(exc),
                        cooldown_seconds=self._captcha_cooldown_seconds(),
                    )
                return _ok(
                    {
                        "status": "captcha",
                        "message": "登录过程触发安全验证，已暂停保护（绝不绕过验证码）",
                    }
                )
            return _ok({"status": "error", "message": f"检查登录态异常：{exc}"})

        if logged:
            self._douyin_qr_sessions.pop(session_id, None)
            res_dm_warning = str(getattr(poll_res, "dm_warning", "") or "").strip()
            res_captcha_triggered = bool(getattr(poll_res, "captcha_triggered", False))
            await self._reset_douyin_auth_breakers(clear_memory_captcha=not res_captcha_triggered)
            dm_warn_extra, dm_cap_extra = await self._safe_hydrate_douyin_dm(shared_browser)
            dm_warning = res_dm_warning or dm_warn_extra
            dm_captcha_triggered = bool(res_captcha_triggered or dm_cap_extra)
            dm_client = getattr(self.plugin, "dm_client", None)
            dy_snap = (
                shared_browser.status_snapshot()
                if callable(getattr(shared_browser, "status_snapshot", None))
                else {}
            )
            uid = str(
                getattr(poll_res, "self_uid", "")
                or (getattr(dm_client, "self_uid", "") if dm_client is not None else "")
                or dy_snap.get("self_uid", "")
                or ""
            )
            nick = str(
                getattr(poll_res, "self_nickname", "")
                or (getattr(dm_client, "self_nickname", "") if dm_client is not None else "")
                or dy_snap.get("self_nickname", "")
                or "已登录抖音小号"
            )
            avatar = str(
                getattr(poll_res, "avatar", "")
                or (getattr(dm_client, "self_avatar", "") if dm_client is not None else "")
                or dy_snap.get("self_avatar", "")
                or ""
            )
            return _ok(
                {
                    "status": "logged_in",
                    "message": "抖音扫码登录成功",
                    "dm_warning": dm_warning,
                    "captcha_triggered": dm_captcha_triggered,
                    "account": {"uid": uid, "nickname": nick, "avatar": avatar},
                }
            )

        if sess.get("manual_verify"):
            sess["manual_verify"] = False
        return _ok({"status": "waiting", "message": "等待手机扫码并确认登录..."})

    async def api_douyin_logout(self) -> dict[str, Any]:
        self._require_operator()
        ensure = getattr(self.plugin, "_ensure_initialized", None)
        if callable(ensure):
            await ensure()
        shared_browser = getattr(self.plugin, "shared_browser", None)
        if shared_browser is not None:
            logout_fn = getattr(shared_browser, "logout", None)
            if callable(logout_fn):
                res = logout_fn()
                if inspect.isawaitable(res):
                    await res
        dm_client = getattr(self.plugin, "dm_client", None)
        if dm_client is not None:
            reset_fn = getattr(dm_client, "reset_session_state", None)
            if callable(reset_fn):
                try:
                    r_res = reset_fn()
                    if inspect.isawaitable(r_res):
                        await r_res
                except Exception as exc:
                    logger.debug("[%s] dm_client.reset_session_state failed: %s", PLUGIN_NAME, exc)
            else:
                for attr in ("self_uid", "self_nickname", "self_avatar"):
                    if hasattr(dm_client, attr):
                        try:
                            setattr(dm_client, attr, "")
                        except Exception:
                            pass
                conv_cache = getattr(dm_client, "conv_cache", None)
                if callable(getattr(conv_cache, "clear", None)):
                    try:
                        conv_cache.clear()
                    except Exception:
                        pass
        self._douyin_qr_sessions.clear()
        return _ok({"logged_out": True}, message="已退出抖音登录")

    async def api_douyin_cookie(self) -> dict[str, Any]:
        self._require_operator()
        ensure = getattr(self.plugin, "_ensure_initialized", None)
        if callable(ensure):
            await ensure()
        body = await self._read_json_body()
        raw_cookie = str(body.get("cookie_str") or body.get("raw_cookie") or "").strip()
        if not raw_cookie:
            raise ValueError("导入内容不能为空")
        shared_browser = getattr(self.plugin, "shared_browser", None)
        if shared_browser is None:
            return _err("抖音共享浏览器未初始化", code="browser_unavailable")

        dy_dm_enabled = self._is_douyin_dm_enabled()
        import_fn = shared_browser.import_cookies
        try:
            if self._callable_accepts_kwarg(import_fn, "hydrate_chat"):
                res = await import_fn(raw_cookie, hydrate_chat=dy_dm_enabled)
            else:
                res = await import_fn(raw_cookie)
        except Exception as exc:
            return _err(f"导入失败：{type(exc).__name__}", code="cookie_import_failed")

        ok = bool(getattr(res, "ok", False))
        reason = str(getattr(res, "reason", "") or "")
        if ok:
            res_dm_warning = str(getattr(res, "dm_warning", "") or "").strip()
            res_captcha_triggered = bool(getattr(res, "captcha_triggered", False))
            await self._reset_douyin_auth_breakers(clear_memory_captcha=not res_captcha_triggered)
            dy_snap = (
                shared_browser.status_snapshot()
                if callable(getattr(shared_browser, "status_snapshot", None))
                else {}
            )
            if reason == "cookies_cached_browser_unavailable":
                uid = str(getattr(res, "self_uid", "") or dy_snap.get("self_uid", "") or "").strip()
                nick = str(
                    getattr(res, "self_nickname", "") or dy_snap.get("self_nickname", "") or ""
                ).strip()
                avatar = str(
                    getattr(res, "avatar", "") or dy_snap.get("self_avatar", "") or ""
                ).strip()
                verified = bool(
                    getattr(shared_browser, "account_verified", False)
                    or dy_snap.get("account_verified", False)
                    or nick
                    or uid
                )
                if nick:
                    msg = f"抖音登录凭证已核验并安全缓存（当前账号：{nick}）；待开启或安装内置浏览器后将自动加载生效（已隐藏敏感信息）"
                elif uid:
                    msg = f"抖音登录凭证已核验并安全缓存（UID：{uid}）；待开启或安装内置浏览器后将自动加载生效（已隐藏敏感信息）"
                else:
                    msg = "已缓存抖音登录凭证，当前环境暂未在线拉取到用户名，可刷新状态复核（已隐藏敏感信息）"
                return _ok(
                    {
                        "ok": True,
                        "cached_offline": True,
                        "message": msg,
                        "dm_warning": res_dm_warning,
                        "captcha_triggered": res_captcha_triggered,
                        "account": {
                            "uid": uid,
                            "nickname": nick,
                            "avatar": avatar,
                            "verified": verified,
                        },
                    }
                )
            dm_client = getattr(self.plugin, "dm_client", None)
            dm_warn_extra, dm_cap_extra = (
                await self._safe_hydrate_douyin_dm(shared_browser)
                if dy_dm_enabled
                else ("", False)
            )
            dm_warning = res_dm_warning or dm_warn_extra
            captcha_triggered = bool(res_captcha_triggered or dm_cap_extra)
            dy_snap = (
                shared_browser.status_snapshot()
                if callable(getattr(shared_browser, "status_snapshot", None))
                else {}
            )
            uid = str(
                getattr(res, "self_uid", "")
                or (getattr(dm_client, "self_uid", "") if dm_client is not None else "")
                or dy_snap.get("self_uid", "")
                or ""
            ).strip()
            nick = str(
                getattr(res, "self_nickname", "")
                or (getattr(dm_client, "self_nickname", "") if dm_client is not None else "")
                or dy_snap.get("self_nickname", "")
                or ""
            ).strip()
            avatar = str(
                getattr(res, "avatar", "")
                or (getattr(dm_client, "self_avatar", "") if dm_client is not None else "")
                or dy_snap.get("self_avatar", "")
                or ""
            ).strip()
            verified = bool(
                getattr(shared_browser, "account_verified", False)
                or dy_snap.get("account_verified", False)
                or nick
                or uid
            )
            if nick:
                msg = f"抖音登录状态已导入并核验成功（当前账号：{nick}，已隐藏敏感信息）"
            elif verified and uid:
                msg = f"抖音登录状态已导入并核验成功（UID：{uid}，已隐藏敏感信息）"
            else:
                msg = "抖音登录凭证已导入，但暂未拉取到用户名，可点「刷新状态」复核（已隐藏敏感信息）"
            return _ok(
                {
                    "ok": True,
                    "message": msg,
                    "dm_warning": dm_warning,
                    "captcha_triggered": captcha_triggered,
                    "account": {
                        "uid": uid,
                        "nickname": nick,
                        "avatar": avatar,
                        "verified": verified,
                    },
                }
            )
        if reason == "cookie_expired_or_invalid":
            return _ok(
                {
                    "ok": False,
                    "code": "cookie_expired_or_invalid",
                    "message": "该抖音登录凭证已过期或未处于登录状态，请重新在已登录的抖音网页复制完整凭证后再试",
                }
            )
        return _ok(
            {
                "ok": False,
                "message": f"未能核验有效登录态（{reason or '请确认登录状态完整'}）",
            }
        )

    def _resolve_owner_qq_umo(self) -> str:
        """Resolve primary paired QQ private chat UMO for owner QR push (returns '' if none)."""
        bridge = getattr(self.plugin, "bridge", None)
        if bridge is not None:
            resolve_fn = getattr(bridge, "resolve_qq_target_umos", None)
            if callable(resolve_fn):
                supports_auth_kw = False
                try:
                    sig = inspect.signature(resolve_fn)
                    supports_auth_kw = (
                        "require_proactive_auth" in sig.parameters
                        or any(
                            p.kind is inspect.Parameter.VAR_KEYWORD
                            for p in sig.parameters.values()
                        )
                    )
                except (TypeError, ValueError):
                    supports_auth_kw = False
                try:
                    if supports_auth_kw:
                        umos = [
                            str(u).strip()
                            for u in (resolve_fn(require_proactive_auth=True) or ())
                            if str(u).strip()
                        ]
                        if not umos:
                            umos = [
                                str(u).strip()
                                for u in (resolve_fn(require_proactive_auth=False) or ())
                                if str(u).strip()
                            ]
                    else:
                        umos = [
                            str(u).strip()
                            for u in (resolve_fn() or ())
                            if str(u).strip()
                        ]
                    if umos:
                        return umos[0]
                except Exception:
                    pass

        cfg = self._build_full_config_view()
        pro = cfg.get("proactive", {}) if isinstance(cfg.get("proactive"), Mapping) else {}
        comp = cfg.get("companion", {}) if isinstance(cfg.get("companion"), Mapping) else {}

        fallback_umos = pro.get("standalone_fallback_umos")
        if isinstance(fallback_umos, list):
            for raw_u in fallback_umos:
                u = str(raw_u or "").strip()
                if not u:
                    continue
                low = u.lower()
                if any(bad in low for bad in ("douyin", "bilibili")):
                    continue
                if "friendmessage" in low or "aiocqhttp" in low or "qq" in low or ":" in u:
                    return u

        target_ids = comp.get("target_user_ids")
        if isinstance(target_ids, list):
            qq_plat_id = "default"
            ctx = getattr(self.plugin, "context", None)
            pm = getattr(ctx, "platform_manager", None) if ctx is not None else None
            get_insts = getattr(pm, "get_insts", None) if pm is not None else None
            if callable(get_insts):
                try:
                    for inst in get_insts() or ():
                        meta = inst.meta() if callable(getattr(inst, "meta", None)) else None
                        if getattr(meta, "name", "") == "aiocqhttp":
                            pid = str(getattr(meta, "id", "") or "").strip()
                            if pid:
                                qq_plat_id = pid
                                break
                except Exception:
                    pass
            for raw_id in target_ids:
                uid = str(raw_id or "").strip()
                if not uid:
                    continue
                if ":" in uid:
                    low = uid.lower()
                    if "douyin" not in low and "bilibili" not in low:
                        return uid
                elif uid.isdigit():
                    return f"{qq_plat_id}:FriendMessage:{uid}"

        return ""

    async def api_qr_push_to_qq(self) -> dict[str, Any]:
        """Push active Bilibili/Douyin login QR PNG (+ auth link when available) to paired QQ private chat."""
        self._require_operator()
        ensure = getattr(self.plugin, "_ensure_initialized", None)
        if callable(ensure):
            await ensure()

        body = await self._read_json_body()
        platform = str(body.get("platform") or "").strip().lower()
        session_id = str(body.get("session_id") or "").strip()
        if platform not in ("bilibili", "douyin"):
            raise ValueError("platform 必须为 bilibili 或 douyin")

        bucket = self._bili_qr_sessions if platform == "bilibili" else self._douyin_qr_sessions
        self._prune_qr_sessions(bucket)

        sess: dict[str, Any] | None = None
        if session_id:
            sess = bucket.get(session_id)
        elif bucket:
            sess = max(bucket.values(), key=lambda item: float(item.get("created_at", 0.0)))

        now = time.time()
        qr_png = bytes(sess.get("qr_png_bytes") or b"") if isinstance(sess, Mapping) else b""
        if not sess or now > float(sess.get("expires_at", 0.0)) or not qr_png:
            return _err(
                "当前没有有效的登录二维码，请先刷新二维码后再发送到 QQ",
                code="qr_session_missing",
            )

        target_umo = self._resolve_owner_qq_umo()
        if not target_umo:
            return _err(
                "未找到已绑定的 QQ 私聊目标，请先在「02 引导配置向导」关联 QQ，或直接在 QQ 里发送 /video bili_login",
                code="qq_target_unavailable",
            )

        ctx = getattr(self.plugin, "context", None)
        send_fn = getattr(ctx, "send_message", None) if ctx is not None else None
        if not callable(send_fn):
            return _err("当前运行环境暂不支持主动推送 QQ 消息", code="qq_send_unavailable")

        qr_url = str(sess.get("qr_url") or "").strip()
        remain_s = max(10, int(float(sess.get("expires_at", now)) - now))
        if platform == "bilibili":
            lines = [
                f"【哔哩哔哩登录】请在手机上长按保存/识别下方二维码确认登录（剩余约 {remain_s} 秒）："
            ]
            if qr_url:
                lines.append(f"也可复制以下授权链接到手机系统浏览器打开：\n{qr_url}")
        else:
            lines = [
                f"【抖音登录】请使用抖音专用小号长按保存/识别下方二维码确认登录（剩余约 {remain_s} 秒）："
            ]
            if qr_url:
                lines.append(f"授权链接：\n{qr_url}")
        msg_text = "\n".join(lines)

        qr_base = (
            getattr(self.plugin, "data_dir", None)
            or (Path("data") / "plugin_data" / PLUGIN_NAME)
        ) / "tmp"
        qr_base.mkdir(parents=True, exist_ok=True)
        tmp_png = qr_base / f"vw_qr_push_{uuid4().hex[:10]}.png"
        try:
            tmp_png.write_bytes(qr_png)
            try:
                from astrbot.api.event import MessageChain as _AstrMessageChain
                from astrbot.api.message_components import Image as _AstrImage
                from astrbot.api.message_components import Plain as _AstrPlain

                chain: Any = _AstrMessageChain(
                    [_AstrPlain(msg_text), _AstrImage.fromFileSystem(str(tmp_png))]
                )
            except ImportError:
                chain = [
                    {"type": "plain", "text": msg_text},
                    {"type": "image", "file": str(tmp_png)},
                ]

            res = send_fn(target_umo, chain)
            if inspect.isawaitable(res):
                res = await res
            if res is False:
                return _err("推送到 QQ 未成功，请确认 QQ 机器人在线后重试", code="qq_send_failed")
        except Exception as exc:
            logger.warning("[%s] Push login QR to QQ failed: %s", PLUGIN_NAME, type(exc).__name__)
            return _err(f"推送到 QQ 失败：{type(exc).__name__}", code="qq_send_failed")
        finally:
            tmp_png.unlink(missing_ok=True)

        return _ok(
            {
                "pushed": True,
                "platform": platform,
                "has_link": bool(qr_url),
                "message": "已将登录二维码与说明发送到你的 QQ 私聊，请在手机 QQ 中查看并确认登录",
            }
        )

    # ------------------------------------------------------------------
    # 13. GET /friends
    # ------------------------------------------------------------------

    async def api_friends(self) -> dict[str, Any]:
        self._require_operator()
        ensure = getattr(self.plugin, "_ensure_initialized", None)
        if callable(ensure):
            await ensure()

        platform_req = self._query_param("platform", "all").strip().lower() or "all"
        douyin_list: list[dict[str, str]] = []
        bili_list: list[dict[str, str]] = []
        seen_dy: set[str] = set()

        cfg = self._build_full_config_view()

        # Douyin recent conversations + configured fallback
        if platform_req in ("all", "douyin"):
            dm_client = getattr(self.plugin, "dm_client", None)
            shared_browser = getattr(self.plugin, "shared_browser", None)
            dy_snap = (
                shared_browser.status_snapshot()
                if (
                    shared_browser is not None
                    and callable(getattr(shared_browser, "status_snapshot", None))
                )
                else {}
            )
            has_live_ctx = bool(
                (shared_browser is not None and getattr(shared_browser, "_context", None) is not None)
                or (isinstance(dy_snap, Mapping) and dy_snap.get("context_open"))
            )
            dy_dm_enabled = bool(
                self._inspect_platform_status("douyin", "douyin_main", "抖音私信").get(
                    "enabled", False
                )
            )
            if (
                dm_client is not None
                and shared_browser is not None
                and getattr(shared_browser, "is_logged_in", False)
                and not getattr(shared_browser, "captcha_tripped", False)
                and (has_live_ctx or dy_dm_enabled)
            ):
                list_fn = getattr(dm_client, "list_recent_conversations", None)
                if callable(list_fn):
                    try:
                        contacts = await asyncio.wait_for(list_fn(limit=25), timeout=8.0)
                        for c in contacts or ():
                            nick = str(getattr(c, "nickname", "") or "").strip()
                            cid = str(getattr(c, "id", "") or nick).strip()
                            if nick and nick not in seen_dy:
                                seen_dy.add(nick)
                                douyin_list.append(
                                    {
                                        "id": cid,
                                        "nickname": nick,
                                        "avatar": str(getattr(c, "avatar", "") or ""),
                                        "subtitle": str(getattr(c, "subtitle", "") or "最近私信好友"),
                                    }
                                )
                    except Exception as exc:
                        logger.debug("Douyin list_recent_conversations skipped: %s", exc)

            # Merge already configured watched friends so UI always shows selected entries
            dy_cfg_names = list(cfg.get("douyin_dm", {}).get("watched_conversations") or [])
            dy_target = str(cfg.get("proactive", {}).get("douyin_target_friend_name") or "").strip()
            if dy_target:
                dy_cfg_names.append(dy_target)
            for name in dy_cfg_names:
                cleaned = str(name).strip()
                if cleaned and cleaned not in seen_dy:
                    seen_dy.add(cleaned)
                    douyin_list.append(
                        {"id": cleaned, "nickname": cleaned, "avatar": "", "subtitle": "已配置好友"}
                    )

        # Bilibili DM adapter has been retired (all Bilibili sharing happens in QQ);
        # return an empty `bilibili` list for response-shape compatibility.
        companion_targets = self._list_companion_targets_rich()
        companion_share_summary = self._build_companion_share_summary(
            cfg=cfg,
            companion_targets=companion_targets,
        )
        return _ok(
            {
                "douyin": douyin_list,
                "bilibili": bili_list,
                "companion_targets": companion_targets,
                "companion_share_summary": companion_share_summary,
            }
        )

    # ------------------------------------------------------------------
    # 14. POST /platform/toggle
    # ------------------------------------------------------------------

    async def api_platform_toggle(self) -> dict[str, Any]:
        self._require_operator()
        ensure = getattr(self.plugin, "_ensure_initialized", None)
        if callable(ensure):
            await ensure()
        body = await self._read_json_body()
        platform_type = str(body.get("platform") or "").strip().lower()
        if platform_type == "bilibili":
            return _err(
                "B站已统一在 QQ 内完成双向分享与观看，不再启用独立 B 站私信通道",
                code="bilibili_dm_retired",
            )
        if platform_type != "douyin":
            raise ValueError("platform 仅支持 douyin")
        enable = bool(body.get("enable", False))
        watched_friend = str(body.get("watched_friend") or "").strip()

        # 1. Also save watched friend to plugin config when provided
        patch: dict[str, Any] = {}
        cur_cfg = self._build_full_config_view()
        if watched_friend:
            cur_list = list(cur_cfg.get("douyin_dm", {}).get("watched_conversations") or [])
            if watched_friend not in cur_list:
                cur_list.insert(0, watched_friend)
            patch["douyin_dm"] = {"watched_conversations": cur_list}
            if not cur_cfg.get("proactive", {}).get("douyin_target_friend_name"):
                patch["proactive"] = {"douyin_target_friend_name": watched_friend}
        if patch:
            await self._apply_config_patch(patch)
            cur_cfg = self._build_full_config_view()

        dy_dm_cfg = cur_cfg.get("douyin_dm", {})
        cfg_watched = [
            str(x).strip()
            for x in (dy_dm_cfg.get("watched_conversations") or [])
            if str(x).strip()
        ]
        active_poll = _safe_int(dy_dm_cfg.get("active_poll_seconds"), 4, lo=1, hi=300)
        idle_poll = _safe_int(dy_dm_cfg.get("idle_poll_seconds"), 18, lo=2, hi=600)

        # 2. Mutate AstrBot core platform config & live-reload via platform_manager
        ctx = getattr(self.plugin, "context", None)
        get_cfg = getattr(ctx, "get_config", None) if ctx is not None else None
        if not callable(get_cfg):
            return _err("当前 AstrBot 宿主不支持从插件内管理平台实例", code="host_config_unavailable")

        core_cfg = get_cfg()
        platforms = core_cfg.get("platform")
        if not isinstance(platforms, list):
            platforms = []
            core_cfg["platform"] = platforms

        default_id = "douyin_main"
        plat_cfg: dict[str, Any] | None = None
        for entry in platforms:
            if isinstance(entry, dict) and str(entry.get("type", "")).strip() == "douyin":
                plat_cfg = entry
                break

        if plat_cfg is None:
            watched_init = list(cfg_watched)
            if watched_friend and watched_friend not in watched_init:
                watched_init.insert(0, watched_friend)
            plat_cfg = {
                "id": default_id,
                "type": "douyin",
                "enable": enable,
                "watched_conversations": watched_init,
                "active_poll_seconds": active_poll,
                "idle_poll_seconds": idle_poll,
                "burst_merge_seconds": 1.0,
            }
            platforms.append(plat_cfg)
        else:
            plat_cfg["enable"] = enable
            merged_watched = list(cfg_watched)
            for existing_name in plat_cfg.get("watched_conversations") or []:
                cleaned = str(existing_name).strip()
                if cleaned and cleaned not in merged_watched:
                    merged_watched.append(cleaned)
            if watched_friend:
                merged_watched = [watched_friend] + [x for x in merged_watched if x != watched_friend]
            plat_cfg["watched_conversations"] = merged_watched
            plat_cfg["active_poll_seconds"] = active_poll
            plat_cfg["idle_poll_seconds"] = idle_poll

        save_core = getattr(core_cfg, "save_config", None)
        if callable(save_core):
            save_core()

        pm = getattr(ctx, "platform_manager", None)
        if pm is not None:
            if hasattr(pm, "platforms_config") and getattr(pm, "platforms_config", None) is not platforms:
                try:
                    pm.platforms_config = platforms
                except Exception:
                    pass
            reload_fn = getattr(pm, "reload", None)
            if callable(reload_fn):
                await reload_fn(plat_cfg)
            elif enable and callable(getattr(pm, "load_platform", None)):
                await pm.load_platform(plat_cfg)
            elif not enable and callable(getattr(pm, "terminate_platform", None)):
                await pm.terminate_platform(plat_cfg["id"])

        label = "抖音私信"
        live_stat = self._inspect_platform_status("douyin", plat_cfg["id"], label)
        action_txt = "已开启" if enable else "已关闭"
        return _ok(
            {
                "platform": "douyin",
                "id": str(plat_cfg["id"]),
                "enabled": enable,
                "running": bool(live_stat["running"]),
                "message": f"{label}通道{action_txt}",
            },
            message=f"{label}通道{action_txt}",
        )

    # ------------------------------------------------------------------
    # 15. POST /test/watch
    # ------------------------------------------------------------------

    async def api_test_watch(self) -> dict[str, Any]:
        self._require_operator()
        ensure = getattr(self.plugin, "_ensure_initialized", None)
        if callable(ensure):
            await ensure()
        body = await self._read_json_body()
        url = str(body.get("url") or "").strip()
        if not url:
            raise ValueError("请先粘贴一条抖音或 B 站链接、分享文案或 BV 号")
        depth = str(body.get("depth") or "standard").strip().lower()
        if depth not in ("lean", "standard", "deep"):
            depth = "standard"

        reactive = getattr(self.plugin, "reactive", None)
        if reactive is None:
            return _err("观看服务尚未初始化", code="reactive_unavailable")

        t0 = time.monotonic()
        res = await reactive.watch_ref(
            url,
            depth=depth,
            source_channel="web_sandbox",
            collect_thumbs=False,
        )
        elapsed_s = round(time.monotonic() - t0, 2)
        digest = res.digest
        platform = str(getattr(digest, "platform", "douyin") or "douyin")
        media_id = str(getattr(digest, "media_id", "") or getattr(digest, "aweme_id", "") or "")
        share_url = str(getattr(digest, "share_url", "") or "")
        raw_timeline = getattr(digest, "timeline", ()) or ()
        timeline = [
            {"at": int(item.get("at", 0) or 0), "text": str(item.get("text") or "")}
            for item in raw_timeline
            if isinstance(item, Mapping) and str(item.get("text") or "").strip()
        ]
        return _ok(
            {
                "ok": True,
                "platform": platform,
                "media_id": media_id,
                "title": str(getattr(digest, "title_or_desc", "") or ""),
                "author": str(getattr(digest, "author_name", "") or ""),
                "duration_s": round(float(getattr(digest, "duration_s", 0.0) or 0.0), 1),
                "summary": str(getattr(digest, "summary", "") or ""),
                "visual_highlights": list(getattr(digest, "visual_highlights", ()) or ()),
                "spoken_points": list(getattr(digest, "spoken_points", ()) or ()),
                "mood_and_bgm": str(getattr(digest, "mood_and_bgm", "") or ""),
                "notable_comments": list(getattr(digest, "notable_comments", ()) or ()),
                "timeline": timeline,
                "audio_status": str(getattr(digest, "audio_status", "") or ""),
                "impression": str(getattr(digest, "impression", "") or ""),
                "self_score": getattr(digest, "self_score", None),
                "persona_affinity": str(getattr(digest, "persona_affinity", "") or ""),
                "taste_reason": str(getattr(digest, "taste_reason", "") or ""),
                "digest_version": _safe_int(getattr(digest, "digest_version", 1), 1, lo=1),
                "tname": str(getattr(digest, "tname", "") or ""),
                "is_pure_ad": bool(getattr(digest, "is_pure_ad", False)),
                "mode_used": str(getattr(digest, "mode_used", "") or ""),
                "confidence": str(getattr(digest, "confidence", "") or ""),
                "elapsed_s": elapsed_s,
                "share_url": share_url,
            }
        )

    # ------------------------------------------------------------------
    # 16. POST /test/selftest
    # ------------------------------------------------------------------

    async def api_test_selftest(self) -> dict[str, Any]:
        self._require_operator()
        ensure = getattr(self.plugin, "_ensure_initialized", None)
        if callable(ensure):
            await ensure()
        structured = getattr(self.plugin, "run_structured_selftest", None)
        if callable(structured):
            data = await structured()
            return _ok(data)
        report_fn = getattr(self.plugin, "_run_selftest_report", None)
        summary_text = await report_fn() if callable(report_fn) else "自检完成"
        return _ok({"summary_text": summary_text, "checks": []})

    # ------------------------------------------------------------------
    # 17. POST /test/role-gate
    # ------------------------------------------------------------------

    async def api_test_role_gate(self) -> dict[str, Any]:
        self._require_operator()
        ensure = getattr(self.plugin, "_ensure_initialized", None)
        if callable(ensure):
            await ensure()

        role_gate = getattr(self.plugin, "role_gate", None)
        if role_gate is None or not callable(getattr(role_gate, "evaluate_role_gate_preview", None)):
            return _err("角色状态门禁尚未初始化", code="role_gate_unavailable")

        body = await self._read_json_body()
        user_id = str(body.get("user_id") or "").strip() or None
        mode = str(body.get("mode") or "browse").strip().lower() or "browse"
        if mode not in ("browse", "comment_reply"):
            raise ValueError("mode 仅支持 browse 或 comment_reply")

        cfg = self._build_full_config_view()
        store = getattr(self.plugin, "store", None)

        if mode == "comment_reply":
            comment_preview_fn = getattr(role_gate, "evaluate_comment_gate_preview", None)
            if not callable(comment_preview_fn):
                return _err("评论区 @ 互动状态门禁尚未初始化", code="comment_gate_unavailable")
            try:
                pending_count = max(0, int(body.get("pending_count", 1) if body.get("pending_count") is not None else 1))
            except (TypeError, ValueError):
                pending_count = 1
            pending_preview = str(body.get("pending_preview") or "").strip()
            call_kwargs: dict[str, Any] = {"user_id": user_id}
            try:
                sig = inspect.signature(comment_preview_fn)
                params = sig.parameters
                accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            except (TypeError, ValueError):
                params = {}
                accepts_var_kw = False
            if accepts_var_kw or "pending_count" in params:
                call_kwargs["pending_count"] = pending_count
            if accepts_var_kw or "pending_preview" in params:
                call_kwargs["pending_preview"] = pending_preview

            preview = await comment_preview_fn(**call_kwargs)
            result = dict(preview) if isinstance(preview, Mapping) else {}
            ci_cfg = cfg.get("comment_interact", {})
            daily_reply_limit = _safe_int(ci_cfg.get("daily_reply_limit", 10), 10, lo=-1)
            daily_replies_used = 0
            if store is not None and callable(getattr(store, "count_comment_replies_today", None)):
                try:
                    daily_replies_used = _safe_int(await store.count_comment_replies_today(), 0, lo=0)
                except Exception:
                    daily_replies_used = 0
            result["mode"] = "comment_reply"
            result["daily_replies_used"] = daily_replies_used
            result["daily_reply_limit"] = daily_reply_limit
            result["reply_quota_remaining"] = (
                UNLIMITED_CAP
                if is_unlimited_cap(daily_reply_limit)
                else max(0, daily_reply_limit - daily_replies_used)
            )
            return _ok(result)

        pro = cfg.get("proactive", {})
        daily_share_limit = _safe_int(pro.get("daily_share_limit", 5), 5, lo=-1)
        usage = await store.get_daily_usage() if store is not None else {"watches": 0, "shares": 0}
        daily_shares_used = _safe_int(usage.get("shares", 0), 0, lo=0)
        default_share_rem = (
            UNLIMITED_CAP
            if is_unlimited_cap(daily_share_limit)
            else max(0, daily_share_limit - daily_shares_used)
        )
        if "share_quota_remaining" in body and body.get("share_quota_remaining") is not None:
            try:
                raw_rem = int(body["share_quota_remaining"])
                share_quota_remaining = UNLIMITED_CAP if is_unlimited_cap(raw_rem) else max(0, raw_rem)
            except (TypeError, ValueError):
                share_quota_remaining = default_share_rem
        else:
            share_quota_remaining = default_share_rem

        preview_kwargs: dict[str, Any] = {
            "user_id": user_id,
            "share_quota_remaining": (
                None if is_unlimited_cap(share_quota_remaining) else share_quota_remaining
            ),
        }
        preview_fn = role_gate.evaluate_role_gate_preview
        try:
            sig = inspect.signature(preview_fn)
            params = sig.parameters
            accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        except (TypeError, ValueError):
            params = {}
            accepts_var_kw = False

        if (accepts_var_kw or "taste_summary" in params) and store is not None and callable(
            getattr(store, "get_recent_taste_summary", None)
        ):
            try:
                taste_obj = await store.get_recent_taste_summary(days=7)
                if isinstance(taste_obj, Mapping):
                    preview_kwargs["taste_summary"] = str(taste_obj.get("summary_text") or "")
            except Exception:
                pass
        if (accepts_var_kw or "pending_watchlist_count" in params) and store is not None and callable(
            getattr(store, "list_watchlist", None)
        ):
            try:
                expire_fn = getattr(store, "expire_stale_watchlist", None)
                if callable(expire_fn):
                    await expire_fn()
                pending_wl = await store.list_watchlist(state="pending", limit=50)
                preview_kwargs["pending_watchlist_count"] = len(pending_wl)
            except Exception:
                pass

        preview = await preview_fn(**preview_kwargs)
        result = dict(preview) if isinstance(preview, Mapping) else {}
        result["mode"] = "browse"
        result["daily_shares_used"] = daily_shares_used
        result["daily_share_limit"] = daily_share_limit
        result["share_quota_remaining"] = share_quota_remaining
        return _ok(result)

    # ------------------------------------------------------------------
    # 18. POST /breaker/reset
    # ------------------------------------------------------------------

    async def api_breaker_reset(self) -> dict[str, Any]:
        self._require_operator()
        ensure = getattr(self.plugin, "_ensure_initialized", None)
        if callable(ensure):
            await ensure()
        body = await self._read_json_body()
        action = str(body.get("action") or "").strip().lower()

        if action == "set_emergency_read_only":
            cfg = self._build_full_config_view()
            hub = self._get_or_init_bili_risk_hub(cfg)
            if hub is None:
                return _err("B 站风控治理模块尚未初始化", code="bili_risk_unavailable")
            enabled = bool(body.get("enabled", False))
            reason = str(body.get("reason") or "").strip()
            triggered_by = str(body.get("triggered_by") or "manual").strip() or "manual"
            ro_res = await hub.set_emergency_read_only(
                enabled,
                reason=reason,
                triggered_by=triggered_by,
            )
            bili_risk = await self._build_bili_risk_snapshot(cfg)
            msg = (
                "已开启 B 站紧急只读模式（已暂停评论/私信/主动 @ 写操作，看片与读取不受影响）"
                if enabled
                else "已关闭 B 站紧急只读模式，恢复正常读写"
            )
            return _ok(
                {
                    "action": "set_emergency_read_only",
                    **ro_res,
                    "bili_risk": bili_risk,
                },
                message=msg,
            )

        key = str(body.get("key") or "").strip()
        clear_ro = bool(body.get("clear_emergency_read_only", False))

        store = getattr(self.plugin, "store", None)
        if store is not None:
            if key:
                await store.reset_circuit(key)
            else:
                open_list = await store.list_open_circuits()
                keys = {
                    "browser_captcha",
                    "browser_login_wall",
                    "bilibili_rate_limit",
                    "bilibili_auth_expired",
                    ACCOUNT_RISK_BREAKER_KEY,
                }
                for item in open_list:
                    if item.get("key"):
                        keys.add(str(item["key"]))
                for k in keys:
                    await store.reset_circuit(k)

        shared_browser = getattr(self.plugin, "shared_browser", None)
        if shared_browser is not None and callable(getattr(shared_browser, "clear_captcha", None)):
            if not key or "captcha" in key or "browser" in key:
                shared_browser.clear_captcha()

        if not key or "bili" in key:
            self._reset_bili_runtime_breakers()
            hub = getattr(self.plugin, "bili_risk_hub", None)
            if hub is not None and callable(getattr(hub, "reset_all", None)):
                await hub.reset_all(clear_emergency_read_only=clear_ro)

        reset_all = getattr(self.plugin, "reset_all_runtime_breakers", None)
        if callable(reset_all) and (not key or "bili" in key or "captcha" in key or "browser" in key):
            res = reset_all()
            if inspect.isawaitable(res):
                await res

        bili_risk = await self._build_bili_risk_snapshot(self._build_full_config_view())
        return _ok({"cleared": True, "bili_risk": bili_risk}, message="已解除冷却保护")

    # ------------------------------------------------------------------
    # 19. GET /history (+ v1.3.0 sort=recent|ranked)
    # ------------------------------------------------------------------

    async def api_history(self) -> dict[str, Any]:
        self._require_operator()
        ensure = getattr(self.plugin, "_ensure_initialized", None)
        if callable(ensure):
            await ensure()
        platform = self._query_param("platform", "all").strip().lower()
        plat_filter = platform if platform in ("douyin", "bilibili") else None
        sort_raw = self._query_param("sort", "recent").strip().lower() or "recent"
        sort_mode = "ranked" if sort_raw == "ranked" else "recent"
        state_raw = self._query_param("state", "all").strip().lower()
        state_filter = state_raw if state_raw in ("discovered", "watched", "shared", "skipped", "failed") else None
        affinity_raw = self._query_param("affinity", "all").strip().lower()
        affinity_filter = affinity_raw if affinity_raw in ("love", "like", "neutral", "dislike") else None
        source_raw = self._query_param("source", "all").strip().lower()
        source_filter = source_raw if source_raw and source_raw != "all" else None
        min_score: float | None = None
        max_score: float | None = None
        raw_min_s = self._query_param("min_score", "").strip()
        raw_max_s = self._query_param("max_score", "").strip()
        if raw_min_s:
            try:
                min_score = float(raw_min_s)
            except ValueError:
                min_score = None
        if raw_max_s:
            try:
                max_score = float(raw_max_s)
            except ValueError:
                max_score = None
        try:
            limit = max(1, min(1000, int(self._query_param("limit", "30") or "30")))
        except ValueError:
            limit = 30

        store = getattr(self.plugin, "store", None)
        if store is None or not callable(getattr(store, "list_history", None)):
            return _ok({"items": [], "sort": sort_mode, "total": 0, "all_total": 0, "limit": limit, "has_more": False})

        try:
            items = await store.list_history(
                platform=plat_filter,
                limit=limit,
                order_by=sort_mode,
                state=state_filter,
                affinity=affinity_filter,
                source=source_filter,
                min_score=min_score,
                max_score=max_score,
            )
        except TypeError:
            try:
                items = await store.list_history(platform=plat_filter, limit=limit, order_by=sort_mode)
            except TypeError:
                items = await store.list_history(platform=plat_filter, limit=limit)
        bili_client = getattr(self.plugin, "bili_http_client", None)
        pending_covers = 0
        if bili_client is not None and items:
            try:
                pending_covers = await self._cover_backfill.backfill_items_for_response(
                    items,
                    store=store,
                    bili_http_client=bili_client,
                )
            except Exception as exc:
                logger.debug("[%s] History cover backfill skipped: %s", PLUGIN_NAME, exc)

        count_fn = getattr(store, "count_history", None)
        if callable(count_fn):
            total_count = int(await count_fn(platform=plat_filter))
            all_total_count = total_count if plat_filter is None else int(await count_fn(platform=None))
        else:
            total_count = len(items)
            all_total_count = len(items)
        return _ok(
            {
                "items": items,
                "sort": sort_mode,
                "total": total_count,
                "all_total": all_total_count,
                "limit": limit,
                "has_more": total_count > len(items),
                "cover_backfill_pending": pending_covers,
            }
        )

    async def api_history_cover_proxy(self) -> dict[str, Any]:
        """Allowlisted same-origin cover image proxy returning a cached base64 data URI."""
        self._require_operator()
        raw_url = self._query_param("url", "").strip()
        if not raw_url:
            return _err("缺少封面 URL 参数", code="missing_cover_url")
        try:
            payload = await self._cover_proxy.fetch_data_uri(
                raw_url,
                config=getattr(self.plugin, "watch_config", None),
            )
        except ValueError as exc:
            return _err(str(exc), code="invalid_cover_url")
        except Exception as exc:
            return _err(f"封面拉取失败：{exc}", code="cover_fetch_failed")
        return _ok(payload)

    # ------------------------------------------------------------------
    # 19a–19i. v1.3.0 Memory Search, Pin, Refresh, Rejected/Audit, Archive & Topics
    # ------------------------------------------------------------------

    async def api_history_search(self) -> dict[str, Any]:
        self._require_operator()
        ensure = getattr(self.plugin, "_ensure_initialized", None)
        if callable(ensure):
            await ensure()

        q = self._query_param("q", "").strip()
        platform = self._query_param("platform", "all").strip().lower() or "all"
        plat_filter = platform if platform in ("douyin", "bilibili") else None
        top_k = _safe_int(self._query_param("top_k", "50"), 50, lo=1, hi=200)

        store = getattr(self.plugin, "store", None)
        fts5_enabled = bool(getattr(store, "_fts5_enabled", False)) if store is not None else False
        cfg = self._build_full_config_view()
        mem_cfg = cfg.get("memory", {})
        use_embedding = bool(mem_cfg.get("enable_embedding_search", False))
        count_fn = getattr(store, "count_history", None) if store is not None else None
        library_total = int(await count_fn(platform=plat_filter)) if callable(count_fn) else 0

        if not q or store is None or not callable(getattr(store, "search_watched", None)):
            return _ok(
                {
                    "query": q,
                    "items": [],
                    "total": 0,
                    "library_total": library_total,
                    "top_k": top_k,
                    "fts5_enabled": fts5_enabled,
                    "embedding_enabled": use_embedding,
                }
            )

        embed_fn: Any = None
        if use_embedding:
            ctx = getattr(self.plugin, "context", None)
            emb_provider_id = str(mem_cfg.get("embedding_provider_id") or "").strip()

            async def _embed_query(text: str) -> list[float] | None:
                try:
                    from ..media.embedding import embed_text_fail_open

                    return await embed_text_fail_open(ctx, text, provider_id=emb_provider_id)
                except Exception:
                    return None

            embed_fn = _embed_query

        items = await store.search_watched(
            q,
            top_k=top_k,
            platform=plat_filter,
            use_embedding=use_embedding,
            embed_fn=embed_fn,
        )
        bili_client = getattr(self.plugin, "bili_http_client", None)
        pending_covers = 0
        if bili_client is not None and items:
            try:
                pending_covers = await self._cover_backfill.backfill_items_for_response(
                    items,
                    store=store,
                    bili_http_client=bili_client,
                )
            except Exception as exc:
                logger.debug("[%s] Search cover backfill skipped: %s", PLUGIN_NAME, exc)
        return _ok(
            {
                "query": q,
                "items": items,
                "total": len(items),
                "library_total": max(library_total, len(items)),
                "top_k": top_k,
                "fts5_enabled": fts5_enabled,
                "embedding_enabled": use_embedding,
                "cover_backfill_pending": pending_covers,
            }
        )

    async def api_history_pin(self) -> dict[str, Any]:
        self._require_operator()
        ensure = getattr(self.plugin, "_ensure_initialized", None)
        if callable(ensure):
            await ensure()

        body = await self._read_json_body()
        media_key = str(body.get("media_key") or "").strip()
        if not media_key:
            raise ValueError("缺少有效的视频记录标识")
        pinned = bool(body.get("pinned", True))

        store = getattr(self.plugin, "store", None)
        if store is None or not callable(getattr(store, "set_video_pinned", None)):
            return _err("观看记忆存储尚未初始化", code="store_unavailable")

        updated = await store.set_video_pinned(media_key, pinned)
        if updated is None:
            return _err("未找到对应的视频记忆记录", code="video_not_found")

        msg = "已置顶该条视频记忆" if pinned else "已取消该条视频记忆置顶"
        return _ok(
            {
                "media_key": str(updated.get("media_key") or media_key),
                "pinned": bool(updated.get("pinned")),
                "importance": _safe_float(updated.get("importance", 0.0), 0.0, lo=0.0),
                "item": dict(updated),
            },
            message=msg,
        )

    async def api_history_refresh_candidates(self) -> dict[str, Any]:
        self._require_operator()
        ensure = getattr(self.plugin, "_ensure_initialized", None)
        if callable(ensure):
            await ensure()

        cfg = self._build_full_config_view()
        mem_cfg = cfg.get("memory", {})
        default_age = _safe_int(mem_cfg.get("refresh_candidate_min_age_days", 7), 7, lo=0, hi=3650)
        raw_age = self._query_param("min_age_days", "").strip()
        min_age_days = _safe_int(raw_age, default_age, lo=0, hi=3650) if raw_age else default_age
        limit = _safe_int(self._query_param("limit", "20"), 20, lo=1, hi=100)
        platform = self._query_param("platform", "all").strip().lower() or "all"
        plat_filter = platform if platform in ("douyin", "bilibili") else None
        respect_ttl = self._query_param("respect_ttl", "true").strip().lower() not in ("0", "false", "no")
        ttl_hours = _safe_int(mem_cfg.get("digest_refresh_ttl_hours", 168), 168, lo=0, hi=8760)
        ttl_seconds = (ttl_hours * 3600) if respect_ttl else 0

        reactive = getattr(self.plugin, "reactive", None)
        select_fn = (
            getattr(reactive, "select_refresh_candidates", None)
            if reactive is not None and callable(getattr(reactive, "select_refresh_candidates", None))
            else None
        )
        if callable(select_fn):
            items = await select_fn(
                min_age_days=min_age_days,
                ttl_seconds=ttl_seconds,
                platform=plat_filter,
                limit=limit,
            )
        else:
            store = getattr(self.plugin, "store", None)
            if store is None or not callable(getattr(store, "list_refresh_candidates", None)):
                return _ok({"items": [], "count": 0, "min_age_days": min_age_days, "platform": platform})

            items = await store.list_refresh_candidates(
                min_age_days=min_age_days,
                ttl_seconds=ttl_seconds,
                platform=plat_filter,
                limit=limit,
            )
        return _ok(
            {
                "items": items,
                "count": len(items),
                "min_age_days": min_age_days,
                "platform": platform,
            }
        )

    async def api_history_refresh(self) -> dict[str, Any]:
        self._require_operator()
        ensure = getattr(self.plugin, "_ensure_initialized", None)
        if callable(ensure):
            await ensure()

        body = await self._read_json_body()
        media_key = str(body.get("media_key") or "").strip()
        if not media_key:
            raise ValueError("缺少要刷新重算的视频标识")
        reason = str(body.get("reason") or "manual").strip() or "manual"
        force = bool(body.get("force", False))

        reactive = getattr(self.plugin, "reactive", None)
        refresh_fn = (
            getattr(reactive, "refresh_digest", None)
            if reactive is not None and callable(getattr(reactive, "refresh_digest", None))
            else getattr(self.plugin, "refresh_digest", None)
        )
        if not callable(refresh_fn):
            return _err("当前运行环境暂未启用历史记忆刷新服务", code="refresh_unavailable")

        res = await refresh_fn(media_key, reason=reason, force=force)
        payload = dict(res) if isinstance(res, Mapping) else {"ok": bool(res), "media_key": media_key}
        if payload.get("ok") is False:
            err_msg = str(
                payload.get("message")
                or payload.get("error")
                or payload.get("reason")
                or "重新观看失败，已完整保留原有记忆摘要"
            )
            return _err(err_msg, code="refresh_failed", data=payload)

        msg = (
            "该条记录尚在刷新冷却期内，本次已跳过"
            if payload.get("skipped")
            else "已重新分析并升级该条视频记忆"
        )
        return _ok(payload, message=msg)

    async def api_history_retry(self) -> dict[str, Any]:
        """One-click retry a failed or watched video record, returning elapsed time & updated card."""
        self._require_operator()
        ensure = getattr(self.plugin, "_ensure_initialized", None)
        if callable(ensure):
            await ensure()

        body = await self._read_json_body()
        media_key = str(body.get("media_key") or "").strip()
        if not media_key:
            raise ValueError("缺少要重试的视频标识 media_key")
        depth_raw = str(body.get("depth") or "").strip().lower()
        depth_arg = depth_raw if depth_raw in ("lean", "standard", "deep") else None

        store = getattr(self.plugin, "store", None)
        reactive = getattr(self.plugin, "reactive", None)
        if store is None or not callable(getattr(store, "get_video", None)):
            return _err("存储服务尚未初始化", code="store_unavailable")

        row = await store.get_video(media_key)
        if not isinstance(row, Mapping):
            return _err("未找到对应的历史视频记录", code="video_not_found")

        started = time.perf_counter()
        row_state = str(row.get("state") or "").strip().lower()
        reset_fn = getattr(store, "reset_video_for_retry", None)
        if callable(reset_fn) and row_state == "failed":
            try:
                await reset_fn(media_key)
            except Exception:
                pass

        # Failed / discovered rows run full watch_ref(force_refresh=True); already-watched rows use refresh_digest(force=True)
        share_url = str(row.get("share_url") or "").strip()
        media_id = str(row.get("media_id") or "").strip()
        platform = "bilibili" if str(row.get("platform") or "").strip().lower() == "bilibili" else "douyin"
        target_ref = share_url or media_id

        try:
            if row_state in ("watched", "shared") and reactive is not None and callable(getattr(reactive, "refresh_digest", None)):
                res = await reactive.refresh_digest(
                    media_key,
                    reason="webui_retry",
                    force=True,
                    depth=depth_arg,
                )
                elapsed_s = round(max(0.01, time.perf_counter() - started), 2)
                if not isinstance(res, Mapping) or res.get("ok") is False:
                    err_msg = str((res or {}).get("error") or (res or {}).get("reason") or "重试失败")
                    return _err(err_msg, code="retry_failed", data={"media_key": media_key, "elapsed_s": elapsed_s})
            elif reactive is not None and callable(getattr(reactive, "watch_ref", None)) and target_ref:
                watch_res = await reactive.watch_ref(
                    target_ref,
                    depth=depth_arg,
                    force_refresh=True,
                    source_channel=str(row.get("source_channel") or "webui_retry"),
                    collect_thumbs=False,
                )
                elapsed_s = round(max(0.01, time.perf_counter() - started), 2)
                digest = getattr(watch_res, "digest", None)
                if digest is None or not getattr(digest, "cacheable", True):
                    return _err(
                        "重试仍未能完成完整画面理解",
                        code="retry_uncacheable",
                        data={"media_key": media_key, "elapsed_s": elapsed_s},
                    )
            else:
                return _err("视频观看服务尚未就绪", code="watch_unavailable")
        except Exception as exc:
            elapsed_s = round(max(0.01, time.perf_counter() - started), 2)
            mark_failed = getattr(store, "mark_failed", None)
            if callable(mark_failed) and row_state == "failed":
                try:
                    await mark_failed(media_key, platform=platform, error=str(exc))
                except Exception:
                    pass
            return _err(
                f"重试观看失败：{exc}",
                code="retry_failed",
                data={"media_key": media_key, "elapsed_s": elapsed_s},
            )

        updated_item: dict[str, Any] | None = None
        if callable(getattr(store, "list_history", None)):
            try:
                hist = await store.list_history(platform=platform, limit=200)
                for h in hist:
                    if str(h.get("media_key") or "") == media_key:
                        updated_item = h
                        break
            except Exception:
                updated_item = None

        return _ok(
            {
                "media_key": media_key,
                "elapsed_s": elapsed_s,
                "item": updated_item,
            },
            message=f"重试成功（用时 {elapsed_s:.1f}s）",
        )

    async def api_history_rejected(self) -> dict[str, Any]:
        self._require_operator()
        ensure = getattr(self.plugin, "_ensure_initialized", None)
        if callable(ensure):
            await ensure()

        limit = _safe_int(self._query_param("limit", "30"), 30, lo=1, hi=100)
        store = getattr(self.plugin, "store", None)
        rejected_videos: list[dict[str, Any]] = []
        gate_audit: list[dict[str, Any]] = []
        collisions: list[dict[str, Any]] = []
        collision_sql = ""

        try:
            from ..store import CONTENT_HASH_COLLISION_SQL

            collision_sql = str(CONTENT_HASH_COLLISION_SQL).strip()
        except Exception:
            collision_sql = ""

        if store is not None:
            if callable(getattr(store, "list_rejected_videos", None)):
                rejected_videos = list(await store.list_rejected_videos(limit=limit))
            if callable(getattr(store, "list_gate_audit", None)):
                gate_audit = list(await store.list_gate_audit(limit=limit))
            if callable(getattr(store, "find_content_hash_collisions", None)):
                try:
                    collisions = list(await store.find_content_hash_collisions(limit=limit))
                except Exception:
                    collisions = []

        return _ok(
            {
                "rejected_videos": rejected_videos,
                "gate_audit": gate_audit,
                "content_hash_collisions": collisions,
                "collision_sql": collision_sql,
            }
        )

    async def api_history_restore(self) -> dict[str, Any]:
        self._require_operator()
        ensure = getattr(self.plugin, "_ensure_initialized", None)
        if callable(ensure):
            await ensure()

        body = await self._read_json_body()
        media_key = str(body.get("media_key") or "").strip()
        if not media_key:
            raise ValueError("缺少需要恢复的视频标识")

        store = getattr(self.plugin, "store", None)
        if store is None or not callable(getattr(store, "restore_rejected_video", None)):
            return _err("观看记忆存储尚未初始化", code="store_unavailable")

        restored = await store.restore_rejected_video(media_key)
        if restored is None:
            return _err("未找到对应的被拦截视频记录", code="rejected_not_found")

        return _ok(
            {
                "restored": True,
                "media_key": str(restored.get("media_key") or media_key),
                "state": str(restored.get("state") or "watched"),
                "item": dict(restored),
            },
            message="已恢复该条视频记忆并重新加入检索索引",
        )

    async def api_history_archive(self) -> dict[str, Any]:
        self._require_operator()
        ensure = getattr(self.plugin, "_ensure_initialized", None)
        if callable(ensure):
            await ensure()

        body = await self._read_json_body()
        cfg = self._build_full_config_view()
        mem_cfg = cfg.get("memory", {})
        dry_run = bool(body.get("dry_run", True))
        max_age_days = _safe_int(
            body.get("max_age_days") if body.get("max_age_days") is not None else mem_cfg.get("archive_after_days", 180),
            180,
            lo=1,
            hi=3650,
        )
        max_importance = _safe_float(
            body.get("max_importance") if body.get("max_importance") is not None else mem_cfg.get("archive_max_importance", 0.6),
            0.6,
            lo=0.0,
            hi=2.0,
        )
        limit = _safe_int(body.get("limit", 500), 500, lo=1, hi=2000)

        store = getattr(self.plugin, "store", None)
        if store is None or not callable(getattr(store, "archive_old_videos", None)):
            return _err("观看记忆存储尚未初始化", code="store_unavailable")

        res = await store.archive_old_videos(
            max_age_days=max_age_days,
            max_importance=max_importance,
            dry_run=dry_run,
            limit=limit,
        )
        payload = dict(res) if isinstance(res, Mapping) else {}
        payload.setdefault("dry_run", dry_run)
        payload["max_age_days"] = max_age_days
        payload["max_importance"] = max_importance
        cand_cnt = _safe_int(payload.get("candidate_count", 0), 0, lo=0)
        arch_cnt = _safe_int(payload.get("archived_count", 0), 0, lo=0)
        msg = (
            f"归档预览完成：当前共有 {cand_cnt} 条冷记录符合条件（未移动数据）"
            if dry_run
            else f"冷数据归档完成：已归档 {arch_cnt} 条陈旧记录"
        )
        return _ok(payload, message=msg)

    async def api_topics(self) -> dict[str, Any]:
        self._require_operator()
        ensure = getattr(self.plugin, "_ensure_initialized", None)
        if callable(ensure):
            await ensure()

        limit = _safe_int(self._query_param("limit", "20"), 20, lo=1, hi=100)
        store = getattr(self.plugin, "store", None)
        if store is None or not callable(getattr(store, "list_topic_digests", None)):
            return _ok({"items": [], "count": 0})

        items = await store.list_topic_digests(limit=limit)
        return _ok({"items": items, "count": len(items)})

    async def api_topics_synthesize(self) -> dict[str, Any]:
        self._require_operator()
        ensure = getattr(self.plugin, "_ensure_initialized", None)
        if callable(ensure):
            await ensure()

        body = await self._read_json_body()
        topic = str(body.get("topic") or "").strip()
        force = bool(body.get("force", False))

        store = getattr(self.plugin, "store", None)
        if store is None:
            return _err("观看记忆存储尚未初始化", code="store_unavailable")

        synth = getattr(self.plugin, "topic_synthesizer", None)
        if synth is None or not callable(getattr(synth, "run_once", None)):
            try:
                from ..companion.topic_digest import TopicDigestConfig, TopicDigestSynthesizer

                cfg = self._build_full_config_view()
                synth = TopicDigestSynthesizer(
                    store,
                    getattr(self.plugin, "context", None),
                    TopicDigestConfig.from_plugin_config(cfg),
                )
            except Exception as exc:
                return _err(f"主题归纳模块尚未就绪：{exc}", code="topic_synthesizer_unavailable")

        res = await synth.run_once(topic=topic, force=force)
        payload = dict(res) if isinstance(res, Mapping) else {"ok": bool(res)}
        st_code = str(payload.get("status") or "")
        syn_cnt = len(payload.get("synthesized") or ())
        if st_code == "disabled":
            msg = "主题知识汇总开关当前未开启（可先开启开关或点击强制立即归纳）"
        elif st_code == "insufficient_videos":
            msg = "该主题下可归纳的视频不足 2 条，先多看几条再来归纳吧"
        elif st_code == "no_eligible_topics" or st_code == "no_digests":
            msg = "当前还没有达到归纳条件的同主题多视频记录"
        elif syn_cnt > 0:
            msg = f"已完成 {syn_cnt} 个主题的跨视频知识汇总"
        elif st_code == "unchanged":
            msg = "现有主题汇总已是最新，暂无新增视频需要重算"
        else:
            msg = "主题知识汇总已执行完毕"
        return _ok(payload, message=msg)

    # ------------------------------------------------------------------
    # 20, 21, 22. GET /watchlist, POST /watchlist/add, POST /watchlist/delete
    # ------------------------------------------------------------------

    async def api_watchlist(self) -> dict[str, Any]:
        self._require_operator()
        ensure = getattr(self.plugin, "_ensure_initialized", None)
        if callable(ensure):
            await ensure()

        state_raw = self._query_param("state", "pending").strip().lower() or "pending"
        if state_raw not in ("pending", "done", "skipped", "expired", "all"):
            state_raw = "pending"
        try:
            limit = max(1, min(100, int(self._query_param("limit", "50") or "50")))
        except ValueError:
            limit = 50

        store = getattr(self.plugin, "store", None)
        if store is None or not callable(getattr(store, "list_watchlist", None)):
            return _ok({"items": [], "pending_count": 0, "state": state_raw})

        expire_fn = getattr(store, "expire_stale_watchlist", None)
        if callable(expire_fn):
            try:
                await expire_fn()
            except Exception:
                pass

        include_expired = state_raw in ("all", "expired")
        pro_cfg = self._build_full_config_view().get("proactive", {})
        soft_demote = bool(pro_cfg.get("watchlist_soft_demote_expired", False))
        try:
            raw_items = await store.list_watchlist(
                state=state_raw,
                include_expired=include_expired,
                include_demoted_expired=bool(soft_demote and state_raw == "pending"),
                limit=limit,
            )
        except TypeError:
            raw_items = await store.list_watchlist(
                state=state_raw,
                include_expired=include_expired,
                limit=limit,
            )
        items = [
            item.to_dict() if callable(getattr(item, "to_dict", None)) else dict(item)
            for item in raw_items
        ]
        if state_raw == "pending" and not soft_demote:
            pending_count = len(items)
        else:
            pending_items = await store.list_watchlist(state="pending", limit=50)
            pending_count = len(pending_items)

        return _ok({"items": items, "pending_count": pending_count, "state": state_raw})

    async def api_watchlist_add(self) -> dict[str, Any]:
        self._require_operator()
        ensure = getattr(self.plugin, "_ensure_initialized", None)
        if callable(ensure):
            await ensure()

        body = await self._read_json_body()
        target = str(body.get("target") or body.get("target_ref") or "").strip()
        if not target:
            raise ValueError("请先输入视频链接、BV 号、UP 主或想看的主题")
        note = str(body.get("note") or "").strip()
        title_hint = str(body.get("title_hint") or "").strip()
        platform = str(body.get("platform") or "").strip().lower()
        recommender = str(body.get("recommender") or "面板添加").strip()

        pro_cfg = self._build_full_config_view().get("proactive", {})
        raw_ttl_hours = (
            body.get("ttl_hours")
            if body.get("ttl_hours") is not None
            else pro_cfg.get("watchlist_ttl_hours", 72)
        )
        ttl_hours = _safe_int(raw_ttl_hours, 72, lo=0, hi=8760)
        ttl_seconds = 0 if ttl_hours <= 0 else ttl_hours * 3600

        store = getattr(self.plugin, "store", None)
        if store is None or not callable(getattr(store, "add_watchlist_item", None)):
            return _err("待看备忘录存储尚未初始化", code="store_unavailable")

        try:
            item = await store.add_watchlist_item(
                target,
                platform=platform,
                title_hint=title_hint,
                note=note,
                recommender=recommender,
                ttl_seconds=ttl_seconds,
            )
        except TypeError:
            item = await store.add_watchlist_item(
                target,
                platform=platform,
                title_hint=title_hint,
                note=note,
                recommender=recommender,
            )
        item_dict = item.to_dict() if callable(getattr(item, "to_dict", None)) else dict(item)
        return _ok({"added": True, "item": item_dict}, message="已加入待看备忘录")

    async def api_watchlist_delete(self) -> dict[str, Any]:
        self._require_operator()
        ensure = getattr(self.plugin, "_ensure_initialized", None)
        if callable(ensure):
            await ensure()

        body = await self._read_json_body()
        raw_id = body.get("id")
        try:
            item_id = int(raw_id)
        except (TypeError, ValueError):
            raise ValueError("缺少有效的待看条目编号")
        if item_id <= 0:
            raise ValueError("待看条目编号必须为正整数")

        store = getattr(self.plugin, "store", None)
        if store is None or not callable(getattr(store, "delete_watchlist_item", None)):
            return _err("待看备忘录存储尚未初始化", code="store_unavailable")

        deleted = bool(await store.delete_watchlist_item(item_id))
        return _ok(
            {"deleted": deleted, "id": item_id},
            message="已从待看备忘录移除" if deleted else "该待看条目不存在或已删除",
        )

    # ------------------------------------------------------------------
    # 23. GET /taste
    # ------------------------------------------------------------------

    async def api_taste(self) -> dict[str, Any]:
        self._require_operator()
        ensure = getattr(self.plugin, "_ensure_initialized", None)
        if callable(ensure):
            await ensure()

        try:
            days = max(1, min(90, int(self._query_param("days", "7") or "7")))
        except ValueError:
            days = 7

        active_persona_taste: dict[str, str] = {"persona_name": "", "profile_text": "", "source": ""}
        bridge = getattr(self.plugin, "bridge", None)
        if bridge is not None:
            build_async = getattr(bridge, "build_persona_taste_profile_async", None)
            build_sync = getattr(bridge, "build_persona_taste_profile", None)
            try:
                raw_pt: Any = None
                if callable(build_async):
                    raw_pt = await build_async()
                elif callable(build_sync):
                    raw_pt = build_sync()
                if isinstance(raw_pt, Mapping):
                    active_persona_taste = {
                        "persona_name": str(raw_pt.get("persona_name") or ""),
                        "profile_text": str(raw_pt.get("profile_text") or ""),
                        "source": str(raw_pt.get("source") or ""),
                    }
            except Exception as exc:
                logger.debug("Reading active_persona_taste skipped: %s", exc)

        store = getattr(self.plugin, "store", None)
        if store is None or not callable(getattr(store, "get_recent_taste_summary", None)):
            return _ok(
                {
                    "days": days,
                    "total_count": 0,
                    "scored_count": 0,
                    "avg_score": None,
                    "zones": [],
                    "liked": [],
                    "disliked": [],
                    "affinity_counts": {"love": 0, "like": 0, "neutral": 0, "dislike": 0},
                    "persona_aligned_count": 0,
                    "active_persona_taste": active_persona_taste,
                    "recent_items": [],
                    "recent_watches": [],
                    "recent_reasons": [],
                    "summary_text": "",
                    "skipped_ups": [],
                }
            )

        summary = await store.get_recent_taste_summary(days=days)
        raw_skipped = (
            await store.get_skipped_ups()
            if callable(getattr(store, "get_skipped_ups", None))
            else {}
        )
        clock_fn = getattr(store, "_clock", None)
        now_ts = float(clock_fn()) if callable(clock_fn) else time.time()
        skipped_ups: list[dict[str, Any]] = []
        if isinstance(raw_skipped, Mapping):
            for mid, info in raw_skipped.items():
                if not isinstance(info, Mapping):
                    continue
                skip_until = float(info.get("skip_until", 0.0) or 0.0)
                rem_days = max(0.0, round((skip_until - now_ts) / 86_400.0, 1)) if skip_until > 0 else 0.0
                skipped_ups.append(
                    {
                        "up_mid": str(info.get("up_mid") or mid),
                        "up_name": str(info.get("up_name") or ""),
                        "count": int(info.get("count", 0) or 0),
                        "avg_score": info.get("avg_score"),
                        "last_watched_at": float(info.get("last_watched_at", 0.0) or 0.0),
                        "skip_until": skip_until,
                        "remaining_days": rem_days,
                    }
                )
            skipped_ups.sort(key=lambda x: x["last_watched_at"], reverse=True)

        recent_items: list[dict[str, Any]] = []
        for raw_it in summary.get("recent_items") or ():
            if isinstance(raw_it, Mapping):
                item_copy = dict(raw_it)
                item_copy.setdefault("persona_affinity", "")
                recent_items.append(item_copy)
        raw_aff = summary.get("affinity_counts")
        affinity_counts = {
            "love": _safe_int(raw_aff.get("love", 0), 0, lo=0) if isinstance(raw_aff, Mapping) else 0,
            "like": _safe_int(raw_aff.get("like", 0), 0, lo=0) if isinstance(raw_aff, Mapping) else 0,
            "neutral": _safe_int(raw_aff.get("neutral", 0), 0, lo=0) if isinstance(raw_aff, Mapping) else 0,
            "dislike": _safe_int(raw_aff.get("dislike", 0), 0, lo=0) if isinstance(raw_aff, Mapping) else 0,
        }
        payload = dict(summary)
        payload["affinity_counts"] = affinity_counts
        payload["persona_aligned_count"] = _safe_int(
            summary.get("persona_aligned_count", sum(affinity_counts.values())), 0, lo=0
        )
        payload["active_persona_taste"] = active_persona_taste
        payload["recent_items"] = recent_items
        payload["recent_watches"] = recent_items
        payload["skipped_ups"] = skipped_ups
        return _ok(payload)

    # ------------------------------------------------------------------
    # 23a–23c. GET/POST /taste/profile & POST /taste/profile/draft
    # ------------------------------------------------------------------

    async def _read_active_persona_taste(self) -> dict[str, str]:
        active: dict[str, str] = {"persona_name": "", "profile_text": "", "source": ""}
        bridge = getattr(self.plugin, "bridge", None)
        if bridge is None:
            return active
        build_async = getattr(bridge, "build_persona_taste_profile_async", None)
        build_sync = getattr(bridge, "build_persona_taste_profile", None)
        try:
            raw_pt: Any = None
            if callable(build_async):
                raw_pt = await build_async()
            elif callable(build_sync):
                raw_pt = build_sync()
            if isinstance(raw_pt, Mapping):
                active = {
                    "persona_name": str(raw_pt.get("persona_name") or ""),
                    "profile_text": str(raw_pt.get("profile_text") or ""),
                    "source": str(raw_pt.get("source") or ""),
                }
        except Exception as exc:
            logger.debug("Reading active persona taste failed: %s", exc)
        return active

    async def api_get_interest_profile(self) -> dict[str, Any]:
        self._require_operator()
        ensure = getattr(self.plugin, "_ensure_initialized", None)
        if callable(ensure):
            await ensure()
        from ..companion.interest_profile import InterestProfile

        store = getattr(self.plugin, "store", None)
        raw_profile: Mapping[str, Any] | None = None
        if store is not None and callable(getattr(store, "get_interest_profile", None)):
            try:
                raw_profile = await store.get_interest_profile()
            except Exception:
                raw_profile = None
        profile = InterestProfile.from_dict(raw_profile)
        active_persona = await self._read_active_persona_taste()
        return _ok(
            {
                "profile": profile.to_dict(),
                "prompt_preview": profile.to_prompt_summary(),
                "active_persona_taste": active_persona,
            }
        )

    async def api_save_interest_profile(self) -> dict[str, Any]:
        self._require_operator()
        ensure = getattr(self.plugin, "_ensure_initialized", None)
        if callable(ensure):
            await ensure()
        from ..companion.interest_profile import InterestProfile

        store = getattr(self.plugin, "store", None)
        if store is None or not callable(getattr(store, "save_interest_profile", None)):
            return _err("存储服务尚未初始化", code="store_unavailable")

        body = await self._read_json_body()
        mode = str(body.get("mode") or "replace").strip().lower()
        if mode not in ("replace", "merge"):
            raise ValueError("mode 必须为 replace 或 merge")

        for bucket_key in ("interests", "dislikes", "explore_seeds"):
            if bucket_key in body and body[bucket_key] is not None and not isinstance(body[bucket_key], list):
                raise ValueError(f"{bucket_key} 必须为列表")

        if mode == "merge":
            existing_raw = (
                await store.get_interest_profile()
                if callable(getattr(store, "get_interest_profile", None))
                else {}
            )
            existing = InterestProfile.from_dict(existing_raw if isinstance(existing_raw, Mapping) else None)
            profile = existing.merge_draft_entries(
                interests=body.get("interests") or (),
                dislikes=body.get("dislikes") or (),
                explore_seeds=body.get("explore_seeds") or (),
                persona_name=str(body.get("persona_name") or ""),
            )
        else:
            profile = InterestProfile.from_dict(
                {
                    "interests": body.get("interests") or [],
                    "dislikes": body.get("dislikes") or [],
                    "explore_seeds": body.get("explore_seeds") or [],
                    "persona_name": str(body.get("persona_name") or ""),
                    "updated_at": time.time(),
                }
            )

        saved = await store.save_interest_profile(profile.to_dict())
        return _ok(
            {
                "profile": saved,
                "prompt_preview": profile.to_prompt_summary(),
                "mode": mode,
            },
            message="已追加选中草案到兴趣画像" if mode == "merge" else "已保存人设兴趣画像",
        )

    async def api_draft_interest_profile(self) -> dict[str, Any]:
        self._require_operator()
        ensure = getattr(self.plugin, "_ensure_initialized", None)
        if callable(ensure):
            await ensure()
        from ..companion.interest_profile import draft_interest_profile_from_persona

        body = await self._read_json_body()
        active_persona = await self._read_active_persona_taste()
        persona_text = str(body.get("persona_text") or active_persona.get("profile_text") or "").strip()
        persona_name = str(body.get("persona_name") or active_persona.get("persona_name") or "").strip()
        if not persona_text:
            return _err(
                "未读取到可用的人设文本（请先配置角色人设或手动输入预览文本）",
                code="persona_unavailable",
            )

        cfg = self._build_full_config_view()
        pro_cfg = cfg.get("proactive", {})
        slot = str(body.get("provider_id") or pro_cfg.get("pick_provider_id") or "").strip()
        chat_providers = self._list_chat_providers_raw()
        eff_pid, _pname, _src = await self._resolve_active_chat_provider(
            slot_value=slot,
            providers=chat_providers,
        )
        draft = await draft_interest_profile_from_persona(
            persona_text,
            persona_name=persona_name,
            context=getattr(self.plugin, "context", None),
            provider_id=eff_pid,
        )
        total = len(draft["interests"]) + len(draft["dislikes"]) + len(draft["explore_seeds"])
        if total == 0:
            return _err("未能从当前人设生成候选条目，请稍后重试或手动添加", code="draft_empty", data={"draft": draft})
        return _ok(
            {
                "draft": draft,
                "persona_name": persona_name,
                "count": total,
            },
            message=f"已生成 {total} 条候选兴趣草案，请勾选后追加",
        )

    # ------------------------------------------------------------------
    # 24 & 25. GET /comment-interact/status & POST /comment-interact/run
    # ------------------------------------------------------------------

    async def api_comment_interact_status(self) -> dict[str, Any]:
        self._require_operator()
        ensure = getattr(self.plugin, "_ensure_initialized", None)
        if callable(ensure):
            await ensure()

        try:
            limit = max(1, min(100, int(self._query_param("limit", "25") or "25")))
        except ValueError:
            limit = 25

        cfg = self._build_full_config_view()
        ci_cfg = cfg.get("comment_interact", {})
        store = getattr(self.plugin, "store", None)
        interactor = getattr(self.plugin, "comment_interactor", None)

        ci_status: dict[str, Any] = (
            dict(interactor.status())
            if (interactor is not None and callable(getattr(interactor, "status", None)))
            else {
                "enabled": bool(ci_cfg.get("enabled", False)),
                "running": False,
                "poll_interval_minutes": _safe_int(ci_cfg.get("poll_interval_minutes", 15), 15, lo=1),
                "handle_at": bool(ci_cfg.get("handle_at", True)),
                "handle_reply": bool(ci_cfg.get("handle_reply", True)),
                "reply_scope": str(ci_cfg.get("reply_scope", "all") or "all"),
                "reply_provider_id": str(ci_cfg.get("reply_provider_id", "") or ""),
                "daily_reply_limit": _safe_int(ci_cfg.get("daily_reply_limit", 10), 10, lo=-1),
                "watch_video_before_reply": bool(ci_cfg.get("watch_video_before_reply", True)),
                "record_to_companion": bool(ci_cfg.get("record_to_companion", True)),
            }
        )

        today_replies = 0
        if store is not None and callable(getattr(store, "count_comment_replies_today", None)):
            try:
                today_replies = _safe_int(await store.count_comment_replies_today(), 0, lo=0)
            except Exception:
                today_replies = 0
        ci_status.setdefault("today_replies", today_replies)

        interactions: list[dict[str, Any]] = []
        if store is not None and callable(getattr(store, "list_comment_interactions", None)):
            try:
                raw = await store.list_comment_interactions(limit=limit)
                for x in raw:
                    if isinstance(x, Mapping):
                        row = dict(x)
                        row.setdefault("companion_umo", "")
                        row.setdefault("bound_user_label", "")
                        row.setdefault("provider_used", "")
                        interactions.append(row)
            except Exception:
                interactions = []

        companion_targets = self._list_companion_targets_rich()
        chat_providers = self._list_chat_providers_raw()
        reply_slot = str(ci_cfg.get("reply_provider_id") or "").strip()
        def_pid, def_pname, def_src = await self._resolve_active_chat_provider(
            slot_value=reply_slot,
            providers=chat_providers,
        )
        resolved_default_provider = {
            "provider_id": def_pid,
            "provider_name": def_pname or def_pid,
            "source": def_src,
        }

        target_by_umo = {t["umo"]: t for t in companion_targets if t.get("umo")}
        target_by_id = {t["id"]: t for t in companion_targets if t.get("id")}
        raw_bindings = _parse_whitelist_bindings_list(ci_cfg.get("whitelist_bindings") or [], strict=False)
        bindings: list[dict[str, str]] = []
        for b in raw_bindings:
            matched_t = (
                target_by_umo.get(b["companion_umo"])
                or target_by_id.get(b["companion_user_id"])
                or target_by_id.get(b["companion_umo"])
            )
            eff_umo = b["companion_umo"] or (matched_t["umo"] if matched_t else "")
            resolved_label = (
                b["user_label"]
                or (matched_t.get("call_name") if matched_t else "")
                or (matched_t.get("display_name") if matched_t else "")
                or (matched_t.get("label") if matched_t else "")
                or b["companion_user_id"]
            )
            resolved_role = (matched_t.get("role_name") if matched_t else "") or ""
            b_pid, b_pname, _ = await self._resolve_active_chat_provider(
                umo=eff_umo,
                slot_value=reply_slot,
                providers=chat_providers,
            )
            bindings.append(
                {
                    "bili_mid": b["bili_mid"],
                    "companion_user_id": b["companion_user_id"] or (matched_t["id"] if matched_t else ""),
                    "companion_umo": eff_umo,
                    "user_label": b["user_label"],
                    "bili_name": b["bili_name"],
                    "note": b["note"],
                    "resolved_label": str(resolved_label or ""),
                    "resolved_role": str(resolved_role or ""),
                    "resolved_provider_id": b_pid or def_pid,
                    "resolved_provider_name": b_pname or b_pid or def_pname or def_pid,
                }
            )

        daily_reply_limit = _safe_int(
            ci_status.get("daily_reply_limit", ci_cfg.get("daily_reply_limit", 10)),
            10,
            lo=-1,
        )
        today_replies_eff = _safe_int(ci_status.get("today_replies", today_replies), 0, lo=0)
        reply_quota_remaining = (
            UNLIMITED_CAP
            if is_unlimited_cap(daily_reply_limit)
            else max(0, daily_reply_limit - today_replies_eff)
        )

        web_search_enabled = bool(
            ci_status.get("web_search_enabled", ci_cfg.get("web_search_enabled", False))
        )
        web_search_daily_limit = _safe_int(
            ci_status.get("web_search_daily_limit", ci_cfg.get("web_search_daily_limit", 10)),
            10,
            lo=-1,
        )
        web_search_used_today = _safe_int(ci_status.get("web_search_used_today", 0), 0, lo=0)
        if store is not None and callable(getattr(store, "get_ui_pref", None)):
            try:
                day_str = datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d")
                raw_ws = await store.get_ui_pref(f"comment_web_search:{day_str}", "0")
                web_search_used_today = max(
                    web_search_used_today,
                    _safe_int(raw_ws, 0, lo=0),
                )
            except Exception:
                pass
        ci_status["web_search_enabled"] = web_search_enabled
        ci_status["web_search_used_today"] = web_search_used_today
        ci_status["web_search_daily_limit"] = web_search_daily_limit

        recent_verifications: list[dict[str, Any]] = []
        if store is not None and callable(getattr(store, "list_comment_verifications", None)):
            try:
                recent_verifications = list(await store.list_comment_verifications(limit=20))
            except Exception:
                recent_verifications = []

        douyin_block = await self._build_douyin_comment_status(ci_cfg, limit=min(limit, 20))

        return _ok(
            {
                "status": ci_status,
                "interactions": interactions,
                "recent_verifications": recent_verifications,
                "today_replies": today_replies_eff,
                "daily_reply_limit": daily_reply_limit,
                "reply_quota_remaining": reply_quota_remaining,
                "web_search_enabled": web_search_enabled,
                "web_search_used_today": web_search_used_today,
                "web_search_daily_limit": web_search_daily_limit,
                "bindings": bindings,
                "companion_targets": companion_targets,
                "resolved_default_provider": resolved_default_provider,
                "douyin": douyin_block,
            }
        )

    async def _build_douyin_comment_status(
        self,
        ci_cfg: Mapping[str, Any],
        *,
        limit: int = 20,
    ) -> dict[str, Any]:
        """Build the `douyin` sub-block for `GET /comment-interact/status` (Issue #22)."""
        store = getattr(self.plugin, "store", None)
        dy_interactor = getattr(self.plugin, "douyin_comment_interactor", None)
        live: dict[str, Any] = {}
        status_fn = getattr(dy_interactor, "status", None) if dy_interactor is not None else None
        if callable(status_fn):
            try:
                raw_live = status_fn()
                if inspect.isawaitable(raw_live):
                    raw_live = await raw_live
                if isinstance(raw_live, Mapping):
                    live = dict(raw_live)
            except Exception as exc:
                logger.debug("[%s] douyin_comment_interactor.status failed: %s", PLUGIN_NAME, exc)

        scope_raw = str(ci_cfg.get("douyin_reply_scope", "owner_only") or "owner_only").strip().lower()
        reply_scope = scope_raw if scope_raw in DOUYIN_REPLY_SCOPES else "owner_only"
        daily_limit = _safe_int(ci_cfg.get("douyin_daily_reply_limit", 3), 3, lo=-1, hi=50)
        today_replies = 0
        if store is not None and callable(getattr(store, "count_douyin_comment_replies_today", None)):
            try:
                today_replies = _safe_int(await store.count_douyin_comment_replies_today(), 0, lo=0)
            except Exception:
                today_replies = 0
        recent: list[dict[str, Any]] = []
        if store is not None and callable(getattr(store, "list_douyin_comment_interactions", None)):
            try:
                for row in await store.list_douyin_comment_interactions(limit=max(1, int(limit))):
                    if isinstance(row, Mapping):
                        recent.append(dict(row))
            except Exception:
                recent = []
        quota_remaining = (
            UNLIMITED_CAP
            if is_unlimited_cap(daily_limit)
            else max(0, daily_limit - today_replies)
        )
        return {
            "available": dy_interactor is not None,
            "enabled": bool(ci_cfg.get("douyin_enabled", False) is True),
            "running": bool(live.get("running", False)),
            "reply_scope": reply_scope,
            "owner_id": str(ci_cfg.get("douyin_owner_id", "") or "").strip(),
            "whitelist_count": len([x for x in (ci_cfg.get("douyin_whitelist_ids") or []) if str(x).strip()]),
            "binding_count": len([x for x in (ci_cfg.get("douyin_whitelist_bindings") or []) if str(x).strip()]),
            "poll_interval_minutes": _safe_int(ci_cfg.get("douyin_poll_interval_minutes", 20), 20, lo=10, hi=240),
            "min_reply_interval_s": _safe_int(ci_cfg.get("douyin_min_reply_interval_s", 180), 180, lo=60, hi=1800),
            "daily_reply_limit": daily_limit,
            "today_replies": today_replies,
            "reply_quota_remaining": quota_remaining,
            "last_run_at": live.get("last_run_at"),
            "last_error": str(live.get("last_error", "") or ""),
            "recent_interactions": recent,
        }

    @staticmethod
    def _normalize_comment_run_payload(res: Any) -> dict[str, Any]:
        payload = dict(res) if isinstance(res, Mapping) else {"result": res}
        raw_items = payload.get("items")
        if isinstance(raw_items, list):
            normalized_items: list[Any] = []
            for it in raw_items:
                if isinstance(it, Mapping):
                    copy_it = dict(it)
                    copy_it.setdefault("matched_companion_user", str(copy_it.get("bound_user_label") or ""))
                    copy_it.setdefault("provider_used", "")
                    copy_it.setdefault("provider_source", "")
                    copy_it.setdefault("persona_name", "")
                    normalized_items.append(copy_it)
                else:
                    normalized_items.append(it)
            payload["items"] = normalized_items
        return payload

    async def _run_douyin_comment_once(self, *, respect_role_gate: bool, dry_run: bool) -> dict[str, Any]:
        dy_interactor = getattr(self.plugin, "douyin_comment_interactor", None)
        run_fn = getattr(dy_interactor, "run_once", None) if dy_interactor is not None else None
        if not callable(run_fn):
            raise LookupError("抖音评论区 @ 互动模块尚未初始化")
        try:
            params = inspect.signature(run_fn).parameters
        except (TypeError, ValueError):
            params = {}
        kwargs: dict[str, Any] = {"dry_run": dry_run}
        if "respect_role_gate" in params or any(
            p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
        ):
            kwargs["respect_role_gate"] = respect_role_gate
        res = run_fn(**kwargs)
        if inspect.isawaitable(res):
            res = await res
        return self._normalize_comment_run_payload(res)

    async def _recheck_comment_interaction_visibility(
        self,
        body: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Re-verify one or up to 5 recent Bilibili `comment_interact` replies via `replied_comments`."""
        store = getattr(self.plugin, "store", None)
        get_fn = getattr(store, "get_comment_interaction", None) if store is not None else None
        list_fn = getattr(store, "list_comment_interactions", None) if store is not None else None
        if store is None or not callable(get_fn) or not callable(list_fn):
            return _err("评论互动存储尚未初始化", code="store_unavailable")

        verifier = getattr(self.plugin, "comment_verifier", None)
        if verifier is None or not callable(getattr(verifier, "verify_interaction_now", None)):
            bili_client = getattr(self.plugin, "bili_comment_client", None)
            if bili_client is not None:
                from ..providers.bilibili.comment_verify import CommentVisibilityVerifier

                verifier = CommentVisibilityVerifier(bili_client, store=store)
        if verifier is None or not callable(getattr(verifier, "verify_interaction_now", None)):
            return _err("评论可见性核验模块尚未初始化", code="comment_verifier_unavailable")

        raw_rpid = body.get("rpid")
        has_rpid = raw_rpid is not None and str(raw_rpid).strip() != ""
        targets: list[dict[str, Any]] = []

        if has_rpid:
            if isinstance(raw_rpid, bool):
                return _err("参数 rpid 必须为正整数", code="invalid_argument")
            try:
                rpid_int = int(str(raw_rpid).strip())
            except (TypeError, ValueError):
                return _err("参数 rpid 必须为正整数", code="invalid_argument")
            if rpid_int <= 0:
                return _err("参数 rpid 必须为正整数", code="invalid_argument")
            row = await get_fn(rpid_int, platform="bilibili")
            if row is None:
                return _err("未找到对应的 B 站评论互动记录", code="not_found")
            if int(row.get("oid") or 0) <= 0:
                return _err("该评论互动记录缺少 oid，无法重新核对", code="invalid_record")
            targets = [row]
        else:
            recent = await list_fn(limit=30)
            for r in recent or ():
                if not isinstance(r, Mapping):
                    continue
                if str(r.get("decision") or "").strip().lower() != "reply":
                    continue
                if int(r.get("posted_rpid") or 0) <= 0 or int(r.get("oid") or 0) <= 0:
                    continue
                targets.append(dict(r))
                if len(targets) >= 5:
                    break

        updated_rows: list[dict[str, Any]] = []
        for row in targets:
            src_rpid = int(row.get("rpid") or 0)
            oid = int(row.get("oid") or 0)
            posted_rpid = int(row.get("posted_rpid") or 0)
            reply_type = int(row.get("reply_type") or 1)
            root_rpid = int(row.get("root_rpid") or 0)
            if posted_rpid > 0 and root_rpid <= 0 and posted_rpid != src_rpid:
                root_rpid = src_rpid
            bvid = str(row.get("bvid") or "").strip()
            try:
                verify_kwargs: dict[str, Any] = {
                    "source_rpid": src_rpid,
                    "oid": oid,
                    "posted_rpid": posted_rpid,
                    "reply_type": reply_type,
                    "root_rpid": root_rpid,
                    "bvid": bvid,
                    "platform": "bilibili",
                    "check_anonymous": True,
                    "persist": True,
                }
                if self._callable_accepts_kwarg(
                    verifier.verify_interaction_now, "notify_risk_hub"
                ):
                    verify_kwargs["notify_risk_hub"] = False
                verify_res = await verifier.verify_interaction_now(**verify_kwargs)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("Manual visibility recheck failed for rpid=%s: %s", src_rpid, exc)
                verify_res = None

            fresh = await get_fn(src_rpid, platform="bilibili")
            if isinstance(fresh, Mapping):
                updated_rows.append(dict(fresh))
            else:
                merged = dict(row)
                if isinstance(verify_res, Mapping):
                    merged["visibility_status"] = str(verify_res.get("visibility_status") or "")
                    merged["remote_state"] = verify_res.get("remote_state")
                    merged["visibility_checked_at"] = float(verify_res.get("visibility_checked_at") or 0.0)
                    merged["visibility_detail"] = str(verify_res.get("visibility_detail") or "")
                updated_rows.append(merged)

        payload = {
            "action": "recheck_visibility",
            "checked_count": len(updated_rows),
            "updated": updated_rows,
            "interaction": updated_rows[0] if updated_rows else None,
        }
        if not updated_rows:
            msg = "当前没有可复核的 B 站已回复评论记录"
        elif len(updated_rows) == 1:
            st = str(updated_rows[0].get("visibility_status") or "")
            msg = f"已完成评论可见性重新核对（当前状态：{st or '待确认'}）"
        else:
            msg = f"已完成最近 {len(updated_rows)} 条 B 站回复的可见性批量复核"
        return _ok(payload, message=msg)

    async def api_comment_interact_run(self) -> dict[str, Any]:
        self._require_operator()
        ensure = getattr(self.plugin, "_ensure_initialized", None)
        if callable(ensure):
            await ensure()

        body = await self._read_json_body()
        action = str(body.get("action") or "").strip().lower()
        if action == "recheck_visibility":
            return await self._recheck_comment_interaction_visibility(body)

        respect_role_gate = bool(body.get("respect_role_gate", True))
        dry_run = bool(body.get("dry_run", False))
        platform = str(body.get("platform") or "bilibili").strip().lower()
        if platform not in COMMENT_RUN_PLATFORMS:
            return _err(
                f"platform 仅支持 {', '.join(COMMENT_RUN_PLATFORMS)}",
                code="invalid_argument",
            )

        if platform == "douyin":
            try:
                dy_payload = await self._run_douyin_comment_once(
                    respect_role_gate=respect_role_gate,
                    dry_run=dry_run,
                )
            except LookupError as exc:
                return _err(str(exc), code="douyin_comment_interact_unavailable")
            dy_payload.setdefault("platform", "douyin")
            dy_msg = (
                "已完成一次抖音评论区巡检演练（未真实发送评论）"
                if dry_run
                else "已完成一次抖音评论区 @ 互动巡检"
            )
            return _ok(dy_payload, message=dy_msg)

        interactor = getattr(self.plugin, "comment_interactor", None)
        if interactor is None or not callable(getattr(interactor, "run_once", None)):
            return _err("B 站评论区 @ 互动模块尚未初始化", code="comment_interact_unavailable")

        res = await interactor.run_once(
            respect_role_gate=respect_role_gate,
            dry_run=dry_run,
        )
        payload = self._normalize_comment_run_payload(res)
        if platform == "all":
            try:
                payload["douyin"] = await self._run_douyin_comment_once(
                    respect_role_gate=respect_role_gate,
                    dry_run=dry_run,
                )
            except LookupError as exc:
                payload["douyin"] = {"status": "unavailable", "reason": str(exc)}
            except Exception as exc:
                payload["douyin"] = {"status": "error", "reason": f"{type(exc).__name__}: {exc}"}
        msg = "已完成一次评论区巡检演练（未真实发送评论）" if dry_run else "已完成一次 B 站评论区 @ 互动巡检"
        return _ok(payload, message=msg)

    # ------------------------------------------------------------------
    # 43. GET /token-usage
    # ------------------------------------------------------------------

    async def _handle_token_usage(self) -> dict[str, Any]:
        """Return structured token consumption analytics, trends, breakdowns, and recent history."""
        self._require_operator()
        ensure = getattr(self.plugin, "_ensure_initialized", None)
        if callable(ensure):
            await ensure()

        period = self._query_param("period", "7d").strip().lower() or "7d"
        if period not in ("today", "7d", "30d", "all", "date"):
            period = "7d"
        date = self._query_param("date", "").strip()
        hour = self._query_param("hour", "").strip()
        scene = self._query_param("scene", "").strip()
        model = self._query_param("model", "").strip()
        status = self._query_param("status", "all").strip().lower() or "all"
        if status not in ("all", "ok", "error", "unconfirmed", "low_cache"):
            status = "all"
        q = self._query_param("q", "").strip()
        limit = _safe_int(self._query_param("limit", "80"), 80, lo=10, hi=200)

        wc = getattr(self.plugin, "watch_config", None)
        soft_cap = getattr(wc, "daily_token_soft_cap", 120_000) if wc is not None else 120_000
        hard_cap = getattr(wc, "daily_token_hard_cap", 250_000) if wc is not None else 250_000
        try:
            soft_cap = int(soft_cap)
        except (TypeError, ValueError):
            soft_cap = 120_000
        try:
            hard_cap = int(hard_cap)
        except (TypeError, ValueError):
            hard_cap = 250_000
        budget = {"soft_cap": soft_cap, "hard_cap": hard_cap}

        store = getattr(self.plugin, "store", None)
        query_fn = getattr(store, "query_token_usage", None) if store is not None else None
        if not callable(query_fn):
            now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
            return _ok(
                {
                    "ok": True,
                    "generated_at": now_iso,
                    "period": period,
                    "selected_date": date,
                    "selected_hour": hour,
                    "timezone": "Asia/Shanghai",
                    "budget": {"today_tokens": 0, "soft_cap": soft_cap, "hard_cap": hard_cap},
                    "summary": {
                        "total_tokens": 0,
                        "input_tokens": 0,
                        "uncached_input_tokens": 0,
                        "cached_input_tokens": 0,
                        "cache_write_tokens": 0,
                        "output_tokens": 0,
                        "reasoning_tokens": 0,
                        "total_calls": 0,
                        "ok_calls": 0,
                        "error_calls": 0,
                        "reported_calls": 0,
                        "unconfirmed_calls": 0,
                        "non_token_calls": 0,
                        "avg_tokens_per_call": 0.0,
                        "avg_latency_ms": 0,
                        "cache_reported_calls": 0,
                        "cache_input_tokens": 0,
                        "cache_hit_rate": None,
                        "confirmed_rate": None,
                    },
                    "comparison": {
                        "label": "",
                        "prev_total_tokens": 0,
                        "delta_tokens": 0,
                        "delta_pct": None,
                        "prev_total_calls": 0,
                        "delta_calls": 0,
                    },
                    "daily": [],
                    "hourly": [],
                    "by_scene": [],
                    "by_model": [],
                    "recent": [],
                    "filters": {"scenes": [], "models": []},
                }
            )

        payload = await query_fn(
            period=period,
            date=date,
            hour=hour,
            scene=scene,
            model=model,
            status=status,
            q=q,
            limit=limit,
            budget=budget,
        )

        usage_recorder = getattr(self.plugin, "usage_recorder", None)
        refresh_fn = getattr(usage_recorder, "refresh_companion_summary", None)
        if callable(refresh_fn):
            try:
                await refresh_fn()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("refresh_companion_summary inside /token-usage skipped: %s", exc)

        return _ok(payload)

    api_token_usage = _handle_token_usage
