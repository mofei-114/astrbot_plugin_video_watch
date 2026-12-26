"""Unified data models and configuration for astrbot_plugin_video_watch (Douyin + Bilibili)."""

from __future__ import annotations

import json
import math
import re
import time
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from typing import Any, Literal

MediaPlatform = Literal["douyin", "bilibili"]
MediaType = Literal["video", "note"]
MediaHint = Literal["video", "note", "opus", "unknown"]
ConfidenceLevel = Literal["high", "medium", "low", "metadata_only"]
AnalysisDepth = Literal["lean", "standard", "deep"]
VideoState = Literal["discovered", "watched", "shared", "skipped", "failed"]
PersonaAffinity = Literal["love", "like", "neutral", "dislike", ""]

VALID_PLATFORMS: frozenset[str] = frozenset(("douyin", "bilibili"))
VALID_VIDEO_STATES: frozenset[str] = frozenset(
    ("discovered", "watched", "shared", "skipped", "failed")
)
ThinkingMode = Literal["inherit", "low", "off"]
VALID_THINKING_MODES: frozenset[str] = frozenset(("inherit", "low", "off"))
VALID_ANALYSIS_DEPTHS: frozenset[str] = frozenset(("lean", "standard", "deep"))
VALID_AUDIO_STATUSES: frozenset[str] = frozenset(
    ("", "speech", "music_only", "silent", "inaudible")
)
VALID_STT_STATUSES: frozenset[str] = frozenset(
    ("", "success", "empty", "skipped")
)
VALID_WATCHLIST_STATES: frozenset[str] = frozenset(
    ("pending", "done", "skipped", "expired")
)
VALID_PERSONA_AFFINITIES: frozenset[str] = frozenset(
    ("", "love", "like", "neutral", "dislike")
)
VALID_BILIBILI_QQ_SHARE_MODES: tuple[str, ...] = (
    "smart_video_miniapp_link",
    "smart_miniapp_video_link",
    "smart_video_or_link",
    "link_only",
    "off",
)
ALL_DECISION_SCENES: tuple[str, ...] = (
    "role_gate",
    "candidate_triage",
    "taste_and_gate",
    "comment_gate",
    "memory_recall",
    "digest_refresh",
)
VALID_DECISION_SCENES: frozenset[str] = frozenset(ALL_DECISION_SCENES)

UNLIMITED_CAP: int = -1
DEFAULT_MAX_DOWNLOAD_MB: int = 50
DEFAULT_NATIVE_VIDEO_TARGET_MB: float = 9.5
MIN_NATIVE_VIDEO_TARGET_MB: float = 2.0
MAX_NATIVE_VIDEO_TARGET_MB: float = 14.0


def clamp_native_video_target_mb(
    raw: Any,
    default: float = DEFAULT_NATIVE_VIDEO_TARGET_MB,
) -> float:
    """Parse and clamp `understanding.native_video_target_mb` into `[2.0, 14.0]` MB."""
    fallback = max(
        MIN_NATIVE_VIDEO_TARGET_MB,
        min(MAX_NATIVE_VIDEO_TARGET_MB, float(default)),
    )
    if raw is None or isinstance(raw, bool):
        return round(fallback, 2)
    try:
        val = float(raw)
        if not math.isfinite(val):
            return round(fallback, 2)
    except (TypeError, ValueError):
        return round(fallback, 2)
    clamped = max(MIN_NATIVE_VIDEO_TARGET_MB, min(MAX_NATIVE_VIDEO_TARGET_MB, val))
    return round(clamped, 2)


def native_video_target_mb_to_bytes(
    raw: Any,
    default: float = DEFAULT_NATIVE_VIDEO_TARGET_MB,
) -> int:
    """Convert `native_video_target_mb` (clamped 2.0–14.0 MB) to decimal bytes."""
    return int(round(clamp_native_video_target_mb(raw, default=default) * 1_000_000))


def is_unlimited_cap(value: int | float | None) -> bool:
    """Return True when a configured cap/limit uses the `-1` (negative) unlimited sentinel."""
    if value is None or isinstance(value, bool):
        return False
    try:
        num = float(value)
    except (TypeError, ValueError):
        return False
    return math.isfinite(num) and num < 0


def parse_cap_int(
    raw: Any,
    default: int,
    *,
    min_positive: int = 1,
    max_positive: int | None = None,
) -> int:
    """Parse an integer hard cap where `-1` means unlimited.

    - `-1` returns `UNLIMITED_CAP` (`-1`).
    - `0` is preserved when `min_positive == 0` (e.g., disabled / silent-only semantics),
      otherwise clamped to `min_positive`.
    - Values `< -1` or unparseable/bool inputs fall back cleanly to `default` (clamped).
    - Positive values `> max_positive` are clamped when `max_positive` is set.
    """
    fallback = int(default)
    if fallback != UNLIMITED_CAP:
        if fallback < min_positive:
            fallback = min_positive
        if max_positive is not None and fallback > max_positive:
            fallback = max_positive

    if raw is None or isinstance(raw, bool):
        return fallback
    if isinstance(raw, int):
        num = raw
    elif isinstance(raw, float):
        if not math.isfinite(raw):
            return fallback
        num = int(raw)
    elif isinstance(raw, str):
        cleaned = raw.strip()
        if not cleaned:
            return fallback
        try:
            num = int(cleaned, 10)
        except ValueError:
            try:
                fval = float(cleaned)
                if not math.isfinite(fval):
                    return fallback
                num = int(fval)
            except ValueError:
                return fallback
    else:
        try:
            num = int(raw)
        except (TypeError, ValueError):
            return fallback

    if num == UNLIMITED_CAP:
        return UNLIMITED_CAP
    if num < UNLIMITED_CAP:
        return fallback
    if num < min_positive:
        num = min_positive
    if max_positive is not None and num > max_positive:
        num = max_positive
    return num


def format_cap_display(value: int | float | None) -> str:
    """Format an integer cap for human-readable status text (`'不限'` when `< 0`)."""
    if is_unlimited_cap(value):
        return "不限"
    if value is None or isinstance(value, bool):
        return "0"
    try:
        num = float(value)
        if not math.isfinite(num):
            return "0"
        return str(int(num))
    except (TypeError, ValueError):
        return str(value)


_PAGE_SUFFIX_RE = re.compile(r":p(\d+)$", re.IGNORECASE)


def format_scoped_media_id(media_id: str, page: int = 1) -> str:
    """Scope a media ID with `:p<page>` for multi-page (`page > 1`) videos idempotently.

    - `page <= 1`: returns stripped `media_id` unchanged (backward compatible with single-P / P1).
    - `page > 1`: appends `:p{int(page)}` unless already carrying `:p{int(page)}` (never `:p2:p2`).
    """
    cleaned = str(media_id or "").strip()
    if not cleaned:
        return ""
    try:
        eff_page = int(page or 1)
    except (TypeError, ValueError):
        eff_page = 1
    if eff_page <= 1:
        return cleaned
    m = _PAGE_SUFFIX_RE.search(cleaned)
    if m:
        if int(m.group(1)) == eff_page:
            return cleaned
        base = cleaned[: m.start()]
        return f"{base}:p{eff_page}"
    return f"{cleaned}:p{eff_page}"


def make_media_key(platform: str, media_id: str, *, page: int = 1) -> str:
    """Build canonical composite key `<platform>:<media_id>` (with `:p<page>` when `page > 1`)."""
    plat = (platform or "douyin").strip().lower()
    mid = (media_id or "").strip()
    prefix = f"{plat}:"
    base_mid = mid[len(prefix) :] if mid.startswith(prefix) else mid
    scoped_mid = format_scoped_media_id(base_mid, page)
    return f"{plat}:{scoped_mid}"


@dataclass(slots=True)
class MediaRef:
    """Normalized reference to a Douyin or Bilibili video, note, or opus."""

    platform: MediaPlatform
    raw_url: str
    media_id: str | None = None
    media_hint: MediaHint = "unknown"
    source: str = "text"
    title_hint: str = ""
    page_num: int = 1
    aid: int = 0

    @property
    def aweme_id(self) -> str | None:
        return self.media_id

    @property
    def is_short_link(self) -> bool:
        return self.media_id is None and self.aid <= 0 and bool(self.raw_url)

    @property
    def canonical_key(self) -> str:
        if self.media_id:
            scoped = (
                format_scoped_media_id(self.media_id, self.page_num)
                if self.platform == "bilibili" and self.page_num > 1
                else self.media_id
            )
            return f"{self.platform}:{scoped}"
        if self.platform == "bilibili" and self.aid > 0:
            scoped_av = format_scoped_media_id(f"av{self.aid}", self.page_num)
            return f"bilibili:{scoped_av}"
        return f"{self.platform}:url:{self.raw_url.strip().rstrip('/')}"

    @property
    def canonical_url(self) -> str:
        if self.platform == "bilibili":
            if self.media_id:
                if self.media_hint == "opus":
                    return f"https://www.bilibili.com/opus/{self.media_id}"
                base = f"https://www.bilibili.com/video/{self.media_id}"
                return f"{base}?p={self.page_num}" if self.page_num > 1 else base
            if self.aid > 0:
                base = f"https://www.bilibili.com/video/av{self.aid}"
                return f"{base}?p={self.page_num}" if self.page_num > 1 else base
            return self.raw_url
        if self.media_id:
            kind = "note" if self.media_hint == "note" else "video"
            return f"https://www.douyin.com/{kind}/{self.media_id}"
        return self.raw_url

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> MediaRef:
        plat: MediaPlatform = "bilibili" if data.get("platform") == "bilibili" else "douyin"
        hint = str(data.get("media_hint", "unknown"))
        if hint not in ("video", "note", "opus", "unknown"):
            hint = "unknown"
        mid = data.get("media_id") or data.get("aweme_id")
        return cls(
            platform=plat,
            raw_url=str(data.get("raw_url", "")),
            media_id=str(mid) if mid else None,
            media_hint=hint,  # type: ignore[arg-type]
            source=str(data.get("source", "text")),
            title_hint=str(data.get("title_hint", "")),
            page_num=max(1, _safe_int(data.get("page_num"), 1)),
            aid=max(0, _safe_int(data.get("aid"), 0)),
        )


@dataclass(slots=True)
class VideoAuthor:
    """Creator metadata shared across Douyin and Bilibili."""

    uid: str = ""
    sec_uid: str = ""
    nickname: str = ""
    unique_id: str = ""
    signature: str = ""
    avatar_url: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | None) -> VideoAuthor:
        if not data:
            return cls()
        return cls(
            uid=str(data.get("uid", "")),
            sec_uid=str(data.get("sec_uid", "")),
            nickname=str(data.get("nickname", "")),
            unique_id=str(data.get("unique_id", "")),
            signature=str(data.get("signature", "")),
            avatar_url=str(data.get("avatar_url", "")),
        )


@dataclass(slots=True)
class VideoStats:
    """Engagement metrics shared across Douyin and Bilibili."""

    digg_count: int = 0
    comment_count: int = 0
    share_count: int = 0
    collect_count: int = 0
    play_count: int = 0
    danmaku_count: int = 0
    coin_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | None) -> VideoStats:
        if not data:
            return cls()
        return cls(
            digg_count=_safe_int(data.get("digg_count", data.get("like"))),
            comment_count=_safe_int(data.get("comment_count", data.get("reply"))),
            share_count=_safe_int(data.get("share_count", data.get("share"))),
            collect_count=_safe_int(data.get("collect_count", data.get("favorite"))),
            play_count=_safe_int(data.get("play_count", data.get("view"))),
            danmaku_count=_safe_int(data.get("danmaku_count", data.get("danmaku"))),
            coin_count=_safe_int(data.get("coin_count", data.get("coin"))),
        )


@dataclass(slots=True)
class VideoComment:
    """Single top-level comment from Douyin or Bilibili."""

    cid: str
    text: str
    author_name: str = ""
    digg_count: int = 0
    create_time: int = 0
    ip_label: str = ""
    reply_comment_total: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> VideoComment:
        return cls(
            cid=str(data.get("cid", "")),
            text=str(data.get("text", "")),
            author_name=str(data.get("author_name", "")),
            digg_count=_safe_int(data.get("digg_count")),
            create_time=_safe_int(data.get("create_time")),
            ip_label=str(data.get("ip_label", "")),
            reply_comment_total=_safe_int(data.get("reply_comment_total")),
        )


@dataclass(slots=True)
class VideoMedia:
    """Resolved Douyin or Bilibili video, note, or opus with media URLs and rich context."""

    platform: MediaPlatform
    media_id: str
    media_type: MediaType = "video"
    title: str = ""
    desc: str = ""
    caption: str = ""
    share_url: str = ""
    create_time: int = 0
    duration_ms: int = 0
    author: VideoAuthor = field(default_factory=VideoAuthor)
    stats: VideoStats = field(default_factory=VideoStats)
    tags: list[str] = field(default_factory=list)
    video_tags: list[str] = field(default_factory=list)
    music_title: str = ""
    music_author: str = ""
    cover_url: str = ""
    video_urls: list[str] = field(default_factory=list)
    lowbr_video_urls: list[str] = field(default_factory=list)
    dash_audio_urls: list[str] = field(default_factory=list)
    image_urls: list[str] = field(default_factory=list)
    live_photo_urls: list[str] = field(default_factory=list)
    chapters: list[dict[str, Any]] = field(default_factory=list)
    comments: list[VideoComment] = field(default_factory=list)
    subtitles: list[str] = field(default_factory=list)
    danmaku: list[str] = field(default_factory=list)
    aid: int = 0
    cid: int = 0
    bvid: str = ""
    page_num: int = 1
    tname: str = ""
    transport_source: str = "http_fast"
    estimated_video_bytes: int = 0
    video_codec: str = ""

    @property
    def media_key(self) -> str:
        eff_page = max(1, _safe_int(getattr(self, "page_num", 1), 1))
        if eff_page <= 1:
            alt_page = _safe_int(getattr(self, "page", 1), 1)
            if alt_page > 1:
                eff_page = alt_page
        return make_media_key(self.platform, self.media_id, page=eff_page)

    @property
    def aweme_id(self) -> str:
        return self.media_id

    @property
    def play_urls(self) -> list[str]:
        return self.video_urls

    @property
    def play_urls_lowbr(self) -> list[str]:
        return self.lowbr_video_urls

    @property
    def duration_s(self) -> float:
        return max(0.0, self.duration_ms / 1000.0)

    @property
    def canonical_url(self) -> str:
        if self.share_url:
            return self.share_url
        if self.platform == "bilibili":
            if self.media_type == "note" and not (self.bvid or self.media_id.upper().startswith("BV")):
                return f"https://www.bilibili.com/opus/{self.media_id}"
            vid = self.bvid or _PAGE_SUFFIX_RE.sub("", self.media_id)
            base = f"https://www.bilibili.com/video/{vid}"
            return f"{base}?p={self.page_num}" if self.page_num > 1 else base
        kind = "note" if self.media_type == "note" else "video"
        return f"https://www.douyin.com/{kind}/{self.media_id}"

    @property
    def display_title(self) -> str:
        if self.title and self.desc and self.desc != self.title and self.title not in self.desc:
            return f"{self.title} — {self.desc[:220]}".strip()
        return (self.title or self.desc or self.caption or "").strip()

    def preferred_download_urls(self, *, prefer_lowbr: bool = True) -> list[str]:
        ordered = (
            [*self.lowbr_video_urls, *self.video_urls]
            if prefer_lowbr
            else [*self.video_urls, *self.lowbr_video_urls]
        )
        seen: set[str] = set()
        result: list[str] = []
        for url in ordered:
            cleaned = url.strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                result.append(cleaned)
        return result

    def all_tags(self) -> list[str]:
        seen: set[str] = set()
        merged: list[str] = []
        for tag in (*self.tags, *self.video_tags, *([self.tname] if self.tname else [])):
            cleaned = tag.strip().lstrip("#")
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                merged.append(cleaned)
        return merged

    def to_dict(self) -> dict[str, Any]:
        return {
            "platform": self.platform,
            "media_id": self.media_id,
            "media_type": self.media_type,
            "title": self.title,
            "desc": self.desc,
            "caption": self.caption,
            "share_url": self.share_url,
            "create_time": self.create_time,
            "duration_ms": self.duration_ms,
            "author": self.author.to_dict(),
            "stats": self.stats.to_dict(),
            "tags": list(self.tags),
            "video_tags": list(self.video_tags),
            "music_title": self.music_title,
            "music_author": self.music_author,
            "cover_url": self.cover_url,
            "video_urls": list(self.video_urls),
            "lowbr_video_urls": list(self.lowbr_video_urls),
            "dash_audio_urls": list(self.dash_audio_urls),
            "image_urls": list(self.image_urls),
            "live_photo_urls": list(self.live_photo_urls),
            "chapters": list(self.chapters),
            "comments": [c.to_dict() for c in self.comments],
            "subtitles": list(self.subtitles),
            "danmaku": list(self.danmaku),
            "aid": self.aid,
            "cid": self.cid,
            "bvid": self.bvid,
            "page_num": self.page_num,
            "tname": self.tname,
            "transport_source": self.transport_source,
            "estimated_video_bytes": self.estimated_video_bytes,
            "video_codec": self.video_codec,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> VideoMedia:
        plat: MediaPlatform = "bilibili" if data.get("platform") == "bilibili" else "douyin"
        media_type: MediaType = "note" if data.get("media_type") == "note" else "video"
        raw_comments = data.get("comments") or []
        mid = str(data.get("media_id") or data.get("aweme_id") or data.get("bvid") or "")
        return cls(
            platform=plat,
            media_id=mid,
            media_type=media_type,
            title=str(data.get("title", "")),
            desc=str(data.get("desc", "")),
            caption=str(data.get("caption", "")),
            share_url=str(data.get("share_url", "")),
            create_time=_safe_int(data.get("create_time")),
            duration_ms=_safe_int(data.get("duration_ms")),
            author=VideoAuthor.from_dict(data.get("author")),
            stats=VideoStats.from_dict(data.get("stats")),
            tags=_safe_str_list(data.get("tags")),
            video_tags=_safe_str_list(data.get("video_tags")),
            music_title=str(data.get("music_title", "")),
            music_author=str(data.get("music_author", "")),
            cover_url=str(data.get("cover_url", "")),
            video_urls=_safe_str_list(data.get("video_urls", data.get("play_urls"))),
            lowbr_video_urls=_safe_str_list(
                data.get("lowbr_video_urls", data.get("play_urls_lowbr"))
            ),
            dash_audio_urls=_safe_str_list(data.get("dash_audio_urls")),
            image_urls=_safe_str_list(data.get("image_urls")),
            live_photo_urls=_safe_str_list(data.get("live_photo_urls")),
            chapters=list(data.get("chapters") or []),
            comments=[
                VideoComment.from_dict(c)
                for c in raw_comments
                if isinstance(c, Mapping)
            ],
            subtitles=_safe_str_list(data.get("subtitles")),
            danmaku=_safe_str_list(data.get("danmaku")),
            aid=_safe_int(data.get("aid")),
            cid=_safe_int(data.get("cid")),
            bvid=str(data.get("bvid", "")),
            page_num=max(1, _safe_int(data.get("page_num"), 1)),
            tname=str(data.get("tname", "")),
            transport_source=str(data.get("transport_source", "http_fast")),
            estimated_video_bytes=max(0, _safe_int(data.get("estimated_video_bytes"))),
            video_codec=str(data.get("video_codec", "")),
        )


@dataclass(slots=True)
class VideoDigest:
    """Grounded multimodal understanding digest of a Douyin or Bilibili work."""

    platform: MediaPlatform = "douyin"
    media_id: str = ""
    media_key: str = ""
    media_type: MediaType = "video"
    title_or_desc: str = ""
    author_name: str = ""
    share_url: str = ""
    duration_s: float = 0.0
    summary: str = ""
    visual_highlights: list[str] = field(default_factory=list)
    spoken_points: list[str] = field(default_factory=list)
    mood_and_bgm: str = ""
    notable_comments: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    confidence: ConfidenceLevel = "medium"
    mode_used: str = "metadata_only"
    analysis_depth: AnalysisDepth = "standard"
    provider_id: str = ""
    tokens_est: int = 0
    created_at: float = field(default_factory=time.time)
    timeline: tuple[dict[str, Any], ...] = ()
    audio_status: str = ""
    stt_status: str = ""
    impression: str = ""
    self_score: float | None = None
    tname: str = ""
    up_mid: str = ""
    source_tag: str = ""
    cacheable: bool = True
    is_pure_ad: bool = False
    taste_reason: str = ""
    persona_affinity: PersonaAffinity = ""
    digest_version: int = 1
    digest_checked_at: float | None = None
    cover_url: str = ""
    should_share_qq: bool | None = None
    worth_companion_memory: bool | None = None

    def __post_init__(self) -> None:
        if not self.media_key and self.media_id:
            self.media_key = make_media_key(self.platform, self.media_id)
        if self.timeline:
            self.timeline = _safe_timeline(self.timeline)
        elif not isinstance(self.timeline, tuple):
            self.timeline = ()
        self.audio_status = _safe_audio_status(self.audio_status)
        self.stt_status = _safe_stt_status(self.stt_status)
        if self.self_score is not None:
            self.self_score = _safe_optional_score(self.self_score)
        self.taste_reason = _safe_taste_reason(self.taste_reason)
        self.persona_affinity = normalize_persona_affinity(self.persona_affinity)
        self.digest_version = max(1, _safe_int(self.digest_version, 1))
        if self.digest_checked_at is not None:
            self.digest_checked_at = _safe_optional_float(self.digest_checked_at)
        self.should_share_qq = _safe_optional_bool(self.should_share_qq)
        self.worth_companion_memory = _safe_optional_bool(self.worth_companion_memory)

    @property
    def aweme_id(self) -> str:
        return self.media_id

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["timeline"] = [dict(item) for item in self.timeline]
        return d

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> VideoDigest:
        plat: MediaPlatform = "bilibili" if data.get("platform") == "bilibili" else "douyin"
        mid = str(data.get("media_id") or data.get("aweme_id") or "")
        mkey = str(data.get("media_key") or "") or (make_media_key(plat, mid) if mid else "")
        media_type: MediaType = "note" if data.get("media_type") == "note" else "video"
        confidence = str(data.get("confidence", "medium"))
        if confidence not in ("high", "medium", "low", "metadata_only"):
            confidence = "medium"
        depth = str(data.get("analysis_depth", "standard"))
        if depth not in VALID_ANALYSIS_DEPTHS:
            depth = "standard"
        return cls(
            platform=plat,
            media_id=mid,
            media_key=mkey,
            media_type=media_type,
            title_or_desc=str(data.get("title_or_desc", "")),
            author_name=str(data.get("author_name", "")),
            share_url=str(data.get("share_url", "")),
            duration_s=_safe_float(data.get("duration_s")),
            summary=str(data.get("summary", "")),
            visual_highlights=_safe_str_list(data.get("visual_highlights")),
            spoken_points=_safe_str_list(data.get("spoken_points")),
            mood_and_bgm=str(data.get("mood_and_bgm", "")),
            notable_comments=_safe_str_list(data.get("notable_comments")),
            tags=_safe_str_list(data.get("tags")),
            confidence=confidence,  # type: ignore[arg-type]
            mode_used=str(data.get("mode_used", "metadata_only")),
            analysis_depth=depth,  # type: ignore[arg-type]
            provider_id=str(data.get("provider_id", "")),
            tokens_est=_safe_int(data.get("tokens_est")),
            created_at=_safe_float(data.get("created_at"), default=time.time()),
            timeline=_safe_timeline(data.get("timeline")),
            audio_status=_safe_audio_status(data.get("audio_status")),
            stt_status=_safe_stt_status(data.get("stt_status")),
            impression=str(data.get("impression", "")),
            self_score=_safe_optional_score(data.get("self_score")),
            tname=str(data.get("tname", "")),
            up_mid=str(data.get("up_mid", "")),
            source_tag=str(data.get("source_tag", "")),
            cacheable=_safe_bool(data.get("cacheable"), True),
            is_pure_ad=_safe_bool(data.get("is_pure_ad"), False),
            taste_reason=_safe_taste_reason(data.get("taste_reason")),
            persona_affinity=normalize_persona_affinity(data.get("persona_affinity")),
            digest_version=max(1, _safe_int(data.get("digest_version"), 1)),
            digest_checked_at=_safe_optional_float(data.get("digest_checked_at")),
            cover_url=str(data.get("cover_url", "")),
            should_share_qq=_safe_optional_bool(data.get("should_share_qq")),
            worth_companion_memory=_safe_optional_bool(data.get("worth_companion_memory")),
        )

    @classmethod
    def from_json(cls, raw: str) -> VideoDigest:
        parsed = json.loads(raw)
        if not isinstance(parsed, Mapping):
            raise ValueError("VideoDigest JSON must decode to a JSON object")
        return cls.from_dict(parsed)

    def to_prompt_block(self, *, max_chars: int = 1800) -> str:
        """Render a concise, factual Chinese content block for LLM/companion injection."""
        if self.platform == "bilibili":
            kind_label = "哔哩哔哩图文动态" if self.media_type == "note" else "哔哩哔哩视频"
        else:
            kind_label = "抖音图文" if self.media_type == "note" else "抖音视频"

        lines: list[str] = [f"【{kind_label}内容解读】"]
        meta_parts: list[str] = []
        if self.author_name:
            meta_parts.append(f"作者：{self.author_name}")
        if self.tname:
            meta_parts.append(f"分区：{self.tname}")
        if self.media_type == "video" and self.duration_s > 0:
            meta_parts.append(f"时长：{self.duration_s:.1f}秒")
        meta_parts.append(f"标识：{self.media_key or self.media_id}")
        meta_parts.append(f"解读方式：{self.mode_used}（可信度：{self.confidence}）")
        lines.append(" | ".join(meta_parts))
        if self.title_or_desc:
            lines.append(f"标题/文案：{self.title_or_desc}")
        if self.summary:
            lines.append(f"核心内容：{self.summary}")
        if self.impression and self.impression.strip() != self.summary.strip():
            lines.append(f"观感印象：{self.impression.strip()}")
        if self.timeline:
            lines.append("时间线片段：")
            for entry in self.timeline[:6]:
                at_s = max(0, _safe_int(entry.get("at")))
                mm, ss = divmod(at_s, 60)
                txt = str(entry.get("text") or "").strip()
                if txt:
                    lines.append(f"- [{mm:02d}:{ss:02d}] {txt}")
        if self.visual_highlights:
            lines.append("画面亮点：")
            for item in self.visual_highlights[:6]:
                lines.append(f"- {item}")
        if self.spoken_points:
            lines.append("口播/台词要点：")
            for item in self.spoken_points[:6]:
                lines.append(f"- {item}")
        if self.audio_status == "inaudible":
            if self.stt_status == "success" or self.mode_used == "keyframes_stt":
                lines.append("声音情况：未直听原声，已通过语音转写（STT）获取口播文本。")
            elif self.stt_status == "empty":
                lines.append("声音情况：未能听到音频内容，且语音转写（STT）未识别到口播。")
            else:
                lines.append("声音情况：本次未能听到音频内容。")
        elif self.audio_status == "silent":
            lines.append("声音情况：无声画面。")
        elif self.audio_status == "music_only":
            lines.append("声音情况：纯配乐/背景音乐，无口播。")
        if self.mood_and_bgm:
            lines.append(f"氛围与BGM：{self.mood_and_bgm}")
        if self.notable_comments:
            lines.append("热门评论/弹幕风向：")
            for item in self.notable_comments[:5]:
                lines.append(f"- {item}")
        if self.tags:
            lines.append("标签：" + " ".join(f"#{t.lstrip('#')}" for t in self.tags[:8]))
        if self.confidence == "metadata_only":
            lines.append("（本次仅获取到标题/文案/评论等文字信息，未实际看到画面。）")
        text = "\n".join(lines).strip()
        if max_chars > 0 and len(text) > max_chars:
            return text[: max_chars - 1].rstrip() + "…"
        return text


@dataclass(slots=True)
class WatchlistItem:
    """User-recommended video, creator, or topic queued for later proactive watching."""

    id: int = 0
    platform: str = "bilibili"
    media_key: str = ""
    target_ref: str = ""
    title_hint: str = ""
    note: str = ""
    recommender: str = ""
    state: str = "pending"
    created_at: float = field(default_factory=time.time)
    expires_at: float = 0.0
    nudge_sent: bool = False
    nudge_sent_at: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> WatchlistItem:
        plat = str(data.get("platform") or "bilibili").strip().lower()
        if plat not in VALID_PLATFORMS and plat != "auto":
            plat = "bilibili"
        state = str(data.get("state") or "pending").strip().lower()
        if state not in VALID_WATCHLIST_STATES:
            state = "pending"
        return cls(
            id=max(0, _safe_int(data.get("id"))),
            platform=plat,
            media_key=str(data.get("media_key") or "").strip(),
            target_ref=str(data.get("target_ref") or "").strip(),
            title_hint=str(data.get("title_hint") or "").strip(),
            note=str(data.get("note") or "").strip(),
            recommender=str(data.get("recommender") or "").strip(),
            state=state,
            created_at=_safe_float(data.get("created_at"), default=time.time()),
            expires_at=_safe_float(data.get("expires_at"), default=0.0),
            nudge_sent=_safe_bool(data.get("nudge_sent"), False),
            nudge_sent_at=_safe_optional_float(data.get("nudge_sent_at")),
        )


@dataclass(slots=True)
class BrowseCandidate:
    """Candidate video discovered from Douyin or Bilibili feed, popular, ranking, or search."""

    platform: MediaPlatform
    media_id: str
    media_type: MediaType = "video"
    title: str = ""
    desc: str = ""
    author_name: str = ""
    duration_s: float = 0.0
    cover_url: str = ""
    share_url: str = ""
    stats: VideoStats = field(default_factory=VideoStats)
    tags: list[str] = field(default_factory=list)
    source_channel: str = "feed"
    keyword: str = ""
    triage_score: float = 0.0
    media: VideoMedia | None = None
    tname: str = ""
    up_mid: str = ""

    @property
    def media_key(self) -> str:
        eff_page = max(1, _safe_int(getattr(self, "page_num", 1), 1))
        if eff_page <= 1:
            alt_page = _safe_int(getattr(self, "page", 1), 1)
            if alt_page > 1:
                eff_page = alt_page
        return make_media_key(self.platform, self.media_id, page=eff_page)

    @property
    def aweme_id(self) -> str:
        return self.media_id

    @classmethod
    def from_media(
        cls,
        media: VideoMedia,
        *,
        source_channel: str = "feed",
        keyword: str = "",
        triage_score: float = 0.0,
    ) -> BrowseCandidate:
        return cls(
            platform=media.platform,
            media_id=media.media_id,
            media_type=media.media_type,
            title=media.title or media.display_title,
            desc=media.display_title,
            author_name=media.author.nickname,
            duration_s=media.duration_s,
            cover_url=media.cover_url,
            share_url=media.canonical_url,
            stats=media.stats,
            tags=media.all_tags(),
            source_channel=source_channel,
            keyword=keyword,
            triage_score=triage_score,
            media=media,
            tname=media.tname,
            up_mid=media.author.uid,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "platform": self.platform,
            "media_id": self.media_id,
            "media_key": self.media_key,
            "media_type": self.media_type,
            "title": self.title,
            "desc": self.desc,
            "author_name": self.author_name,
            "duration_s": self.duration_s,
            "cover_url": self.cover_url,
            "share_url": self.share_url,
            "stats": self.stats.to_dict(),
            "tags": list(self.tags),
            "source_channel": self.source_channel,
            "keyword": self.keyword,
            "triage_score": self.triage_score,
            "tname": self.tname,
            "up_mid": self.up_mid,
            "media": self.media.to_dict() if self.media is not None else None,
        }


@dataclass(slots=True)
class HotTopic:
    """Live trending hot-search topic from Douyin or Bilibili."""

    word: str
    platform: MediaPlatform = "douyin"
    hot_value: int = 0
    position: int = 0
    sentence_id: str = ""
    group_id: str = ""
    label: str = ""
    show_name: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class HealthStatus:
    """Health check result for a subsystem or transport."""

    ok: bool
    component: str
    message: str = ""
    latency_ms: float = 0.0
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class DmQuotedRef:
    """Quoted/replied message metadata inside a DM."""

    server_id: int = 0
    text: str = ""
    nickname: str = ""
    sec_uid: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class DmMessage:
    """Decoded inbound or outbound Douyin or Bilibili DM message."""

    server_id: int
    conv_id: str
    sender_uid: str
    platform: MediaPlatform = "douyin"
    seqno: int = 0
    sender_nickname: str = ""
    sender_sec_uid: str = ""
    created_at_ms: int = 0
    type_code: int = 0
    awe_type: int = 0
    text: str = ""
    shared_media_id: str = ""
    shared_platform: MediaPlatform | None = None
    shared_media_hint: MediaHint = "unknown"
    shared_title: str = ""
    shared_author: str = ""
    image_bytes_list: list[tuple[bytes, str]] = field(default_factory=list)
    image_paths: list[str] = field(default_factory=list)
    image_urls: list[str] = field(default_factory=list)
    encrypted_image_specs: list[dict[str, Any]] = field(default_factory=list)
    voice_url: str = ""
    voice_duration_ms: int = 0
    quoted: DmQuotedRef | None = None
    raw_content_json: dict[str, Any] = field(default_factory=dict)

    @property
    def shared_aweme_id(self) -> str:
        return self.shared_media_id

    @property
    def shared_canonical_url(self) -> str:
        if not self.shared_media_id:
            return ""
        plat = self.shared_platform or self.platform
        if plat == "bilibili":
            if self.shared_media_hint == "opus":
                return f"https://www.bilibili.com/opus/{self.shared_media_id}"
            return f"https://www.bilibili.com/video/{self.shared_media_id}"
        kind = "note" if self.shared_media_hint == "note" else "video"
        return f"https://www.douyin.com/{kind}/{self.shared_media_id}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "platform": self.platform,
            "server_id": self.server_id,
            "seqno": self.seqno,
            "conv_id": self.conv_id,
            "sender_uid": self.sender_uid,
            "sender_nickname": self.sender_nickname,
            "sender_sec_uid": self.sender_sec_uid,
            "created_at_ms": self.created_at_ms,
            "type_code": self.type_code,
            "awe_type": self.awe_type,
            "text": self.text,
            "shared_media_id": self.shared_media_id,
            "shared_platform": self.shared_platform or self.platform,
            "shared_media_hint": self.shared_media_hint,
            "shared_title": self.shared_title,
            "shared_author": self.shared_author,
            "shared_canonical_url": self.shared_canonical_url,
            "image_count": len(self.image_bytes_list)
            or len(self.image_paths)
            or len(self.image_urls),
            "image_paths": list(self.image_paths),
            "image_urls": list(self.image_urls),
            "voice_url": self.voice_url,
            "voice_duration_ms": self.voice_duration_ms,
            "quoted": self.quoted.to_dict() if self.quoted is not None else None,
            "raw_content_json": dict(self.raw_content_json),
        }


@dataclass(slots=True)
class DmShareCardResult:
    """Outcome of sharing a native clickable video card via Douyin or Bilibili DM."""

    ok: bool
    media_id: str
    platform: MediaPlatform = "douyin"
    target_friend: str = ""
    mode: str = "card"
    error: str = ""
    fallback_recommended: bool = False
    msg_key: int = 0

    @property
    def aweme_id(self) -> str:
        return self.media_id

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class DmLoginResult:
    """Outcome of QR capture, QR scan wait, or cookie import for Douyin/Bilibili login."""

    ok: bool
    platform: MediaPlatform = "douyin"
    self_uid: str = ""
    self_nickname: str = ""
    avatar: str = ""
    level: int = 0
    reason: str = ""
    qr_path: str = ""
    qr_url: str = ""
    effective_headless: bool | None = None
    dm_warning: str = ""
    captcha_triggered: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class FriendContact:
    """Visual Setup Wizard friend contact item for Douyin or Bilibili DM."""

    platform: MediaPlatform
    id: str
    nickname: str
    avatar: str = ""
    subtitle: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class BiliAccountInfo:
    """Safe, non-secret Bilibili account summary for WebUI and status commands."""

    logged_in: bool = False
    uid: int = 0
    nickname: str = ""
    avatar: str = ""
    level: int = 0
    need_refresh: bool = False
    status_text: str = "未登录"

    @property
    def is_logged_in(self) -> bool:
        return self.logged_in

    @property
    def mid(self) -> int:
        return self.uid

    @property
    def uname(self) -> str:
        return self.nickname

    @property
    def face(self) -> str:
        return self.avatar

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class BilibiliRiskConfig:
    """Clean-Room Bilibili account-level risk governance settings (`bilibili_risk`)."""

    auto_pause_on_risk: bool = True
    shadow_hidden_pause_threshold: int = 2
    write_max_per_minute: int = 8
    write_max_per_day: int = 60
    local_quiet_hours: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_plugin_config(cls, cfg: Mapping[str, Any] | None) -> BilibiliRiskConfig:
        defaults = cls()
        if not isinstance(cfg, Mapping):
            return defaults
        sec = cfg.get("bilibili_risk")
        src = sec if isinstance(sec, Mapping) else cfg
        quiet_raw = str(src.get("local_quiet_hours", defaults.local_quiet_hours) or "").strip()
        try:
            from .providers.bilibili.risk_hub import validate_local_quiet_hours

            quiet_norm = validate_local_quiet_hours(quiet_raw)
        except Exception:
            quiet_norm = ""
        day_cap = parse_cap_int(
            src.get("write_max_per_day", defaults.write_max_per_day),
            defaults.write_max_per_day,
            min_positive=1,
        )
        return cls(
            auto_pause_on_risk=_safe_bool(
                src.get("auto_pause_on_risk"), defaults.auto_pause_on_risk
            ),
            shadow_hidden_pause_threshold=max(
                1,
                min(
                    10,
                    _safe_int(
                        src.get("shadow_hidden_pause_threshold"),
                        defaults.shadow_hidden_pause_threshold,
                    ),
                ),
            ),
            write_max_per_minute=max(
                1,
                min(
                    30,
                    _safe_int(
                        src.get("write_max_per_minute"),
                        defaults.write_max_per_minute,
                    ),
                ),
            ),
            write_max_per_day=day_cap,
            local_quiet_hours=quiet_norm,
        )


@dataclass(slots=True)
class WatchConfig:
    """Unified runtime configuration for Douyin + Bilibili extraction, understanding, and DM."""

    analysis_depth: AnalysisDepth = "standard"
    enable_native_video: bool = True
    enable_native_audio: bool = True
    frames_target: int = 0
    frame_max_edge: int = 0
    native_video_max_duration_s: float = 120.0
    native_video_target_bytes: int = 9_500_000
    max_download_bytes: int = 50_000_000
    max_video_duration_s: float = 300.0
    max_note_images: int = 6
    comment_count: int = 8
    http_timeout_s: float = 15.0
    download_timeout_s: float = 90.0
    download_concurrency: int = 4
    bilibili_preferred_qn: int = 32
    proxy_url: str = ""
    respect_env_proxy: bool = False
    prefer_lowbr: bool = True
    browser_enabled: bool = True
    browser_headless: bool = False
    browser_background_window: bool = True
    browser_channel: str = "msedge"
    browser_cdp_url: str = ""
    browser_user_data_dir: str = ""
    browser_idle_close_s: float = 180.0
    browser_max_runs_before_restart: int = 20
    browser_nav_timeout_s: float = 25.0
    browser_xhr_wait_s: float = 12.0
    provider_id: str = ""
    native_video_provider_id: str = ""
    long_video_provider_id: str = ""
    long_video_threshold_s: int = 180
    fallback_provider_ids: list[str] = field(default_factory=list)
    stt_provider_id: str = ""
    taste_provider_id: str = ""
    use_stt_fallback: bool = True
    thinking_mode: ThinkingMode = "inherit"
    max_output_tokens: int = 4096
    llm_timeout_s: float = 60.0
    digest_cache_ttl_s: int = 86_400
    url_debounce_ttl_s: float = 15.0
    daily_watch_soft_cap: int = 20
    daily_watch_hard_cap: int = 40
    daily_share_cap: int = 5
    daily_token_soft_cap: int = 120_000
    daily_token_hard_cap: int = 250_000
    circuit_breaker_cooldown_s: int = 3_600
    temp_dir: str = ""
    ffmpeg_path: str = ""
    ffprobe_path: str = ""
    max_ffmpeg_concurrency: int = 2
    # Douyin DM settings
    dm_watched_conversations: tuple[str, ...] = ()
    dm_active_poll_seconds: float = 4.0
    dm_idle_poll_seconds: float = 18.0
    dm_burst_merge_seconds: float = 1.0
    dm_inter_bubble_delay_min_s: float = 1.2
    dm_inter_bubble_delay_max_s: float = 2.8
    dm_daily_recycle_hour: int = 4
    dm_max_rss_mb: int = 750
    dm_login_timeout_s: int = 180
    dm_share_friend_name: str = ""
    dm_card_fallback_to_link: bool = True
    # Bilibili settings
    bili_watched_uids: tuple[str, ...] = ()
    bili_active_poll_seconds: float = 4.0
    bili_idle_poll_seconds: float = 18.0
    bili_inter_bubble_delay_min_s: float = 1.2
    bili_inter_bubble_delay_max_s: float = 2.5
    bili_include_subtitles: bool = True
    bili_include_danmaku: bool = True
    # Proactive share modes & QQ-first Bilibili smart share
    qq_share_mode: str = "message_only"
    bilibili_qq_share_mode: str = "smart_video_miniapp_link"
    enable_qq_miniapp_card: bool = True
    qq_video_max_duration_s: int = 180
    max_bili_watch_duration_s: float = 1200.0
    douyin_share_mode: str = "off"
    browse_platforms: tuple[str, ...] = ("douyin", "bilibili")
    max_shares_per_session: int = 3
    multi_share_gap_min_s: int = 90
    multi_share_gap_max_s: int = 360
    pick_provider_id: str = ""
    share_copy_provider_id: str = ""
    # Issue #21: comment-@ / watchlist quota exemption & low-weight owner-taste triage bias
    exempt_social_watch_from_limit: bool = True
    owner_taste_bias_weight: float = 0.8
    role_gate_mode: str = "auto"
    record_watch_to_companion: bool = True
    daily_activity_cap: int = 2
    enable_ad_filter: bool = True
    enable_scene_keyframes: bool = True
    enable_watch_heartbeat: bool = False
    # v1.3.0 memory / search / refresh / topic digest / archive / soft gate / watchlist
    keep_rejected_digests: bool = False
    enable_embedding_search: bool = False
    embedding_provider_id: str = ""
    enable_digest_refresh: bool = False
    digest_refresh_ttl_hours: int = 168
    refresh_candidate_min_age_days: int = 7
    enable_topic_digest: bool = False
    topic_digest_every_n: int = 20
    topic_digest_provider_id: str = ""
    enable_video_archive: bool = False
    archive_after_days: int = 180
    archive_max_importance: float = 0.6
    promote_score_soft_mode: bool = False
    watchlist_ttl_hours: int = 72
    watchlist_nudge_lead_hours: int = 24
    watchlist_soft_demote_expired: bool = False
    # Decision model (AstrBot ProviderType.DECISION)
    decision_provider_id: str = ""
    decision_enabled_scenes: tuple[str, ...] = ALL_DECISION_SCENES
    # Bilibili account-level risk governance (P0/P1/P2)
    bilibili_risk: BilibiliRiskConfig = field(default_factory=BilibiliRiskConfig)

    @property
    def native_video_target_mb(self) -> float:
        """Configured native video compression target in decimal MB."""
        return round(max(0, int(self.native_video_target_bytes)) / 1_000_000, 2)

    @classmethod
    def from_mapping(cls, cfg: Mapping[str, Any] | None) -> WatchConfig:
        if not cfg:
            return cls()
        defaults = cls()

        flat: dict[str, Any] = dict(cfg)
        reactive = cfg.get("reactive") if isinstance(cfg.get("reactive"), Mapping) else {}
        extract = cfg.get("extract") if isinstance(cfg.get("extract"), Mapping) else {}
        understanding = (
            cfg.get("understanding")
            if isinstance(cfg.get("understanding"), Mapping)
            else {}
        )
        browser = cfg.get("browser") if isinstance(cfg.get("browser"), Mapping) else {}
        proactive = (
            cfg.get("proactive") if isinstance(cfg.get("proactive"), Mapping) else {}
        )
        role_gate = (
            cfg.get("role_gate") if isinstance(cfg.get("role_gate"), Mapping) else {}
        )
        memory = cfg.get("memory") if isinstance(cfg.get("memory"), Mapping) else {}
        decision = cfg.get("decision") if isinstance(cfg.get("decision"), Mapping) else {}
        policy = cfg.get("policy") if isinstance(cfg.get("policy"), Mapping) else {}
        network = cfg.get("network") if isinstance(cfg.get("network"), Mapping) else {}
        douyin_dm = (
            cfg.get("douyin_dm")
            if isinstance(cfg.get("douyin_dm"), Mapping)
            else (cfg.get("dm") if isinstance(cfg.get("dm"), Mapping) else {})
        )
        bili_dm = (
            cfg.get("bilibili_dm")
            if isinstance(cfg.get("bilibili_dm"), Mapping)
            else {}
        )

        # Reactive
        if "cache_ttl_hours" in reactive and "digest_cache_ttl_s" not in flat:
            flat["digest_cache_ttl_s"] = int(
                _safe_float(reactive.get("cache_ttl_hours"), 24.0) * 3600
            )

        # Extract
        for src_k, dst_k in (
            ("prefer_lowbr", "prefer_lowbr"),
            ("analysis_depth", "analysis_depth"),
            ("frames_target", "frames_target"),
            ("frame_max_edge", "frame_max_edge"),
            ("max_note_images", "max_note_images"),
            ("comments_count", "comment_count"),
            ("fetch_bilibili_subtitles", "bili_include_subtitles"),
            ("bili_include_subtitles", "bili_include_subtitles"),
            ("fetch_bilibili_danmaku", "bili_include_danmaku"),
            ("bili_include_danmaku", "bili_include_danmaku"),
            ("max_ffmpeg_concurrency", "max_ffmpeg_concurrency"),
            ("http_timeout_s", "http_timeout_s"),
            ("download_timeout_s", "download_timeout_s"),
            ("download_concurrency", "download_concurrency"),
            ("bilibili_preferred_qn", "bilibili_preferred_qn"),
        ):
            if src_k in extract and dst_k not in flat:
                flat[dst_k] = extract[src_k]
        if "fetch_comments" in extract and not _safe_bool(extract.get("fetch_comments"), True):
            flat["comment_count"] = 0
        if "max_video_bytes_mb" in extract and "max_download_bytes" not in flat:
            mb_cap = parse_cap_int(
                extract.get("max_video_bytes_mb"),
                DEFAULT_MAX_DOWNLOAD_MB,
                min_positive=1,
            )
            flat["max_download_bytes"] = (
                UNLIMITED_CAP if is_unlimited_cap(mb_cap) else mb_cap * 1_000_000
            )
        if "max_duration_s" in extract:
            dur_cap = parse_cap_int(extract.get("max_duration_s"), 120, min_positive=10)
            if "native_video_max_duration_s" not in flat:
                flat["native_video_max_duration_s"] = (
                    float(UNLIMITED_CAP) if is_unlimited_cap(dur_cap) else float(dur_cap)
                )
            if "max_video_duration_s" not in flat:
                flat["max_video_duration_s"] = (
                    float(UNLIMITED_CAP)
                    if is_unlimited_cap(dur_cap)
                    else float(max(300, dur_cap * 2))
                )

        # Understanding
        for src_k, dst_k in (
            ("vision_provider_id", "provider_id"),
            ("long_video_provider_id", "long_video_provider_id"),
            ("long_video_threshold_s", "long_video_threshold_s"),
            ("fallback_provider_ids", "fallback_provider_ids"),
            ("try_native_video", "enable_native_video"),
            ("try_native_audio", "enable_native_audio"),
            ("stt_provider_id", "stt_provider_id"),
            ("taste_provider_id", "taste_provider_id"),
            ("use_stt_fallback", "use_stt_fallback"),
            ("thinking_mode", "thinking_mode"),
            ("max_output_tokens", "max_output_tokens"),
            ("understanding_timeout_s", "llm_timeout_s"),
            ("enable_ad_filter", "enable_ad_filter"),
            ("enable_scene_keyframes", "enable_scene_keyframes"),
        ):
            if src_k in understanding and dst_k not in flat:
                flat[dst_k] = understanding[src_k]
        if "try_native_audio" in flat and "enable_native_audio" not in flat:
            flat["enable_native_audio"] = flat["try_native_audio"]
        if "native_video_target_mb" in understanding and "native_video_target_bytes" not in flat:
            flat["native_video_target_bytes"] = native_video_target_mb_to_bytes(
                understanding.get("native_video_target_mb")
            )
        elif "native_video_target_mb" in flat and "native_video_target_bytes" not in flat:
            flat["native_video_target_bytes"] = native_video_target_mb_to_bytes(
                flat.get("native_video_target_mb")
            )

        # Browser
        for src_k, dst_k in (
            ("enable_browser_fallback", "browser_enabled"),
            ("channel", "browser_channel"),
            ("cdp_url", "browser_cdp_url"),
            ("headless", "browser_headless"),
            ("background_window", "browser_background_window"),
            ("idle_close_seconds", "browser_idle_close_s"),
            ("max_runs_before_recycle", "browser_max_runs_before_restart"),
            ("page_timeout_s", "browser_nav_timeout_s"),
        ):
            if src_k in browser and dst_k not in flat:
                flat[dst_k] = browser[src_k]

        # Proactive share matrix (retired bilibili_share_mode / bilibili_target_* /
        # bilibili_card_fallback_to_link keys in legacy configs are silently ignored)
        for src_k, dst_k in (
            ("daily_share_limit", "daily_share_cap"),
            ("daily_watch_limit", "daily_watch_hard_cap"),
            ("douyin_target_friend_name", "dm_share_friend_name"),
            ("douyin_card_fallback_to_link", "dm_card_fallback_to_link"),
            ("qq_share_mode", "qq_share_mode"),
            ("bilibili_qq_share_mode", "bilibili_qq_share_mode"),
            ("enable_qq_miniapp_card", "enable_qq_miniapp_card"),
            ("qq_video_max_duration_s", "qq_video_max_duration_s"),
            ("max_bili_watch_duration_s", "max_bili_watch_duration_s"),
            ("douyin_share_mode", "douyin_share_mode"),
            ("browse_platforms", "browse_platforms"),
            ("max_shares_per_session", "max_shares_per_session"),
            ("multi_share_gap_min_s", "multi_share_gap_min_s"),
            ("multi_share_gap_max_s", "multi_share_gap_max_s"),
            ("enable_watch_heartbeat", "enable_watch_heartbeat"),
            ("watchlist_ttl_hours", "watchlist_ttl_hours"),
            ("watchlist_nudge_lead_hours", "watchlist_nudge_lead_hours"),
            ("watchlist_soft_demote_expired", "watchlist_soft_demote_expired"),
            ("pick_provider_id", "pick_provider_id"),
            ("share_copy_provider_id", "share_copy_provider_id"),
            ("exempt_social_watch_from_limit", "exempt_social_watch_from_limit"),
            ("owner_taste_bias_weight", "owner_taste_bias_weight"),
        ):
            if src_k in proactive and dst_k not in flat:
                flat[dst_k] = proactive[src_k]
        if "daily_watch_limit" in proactive and "daily_watch_soft_cap" not in flat:
            flat["daily_watch_soft_cap"] = proactive["daily_watch_limit"]

        # Role gate
        for src_k, dst_k in (
            ("gate_mode", "role_gate_mode"),
            ("record_watch_to_companion", "record_watch_to_companion"),
            ("daily_activity_cap", "daily_activity_cap"),
            ("promote_score_soft_mode", "promote_score_soft_mode"),
        ):
            if src_k in role_gate and dst_k not in flat:
                flat[dst_k] = role_gate[src_k]

        # Memory (v1.3.0)
        for key in (
            "keep_rejected_digests",
            "enable_embedding_search",
            "embedding_provider_id",
            "enable_digest_refresh",
            "digest_refresh_ttl_hours",
            "refresh_candidate_min_age_days",
            "enable_topic_digest",
            "topic_digest_every_n",
            "topic_digest_provider_id",
            "enable_video_archive",
            "archive_after_days",
            "archive_max_importance",
        ):
            if key in memory and key not in flat:
                flat[key] = memory[key]

        # Decision model (AstrBot ProviderType.DECISION)
        if "provider_id" in decision and "decision_provider_id" not in flat:
            flat["decision_provider_id"] = decision["provider_id"]
        if "enabled_scenes" in decision and "decision_enabled_scenes" not in flat:
            flat["decision_enabled_scenes"] = decision["enabled_scenes"]

        # Policy
        if (
            "captcha_cooldown_minutes" in policy
            and "circuit_breaker_cooldown_s" not in flat
        ):
            flat["circuit_breaker_cooldown_s"] = int(
                _safe_float(policy.get("captcha_cooldown_minutes"), 60.0) * 60
            )

        # Network proxy isolation
        for src_k, dst_k in (
            ("proxy_url", "proxy_url"),
            ("respect_env_proxy", "respect_env_proxy"),
        ):
            if src_k in network and dst_k not in flat:
                flat[dst_k] = network[src_k]

        # Douyin DM
        for src_k, dst_k in (
            ("watched_conversations", "dm_watched_conversations"),
            ("active_poll_seconds", "dm_active_poll_seconds"),
            ("idle_poll_seconds", "dm_idle_poll_seconds"),
            ("burst_merge_seconds", "dm_burst_merge_seconds"),
            ("inter_bubble_delay_min_s", "dm_inter_bubble_delay_min_s"),
            ("inter_bubble_delay_max_s", "dm_inter_bubble_delay_max_s"),
            ("daily_recycle_hour", "dm_daily_recycle_hour"),
            ("max_rss_mb", "dm_max_rss_mb"),
            ("login_timeout_s", "dm_login_timeout_s"),
            ("share_friend_name", "dm_share_friend_name"),
            ("card_fallback_to_link", "dm_card_fallback_to_link"),
        ):
            if src_k in douyin_dm and dst_k not in flat:
                flat[dst_k] = douyin_dm[src_k]

        # Bilibili DM
        for src_k, dst_k in (
            ("watched_uids", "bili_watched_uids"),
            ("active_poll_seconds", "bili_active_poll_seconds"),
            ("idle_poll_seconds", "bili_idle_poll_seconds"),
            ("inter_bubble_delay_min_s", "bili_inter_bubble_delay_min_s"),
            ("inter_bubble_delay_max_s", "bili_inter_bubble_delay_max_s"),
        ):
            if src_k in bili_dm and dst_k not in flat:
                flat[dst_k] = bili_dm[src_k]

        cfg = flat
        depth = str(cfg.get("analysis_depth", defaults.analysis_depth)).strip().lower()
        if depth not in VALID_ANALYSIS_DEPTHS:
            depth = defaults.analysis_depth
        thinking_mode = str(
            cfg.get("thinking_mode", defaults.thinking_mode) or defaults.thinking_mode
        ).strip().lower()
        if thinking_mode not in VALID_THINKING_MODES:
            thinking_mode = defaults.thinking_mode

        fallbacks = _parse_list_or_csv(
            cfg.get("fallback_provider_ids", defaults.fallback_provider_ids)
        )
        watched_convs = tuple(
            _parse_list_or_csv(
                cfg.get("dm_watched_conversations", defaults.dm_watched_conversations)
            )
        )
        bili_uids = tuple(
            _parse_list_or_csv(
                cfg.get("bili_watched_uids", defaults.bili_watched_uids)
            )
        )
        raw_browse_plats = _parse_list_or_csv(
            cfg.get("browse_platforms", defaults.browse_platforms)
        )
        browse_plats = tuple(
            p.lower() for p in raw_browse_plats if p.lower() in VALID_PLATFORMS
        ) or defaults.browse_platforms
        if "decision_enabled_scenes" in cfg and cfg["decision_enabled_scenes"] is not None:
            decision_scenes = normalize_decision_scenes(
                cfg["decision_enabled_scenes"],
                default=defaults.decision_enabled_scenes,
            )
        else:
            decision_scenes = defaults.decision_enabled_scenes

        dm_min = max(
            0.0,
            _safe_float(
                cfg.get("dm_inter_bubble_delay_min_s"),
                defaults.dm_inter_bubble_delay_min_s,
            ),
        )
        dm_max = max(
            dm_min,
            _safe_float(
                cfg.get("dm_inter_bubble_delay_max_s"),
                defaults.dm_inter_bubble_delay_max_s,
            ),
        )
        bili_min = max(
            0.0,
            _safe_float(
                cfg.get("bili_inter_bubble_delay_min_s"),
                defaults.bili_inter_bubble_delay_min_s,
            ),
        )
        bili_max = max(
            bili_min,
            _safe_float(
                cfg.get("bili_inter_bubble_delay_max_s"),
                defaults.bili_inter_bubble_delay_max_s,
            ),
        )

        return cls(
            analysis_depth=depth,  # type: ignore[arg-type]
            enable_native_video=_safe_bool(
                cfg.get("enable_native_video"), defaults.enable_native_video
            ),
            enable_native_audio=_safe_bool(
                cfg.get("enable_native_audio"), defaults.enable_native_audio
            ),
            frames_target=max(
                0, _safe_int(cfg.get("frames_target"), defaults.frames_target)
            ),
            frame_max_edge=max(
                0, _safe_int(cfg.get("frame_max_edge"), defaults.frame_max_edge)
            ),
            native_video_max_duration_s=(
                float(UNLIMITED_CAP)
                if is_unlimited_cap(cfg.get("native_video_max_duration_s"))
                else _safe_float(
                    cfg.get("native_video_max_duration_s"),
                    defaults.native_video_max_duration_s,
                )
            ),
            native_video_target_bytes=_safe_int(
                cfg.get("native_video_target_bytes"), defaults.native_video_target_bytes
            ),
            max_download_bytes=parse_cap_int(
                cfg.get("max_download_bytes"),
                defaults.max_download_bytes,
                min_positive=1,
            ),
            max_video_duration_s=(
                float(UNLIMITED_CAP)
                if is_unlimited_cap(cfg.get("max_video_duration_s"))
                else _safe_float(
                    cfg.get("max_video_duration_s"), defaults.max_video_duration_s
                )
            ),
            max_note_images=parse_cap_int(
                cfg.get("max_note_images"),
                defaults.max_note_images,
                min_positive=1,
            ),
            comment_count=_safe_int(cfg.get("comment_count"), defaults.comment_count),
            http_timeout_s=_clamp_float(
                cfg.get("http_timeout_s"), defaults.http_timeout_s, 5.0, 120.0
            ),
            download_timeout_s=_clamp_float(
                cfg.get("download_timeout_s"), defaults.download_timeout_s, 15.0, 600.0
            ),
            download_concurrency=max(
                1,
                min(
                    12,
                    _safe_int(
                        cfg.get("download_concurrency"), defaults.download_concurrency
                    ),
                ),
            ),
            bilibili_preferred_qn=_normalize_bilibili_preferred_qn(
                cfg.get("bilibili_preferred_qn"), defaults.bilibili_preferred_qn
            ),
            proxy_url=str(cfg.get("proxy_url", defaults.proxy_url) or "").strip(),
            respect_env_proxy=_safe_bool(
                cfg.get("respect_env_proxy"), defaults.respect_env_proxy
            ),
            prefer_lowbr=_safe_bool(cfg.get("prefer_lowbr"), defaults.prefer_lowbr),
            browser_enabled=_safe_bool(
                cfg.get("browser_enabled"), defaults.browser_enabled
            ),
            browser_headless=_safe_bool(
                cfg.get("browser_headless"), defaults.browser_headless
            ),
            browser_background_window=_safe_bool(
                cfg.get("browser_background_window"), defaults.browser_background_window
            ),
            browser_channel=str(
                cfg.get("browser_channel", defaults.browser_channel) or "msedge"
            ),
            browser_cdp_url=_safe_cdp_url(
                cfg.get("browser_cdp_url", defaults.browser_cdp_url)
            ),
            browser_user_data_dir=str(
                cfg.get("browser_user_data_dir", defaults.browser_user_data_dir) or ""
            ),
            browser_idle_close_s=_safe_float(
                cfg.get("browser_idle_close_s"), defaults.browser_idle_close_s
            ),
            browser_max_runs_before_restart=parse_cap_int(
                cfg.get("browser_max_runs_before_restart"),
                defaults.browser_max_runs_before_restart,
                min_positive=1,
            ),
            browser_nav_timeout_s=_safe_float(
                cfg.get("browser_nav_timeout_s"), defaults.browser_nav_timeout_s
            ),
            browser_xhr_wait_s=_safe_float(
                cfg.get("browser_xhr_wait_s"), defaults.browser_xhr_wait_s
            ),
            provider_id=str(
                cfg.get("provider_id")
                or cfg.get("vision_provider_id")
                or defaults.provider_id
            ).strip(),
            native_video_provider_id=str(
                cfg.get("native_video_provider_id", defaults.native_video_provider_id)
                or ""
            ).strip(),
            long_video_provider_id=str(
                cfg.get("long_video_provider_id", defaults.long_video_provider_id)
                or ""
            ).strip(),
            long_video_threshold_s=min(
                3600,
                max(
                    30,
                    _safe_int(
                        cfg.get("long_video_threshold_s"),
                        defaults.long_video_threshold_s,
                    ),
                ),
            ),
            fallback_provider_ids=fallbacks,
            stt_provider_id=str(
                cfg.get("stt_provider_id", defaults.stt_provider_id) or ""
            ).strip(),
            taste_provider_id=str(
                cfg.get("taste_provider_id", defaults.taste_provider_id) or ""
            ).strip(),
            use_stt_fallback=_safe_bool(
                cfg.get("use_stt_fallback"), defaults.use_stt_fallback
            ),
            thinking_mode=thinking_mode,  # type: ignore[arg-type]
            max_output_tokens=max(
                2048,
                _safe_int(cfg.get("max_output_tokens"), defaults.max_output_tokens),
            ),
            llm_timeout_s=min(
                300.0,
                max(5.0, _safe_float(cfg.get("llm_timeout_s"), defaults.llm_timeout_s)),
            ),
            digest_cache_ttl_s=_safe_int(
                cfg.get("digest_cache_ttl_s"), defaults.digest_cache_ttl_s
            ),
            url_debounce_ttl_s=_safe_float(
                cfg.get("url_debounce_ttl_s"), defaults.url_debounce_ttl_s
            ),
            daily_watch_soft_cap=parse_cap_int(
                cfg.get("daily_watch_soft_cap"),
                defaults.daily_watch_soft_cap,
                min_positive=1,
            ),
            daily_watch_hard_cap=parse_cap_int(
                cfg.get("daily_watch_hard_cap"),
                defaults.daily_watch_hard_cap,
                min_positive=1,
            ),
            daily_share_cap=parse_cap_int(
                cfg.get("daily_share_cap"),
                defaults.daily_share_cap,
                min_positive=0,
            ),
            daily_token_soft_cap=parse_cap_int(
                cfg.get("daily_token_soft_cap"),
                defaults.daily_token_soft_cap,
                min_positive=0,
            ),
            daily_token_hard_cap=parse_cap_int(
                cfg.get("daily_token_hard_cap"),
                defaults.daily_token_hard_cap,
                min_positive=0,
            ),
            circuit_breaker_cooldown_s=_safe_int(
                cfg.get("circuit_breaker_cooldown_s"),
                defaults.circuit_breaker_cooldown_s,
            ),
            temp_dir=str(cfg.get("temp_dir", defaults.temp_dir) or "").strip(),
            ffmpeg_path=str(cfg.get("ffmpeg_path", defaults.ffmpeg_path) or "").strip(),
            ffprobe_path=str(
                cfg.get("ffprobe_path", defaults.ffprobe_path) or ""
            ).strip(),
            max_ffmpeg_concurrency=max(
                1,
                min(
                    8,
                    _safe_int(
                        cfg.get("max_ffmpeg_concurrency"),
                        defaults.max_ffmpeg_concurrency,
                    ),
                ),
            ),
            dm_watched_conversations=watched_convs,
            dm_active_poll_seconds=max(
                1.0,
                _safe_float(
                    cfg.get("dm_active_poll_seconds"), defaults.dm_active_poll_seconds
                ),
            ),
            dm_idle_poll_seconds=max(
                2.0,
                _safe_float(
                    cfg.get("dm_idle_poll_seconds"), defaults.dm_idle_poll_seconds
                ),
            ),
            dm_burst_merge_seconds=max(
                0.0,
                _safe_float(
                    cfg.get("dm_burst_merge_seconds"), defaults.dm_burst_merge_seconds
                ),
            ),
            dm_inter_bubble_delay_min_s=dm_min,
            dm_inter_bubble_delay_max_s=dm_max,
            dm_daily_recycle_hour=max(
                0,
                min(
                    23,
                    _safe_int(
                        cfg.get("dm_daily_recycle_hour"), defaults.dm_daily_recycle_hour
                    ),
                ),
            ),
            dm_max_rss_mb=max(
                256, _safe_int(cfg.get("dm_max_rss_mb"), defaults.dm_max_rss_mb)
            ),
            dm_login_timeout_s=max(
                30,
                _safe_int(cfg.get("dm_login_timeout_s"), defaults.dm_login_timeout_s),
            ),
            dm_share_friend_name=str(
                cfg.get("dm_share_friend_name", defaults.dm_share_friend_name) or ""
            ).strip(),
            dm_card_fallback_to_link=_safe_bool(
                cfg.get("dm_card_fallback_to_link"), defaults.dm_card_fallback_to_link
            ),
            bili_watched_uids=bili_uids,
            bili_active_poll_seconds=max(
                1.0,
                _safe_float(
                    cfg.get("bili_active_poll_seconds"),
                    defaults.bili_active_poll_seconds,
                ),
            ),
            bili_idle_poll_seconds=max(
                2.0,
                _safe_float(
                    cfg.get("bili_idle_poll_seconds"), defaults.bili_idle_poll_seconds
                ),
            ),
            bili_inter_bubble_delay_min_s=bili_min,
            bili_inter_bubble_delay_max_s=bili_max,
            bili_include_subtitles=_safe_bool(
                cfg.get("bili_include_subtitles"), defaults.bili_include_subtitles
            ),
            bili_include_danmaku=_safe_bool(
                cfg.get("bili_include_danmaku"), defaults.bili_include_danmaku
            ),
            qq_share_mode=str(
                cfg.get("qq_share_mode", defaults.qq_share_mode) or defaults.qq_share_mode
            ).strip(),
            bilibili_qq_share_mode=str(
                cfg.get("bilibili_qq_share_mode", defaults.bilibili_qq_share_mode)
                or defaults.bilibili_qq_share_mode
            ).strip(),
            enable_qq_miniapp_card=_safe_bool(
                cfg.get("enable_qq_miniapp_card"), defaults.enable_qq_miniapp_card
            ),
            qq_video_max_duration_s=parse_cap_int(
                cfg.get("qq_video_max_duration_s"),
                defaults.qq_video_max_duration_s,
                min_positive=15,
            ),
            max_bili_watch_duration_s=float(
                parse_cap_int(
                    cfg.get("max_bili_watch_duration_s"),
                    int(defaults.max_bili_watch_duration_s),
                    min_positive=60,
                )
            ),
            douyin_share_mode=str(
                cfg.get("douyin_share_mode", defaults.douyin_share_mode)
                or defaults.douyin_share_mode
            ).strip(),
            browse_platforms=browse_plats,
            max_shares_per_session=parse_cap_int(
                cfg.get("max_shares_per_session"),
                defaults.max_shares_per_session,
                min_positive=1,
            ),
            multi_share_gap_min_s=max(
                0,
                _safe_int(
                    cfg.get("multi_share_gap_min_s"), defaults.multi_share_gap_min_s
                ),
            ),
            multi_share_gap_max_s=max(
                max(
                    0,
                    _safe_int(
                        cfg.get("multi_share_gap_min_s"), defaults.multi_share_gap_min_s
                    ),
                ),
                _safe_int(
                    cfg.get("multi_share_gap_max_s"), defaults.multi_share_gap_max_s
                ),
            ),
            pick_provider_id=str(
                cfg.get("pick_provider_id", defaults.pick_provider_id) or ""
            ).strip(),
            share_copy_provider_id=str(
                cfg.get("share_copy_provider_id", defaults.share_copy_provider_id)
                or ""
            ).strip(),
            exempt_social_watch_from_limit=_safe_bool(
                cfg.get("exempt_social_watch_from_limit"),
                defaults.exempt_social_watch_from_limit,
            ),
            owner_taste_bias_weight=_clamp_owner_taste_bias_weight(
                cfg.get("owner_taste_bias_weight"),
                defaults.owner_taste_bias_weight,
            ),
            role_gate_mode=str(
                cfg.get("role_gate_mode", defaults.role_gate_mode) or defaults.role_gate_mode
            ).strip(),
            record_watch_to_companion=_safe_bool(
                cfg.get("record_watch_to_companion"), defaults.record_watch_to_companion
            ),
            daily_activity_cap=parse_cap_int(
                cfg.get("daily_activity_cap"),
                defaults.daily_activity_cap,
                min_positive=0,
            ),
            enable_ad_filter=_safe_bool(
                cfg.get("enable_ad_filter"), defaults.enable_ad_filter
            ),
            enable_scene_keyframes=_safe_bool(
                cfg.get("enable_scene_keyframes"), defaults.enable_scene_keyframes
            ),
            enable_watch_heartbeat=_safe_bool(
                cfg.get("enable_watch_heartbeat"), defaults.enable_watch_heartbeat
            ),
            keep_rejected_digests=_safe_bool(
                cfg.get("keep_rejected_digests"), defaults.keep_rejected_digests
            ),
            enable_embedding_search=_safe_bool(
                cfg.get("enable_embedding_search"), defaults.enable_embedding_search
            ),
            embedding_provider_id=str(
                cfg.get("embedding_provider_id", defaults.embedding_provider_id) or ""
            ).strip(),
            enable_digest_refresh=_safe_bool(
                cfg.get("enable_digest_refresh"), defaults.enable_digest_refresh
            ),
            digest_refresh_ttl_hours=max(
                0,
                _safe_int(
                    cfg.get("digest_refresh_ttl_hours"), defaults.digest_refresh_ttl_hours
                ),
            ),
            refresh_candidate_min_age_days=max(
                0,
                _safe_int(
                    cfg.get("refresh_candidate_min_age_days"),
                    defaults.refresh_candidate_min_age_days,
                ),
            ),
            enable_topic_digest=_safe_bool(
                cfg.get("enable_topic_digest"), defaults.enable_topic_digest
            ),
            topic_digest_every_n=max(
                1,
                _safe_int(
                    cfg.get("topic_digest_every_n"), defaults.topic_digest_every_n
                ),
            ),
            topic_digest_provider_id=str(
                cfg.get("topic_digest_provider_id", defaults.topic_digest_provider_id)
                or ""
            ).strip(),
            enable_video_archive=_safe_bool(
                cfg.get("enable_video_archive"), defaults.enable_video_archive
            ),
            archive_after_days=max(
                1,
                _safe_int(cfg.get("archive_after_days"), defaults.archive_after_days),
            ),
            archive_max_importance=max(
                0.0,
                min(
                    5.0,
                    _safe_float(
                        cfg.get("archive_max_importance"), defaults.archive_max_importance
                    ),
                ),
            ),
            promote_score_soft_mode=_safe_bool(
                cfg.get("promote_score_soft_mode"), defaults.promote_score_soft_mode
            ),
            watchlist_ttl_hours=max(
                0,
                _safe_int(cfg.get("watchlist_ttl_hours"), defaults.watchlist_ttl_hours),
            ),
            watchlist_nudge_lead_hours=max(
                0,
                _safe_int(
                    cfg.get("watchlist_nudge_lead_hours"),
                    defaults.watchlist_nudge_lead_hours,
                ),
            ),
            watchlist_soft_demote_expired=_safe_bool(
                cfg.get("watchlist_soft_demote_expired"),
                defaults.watchlist_soft_demote_expired,
            ),
            decision_provider_id=str(
                cfg.get("decision_provider_id", defaults.decision_provider_id) or ""
            ).strip(),
            decision_enabled_scenes=decision_scenes,
            bilibili_risk=BilibiliRiskConfig.from_plugin_config(cfg),
        )

    @classmethod
    def from_plugin_config(cls, cfg: Mapping[str, Any] | None) -> WatchConfig:
        """Alias for `from_mapping` accepting nested plugin config dicts."""
        return cls.from_mapping(cfg)


# Backward-compatible aliases for Douyin modules/callers
DouyinRef = MediaRef
DouyinAuthor = VideoAuthor
DouyinStats = VideoStats
DouyinComment = VideoComment
DouyinMedia = VideoMedia


def _safe_int(value: Any, default: int = 0) -> int:
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _safe_cdp_url(value: Any) -> str:
    """Validate optional local-loopback CDP URL fail-safely so invalid config never crashes boot."""
    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        from .network import validate_cdp_url

        return validate_cdp_url(raw)
    except Exception as exc:
        try:
            from astrbot.api import logger

            logger.warning("Ignoring invalid browser.cdp_url (%s): %s", type(exc).__name__, exc)
        except Exception:
            pass
        return ""


def _safe_float(value: Any, default: float = 0.0) -> float:
    if value is None or isinstance(value, bool):
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _safe_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off"):
        return False
    return default


def _safe_optional_bool(value: Any) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off"):
        return False
    return None


VALID_BILIBILI_PREFERRED_QNS: tuple[int, ...] = (16, 32, 64, 80)


def _clamp_float(value: Any, default: float, lo: float, hi: float) -> float:
    val = _safe_float(value, default)
    if val != val or math.isinf(val):
        val = default
    return max(lo, min(hi, val))


def _normalize_bilibili_preferred_qn(value: Any, default: int = 32) -> int:
    """Parse Bilibili preferred quality `qn` (accepts int or numeric str); invalid falls back to 32."""
    if value is None or isinstance(value, bool):
        return default if default in VALID_BILIBILI_PREFERRED_QNS else 32
    try:
        if isinstance(value, float):
            if not math.isfinite(value) or not value.is_integer():
                return default
            qn = int(value)
        else:
            qn = int(str(value).strip(), 10)
    except (TypeError, ValueError):
        return default
    return qn if qn in VALID_BILIBILI_PREFERRED_QNS else default


def _clamp_owner_taste_bias_weight(value: Any, default: float = 0.8) -> float:
    """Clamp the Issue #21 owner-taste triage bias weight into `0.0..3.0` (NaN -> default)."""
    val = _safe_float(value, default)
    if val != val or math.isinf(val):
        val = default
    return round(max(0.0, min(3.0, val)), 3)


def _safe_str_list(value: Any) -> list[str]:
    if not value or isinstance(value, (str, bytes)):
        return []
    result: list[str] = []
    for item in value:
        if item is not None:
            text = str(item).strip()
            if text:
                result.append(text)
    return result


def _parse_list_or_csv(value: Any) -> list[str]:
    if isinstance(value, str):
        return [p.strip() for p in value.split(",") if p.strip()]
    return _safe_str_list(value)


def normalize_decision_scenes(
    value: Any,
    *,
    default: tuple[str, ...] = ALL_DECISION_SCENES,
) -> tuple[str, ...]:
    """Filter and deduplicate `decision.enabled_scenes` preserving order (explicit `[]` -> `()`)."""
    if value is None:
        return default
    raw_items = _parse_list_or_csv(value) if isinstance(value, (str, list, tuple, set)) else []
    seen: set[str] = set()
    out: list[str] = []
    for item in raw_items:
        cleaned = str(item or "").strip().lower()
        if cleaned in VALID_DECISION_SCENES and cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
    return tuple(out)


def _safe_audio_status(value: Any) -> str:
    cleaned = str(value or "").strip().lower()
    return cleaned if cleaned in VALID_AUDIO_STATUSES else ""


def _safe_stt_status(value: Any) -> str:
    cleaned = str(value or "").strip().lower()
    return cleaned if cleaned in VALID_STT_STATUSES else ""


def _safe_optional_score(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if num != num:  # NaN guard
        return None
    return round(max(1.0, min(10.0, num)), 2)


def _safe_optional_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if num != num or num in (float("inf"), float("-inf")):
        return None
    return num


def _safe_taste_reason(value: Any) -> str:
    if value is None:
        return ""
    cleaned = " ".join(str(value).split()).strip()
    return cleaned[:120]


def normalize_persona_affinity(value: Any) -> PersonaAffinity:
    """Normalize English or common Chinese persona affinity labels into `love|like|neutral|dislike|''`."""
    if value is None or isinstance(value, bool):
        return ""
    raw = " ".join(str(value).split()).strip()
    if not raw:
        return ""
    low = raw.lower()
    if low in ("love", "like", "neutral", "dislike"):
        return low  # type: ignore[return-value]
    if any(tok in raw for tok in ("超爱", "非常喜欢", "很喜欢", "特别喜欢", "最爱", "强推")):
        return "love"
    if any(tok in raw for tok in ("不喜欢", "不感冒", "无感", "劝退", "讨厌", "反感", "没兴趣")):
        return "dislike"
    if any(tok in raw for tok in ("喜欢", "合胃口", "感兴趣", "不错", "挺好")):
        return "like"
    if any(tok in raw for tok in ("一般", "中立", "还行", "普通", "凑合", "中庸")):
        return "neutral"
    return ""


_safe_persona_affinity = normalize_persona_affinity


def _safe_timeline(value: Any) -> tuple[dict[str, Any], ...]:
    if not value or isinstance(value, (str, bytes, Mapping)):
        return ()
    entries: list[dict[str, Any]] = []
    for item in value:
        if not isinstance(item, Mapping):
            continue
        text = " ".join(str(item.get("text") or "").split()).strip()
        if not text:
            continue
        at_val = max(0, _safe_int(item.get("at")))
        entries.append({"at": at_val, "text": text[:200]})
        if len(entries) >= 24:
            break
    entries.sort(key=lambda x: x["at"])
    return tuple(entries)
