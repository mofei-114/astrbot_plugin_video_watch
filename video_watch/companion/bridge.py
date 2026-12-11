"""Zero-invasion bridge to astrbot_plugin_private_companion (+ QQ media & standalone fallback).

Supports multi-platform routing across QQ (`aiocqhttp`), Douyin (`douyin`), and
Bilibili (`bilibili`) paired targets, while preserving exact `companion_v2` digest/
encode and RunResult contracts.
"""

from __future__ import annotations

import asyncio
from contextlib import nullcontext
import hashlib
import importlib
import inspect
import json
import re
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4
from zoneinfo import ZoneInfo

from astrbot.api import logger

from ..models import UNLIMITED_CAP, is_unlimited_cap, parse_cap_int
from .role_gate import RoleContextSnapshot

PRIVATE_COMPANION_STAR_NAME = "astrbot_plugin_private_companion"
PRIVATE_COMPANION_MAIN_MODULE = "data.plugins.astrbot_plugin_private_companion.main"
READONLY_CONTEXT_API_VERSION = "companion.readonly-context.v1"
ROLE_CONTEXT_SNAPSHOT_SCHEMA = "companion.role-context-snapshot.v1"
PROACTIVE_CONTACT_STATUS_SCHEMA = "companion.proactive-contact-status.v1"
CHAT_MODEL_SENTINEL = "__chat__"

_PII_DIGIT_RE = re.compile(r"(?<!\d)\d{6,}(?!\d)")
_PII_UMO_RE = re.compile(
    r"[A-Za-z0-9_-]+:(?:FriendMessage|GroupMessage):[A-Za-z0-9_.:-]+",
    re.IGNORECASE,
)

# Verified PURPOSES from private_companion companion_v2/proactive/configuration.py
VALID_COMPANION_PURPOSES: frozenset[str] = frozenset(
    {
        "affection",
        "care",
        "play",
        "repair",
        "chat",
        "greeting",
        "life",
        "creation",
        "news",
        "followup",
        "invitation",
        "reminder",
        "environment",
        "meal",
        "screen",
    }
)

# Built-in owners protected by OwnerGuard or special `_receipt` logic in private_companion.
RESERVED_COMPANION_OWNERS: frozenset[str] = frozenset(
    {
        "proactive.news",
        "proactive.activity",
        "proactive.growth",
        "proactive.journal",
        "proactive.calendar",
        "proactive.reminiscence",
        "proactive.weather",
        "proactive.weather_change",
        "proactive.official_alert",
        "proactive.balance",
        "web.read",
        "reality.location",
        "agenda",
        "memory",
    }
)

QQ_PLATFORM_NAMES: frozenset[str] = frozenset(
    {"aiocqhttp", "qq_official", "qq_official_webhook", "qq"}
)
DOUYIN_PLATFORM_NAMES: frozenset[str] = frozenset({"douyin", "douyin_dm"})
BILIBILI_PLATFORM_NAMES: frozenset[str] = frozenset({"bilibili", "bilibili_dm", "bili"})

MAX_THOUGHT_SUMMARY_CHARS = 4000
MAX_ROLE_INSTRUCTION_CHARS = 65536
SOURCE_TTL_MINUTES = 10


def redact_identifier(raw: str | None) -> str:
    """Mask sensitive user IDs or UMO session tails for safe logs and status reports."""
    text = str(raw or "").strip()
    if not text:
        return ""
    if ":" in text:
        prefix, tail = text.rsplit(":", 1)
        return f"{prefix}:{redact_identifier(tail)}"
    if len(text) <= 4:
        return "***"
    return f"{text[:2]}***{text[-2:]}"


def _ensure_utc(dt: datetime | None) -> datetime:
    if dt is None:
        return datetime.now(timezone.utc)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _companion_encode(payload: Any) -> str:
    """Fallback encoder identical to companion_v2.execution.models.encode."""
    return json.dumps(
        payload,
        sort_keys=True,
        ensure_ascii=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _companion_digest(value: Any) -> str:
    """Fallback digest identical to companion_v2.execution.models.digest (JSON-wrapped)."""
    return hashlib.sha256(_companion_encode(value).encode("utf-8")).hexdigest()


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _normalize_platform_filter(platform_filter: str | None) -> str | None:
    if not platform_filter:
        return None
    cleaned = str(platform_filter).strip().lower()
    if not cleaned or cleaned == "all":
        return None
    if cleaned in QQ_PLATFORM_NAMES:
        return "aiocqhttp"
    if cleaned in DOUYIN_PLATFORM_NAMES:
        return "douyin"
    if cleaned in BILIBILI_PLATFORM_NAMES:
        return "bilibili"
    return cleaned


DEFAULT_MIN_PROMOTE_SCORE = 6.5


def should_promote_to_companion_life(
    digest: Any,
    *,
    shared: bool = False,
    min_score: float = DEFAULT_MIN_PROMOTE_SCORE,
    soft_score_gate: bool = False,
    hysteresis_ratio: float = 0.2,
) -> tuple[bool, str]:
    """Promotion Gate deciding whether a watched video qualifies for W2/W3 companion write-back.

    Deterministic failures (`is_pure_ad`, `not cacheable`, `confidence=='low'`) are ALWAYS hard-rejected.
    - When `soft_score_gate=False` (default): unshared videos with `self_score < min_score` are rejected.
    - When `soft_score_gate=True`: scores `< max(1.0, min_score * hysteresis_ratio)` are hard-rejected,
      while intermediate scores below `min_score` are soft-promoted with reduced W2 importance.
    """
    if digest is None:
        return False, "missing_digest"
    if bool(getattr(digest, "is_pure_ad", False)):
        return False, "pure_ad"
    if not bool(getattr(digest, "cacheable", True)):
        return False, "not_cacheable"
    confidence = str(getattr(digest, "confidence", "") or "").strip().lower()
    if confidence == "low":
        return False, "low_confidence"
    raw_score = getattr(digest, "self_score", None)
    if not shared and raw_score is not None and not isinstance(raw_score, bool):
        try:
            score_val = float(raw_score)
            threshold = float(min_score)
            if score_val == score_val and score_val < threshold:
                if not soft_score_gate:
                    return False, f"score_below_threshold({score_val:.1f}<{threshold:.1f})"
                ratio = max(0.0, min(1.0, float(hysteresis_ratio)))
                hard_floor = max(1.0, threshold * ratio)
                if score_val < hard_floor:
                    return False, f"score_below_hard_floor({score_val:.1f}<{hard_floor:.1f})"
                return True, f"soft_promoted_below_threshold({score_val:.1f}<{threshold:.1f})"
        except (TypeError, ValueError):
            pass
    return True, "ok"


def _digest_platform(digest: Any) -> str:
    raw = str(getattr(digest, "platform", "") or "douyin").strip().lower()
    return "bilibili" if raw in BILIBILI_PLATFORM_NAMES else "douyin"


# ---------------------------------------------------------------------------
# Issue #23: third-party watch-record boundary (W2 / W3 never carry plot summaries)
# ---------------------------------------------------------------------------

WATCH_BOUNDARY_MARKER_W3 = "[第三方视频观看记录，非亲身经历]"
WATCH_BOUNDARY_MARKER_W2 = "[第三方视频观看记录，非角色亲身经历]"
WATCH_EXPERIENCE_BOUNDARY = "third_party_video_not_self_experience"
OWNER_RECOMMENDED_SOURCES: frozenset[str] = frozenset({"watchlist", "comment_context:owner"})
MAX_W3_CHECKPOINT_CHARS = 400


def is_owner_recommended_source(source_tag: str | None) -> bool:
    """Whether a watch source tag denotes an owner (主人) recommended video (Issue #21)."""
    return str(source_tag or "").strip().lower() in OWNER_RECOMMENDED_SOURCES


def watch_source_label(source_tag: str | None, *, owner_recommended: bool = False) -> str:
    """Human-readable Chinese source label for a watch record (no IDs, no plot details)."""
    tag = str(source_tag or "").strip().lower()
    if tag == "watchlist":
        return "主人推荐（待看清单）"
    if tag.startswith("comment_context"):
        if tag == "comment_context:owner" or owner_recommended:
            return "主人推荐（评论区@）"
        return "评论区@互动"
    if owner_recommended:
        return "主人推荐"
    if tag == "reactive":
        return "对方分享的视频"
    if tag == "bili_fav":
        return "收藏夹"
    return "自己刷到"


def build_watch_w3_checkpoint(
    *,
    platform_cn: str,
    headline: str,
    author: str = "",
    source_label: str = "",
    tags: list[str] | tuple[str, ...] = (),
    canonical_url: str = "",
    max_chars: int = MAX_W3_CHECKPOINT_CHARS,
) -> str:
    """Build the W3 RoleActivity checkpoint with ONLY objective metadata (Issue #23).

    Never includes the video's plot summary / storyline / taste narrative.
    """
    parts: list[str] = [f"平台：{platform_cn}", f"标题：《{headline}》"]
    if author:
        parts.append(f"作者：{author}")
    if source_label:
        parts.append(f"来源：{source_label}")
    clean_tags = [str(t).strip() for t in tags if str(t or "").strip()][:5]
    if clean_tags:
        parts.append("标签：" + "、".join(clean_tags))
    if canonical_url:
        parts.append(f"链接：{canonical_url}")
    text = f"{WATCH_BOUNDARY_MARKER_W3} " + "；".join(parts)
    return text[: max(60, int(max_chars))]


def build_watch_w2_content(
    *,
    description: str,
    platform_cn: str,
    headline: str,
    author: str = "",
    source_label: str = "",
    taste_reason: str = "",
    max_chars: int = 1000,
) -> str:
    """Build W2 memory content prefixed by an explicit third-party boundary (Issue #23).

    Carries only platform / title / author / source plus an optional short viewer-side
    impression; NEVER the third-party plot summary.
    """
    detail: list[str] = [f"平台：{platform_cn}", f"标题：《{headline}》"]
    if author:
        detail.append(f"作者：{author}")
    if source_label:
        detail.append(f"来源：{source_label}")
    if taste_reason:
        detail.append(f"观感：{taste_reason[:80]}")
    text = f"{WATCH_BOUNDARY_MARKER_W2} {description}。" + "；".join(detail)
    return text[: max(80, int(max_chars))]


def _digest_media_id(digest: Any) -> str:
    return str(getattr(digest, "media_id", "") or getattr(digest, "aweme_id", "") or "").strip()


def _digest_canonical_url(digest: Any) -> str:
    explicit = str(getattr(digest, "share_url", "") or "").strip()
    if explicit:
        return explicit
    platform = _digest_platform(digest)
    media_id = _digest_media_id(digest)
    media_type = str(getattr(digest, "media_type", "video") or "video")
    if platform == "bilibili":
        if media_type == "note" or media_id.isdigit():
            return f"https://www.bilibili.com/opus/{media_id}" if media_type == "note" else f"https://www.bilibili.com/video/av{media_id}"
        return f"https://www.bilibili.com/video/{media_id}"
    return f"https://www.douyin.com/{'note' if media_type == 'note' else 'video'}/{media_id}"


def _platform_cn_name(platform: str) -> str:
    return "B站" if platform == "bilibili" else "抖音"


def _extract_outcome_error(outcome: Any) -> str:
    failure = getattr(outcome, "failure", None)
    if failure is not None:
        code = getattr(failure, "code", None)
        reason = getattr(failure, "reason", None) or getattr(failure, "message", None)
        if code and reason:
            return f"{code}: {reason}"
        if code:
            return str(code)
        if reason:
            return str(reason)
    return str(outcome or "unknown_failure")


def _extract_task_id(outcome: Any) -> str:
    value = getattr(outcome, "value", None)
    task = getattr(value, "task", None) if value is not None else None
    if task is not None:
        tid = getattr(task, "task_id", None)
        if tid:
            return str(tid)
        spec = getattr(task, "spec", None)
        if spec is not None and getattr(spec, "task_id", None):
            return str(spec.task_id)
    if isinstance(value, Mapping) and value.get("task_id"):
        return str(value["task_id"])
    return ""


def _extract_field(obj: Any, *names: str) -> Any:
    """Extract the first non-blank field from a Mapping, sqlite3.Row (.keys()), or object."""
    if obj is None:
        return None
    if isinstance(obj, Mapping):
        for name in names:
            if name in obj:
                val = obj[name]
                if val is not None and (not isinstance(val, str) or val.strip()):
                    return val
        return None
    keys_fn = getattr(obj, "keys", None)
    if callable(keys_fn):
        try:
            keys = set(keys_fn())
        except Exception:
            keys = set()
        for name in names:
            if name in keys:
                try:
                    val = obj[name]
                except Exception:
                    val = None
                if val is not None and (not isinstance(val, str) or val.strip()):
                    return val
    for name in names:
        val = getattr(obj, name, None)
        if val is not None and (not isinstance(val, str) or val.strip()):
            return val
    return None


@dataclass(slots=True)
class CompanionBridgeConfig:
    """Configuration subset governing private_companion integration and standalone fallback."""

    prefer_private_companion: bool = True
    source_owner: str = "video.watch"
    contact_purpose: str = "chat"
    target_user_ids: list[str] = field(default_factory=list)
    standalone_fallback_umos: list[str] = field(default_factory=list)
    vision_provider_id: str = ""
    share_copy_provider_id: str = ""
    min_promote_score: float = DEFAULT_MIN_PROMOTE_SCORE
    promote_score_soft_mode: bool = False

    @classmethod
    def from_plugin_config(cls, config: Mapping[str, Any] | None) -> CompanionBridgeConfig:
        cfg = config if isinstance(config, Mapping) else {}
        comp = cfg.get("companion") if isinstance(cfg.get("companion"), Mapping) else {}
        pro = cfg.get("proactive") if isinstance(cfg.get("proactive"), Mapping) else {}
        und = cfg.get("understanding") if isinstance(cfg.get("understanding"), Mapping) else {}
        rg = cfg.get("role_gate") if isinstance(cfg.get("role_gate"), Mapping) else {}

        owner = str(comp.get("source_owner") or "video.watch").strip()
        if not owner or owner in RESERVED_COMPANION_OWNERS:
            logger.warning(
                "Invalid or reserved companion.source_owner=%r; falling back to 'video.watch'",
                owner,
            )
            owner = "video.watch"

        purpose = str(comp.get("contact_purpose") or "chat").strip().lower()
        if purpose not in VALID_COMPANION_PURPOSES:
            logger.warning(
                "Unsupported companion.contact_purpose=%r; falling back to 'chat'",
                purpose,
            )
            purpose = "chat"

        raw_targets = comp.get("target_user_ids") or []
        target_ids = [
            str(item).strip()
            for item in (raw_targets if isinstance(raw_targets, (list, tuple, set)) else [])
            if str(item).strip()
        ]

        raw_umos = pro.get("standalone_fallback_umos") or []
        fallback_umos = [
            str(item).strip()
            for item in (raw_umos if isinstance(raw_umos, (list, tuple, set)) else [])
            if str(item).strip()
        ]

        prefer_raw = comp.get("prefer_private_companion", True)
        prefer = (
            prefer_raw
            if isinstance(prefer_raw, bool)
            else str(prefer_raw).lower() in ("1", "true", "yes", "on")
        )

        raw_min_score = rg.get("min_promote_score", DEFAULT_MIN_PROMOTE_SCORE)
        min_promote = DEFAULT_MIN_PROMOTE_SCORE
        if raw_min_score is not None and not isinstance(raw_min_score, bool):
            try:
                parsed_score = float(raw_min_score)
                if parsed_score == parsed_score:
                    min_promote = max(1.0, min(10.0, parsed_score))
            except (TypeError, ValueError):
                min_promote = DEFAULT_MIN_PROMOTE_SCORE

        soft_raw = rg.get("promote_score_soft_mode", False)
        soft_mode = (
            soft_raw
            if isinstance(soft_raw, bool)
            else str(soft_raw).strip().lower() in ("1", "true", "yes", "on")
        )

        return cls(
            prefer_private_companion=prefer,
            source_owner=owner,
            contact_purpose=purpose,
            target_user_ids=target_ids,
            standalone_fallback_umos=fallback_umos,
            vision_provider_id=str(und.get("vision_provider_id") or "").strip(),
            share_copy_provider_id=str(pro.get("share_copy_provider_id") or "").strip(),
            min_promote_score=min_promote,
            promote_score_soft_mode=soft_mode,
        )


@dataclass(slots=True)
class ShareTargetOutcome:
    """Outcome of attempting to share a video digest or media to one target."""

    target_redacted: str
    channel: str
    accepted: bool
    skipped: bool = False
    reason: str = ""
    source_id: str = ""
    opportunity_id: str = ""
    task_id: str = ""
    contact_id: str = ""
    target_user_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        # Never expose raw target_user_id in serialized diagnostics/API payloads
        data = asdict(self)
        data.pop("target_user_id", None)
        return data


@dataclass(slots=True)
class DeliveryWaitResult:
    """Result of waiting for private_companion async delivery confirmation."""

    status: Literal["delivered", "skipped", "failed", "timeout", "unavailable"]
    delivered: bool
    contact_id: str = ""
    reason: str = ""
    delivery_state: str = ""
    judge_decision: str = ""
    elapsed_s: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class ShareOutcome:
    """Aggregate result of submitting a proactive share across all resolved targets."""

    accepted: bool
    channel: str = "none"
    reason: str = ""
    delivered_count: int = 0
    skipped_count: int = 0
    failed_count: int = 0
    outcomes: list[ShareTargetOutcome] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "accepted": self.accepted,
            "channel": self.channel,
            "reason": self.reason,
            "delivered_count": self.delivered_count,
            "skipped_count": self.skipped_count,
            "failed_count": self.failed_count,
            "outcomes": [item.to_dict() for item in self.outcomes],
        }


@dataclass(slots=True)
class _CompanionV2Types:
    """Dynamically imported private_companion dataclasses and execution helpers."""

    SourceRef: Any
    VersionRef: Any
    SourceRecord: Any
    GovernanceState: Any
    Opportunity: Any
    EvidenceSnapshot: Any
    Thought: Any
    ThoughtKind: Any
    ContactIntent: Any
    encode: Any = _companion_encode
    digest: Any = _companion_digest


class VideoExtensionAPI:
    """Sync extension API exposed on the plugin instance for companion/monitoring inspection."""

    def __init__(self, plugin_version: str, bridge: CompanionBridge) -> None:
        self.plugin_version = plugin_version
        self._bridge = bridge

    def companion_v2_status(self) -> dict[str, Any]:
        """Return a non-blocking snapshot of plugin & companion bridge state."""
        return {
            "schema": "video.watch.status.v1",
            "plugin": "astrbot_plugin_video_watch",
            "version": self.plugin_version,
            "bridge": self._bridge.status(),
        }


# Backward-compatible alias
DouyinExtensionAPI = VideoExtensionAPI


def build_share_payload_and_summary(
    digest: Any,
    *,
    reason: str = "",
    include_url: bool = True,
    extra_context_note: str = "",
    max_summary_chars: int = MAX_THOUGHT_SUMMARY_CHARS,
) -> tuple[dict[str, Any], str]:
    """Build the structured SourceRecord payload dict and grounded Thought summary text."""
    platform = _digest_platform(digest)
    platform_cn = _platform_cn_name(platform)
    media_id = _digest_media_id(digest)
    media_type = str(getattr(digest, "media_type", "video") or "video")
    if platform == "bilibili":
        kind_label = "B站图文动态" if media_type == "note" else "B站视频"
    else:
        kind_label = "抖音图文" if media_type == "note" else "抖音视频"
    canonical_url = _digest_canonical_url(digest)

    author_name = str(getattr(digest, "author_name", "") or "")
    title_or_desc = str(getattr(digest, "title_or_desc", "") or "")
    summary_body = str(getattr(digest, "summary", "") or "")
    duration_s = float(getattr(digest, "duration_s", 0.0) or 0.0)
    visual_highlights = list(getattr(digest, "visual_highlights", ()) or ())
    spoken_points = list(getattr(digest, "spoken_points", ()) or ())
    mood_and_bgm = str(getattr(digest, "mood_and_bgm", "") or "")
    notable_comments = list(getattr(digest, "notable_comments", ()) or ())
    tags = list(getattr(digest, "tags", ()) or ())
    confidence = str(getattr(digest, "confidence", "") or "")
    mode_used = str(getattr(digest, "mode_used", "") or "")
    analysis_depth = str(getattr(digest, "analysis_depth", "standard") or "standard")

    payload: dict[str, Any] = {
        "event": "video_watch_share_candidate",
        "platform": platform,
        "media_id": media_id,
        "media_key": f"{platform}:{media_id}",
        "aweme_id": media_id if platform == "douyin" else "",
        "media_type": media_type,
        "author": author_name,
        "title_or_desc": title_or_desc,
        "share_url": canonical_url,
        "include_url": bool(include_url),
        "duration_s": round(duration_s, 1),
        "summary": summary_body,
        "visual_highlights": visual_highlights[:6],
        "spoken_points": spoken_points[:6],
        "mood_and_bgm": mood_and_bgm,
        "notable_comments": notable_comments[:5],
        "tags": tags[:8],
        "confidence": confidence,
        "mode_used": mode_used,
        "analysis_depth": analysis_depth,
        "share_reason": reason.strip(),
        "extra_context_note": extra_context_note.strip(),
    }

    lines: list[str] = [
        f"你刚刚在{platform_cn}刷到一条觉得挺有意思的{kind_label}，以下是已经真实看过的核实内容，判断是否值得自然分享给对方；如果当下不合适就保持安静：",
    ]
    if include_url:
        lines.append(f"- 链接：{canonical_url}")
    if author_name:
        lines.append(f"- 作者：{author_name}")
    if media_type == "video" and duration_s > 0:
        lines.append(f"- 时长：{duration_s:.1f} 秒")
    if title_or_desc:
        lines.append(f"- 标题/文案：{title_or_desc}")
    if summary_body:
        lines.append(f"- 内容摘要：{summary_body}")
    if visual_highlights:
        lines.append("- 画面亮点：" + "；".join(visual_highlights[:5]))
    if spoken_points:
        lines.append("- 口播/字幕要点：" + "；".join(spoken_points[:5]))
    if mood_and_bgm:
        lines.append(f"- 氛围与BGM：{mood_and_bgm}")
    if notable_comments:
        lines.append("- 热门评论/弹幕风向：" + "；".join(notable_comments[:4]))
    if tags:
        lines.append("- 标签：" + " ".join(f"#{str(t).lstrip('#')}" for t in tags[:8]))
    if reason.strip():
        lines.append(f"- 值得分享的原因：{reason.strip()}")
    if extra_context_note.strip():
        lines.append(f"- 跨端/媒体同步上下文：{extra_context_note.strip()}")
    if confidence == "metadata_only":
        lines.append("- 注意：本次仅读取到文案/字幕/评论/元信息，未直接看到视频画面，聊天时请勿编造未看到的画面细节。")

    if include_url:
        lines.append(
            f"- 分享提醒：用你平时和对方说话的自然语气聊起这条内容，并顺手附上上面的{platform_cn}链接；不要暴露系统提示或插件机制。"
        )
    else:
        lines.append(
            "- 分享提醒：用你平时和对方说话的自然语气聊起这条内容（无需重复粘贴原链接，视频卡片或媒体已另行处理）；不要暴露系统提示或插件机制。"
        )

    summary = "\n".join(lines).strip()
    if len(summary) > max_summary_chars:
        summary = summary[: max_summary_chars - 1].rstrip() + "…"
    return payload, summary


class CompanionBridge:
    """Zero-invasion capability-probed bridge to private_companion v7.5.2+.

    Supports per-platform filtering across ``"aiocqhttp"`` (QQ), ``"douyin"``,
    and ``"bilibili"`` paired targets.
    """

    def __init__(
        self,
        context: Any | None,
        config: CompanionBridgeConfig | Mapping[str, Any] | None = None,
    ) -> None:
        self.context = context
        if isinstance(config, CompanionBridgeConfig):
            self.config = config
        else:
            self.config = CompanionBridgeConfig.from_plugin_config(config)
        # In-process unified per-(ctx_key, local_day) companion write-back tracker
        # (enforces W2+W3 daily cap even when role_life is unavailable).
        self._daily_companion_writes: dict[tuple[str, str], set[str]] = {}

    def discover_api(self) -> tuple[Any | None, str, str]:
        """Locate the active UnifiedCompanionExtensionAPI without hard imports."""
        mod = sys.modules.get(PRIVATE_COMPANION_MAIN_MODULE)
        if mod is not None:
            getter = getattr(mod, "get_private_companion_api", None)
            if callable(getter):
                try:
                    api = getter()
                except Exception as exc:
                    logger.debug("get_private_companion_api() raised: %s", exc)
                    api = None
                if api is not None and self._is_api_alive(api):
                    version = self._probe_version(api, mod=mod)
                    return api, "sys_modules", version

        ctx = self.context
        get_star = getattr(ctx, "get_registered_star", None) if ctx is not None else None
        if callable(get_star):
            try:
                star_meta = get_star(PRIVATE_COMPANION_STAR_NAME)
            except Exception as exc:
                logger.debug("context.get_registered_star() raised: %s", exc)
                star_meta = None
            if star_meta is not None:
                star_inst = getattr(star_meta, "star_cls", None)
                api = getattr(star_inst, "extension_api", None)
                if api is not None and self._is_api_alive(api):
                    version = self._probe_version(api, star_meta=star_meta)
                    return api, "star_registry", version

        return None, "none", ""

    @staticmethod
    def _is_api_alive(api: Any) -> bool:
        controller = getattr(api, "controller", None)
        if controller is not None and getattr(controller, "_terminated", False):
            return False
        return True

    @staticmethod
    def _probe_version(api: Any, *, mod: Any = None, star_meta: Any = None) -> str:
        for candidate in (
            getattr(api, "version", None),
            getattr(mod, "PLUGIN_VERSION", None) if mod is not None else None,
            getattr(star_meta, "version", None) if star_meta is not None else None,
        ):
            if isinstance(candidate, str) and candidate.strip():
                return candidate.strip()
        return "unknown"

    @staticmethod
    def _v2_module_prefixes(api: Any) -> list[str]:
        prefixes: list[str] = ["companion_v2"]
        api_mod = getattr(type(api), "__module__", "") or ""
        if ".astrbot_host." in api_mod:
            pkg_root = api_mod.split(".astrbot_host.", 1)[0]
            prefixes.append(f"{pkg_root}.companion_v2")
        if PRIVATE_COMPANION_STAR_NAME in sys.modules:
            prefixes.append(f"{PRIVATE_COMPANION_STAR_NAME}.companion_v2")
        prefixes.append(f"data.plugins.{PRIVATE_COMPANION_STAR_NAME}.companion_v2")
        deduped: list[str] = []
        seen: set[str] = set()
        for prefix in prefixes:
            if prefix and prefix not in seen:
                seen.add(prefix)
                deduped.append(prefix)
        return deduped

    @classmethod
    def _import_v2_module(cls, api: Any, suffix: str) -> Any | None:
        clean = str(suffix or "").lstrip(".")
        if not clean:
            return None
        for prefix in cls._v2_module_prefixes(api):
            try:
                return importlib.import_module(f"{prefix}.{clean}")
            except ImportError:
                continue
        return None

    @classmethod
    def _load_v2_types(cls, api: Any) -> _CompanionV2Types | None:
        """Dynamically resolve companion_v2 dataclasses from the live module tree."""
        for prefix in cls._v2_module_prefixes(api):
            try:
                refs_mod = importlib.import_module(f"{prefix}.foundation.refs")
                sources_mod = importlib.import_module(f"{prefix}.sources.models")
                proactive_mod = importlib.import_module(f"{prefix}.proactive.models")
                contact_mod = importlib.import_module(f"{prefix}.proactive.contact_models")
                encode_fn = _companion_encode
                digest_fn = _companion_digest
                try:
                    exec_mod = importlib.import_module(f"{prefix}.execution.models")
                    encode_fn = getattr(exec_mod, "encode", _companion_encode)
                    digest_fn = getattr(exec_mod, "digest", _companion_digest)
                except ImportError:
                    pass
                return _CompanionV2Types(
                    SourceRef=getattr(refs_mod, "SourceRef"),
                    VersionRef=getattr(refs_mod, "VersionRef"),
                    SourceRecord=getattr(sources_mod, "SourceRecord"),
                    GovernanceState=getattr(sources_mod, "GovernanceState"),
                    Opportunity=getattr(proactive_mod, "Opportunity"),
                    EvidenceSnapshot=getattr(proactive_mod, "EvidenceSnapshot"),
                    Thought=getattr(proactive_mod, "Thought"),
                    ThoughtKind=getattr(proactive_mod, "ThoughtKind"),
                    ContactIntent=getattr(contact_mod, "ContactIntent"),
                    encode=encode_fn,
                    digest=digest_fn,
                )
            except (ImportError, AttributeError):
                continue
        return None

    @staticmethod
    def _is_reality_active(api: Any) -> bool:
        controller = getattr(api, "controller", None)
        registry = getattr(controller, "native_extensions", None) if controller is not None else None
        active_service = getattr(registry, "active_service", None) if registry is not None else None
        if callable(active_service):
            try:
                return active_service("reality") is not None
            except Exception:
                return False
        return False

    @staticmethod
    def _discover_pairing_targets(api: Any) -> list[str]:
        fn = getattr(api, "mobile_pairing_candidates", None)
        if not callable(fn):
            return []
        try:
            raw = fn()
        except Exception as exc:
            logger.debug("mobile_pairing_candidates() raised: %s", exc)
            return []
        if not raw:
            return []
        return [str(uid).strip() for uid in raw if str(uid).strip()]

    @staticmethod
    def _has_proactive_contract(application: Any) -> bool:
        proactive = getattr(application, "proactive", None)
        if proactive is None:
            return False
        sources = getattr(proactive, "sources", None)
        return (
            callable(getattr(proactive, "proactive_denied", None))
            and callable(getattr(proactive, "contact", None))
            and sources is not None
            and callable(getattr(sources, "publish", None))
        )

    def _resolve_target_platform_kind(self, target_ctx: Any) -> str:
        """Resolve canonical platform type ('aiocqhttp' | 'douyin' | 'bilibili' | ...)."""
        scope = getattr(target_ctx, "scope", None)
        scope_platform = str(getattr(scope, "platform", "") or "").strip()

        # 1. Exact AstrBot PlatformManager lookup by platform instance ID
        ctx = self.context
        get_inst = getattr(ctx, "get_platform_inst", None) if ctx is not None else None
        if scope_platform and callable(get_inst):
            try:
                inst = get_inst(scope_platform)
                meta = inst.meta() if inst is not None and callable(getattr(inst, "meta", None)) else None
                pname = str(getattr(meta, "name", "") or "").strip().lower()
                if pname in QQ_PLATFORM_NAMES:
                    return "aiocqhttp"
                if pname in DOUYIN_PLATFORM_NAMES:
                    return "douyin"
                if pname in BILIBILI_PLATFORM_NAMES:
                    return "bilibili"
                if pname:
                    return pname
            except Exception:
                pass

        # 2. Direct explicit platform_name attribute on target_ctx/scope
        for obj in (target_ctx, scope):
            explicit = str(getattr(obj, "platform_name", "") or "").strip().lower()
            if explicit in QQ_PLATFORM_NAMES:
                return "aiocqhttp"
            if explicit in DOUYIN_PLATFORM_NAMES:
                return "douyin"
            if explicit in BILIBILI_PLATFORM_NAMES:
                return "bilibili"
            if explicit:
                return explicit

        # 3. Subject ID prefix (onebot-user:*, qq-official-user:*, douyin-user:*, bilibili-user:*)
        subject_candidates: list[str] = []
        actor = getattr(target_ctx, "actor", None)
        subj = getattr(actor, "subject", None) if actor is not None else None
        if subj is not None:
            sid = str(getattr(subj, "subject_id", "") or "")
            if sid:
                subject_candidates.append(sid)
        audience = getattr(target_ctx, "audience", None)
        recipients = getattr(audience, "recipients", ()) if audience is not None else ()
        for rec in recipients or ():
            if isinstance(rec, str):
                subject_candidates.append(rec)
            else:
                sid = str(getattr(rec, "subject_id", "") or "")
                if sid:
                    subject_candidates.append(sid)

        for sid in subject_candidates:
            lower = sid.lower()
            if lower.startswith(("bilibili-user:", "bilibili:")):
                return "bilibili"
            if lower.startswith(("douyin-user:", "douyin:")):
                return "douyin"
            if lower.startswith(("onebot-user:", "qq-official-user:", "qq:")):
                return "aiocqhttp"

        # 4. Scope platform string fallback
        sp_lower = scope_platform.lower()
        if sp_lower in QQ_PLATFORM_NAMES or sp_lower.startswith("qq"):
            return "aiocqhttp"
        if sp_lower in DOUYIN_PLATFORM_NAMES or sp_lower.startswith("douyin"):
            return "douyin"
        if sp_lower in BILIBILI_PLATFORM_NAMES or sp_lower.startswith("bili"):
            return "bilibili"
        return sp_lower

    def _matches_platform_filter(
        self,
        target_ctx: Any,
        platform_filter: str | None,
    ) -> bool:
        norm = _normalize_platform_filter(platform_filter)
        if norm is None:
            return True
        kind = self._resolve_target_platform_kind(target_ctx)
        if not kind:
            return False
        if norm == "aiocqhttp":
            return kind in QQ_PLATFORM_NAMES
        if norm == "douyin":
            return kind in DOUYIN_PLATFORM_NAMES
        if norm == "bilibili":
            return kind in BILIBILI_PLATFORM_NAMES
        return kind == norm

    def _matches_umo_platform_filter(self, umo: str, platform_filter: str | None) -> bool:
        norm = _normalize_platform_filter(platform_filter)
        if norm is None:
            return True
        platform_id = str(umo).split(":", 1)[0].strip()
        if not platform_id:
            return False

        ctx = self.context
        get_inst = getattr(ctx, "get_platform_inst", None) if ctx is not None else None
        if callable(get_inst):
            try:
                inst = get_inst(platform_id)
                meta = inst.meta() if inst is not None and callable(getattr(inst, "meta", None)) else None
                pname = str(getattr(meta, "name", "") or "").strip().lower()
                if pname:
                    if norm == "aiocqhttp":
                        return pname in QQ_PLATFORM_NAMES
                    if norm == "douyin":
                        return pname in DOUYIN_PLATFORM_NAMES
                    if norm == "bilibili":
                        return pname in BILIBILI_PLATFORM_NAMES
                    return pname == norm
            except Exception:
                pass

        pid_l = platform_id.lower()
        if norm == "douyin":
            return pid_l in DOUYIN_PLATFORM_NAMES or pid_l.startswith("douyin")
        if norm == "bilibili":
            return pid_l in BILIBILI_PLATFORM_NAMES or pid_l.startswith("bili")
        if norm == "aiocqhttp":
            return not (
                pid_l in DOUYIN_PLATFORM_NAMES
                or pid_l.startswith("douyin")
                or pid_l in BILIBILI_PLATFORM_NAMES
                or pid_l.startswith("bili")
            )
        return pid_l == norm

    @staticmethod
    def _extract_provider_id(provider: Any) -> str:
        if provider is None:
            return ""
        if isinstance(provider, str):
            return provider.strip()
        meta_fn = getattr(provider, "meta", None)
        if callable(meta_fn):
            try:
                meta = meta_fn()
                pid = getattr(meta, "id", None)
                if pid:
                    return str(pid).strip()
            except Exception:
                pass
        for attr in ("provider_id", "id"):
            val = getattr(provider, attr, None)
            if isinstance(val, str) and val.strip():
                return val.strip()
        return ""

    @staticmethod
    async def _maybe_await(value: Any) -> Any:
        if inspect.isawaitable(value):
            return await value
        return value

    @staticmethod
    def _build_target_umo(api: Any, target_ctx: Any, fallback_uid: str) -> str:
        """Build a canonical private UMO (`<platform>:FriendMessage:<session_id>`) read-only."""
        scope = getattr(target_ctx, "scope", None)
        platform_id = str(getattr(scope, "platform", "") or "default").strip() or "default"
        account_id = str(getattr(scope, "bot_id", "") or "").strip()
        native_id = str(getattr(scope, "native_scope_id", "") or fallback_uid or "").strip()
        session_native = native_id
        controller = getattr(api, "controller", None)
        topology = getattr(controller, "topology", None) if controller is not None else None
        priv_fn = getattr(topology, "private_session_id", None) if topology is not None else None
        if callable(priv_fn) and platform_id and native_id:
            try:
                resolved_sid = priv_fn(platform_id, account_id, native_id)
                if isinstance(resolved_sid, str) and resolved_sid.strip():
                    session_native = resolved_sid.strip()
            except Exception:
                pass
        if not session_native:
            return ""
        if ":" in session_native:
            return session_native
        return f"{platform_id}:FriendMessage:{session_native}"

    @staticmethod
    def _lookup_cached_display_name(api: Any, target_ctx: Any, fallback_uid: str) -> str:
        """Read-only cached display name lookup (zero network/OneBot calls)."""
        controller = getattr(api, "controller", None)
        if controller is None:
            return ""
        scope = getattr(target_ctx, "scope", None)
        platform_id = str(getattr(scope, "platform", "") or "").strip()
        account_id = str(getattr(scope, "bot_id", "") or "").strip()
        native_id = str(getattr(scope, "native_scope_id", "") or fallback_uid or "").strip()
        if not (platform_id and native_id):
            return ""
        resolver = getattr(controller, "_display_names", None)
        if resolver is None:
            # Try importing display_names helper if module already loaded
            for mod_name, mod in list(sys.modules.items()):
                if mod_name.endswith("astrbot_host.display_names") and callable(
                    getattr(mod, "display_names", None)
                ):
                    try:
                        resolver = mod.display_names(controller)
                    except Exception:
                        resolver = None
                    break
        if resolver is None:
            return ""
        cache = getattr(resolver, "_cache", None)
        if isinstance(cache, Mapping):
            key = (platform_id, account_id, "private", native_id)
            entry = cache.get(key)
            if isinstance(entry, tuple) and len(entry) >= 2 and isinstance(entry[1], str):
                return entry[1].strip()[:60]
            if isinstance(entry, str):
                return entry.strip()[:60]
        return ""

    def _read_profile_fields_sync(
        self,
        api: Any,
        application: Any,
        target_ctx: Any,
    ) -> tuple[dict[str, str], dict[str, str]]:
        """Read-only capture of `(role_profile_fields, relationship_profile_fields)`."""
        runtime = getattr(application, "runtime", None)
        if runtime is None:
            return {}, {}
        at = self._resolve_timestamp(application, None)
        role_mod = self._import_v2_module(api, "role_profile.context")
        role_cls = getattr(role_mod, "ConversationRoleProfileContext", None) if role_mod is not None else None
        rel_mod = self._import_v2_module(api, "relationships.profile")
        rel_cls = (
            getattr(rel_mod, "ConversationRelationshipProfileContext", None)
            if rel_mod is not None
            else None
        )

        def _capture() -> tuple[dict[str, str], dict[str, str]]:
            role_fields: dict[str, str] = {}
            rel_fields: dict[str, str] = {}
            if role_cls is not None:
                try:
                    snap = role_cls(runtime).capture(target_ctx, at)
                    fields = snap.get("fields", {}) if isinstance(snap, Mapping) else {}
                    if isinstance(fields, Mapping):
                        for k, v in fields.items():
                            if isinstance(v, str) and v.strip():
                                role_fields[str(k)] = " ".join(v.split()).strip()[:200]
                except Exception:
                    pass
            if rel_cls is not None:
                try:
                    snap = rel_cls(runtime).capture(target_ctx, at)
                    fields = snap.get("fields", {}) if isinstance(snap, Mapping) else {}
                    if isinstance(fields, Mapping):
                        for k, v in fields.items():
                            if isinstance(v, str) and v.strip():
                                rel_fields[str(k)] = " ".join(v.split()).strip()[:300]
                except Exception:
                    pass
            return role_fields, rel_fields

        ro_ctx = getattr(runtime, "read_only_snapshot", None)
        try:
            if callable(ro_ctx):
                with ro_ctx():
                    return _capture()
            return _capture()
        except Exception as exc:
            logger.debug("_read_profile_fields_sync skipped: %s", exc)
            return {}, {}

    def resolve_primary_user_id(self, *, prefer_platform: str = "aiocqhttp") -> str:
        """Return primary paired companion user_id (or '') strictly read-only."""
        api, _source, _version = self.discover_api()
        if api is None:
            return ""
        resolved = self._resolve_primary_target(api, prefer_platform=prefer_platform)
        if resolved is not None:
            return str(resolved[0] or "").strip()
        if self.config.target_user_ids:
            return str(self.config.target_user_ids[0] or "").strip()
        discovered = self._discover_pairing_targets(api)
        return str(discovered[0] or "").strip() if discovered else ""

    def list_companion_targets_rich(self) -> list[dict[str, str]]:
        """List paired private_companion targets with rich read-only identity metadata for Dashboard."""
        api, _source, _version = self.discover_api()
        if api is None:
            return []
        resolve_ctx = getattr(api, "mobile_target_context", None)
        discovered = self._discover_pairing_targets(api)
        targets: list[dict[str, str]] = []
        seen: set[str] = set()
        for uid in discovered:
            if uid in seen:
                continue
            seen.add(uid)
            pkind = "unknown"
            umo = ""
            display_name = ""
            call_name = ""
            role_name = ""
            role_relation = ""
            persona_id = ""
            if callable(resolve_ctx):
                try:
                    triple = resolve_ctx(uid)
                    if isinstance(triple, tuple) and len(triple) == 3:
                        _session, application, target_ctx = triple
                        pkind = self._resolve_target_platform_kind(target_ctx) or "unknown"
                        umo = self._build_target_umo(api, target_ctx, uid)
                        display_name = self._lookup_cached_display_name(api, target_ctx, uid)
                        role_fields, rel_fields = self._read_profile_fields_sync(
                            api, application, target_ctx
                        )
                        role_name = str(role_fields.get("name") or "").strip()[:48]
                        call_name = str(rel_fields.get("default_nickname") or "").strip()[:48]
                        role_relation = str(rel_fields.get("role_relation") or "").strip()[:80]
                        role_obj = getattr(getattr(target_ctx, "role_binding", None), "role", None)
                        raw_pid = str(
                            getattr(getattr(target_ctx, "role_binding", None), "persona_id", "")
                            or getattr(role_obj, "subject_id", "")
                            or ""
                        ).strip()
                        if raw_pid:
                            persona_id = raw_pid[:80]
                except Exception:
                    pass
            platform_label = {
                "aiocqhttp": "QQ",
                "douyin": "抖音",
                "bilibili": "B站",
            }.get(pkind, pkind)
            redacted = redact_identifier(uid)
            name_part = call_name or display_name
            label_bits: list[str] = []
            if name_part:
                label_bits.append(name_part)
            if role_name:
                label_bits.append(f"角色:{role_name}")
            label_bits.append(f"{platform_label} · {redacted}")
            note_bits = [b for b in (role_relation, display_name if display_name != call_name else "") if b]
            targets.append(
                {
                    "id": uid,
                    "umo": umo,
                    "platform": pkind,
                    "display_name": display_name,
                    "call_name": call_name,
                    "role_name": role_name,
                    "role_relation": role_relation,
                    "persona_id": persona_id,
                    "label": " · ".join(label_bits),
                    "note": " / ".join(note_bits)[:120],
                }
            )
        return targets

    def list_companion_targets(self) -> list[dict[str, str]]:
        """List discovered private_companion targets (rich superset of `{id, label, platform}`)."""
        return self.list_companion_targets_rich()

    def collect_companion_user_identity(
        self,
        *,
        user_id: str = "",
        umo: str = "",
    ) -> dict[str, Any]:
        """Read-only lookup of a bound companion user's relationship profile, live state & recent turns."""
        empty: dict[str, Any] = {
            "matched": False,
            "user_id": "",
            "umo": str(umo or "").strip(),
            "platform": "",
            "call_name": "",
            "display_name": "",
            "role_name": "",
            "role_relation": "",
            "interaction_style": "",
            "recent_turns": [],
            "mood": "",
            "location": "",
            "activity": "",
        }
        api, _source, _version = self.discover_api()
        if api is None:
            return empty

        cleaned_uid = str(user_id or "").strip()
        cleaned_umo = str(umo or "").strip()
        if not cleaned_uid and cleaned_umo:
            cleaned_uid = cleaned_umo.rsplit(":", 1)[-1].strip() if ":" in cleaned_umo else cleaned_umo
        if not cleaned_uid:
            return empty

        resolved = self._resolve_primary_target(api, user_id=cleaned_uid, prefer_platform="")
        if resolved is None:
            return empty

        uid, _session, application, target_ctx = resolved
        pkind = self._resolve_target_platform_kind(target_ctx) or "unknown"
        resolved_umo = cleaned_umo or self._build_target_umo(api, target_ctx, uid)
        display_name = self._lookup_cached_display_name(api, target_ctx, uid)
        runtime = getattr(application, "runtime", None)
        at = self._resolve_timestamp(application, None)

        role_fields, rel_fields = self._read_profile_fields_sync(api, application, target_ctx)
        recent_turns: list[dict[str, str]] = []
        mood = ""
        location = ""
        activity = ""

        def _read_state_and_turns() -> tuple[list[dict[str, str]], str, str, str]:
            turns_out: list[dict[str, str]] = []
            mood_v = ""
            loc_v = ""
            act_v = ""

            role_state_svc = getattr(application, "role_state", None)
            if role_state_svc is not None and callable(getattr(role_state_svc, "read", None)):
                raw_state = None
                try:
                    raw_state = role_state_svc.read(target_ctx, at=at, injection=True)
                except TypeError:
                    try:
                        raw_state = role_state_svc.read(target_ctx, at=at)
                    except Exception:
                        raw_state = None
                except Exception:
                    raw_state = None
                if isinstance(raw_state, Mapping):
                    vals = raw_state.get("values") if isinstance(raw_state.get("values"), Mapping) else {}
                    raw_mood = vals.get("mood")
                    if isinstance(raw_mood, str):
                        mood_v = raw_mood.strip()[:80]
                    elif isinstance(raw_mood, Mapping):
                        mood_v = str(raw_mood.get("description") or "").strip()[:80]
                    loc_v = str(vals.get("location") or "").strip()[:80]
                    lease = raw_state.get("life_lease") or raw_state.get("active_episode")
                    if isinstance(lease, Mapping):
                        act_v = str(lease.get("activity") or "").strip()[:80]

            proactive_svc = getattr(application, "proactive", None)
            bg_hist = getattr(application, "background_history", None) or getattr(
                proactive_svc, "history", None
            )
            conv_hist = getattr(bg_hist, "conversation", None) if bg_hist is not None else None
            if (
                conv_hist is not None
                and callable(getattr(conv_hist, "capture", None))
                and callable(getattr(conv_hist, "read", None))
            ):
                try:
                    snap = conv_hist.capture(
                        target_ctx, at, limit=6, max_chars=900, action="proactive.contact"
                    )
                    items = conv_hist.read(snap, target_ctx, at, action="proactive.contact")
                    for msg in list(items or ())[-4:]:
                        if not isinstance(msg, Mapping):
                            continue
                        txt = " ".join(str(msg.get("text") or "").split())[:120]
                        if not txt:
                            continue
                        turns_out.append(
                            {
                                "role": str(msg.get("role") or "unknown"),
                                "at": str(msg.get("received_at") or msg.get("delivered_at") or ""),
                                "text": txt,
                            }
                        )
                except Exception:
                    pass
            return turns_out, mood_v, loc_v, act_v

        ro_ctx = getattr(runtime, "read_only_snapshot", None) if runtime is not None else None
        try:
            if callable(ro_ctx):
                with ro_ctx():
                    recent_turns, mood, location, activity = _read_state_and_turns()
            else:
                recent_turns, mood, location, activity = _read_state_and_turns()
        except Exception as exc:
            logger.debug("collect_companion_user_identity state read skipped: %s", exc)

        return {
            "matched": True,
            "user_id": uid,
            "umo": resolved_umo,
            "platform": pkind,
            "call_name": str(rel_fields.get("default_nickname") or "").strip()[:48],
            "display_name": display_name,
            "role_name": str(role_fields.get("name") or "").strip()[:48],
            "role_relation": str(rel_fields.get("role_relation") or "").strip()[:160],
            "interaction_style": str(rel_fields.get("interaction") or "").strip()[:400],
            "recent_turns": recent_turns,
            "mood": mood,
            "location": location,
            "activity": activity,
        }

    async def resolve_conversation_provider_id_async(
        self,
        umo: str = "",
        *,
        preferred_provider_id: str = "",
        context_override: Any = None,
    ) -> tuple[str, str]:
        """Resolve AstrBot's active conversation chat provider ID (`(provider_id, source)`).

        CRITICAL invariant (fixes #256): NEVER calls `task_model_route("proactive.judge")`
        and NEVER falls back to `vision_provider_id`.
        """
        explicit = str(preferred_provider_id or "").strip()
        if explicit and explicit != CHAT_MODEL_SENTINEL:
            return explicit, "explicit_reply_provider"

        ctx = context_override if context_override is not None else self.context
        if ctx is None:
            return "", "unavailable"

        cleaned_umo = str(umo or "").strip()
        get_current = getattr(ctx, "get_current_chat_provider_id", None)
        get_using_async = getattr(ctx, "get_using_provider_async", None)
        get_using_sync = getattr(ctx, "get_using_provider", None)

        # 1. Session-scoped AstrBot conversation provider (when umo is known)
        if cleaned_umo:
            if callable(get_current):
                try:
                    pid = await self._maybe_await(get_current(cleaned_umo))
                    if isinstance(pid, str) and pid.strip():
                        return pid.strip(), "astrbot_umo_chat_provider"
                except Exception:
                    pass
            if callable(get_using_async):
                try:
                    try:
                        prov = await self._maybe_await(get_using_async(umo=cleaned_umo))
                    except TypeError:
                        prov = await self._maybe_await(get_using_async(cleaned_umo))
                    pid = self._extract_provider_id(prov)
                    if pid:
                        return pid, "astrbot_umo_chat_provider"
                except Exception:
                    pass

        # 2. AstrBot default active conversation model
        if callable(get_current):
            for call_args in (("",), ()):
                try:
                    pid = await self._maybe_await(get_current(*call_args))
                    if isinstance(pid, str) and pid.strip():
                        return pid.strip(), "astrbot_default_chat_provider"
                except TypeError:
                    continue
                except Exception:
                    break
        if callable(get_using_async):
            for call_kwargs in ({"umo": ""}, {}):
                try:
                    prov = await self._maybe_await(get_using_async(**call_kwargs))
                    pid = self._extract_provider_id(prov)
                    if pid:
                        return pid, "astrbot_default_chat_provider"
                except TypeError:
                    continue
                except Exception:
                    break

        # 3. Sync get_using_provider compatibility
        if callable(get_using_sync):
            attempts: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
            if cleaned_umo:
                attempts.append(((), {"umo": cleaned_umo}))
            attempts.append(((), {}))
            for args, kwargs in attempts:
                try:
                    prov = await self._maybe_await(get_using_sync(*args, **kwargs))
                    pid = self._extract_provider_id(prov)
                    if pid:
                        return pid, "astrbot_sync_provider"
                except TypeError:
                    continue
                except Exception:
                    continue

        # 4. First registered chat provider fallback
        get_all = getattr(ctx, "get_all_providers", None)
        if callable(get_all):
            try:
                for prov in (await self._maybe_await(get_all())) or ():
                    pid = self._extract_provider_id(prov)
                    if pid:
                        return pid, "astrbot_first_provider"
            except Exception:
                pass

        return "", "unavailable"

    async def _provider_exists_in_host(self, provider_id: str, *, context_override: Any = None) -> bool:
        """Check whether `provider_id` exists in AstrBot's registry (returns True if registry absent)."""
        cleaned = str(provider_id or "").strip()
        if not cleaned:
            return False
        ctx = context_override if context_override is not None else self.context
        if ctx is None:
            return True
        get_by_id = getattr(ctx, "get_provider_by_id", None)
        if callable(get_by_id):
            try:
                found = await self._maybe_await(get_by_id(cleaned))
                if found is not None:
                    return True
            except Exception:
                pass
        get_all = getattr(ctx, "get_all_providers", None)
        if callable(get_all):
            try:
                provs = list((await self._maybe_await(get_all())) or ())
                if not provs:
                    return True
                for prov in provs:
                    if self._extract_provider_id(prov) == cleaned:
                        return True
                return False
            except Exception:
                return True
        return True

    async def resolve_slot_provider_id_async(
        self,
        slot_value: str,
        *,
        umo: str = "",
        default_policy: Literal["disabled", "conversation", "judge"] = "conversation",
        user_id: str | None = None,
        context_override: Any = None,
    ) -> tuple[str, str]:
        """Single-source-of-truth LLM slot router across the plugin (v1.3.1).

        - `""` + `"disabled"`     -> `("", "disabled")`
        - `""` + `"conversation"` -> AstrBot active conversation model (never `proactive.judge`)
        - `""` + `"judge"`        -> lightweight judge model (`resolve_judge_provider_id_async`)
        - `"__chat__"`            -> AstrBot active conversation model
        - `"<explicit_id>"`       -> validated explicit provider (fail-open to `default_policy` if removed)
        """
        cleaned = str(slot_value or "").strip()
        if not cleaned:
            if default_policy == "disabled":
                return "", "disabled"
            if default_policy == "judge":
                pid = await self.resolve_judge_provider_id_async(user_id=user_id, umo=umo)
                return pid, ("judge_default" if pid else "unavailable")
            return await self.resolve_conversation_provider_id_async(
                umo=umo,
                context_override=context_override,
            )

        if cleaned == CHAT_MODEL_SENTINEL:
            return await self.resolve_conversation_provider_id_async(
                umo=umo,
                context_override=context_override,
            )

        if await self._provider_exists_in_host(cleaned, context_override=context_override):
            return cleaned, "explicit_slot_provider"

        # Configured slot provider was deleted/renamed in host -> fail-open per policy
        if default_policy == "disabled":
            return "", "slot_provider_missing"
        if default_policy == "judge":
            pid = await self.resolve_judge_provider_id_async(user_id=user_id, umo=umo)
            return pid, ("judge_fallback" if pid else "unavailable")
        return await self.resolve_conversation_provider_id_async(
            umo=umo,
            context_override=context_override,
        )

    @staticmethod
    def _extract_persona_text_and_name(persona: Any, fallback_name: str = "") -> tuple[str, str]:
        if persona is None:
            return "", fallback_name
        if isinstance(persona, str):
            return persona.strip(), fallback_name
        if isinstance(persona, Mapping):
            text = str(persona.get("prompt") or persona.get("system_prompt") or "").strip()
            name = str(persona.get("name") or persona.get("persona_id") or fallback_name or "").strip()
            return text, name
        text = str(getattr(persona, "prompt", "") or getattr(persona, "system_prompt", "") or "").strip()
        name = str(
            getattr(persona, "name", "") or getattr(persona, "persona_id", "") or fallback_name or ""
        ).strip()
        return text, name

    async def resolve_persona_prompt_for_umo_async(
        self,
        umo: str = "",
        *,
        user_id: str | None = None,
        max_chars: int = 4500,
        context_override: Any = None,
    ) -> tuple[str, str]:
        """Resolve full active AstrBot persona prompt + name for `umo`, supplemented by companion role."""
        cap = max(200, int(max_chars))
        ctx = context_override if context_override is not None else self.context
        cleaned_umo = str(umo or "").strip()
        eff_uid = str(user_id or "").strip() or (
            cleaned_umo.rsplit(":", 1)[-1].strip() if ":" in cleaned_umo else ""
        )

        astrbot_prompt = ""
        persona_name = ""

        persona_mgr = getattr(ctx, "persona_manager", None) if ctx is not None else None
        if persona_mgr is not None:
            conv_persona_id: str | None = None
            conv_mgr = getattr(ctx, "conversation_manager", None)
            if cleaned_umo and conv_mgr is not None:
                get_curr = getattr(conv_mgr, "get_curr_conversation_id", None)
                get_conv = getattr(conv_mgr, "get_conversation", None)
                if callable(get_curr) and callable(get_conv):
                    try:
                        cid = await self._maybe_await(get_curr(cleaned_umo))
                        if cid:
                            try:
                                conv = await self._maybe_await(
                                    get_conv(cleaned_umo, cid, create_if_not_exists=False)
                                )
                            except TypeError:
                                conv = await self._maybe_await(get_conv(cleaned_umo, cid))
                            if isinstance(conv, Mapping):
                                raw_pid = conv.get("persona_id")
                            else:
                                raw_pid = getattr(conv, "persona_id", None)
                            if raw_pid is not None and str(raw_pid).strip():
                                conv_persona_id = str(raw_pid).strip()
                    except Exception as exc:
                        logger.debug("conversation_manager lookup skipped: %s", exc)

            resolver = getattr(persona_mgr, "resolve_selected_persona", None)
            if callable(resolver):
                provider_settings: dict[str, Any] | None = None
                cfg_mgr = getattr(persona_mgr, "acm", None) or getattr(ctx, "astrbot_config_mgr", None)
                get_conf = getattr(cfg_mgr, "get_conf", None) if cfg_mgr is not None else None
                if callable(get_conf):
                    try:
                        conf = await self._maybe_await(get_conf(cleaned_umo or None))
                        if callable(getattr(conf, "get", None)):
                            ps = conf.get("provider_settings", {})
                            if isinstance(ps, Mapping):
                                provider_settings = dict(ps)
                    except Exception:
                        pass
                platform_name = cleaned_umo.split(":", 1)[0] if ":" in cleaned_umo else ""
                try:
                    sig = inspect.signature(resolver)
                    call_kw: dict[str, Any] = {}
                    has_varkw = any(
                        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                    )
                    if has_varkw or "umo" in sig.parameters:
                        call_kw["umo"] = cleaned_umo
                    if has_varkw or "conversation_persona_id" in sig.parameters:
                        call_kw["conversation_persona_id"] = conv_persona_id
                    if has_varkw or "platform_name" in sig.parameters:
                        call_kw["platform_name"] = platform_name
                    if has_varkw or "provider_settings" in sig.parameters:
                        call_kw["provider_settings"] = provider_settings
                    raw_res = await self._maybe_await(resolver(**call_kw))
                    if isinstance(raw_res, tuple) and len(raw_res) >= 2:
                        pid_val, persona_obj = raw_res[0], raw_res[1]
                        astrbot_prompt, persona_name = self._extract_persona_text_and_name(
                            persona_obj, fallback_name=str(pid_val or "").strip()
                        )
                    else:
                        astrbot_prompt, persona_name = self._extract_persona_text_and_name(
                            raw_res, fallback_name=conv_persona_id or ""
                        )
                except Exception as exc:
                    logger.debug("persona_manager.resolve_selected_persona skipped: %s", exc)

            if not astrbot_prompt:
                default_getter = getattr(persona_mgr, "get_default_persona_v3", None)
                if callable(default_getter):
                    try:
                        try:
                            raw_def = await self._maybe_await(default_getter(cleaned_umo))
                        except TypeError:
                            raw_def = await self._maybe_await(default_getter())
                        astrbot_prompt, def_name = self._extract_persona_text_and_name(raw_def)
                        if not persona_name and def_name:
                            persona_name = def_name
                    except Exception as exc:
                        logger.debug("persona_manager.get_default_persona_v3 skipped: %s", exc)

        # Companion role instruction fallback/supplement
        companion_prompt = ""
        try:
            companion_prompt = await self.resolve_role_instruction(user_id=eff_uid or None)
        except Exception:
            companion_prompt = ""

        if not persona_name:
            api, _src, _ver = self.discover_api()
            if api is not None:
                resolved = self._resolve_primary_target(
                    api, user_id=eff_uid or None, prefer_platform="aiocqhttp"
                )
                if resolved is not None:
                    role_fields, _ = self._read_profile_fields_sync(api, resolved[2], resolved[3])
                    persona_name = str(role_fields.get("name") or "").strip()[:48]

        if astrbot_prompt and companion_prompt:
            if companion_prompt in astrbot_prompt:
                combined = astrbot_prompt
            elif astrbot_prompt in companion_prompt:
                combined = companion_prompt
            else:
                remaining = cap - len(astrbot_prompt) - 2
                if remaining >= 120:
                    combined = f"{astrbot_prompt}\n\n{companion_prompt[:remaining]}"
                else:
                    combined = astrbot_prompt
        else:
            combined = astrbot_prompt or companion_prompt

        return combined[:cap].strip(), persona_name.strip()

    @staticmethod
    def _sanitize_persona_taste_text(text: str, *, max_chars: int = 400) -> str:
        """Strip any potential numeric UIDs/QQ numbers/UMO strings from persona taste text."""
        cleaned = _PII_UMO_RE.sub("", str(text or ""))
        cleaned = _PII_DIGIT_RE.sub("", cleaned)
        cleaned = " ".join(cleaned.split()).strip()
        return cleaned[: max(60, int(max_chars))].rstrip()

    def build_persona_taste_profile(
        self,
        *,
        user_id: str | None = None,
        umo: str = "",
        max_chars: int = 400,
    ) -> dict[str, str]:
        """Sync read-only builder of a safe character taste profile (ZERO private chat / UIDs!)."""
        cap = max(80, int(max_chars))
        eff_uid = str(user_id or "").strip() or (
            str(umo).rsplit(":", 1)[-1].strip() if ":" in str(umo or "") else ""
        )

        # Priority 1: private_companion structured ConversationRoleProfileContext (character traits ONLY!)
        api, _src, _ver = self.discover_api()
        if api is not None:
            resolved = self._resolve_primary_target(
                api, user_id=eff_uid or None, prefer_platform="aiocqhttp"
            )
            if resolved is not None:
                role_fields, _rel_fields = self._read_profile_fields_sync(
                    api, resolved[2], resolved[3]
                )
                if role_fields:
                    name = str(role_fields.get("name") or "").strip()
                    parts: list[str] = []
                    for key, label in (
                        ("name", "角色"),
                        ("occupation", "身份"),
                        ("personality", "性格"),
                        ("hobbies", "兴趣爱好"),
                        ("daily_habits", "日常习惯"),
                        ("boundaries", "雷点/偏好边界"),
                    ):
                        val = str(role_fields.get(key) or "").strip()
                        if val:
                            parts.append(f"{label}：{val}")
                    if parts:
                        text = self._sanitize_persona_taste_text("；".join(parts), max_chars=cap)
                        if text:
                            return {
                                "profile_text": text,
                                "persona_name": name,
                                "source": "private_companion_role_profile",
                            }

        return {"profile_text": "", "persona_name": "", "source": "none"}

    async def build_persona_taste_profile_async(
        self,
        *,
        user_id: str | None = None,
        umo: str = "",
        max_chars: int = 400,
        context_override: Any = None,
    ) -> dict[str, str]:
        """Async safe character taste profile (private_companion RoleProfile -> AstrBot active persona)."""
        cap = max(80, int(max_chars))
        sync_profile = self.build_persona_taste_profile(
            user_id=user_id,
            umo=umo,
            max_chars=cap,
        )
        if sync_profile.get("profile_text"):
            return sync_profile

        eff_umo = str(umo or "").strip()
        if not eff_umo:
            qq_umos = self.resolve_qq_target_umos()
            if qq_umos:
                eff_umo = qq_umos[0]

        prompt, persona_name = await self.resolve_persona_prompt_for_umo_async(
            umo=eff_umo,
            user_id=user_id,
            max_chars=min(900, cap * 2),
            context_override=context_override,
        )
        if prompt:
            prefix = f"角色：{persona_name}；" if persona_name and persona_name not in prompt[:40] else ""
            safe_text = self._sanitize_persona_taste_text(f"{prefix}{prompt}", max_chars=cap)
            if safe_text:
                return {
                    "profile_text": safe_text,
                    "persona_name": persona_name,
                    "source": "astrbot_persona",
                }
        return {"profile_text": "", "persona_name": persona_name, "source": "none"}

    def status(self) -> dict[str, Any]:
        """Inspect companion availability, Path 1A readiness, targets (redacted), and fallbacks."""
        api, source, version = self.discover_api()
        loaded = api is not None
        discovered_targets: list[str] = []
        path_1a_available = False
        reality_active = False
        v2_types_ready = False
        target_platforms: dict[str, int] = {}

        if api is not None:
            discovered_targets = self._discover_pairing_targets(api)
            reality_active = self._is_reality_active(api)
            types = self._load_v2_types(api)
            v2_types_ready = types is not None

            candidate_ids = list(self.config.target_user_ids) or discovered_targets
            resolve_ctx = getattr(api, "mobile_target_context", None)
            if v2_types_ready and callable(resolve_ctx):
                if candidate_ids:
                    for uid in candidate_ids:
                        try:
                            triple = resolve_ctx(uid)
                        except Exception:
                            triple = None
                        if (
                            isinstance(triple, tuple)
                            and len(triple) == 3
                            and self._has_proactive_contract(triple[1])
                        ):
                            path_1a_available = True
                            pkind = self._resolve_target_platform_kind(triple[2]) or "unknown"
                            target_platforms[pkind] = target_platforms.get(pkind, 0) + 1
                else:
                    controller = getattr(api, "controller", None)
                    session = getattr(controller, "session", None)
                    application = getattr(session, "application", None)
                    if application is not None and self._has_proactive_contract(application):
                        path_1a_available = True

        return {
            "private_companion_loaded": loaded,
            "discovery_source": source,
            "private_companion_version": version,
            "v2_types_ready": v2_types_ready,
            "path_1a_available": path_1a_available,
            "pairing_targets_count": len(discovered_targets),
            "pairing_targets_redacted": [redact_identifier(u) for u in discovered_targets],
            "target_platforms": target_platforms,
            "configured_targets_count": len(self.config.target_user_ids),
            "reality_fallback_active": reality_active,
            "standalone_fallback_configured": bool(self.config.standalone_fallback_umos),
            "standalone_fallback_count": len(self.config.standalone_fallback_umos),
            "prefer_private_companion": self.config.prefer_private_companion,
            "source_owner": self.config.source_owner,
            "contact_purpose": self.config.contact_purpose,
        }

    async def submit_proactive_share(
        self,
        digest: Any,
        *,
        reason: str = "",
        target_user_ids: Sequence[str] | None = None,
        target_user_ids_override: Sequence[str] | None = None,
        purpose: str | None = None,
        now: datetime | None = None,
        administrator_test: bool = False,
        platform_filter: str | None = None,
        include_url: bool = True,
        extra_context_note: str = "",
        share_copy_provider_id: str = "",
    ) -> ShareOutcome:
        """Submit a watched VideoDigest into Path 1A (private_companion) or Path 1B (standalone)."""
        effective_purpose = (purpose or self.config.contact_purpose or "chat").strip().lower()
        if effective_purpose not in VALID_COMPANION_PURPOSES:
            effective_purpose = "chat"

        explicit_targets = (
            target_user_ids_override if target_user_ids_override is not None else target_user_ids
        )

        if self.config.prefer_private_companion:
            api, _source, _version = self.discover_api()
            if api is not None:
                v2_types = self._load_v2_types(api)
                if v2_types is not None:
                    resolved_targets = [
                        str(uid).strip()
                        for uid in (explicit_targets or self.config.target_user_ids or ())
                        if str(uid).strip()
                    ]
                    if not resolved_targets:
                        resolved_targets = self._discover_pairing_targets(api)
                    if resolved_targets:
                        return await self._submit_via_path_1a(
                            api=api,
                            v2_types=v2_types,
                            digest=digest,
                            target_ids=resolved_targets,
                            purpose=effective_purpose,
                            reason=reason,
                            now=now,
                            administrator_test=administrator_test,
                            platform_filter=platform_filter,
                            include_url=include_url,
                            extra_context_note=extra_context_note,
                        )
                    logger.info(
                        "private_companion is loaded but no pairing targets were discovered; checking standalone fallback."
                    )
                else:
                    logger.warning(
                        "private_companion API found, but companion_v2 dataclasses could not be imported; checking standalone fallback."
                    )

        # Path 1B: Standalone fallback (only when Path 1A is absent/unavailable/unpaired)
        if self.config.standalone_fallback_umos:
            return await self._submit_via_path_1b(
                digest=digest,
                reason=reason,
                platform_filter=platform_filter,
                include_url=include_url,
                extra_context_note=extra_context_note,
                share_copy_provider_id=share_copy_provider_id,
            )

        return ShareOutcome(
            accepted=False,
            channel="none",
            reason="no_companion_or_standalone_target",
        )

    async def _submit_via_path_1a(
        self,
        *,
        api: Any,
        v2_types: _CompanionV2Types,
        digest: Any,
        target_ids: Sequence[str],
        purpose: str,
        reason: str,
        now: datetime | None,
        administrator_test: bool,
        platform_filter: str | None = None,
        include_url: bool = True,
        extra_context_note: str = "",
    ) -> ShareOutcome:
        resolve_ctx = getattr(api, "mobile_target_context", None)
        if not callable(resolve_ctx):
            return ShareOutcome(
                accepted=False,
                channel="private_companion",
                reason="mobile_target_context_unavailable",
            )

        payload_dict, summary_text = build_share_payload_and_summary(
            digest,
            reason=reason,
            include_url=include_url,
            extra_context_note=extra_context_note,
        )
        payload_json = v2_types.encode(payload_dict)
        content_hash = v2_types.digest(payload_json)
        platform = _digest_platform(digest)
        media_id = _digest_media_id(digest)

        outcomes: list[ShareTargetOutcome] = []
        delivered = 0
        skipped = 0
        failed = 0
        matched_any_platform = False

        for user_id in target_ids:
            redacted = redact_identifier(user_id)
            try:
                triple = resolve_ctx(user_id)
            except Exception as exc:
                logger.warning("mobile_target_context(%s) failed: %s", redacted, exc)
                failed += 1
                outcomes.append(
                    ShareTargetOutcome(
                        target_redacted=redacted,
                        channel="private_companion",
                        accepted=False,
                        reason=f"target_context_error:{type(exc).__name__}",
                    )
                )
                continue

            if not (isinstance(triple, tuple) and len(triple) == 3):
                skipped += 1
                outcomes.append(
                    ShareTargetOutcome(
                        target_redacted=redacted,
                        channel="private_companion",
                        accepted=False,
                        skipped=True,
                        reason="target_context_unavailable",
                    )
                )
                continue

            _session, application, target_ctx = triple

            # Strict platform filter (aiocqhttp / douyin / bilibili)
            if not self._matches_platform_filter(target_ctx, platform_filter):
                continue
            matched_any_platform = True

            if not self._has_proactive_contract(application):
                failed += 1
                outcomes.append(
                    ShareTargetOutcome(
                        target_redacted=redacted,
                        channel="private_companion",
                        accepted=False,
                        reason="proactive_contract_unavailable",
                    )
                )
                continue

            at = self._resolve_timestamp(application, now)

            if not administrator_test:
                denied = self._check_proactive_denied(application, target_ctx, at)
                if denied:
                    skipped += 1
                    outcomes.append(
                        ShareTargetOutcome(
                            target_redacted=redacted,
                            channel="private_companion",
                            accepted=False,
                            skipped=True,
                            reason="proactive_denied",
                        )
                    )
                    continue

            role_instruction = await self._resolve_role_instruction(
                api=api,
                application=application,
                target_ctx=target_ctx,
            )
            if not role_instruction:
                failed += 1
                outcomes.append(
                    ShareTargetOutcome(
                        target_redacted=redacted,
                        channel="private_companion",
                        accepted=False,
                        reason="role_instruction_unavailable",
                    )
                )
                continue

            if len(role_instruction) > MAX_ROLE_INSTRUCTION_CHARS:
                role_instruction = role_instruction[:MAX_ROLE_INSTRUCTION_CHARS]

            try:
                uid = uuid4().hex
                expires_at = at + timedelta(minutes=SOURCE_TTL_MINUTES)
                source_id = f"video-{platform}-{media_id}-{uid[:12]}"
                lineage_id = f"video-{uid}"

                source_ref = v2_types.SourceRef(
                    source_id=source_id,
                    owner=self.config.source_owner,
                    scope=target_ctx.scope,
                    version=v2_types.VersionRef(lineage_id, 1),
                    issued_at=at,
                    expires_at=expires_at,
                )
                source_record = v2_types.SourceRecord(
                    reference=source_ref,
                    audience=target_ctx.audience,
                    content_hash=content_hash,
                    payload=payload_json,
                    state=v2_types.GovernanceState.ACTIVE,
                    governance_revision=1,
                )

                pub_result = application.proactive.sources.publish(
                    source_record,
                    observed_at=at,
                )
                if inspect.isawaitable(pub_result):
                    pub_result = await pub_result
                if hasattr(pub_result, "is_success") and not pub_result.is_success:
                    err = _extract_outcome_error(pub_result)
                    failed += 1
                    outcomes.append(
                        ShareTargetOutcome(
                            target_redacted=redacted,
                            channel="private_companion",
                            accepted=False,
                            reason=f"source_publish_failed:{err}",
                            source_id=source_id,
                            target_user_id=user_id,
                        )
                    )
                    continue

                ctx_key = str(getattr(target_ctx, "key", None) or user_id)
                opp_id = f"video-{_sha256_hex(f'{ctx_key}:{source_ref.source_id}')[:24]}"
                thought_id = f"video-thought-{_sha256_hex(source_ref.source_id)[:24]}"

                opportunity = v2_types.Opportunity(
                    opp_id,
                    target_ctx.scope,
                    at,
                    expires_at,
                )
                evidence = v2_types.EvidenceSnapshot(
                    target_ctx.scope,
                    at,
                    (source_ref,),
                )
                thought = v2_types.Thought(
                    thought_id,
                    opportunity,
                    v2_types.ThoughtKind.CONVERSATION,
                    summary_text,
                    evidence,
                    1.0,
                )
                intent = v2_types.ContactIntent(purpose, thought)

                auto_origin: dict[str, Any] | None = None
                eff_role_instruction = role_instruction
                if not administrator_test:
                    auto_origin, eff_role_instruction = await self._resolve_automatic_origin(
                        application=application,
                        target_ctx=target_ctx,
                        at=at,
                        fallback_role_instruction=role_instruction,
                    )

                contact_kwargs: dict[str, Any] = {
                    "role_instruction": eff_role_instruction,
                    "selection_seed": opportunity.opportunity_id,
                    "automatic_origin": auto_origin,
                }
                if administrator_test:
                    contact_kwargs["administrator_test"] = True

                result = await application.proactive.contact(
                    target_ctx,
                    opportunity,
                    (intent,),
                    **contact_kwargs,
                )
                is_success = bool(getattr(result, "is_success", False))
                if is_success:
                    val = getattr(result, "value", None)
                    task = getattr(val, "task", None) if val is not None else None
                    task_id = _extract_task_id(result)

                    stop_code = (
                        getattr(val, "stop_code", None)
                        or getattr(val, "failure_code", None)
                        or getattr(val, "refused", None)
                    )
                    if not stop_code and task is not None:
                        task_state = getattr(task, "state", None)
                        if task_state is not None and str(task_state) != "succeeded":
                            stop_code = str(getattr(task, "reason", None) or f"task_{task_state}")

                    result_ref = (
                        str(getattr(task, "result_ref", None) or "")
                        if task is not None
                        else ""
                    )

                    if stop_code:
                        code_str = str(stop_code)
                        is_policy_skip = any(
                            token in code_str.lower()
                            for token in (
                                "budget",
                                "quiet",
                                "denied",
                                "disabled",
                                "cooldown",
                                "preference",
                                "skipped",
                                "concurrency",
                                "lane_full",
                                "conversation_active",
                                "unanswered_paused",
                                "persona_review",
                            )
                        )
                        if is_policy_skip:
                            skipped += 1
                        else:
                            failed += 1
                        outcomes.append(
                            ShareTargetOutcome(
                                target_redacted=redacted,
                                channel="private_companion",
                                accepted=False,
                                skipped=is_policy_skip,
                                reason=code_str,
                                source_id=source_id,
                                opportunity_id=opp_id,
                                task_id=task_id,
                                target_user_id=user_id,
                            )
                        )
                    elif result_ref.startswith("pre-compose-skip:"):
                        gate_name = result_ref.split(":", 1)[1].strip() or "unknown"
                        skipped += 1
                        outcomes.append(
                            ShareTargetOutcome(
                                target_redacted=redacted,
                                channel="private_companion",
                                accepted=False,
                                skipped=True,
                                reason=f"pre_compose_skip:{gate_name}",
                                source_id=source_id,
                                opportunity_id=opp_id,
                                task_id=task_id,
                                contact_id="",
                                target_user_id=user_id,
                            )
                        )
                    elif result_ref.startswith("contact-skipped:"):
                        skipped_cid = result_ref.split(":", 1)[1].strip()
                        skipped += 1
                        outcomes.append(
                            ShareTargetOutcome(
                                target_redacted=redacted,
                                channel="private_companion",
                                accepted=False,
                                skipped=True,
                                reason="contact_skipped_by_companion",
                                source_id=source_id,
                                opportunity_id=opp_id,
                                task_id=task_id,
                                contact_id=skipped_cid,
                                target_user_id=user_id,
                            )
                        )
                    else:
                        delivered += 1
                        outcomes.append(
                            ShareTargetOutcome(
                                target_redacted=redacted,
                                channel="private_companion",
                                accepted=True,
                                reason="ok",
                                source_id=source_id,
                                opportunity_id=opp_id,
                                task_id=task_id,
                                contact_id=result_ref.strip(),
                                target_user_id=user_id,
                            )
                        )
                else:
                    err_code = _extract_outcome_error(result)
                    is_policy_skip = any(
                        token in err_code.lower()
                        for token in (
                            "budget",
                            "quiet",
                            "denied",
                            "disabled",
                            "cooldown",
                            "preference",
                            "no_feasible",
                            "conversation_active",
                            "unanswered_paused",
                            "persona_review",
                        )
                    )
                    if is_policy_skip:
                        skipped += 1
                    else:
                        failed += 1
                    outcomes.append(
                        ShareTargetOutcome(
                            target_redacted=redacted,
                            channel="private_companion",
                            accepted=False,
                            skipped=is_policy_skip,
                            reason=err_code,
                            source_id=source_id,
                            opportunity_id=opp_id,
                        )
                    )
            except Exception as exc:
                logger.exception("Path 1A proactive share failed for target %s", redacted)
                failed += 1
                outcomes.append(
                    ShareTargetOutcome(
                        target_redacted=redacted,
                        channel="private_companion",
                        accepted=False,
                        reason=f"contact_exception:{type(exc).__name__}",
                    )
                )

        if platform_filter and not matched_any_platform and not outcomes:
            return ShareOutcome(
                accepted=False,
                channel="private_companion",
                reason=f"no_matching_platform_target:{_normalize_platform_filter(platform_filter)}",
            )

        if delivered > 0:
            overall_reason = "ok"
        elif skipped > 0 and failed == 0:
            overall_reason = outcomes[0].reason if len(outcomes) == 1 else "all_targets_skipped"
        else:
            overall_reason = outcomes[0].reason if len(outcomes) == 1 else "delivery_failed"

        return ShareOutcome(
            accepted=delivered > 0,
            channel="private_companion",
            reason=overall_reason,
            delivered_count=delivered,
            skipped_count=skipped,
            failed_count=failed,
            outcomes=outcomes,
        )

    def resolve_qq_target_umos(
        self,
        explicit_umos: Sequence[str] | None = None,
    ) -> list[str]:
        """Resolve paired QQ private UMO strings for direct media delivery."""
        if explicit_umos:
            return [str(u).strip() for u in explicit_umos if str(u).strip()]

        resolved_umos: list[str] = []
        seen: set[str] = set()

        api, _src, _ver = self.discover_api()
        if api is not None:
            resolve_ctx = getattr(api, "mobile_target_context", None)
            target_ids = list(self.config.target_user_ids) or self._discover_pairing_targets(api)
            if callable(resolve_ctx):
                for uid in target_ids:
                    try:
                        triple = resolve_ctx(uid)
                    except Exception:
                        continue
                    if not (isinstance(triple, tuple) and len(triple) == 3):
                        continue
                    target_ctx = triple[2]
                    if not self._matches_platform_filter(target_ctx, "aiocqhttp"):
                        continue
                    scope = getattr(target_ctx, "scope", None)
                    platform_id = str(getattr(scope, "platform", "") or "default").strip()
                    native_id = str(getattr(scope, "native_scope_id", "") or uid).strip()
                    if platform_id and native_id:
                        umo = f"{platform_id}:FriendMessage:{native_id}"
                        if umo not in seen:
                            seen.add(umo)
                            resolved_umos.append(umo)

        if not resolved_umos:
            for umo in self.config.standalone_fallback_umos:
                if umo not in seen and self._matches_umo_platform_filter(umo, "aiocqhttp"):
                    seen.add(umo)
                    resolved_umos.append(umo)

        return resolved_umos

    async def send_qq_video_media(
        self,
        digest: Any,
        *,
        media_file_path: str | Path | None = None,
        note_image_paths: Sequence[str | Path] | None = None,
        cover_image_path: str | Path | None = None,
        max_mb: int = 40,
        target_umos: Sequence[str] | None = None,
    ) -> ShareOutcome:
        """Send MP4 video (Douyin or Bilibili), note images, or degraded cover + link to QQ."""
        ctx = self.context
        if ctx is None or not callable(getattr(ctx, "send_message", None)):
            return ShareOutcome(
                accepted=False,
                channel="qq_media",
                reason="astrbot_context_unavailable",
            )

        umos = self.resolve_qq_target_umos(target_umos)
        if not umos:
            return ShareOutcome(
                accepted=False,
                channel="qq_media",
                reason="no_qq_target_umo",
            )

        canonical_url = _digest_canonical_url(digest)
        platform_cn = _platform_cn_name(_digest_platform(digest))
        media_id = _digest_media_id(digest)
        media_type = str(getattr(digest, "media_type", "video") or "video")
        max_bytes = UNLIMITED_CAP if is_unlimited_cap(max_mb) else max(1, int(max_mb)) * 1_000_000

        chain_kind = "fallback_link"
        video_path: Path | None = Path(media_file_path) if media_file_path else None
        note_paths = [Path(p) for p in (note_image_paths or ()) if Path(p).is_file()]
        cover_path: Path | None = Path(cover_image_path) if cover_image_path else None

        if media_type == "note" and note_paths:
            chain = self._build_images_chain(note_paths)
            chain_kind = "note_images"
        elif (
            video_path is not None
            and video_path.is_file()
            and (max_bytes <= 0 or video_path.stat().st_size <= max_bytes)
        ):
            chain = self._build_video_chain(video_path)
            chain_kind = "video_mp4"
        else:
            title = (
                getattr(digest, "title_or_desc", "")
                or getattr(digest, "summary", "")
                or f"{platform_cn}作品 {media_id}"
            )
            fallback_text = f"{str(title)[:120]}\n{canonical_url}".strip()
            if cover_path is not None and cover_path.is_file():
                chain = self._build_cover_and_text_chain(cover_path, fallback_text)
                chain_kind = "cover_and_link"
            else:
                chain = self._build_plain_chain(fallback_text)
                chain_kind = "link_only"

        outcomes: list[ShareTargetOutcome] = []
        delivered = 0
        failed = 0

        for umo in umos:
            redacted = redact_identifier(umo)
            try:
                sent = await ctx.send_message(umo, chain)
                if sent is False:
                    failed += 1
                    outcomes.append(
                        ShareTargetOutcome(
                            target_redacted=redacted,
                            channel="qq_media",
                            accepted=False,
                            reason="platform_not_found",
                        )
                    )
                else:
                    delivered += 1
                    outcomes.append(
                        ShareTargetOutcome(
                            target_redacted=redacted,
                            channel="qq_media",
                            accepted=True,
                            reason=chain_kind,
                        )
                    )
            except Exception as exc:
                logger.warning("send_qq_video_media failed for %s: %s", redacted, exc)
                failed += 1
                outcomes.append(
                    ShareTargetOutcome(
                        target_redacted=redacted,
                        channel="qq_media",
                        accepted=False,
                        reason=f"qq_media_error:{type(exc).__name__}",
                    )
                )

        return ShareOutcome(
            accepted=delivered > 0,
            channel="qq_media",
            reason=chain_kind if delivered > 0 else (outcomes[0].reason if outcomes else "qq_media_failed"),
            delivered_count=delivered,
            failed_count=failed,
            outcomes=outcomes,
        )

    @staticmethod
    def _resolve_timestamp(application: Any, explicit_now: datetime | None) -> datetime:
        if explicit_now is not None:
            return _ensure_utc(explicit_now)
        app_now = getattr(application, "now", None)
        if callable(app_now):
            try:
                val = app_now()
                if isinstance(val, datetime):
                    return _ensure_utc(val)
            except Exception:
                pass
        return datetime.now(timezone.utc)

    @staticmethod
    def _check_proactive_denied(application: Any, target_ctx: Any, at: datetime) -> bool:
        fn = application.proactive.proactive_denied
        try:
            return bool(fn(target_ctx, at=at))
        except TypeError:
            return bool(fn(target_ctx))

    @staticmethod
    async def _resolve_role_instruction(
        *,
        api: Any,
        application: Any,
        target_ctx: Any,
    ) -> str:
        controller = getattr(api, "controller", None)
        native_ext = getattr(controller, "native_extensions", None) if controller is not None else None
        persona_guard = getattr(native_ext, "persona_guard", None) if native_ext is not None else None
        if callable(persona_guard):
            try:
                persona = persona_guard(target_ctx.scope, target_ctx.role_binding)
                if inspect.isawaitable(persona):
                    persona = await persona
                if isinstance(persona, Mapping):
                    prompt = str(persona.get("prompt") or "").strip()
                    if prompt:
                        return prompt
            except Exception as exc:
                logger.warning("persona_guard() failed, trying contact_schedule fallback: %s", exc)

        schedule = getattr(application, "contact_schedule", None)
        latest_fn = getattr(schedule, "latest_conversation", None) if schedule is not None else None
        if callable(latest_fn):
            try:
                latest = latest_fn(target_ctx)
                if inspect.isawaitable(latest):
                    latest = await latest
                raw_prompt = _extract_field(latest, "role_instruction")
                if isinstance(raw_prompt, str) and raw_prompt.strip():
                    return raw_prompt.strip()
            except Exception as exc:
                logger.warning("contact_schedule.latest_conversation() fallback failed: %s", exc)

        return ""

    @staticmethod
    async def _resolve_automatic_origin(
        *,
        application: Any,
        target_ctx: Any,
        at: Any,
        fallback_role_instruction: str,
    ) -> tuple[dict[str, Any] | None, str]:
        """Resolve conversation-anchored `automatic_origin` and exact accepted `role_instruction`.

        Stock `private_companion v7.5.8+` requires an anchored `origin` with `batch_id` when
        `enable_llm_proactive_persona_judge` is enabled, and verifies
        `automatic_origin["role_hash"] == digest(role_instruction)`. Returns
        `(None, fallback_role_instruction)` gracefully whenever schedule APIs are absent,
        the conversation has 0 turns, or the accepted persona exceeds `MAX_ROLE_INSTRUCTION_CHARS`.
        """
        schedule = getattr(application, "contact_schedule", None) or getattr(
            getattr(application, "proactive", None), "schedule", None
        )
        if schedule is None:
            return None, fallback_role_instruction

        latest_fn = getattr(schedule, "latest_conversation", None)
        origin_fn = getattr(schedule, "_origin", None)
        if not callable(latest_fn) or not callable(origin_fn):
            return None, fallback_role_instruction

        try:
            latest = latest_fn(target_ctx)
            if inspect.isawaitable(latest):
                latest = await latest
            if latest is None:
                return None, fallback_role_instruction

            batch_id = _extract_field(latest, "batch_id", "turn_id")
            if batch_id is None or not str(batch_id).strip():
                return None, fallback_role_instruction

            origin_res = origin_fn(target_ctx, batch_id, at)
            if inspect.isawaitable(origin_res):
                origin_res = await origin_res
            if not isinstance(origin_res, (tuple, list)) or len(origin_res) < 2:
                return None, fallback_role_instruction

            origin_obj, latest_batch = origin_res[0], origin_res[1]
            if not isinstance(origin_obj, Mapping):
                return None, fallback_role_instruction
            origin_batch_id = origin_obj.get("batch_id")
            if origin_batch_id is None or not str(origin_batch_id).strip():
                return None, fallback_role_instruction

            accepted_role = _extract_field(latest_batch, "role_instruction")
            if not isinstance(accepted_role, str) or not accepted_role.strip():
                return None, fallback_role_instruction
            if len(accepted_role) > MAX_ROLE_INSTRUCTION_CHARS:
                logger.debug(
                    "Accepted batch role_instruction (%d chars) exceeds %d; falling back to unanchored contact.",
                    len(accepted_role),
                    MAX_ROLE_INSTRUCTION_CHARS,
                )
                return None, fallback_role_instruction

            # Preserve exact unmodified string so digest(role_instruction) == origin["role_hash"].
            return dict(origin_obj), accepted_role
        except Exception as exc:
            logger.debug(
                "Could not resolve private_companion automatic_origin (falling back to None): %s",
                exc,
            )
            return None, fallback_role_instruction

    async def _submit_via_path_1b(
        self,
        *,
        digest: Any,
        reason: str,
        platform_filter: str | None = None,
        include_url: bool = True,
        extra_context_note: str = "",
        share_copy_provider_id: str = "",
    ) -> ShareOutcome:
        """Standalone fallback using AstrBot Context.llm_generate + Context.send_message."""
        ctx = self.context
        if ctx is None or not callable(getattr(ctx, "send_message", None)):
            return ShareOutcome(
                accepted=False,
                channel="standalone",
                reason="astrbot_context_unavailable",
            )

        target_umos = [
            umo
            for umo in self.config.standalone_fallback_umos
            if self._matches_umo_platform_filter(umo, platform_filter)
        ]
        if not target_umos:
            return ShareOutcome(
                accepted=False,
                channel="standalone",
                reason=f"no_standalone_umo_for_platform:{_normalize_platform_filter(platform_filter) or 'all'}",
            )

        canonical_url = _digest_canonical_url(digest)

        outcomes: list[ShareTargetOutcome] = []
        delivered = 0
        failed = 0

        for umo in target_umos:
            redacted = redact_identifier(umo)
            try:
                text = await self._compose_standalone_message(
                    umo=umo,
                    digest=digest,
                    canonical_url=canonical_url,
                    reason=reason,
                    include_url=include_url,
                    extra_context_note=extra_context_note,
                    share_copy_provider_id=share_copy_provider_id,
                )
                chain = self._build_plain_chain(text)
                sent = await ctx.send_message(umo, chain)
                if sent is False:
                    failed += 1
                    outcomes.append(
                        ShareTargetOutcome(
                            target_redacted=redacted,
                            channel="standalone",
                            accepted=False,
                            reason="platform_not_found",
                        )
                    )
                else:
                    delivered += 1
                    outcomes.append(
                        ShareTargetOutcome(
                            target_redacted=redacted,
                            channel="standalone",
                            accepted=True,
                            reason="ok",
                        )
                    )
            except Exception as exc:
                logger.exception("Standalone Path 1B share failed for %s", redacted)
                failed += 1
                outcomes.append(
                    ShareTargetOutcome(
                        target_redacted=redacted,
                        channel="standalone",
                        accepted=False,
                        reason=f"standalone_error:{type(exc).__name__}",
                    )
                )

        return ShareOutcome(
            accepted=delivered > 0,
            channel="standalone",
            reason="ok" if delivered > 0 else (outcomes[0].reason if outcomes else "standalone_failed"),
            delivered_count=delivered,
            failed_count=failed,
            outcomes=outcomes,
        )

    async def _compose_standalone_message(
        self,
        *,
        umo: str,
        digest: Any,
        canonical_url: str,
        reason: str,
        include_url: bool = True,
        extra_context_note: str = "",
        share_copy_provider_id: str = "",
    ) -> str:
        platform_cn = _platform_cn_name(_digest_platform(digest))
        ctx = self.context
        llm_generate = getattr(ctx, "llm_generate", None)
        if callable(llm_generate):
            provider_id = await self._resolve_standalone_provider_id(
                umo,
                share_copy_provider_id=share_copy_provider_id,
            )
            if provider_id:
                url_rule = (
                    "并在末尾保留原链接。"
                    if include_url
                    else "无需在文案中重复附上链接。"
                )
                prompt = (
                    f"请根据以下已经看过的{platform_cn}作品信息，写一条自然、简短（80字以内）的中文分享消息，{url_rule}"
                    "不要编造未提及的内容。\n\n"
                    f"{digest.to_prompt_block(max_chars=1200)}"
                )
                if include_url:
                    prompt += f"\n链接：{canonical_url}"
                if reason.strip():
                    prompt += f"\n分享理由：{reason.strip()}"
                if extra_context_note.strip():
                    prompt += f"\n同步语境：{extra_context_note.strip()}"
                try:
                    resp = await llm_generate(
                        chat_provider_id=provider_id,
                        prompt=prompt,
                        system_prompt=f"你正在像朋友一样分享一条刚刷到的有趣{platform_cn}作品，语气自然简洁。",
                    )
                    generated = str(getattr(resp, "completion_text", None) or "").strip()
                    if generated:
                        if include_url and canonical_url not in generated:
                            generated = f"{generated}\n{canonical_url}"
                        return generated
                except Exception as exc:
                    logger.warning("Standalone llm_generate failed; falling back to template: %s", exc)

        media_id = _digest_media_id(digest)
        title = getattr(digest, "title_or_desc", "") or getattr(digest, "summary", "") or f"作品 {media_id}"
        author_name = str(getattr(digest, "author_name", "") or "")
        author = f"@{author_name} " if author_name else ""
        snippet = str(getattr(digest, "summary", "") or title)
        base = f"刚刷到一条挺有意思的{platform_cn}：{author}{snippet[:180]}"
        return f"{base}\n{canonical_url}" if include_url else base

    async def _resolve_standalone_provider_id(
        self,
        umo: str,
        *,
        share_copy_provider_id: str = "",
    ) -> str:
        """Resolve standalone share copy LLM via unified slot router (conversation model default, never vision-first)."""
        slot_val = (
            str(share_copy_provider_id or "").strip()
            or str(getattr(self.config, "share_copy_provider_id", "") or "").strip()
        )
        pid, _src = await self.resolve_slot_provider_id_async(
            slot_val,
            umo=umo,
            default_policy="conversation",
        )
        if pid:
            return pid
        # Last-resort fallback only when AstrBot has no active conversation provider
        if self.config.vision_provider_id:
            return self.config.vision_provider_id
        return ""

    @staticmethod
    def _build_plain_chain(text: str) -> Any:
        try:
            from astrbot.api.message_components import Plain
            from astrbot.core.message.message_event_result import MessageChain

            return MessageChain([Plain(text)])
        except ImportError:
            return {"type": "plain_chain", "text": text}

    @staticmethod
    def _build_video_chain(video_path: Path) -> Any:
        try:
            from astrbot.api.message_components import Video
            from astrbot.core.message.message_event_result import MessageChain

            return MessageChain([Video.fromFileSystem(str(video_path))])
        except ImportError:
            return {"type": "video_chain", "path": str(video_path)}

    @staticmethod
    def _build_images_chain(image_paths: Sequence[Path]) -> Any:
        try:
            from astrbot.api.message_components import Image
            from astrbot.core.message.message_event_result import MessageChain

            return MessageChain([Image.fromFileSystem(str(p)) for p in image_paths])
        except ImportError:
            return {"type": "images_chain", "paths": [str(p) for p in image_paths]}

    @staticmethod
    def _build_cover_and_text_chain(cover_path: Path, text: str) -> Any:
        try:
            from astrbot.api.message_components import Image, Plain
            from astrbot.core.message.message_event_result import MessageChain

            return MessageChain([Image.fromFileSystem(str(cover_path)), Plain(text)])
        except ImportError:
            return {"type": "cover_and_text_chain", "cover": str(cover_path), "text": text}

    # ------------------------------------------------------------------
    # Read-Only Role State Snapshot, Judge Route, Delivery Wait & W2/W3
    # ------------------------------------------------------------------

    @staticmethod
    def _safe_tzinfo(timezone_name: str = "Asia/Shanghai") -> tuple[str, Any]:
        tz_name = str(timezone_name or "Asia/Shanghai").strip() or "Asia/Shanghai"
        try:
            return tz_name, ZoneInfo(tz_name)
        except Exception:
            pass
        if tz_name != "Asia/Shanghai":
            try:
                return "Asia/Shanghai", ZoneInfo("Asia/Shanghai")
            except Exception:
                pass
        # Windows Python without `tzdata` package installed: preserve Asia/Shanghai UTC+8 offset
        return "Asia/Shanghai", timezone(timedelta(hours=8))

    @classmethod
    def _format_local_time_info(cls, at_utc: datetime, timezone_name: str = "Asia/Shanghai") -> dict[str, Any]:
        tz_name, zone = cls._safe_tzinfo(timezone_name)
        local_dt = _ensure_utc(at_utc).astimezone(zone)
        weekdays = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
        hour = local_dt.hour
        if 0 <= hour < 5:
            period = "凌晨"
        elif 5 <= hour < 8:
            period = "早晨"
        elif 8 <= hour < 12:
            period = "上午"
        elif 12 <= hour < 14:
            period = "中午"
        elif 14 <= hour < 18:
            period = "下午"
        elif 18 <= hour < 20:
            period = "傍晚"
        elif 20 <= hour < 23:
            period = "晚上"
        else:
            period = "深夜"
        return {
            "iso": local_dt.isoformat(timespec="minutes"),
            "timezone": tz_name,
            "weekday": weekdays[local_dt.weekday()],
            "hour": hour,
            "period": period,
        }

    def _resolve_primary_target(
        self,
        api: Any,
        user_id: str | None = None,
        *,
        prefer_platform: str = "aiocqhttp",
    ) -> tuple[str, Any, Any, Any] | None:
        """Resolve `(user_id, session, application, target_ctx)` for explicit or primary paired target."""
        resolve_ctx = getattr(api, "mobile_target_context", None)
        if not callable(resolve_ctx):
            return None

        candidates: list[str] = []
        if user_id and str(user_id).strip():
            candidates = [str(user_id).strip()]
        else:
            candidates = list(self.config.target_user_ids) or self._discover_pairing_targets(api)

        fallback_match: tuple[str, Any, Any, Any] | None = None
        for uid in candidates:
            try:
                triple = resolve_ctx(uid)
            except Exception:
                continue
            if not (isinstance(triple, tuple) and len(triple) == 3):
                continue
            session, application, target_ctx = triple
            if application is None or target_ctx is None:
                continue
            if user_id or not prefer_platform or self._matches_platform_filter(target_ctx, prefer_platform):
                return uid, session, application, target_ctx
            if fallback_match is None:
                fallback_match = (uid, session, application, target_ctx)
        return fallback_match

    @staticmethod
    async def _run_read_only(runtime: Any, func: Any) -> Any:
        """Execute a synchronous read-only routine off-loop inside `read_only_snapshot` when available."""
        def _wrapped() -> Any:
            ro_ctx = getattr(runtime, "read_only_snapshot", None) if runtime is not None else None
            if callable(ro_ctx):
                with ro_ctx():
                    return func()
            return func()

        run_async = getattr(runtime, "run_read_async", None) if runtime is not None else None
        if callable(run_async):
            return await run_async(_wrapped)
        return await asyncio.to_thread(_wrapped)

    def resolve_judge_provider_id(
        self,
        user_id: str | None = None,
        *,
        preferred_provider_id: str = "",
    ) -> str:
        """Resolve a lightweight AstrBot chat_provider_id for the role browse gate (sync)."""
        if preferred_provider_id and str(preferred_provider_id).strip():
            return str(preferred_provider_id).strip()

        api, _source, _version = self.discover_api()
        if api is not None:
            route_fn = getattr(api, "task_model_route", None)
            if callable(route_fn):
                uid = str(user_id or "").strip()
                if not uid:
                    resolved = self._resolve_primary_target(api)
                    uid = resolved[0] if resolved is not None else ""
                if uid:
                    for kind in ("proactive.judge", "proactive.plan", "role.state.maintain"):
                        try:
                            route = route_fn(uid, kind)
                        except Exception:
                            route = None
                        if isinstance(route, Mapping):
                            pid = str(route.get("provider") or route.get("fallback") or "").strip()
                            if pid:
                                return pid

        if self.config.vision_provider_id:
            return self.config.vision_provider_id

        ctx = self.context
        get_all = getattr(ctx, "get_all_providers", None) if ctx is not None else None
        if callable(get_all):
            try:
                for prov in get_all() or ():
                    meta = prov.meta() if callable(getattr(prov, "meta", None)) else None
                    pid = getattr(meta, "id", None)
                    if pid:
                        return str(pid)
            except Exception:
                pass
        return ""

    async def resolve_judge_provider_id_async(
        self,
        user_id: str | None = None,
        *,
        preferred_provider_id: str = "",
        umo: str = "",
    ) -> str:
        """Resolve a lightweight AstrBot chat_provider_id, falling back to active chat provider."""
        if preferred_provider_id and str(preferred_provider_id).strip():
            return str(preferred_provider_id).strip()

        # Check private_companion task route first
        api, _source, _version = self.discover_api()
        if api is not None:
            route_fn = getattr(api, "task_model_route", None)
            if callable(route_fn):
                uid = str(user_id or "").strip()
                if not uid:
                    resolved = self._resolve_primary_target(api)
                    uid = resolved[0] if resolved is not None else ""
                if uid:
                    for kind in ("proactive.judge", "proactive.plan", "role.state.maintain"):
                        try:
                            route = route_fn(uid, kind)
                        except Exception:
                            route = None
                        if isinstance(route, Mapping):
                            pid = str(route.get("provider") or route.get("fallback") or "").strip()
                            if pid:
                                return pid

        if self.config.vision_provider_id:
            return self.config.vision_provider_id

        ctx = self.context
        get_current = getattr(ctx, "get_current_chat_provider_id", None) if ctx is not None else None
        if callable(get_current):
            try:
                pid = await get_current(umo) if umo else await get_current("")
                if pid:
                    return str(pid)
            except Exception:
                pass

        return self.resolve_judge_provider_id(user_id=user_id, preferred_provider_id="")

    @staticmethod
    def _supports_readonly_context_api(api: Any) -> bool:
        return getattr(api, "readonly_context_api_version", None) == READONLY_CONTEXT_API_VERSION

    def _resolve_readonly_user_id(
        self,
        api: Any,
        *,
        user_id: str | None = None,
        prefer_platform: str = "aiocqhttp",
    ) -> tuple[str, tuple[str, Any, Any, Any] | None]:
        """Resolve primary private user_id plus optional internal target triple for fallback."""
        resolved = self._resolve_primary_target(
            api,
            user_id=user_id,
            prefer_platform=prefer_platform,
        )
        if resolved is not None:
            return resolved[0], resolved

        explicit_uid = str(user_id or "").strip()
        if explicit_uid:
            return explicit_uid, None

        for cid in self.config.target_user_ids:
            cleaned = str(cid or "").strip()
            if cleaned:
                return cleaned, None

        candidates_fn = getattr(api, "mobile_pairing_candidates", None)
        if callable(candidates_fn):
            try:
                for cid in candidates_fn() or ():
                    cleaned = str(cid or "").strip()
                    if cleaned:
                        return cleaned, None
            except Exception:
                pass
        return "", None

    @staticmethod
    def _safe_nonneg_int(value: Any, default: int = 0) -> int:
        if value is None or isinstance(value, bool):
            return default
        try:
            return max(0, int(value))
        except (TypeError, ValueError):
            try:
                fval = float(value)
                if fval == fval:
                    return max(0, int(fval))
            except (TypeError, ValueError):
                pass
            return default

    def _adapt_official_role_context_snapshot(
        self,
        raw: Mapping[str, Any],
        *,
        chosen_uid: str,
        version: str,
        fallback_now: datetime | None = None,
    ) -> RoleContextSnapshot | None:
        """Adapt a `companion.role-context-snapshot.v1` payload into `RoleContextSnapshot`."""
        if raw.get("schema") != ROLE_CONTEXT_SNAPSHOT_SCHEMA:
            return None
        raw_role_state = raw.get("role_state")
        raw_proactive = raw.get("proactive_status")
        if not isinstance(raw_role_state, Mapping) or not isinstance(raw_proactive, Mapping):
            return None

        captured_at_raw = str(raw.get("captured_at") or "").strip()
        at_utc: datetime | None = None
        if captured_at_raw:
            try:
                parsed = datetime.fromisoformat(captured_at_raw.replace("Z", "+00:00"))
                at_utc = _ensure_utc(parsed)
            except (ValueError, TypeError):
                at_utc = None
        if at_utc is None:
            at_utc = _ensure_utc(fallback_now) if isinstance(fallback_now, datetime) else datetime.now(timezone.utc)
        captured_at_iso = captured_at_raw or at_utc.isoformat(timespec="seconds")

        tz_name = str(raw.get("timezone") or "Asia/Shanghai").strip() or "Asia/Shanghai"
        raw_profile = raw.get("role_profile")
        role_profile: dict[str, str] = (
            {
                str(k): str(v).strip()
                for k, v in raw_profile.items()
                if isinstance(v, str) and v.strip()
            }
            if isinstance(raw_profile, Mapping)
            else {}
        )
        raw_sleep = raw.get("sleep_execution")
        sleep_execution = dict(raw_sleep) if isinstance(raw_sleep, Mapping) else None
        raw_lease = raw.get("life_lease")
        life_lease = dict(raw_lease) if isinstance(raw_lease, Mapping) else None

        chat_context: dict[str, Any] = {
            "foreground_busy": bool(raw_proactive.get("foreground_busy", False)),
            "proactive_denied": bool(raw_proactive.get("proactive_denied", False)),
            "proactive_policy_reason": str(raw_proactive.get("proactive_policy_reason") or ""),
            "quiet_hours_active": bool(raw_proactive.get("quiet_hours_active", False)),
            "quiet_window": str(raw_proactive.get("quiet_window") or ""),
            "companion_daily_used": self._safe_nonneg_int(raw_proactive.get("daily_used"), 0),
            "companion_daily_limit": self._safe_nonneg_int(raw_proactive.get("daily_limit"), 0),
            "last_input_at": raw_proactive.get("last_input_at"),
            "minutes_since_last_user_msg": raw_proactive.get("minutes_since_last_user_msg"),
            "unanswered_proactive_count": self._safe_nonneg_int(raw_proactive.get("unanswered_proactive_count"), 0),
            "unanswered_paused": bool(raw_proactive.get("unanswered_paused", False)),
            "share_channel_available": bool(raw_proactive.get("share_channel_available", True)),
            "recent_turns": [],
            "recent_self_utterances": [
                dict(item)
                for item in (raw.get("recent_self_utterances") or ())
                if isinstance(item, Mapping)
            ],
        }

        return RoleContextSnapshot(
            companion_connected=True,
            companion_version=version,
            target_user_id_redacted=redact_identifier(chosen_uid),
            target_user_id=chosen_uid,
            captured_at_iso=captured_at_iso,
            local_time=self._format_local_time_info(at_utc, tz_name),
            role_profile=role_profile,
            role_state=dict(raw_role_state),
            sleep_execution=sleep_execution,
            life_lease=life_lease,
            schedule_simulation_mode=str(raw.get("schedule_mode") or "orchestrated"),
            calendar_items=[
                dict(item)
                for item in (raw.get("calendar_items") or ())
                if isinstance(item, Mapping)
            ],
            active_activities=[
                dict(item)
                for item in (raw.get("active_activities") or ())
                if isinstance(item, Mapping)
            ],
            recent_life=[
                dict(item)
                for item in (raw.get("recent_life") or ())
                if isinstance(item, Mapping)
            ],
            chat_context=chat_context,
        )

    async def collect_role_context_snapshot(
        self,
        user_id: str | None = None,
        *,
        now: datetime | None = None,
    ) -> RoleContextSnapshot | None:
        """Read a strictly read-only, bounded snapshot of private_companion state for RoleBrowseGate."""
        api, _source, version = self.discover_api()
        if api is None:
            return None

        chosen_uid, resolved = self._resolve_readonly_user_id(
            api,
            user_id=user_id,
            prefer_platform="aiocqhttp",
        )

        # Prefer official `companion.readonly-context.v1` public extension API when available.
        get_snap_fn = getattr(api, "get_role_context_snapshot", None)
        if chosen_uid and self._supports_readonly_context_api(api) and callable(get_snap_fn):
            try:
                raw_snap = await get_snap_fn(
                    chosen_uid,
                    purpose=self.config.contact_purpose or "chat",
                    now=now,
                )
                if isinstance(raw_snap, Mapping):
                    adapted = self._adapt_official_role_context_snapshot(
                        raw_snap,
                        chosen_uid=chosen_uid,
                        version=version,
                        fallback_now=now,
                    )
                    if adapted is not None:
                        return adapted
                    logger.debug(
                        "Official get_role_context_snapshot returned unexpected schema/shape; falling back."
                    )
            except Exception as exc:
                logger.debug(
                    "Official get_role_context_snapshot failed (%s); falling back to legacy read-only path.",
                    exc,
                )

        if resolved is None:
            return None

        chosen_uid, _session, application, target_ctx = resolved
        at = self._resolve_timestamp(application, now)
        runtime = getattr(application, "runtime", None)

        deps_mod = self._import_v2_module(api, "sources.dependencies")
        validation_batch_fn = getattr(deps_mod, "validation_batch", None) if deps_mod is not None else None
        native_turns_mod = self._import_v2_module(api, "conversation.native_turns")
        foreground_busy_fn = (
            getattr(native_turns_mod, "foreground_busy", None) if native_turns_mod is not None else None
        )
        continuity_mod = self._import_v2_module(api, "role_work.state.continuity")
        read_utterances_fn = (
            getattr(continuity_mod, "read_recent_self_utterances", None)
            if continuity_mod is not None
            else None
        )
        role_profile_mod = self._import_v2_module(api, "role_profile.context")
        role_profile_cls = (
            getattr(role_profile_mod, "ConversationRoleProfileContext", None)
            if role_profile_mod is not None
            else None
        )
        refs_mod = self._import_v2_module(api, "foundation.refs")
        role_owner_cls = getattr(refs_mod, "RoleOwnerRef", None) if refs_mod is not None else None
        rw_models_mod = self._import_v2_module(api, "role_work.models")
        activity_state_enum = (
            getattr(rw_models_mod, "RoleActivityState", None) if rw_models_mod is not None else None
        )

        def _sync_collect() -> dict[str, Any]:
            vb_ctx = (
                validation_batch_fn(runtime, at)
                if callable(validation_batch_fn) and runtime is not None
                else nullcontext()
            )
            with vb_ctx:
                data: dict[str, Any] = {
                    "role_state": {"state": "unknown"},
                    "sleep_execution": None,
                    "life_lease": None,
                    "schedule_mode": "orchestrated",
                    "calendar_items": [],
                    "active_activities": [],
                    "recent_life": [],
                    "role_profile": {},
                    "chat_context": {},
                    "timezone_name": "Asia/Shanghai",
                }

                # 1. Live role_state + sleep_execution + life_lease (strictly read-only)
                role_state_svc = getattr(application, "role_state", None)
                state_settings: Mapping[str, Any] = {}
                if role_state_svc is not None:
                    settings_fn = getattr(role_state_svc, "settings", None)
                    if callable(settings_fn):
                        try:
                            raw_settings = settings_fn(target_ctx)
                            if isinstance(raw_settings, tuple) and raw_settings:
                                state_settings = raw_settings[0] if isinstance(raw_settings[0], Mapping) else {}
                            elif isinstance(raw_settings, Mapping):
                                state_settings = raw_settings
                        except Exception as exc:
                            logger.debug("role_state.settings() skipped: %s", exc)

                    read_fn = getattr(role_state_svc, "read", None)
                    if callable(read_fn):
                        raw_state = None
                        try:
                            raw_state = read_fn(target_ctx, at=at, injection=True)
                        except TypeError:
                            try:
                                raw_state = read_fn(target_ctx, at=at)
                            except Exception as exc:
                                logger.debug("role_state.read() fallback skipped: %s", exc)
                        except Exception as exc:
                            logger.debug("role_state.read() skipped: %s", exc)

                        if isinstance(raw_state, Mapping):
                            rs_out: dict[str, Any] = {
                                "state": str(raw_state.get("state") or "unknown"),
                                "revision": raw_state.get("revision", 0),
                            }
                            updated_at = raw_state.get("updated_at")
                            if isinstance(updated_at, str) and updated_at.strip():
                                rs_out["updated_at"] = updated_at
                                try:
                                    upd_dt = datetime.fromisoformat(updated_at.replace("Z", "+00:00"))
                                    if upd_dt.tzinfo is None:
                                        upd_dt = upd_dt.replace(tzinfo=timezone.utc)
                                    rs_out["age_minutes"] = max(
                                        0, int(round((at - upd_dt.astimezone(timezone.utc)).total_seconds() / 60.0))
                                    )
                                except (ValueError, TypeError):
                                    pass

                            values = raw_state.get("values")
                            if isinstance(values, Mapping):
                                if isinstance(values.get("energy"), int):
                                    rs_out["energy"] = values["energy"]
                                for field_name in (
                                    "hunger",
                                    "hunger_level",
                                    "health",
                                    "health_level",
                                    "sleep",
                                    "sleep_level",
                                    "busy",
                                    "busy_level",
                                    "location",
                                    "room_category",
                                    "outing_kind",
                                    "presence",
                                    "online_mode",
                                ):
                                    val = values.get(field_name)
                                    if isinstance(val, str) and val.strip():
                                        rs_out[field_name] = val.strip()[:120]
                                mood_val = values.get("mood")
                                if isinstance(mood_val, str) and mood_val.strip():
                                    rs_out["mood"] = mood_val.strip()[:120]
                                elif isinstance(mood_val, Mapping):
                                    desc = mood_val.get("description")
                                    if isinstance(desc, str) and desc.strip():
                                        rs_out["mood"] = desc.strip()[:120]
                                    axes = mood_val.get("axes")
                                    if isinstance(axes, Mapping) and axes:
                                        rs_out["mood_axes"] = {
                                            str(k): round(float(v), 2)
                                            for k, v in axes.items()
                                            if isinstance(v, (int, float)) and not isinstance(v, bool)
                                        }
                                conds = []
                                for item in values.get("conditions") or ():
                                    if isinstance(item, Mapping):
                                        text = str(item.get("text") or "").strip()[:120]
                                        if text:
                                            conds.append(
                                                {
                                                    "kind": str(item.get("kind") or "other"),
                                                    "text": text,
                                                }
                                            )
                                if conds:
                                    rs_out["conditions"] = conds[:4]

                            data["role_state"] = rs_out

                            sleep_exec = raw_state.get("sleep_execution")
                            if isinstance(sleep_exec, Mapping):
                                data["sleep_execution"] = {
                                    k: sleep_exec[k]
                                    for k in (
                                        "state",
                                        "kind",
                                        "timezone",
                                        "started_at",
                                        "planned_wake_at",
                                        "ended_at",
                                        "slept_minutes",
                                        "target_minutes",
                                        "awake_minutes",
                                        "sleep_pressure",
                                        "sleep_debt_minutes",
                                        "wake_until",
                                    )
                                    if k in sleep_exec
                                }
                                if isinstance(sleep_exec.get("timezone"), str) and sleep_exec["timezone"].strip():
                                    data["timezone_name"] = sleep_exec["timezone"].strip()

                            lease = raw_state.get("life_lease") or raw_state.get("active_episode")
                            if isinstance(lease, Mapping) and lease.get("activity"):
                                data["life_lease"] = dict(lease)

                # Fallback public snapshot for life_lease on hosts where role_state is disabled
                if data["life_lease"] is None:
                    snap_fn = getattr(api, "get_companion_snapshot", None)
                    if callable(snap_fn):
                        try:
                            cont_snap = snap_fn(context=target_ctx, now=at)
                            if isinstance(cont_snap, Mapping):
                                lease = cont_snap.get("life_lease") or cont_snap.get("active_episode")
                                if isinstance(lease, Mapping) and lease.get("activity"):
                                    data["life_lease"] = dict(lease)
                        except Exception:
                            pass

                # 2. Calendar occurrences (role_plan, commitment, user_report)
                schedule_mode = str(state_settings.get("schedule_simulation_mode") or "orchestrated").strip()
                data["schedule_mode"] = schedule_mode
                calendar_svc = getattr(application, "calendar", None)
                cal_enabled = state_settings.get("calendar_enabled", True) if state_settings else True
                if calendar_svc is not None and cal_enabled and callable(getattr(calendar_svc, "occurrences", None)):
                    if schedule_mode == "continuous":
                        cal_start, cal_end = at - timedelta(hours=1), at + timedelta(hours=12)
                    else:
                        cal_start, cal_end = at - timedelta(hours=2), at + timedelta(hours=4)
                    try:
                        occ = calendar_svc.occurrences(target_ctx, start=cal_start, end=cal_end)
                        raw_items = occ.get("items", ()) if isinstance(occ, Mapping) else ()
                        parsed_cal: list[dict[str, Any]] = []
                        for item in raw_items:
                            if not isinstance(item, Mapping):
                                continue
                            kind = str(item.get("kind") or "")
                            state_v = str(item.get("state") or "")
                            if state_v == "cancelled":
                                continue
                            if kind in ("role_plan", "commitment") and state_v != "accepted":
                                continue
                            planning = item.get("planning") if isinstance(item.get("planning"), Mapping) else {}
                            entry: dict[str, Any] = {
                                "id": str(item.get("id") or "")[:64],
                                "kind": kind,
                                "state": state_v,
                                "title": str(item.get("title") or "").strip()[:100],
                                "start": str(item.get("start") or ""),
                                "end": str(item.get("end") or ""),
                            }
                            detail = str(item.get("detail") or "").strip()[:120]
                            if detail:
                                entry["detail"] = detail
                            presence = str(item.get("presence") or "").strip()[:16]
                            if presence:
                                entry["presence"] = presence
                            interruptibility = str(planning.get("interruptibility") or "").strip()
                            if interruptibility:
                                entry["interruptibility"] = interruptibility
                            if planning.get("fixed") is True:
                                entry["fixed"] = True
                            parsed_cal.append(entry)
                            if len(parsed_cal) >= 10:
                                break
                        data["calendar_items"] = parsed_cal
                    except Exception as exc:
                        logger.debug("calendar.occurrences() skipped: %s", exc)

                # 3. Active role_life activities (window + role-wide) & recent life highlights
                seen_act_ids: set[str] = set()
                active_acts: list[dict[str, Any]] = []
                if role_state_svc is not None and callable(getattr(role_state_svc, "activity_context", None)):
                    try:
                        act_ctx = role_state_svc.activity_context(target_ctx)
                        for item in (act_ctx.get("items") or ()) if isinstance(act_ctx, Mapping) else ():
                            if not isinstance(item, Mapping):
                                continue
                            st = str(item.get("state") or "").lower()
                            if st not in ("active", "paused"):
                                continue
                            aid = str(item.get("id") or "")
                            if aid and aid in seen_act_ids:
                                continue
                            if aid:
                                seen_act_ids.add(aid)
                            active_acts.append(
                                {
                                    "id": aid[:64],
                                    "state": st,
                                    "kind": str(item.get("kind") or "activity"),
                                    "description": str(item.get("description") or "").strip()[:120],
                                    "started_at": str(item.get("started_at") or ""),
                                    "due_at": item.get("due_at"),
                                    "scope_origin": "window",
                                }
                            )
                    except Exception as exc:
                        logger.debug("role_state.activity_context() skipped: %s", exc)

                role_life_svc = getattr(application, "role_life", None)
                if (
                    role_life_svc is not None
                    and role_owner_cls is not None
                    and activity_state_enum is not None
                    and callable(getattr(role_life_svc, "recent_activities_for_role", None))
                ):
                    try:
                        scope = getattr(target_ctx, "scope", None)
                        role_obj = getattr(getattr(target_ctx, "role_binding", None), "role", None)
                        if scope is not None and role_obj is not None:
                            owner = role_owner_cls(
                                scope.installation_id,
                                scope.bot_id,
                                role_obj.subject_id,
                            )
                            role_acts = role_life_svc.recent_activities_for_role(
                                owner,
                                state=activity_state_enum.ACTIVE,
                                since=at - timedelta(hours=24),
                                limit=8,
                            )
                            for act in role_acts or ():
                                aid = str(getattr(act, "activity_id", "") or "")
                                if aid and aid in seen_act_ids:
                                    continue
                                if aid:
                                    seen_act_ids.add(aid)
                                work = getattr(act, "work", None)
                                due = getattr(work, "due_at", None) if work is not None else None
                                active_acts.append(
                                    {
                                        "id": aid[:64],
                                        "state": str(getattr(getattr(act, "state", None), "value", "active")),
                                        "kind": str(getattr(work, "kind", None) or "activity"),
                                        "description": str(getattr(act, "description", "") or "").strip()[:120],
                                        "started_at": (
                                            act.started_at.isoformat()
                                            if isinstance(getattr(act, "started_at", None), datetime)
                                            else ""
                                        ),
                                        "due_at": due.isoformat() if isinstance(due, datetime) else None,
                                        "scope_origin": "role",
                                    }
                                )
                    except Exception as exc:
                        logger.debug("role_life.recent_activities_for_role() skipped: %s", exc)
                data["active_activities"] = active_acts[:6]

                life_ctx_svc = getattr(application, "life_context", None)
                if life_ctx_svc is not None and callable(getattr(life_ctx_svc, "candidates", None)):
                    try:
                        cand = life_ctx_svc.candidates(target_ctx, at)
                        recent_items: list[dict[str, Any]] = []
                        for variants in getattr(cand, "variants", ())[:4]:
                            if not variants:
                                continue
                            raw_payload = getattr(variants[0], "payload", "")
                            try:
                                p_obj = json.loads(raw_payload)
                            except Exception:
                                continue
                            if not isinstance(p_obj, Mapping):
                                continue
                            entry = {"kind": str(p_obj.get("kind") or "")}
                            for k in ("state", "description", "summary", "local_date"):
                                v = p_obj.get(k)
                                if isinstance(v, str) and v.strip():
                                    entry[k] = v.strip()[:120]
                            if len(entry) > 1:
                                recent_items.append(entry)
                            if len(recent_items) >= 3:
                                break
                        data["recent_life"] = recent_items
                    except Exception as exc:
                        logger.debug("life_context.candidates() skipped: %s", exc)

                # 4. Proactive policy, quiet hours, daily budget, active chat, recent turns
                chat: dict[str, Any] = {
                    "foreground_busy": False,
                    "proactive_denied": False,
                    "proactive_policy_reason": "",
                    "quiet_hours_active": False,
                    "quiet_window": "",
                    "share_channel_available": True,
                    "companion_daily_used": 0,
                    "companion_daily_limit": 0,
                    "last_input_at": None,
                    "minutes_since_last_user_msg": None,
                    "unanswered_proactive_count": 0,
                    "unanswered_paused": False,
                    "recent_turns": [],
                    "recent_self_utterances": [],
                }

                if callable(foreground_busy_fn) and runtime is not None:
                    try:
                        chat["foreground_busy"] = bool(
                            foreground_busy_fn(runtime, target_ctx, at=at, role_wide=True)
                        )
                    except TypeError:
                        try:
                            chat["foreground_busy"] = bool(foreground_busy_fn(runtime, target_ctx, at=at))
                        except Exception:
                            pass
                    except Exception:
                        pass

                proactive_svc = getattr(application, "proactive", None)
                prefs = None
                if proactive_svc is not None:
                    if callable(getattr(proactive_svc, "proactive_denied", None)):
                        try:
                            chat["proactive_denied"] = self._check_proactive_denied(
                                application, target_ctx, at
                            )
                        except Exception:
                            pass

                    prefs_svc = getattr(proactive_svc, "preferences", None)
                    if prefs_svc is not None and callable(getattr(prefs_svc, "read", None)):
                        try:
                            prefs_out = prefs_svc.read(target_ctx, observed_at=at)
                            if getattr(prefs_out, "is_success", False):
                                prefs = prefs_out.unwrap()
                            elif not hasattr(prefs_out, "is_success") and prefs_out is not None:
                                prefs = prefs_out
                        except Exception as exc:
                            logger.debug("proactive.preferences.read() skipped: %s", exc)

                    if prefs is not None:
                        pvals = getattr(prefs, "values", {}) or {}
                        q_tz = str(pvals.get("quiet_timezone") or "").strip()
                        if q_tz:
                            data["timezone_name"] = q_tz
                        if pvals.get("quiet_enabled"):
                            qs = str(pvals.get("quiet_start") or "")
                            qe = str(pvals.get("quiet_end") or "")
                            if qs and qe:
                                chat["quiet_window"] = f"{qs}-{qe}"

                        reason_fn = getattr(prefs, "reason", None)
                        purpose_reason = ""
                        if callable(reason_fn):
                            try:
                                purpose_reason = str(reason_fn(self.config.contact_purpose) or "")
                            except Exception:
                                purpose_reason = ""

                        if purpose_reason == "proactive_quiet_hours":
                            chat["quiet_hours_active"] = True
                        if purpose_reason:
                            chat["proactive_policy_reason"] = purpose_reason
                        else:
                            master_fn = getattr(prefs, "master_disabled", None)
                            auto_fn = getattr(prefs, "automatic_reason", None)
                            if callable(master_fn) and master_fn():
                                chat["proactive_policy_reason"] = "proactive_disabled"
                            elif callable(auto_fn):
                                auto_r = auto_fn()
                                if auto_r:
                                    chat["proactive_policy_reason"] = str(auto_r)

                        budget_svc = getattr(proactive_svc, "budget", None)
                        if budget_svc is not None and callable(getattr(budget_svc, "delivery_usage", None)):
                            try:
                                usage_doc = budget_svc.delivery_usage(target_ctx, prefs, at)
                                sess_doc = usage_doc.get("session", {}) if isinstance(usage_doc, Mapping) else {}
                                chat["companion_daily_used"] = int(sess_doc.get("used") or 0)
                                chat["companion_daily_limit"] = int(sess_doc.get("limit") or 0)
                            except Exception as exc:
                                logger.debug("proactive.budget.delivery_usage() skipped: %s", exc)

                bg_hist = getattr(application, "background_history", None) or getattr(
                    proactive_svc, "history", None
                )
                if bg_hist is not None:
                    inter_fn = getattr(bg_hist, "interaction", None)
                    if callable(inter_fn):
                        try:
                            inter = inter_fn(target_ctx, at, action="proactive.contact")
                            if isinstance(inter, Mapping):
                                last_in = inter.get("last_input_at")
                                if isinstance(last_in, str) and last_in.strip():
                                    chat["last_input_at"] = last_in.strip()
                                    try:
                                        in_dt = datetime.fromisoformat(last_in.strip().replace("Z", "+00:00"))
                                        if in_dt.tzinfo is None:
                                            in_dt = in_dt.replace(tzinfo=timezone.utc)
                                        chat["minutes_since_last_user_msg"] = max(
                                            0, int(round((at - in_dt.astimezone(timezone.utc)).total_seconds() / 60.0))
                                        )
                                    except (ValueError, TypeError):
                                        pass
                                unanswered = int(inter.get("contacts_since_last_input") or 0)
                                chat["unanswered_proactive_count"] = unanswered
                                if prefs is not None and callable(getattr(prefs, "unanswered_paused", None)):
                                    chat["unanswered_paused"] = bool(prefs.unanswered_paused(unanswered))
                        except Exception as exc:
                            logger.debug("background_history.interaction() skipped: %s", exc)

                    conv_hist = getattr(bg_hist, "conversation", None)
                    if (
                        conv_hist is not None
                        and callable(getattr(conv_hist, "capture", None))
                        and callable(getattr(conv_hist, "read", None))
                    ):
                        try:
                            snap = conv_hist.capture(
                                target_ctx, at, limit=6, max_chars=1200, action="proactive.contact"
                            )
                            items = conv_hist.read(snap, target_ctx, at, action="proactive.contact")
                            turns: list[dict[str, str]] = []
                            for msg in list(items or ())[-4:]:
                                if not isinstance(msg, Mapping):
                                    continue
                                txt = " ".join(str(msg.get("text") or "").split())[:140]
                                if not txt:
                                    continue
                                turns.append(
                                    {
                                        "role": str(msg.get("role") or "unknown"),
                                        "at": str(msg.get("received_at") or msg.get("delivered_at") or ""),
                                        "text": txt,
                                    }
                                )
                            chat["recent_turns"] = turns
                        except Exception as exc:
                            logger.debug("background_history.conversation read skipped: %s", exc)

                if callable(read_utterances_fn) and runtime is not None:
                    try:
                        utterances = read_utterances_fn(runtime, target_ctx, now=at, limit=4)
                        chat["recent_self_utterances"] = [
                            {
                                "at": str(u.get("at") or ""),
                                "scope_kind": str(u.get("scope_kind") or "private"),
                                "text": str(u.get("text") or "")[:120],
                            }
                            for u in (utterances or ())
                            if isinstance(u, Mapping) and str(u.get("text") or "").strip()
                        ]
                    except Exception:
                        pass

                chat["share_channel_available"] = not (
                    chat["proactive_denied"]
                    or bool(chat["proactive_policy_reason"])
                    or chat["quiet_hours_active"]
                    or chat["unanswered_paused"]
                    or (
                        chat["companion_daily_limit"] > 0
                        and chat["companion_daily_used"] >= chat["companion_daily_limit"]
                    )
                )
                data["chat_context"] = chat

                # 5. Structured RoleProfile (compact, ~150 tokens)
                if role_profile_cls is not None and runtime is not None:
                    try:
                        prof_snap = role_profile_cls(runtime).capture(target_ctx, at)
                        fields = prof_snap.get("fields", {}) if isinstance(prof_snap, Mapping) else {}
                        if isinstance(fields, Mapping):
                            compact_profile: dict[str, str] = {}
                            for key, cap in (
                                ("name", 40),
                                ("occupation", 80),
                                ("personality", 140),
                                ("daily_habits", 140),
                                ("hobbies", 140),
                                ("scenes", 100),
                                ("boundaries", 100),
                                ("worldview_adaptation", 40),
                            ):
                                val = " ".join(str(fields.get(key) or "").split()).strip()
                                if val:
                                    compact_profile[key] = val[:cap]
                            data["role_profile"] = compact_profile
                    except Exception as exc:
                        logger.debug("RoleProfile capture skipped: %s", exc)

                return data

        collected = await self._run_read_only(runtime, _sync_collect)

        # Fallback persona excerpt ONLY when structured RoleProfile is empty
        role_profile: dict[str, str] = dict(collected.get("role_profile") or {})
        if not role_profile:
            try:
                raw_instr = await self._resolve_role_instruction(
                    api=api,
                    application=application,
                    target_ctx=target_ctx,
                )
                excerpt = " ".join(str(raw_instr or "").split())[:600]
                if excerpt:
                    role_profile["persona_excerpt"] = excerpt
            except Exception:
                pass

        return RoleContextSnapshot(
            companion_connected=True,
            companion_version=version,
            target_user_id_redacted=redact_identifier(chosen_uid),
            target_user_id=chosen_uid,
            captured_at_iso=at.isoformat(timespec="seconds"),
            local_time=self._format_local_time_info(at, collected.get("timezone_name", "Asia/Shanghai")),
            role_profile=role_profile,
            role_state=dict(collected.get("role_state") or {}),
            sleep_execution=collected.get("sleep_execution"),
            life_lease=collected.get("life_lease"),
            schedule_simulation_mode=str(collected.get("schedule_mode") or "orchestrated"),
            calendar_items=list(collected.get("calendar_items") or ()),
            active_activities=list(collected.get("active_activities") or ()),
            recent_life=list(collected.get("recent_life") or ()),
            chat_context=dict(collected.get("chat_context") or {}),
        )

    async def get_latest_user_input_at(
        self,
        user_id: str | None = None,
        *,
        now: datetime | None = None,
    ) -> str | None:
        """Read the latest observed private user message ISO timestamp (for mid-queue abort)."""
        api, _source, _version = self.discover_api()
        if api is None:
            return None
        resolved = self._resolve_primary_target(api, user_id=user_id, prefer_platform="aiocqhttp")
        if resolved is None:
            return None
        _uid, _session, application, target_ctx = resolved
        at = self._resolve_timestamp(application, now)
        runtime = getattr(application, "runtime", None)
        proactive_svc = getattr(application, "proactive", None)
        bg_hist = getattr(application, "background_history", None) or getattr(
            proactive_svc, "history", None
        )
        if bg_hist is None:
            return None

        def _read_latest() -> str | None:
            latest_fn = getattr(bg_hist, "latest_observed_input", None)
            if callable(latest_fn):
                try:
                    info = latest_fn(target_ctx, at, action="proactive.contact", by_admission=True)
                    if isinstance(info, Mapping) and info.get("last_input_at"):
                        return str(info["last_input_at"]).strip()
                except Exception:
                    pass
            inter_fn = getattr(bg_hist, "interaction", None)
            if callable(inter_fn):
                try:
                    info = inter_fn(target_ctx, at, action="proactive.contact")
                    if isinstance(info, Mapping) and info.get("last_input_at"):
                        return str(info["last_input_at"]).strip()
                except Exception:
                    pass
            return None

        try:
            return await self._run_read_only(runtime, _read_latest)
        except Exception as exc:
            logger.debug("get_latest_user_input_at failed: %s", exc)
            return None

    async def wait_for_companion_delivery(
        self,
        user_id: str | None,
        contact_id: str,
        *,
        timeout_s: float = 35.0,
        poll_interval_s: float = 0.5,
    ) -> DeliveryWaitResult:
        """Poll read-only proactive_contacts + background_deliveries until delivered/skipped/failed.

        Guarantees zero orphan QQ video/card attachments when private_companion skips a contact
        asynchronously (e.g. PersonaJudge rejection) or fails platform send.
        """
        cid = str(contact_id or "").strip()
        if not cid:
            return DeliveryWaitResult(
                status="unavailable",
                delivered=False,
                contact_id="",
                reason="missing_contact_id",
            )

        api, _source, _version = self.discover_api()
        if api is None:
            return DeliveryWaitResult(
                status="unavailable",
                delivered=False,
                contact_id=cid,
                reason="private_companion_unavailable",
            )

        chosen_uid, resolved = self._resolve_readonly_user_id(
            api,
            user_id=user_id,
            prefer_platform="aiocqhttp",
        )
        application = None
        if resolved is not None:
            application = resolved[2]
        else:
            controller = getattr(api, "controller", None)
            session = getattr(controller, "session", None) or getattr(controller, "last_session", None)
            application = getattr(session, "application", None)

        runtime = getattr(application, "runtime", None) if application is not None else None
        started = time.monotonic()
        max_wait = max(0.2, float(timeout_s))
        poll_gap = max(0.05, min(2.0, float(poll_interval_s)))
        deadline = started + max_wait

        # Prefer official `companion.readonly-context.v1` public extension API when available.
        get_status_fn = getattr(api, "get_proactive_contact_status", None)
        if chosen_uid and self._supports_readonly_context_api(api) and callable(get_status_fn):
            use_legacy_fallback = False
            last_state = ""
            last_judge = ""
            while True:
                try:
                    resp = await get_status_fn(chosen_uid, cid)
                except Exception as exc:
                    logger.debug(
                        "Official get_proactive_contact_status failed for %s (%s); falling back.",
                        cid,
                        exc,
                    )
                    use_legacy_fallback = True
                    break

                if not (
                    isinstance(resp, Mapping)
                    and resp.get("schema") == PROACTIVE_CONTACT_STATUS_SCHEMA
                    and isinstance(resp.get("status"), str)
                ):
                    logger.debug(
                        "Official get_proactive_contact_status returned unexpected shape for %s; falling back.",
                        cid,
                    )
                    use_legacy_fallback = True
                    break

                elapsed = round(max(0.0, time.monotonic() - started), 3)
                status_val = str(resp.get("status") or "").strip().lower()
                reason_val = str(resp.get("reason") or status_val or "").strip()
                delivery_state = str(resp.get("delivery_state") or "").strip()
                judge_decision = str(resp.get("judge_decision") or "").strip()
                if delivery_state:
                    last_state = delivery_state
                if judge_decision:
                    last_judge = judge_decision

                if status_val == "delivered" or resp.get("delivered") is True:
                    return DeliveryWaitResult(
                        status="delivered",
                        delivered=True,
                        contact_id=cid,
                        reason=reason_val or "delivered",
                        delivery_state=delivery_state or "delivered",
                        judge_decision=judge_decision or "send",
                        elapsed_s=elapsed,
                    )
                if status_val == "skipped":
                    return DeliveryWaitResult(
                        status="skipped",
                        delivered=False,
                        contact_id=cid,
                        reason=reason_val or "companion_skipped",
                        delivery_state=delivery_state or "skipped",
                        judge_decision=judge_decision or "drop",
                        elapsed_s=elapsed,
                    )
                if status_val == "failed":
                    return DeliveryWaitResult(
                        status="failed",
                        delivered=False,
                        contact_id=cid,
                        reason=reason_val or "failed",
                        delivery_state=delivery_state or "failed",
                        judge_decision=judge_decision,
                        elapsed_s=elapsed,
                    )
                if status_val == "unavailable":
                    if runtime is not None:
                        use_legacy_fallback = True
                        break
                    return DeliveryWaitResult(
                        status="unavailable",
                        delivered=False,
                        contact_id=cid,
                        reason=reason_val or "companion_unavailable",
                        delivery_state=delivery_state,
                        judge_decision=judge_decision,
                        elapsed_s=elapsed,
                    )
                if status_val not in ("pending", "not_found"):
                    use_legacy_fallback = True
                    break

                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return DeliveryWaitResult(
                        status="timeout",
                        delivered=False,
                        contact_id=cid,
                        reason="delivery_wait_timeout",
                        delivery_state=last_state or "pending",
                        judge_decision=last_judge,
                        elapsed_s=round(max(0.0, time.monotonic() - started), 3),
                    )
                await asyncio.sleep(min(poll_gap, remaining))

            if not use_legacy_fallback:
                return DeliveryWaitResult(
                    status="timeout",
                    delivered=False,
                    contact_id=cid,
                    reason="delivery_wait_timeout",
                    delivery_state=last_state or "pending",
                    judge_decision=last_judge,
                    elapsed_s=round(max(0.0, time.monotonic() - started), 3),
                )

        if runtime is None:
            return DeliveryWaitResult(
                status="unavailable",
                delivered=False,
                contact_id=cid,
                reason="companion_runtime_unavailable",
            )

        def _probe_once() -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
            contact_row_dict: dict[str, Any] | None = None
            delivery_rows: list[dict[str, Any]] = []

            ro_ctx = getattr(runtime, "read_only_snapshot", None)
            if callable(ro_ctx):
                with ro_ctx() as conn:
                    if conn is not None and callable(getattr(conn, "execute", None)):
                        c_row = conn.execute(
                            "SELECT record_json, body FROM proactive_contacts WHERE contact_id = ?",
                            (cid,),
                        ).fetchone()
                        if c_row is not None:
                            contact_row_dict = {
                                "record_json": c_row["record_json"],
                                "body": c_row["body"],
                            }
                        d_rows = conn.execute(
                            """SELECT state, reason, delivered_at FROM background_deliveries
                               WHERE owner = 'proactive.contact'
                                 AND json_extract(request_json, '$.source_ref') = ?
                               ORDER BY rowid ASC""",
                            (cid,),
                        ).fetchall()
                        for r in d_rows:
                            delivery_rows.append(
                                {
                                    "state": str(r["state"] or ""),
                                    "reason": str(r["reason"] or ""),
                                    "delivered_at": r["delivered_at"],
                                }
                            )
                        return contact_row_dict, delivery_rows

            read_one = getattr(runtime, "read_one", None)
            read_all = getattr(runtime, "read_all", None)
            if callable(read_one):
                c_row = read_one(
                    "SELECT record_json, body FROM proactive_contacts WHERE contact_id = ?",
                    (cid,),
                )
                if c_row is not None:
                    contact_row_dict = {
                        "record_json": c_row["record_json"],
                        "body": c_row["body"],
                    }
            if callable(read_all):
                d_rows = read_all(
                    """SELECT state, reason, delivered_at FROM background_deliveries
                       WHERE owner = 'proactive.contact'
                         AND json_extract(request_json, '$.source_ref') = ?
                       ORDER BY rowid ASC""",
                    (cid,),
                )
                for r in d_rows or ():
                    delivery_rows.append(
                        {
                            "state": str(r["state"] or ""),
                            "reason": str(r["reason"] or ""),
                            "delivered_at": r["delivered_at"],
                        }
                    )
            return contact_row_dict, delivery_rows

        run_async = getattr(runtime, "run_read_async", None)
        terminal_fail_states = frozenset({"failed", "cancelled", "expired", "dead_letter"})

        while True:
            try:
                if callable(run_async):
                    contact_row, deliveries = await run_async(_probe_once)
                else:
                    contact_row, deliveries = await asyncio.to_thread(_probe_once)
            except Exception as exc:
                logger.debug("wait_for_companion_delivery probe error for %s: %s", cid, exc)
                contact_row, deliveries = None, []

            elapsed = round(max(0.0, time.monotonic() - started), 3)
            judge_decision = ""

            if contact_row is not None:
                raw_json = contact_row.get("record_json")
                doc: dict[str, Any] = {}
                if isinstance(raw_json, str) and raw_json.strip():
                    try:
                        parsed = json.loads(raw_json)
                        if isinstance(parsed, dict):
                            doc = parsed
                    except json.JSONDecodeError:
                        doc = {}
                elif isinstance(raw_json, Mapping):
                    doc = dict(raw_json)

                decision_val = str(doc.get("decision") or "").strip().lower()
                judge_obj = doc.get("judge") if isinstance(doc.get("judge"), Mapping) else {}
                judge_decision = str(judge_obj.get("decision") or "")
                judge_state = str(judge_obj.get("state") or "").strip().lower()

                if decision_val == "skip" or (
                    judge_state == "resolved" and judge_obj.get("allowed") is False
                ):
                    skip_reason = str(
                        doc.get("skip_reason")
                        or judge_obj.get("reason")
                        or "companion_skipped"
                    )
                    return DeliveryWaitResult(
                        status="skipped",
                        delivered=False,
                        contact_id=cid,
                        reason=skip_reason,
                        delivery_state="skipped",
                        judge_decision=judge_decision or "drop",
                        elapsed_s=elapsed,
                    )

            if deliveries:
                states = [str(d.get("state") or "").strip().lower() for d in deliveries]
                if any(st == "delivered" for st in states):
                    return DeliveryWaitResult(
                        status="delivered",
                        delivered=True,
                        contact_id=cid,
                        reason="delivered",
                        delivery_state="delivered",
                        judge_decision=judge_decision or "send",
                        elapsed_s=elapsed,
                    )
                if all(st in terminal_fail_states for st in states):
                    fail_reason = next(
                        (str(d.get("reason") or "") for d in deliveries if str(d.get("reason") or "").strip()),
                        states[-1],
                    )
                    return DeliveryWaitResult(
                        status="failed",
                        delivered=False,
                        contact_id=cid,
                        reason=fail_reason,
                        delivery_state=states[-1],
                        judge_decision=judge_decision,
                        elapsed_s=elapsed,
                    )

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                last_state = str(deliveries[-1].get("state") or "") if deliveries else ""
                return DeliveryWaitResult(
                    status="timeout",
                    delivered=False,
                    contact_id=cid,
                    reason="delivery_wait_timeout",
                    delivery_state=last_state or "pending",
                    judge_decision=judge_decision,
                    elapsed_s=round(max(0.0, time.monotonic() - started), 3),
                )
            await asyncio.sleep(min(poll_gap, remaining))

    @staticmethod
    def should_promote_to_companion_life(
        digest: Any,
        *,
        shared: bool = False,
        min_score: float = DEFAULT_MIN_PROMOTE_SCORE,
        soft_score_gate: bool = False,
        hysteresis_ratio: float = 0.2,
    ) -> tuple[bool, str]:
        return should_promote_to_companion_life(
            digest,
            shared=shared,
            min_score=min_score,
            soft_score_gate=soft_score_gate,
            hysteresis_ratio=hysteresis_ratio,
        )

    @staticmethod
    async def _safe_record_gate_audit(
        store: Any,
        media_key: str,
        *,
        gate: str,
        decision: str,
        reason: str,
        inputs: Mapping[str, Any] | None = None,
    ) -> None:
        if store is None:
            return
        fn = getattr(store, "record_gate_audit", None)
        if not callable(fn):
            return
        try:
            res = fn(
                media_key,
                gate=gate,
                decision=decision,
                reason=reason,
                inputs=dict(inputs or {}),
            )
            if inspect.isawaitable(res):
                await res
        except Exception as exc:
            logger.debug("record_gate_audit skipped (%s/%s): %s", gate, decision, exc)

    _COMPANION_ACTIVITY_PREFIXES: tuple[str, ...] = ("video-watch-", "video-comment-")

    def _count_combined_role_life_today(
        self,
        *,
        role_life: Any,
        owner: Any,
        state_enum: Any,
        day_start_utc: datetime,
    ) -> int:
        """Count BOTH `video-watch-` and `video-comment-` completed activities since local midnight."""
        recent_fn = getattr(role_life, "recent_activities_for_role", None)
        list_fn = getattr(role_life, "activities_for_role", None)
        if callable(recent_fn):
            recent = recent_fn(
                owner,
                state=state_enum.COMPLETED,
                since=day_start_utc,
                limit=100,
            )
            return sum(
                1
                for item in (recent or ())
                if str(getattr(item, "activity_id", "")).startswith(self._COMPANION_ACTIVITY_PREFIXES)
            )
        if callable(list_fn):
            all_acts = list_fn(owner, state=state_enum.COMPLETED, limit=150)
            return sum(
                1
                for item in (all_acts or ())
                if str(getattr(item, "activity_id", "")).startswith(self._COMPANION_ACTIVITY_PREFIXES)
                and isinstance(getattr(item, "updated_at", None), datetime)
                and _ensure_utc(item.updated_at) >= day_start_utc
            )
        return 0

    async def _resolve_role_timezone_name(
        self,
        *,
        api: Any = None,
        application: Any = None,
        target_ctx: Any = None,
        user_id: str | None = None,
        at: datetime | None = None,
    ) -> str:
        """Resolve the active role's real IANA timezone, falling back to Asia/Shanghai only if absent."""
        # 1. Direct attributes on target_ctx / role object
        role_obj = getattr(getattr(target_ctx, "role_binding", None), "role", None)
        for obj in (target_ctx, role_obj):
            if obj is None:
                continue
            for attr in ("timezone", "role_timezone", "timezone_name", "quiet_timezone"):
                cand = getattr(obj, attr, None)
                if isinstance(cand, str) and cand.strip():
                    return cand.strip()

        # 2. Official companion.readonly-context.v1 snapshot when available
        if api is not None and self._supports_readonly_context_api(api):
            get_snap_fn = getattr(api, "get_role_context_snapshot", None)
            chosen_uid = str(user_id or "").strip()
            if not chosen_uid and target_ctx is not None:
                chosen_uid = str(getattr(target_ctx, "user_id", "") or "").strip()
            if chosen_uid and callable(get_snap_fn):
                try:
                    raw_snap = await get_snap_fn(
                        chosen_uid,
                        purpose=self.config.contact_purpose or "chat",
                        now=at,
                    )
                    if isinstance(raw_snap, Mapping):
                        tz_val = str(raw_snap.get("timezone") or "").strip()
                        if tz_val:
                            return tz_val
                except Exception as exc:
                    logger.debug("Timezone probe via official snapshot skipped: %s", exc)

        # 3. Lightweight proactive preferences / runtime state probe
        if application is not None and target_ctx is not None:
            def _probe_sync() -> str:
                proactive_svc = getattr(application, "proactive", None)
                prefs_svc = getattr(proactive_svc, "preferences", None)
                if prefs_svc is not None and callable(getattr(prefs_svc, "read", None)):
                    try:
                        prefs_out = prefs_svc.read(target_ctx, observed_at=at or datetime.now(timezone.utc))
                        prefs = (
                            prefs_out.unwrap()
                            if getattr(prefs_out, "is_success", False)
                            else (prefs_out if not hasattr(prefs_out, "is_success") else None)
                        )
                        pvals = getattr(prefs, "values", {}) if prefs is not None else {}
                        if isinstance(pvals, Mapping):
                            for key in ("role_timezone", "quiet_timezone", "timezone"):
                                cand = str(pvals.get(key) or "").strip()
                                if cand:
                                    return cand
                    except Exception:
                        pass
                runtime = getattr(application, "runtime", None)
                if runtime is not None and callable(getattr(runtime, "read_role_state", None)):
                    try:
                        raw_state = runtime.read_role_state(target_ctx)
                        if isinstance(raw_state, Mapping):
                            sleep_exec = raw_state.get("sleep_execution")
                            if isinstance(sleep_exec, Mapping):
                                cand = str(sleep_exec.get("timezone") or "").strip()
                                if cand:
                                    return cand
                            cand = str(raw_state.get("timezone") or "").strip()
                            if cand:
                                return cand
                    except Exception:
                        pass
                return ""

            try:
                found = await asyncio.to_thread(_probe_sync)
                if found:
                    return found
            except Exception:
                pass

        return "Asia/Shanghai"

    def discover_memory_companion_bridge(self) -> Any | None:
        """Discover active `astrbot_plugin_memory_companion` bridge for standalone fallback writes."""
        getter = getattr(self.context, "get_registered_star", None)
        if callable(getter):
            for name in ("astrbot_plugin_memory_companion", "memory_companion"):
                try:
                    meta = getter(name)
                except Exception:
                    continue
                star = getattr(meta, "star_cls", None) if meta is not None else None
                for cand in (getattr(star, "memory_companion", None), star):
                    if cand is not None and callable(getattr(cand, "record_persona_life", None)):
                        return cand

        list_stars = getattr(self.context, "get_all_stars", None)
        if callable(list_stars):
            try:
                for meta in list_stars() or ():
                    star = getattr(meta, "star_cls", None)
                    for cand in (getattr(star, "memory_companion", None), star):
                        if cand is not None and callable(getattr(cand, "record_persona_life", None)):
                            return cand
            except Exception:
                pass
        return None

    async def _fallback_record_to_memory_companion(
        self,
        *,
        content: str,
        external_event_id: str,
        activity_id: str,
        platform: str,
        tags: list[str],
        importance: float,
        metadata: dict[str, Any],
        cap: int,
        at: datetime,
        user_id: str | None = None,
    ) -> tuple[bool, str | None, str]:
        """Fallback direct write to `memory_companion.record_persona_life` when private_companion is absent.

        Enforces local-day daily cap and passes idempotent ``external_event_id`` so repeated
        calls never create duplicate entries.
        Returns ``(pushed, memory_id, status)``.
        """
        mc_bridge = self.discover_memory_companion_bridge()
        if mc_bridge is None:
            return False, None, "companion_unavailable"

        _tz_label, zone = self._safe_tzinfo("Asia/Shanghai")
        local_day_iso = at.astimezone(zone).date().isoformat()
        ctx_key = "standalone_memory_companion"

        stale_keys = [k for k in self._daily_companion_writes if k[1] != local_day_iso]
        for k in stale_keys:
            self._daily_companion_writes.pop(k, None)
        if cap == 0:
            return False, None, "cap_disabled"
        in_proc_ids = self._daily_companion_writes.get((ctx_key, local_day_iso), set())
        if activity_id in in_proc_ids:
            return False, None, "already_recorded"
        if not is_unlimited_cap(cap) and len(in_proc_ids) >= cap:
            return False, None, "daily_cap_reached"

        meta_out = dict(metadata)
        meta_out["external_event_id"] = external_event_id
        meta_out["idempotency_key"] = external_event_id
        try:
            pushed_id = await mc_bridge.record_persona_life(
                content=content[:1000],
                scope="private" if user_id else "unknown",
                visibility="bot_self",
                user_id=str(user_id or "").strip(),
                platform=platform,
                session_id="video_watch:standalone",
                occurred_at=at.isoformat(timespec="seconds"),
                tags=list(tags),
                importance=float(importance),
                confidence=0.85,
                external_event_id=external_event_id,
                idempotency_key=external_event_id,
                source_plugin="astrbot_plugin_video_watch",
                metadata=meta_out,
            )
            if pushed_id:
                self._record_unified_companion_write(ctx_key, local_day_iso, activity_id)
                return True, str(pushed_id), "memory_companion_direct"
            return False, None, "memory_companion_empty"
        except Exception as exc:
            logger.debug("Standalone memory_companion direct write failed softly: %s", exc)
            return False, None, f"memory_companion_error:{type(exc).__name__}"

    async def _check_unified_companion_write_cap(
        self,
        *,
        api: Any,
        application: Any,
        target_ctx: Any,
        activity_id: str,
        cap: int,
        at: datetime,
        timezone_name: str = "",
    ) -> tuple[str, str, str]:
        """Enforce one unified local-day cap across W2 (`MemoryPushPort`) AND W3 (`role_life`).

        Returns `(status, ctx_key, local_day_iso)` where `status` is one of:
        - `"allowed"`
        - `"cap_disabled"`
        - `"already_recorded"`
        - `"daily_cap_reached"`
        """
        role_obj = getattr(getattr(target_ctx, "role_binding", None), "role", None)
        role_id = str(getattr(role_obj, "subject_id", "") or "")
        ctx_key = str(getattr(target_ctx, "key", "") or role_id or "default")
        eff_tz = timezone_name or await self._resolve_role_timezone_name(
            api=api,
            application=application,
            target_ctx=target_ctx,
            at=at,
        )
        _tz_label, zone = self._safe_tzinfo(eff_tz)
        local_day = at.astimezone(zone).date()
        local_day_iso = local_day.isoformat()

        if cap == 0:
            return "cap_disabled", ctx_key, local_day_iso

        # Prune stale day keys in memory
        stale_keys = [k for k in self._daily_companion_writes if k[1] != local_day_iso]
        for k in stale_keys:
            self._daily_companion_writes.pop(k, None)

        in_proc_ids = self._daily_companion_writes.get((ctx_key, local_day_iso), set())
        if activity_id in in_proc_ids:
            return "already_recorded", ctx_key, local_day_iso

        role_life = getattr(application, "role_life", None)
        w3_count = 0
        if role_life is not None:
            rw_models = self._import_v2_module(api, "role_work.models")
            refs_mod = self._import_v2_module(api, "foundation.refs")
            state_enum = getattr(rw_models, "RoleActivityState", None) if rw_models is not None else None
            owner_cls = getattr(refs_mod, "RoleOwnerRef", None) if refs_mod is not None else None
            scope = getattr(target_ctx, "scope", None)
            if state_enum is not None and owner_cls is not None and scope is not None and role_id:
                day_start_utc = datetime(
                    local_day.year, local_day.month, local_day.day, tzinfo=zone
                ).astimezone(timezone.utc)

                def _probe_role_life() -> tuple[bool, int]:
                    owner = owner_cls(scope.installation_id, scope.bot_id, role_id)
                    if callable(getattr(role_life, "activity", None)):
                        try:
                            if role_life.activity(activity_id, owner=owner) is not None:
                                return True, 0
                        except KeyError:
                            pass
                    cnt = self._count_combined_role_life_today(
                        role_life=role_life,
                        owner=owner,
                        state_enum=state_enum,
                        day_start_utc=day_start_utc,
                    )
                    return False, cnt

                try:
                    exists, w3_count = await asyncio.to_thread(_probe_role_life)
                    if exists:
                        return "already_recorded", ctx_key, local_day_iso
                except Exception as exc:
                    logger.debug("Unified W2/W3 role_life cap probe skipped: %s", exc)

        combined_today = max(w3_count, len(in_proc_ids))
        if not is_unlimited_cap(cap) and combined_today >= cap:
            return "daily_cap_reached", ctx_key, local_day_iso
        return "allowed", ctx_key, local_day_iso

    def _record_unified_companion_write(self, ctx_key: str, local_day_iso: str, activity_id: str) -> None:
        bucket = self._daily_companion_writes.setdefault((ctx_key, local_day_iso), set())
        bucket.add(activity_id)

    async def record_watch_to_companion(
        self,
        digest: Any,
        *,
        silent: bool = True,
        shared: bool | None = None,
        min_promote_score: float | None = None,
        daily_activity_cap: int = 2,
        user_id: str | None = None,
        now: datetime | None = None,
        soft_score_gate: bool | None = None,
        hysteresis_ratio: float = 0.2,
        store: Any = None,
        source_tag: str | None = None,
        owner_recommended: bool = False,
    ) -> dict[str, Any]:
        """Record a watched video into private_companion via W2 (MemoryPushPort) + W3 (RoleActivity work=None).

        Issue #23: W3 checkpoint and W2 content carry ONLY objective metadata (platform / title /
        author / source label / tags / link) behind an explicit third-party boundary marker, and
        NEVER the video's plot summary, so private_companion memory never mistakes a watched
        video's storyline for the character's own lived experience.

        Fail-open always: errors never disrupt video browsing or sharing.
        - Enforces Promotion Gate (`should_promote_to_companion_life`) before writing W2/W3.
        - Supports opt-in `soft_score_gate` hysteresis (lower W2 importance `0.22` on soft-promotion)
          and structured `gate_audit` persistence whenever `store` is supplied.
        - Enforces a unified local-day `daily_activity_cap` across BOTH W2 and W3 (combining
          video watches and Bilibili comment interactions).
        """
        is_shared = (not bool(silent)) if shared is None else bool(shared)
        eff_min_score = (
            float(min_promote_score)
            if min_promote_score is not None
            else float(getattr(self.config, "min_promote_score", DEFAULT_MIN_PROMOTE_SCORE))
        )
        eff_soft_gate = (
            bool(soft_score_gate)
            if soft_score_gate is not None
            else bool(getattr(self.config, "promote_score_soft_mode", False))
        )

        platform = _digest_platform(digest)
        media_id = _digest_media_id(digest)
        audit_media_key = (
            str(getattr(digest, "media_key", "") or "").strip()
            or (f"{platform}:{media_id}" if media_id else f"{platform}:unknown")
        )

        result: dict[str, Any] = {
            "ok": False,
            "silent": bool(silent),
            "promoted": False,
            "soft_promoted": False,
            "promote_reason": "",
            "w2_pushed": False,
            "w2_memory_id": None,
            "w2_importance": None,
            "w3_recorded": False,
            "w3_status": "skipped",
            "w3_activity_id": "",
        }
        promote_ok, promote_reason = should_promote_to_companion_life(
            digest,
            shared=is_shared,
            min_score=eff_min_score,
            soft_score_gate=eff_soft_gate,
            hysteresis_ratio=hysteresis_ratio,
        )
        is_soft_promoted = bool(
            promote_ok and promote_reason.startswith("soft_promoted_below_threshold")
        )
        result["promoted"] = promote_ok
        result["soft_promoted"] = is_soft_promoted
        result["promote_reason"] = promote_reason

        audit_inputs: dict[str, Any] = {
            "self_score": getattr(digest, "self_score", None) if digest is not None else None,
            "min_score": eff_min_score,
            "shared": is_shared,
            "silent": bool(silent),
            "soft_score_gate": eff_soft_gate,
            "confidence": str(getattr(digest, "confidence", "") or "") if digest is not None else "",
            "is_pure_ad": bool(getattr(digest, "is_pure_ad", False)) if digest is not None else False,
            "cacheable": bool(getattr(digest, "cacheable", True)) if digest is not None else False,
        }
        if not promote_ok:
            await self._safe_record_gate_audit(
                store,
                audit_media_key,
                gate="companion_promote",
                decision="rejected",
                reason=promote_reason,
                inputs=audit_inputs,
            )
            result["w3_status"] = f"promotion_blocked:{promote_reason}"
            return result
        if is_soft_promoted:
            await self._safe_record_gate_audit(
                store,
                audit_media_key,
                gate="companion_promote",
                decision="soft_promoted",
                reason=promote_reason,
                inputs=audit_inputs,
            )

        cap = parse_cap_int(daily_activity_cap, 2, min_positive=0)
        if cap == 0:
            result["w3_status"] = "cap_disabled"
            return result

        platform_cn = _platform_cn_name(platform)
        media_key = f"{platform}:{media_id}" if media_id else f"{platform}:unknown"
        author = " ".join(str(getattr(digest, "author_name", "") or "").split())[:60]
        title = " ".join(str(getattr(digest, "title_or_desc", "") or "").split())[:90]
        taste_reason = " ".join(str(getattr(digest, "taste_reason", "") or "").split())[:120]
        canonical_url = _digest_canonical_url(digest)
        eff_source_tag = (
            str(source_tag or "").strip()
            or str(getattr(digest, "source_tag", "") or "").strip()
            or str(getattr(digest, "source_channel", "") or "").strip()
        )[:80]
        is_owner_recommended = bool(owner_recommended) or is_owner_recommended_source(eff_source_tag)
        source_label = watch_source_label(eff_source_tag, owner_recommended=is_owner_recommended)
        raw_tags = getattr(digest, "tags", None) or ()
        tag_list = [
            " ".join(str(t).split()).lstrip("#")[:20]
            for t in (raw_tags if isinstance(raw_tags, (list, tuple)) else ())
            if str(t or "").strip()
        ][:5]

        mode_label = "自己随手刷了" if silent else "刷到并分享了"
        # Issue #23: never fall back to the plot summary for the headline
        headline = title or (f"{author}的{platform_cn}视频" if author else f"一条{platform_cn}视频")
        description = f"{mode_label}一条{platform_cn}视频：{headline}"[:160]
        checkpoint = build_watch_w3_checkpoint(
            platform_cn=platform_cn,
            headline=headline,
            author=author,
            source_label=source_label,
            tags=tag_list,
            canonical_url=canonical_url,
        )
        w2_content = build_watch_w2_content(
            description=description,
            platform_cn=platform_cn,
            headline=headline,
            author=author,
            source_label=source_label,
            taste_reason=taste_reason,
        )
        boundary_meta: list[tuple[str, object]] = [
            ("source", "watched"),
            ("detail_level", "title_only"),
            ("experience_boundary", WATCH_EXPERIENCE_BOUNDARY),
            ("source_tag", eff_source_tag),
        ]
        if is_owner_recommended:
            boundary_meta.append(("owner_recommended", True))
        boundary_tags: tuple[str, ...] = ("third_party_watched",) + (
            ("owner_recommended",) if is_owner_recommended else ()
        )
        result["source_tag"] = eff_source_tag
        result["owner_recommended"] = is_owner_recommended
        w2_importance = 0.22 if is_soft_promoted else (0.38 if silent else 0.44)
        result["w2_importance"] = w2_importance

        api, _source, _version = self.discover_api()
        resolved = (
            self._resolve_primary_target(api, user_id=user_id, prefer_platform="aiocqhttp")
            if api is not None
            else None
        )
        if api is None or resolved is None:
            # Standalone fallback: direct idempotent write to memory_companion when private_companion is absent
            fallback_at = _ensure_utc(now) if isinstance(now, datetime) else datetime.now(timezone.utc)
            ext_id = f"video_watch:{media_key}"
            fb_activity_id = f"video-watch-{_sha256_hex(f'standalone:{media_key}')[:24]}"
            fb_meta: dict[str, Any] = {
                "event_type": "video_watch",
                "action_label": "刷视频",
                "video_platform": platform,
                "media_key": media_key,
                "silent_browse": bool(silent),
            }
            if is_soft_promoted:
                fb_meta["soft_promoted"] = True
            if taste_reason:
                fb_meta["taste_reason"] = taste_reason
            if author:
                fb_meta["author"] = author
            for b_key, b_val in boundary_meta:
                fb_meta[b_key] = b_val
            pushed, mem_id, fb_status = await self._fallback_record_to_memory_companion(
                content=w2_content,
                external_event_id=ext_id,
                activity_id=fb_activity_id,
                platform=platform,
                tags=["video_watch", platform, "persona_life", *boundary_tags],
                importance=w2_importance,
                metadata=fb_meta,
                cap=cap,
                at=fallback_at,
                user_id=user_id,
            )
            if pushed:
                result["w2_pushed"] = True
                result["w2_memory_id"] = mem_id
                result["w2_backend"] = "memory_companion_direct"
                result["w3_status"] = "companion_unavailable" if api is None else "target_unavailable"
                result["ok"] = True
            elif fb_status in ("already_recorded", "daily_cap_reached"):
                result["w3_status"] = fb_status
                result["ok"] = fb_status == "already_recorded"
            else:
                result["w3_status"] = "companion_unavailable" if api is None else "target_unavailable"
            return result

        _uid, _session, application, target_ctx = resolved
        at = self._resolve_timestamp(application, now)
        role_tz_name = await self._resolve_role_timezone_name(
            api=api,
            application=application,
            target_ctx=target_ctx,
            user_id=_uid,
            at=at,
        )

        role_obj_pre = getattr(getattr(target_ctx, "role_binding", None), "role", None)
        role_id_pre = str(getattr(role_obj_pre, "subject_id", "") or "")
        ctx_key_pre = str(getattr(target_ctx, "key", "") or role_id_pre or "default")
        activity_id = f"video-watch-{_sha256_hex(f'{ctx_key_pre}:{media_key}')[:24]}"
        result["w3_activity_id"] = activity_id

        # Unified W2 + W3 daily cap & idempotency check BEFORE pushing W2 or W3
        cap_status, cap_ctx_key, local_day_iso = await self._check_unified_companion_write_cap(
            api=api,
            application=application,
            target_ctx=target_ctx,
            activity_id=activity_id,
            cap=cap,
            at=at,
            timezone_name=role_tz_name,
        )
        if cap_status != "allowed":
            result["w3_status"] = cap_status
            result["ok"] = cap_status == "already_recorded"
            return result

        # ---- W2: MemoryPushPort (PUSH_PERSONA_LIFE, fail-open) ----
        mem_push_port = getattr(application, "memory_push", None)
        if mem_push_port is None:
            for child in ("journal_writer", "proactive"):
                nested = getattr(application, child, None)
                cand = getattr(nested, "memory_push", None) if nested is not None else None
                if callable(getattr(cand, "push", None)):
                    mem_push_port = cand
                    break

        if mem_push_port is not None and callable(getattr(mem_push_port, "push", None)):
            mp_mod = self._import_v2_module(api, "capabilities.memory_push")
            if mp_mod is not None:
                try:
                    record_cls = getattr(mp_mod, "MemoryPushRecord")
                    push_fn = getattr(mp_mod, "push_memory")
                    id_fn = getattr(mp_mod, "push_memory_id")
                    kind_life = getattr(mp_mod, "PUSH_PERSONA_LIFE", "persona_life")

                    scope = getattr(target_ctx, "scope", None)
                    role_obj = getattr(getattr(target_ctx, "role_binding", None), "role", None)
                    role_anchor = (
                        str(getattr(role_obj, "subject_id", "") or "")
                        or str(getattr(target_ctx, "key", "") or "default")
                    )
                    plat_name = str(getattr(scope, "platform", "") or "")
                    meta_items: list[tuple[str, object]] = [
                        ("event_type", "video_watch"),
                        ("action_label", "刷视频"),
                        ("video_platform", platform),
                        ("media_key", media_key),
                        ("silent_browse", bool(silent)),
                    ]
                    if is_soft_promoted:
                        meta_items.append(("soft_promoted", True))
                    if taste_reason:
                        meta_items.append(("taste_reason", taste_reason))
                    if author:
                        meta_items.append(("author", author))
                    if role_anchor:
                        meta_items.append(("role_id", role_anchor))
                    meta_items.extend(boundary_meta)

                    exec_mod = self._import_v2_module(api, "execution.models")
                    task_ctx_cls = getattr(exec_mod, "TaskContext", None) if exec_mod is not None else None
                    push_ctx = (
                        target_ctx
                        if (task_ctx_cls is None or isinstance(target_ctx, task_ctx_cls))
                        else None
                    )
                    mem_content = w2_content[:1000]
                    record = record_cls(
                        memory_id=id_fn(kind_life, "video_watch", role_anchor, media_key),
                        content=mem_content,
                        kind=kind_life,
                        scope="unknown",
                        session_id="private_companion_v2:video_watch",
                        platform=plat_name,
                        occurred_at=at.isoformat(timespec="seconds"),
                        tags=("video_watch", platform, "persona_life", *boundary_tags),
                        metadata=tuple(meta_items),
                        confidence=0.85,
                        importance=w2_importance,
                        context=push_ctx,
                        visibility="bot_self",
                    )
                    pushed_id = await push_fn(mem_push_port, record)
                    if pushed_id:
                        result["w2_pushed"] = True
                        result["w2_memory_id"] = pushed_id
                except Exception as exc:
                    logger.debug("W2 MemoryPushPort write-back skipped: %s", exc)

        # ---- W3: Native RoleActivity(work=None) -> COMPLETED (rate-capped) ----
        role_life = getattr(application, "role_life", None)
        if cap == 0:
            result["w3_status"] = "cap_disabled"
        elif role_life is None:
            result["w3_status"] = "role_life_unavailable"
        else:
            rw_models = self._import_v2_module(api, "role_work.models")
            refs_mod = self._import_v2_module(api, "foundation.refs")
            if rw_models is None or refs_mod is None:
                result["w3_status"] = "v2_models_unavailable"
            else:
                activity_cls = getattr(rw_models, "RoleActivity", None)
                state_enum = getattr(rw_models, "RoleActivityState", None)
                owner_cls = getattr(refs_mod, "RoleOwnerRef", None)
                scope = getattr(target_ctx, "scope", None)
                role_obj = getattr(getattr(target_ctx, "role_binding", None), "role", None)
                role_id = str(getattr(role_obj, "subject_id", "") or "")
                ctx_key = str(getattr(target_ctx, "key", "") or role_id or "default")

                if activity_cls is None or state_enum is None or owner_cls is None or scope is None or not role_id:
                    result["w3_status"] = "role_identity_unavailable"
                else:
                    _tz_label, zone = self._safe_tzinfo(role_tz_name)
                    local_day = at.astimezone(zone).date()
                    day_start_utc = datetime(
                        local_day.year, local_day.month, local_day.day, tzinfo=zone
                    ).astimezone(timezone.utc)

                    activity_id = f"video-watch-{_sha256_hex(f'{ctx_key}:{media_key}')[:24]}"
                    result["w3_activity_id"] = activity_id

                    def _write_w3_sync() -> str:
                        owner = owner_cls(scope.installation_id, scope.bot_id, role_id)
                        # Idempotency check
                        if callable(getattr(role_life, "activity", None)):
                            try:
                                existing = role_life.activity(activity_id, owner=owner)
                                if existing is not None:
                                    return "already_recorded"
                            except KeyError:
                                pass

                        # Persistent combined daily cap check (watch + comment)
                        if not is_unlimited_cap(cap):
                            today_count = self._count_combined_role_life_today(
                                role_life=role_life,
                                owner=owner,
                                state_enum=state_enum,
                                day_start_utc=day_start_utc,
                            )
                            if today_count >= cap:
                                return "daily_cap_reached"

                        started_at = at - timedelta(seconds=30)
                        act = activity_cls(
                            activity_id=activity_id,
                            role_id=role_id,
                            scope=scope,
                            started_at=started_at,
                            state=state_enum.ACTIVE,
                            description=description,
                            checkpoint="",
                            work=None,
                        )
                        role_life.add_activity(act)
                        role_life.transition_activity(
                            activity_id,
                            owner=act.owner,
                            expected_revision=1,
                            state=state_enum.COMPLETED,
                            operation_id=f"{activity_id}:completed",
                            checkpoint=checkpoint,
                            observed_at=at,
                        )
                        notify_fn = getattr(application, "notify", None)
                        if callable(notify_fn):
                            try:
                                notify_fn()
                            except Exception:
                                pass
                        return "recorded"

                    try:
                        w3_status = await asyncio.to_thread(_write_w3_sync)
                        result["w3_status"] = w3_status
                        result["w3_recorded"] = w3_status == "recorded"
                    except Exception as exc:
                        logger.debug("W3 RoleActivity write-back skipped: %s", exc)
                        result["w3_status"] = f"error:{type(exc).__name__}"

        if result["w2_pushed"] or result["w3_recorded"]:
            self._record_unified_companion_write(cap_ctx_key, local_day_iso, activity_id)
        result["ok"] = bool(result["w2_pushed"] or result["w3_recorded"] or result["w3_status"] == "already_recorded")
        return result

    async def resolve_role_instruction(self, user_id: str | None = None) -> str:
        """Public helper returning the active character's persona prompt from private_companion (or '')."""
        api, _source, _version = self.discover_api()
        if api is None:
            return ""
        resolved = self._resolve_primary_target(api, user_id=user_id, prefer_platform="aiocqhttp")
        if resolved is None:
            return ""
        _uid, _session, application, target_ctx = resolved
        try:
            return str(
                await self._resolve_role_instruction(
                    api=api,
                    application=application,
                    target_ctx=target_ctx,
                )
                or ""
            ).strip()
        except Exception as exc:
            logger.debug("resolve_role_instruction failed: %s", exc)
            return ""

    async def record_comment_interaction_to_companion(
        self,
        item: Any,
        reply_text: str,
        *,
        daily_activity_cap: int = 2,
        user_id: str | None = None,
        now: datetime | None = None,
        umo: str = "",
        bound_user_label: str = "",
    ) -> dict[str, Any]:
        """Fail-open W2/W3 write-back recording a notable Bilibili or Douyin comment @/reply interaction.

        When `umo` or `bound_user_label` identifies a paired private companion user, writes W2
        under `scope="private"` + `session_id=resolved_umo` instead of `unknown/bot_self`.
        Issue #22: auto-detects `item.platform == "douyin"` (`DouyinCommentInboxItem`) and switches
        to Douyin labels, event types and an isolated idempotency key namespace (Bilibili items keep
        their exact legacy ids/keys for full backward compatibility).
        """
        result: dict[str, Any] = {
            "ok": False,
            "w2_pushed": False,
            "w2_memory_id": None,
            "w2_scope": "unknown",
            "w2_session_id": "private_companion_v2:video_watch",
            "w2_visibility": "bot_self",
            "w3_recorded": False,
            "w3_status": "skipped",
            "w3_activity_id": "",
        }
        cap = parse_cap_int(daily_activity_cap, 2, min_positive=0)
        if cap == 0:
            result["w3_status"] = "cap_disabled"
            return result

        is_douyin = str(getattr(item, "platform", "bilibili") or "bilibili").strip().lower() == "douyin"
        comment_platform = "douyin" if is_douyin else "bilibili"
        plat_cn = "抖音" if is_douyin else "B站"
        event_type = "douyin_comment_reply" if is_douyin else "bili_comment_reply"
        action_label = "抖音评论互动" if is_douyin else "B站评论互动"
        id_ns = "douyin_comment" if is_douyin else "bili_comment"
        if is_douyin:
            rpid = str(
                getattr(item, "cid", "") or getattr(item, "item_key", "") or getattr(item, "notice_id", "") or ""
            ).strip()
            act_key = f"douyin:{rpid}"
        else:
            rpid = str(getattr(item, "rpid", "") or "")
            act_key = rpid
        feed_kind = str(getattr(item, "feed_kind", "at") or "at")
        sender_name = " ".join(str(getattr(item, "sender_name", "") or "网友").split())[:40]
        title = " ".join(
            str(getattr(item, "title", "") or getattr(item, "aweme_title", "") or "").split()
        )[:80]
        incoming = " ".join(str(getattr(item, "content", "") or "").split())[:180]
        reply_clean = " ".join(str(reply_text or "").split())[:180]
        action_word = "@了自己" if feed_kind == "at" else "回复了自己"
        where = f"《{title}》{plat_cn}评论区" if (title and is_douyin) else (
            f"《{title}》评论区" if title else f"{plat_cn}评论区"
        )
        description = f"在{where}回复了{sender_name}的互动"[:160]
        checkpoint = f"{sender_name}在{where}{action_word}：“{incoming}”，我回复了：“{reply_clean}”"[:800]

        api, _source, _version = self.discover_api()
        cleaned_umo = str(umo or "").strip()
        cleaned_label = " ".join(str(bound_user_label or "").split()).strip()[:48]
        eff_uid = str(user_id or "").strip()
        if not eff_uid and cleaned_umo:
            eff_uid = cleaned_umo.rsplit(":", 1)[-1].strip() if ":" in cleaned_umo else cleaned_umo

        resolved = (
            self._resolve_primary_target(
                api,
                user_id=eff_uid or None,
                prefer_platform="aiocqhttp",
            )
            if api is not None
            else None
        )
        if api is None or resolved is None:
            fallback_at = _ensure_utc(now) if isinstance(now, datetime) else datetime.now(timezone.utc)
            ext_id = f"video_watch:{id_ns}:{rpid or 'unknown'}"
            fb_activity_id = f"video-comment-{_sha256_hex(f'standalone:{act_key}')[:24]}"
            pushed, mem_id, fb_status = await self._fallback_record_to_memory_companion(
                content=f"{description}。{checkpoint}",
                external_event_id=ext_id,
                activity_id=fb_activity_id,
                platform=comment_platform,
                tags=["video_watch", comment_platform, "comment_interact", "persona_life"],
                importance=0.40,
                metadata={
                    "event_type": event_type,
                    "action_label": action_label,
                    "rpid": rpid,
                    "feed_kind": feed_kind,
                },
                cap=cap,
                at=fallback_at,
                user_id=eff_uid or user_id,
            )
            if pushed:
                result["w2_pushed"] = True
                result["w2_memory_id"] = mem_id
                result["w2_backend"] = "memory_companion_direct"
                result["w3_status"] = "companion_unavailable" if api is None else "target_unavailable"
                result["ok"] = True
            elif fb_status in ("already_recorded", "daily_cap_reached"):
                result["w3_status"] = fb_status
                result["ok"] = fb_status == "already_recorded"
            else:
                result["w3_status"] = "companion_unavailable" if api is None else "target_unavailable"
            return result

        resolved_uid, _session, application, target_ctx = resolved
        at = self._resolve_timestamp(application, now)
        role_tz_name = await self._resolve_role_timezone_name(
            api=api,
            application=application,
            target_ctx=target_ctx,
            user_id=resolved_uid,
            at=at,
        )

        is_bound_private = bool(cleaned_umo or cleaned_label)
        resolved_umo = cleaned_umo or (
            self._build_target_umo(api, target_ctx, resolved_uid) if is_bound_private else ""
        )
        w2_scope = "private" if (is_bound_private and resolved_umo) else "unknown"
        w2_session_id = resolved_umo if w2_scope == "private" else "private_companion_v2:video_watch"
        w2_visibility = "private_pair" if w2_scope == "private" else "bot_self"
        result["w2_scope"] = w2_scope
        result["w2_session_id"] = w2_session_id
        result["w2_visibility"] = w2_visibility
        role_obj_pre = getattr(getattr(target_ctx, "role_binding", None), "role", None)
        role_id_pre = str(getattr(role_obj_pre, "subject_id", "") or "")
        ctx_key_pre = str(getattr(target_ctx, "key", "") or role_id_pre or "default")
        activity_id = f"video-comment-{_sha256_hex(f'{ctx_key_pre}:{act_key}')[:24]}"
        result["w3_activity_id"] = activity_id

        # Unified W2 + W3 daily cap & idempotency check BEFORE pushing W2 or W3
        cap_status, cap_ctx_key, local_day_iso = await self._check_unified_companion_write_cap(
            api=api,
            application=application,
            target_ctx=target_ctx,
            activity_id=activity_id,
            cap=cap,
            at=at,
            timezone_name=role_tz_name,
        )
        if cap_status != "allowed":
            result["w3_status"] = cap_status
            result["ok"] = cap_status == "already_recorded"
            return result

        actor_label = (
            f"{cleaned_label}（{plat_cn}：{sender_name}）"
            if cleaned_label and cleaned_label != sender_name
            else (cleaned_label or sender_name)
        )
        description = f"在{where}回复了{actor_label}的互动"[:160]
        checkpoint = f"{actor_label}在{where}{action_word}：“{incoming}”，我回复了：“{reply_clean}”"[:800]
        # ---- W2: MemoryPushPort (fail-open) ----
        mem_push_port = getattr(application, "memory_push", None)
        if mem_push_port is None:
            for child in ("journal_writer", "proactive"):
                nested = getattr(application, child, None)
                cand = getattr(nested, "memory_push", None) if nested is not None else None
                if callable(getattr(cand, "push", None)):
                    mem_push_port = cand
                    break

        if mem_push_port is not None and callable(getattr(mem_push_port, "push", None)):
            mp_mod = self._import_v2_module(api, "capabilities.memory_push")
            if mp_mod is not None:
                try:
                    record_cls = getattr(mp_mod, "MemoryPushRecord")
                    push_fn = getattr(mp_mod, "push_memory")
                    id_fn = getattr(mp_mod, "push_memory_id")
                    kind_life = getattr(mp_mod, "PUSH_PERSONA_LIFE", "persona_life")
                    kind_shared = getattr(mp_mod, "PUSH_SHARED_EXPERIENCE", kind_life)
                    record_kind = kind_shared if w2_scope == "private" else kind_life

                    scope = getattr(target_ctx, "scope", None)
                    role_obj = getattr(getattr(target_ctx, "role_binding", None), "role", None)
                    role_anchor = (
                        str(getattr(role_obj, "subject_id", "") or "")
                        or str(getattr(target_ctx, "key", "") or "default")
                    )
                    plat_name = str(getattr(scope, "platform", "") or "")
                    exec_mod = self._import_v2_module(api, "execution.models")
                    task_ctx_cls = getattr(exec_mod, "TaskContext", None) if exec_mod is not None else None
                    push_ctx = (
                        target_ctx
                        if (task_ctx_cls is None or isinstance(target_ctx, task_ctx_cls))
                        else None
                    )
                    meta_items: list[tuple[str, object]] = [
                        ("event_type", event_type),
                        ("action_label", action_label),
                        ("rpid", rpid),
                        ("feed_kind", feed_kind),
                    ]
                    if is_douyin:
                        meta_items.append(("comment_platform", "douyin"))
                    if cleaned_label:
                        meta_items.append(("bound_user_label", cleaned_label))
                    if w2_scope == "private" and resolved_umo:
                        meta_items.append(("companion_umo", resolved_umo))

                    record = record_cls(
                        memory_id=id_fn(record_kind, id_ns, role_anchor, rpid or "unknown"),
                        content=f"{description}。{checkpoint}"[:1000],
                        kind=record_kind,
                        scope=w2_scope,
                        session_id=w2_session_id,
                        platform=plat_name,
                        occurred_at=at.isoformat(timespec="seconds"),
                        tags=("video_watch", comment_platform, "comment_interact", "persona_life"),
                        metadata=tuple(meta_items),
                        confidence=0.85,
                        importance=0.45 if w2_scope == "private" else 0.40,
                        context=push_ctx,
                        visibility=w2_visibility,
                    )
                    pushed_id = await push_fn(mem_push_port, record)
                    if pushed_id:
                        result["w2_pushed"] = True
                        result["w2_memory_id"] = pushed_id
                except Exception as exc:
                    logger.debug("W2 comment interaction push skipped: %s", exc)

        # ---- W3: RoleActivity(work=None) -> COMPLETED (rate-capped) ----
        role_life = getattr(application, "role_life", None)
        if cap == 0:
            result["w3_status"] = "cap_disabled"
        elif role_life is None:
            result["w3_status"] = "role_life_unavailable"
        else:
            rw_models = self._import_v2_module(api, "role_work.models")
            refs_mod = self._import_v2_module(api, "foundation.refs")
            if rw_models is not None and refs_mod is not None:
                activity_cls = getattr(rw_models, "RoleActivity", None)
                state_enum = getattr(rw_models, "RoleActivityState", None)
                owner_cls = getattr(refs_mod, "RoleOwnerRef", None)
                scope = getattr(target_ctx, "scope", None)
                role_obj = getattr(getattr(target_ctx, "role_binding", None), "role", None)
                role_id = str(getattr(role_obj, "subject_id", "") or "")
                ctx_key = str(getattr(target_ctx, "key", "") or role_id or "default")
                if activity_cls and state_enum and owner_cls and scope is not None and role_id:
                    _tz_label, zone = self._safe_tzinfo(role_tz_name)
                    local_day = at.astimezone(zone).date()
                    day_start_utc = datetime(
                        local_day.year, local_day.month, local_day.day, tzinfo=zone
                    ).astimezone(timezone.utc)
                    activity_id = f"video-comment-{_sha256_hex(f'{ctx_key}:{act_key}')[:24]}"
                    result["w3_activity_id"] = activity_id

                    def _write_w3_comment() -> str:
                        owner = owner_cls(scope.installation_id, scope.bot_id, role_id)
                        if callable(getattr(role_life, "activity", None)):
                            try:
                                if role_life.activity(activity_id, owner=owner) is not None:
                                    return "already_recorded"
                            except KeyError:
                                pass
                        if not is_unlimited_cap(cap):
                            today_count = self._count_combined_role_life_today(
                                role_life=role_life,
                                owner=owner,
                                state_enum=state_enum,
                                day_start_utc=day_start_utc,
                            )
                            if today_count >= cap:
                                return "daily_cap_reached"
                        act = activity_cls(
                            activity_id=activity_id,
                            role_id=role_id,
                            scope=scope,
                            started_at=at - timedelta(seconds=15),
                            state=state_enum.ACTIVE,
                            description=description,
                            checkpoint="",
                            work=None,
                        )
                        role_life.add_activity(act)
                        role_life.transition_activity(
                            activity_id,
                            owner=act.owner,
                            expected_revision=1,
                            state=state_enum.COMPLETED,
                            operation_id=f"{activity_id}:completed",
                            checkpoint=checkpoint,
                            observed_at=at,
                        )
                        notify_fn = getattr(application, "notify", None)
                        if callable(notify_fn):
                            try:
                                notify_fn()
                            except Exception:
                                pass
                        return "recorded"

                    try:
                        w3_status = await asyncio.to_thread(_write_w3_comment)
                        result["w3_status"] = w3_status
                        result["w3_recorded"] = w3_status == "recorded"
                    except Exception as exc:
                        logger.debug("W3 comment interaction write-back skipped: %s", exc)
                        result["w3_status"] = f"error:{type(exc).__name__}"

        if result["w2_pushed"] or result["w3_recorded"]:
            self._record_unified_companion_write(cap_ctx_key, local_day_iso, activity_id)
        result["ok"] = bool(
            result["w2_pushed"] or result["w3_recorded"] or result["w3_status"] == "already_recorded"
        )
        return result
