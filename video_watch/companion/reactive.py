"""Unified multi-platform (Douyin + Bilibili) reactive watching, LRU thumbnail cache, and on_llm_request hook."""

from __future__ import annotations

import asyncio
import base64
import inspect
import json
import os
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps

from ..decision_client import BooleanQuestionSpec, ChoiceQuestionSpec

from ..media import (
    LocalMediaCache,
    VideoUnderstandingEngine,
    async_media_workdir,
    build_metadata_only_digest,
    extract_hybrid_keyframes,
    provider_supports_image,
)
from ..media.embedding import (
    build_digest_embedding_text,
    embed_text_fail_open,
)
from ..provider_guard import host_chat_providers_ready
from ..models import (
    VALID_ANALYSIS_DEPTHS,
    AnalysisDepth,
    MediaRef,
    VideoDigest,
    VideoMedia,
    WatchConfig,
    make_media_key,
)
from ..providers.base import (
    AuthExpiredError,
    BrowserUnavailableError,
    CaptchaError,
    InvalidMediaRefError,
    LoginWallError,
    MediaTooLargeError,
    NotFoundError,
    RateLimitError,
    VideoTransportError,
)
from ..providers.bilibili.http_client import BilibiliHttpClient
from ..providers.douyin.browser_xhr import BrowserXhrTransport
from ..providers.douyin.http_fast import HttpFastTransport
from ..store import WatchStore, _is_self_browsed_source, make_content_hash
from ..url_parser import (
    UrlDebounceCache,
    extract_media_refs_from_event,
    extract_media_refs_from_text,
    is_valid_avid,
    is_valid_aweme_id,
    is_valid_bvid,
)

from astrbot.api import logger

MAX_REFS_PER_TURN = 2
QUOTA_EXEMPT_SOURCES: tuple[str, ...] = ("comment_context", "watchlist")


def is_quota_exempt_source(source_channel: str | None) -> bool:
    """Whether a watch source is exempt from `daily_watch_limit` (Issue #21).

    Matches `comment_context`, `watchlist` and prefixed variants like `comment_context:owner`.
    """
    src = str(source_channel or "").strip().lower()
    if not src:
        return False
    for base in QUOTA_EXEMPT_SOURCES:
        if src == base or src.startswith(f"{base}:"):
            return True
    return False
MAX_THUMB_CACHE_BYTES = 20 * 1024 * 1024  # 20 MB bounded LRU cache
THUMB_MAX_EDGE = 512
THUMB_JPEG_QUALITY = 78

CIRCUIT_BROWSER_CAPTCHA = "browser_captcha"
CIRCUIT_BROWSER_LOGIN_WALL = "browser_login_wall"
CIRCUIT_BILI_RATE_LIMIT = "bilibili_rate_limit"
CIRCUIT_BILI_AUTH_EXPIRED = "bilibili_auth_expired"

SHARE_HEADER = "对方刚发来一个视频（已通过专用视频观看插件看完），以下是视频内容记录："
SELF_HEADER = "你最近自己看过的一些内容（不是对方发的）："
SESSION_SHARE_FOLLOWUP_HEADER = "本轮对话刚聊过的视频记录（对方之前发过）："
_VIDEO_INJECT_MARKER = SHARE_HEADER
_RECENT_BROWSE_MARKER = SELF_HEADER
_SESSION_SHARE_MARKER = SESSION_SHARE_FOLLOWUP_HEADER
_FAILURE_INJECT_MARKER = "（是视频/卡片，不是图片），你这次点开没看成"
_SAFE_KEY_RE = re.compile(r"[^A-Za-z0-9_-]+")
_PAGE_SUFFIX_RE = re.compile(r":p(\d+)$", re.IGNORECASE)

SESSION_SHARE_TTL_SECONDS = 900.0  # 15-minute per-session follow-up continuity
SESSION_SHARE_MAX_ITEMS = 2
SESSION_SHARE_MAX_SCOPES = 200


def _safe_thumb_prefix(media_key: str) -> str:
    return _SAFE_KEY_RE.sub("_", str(media_key or "").strip()).strip("_")


def _resolve_page_num(obj: Any) -> int:
    """Read positive 1-based page number from `MediaRef` / `VideoMedia` (`page_num` or `page`)."""
    raw = getattr(obj, "page_num", None)
    if raw is None:
        raw = getattr(obj, "page", 1)
    try:
        return max(1, int(raw or 1))
    except (TypeError, ValueError):
        return 1


def _split_scoped_media_id(media_id: str) -> tuple[str, int]:
    """Split an optional `:pN` page suffix from `media_id` -> `(base_id, page_num)`."""
    cleaned = str(media_id or "").strip()
    if not cleaned:
        return "", 1
    m = _PAGE_SUFFIX_RE.search(cleaned)
    if m is None:
        return cleaned, 1
    try:
        page = max(1, int(m.group(1)))
    except ValueError:
        page = 1
    base = cleaned[: m.start()].strip()
    return base, page


def _format_scoped_media_id(media_id: str, page_num: int = 1) -> str:
    """Idempotently attach `:p{page}` for `page > 1`; keep `base_id` for `page <= 1`."""
    base, existing_page = _split_scoped_media_id(media_id)
    if not base:
        return ""
    try:
        page = max(1, int(page_num or 1))
    except (TypeError, ValueError):
        page = 1
    eff_page = page if page > 1 else existing_page
    if eff_page <= 1:
        return base
    return f"{base}:p{eff_page}"


def _scoped_media_key_for_ref(ref: MediaRef) -> str:
    """Build canonical page-scoped media_key for a `MediaRef` (Issue #40)."""
    raw_id = (ref.media_id or "").strip() or (
        f"av{ref.aid}" if int(getattr(ref, "aid", 0) or 0) > 0 else ""
    )
    if not raw_id:
        return ref.canonical_key
    if ref.platform == "bilibili":
        scoped_id = _format_scoped_media_id(raw_id, _resolve_page_num(ref))
        return make_media_key("bilibili", scoped_id)
    return make_media_key(ref.platform, raw_id)


def _scoped_media_key_for_media(media: VideoMedia) -> str:
    """Build canonical page-scoped media_key for a `VideoMedia` (Issue #40)."""
    if media.platform == "bilibili":
        page = _resolve_page_num(media)
        scoped_id = _format_scoped_media_id(media.media_id, page)
        if scoped_id:
            return make_media_key("bilibili", scoped_id)
    return media.media_key


def _build_canonical_url_from_id(
    platform: str,
    media_id: str,
    media_type: str = "video",
    page_num: int = 1,
) -> str:
    """Build canonical web URL from a possibly `:pN`-scoped `media_id`."""
    base_id, embedded_page = _split_scoped_media_id(media_id)
    eff_page = max(1, int(page_num or 1))
    if eff_page <= 1 and embedded_page > 1:
        eff_page = embedded_page
    if platform == "bilibili":
        if media_type == "note":
            return f"https://www.bilibili.com/opus/{base_id}"
        url = f"https://www.bilibili.com/video/{base_id}"
        return f"{url}?p={eff_page}" if eff_page > 1 else url
    return f"https://www.douyin.com/{'note' if media_type == 'note' else 'video'}/{base_id}"


def _ensure_part_no_save(part: Any, fallback_dict: dict[str, Any]) -> Any:
    """Guarantee `_no_save=True` on injected ContentPart objects so they never bloat saved history."""
    if isinstance(part, dict):
        part["_no_save"] = True
        return part
    mark_fn = getattr(part, "mark_as_temp", None)
    if callable(mark_fn):
        try:
            mark_fn()
        except Exception:
            pass
    if not getattr(part, "_no_save", False):
        try:
            setattr(part, "_no_save", True)
        except Exception:
            return dict(fallback_dict, _no_save=True)
    if not getattr(part, "_no_save", False):
        return dict(fallback_dict, _no_save=True)
    return part


def _make_text_part(text: str) -> Any:
    """Create an AstrBot TextPart unconditionally marked `_no_save=True`."""
    fallback = {"type": "text", "text": text, "_no_save": True}
    try:
        from astrbot.core.agent.message import TextPart

        part = TextPart(text=text)
        return _ensure_part_no_save(part, fallback)
    except ImportError:
        return fallback


def _make_image_url_part(data_uri: str) -> Any:
    """Create an AstrBot ImageURLPart unconditionally marked `_no_save=True`."""
    fallback = {
        "type": "image_url",
        "image_url": {"url": data_uri, "id": None},
        "_no_save": True,
    }
    try:
        from astrbot.core.agent.message import ImageURLPart

        part = ImageURLPart(image_url=ImageURLPart.ImageURL(url=data_uri, id=None))
        return _ensure_part_no_save(part, fallback)
    except ImportError:
        return fallback


def _part_text_value(part: Any) -> str:
    if isinstance(part, Mapping):
        return str(part.get("text") or "")
    return str(getattr(part, "text", "") or "")


def _is_group_event(event: Any) -> bool:
    get_group_id = getattr(event, "get_group_id", None)
    if callable(get_group_id):
        try:
            gid = get_group_id()
            if gid:
                return True
        except Exception:
            pass
    msg_obj = getattr(event, "message_obj", None)
    if msg_obj is not None:
        if getattr(msg_obj, "group_id", None):
            return True
        msg_type = str(getattr(msg_obj, "type", "") or "").lower()
        if "group" in msg_type:
            return True
    umo = str(getattr(event, "unified_msg_origin", "") or "").lower()
    if "groupmessage" in umo:
        return True
    return False


def _event_scope_key(event: Any) -> str:
    for attr in ("unified_msg_origin", "session_id"):
        val = getattr(event, attr, None)
        if isinstance(val, str) and val.strip():
            return val.strip()
    get_session = getattr(event, "get_session_id", None)
    if callable(get_session):
        try:
            val = get_session()
            if val:
                return str(val)
        except Exception:
            pass
    return "default"


def _format_count(value: int) -> str:
    if value >= 10_000:
        return f"{value / 10_000:.1f}万"
    return str(value)


@dataclass(slots=True)
class ReactiveConfig:
    """Configuration for reactive on_llm_request Douyin + Bilibili watching & injection."""

    enable: bool = True
    auto_inject_on_link: bool = True
    inject_keyframes_to_chat: bool = True
    max_chat_keyframes: int = 3
    request_timeout_s: float = 45.0
    cache_ttl_hours: int = 24
    ignore_groups: bool = False
    fetch_comments: bool = True
    comments_count: int = 8
    captcha_cooldown_s: int = 7200
    login_wall_cooldown_s: int = 3600
    inject_recent_browse_memory: bool = True
    recent_browse_memory_hours: int = 72
    recent_browse_fresh_minutes: int = 30
    recent_browse_min_relevance: float = 0.28
    recent_browse_memory_limit: int = 3
    recent_browse_memory_max_chars: int = 300
    keep_rejected_digests: bool = False
    enable_embedding_search: bool = False
    embedding_provider_id: str = ""
    digest_refresh_ttl_hours: int | None = None
    taste_provider_id: str = ""
    exempt_social_watch_from_limit: bool = True

    @property
    def cache_ttl_seconds(self) -> int:
        return max(0, int(self.cache_ttl_hours) * 3600)

    @classmethod
    def from_plugin_config(cls, config: Mapping[str, Any] | None) -> ReactiveConfig:
        cfg = config if isinstance(config, Mapping) else {}
        reac = cfg.get("reactive") if isinstance(cfg.get("reactive"), Mapping) else {}
        rg = cfg.get("role_gate") if isinstance(cfg.get("role_gate"), Mapping) else {}
        ext = cfg.get("extract") if isinstance(cfg.get("extract"), Mapping) else {}
        und = cfg.get("understanding") if isinstance(cfg.get("understanding"), Mapping) else {}
        pol = cfg.get("policy") if isinstance(cfg.get("policy"), Mapping) else {}
        mem = cfg.get("memory") if isinstance(cfg.get("memory"), Mapping) else {}
        pro = cfg.get("proactive") if isinstance(cfg.get("proactive"), Mapping) else {}

        def _b(d: Mapping[str, Any], key: str, default: bool) -> bool:
            val = d.get(key, default)
            if isinstance(val, bool):
                return val
            return str(val).strip().lower() in ("1", "true", "yes", "on")

        def _i(d: Mapping[str, Any], key: str, default: int, lo: int = 0) -> int:
            try:
                if isinstance(d.get(key), bool):
                    return default
                return max(lo, int(d.get(key, default)))
            except (TypeError, ValueError):
                return default

        def _f(d: Mapping[str, Any], key: str, default: float, lo: float = 1.0) -> float:
            try:
                if isinstance(d.get(key), bool):
                    return default
                return max(lo, float(d.get(key, default)))
            except (TypeError, ValueError):
                return default

        recent_mem_src = reac if "inject_recent_browse_memory" in reac else rg
        refresh_ttl_hours = (
            _i(mem, "digest_refresh_ttl_hours", 168, lo=0)
            if "digest_refresh_ttl_hours" in mem
            else None
        )

        return cls(
            enable=_b(reac, "enable", True),
            auto_inject_on_link=_b(reac, "auto_inject_on_link", True),
            inject_keyframes_to_chat=_b(reac, "inject_keyframes_to_chat", True),
            max_chat_keyframes=min(6, _i(reac, "max_chat_keyframes", 3, lo=0)),
            request_timeout_s=_f(reac, "request_timeout_s", 45.0, lo=2.0),
            cache_ttl_hours=_i(reac, "cache_ttl_hours", 24, lo=0),
            ignore_groups=_b(reac, "ignore_groups", False),
            fetch_comments=_b(ext, "fetch_comments", True),
            comments_count=_i(ext, "comments_count", 8, lo=0),
            captcha_cooldown_s=_i(pol, "captcha_cooldown_minutes", 120, lo=1) * 60,
            login_wall_cooldown_s=_i(pol, "login_wall_cooldown_minutes", 60, lo=1) * 60,
            inject_recent_browse_memory=_b(recent_mem_src, "inject_recent_browse_memory", True),
            recent_browse_memory_hours=min(
                168, _i(recent_mem_src, "recent_browse_memory_hours", 72, lo=1)
            ),
            recent_browse_fresh_minutes=min(
                240, _i(recent_mem_src, "recent_browse_fresh_minutes", 30, lo=1)
            ),
            recent_browse_min_relevance=min(
                0.95, max(0.05, _f(recent_mem_src, "recent_browse_min_relevance", 0.28, lo=0.05))
            ),
            recent_browse_memory_limit=min(
                5, _i(recent_mem_src, "recent_browse_memory_limit", 3, lo=1)
            ),
            recent_browse_memory_max_chars=min(
                400, _i(recent_mem_src, "recent_browse_memory_max_chars", 300, lo=100)
            ),
            keep_rejected_digests=_b(mem, "keep_rejected_digests", False),
            enable_embedding_search=_b(mem, "enable_embedding_search", False),
            embedding_provider_id=str(mem.get("embedding_provider_id") or "").strip(),
            digest_refresh_ttl_hours=refresh_ttl_hours,
            taste_provider_id=str(und.get("taste_provider_id") or "").strip(),
            exempt_social_watch_from_limit=_b(pro, "exempt_social_watch_from_limit", True),
        )


@dataclass(slots=True)
class WatchResult:
    """Result of watching a single Douyin or Bilibili reference."""

    digest: VideoDigest
    media: VideoMedia | None = None
    thumb_paths: list[Path] = field(default_factory=list)
    from_cache: bool = False
    ref: MediaRef | None = None


class ThumbnailLruCache:
    """Bounded on-disk LRU cache for small JPEG keyframes/covers (<= 20 MB)."""

    def __init__(
        self,
        cache_dir: str | Path,
        *,
        max_bytes: int = MAX_THUMB_CACHE_BYTES,
    ) -> None:
        self.cache_dir = Path(cache_dir)
        self.max_bytes = max(1_000_000, int(max_bytes))

    def _ensure_dir(self) -> None:
        self.cache_dir.mkdir(parents=True, exist_ok=True)

    def get_for_key(self, media_key: str, *, limit: int = 3) -> list[Path]:
        """Return up to `limit` cached thumbnail paths for `media_key` and bump mtime."""
        prefix = _safe_thumb_prefix(media_key)
        if not prefix or limit <= 0 or not self.cache_dir.is_dir():
            return []
        prefix_with_sep = f"{prefix}_"
        matches = sorted(
            path
            for path in self.cache_dir.glob(f"{prefix}_*.jpg")
            if path.stem.startswith(prefix_with_sep)
            and path.stem[len(prefix_with_sep) :].isdigit()
        )[:limit]
        now = time.time()
        valid: list[Path] = []
        for path in matches:
            if path.is_file() and path.stat().st_size > 0:
                try:
                    os.utime(path, (now, now))
                except OSError:
                    pass
                valid.append(path)
        return valid

    def get_for_aweme(self, aweme_id: str, *, limit: int = 3) -> list[Path]:
        """Backward-compatible helper looking up either `aweme_id` or `douyin:<aweme_id>`."""
        found = self.get_for_key(aweme_id, limit=limit)
        if found:
            return found
        if ":" not in aweme_id:
            return self.get_for_key(f"douyin:{aweme_id}", limit=limit)
        return []

    def save_images(
        self,
        media_key: str,
        src_paths: list[Path],
        *,
        limit: int = 3,
        max_edge: int = THUMB_MAX_EDGE,
    ) -> list[Path]:
        """Resize & store up to `limit` images as compact JPEGs and enforce LRU byte cap."""
        prefix = _safe_thumb_prefix(media_key)
        if not prefix or limit <= 0 or not src_paths:
            return []
        self._ensure_dir()
        saved: list[Path] = []
        for idx, src in enumerate(src_paths[:limit], start=1):
            if not src.is_file():
                continue
            dst = self.cache_dir / f"{prefix}_{idx:02d}.jpg"
            try:
                with Image.open(src) as img:
                    img = ImageOps.exif_transpose(img)
                    if img.mode != "RGB":
                        img = img.convert("RGB")
                    img.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)
                    img.save(dst, format="JPEG", quality=THUMB_JPEG_QUALITY, optimize=True)
                if dst.is_file() and dst.stat().st_size > 0:
                    saved.append(dst)
            except Exception as exc:
                logger.debug("Failed to cache thumbnail %s for %s: %s", src, media_key, exc)
                dst.unlink(missing_ok=True)
        self.prune()
        return saved

    def prune(self) -> int:
        """Evict oldest cached JPEG thumbnails until total size <= max_bytes."""
        if not self.cache_dir.is_dir():
            return 0
        entries: list[tuple[float, int, Path]] = []
        total_bytes = 0
        for item in self.cache_dir.iterdir():
            if not item.is_file():
                continue
            try:
                st = item.stat()
            except OSError:
                continue
            total_bytes += st.st_size
            entries.append((st.st_mtime, st.st_size, item))

        if total_bytes <= self.max_bytes:
            return 0

        entries.sort(key=lambda row: row[0])
        removed = 0
        for _mtime, size, path in entries:
            if total_bytes <= self.max_bytes:
                break
            try:
                path.unlink(missing_ok=True)
                total_bytes -= size
                removed += 1
            except OSError:
                continue
        return removed


def _clip_at_boundary(text: str, max_chars: int, *, ellipsis: str = "…") -> str:
    """Clip text to <= max_chars preferring sentence (`。！？；`) then clause (`，、 `) boundaries."""
    cleaned = str(text or "").strip()
    if max_chars <= 0 or len(cleaned) <= max_chars:
        return cleaned
    budget = max(1, max_chars - len(ellipsis))
    candidate = cleaned[:budget]
    min_keep = max(4, int(budget * 0.45))

    for idx in range(len(candidate) - 1, min_keep - 1, -1):
        if candidate[idx] in "。！？；!?;\n":
            clipped = candidate[: idx + 1].rstrip()
            if clipped:
                return clipped if len(clipped) <= max_chars else (clipped[:budget].rstrip() + ellipsis)

    for idx in range(len(candidate) - 1, min_keep - 1, -1):
        if candidate[idx] in "，、, ":
            clipped = candidate[:idx].rstrip("，、, \t\n")
            if clipped:
                return clipped + ellipsis

    return candidate.rstrip() + ellipsis


def _extract_event_text(event: Any) -> str:
    if event is None:
        return ""
    msg = getattr(event, "message_str", None)
    if isinstance(msg, str) and msg.strip():
        return msg.strip()
    getter = getattr(event, "get_message_str", None)
    if callable(getter):
        try:
            val = getter()
            if isinstance(val, str) and val.strip():
                return val.strip()
        except Exception:
            pass
    return ""


def _humanize_watch_failure_reason(exc_or_reason: Any) -> str:
    if isinstance(exc_or_reason, asyncio.TimeoutError):
        return "加载超时"
    if isinstance(exc_or_reason, CaptchaError):
        return "触发平台验证码拦截"
    if isinstance(exc_or_reason, (LoginWallError, AuthExpiredError)):
        return "需要重新登录授权"
    if isinstance(exc_or_reason, RateLimitError):
        return "平台风控限流"
    if isinstance(exc_or_reason, NotFoundError):
        return "视频已删除或无法访问"
    if isinstance(exc_or_reason, InvalidMediaRefError):
        return "链接解析失败"
    raw = " ".join(str(exc_or_reason or "").split()).strip()
    low = raw.lower()
    if "412" in low or "rate" in low or "风控" in raw or "限流" in raw:
        return "平台风控限流"
    if "timeout" in low or "超时" in raw:
        return "加载超时"
    if "404" in low or "not found" in low or "删除" in raw or "下架" in raw:
        return "视频已删除或无法访问"
    if "广告" in raw or "pure_ad" in low:
        return "内容主要是推广广告"
    return _clip_at_boundary(raw, 60) if raw else "暂时打不开"


def build_reactive_failure_block(failures: list[tuple[MediaRef, str]]) -> str:
    """Build a calm, honest factual note when user-shared videos could not be watched."""
    if not failures:
        return ""
    lines: list[str] = []
    for ref, reason in failures:
        plat_cn = "B站" if ref.platform == "bilibili" else "抖音"
        reason_cn = str(reason or "").strip() or "暂时打不开"
        line = (
            f"对方刚发来了一条{plat_cn}视频（是视频/卡片，不是图片），"
            f"你这次点开没看成（{reason_cn}）。"
        )
        if ref.title_hint:
            line += f"卡片标题显示为《{_clip_at_boundary(ref.title_hint, 60)}》。"
        lines.append(line)
    return "\n".join(lines).strip()


def build_reactive_override_block(
    results: list[WatchResult],
    *,
    max_chars_per_item: int = 2000,
) -> str:
    """Build a calm, de-instructional factual block describing user-shared videos."""
    sections: list[str] = [SHARE_HEADER]

    for idx, item in enumerate(results, start=1):
        digest = item.digest
        media = item.media
        if digest.platform == "bilibili":
            kind_label = "B站图文动态" if digest.media_type == "note" else "B站视频"
        else:
            kind_label = "抖音图文" if digest.media_type == "note" else "抖音视频"
        default_url = _build_canonical_url_from_id(
            digest.platform,
            digest.media_id,
            digest.media_type,
            _resolve_page_num(media) if media is not None else 1,
        )

        canonical_url = digest.share_url or (
            media.canonical_url if media is not None else default_url
        )

        lines: list[str] = [f"\n--- 作品 {idx}（{kind_label}）---"]
        meta_parts: list[str] = []
        if digest.author_name:
            meta_parts.append(f"作者：{digest.author_name}")
        if digest.tname:
            meta_parts.append(f"分区：{digest.tname}")
        if digest.media_type == "video" and digest.duration_s > 0:
            meta_parts.append(f"时长：{digest.duration_s:.1f}秒")
        meta_parts.append(f"解析层：{digest.mode_used}（可信度：{digest.confidence}）")
        if digest.mode_used in ("audio_cover_fallback", "audio_cover_stt_fallback"):
            meta_parts.append("降级说明：原视频超本地下载上限，本次基于纯音轨+封面理解")
        if item.from_cache:
            meta_parts.append("命中缓存")
        lines.append(" | ".join(meta_parts))
        lines.append(f"链接：{canonical_url}")

        if media is not None:
            st = media.stats
            stat_bits: list[str] = []
            if st.play_count > 0:
                stat_bits.append(f"播 {_format_count(st.play_count)}")
            if st.digg_count > 0:
                stat_bits.append(f"赞 {_format_count(st.digg_count)}")
            if st.danmaku_count > 0:
                stat_bits.append(f"弹幕 {_format_count(st.danmaku_count)}")
            if st.coin_count > 0:
                stat_bits.append(f"币 {_format_count(st.coin_count)}")
            if st.comment_count > 0:
                stat_bits.append(f"评 {_format_count(st.comment_count)}")
            if st.collect_count > 0:
                stat_bits.append(f"藏 {_format_count(st.collect_count)}")
            if st.share_count > 0:
                stat_bits.append(f"转 {_format_count(st.share_count)}")
            if stat_bits:
                lines.append("互动数据：" + " / ".join(stat_bits))
            if media.music_title:
                music_str = media.music_title
                if media.music_author:
                    music_str += f" - {media.music_author}"
                lines.append(f"配乐：{music_str}")

        if digest.title_or_desc:
            lines.append(f"标题/文案：{digest.title_or_desc}")
        if digest.summary:
            lines.append(f"内容摘要：{digest.summary}")
        if digest.impression and digest.impression.strip() != digest.summary.strip():
            lines.append(f"观感印象：{digest.impression.strip()}")
        if digest.timeline:
            lines.append("时间线片段：")
            for entry in digest.timeline[:6]:
                at_s = max(0, int(entry.get("at") or 0))
                mm, ss = divmod(at_s, 60)
                txt = str(entry.get("text") or "").strip()
                if txt:
                    lines.append(f"  - [{mm:02d}:{ss:02d}] {txt}")
        if digest.visual_highlights:
            lines.append("画面亮点：")
            for h in digest.visual_highlights[:6]:
                lines.append(f"  - {h}")
        if digest.spoken_points:
            lines.append("口播/字幕要点：")
            for s in digest.spoken_points[:6]:
                lines.append(f"  - {s}")
        if digest.audio_status == "inaudible":
            lines.append("声音情况：本次未能听到音频内容。")
        elif digest.audio_status == "silent":
            lines.append("声音情况：无声画面。")
        elif digest.audio_status == "music_only":
            lines.append("声音情况：纯配乐/背景音乐，无口播。")
        if digest.mood_and_bgm:
            lines.append(f"氛围与BGM：{digest.mood_and_bgm}")
        if digest.notable_comments:
            lines.append("热门评论/弹幕风向：")
            for c in digest.notable_comments[:5]:
                lines.append(f"  - {c}")
        if digest.tags:
            lines.append("标签：" + " ".join(f"#{t.lstrip('#')}" for t in digest.tags[:8]))
        if digest.confidence == "metadata_only":
            lines.append("（本次仅获取到标题/文案/字幕/评论等文字信息，未实际看到画面。）")

        block = "\n".join(lines).strip()
        if len(block) > max_chars_per_item:
            block = _clip_at_boundary(block, max_chars_per_item)
        sections.append(block)

    return "\n".join(sections).strip()


_MEMORY_RECALL_TIMEOUT_S = 1.5
_MEMORY_RECALL_SUPPRESS_THRESHOLD = 0.30
_MEMORY_RECALL_MIN_MSG_CHARS = 4
_MEMORY_RECALL_MAX_CANDIDATES = 5
_DIGEST_REFRESH_DROP_THRESHOLD = 0.25
_DIGEST_REFRESH_MAX_BATCH = 20
_DIGEST_REFRESH_DECISION_TIMEOUT_S = 10.0


def _row_is_worth_companion_memory(row: Mapping[str, Any]) -> bool:
    """Return False ONLY when a stored video row was explicitly marked `worth_companion_memory=False`."""
    if row.get("worth_companion_memory") is False:
        return False
    raw_digest = row.get("digest_json")
    if raw_digest:
        try:
            d_obj = json.loads(str(raw_digest))
            if isinstance(d_obj, Mapping) and d_obj.get("worth_companion_memory") is False:
                return False
        except (json.JSONDecodeError, TypeError, ValueError):
            pass
    return True


def _extract_row_title_and_summary(row: Mapping[str, Any]) -> tuple[str, str]:
    title = " ".join(str(row.get("title") or row.get("desc") or "").split())
    summary = " ".join(str(row.get("summary") or "").split())
    raw_digest = row.get("digest_json")
    if raw_digest and (not summary or not title):
        try:
            d_obj = json.loads(str(raw_digest))
            if isinstance(d_obj, Mapping):
                if not summary:
                    summary = " ".join(str(d_obj.get("summary") or "").split())
                if not title:
                    title = " ".join(str(d_obj.get("title_or_desc") or "").split())
        except (json.JSONDecodeError, TypeError, ValueError):
            pass
    return title, summary


def _format_relative_age(age_seconds: float) -> str:
    mins = max(1, int(round(max(0.0, age_seconds) / 60.0)))
    if mins < 60:
        return f"约{mins}分钟前"
    hours = max(1, int(round(mins / 60.0)))
    return f"约{hours}小时前"


def build_recent_browse_hint(
    rows: list[Mapping[str, Any]],
    *,
    now_ts: float | None = None,
    max_age_hours: int = 72,
    max_items: int = 3,
    max_chars: int = 300,
    exclude_media_keys: set[str] | None = None,
    preserve_order: bool = False,
) -> str:
    """Build a calm, de-instructional factual block (<=300 chars) of self-browsed videos."""
    if not rows or max_items <= 0 or max_chars < 60:
        return ""

    now = time.time() if now_ts is None else float(now_ts)
    cutoff = now - max(1, int(max_age_hours)) * 3600.0
    excluded = exclude_media_keys or set()

    qualifying: list[tuple[float, Mapping[str, Any]]] = []
    seen_keys: set[str] = set()
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        if not _row_is_worth_companion_memory(row):
            continue
        state = str(row.get("state") or "watched").strip().lower()
        if state not in ("watched", "shared"):
            continue
        src = str(row.get("source_channel") or "").strip().lower()
        if not (src.startswith("proactive") or _is_self_browsed_source(src)):
            continue
        mkey = str(row.get("media_key") or "").strip()
        if mkey:
            if mkey in excluded or mkey in seen_keys:
                continue
            seen_keys.add(mkey)
        try:
            updated_at = float(row.get("updated_at") or 0.0)
        except (TypeError, ValueError):
            continue
        if updated_at < cutoff:
            continue
        qualifying.append((updated_at, row))

    if not qualifying:
        return ""

    if not preserve_order:
        qualifying.sort(key=lambda item: item[0], reverse=True)
    header = SELF_HEADER
    lines: list[str] = [header]
    used = len(header)

    for updated_at, row in qualifying[: max(1, int(max_items))]:
        plat = str(row.get("platform") or "douyin").strip().lower()
        plat_cn = "B站" if plat == "bilibili" else "抖音"
        title = " ".join(str(row.get("title") or row.get("desc") or "").split())
        summary = " ".join(str(row.get("summary") or "").split())
        raw_digest = row.get("digest_json")
        if raw_digest and (not summary or not title):
            try:
                d_obj = json.loads(str(raw_digest))
                if isinstance(d_obj, Mapping):
                    if not summary:
                        summary = " ".join(str(d_obj.get("summary") or "").split())
                    if not title:
                        title = " ".join(str(d_obj.get("title_or_desc") or "").split())
            except (json.JSONDecodeError, TypeError, ValueError):
                pass

        age_label = _format_relative_age(now - updated_at)
        label = _clip_at_boundary(title, 24) if title else (_clip_at_boundary(summary, 24) or "视频")
        snippet = _clip_at_boundary(summary, 48) if (summary and summary != title) else ""
        entry = (
            f"- {plat_cn}({age_label})《{label}》：{snippet}"
            if snippet
            else f"- {plat_cn}({age_label})《{label}》"
        )
        needed = 1 + len(entry)
        if used + needed > max_chars:
            remaining = max_chars - used - 1
            if remaining >= 14 and len(lines) == 1:
                lines.append(_clip_at_boundary(entry, remaining))
            elif remaining >= 18:
                lines.append(_clip_at_boundary(entry, remaining))
            break
        lines.append(entry)
        used += needed

    if len(lines) <= 1:
        return ""
    text = "\n".join(lines)
    if len(text) > max_chars:
        text = _clip_at_boundary(text, max_chars)
    return text


class VideoWatchService:
    """Unified Douyin + Bilibili watch pipeline & `@filter.on_llm_request(priority=100000)` hook."""

    def __init__(
        self,
        *,
        context: Any | None,
        http_transport: HttpFastTransport,
        browser_transport: BrowserXhrTransport | None,
        understand_engine: VideoUnderstandingEngine,
        store: WatchStore,
        watch_config: WatchConfig,
        reactive_config: ReactiveConfig,
        thumb_cache_dir: str | Path,
        bili_http_client: BilibiliHttpClient | None = None,
        topic_synthesizer: Any | None = None,
        bridge: Any | None = None,
        media_cache: LocalMediaCache | None = None,
    ) -> None:
        self.context = context
        self.http_transport = http_transport
        self.browser_transport = browser_transport
        self.bili_http_client = bili_http_client
        self.understand_engine = understand_engine
        self.store = store
        self.watch_config = watch_config
        self.reactive_config = reactive_config
        self.topic_synthesizer = topic_synthesizer
        self.bridge = bridge
        self.decision_client: Any | None = None
        self.thumb_cache = ThumbnailLruCache(thumb_cache_dir)
        self.media_cache: LocalMediaCache | None = media_cache
        self.debounce = UrlDebounceCache(ttl_seconds=watch_config.url_debounce_ttl_s)
        self._inflight: dict[str, asyncio.Task[WatchResult]] = {}
        self._recent_session_shares: dict[str, list[dict[str, Any]]] = {}

    def set_topic_synthesizer(self, synthesizer: Any | None) -> None:
        """Attach or replace the optional cross-video topic digest synthesizer."""
        self.topic_synthesizer = synthesizer

    def set_bridge(self, bridge: Any | None) -> None:
        """Attach or replace the optional CompanionBridge for persona taste & slot routing."""
        self.bridge = bridge

    async def record_digest_to_companion(
        self,
        digest: Any,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Write a watched digest back to companion W2/W3 memory, respecting `worth_companion_memory`."""
        if digest is None:
            return {"ok": False, "skipped": True, "reason": "empty_digest"}
        if getattr(digest, "worth_companion_memory", None) is False:
            return {
                "ok": False,
                "skipped": True,
                "reason": "decision_not_worth_companion_memory",
            }
        bridge = getattr(self, "bridge", None)
        fn = getattr(bridge, "record_watch_to_companion", None) if bridge is not None else None
        if not callable(fn):
            return {"ok": False, "skipped": True, "reason": "companion_bridge_unavailable"}
        res = fn(digest, **kwargs)
        if inspect.isawaitable(res):
            res = await res
        return dict(res) if isinstance(res, Mapping) else {"ok": bool(res)}

    async def select_refresh_candidates(
        self,
        *,
        min_age_days: int = 7,
        ttl_seconds: int | None = None,
        platform: str | None = None,
        limit: int = 10,
        pool_limit: int = _DIGEST_REFRESH_MAX_BATCH,
        candidates: Sequence[Mapping[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """Select & prioritize aged low-quality digests for background refresh (`digest_refresh` scene).

        When `self.decision_client` is available for `digest_refresh`, executes a single batched
        `c{i}_worth_refresh` evaluation, drops outdated low-value fluff (`<= 0.25`), and ranks
        remaining candidates by descending refresh value. Falls back cleanly to SQL order on
        unavailability/timeout.
        """
        eff_limit = max(1, int(limit))
        eff_pool = max(eff_limit, min(_DIGEST_REFRESH_MAX_BATCH, max(1, int(pool_limit))))

        pool: list[dict[str, Any]] = []
        if candidates is not None:
            pool = [dict(c) for c in candidates if isinstance(c, Mapping)][:eff_pool]
        else:
            list_fn = getattr(self.store, "list_refresh_candidates", None)
            if not callable(list_fn):
                return []
            eff_ttl = (
                max(0, int(ttl_seconds))
                if ttl_seconds is not None
                else self._digest_refresh_ttl_seconds()
            )
            raw_cands = await list_fn(
                min_age_days=min_age_days,
                ttl_seconds=eff_ttl,
                platform=platform,
                limit=eff_pool,
            )
            pool = [dict(c) for c in (raw_cands or ()) if isinstance(c, Mapping)][:eff_pool]

        if not pool:
            return []

        dc = getattr(self, "decision_client", None)
        if dc is None or not callable(getattr(dc, "ask_batch", None)):
            return pool[:eff_limit]
        avail_fn = getattr(dc, "is_available_for", None)
        if callable(avail_fn):
            try:
                if not avail_fn("digest_refresh"):
                    return pool[:eff_limit]
            except Exception:
                return pool[:eff_limit]

        now_ts = self._now_ts()
        state_items: list[dict[str, Any]] = []
        questions: dict[str, Any] = {}
        for idx, row in enumerate(pool):
            title = " ".join(str(row.get("title") or row.get("desc") or "").split())[:100]
            author = " ".join(str(row.get("author_name") or "").split())[:40]
            created_at = float(row.get("created_at") or 0.0)
            age_days = round(max(0.0, (now_ts - created_at) / 86_400.0), 1) if created_at > 0 else 0.0
            state_items.append(
                {
                    "idx": idx,
                    "platform": str(row.get("platform") or "douyin"),
                    "title": title,
                    "author_name": author,
                    "state": str(row.get("state") or "watched"),
                    "mode_used": str(row.get("mode_used") or ""),
                    "confidence": str(row.get("confidence") or ""),
                    "age_days": age_days,
                }
            )
            questions[f"c{idx}_worth_refresh"] = BooleanQuestionSpec(
                instructions=(
                    f"判断历史低质摘要候选 c{idx}（标题与作者见 candidates[{idx}]）是否具有长期记忆、"
                    "知识、音乐、剧情或情感复看价值，值得消耗额度重新深度刷新摘要。"
                    "真：有意思、值得记住、教程/科普/作品/情感内容；"
                    "假：过时热点、一次性营销水视频、标题党或无实质信息的刷屏短片。"
                )
            )

        batch = await dc.ask_batch(
            scene="digest_refresh",
            state={"candidates": state_items},
            questions=questions,
            timeout_s=_DIGEST_REFRESH_DECISION_TIMEOUT_S,
        )
        if batch is None:
            return pool[:eff_limit]

        scored: list[tuple[float, int, dict[str, Any]]] = []
        for idx, row in enumerate(pool):
            prob = batch.bool_prob(f"c{idx}_worth_refresh")
            if prob is not None and prob <= _DIGEST_REFRESH_DROP_THRESHOLD:
                continue
            item_copy = dict(row)
            eff_score = round(prob if prob is not None else 0.5, 4)
            item_copy["refresh_worth_score"] = eff_score
            scored.append((eff_score, idx, item_copy))

        scored.sort(key=lambda tup: (-tup[0], tup[1]))
        return [item for _score, _idx, item in scored[:eff_limit]]

    async def refresh_low_quality_digests(
        self,
        *,
        min_age_days: int = 7,
        ttl_seconds: int | None = None,
        platform: str | None = None,
        max_refresh: int = 3,
        pool_limit: int = _DIGEST_REFRESH_MAX_BATCH,
        reason: str = "background_refresh",
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Prioritize low-quality historical digests via `digest_refresh` and refresh top candidates."""
        selected = await self.select_refresh_candidates(
            min_age_days=min_age_days,
            ttl_seconds=ttl_seconds,
            platform=platform,
            limit=max_refresh,
            pool_limit=pool_limit,
        )
        summary: dict[str, Any] = {
            "ok": True,
            "dry_run": bool(dry_run),
            "selected_count": len(selected),
            "refreshed_count": 0,
            "skipped_count": 0,
            "failed_count": 0,
            "items": [],
        }
        if dry_run:
            summary["items"] = [
                {
                    "media_key": str(row.get("media_key") or ""),
                    "title": str(row.get("title") or "")[:80],
                    "refresh_worth_score": row.get("refresh_worth_score"),
                    "decision": "dry_run_selected",
                }
                for row in selected
            ]
            return summary

        for row in selected:
            mkey = str(row.get("media_key") or "").strip()
            if not mkey:
                continue
            res = await self.refresh_digest(
                mkey,
                reason=reason,
                min_ttl_seconds=ttl_seconds,
            )
            res_entry = {
                "media_key": mkey,
                "ok": bool(res.get("ok")),
                "skipped": bool(res.get("skipped")),
                "reason": str(res.get("reason") or ""),
                "refresh_worth_score": row.get("refresh_worth_score"),
            }
            summary["items"].append(res_entry)
            if res.get("skipped"):
                summary["skipped_count"] += 1
            elif res.get("ok"):
                summary["refreshed_count"] += 1
            else:
                summary["failed_count"] += 1
        return summary

    async def _resolve_persona_taste_and_provider(
        self,
        *,
        persona_taste_profile: str = "",
        taste_provider_id: str = "",
        umo: str = "",
    ) -> tuple[str, str]:
        """Resolve `(persona_taste_profile, effective_taste_provider_id)` fail-open."""
        eff_profile = str(persona_taste_profile or "").strip()
        bridge = getattr(self, "bridge", None)
        if not eff_profile and bridge is not None:
            build_fn = getattr(bridge, "build_persona_taste_profile_async", None)
            if callable(build_fn):
                try:
                    info = await build_fn(umo=umo)
                    if isinstance(info, Mapping):
                        eff_profile = str(info.get("profile_text") or "").strip()
                except Exception as exc:
                    logger.debug("Fail-open persona taste profile lookup skipped: %s", exc)

        raw_slot = (
            str(taste_provider_id or "").strip()
            or str(getattr(self.watch_config, "taste_provider_id", "") or "").strip()
            or str(getattr(self.reactive_config, "taste_provider_id", "") or "").strip()
        )
        eff_taste_pid = ""
        if raw_slot:
            slot_fn = getattr(bridge, "resolve_slot_provider_id_async", None) if bridge is not None else None
            if callable(slot_fn):
                try:
                    pid, _src = await slot_fn(
                        raw_slot,
                        umo=umo,
                        default_policy="disabled",
                    )
                    eff_taste_pid = str(pid or "").strip()
                except Exception as exc:
                    logger.debug("Fail-open taste_provider_id resolution skipped: %s", exc)
                    eff_taste_pid = ""
            else:
                eff_taste_pid = raw_slot
        return eff_profile, eff_taste_pid

    async def _call_understand_engine(
        self,
        media: VideoMedia,
        *,
        transport: Any = None,
        local_video_path: Path | None = None,
        local_audio_path: Path | None = None,
        local_image_paths: list[Path] | None = None,
        analysis_depth: AnalysisDepth,
        persona_taste_profile: str = "",
        taste_provider_id: str = "",
        umo: str = "",
        fallback_reason: str = "",
    ) -> VideoDigest:
        fn = self.understand_engine.understand
        kwargs: dict[str, Any] = {"analysis_depth": analysis_depth}
        if transport is not None:
            kwargs["transport"] = transport
        if local_video_path is not None:
            kwargs["local_video_path"] = local_video_path
        if local_image_paths is not None:
            kwargs["local_image_paths"] = local_image_paths
        try:
            sig = inspect.signature(fn)
            has_varkw = any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            )
            if local_audio_path is not None and (has_varkw or "local_audio_path" in sig.parameters):
                kwargs["local_audio_path"] = local_audio_path
            if persona_taste_profile and (has_varkw or "persona_taste_profile" in sig.parameters):
                kwargs["persona_taste_profile"] = persona_taste_profile
            if taste_provider_id and (has_varkw or "taste_provider_id" in sig.parameters):
                kwargs["taste_provider_id"] = taste_provider_id
            if umo and (has_varkw or "umo" in sig.parameters):
                kwargs["umo"] = umo
            if fallback_reason and (has_varkw or "fallback_reason" in sig.parameters):
                kwargs["fallback_reason"] = fallback_reason
        except (TypeError, ValueError):
            pass
        return await fn(media, **kwargs)

    def _keep_rejected_enabled(self) -> bool:
        return bool(
            getattr(self.watch_config, "keep_rejected_digests", False)
            or getattr(self.reactive_config, "keep_rejected_digests", False)
        )

    def _embedding_search_enabled(self) -> bool:
        return bool(
            getattr(self.watch_config, "enable_embedding_search", False)
            or getattr(self.reactive_config, "enable_embedding_search", False)
        )

    def _embedding_provider_id(self) -> str:
        return (
            str(getattr(self.reactive_config, "embedding_provider_id", "") or "").strip()
            or str(getattr(self.watch_config, "embedding_provider_id", "") or "").strip()
        )

    def _should_bill_watch(self, source_channel: str, bill_to_watch_limit: bool | None) -> bool:
        """Decide whether a fresh watch consumes the daily `watches` quota (Issue #21)."""
        if bill_to_watch_limit is not None:
            return bool(bill_to_watch_limit)
        exempt_enabled = bool(
            getattr(
                self.reactive_config,
                "exempt_social_watch_from_limit",
                getattr(self.watch_config, "exempt_social_watch_from_limit", True),
            )
        )
        return not (exempt_enabled and is_quota_exempt_source(source_channel))

    def _digest_refresh_ttl_seconds(self) -> int:
        rc_hours = getattr(self.reactive_config, "digest_refresh_ttl_hours", None)
        if rc_hours is not None:
            return max(0, int(rc_hours)) * 3600
        return max(0, int(getattr(self.watch_config, "digest_refresh_ttl_hours", 168))) * 3600

    async def _maybe_store_digest_embedding(
        self,
        media_key: str,
        digest: VideoDigest,
        *,
        platform: str,
    ) -> bool:
        """Fail-open compute & persist a semantic embedding when `enable_embedding_search` is enabled."""
        if not self._embedding_search_enabled():
            return False
        if not getattr(digest, "cacheable", True) or getattr(digest, "is_pure_ad", False):
            return False
        save_fn = getattr(self.store, "save_video_embedding", None)
        if not callable(save_fn):
            return False
        try:
            text = build_digest_embedding_text(digest)
            if not text:
                return False
            vec = await embed_text_fail_open(
                self.context,
                text,
                provider_id=self._embedding_provider_id(),
            )
            if not vec:
                return False
            return bool(await save_fn(media_key, vec, platform=platform))
        except Exception as exc:
            logger.debug("Fail-open digest embedding skipped for %s: %s", media_key, exc)
            return False

    async def _maybe_trigger_topic_digest(self) -> dict[str, Any] | None:
        """Fail-open invoke `topic_synthesizer.maybe_trigger_on_new_watch()` if attached."""
        synth = getattr(self, "topic_synthesizer", None)
        if synth is None:
            return None
        fn = getattr(synth, "maybe_trigger_on_new_watch", None)
        if not callable(fn):
            return None
        try:
            return await fn()
        except Exception as exc:
            logger.debug("Fail-open topic digest trigger skipped: %s", exc)
            return None

    def _now_ts(self) -> float:
        clock_fn = getattr(self.store, "_clock", None)
        return float(clock_fn()) if callable(clock_fn) else time.time()

    def _prune_session_shares(self, scope_key: str, *, now_ts: float) -> list[dict[str, Any]]:
        entries = self._recent_session_shares.get(scope_key)
        if not entries:
            return []
        fresh = [
            e for e in entries
            if (now_ts - float(e.get("ts") or 0.0)) <= SESSION_SHARE_TTL_SECONDS
        ]
        if fresh:
            self._recent_session_shares[scope_key] = fresh[-SESSION_SHARE_MAX_ITEMS:]
        else:
            self._recent_session_shares.pop(scope_key, None)
        return fresh[-SESSION_SHARE_MAX_ITEMS:]

    def _record_session_share_success(
        self,
        scope_key: str,
        res: WatchResult,
        *,
        now_ts: float,
    ) -> None:
        digest = res.digest
        mkey = digest.media_key or make_media_key(digest.platform, digest.media_id)
        default_url = _build_canonical_url_from_id(
            digest.platform,
            digest.media_id,
            digest.media_type,
            _resolve_page_num(res.media) if res.media is not None else 1,
        )
        canonical_url = digest.share_url or (
            res.media.canonical_url if res.media is not None else default_url
        )
        raw_url = res.ref.raw_url if res.ref is not None else ""

        entries = self._prune_session_shares(scope_key, now_ts=now_ts)
        # Newer successful watch supersedes any earlier entry or failed notice for the same video
        filtered = [
            e for e in entries
            if e.get("media_key") != mkey
            and (not raw_url or e.get("raw_url") != raw_url)
            and (not canonical_url or e.get("url") != canonical_url)
        ]
        filtered.append(
            {
                "kind": "ok",
                "media_key": mkey,
                "platform": digest.platform,
                "media_id": digest.media_id,
                "title": digest.title_or_desc,
                "author": digest.author_name,
                "summary": digest.summary,
                "impression": digest.impression,
                "url": canonical_url,
                "raw_url": raw_url,
                "ts": now_ts,
            }
        )
        self._recent_session_shares[scope_key] = filtered[-SESSION_SHARE_MAX_ITEMS:]
        if len(self._recent_session_shares) > SESSION_SHARE_MAX_SCOPES:
            oldest_scope = next(iter(self._recent_session_shares))
            if oldest_scope != scope_key:
                self._recent_session_shares.pop(oldest_scope, None)

    def _record_session_share_failure(
        self,
        scope_key: str,
        ref: MediaRef,
        reason: str,
        *,
        now_ts: float,
    ) -> None:
        mkey = (
            _scoped_media_key_for_ref(ref)
            if ref.media_id or int(getattr(ref, "aid", 0) or 0) > 0
            else ref.canonical_key
        )
        entries = self._prune_session_shares(scope_key, now_ts=now_ts)
        # Never let a failure overwrite an already-succeeded watch for the same video
        if any(e.get("kind") == "ok" and e.get("media_key") == mkey for e in entries):
            return
        filtered = [
            e for e in entries
            if e.get("media_key") != mkey and e.get("raw_url") != ref.raw_url
        ]
        filtered.append(
            {
                "kind": "failed",
                "media_key": mkey,
                "platform": ref.platform,
                "media_id": ref.media_id or "",
                "title": ref.title_hint,
                "url": ref.canonical_url,
                "raw_url": ref.raw_url,
                "reason": reason,
                "ts": now_ts,
            }
        )
        self._recent_session_shares[scope_key] = filtered[-SESSION_SHARE_MAX_ITEMS:]

    def _build_session_share_followup_block(
        self,
        scope_key: str,
        *,
        now_ts: float,
    ) -> str:
        entries = self._prune_session_shares(scope_key, now_ts=now_ts)
        if not entries:
            return ""
        lines: list[str] = [SESSION_SHARE_FOLLOWUP_HEADER]
        for entry in reversed(entries):
            plat_cn = "B站" if entry.get("platform") == "bilibili" else "抖音"
            age_label = _format_relative_age(now_ts - float(entry.get("ts") or now_ts))
            title = _clip_at_boundary(str(entry.get("title") or ""), 48)
            target_id = str(entry.get("media_id") or "")
            url = str(entry.get("url") or "")
            if entry.get("kind") == "ok":
                author = str(entry.get("author") or "").strip()
                snippet = _clip_at_boundary(
                    str(entry.get("impression") or entry.get("summary") or ""),
                    120,
                )
                meta_bits = [f"{plat_cn}({age_label})"]
                if author:
                    meta_bits.append(f"作者：{author}")
                if target_id:
                    meta_bits.append(f"标识：{target_id}")
                head = " | ".join(meta_bits)
                title_part = f"《{title}》" if title else "视频"
                line = f"- {head} {title_part}"
                if snippet:
                    line += f"：{snippet}"
                if url:
                    line += f"（链接：{url}）"
                lines.append(line)
            else:
                reason = str(entry.get("reason") or "暂时打不开")
                title_part = f"《{title}》" if title else ""
                lines.append(
                    f"- {plat_cn}({age_label})对方发来的视频{title_part}当时没看成（{reason}）。"
                )
        return "\n".join(lines).strip() if len(lines) > 1 else ""

    def _active_chat_supports_images(self, event: Any) -> bool:
        ctx = self.context
        if ctx is None or not host_chat_providers_ready(ctx):
            return True
        umo = getattr(event, "unified_msg_origin", None)
        getter = getattr(ctx, "get_using_provider", None)
        if callable(getter):
            try:
                prov = getter(umo=umo)
                if prov is not None:
                    return provider_supports_image(prov)
            except Exception:
                pass
        return True

    def _provider_for_platform(self, platform: str) -> Any:
        if platform == "bilibili":
            return self.bili_http_client
        return self.http_transport

    async def _fetch_media_with_fallback(
        self,
        resolved: MediaRef,
        *,
        include_comments: bool,
        comment_count: int,
    ) -> VideoMedia:
        if resolved.platform == "bilibili":
            if self.bili_http_client is None:
                raise VideoTransportError("Bilibili provider is not initialized")
            try:
                return await self.bili_http_client.fetch_media(
                    resolved,
                    include_comments=include_comments,
                    include_subtitles=self.watch_config.bili_include_subtitles,
                    include_danmaku=self.watch_config.bili_include_danmaku,
                )
            except RateLimitError as exc:
                await self.store.open_circuit(
                    CIRCUIT_BILI_RATE_LIMIT,
                    str(exc),
                    cooldown_seconds=min(1800, self.reactive_config.captcha_cooldown_s),
                )
                raise
            except AuthExpiredError as exc:
                await self.store.open_circuit(
                    CIRCUIT_BILI_AUTH_EXPIRED,
                    str(exc),
                    cooldown_seconds=self.reactive_config.login_wall_cooldown_s,
                )
                raise

        # Douyin HTTP fast-path -> optional browser XHR fallback
        try:
            return await self.http_transport.fetch_media(
                resolved,
                include_comments=include_comments,
                comment_count=comment_count,
            )
        except (NotFoundError, VideoTransportError) as http_err:
            if (
                self.browser_transport is None
                or not self.watch_config.browser_enabled
                or not resolved.media_id
            ):
                raise

            for circuit_key in (CIRCUIT_BROWSER_CAPTCHA, CIRCUIT_BROWSER_LOGIN_WALL):
                is_open, reason, _rem = await self.store.is_circuit_open(circuit_key)
                if is_open:
                    logger.info(
                        "Skipping Douyin browser fallback for %s: circuit %s open (%s)",
                        resolved.media_id,
                        circuit_key,
                        reason,
                    )
                    raise http_err

            try:
                return await self.browser_transport.fetch_media(
                    resolved,
                    include_comments=include_comments,
                    comment_count=comment_count,
                )
            except CaptchaError as cap_err:
                await self.store.open_circuit(
                    CIRCUIT_BROWSER_CAPTCHA,
                    str(cap_err),
                    cooldown_seconds=self.reactive_config.captcha_cooldown_s,
                )
                raise
            except LoginWallError as login_err:
                await self.store.open_circuit(
                    CIRCUIT_BROWSER_LOGIN_WALL,
                    str(login_err),
                    cooldown_seconds=self.reactive_config.login_wall_cooldown_s,
                )
                raise
            except BrowserUnavailableError:
                raise http_err

    async def _cache_media_thumbs(
        self,
        media: VideoMedia,
        *,
        video_path: Path | None,
        note_image_paths: list[Path] | None,
        workdir: Path,
    ) -> list[Path]:
        max_thumbs = self.reactive_config.max_chat_keyframes
        if max_thumbs <= 0:
            return []

        mkey = _scoped_media_key_for_media(media)
        if media.media_type == "note" and note_image_paths:
            return await asyncio.to_thread(
                self.thumb_cache.save_images, mkey, note_image_paths, limit=max_thumbs
            )

        if video_path is not None and video_path.is_file():
            try:
                kf_paths = await extract_hybrid_keyframes(
                    video_path,
                    workdir / "chat_thumbs",
                    target_frames=max_thumbs,
                    max_edge=THUMB_MAX_EDGE,
                    contact_sheet=False,
                    ffmpeg_bin=self.watch_config.ffmpeg_path,
                    ffprobe_bin=self.watch_config.ffprobe_path,
                )
                if kf_paths:
                    return await asyncio.to_thread(
                        self.thumb_cache.save_images, mkey, kf_paths, limit=max_thumbs
                    )
            except Exception as exc:
                logger.debug("Chat keyframe thumbnail extraction skipped for %s: %s", mkey, exc)

        # Lightweight cover image fallback (works for both Douyin & Bilibili)
        if media.cover_url:
            cover_dst = workdir / f"cover_{_safe_thumb_prefix(mkey)}.jpg"
            try:
                if media.platform == "bilibili" and self.bili_http_client is not None:
                    await self.bili_http_client._stream_cdn_file(
                        [media.cover_url], cover_dst, max_bytes=4_000_000
                    )
                    return await asyncio.to_thread(
                        self.thumb_cache.save_images, mkey, [cover_dst], limit=1
                    )
                if hasattr(self.http_transport, "_stream_download_file"):
                    await self.http_transport._stream_download_file(
                        media.cover_url,
                        cover_dst,
                        max_bytes=4_000_000,
                        min_bytes=256,
                    )
                    return await asyncio.to_thread(
                        self.thumb_cache.save_images, mkey, [cover_dst], limit=1
                    )
            except Exception as exc:
                logger.debug("Cover thumbnail download skipped for %s: %s", mkey, exc)

        return []

    async def _understand_fetched_media(
        self,
        media: VideoMedia,
        *,
        eff_depth: AnalysisDepth,
        collect_thumbs: bool,
        persona_taste_profile: str = "",
        taste_provider_id: str = "",
        umo: str = "",
        download_timeout_override: float | None = None,
    ) -> tuple[VideoDigest, list[Path]]:
        """Download media/note assets into a temp workdir, run multimodal understanding, and cache thumbs."""
        mkey = _scoped_media_key_for_media(media)
        provider = self._provider_for_platform(media.platform)
        eff_profile, eff_taste_pid = await self._resolve_persona_taste_and_provider(
            persona_taste_profile=persona_taste_profile,
            taste_provider_id=taste_provider_id,
            umo=umo,
        )
        thumbs: list[Path] = []
        async with async_media_workdir(self.watch_config.temp_dir or None) as workdir:
            local_video_path: Path | None = None
            local_note_paths: list[Path] | None = None

            if media.media_type == "note":
                eff_max_images = (
                    -1
                    if self.watch_config.max_note_images < 0
                    else self.watch_config.max_note_images
                )
                if (
                    media.image_urls
                    and eff_max_images != 0
                    and provider is not None
                    and hasattr(provider, "download_note_images")
                ):
                    try:
                        local_note_paths = await provider.download_note_images(
                            media,
                            workdir / "note_imgs",
                            max_images=eff_max_images,
                        )
                    except Exception as exc:
                        logger.warning("Note image download failed for %s: %s", mkey, exc)
                digest = await self._call_understand_engine(
                    media,
                    transport=provider,
                    local_image_paths=local_note_paths,
                    analysis_depth=eff_depth,
                    persona_taste_profile=eff_profile,
                    taste_provider_id=eff_taste_pid,
                    umo=umo,
                )
            else:
                eff_max_bytes = (
                    -1
                    if self.watch_config.max_download_bytes <= 0
                    else self.watch_config.max_download_bytes
                )
                local_audio_path: Path | None = None
                dl_exc_note = ""
                if self.media_cache is not None:
                    cached_video = self.media_cache.get(mkey)
                    if cached_video is not None:
                        local_video_path = cached_video
                if (
                    local_video_path is None
                    and media.preferred_download_urls(prefer_lowbr=self.watch_config.prefer_lowbr)
                    and provider is not None
                    and hasattr(provider, "download_video")
                ):
                    dl_fn = provider.download_video
                    dl_kwargs: dict[str, Any] = {
                        "max_bytes": eff_max_bytes,
                        "prefer_lowbr": self.watch_config.prefer_lowbr,
                    }
                    if download_timeout_override is not None and download_timeout_override > 0:
                        try:
                            sig = inspect.signature(dl_fn)
                            has_varkw = any(
                                p.kind == inspect.Parameter.VAR_KEYWORD
                                for p in sig.parameters.values()
                            )
                            if has_varkw or "timeout_s" in sig.parameters:
                                dl_kwargs["timeout_s"] = float(download_timeout_override)
                        except (TypeError, ValueError):
                            pass

                    async def _run_video_download(target_dir: Path) -> Path:
                        coro = dl_fn(
                            media,
                            target_dir / f"{_safe_thumb_prefix(mkey)}.mp4",
                            **dl_kwargs,
                        )
                        if download_timeout_override is not None and download_timeout_override > 0:
                            return await asyncio.wait_for(
                                coro, timeout=float(download_timeout_override)
                            )
                        return await coro

                    try:
                        if self.media_cache is not None:
                            local_video_path, _cache_hit = await self.media_cache.get_or_fetch(
                                mkey,
                                _run_video_download,
                                suffix=".mp4",
                                fallback_dir=workdir,
                            )
                        else:
                            local_video_path = await _run_video_download(workdir)
                    except MediaTooLargeError as exc:
                        dl_exc_note = str(exc) or type(exc).__name__
                        audio_dl_fn = getattr(provider, "download_audio_only", None)
                        if callable(audio_dl_fn):
                            audio_kwargs: dict[str, Any] = {"max_bytes": eff_max_bytes}
                            if download_timeout_override is not None and download_timeout_override > 0:
                                try:
                                    asig = inspect.signature(audio_dl_fn)
                                    has_avarkw = any(
                                        p.kind == inspect.Parameter.VAR_KEYWORD
                                        for p in asig.parameters.values()
                                    )
                                    if has_avarkw or "timeout_s" in asig.parameters:
                                        audio_kwargs["timeout_s"] = float(download_timeout_override)
                                except (TypeError, ValueError):
                                    pass
                            try:
                                audio_coro = audio_dl_fn(
                                    media,
                                    workdir / f"{_safe_thumb_prefix(mkey)}_audio.m4a",
                                    **audio_kwargs,
                                )
                                if download_timeout_override is not None and download_timeout_override > 0:
                                    local_audio_path = await asyncio.wait_for(
                                        audio_coro, timeout=float(download_timeout_override)
                                    )
                                else:
                                    local_audio_path = await audio_coro
                                dl_exc_note = (
                                    "完整视频超出本地下载体积上限，已自动切换为纯音轨 + 封面理解模式"
                                )
                                logger.info(
                                    "Video download exceeded cap for %s (%s); switched to DASH audio-only + cover fallback.",
                                    mkey,
                                    exc,
                                )
                            except Exception as audio_exc:
                                logger.warning(
                                    "DASH audio-only fallback failed for %s (%s); falling back to Tier-3.5 subtitles/danmaku/cover.",
                                    mkey,
                                    audio_exc,
                                )
                        else:
                            logger.warning(
                                "Video download exceeded cap for %s (%s); falling back to Tier-3.5 subtitles/danmaku/cover.",
                                mkey,
                                exc,
                            )
                    except asyncio.TimeoutError:
                        dl_exc_note = f"视频下载超时（>{float(download_timeout_override or 0):.0f}s）"
                        logger.warning(
                            "Video download timed out for %s (>%.1fs); falling back to Tier-3.5 subtitles/danmaku/cover.",
                            mkey,
                            float(download_timeout_override or 0),
                        )
                    except Exception as exc:
                        dl_exc_note = str(exc) or type(exc).__name__
                        logger.warning(
                            "Video download failed for %s (%s); falling back to Tier-3.5 subtitles/danmaku/cover.",
                            mkey,
                            exc,
                        )
                if local_video_path is not None:
                    digest = await self._call_understand_engine(
                        media,
                        local_video_path=local_video_path,
                        analysis_depth=eff_depth,
                        persona_taste_profile=eff_profile,
                        taste_provider_id=eff_taste_pid,
                        umo=umo,
                    )
                elif local_audio_path is not None:
                    try:
                        digest = await self._call_understand_engine(
                            media,
                            transport=None,
                            local_video_path=None,
                            local_audio_path=local_audio_path,
                            analysis_depth=eff_depth,
                            persona_taste_profile=eff_profile,
                            taste_provider_id=eff_taste_pid,
                            umo=umo,
                            fallback_reason=dl_exc_note,
                        )
                    except Exception as exc:
                        logger.debug(
                            "Audio-only fallback engine call failed for %s (%s); using metadata_only.",
                            mkey,
                            exc,
                        )
                        digest = build_metadata_only_digest(
                            media,
                            analysis_depth=eff_depth,
                            reason=dl_exc_note,
                        )
                        digest.cacheable = False
                else:
                    fallback_reason = dl_exc_note or (
                        "视频流不可用（已保留文案/字幕/弹幕/热评）"
                        if eff_max_bytes <= 0
                        else "视频流不可用或超出下载体积上限（已保留文案/字幕/弹幕/热评）"
                    )
                    try:
                        digest = await self._call_understand_engine(
                            media,
                            transport=None,
                            local_video_path=None,
                            analysis_depth=eff_depth,
                            persona_taste_profile=eff_profile,
                            taste_provider_id=eff_taste_pid,
                            umo=umo,
                            fallback_reason=fallback_reason,
                        )
                    except Exception as exc:
                        logger.debug(
                            "Tier-3.5 fallback engine call failed for %s (%s); using metadata_only.",
                            mkey,
                            exc,
                        )
                        digest = build_metadata_only_digest(
                            media,
                            analysis_depth=eff_depth,
                            reason=fallback_reason,
                        )
                        digest.cacheable = False

            if collect_thumbs and self.reactive_config.inject_keyframes_to_chat:
                thumbs = await self._cache_media_thumbs(
                    media,
                    video_path=local_video_path,
                    note_image_paths=local_note_paths,
                    workdir=workdir,
                )
        return digest, thumbs

    async def watch_media(
        self,
        media: VideoMedia,
        *,
        depth: AnalysisDepth | None = None,
        force_refresh: bool = False,
        source_channel: str = "proactive",
        collect_thumbs: bool = True,
        persona_taste_profile: str = "",
        taste_provider_id: str = "",
        umo: str = "",
        bill_to_watch_limit: bool | None = None,
        download_timeout_override: float | None = None,
    ) -> WatchResult:
        """Understand an already-fetched Douyin or Bilibili VideoMedia with SQLite caching.

        Issue #21: `bill_to_watch_limit=False` (or `None` + `exempt_social_watch_from_limit` with a
        `comment_context` / `watchlist` source) records the watch WITHOUT consuming the daily
        `watches` quota while still accounting `tokens_est`.
        """
        eff_depth: AnalysisDepth = (
            depth if depth in VALID_ANALYSIS_DEPTHS else self.watch_config.analysis_depth
        )
        ttl_s = self.reactive_config.cache_ttl_seconds
        mkey = _scoped_media_key_for_media(media)

        if not force_refresh and ttl_s > 0:
            cached = await self.store.get_cached_digest(mkey, ttl_seconds=ttl_s)
            if cached is not None:
                if cached.duration_s <= 0 and media.duration_s > 0:
                    cached.duration_s = media.duration_s
                thumbs = (
                    await asyncio.to_thread(
                        self.thumb_cache.get_for_key,
                        mkey,
                        limit=self.reactive_config.max_chat_keyframes,
                    )
                    if collect_thumbs
                    else []
                )
                return WatchResult(
                    digest=cached,
                    media=media,
                    thumb_paths=thumbs,
                    from_cache=True,
                )

        digest, thumbs = await self._understand_fetched_media(
            media,
            eff_depth=eff_depth,
            collect_thumbs=collect_thumbs,
            persona_taste_profile=persona_taste_profile,
            taste_provider_id=taste_provider_id,
            umo=umo,
            download_timeout_override=download_timeout_override,
        )

        if media.platform == "bilibili":
            scoped_id = _format_scoped_media_id(media.media_id, _resolve_page_num(media))
            if scoped_id:
                digest.media_id = scoped_id
        digest.media_key = mkey
        if not digest.share_url:
            digest.share_url = media.canonical_url
        if not digest.tname and media.tname:
            digest.tname = media.tname
        if not digest.up_mid and media.author.uid:
            digest.up_mid = media.author.uid
        if not digest.source_tag and source_channel:
            digest.source_tag = source_channel
        if not getattr(digest, "cover_url", "") and media.cover_url:
            digest.cover_url = media.cover_url

        content_hash = make_content_hash(
            media.author.nickname,
            media.display_title,
            author_id=media.author.uid,
        )
        keep_rejected = self._keep_rejected_enabled()
        reject_reason = (
            "pure_ad"
            if digest.is_pure_ad
            else ("not_cacheable" if not digest.cacheable else "")
        )
        persisted = False
        try:
            persisted = bool(
                await self.store.mark_watched(
                    mkey,
                    digest,
                    platform=media.platform,
                    content_hash=content_hash,
                    source_channel=source_channel,
                    author_id=media.author.uid,
                    keep_rejected=keep_rejected,
                    reject_reason=reject_reason,
                    cover_url=media.cover_url,
                )
            )
        except TypeError:
            if digest.cacheable and not digest.is_pure_ad:
                await self.store.mark_watched(
                    mkey,
                    digest,
                    platform=media.platform,
                    content_hash=content_hash,
                    source_channel=source_channel,
                    author_id=media.author.uid,
                )
                persisted = True

        if persisted:
            await self._maybe_record_reactive_watch_taste(
                mkey,
                digest,
                media=media,
                source_channel=source_channel,
            )
            await self._maybe_store_digest_embedding(
                mkey,
                digest,
                platform=media.platform,
            )
            await self._maybe_trigger_topic_digest()

        if not digest.is_pure_ad:
            watches_inc = 1 if self._should_bill_watch(source_channel, bill_to_watch_limit) else 0
            await self.store.increment_usage(watches=watches_inc, tokens_est=digest.tokens_est)

        return WatchResult(
            digest=digest,
            media=media,
            thumb_paths=thumbs,
            from_cache=False,
        )

    async def _maybe_record_reactive_watch_taste(
        self,
        media_key: str,
        digest: VideoDigest,
        *,
        media: VideoMedia,
        source_channel: str,
    ) -> None:
        """Persist watch taste for scored interactive/reactive watches (fail-open, zero double-write)."""
        norm_source = str(source_channel or "").strip().lower()
        if norm_source not in ("reactive", "llm_tool", "command_watch"):
            return
        if getattr(digest, "is_pure_ad", False) or not getattr(digest, "cacheable", True):
            return
        self_score = getattr(digest, "self_score", None)
        persona_affinity = str(getattr(digest, "persona_affinity", "") or "").strip().lower()
        if self_score is None and not persona_affinity:
            return
        fn = getattr(self.store, "record_watch_taste", None)
        if not callable(fn):
            return

        taste_reason = str(getattr(digest, "taste_reason", "") or "").strip()[:120]
        base_kwargs: dict[str, Any] = {
            "platform": digest.platform or media.platform,
            "tname": getattr(digest, "tname", "") or getattr(media, "tname", "") or "",
            "up_mid": getattr(digest, "up_mid", "") or getattr(media.author, "uid", "") or "",
            "up_name": digest.author_name or getattr(media.author, "nickname", "") or "",
            "title": digest.title_or_desc or getattr(media, "display_title", "") or "",
            "self_score": self_score,
            "source_tag": "reactive",
        }
        try:
            try:
                await fn(
                    media_key,
                    **base_kwargs,
                    taste_reason=taste_reason,
                    persona_affinity=persona_affinity,
                )
            except TypeError:
                try:
                    await fn(
                        media_key,
                        **base_kwargs,
                        taste_reason=taste_reason,
                    )
                except TypeError:
                    await fn(media_key, **base_kwargs)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("reactive record_watch_taste skipped for %s: %s", media_key, exc)

    async def refresh_digest(
        self,
        media_key: str,
        *,
        reason: str = "manual",
        force: bool = False,
        min_ttl_seconds: int | None = None,
        depth: AnalysisDepth | None = None,
    ) -> dict[str, Any]:
        """Re-fetch and re-understand an existing video row cleanly (v1.3.0, Issue #4).

        Strictly fail-open:
        - Enforces `digest_checked_at` TTL cooldown unless `force=True` (0 LLM spend when skipped).
        - If fetching, understanding, or cacheability validation fails, NEVER overwrites or
          corrupts the existing stored digest (`preserved_old=True`).
        """
        cleaned_key = str(media_key or "").strip()
        if not cleaned_key:
            return {
                "ok": False,
                "skipped": False,
                "preserved_old": False,
                "reason": "empty_media_key",
                "media_key": "",
            }

        get_video = getattr(self.store, "get_video", None)
        if not callable(get_video):
            return {
                "ok": False,
                "skipped": False,
                "preserved_old": False,
                "reason": "store_unavailable",
                "media_key": cleaned_key,
            }

        row = await get_video(cleaned_key)
        if not isinstance(row, Mapping):
            return {
                "ok": False,
                "skipped": False,
                "preserved_old": False,
                "reason": "video_not_found",
                "media_key": cleaned_key,
            }

        mkey = str(row.get("media_key") or cleaned_key).strip()
        platform = "bilibili" if str(row.get("platform") or "").strip().lower() == "bilibili" else "douyin"
        media_id = str(row.get("media_id") or "").strip()
        old_version = max(1, int(row.get("digest_version") or 1))
        checked_at_raw = row.get("digest_checked_at")

        eff_ttl_s = (
            max(0, int(min_ttl_seconds))
            if min_ttl_seconds is not None
            else self._digest_refresh_ttl_seconds()
        )
        now_ts = self._now_ts()
        if not force and eff_ttl_s > 0 and checked_at_raw is not None:
            try:
                checked_ts = float(checked_at_raw)
            except (TypeError, ValueError):
                checked_ts = 0.0
            if checked_ts > 0.0 and (now_ts - checked_ts) < eff_ttl_s:
                return {
                    "ok": True,
                    "skipped": True,
                    "preserved_old": True,
                    "reason": "within_ttl",
                    "media_key": mkey,
                    "digest_version": old_version,
                    "digest_checked_at": checked_ts,
                    "remaining_ttl_seconds": max(1, int(round(eff_ttl_s - (now_ts - checked_ts)))),
                }

        media_type = "note" if str(row.get("media_type") or "").strip().lower() == "note" else "video"
        base_media_id, page_from_id = _split_scoped_media_id(media_id)
        _, page_from_key = _split_scoped_media_id(mkey)
        refresh_page = page_from_id if page_from_id > 1 else page_from_key
        share_url = str(row.get("share_url") or "").strip()
        if not share_url and base_media_id:
            share_url = _build_canonical_url_from_id(
                platform, base_media_id, media_type, refresh_page
            )

        ref = MediaRef(
            platform=platform,  # type: ignore[arg-type]
            raw_url=share_url or base_media_id,
            media_id=base_media_id or None,
            media_hint="note" if media_type == "note" else "video",
            source=f"refresh:{reason}",
            page_num=refresh_page,
        )
        eff_depth: AnalysisDepth = (
            depth if depth in VALID_ANALYSIS_DEPTHS else self.watch_config.analysis_depth
        )

        try:
            want_comments = bool(self.reactive_config.fetch_comments)
            media = await self._fetch_media_with_fallback(
                ref,
                include_comments=want_comments,
                comment_count=self.reactive_config.comments_count if want_comments else 0,
            )
            new_digest, _thumbs = await self._understand_fetched_media(
                media,
                eff_depth=eff_depth,
                collect_thumbs=False,
            )
        except Exception as exc:
            logger.warning("refresh_digest failed for %s (old digest preserved): %s", mkey, exc)
            return {
                "ok": False,
                "skipped": False,
                "preserved_old": True,
                "reason": f"refresh_failed:{_humanize_watch_failure_reason(exc)}",
                "error": f"{type(exc).__name__}: {exc}",
                "media_key": mkey,
                "digest_version": old_version,
            }

        if media.platform == "bilibili":
            scoped_id = _format_scoped_media_id(media.media_id, _resolve_page_num(media))
            if scoped_id:
                new_digest.media_id = scoped_id
        new_digest.media_key = mkey
        if not new_digest.share_url:
            new_digest.share_url = media.canonical_url
        if not new_digest.tname and media.tname:
            new_digest.tname = media.tname
        if not new_digest.up_mid and media.author.uid:
            new_digest.up_mid = media.author.uid
        if not new_digest.source_tag:
            new_digest.source_tag = str(row.get("source_channel") or "refresh")
        if not getattr(new_digest, "cover_url", "") and media.cover_url:
            new_digest.cover_url = media.cover_url

        content_hash = make_content_hash(
            media.author.nickname,
            media.display_title,
            author_id=media.author.uid,
        )
        save_refreshed = getattr(self.store, "save_refreshed_digest", None)
        if not callable(save_refreshed):
            return {
                "ok": False,
                "skipped": False,
                "preserved_old": True,
                "reason": "store_refresh_unsupported",
                "media_key": mkey,
                "digest_version": old_version,
            }

        try:
            try:
                saved = await save_refreshed(
                    mkey,
                    new_digest,
                    platform=media.platform,
                    content_hash=content_hash,
                    author_id=media.author.uid,
                    cover_url=media.cover_url,
                )
            except TypeError:
                saved = await save_refreshed(
                    mkey,
                    new_digest,
                    platform=media.platform,
                    content_hash=content_hash,
                    author_id=media.author.uid,
                )
        except Exception as exc:
            logger.warning("save_refreshed_digest failed for %s (old digest preserved): %s", mkey, exc)
            return {
                "ok": False,
                "skipped": False,
                "preserved_old": True,
                "reason": f"save_failed:{type(exc).__name__}",
                "media_key": mkey,
                "digest_version": old_version,
            }

        if not isinstance(saved, Mapping) or not saved.get("updated"):
            return {
                "ok": False,
                "skipped": False,
                "preserved_old": True,
                "reason": str((saved or {}).get("reason") or "not_cacheable"),
                "media_key": mkey,
                "digest_version": int((saved or {}).get("digest_version") or old_version),
            }

        await self._maybe_store_digest_embedding(mkey, new_digest, platform=media.platform)
        if new_digest.tokens_est > 0 and callable(getattr(self.store, "increment_usage", None)):
            try:
                await self.store.increment_usage(watches=0, tokens_est=new_digest.tokens_est)
            except Exception:
                pass

        return {
            "ok": True,
            "skipped": False,
            "preserved_old": False,
            "reason": "refreshed",
            "trigger_reason": str(reason or "manual"),
            "media_key": mkey,
            "old_version": old_version,
            "digest_version": int(saved.get("digest_version") or (old_version + 1)),
            "digest_checked_at": saved.get("digest_checked_at"),
            "importance": saved.get("importance"),
            "digest": new_digest.to_dict(),
        }

    async def _parse_and_resolve_ref(
        self,
        ref_or_text: str | MediaRef,
        *,
        source_channel: str,
    ) -> MediaRef:
        ref: MediaRef
        if isinstance(ref_or_text, MediaRef):
            ref = ref_or_text
        else:
            raw = str(ref_or_text or "").strip()
            if is_valid_bvid(raw):
                ref = MediaRef(
                    platform="bilibili",
                    raw_url=f"https://www.bilibili.com/video/{raw}",
                    media_id=raw,
                    media_hint="video",
                    source=source_channel,
                )
            elif is_valid_avid(raw):
                aid_val = int(raw[2:])
                ref = MediaRef(
                    platform="bilibili",
                    raw_url=f"https://www.bilibili.com/video/av{aid_val}",
                    media_id="",
                    aid=aid_val,
                    media_hint="video",
                    source=source_channel,
                )
            elif is_valid_aweme_id(raw):
                ref = MediaRef(
                    platform="douyin",
                    raw_url=f"https://www.douyin.com/video/{raw}",
                    media_id=raw,
                    media_hint="unknown",
                    source=source_channel,
                )
            else:
                extracted = extract_media_refs_from_text(raw, source=source_channel)
                if extracted:
                    ref = extracted[0]
                elif any(tok in raw.lower() for tok in ("b23.tv", "bilibili.com", "bili2233.cn")):
                    if self.bili_http_client is None:
                        raise InvalidMediaRefError("Bilibili provider is not available")
                    ref = await self.bili_http_client.resolve_ref(raw)
                else:
                    ref = await self.http_transport.resolve_ref(raw)

        if ref.platform == "bilibili":
            if self.bili_http_client is None:
                raise InvalidMediaRefError("Bilibili provider is not available")
            resolved = await self.bili_http_client.resolve_ref(ref)
        else:
            resolved = await self.http_transport.resolve_ref(ref)

        if not resolved.media_id and getattr(resolved, "aid", 0) <= 0:
            raise InvalidMediaRefError(f"Could not resolve media_id from {ref.raw_url!r}")
        return resolved

    async def watch_ref(
        self,
        ref_or_text: str | MediaRef,
        *,
        depth: AnalysisDepth | None = None,
        force_refresh: bool = False,
        include_comments: bool | None = None,
        source_channel: str = "reactive",
        collect_thumbs: bool = True,
        persona_taste_profile: str = "",
        taste_provider_id: str = "",
        umo: str = "",
        bill_to_watch_limit: bool | None = None,
        download_timeout_override: float | None = None,
    ) -> WatchResult:
        """Resolve any Douyin or Bilibili URL / share text / BV / av / aweme_id and watch it."""
        resolved = await self._parse_and_resolve_ref(ref_or_text, source_channel=source_channel)

        mkey = _scoped_media_key_for_ref(resolved)
        ttl_s = self.reactive_config.cache_ttl_seconds
        if not force_refresh and ttl_s > 0 and resolved.media_id:
            cached = await self.store.get_cached_digest(mkey, ttl_seconds=ttl_s)
            if cached is not None:
                thumbs = (
                    await asyncio.to_thread(
                        self.thumb_cache.get_for_key,
                        mkey,
                        limit=self.reactive_config.max_chat_keyframes,
                    )
                    if collect_thumbs
                    else []
                )
                return WatchResult(
                    digest=cached,
                    media=None,
                    thumb_paths=thumbs,
                    from_cache=True,
                    ref=resolved,
                )

        # Deduplicate concurrent in-flight watches for the same page-scoped media_key
        inflight_key = f"{mkey}:{depth or self.watch_config.analysis_depth}:{force_refresh}"
        existing_task = self._inflight.get(inflight_key)
        if existing_task is not None and not existing_task.done():
            return await asyncio.shield(existing_task)

        async def _execute() -> WatchResult:
            want_comments = (
                self.reactive_config.fetch_comments
                if include_comments is None
                else include_comments
            )
            media = await self._fetch_media_with_fallback(
                resolved,
                include_comments=want_comments,
                comment_count=self.reactive_config.comments_count if want_comments else 0,
            )
            result = await self.watch_media(
                media,
                depth=depth,
                force_refresh=force_refresh,
                source_channel=source_channel,
                collect_thumbs=collect_thumbs,
                persona_taste_profile=persona_taste_profile,
                taste_provider_id=taste_provider_id,
                umo=umo,
                bill_to_watch_limit=bill_to_watch_limit,
                download_timeout_override=download_timeout_override,
            )
            result.ref = resolved
            return result

        # Keep `_inflight[inflight_key]` alive until the shielded underlying task actually
        # finishes (Issue #41): outer `wait_for` timeout must NOT evict a still-running task.
        task = asyncio.create_task(_execute())
        self._inflight[inflight_key] = task

        def _cleanup_inflight(
            finished: asyncio.Task[WatchResult],
            *,
            _key: str = inflight_key,
        ) -> None:
            if self._inflight.get(_key) is finished:
                self._inflight.pop(_key, None)
            if not finished.cancelled():
                try:
                    _ = finished.exception()
                except Exception:
                    pass

        task.add_done_callback(_cleanup_inflight)
        return await asyncio.shield(task)

    async def handle_llm_request(self, event: Any, req: Any) -> list[WatchResult]:
        """`@filter.on_llm_request(priority=100000)` hook: watch Douyin & Bilibili refs and inject W1 hint."""
        if not self.reactive_config.enable:
            return []
        if event is None or req is None:
            return []
        is_group = _is_group_event(event)
        if self.reactive_config.ignore_groups and is_group:
            return []

        existing_parts = getattr(req, "extra_user_content_parts", None)
        already_video_injected = False
        already_recent_injected = False
        already_session_share_injected = False
        if isinstance(existing_parts, list):
            for part in existing_parts:
                txt = _part_text_value(part)
                if _VIDEO_INJECT_MARKER in txt or _FAILURE_INJECT_MARKER in txt:
                    already_video_injected = True
                if _RECENT_BROWSE_MARKER in txt:
                    already_recent_injected = True
                if _SESSION_SHARE_MARKER in txt:
                    already_session_share_injected = True

        scope_key = _event_scope_key(event)
        now_ts = self._now_ts()
        results: list[WatchResult] = []
        failures: list[tuple[MediaRef, str]] = []
        seen_resolved_keys: set[str] = set()
        if self.reactive_config.auto_inject_on_link and not already_video_injected:
            refs = extract_media_refs_from_event(event)
            if refs:
                selected_refs: list[MediaRef] = []
                seen_keys: set[str] = set()
                for ref in refs:
                    key = ref.canonical_key
                    if key in seen_keys:
                        continue
                    seen_keys.add(key)
                    selected_refs.append(ref)
                    if len(selected_refs) >= MAX_REFS_PER_TURN:
                        break

                deadline = time.monotonic() + float(self.reactive_config.request_timeout_s)

                for ref in selected_refs:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0.5:
                        logger.warning(
                            "Video reactive watch budget exhausted (%.1fs); skipping %s",
                            self.reactive_config.request_timeout_s,
                            ref.canonical_key,
                        )
                        failures.append((ref, "加载超时"))
                        continue

                    was_recent = self.debounce.check_and_mark(ref.canonical_key, scope=scope_key)
                    try:
                        if was_recent and ref.media_id:
                            mkey = _scoped_media_key_for_ref(ref)
                            cached = await self.store.get_cached_digest(
                                mkey, ttl_seconds=self.reactive_config.cache_ttl_seconds
                            )
                            if cached is not None:
                                resolved_key = cached.media_key or mkey
                                if resolved_key in seen_resolved_keys:
                                    continue
                                seen_resolved_keys.add(resolved_key)
                                thumbs = await asyncio.to_thread(
                                    self.thumb_cache.get_for_key,
                                    mkey,
                                    limit=self.reactive_config.max_chat_keyframes,
                                )
                                results.append(
                                    WatchResult(
                                        digest=cached,
                                        thumb_paths=thumbs,
                                        from_cache=True,
                                        ref=ref,
                                    )
                                )
                                continue
                        watch_res = await asyncio.wait_for(
                            self.watch_ref(
                                ref,
                                source_channel="reactive",
                                collect_thumbs=True,
                                umo="" if scope_key == "default" else scope_key,
                            ),
                            timeout=remaining,
                        )
                        resolved_key = watch_res.digest.media_key or make_media_key(
                            watch_res.digest.platform, watch_res.digest.media_id
                        )
                        if resolved_key in seen_resolved_keys:
                            continue
                        seen_resolved_keys.add(resolved_key)
                        if watch_res.digest.is_pure_ad:
                            failures.append((ref, "内容主要是推广广告"))
                        else:
                            results.append(watch_res)
                    except asyncio.TimeoutError:
                        logger.warning(
                            "Video reactive watch timed out after %.1fs for %s",
                            self.reactive_config.request_timeout_s,
                            ref.raw_url,
                        )
                        failures.append((ref, "加载超时"))
                        continue
                    except Exception as exc:
                        logger.warning(
                            "Video reactive watch failed for %s: %s",
                            ref.raw_url,
                            exc,
                        )
                        failures.append((ref, _humanize_watch_failure_reason(exc)))
                        continue

                # Drop redundant failures for any video (exact page-scoped key) that already succeeded in this turn
                if results and failures:
                    succeeded_keys = {
                        r.digest.media_key or make_media_key(r.digest.platform, r.digest.media_id)
                        for r in results
                        if r.digest.media_id or r.digest.media_key
                    }
                    failures = [
                        (fref, freason)
                        for fref, freason in failures
                        if not (
                            (fref.media_id or int(getattr(fref, "aid", 0) or 0) > 0)
                            and _scoped_media_key_for_ref(fref) in succeeded_keys
                        )
                    ]

                if results:
                    preloaded_images: list[str] | None = None
                    if (
                        self.reactive_config.inject_keyframes_to_chat
                        and self.reactive_config.max_chat_keyframes > 0
                        and self._active_chat_supports_images(event)
                    ):
                        preloaded_images = await asyncio.to_thread(
                            self._encode_thumb_data_uris,
                            results,
                            self.reactive_config.max_chat_keyframes,
                        )
                    self._inject_into_request(
                        event,
                        req,
                        results,
                        preloaded_image_urls=preloaded_images,
                    )
                    for item_res in results:
                        self._record_session_share_success(scope_key, item_res, now_ts=now_ts)
                if failures:
                    self._inject_failure_into_request(req, failures)
                    for fref, freason in failures:
                        self._record_session_share_failure(scope_key, fref, freason, now_ts=now_ts)

        # Turn-2+ session follow-up continuity for recently shared/failed user videos (15m TTL)
        if (
            self.reactive_config.auto_inject_on_link
            and not results
            and not failures
            and not already_video_injected
            and not already_session_share_injected
        ):
            followup_text = self._build_session_share_followup_block(scope_key, now_ts=now_ts)
            if followup_text:
                parts = getattr(req, "extra_user_content_parts", None)
                if not isinstance(parts, list):
                    parts = []
                    try:
                        req.extra_user_content_parts = parts
                    except Exception:
                        parts = None
                if isinstance(parts, list):
                    parts.append(_make_text_part(followup_text))

        # W1: Freshness (<=30m) + Relevance (30m..72h) private-chat self-watch factual memory
        if (
            self.reactive_config.inject_recent_browse_memory
            and not is_group
            and not already_recent_injected
        ):
            await self._inject_recent_browse_memory(
                req,
                event=event,
                exclude_media_keys={r.digest.media_key for r in results},
                has_video_links=bool(results or failures),
            )

        return results

    async def _decide_recent_browse_memory(
        self,
        *,
        user_msg: str,
        candidate_pool: list[Mapping[str, Any]],
        fresh_cutoff: float,
        now_ts: float,
    ) -> tuple[float | None, int | None] | None:
        """Fast hot-path `memory_recall` micro-decision (strictly fast providers, 1.5s hard timeout)."""
        dc = getattr(self, "decision_client", None)
        if dc is None or not callable(getattr(dc, "ask_batch", None)):
            return None
        avail_fn = getattr(dc, "is_available_for", None)
        if not callable(avail_fn):
            return None
        try:
            if not avail_fn("memory_recall", require_fast=True):
                return None
        except TypeError:
            return None
        except Exception:
            return None

        cands = candidate_pool[:_MEMORY_RECALL_MAX_CANDIDATES]
        if not cands:
            return None

        cand_state: list[dict[str, Any]] = []
        idx_options: dict[str, str] = {
            "none": "以上候选视频与用户当前消息均无明显语义关联，无需刻意选片",
        }
        for i, row in enumerate(cands):
            title, summary = _extract_row_title_and_summary(row)
            plat = "B站" if str(row.get("platform") or "").strip().lower() == "bilibili" else "抖音"
            try:
                updated_at = float(row.get("updated_at") or 0.0)
            except (TypeError, ValueError):
                updated_at = 0.0
            age_label = _format_relative_age(now_ts - updated_at) if updated_at > 0 else "近期"
            cand_state.append(
                {
                    "idx": str(i),
                    "platform": plat,
                    "age": age_label,
                    "is_fresh_30m": bool(updated_at >= fresh_cutoff),
                    "title": title[:80],
                    "summary": summary[:140],
                }
            )
            desc_piece = _clip_at_boundary(f"{title}：{summary}" if summary and summary != title else (title or summary or "视频"), 56)
            idx_options[str(i)] = f"选中候选 {i}（{plat}/{age_label}）：{desc_piece}"

        questions: dict[str, Any] = {
            "should_inject_memory": BooleanQuestionSpec(
                instructions=(
                    "判断在用户当前这条私聊消息语境下，顺带保留角色最近刷到的视频记忆是否自然合适。"
                    "真：轻松闲聊、日常分享、或与候选视频主题有自然关联；"
                    "假：用户正在严肃倾诉烦恼/难过/求助、在忙正事或询问具体任务，生硬塞入无关看片记忆会显得突兀。"
                )
            ),
            "best_video_idx": ChoiceQuestionSpec(
                instructions="从候选视频中挑出与用户本轮消息语义最相关的一条（含同义词/话题关联），都不相关选 none。",
                options=idx_options,
            ),
        }

        batch = await dc.ask_batch(
            scene="memory_recall",
            state={
                "user_message": user_msg[:400],
                "candidates": cand_state,
            },
            questions=questions,
            timeout_s=_MEMORY_RECALL_TIMEOUT_S,
            require_fast=True,
        )
        if batch is None:
            return None

        inject_prob = batch.bool_prob("should_inject_memory")
        picked_raw = str(batch.choice("best_video_idx", "none") or "none").strip()
        picked_idx: int | None = None
        if picked_raw.isdigit():
            idx_val = int(picked_raw)
            if 0 <= idx_val < len(cands):
                picked_idx = idx_val
        return inject_prob, picked_idx

    async def _inject_recent_browse_memory(
        self,
        req: Any,
        *,
        event: Any | None = None,
        exclude_media_keys: set[str] | None = None,
        has_video_links: bool = False,
    ) -> bool:
        """Surface fresh (<=30m) or relevance-matched older (30m..72h) self-browsed videos (<=300 chars)."""
        clock_fn = getattr(self.store, "_clock", None)
        now_ts = float(clock_fn()) if callable(clock_fn) else time.time()
        excluded = set(exclude_media_keys or ())
        fresh_window_s = max(60.0, float(self.reactive_config.recent_browse_fresh_minutes) * 60.0)
        fresh_cutoff = now_ts - fresh_window_s
        max_age_cutoff = now_ts - max(1, int(self.reactive_config.recent_browse_memory_hours)) * 3600.0
        max_items = max(1, int(self.reactive_config.recent_browse_memory_limit))

        fresh_rows: list[Mapping[str, Any]] = []
        fresh_keys: set[str] = set(excluded)
        older_recent_rows: list[Mapping[str, Any]] = []

        # 1. Fresh self-watches (<= 30m) + bounded older self-watches (30m..72h) ordered by recency
        list_fn = getattr(self.store, "list_videos", None)
        if callable(list_fn):
            try:
                rows = await list_fn(limit=15, order_by="recent")
            except TypeError:
                try:
                    rows = await list_fn(limit=15)
                except Exception as exc:
                    logger.debug("W1 recent browse lookup skipped: %s", exc)
                    rows = []
            except Exception as exc:
                logger.debug("W1 recent browse lookup skipped: %s", exc)
                rows = []
            for row in rows:
                if not isinstance(row, Mapping):
                    continue
                if not _row_is_worth_companion_memory(row):
                    continue
                state = str(row.get("state") or "").strip().lower()
                if state not in ("watched", "shared"):
                    continue
                src = str(row.get("source_channel") or "").strip().lower()
                if not (src.startswith("proactive") or _is_self_browsed_source(src)):
                    continue
                mkey = str(row.get("media_key") or "").strip()
                if mkey and mkey in fresh_keys:
                    continue
                try:
                    updated_at = float(row.get("updated_at") or 0.0)
                except (TypeError, ValueError):
                    continue
                if updated_at < max_age_cutoff:
                    continue
                if updated_at >= fresh_cutoff:
                    if len(fresh_rows) < max_items:
                        fresh_rows.append(row)
                        if mkey:
                            fresh_keys.add(mkey)
                else:
                    if len(older_recent_rows) < _MEMORY_RECALL_MAX_CANDIDATES:
                        older_recent_rows.append(row)

        # 2. Older self-watches (30m..72h) matched by lexical/embedding relevance
        user_msg = _extract_event_text(event)
        cleaned_msg = " ".join(str(user_msg or "").split()).strip()
        lexical_relevant: list[Mapping[str, Any]] = []
        query_fn = getattr(self.store, "query_relevant_watches", None)
        if user_msg and callable(query_fn):
            try:
                relevant = await query_fn(
                    user_msg,
                    hours=self.reactive_config.recent_browse_memory_hours,
                    min_score=self.reactive_config.recent_browse_min_relevance,
                    limit=max(2, max_items),
                    exclude_media_keys=fresh_keys,
                    self_browsed_only=True,
                    min_age_seconds=fresh_window_s,
                )
            except Exception as exc:
                logger.debug("W1 relevance watch lookup skipped: %s", exc)
                relevant = []
            for item in relevant:
                if isinstance(item, Mapping) and _row_is_worth_companion_memory(item):
                    lexical_relevant.append(item)

        remaining_slots = max(0, max_items - len(fresh_rows))
        fallback_rows: list[Mapping[str, Any]] = list(fresh_rows) + list(
            lexical_relevant[: min(2, remaining_slots)]
        )

        # 3. Optional fast hot-path `memory_recall` decision micro-gate (<=1.5s, fast providers only)
        selected_rows: list[Mapping[str, Any]] = fallback_rows
        if not has_video_links and len(cleaned_msg) >= _MEMORY_RECALL_MIN_MSG_CHARS:
            candidate_pool: list[Mapping[str, Any]] = []
            pool_seen: set[str] = set(excluded)
            for src_list in (fresh_rows, lexical_relevant, older_recent_rows):
                for item in src_list:
                    mkey = str(item.get("media_key") or "").strip()
                    if mkey and mkey in pool_seen:
                        continue
                    if mkey:
                        pool_seen.add(mkey)
                    candidate_pool.append(item)
                    if len(candidate_pool) >= _MEMORY_RECALL_MAX_CANDIDATES:
                        break
                if len(candidate_pool) >= _MEMORY_RECALL_MAX_CANDIDATES:
                    break

            if candidate_pool:
                verdict = await self._decide_recent_browse_memory(
                    user_msg=cleaned_msg,
                    candidate_pool=candidate_pool,
                    fresh_cutoff=fresh_cutoff,
                    now_ts=now_ts,
                )
                if verdict is not None:
                    inject_prob, picked_idx = verdict
                    if inject_prob is not None and inject_prob <= _MEMORY_RECALL_SUPPRESS_THRESHOLD:
                        return False
                    decision_selected: list[Mapping[str, Any]] = []
                    chosen_keys: set[str] = set()
                    if picked_idx is not None:
                        picked_row = candidate_pool[picked_idx]
                        decision_selected.append(picked_row)
                        pk = str(picked_row.get("media_key") or "").strip()
                        if pk:
                            chosen_keys.add(pk)
                    if inject_prob is None or inject_prob >= 0.50:
                        for frow in fresh_rows:
                            if len(decision_selected) >= max_items:
                                break
                            fk = str(frow.get("media_key") or "").strip()
                            if fk and fk in chosen_keys:
                                continue
                            if fk:
                                chosen_keys.add(fk)
                            decision_selected.append(frow)
                    selected_rows = decision_selected

        if not selected_rows:
            return False

        hint = build_recent_browse_hint(
            selected_rows,
            now_ts=now_ts,
            max_age_hours=self.reactive_config.recent_browse_memory_hours,
            max_items=max_items,
            max_chars=self.reactive_config.recent_browse_memory_max_chars,
            exclude_media_keys=excluded,
            preserve_order=True,
        )
        if not hint:
            return False

        parts = getattr(req, "extra_user_content_parts", None)
        if not isinstance(parts, list):
            parts = []
            try:
                req.extra_user_content_parts = parts
            except Exception:
                return False
        parts.append(_make_text_part(hint))
        return True

    def _inject_failure_into_request(
        self,
        req: Any,
        failures: list[tuple[MediaRef, str]],
    ) -> None:
        failure_text = build_reactive_failure_block(failures)
        if not failure_text:
            return
        parts = getattr(req, "extra_user_content_parts", None)
        if not isinstance(parts, list):
            parts = []
            try:
                req.extra_user_content_parts = parts
            except Exception:
                return
        parts.append(_make_text_part(failure_text))

    @staticmethod
    def _encode_thumb_data_uris(results: list[WatchResult], max_imgs: int) -> list[str]:
        """Read and Base64-encode cached JPEG thumbnails (intended for `asyncio.to_thread`)."""
        urls: list[str] = []
        if max_imgs <= 0:
            return urls
        for item in results:
            for thumb_path in item.thumb_paths:
                if len(urls) >= max_imgs:
                    return urls
                try:
                    raw_bytes = thumb_path.read_bytes()
                    if not raw_bytes:
                        continue
                    b64 = base64.b64encode(raw_bytes).decode("ascii")
                    urls.append(f"data:image/jpeg;base64,{b64}")
                except OSError:
                    continue
        return urls

    def _inject_into_request(
        self,
        event: Any,
        req: Any,
        results: list[WatchResult],
        *,
        preloaded_image_urls: list[str] | None = None,
    ) -> None:
        parts = getattr(req, "extra_user_content_parts", None)
        if not isinstance(parts, list):
            parts = []
            try:
                req.extra_user_content_parts = parts
            except Exception:
                return

        override_text = build_reactive_override_block(results)
        parts.append(_make_text_part(override_text))
        if not str(getattr(req, "prompt", "") or "").strip():
            try:
                req.prompt = "[用户分享了视频卡片]"
            except Exception:
                pass

        if (
            self.reactive_config.inject_keyframes_to_chat
            and self.reactive_config.max_chat_keyframes > 0
            and self._active_chat_supports_images(event)
        ):
            data_urls = (
                preloaded_image_urls
                if preloaded_image_urls is not None
                else self._encode_thumb_data_uris(results, self.reactive_config.max_chat_keyframes)
            )
            for data_url in data_urls[: self.reactive_config.max_chat_keyframes]:
                parts.append(_make_image_url_part(data_url))


# Backward-compatible alias
DouyinWatchService = VideoWatchService
