"""Async SQLite (WAL) persistence for unified Douyin + Bilibili watch store & legacy migration."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import re
import shutil
import sqlite3
import struct
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

import aiosqlite
from astrbot.api import logger

from .models import (
    VALID_PLATFORMS,
    VALID_VIDEO_STATES,
    VALID_WATCHLIST_STATES,
    VideoDigest,
    WatchConfig,
    WatchlistItem,
    is_unlimited_cap,
    make_media_key,
    normalize_persona_affinity,
)
from .usage_tracker import (
    SCENE_CATALOG,
    get_scene_call_kind,
    get_scene_label,
    sanitize_usage_meta,
    split_model_identity,
)
from .web.cover_helper import normalize_cover_url

RETRY_BACKOFF_SECONDS: tuple[int, ...] = (3_600, 21_600, 86_400)  # 1h, 6h, 24h
MAX_RETRY_ATTEMPTS: int = 3
DEFAULT_WATCHLIST_TTL_SECONDS: int = 3 * 86_400  # 3 days
MAX_PENDING_WATCHLIST_ITEMS: int = 20

SELF_BROWSED_SOURCE_PREFIXES: tuple[str, ...] = (
    "rcmd",
    "popular",
    "zone",
    "search",
    "feed",
    "hot_search",
    "proactive",
)
EXEMPT_SKIP_SOURCES: frozenset[str] = frozenset(
    (
        "watchlist",
        "reactive",
        "frequent_up",
        "manual",
        "web_sandbox",
        "bili_fav",
        "comment_context",
        "comment_context:owner",
        "comment_context:public",
    )
)
# Owner-recommended taste signal sources (Issue #21). Public comment @ never biases picks.
OWNER_RECOMMENDED_SOURCES: tuple[str, ...] = (
    "watchlist",
    "comment_context",
    "comment_context:owner",
)
# 24h dedup window for social `comment_context*` taste rows (Issue #21).
COMMENT_CONTEXT_TASTE_DEDUP_S: float = 86_400.0
_OWNER_KEYWORD_LIMIT = 30
_OWNER_KEYWORD_SPLIT_RE = re.compile(r"[\s,，。.!！?？:：;；、|/\\()（）\[\]【】《》<>\"'“”‘’#@~\-_+=*&^%$]+")
_OWNER_KEYWORD_STOPWORDS = frozenset(
    {
        "视频",
        "合集",
        "一个",
        "这个",
        "那个",
        "我们",
        "你们",
        "他们",
        "什么",
        "怎么",
        "就是",
        "真的",
        "最新",
        "第一",
        "分享",
        "今天",
        "the",
        "and",
        "for",
        "with",
    }
)

_NORM_SPACE_RE = re.compile(r"\s+")
_ASCII_WORD_RE = re.compile(r"[a-z0-9_]{2,}")
_CJK_SPLIT_RE = re.compile(r"[\u4e00-\u9fff]+")
_CJK_STOP_CHARS = frozenset(
    "的了呢吗啊吧呀哦哈嗯你我他她它在是有和也都就很把被给让去来到着过么这那"
)
_CJK_STOP_BIGRAMS = frozenset(
    {
        "什么",
        "怎么",
        "这个",
        "那个",
        "一下",
        "可以",
        "不是",
        "没有",
        "今天",
        "明天",
        "昨天",
        "现在",
        "知道",
        "觉得",
        "真的",
        "还是",
        "就是",
        "我们",
        "你们",
        "他们",
        "已经",
        "刚才",
        "最近",
        "视频",
        "一下",
        "喜欢",
        "看看",
        "感觉",
    }
)
_BVID_EXTRACT_RE = re.compile(r"\b(BV[0-9A-Za-z]{10})\b")
_BVID_FLEX_RE = re.compile(
    r"(?<![0-9A-Za-z])(BV[0-9A-Za-z]{10})(?![0-9A-Za-z])",
    re.IGNORECASE,
)
_BILI_PAGE_SUFFIX_RE = re.compile(r":p\d+$", re.IGNORECASE)
_AWEME_EXTRACT_RE = re.compile(r"\b(\d{15,22})\b")
BILI_COMMENT_AT_PENDING_PREF_KEY: str = "bili_comment_at_pending_reconcile_v1"
DEFAULT_BILI_COMMENT_AT_PENDING_TTL_S: float = 172_800.0


def normalize_bili_base_bvid(raw: str) -> str:
    """Strip `bilibili:` prefix and `:pN` page suffix, extracting canonical `BV...` when present."""
    text = str(raw or "").strip()
    if not text:
        return ""
    match = _BVID_FLEX_RE.search(text)
    if match:
        token = match.group(1)
        return "BV" + token[2:]
    cleaned = text
    if cleaned.lower().startswith("bilibili:"):
        cleaned = cleaned.split(":", 1)[1].strip()
    cleaned = _BILI_PAGE_SUFFIX_RE.sub("", cleaned).strip()
    return cleaned


def _escape_like_pattern(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS videos (
    media_key TEXT PRIMARY KEY,
    platform TEXT NOT NULL DEFAULT 'douyin',
    media_id TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('discovered','watched','shared','skipped','failed')),
    media_type TEXT NOT NULL DEFAULT 'video',
    source_channel TEXT NOT NULL DEFAULT '',
    content_hash TEXT NOT NULL DEFAULT '',
    author_id TEXT NOT NULL DEFAULT '',
    author_name TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    desc TEXT NOT NULL DEFAULT '',
    share_url TEXT NOT NULL DEFAULT '',
    mode_used TEXT NOT NULL DEFAULT '',
    digest_json TEXT,
    last_error TEXT NOT NULL DEFAULT '',
    attempts INTEGER NOT NULL DEFAULT 0,
    next_retry_at REAL,
    shared_at REAL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_videos_platform_updated
    ON videos (platform, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_videos_state_retry
    ON videos (state, next_retry_at);
CREATE INDEX IF NOT EXISTS idx_videos_content_hash
    ON videos (content_hash);
CREATE INDEX IF NOT EXISTS idx_videos_updated_at
    ON videos (updated_at DESC);

CREATE TABLE IF NOT EXISTS daily_usage (
    date TEXT PRIMARY KEY,
    watches INTEGER NOT NULL DEFAULT 0,
    shares INTEGER NOT NULL DEFAULT 0,
    tokens_est INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS circuit_breaker (
    key TEXT PRIMARY KEY,
    reason TEXT NOT NULL DEFAULT '',
    opened_at REAL NOT NULL,
    cooldown_until REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS watchlist (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    platform TEXT NOT NULL DEFAULT 'bilibili',
    media_key TEXT NOT NULL DEFAULT '',
    target_ref TEXT NOT NULL,
    title_hint TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    recommender TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending','done','skipped','expired')),
    reason TEXT NOT NULL DEFAULT '',
    claimed_until REAL,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_watchlist_state_created
    ON watchlist (state, created_at ASC);
CREATE INDEX IF NOT EXISTS idx_watchlist_expires
    ON watchlist (state, expires_at);

CREATE TABLE IF NOT EXISTS watch_taste (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    media_key TEXT NOT NULL,
    platform TEXT NOT NULL DEFAULT 'bilibili',
    tname TEXT NOT NULL DEFAULT '',
    up_mid TEXT NOT NULL DEFAULT '',
    up_name TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    self_score REAL,
    source_tag TEXT NOT NULL DEFAULT '',
    taste_reason TEXT NOT NULL DEFAULT '',
    persona_affinity TEXT NOT NULL DEFAULT '',
    watched_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_watch_taste_watched_at
    ON watch_taste (watched_at DESC);
CREATE INDEX IF NOT EXISTS idx_watch_taste_up_mid
    ON watch_taste (up_mid, watched_at DESC);
CREATE INDEX IF NOT EXISTS idx_watch_taste_media_key
    ON watch_taste (media_key);

CREATE TABLE IF NOT EXISTS replied_comments (
    rpid INTEGER PRIMARY KEY,
    feed_kind TEXT NOT NULL DEFAULT 'at',
    oid INTEGER NOT NULL DEFAULT 0,
    bvid TEXT NOT NULL DEFAULT '',
    sender_mid TEXT NOT NULL DEFAULT '',
    sender_name TEXT NOT NULL DEFAULT '',
    incoming_text TEXT NOT NULL DEFAULT '',
    reply_text TEXT NOT NULL DEFAULT '',
    decision TEXT NOT NULL DEFAULT 'reply',
    reason TEXT NOT NULL DEFAULT '',
    companion_umo TEXT NOT NULL DEFAULT '',
    bound_user_label TEXT NOT NULL DEFAULT '',
    provider_used TEXT NOT NULL DEFAULT '',
    reply_type INTEGER NOT NULL DEFAULT 1,
    root_rpid INTEGER NOT NULL DEFAULT 0,
    posted_rpid INTEGER NOT NULL DEFAULT 0,
    visibility_status TEXT NOT NULL DEFAULT '',
    remote_state INTEGER,
    visibility_checked_at REAL NOT NULL DEFAULT 0.0,
    visibility_detail TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_replied_comments_created_at
    ON replied_comments (created_at DESC);
CREATE INDEX IF NOT EXISTS idx_replied_comments_decision_created
    ON replied_comments (decision, created_at DESC);

CREATE TABLE IF NOT EXISTS videos_archive (
    media_key TEXT PRIMARY KEY,
    platform TEXT NOT NULL DEFAULT 'douyin',
    media_id TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('discovered','watched','shared','skipped','failed')),
    media_type TEXT NOT NULL DEFAULT 'video',
    source_channel TEXT NOT NULL DEFAULT '',
    content_hash TEXT NOT NULL DEFAULT '',
    author_id TEXT NOT NULL DEFAULT '',
    author_name TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    desc TEXT NOT NULL DEFAULT '',
    share_url TEXT NOT NULL DEFAULT '',
    mode_used TEXT NOT NULL DEFAULT '',
    digest_json TEXT,
    last_error TEXT NOT NULL DEFAULT '',
    attempts INTEGER NOT NULL DEFAULT 0,
    next_retry_at REAL,
    shared_at REAL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    digest_checked_at REAL,
    digest_version INTEGER NOT NULL DEFAULT 1,
    importance REAL NOT NULL DEFAULT 0.0,
    pinned INTEGER NOT NULL DEFAULT 0,
    share_count INTEGER NOT NULL DEFAULT 0,
    last_accessed_at REAL,
    digest_embedding BLOB,
    archived_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_videos_archive_archived_at
    ON videos_archive (archived_at DESC);

CREATE TABLE IF NOT EXISTS topic_digest (
    topic TEXT PRIMARY KEY,
    media_keys_json TEXT NOT NULL DEFAULT '[]',
    summary TEXT NOT NULL DEFAULT '',
    bullets TEXT NOT NULL DEFAULT '[]',
    source_count INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_topic_digest_updated_at
    ON topic_digest (updated_at DESC);

CREATE TABLE IF NOT EXISTS gate_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    media_key TEXT NOT NULL,
    gate TEXT NOT NULL,
    decision TEXT NOT NULL,
    reason TEXT NOT NULL,
    inputs_json TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_gate_audit_created
    ON gate_audit (created_at DESC);
CREATE INDEX IF NOT EXISTS idx_gate_audit_media_key
    ON gate_audit (media_key, created_at DESC);

CREATE TABLE IF NOT EXISTS ui_preferences (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT '',
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS comment_verifications (
    rpid INTEGER PRIMARY KEY,
    oid INTEGER NOT NULL DEFAULT 0,
    reply_type INTEGER NOT NULL DEFAULT 1,
    bvid TEXT NOT NULL DEFAULT '',
    owner_mid TEXT NOT NULL DEFAULT '',
    at_verified INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending',
    checkpoint1_status TEXT NOT NULL DEFAULT '',
    checkpoint2_status TEXT NOT NULL DEFAULT '',
    anon_found INTEGER NOT NULL DEFAULT 0,
    auth_found INTEGER NOT NULL DEFAULT 0,
    note TEXT NOT NULL DEFAULT '',
    media_key TEXT NOT NULL DEFAULT '',
    sole_share INTEGER NOT NULL DEFAULT 0,
    share_date TEXT NOT NULL DEFAULT '',
    rolled_back INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_comment_verifications_created
    ON comment_verifications (created_at DESC);
CREATE INDEX IF NOT EXISTS idx_comment_verifications_bvid
    ON comment_verifications (bvid, created_at DESC);

CREATE TABLE IF NOT EXISTS douyin_replied_comments (
    cid TEXT PRIMARY KEY,
    notice_id TEXT NOT NULL DEFAULT '',
    feed_kind TEXT NOT NULL DEFAULT 'at',
    aweme_id TEXT NOT NULL DEFAULT '',
    root_cid TEXT NOT NULL DEFAULT '',
    sender_uid TEXT NOT NULL DEFAULT '',
    sender_sec_uid TEXT NOT NULL DEFAULT '',
    sender_name TEXT NOT NULL DEFAULT '',
    incoming_text TEXT NOT NULL DEFAULT '',
    reply_text TEXT NOT NULL DEFAULT '',
    decision TEXT NOT NULL DEFAULT 'reply',
    reason TEXT NOT NULL DEFAULT '',
    companion_umo TEXT NOT NULL DEFAULT '',
    bound_user_label TEXT NOT NULL DEFAULT '',
    provider_used TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_douyin_replied_comments_created_at
    ON douyin_replied_comments (created_at DESC);
CREATE INDEX IF NOT EXISTS idx_douyin_replied_comments_decision_created
    ON douyin_replied_comments (decision, created_at DESC);

CREATE TABLE IF NOT EXISTS token_usage_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at REAL NOT NULL,
    day_local TEXT NOT NULL,
    hour_local TEXT NOT NULL,
    scene TEXT NOT NULL,
    call_kind TEXT NOT NULL DEFAULT 'llm',
    provider_name TEXT NOT NULL DEFAULT '',
    model_name TEXT NOT NULL DEFAULT '',
    model_key TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'ok',
    error_type TEXT NOT NULL DEFAULT '',
    usage_source TEXT NOT NULL DEFAULT 'unconfirmed',
    input_tokens INTEGER NOT NULL DEFAULT 0,
    cached_input_tokens INTEGER NOT NULL DEFAULT 0,
    cache_write_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    reasoning_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    cache_reported INTEGER NOT NULL DEFAULT 0,
    latency_ms INTEGER NOT NULL DEFAULT 0,
    platform TEXT NOT NULL DEFAULT '',
    media_key TEXT NOT NULL DEFAULT '',
    meta_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_token_usage_events_created
    ON token_usage_events (created_at DESC);
CREATE INDEX IF NOT EXISTS idx_token_usage_events_day_scene
    ON token_usage_events (day_local, scene);
CREATE INDEX IF NOT EXISTS idx_token_usage_events_day_model
    ON token_usage_events (day_local, model_key);
CREATE INDEX IF NOT EXISTS idx_token_usage_events_hour
    ON token_usage_events (hour_local);
CREATE INDEX IF NOT EXISTS idx_token_usage_events_scene_created
    ON token_usage_events (scene, created_at DESC);

CREATE TABLE IF NOT EXISTS token_usage_daily_rollups (
    day_local TEXT NOT NULL,
    scene TEXT NOT NULL,
    call_kind TEXT NOT NULL DEFAULT 'llm',
    model_key TEXT NOT NULL DEFAULT '',
    provider_name TEXT NOT NULL DEFAULT '',
    model_name TEXT NOT NULL DEFAULT '',
    input_tokens INTEGER NOT NULL DEFAULT 0,
    cached_input_tokens INTEGER NOT NULL DEFAULT 0,
    cache_write_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    reasoning_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    cache_input_tokens INTEGER NOT NULL DEFAULT 0,
    cache_reported_calls INTEGER NOT NULL DEFAULT 0,
    total_calls INTEGER NOT NULL DEFAULT 0,
    ok_calls INTEGER NOT NULL DEFAULT 0,
    error_calls INTEGER NOT NULL DEFAULT 0,
    reported_calls INTEGER NOT NULL DEFAULT 0,
    unconfirmed_calls INTEGER NOT NULL DEFAULT 0,
    non_token_calls INTEGER NOT NULL DEFAULT 0,
    latency_ms_sum INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL,
    PRIMARY KEY (day_local, scene, call_kind, model_key, provider_name, model_name)
);
CREATE INDEX IF NOT EXISTS idx_token_usage_rollups_day
    ON token_usage_daily_rollups (day_local DESC);

CREATE TABLE IF NOT EXISTS bili_write_budget (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel TEXT NOT NULL,
    day_local TEXT NOT NULL,
    created_at REAL NOT NULL,
    refunded INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_bili_write_budget_created
    ON bili_write_budget (refunded, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_bili_write_budget_day
    ON bili_write_budget (refunded, day_local);
"""

_POST_MIGRATION_INDEX_SQL = """
CREATE INDEX IF NOT EXISTS idx_videos_rank
    ON videos (pinned DESC, importance DESC, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_videos_platform_hash
    ON videos (platform, content_hash);
CREATE INDEX IF NOT EXISTS idx_videos_digest_checked
    ON videos (state, digest_checked_at);
CREATE INDEX IF NOT EXISTS idx_comment_verifications_bvid
    ON comment_verifications (bvid, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_token_usage_events_created
    ON token_usage_events (created_at DESC);
CREATE INDEX IF NOT EXISTS idx_token_usage_events_day_scene
    ON token_usage_events (day_local, scene);
CREATE INDEX IF NOT EXISTS idx_token_usage_events_day_model
    ON token_usage_events (day_local, model_key);
CREATE INDEX IF NOT EXISTS idx_token_usage_events_hour
    ON token_usage_events (hour_local);
CREATE INDEX IF NOT EXISTS idx_token_usage_events_scene_created
    ON token_usage_events (scene, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_token_usage_rollups_day
    ON token_usage_daily_rollups (day_local DESC);
CREATE INDEX IF NOT EXISTS idx_bili_write_budget_created
    ON bili_write_budget (refunded, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_bili_write_budget_day
    ON bili_write_budget (refunded, day_local);
"""

_VIDEOS_MIGRATION_COLUMNS: tuple[tuple[str, str], ...] = (
    ("digest_checked_at", "REAL"),
    ("digest_version", "INTEGER NOT NULL DEFAULT 1"),
    ("importance", "REAL NOT NULL DEFAULT 0.0"),
    ("pinned", "INTEGER NOT NULL DEFAULT 0"),
    ("share_count", "INTEGER NOT NULL DEFAULT 0"),
    ("last_accessed_at", "REAL"),
    ("digest_embedding", "BLOB"),
    ("cover_url", "TEXT NOT NULL DEFAULT ''"),
)

_WATCHLIST_MIGRATION_COLUMNS: tuple[tuple[str, str], ...] = (
    ("nudge_sent", "INTEGER NOT NULL DEFAULT 0"),
    ("nudge_sent_at", "REAL"),
    ("claimed_until", "REAL"),
)

_WATCH_TASTE_MIGRATION_COLUMNS: tuple[tuple[str, str], ...] = (
    ("taste_reason", "TEXT NOT NULL DEFAULT ''"),
    ("persona_affinity", "TEXT NOT NULL DEFAULT ''"),
)

_REPLIED_COMMENTS_MIGRATION_COLUMNS: tuple[tuple[str, str], ...] = (
    ("companion_umo", "TEXT NOT NULL DEFAULT ''"),
    ("bound_user_label", "TEXT NOT NULL DEFAULT ''"),
    ("provider_used", "TEXT NOT NULL DEFAULT ''"),
    ("reply_type", "INTEGER NOT NULL DEFAULT 1"),
    ("root_rpid", "INTEGER NOT NULL DEFAULT 0"),
    ("posted_rpid", "INTEGER NOT NULL DEFAULT 0"),
    ("visibility_status", "TEXT NOT NULL DEFAULT ''"),
    ("remote_state", "INTEGER"),
    ("visibility_checked_at", "REAL NOT NULL DEFAULT 0.0"),
    ("visibility_detail", "TEXT NOT NULL DEFAULT ''"),
)

_COMMENT_VERIFICATIONS_MIGRATION_COLUMNS: tuple[tuple[str, str], ...] = (
    ("media_key", "TEXT NOT NULL DEFAULT ''"),
    ("sole_share", "INTEGER NOT NULL DEFAULT 0"),
    ("share_date", "TEXT NOT NULL DEFAULT ''"),
    ("rolled_back", "INTEGER NOT NULL DEFAULT 0"),
)

CONTENT_HASH_COLLISION_SQL = """
SELECT
    platform,
    content_hash,
    COUNT(*) AS cnt,
    GROUP_CONCAT(media_key, '|') AS media_keys,
    GROUP_CONCAT(author_name, '|') AS authors,
    GROUP_CONCAT(desc, ' || ') AS descs
FROM videos
WHERE content_hash != ''
GROUP BY platform, content_hash
HAVING COUNT(*) > 1
ORDER BY cnt DESC, platform ASC, content_hash ASC
LIMIT ?
"""


@dataclass(slots=True)
class BudgetStatus:
    """Result of checking daily soft/hard usage caps."""

    allowed: bool
    soft_exceeded: bool
    hard_exceeded: bool
    reason: str = ""
    usage: dict[str, int] = field(default_factory=dict)


def make_content_hash(author: str, desc: str, *, author_id: str = "") -> str:
    """Compute a stable Layer-2 dedup hash from author/author_id and non-empty normalized description.

    Returns ``""`` whenever ``desc`` is empty so distinct videos with empty descriptions are
    never falsely merged across different ``media_key`` values (Issue #1).
    """
    norm_desc = _NORM_SPACE_RE.sub(" ", (desc or "").strip().lower())
    if not norm_desc:
        return ""
    norm_aid = _NORM_SPACE_RE.sub(" ", (author_id or "").strip().lower())
    if norm_aid:
        payload = f"id:{norm_aid}\x1f{norm_desc}".encode("utf-8")
    else:
        norm_author = _NORM_SPACE_RE.sub(" ", (author or "").strip().lower())
        payload = f"{norm_author}\x1f{norm_desc}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:24]


def compute_video_importance(
    *,
    self_score: float | None = None,
    share_count: int = 0,
    pinned: bool = False,
    state: str = "watched",
    soft_demoted: bool = False,
) -> float:
    """Compute a deterministic video importance score used for ranked recall & archival aging (Issue #8)."""
    base = 0.5
    if self_score is not None and not isinstance(self_score, bool):
        try:
            num = float(self_score)
            if math.isfinite(num):
                base = max(1.0, min(10.0, num)) / 10.0
        except (TypeError, ValueError):
            base = 0.5
    eff_shares = max(0, int(share_count or 0))
    if state == "shared" and eff_shares == 0:
        eff_shares = 1
    share_boost = min(0.6, eff_shares * 0.15)
    pin_boost = 0.25 if pinned else 0.0
    score = base + share_boost + pin_boost
    if soft_demoted:
        score *= 0.6
    return round(max(0.0, score), 4)


def pack_embedding(vec: Sequence[float] | None) -> bytes:
    """Pack a float vector into compact little-endian float32 bytes (zero external deps)."""
    if not vec:
        return b""
    cleaned: list[float] = []
    for item in vec:
        if isinstance(item, bool):
            return b""
        try:
            val = float(item)
        except (TypeError, ValueError):
            return b""
        if not math.isfinite(val):
            return b""
        cleaned.append(val)
    if not cleaned:
        return b""
    return struct.pack(f"<{len(cleaned)}f", *cleaned)


def unpack_embedding(blob: bytes | bytearray | memoryview | None) -> list[float]:
    """Unpack little-endian float32 embedding bytes back into a Python float list."""
    if not blob:
        return []
    raw = bytes(blob)
    if len(raw) < 4 or (len(raw) % 4) != 0:
        return []
    count = len(raw) // 4
    try:
        return list(struct.unpack(f"<{count}f", raw))
    except struct.error:
        return []


def cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    """Compute cosine similarity in ``[-1.0, 1.0]`` safely without numpy."""
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = 0.0
    norm_a = 0.0
    norm_b = 0.0
    for x, y in zip(a, b):
        fx = float(x)
        fy = float(y)
        if not (math.isfinite(fx) and math.isfinite(fy)):
            return 0.0
        dot += fx * fy
        norm_a += fx * fx
        norm_b += fy * fy
    if norm_a <= 0.0 or norm_b <= 0.0:
        return 0.0
    return max(-1.0, min(1.0, dot / math.sqrt(norm_a * norm_b)))


def _build_fts_search_tokens(text: str) -> str:
    """Build space-separated ASCII + CJK 2-gram/3-gram (+1-char) tokens for SQLite FTS5 unicode61."""
    raw = str(text or "").strip().lower()
    if not raw:
        return ""
    tokens: list[str] = []
    seen: set[str] = set()

    def _add(tok: str) -> None:
        if tok and tok not in seen:
            seen.add(tok)
            tokens.append(tok)

    for word in _ASCII_WORD_RE.findall(raw):
        _add(word)
    for run in _CJK_SPLIT_RE.findall(raw):
        n = len(run)
        if n == 1:
            _add(run)
            continue
        for i in range(n - 1):
            _add(run[i : i + 2])
        for i in range(n - 2):
            _add(run[i : i + 3])
        for ch in run:
            if ch not in _CJK_STOP_CHARS:
                _add(ch)
    return " ".join(tokens)


def _extract_fts_query_tokens(query: str) -> list[str]:
    """Extract clean FTS5 query terms supporting ASCII words, 1-char CJK, and 2/3-gram CJK."""
    raw = str(query or "").strip().lower()
    if not raw:
        return []
    tokens: list[str] = []
    seen: set[str] = set()

    def _add(tok: str) -> None:
        if tok and tok not in seen:
            seen.add(tok)
            tokens.append(tok)

    for word in _ASCII_WORD_RE.findall(raw):
        _add(word)

    cjk_runs = _CJK_SPLIT_RE.findall(raw)
    for run in cjk_runs:
        buf: list[str] = []
        segments: list[str] = []
        for ch in run:
            if ch in _CJK_STOP_CHARS:
                if buf:
                    segments.append("".join(buf))
                    buf = []
            else:
                buf.append(ch)
        if buf:
            segments.append("".join(buf))
        if not segments and run:
            segments = [run]
        for seg in segments:
            if len(seg) == 1:
                _add(seg)
            else:
                added_for_seg = False
                for i in range(len(seg) - 1):
                    bg = seg[i : i + 2]
                    if bg not in _CJK_STOP_BIGRAMS:
                        _add(bg)
                        added_for_seg = True
                for i in range(len(seg) - 2):
                    _add(seg[i : i + 3])
                    added_for_seg = True
                if not added_for_seg:
                    for i in range(len(seg) - 1):
                        _add(seg[i : i + 2])

    return tokens[:24]


def _build_fts5_match_expr(tokens: Sequence[str]) -> str:
    """Safely quote FTS5 terms into an OR-expression immune to FTS5 operator syntax errors."""
    quoted: list[str] = []
    for tok in tokens:
        cleaned = str(tok or "").strip().replace('"', '""')
        if cleaned:
            quoted.append(f'"{cleaned}"')
    return " OR ".join(quoted)


def _extract_digest_fields_for_fts(
    *,
    title: str,
    desc: str,
    author_name: str,
    digest_json: str | None,
) -> tuple[str, str, str, str, str]:
    """Return `(title_out, summary_out, tags_out, comments_out, search_tokens)` for `videos_fts`."""
    eff_title = str(title or desc or "").strip()
    summary = ""
    impression = ""
    tname = ""
    taste_reason = ""
    tags: list[str] = []
    comments: list[str] = []
    author = str(author_name or "").strip()

    if digest_json:
        try:
            d_obj = json.loads(str(digest_json))
            if isinstance(d_obj, Mapping):
                eff_title = eff_title or str(d_obj.get("title_or_desc") or "").strip()
                author = author or str(d_obj.get("author_name") or "").strip()
                summary = str(d_obj.get("summary") or "").strip()
                impression = str(d_obj.get("impression") or "").strip()
                tname = str(d_obj.get("tname") or "").strip()
                taste_reason = str(d_obj.get("taste_reason") or "").strip()
                raw_tags = d_obj.get("tags") or ()
                if isinstance(raw_tags, list):
                    tags = [str(t).strip() for t in raw_tags if str(t).strip()]
                raw_comments = d_obj.get("notable_comments") or ()
                if isinstance(raw_comments, list):
                    comments = [str(c).strip() for c in raw_comments if str(c).strip()]
        except (json.JSONDecodeError, TypeError, ValueError):
            pass

    tags_text = " ".join(tags)
    comments_text = " ".join(comments)
    combined_summary = " ".join(b for b in (summary, impression, taste_reason) if b)
    full_blob = " ".join(
        b for b in (eff_title, author, tname, combined_summary, tags_text, comments_text) if b
    )
    search_tokens = _build_fts_search_tokens(full_blob)
    return eff_title, combined_summary, tags_text, comments_text, search_tokens


def _extract_owner_keywords(title: str) -> list[str]:
    """Lightweight denoised keyword split for owner-recommended titles (Issue #21)."""
    out: list[str] = []
    seen: set[str] = set()
    for raw in _OWNER_KEYWORD_SPLIT_RE.split(str(title or "")):
        tok = raw.strip().lower()
        if not tok or tok in seen or tok in _OWNER_KEYWORD_STOPWORDS:
            continue
        if tok.isdigit():
            continue
        is_cjk = bool(_CJK_SPLIT_RE.fullmatch(tok))
        if is_cjk:
            if len(tok) < 2 or len(tok) > 12:
                continue
        elif len(tok) < 3 or len(tok) > 24:
            continue
        seen.add(tok)
        out.append(tok)
    return out


def _is_self_browsed_source(source_tag: str) -> bool:
    """Return True only for self-discovered browse sources (never watchlist/reactive/frequent_up/manual)."""
    tag = str(source_tag or "").strip().lower()
    if not tag:
        return False
    base = tag.split(":", 1)[0].strip()
    if tag in EXEMPT_SKIP_SOURCES or base in EXEMPT_SKIP_SOURCES:
        return False
    return base in SELF_BROWSED_SOURCE_PREFIXES or any(
        tag.startswith(prefix) for prefix in SELF_BROWSED_SOURCE_PREFIXES
    )


def _extract_match_tokens(text: str) -> set[str]:
    """Zero-dependency tokenizer combining ASCII words and filtered CJK 2-grams."""
    raw = str(text or "").strip().lower()
    if not raw:
        return set()
    tokens: set[str] = set()
    for word in _ASCII_WORD_RE.findall(raw):
        if len(word) >= 2:
            tokens.add(word)
    for run in _CJK_SPLIT_RE.findall(raw):
        # Split CJK run on ultra-common 1-char particles to keep content bigrams sharp
        buf: list[str] = []
        segments: list[str] = []
        for ch in run:
            if ch in _CJK_STOP_CHARS:
                if buf:
                    segments.append("".join(buf))
                    buf = []
            else:
                buf.append(ch)
        if buf:
            segments.append("".join(buf))
        for seg in segments:
            if len(seg) < 2:
                continue
            for idx in range(len(seg) - 1):
                bg = seg[idx : idx + 2]
                if bg not in _CJK_STOP_BIGRAMS:
                    tokens.add(bg)
    return tokens


def compute_text_relevance(query_text: str, doc_text: str) -> float:
    """Compute lightweight [0.0, 1.0] CJK 2-gram + word token overlap score."""
    q_tokens = _extract_match_tokens(query_text)
    d_tokens = _extract_match_tokens(doc_text)
    if not q_tokens or not d_tokens:
        return 0.0
    inter = q_tokens & d_tokens
    if not inter:
        return 0.0
    q_cov = len(inter) / len(q_tokens)
    dice = (2.0 * len(inter)) / (len(q_tokens) + len(d_tokens))
    return round(min(1.0, 0.85 * q_cov + 0.15 * dice), 4)


def _infer_watchlist_platform_and_key(
    target_ref: str,
    platform: str = "",
    media_key: str = "",
) -> tuple[str, str]:
    cleaned_ref = str(target_ref or "").strip()
    cleaned_key = str(media_key or "").strip()
    plat = str(platform or "").strip().lower()

    if not plat:
        if cleaned_key.startswith("douyin:") or any(
            tok in cleaned_ref.lower() for tok in ("douyin.com", "iesdouyin.com", "v.douyin")
        ):
            plat = "douyin"
        elif cleaned_key.startswith("bilibili:") or any(
            tok in cleaned_ref.lower() for tok in ("bilibili.com", "b23.tv", "bili2233.cn")
        ) or _BVID_EXTRACT_RE.search(cleaned_ref):
            plat = "bilibili"
        else:
            plat = "bilibili"
    if plat not in VALID_PLATFORMS and plat != "auto":
        plat = "bilibili"

    if not cleaned_key:
        bv_match = _BVID_EXTRACT_RE.search(cleaned_ref)
        if bv_match:
            cleaned_key = make_media_key("bilibili", bv_match.group(1))
            plat = "bilibili"
        elif plat == "douyin":
            aweme_match = _AWEME_EXTRACT_RE.search(cleaned_ref)
            if aweme_match:
                cleaned_key = make_media_key("douyin", aweme_match.group(1))
    return plat, cleaned_key[:160]


def _local_tzinfo(tz_name: str = "Asia/Shanghai") -> Any:
    """Resolve Asia/Shanghai tzinfo with zero-tzdata UTC+8 fallback (matching bridge.py)."""
    cleaned = str(tz_name or "Asia/Shanghai").strip() or "Asia/Shanghai"
    try:
        return ZoneInfo(cleaned)
    except Exception:
        pass
    if cleaned != "Asia/Shanghai":
        try:
            return ZoneInfo("Asia/Shanghai")
        except Exception:
            pass
    return timezone(timedelta(hours=8))


def _default_date_str() -> str:
    return datetime.now(_local_tzinfo()).strftime("%Y-%m-%d")


def _split_media_key(
    media_key_or_id: str,
    platform: str | None = None,
) -> tuple[str, str, str]:
    """Normalize `(media_key, platform, media_id)` from either composite key or raw ID."""
    raw = (media_key_or_id or "").strip()
    if ":" in raw:
        prefix, rest = raw.split(":", 1)
        if prefix.lower() in VALID_PLATFORMS and rest:
            plat = prefix.lower()
            return f"{plat}:{rest}", plat, rest
    plat = (platform or "douyin").strip().lower()
    if plat not in VALID_PLATFORMS:
        plat = "douyin"
    return make_media_key(plat, raw), plat, raw


def migrate_legacy_douyin_data(
    legacy_data_dir: str | Path,
    new_data_dir: str | Path,
) -> dict[str, Any]:
    """Idempotently migrate legacy `astrbot_plugin_douyin_watch` data into `video_watch`.

    Preserves:
    - `browser_profile/` (live Edge persistent login profile)
    - `dm_peer_map.json` (Douyin peer UID <-> friend nickname mapping)
    - `douyin_watch.sqlite3` -> `video_watch.sqlite3` (rows prefixed with `douyin:`)
    """
    legacy_dir = Path(legacy_data_dir)
    new_dir = Path(new_data_dir)
    result: dict[str, Any] = {
        "migrated": False,
        "already_migrated": False,
        "legacy_found": legacy_dir.is_dir(),
        "browser_profile_copied": False,
        "peer_map_copied": False,
        "videos_imported": 0,
        "usage_imported": 0,
        "breakers_imported": 0,
    }
    if not legacy_dir.is_dir():
        return result

    new_dir.mkdir(parents=True, exist_ok=True)
    marker_file = new_dir / ".migrated_from_douyin_watch.json"
    if marker_file.is_file():
        result["already_migrated"] = True
        return result

    # 1. Copy Edge persistent browser profile if not yet present in new_dir
    for profile_name in ("browser_profile", "edge_profile"):
        src_profile = legacy_dir / profile_name
        dst_profile = new_dir / profile_name
        if src_profile.is_dir() and not dst_profile.exists():
            shutil.copytree(src_profile, dst_profile, dirs_exist_ok=True)
            result["browser_profile_copied"] = True

    # 2. Copy dm_peer_map.json if absent in new_dir
    src_map = legacy_dir / "dm_peer_map.json"
    dst_map = new_dir / "dm_peer_map.json"
    if src_map.is_file() and not dst_map.exists():
        shutil.copy2(src_map, dst_map)
        result["peer_map_copied"] = True

    # 3. Migrate legacy SQLite rows (INSERT OR IGNORE -> never overwrites newer entries)
    src_db = legacy_dir / "douyin_watch.sqlite3"
    dst_db = new_dir / "video_watch.sqlite3"
    if src_db.is_file():
        old_conn = sqlite3.connect(str(src_db))
        old_conn.row_factory = sqlite3.Row
        new_conn = sqlite3.connect(str(dst_db))
        try:
            new_conn.execute("PRAGMA journal_mode=WAL;")
            new_conn.executescript(_SCHEMA_SQL)

            # Videos table
            old_tables = {
                str(r[0])
                for r in old_conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            if "videos" in old_tables:
                for row in old_conn.execute("SELECT * FROM videos").fetchall():
                    row_d = dict(row)
                    aweme_id = str(row_d.get("aweme_id") or "").strip()
                    if not aweme_id:
                        continue
                    mkey = make_media_key("douyin", aweme_id)
                    digest_raw = row_d.get("digest_json")
                    author_name = ""
                    title = str(row_d.get("desc") or "")
                    share_url = f"https://www.douyin.com/{'note' if row_d.get('media_type') == 'note' else 'video'}/{aweme_id}"
                    mode_used = ""
                    if digest_raw:
                        try:
                            d_obj = json.loads(str(digest_raw))
                            if isinstance(d_obj, dict):
                                d_obj.setdefault("platform", "douyin")
                                d_obj.setdefault("media_id", aweme_id)
                                d_obj.setdefault("media_key", mkey)
                                author_name = str(d_obj.get("author_name") or "")
                                title = str(d_obj.get("title_or_desc") or title)
                                share_url = str(d_obj.get("share_url") or share_url)
                                mode_used = str(d_obj.get("mode_used") or "")
                                digest_raw = json.dumps(d_obj, ensure_ascii=False)
                        except json.JSONDecodeError:
                            pass

                    cur = new_conn.execute(
                        """
                        INSERT OR IGNORE INTO videos (
                            media_key, platform, media_id, state, media_type, source_channel,
                            content_hash, author_id, author_name, title, desc, share_url,
                            mode_used, digest_json, last_error, attempts, next_retry_at,
                            shared_at, created_at, updated_at
                        ) VALUES (?, 'douyin', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            mkey,
                            aweme_id,
                            str(row_d.get("state") or "discovered"),
                            str(row_d.get("media_type") or "video"),
                            str(row_d.get("source_channel") or ""),
                            str(row_d.get("content_hash") or ""),
                            str(row_d.get("author_id") or ""),
                            author_name,
                            title[:500],
                            str(row_d.get("desc") or "")[:500],
                            share_url,
                            mode_used,
                            digest_raw,
                            str(row_d.get("last_error") or ""),
                            int(row_d.get("attempts") or 0),
                            row_d.get("next_retry_at"),
                            row_d.get("shared_at"),
                            float(row_d.get("created_at") or time.time()),
                            float(row_d.get("updated_at") or time.time()),
                        ),
                    )
                    if cur.rowcount > 0:
                        result["videos_imported"] += 1

            if "daily_usage" in old_tables:
                for row in old_conn.execute("SELECT * FROM daily_usage").fetchall():
                    cur = new_conn.execute(
                        """
                        INSERT OR IGNORE INTO daily_usage (date, watches, shares, tokens_est)
                        VALUES (?, ?, ?, ?)
                        """,
                        (row["date"], row["watches"], row["shares"], row["tokens_est"]),
                    )
                    if cur.rowcount > 0:
                        result["usage_imported"] += 1

            if "circuit_breaker" in old_tables:
                for row in old_conn.execute("SELECT * FROM circuit_breaker").fetchall():
                    cur = new_conn.execute(
                        """
                        INSERT OR IGNORE INTO circuit_breaker (key, reason, opened_at, cooldown_until)
                        VALUES (?, ?, ?, ?)
                        """,
                        (
                            row["key"],
                            row["reason"],
                            row["opened_at"],
                            row["cooldown_until"],
                        ),
                    )
                    if cur.rowcount > 0:
                        result["breakers_imported"] += 1

            new_conn.commit()
        finally:
            old_conn.close()
            new_conn.close()

    result["migrated"] = True
    marker_payload = {
        "migrated_at": time.time(),
        "legacy_dir": str(legacy_dir),
        **result,
    }
    marker_file.write_text(
        json.dumps(marker_payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return result


class WatchStore:
    """Async SQLite store managing unified multi-platform video state, caches, quotas, and breakers."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        clock: Callable[[], float] | None = None,
        date_fn: Callable[[], str] | None = None,
    ) -> None:
        self.db_path = str(db_path)
        self._clock = clock or time.time
        self._date_fn = date_fn or _default_date_str
        self._conn: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()
        self._fts5_enabled: bool = False
        self._token_usage_writes_since_prune: int = 0

    async def __aenter__(self) -> WatchStore:
        await self.initialize()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()

    async def initialize(self) -> None:
        async with self._lock:
            if self._conn is not None:
                return
            if self.db_path != ":memory:":
                Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
            conn = await aiosqlite.connect(self.db_path)
            conn.row_factory = aiosqlite.Row
            async with conn.execute("PRAGMA journal_mode=WAL;"):
                pass
            async with conn.execute("PRAGMA synchronous=NORMAL;"):
                pass
            async with conn.execute("PRAGMA busy_timeout=5000;"):
                pass
            # Phase 1: Base tables + new tables + v1.2.1 indexes ONLY
            async with conn.executescript(_SCHEMA_SQL):
                pass
            # Phase 2: Lazy idempotent ALTER TABLE migrations + one-time backfills
            await self._migrate_schema(conn)
            # Phase 3: Post-migration indexes referencing newly added columns
            async with conn.executescript(_POST_MIGRATION_INDEX_SQL):
                pass
            # Phase 4: Fail-open FTS5 CJK index + delete trigger + backfill
            await self._init_fts5(conn)
            await conn.commit()
            self._conn = conn

    async def _migrate_schema(self, conn: aiosqlite.Connection) -> None:
        """Idempotently add missing v1.3.0 / v1.3.1 columns on existing databases."""
        table_specs: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = (
            ("videos", _VIDEOS_MIGRATION_COLUMNS),
            ("videos_archive", _VIDEOS_MIGRATION_COLUMNS),
            ("watchlist", _WATCHLIST_MIGRATION_COLUMNS),
            ("watch_taste", _WATCH_TASTE_MIGRATION_COLUMNS),
            ("replied_comments", _REPLIED_COMMENTS_MIGRATION_COLUMNS),
            ("comment_verifications", _COMMENT_VERIFICATIONS_MIGRATION_COLUMNS),
        )
        for table_name, col_defs in table_specs:
            async with conn.execute(f"PRAGMA table_info({table_name})") as cur:
                existing_cols = {str(r["name"]) for r in await cur.fetchall()}
            for col_name, col_ddl in col_defs:
                if col_name not in existing_cols:
                    async with conn.execute(
                        f"ALTER TABLE {table_name} ADD COLUMN {col_name} {col_ddl}"
                    ):
                        pass

        # One-time backfill: shared rows from pre-v1.3.0 DBs start with share_count >= 1
        async with conn.execute(
            "UPDATE videos SET share_count = 1 WHERE state = 'shared' AND share_count = 0"
        ):
            pass

        # Backfill importance on legacy watched/shared rows whose importance is still 0.0
        async with conn.execute(
            """
            SELECT media_key, state, pinned, share_count, digest_json
            FROM videos
            WHERE state IN ('watched', 'shared') AND importance = 0.0
            """
        ) as cur_imp:
            legacy_rows = await cur_imp.fetchall()
        for r in legacy_rows:
            self_score: float | None = None
            raw_d = r["digest_json"]
            if raw_d:
                try:
                    d_obj = json.loads(str(raw_d))
                    if isinstance(d_obj, Mapping) and d_obj.get("self_score") is not None:
                        self_score = float(d_obj["self_score"])
                except (json.JSONDecodeError, TypeError, ValueError):
                    self_score = None
            imp = compute_video_importance(
                self_score=self_score,
                share_count=int(r["share_count"] or 0),
                pinned=bool(r["pinned"]),
                state=str(r["state"] or "watched"),
            )
            async with conn.execute(
                "UPDATE videos SET importance = ? WHERE media_key = ?",
                (imp, str(r["media_key"])),
            ):
                pass

        # Idempotent self-healing for legacy duplicated token_usage model_key rows (Issue #64)
        await self._heal_token_usage_model_keys_locked(conn)

    async def _heal_token_usage_model_keys_locked(
        self, conn: aiosqlite.Connection
    ) -> dict[str, int]:
        """Idempotently normalize legacy duplicated `model_key` rows in usage tables (Issue #64).

        Must be called while holding `self._lock` (invoked during `initialize()`).
        - Updates `token_usage_events.model_key` in place when `split_model_identity(provider_name, model_name)[0]`
          differs from the stored `model_key`.
        - Atomically merges colliding `token_usage_daily_rollups` rows via `INSERT ... ON CONFLICT DO UPDATE`
          and deletes the stale dirty key row without losing tokens or double-counting calls.
        """
        healed_events = 0
        healed_rollups = 0

        # 1. Heal hot detail rows in `token_usage_events` (O(distinct models))
        async with conn.execute(
            """
            SELECT DISTINCT model_key, provider_name, model_name
            FROM token_usage_events
            WHERE provider_name != '' OR model_name != ''
            """
        ) as cur_ev:
            ev_combos = await cur_ev.fetchall()

        for row in ev_combos:
            old_mk = str(row["model_key"] or "")
            prov = str(row["provider_name"] or "")
            mod = str(row["model_name"] or "")
            norm_key = split_model_identity(prov, mod)[0][:160]
            if norm_key and old_mk != norm_key:
                async with conn.execute(
                    """
                    UPDATE token_usage_events
                    SET model_key = ?
                    WHERE model_key = ? AND provider_name = ? AND model_name = ?
                    """,
                    (norm_key, old_mk, prov, mod),
                ) as cur_upd:
                    healed_events += max(0, int(cur_upd.rowcount or 0))

        # 2. Heal & merge daily rollup rows in `token_usage_daily_rollups` (PK includes `model_key`)
        async with conn.execute(
            """
            SELECT
                day_local, scene, call_kind, model_key, provider_name, model_name,
                input_tokens, cached_input_tokens, cache_write_tokens,
                output_tokens, reasoning_tokens, total_tokens,
                cache_input_tokens, cache_reported_calls,
                total_calls, ok_calls, error_calls,
                reported_calls, unconfirmed_calls, non_token_calls,
                latency_ms_sum, updated_at
            FROM token_usage_daily_rollups
            WHERE provider_name != '' OR model_name != ''
            """
        ) as cur_ru:
            ru_rows = await cur_ru.fetchall()

        for row in ru_rows:
            old_mk = str(row["model_key"] or "")
            prov = str(row["provider_name"] or "")
            mod = str(row["model_name"] or "")
            norm_key = split_model_identity(prov, mod)[0][:160]
            if not norm_key or old_mk == norm_key:
                continue
            async with conn.execute(
                """
                INSERT INTO token_usage_daily_rollups (
                    day_local, scene, call_kind, model_key, provider_name, model_name,
                    input_tokens, cached_input_tokens, cache_write_tokens,
                    output_tokens, reasoning_tokens, total_tokens,
                    cache_input_tokens, cache_reported_calls,
                    total_calls, ok_calls, error_calls,
                    reported_calls, unconfirmed_calls, non_token_calls,
                    latency_ms_sum, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(day_local, scene, call_kind, model_key, provider_name, model_name) DO UPDATE SET
                    input_tokens = input_tokens + excluded.input_tokens,
                    cached_input_tokens = cached_input_tokens + excluded.cached_input_tokens,
                    cache_write_tokens = cache_write_tokens + excluded.cache_write_tokens,
                    output_tokens = output_tokens + excluded.output_tokens,
                    reasoning_tokens = reasoning_tokens + excluded.reasoning_tokens,
                    total_tokens = total_tokens + excluded.total_tokens,
                    cache_input_tokens = cache_input_tokens + excluded.cache_input_tokens,
                    cache_reported_calls = cache_reported_calls + excluded.cache_reported_calls,
                    total_calls = total_calls + excluded.total_calls,
                    ok_calls = ok_calls + excluded.ok_calls,
                    error_calls = error_calls + excluded.error_calls,
                    reported_calls = reported_calls + excluded.reported_calls,
                    unconfirmed_calls = unconfirmed_calls + excluded.unconfirmed_calls,
                    non_token_calls = non_token_calls + excluded.non_token_calls,
                    latency_ms_sum = latency_ms_sum + excluded.latency_ms_sum,
                    updated_at = MAX(updated_at, excluded.updated_at)
                """,
                (
                    str(row["day_local"]),
                    str(row["scene"]),
                    str(row["call_kind"]),
                    norm_key,
                    prov,
                    mod,
                    int(row["input_tokens"] or 0),
                    int(row["cached_input_tokens"] or 0),
                    int(row["cache_write_tokens"] or 0),
                    int(row["output_tokens"] or 0),
                    int(row["reasoning_tokens"] or 0),
                    int(row["total_tokens"] or 0),
                    int(row["cache_input_tokens"] or 0),
                    int(row["cache_reported_calls"] or 0),
                    int(row["total_calls"] or 0),
                    int(row["ok_calls"] or 0),
                    int(row["error_calls"] or 0),
                    int(row["reported_calls"] or 0),
                    int(row["unconfirmed_calls"] or 0),
                    int(row["non_token_calls"] or 0),
                    int(row["latency_ms_sum"] or 0),
                    float(row["updated_at"] or 0.0),
                ),
            ):
                pass
            async with conn.execute(
                """
                DELETE FROM token_usage_daily_rollups
                WHERE day_local = ? AND scene = ? AND call_kind = ?
                  AND model_key = ? AND provider_name = ? AND model_name = ?
                """,
                (
                    str(row["day_local"]),
                    str(row["scene"]),
                    str(row["call_kind"]),
                    old_mk,
                    prov,
                    mod,
                ),
            ):
                pass
            healed_rollups += 1

        if healed_events or healed_rollups:
            logger.info(
                "Healed legacy duplicated token_usage model_key rows (events=%d, rollups=%d)",
                healed_events,
                healed_rollups,
            )
        return {"events": healed_events, "rollups": healed_rollups}

    async def _init_fts5(self, conn: aiosqlite.Connection) -> None:
        """Fail-open FTS5 virtual table, delete trigger, and backfill for existing watched/shared rows."""
        try:
            async with conn.execute(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS videos_fts USING fts5(
                    media_key UNINDEXED,
                    title,
                    summary,
                    tags,
                    notable_comments,
                    search_tokens,
                    tokenize='unicode61'
                )
                """
            ):
                pass
            async with conn.execute(
                """
                CREATE TRIGGER IF NOT EXISTS trg_videos_ad_fts
                AFTER DELETE ON videos BEGIN
                    DELETE FROM videos_fts WHERE media_key = OLD.media_key;
                END
                """
            ):
                pass
            self._fts5_enabled = True
        except sqlite3.OperationalError:
            self._fts5_enabled = False
            return

        # Backfill any watched/shared videos missing from videos_fts
        async with conn.execute(
            """
            SELECT v.media_key, v.title, v.desc, v.author_name, v.digest_json
            FROM videos v
            WHERE v.state IN ('watched', 'shared')
              AND NOT EXISTS (
                  SELECT 1 FROM videos_fts f WHERE f.media_key = v.media_key
              )
            """
        ) as cur:
            missing = await cur.fetchall()
        for r in missing:
            await self._sync_video_fts_locked(
                conn,
                media_key=str(r["media_key"]),
                title=str(r["title"] or ""),
                desc=str(r["desc"] or ""),
                author_name=str(r["author_name"] or ""),
                digest_json=r["digest_json"],
            )

    async def _sync_video_fts_locked(
        self,
        conn: aiosqlite.Connection,
        *,
        media_key: str,
        title: str,
        desc: str,
        author_name: str,
        digest_json: str | None,
    ) -> None:
        if not self._fts5_enabled or not media_key:
            return
        try:
            t_out, s_out, tags_out, comm_out, search_toks = _extract_digest_fields_for_fts(
                title=title,
                desc=desc,
                author_name=author_name,
                digest_json=digest_json,
            )
            async with conn.execute("DELETE FROM videos_fts WHERE media_key = ?", (media_key,)):
                pass
            async with conn.execute(
                """
                INSERT INTO videos_fts (
                    media_key, title, summary, tags, notable_comments, search_tokens
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (media_key, t_out, s_out, tags_out, comm_out, search_toks),
            ):
                pass
        except sqlite3.OperationalError:
            self._fts5_enabled = False

    async def _insert_gate_audit_locked(
        self,
        conn: aiosqlite.Connection,
        *,
        media_key: str,
        gate: str,
        decision: str,
        reason: str,
        inputs: Mapping[str, Any] | None = None,
        created_at: float | None = None,
    ) -> int:
        ts = self._clock() if created_at is None else float(created_at)
        try:
            inputs_json = json.dumps(dict(inputs or {}), ensure_ascii=False)
        except (TypeError, ValueError):
            inputs_json = "{}"
        async with conn.execute(
            """
            INSERT INTO gate_audit (
                media_key, gate, decision, reason, inputs_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                str(media_key or "").strip()[:160],
                str(gate or "").strip()[:64],
                str(decision or "").strip()[:32],
                str(reason or "").strip()[:300],
                inputs_json[:2000],
                ts,
            ),
        ) as cur:
            return int(cur.lastrowid or 0)

    async def close(self) -> None:
        async with self._lock:
            if self._conn is not None:
                await self._conn.close()
                self._conn = None

    def _require_conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("WatchStore is not initialized; call await store.initialize() first.")
        return self._conn

    # ------------------------------------------------------------------
    # Video State Machine
    # ------------------------------------------------------------------

    async def record_discovered(
        self,
        media_key_or_id: str,
        *,
        platform: str | None = None,
        media_type: str = "video",
        source_channel: str = "",
        content_hash: str = "",
        author_id: str = "",
        author_name: str = "",
        title: str = "",
        desc: str = "",
        share_url: str = "",
        cover_url: str = "",
    ) -> bool:
        mkey, plat, mid = _split_media_key(media_key_or_id, platform)
        now = self._clock()
        clean_cover = normalize_cover_url(str(cover_url or ""))
        async with self._lock:
            conn = self._require_conn()
            async with conn.execute(
                """
                INSERT OR IGNORE INTO videos (
                    media_key, platform, media_id, state, media_type, source_channel,
                    content_hash, author_id, author_name, title, desc, share_url,
                    mode_used, digest_json, last_error, attempts,
                    next_retry_at, shared_at, created_at, updated_at, cover_url
                ) VALUES (?, ?, ?, 'discovered', ?, ?, ?, ?, ?, ?, ?, ?, '', NULL, '', 0, NULL, NULL, ?, ?, ?)
                """,
                (
                    mkey,
                    plat,
                    mid,
                    "note" if media_type == "note" else "video",
                    source_channel,
                    content_hash,
                    author_id,
                    author_name[:120],
                    (title or desc)[:500],
                    desc[:500],
                    share_url,
                    now,
                    now,
                    clean_cover,
                ),
            ) as cur:
                _rowcount = int(cur.rowcount or 0)
            if _rowcount == 0 and clean_cover:
                async with conn.execute(
                    """
                    UPDATE videos
                    SET cover_url = ?
                    WHERE media_key = ?
                      AND (cover_url IS NULL OR cover_url = '')
                    """,
                    (clean_cover, mkey),
                ):
                    pass
            await conn.commit()
            return _rowcount > 0

    mark_discovered = record_discovered

    async def mark_watched(
        self,
        media_key_or_id: str,
        digest: VideoDigest,
        *,
        platform: str | None = None,
        content_hash: str = "",
        source_channel: str = "",
        author_id: str = "",
        keep_rejected: bool = False,
        reject_reason: str = "",
        cover_url: str = "",
    ) -> bool:
        mkey, plat, mid = _split_media_key(
            media_key_or_id, platform or digest.platform
        )
        now = self._clock()
        eff_author_id = str(author_id or getattr(digest, "up_mid", "") or "").strip()
        eff_cover_url = normalize_cover_url(str(cover_url or getattr(digest, "cover_url", "") or ""))
        effective_hash = content_hash or make_content_hash(
            digest.author_name,
            digest.title_or_desc,
            author_id=eff_author_id,
        )

        is_pure_ad = bool(getattr(digest, "is_pure_ad", False))
        is_cacheable = bool(getattr(digest, "cacheable", True))
        if not is_cacheable or is_pure_ad:
            eff_reason = (
                str(reject_reason or "").strip()
                or ("pure_ad" if is_pure_ad else "not_cacheable")
            )
            audit_inputs = {
                "cacheable": is_cacheable,
                "is_pure_ad": is_pure_ad,
                "mode_used": str(getattr(digest, "mode_used", "") or ""),
                "confidence": str(getattr(digest, "confidence", "") or ""),
                "self_score": getattr(digest, "self_score", None),
                "keep_rejected": bool(keep_rejected),
            }
            async with self._lock:
                conn = self._require_conn()
                await self._insert_gate_audit_locked(
                    conn,
                    media_key=mkey,
                    gate="store_write",
                    decision="rejected",
                    reason=eff_reason,
                    inputs=audit_inputs,
                    created_at=now,
                )
                if keep_rejected:
                    digest_json = digest.to_json()
                    async with conn.execute(
                        """
                        INSERT INTO videos (
                            media_key, platform, media_id, state, media_type, source_channel,
                            content_hash, author_id, author_name, title, desc, share_url,
                            mode_used, digest_json, last_error, attempts,
                            next_retry_at, shared_at, created_at, updated_at,
                            digest_checked_at, digest_version, importance, pinned, share_count,
                            last_accessed_at
                        ) VALUES (?, ?, ?, 'skipped', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, NULL, NULL, ?, ?, ?, ?, 0.0, 0, 0, NULL)
                        ON CONFLICT(media_key) DO UPDATE SET
                            state = CASE WHEN videos.state IN ('watched', 'shared') THEN videos.state ELSE 'skipped' END,
                            digest_json = COALESCE(videos.digest_json, excluded.digest_json),
                            last_error = CASE WHEN videos.state IN ('watched', 'shared') THEN videos.last_error ELSE excluded.last_error END,
                            updated_at = excluded.updated_at
                        """,
                        (
                            mkey,
                            plat,
                            mid,
                            digest.media_type,
                            source_channel or getattr(digest, "source_tag", ""),
                            effective_hash,
                            eff_author_id,
                            digest.author_name[:120],
                            digest.title_or_desc[:500],
                            digest.title_or_desc[:500],
                            digest.share_url,
                            digest.mode_used,
                            digest_json,
                            f"gate_rejected:{eff_reason}"[:500],
                            now,
                            now,
                            getattr(digest, "digest_checked_at", None),
                            max(1, int(getattr(digest, "digest_version", 1) or 1)),
                        ),
                    ):
                        pass
                await conn.commit()
            return False

        digest_json = digest.to_json()
        digest_ver = max(1, int(getattr(digest, "digest_version", 1) or 1))
        checked_at = getattr(digest, "digest_checked_at", None)
        async with self._lock:
            conn = self._require_conn()
            async with conn.execute(
                "SELECT state, pinned, share_count, digest_version FROM videos WHERE media_key = ?",
                (mkey,),
            ) as cur_ex:
                ex = await cur_ex.fetchone()
            ex_state = str(ex["state"]) if ex is not None else "watched"
            ex_pinned = bool(ex["pinned"]) if ex is not None else False
            ex_shares = int(ex["share_count"] or 0) if ex is not None else 0
            eff_state = "shared" if ex_state == "shared" else "watched"
            eff_ver = max(digest_ver, int(ex["digest_version"] or 1)) if ex is not None else digest_ver
            importance = compute_video_importance(
                self_score=getattr(digest, "self_score", None),
                share_count=ex_shares,
                pinned=ex_pinned,
                state=eff_state,
            )

            async with conn.execute(
                """
                INSERT INTO videos (
                    media_key, platform, media_id, state, media_type, source_channel,
                    content_hash, author_id, author_name, title, desc, share_url,
                    mode_used, digest_json, last_error, attempts,
                    next_retry_at, shared_at, created_at, updated_at,
                    digest_checked_at, digest_version, importance, pinned, share_count,
                    last_accessed_at, cover_url
                ) VALUES (?, ?, ?, 'watched', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', 0, NULL, NULL, ?, ?, ?, ?, ?, 0, 0, ?, ?)
                ON CONFLICT(media_key) DO UPDATE SET
                    state = CASE WHEN videos.state = 'shared' THEN 'shared' ELSE 'watched' END,
                    media_type = excluded.media_type,
                    source_channel = CASE WHEN excluded.source_channel != '' THEN excluded.source_channel ELSE videos.source_channel END,
                    content_hash = CASE WHEN excluded.content_hash != '' THEN excluded.content_hash ELSE videos.content_hash END,
                    author_id = CASE WHEN excluded.author_id != '' THEN excluded.author_id ELSE videos.author_id END,
                    author_name = CASE WHEN excluded.author_name != '' THEN excluded.author_name ELSE videos.author_name END,
                    title = CASE WHEN excluded.title != '' THEN excluded.title ELSE videos.title END,
                    desc = CASE WHEN excluded.desc != '' THEN excluded.desc ELSE videos.desc END,
                    share_url = CASE WHEN excluded.share_url != '' THEN excluded.share_url ELSE videos.share_url END,
                    mode_used = excluded.mode_used,
                    digest_json = excluded.digest_json,
                    last_error = '',
                    next_retry_at = NULL,
                    updated_at = excluded.updated_at,
                    digest_checked_at = COALESCE(excluded.digest_checked_at, videos.digest_checked_at),
                    digest_version = MAX(videos.digest_version, excluded.digest_version),
                    importance = excluded.importance,
                    last_accessed_at = excluded.last_accessed_at,
                    cover_url = CASE WHEN excluded.cover_url != '' THEN excluded.cover_url ELSE videos.cover_url END
                """,
                (
                    mkey,
                    plat,
                    mid,
                    digest.media_type,
                    source_channel,
                    effective_hash,
                    eff_author_id,
                    digest.author_name[:120],
                    digest.title_or_desc[:500],
                    digest.title_or_desc[:500],
                    digest.share_url,
                    digest.mode_used,
                    digest_json,
                    now,
                    now,
                    checked_at,
                    eff_ver,
                    importance,
                    now,
                    eff_cover_url,
                ),
            ):
                pass
            await self._sync_video_fts_locked(
                conn,
                media_key=mkey,
                title=digest.title_or_desc[:500],
                desc=digest.title_or_desc[:500],
                author_name=digest.author_name[:120],
                digest_json=digest_json,
            )
            await conn.commit()
        return True

    async def save_digest(
        self,
        digest_or_key: VideoDigest | str,
        digest: VideoDigest | None = None,
        *,
        platform: str | None = None,
        content_hash: str = "",
        source_channel: str = "",
        author_id: str = "",
        keep_rejected: bool = False,
        reject_reason: str = "",
    ) -> bool:
        """Persist a VideoDigest into cache; logs gate_audit and optionally retains rejected rows."""
        if isinstance(digest_or_key, VideoDigest):
            target_digest = digest_or_key
            key = target_digest.media_key or target_digest.media_id
        else:
            if digest is None:
                raise ValueError("save_digest requires a VideoDigest instance")
            target_digest = digest
            key = digest_or_key
        return await self.mark_watched(
            key,
            target_digest,
            platform=platform or target_digest.platform,
            content_hash=content_hash,
            source_channel=source_channel or getattr(target_digest, "source_tag", ""),
            author_id=author_id or getattr(target_digest, "up_mid", ""),
            keep_rejected=keep_rejected,
            reject_reason=reject_reason,
        )

    async def mark_shared(
        self,
        media_key_or_id: str,
        *,
        platform: str | None = None,
        digest: VideoDigest | None = None,
        content_hash: str = "",
        author_id: str = "",
    ) -> None:
        mkey, plat, mid = _split_media_key(
            media_key_or_id, platform or (digest.platform if digest else None)
        )
        now = self._clock()
        digest_json = (
            digest.to_json()
            if (
                digest is not None
                and getattr(digest, "cacheable", True)
                and not getattr(digest, "is_pure_ad", False)
            )
            else None
        )
        media_type = digest.media_type if digest is not None else "video"
        title = digest.title_or_desc[:500] if digest is not None else ""
        author_name = digest.author_name[:120] if digest is not None else ""
        eff_author_id = str(
            author_id or (getattr(digest, "up_mid", "") if digest is not None else "") or ""
        ).strip()
        share_url = digest.share_url if digest is not None else ""
        mode_used = digest.mode_used if digest is not None else ""
        effective_hash = content_hash or (
            make_content_hash(
                digest.author_name, digest.title_or_desc, author_id=eff_author_id
            )
            if digest is not None
            else ""
        )
        async with self._lock:
            conn = self._require_conn()
            async with conn.execute(
                "SELECT pinned, share_count, digest_json, title, desc, author_name FROM videos WHERE media_key = ?",
                (mkey,),
            ) as cur_ex:
                ex = await cur_ex.fetchone()
            ex_pinned = bool(ex["pinned"]) if ex is not None else False
            new_share_count = (int(ex["share_count"] or 0) + 1) if ex is not None else 1

            self_score: float | None = (
                getattr(digest, "self_score", None) if digest is not None else None
            )
            if self_score is None and ex is not None and ex["digest_json"]:
                try:
                    d_ex = json.loads(str(ex["digest_json"]))
                    if isinstance(d_ex, Mapping) and d_ex.get("self_score") is not None:
                        self_score = float(d_ex["self_score"])
                except (json.JSONDecodeError, TypeError, ValueError):
                    self_score = None

            importance = compute_video_importance(
                self_score=self_score,
                share_count=new_share_count,
                pinned=ex_pinned,
                state="shared",
            )

            async with conn.execute(
                """
                INSERT INTO videos (
                    media_key, platform, media_id, state, media_type, source_channel,
                    content_hash, author_id, author_name, title, desc, share_url,
                    mode_used, digest_json, last_error, attempts,
                    next_retry_at, shared_at, created_at, updated_at,
                    importance, pinned, share_count, last_accessed_at
                ) VALUES (?, ?, ?, 'shared', ?, '', ?, ?, ?, ?, ?, ?, ?, ?, '', 0, NULL, ?, ?, ?, ?, 0, 1, ?)
                ON CONFLICT(media_key) DO UPDATE SET
                    state = 'shared',
                    digest_json = COALESCE(excluded.digest_json, videos.digest_json),
                    content_hash = CASE WHEN excluded.content_hash != '' THEN excluded.content_hash ELSE videos.content_hash END,
                    author_id = CASE WHEN excluded.author_id != '' THEN excluded.author_id ELSE videos.author_id END,
                    author_name = CASE WHEN excluded.author_name != '' THEN excluded.author_name ELSE videos.author_name END,
                    title = CASE WHEN excluded.title != '' THEN excluded.title ELSE videos.title END,
                    desc = CASE WHEN excluded.desc != '' THEN excluded.desc ELSE videos.desc END,
                    share_url = CASE WHEN excluded.share_url != '' THEN excluded.share_url ELSE videos.share_url END,
                    mode_used = CASE WHEN excluded.mode_used != '' THEN excluded.mode_used ELSE videos.mode_used END,
                    shared_at = excluded.shared_at,
                    next_retry_at = NULL,
                    updated_at = excluded.updated_at,
                    share_count = videos.share_count + 1,
                    importance = excluded.importance,
                    last_accessed_at = excluded.last_accessed_at
                """,
                (
                    mkey,
                    plat,
                    mid,
                    media_type,
                    effective_hash,
                    eff_author_id,
                    author_name,
                    title,
                    title,
                    share_url,
                    mode_used,
                    digest_json,
                    now,
                    now,
                    now,
                    importance,
                    now,
                ),
            ):
                pass
            eff_digest_json = digest_json or (ex["digest_json"] if ex is not None else None)
            eff_title = title or (str(ex["title"] or "") if ex is not None else "")
            eff_desc = title or (str(ex["desc"] or "") if ex is not None else "")
            eff_author = author_name or (str(ex["author_name"] or "") if ex is not None else "")
            if eff_digest_json or eff_title:
                await self._sync_video_fts_locked(
                    conn,
                    media_key=mkey,
                    title=eff_title,
                    desc=eff_desc,
                    author_name=eff_author,
                    digest_json=eff_digest_json,
                )
            await conn.commit()

    async def unmark_shared(
        self,
        media_key_or_id: str,
        *,
        platform: str | None = None,
        expected_shared_at: float | None = None,
        fallback_state: Literal["watched", "discovered", "skipped", "failed"] = "watched",
    ) -> dict[str, Any]:
        """Atomically roll back a shared mark when sole-channel delivery is later confirmed swallowed.

        Decrements ``share_count = MAX(0, share_count - 1)``. When ``share_count`` reaches ``0``,
        reverts ``state`` to ``fallback_state`` (default ``'watched'``), clears ``shared_at``,
        and recomputes ``importance``. Leaves ``comment_verifications`` untouched so Layer-1
        dedup continues preventing re-commenting on Avalon-flagged videos.
        """
        clean_fallback = str(fallback_state or "watched").strip().lower()
        if clean_fallback not in ("watched", "discovered", "skipped", "failed"):
            raise ValueError(f"Invalid fallback_state for unmark_shared: {fallback_state!r}")
        mkey, _plat, _mid = _split_media_key(media_key_or_id, platform)
        now = self._clock()
        async with self._lock:
            conn = self._require_conn()
            async with conn.execute(
                """
                SELECT media_key, state, shared_at, share_count, pinned, digest_json
                FROM videos
                WHERE media_key = ?
                """,
                (mkey,),
            ) as cur:
                row = await cur.fetchone()
            if row is None and _plat == "bilibili":
                base_bvid = normalize_bili_base_bvid(mkey)
                if base_bvid:
                    base_mkey = f"bilibili:{base_bvid}"
                    async with conn.execute(
                        """
                        SELECT media_key, state, shared_at, share_count, pinned, digest_json
                        FROM videos
                        WHERE platform = 'bilibili'
                          AND (state = 'shared' OR share_count > 0)
                          AND (
                              LOWER(media_key) = LOWER(?)
                              OR LOWER(media_key) LIKE LOWER(?) || ':p%'
                              OR LOWER(media_id) = LOWER(?)
                              OR LOWER(media_id) LIKE LOWER(?) || ':p%'
                          )
                        ORDER BY shared_at DESC, updated_at DESC
                        LIMIT 1
                        """,
                        (base_mkey, base_mkey, base_bvid, base_bvid),
                    ) as cur_fb:
                        row = await cur_fb.fetchone()
                    if row is not None:
                        mkey = str(row["media_key"])
            if row is None:
                return {
                    "rolled_back": False,
                    "reverted_to_fallback": False,
                    "media_key": mkey,
                    "prev_state": "",
                    "new_state": "",
                    "prev_share_count": 0,
                    "new_share_count": 0,
                    "reason": "not_found",
                }

            prev_state = str(row["state"] or "")
            prev_share_count = max(0, int(row["share_count"] or 0))
            prev_shared_at = (
                float(row["shared_at"]) if row["shared_at"] is not None else None
            )
            if prev_state != "shared" and prev_share_count <= 0:
                return {
                    "rolled_back": False,
                    "reverted_to_fallback": False,
                    "media_key": mkey,
                    "prev_state": prev_state,
                    "new_state": prev_state,
                    "prev_share_count": 0,
                    "new_share_count": 0,
                    "reason": "not_shared",
                }

            if expected_shared_at is not None:
                if (
                    prev_shared_at is None
                    or abs(prev_shared_at - float(expected_shared_at)) > 1e-3
                ):
                    return {
                        "rolled_back": False,
                        "reverted_to_fallback": False,
                        "media_key": mkey,
                        "prev_state": prev_state,
                        "new_state": prev_state,
                        "prev_share_count": prev_share_count,
                        "new_share_count": prev_share_count,
                        "reason": "shared_at_mismatch",
                    }

            new_share_count = max(0, prev_share_count - 1)
            if new_share_count == 0:
                new_state = clean_fallback
                new_shared_at: float | None = None
                reverted_to_fallback = True
            else:
                new_state = prev_state
                new_shared_at = prev_shared_at
                reverted_to_fallback = False

            self_score: float | None = None
            raw_d = row["digest_json"]
            if raw_d:
                try:
                    d_ex = json.loads(str(raw_d))
                    if isinstance(d_ex, Mapping) and d_ex.get("self_score") is not None:
                        self_score = float(d_ex["self_score"])
                except (json.JSONDecodeError, TypeError, ValueError):
                    self_score = None

            importance = compute_video_importance(
                self_score=self_score,
                share_count=new_share_count,
                pinned=bool(row["pinned"]),
                state=new_state,
            )

            async with conn.execute(
                """
                UPDATE videos
                SET state = ?,
                    shared_at = ?,
                    share_count = ?,
                    importance = ?,
                    updated_at = ?
                WHERE media_key = ?
                """,
                (new_state, new_shared_at, new_share_count, importance, now, mkey),
            ):
                pass
            await conn.commit()

        return {
            "rolled_back": True,
            "reverted_to_fallback": reverted_to_fallback,
            "media_key": mkey,
            "prev_state": prev_state,
            "new_state": new_state,
            "prev_share_count": prev_share_count,
            "new_share_count": new_share_count,
            "importance": importance,
            "reason": "ok",
        }

    async def update_cover_url(
        self,
        media_key_or_id: str,
        cover_url: str,
        *,
        platform: str | None = None,
    ) -> bool:
        """Persist a normalized cover URL onto an existing video row without bumping `updated_at`."""
        clean_cover = normalize_cover_url(cover_url)
        if not clean_cover:
            return False
        mkey, _plat, _mid = _split_media_key(media_key_or_id, platform)
        async with self._lock:
            conn = self._require_conn()
            async with conn.execute(
                """
                UPDATE videos
                SET cover_url = ?
                WHERE media_key = ?
                  AND (cover_url IS NULL OR cover_url = '' OR cover_url != ?)
                """,
                (clean_cover, mkey, clean_cover),
            ) as cur:
                updated = int(cur.rowcount or 0) > 0
            await conn.commit()
        return updated

    async def mark_skipped(
        self,
        media_key_or_id: str,
        *,
        platform: str | None = None,
        reason: str = "",
        media_type: str = "video",
        source_channel: str = "",
        content_hash: str = "",
        desc: str = "",
        cover_url: str = "",
    ) -> None:
        mkey, plat, mid = _split_media_key(media_key_or_id, platform)
        now = self._clock()
        clean_cover = normalize_cover_url(str(cover_url or ""))
        async with self._lock:
            conn = self._require_conn()
            async with conn.execute(
                """
                INSERT INTO videos (
                    media_key, platform, media_id, state, media_type, source_channel,
                    content_hash, author_id, author_name, title, desc, share_url,
                    mode_used, digest_json, last_error, attempts,
                    next_retry_at, shared_at, created_at, updated_at, cover_url
                ) VALUES (?, ?, ?, 'skipped', ?, ?, ?, '', '', ?, ?, '', '', NULL, ?, 0, NULL, NULL, ?, ?, ?)
                ON CONFLICT(media_key) DO UPDATE SET
                    state = 'skipped',
                    last_error = excluded.last_error,
                    next_retry_at = NULL,
                    updated_at = excluded.updated_at,
                    cover_url = CASE WHEN excluded.cover_url != '' THEN excluded.cover_url ELSE videos.cover_url END
                """,
                (
                    mkey,
                    plat,
                    mid,
                    "note" if media_type == "note" else "video",
                    source_channel,
                    content_hash,
                    desc[:500],
                    desc[:500],
                    reason[:500],
                    now,
                    now,
                    clean_cover,
                ),
            ):
                pass
            await conn.commit()

    async def mark_failed(
        self,
        media_key_or_id: str,
        *,
        platform: str | None = None,
        error: str = "",
        max_attempts: int = MAX_RETRY_ATTEMPTS,
        media_type: str = "video",
        source_channel: str = "",
        cover_url: str = "",
    ) -> tuple[int, float | None, bool]:
        mkey, plat, mid = _split_media_key(media_key_or_id, platform)
        now = self._clock()
        clean_cover = normalize_cover_url(str(cover_url or ""))
        async with self._lock:
            conn = self._require_conn()
            async with conn.execute(
                "SELECT attempts FROM videos WHERE media_key = ?", (mkey,)
            ) as cur:
                row = await cur.fetchone()
            prev_attempts = int(row["attempts"]) if row is not None else 0
            attempts = prev_attempts + 1

            exhausted = attempts >= max_attempts
            if exhausted:
                next_retry_at: float | None = None
            else:
                backoff_idx = min(attempts - 1, len(RETRY_BACKOFF_SECONDS) - 1)
                next_retry_at = now + RETRY_BACKOFF_SECONDS[backoff_idx]

            async with conn.execute(
                """
                INSERT INTO videos (
                    media_key, platform, media_id, state, media_type, source_channel,
                    content_hash, author_id, author_name, title, desc, share_url,
                    mode_used, digest_json, last_error, attempts,
                    next_retry_at, shared_at, created_at, updated_at, cover_url
                ) VALUES (?, ?, ?, 'failed', ?, ?, '', '', '', '', '', '', '', NULL, ?, ?, ?, NULL, ?, ?, ?)
                ON CONFLICT(media_key) DO UPDATE SET
                    state = 'failed',
                    last_error = excluded.last_error,
                    attempts = excluded.attempts,
                    next_retry_at = excluded.next_retry_at,
                    updated_at = excluded.updated_at,
                    cover_url = CASE WHEN excluded.cover_url != '' THEN excluded.cover_url ELSE videos.cover_url END
                """,
                (
                    mkey,
                    plat,
                    mid,
                    "note" if media_type == "note" else "video",
                    source_channel,
                    error[:500],
                    attempts,
                    next_retry_at,
                    now,
                    now,
                    clean_cover,
                ),
            ):
                pass
            await conn.commit()
            return attempts, next_retry_at, exhausted

    async def get_video(
        self,
        media_key_or_id: str,
        *,
        platform: str | None = None,
    ) -> dict[str, Any] | None:
        mkey, _, _ = _split_media_key(media_key_or_id, platform)
        async with self._lock:
            conn = self._require_conn()
            async with conn.execute("SELECT * FROM videos WHERE media_key = ?", (mkey,)) as cur:
                row = await cur.fetchone()
        return dict(row) if row is not None else None

    async def list_videos(
        self,
        *,
        state: str | None = None,
        platform: str | None = None,
        limit: int = 50,
        order_by: Literal["ranked", "recent"] = "ranked",
    ) -> list[dict[str, Any]]:
        async with self._lock:
            conn = self._require_conn()
            clauses: list[str] = []
            params: list[Any] = []
            if state is not None:
                if state not in VALID_VIDEO_STATES:
                    raise ValueError(f"Invalid video state: {state!r}")
                clauses.append("state = ?")
                params.append(state)
            if platform is not None and platform != "all":
                if platform not in VALID_PLATFORMS:
                    raise ValueError(f"Invalid platform: {platform!r}")
                clauses.append("platform = ?")
                params.append(platform)
            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            order_sql = (
                "ORDER BY updated_at DESC"
                if str(order_by or "ranked").strip().lower() == "recent"
                else "ORDER BY pinned DESC, importance DESC, updated_at DESC"
            )
            params.append(max(1, int(limit)))
            async with conn.execute(
                f"SELECT * FROM videos {where} {order_sql} LIMIT ?",
                tuple(params),
            ) as cur:
                rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def count_history(self, *, platform: str | None = None) -> int:
        """Count total stored video history rows (optionally filtered by platform)."""
        if platform:
            sql = "SELECT COUNT(*) AS cnt FROM videos WHERE platform = ?"
            params: tuple[Any, ...] = (str(platform),)
        else:
            sql = "SELECT COUNT(*) AS cnt FROM videos"
            params = ()
        async with self._lock:
            conn = self._require_conn()
            async with conn.execute(sql, params) as cur:
                row = await cur.fetchone()
        return int(row["cnt"]) if row is not None else 0

    async def list_history(
        self,
        *,
        platform: str | None = None,
        limit: int = 30,
        order_by: Literal["recent", "ranked"] = "recent",
        state: str | None = None,
        affinity: str | None = None,
        source: str | None = None,
        min_score: float | None = None,
        max_score: float | None = None,
    ) -> list[dict[str, Any]]:
        """Return enriched Visual Dashboard history cards (supports cover wall & filters)."""
        eff_order: Literal["ranked", "recent"] = (
            "ranked" if str(order_by or "recent").strip().lower() == "ranked" else "recent"
        )
        has_post_filter = any(
            x is not None and str(x).strip() != ""
            for x in (state, affinity, source, min_score, max_score)
        )
        fetch_limit = min(1000, max(limit * 4, 200)) if has_post_filter else limit
        state_filter = (
            str(state).strip().lower()
            if state and str(state).strip().lower() in ("discovered", "watched", "shared", "skipped", "failed")
            else None
        )
        rows = await self.list_videos(
            platform=platform,
            state=state_filter,  # type: ignore[arg-type]
            limit=fetch_limit,
            order_by=eff_order,
        )
        eff_aff = normalize_persona_affinity(affinity) if affinity else ""
        eff_src = str(source or "").strip().lower()
        items: list[dict[str, Any]] = []
        for row in rows:
            summary = ""
            impression = ""
            taste_reason = ""
            persona_affinity = ""
            tname = ""
            duration_s = 0.0
            timeline: list[dict[str, Any]] = []
            visual_highlights: list[str] = []
            spoken_points: list[str] = []
            tags: list[str] = []
            self_score: float | None = None
            author = str(row.get("author_name") or "")
            title = str(row.get("title") or row.get("desc") or "")
            share_url = str(row.get("share_url") or "")
            mode_used = str(row.get("mode_used") or "")
            cover_url = str(row.get("cover_url") or "")
            source_channel = str(row.get("source_channel") or "")
            digest_raw = row.get("digest_json")
            if digest_raw:
                try:
                    d_obj = json.loads(str(digest_raw))
                    if isinstance(d_obj, dict):
                        summary = str(d_obj.get("summary") or "")
                        impression = str(d_obj.get("impression") or "")
                        taste_reason = str(d_obj.get("taste_reason") or "")
                        persona_affinity = normalize_persona_affinity(d_obj.get("persona_affinity"))
                        tname = str(d_obj.get("tname") or "")
                        if isinstance(d_obj.get("timeline"), list):
                            timeline = [e for e in d_obj["timeline"][:10] if isinstance(e, dict)]
                        if isinstance(d_obj.get("visual_highlights"), list):
                            visual_highlights = [str(v) for v in d_obj["visual_highlights"][:8] if str(v).strip()]
                        if isinstance(d_obj.get("spoken_points"), list):
                            spoken_points = [str(v) for v in d_obj["spoken_points"][:8] if str(v).strip()]
                        if isinstance(d_obj.get("tags"), list):
                            tags = [str(v) for v in d_obj["tags"][:8] if str(v).strip()]
                        if d_obj.get("self_score") is not None:
                            try:
                                self_score = float(d_obj["self_score"])
                            except (TypeError, ValueError):
                                self_score = None
                        if d_obj.get("duration_s") is not None:
                            try:
                                dur_val = float(d_obj["duration_s"])
                                if dur_val > 0 and dur_val == dur_val:
                                    duration_s = round(dur_val, 1)
                            except (TypeError, ValueError):
                                duration_s = 0.0
                        author = author or str(d_obj.get("author_name") or "")
                        title = title or str(d_obj.get("title_or_desc") or "")
                        share_url = share_url or str(d_obj.get("share_url") or "")
                        mode_used = mode_used or str(d_obj.get("mode_used") or "")
                        cover_url = cover_url or str(d_obj.get("cover_url") or "")
                        source_channel = source_channel or str(d_obj.get("source_tag") or "")
                except json.JSONDecodeError:
                    pass

            if eff_aff and persona_affinity != eff_aff:
                continue
            if eff_src and eff_src != "all":
                src_low = source_channel.lower()
                if eff_src == "fav":
                    if "fav" not in src_low:
                        continue
                elif eff_src not in src_low:
                    continue
            if min_score is not None:
                if self_score is None or self_score < float(min_score):
                    continue
            if max_score is not None:
                if self_score is None or self_score > float(max_score):
                    continue

            items.append(
                {
                    "media_key": str(row["media_key"]),
                    "platform": str(row["platform"]),
                    "media_id": str(row["media_id"]),
                    "title": title,
                    "author": author,
                    "duration_s": duration_s,
                    "summary": summary,
                    "impression": impression,
                    "self_score": self_score,
                    "taste_reason": taste_reason,
                    "persona_affinity": persona_affinity,
                    "cover_url": normalize_cover_url(cover_url),
                    "source_channel": source_channel,
                    "tname": tname,
                    "timeline": timeline,
                    "visual_highlights": visual_highlights,
                    "spoken_points": spoken_points,
                    "tags": tags,
                    "state": str(row["state"]),
                    "mode_used": mode_used,
                    "share_url": share_url,
                    "importance": float(row.get("importance") or 0.0),
                    "pinned": bool(row.get("pinned") or 0),
                    "share_count": int(row.get("share_count") or 0),
                    "digest_version": int(row.get("digest_version") or 1),
                    "digest_checked_at": (
                        float(row["digest_checked_at"])
                        if row.get("digest_checked_at") is not None
                        else None
                    ),
                    "last_error": str(row.get("last_error") or ""),
                    "comment_verification_status": "",
                    "comment_verification_rpid": 0,
                    "comment_verification_sole_share": False,
                    "created_at": float(row["created_at"]),
                    "updated_at": float(row["updated_at"]),
                }
            )
            if len(items) >= max(1, int(limit)):
                break
        if items:
            async with self._lock:
                conn = self._require_conn()
                await self._attach_latest_comment_verifications_locked(conn, items)
        return items

    async def _attach_latest_comment_verifications_locked(
        self,
        conn: aiosqlite.Connection,
        items: list[dict[str, Any]],
    ) -> None:
        """Enrich Bilibili history items with latest comment_verifications status in 1 batched query."""
        bili_refs: list[tuple[int, str]] = []
        unique_bvids: list[str] = []
        seen: set[str] = set()
        for idx, item in enumerate(items):
            if str(item.get("platform") or "").strip().lower() != "bilibili":
                continue
            base_bvid = normalize_bili_base_bvid(
                str(item.get("media_id") or item.get("media_key") or "")
            )
            if not base_bvid:
                continue
            key = base_bvid.lower()
            bili_refs.append((idx, key))
            if key not in seen:
                seen.add(key)
                unique_bvids.append(key)
        if not unique_bvids:
            return

        latest_by_bvid: dict[str, tuple[str, int, bool]] = {}
        chunk_size = 400
        for start in range(0, len(unique_bvids), chunk_size):
            chunk = unique_bvids[start : start + chunk_size]
            placeholders = ",".join("?" for _ in chunk)
            sql = f"""
                SELECT rpid, bvid, status, sole_share
                FROM comment_verifications
                WHERE LOWER(
                    CASE
                        WHEN instr(bvid, ':') > 0 THEN substr(bvid, 1, instr(bvid, ':') - 1)
                        ELSE bvid
                    END
                ) IN ({placeholders})
                ORDER BY created_at DESC, updated_at DESC, rpid DESC
            """
            async with conn.execute(sql, tuple(chunk)) as cur:
                cv_rows = await cur.fetchall()
            for cv in cv_rows:
                norm_cv = normalize_bili_base_bvid(str(cv["bvid"] or "")).lower()
                if norm_cv and norm_cv not in latest_by_bvid:
                    latest_by_bvid[norm_cv] = (
                        str(cv["status"] or "").strip().lower(),
                        int(cv["rpid"] or 0),
                        bool(cv["sole_share"]),
                    )

        for idx, key in bili_refs:
            found = latest_by_bvid.get(key)
            if found is not None:
                items[idx]["comment_verification_status"] = found[0]
                items[idx]["comment_verification_rpid"] = found[1]
                items[idx]["comment_verification_sole_share"] = found[2]

    async def list_retryable_videos(
        self,
        *,
        limit: int = 20,
        max_attempts: int = MAX_RETRY_ATTEMPTS,
    ) -> list[dict[str, Any]]:
        now = self._clock()
        async with self._lock:
            conn = self._require_conn()
            async with conn.execute(
                """
                SELECT * FROM videos
                WHERE state = 'failed'
                  AND attempts < ?
                  AND next_retry_at IS NOT NULL
                  AND next_retry_at <= ?
                ORDER BY next_retry_at ASC
                LIMIT ?
                """,
                (max_attempts, now, max(1, int(limit))),
            ) as cur:
                rows = await cur.fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # 3-Layer Deduplication & Digest Cache
    # ------------------------------------------------------------------

    async def is_duplicate(
        self,
        media_key_or_id: str,
        *,
        platform: str | None = None,
        content_hash: str = "",
        blocked_states: tuple[str, ...] = ("watched", "shared", "skipped"),
        respect_failed_backoff: bool = True,
        max_attempts: int = MAX_RETRY_ATTEMPTS,
        share_cooldown_seconds: float | None = None,
    ) -> tuple[bool, str]:
        mkey, plat, _ = _split_media_key(media_key_or_id, platform)
        now = self._clock()
        async with self._lock:
            conn = self._require_conn()

            async with conn.execute(
                "SELECT state, attempts, next_retry_at, shared_at FROM videos WHERE media_key = ?",
                (mkey,),
            ) as cur:
                row = await cur.fetchone()
            if row is not None:
                state = str(row["state"])
                if state in blocked_states:
                    return True, f"layer1_media_key:{state}"
                if state == "failed" and respect_failed_backoff:
                    attempts = int(row["attempts"])
                    next_retry_at = row["next_retry_at"]
                    if attempts >= max_attempts:
                        return True, "layer1_failed_exhausted"
                    if next_retry_at is not None and float(next_retry_at) > now:
                        return True, "layer1_failed_backoff"
                if share_cooldown_seconds is not None and row["shared_at"] is not None:
                    if now - float(row["shared_at"]) < share_cooldown_seconds:
                        return True, "layer3_recently_shared"

            if content_hash:
                async with conn.execute(
                    """
                    SELECT media_key, state, shared_at FROM videos
                    WHERE content_hash = ?
                      AND platform = ?
                      AND media_key != ?
                      AND desc != ''
                      AND state IN ('watched', 'shared')
                    LIMIT 1
                    """,
                    (content_hash, plat, mkey),
                ) as cur2:
                    dup_row = await cur2.fetchone()
                if dup_row is not None:
                    return True, f"layer2_content_hash:{dup_row['media_key']}"

        return False, ""

    async def find_content_hash_collisions(self, *, limit: int = 50) -> list[dict[str, Any]]:
        """Diagnostic query returning any same-platform `content_hash` collision groups (Issue #1)."""
        async with self._lock:
            conn = self._require_conn()
            async with conn.execute(CONTENT_HASH_COLLISION_SQL, (max(1, int(limit)),)) as cur:
                rows = await cur.fetchall()
        results: list[dict[str, Any]] = []
        for r in rows:
            results.append(
                {
                    "platform": str(r["platform"] or ""),
                    "content_hash": str(r["content_hash"] or ""),
                    "count": int(r["cnt"] or 0),
                    "media_keys": [k for k in str(r["media_keys"] or "").split("|") if k],
                    "authors": [a for a in str(r["authors"] or "").split("|") if a],
                    "descs": [d for d in str(r["descs"] or "").split(" || ") if d],
                }
            )
        return results

    async def get_cached_digest(
        self,
        media_key_or_id: str,
        *,
        platform: str | None = None,
        ttl_seconds: int = 86_400,
    ) -> VideoDigest | None:
        mkey, _, _ = _split_media_key(media_key_or_id, platform)
        now = self._clock()
        async with self._lock:
            conn = self._require_conn()
            async with conn.execute(
                "SELECT state, digest_json, updated_at, digest_version, digest_checked_at FROM videos WHERE media_key = ?",
                (mkey,),
            ) as cur:
                row = await cur.fetchone()
            if row is None or not row["digest_json"]:
                return None
            if str(row["state"] or "") not in ("watched", "shared"):
                return None
            updated_at = float(row["updated_at"])
            if ttl_seconds > 0 and (now - updated_at) > ttl_seconds:
                return None
            try:
                parsed = VideoDigest.from_json(str(row["digest_json"]))
            except (ValueError, TypeError):
                return None
            if not getattr(parsed, "cacheable", True) or getattr(parsed, "is_pure_ad", False):
                return None
            if row["digest_version"] is not None:
                parsed.digest_version = max(1, int(row["digest_version"]))
            if row["digest_checked_at"] is not None:
                parsed.digest_checked_at = float(row["digest_checked_at"])
            # Record access timestamp for Issue #8 archive aging
            async with conn.execute(
                "UPDATE videos SET last_accessed_at = ? WHERE media_key = ?",
                (now, mkey),
            ):
                pass
            await conn.commit()
            return parsed

    # ------------------------------------------------------------------
    # Daily Usage & Soft/Hard Caps
    # ------------------------------------------------------------------

    async def increment_usage(
        self,
        *,
        watches: int = 0,
        shares: int = 0,
        tokens_est: int = 0,
        date_str: str | None = None,
    ) -> dict[str, int]:
        day = date_str or self._date_fn()
        async with self._lock:
            conn = self._require_conn()
            async with conn.execute(
                """
                INSERT INTO daily_usage (date, watches, shares, tokens_est)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(date) DO UPDATE SET
                    watches = daily_usage.watches + excluded.watches,
                    shares = daily_usage.shares + excluded.shares,
                    tokens_est = daily_usage.tokens_est + excluded.tokens_est
                """,
                (day, max(0, int(watches)), max(0, int(shares)), max(0, int(tokens_est))),
            ):
                pass
            await conn.commit()
            async with conn.execute(
                "SELECT watches, shares, tokens_est FROM daily_usage WHERE date = ?",
                (day,),
            ) as cur:
                row = await cur.fetchone()
            return {
                "watches": int(row["watches"]) if row else 0,
                "shares": int(row["shares"]) if row else 0,
                "tokens_est": int(row["tokens_est"]) if row else 0,
            }

    async def refund_usage(
        self,
        *,
        watches: int = 0,
        shares: int = 0,
        date_str: str | None = None,
    ) -> dict[str, int]:
        """Refund daily watch/share count (e.g. when a watched video turns out to be a pure ad)."""
        day = date_str or self._date_fn()
        w_dec = max(0, int(watches))
        s_dec = max(0, int(shares))
        async with self._lock:
            conn = self._require_conn()
            async with conn.execute(
                """
                UPDATE daily_usage
                SET watches = MAX(0, watches - ?),
                    shares = MAX(0, shares - ?)
                WHERE date = ?
                """,
                (w_dec, s_dec, day),
            ):
                pass
            await conn.commit()
            async with conn.execute(
                "SELECT watches, shares, tokens_est FROM daily_usage WHERE date = ?",
                (day,),
            ) as cur:
                row = await cur.fetchone()
            return {
                "watches": int(row["watches"]) if row else 0,
                "shares": int(row["shares"]) if row else 0,
                "tokens_est": int(row["tokens_est"]) if row else 0,
            }

    async def get_daily_usage(self, date_str: str | None = None) -> dict[str, int]:
        day = date_str or self._date_fn()
        async with self._lock:
            conn = self._require_conn()
            async with conn.execute(
                "SELECT watches, shares, tokens_est FROM daily_usage WHERE date = ?",
                (day,),
            ) as cur:
                row = await cur.fetchone()
        if row is None:
            return {"watches": 0, "shares": 0, "tokens_est": 0}
        return {
            "watches": int(row["watches"]),
            "shares": int(row["shares"]),
            "tokens_est": int(row["tokens_est"]),
        }

    async def check_daily_budget(
        self,
        config: WatchConfig,
        *,
        for_share: bool = False,
        date_str: str | None = None,
    ) -> BudgetStatus:
        usage = await self.get_daily_usage(date_str=date_str)
        watches = usage["watches"]
        shares = usage["shares"]
        tokens = usage["tokens_est"]

        soft_reasons: list[str] = []
        hard_reasons: list[str] = []

        if config.daily_watch_hard_cap > 0 and watches >= config.daily_watch_hard_cap:
            hard_reasons.append(
                f"watches_hard_cap({watches}/{config.daily_watch_hard_cap})"
            )
        elif config.daily_watch_soft_cap > 0 and watches >= config.daily_watch_soft_cap:
            soft_reasons.append(
                f"watches_soft_cap({watches}/{config.daily_watch_soft_cap})"
            )

        if config.daily_token_hard_cap > 0 and tokens >= config.daily_token_hard_cap:
            hard_reasons.append(
                f"tokens_hard_cap({tokens}/{config.daily_token_hard_cap})"
            )
        elif config.daily_token_soft_cap > 0 and tokens >= config.daily_token_soft_cap:
            soft_reasons.append(
                f"tokens_soft_cap({tokens}/{config.daily_token_soft_cap})"
            )

        if (
            for_share
            and not is_unlimited_cap(config.daily_share_cap)
            and (config.daily_share_cap == 0 or shares >= config.daily_share_cap)
        ):
            hard_reasons.append(
                f"shares_cap({shares}/{max(0, config.daily_share_cap)})"
            )

        hard_exceeded = bool(hard_reasons)
        soft_exceeded = bool(soft_reasons) or hard_exceeded
        reason = "; ".join(hard_reasons or soft_reasons)
        return BudgetStatus(
            allowed=not hard_exceeded,
            soft_exceeded=soft_exceeded,
            hard_exceeded=hard_exceeded,
            reason=reason,
            usage=usage,
        )

    # ------------------------------------------------------------------
    # Circuit Breaker
    # ------------------------------------------------------------------

    async def open_circuit(
        self,
        key: str,
        reason: str,
        *,
        cooldown_seconds: int = 3_600,
    ) -> float:
        now = self._clock()
        cooldown_until = now + max(1, int(cooldown_seconds))
        async with self._lock:
            conn = self._require_conn()
            async with conn.execute(
                """
                INSERT INTO circuit_breaker (key, reason, opened_at, cooldown_until)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    reason = excluded.reason,
                    opened_at = excluded.opened_at,
                    cooldown_until = excluded.cooldown_until
                """,
                (key, reason[:500], now, cooldown_until),
            ):
                pass
            await conn.commit()
        return cooldown_until

    async def is_circuit_open(self, key: str) -> tuple[bool, str, float]:
        now = self._clock()
        async with self._lock:
            conn = self._require_conn()
            async with conn.execute(
                "SELECT reason, cooldown_until FROM circuit_breaker WHERE key = ?",
                (key,),
            ) as cur:
                row = await cur.fetchone()
        if row is None:
            return False, "", 0.0
        cooldown_until = float(row["cooldown_until"])
        remaining = cooldown_until - now
        if remaining > 0:
            return True, str(row["reason"]), remaining
        return False, "", 0.0

    async def reset_circuit(self, key: str) -> None:
        async with self._lock:
            conn = self._require_conn()
            async with conn.execute("DELETE FROM circuit_breaker WHERE key = ?", (key,)):
                pass
            await conn.commit()

    async def reset_all_circuits(self) -> None:
        async with self._lock:
            conn = self._require_conn()
            async with conn.execute("DELETE FROM circuit_breaker"):
                pass
            await conn.commit()

    async def list_open_circuits(self) -> list[dict[str, Any]]:
        now = self._clock()
        async with self._lock:
            conn = self._require_conn()
            async with conn.execute(
                """
                SELECT key, reason, opened_at, cooldown_until
                FROM circuit_breaker
                WHERE cooldown_until > ?
                ORDER BY cooldown_until ASC
                """,
                (now,),
            ) as cur:
                rows = await cur.fetchall()
        return [
            {
                "key": str(r["key"]),
                "reason": str(r["reason"]),
                "opened_at": float(r["opened_at"]),
                "cooldown_until": float(r["cooldown_until"]),
                "remaining_s": round(max(0.0, float(r["cooldown_until"]) - now), 1),
            }
            for r in rows
        ]

    # ------------------------------------------------------------------
    # Watchlist (User-Recommended Queue, 3-Day TTL, Max 20 Pending)
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_watchlist_item(row: Any) -> WatchlistItem:
        keys = set(row.keys()) if hasattr(row, "keys") else set()
        nudge_sent = bool(row["nudge_sent"]) if "nudge_sent" in keys and row["nudge_sent"] else False
        nudge_sent_at = (
            float(row["nudge_sent_at"])
            if "nudge_sent_at" in keys and row["nudge_sent_at"] is not None
            else None
        )
        return WatchlistItem(
            id=int(row["id"]),
            platform=str(row["platform"] or "bilibili"),
            media_key=str(row["media_key"] or ""),
            target_ref=str(row["target_ref"] or ""),
            title_hint=str(row["title_hint"] or ""),
            note=str(row["note"] or ""),
            recommender=str(row["recommender"] or ""),
            state=str(row["state"] or "pending"),
            created_at=float(row["created_at"]),
            expires_at=float(row["expires_at"]),
            nudge_sent=nudge_sent,
            nudge_sent_at=nudge_sent_at,
        )

    async def _expire_stale_watchlist_locked(
        self,
        conn: aiosqlite.Connection,
        now: float,
    ) -> int:
        async with conn.execute(
            """
            UPDATE watchlist
            SET state = 'expired', claimed_until = NULL, updated_at = ?
            WHERE state = 'pending' AND expires_at > 0 AND expires_at <= ?
            """,
            (now, now),
        ) as cur:
            return int(cur.rowcount or 0)

    async def expire_stale_watchlist(self) -> int:
        """Mark expired pending watchlist items as `expired` and return count updated."""
        now = self._clock()
        async with self._lock:
            conn = self._require_conn()
            expired = await self._expire_stale_watchlist_locked(conn, now)
            await conn.commit()
            return expired

    async def add_watchlist_item(
        self,
        target_ref: str,
        *,
        platform: str = "",
        media_key: str = "",
        title_hint: str = "",
        note: str = "",
        recommender: str = "",
        ttl_seconds: int = DEFAULT_WATCHLIST_TTL_SECONDS,
        max_pending: int = MAX_PENDING_WATCHLIST_ITEMS,
    ) -> WatchlistItem:
        """Add or refresh a user-recommended item in the watchlist (deduped, capped at max_pending)."""
        cleaned_target = str(target_ref or "").strip()
        if not cleaned_target:
            raise ValueError("target_ref must not be empty")
        plat, norm_mkey = _infer_watchlist_platform_and_key(
            cleaned_target, platform=platform, media_key=media_key
        )
        now = self._clock()
        ttl_int = int(ttl_seconds)
        expires_at = 0.0 if ttl_int <= 0 else (now + max(60, ttl_int))
        cap = max(1, int(max_pending))

        async with self._lock:
            conn = self._require_conn()
            await self._expire_stale_watchlist_locked(conn, now)

            # Dedupe active pending entry by media_key (when present) or target_ref
            if norm_mkey:
                dedupe_sql = """
                    SELECT * FROM watchlist
                    WHERE state = 'pending' AND (media_key = ? OR target_ref = ?)
                    ORDER BY id DESC LIMIT 1
                    """
                dedupe_params: tuple[Any, ...] = (norm_mkey, cleaned_target)
            else:
                dedupe_sql = """
                    SELECT * FROM watchlist
                    WHERE state = 'pending' AND target_ref = ?
                    ORDER BY id DESC LIMIT 1
                    """
                dedupe_params = (cleaned_target,)
            async with conn.execute(dedupe_sql, dedupe_params) as cur:
                existing = await cur.fetchone()
            if existing is not None:
                new_title = title_hint.strip()[:200] or str(existing["title_hint"] or "")
                new_note = note.strip()[:300] or str(existing["note"] or "")
                new_rec = recommender.strip()[:80] or str(existing["recommender"] or "")
                new_mkey = norm_mkey or str(existing["media_key"] or "")
                async with conn.execute(
                    """
                    UPDATE watchlist
                    SET platform = ?, media_key = ?, title_hint = ?, note = ?,
                        recommender = ?, expires_at = ?, nudge_sent = 0,
                        nudge_sent_at = NULL, claimed_until = NULL, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        plat,
                        new_mkey,
                        new_title,
                        new_note,
                        new_rec,
                        expires_at,
                        now,
                        int(existing["id"]),
                    ),
                ):
                    pass
                await conn.commit()
                async with conn.execute(
                    "SELECT * FROM watchlist WHERE id = ?", (int(existing["id"]),)
                ) as cur2:
                    refreshed = await cur2.fetchone()
                return self._row_to_watchlist_item(refreshed)

            # Evict oldest pending entries if at/above cap
            async with conn.execute(
                "SELECT id FROM watchlist WHERE state = 'pending' ORDER BY created_at ASC, id ASC"
            ) as cur_cnt:
                pending_ids = [int(r["id"]) for r in await cur_cnt.fetchall()]
            overflow = len(pending_ids) - (cap - 1)
            if overflow > 0:
                evict_ids = pending_ids[:overflow]
                placeholders = ",".join("?" for _ in evict_ids)
                async with conn.execute(
                    f"DELETE FROM watchlist WHERE id IN ({placeholders})",
                    tuple(evict_ids),
                ):
                    pass

            async with conn.execute(
                """
                INSERT INTO watchlist (
                    platform, media_key, target_ref, title_hint, note,
                    recommender, state, reason, claimed_until, created_at, expires_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'pending', '', NULL, ?, ?, ?)
                """,
                (
                    plat,
                    norm_mkey,
                    cleaned_target[:300],
                    title_hint.strip()[:200],
                    note.strip()[:300],
                    recommender.strip()[:80],
                    now,
                    expires_at,
                    now,
                ),
            ) as cur_ins:
                new_id = int(cur_ins.lastrowid or 0)
            await conn.commit()
            async with conn.execute(
                "SELECT * FROM watchlist WHERE id = ?", (new_id,)
            ) as cur_new:
                row = await cur_new.fetchone()
            return self._row_to_watchlist_item(row)

    async def list_watchlist(
        self,
        state: str | None = "pending",
        *,
        include_expired: bool = False,
        include_demoted_expired: bool = False,
        limit: int = 50,
    ) -> list[WatchlistItem]:
        """List watchlist items (always expiring stale pending rows first for consistency)."""
        now = self._clock()
        clauses: list[str] = []
        params: list[Any] = []
        if include_demoted_expired and state in ("pending", "all", None):
            if state == "pending":
                clauses.append("state IN ('pending', 'expired')")
            order = (
                "ORDER BY CASE state WHEN 'pending' THEN 0 WHEN 'expired' THEN 1 ELSE 2 END, "
                "created_at ASC, id ASC"
            )
        else:
            if state is not None and state != "all":
                if state not in VALID_WATCHLIST_STATES:
                    raise ValueError(f"Invalid watchlist state: {state!r}")
                clauses.append("state = ?")
                params.append(state)
            elif not include_expired:
                clauses.append("state != 'expired'")
            order = (
                "ORDER BY created_at ASC, id ASC"
                if state == "pending"
                else "ORDER BY updated_at DESC, id DESC"
            )
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, int(limit)))
        async with self._lock:
            conn = self._require_conn()
            await self._expire_stale_watchlist_locked(conn, now)
            await conn.commit()
            async with conn.execute(
                f"SELECT * FROM watchlist {where} {order} LIMIT ?",
                tuple(params),
            ) as cur:
                rows = await cur.fetchall()
        return [self._row_to_watchlist_item(r) for r in rows]

    async def list_expiring_watchlist_candidates(
        self,
        *,
        lead_seconds: int = 86_400,
        limit: int = 10,
    ) -> list[WatchlistItem]:
        """Return active pending watchlist items approaching expiry that have not yet been nudged."""
        now = self._clock()
        lead = max(1, int(lead_seconds))
        async with self._lock:
            conn = self._require_conn()
            async with conn.execute(
                """
                SELECT * FROM watchlist
                WHERE state = 'pending'
                  AND expires_at > ?
                  AND expires_at <= ?
                  AND nudge_sent = 0
                ORDER BY expires_at ASC, id ASC
                LIMIT ?
                """,
                (now, now + lead, max(1, int(limit))),
            ) as cur:
                rows = await cur.fetchall()
        return [self._row_to_watchlist_item(r) for r in rows]

    async def mark_watchlist_nudged(self, item_id: int) -> bool:
        """Mark a watchlist item as pre-expiry nudged so it is reminded at most once."""
        now = self._clock()
        async with self._lock:
            conn = self._require_conn()
            async with conn.execute(
                """
                UPDATE watchlist
                SET nudge_sent = 1, nudge_sent_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (now, now, int(item_id)),
            ) as cur:
                updated = int(cur.rowcount or 0) > 0
            await conn.commit()
            return updated

    async def pop_next_watchlist_item(
        self,
        *,
        claim_ttl_seconds: float = 300.0,
        include_demoted_expired: bool = False,
        platform_filter: str = "all",
        item_matcher: Callable[[WatchlistItem], bool] | None = None,
    ) -> WatchlistItem | None:
        """Atomically claim and return the oldest unclaimed pending watchlist item.

        Uses a time-bounded ``claimed_until`` lease inside ``self._lock`` so concurrent
        callers never dequeue the same item twice, while crashed/abandoned runs recover
        automatically once the lease expires. When ``include_demoted_expired`` is True,
        falls back to unclaimed expired rows sorted strictly after active pending items.
        When ``platform_filter`` (`"douyin"` / `"bilibili"`) or ``item_matcher`` is
        supplied, selects the oldest unclaimed matching item atomically under the same lock.
        """
        now = self._clock()
        lease_s = max(0.0, float(claim_ttl_seconds))
        eff_plat = str(platform_filter or "all").strip().lower()
        if eff_plat not in ("all", "douyin", "bilibili"):
            eff_plat = "all"
        state_clause = (
            "state IN ('pending', 'expired')" if include_demoted_expired else "state = 'pending'"
        )
        order_clause = (
            "CASE state WHEN 'pending' THEN 0 ELSE 1 END, created_at ASC, id ASC"
            if include_demoted_expired
            else "created_at ASC, id ASC"
        )
        async with self._lock:
            conn = self._require_conn()
            await self._expire_stale_watchlist_locked(conn, now)
            row: Any = None
            if eff_plat == "all" and item_matcher is None:
                async with conn.execute(
                    f"""
                    SELECT * FROM watchlist
                    WHERE {state_clause}
                      AND (claimed_until IS NULL OR claimed_until <= ?)
                    ORDER BY {order_clause}
                    LIMIT 1
                    """,
                    (now,),
                ) as cur:
                    row = await cur.fetchone()
            else:
                async with conn.execute(
                    f"""
                    SELECT * FROM watchlist
                    WHERE {state_clause}
                      AND (claimed_until IS NULL OR claimed_until <= ?)
                    ORDER BY {order_clause}
                    LIMIT 100
                    """,
                    (now,),
                ) as cur:
                    rows = await cur.fetchall()
                for cand_row in rows:
                    cand_item = self._row_to_watchlist_item(cand_row)
                    if item_matcher is not None:
                        if not item_matcher(cand_item):
                            continue
                    elif eff_plat in ("douyin", "bilibili"):
                        item_plat = str(cand_item.platform or "").strip().lower()
                        if item_plat in ("douyin", "bilibili") and item_plat != eff_plat:
                            continue
                        if not item_plat and cand_item.target_ref:
                            ref = cand_item.target_ref.strip()
                            if _BVID_FLEX_RE.search(ref):
                                if eff_plat != "bilibili":
                                    continue
                            elif _AWEME_EXTRACT_RE.search(ref):
                                if eff_plat != "douyin":
                                    continue
                    row = cand_row
                    break
            if row is None:
                await conn.commit()
                return None
            claimed_item = self._row_to_watchlist_item(row)
            if lease_s > 0.0:
                claimed_until = now + lease_s
                async with conn.execute(
                    f"""
                    UPDATE watchlist
                    SET claimed_until = ?, updated_at = ?
                    WHERE id = ?
                      AND {state_clause}
                      AND (claimed_until IS NULL OR claimed_until <= ?)
                    """,
                    (claimed_until, now, int(row["id"]), now),
                ) as upd:
                    claimed_ok = int(upd.rowcount or 0) == 1
                await conn.commit()
                if not claimed_ok:
                    return None
            else:
                await conn.commit()
            return claimed_item

    async def mark_watchlist_state(
        self,
        item_id: int,
        state: str,
        reason: str = "",
    ) -> bool:
        """Transition a watchlist item to `pending|done|skipped|expired`."""
        cleaned_state = str(state or "").strip().lower()
        if cleaned_state not in VALID_WATCHLIST_STATES:
            raise ValueError(f"Invalid watchlist state: {state!r}")
        now = self._clock()
        async with self._lock:
            conn = self._require_conn()
            async with conn.execute(
                """
                UPDATE watchlist
                SET state = ?, reason = ?, claimed_until = NULL, updated_at = ?
                WHERE id = ?
                """,
                (cleaned_state, str(reason or "")[:300], now, int(item_id)),
            ) as cur:
                updated = int(cur.rowcount or 0) > 0
            await conn.commit()
            return updated

    async def delete_watchlist_item(self, item_id: int) -> bool:
        """Permanently delete a watchlist item by ID."""
        async with self._lock:
            conn = self._require_conn()
            async with conn.execute(
                "DELETE FROM watchlist WHERE id = ?", (int(item_id),)
            ) as cur:
                deleted = int(cur.rowcount or 0) > 0
            await conn.commit()
            return deleted

    # ------------------------------------------------------------------
    # Watch Taste Tracking, UP Skip Filter & 24h Frequency Counts
    # ------------------------------------------------------------------

    async def record_watch_taste(
        self,
        media_key: str,
        *,
        platform: str = "bilibili",
        tname: str = "",
        up_mid: str = "",
        up_name: str = "",
        title: str = "",
        self_score: float | None = None,
        source_tag: str = "",
        taste_reason: str = "",
        persona_affinity: str = "",
        watched_at: float | None = None,
    ) -> int:
        """Record a watched item's zone, creator, self_score, taste_reason, persona_affinity, and source_tag."""
        mkey, plat, _ = _split_media_key(media_key, platform)
        ts = self._clock() if watched_at is None else float(watched_at)
        clamped_score: float | None = None
        if self_score is not None and not isinstance(self_score, bool):
            try:
                num = float(self_score)
                if num == num:
                    clamped_score = round(max(1.0, min(10.0, num)), 2)
            except (TypeError, ValueError):
                clamped_score = None
        cleaned_reason = " ".join(str(taste_reason or "").split()).strip()[:120]
        norm_affinity = normalize_persona_affinity(persona_affinity)
        cleaned_source = str(source_tag or "").strip()[:80]

        async with self._lock:
            conn = self._require_conn()
            if cleaned_source.lower().startswith("comment_context"):
                # Issue #21: social comment-context watches must not spam taste rows within 24h.
                async with conn.execute(
                    """
                    SELECT id FROM watch_taste
                    WHERE media_key = ? AND source_tag = ? AND watched_at >= ?
                    ORDER BY watched_at DESC
                    LIMIT 1
                    """,
                    (mkey, cleaned_source, ts - COMMENT_CONTEXT_TASTE_DEDUP_S),
                ) as cur:
                    dup_row = await cur.fetchone()
                if dup_row is not None:
                    return int(dup_row["id"] or 0)
            async with conn.execute(
                """
                INSERT INTO watch_taste (
                    media_key, platform, tname, up_mid, up_name, title,
                    self_score, source_tag, taste_reason, persona_affinity, watched_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    mkey,
                    plat,
                    str(tname or "").strip()[:60],
                    str(up_mid or "").strip()[:64],
                    str(up_name or "").strip()[:120],
                    str(title or "").strip()[:200],
                    clamped_score,
                    cleaned_source,
                    cleaned_reason,
                    norm_affinity,
                    ts,
                ),
            ) as cur:
                _lastrowid = int(cur.lastrowid or 0)
            await conn.commit()
            return int(_lastrowid or 0)

    async def get_owner_recommended_signals(self, days: int = 30) -> dict[str, Any]:
        """Aggregate owner-recommended (watchlist / owner comment @) taste signals for low-weight pick bias.

        Rows the role explicitly disliked (`persona_affinity='dislike'`) or scored `<= 4.0` are excluded,
        and public comment @ (`comment_context:public`) never contributes.
        """
        try:
            span_days = max(1, int(days))
        except (TypeError, ValueError):
            span_days = 30
        cutoff = self._clock() - span_days * 86_400.0
        placeholders = ",".join("?" for _ in OWNER_RECOMMENDED_SOURCES)
        async with self._lock:
            conn = self._require_conn()
            async with conn.execute(
                f"""
                SELECT media_key, platform, tname, up_mid, up_name, title,
                       self_score, source_tag, persona_affinity, watched_at
                FROM watch_taste
                WHERE watched_at >= ?
                  AND source_tag IN ({placeholders})
                ORDER BY watched_at DESC
                """,
                (cutoff, *OWNER_RECOMMENDED_SOURCES),
            ) as cur:
                rows = await cur.fetchall()

        owner_ups: set[str] = set()
        owner_up_mids: set[str] = set()
        owner_zones: set[str] = set()
        owner_keywords: set[str] = set()
        recent_titles: list[str] = []
        seen_media: set[str] = set()
        count = 0
        for r in rows:
            aff = normalize_persona_affinity(r["persona_affinity"])
            if aff == "dislike":
                continue
            score_raw = r["self_score"]
            if score_raw is not None:
                try:
                    score_val = float(score_raw)
                except (TypeError, ValueError):
                    score_val = 0.0
                if 0.0 < score_val <= 4.0:
                    continue
            mkey = str(r["media_key"] or "")
            if mkey in seen_media:
                continue
            seen_media.add(mkey)
            count += 1
            up_name = str(r["up_name"] or "").strip()
            up_mid = str(r["up_mid"] or "").strip()
            zone = str(r["tname"] or "").strip()
            title = str(r["title"] or "").strip()
            if up_name:
                owner_ups.add(up_name)
            if up_mid:
                owner_up_mids.add(up_mid)
            if zone:
                owner_zones.add(zone)
            if title:
                if len(recent_titles) < 10:
                    recent_titles.append(title[:80])
                for kw in _extract_owner_keywords(title):
                    if len(owner_keywords) >= _OWNER_KEYWORD_LIMIT:
                        break
                    owner_keywords.add(kw)
        return {
            "owner_ups": owner_ups,
            "owner_up_mids": owner_up_mids,
            "owner_zones": owner_zones,
            "owner_keywords": owner_keywords,
            "recent_titles": recent_titles,
            "count": count,
        }

    async def get_recent_taste_summary(self, days: int = 7) -> dict[str, Any]:
        """Summarize recent watch zones, average scores, persona affinities, liked/disliked zones, taste reasons, and items."""
        now = self._clock()
        cutoff = now - max(1, int(days)) * 86_400.0
        async with self._lock:
            conn = self._require_conn()
            async with conn.execute(
                """
                SELECT media_key, platform, tname, up_mid, up_name, title,
                       self_score, source_tag, taste_reason, persona_affinity, watched_at
                FROM watch_taste
                WHERE watched_at >= ?
                ORDER BY watched_at DESC
                """,
                (cutoff,),
            ) as cur:
                rows = await cur.fetchall()

        zone_buckets: dict[str, dict[str, Any]] = {}
        all_scores: list[float] = []
        recent_items: list[dict[str, Any]] = []
        recent_reasons: list[str] = []
        seen_reasons: set[str] = set()
        affinity_counts: dict[str, int] = {
            "love": 0,
            "like": 0,
            "neutral": 0,
            "dislike": 0,
        }
        persona_aligned_count = 0

        for r in rows:
            score = float(r["self_score"]) if r["self_score"] is not None else None
            if score is not None:
                all_scores.append(score)
            aff = normalize_persona_affinity(r["persona_affinity"])
            if aff:
                affinity_counts[aff] += 1
                persona_aligned_count += 1
            zone = str(r["tname"] or "").strip() or (
                "抖音" if str(r["platform"] or "") == "douyin" else "未分区"
            )
            bucket = zone_buckets.setdefault(
                zone,
                {
                    "count": 0,
                    "scores": [],
                    "affinities": {"love": 0, "like": 0, "neutral": 0, "dislike": 0},
                },
            )
            bucket["count"] += 1
            if score is not None:
                bucket["scores"].append(score)
            if aff:
                bucket["affinities"][aff] += 1
            t_reason = str(r["taste_reason"] or "").strip()[:120]
            if t_reason and t_reason not in seen_reasons and len(recent_reasons) < 10:
                seen_reasons.add(t_reason)
                recent_reasons.append(t_reason)

            if len(recent_items) < 15:
                recent_items.append(
                    {
                        "media_key": str(r["media_key"]),
                        "platform": str(r["platform"]),
                        "tname": str(r["tname"] or ""),
                        "up_mid": str(r["up_mid"] or ""),
                        "up_name": str(r["up_name"] or ""),
                        "title": str(r["title"] or ""),
                        "self_score": score,
                        "source_tag": str(r["source_tag"] or ""),
                        "taste_reason": t_reason,
                        "persona_affinity": aff,
                        "watched_at": float(r["watched_at"]),
                    }
                )

        zones: list[dict[str, Any]] = []
        liked: list[str] = []
        disliked: list[str] = []
        for tname, info in zone_buckets.items():
            scores = info["scores"]
            aff_map = info["affinities"]
            avg = round(sum(scores) / len(scores), 2) if scores else None
            zones.append(
                {
                    "tname": tname,
                    "count": int(info["count"]),
                    "scored_count": len(scores),
                    "avg_score": avg,
                    "affinity_counts": dict(aff_map),
                }
            )
            aff_total = sum(aff_map.values())
            pos_aff = aff_map["love"] + aff_map["like"]
            neg_aff = aff_map["dislike"]
            if aff_total > 0:
                if (
                    pos_aff > neg_aff
                    and pos_aff * 2 >= aff_total
                    and (avg is None or avg >= 5.5)
                ):
                    liked.append(tname)
                elif (
                    neg_aff > pos_aff
                    and neg_aff * 2 >= aff_total
                    and (avg is None or avg <= 7.0)
                ):
                    disliked.append(tname)
                elif avg is not None and pos_aff == 0 and neg_aff == 0:
                    if avg >= 7.5:
                        liked.append(tname)
                    elif avg <= 4.5:
                        disliked.append(tname)
            elif avg is not None:
                if avg >= 7.5:
                    liked.append(tname)
                elif avg <= 4.5:
                    disliked.append(tname)

        zones.sort(
            key=lambda z: (
                z["avg_score"] if z["avg_score"] is not None else -1.0,
                z["count"],
            ),
            reverse=True,
        )
        overall_avg = round(sum(all_scores) / len(all_scores), 2) if all_scores else None

        summary_text = ""
        if rows:
            head = (
                f"近{days}天看过{len(rows)}条（均分{overall_avg:.1f}）"
                if overall_avg is not None
                else f"近{days}天看过{len(rows)}条"
            )
            parts = [head]
            if liked:
                liked_bits = [
                    (
                        f"{z['tname']}({z['avg_score']:.1f}分/{z['count']}条)"
                        if z["avg_score"] is not None
                        else f"{z['tname']}({z['count']}条)"
                    )
                    for z in zones
                    if z["tname"] in liked
                ][:4]
                parts.append("偏爱：" + "、".join(liked_bits))
            if disliked:
                disliked_bits = [
                    (
                        f"{z['tname']}({z['avg_score']:.1f}分/{z['count']}条)"
                        if z["avg_score"] is not None
                        else f"{z['tname']}({z['count']}条)"
                    )
                    for z in zones
                    if z["tname"] in disliked
                ][:3]
                parts.append("兴致偏低：" + "、".join(disliked_bits))
            elif not liked and zones:
                top_bits = [f"{z['tname']}({z['count']}条)" for z in zones[:4]]
                parts.append("常看：" + "、".join(top_bits))
            summary_text = "；".join(parts)

        return {
            "days": int(days),
            "total_count": len(rows),
            "scored_count": len(all_scores),
            "avg_score": overall_avg,
            "affinity_counts": affinity_counts,
            "persona_aligned_count": persona_aligned_count,
            "zones": zones,
            "liked": liked,
            "disliked": disliked,
            "liked_zones": list(liked),
            "disliked_zones": list(disliked),
            "recent_items": recent_items,
            "recent_reasons": recent_reasons,
            "summary_text": summary_text,
        }

    async def get_skipped_ups(
        self,
        *,
        window_days: int = 14,
        min_videos: int = 3,
        max_avg: float = 4.0,
        skip_days: int = 30,
    ) -> dict[str, dict[str, Any]]:
        """Identify UPs to temporarily skip based on self-browsed low scores or high persona dislike ratio.

        Only counts self-browsed sources (`rcmd`/`popular`/`zone`/`search`/`feed`/`hot_search`),
        NEVER `watchlist`/`reactive`/`frequent_up`/`manual`.
        """
        now = self._clock()
        lookback_s = (max(1, int(skip_days)) + max(1, int(window_days))) * 86_400.0
        cutoff = now - lookback_s
        window_s = max(1, int(window_days)) * 86_400.0
        skip_s = max(1, int(skip_days)) * 86_400.0
        min_v = max(1, int(min_videos))

        async with self._lock:
            conn = self._require_conn()
            async with conn.execute(
                """
                SELECT up_mid, up_name, self_score, persona_affinity, source_tag, watched_at
                FROM watch_taste
                WHERE up_mid != ''
                  AND (self_score IS NOT NULL OR persona_affinity != '')
                  AND watched_at >= ?
                ORDER BY watched_at DESC
                """,
                (cutoff,),
            ) as cur:
                rows = await cur.fetchall()

        by_up: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            src = str(r["source_tag"] or "")
            if not _is_self_browsed_source(src):
                continue
            mid = str(r["up_mid"] or "").strip()
            if not mid:
                continue
            by_up.setdefault(mid, []).append(
                {
                    "up_name": str(r["up_name"] or ""),
                    "self_score": (
                        float(r["self_score"]) if r["self_score"] is not None else None
                    ),
                    "persona_affinity": normalize_persona_affinity(r["persona_affinity"]),
                    "watched_at": float(r["watched_at"]),
                }
            )

        skipped: dict[str, dict[str, Any]] = {}
        for mid, entries in by_up.items():
            # Entries are already sorted newest-first
            latest_ts = entries[0]["watched_at"]
            skip_until = latest_ts + skip_s
            if skip_until <= now:
                continue
            window_start = latest_ts - window_s
            in_window = [e for e in entries if e["watched_at"] >= window_start]
            if len(in_window) < min_v:
                continue
            scored_vals = [e["self_score"] for e in in_window if e["self_score"] is not None]
            avg_score: float | None = (
                (sum(scored_vals) / len(scored_vals)) if scored_vals else None
            )
            dislike_count = sum(1 for e in in_window if e["persona_affinity"] == "dislike")
            dislike_ratio = round(dislike_count / len(in_window), 4)
            score_triggered = (
                len(scored_vals) >= min_v
                and avg_score is not None
                and avg_score <= float(max_avg)
            )
            dislike_triggered = dislike_count * 3 >= len(in_window) * 2
            if score_triggered or dislike_triggered:
                if score_triggered and dislike_triggered:
                    skip_reason = "low_score_and_persona_dislike"
                elif score_triggered:
                    skip_reason = "low_score"
                else:
                    skip_reason = "persona_dislike"
                skipped[mid] = {
                    "up_mid": mid,
                    "up_name": next((e["up_name"] for e in in_window if e["up_name"]), ""),
                    "count": len(in_window),
                    "avg_score": round(avg_score, 2) if avg_score is not None else None,
                    "dislike_count": dislike_count,
                    "dislike_ratio": dislike_ratio,
                    "skip_reason": skip_reason,
                    "last_watched_at": latest_ts,
                    "skip_until": skip_until,
                }
        return skipped

    async def get_recent_up_counts(self, hours: int = 24) -> dict[str, int]:
        """Count how many times each UP (`up_mid`) was watched in the last `hours` hours."""
        now = self._clock()
        cutoff = now - max(1, int(hours)) * 3600.0
        async with self._lock:
            conn = self._require_conn()
            async with conn.execute(
                """
                SELECT up_mid, COUNT(*) AS cnt
                FROM watch_taste
                WHERE up_mid != '' AND watched_at >= ?
                GROUP BY up_mid
                """,
                (cutoff,),
            ) as cur:
                rows = await cur.fetchall()
        return {str(r["up_mid"]): int(r["cnt"]) for r in rows if str(r["up_mid"]).strip()}

    # ------------------------------------------------------------------
    # Relevance-Gated Watch Recall (CJK 2-gram + Word Overlap)
    # ------------------------------------------------------------------

    async def query_relevant_watches(
        self,
        query_text: str,
        *,
        hours: int = 72,
        min_score: float = 0.28,
        limit: int = 2,
        exclude_media_keys: set[str] | None = None,
        self_browsed_only: bool = True,
        min_age_seconds: float = 0.0,
    ) -> list[dict[str, Any]]:
        """Find recent watched videos relevant to `query_text` via lightweight token overlap."""
        q = str(query_text or "").strip()
        if not q or limit <= 0:
            return []
        q_tokens = _extract_match_tokens(q)
        if not q_tokens:
            return []

        now = self._clock()
        cutoff = now - max(1, int(hours)) * 3600.0
        max_ts = now - max(0.0, float(min_age_seconds))
        excluded = exclude_media_keys or set()

        async with self._lock:
            conn = self._require_conn()
            async with conn.execute(
                """
                SELECT media_key, platform, media_id, state, source_channel,
                       author_name, title, desc, digest_json, updated_at
                FROM videos
                WHERE state IN ('watched', 'shared')
                  AND updated_at >= ?
                  AND updated_at <= ?
                ORDER BY updated_at DESC
                LIMIT 80
                """,
                (cutoff, max_ts),
            ) as cur:
                rows = await cur.fetchall()

        scored: list[tuple[float, float, dict[str, Any]]] = []
        for r in rows:
            mkey = str(r["media_key"] or "")
            if mkey in excluded:
                continue
            src = str(r["source_channel"] or "").strip().lower()
            if self_browsed_only and not (
                src.startswith("proactive") or _is_self_browsed_source(src)
            ):
                continue

            title = str(r["title"] or r["desc"] or "")
            author = str(r["author_name"] or "")
            summary = ""
            impression = ""
            tname = ""
            tags: list[str] = []
            raw_digest = r["digest_json"]
            if raw_digest:
                try:
                    d_obj = json.loads(str(raw_digest))
                    if isinstance(d_obj, dict):
                        summary = str(d_obj.get("summary") or "")
                        impression = str(d_obj.get("impression") or "")
                        tname = str(d_obj.get("tname") or "")
                        title = title or str(d_obj.get("title_or_desc") or "")
                        author = author or str(d_obj.get("author_name") or "")
                        raw_tags = d_obj.get("tags") or []
                        if isinstance(raw_tags, list):
                            tags = [str(t) for t in raw_tags if t]
                except (json.JSONDecodeError, TypeError, ValueError):
                    pass

            doc_text = " ".join(
                bit for bit in (title, summary, impression, tname, author, " ".join(tags)) if bit
            )
            score = compute_text_relevance(q, doc_text)
            if score < float(min_score):
                continue

            updated_at = float(r["updated_at"])
            scored.append(
                (
                    score,
                    updated_at,
                    {
                        "media_key": mkey,
                        "platform": str(r["platform"] or "douyin"),
                        "media_id": str(r["media_id"] or ""),
                        "state": str(r["state"] or "watched"),
                        "source_channel": src,
                        "title": title,
                        "author_name": author,
                        "summary": summary,
                        "impression": impression,
                        "tname": tname,
                        "tags": tags,
                        "digest_json": raw_digest,
                        "updated_at": updated_at,
                        "relevance_score": score,
                    },
                )
            )

        scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return [item[2] for item in scored[: max(1, int(limit))]]

    # ------------------------------------------------------------------
    # Bilibili Comment @ / Reply Interaction Ledger (rpid dedup & cap)
    # ------------------------------------------------------------------

    async def is_comment_handled(self, rpid: int | str) -> bool:
        """Return True if a Bilibili comment `rpid` has already been handled/replied/skipped."""
        try:
            rpid_int = int(rpid)
        except (TypeError, ValueError):
            return False
        if rpid_int <= 0:
            return False
        async with self._lock:
            conn = self._require_conn()
            async with conn.execute(
                "SELECT 1 FROM replied_comments WHERE rpid = ? LIMIT 1",
                (rpid_int,),
            ) as cur:
                return (await cur.fetchone()) is not None

    async def record_comment_interaction(
        self,
        rpid: int | str,
        *,
        feed_kind: str = "at",
        oid: int = 0,
        bvid: str = "",
        sender_mid: str = "",
        sender_name: str = "",
        incoming_text: str = "",
        reply_text: str = "",
        decision: str = "reply",
        reason: str = "",
        companion_umo: str = "",
        bound_user_label: str = "",
        provider_used: str = "",
        reply_type: int = 1,
        root_rpid: int = 0,
        posted_rpid: int = 0,
        visibility_status: str = "",
        remote_state: int | None = None,
        visibility_checked_at: float = 0.0,
        visibility_detail: str = "",
        created_at: float | None = None,
    ) -> bool:
        """Persist a handled Bilibili comment interaction keyed by unique `rpid`."""
        try:
            rpid_int = int(rpid)
        except (TypeError, ValueError):
            return False
        if rpid_int <= 0:
            return False
        ts = self._clock() if created_at is None else float(created_at)
        norm_kind = "reply" if str(feed_kind or "").strip().lower() == "reply" else "at"
        norm_dec = str(decision or "reply").strip().lower()[:32] or "reply"
        cleaned_umo = str(companion_umo or "").strip()[:160]
        cleaned_label = str(bound_user_label or "").strip()[:80]
        cleaned_prov = str(provider_used or "").strip()[:160]
        try:
            eff_reply_type = max(1, int(reply_type or 1))
        except (TypeError, ValueError):
            eff_reply_type = 1
        try:
            eff_root_rpid = max(0, int(root_rpid or 0))
        except (TypeError, ValueError):
            eff_root_rpid = 0
        try:
            eff_posted_rpid = max(0, int(posted_rpid or 0))
        except (TypeError, ValueError):
            eff_posted_rpid = 0
        cleaned_vis = str(visibility_status or "").strip().lower()[:32]
        eff_remote_state: int | None = None
        if remote_state is not None and not isinstance(remote_state, bool):
            try:
                eff_remote_state = int(remote_state)
            except (TypeError, ValueError):
                eff_remote_state = None
        try:
            eff_checked_at = max(0.0, float(visibility_checked_at or 0.0))
        except (TypeError, ValueError):
            eff_checked_at = 0.0
        cleaned_detail = str(visibility_detail or "").strip()[:240]

        async with self._lock:
            conn = self._require_conn()
            async with conn.execute(
                """
                INSERT INTO replied_comments (
                    rpid, feed_kind, oid, bvid, sender_mid, sender_name,
                    incoming_text, reply_text, decision, reason,
                    companion_umo, bound_user_label, provider_used,
                    reply_type, root_rpid, posted_rpid,
                    visibility_status, remote_state, visibility_checked_at, visibility_detail,
                    created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(rpid) DO UPDATE SET
                    reply_text = CASE WHEN excluded.reply_text != '' THEN excluded.reply_text ELSE replied_comments.reply_text END,
                    decision = excluded.decision,
                    reason = excluded.reason,
                    companion_umo = CASE WHEN excluded.companion_umo != '' THEN excluded.companion_umo ELSE replied_comments.companion_umo END,
                    bound_user_label = CASE WHEN excluded.bound_user_label != '' THEN excluded.bound_user_label ELSE replied_comments.bound_user_label END,
                    provider_used = CASE WHEN excluded.provider_used != '' THEN excluded.provider_used ELSE replied_comments.provider_used END,
                    reply_type = CASE WHEN excluded.reply_type > 0 THEN excluded.reply_type ELSE replied_comments.reply_type END,
                    root_rpid = CASE WHEN excluded.root_rpid > 0 THEN excluded.root_rpid ELSE replied_comments.root_rpid END,
                    posted_rpid = CASE WHEN excluded.posted_rpid > 0 THEN excluded.posted_rpid ELSE replied_comments.posted_rpid END,
                    visibility_status = CASE WHEN excluded.visibility_status != '' THEN excluded.visibility_status ELSE replied_comments.visibility_status END,
                    remote_state = CASE WHEN excluded.remote_state IS NOT NULL THEN excluded.remote_state ELSE replied_comments.remote_state END,
                    visibility_checked_at = CASE WHEN excluded.visibility_checked_at > 0 THEN excluded.visibility_checked_at ELSE replied_comments.visibility_checked_at END,
                    visibility_detail = CASE WHEN excluded.visibility_detail != '' THEN excluded.visibility_detail ELSE replied_comments.visibility_detail END
                """,
                (
                    rpid_int,
                    norm_kind,
                    max(0, int(oid or 0)),
                    str(bvid or "").strip()[:32],
                    str(sender_mid or "").strip()[:64],
                    str(sender_name or "").strip()[:120],
                    str(incoming_text or "").strip()[:400],
                    str(reply_text or "").strip()[:400],
                    norm_dec,
                    str(reason or "").strip()[:240],
                    cleaned_umo,
                    cleaned_label,
                    cleaned_prov,
                    eff_reply_type,
                    eff_root_rpid,
                    eff_posted_rpid,
                    cleaned_vis,
                    eff_remote_state,
                    eff_checked_at,
                    cleaned_detail,
                    ts,
                ),
            ):
                pass
            await conn.commit()
        return True

    record_replied_comment = record_comment_interaction

    async def count_comment_replies_today(self, *, date_str: str | None = None) -> int:
        """Count actually posted comment replies (`decision = 'reply'`) for today (local Asia/Shanghai day)."""
        day = str(date_str or self._date_fn()).strip()
        tz = _local_tzinfo()
        try:
            dt = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=tz)
            day_start = dt.timestamp()
            day_end = (dt + timedelta(days=1)).timestamp()
        except ValueError:
            now = self._clock()
            day_start = now - 86_400.0
            day_end = now + 1.0
        async with self._lock:
            conn = self._require_conn()
            async with conn.execute(
                """
                SELECT COUNT(*) AS cnt
                FROM replied_comments
                WHERE decision = 'reply'
                  AND created_at >= ?
                  AND created_at < ?
                """,
                (day_start, day_end),
            ) as cur:
                row = await cur.fetchone()
        return int(row["cnt"]) if row is not None else 0

    @staticmethod
    def _row_to_comment_interaction(r: Mapping[str, Any]) -> dict[str, Any]:
        raw_state = r["remote_state"]
        remote_state: int | None = None
        if raw_state is not None and not isinstance(raw_state, bool):
            try:
                remote_state = int(raw_state)
            except (TypeError, ValueError):
                remote_state = None
        return {
            "rpid": int(r["rpid"]),
            "feed_kind": str(r["feed_kind"]),
            "oid": int(r["oid"]),
            "bvid": str(r["bvid"]),
            "sender_mid": str(r["sender_mid"]),
            "sender_name": str(r["sender_name"]),
            "incoming_text": str(r["incoming_text"]),
            "reply_text": str(r["reply_text"]),
            "decision": str(r["decision"]),
            "reason": str(r["reason"]),
            "companion_umo": str(r["companion_umo"] or ""),
            "bound_user_label": str(r["bound_user_label"] or ""),
            "provider_used": str(r["provider_used"] or ""),
            "reply_type": int(r["reply_type"] if r["reply_type"] is not None else 1),
            "root_rpid": int(r["root_rpid"] or 0),
            "posted_rpid": int(r["posted_rpid"] or 0),
            "visibility_status": str(r["visibility_status"] or ""),
            "remote_state": remote_state,
            "visibility_checked_at": float(r["visibility_checked_at"] or 0.0),
            "visibility_detail": str(r["visibility_detail"] or ""),
            "created_at": float(r["created_at"]),
        }

    async def list_comment_interactions(self, limit: int = 30) -> list[dict[str, Any]]:
        """Return recent Bilibili comment @/reply interaction records (newest first)."""
        async with self._lock:
            conn = self._require_conn()
            async with conn.execute(
                """
                SELECT rpid, feed_kind, oid, bvid, sender_mid, sender_name,
                       incoming_text, reply_text, decision, reason,
                       companion_umo, bound_user_label, provider_used,
                       reply_type, root_rpid, posted_rpid,
                       visibility_status, remote_state, visibility_checked_at, visibility_detail,
                       created_at
                FROM replied_comments
                ORDER BY created_at DESC, rpid DESC
                LIMIT ?
                """,
                (max(1, int(limit)),),
            ) as cur:
                rows = await cur.fetchall()
        return [self._row_to_comment_interaction(r) for r in rows]

    list_replied_comments = list_comment_interactions

    async def get_comment_interaction(
        self,
        rpid: int | str,
        *,
        platform: str = "",
    ) -> dict[str, Any] | None:
        """Fetch a single Bilibili comment interaction row by source `rpid`."""
        plat = str(platform or "").strip().lower()
        if plat and plat != "bilibili":
            return None
        try:
            rpid_int = int(rpid)
        except (TypeError, ValueError):
            return None
        if rpid_int <= 0:
            return None
        async with self._lock:
            conn = self._require_conn()
            async with conn.execute(
                """
                SELECT rpid, feed_kind, oid, bvid, sender_mid, sender_name,
                       incoming_text, reply_text, decision, reason,
                       companion_umo, bound_user_label, provider_used,
                       reply_type, root_rpid, posted_rpid,
                       visibility_status, remote_state, visibility_checked_at, visibility_detail,
                       created_at
                FROM replied_comments
                WHERE rpid = ?
                LIMIT 1
                """,
                (rpid_int,),
            ) as cur:
                row = await cur.fetchone()
        return self._row_to_comment_interaction(row) if row is not None else None

    async def update_comment_interaction_visibility(
        self,
        rpid: int | str,
        *,
        visibility_status: str,
        remote_state: int | None = None,
        visibility_checked_at: float | None = None,
        visibility_detail: str = "",
        posted_rpid: int | None = None,
        root_rpid: int | None = None,
        platform: str = "",
    ) -> bool:
        """Update post-reply visibility columns on `replied_comments` (isolated from `comment_verifications`)."""
        plat = str(platform or "").strip().lower()
        if plat and plat != "bilibili":
            return False
        try:
            rpid_int = int(rpid)
        except (TypeError, ValueError):
            return False
        if rpid_int <= 0:
            return False

        eff_vis = str(visibility_status or "").strip().lower()[:32]
        eff_state: int | None = None
        if remote_state is not None and not isinstance(remote_state, bool):
            try:
                eff_state = int(remote_state)
            except (TypeError, ValueError):
                eff_state = None
        eff_checked = (
            float(self._clock())
            if visibility_checked_at is None
            else max(0.0, float(visibility_checked_at))
        )
        eff_detail = str(visibility_detail or "").strip()[:240]
        eff_posted = (
            max(0, int(posted_rpid))
            if (posted_rpid is not None and not isinstance(posted_rpid, bool))
            else 0
        )
        eff_root = (
            max(0, int(root_rpid))
            if (root_rpid is not None and not isinstance(root_rpid, bool))
            else 0
        )

        async with self._lock:
            conn = self._require_conn()
            async with conn.execute(
                """
                UPDATE replied_comments
                SET visibility_status = ?,
                    remote_state = ?,
                    visibility_checked_at = ?,
                    visibility_detail = ?,
                    posted_rpid = CASE WHEN ? > 0 THEN ? ELSE posted_rpid END,
                    root_rpid = CASE WHEN ? > 0 THEN ? ELSE root_rpid END
                WHERE rpid = ?
                """,
                (
                    eff_vis,
                    eff_state,
                    eff_checked,
                    eff_detail,
                    eff_posted,
                    eff_posted,
                    eff_root,
                    eff_root,
                    rpid_int,
                ),
            ) as cur:
                updated = int(cur.rowcount or 0) > 0
            await conn.commit()
        return updated

    # ------------------------------------------------------------------
    # Douyin Comment @ / Reply Interaction Ledger (Issue #22, opaque string cid)
    # ------------------------------------------------------------------

    @staticmethod
    def _norm_douyin_cid(cid: Any) -> str:
        if cid is None or isinstance(cid, bool):
            return ""
        text = str(cid).strip()
        if not text or text in ("0", "None", "null"):
            return ""
        return text[:64]

    async def is_douyin_comment_handled(self, cid: str) -> bool:
        """Return True if a Douyin comment `cid` has already been handled/replied/skipped."""
        key = self._norm_douyin_cid(cid)
        if not key:
            return False
        async with self._lock:
            conn = self._require_conn()
            async with conn.execute(
                "SELECT 1 FROM douyin_replied_comments WHERE cid = ? LIMIT 1",
                (key,),
            ) as cur:
                return (await cur.fetchone()) is not None

    async def record_douyin_comment_interaction(
        self,
        cid: str,
        *,
        notice_id: str = "",
        feed_kind: str = "at",
        aweme_id: str = "",
        root_cid: str = "",
        sender_uid: str = "",
        sender_sec_uid: str = "",
        sender_name: str = "",
        incoming_text: str = "",
        reply_text: str = "",
        decision: str = "reply",
        reason: str = "",
        companion_umo: str = "",
        bound_user_label: str = "",
        provider_used: str = "",
        created_at: float | None = None,
        **_ignored: Any,
    ) -> bool:
        """Persist a handled Douyin comment interaction keyed by opaque string `cid`."""
        key = self._norm_douyin_cid(cid)
        if not key:
            return False
        ts = self._clock() if created_at is None else float(created_at)
        norm_kind = "reply" if str(feed_kind or "").strip().lower() == "reply" else "at"
        norm_dec = str(decision or "reply").strip().lower()[:32] or "reply"
        async with self._lock:
            conn = self._require_conn()
            async with conn.execute(
                """
                INSERT INTO douyin_replied_comments (
                    cid, notice_id, feed_kind, aweme_id, root_cid,
                    sender_uid, sender_sec_uid, sender_name,
                    incoming_text, reply_text, decision, reason,
                    companion_umo, bound_user_label, provider_used, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(cid) DO UPDATE SET
                    reply_text = CASE WHEN excluded.reply_text != '' THEN excluded.reply_text ELSE douyin_replied_comments.reply_text END,
                    decision = excluded.decision,
                    reason = excluded.reason,
                    companion_umo = CASE WHEN excluded.companion_umo != '' THEN excluded.companion_umo ELSE douyin_replied_comments.companion_umo END,
                    bound_user_label = CASE WHEN excluded.bound_user_label != '' THEN excluded.bound_user_label ELSE douyin_replied_comments.bound_user_label END,
                    provider_used = CASE WHEN excluded.provider_used != '' THEN excluded.provider_used ELSE douyin_replied_comments.provider_used END
                """,
                (
                    key,
                    str(notice_id or "").strip()[:64],
                    norm_kind,
                    str(aweme_id or "").strip()[:32],
                    str(root_cid or "").strip()[:64],
                    str(sender_uid or "").strip()[:64],
                    str(sender_sec_uid or "").strip()[:128],
                    str(sender_name or "").strip()[:120],
                    str(incoming_text or "").strip()[:400],
                    str(reply_text or "").strip()[:400],
                    norm_dec,
                    str(reason or "").strip()[:240],
                    str(companion_umo or "").strip()[:160],
                    str(bound_user_label or "").strip()[:80],
                    str(provider_used or "").strip()[:160],
                    ts,
                ),
            ):
                pass
            await conn.commit()
        return True

    async def count_douyin_comment_replies_today(self, *, date_str: str | None = None) -> int:
        """Count actually posted Douyin comment replies (`decision = 'reply'`) for today (Asia/Shanghai)."""
        day = str(date_str or self._date_fn()).strip()
        tz = _local_tzinfo()
        try:
            dt = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=tz)
            day_start = dt.timestamp()
            day_end = (dt + timedelta(days=1)).timestamp()
        except ValueError:
            now = self._clock()
            day_start = now - 86_400.0
            day_end = now + 1.0
        async with self._lock:
            conn = self._require_conn()
            async with conn.execute(
                """
                SELECT COUNT(*) AS cnt
                FROM douyin_replied_comments
                WHERE decision = 'reply'
                  AND created_at >= ?
                  AND created_at < ?
                """,
                (day_start, day_end),
            ) as cur:
                row = await cur.fetchone()
        return int(row["cnt"]) if row is not None else 0

    async def list_douyin_comment_interactions(self, limit: int = 20) -> list[dict[str, Any]]:
        """Return recent Douyin comment @/reply interaction records (newest first)."""
        try:
            lim = max(1, min(200, int(limit)))
        except (TypeError, ValueError):
            lim = 20
        async with self._lock:
            conn = self._require_conn()
            async with conn.execute(
                """
                SELECT cid, notice_id, feed_kind, aweme_id, root_cid,
                       sender_uid, sender_sec_uid, sender_name,
                       incoming_text, reply_text, decision, reason,
                       companion_umo, bound_user_label, provider_used, created_at
                FROM douyin_replied_comments
                ORDER BY created_at DESC, cid DESC
                LIMIT ?
                """,
                (lim,),
            ) as cur:
                rows = await cur.fetchall()
        return [
            {
                "platform": "douyin",
                "cid": str(r["cid"]),
                "notice_id": str(r["notice_id"] or ""),
                "feed_kind": str(r["feed_kind"] or "at"),
                "aweme_id": str(r["aweme_id"] or ""),
                "root_cid": str(r["root_cid"] or ""),
                "sender_uid": str(r["sender_uid"] or ""),
                "sender_sec_uid": str(r["sender_sec_uid"] or ""),
                "sender_name": str(r["sender_name"] or ""),
                "incoming_text": str(r["incoming_text"] or ""),
                "reply_text": str(r["reply_text"] or ""),
                "decision": str(r["decision"] or ""),
                "reason": str(r["reason"] or ""),
                "companion_umo": str(r["companion_umo"] or ""),
                "bound_user_label": str(r["bound_user_label"] or ""),
                "provider_used": str(r["provider_used"] or ""),
                "created_at": float(r["created_at"]),
            }
            for r in rows
        ]

    # ------------------------------------------------------------------
    # Dual-Gate Audit Log & Rejected Video Retention / Restore (Issue #2)
    # ------------------------------------------------------------------

    async def record_gate_audit(
        self,
        media_key: str,
        *,
        gate: str,
        decision: str,
        reason: str,
        inputs: Mapping[str, Any] | None = None,
        created_at: float | None = None,
    ) -> int:
        """Append an auditable gate decision record into `gate_audit`."""
        async with self._lock:
            conn = self._require_conn()
            row_id = await self._insert_gate_audit_locked(
                conn,
                media_key=media_key,
                gate=gate,
                decision=decision,
                reason=reason,
                inputs=inputs,
                created_at=created_at,
            )
            await conn.commit()
            return row_id

    async def list_gate_audit(
        self,
        *,
        media_key: str = "",
        gate: str = "",
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """List recent dual-gate audit records (newest first)."""
        async with self._lock:
            conn = self._require_conn()
            clauses: list[str] = []
            params: list[Any] = []
            if media_key.strip():
                clauses.append("media_key = ?")
                params.append(media_key.strip())
            if gate.strip():
                clauses.append("gate = ?")
                params.append(gate.strip())
            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            params.append(max(1, int(limit)))
            async with conn.execute(
                f"""
                SELECT id, media_key, gate, decision, reason, inputs_json, created_at
                FROM gate_audit
                {where}
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                tuple(params),
            ) as cur:
                rows = await cur.fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            parsed_inputs: dict[str, Any] = {}
            raw_in = str(r["inputs_json"] or "{}")
            try:
                decoded = json.loads(raw_in)
                if isinstance(decoded, Mapping):
                    parsed_inputs = dict(decoded)
            except (json.JSONDecodeError, TypeError, ValueError):
                parsed_inputs = {}
            out.append(
                {
                    "id": int(r["id"]),
                    "media_key": str(r["media_key"]),
                    "gate": str(r["gate"]),
                    "decision": str(r["decision"]),
                    "reason": str(r["reason"]),
                    "inputs": parsed_inputs,
                    "inputs_json": raw_in,
                    "created_at": float(r["created_at"]),
                }
            )
        return out

    async def list_rejected_videos(self, *, limit: int = 50) -> list[dict[str, Any]]:
        """Return retained gate-rejected videos (`state='skipped' AND last_error LIKE 'gate_rejected:%'`)."""
        async with self._lock:
            conn = self._require_conn()
            async with conn.execute(
                """
                SELECT * FROM videos
                WHERE state = 'skipped' AND last_error LIKE 'gate_rejected:%'
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (max(1, int(limit)),),
            ) as cur:
                rows = await cur.fetchall()
        items: list[dict[str, Any]] = []
        for r in rows:
            summary = ""
            self_score: float | None = None
            taste_reason = ""
            if r["digest_json"]:
                try:
                    d_obj = json.loads(str(r["digest_json"]))
                    if isinstance(d_obj, Mapping):
                        summary = str(d_obj.get("summary") or "")
                        taste_reason = str(d_obj.get("taste_reason") or "")
                        if d_obj.get("self_score") is not None:
                            self_score = float(d_obj["self_score"])
                except (json.JSONDecodeError, TypeError, ValueError):
                    pass
            last_err = str(r["last_error"] or "")
            items.append(
                {
                    "media_key": str(r["media_key"]),
                    "platform": str(r["platform"]),
                    "media_id": str(r["media_id"]),
                    "title": str(r["title"] or r["desc"] or ""),
                    "author": str(r["author_name"] or ""),
                    "summary": summary,
                    "self_score": self_score,
                    "taste_reason": taste_reason,
                    "mode_used": str(r["mode_used"] or ""),
                    "share_url": str(r["share_url"] or ""),
                    "reject_reason": last_err[len("gate_rejected:") :]
                    if last_err.startswith("gate_rejected:")
                    else last_err,
                    "last_error": last_err,
                    "updated_at": float(r["updated_at"]),
                }
            )
        return items

    async def restore_rejected_video(
        self,
        media_key_or_id: str,
        *,
        platform: str | None = None,
    ) -> dict[str, Any] | None:
        """Restore a retained gate-rejected video to `state='watched'`, re-index FTS5, and log audit."""
        mkey, _, _ = _split_media_key(media_key_or_id, platform)
        now = self._clock()
        async with self._lock:
            conn = self._require_conn()
            async with conn.execute("SELECT * FROM videos WHERE media_key = ?", (mkey,)) as cur:
                row = await cur.fetchone()
            if row is None:
                return None

            raw_digest = row["digest_json"]
            updated_digest_json = raw_digest
            self_score: float | None = None
            if raw_digest:
                try:
                    d_obj = json.loads(str(raw_digest))
                    if isinstance(d_obj, dict):
                        d_obj["cacheable"] = True
                        d_obj["is_pure_ad"] = False
                        if d_obj.get("self_score") is not None:
                            try:
                                self_score = float(d_obj["self_score"])
                            except (TypeError, ValueError):
                                self_score = None
                        updated_digest_json = json.dumps(d_obj, ensure_ascii=False)
                except (json.JSONDecodeError, TypeError, ValueError):
                    pass

            importance = compute_video_importance(
                self_score=self_score,
                share_count=int(row["share_count"] or 0),
                pinned=bool(row["pinned"]),
                state="watched",
            )
            async with conn.execute(
                """
                UPDATE videos
                SET state = 'watched',
                    last_error = '',
                    digest_json = ?,
                    importance = ?,
                    updated_at = ?,
                    last_accessed_at = ?
                WHERE media_key = ?
                """,
                (updated_digest_json, importance, now, now, mkey),
            ):
                pass
            await self._sync_video_fts_locked(
                conn,
                media_key=mkey,
                title=str(row["title"] or ""),
                desc=str(row["desc"] or ""),
                author_name=str(row["author_name"] or ""),
                digest_json=updated_digest_json,
            )
            await self._insert_gate_audit_locked(
                conn,
                media_key=mkey,
                gate="store_write",
                decision="restored",
                reason="manual_restore",
                inputs={"previous_state": str(row["state"]), "previous_error": str(row["last_error"] or "")},
                created_at=now,
            )
            await conn.commit()
            async with conn.execute("SELECT * FROM videos WHERE media_key = ?", (mkey,)) as cur2:
                restored = await cur2.fetchone()
            return dict(restored) if restored is not None else None

    # ------------------------------------------------------------------
    # Full-Text CJK Search (FTS5 + Fallback) & Optional Embeddings (Issue #3)
    # ------------------------------------------------------------------

    async def save_video_embedding(
        self,
        media_key_or_id: str,
        vector: Sequence[float],
        *,
        platform: str | None = None,
    ) -> bool:
        """Persist a compact float32 embedding blob on an existing video row."""
        blob = pack_embedding(vector)
        if not blob:
            return False
        mkey, _, _ = _split_media_key(media_key_or_id, platform)
        async with self._lock:
            conn = self._require_conn()
            async with conn.execute(
                "UPDATE videos SET digest_embedding = ? WHERE media_key = ?",
                (blob, mkey),
            ) as cur:
                _rowcount = int(cur.rowcount or 0)
            await conn.commit()
            return int(_rowcount or 0) > 0

    @staticmethod
    def _row_to_search_item(
        row: Any,
        *,
        score: float,
        match_backend: str,
    ) -> dict[str, Any]:
        row_keys = set(row.keys()) if hasattr(row, "keys") else set()
        title = str(row["title"] or row["desc"] or "")
        author = str(row["author_name"] or "")
        share_url = str(row["share_url"] or "")
        mode_used = str(row["mode_used"] or "") if "mode_used" in row_keys else ""
        cover_url = str(row["cover_url"] or "") if "cover_url" in row_keys else ""
        source_channel = str(row["source_channel"] or "") if "source_channel" in row_keys else ""
        last_error = str(row["last_error"] or "") if "last_error" in row_keys else ""
        summary = ""
        impression = ""
        taste_reason = ""
        persona_affinity = ""
        tname = ""
        duration_s = 0.0
        self_score: float | None = None
        duration_s = 0.0
        tags: list[str] = []
        notable_comments: list[str] = []
        timeline: list[dict[str, Any]] = []
        visual_highlights: list[str] = []
        spoken_points: list[str] = []

        raw_d = row["digest_json"]
        if raw_d:
            try:
                d_obj = json.loads(str(raw_d))
                if isinstance(d_obj, Mapping):
                    title = title or str(d_obj.get("title_or_desc") or "")
                    author = author or str(d_obj.get("author_name") or "")
                    share_url = share_url or str(d_obj.get("share_url") or "")
                    mode_used = mode_used or str(d_obj.get("mode_used") or "")
                    cover_url = cover_url or str(d_obj.get("cover_url") or "")
                    source_channel = source_channel or str(d_obj.get("source_tag") or "")
                    summary = str(d_obj.get("summary") or "")
                    impression = str(d_obj.get("impression") or "")
                    taste_reason = str(d_obj.get("taste_reason") or "")
                    persona_affinity = normalize_persona_affinity(d_obj.get("persona_affinity"))
                    tname = str(d_obj.get("tname") or "")
                    try:
                        duration_s = max(0.0, float(d_obj.get("duration_s") or 0.0))
                    except (TypeError, ValueError):
                        duration_s = 0.0
                    if d_obj.get("self_score") is not None:
                        try:
                            self_score = float(d_obj["self_score"])
                        except (TypeError, ValueError):
                            self_score = None
                    if d_obj.get("duration_s") is not None:
                        try:
                            dur_val = float(d_obj["duration_s"])
                            if dur_val > 0 and dur_val == dur_val:
                                duration_s = round(dur_val, 1)
                        except (TypeError, ValueError):
                            duration_s = 0.0
                    if isinstance(d_obj.get("tags"), list):
                        tags = [str(t) for t in d_obj["tags"] if t]
                    if isinstance(d_obj.get("notable_comments"), list):
                        notable_comments = [str(c) for c in d_obj["notable_comments"] if c]
                    if isinstance(d_obj.get("timeline"), list):
                        timeline = [e for e in d_obj["timeline"][:10] if isinstance(e, dict)]
                    if isinstance(d_obj.get("visual_highlights"), list):
                        visual_highlights = [str(v) for v in d_obj["visual_highlights"][:8] if str(v).strip()]
                    if isinstance(d_obj.get("spoken_points"), list):
                        spoken_points = [str(v) for v in d_obj["spoken_points"][:8] if str(v).strip()]
            except (json.JSONDecodeError, TypeError, ValueError):
                pass

        return {
            "media_key": str(row["media_key"]),
            "platform": str(row["platform"]),
            "media_id": str(row["media_id"]),
            "state": str(row["state"]),
            "title": title,
            "author": author,
            "author_name": author,
            "duration_s": duration_s,
            "share_url": share_url,
            "cover_url": normalize_cover_url(cover_url),
            "source_channel": source_channel,
            "mode_used": mode_used,
            "summary": summary,
            "impression": impression,
            "tags": tags,
            "notable_comments": notable_comments,
            "timeline": timeline,
            "visual_highlights": visual_highlights,
            "spoken_points": spoken_points,
            "self_score": self_score,
            "taste_reason": taste_reason,
            "persona_affinity": persona_affinity,
            "tname": tname,
            "duration_s": duration_s,
            "last_error": last_error,
            "importance": float(row["importance"] or 0.0),
            "pinned": bool(row["pinned"] or 0),
            "share_count": int(row["share_count"] or 0) if "share_count" in row_keys else 0,
            "digest_version": int(row["digest_version"] or 1),
            "digest_checked_at": (
                float(row["digest_checked_at"])
                if row["digest_checked_at"] is not None
                else None
            ),
            "comment_verification_status": "",
            "comment_verification_rpid": 0,
            "comment_verification_sole_share": False,
            "created_at": float(row["created_at"]),
            "updated_at": float(row["updated_at"]),
            "score": round(float(score), 4),
            "match_backend": match_backend,
        }

    async def search_watched(
        self,
        query: str,
        *,
        top_k: int = 5,
        platform: str | None = None,
        states: tuple[str, ...] = ("watched", "shared"),
        use_embedding: bool = False,
        embed_fn: Callable[[str], Awaitable[Sequence[float] | None]] | None = None,
    ) -> list[dict[str, Any]]:
        """Search watched videos via SQLite FTS5 CJK tokens + fail-open fallback + optional embedding blend."""
        q = str(query or "").strip()
        k = max(1, int(top_k or 5))
        if not q:
            return []

        valid_states = tuple(s for s in states if s in VALID_VIDEO_STATES) or ("watched", "shared")
        plat_filter: str | None = None
        if platform and platform != "all":
            if platform not in VALID_PLATFORMS:
                raise ValueError(f"Invalid platform: {platform!r}")
            plat_filter = platform

        q_low = q.lower()
        q_tokens = _extract_fts_query_tokens(q)
        match_expr = _build_fts5_match_expr(q_tokens)

        state_placeholders = ",".join("?" for _ in valid_states)
        candidates: dict[str, tuple[Any, float, str]] = {}

        # Step 1 & Step 2: FTS5 primary path + fail-open fallback under self._lock
        async with self._lock:
            conn = self._require_conn()
            if self._fts5_enabled and match_expr:
                sql_params: list[Any] = [match_expr, *valid_states]
                plat_clause = ""
                if plat_filter is not None:
                    plat_clause = "AND v.platform = ?"
                    sql_params.append(plat_filter)
                sql_params.append(max(40, k * 8))
                try:
                    async with conn.execute(
                        f"""
                        SELECT v.*, bm25(videos_fts) AS fts_rank
                        FROM videos_fts
                        JOIN videos v ON v.media_key = videos_fts.media_key
                        WHERE videos_fts MATCH ?
                          AND v.state IN ({state_placeholders})
                          {plat_clause}
                        ORDER BY fts_rank ASC
                        LIMIT ?
                        """,
                        tuple(sql_params),
                    ) as cur:
                        fts_rows = await cur.fetchall()
                    for r in fts_rows:
                        mkey = str(r["media_key"])
                        bm25_raw = float(r["fts_rank"] or 0.0)
                        # SQLite bm25() returns negative numbers (more negative = stronger match)
                        bm25_norm = (
                            min(1.0, abs(bm25_raw) / (abs(bm25_raw) + 2.0))
                            if bm25_raw != 0.0
                            else 0.25
                        )
                        t_out, s_out, tags_out, comm_out, _ = _extract_digest_fields_for_fts(
                            title=str(r["title"] or ""),
                            desc=str(r["desc"] or ""),
                            author_name=str(r["author_name"] or ""),
                            digest_json=r["digest_json"],
                        )
                        doc_text = " ".join(b for b in (t_out, s_out, tags_out, comm_out) if b)
                        tok_rel = compute_text_relevance(q, doc_text)
                        exact_bonus = 0.35 if q_low in doc_text.lower() else 0.0
                        imp_bonus = min(0.15, float(r["importance"] or 0.0) * 0.08) + (
                            0.05 if bool(r["pinned"]) else 0.0
                        )
                        score = 0.55 * bm25_norm + 0.45 * tok_rel + exact_bonus + imp_bonus
                        candidates[mkey] = (r, score, "fts5")
                except sqlite3.OperationalError:
                    candidates.clear()

            # Step 2: Fail-open fallback (when FTS5 disabled/unavailable or yielded no hits)
            if not candidates:
                fb_params: list[Any] = [*valid_states]
                plat_clause = ""
                if plat_filter is not None:
                    plat_clause = "AND platform = ?"
                    fb_params.append(plat_filter)
                async with conn.execute(
                    f"""
                    SELECT * FROM videos
                    WHERE state IN ({state_placeholders})
                      {plat_clause}
                    ORDER BY pinned DESC, importance DESC, updated_at DESC
                    LIMIT 500
                    """,
                    tuple(fb_params),
                ) as cur_fb:
                    fb_rows = await cur_fb.fetchall()
                for r in fb_rows:
                    t_out, s_out, tags_out, comm_out, _ = _extract_digest_fields_for_fts(
                        title=str(r["title"] or ""),
                        desc=str(r["desc"] or ""),
                        author_name=str(r["author_name"] or ""),
                        digest_json=r["digest_json"],
                    )
                    doc_text = " ".join(
                        b
                        for b in (t_out, str(r["author_name"] or ""), s_out, tags_out, comm_out)
                        if b
                    )
                    tok_rel = compute_text_relevance(q, doc_text)
                    exact_hit = q_low in doc_text.lower()
                    if tok_rel <= 0.0 and not exact_hit:
                        continue
                    score = tok_rel + (0.45 if exact_hit else 0.0) + min(
                        0.15, float(r["importance"] or 0.0) * 0.08
                    )
                    candidates[str(r["media_key"])] = (r, score, "fallback_like")

        # Step 3: Optional fail-open embedding similarity blend (await embed_fn outside self._lock)
        if use_embedding and embed_fn is not None:
            q_vec: list[float] | None = None
            try:
                raw_vec = await embed_fn(q)
                if raw_vec:
                    q_vec = [float(x) for x in raw_vec]
            except Exception:
                q_vec = None

            if q_vec:
                emb_params: list[Any] = [*valid_states]
                plat_clause = ""
                if plat_filter is not None:
                    plat_clause = "AND platform = ?"
                    emb_params.append(plat_filter)
                async with self._lock:
                    conn = self._require_conn()
                    async with conn.execute(
                        f"""
                        SELECT * FROM videos
                        WHERE state IN ({state_placeholders})
                          {plat_clause}
                          AND digest_embedding IS NOT NULL
                        ORDER BY pinned DESC, importance DESC, updated_at DESC
                        LIMIT 300
                        """,
                        tuple(emb_params),
                    ) as cur_emb:
                        emb_rows = await cur_emb.fetchall()
                for r in emb_rows:
                    mkey = str(r["media_key"])
                    vec = unpack_embedding(r["digest_embedding"])
                    if not vec:
                        continue
                    cos = max(0.0, cosine_similarity(q_vec, vec))
                    if mkey in candidates:
                        prev_row, prev_score, prev_backend = candidates[mkey]
                        blended = 0.65 * prev_score + 0.35 * cos
                        candidates[mkey] = (prev_row, blended, f"{prev_backend}+embedding")
                    elif cos >= 0.35:
                        imp_bonus = min(0.12, float(r["importance"] or 0.0) * 0.06)
                        candidates[mkey] = (r, 0.55 * cos + imp_bonus, "embedding")

        ranked = sorted(
            candidates.values(),
            key=lambda item: (
                item[1],
                1 if bool(item[0]["pinned"]) else 0,
                float(item[0]["importance"] or 0.0),
                float(item[0]["updated_at"] or 0.0),
            ),
            reverse=True,
        )
        items = [
            self._row_to_search_item(r, score=sc, match_backend=backend)
            for r, sc, backend in ranked[:k]
        ]
        if items:
            async with self._lock:
                conn = self._require_conn()
                await self._attach_latest_comment_verifications_locked(conn, items)
        return items

    # ------------------------------------------------------------------
    # Digest Refresh Tracking & Low-Quality Candidate Pool (Issue #4)
    # ------------------------------------------------------------------

    async def list_refresh_candidates(
        self,
        *,
        min_age_days: int = 7,
        ttl_seconds: int = 0,
        platform: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """List aged low-quality (`metadata_only` or `confidence='low'`) watched/shared videos."""
        now = self._clock()
        age_cutoff = now - max(0, int(min_age_days)) * 86_400.0
        clauses = [
            "state IN ('watched', 'shared')",
            "created_at <= ?",
        ]
        params: list[Any] = [age_cutoff]
        if ttl_seconds > 0:
            clauses.append("(digest_checked_at IS NULL OR digest_checked_at <= ?)")
            params.append(now - float(ttl_seconds))
        if platform and platform != "all":
            if platform not in VALID_PLATFORMS:
                raise ValueError(f"Invalid platform: {platform!r}")
            clauses.append("platform = ?")
            params.append(platform)
        cap = max(1, int(limit))
        params.append(max(cap * 5, 100))

        async with self._lock:
            conn = self._require_conn()
            async with conn.execute(
                f"""
                SELECT * FROM videos
                WHERE {' AND '.join(clauses)}
                ORDER BY COALESCE(digest_checked_at, 0) ASC, created_at ASC
                LIMIT ?
                """,
                tuple(params),
            ) as cur:
                rows = await cur.fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            mode_used = str(r["mode_used"] or "")
            confidence = ""
            if r["digest_json"]:
                try:
                    d_obj = json.loads(str(r["digest_json"]))
                    if isinstance(d_obj, Mapping):
                        confidence = str(d_obj.get("confidence") or "")
                        mode_used = mode_used or str(d_obj.get("mode_used") or "")
                except (json.JSONDecodeError, TypeError, ValueError):
                    pass
            if mode_used != "metadata_only" and confidence not in ("low", "metadata_only"):
                continue
            out.append(
                {
                    "media_key": str(r["media_key"]),
                    "platform": str(r["platform"]),
                    "media_id": str(r["media_id"]),
                    "state": str(r["state"]),
                    "title": str(r["title"] or r["desc"] or ""),
                    "author_name": str(r["author_name"] or ""),
                    "share_url": str(r["share_url"] or ""),
                    "mode_used": mode_used,
                    "confidence": confidence or "metadata_only",
                    "digest_version": int(r["digest_version"] or 1),
                    "digest_checked_at": (
                        float(r["digest_checked_at"])
                        if r["digest_checked_at"] is not None
                        else None
                    ),
                    "created_at": float(r["created_at"]),
                    "updated_at": float(r["updated_at"]),
                }
            )
            if len(out) >= cap:
                break
        return out

    async def save_refreshed_digest(
        self,
        media_key_or_id: str,
        digest: VideoDigest,
        *,
        platform: str | None = None,
        content_hash: str = "",
        author_id: str = "",
        cover_url: str = "",
    ) -> dict[str, Any]:
        """Atomically persist a refreshed digest: preserves `created_at`, bumps `digest_version`, sets `digest_checked_at`.

        Strictly fail-open: if the new digest is non-cacheable or pure-ad, leaves any existing row untouched.
        """
        mkey, plat, mid = _split_media_key(
            media_key_or_id, platform or digest.platform
        )
        now = self._clock()
        is_pure_ad = bool(getattr(digest, "is_pure_ad", False))
        is_cacheable = bool(getattr(digest, "cacheable", True))

        async with self._lock:
            conn = self._require_conn()
            async with conn.execute("SELECT * FROM videos WHERE media_key = ?", (mkey,)) as cur:
                ex = await cur.fetchone()
            old_version = int(ex["digest_version"] or 1) if ex is not None else 0

            if not is_cacheable or is_pure_ad:
                reason = "pure_ad" if is_pure_ad else "not_cacheable"
                await self._insert_gate_audit_locked(
                    conn,
                    media_key=mkey,
                    gate="digest_refresh",
                    decision="rejected",
                    reason=reason,
                    inputs={"old_version": old_version, "mode_used": digest.mode_used},
                    created_at=now,
                )
                await conn.commit()
                return {
                    "updated": False,
                    "media_key": mkey,
                    "reason": reason,
                    "digest_version": old_version,
                }

            new_version = (old_version + 1) if ex is not None else max(1, int(digest.digest_version))
            digest.digest_version = new_version
            digest.digest_checked_at = now
            digest_json = digest.to_json()

            eff_author_id = str(author_id or getattr(digest, "up_mid", "") or "").strip()
            eff_cover_url = normalize_cover_url(
                str(cover_url or getattr(digest, "cover_url", "") or "")
            )
            effective_hash = content_hash or make_content_hash(
                digest.author_name, digest.title_or_desc, author_id=eff_author_id
            )
            ex_pinned = bool(ex["pinned"]) if ex is not None else False
            ex_shares = int(ex["share_count"] or 0) if ex is not None else 0
            eff_state = "shared" if (ex is not None and str(ex["state"]) == "shared") else "watched"
            importance = compute_video_importance(
                self_score=getattr(digest, "self_score", None),
                share_count=ex_shares,
                pinned=ex_pinned,
                state=eff_state,
            )

            if ex is not None:
                async with conn.execute(
                    """
                    UPDATE videos
                    SET state = ?,
                        media_type = ?,
                        content_hash = CASE WHEN ? != '' THEN ? ELSE content_hash END,
                        author_id = CASE WHEN ? != '' THEN ? ELSE author_id END,
                        author_name = CASE WHEN ? != '' THEN ? ELSE author_name END,
                        title = CASE WHEN ? != '' THEN ? ELSE title END,
                        desc = CASE WHEN ? != '' THEN ? ELSE desc END,
                        share_url = CASE WHEN ? != '' THEN ? ELSE share_url END,
                        cover_url = CASE WHEN ? != '' THEN ? ELSE cover_url END,
                        mode_used = ?,
                        digest_json = ?,
                        last_error = '',
                        digest_version = ?,
                        digest_checked_at = ?,
                        importance = ?,
                        updated_at = ?
                    WHERE media_key = ?
                    """,
                    (
                        eff_state,
                        digest.media_type,
                        effective_hash,
                        effective_hash,
                        eff_author_id,
                        eff_author_id,
                        digest.author_name[:120],
                        digest.author_name[:120],
                        digest.title_or_desc[:500],
                        digest.title_or_desc[:500],
                        digest.title_or_desc[:500],
                        digest.title_or_desc[:500],
                        digest.share_url,
                        digest.share_url,
                        eff_cover_url,
                        eff_cover_url,
                        digest.mode_used,
                        digest_json,
                        new_version,
                        now,
                        importance,
                        now,
                        mkey,
                    ),
                ):
                    pass
            else:
                async with conn.execute(
                    """
                    INSERT INTO videos (
                        media_key, platform, media_id, state, media_type, source_channel,
                        content_hash, author_id, author_name, title, desc, share_url,
                        mode_used, digest_json, last_error, attempts,
                        next_retry_at, shared_at, created_at, updated_at,
                        digest_checked_at, digest_version, importance, pinned, share_count,
                        last_accessed_at, cover_url
                    ) VALUES (?, ?, ?, 'watched', ?, 'refresh', ?, ?, ?, ?, ?, ?, ?, ?, '', 0, NULL, NULL, ?, ?, ?, ?, ?, 0, 0, ?, ?)
                    """,
                    (
                        mkey,
                        plat,
                        mid,
                        digest.media_type,
                        effective_hash,
                        eff_author_id,
                        digest.author_name[:120],
                        digest.title_or_desc[:500],
                        digest.title_or_desc[:500],
                        digest.share_url,
                        digest.mode_used,
                        digest_json,
                        now,
                        now,
                        now,
                        new_version,
                        importance,
                        now,
                        eff_cover_url,
                    ),
                ):
                    pass
            await self._sync_video_fts_locked(
                conn,
                media_key=mkey,
                title=digest.title_or_desc[:500],
                desc=digest.title_or_desc[:500],
                author_name=digest.author_name[:120],
                digest_json=digest_json,
            )
            await conn.commit()
            return {
                "updated": True,
                "media_key": mkey,
                "digest_version": new_version,
                "digest_checked_at": now,
                "importance": importance,
            }

    # ------------------------------------------------------------------
    # Cross-Video Topic Knowledge Digests (Issue #5)
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_topic_digest(row: Any) -> dict[str, Any]:
        media_keys: list[str] = []
        bullets: list[str] = []
        try:
            mk = json.loads(str(row["media_keys_json"] or "[]"))
            if isinstance(mk, list):
                media_keys = [str(x) for x in mk if str(x).strip()]
        except (json.JSONDecodeError, TypeError, ValueError):
            pass
        try:
            bl = json.loads(str(row["bullets"] or "[]"))
            if isinstance(bl, list):
                bullets = [str(x) for x in bl if str(x).strip()]
        except (json.JSONDecodeError, TypeError, ValueError):
            pass
        return {
            "topic": str(row["topic"]),
            "media_keys": media_keys,
            "summary": str(row["summary"] or ""),
            "bullets": bullets,
            "source_count": int(row["source_count"] or len(media_keys)),
            "updated_at": float(row["updated_at"]),
        }

    async def upsert_topic_digest(
        self,
        topic: str,
        *,
        media_keys: Sequence[str],
        summary: str,
        bullets: Sequence[str],
        updated_at: float | None = None,
    ) -> dict[str, Any]:
        cleaned_topic = " ".join(str(topic or "").split()).strip()[:80]
        if not cleaned_topic:
            raise ValueError("topic must not be empty")
        uniq_keys = list(dict.fromkeys(str(k).strip() for k in media_keys if str(k).strip()))
        clean_bullets = [
            " ".join(str(b).split()).strip()[:240] for b in bullets if str(b).strip()
        ][:12]
        clean_summary = " ".join(str(summary or "").split()).strip()[:1000]
        ts = self._clock() if updated_at is None else float(updated_at)

        async with self._lock:
            conn = self._require_conn()
            async with conn.execute(
                """
                INSERT INTO topic_digest (
                    topic, media_keys_json, summary, bullets, source_count, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(topic) DO UPDATE SET
                    media_keys_json = excluded.media_keys_json,
                    summary = excluded.summary,
                    bullets = excluded.bullets,
                    source_count = excluded.source_count,
                    updated_at = excluded.updated_at
                """,
                (
                    cleaned_topic,
                    json.dumps(uniq_keys, ensure_ascii=False),
                    clean_summary,
                    json.dumps(clean_bullets, ensure_ascii=False),
                    len(uniq_keys),
                    ts,
                ),
            ):
                pass
            await conn.commit()
            async with conn.execute(
                "SELECT * FROM topic_digest WHERE topic = ?", (cleaned_topic,)
            ) as cur:
                row = await cur.fetchone()
            return self._row_to_topic_digest(row)

    async def get_topic_digest(self, topic: str) -> dict[str, Any] | None:
        cleaned = " ".join(str(topic or "").split()).strip()
        if not cleaned:
            return None
        async with self._lock:
            conn = self._require_conn()
            async with conn.execute(
                "SELECT * FROM topic_digest WHERE topic = ?", (cleaned,)
            ) as cur:
                row = await cur.fetchone()
        return self._row_to_topic_digest(row) if row is not None else None

    async def list_topic_digests(self, *, limit: int = 20) -> list[dict[str, Any]]:
        async with self._lock:
            conn = self._require_conn()
            async with conn.execute(
                "SELECT * FROM topic_digest ORDER BY updated_at DESC LIMIT ?",
                (max(1, int(limit)),),
            ) as cur:
                rows = await cur.fetchall()
        return [self._row_to_topic_digest(r) for r in rows]

    async def delete_topic_digest(self, topic: str) -> bool:
        cleaned = " ".join(str(topic or "").split()).strip()
        if not cleaned:
            return False
        async with self._lock:
            conn = self._require_conn()
            async with conn.execute(
                "DELETE FROM topic_digest WHERE topic = ?", (cleaned,)
            ) as cur:
                _rowcount = int(cur.rowcount or 0)
            await conn.commit()
            return int(_rowcount or 0) > 0

    async def count_videos_since(self, since_ts: float) -> int:
        """Count watched/shared videos updated strictly after `since_ts` (or all if `since_ts <= 0`)."""
        if float(since_ts or 0.0) <= 0.0:
            sql = "SELECT COUNT(*) AS cnt FROM videos WHERE state IN ('watched', 'shared')"
            params: tuple[Any, ...] = ()
        else:
            sql = "SELECT COUNT(*) AS cnt FROM videos WHERE state IN ('watched', 'shared') AND updated_at > ?"
            params = (float(since_ts),)
        async with self._lock:
            conn = self._require_conn()
            async with conn.execute(sql, params) as cur:
                row = await cur.fetchone()
        return int(row["cnt"]) if row is not None else 0

    # ------------------------------------------------------------------
    # Pinning & Opt-In Cold Video Archiving (Issue #8)
    # ------------------------------------------------------------------

    async def set_video_pinned(
        self,
        media_key_or_id: str,
        pinned: bool,
        *,
        platform: str | None = None,
    ) -> dict[str, Any] | None:
        """Pin or unpin a video and recompute its importance score."""
        mkey, _, _ = _split_media_key(media_key_or_id, platform)
        now = self._clock()
        pin_int = 1 if pinned else 0
        async with self._lock:
            conn = self._require_conn()
            async with conn.execute("SELECT * FROM videos WHERE media_key = ?", (mkey,)) as cur:
                row = await cur.fetchone()
            if row is None:
                return None
            self_score: float | None = None
            if row["digest_json"]:
                try:
                    d_obj = json.loads(str(row["digest_json"]))
                    if isinstance(d_obj, Mapping) and d_obj.get("self_score") is not None:
                        self_score = float(d_obj["self_score"])
                except (json.JSONDecodeError, TypeError, ValueError):
                    self_score = None
            importance = compute_video_importance(
                self_score=self_score,
                share_count=int(row["share_count"] or 0),
                pinned=bool(pinned),
                state=str(row["state"] or "watched"),
            )
            async with conn.execute(
                """
                UPDATE videos
                SET pinned = ?, importance = ?, updated_at = ?
                WHERE media_key = ?
                """,
                (pin_int, importance, now, mkey),
            ):
                pass
            await conn.commit()
            async with conn.execute("SELECT * FROM videos WHERE media_key = ?", (mkey,)) as cur2:
                updated = await cur2.fetchone()
            return dict(updated) if updated is not None else None

    async def archive_old_videos(
        self,
        *,
        max_age_days: int = 180,
        max_importance: float = 0.6,
        dry_run: bool = False,
        limit: int = 500,
    ) -> dict[str, Any]:
        """Move aged, unpinned, low-importance rows from `videos` into `videos_archive` (opt-in)."""
        now = self._clock()
        cutoff = now - max(1, int(max_age_days)) * 86_400.0
        imp_cap = float(max_importance)
        lim = max(1, int(limit))

        async with self._lock:
            conn = self._require_conn()
            async with conn.execute(
                """
                SELECT * FROM videos
                WHERE pinned = 0
                  AND importance < ?
                  AND COALESCE(last_accessed_at, updated_at) <= ?
                ORDER BY COALESCE(last_accessed_at, updated_at) ASC
                LIMIT ?
                """,
                (imp_cap, cutoff, lim),
            ) as cur:
                rows = await cur.fetchall()
            media_keys = [str(r["media_key"]) for r in rows]
            if dry_run or not rows:
                return {
                    "dry_run": bool(dry_run),
                    "candidate_count": len(rows),
                    "archived_count": 0,
                    "media_keys": media_keys,
                }

            for r in rows:
                async with conn.execute(
                    """
                    INSERT OR REPLACE INTO videos_archive (
                        media_key, platform, media_id, state, media_type, source_channel,
                        content_hash, author_id, author_name, title, desc, share_url,
                        mode_used, digest_json, last_error, attempts, next_retry_at,
                        shared_at, created_at, updated_at, digest_checked_at,
                        digest_version, importance, pinned, share_count,
                        last_accessed_at, digest_embedding, archived_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        r["media_key"],
                        r["platform"],
                        r["media_id"],
                        r["state"],
                        r["media_type"],
                        r["source_channel"],
                        r["content_hash"],
                        r["author_id"],
                        r["author_name"],
                        r["title"],
                        r["desc"],
                        r["share_url"],
                        r["mode_used"],
                        r["digest_json"],
                        r["last_error"],
                        r["attempts"],
                        r["next_retry_at"],
                        r["shared_at"],
                        r["created_at"],
                        r["updated_at"],
                        r["digest_checked_at"],
                        r["digest_version"],
                        r["importance"],
                        r["pinned"],
                        r["share_count"],
                        r["last_accessed_at"],
                        r["digest_embedding"],
                        now,
                    ),
                ):
                    pass
            placeholders = ",".join("?" for _ in media_keys)
            async with conn.execute(
                f"DELETE FROM videos WHERE media_key IN ({placeholders})",
                tuple(media_keys),
            ):
                pass
            await conn.commit()
            return {
                "dry_run": False,
                "candidate_count": len(rows),
                "archived_count": len(rows),
                "media_keys": media_keys,
            }

    async def list_archived_videos(self, *, limit: int = 50) -> list[dict[str, Any]]:
        """List archived cold video rows (most recently archived first)."""
        async with self._lock:
            conn = self._require_conn()
            async with conn.execute(
                "SELECT * FROM videos_archive ORDER BY archived_at DESC LIMIT ?",
                (max(1, int(limit)),),
            ) as cur:
                rows = await cur.fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Dashboard UI Preferences (survives AstrBot opaque-origin iframes)
    # ------------------------------------------------------------------

    async def get_ui_pref(self, key: str, default: str = "") -> str:
        """Read a persisted UI preference value by key."""
        clean_key = str(key or "").strip()
        if not clean_key:
            return default
        async with self._lock:
            conn = self._require_conn()
            async with conn.execute(
                "SELECT value FROM ui_preferences WHERE key = ?",
                (clean_key,),
            ) as cur:
                row = await cur.fetchone()
        if row is None:
            return default
        return str(row["value"] or "")

    async def set_ui_pref(self, key: str, value: str) -> str:
        """Upsert a persisted UI preference value by key."""
        clean_key = str(key or "").strip()
        clean_val = str(value or "").strip()
        if not clean_key:
            return clean_val
        now = self._clock()
        async with self._lock:
            conn = self._require_conn()
            async with conn.execute(
                """
                INSERT INTO ui_preferences (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (clean_key, clean_val, now),
            ):
                pass
            await conn.commit()
        return clean_val

    # ------------------------------------------------------------------
    # Editable Persona Interest Profile Persistence
    # ------------------------------------------------------------------

    async def get_interest_profile(self) -> dict[str, Any]:
        """Load the persisted editable persona-driven interest profile dict."""
        raw = await self.get_ui_pref("interest_profile_v1", "")
        if not raw:
            return {
                "interests": [],
                "dislikes": [],
                "explore_seeds": [],
                "persona_name": "",
                "updated_at": 0.0,
            }
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, Mapping):
                return dict(parsed)
        except json.JSONDecodeError:
            pass
        return {
            "interests": [],
            "dislikes": [],
            "explore_seeds": [],
            "persona_name": "",
            "updated_at": 0.0,
        }

    async def save_interest_profile(self, profile: Mapping[str, Any]) -> dict[str, Any]:
        """Persist the editable persona-driven interest profile atomically."""
        payload = dict(profile)
        payload["updated_at"] = float(payload.get("updated_at") or self._clock())
        await self.set_ui_pref(
            "interest_profile_v1",
            json.dumps(payload, ensure_ascii=False),
        )
        return payload

    # ------------------------------------------------------------------
    # Bilibili Comment Visibility Verification Audit
    # ------------------------------------------------------------------

    async def upsert_comment_verification(self, record: Mapping[str, Any]) -> None:
        """Persist or update a two-checkpoint Bilibili comment visibility audit row."""
        rpid = int(record.get("rpid") or 0)
        if rpid <= 0:
            return
        now = self._clock()
        async with self._lock:
            conn = self._require_conn()
            async with conn.execute(
                """
                INSERT INTO comment_verifications (
                    rpid, oid, reply_type, bvid, owner_mid, at_verified,
                    status, checkpoint1_status, checkpoint2_status,
                    anon_found, auth_found, note,
                    media_key, sole_share, share_date, rolled_back,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(rpid) DO UPDATE SET
                    status = excluded.status,
                    checkpoint1_status = CASE WHEN excluded.checkpoint1_status != '' THEN excluded.checkpoint1_status ELSE comment_verifications.checkpoint1_status END,
                    checkpoint2_status = CASE WHEN excluded.checkpoint2_status != '' THEN excluded.checkpoint2_status ELSE comment_verifications.checkpoint2_status END,
                    anon_found = excluded.anon_found,
                    auth_found = excluded.auth_found,
                    note = excluded.note,
                    media_key = CASE WHEN excluded.media_key != '' THEN excluded.media_key ELSE comment_verifications.media_key END,
                    sole_share = CASE WHEN excluded.sole_share != 0 THEN excluded.sole_share ELSE comment_verifications.sole_share END,
                    share_date = CASE WHEN excluded.share_date != '' THEN excluded.share_date ELSE comment_verifications.share_date END,
                    rolled_back = CASE WHEN excluded.rolled_back != 0 THEN excluded.rolled_back ELSE comment_verifications.rolled_back END,
                    updated_at = excluded.updated_at
                """,
                (
                    rpid,
                    int(record.get("oid") or 0),
                    int(record.get("reply_type") or 1),
                    str(record.get("bvid") or "")[:32],
                    str(record.get("owner_mid") or "")[:32],
                    1 if record.get("at_verified") else 0,
                    str(record.get("status") or "pending")[:32],
                    str(record.get("checkpoint1_status") or "")[:32],
                    str(record.get("checkpoint2_status") or "")[:32],
                    1 if record.get("anon_found") else 0,
                    1 if record.get("auth_found") else 0,
                    str(record.get("note") or "")[:240],
                    str(record.get("media_key") or "")[:96],
                    1 if record.get("sole_share") else 0,
                    str(record.get("share_date") or "")[:16],
                    1 if record.get("rolled_back") else 0,
                    float(record.get("created_at") or now),
                    float(record.get("updated_at") or now),
                ),
            ):
                pass
            await conn.commit()

    async def mark_comment_verification_rolled_back(self, rpid: int) -> bool:
        """Atomically mark a comment_verifications row as rolled back (returns False if already marked)."""
        rpid_int = int(rpid or 0)
        if rpid_int <= 0:
            return False
        now = self._clock()
        async with self._lock:
            conn = self._require_conn()
            async with conn.execute(
                """
                UPDATE comment_verifications
                SET rolled_back = 1, updated_at = ?
                WHERE rpid = ? AND rolled_back = 0
                """,
                (now, rpid_int),
            ) as cur:
                claimed = int(cur.rowcount or 0) > 0
            await conn.commit()
        return claimed

    async def list_comment_verifications(self, *, limit: int = 30) -> list[dict[str, Any]]:
        """List recent Bilibili comment visibility verification records (newest first)."""
        async with self._lock:
            conn = self._require_conn()
            async with conn.execute(
                """
                SELECT * FROM comment_verifications
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (max(1, int(limit)),),
            ) as cur:
                rows = await cur.fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            item["at_verified"] = bool(item.get("at_verified"))
            item["anon_found"] = bool(item.get("anon_found"))
            item["auth_found"] = bool(item.get("auth_found"))
            item["sole_share"] = bool(item.get("sole_share"))
            item["rolled_back"] = bool(item.get("rolled_back"))
            out.append(item)
        return out

    async def count_comment_verifications_today(self) -> int:
        """Count proactive comment @-mentions recorded in the last 24h (or current day)."""
        day_start = self._clock() - 86_400.0
        async with self._lock:
            conn = self._require_conn()
            async with conn.execute(
                "SELECT COUNT(*) AS cnt FROM comment_verifications WHERE owner_mid != '' AND created_at >= ?",
                (day_start,),
            ) as cur:
                row = await cur.fetchone()
        return int(row["cnt"]) if row is not None else 0

    # ------------------------------------------------------------------
    # Issue #46: Bilibili Comment-@ Candidate Selection, Dedup & Pending Reconcile
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_digest_json(raw_json: Any) -> dict[str, Any]:
        if not raw_json:
            return {}
        try:
            parsed = json.loads(str(raw_json))
        except (json.JSONDecodeError, TypeError, ValueError):
            return {}
        return dict(parsed) if isinstance(parsed, Mapping) else {}

    @staticmethod
    def _extract_float_score(val: Any) -> float | None:
        if val is None or isinstance(val, bool):
            return None
        try:
            num = float(val)
        except (TypeError, ValueError):
            return None
        return num if math.isfinite(num) else None

    @staticmethod
    def _is_substantive_bili_digest(
        digest_dict: Mapping[str, Any],
        *,
        mode_used: str = "",
        include_metadata_only: bool = False,
    ) -> bool:
        if not digest_dict:
            return False
        eff_mode = str(mode_used or digest_dict.get("mode_used") or "").strip().lower()
        confidence = str(digest_dict.get("confidence") or "").strip().lower()
        if bool(digest_dict.get("is_pure_ad")) or eff_mode == "pure_ad_skipped":
            return False
        if digest_dict.get("cacheable") is False:
            return False
        if not include_metadata_only:
            if eff_mode in ("", "metadata_only") or confidence == "metadata_only":
                return False
        summary = str(digest_dict.get("summary") or "").strip()
        raw_visuals = digest_dict.get("visual_highlights")
        has_visuals = isinstance(raw_visuals, list) and any(
            str(item or "").strip() for item in raw_visuals
        )
        raw_spoken = digest_dict.get("spoken_points")
        has_spoken = isinstance(raw_spoken, list) and any(
            str(item or "").strip() for item in raw_spoken
        )
        return bool(summary or has_visuals or has_spoken)

    @classmethod
    def _build_bili_candidate_item(
        cls,
        row: Mapping[str, Any],
        *,
        digest_dict: Mapping[str, Any],
        self_score: float | None,
        include_state: bool = False,
    ) -> dict[str, Any]:
        media_key = str(row["media_key"] or "")
        media_id = str(row["media_id"] or "")
        base_bvid = normalize_bili_base_bvid(media_id or media_key)
        out_digest = dict(digest_dict)
        if self_score is not None and out_digest.get("self_score") is None:
            out_digest["self_score"] = self_score
        title = str(row["title"] or out_digest.get("title_or_desc") or "").strip()
        author_name = str(
            row["author_name"] or out_digest.get("author_name") or ""
        ).strip()
        share_url = str(row["share_url"] or out_digest.get("share_url") or "").strip()
        if not share_url and base_bvid.startswith("BV"):
            share_url = f"https://www.bilibili.com/video/{base_bvid}"
        mode_used = str(row["mode_used"] or out_digest.get("mode_used") or "").strip()
        updated_at = float(row["updated_at"] or 0.0)
        watched_at = updated_at
        share_count = int(row["share_count"] or 0)
        shared_at = float(row["shared_at"]) if row["shared_at"] is not None else None
        item: dict[str, Any] = {
            "media_key": media_key,
            "media_id": media_id,
            "base_bvid": base_bvid,
            "title": title,
            "author_name": author_name,
            "share_url": share_url,
            "self_score": self_score,
            "mode_used": mode_used,
            "digest_dict": out_digest,
            "watched_at": watched_at,
            "updated_at": updated_at,
            "share_count": share_count,
            "shared_at": shared_at,
        }
        if include_state:
            item["state"] = str(row["state"] or "")
        return item

    @staticmethod
    async def _load_bili_comment_at_pending_locked(
        conn: aiosqlite.Connection,
        *,
        now: float,
        ttl_seconds: float = DEFAULT_BILI_COMMENT_AT_PENDING_TTL_S,
    ) -> tuple[dict[str, dict[str, Any]], bool]:
        async with conn.execute(
            "SELECT value FROM ui_preferences WHERE key = ?",
            (BILI_COMMENT_AT_PENDING_PREF_KEY,),
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            return {}, False
        raw = str(row["value"] or "").strip()
        if not raw:
            return {}, False
        try:
            parsed = json.loads(raw)
        except (json.JSONDecodeError, TypeError, ValueError):
            return {}, True
        if not isinstance(parsed, Mapping):
            return {}, True
        active: dict[str, dict[str, Any]] = {}
        changed = False
        eff_ttl = float(ttl_seconds)
        for raw_key, raw_entry in parsed.items():
            if not isinstance(raw_entry, Mapping):
                changed = True
                continue
            bvid_val = normalize_bili_base_bvid(
                str(raw_entry.get("bvid") or raw_key or "")
            )
            norm_key = bvid_val.lower()
            if not norm_key:
                changed = True
                continue
            try:
                created_at = float(raw_entry.get("created_at") or 0.0)
            except (TypeError, ValueError):
                created_at = 0.0
            try:
                updated_at = float(raw_entry.get("updated_at") or created_at or 0.0)
            except (TypeError, ValueError):
                updated_at = created_at
            ref_ts = updated_at if updated_at > 0.0 else created_at
            if eff_ttl > 0.0 and (ref_ts <= 0.0 or (now - ref_ts) > eff_ttl):
                changed = True
                continue
            if norm_key != str(raw_key):
                changed = True
            active[norm_key] = {
                "bvid": bvid_val,
                "oid": int(raw_entry.get("oid") or 0),
                "owner_mid": str(raw_entry.get("owner_mid") or "").strip()[:32],
                "comment_prefix": str(raw_entry.get("comment_prefix") or "").strip()[:120],
                "reason": str(
                    raw_entry.get("reason") or "uncertain_post_outcome"
                ).strip()[:120]
                or "uncertain_post_outcome",
                "status": str(raw_entry.get("status") or "pending_reconcile").strip()[:32]
                or "pending_reconcile",
                "created_at": created_at,
                "updated_at": updated_at,
            }
        return active, changed

    @staticmethod
    async def _save_bili_comment_at_pending_locked(
        conn: aiosqlite.Connection,
        data: Mapping[str, Mapping[str, Any]],
        *,
        now: float,
    ) -> None:
        encoded = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        async with conn.execute(
            """
            INSERT INTO ui_preferences (key, value, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value = excluded.value,
                updated_at = excluded.updated_at
            """,
            (BILI_COMMENT_AT_PENDING_PREF_KEY, encoded, now),
        ):
            pass

    @staticmethod
    async def _fetch_taste_scores_locked(
        conn: aiosqlite.Connection,
        media_keys: Sequence[str],
    ) -> dict[str, float]:
        unique_keys = [k for k in dict.fromkeys(media_keys) if k]
        if not unique_keys:
            return {}
        out: dict[str, float] = {}
        chunk_size = 100
        for idx in range(0, len(unique_keys), chunk_size):
            chunk = unique_keys[idx : idx + chunk_size]
            placeholders = ",".join("?" for _ in chunk)
            async with conn.execute(
                f"""
                SELECT media_key, self_score
                FROM watch_taste
                WHERE media_key IN ({placeholders})
                  AND self_score IS NOT NULL
                ORDER BY watched_at DESC
                """,
                tuple(chunk),
            ) as cur:
                rows = await cur.fetchall()
            for r in rows:
                mk = str(r["media_key"] or "")
                if mk and mk not in out:
                    score = WatchStore._extract_float_score(r["self_score"])
                    if score is not None:
                        out[mk] = score
        return out

    async def record_bili_comment_at_pending_reconcile(
        self,
        *,
        bvid: str,
        oid: int = 0,
        owner_mid: str = "",
        comment_prefix: str = "",
        reason: str = "uncertain_post_outcome",
        ttl_seconds: float = DEFAULT_BILI_COMMENT_AT_PENDING_TTL_S,
    ) -> dict[str, Any]:
        """Atomically record an uncertain top-level Bilibili comment-@ attempt for dedup."""
        base_bvid = normalize_bili_base_bvid(bvid)
        norm_key = base_bvid.lower()
        if not norm_key:
            return {}
        now = self._clock()
        async with self._lock:
            conn = self._require_conn()
            active, _ = await self._load_bili_comment_at_pending_locked(
                conn, now=now, ttl_seconds=ttl_seconds
            )
            existing = active.get(norm_key)
            created_at = (
                float(existing["created_at"])
                if existing is not None and float(existing.get("created_at") or 0.0) > 0.0
                else now
            )
            entry: dict[str, Any] = {
                "bvid": base_bvid,
                "oid": int(oid or (existing.get("oid", 0) if existing else 0) or 0),
                "owner_mid": str(
                    owner_mid or (existing.get("owner_mid", "") if existing else "")
                ).strip()[:32],
                "comment_prefix": str(
                    comment_prefix
                    or (existing.get("comment_prefix", "") if existing else "")
                ).strip()[:120],
                "reason": str(reason or "uncertain_post_outcome").strip()[:120]
                or "uncertain_post_outcome",
                "status": "pending_reconcile",
                "created_at": created_at,
                "updated_at": now,
            }
            active[norm_key] = entry
            await self._save_bili_comment_at_pending_locked(conn, active, now=now)
            await conn.commit()
        return dict(entry)

    async def get_bili_comment_at_pending_reconcile_map(
        self,
        *,
        ttl_seconds: float = DEFAULT_BILI_COMMENT_AT_PENDING_TTL_S,
    ) -> dict[str, dict[str, Any]]:
        """Return active pending-reconcile Bilibili comment-@ entries keyed by lowercase base_bvid."""
        now = self._clock()
        async with self._lock:
            conn = self._require_conn()
            active, changed = await self._load_bili_comment_at_pending_locked(
                conn, now=now, ttl_seconds=ttl_seconds
            )
            if changed:
                await self._save_bili_comment_at_pending_locked(conn, active, now=now)
                await conn.commit()
        return {k: dict(v) for k, v in active.items()}

    async def clear_bili_comment_at_pending_reconcile(self, bvid: str) -> bool:
        """Remove a base_bvid entry from pending-reconcile tracking; returns True if removed."""
        base_bvid = normalize_bili_base_bvid(bvid)
        norm_key = base_bvid.lower()
        if not norm_key:
            return False
        now = self._clock()
        async with self._lock:
            conn = self._require_conn()
            active, changed = await self._load_bili_comment_at_pending_locked(
                conn, now=now, ttl_seconds=DEFAULT_BILI_COMMENT_AT_PENDING_TTL_S
            )
            removed = norm_key in active
            if removed:
                active.pop(norm_key, None)
            if removed or changed:
                await self._save_bili_comment_at_pending_locked(conn, active, now=now)
                await conn.commit()
        return removed

    async def count_bili_comment_at_today(
        self,
        *,
        tz_name: str = "Asia/Shanghai",
        include_pending_reconcile: bool = True,
    ) -> int:
        """Count today's Bilibili comment-@ attempts since local midnight (deduped by base_bvid)."""
        now = self._clock()
        tz = _local_tzinfo(tz_name)
        day_start = (
            datetime.fromtimestamp(now, tz)
            .replace(hour=0, minute=0, second=0, microsecond=0)
            .timestamp()
        )
        async with self._lock:
            conn = self._require_conn()
            async with conn.execute(
                """
                SELECT rpid, bvid
                FROM comment_verifications
                WHERE owner_mid != ''
                  AND LOWER(COALESCE(status, '')) != 'failed'
                  AND created_at >= ?
                """,
                (day_start,),
            ) as cur:
                cv_rows = await cur.fetchall()

            seen_bvids: set[str] = set()
            total = 0
            for r in cv_rows:
                norm_bvid = normalize_bili_base_bvid(str(r["bvid"] or "")).lower()
                if norm_bvid:
                    if norm_bvid not in seen_bvids:
                        seen_bvids.add(norm_bvid)
                        total += 1
                else:
                    total += 1

            if include_pending_reconcile:
                active, changed = await self._load_bili_comment_at_pending_locked(
                    conn, now=now, ttl_seconds=DEFAULT_BILI_COMMENT_AT_PENDING_TTL_S
                )
                if changed:
                    await self._save_bili_comment_at_pending_locked(
                        conn, active, now=now
                    )
                    await conn.commit()
                for norm_key, entry in active.items():
                    created_at = float(entry.get("created_at") or 0.0)
                    if created_at >= day_start and norm_key not in seen_bvids:
                        seen_bvids.add(norm_key)
                        total += 1
        return total

    async def get_bili_comment_at_status(
        self,
        bvid_or_media_key: str,
        *,
        owner_mid: str = "",
    ) -> dict[str, Any]:
        """Three-layer dedup check for a single Bilibili video across all `:pN` pages."""
        base_bvid = normalize_bili_base_bvid(bvid_or_media_key)
        result: dict[str, Any] = {
            "base_bvid": base_bvid,
            "already_commented": False,
            "pending_reconcile": False,
            "already_shared": False,
            "rpid": 0,
            "verification_status": "",
            "shared_at": None,
            "share_count": 0,
        }
        if not base_bvid:
            return result

        clean_owner = str(owner_mid or "").strip()
        now = self._clock()
        norm_key = base_bvid.lower()
        base_mkey = f"bilibili:{base_bvid}"

        async with self._lock:
            conn = self._require_conn()

            # Layer 1: comment_verifications (non-failed, matching base_bvid or :pN)
            if clean_owner:
                cv_sql = """
                    SELECT rpid, status
                    FROM comment_verifications
                    WHERE (LOWER(bvid) = LOWER(?) OR LOWER(bvid) LIKE LOWER(?) || ':p%')
                      AND owner_mid = ?
                      AND LOWER(COALESCE(status, '')) != 'failed'
                    ORDER BY created_at DESC
                    LIMIT 1
                """
                cv_params: tuple[Any, ...] = (base_bvid, base_bvid, clean_owner)
            else:
                cv_sql = """
                    SELECT rpid, status
                    FROM comment_verifications
                    WHERE (LOWER(bvid) = LOWER(?) OR LOWER(bvid) LIKE LOWER(?) || ':p%')
                      AND owner_mid != ''
                      AND LOWER(COALESCE(status, '')) != 'failed'
                    ORDER BY created_at DESC
                    LIMIT 1
                """
                cv_params = (base_bvid, base_bvid)
            async with conn.execute(cv_sql, cv_params) as cur:
                cv_row = await cur.fetchone()
            if cv_row is not None:
                result["already_commented"] = True
                result["rpid"] = int(cv_row["rpid"] or 0)
                result["verification_status"] = str(cv_row["status"] or "")

            # Layer 2: ui_preferences active pending_reconcile
            active, changed = await self._load_bili_comment_at_pending_locked(
                conn, now=now, ttl_seconds=DEFAULT_BILI_COMMENT_AT_PENDING_TTL_S
            )
            if changed:
                await self._save_bili_comment_at_pending_locked(conn, active, now=now)
                await conn.commit()
            pending_entry = active.get(norm_key)
            if pending_entry is not None:
                entry_owner = str(pending_entry.get("owner_mid") or "").strip()
                if not clean_owner or not entry_owner or entry_owner == clean_owner:
                    result["pending_reconcile"] = True
                    if not result["verification_status"]:
                        result["verification_status"] = str(
                            pending_entry.get("status") or "pending_reconcile"
                        )

            # Layer 3: videos table across all :pN pages of base_bvid
            async with conn.execute(
                """
                SELECT state, shared_at, share_count
                FROM videos
                WHERE platform = 'bilibili'
                  AND (
                      LOWER(media_key) = LOWER(?)
                      OR LOWER(media_key) LIKE LOWER(?) || ':p%'
                      OR LOWER(media_id) = LOWER(?)
                      OR LOWER(media_id) LIKE LOWER(?) || ':p%'
                  )
                """,
                (base_mkey, base_mkey, base_bvid, base_bvid),
            ) as cur:
                v_rows = await cur.fetchall()
            if v_rows:
                total_shares = sum(int(r["share_count"] or 0) for r in v_rows)
                shared_times = [
                    float(r["shared_at"])
                    for r in v_rows
                    if r["shared_at"] is not None
                ]
                max_shared_at = max(shared_times) if shared_times else None
                any_shared_state = any(
                    str(r["state"] or "") == "shared" for r in v_rows
                )
                result["share_count"] = total_shares
                result["shared_at"] = max_shared_at
                result["already_shared"] = bool(
                    any_shared_state or total_shares > 0 or max_shared_at is not None
                )
        return result

    async def list_bili_comment_at_candidates(
        self,
        *,
        recent_days: int = 1,
        min_score: float = 6.5,
        limit: int = 10,
        tz_name: str = "Asia/Shanghai",
        exclude_shared: bool = True,
        exclude_commented: bool = True,
        include_metadata_only: bool = False,
        owner_mid: str = "",
    ) -> list[dict[str, Any]]:
        """List recent watched Bilibili video candidates eligible for comment-@ sharing."""
        days = max(1, min(30, int(recent_days or 1)))
        max_items = max(1, min(100, int(limit or 10)))
        score_floor = 0.0 if min_score is None else float(min_score)
        clean_owner = str(owner_mid or "").strip()

        now = self._clock()
        tz = _local_tzinfo(tz_name)
        local_midnight = datetime.fromtimestamp(now, tz).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        cutoff_ts = (local_midnight - timedelta(days=days - 1)).timestamp()
        prefetch_limit = max(max_items * 12, 120)

        where_clauses = [
            "platform = 'bilibili'",
            "media_type = 'video'",
            "digest_json IS NOT NULL AND digest_json != ''",
            "updated_at >= ?",
        ]
        if exclude_shared:
            where_clauses.append(
                "state = 'watched' AND share_count = 0 AND shared_at IS NULL"
            )
        else:
            where_clauses.append("state IN ('watched', 'shared')")
        if not include_metadata_only:
            where_clauses.append(
                "LOWER(COALESCE(mode_used, '')) NOT IN ('metadata_only', 'pure_ad_skipped')"
            )
        sql = f"""
            SELECT media_key, media_id, state, media_type, title, desc,
                   author_id, author_name, share_url, mode_used, digest_json,
                   shared_at, share_count, created_at, updated_at
            FROM videos
            WHERE {' AND '.join(where_clauses)}
            ORDER BY updated_at DESC
            LIMIT ?
        """

        async with self._lock:
            conn = self._require_conn()
            async with conn.execute(sql, (cutoff_ts, prefetch_limit)) as cur:
                rows = await cur.fetchall()

            if not rows:
                return []

            parsed_rows: list[tuple[Mapping[str, Any], dict[str, Any], float | None]] = []
            missing_score_keys: list[str] = []
            for r in rows:
                digest_dict = self._parse_digest_json(r["digest_json"])
                if not self._is_substantive_bili_digest(
                    digest_dict,
                    mode_used=str(r["mode_used"] or ""),
                    include_metadata_only=include_metadata_only,
                ):
                    continue
                score = self._extract_float_score(digest_dict.get("self_score"))
                if score is None:
                    missing_score_keys.append(str(r["media_key"] or ""))
                parsed_rows.append((r, digest_dict, score))

            if not parsed_rows:
                return []

            taste_scores = await self._fetch_taste_scores_locked(
                conn, missing_score_keys
            )

            # Merge multi-page (:pN) rows per normalized base_bvid, keeping best score/newest.
            best_by_bvid: dict[str, dict[str, Any]] = {}
            for r, digest_dict, score in parsed_rows:
                eff_score = (
                    score
                    if score is not None
                    else taste_scores.get(str(r["media_key"] or ""))
                )
                if score_floor > 0.0:
                    if eff_score is None or eff_score < score_floor:
                        continue
                item = self._build_bili_candidate_item(
                    r, digest_dict=digest_dict, self_score=eff_score
                )
                norm_bvid = item["base_bvid"].lower()
                if not norm_bvid:
                    continue
                prev = best_by_bvid.get(norm_bvid)
                if prev is None:
                    best_by_bvid[norm_bvid] = item
                else:
                    cur_rank = (
                        item["self_score"] if item["self_score"] is not None else -1.0,
                        item["watched_at"],
                    )
                    prev_rank = (
                        prev["self_score"] if prev["self_score"] is not None else -1.0,
                        prev["watched_at"],
                    )
                    if cur_rank > prev_rank:
                        best_by_bvid[norm_bvid] = item

            if not best_by_bvid:
                return []

            pending_map: dict[str, dict[str, Any]] = {}
            if exclude_commented:
                pending_map, changed = await self._load_bili_comment_at_pending_locked(
                    conn, now=now, ttl_seconds=DEFAULT_BILI_COMMENT_AT_PENDING_TTL_S
                )
                if changed:
                    await self._save_bili_comment_at_pending_locked(
                        conn, pending_map, now=now
                    )
                    await conn.commit()

            filtered: list[dict[str, Any]] = []
            for norm_bvid, item in best_by_bvid.items():
                base_bvid = item["base_bvid"]
                base_mkey = f"bilibili:{base_bvid}"

                if exclude_shared:
                    if item["share_count"] > 0 or item["shared_at"] is not None:
                        continue
                    async with conn.execute(
                        """
                        SELECT 1
                        FROM videos
                        WHERE platform = 'bilibili'
                          AND (state = 'shared' OR share_count > 0 OR shared_at IS NOT NULL)
                          AND (
                              LOWER(media_key) = LOWER(?)
                              OR LOWER(media_key) LIKE LOWER(?) || ':p%'
                              OR LOWER(media_id) = LOWER(?)
                              OR LOWER(media_id) LIKE LOWER(?) || ':p%'
                          )
                        LIMIT 1
                        """,
                        (base_mkey, base_mkey, base_bvid, base_bvid),
                    ) as cur:
                        if await cur.fetchone() is not None:
                            continue

                if exclude_commented:
                    pending_entry = pending_map.get(norm_bvid)
                    if pending_entry is not None:
                        entry_owner = str(pending_entry.get("owner_mid") or "").strip()
                        if not clean_owner or not entry_owner or entry_owner == clean_owner:
                            continue
                    if clean_owner:
                        cv_sql = """
                            SELECT 1
                            FROM comment_verifications
                            WHERE (LOWER(bvid) = LOWER(?) OR LOWER(bvid) LIKE LOWER(?) || ':p%')
                              AND owner_mid = ?
                              AND LOWER(COALESCE(status, '')) != 'failed'
                            LIMIT 1
                        """
                        cv_params: tuple[Any, ...] = (base_bvid, base_bvid, clean_owner)
                    else:
                        cv_sql = """
                            SELECT 1
                            FROM comment_verifications
                            WHERE (LOWER(bvid) = LOWER(?) OR LOWER(bvid) LIKE LOWER(?) || ':p%')
                              AND owner_mid != ''
                              AND LOWER(COALESCE(status, '')) != 'failed'
                            LIMIT 1
                        """
                        cv_params = (base_bvid, base_bvid)
                    async with conn.execute(cv_sql, cv_params) as cur:
                        if await cur.fetchone() is not None:
                            continue

                filtered.append(item)

        filtered.sort(
            key=lambda it: (
                it["self_score"] if it["self_score"] is not None else -1.0,
                it["watched_at"],
            ),
            reverse=True,
        )
        return filtered[:max_items]

    async def find_watched_bili_video(self, query: str) -> dict[str, Any] | None:
        """Find a watched/shared Bilibili video by exact media_key, base BVID (across :pN), or title substring."""
        q = str(query or "").strip()
        if not q:
            return None

        async with self._lock:
            conn = self._require_conn()
            matched_rows: list[Mapping[str, Any]] = []
            exact_key_hit = False

            # 1. Exact media_key match (preserves explicit :pN selection)
            if q.lower().startswith("bilibili:"):
                async with conn.execute(
                    """
                    SELECT media_key, media_id, state, media_type, title, desc,
                           author_id, author_name, share_url, mode_used, digest_json,
                           shared_at, share_count, created_at, updated_at
                    FROM videos
                    WHERE platform = 'bilibili'
                      AND state IN ('watched', 'shared')
                      AND LOWER(media_key) = LOWER(?)
                    LIMIT 1
                    """,
                    (q,),
                ) as cur:
                    row = await cur.fetchone()
                if row is not None:
                    matched_rows = [row]
                    exact_key_hit = True

            # 2. Canonical base BVID match (covers URLs, bare BV, and all :pN pages)
            bv_match = _BVID_FLEX_RE.search(q)
            if not matched_rows and bv_match is not None:
                base_bvid = "BV" + bv_match.group(1)[2:]
                base_mkey = f"bilibili:{base_bvid}"
                async with conn.execute(
                    """
                    SELECT media_key, media_id, state, media_type, title, desc,
                           author_id, author_name, share_url, mode_used, digest_json,
                           shared_at, share_count, created_at, updated_at
                    FROM videos
                    WHERE platform = 'bilibili'
                      AND state IN ('watched', 'shared')
                      AND (
                          LOWER(media_key) = LOWER(?)
                          OR LOWER(media_key) LIKE LOWER(?) || ':p%'
                          OR LOWER(media_id) = LOWER(?)
                          OR LOWER(media_id) LIKE LOWER(?) || ':p%'
                      )
                    ORDER BY updated_at DESC
                    LIMIT 25
                    """,
                    (base_mkey, base_mkey, base_bvid, base_bvid),
                ) as cur:
                    matched_rows = list(await cur.fetchall())

            # 3. Title / desc substring match (most recent title match first)
            is_title_search = False
            if not matched_rows:
                is_title_search = True
                like_pat = f"%{_escape_like_pattern(q)}%"
                async with conn.execute(
                    """
                    SELECT media_key, media_id, state, media_type, title, desc,
                           author_id, author_name, share_url, mode_used, digest_json,
                           shared_at, share_count, created_at, updated_at
                    FROM videos
                    WHERE platform = 'bilibili'
                      AND state IN ('watched', 'shared')
                      AND (
                          LOWER(title) LIKE LOWER(?) ESCAPE '\\'
                          OR LOWER(desc) LIKE LOWER(?) ESCAPE '\\'
                      )
                    ORDER BY updated_at DESC
                    LIMIT 20
                    """,
                    (like_pat, like_pat),
                ) as cur:
                    matched_rows = list(await cur.fetchall())

            if not matched_rows:
                return None

            parsed: list[tuple[Mapping[str, Any], dict[str, Any], float | None]] = []
            missing_keys: list[str] = []
            for r in matched_rows:
                d = self._parse_digest_json(r["digest_json"])
                sc = self._extract_float_score(d.get("self_score"))
                if sc is None:
                    missing_keys.append(str(r["media_key"] or ""))
                parsed.append((r, d, sc))
            taste_scores = await self._fetch_taste_scores_locked(conn, missing_keys)

        candidates: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
        q_low = q.lower()
        for r, d, sc in parsed:
            eff_score = sc if sc is not None else taste_scores.get(str(r["media_key"] or ""))
            item = self._build_bili_candidate_item(
                r, digest_dict=d, self_score=eff_score, include_state=True
            )
            substantive = 1 if self._is_substantive_bili_digest(
                d, mode_used=item["mode_used"], include_metadata_only=False
            ) else 0
            score_rank = eff_score if eff_score is not None else -1.0
            if exact_key_hit:
                rank: tuple[Any, ...] = (1,)
            elif is_title_search:
                title_hit = 1 if q_low in item["title"].lower() else 0
                rank = (title_hit, item["watched_at"], substantive, score_rank)
            else:
                rank = (substantive, score_rank, item["watched_at"])
            candidates.append((rank, item))

        candidates.sort(key=lambda pair: pair[0], reverse=True)
        return candidates[0][1]

    async def reset_video_for_retry(self, media_key_or_id: str, *, platform: str | None = None) -> bool:
        """Clear retry backoff on a failed video row so manual WebUI retry runs immediately."""
        mkey, _plat, _mid = _split_media_key(media_key_or_id, platform)
        now = self._clock()
        async with self._lock:
            conn = self._require_conn()
            async with conn.execute(
                """
                UPDATE videos
                SET next_retry_at = NULL,
                    attempts = 0,
                    updated_at = ?
                WHERE media_key = ?
                """,
                (now, mkey),
            ) as cur:
                updated = int(cur.rowcount or 0) > 0
            await conn.commit()
        return updated

    # ------------------------------------------------------------------
    # Token Usage Metering, Rollup & Analytics (v1.5.1)
    # ------------------------------------------------------------------

    @staticmethod
    def _empty_usage_acc() -> dict[str, int]:
        return {
            "input_tokens": 0,
            "cached_input_tokens": 0,
            "cache_write_tokens": 0,
            "output_tokens": 0,
            "reasoning_tokens": 0,
            "total_tokens": 0,
            "cache_input_tokens": 0,
            "cache_reported_calls": 0,
            "total_calls": 0,
            "ok_calls": 0,
            "error_calls": 0,
            "reported_calls": 0,
            "unconfirmed_calls": 0,
            "non_token_calls": 0,
            "latency_ms_sum": 0,
        }

    @staticmethod
    def _accumulate_usage_row(acc: dict[str, int], row: Mapping[str, Any]) -> None:
        for k in (
            "input_tokens",
            "cached_input_tokens",
            "cache_write_tokens",
            "output_tokens",
            "reasoning_tokens",
            "total_tokens",
            "cache_input_tokens",
            "cache_reported_calls",
            "total_calls",
            "ok_calls",
            "error_calls",
            "reported_calls",
            "unconfirmed_calls",
            "non_token_calls",
            "latency_ms_sum",
        ):
            acc[k] += int(row.get(k, 0) or 0)

    @staticmethod
    def _compute_cache_hit_rate(cached_input_tokens: int, cache_input_tokens: int) -> float | None:
        """Compute cache hit rate (0.0..100.0) strictly against cache-reported input denominator."""
        if cache_input_tokens <= 0:
            return None
        rate = (cached_input_tokens * 100.0) / float(cache_input_tokens)
        return round(max(0.0, min(100.0, rate)), 1)

    @staticmethod
    def _parse_iso_date(raw: str) -> Any | None:
        text = str(raw or "").strip()
        if len(text) != 10:
            return None
        try:
            return datetime.strptime(text, "%Y-%m-%d").date()
        except ValueError:
            return None

    @classmethod
    def _parse_hour_filter(cls, raw: str, *, fallback_day: str) -> str:
        text = str(raw or "").strip()
        if not text:
            return ""
        m_full = re.match(r"^(\d{4}-\d{2}-\d{2})[ T](\d{1,2})(?::\d{2})?$", text)
        if m_full:
            day_part = m_full.group(1)
            hh = int(m_full.group(2))
            if cls._parse_iso_date(day_part) is not None and 0 <= hh <= 23:
                return f"{day_part} {hh:02d}"
            return ""
        m_short = re.match(r"^(\d{1,2})(?::\d{2})?$", text)
        if m_short:
            hh = int(m_short.group(1))
            if 0 <= hh <= 23 and cls._parse_iso_date(fallback_day) is not None:
                return f"{fallback_day} {hh:02d}"
        return ""

    async def record_token_usage(
        self,
        *,
        scene: str,
        call_kind: str = "llm",
        provider_name: str = "",
        model_name: str = "",
        model_key: str = "",
        status: str = "ok",
        error_type: str = "",
        usage_source: str = "unconfirmed",
        input_tokens: int = 0,
        cached_input_tokens: int = 0,
        cache_write_tokens: int = 0,
        output_tokens: int = 0,
        reasoning_tokens: int = 0,
        total_tokens: int = 0,
        cache_reported: bool | int = False,
        latency_ms: int = 0,
        platform: str = "",
        media_key: str = "",
        meta: Mapping[str, Any] | None = None,
        created_at: float | None = None,
        tz_name: str = "Asia/Shanghai",
    ) -> int:
        """Persist one model/decision/STT/embedding invocation into `token_usage_events`."""
        ts = float(created_at) if created_at is not None else float(self._clock())
        dt = datetime.fromtimestamp(ts, tz=_local_tzinfo(tz_name))
        day_local = dt.strftime("%Y-%m-%d")
        hour_local = dt.strftime("%Y-%m-%d %H")

        clean_scene = str(scene or "").strip()[:64] or "unknown"
        eff_kind = get_scene_call_kind(clean_scene, default=call_kind)
        eff_status = "error" if str(status or "").strip().lower() == "error" else "ok"
        eff_source = str(usage_source or "unconfirmed").strip().lower()
        if eff_source not in ("reported", "unconfirmed", "non_token"):
            eff_source = "non_token" if eff_kind in ("decision", "stt", "embedding") else "unconfirmed"
        if eff_kind in ("decision", "stt", "embedding"):
            eff_source = "non_token"

        norm_key, norm_prov, norm_model = split_model_identity(provider_name, model_name)
        eff_model_key = str(model_key or "").strip()[:160] or norm_key[:160]
        eff_prov = str(provider_name or norm_prov).strip()[:96]
        eff_model = str(model_name or norm_model).strip()[:120]

        if eff_source == "reported":
            inp = max(0, int(input_tokens or 0))
            cached = max(0, int(cached_input_tokens or 0))
            c_write = max(0, int(cache_write_tokens or 0))
            out = max(0, int(output_tokens or 0))
            reasoning = max(0, int(reasoning_tokens or 0))
            tot = max(0, int(total_tokens or 0))
            if tot == 0 and (inp + out) > 0:
                tot = inp + out
            if out > 0 and reasoning > out:
                reasoning = out
            eff_cache_rep = 1 if bool(cache_reported) else 0
            if eff_cache_rep and (cached > inp or (cached + c_write) > inp):
                cached = 0
                c_write = 0
                eff_cache_rep = 0
        else:
            inp = cached = c_write = out = reasoning = tot = 0
            eff_cache_rep = 0

        safe_meta = sanitize_usage_meta(meta)
        meta_json = json.dumps(safe_meta, ensure_ascii=False, separators=(",", ":"))
        lat = max(0, int(latency_ms or 0))
        eff_error = str(error_type or "").strip()[:80]
        eff_platform = str(platform or "").strip().lower()[:24]
        eff_media_key = str(media_key or "").strip()[:160]

        async with self._lock:
            conn = self._require_conn()
            async with conn.execute(
                """
                INSERT INTO token_usage_events (
                    created_at, day_local, hour_local, scene, call_kind,
                    provider_name, model_name, model_key, status, error_type,
                    usage_source, input_tokens, cached_input_tokens, cache_write_tokens,
                    output_tokens, reasoning_tokens, total_tokens, cache_reported,
                    latency_ms, platform, media_key, meta_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ts,
                    day_local,
                    hour_local,
                    clean_scene,
                    eff_kind,
                    eff_prov,
                    eff_model,
                    eff_model_key,
                    eff_status,
                    eff_error,
                    eff_source,
                    inp,
                    cached,
                    c_write,
                    out,
                    reasoning,
                    tot,
                    eff_cache_rep,
                    lat,
                    eff_platform,
                    eff_media_key,
                    meta_json,
                ),
            ) as cur:
                row_id = int(cur.lastrowid or 0)
            self._token_usage_writes_since_prune += 1
            if self._token_usage_writes_since_prune >= 200:
                self._token_usage_writes_since_prune = 0
                await self._prune_and_rollup_token_usage_locked(
                    conn,
                    retain_days=30,
                    max_events=10_000,
                    keep_events=5_000,
                    tz_name=tz_name,
                    commit=False,
                )
            await conn.commit()
        return row_id

    async def _prune_and_rollup_token_usage_locked(
        self,
        conn: aiosqlite.Connection,
        *,
        retain_days: int = 30,
        max_events: int = 10_000,
        keep_events: int = 5_000,
        tz_name: str = "Asia/Shanghai",
        commit: bool = True,
    ) -> dict[str, int]:
        now = float(self._clock())
        eff_retain = max(1, int(retain_days))
        eff_max = max(1, int(max_events))
        eff_keep = max(1, min(eff_max, int(keep_events)))
        cutoff_day = (
            datetime.fromtimestamp(now, tz=_local_tzinfo(tz_name)).date()
            - timedelta(days=eff_retain)
        ).isoformat()

        evict_ids: list[int] = []
        async with conn.execute(
            "SELECT id FROM token_usage_events WHERE day_local < ? ORDER BY created_at ASC, id ASC",
            (cutoff_day,),
        ) as cur:
            for r in await cur.fetchall():
                evict_ids.append(int(r["id"]))

        async with conn.execute(
            "SELECT COUNT(*) AS cnt FROM token_usage_events WHERE day_local >= ?",
            (cutoff_day,),
        ) as cur:
            row_cnt = await cur.fetchone()
            recent_cnt = int(row_cnt["cnt"] or 0) if row_cnt is not None else 0

        if recent_cnt > eff_max:
            excess = recent_cnt - eff_keep
            async with conn.execute(
                """
                SELECT id FROM token_usage_events
                WHERE day_local >= ?
                ORDER BY created_at ASC, id ASC
                LIMIT ?
                """,
                (cutoff_day, excess),
            ) as cur:
                for r in await cur.fetchall():
                    evict_ids.append(int(r["id"]))

        if not evict_ids:
            return {"rolled_up_groups": 0, "deleted_events": 0}

        rolled_up_groups = 0
        deleted_events = 0
        chunk_size = 400
        for idx in range(0, len(evict_ids), chunk_size):
            chunk = evict_ids[idx : idx + chunk_size]
            placeholders = ",".join("?" for _ in chunk)
            async with conn.execute(
                f"""
                SELECT
                    day_local, scene, call_kind, model_key, provider_name, model_name,
                    SUM(CASE WHEN usage_source = 'reported' THEN input_tokens ELSE 0 END) AS input_tokens,
                    SUM(CASE WHEN usage_source = 'reported' THEN cached_input_tokens ELSE 0 END) AS cached_input_tokens,
                    SUM(CASE WHEN usage_source = 'reported' THEN cache_write_tokens ELSE 0 END) AS cache_write_tokens,
                    SUM(CASE WHEN usage_source = 'reported' THEN output_tokens ELSE 0 END) AS output_tokens,
                    SUM(CASE WHEN usage_source = 'reported' THEN reasoning_tokens ELSE 0 END) AS reasoning_tokens,
                    SUM(CASE WHEN usage_source = 'reported' THEN total_tokens ELSE 0 END) AS total_tokens,
                    SUM(CASE WHEN usage_source = 'reported' AND cache_reported = 1 THEN input_tokens ELSE 0 END) AS cache_input_tokens,
                    SUM(CASE WHEN usage_source = 'reported' AND cache_reported = 1 THEN 1 ELSE 0 END) AS cache_reported_calls,
                    COUNT(*) AS total_calls,
                    SUM(CASE WHEN status = 'ok' THEN 1 ELSE 0 END) AS ok_calls,
                    SUM(CASE WHEN status = 'error' THEN 1 ELSE 0 END) AS error_calls,
                    SUM(CASE WHEN usage_source = 'reported' THEN 1 ELSE 0 END) AS reported_calls,
                    SUM(CASE WHEN usage_source = 'unconfirmed' THEN 1 ELSE 0 END) AS unconfirmed_calls,
                    SUM(CASE WHEN usage_source = 'non_token' THEN 1 ELSE 0 END) AS non_token_calls,
                    SUM(latency_ms) AS latency_ms_sum
                FROM token_usage_events
                WHERE id IN ({placeholders})
                GROUP BY day_local, scene, call_kind, model_key, provider_name, model_name
                """,
                chunk,
            ) as cur:
                groups = await cur.fetchall()

            for g in groups:
                async with conn.execute(
                    """
                    INSERT INTO token_usage_daily_rollups (
                        day_local, scene, call_kind, model_key, provider_name, model_name,
                        input_tokens, cached_input_tokens, cache_write_tokens,
                        output_tokens, reasoning_tokens, total_tokens,
                        cache_input_tokens, cache_reported_calls,
                        total_calls, ok_calls, error_calls,
                        reported_calls, unconfirmed_calls, non_token_calls,
                        latency_ms_sum, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (day_local, scene, call_kind, model_key, provider_name, model_name)
                    DO UPDATE SET
                        input_tokens = input_tokens + excluded.input_tokens,
                        cached_input_tokens = cached_input_tokens + excluded.cached_input_tokens,
                        cache_write_tokens = cache_write_tokens + excluded.cache_write_tokens,
                        output_tokens = output_tokens + excluded.output_tokens,
                        reasoning_tokens = reasoning_tokens + excluded.reasoning_tokens,
                        total_tokens = total_tokens + excluded.total_tokens,
                        cache_input_tokens = cache_input_tokens + excluded.cache_input_tokens,
                        cache_reported_calls = cache_reported_calls + excluded.cache_reported_calls,
                        total_calls = total_calls + excluded.total_calls,
                        ok_calls = ok_calls + excluded.ok_calls,
                        error_calls = error_calls + excluded.error_calls,
                        reported_calls = reported_calls + excluded.reported_calls,
                        unconfirmed_calls = unconfirmed_calls + excluded.unconfirmed_calls,
                        non_token_calls = non_token_calls + excluded.non_token_calls,
                        latency_ms_sum = latency_ms_sum + excluded.latency_ms_sum,
                        updated_at = excluded.updated_at
                    """,
                    (
                        str(g["day_local"]),
                        str(g["scene"]),
                        str(g["call_kind"]),
                        str(g["model_key"]),
                        str(g["provider_name"]),
                        str(g["model_name"]),
                        int(g["input_tokens"] or 0),
                        int(g["cached_input_tokens"] or 0),
                        int(g["cache_write_tokens"] or 0),
                        int(g["output_tokens"] or 0),
                        int(g["reasoning_tokens"] or 0),
                        int(g["total_tokens"] or 0),
                        int(g["cache_input_tokens"] or 0),
                        int(g["cache_reported_calls"] or 0),
                        int(g["total_calls"] or 0),
                        int(g["ok_calls"] or 0),
                        int(g["error_calls"] or 0),
                        int(g["reported_calls"] or 0),
                        int(g["unconfirmed_calls"] or 0),
                        int(g["non_token_calls"] or 0),
                        int(g["latency_ms_sum"] or 0),
                        now,
                    ),
                ):
                    pass
                rolled_up_groups += 1

            async with conn.execute(
                f"DELETE FROM token_usage_events WHERE id IN ({placeholders})",
                chunk,
            ) as del_cur:
                deleted_events += int(del_cur.rowcount or 0)

        if commit:
            await conn.commit()
        return {"rolled_up_groups": rolled_up_groups, "deleted_events": deleted_events}

    async def prune_and_rollup_token_usage(
        self,
        *,
        retain_days: int = 30,
        max_events: int = 10_000,
        keep_events: int = 5_000,
        tz_name: str = "Asia/Shanghai",
    ) -> dict[str, int]:
        """Atomically fold old/excess detail events into `token_usage_daily_rollups` before pruning."""
        async with self._lock:
            conn = self._require_conn()
            return await self._prune_and_rollup_token_usage_locked(
                conn,
                retain_days=retain_days,
                max_events=max_events,
                keep_events=keep_events,
                tz_name=tz_name,
                commit=True,
            )

    async def _fetch_combined_day_groups_locked(
        self,
        conn: aiosqlite.Connection,
        *,
        start_day: str = "",
        end_day: str = "",
        scene: str = "",
        model: str = "",
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if start_day:
            clauses.append("day_local >= ?")
            params.append(start_day)
        if end_day:
            clauses.append("day_local <= ?")
            params.append(end_day)
        if scene:
            clauses.append("scene = ?")
            params.append(scene)
        if model:
            clauses.append("model_key = ?")
            params.append(model)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"""
            SELECT
                day_local, scene, call_kind, model_key, provider_name, model_name,
                SUM(input_tokens) AS input_tokens,
                SUM(cached_input_tokens) AS cached_input_tokens,
                SUM(cache_write_tokens) AS cache_write_tokens,
                SUM(output_tokens) AS output_tokens,
                SUM(reasoning_tokens) AS reasoning_tokens,
                SUM(total_tokens) AS total_tokens,
                SUM(cache_input_tokens) AS cache_input_tokens,
                SUM(cache_reported_calls) AS cache_reported_calls,
                SUM(total_calls) AS total_calls,
                SUM(ok_calls) AS ok_calls,
                SUM(error_calls) AS error_calls,
                SUM(reported_calls) AS reported_calls,
                SUM(unconfirmed_calls) AS unconfirmed_calls,
                SUM(non_token_calls) AS non_token_calls,
                SUM(latency_ms_sum) AS latency_ms_sum
            FROM (
                SELECT
                    day_local, scene, call_kind, model_key, provider_name, model_name,
                    CASE WHEN usage_source = 'reported' THEN input_tokens ELSE 0 END AS input_tokens,
                    CASE WHEN usage_source = 'reported' THEN cached_input_tokens ELSE 0 END AS cached_input_tokens,
                    CASE WHEN usage_source = 'reported' THEN cache_write_tokens ELSE 0 END AS cache_write_tokens,
                    CASE WHEN usage_source = 'reported' THEN output_tokens ELSE 0 END AS output_tokens,
                    CASE WHEN usage_source = 'reported' THEN reasoning_tokens ELSE 0 END AS reasoning_tokens,
                    CASE WHEN usage_source = 'reported' THEN total_tokens ELSE 0 END AS total_tokens,
                    CASE WHEN usage_source = 'reported' AND cache_reported = 1 THEN input_tokens ELSE 0 END AS cache_input_tokens,
                    CASE WHEN usage_source = 'reported' AND cache_reported = 1 THEN 1 ELSE 0 END AS cache_reported_calls,
                    1 AS total_calls,
                    CASE WHEN status = 'ok' THEN 1 ELSE 0 END AS ok_calls,
                    CASE WHEN status = 'error' THEN 1 ELSE 0 END AS error_calls,
                    CASE WHEN usage_source = 'reported' THEN 1 ELSE 0 END AS reported_calls,
                    CASE WHEN usage_source = 'unconfirmed' THEN 1 ELSE 0 END AS unconfirmed_calls,
                    CASE WHEN usage_source = 'non_token' THEN 1 ELSE 0 END AS non_token_calls,
                    latency_ms AS latency_ms_sum
                FROM token_usage_events
                {where_sql}
                UNION ALL
                SELECT
                    day_local, scene, call_kind, model_key, provider_name, model_name,
                    input_tokens, cached_input_tokens, cache_write_tokens,
                    output_tokens, reasoning_tokens, total_tokens,
                    cache_input_tokens, cache_reported_calls,
                    total_calls, ok_calls, error_calls,
                    reported_calls, unconfirmed_calls, non_token_calls,
                    latency_ms_sum
                FROM token_usage_daily_rollups
                {where_sql}
            )
            GROUP BY day_local, scene, call_kind, model_key, provider_name, model_name
        """
        async with conn.execute(sql, params + params) as cur:
            rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def query_token_usage(
        self,
        *,
        period: str = "7d",
        date: str = "",
        hour: str = "",
        scene: str = "",
        model: str = "",
        status: str = "all",
        q: str = "",
        limit: int = 80,
        budget: Mapping[str, Any] | None = None,
        tz_name: str = "Asia/Shanghai",
    ) -> dict[str, Any]:
        """Query combined hot-event + daily-rollup token analytics for the Dashboard Web API."""
        tz = _local_tzinfo(tz_name)
        now_ts = float(self._clock())
        now_dt = datetime.fromtimestamp(now_ts, tz=tz)
        today_date = now_dt.date()
        today_str = today_date.isoformat()

        eff_period = str(period or "7d").strip().lower()
        if eff_period not in ("today", "7d", "30d", "all", "date"):
            eff_period = "7d"

        parsed_date = self._parse_iso_date(date)
        selected_date = parsed_date.isoformat() if parsed_date is not None else ""

        if eff_period == "date":
            target_d = parsed_date or today_date
            selected_date = target_d.isoformat()
            window_start = window_end = selected_date
            prev_start = prev_end = (target_d - timedelta(days=1)).isoformat()
            comp_label = "较前一日"
        elif eff_period == "today":
            selected_date = today_str
            window_start = window_end = today_str
            prev_start = prev_end = (today_date - timedelta(days=1)).isoformat()
            comp_label = "较昨日"
        elif eff_period == "7d":
            window_start = (today_date - timedelta(days=6)).isoformat()
            window_end = today_str
            prev_start = (today_date - timedelta(days=13)).isoformat()
            prev_end = (today_date - timedelta(days=7)).isoformat()
            comp_label = "较前 7 日"
        elif eff_period == "30d":
            window_start = (today_date - timedelta(days=29)).isoformat()
            window_end = today_str
            prev_start = (today_date - timedelta(days=59)).isoformat()
            prev_end = (today_date - timedelta(days=30)).isoformat()
            comp_label = "较前 30 日"
        else:  # all
            window_start = ""
            window_end = ""
            prev_start = ""
            prev_end = ""
            comp_label = ""

        selected_hour = self._parse_hour_filter(hour, fallback_day=selected_date or today_str)
        if selected_hour and not selected_date and eff_period in ("today", "date"):
            selected_date = selected_hour[:10]

        clean_scene = str(scene or "").strip()
        clean_model = str(model or "").strip()
        clean_status = str(status or "all").strip().lower()
        if clean_status not in ("all", "ok", "error", "unconfirmed", "low_cache"):
            clean_status = "all"
        clean_q = str(q or "").strip()
        eff_limit = max(10, min(200, int(limit or 80)))

        async with self._lock:
            conn = self._require_conn()

            # 1. Combined day-level groups for full window (unfiltered by scene/model so filters stay complete)
            all_window_rows = await self._fetch_combined_day_groups_locked(
                conn,
                start_day=window_start,
                end_day=window_end,
            )

            # 2. Today's unfiltered confirmed token total for budget progress bar
            today_rows = await self._fetch_combined_day_groups_locked(
                conn,
                start_day=today_str,
                end_day=today_str,
            )
            today_tokens = sum(int(r.get("total_tokens", 0) or 0) for r in today_rows)

            # 3. Previous period comparison (same scene/model filters)
            prev_total_tokens = 0
            prev_total_calls = 0
            if prev_start and prev_end:
                prev_rows = await self._fetch_combined_day_groups_locked(
                    conn,
                    start_day=prev_start,
                    end_day=prev_end,
                    scene=clean_scene,
                    model=clean_model,
                )
                prev_total_tokens = sum(int(r.get("total_tokens", 0) or 0) for r in prev_rows)
                prev_total_calls = sum(int(r.get("total_calls", 0) or 0) for r in prev_rows)

            # 4. If drilled into a specific hour, aggregate summary/by_scene/by_model from events of that hour
            hour_scope_rows: list[dict[str, Any]] | None = None
            if selected_hour:
                h_clauses = ["hour_local = ?"]
                h_params: list[Any] = [selected_hour]
                if clean_scene:
                    h_clauses.append("scene = ?")
                    h_params.append(clean_scene)
                if clean_model:
                    h_clauses.append("model_key = ?")
                    h_params.append(clean_model)
                async with conn.execute(
                    f"""
                    SELECT
                        day_local, scene, call_kind, model_key, provider_name, model_name,
                        SUM(CASE WHEN usage_source = 'reported' THEN input_tokens ELSE 0 END) AS input_tokens,
                        SUM(CASE WHEN usage_source = 'reported' THEN cached_input_tokens ELSE 0 END) AS cached_input_tokens,
                        SUM(CASE WHEN usage_source = 'reported' THEN cache_write_tokens ELSE 0 END) AS cache_write_tokens,
                        SUM(CASE WHEN usage_source = 'reported' THEN output_tokens ELSE 0 END) AS output_tokens,
                        SUM(CASE WHEN usage_source = 'reported' THEN reasoning_tokens ELSE 0 END) AS reasoning_tokens,
                        SUM(CASE WHEN usage_source = 'reported' THEN total_tokens ELSE 0 END) AS total_tokens,
                        SUM(CASE WHEN usage_source = 'reported' AND cache_reported = 1 THEN input_tokens ELSE 0 END) AS cache_input_tokens,
                        SUM(CASE WHEN usage_source = 'reported' AND cache_reported = 1 THEN 1 ELSE 0 END) AS cache_reported_calls,
                        COUNT(*) AS total_calls,
                        SUM(CASE WHEN status = 'ok' THEN 1 ELSE 0 END) AS ok_calls,
                        SUM(CASE WHEN status = 'error' THEN 1 ELSE 0 END) AS error_calls,
                        SUM(CASE WHEN usage_source = 'reported' THEN 1 ELSE 0 END) AS reported_calls,
                        SUM(CASE WHEN usage_source = 'unconfirmed' THEN 1 ELSE 0 END) AS unconfirmed_calls,
                        SUM(CASE WHEN usage_source = 'non_token' THEN 1 ELSE 0 END) AS non_token_calls,
                        SUM(latency_ms) AS latency_ms_sum
                    FROM token_usage_events
                    WHERE {' AND '.join(h_clauses)}
                    GROUP BY day_local, scene, call_kind, model_key, provider_name, model_name
                    """,
                    h_params,
                ) as cur:
                    hour_scope_rows = [dict(r) for r in await cur.fetchall()]

            # 5. Hourly distribution buckets (always 24 ordered buckets)
            hourly_target_day = selected_hour[:10] if selected_hour else selected_date
            hr_clauses: list[str] = []
            hr_params: list[Any] = []
            if clean_scene:
                hr_clauses.append("scene = ?")
                hr_params.append(clean_scene)
            if clean_model:
                hr_clauses.append("model_key = ?")
                hr_params.append(clean_model)

            if hourly_target_day:
                hr_keys = [f"{hourly_target_day} {h:02d}" for h in range(24)]
                hr_meta = [(k, f"{h:02d}:00", hourly_target_day) for h, k in enumerate(hr_keys)]
                hr_clauses.append("day_local = ?")
                hr_params.append(hourly_target_day)
            else:
                # Rolling 24h ending at current local hour; if empty but window has events on an earlier day, show latest active day
                cur_hour_dt = now_dt.replace(minute=0, second=0, microsecond=0)
                rolling_dts = [cur_hour_dt - timedelta(hours=23 - i) for i in range(24)]
                rolling_keys = [d.strftime("%Y-%m-%d %H") for d in rolling_dts]
                start_h_key, end_h_key = rolling_keys[0], rolling_keys[-1]
                r_clauses = list(hr_clauses) + ["hour_local >= ?", "hour_local <= ?"]
                r_params = list(hr_params) + [start_h_key, end_h_key]
                async with conn.execute(
                    f"SELECT COUNT(*) AS cnt FROM token_usage_events WHERE {' AND '.join(r_clauses)}",
                    r_params,
                ) as cur:
                    r_row = await cur.fetchone()
                    rolling_cnt = int(r_row["cnt"] or 0) if r_row is not None else 0

                if rolling_cnt > 0:
                    spans_two_days = rolling_dts[0].date() != rolling_dts[-1].date()
                    hr_keys = rolling_keys
                    hr_meta = [
                        (
                            d.strftime("%Y-%m-%d %H"),
                            d.strftime("%m-%d %H:00") if spans_two_days else d.strftime("%H:00"),
                            d.strftime("%Y-%m-%d"),
                        )
                        for d in rolling_dts
                    ]
                    hr_clauses = r_clauses
                    hr_params = r_params
                else:
                    # Find latest day with events inside the active window
                    latest_clauses = list(hr_clauses)
                    latest_params = list(hr_params)
                    if window_start:
                        latest_clauses.append("day_local >= ?")
                        latest_params.append(window_start)
                    if window_end:
                        latest_clauses.append("day_local <= ?")
                        latest_params.append(window_end)
                    lw = f"WHERE {' AND '.join(latest_clauses)}" if latest_clauses else ""
                    async with conn.execute(
                        f"SELECT MAX(day_local) AS max_day FROM token_usage_events {lw}",
                        latest_params,
                    ) as cur:
                        ld_row = await cur.fetchone()
                        fallback_day = str((ld_row["max_day"] if ld_row is not None else "") or today_str)
                    hr_keys = [f"{fallback_day} {h:02d}" for h in range(24)]
                    hr_meta = [(k, f"{h:02d}:00", fallback_day) for h, k in enumerate(hr_keys)]
                    hr_clauses.append("day_local = ?")
                    hr_params.append(fallback_day)

            hr_where = f"WHERE {' AND '.join(hr_clauses)}" if hr_clauses else ""
            async with conn.execute(
                f"""
                SELECT
                    hour_local,
                    SUM(CASE WHEN usage_source = 'reported' THEN total_tokens ELSE 0 END) AS total_tokens,
                    SUM(CASE WHEN usage_source = 'reported' THEN input_tokens ELSE 0 END) AS input_tokens,
                    SUM(CASE WHEN usage_source = 'reported' THEN cached_input_tokens ELSE 0 END) AS cached_input_tokens,
                    SUM(CASE WHEN usage_source = 'reported' THEN output_tokens ELSE 0 END) AS output_tokens,
                    COUNT(*) AS total_calls,
                    SUM(CASE WHEN status = 'error' THEN 1 ELSE 0 END) AS error_calls
                FROM token_usage_events
                {hr_where}
                GROUP BY hour_local
                """,
                hr_params,
            ) as cur:
                hourly_map = {str(r["hour_local"]): dict(r) for r in await cur.fetchall()}

            # 6. Recent call events with full filter support (including Chinese scene label search)
            rec_clauses: list[str] = []
            rec_params: list[Any] = []
            if selected_hour:
                rec_clauses.append("hour_local = ?")
                rec_params.append(selected_hour)
            elif selected_date:
                rec_clauses.append("day_local = ?")
                rec_params.append(selected_date)
            else:
                if window_start:
                    rec_clauses.append("day_local >= ?")
                    rec_params.append(window_start)
                if window_end:
                    rec_clauses.append("day_local <= ?")
                    rec_params.append(window_end)
            if clean_scene:
                rec_clauses.append("scene = ?")
                rec_params.append(clean_scene)
            if clean_model:
                rec_clauses.append("model_key = ?")
                rec_params.append(clean_model)
            if clean_status == "ok":
                rec_clauses.append("status = 'ok'")
            elif clean_status == "error":
                rec_clauses.append("status = 'error'")
            elif clean_status == "unconfirmed":
                rec_clauses.append("usage_source = 'unconfirmed'")
            elif clean_status == "low_cache":
                rec_clauses.append(
                    "usage_source = 'reported' AND cache_reported = 1 AND input_tokens > 0 "
                    "AND (cached_input_tokens * 100.0 / input_tokens) < 20.0"
                )
            if clean_q:
                q_low = clean_q.lower()
                like_pat = f"%{_escape_like_pattern(q_low)}%"
                matched_scenes = [
                    sk for sk, sm in SCENE_CATALOG.items() if q_low in sm["label"].lower()
                ]
                q_parts = [
                    "LOWER(scene) LIKE ? ESCAPE '\\'",
                    "LOWER(model_key) LIKE ? ESCAPE '\\'",
                    "LOWER(provider_name) LIKE ? ESCAPE '\\'",
                    "LOWER(model_name) LIKE ? ESCAPE '\\'",
                    "LOWER(platform) LIKE ? ESCAPE '\\'",
                    "LOWER(media_key) LIKE ? ESCAPE '\\'",
                    "LOWER(error_type) LIKE ? ESCAPE '\\'",
                ]
                rec_params.extend([like_pat] * 7)
                if matched_scenes:
                    ph = ",".join("?" for _ in matched_scenes)
                    q_parts.append(f"scene IN ({ph})")
                    rec_params.extend(matched_scenes)
                rec_clauses.append(f"({' OR '.join(q_parts)})")

            rec_where = f"WHERE {' AND '.join(rec_clauses)}" if rec_clauses else ""
            async with conn.execute(
                f"""
                SELECT
                    id, created_at, day_local, hour_local, scene, call_kind,
                    model_key, provider_name, model_name, status, error_type,
                    usage_source, input_tokens, cached_input_tokens, cache_write_tokens,
                    output_tokens, reasoning_tokens, total_tokens, cache_reported,
                    latency_ms, platform, media_key, meta_json
                FROM token_usage_events
                {rec_where}
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                rec_params + [eff_limit],
            ) as cur:
                recent_raw_rows = [dict(r) for r in await cur.fetchall()]

        # Build filter options from all rows in window (before scene/model drill-down)
        seen_scenes: set[str] = {str(r["scene"]) for r in all_window_rows if r.get("scene")}
        seen_models: set[str] = {str(r["model_key"]) for r in all_window_rows if r.get("model_key")}
        if clean_scene:
            seen_scenes.add(clean_scene)
        if clean_model:
            seen_models.add(clean_model)
        catalog_order = {k: i for i, k in enumerate(SCENE_CATALOG.keys())}
        sorted_scenes = sorted(seen_scenes, key=lambda k: (catalog_order.get(k, 999), k))
        filter_scenes = [{"key": sk, "label": get_scene_label(sk)} for sk in sorted_scenes]
        filter_models = sorted(seen_models)

        # Apply scene/model filters for daily series
        filtered_window_rows = [
            r
            for r in all_window_rows
            if (not clean_scene or str(r["scene"]) == clean_scene)
            and (not clean_model or str(r["model_key"]) == clean_model)
        ]

        # Build daily series (continuous calendar days for bounded windows)
        by_day_acc: dict[str, dict[str, int]] = {}
        for r in filtered_window_rows:
            d = str(r["day_local"])
            acc = by_day_acc.setdefault(d, self._empty_usage_acc())
            self._accumulate_usage_row(acc, r)

        if window_start and window_end:
            d_start = self._parse_iso_date(window_start) or today_date
            d_end = self._parse_iso_date(window_end) or today_date
            day_keys: list[str] = []
            cur_d = d_start
            while cur_d <= d_end:
                day_keys.append(cur_d.isoformat())
                cur_d += timedelta(days=1)
        else:
            day_keys = sorted(by_day_acc.keys()) if by_day_acc else [today_str]

        daily: list[dict[str, Any]] = []
        for dk in day_keys:
            acc = by_day_acc.get(dk, self._empty_usage_acc())
            uncached = max(0, acc["input_tokens"] - acc["cached_input_tokens"])
            avg_lat = round(acc["latency_ms_sum"] / acc["total_calls"]) if acc["total_calls"] > 0 else 0
            daily.append(
                {
                    "day": dk,
                    "label": dk[5:] if len(dk) == 10 else dk,
                    "total_tokens": acc["total_tokens"],
                    "input_tokens": acc["input_tokens"],
                    "uncached_input_tokens": uncached,
                    "cached_input_tokens": acc["cached_input_tokens"],
                    "output_tokens": acc["output_tokens"],
                    "reasoning_tokens": acc["reasoning_tokens"],
                    "total_calls": acc["total_calls"],
                    "reported_calls": acc["reported_calls"],
                    "unconfirmed_calls": acc["unconfirmed_calls"],
                    "error_calls": acc["error_calls"],
                    "avg_latency_ms": avg_lat,
                }
            )

        # Build summary, by_scene, by_model from active scope (hour > date > window)
        if hour_scope_rows is not None:
            scope_rows = hour_scope_rows
        elif selected_date:
            scope_rows = [r for r in filtered_window_rows if str(r["day_local"]) == selected_date]
        else:
            scope_rows = filtered_window_rows

        summary_acc = self._empty_usage_acc()
        scene_accs: dict[str, tuple[str, dict[str, int]]] = {}
        model_accs: dict[str, tuple[str, str, dict[str, int]]] = {}
        for r in scope_rows:
            self._accumulate_usage_row(summary_acc, r)
            sc = str(r["scene"])
            ck = str(r["call_kind"] or get_scene_call_kind(sc))
            if sc not in scene_accs:
                scene_accs[sc] = (ck, self._empty_usage_acc())
            self._accumulate_usage_row(scene_accs[sc][1], r)

            mk = str(r["model_key"] or "默认模型")
            pn = str(r["provider_name"] or "")
            mn = str(r["model_name"] or "")
            if mk not in model_accs:
                model_accs[mk] = (pn, mn, self._empty_usage_acc())
            self._accumulate_usage_row(model_accs[mk][2], r)

        s_total = summary_acc["total_tokens"]
        s_in = summary_acc["input_tokens"]
        s_cached = summary_acc["cached_input_tokens"]
        s_calls = summary_acc["total_calls"]
        s_rep = summary_acc["reported_calls"]
        s_unconf = summary_acc["unconfirmed_calls"]
        llm_calls = s_rep + s_unconf

        summary = {
            "total_tokens": s_total,
            "input_tokens": s_in,
            "uncached_input_tokens": max(0, s_in - s_cached),
            "cached_input_tokens": s_cached,
            "cache_write_tokens": summary_acc["cache_write_tokens"],
            "output_tokens": summary_acc["output_tokens"],
            "reasoning_tokens": summary_acc["reasoning_tokens"],
            "total_calls": s_calls,
            "ok_calls": summary_acc["ok_calls"],
            "error_calls": summary_acc["error_calls"],
            "reported_calls": s_rep,
            "unconfirmed_calls": s_unconf,
            "non_token_calls": summary_acc["non_token_calls"],
            "avg_tokens_per_call": round(s_total / s_rep, 1) if s_rep > 0 else 0.0,
            "avg_latency_ms": round(summary_acc["latency_ms_sum"] / s_calls) if s_calls > 0 else 0,
            "cache_reported_calls": summary_acc["cache_reported_calls"],
            "cache_input_tokens": summary_acc["cache_input_tokens"],
            "cache_hit_rate": self._compute_cache_hit_rate(s_cached, summary_acc["cache_input_tokens"]),
            "confirmed_rate": round((s_rep * 100.0) / llm_calls, 1) if llm_calls > 0 else None,
        }

        # Comparison compares full window total against previous window; suppress distorted
        # period-over-period delta when drilled down to a single hour slice.
        eff_comp_label = "" if selected_hour else comp_label
        window_acc = self._empty_usage_acc()
        for r in filtered_window_rows:
            self._accumulate_usage_row(window_acc, r)
        cur_comp_tokens = window_acc["total_tokens"] if not (eff_period in ("today", "date")) else s_total
        cur_comp_calls = window_acc["total_calls"] if not (eff_period in ("today", "date")) else s_calls
        delta_tokens = cur_comp_tokens - prev_total_tokens if eff_comp_label else 0
        delta_calls = cur_comp_calls - prev_total_calls if eff_comp_label else 0
        delta_pct = (
            round((delta_tokens * 100.0) / prev_total_tokens, 1)
            if (eff_comp_label and prev_total_tokens > 0)
            else None
        )
        comparison = {
            "label": eff_comp_label,
            "prev_total_tokens": prev_total_tokens if eff_comp_label else 0,
            "delta_tokens": delta_tokens,
            "delta_pct": delta_pct,
            "prev_total_calls": prev_total_calls if eff_comp_label else 0,
            "delta_calls": delta_calls,
        }

        # Hourly output
        hourly: list[dict[str, Any]] = []
        for hk, hlabel, hday in hr_meta:
            hr_row = hourly_map.get(hk) or {}
            hourly.append(
                {
                    "hour_key": hk,
                    "label": hlabel,
                    "day": hday,
                    "total_tokens": int(hr_row.get("total_tokens", 0) or 0),
                    "input_tokens": int(hr_row.get("input_tokens", 0) or 0),
                    "cached_input_tokens": int(hr_row.get("cached_input_tokens", 0) or 0),
                    "output_tokens": int(hr_row.get("output_tokens", 0) or 0),
                    "total_calls": int(hr_row.get("total_calls", 0) or 0),
                    "error_calls": int(hr_row.get("error_calls", 0) or 0),
                }
            )

        # by_scene
        by_scene: list[dict[str, Any]] = []
        for sc, (ck, acc) in scene_accs.items():
            sc_tot = acc["total_tokens"]
            sc_rep = acc["reported_calls"]
            sc_calls = acc["total_calls"]
            by_scene.append(
                {
                    "scene": sc,
                    "label": get_scene_label(sc),
                    "call_kind": ck,
                    "total_tokens": sc_tot,
                    "input_tokens": acc["input_tokens"],
                    "cached_input_tokens": acc["cached_input_tokens"],
                    "output_tokens": acc["output_tokens"],
                    "reasoning_tokens": acc["reasoning_tokens"],
                    "total_calls": sc_calls,
                    "reported_calls": sc_rep,
                    "unconfirmed_calls": acc["unconfirmed_calls"],
                    "non_token_calls": acc["non_token_calls"],
                    "error_calls": acc["error_calls"],
                    "avg_tokens_per_call": round(sc_tot / sc_rep, 1) if sc_rep > 0 else 0.0,
                    "avg_latency_ms": round(acc["latency_ms_sum"] / sc_calls) if sc_calls > 0 else 0,
                    "cache_hit_rate": self._compute_cache_hit_rate(
                        acc["cached_input_tokens"], acc["cache_input_tokens"]
                    ),
                    "share_pct": round((sc_tot * 100.0) / s_total, 1) if s_total > 0 else 0.0,
                }
            )
        by_scene.sort(key=lambda it: (it["total_tokens"], it["total_calls"], it["scene"]), reverse=True)

        # by_model
        by_model: list[dict[str, Any]] = []
        for mk, (pn, mn, acc) in model_accs.items():
            m_tot = acc["total_tokens"]
            m_rep = acc["reported_calls"]
            m_calls = acc["total_calls"]
            by_model.append(
                {
                    "model_key": mk,
                    "provider_name": pn,
                    "model_name": mn,
                    "total_tokens": m_tot,
                    "input_tokens": acc["input_tokens"],
                    "cached_input_tokens": acc["cached_input_tokens"],
                    "output_tokens": acc["output_tokens"],
                    "reasoning_tokens": acc["reasoning_tokens"],
                    "total_calls": m_calls,
                    "reported_calls": m_rep,
                    "unconfirmed_calls": acc["unconfirmed_calls"],
                    "non_token_calls": acc["non_token_calls"],
                    "error_calls": acc["error_calls"],
                    "avg_tokens_per_call": round(m_tot / m_rep, 1) if m_rep > 0 else 0.0,
                    "avg_latency_ms": round(acc["latency_ms_sum"] / m_calls) if m_calls > 0 else 0,
                    "cache_hit_rate": self._compute_cache_hit_rate(
                        acc["cached_input_tokens"], acc["cache_input_tokens"]
                    ),
                    "share_pct": round((m_tot * 100.0) / s_total, 1) if s_total > 0 else 0.0,
                }
            )
        by_model.sort(key=lambda it: (it["total_tokens"], it["total_calls"], it["model_key"]), reverse=True)

        # recent
        recent: list[dict[str, Any]] = []
        for r in recent_raw_rows:
            sc = str(r["scene"] or "")
            c_rep = bool(r["cache_reported"])
            r_in = int(r["input_tokens"] or 0)
            r_cached = int(r["cached_input_tokens"] or 0)
            r_hit = (
                self._compute_cache_hit_rate(r_cached, r_in)
                if (c_rep and str(r["usage_source"]) == "reported" and r_in > 0)
                else None
            )
            try:
                meta_obj = json.loads(str(r["meta_json"] or "{}"))
                if not isinstance(meta_obj, dict):
                    meta_obj = {}
            except (json.JSONDecodeError, TypeError, ValueError):
                meta_obj = {}
            recent.append(
                {
                    "id": int(r["id"] or 0),
                    "created_at": float(r["created_at"] or 0.0),
                    "day_local": str(r["day_local"] or ""),
                    "hour_local": str(r["hour_local"] or ""),
                    "scene": sc,
                    "scene_label": get_scene_label(sc),
                    "call_kind": str(r["call_kind"] or "llm"),
                    "model_key": str(r["model_key"] or ""),
                    "provider_name": str(r["provider_name"] or ""),
                    "model_name": str(r["model_name"] or ""),
                    "status": str(r["status"] or "ok"),
                    "error_type": str(r["error_type"] or ""),
                    "usage_source": str(r["usage_source"] or "unconfirmed"),
                    "input_tokens": r_in,
                    "cached_input_tokens": r_cached,
                    "cache_write_tokens": int(r["cache_write_tokens"] or 0),
                    "output_tokens": int(r["output_tokens"] or 0),
                    "reasoning_tokens": int(r["reasoning_tokens"] or 0),
                    "total_tokens": int(r["total_tokens"] or 0),
                    "cache_reported": c_rep,
                    "cache_hit_rate": r_hit,
                    "latency_ms": int(r["latency_ms"] or 0),
                    "platform": str(r["platform"] or ""),
                    "media_key": str(r["media_key"] or ""),
                    "meta": meta_obj,
                }
            )

        b_map = budget if isinstance(budget, Mapping) else {}
        soft_cap = int(b_map.get("soft_cap", 120_000))
        hard_cap = int(b_map.get("hard_cap", 250_000))

        return {
            "ok": True,
            "generated_at": now_dt.isoformat(timespec="seconds"),
            "period": eff_period,
            "selected_date": selected_date,
            "selected_hour": selected_hour,
            "timezone": str(tz_name or "Asia/Shanghai"),
            "budget": {
                "today_tokens": today_tokens,
                "soft_cap": soft_cap,
                "hard_cap": hard_cap,
            },
            "summary": summary,
            "comparison": comparison,
            "daily": daily,
            "hourly": hourly,
            "by_scene": by_scene,
            "by_model": by_model,
            "recent": recent,
            "filters": {
                "scenes": filter_scenes,
                "models": filter_models,
            },
        }

    @classmethod
    def _companion_bucket_from_acc(cls, acc: Mapping[str, int]) -> dict[str, Any]:
        calls = int(acc.get("total_calls", 0) or 0)
        rep_calls = int(acc.get("reported_calls", 0) or 0)
        tot = int(acc.get("total_tokens", 0) or 0)
        inp = int(acc.get("input_tokens", 0) or 0)
        out = int(acc.get("output_tokens", 0) or 0)
        cached = int(acc.get("cached_input_tokens", 0) or 0)
        c_write = int(acc.get("cache_write_tokens", 0) or 0)
        c_in = int(acc.get("cache_input_tokens", 0) or 0)
        c_rep_calls = int(acc.get("cache_reported_calls", 0) or 0)
        lat_sum = int(acc.get("latency_ms_sum", 0) or 0)
        has_reported = rep_calls > 0
        return {
            "calls": calls,
            "tokens": tot if has_reported else None,
            "total_tokens": tot if has_reported else None,
            "reported_tokens": tot if has_reported else None,
            "estimated_tokens": 0,
            "input_tokens": inp if has_reported else None,
            "output_tokens": out if has_reported else None,
            "cached_input_tokens": cached if c_rep_calls > 0 else None,
            "cache_creation_tokens": c_write if c_rep_calls > 0 else None,
            "cache_input_tokens": c_in,
            "cache_reported_calls": c_rep_calls,
            "cache_hit_reported": c_rep_calls > 0,
            "failures": int(acc.get("error_calls", 0) or 0),
            "errors": int(acc.get("error_calls", 0) or 0),
            "unconfirmed_calls": int(acc.get("unconfirmed_calls", 0) or 0),
            "usage_reported_calls": rep_calls,
            "elapsed_ms": lat_sum,
            "avg_latency_ms": round(lat_sum / calls) if calls > 0 else None,
        }

    async def get_token_usage_summary_dict(
        self,
        *,
        tz_name: str = "Asia/Shanghai",
        recent_limit: int = 80,
    ) -> dict[str, Any]:
        """Return cross-plugin summary dict compatible with `private_companion`'s `token_sources.py`."""
        tz = _local_tzinfo(tz_name)
        eff_recent = max(1, min(200, int(recent_limit or 80)))
        async with self._lock:
            conn = self._require_conn()
            all_rows = await self._fetch_combined_day_groups_locked(conn)
            async with conn.execute(
                """
                SELECT
                    hour_local,
                    SUM(CASE WHEN usage_source = 'reported' THEN input_tokens ELSE 0 END) AS input_tokens,
                    SUM(CASE WHEN usage_source = 'reported' THEN cached_input_tokens ELSE 0 END) AS cached_input_tokens,
                    SUM(CASE WHEN usage_source = 'reported' THEN cache_write_tokens ELSE 0 END) AS cache_write_tokens,
                    SUM(CASE WHEN usage_source = 'reported' THEN output_tokens ELSE 0 END) AS output_tokens,
                    SUM(CASE WHEN usage_source = 'reported' THEN reasoning_tokens ELSE 0 END) AS reasoning_tokens,
                    SUM(CASE WHEN usage_source = 'reported' THEN total_tokens ELSE 0 END) AS total_tokens,
                    SUM(CASE WHEN usage_source = 'reported' AND cache_reported = 1 THEN input_tokens ELSE 0 END) AS cache_input_tokens,
                    SUM(CASE WHEN usage_source = 'reported' AND cache_reported = 1 THEN 1 ELSE 0 END) AS cache_reported_calls,
                    COUNT(*) AS total_calls,
                    SUM(CASE WHEN status = 'ok' THEN 1 ELSE 0 END) AS ok_calls,
                    SUM(CASE WHEN status = 'error' THEN 1 ELSE 0 END) AS error_calls,
                    SUM(CASE WHEN usage_source = 'reported' THEN 1 ELSE 0 END) AS reported_calls,
                    SUM(CASE WHEN usage_source = 'unconfirmed' THEN 1 ELSE 0 END) AS unconfirmed_calls,
                    SUM(CASE WHEN usage_source = 'non_token' THEN 1 ELSE 0 END) AS non_token_calls,
                    SUM(latency_ms) AS latency_ms_sum
                FROM token_usage_events
                GROUP BY hour_local
                ORDER BY hour_local DESC
                LIMIT 336
                """
            ) as cur:
                hour_rows = [dict(r) for r in await cur.fetchall()]

            async with conn.execute(
                """
                SELECT
                    created_at, scene, model_key, status, usage_source,
                    input_tokens, cached_input_tokens, cache_write_tokens,
                    output_tokens, total_tokens, cache_reported, latency_ms
                FROM token_usage_events
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                (eff_recent,),
            ) as cur:
                rec_rows = [dict(r) for r in await cur.fetchall()]

        totals_acc = self._empty_usage_acc()
        by_provider_acc: dict[str, dict[str, int]] = {}
        by_task_acc: dict[str, dict[str, int]] = {}
        by_day_acc: dict[str, dict[str, int]] = {}
        by_day_provider_acc: dict[str, dict[str, dict[str, int]]] = {}
        by_day_task_acc: dict[str, dict[str, dict[str, int]]] = {}

        for r in all_rows:
            day = str(r["day_local"] or "")
            prov = str(r["model_key"] or "默认模型")
            task = get_scene_label(str(r["scene"] or ""))
            self._accumulate_usage_row(totals_acc, r)
            self._accumulate_usage_row(by_provider_acc.setdefault(prov, self._empty_usage_acc()), r)
            self._accumulate_usage_row(by_task_acc.setdefault(task, self._empty_usage_acc()), r)
            if day:
                self._accumulate_usage_row(by_day_acc.setdefault(day, self._empty_usage_acc()), r)
                self._accumulate_usage_row(
                    by_day_provider_acc.setdefault(day, {}).setdefault(prov, self._empty_usage_acc()),
                    r,
                )
                self._accumulate_usage_row(
                    by_day_task_acc.setdefault(day, {}).setdefault(task, self._empty_usage_acc()),
                    r,
                )

        by_provider = [
            {"key": k, **self._companion_bucket_from_acc(v)} for k, v in by_provider_acc.items()
        ]
        by_provider.sort(key=lambda x: (x["tokens"] or 0, x["calls"], x["key"]), reverse=True)

        by_task = [
            {"key": k, **self._companion_bucket_from_acc(v)} for k, v in by_task_acc.items()
        ]
        by_task.sort(key=lambda x: (x["tokens"] or 0, x["calls"], x["key"]), reverse=True)

        by_day = [
            {"key": d, **self._companion_bucket_from_acc(by_day_acc[d])}
            for d in sorted(by_day_acc.keys())
        ]
        by_day_provider = {
            d: [{"key": k, **self._companion_bucket_from_acc(v)} for k, v in pm.items()]
            for d, pm in sorted(by_day_provider_acc.items())
        }
        by_day_task = {
            d: [{"key": k, **self._companion_bucket_from_acc(v)} for k, v in tm.items()]
            for d, tm in sorted(by_day_task_acc.items())
        }
        by_hour = [
            {"key": str(hr["hour_local"]), **self._companion_bucket_from_acc(hr)}
            for hr in reversed(hour_rows)
        ]

        # Oldest->newest so `private_companion` `_recent()` reversing yields newest-first
        recent: list[dict[str, Any]] = []
        for r in reversed(rec_rows):
            ts = float(r["created_at"] or 0.0)
            iso_t = datetime.fromtimestamp(ts, tz=tz).isoformat(timespec="seconds") if ts > 0 else ""
            is_rep = str(r["usage_source"]) == "reported"
            c_rep = bool(r["cache_reported"]) and is_rep
            recent.append(
                {
                    "ts": ts,
                    "time": iso_t,
                    "task": get_scene_label(str(r["scene"] or "")),
                    "provider": str(r["model_key"] or "默认模型"),
                    "success": str(r["status"]) != "error",
                    "tokens": int(r["total_tokens"] or 0) if is_rep else None,
                    "total_tokens": int(r["total_tokens"] or 0) if is_rep else None,
                    "reported_tokens": int(r["total_tokens"] or 0) if is_rep else None,
                    "estimated_tokens": 0,
                    "input_tokens": int(r["input_tokens"] or 0) if is_rep else None,
                    "output_tokens": int(r["output_tokens"] or 0) if is_rep else None,
                    "cached_input_tokens": int(r["cached_input_tokens"] or 0) if c_rep else None,
                    "cache_creation_tokens": int(r["cache_write_tokens"] or 0) if c_rep else None,
                    "cache_hit_reported": c_rep,
                    "latency_ms": int(r["latency_ms"] or 0),
                    "elapsed_ms": int(r["latency_ms"] or 0),
                    "usage_availability": "reported" if is_rep else "unavailable",
                }
            )

        return {
            "available": True,
            "display_name": "我会陪你刷视频",
            "totals": self._companion_bucket_from_acc(totals_acc),
            "by_provider": by_provider,
            "by_task": by_task,
            "by_day": by_day,
            "by_day_provider": by_day_provider,
            "by_day_task": by_day_task,
            "by_hour": by_hour,
            "recent": recent,
        }

    # ------------------------------------------------------------------
    # Bilibili Global Atomic Write Budget & Outbound Guard Queries
    # ------------------------------------------------------------------

    async def reserve_bili_write_slot(
        self,
        channel: str,
        *,
        max_per_minute: int = 8,
        max_per_day: int = 60,
        tz_name: str = "Asia/Shanghai",
    ) -> tuple[bool, int | None, str]:
        """Atomically reserve 1 global Bilibili write slot under minute & daily hard caps."""
        now = float(self._clock())
        day_local = datetime.fromtimestamp(now, tz=_local_tzinfo(tz_name)).strftime("%Y-%m-%d")
        clean_ch = str(channel or "comment").strip().lower()[:48] or "comment"
        min_cap = max(1, int(max_per_minute or 8))
        day_cap = int(max_per_day)

        async with self._lock:
            conn = self._require_conn()
            async with conn.execute(
                """
                SELECT COUNT(*) AS cnt
                FROM bili_write_budget
                WHERE refunded = 0 AND created_at >= ?
                """,
                (now - 60.0,),
            ) as cur:
                row_m = await cur.fetchone()
                min_used = int(row_m["cnt"] or 0) if row_m is not None else 0
            if min_used >= min_cap:
                return False, None, f"minute_cap_reached:{min_used}/{min_cap}"

            if not is_unlimited_cap(day_cap):
                eff_day_cap = max(1, day_cap)
                async with conn.execute(
                    """
                    SELECT COUNT(*) AS cnt
                    FROM bili_write_budget
                    WHERE refunded = 0 AND day_local = ?
                    """,
                    (day_local,),
                ) as cur:
                    row_d = await cur.fetchone()
                    day_used = int(row_d["cnt"] or 0) if row_d is not None else 0
                if day_used >= eff_day_cap:
                    return False, None, f"day_cap_reached:{day_used}/{eff_day_cap}"

            async with conn.execute(
                """
                INSERT INTO bili_write_budget (channel, day_local, created_at, refunded)
                VALUES (?, ?, ?, 0)
                """,
                (clean_ch, day_local, now),
            ) as cur:
                res_id = int(cur.lastrowid or 0)
            # Prune records older than 7 days to keep table compact
            async with conn.execute(
                "DELETE FROM bili_write_budget WHERE created_at < ?",
                (now - 7.0 * 86_400.0,),
            ):
                pass
            await conn.commit()
        return True, res_id, ""

    async def refund_bili_write_slot(self, reservation_id: int | None) -> bool:
        """Refund a previously reserved write slot ONLY when non-delivery is confirmed."""
        if reservation_id is None or isinstance(reservation_id, bool):
            return False
        try:
            rid = int(reservation_id)
        except (TypeError, ValueError):
            return False
        if rid <= 0:
            return False
        async with self._lock:
            conn = self._require_conn()
            async with conn.execute(
                "UPDATE bili_write_budget SET refunded = 1 WHERE id = ? AND refunded = 0",
                (rid,),
            ) as cur:
                changed = int(cur.rowcount or 0) > 0
            await conn.commit()
        return changed

    async def get_bili_write_budget_snapshot(
        self,
        *,
        max_per_minute: int = 8,
        max_per_day: int = 60,
        tz_name: str = "Asia/Shanghai",
    ) -> dict[str, int]:
        """Return current minute & daily Bilibili global write budget usage."""
        now = float(self._clock())
        day_local = datetime.fromtimestamp(now, tz=_local_tzinfo(tz_name)).strftime("%Y-%m-%d")
        min_cap = max(1, int(max_per_minute or 8))
        day_cap = -1 if is_unlimited_cap(int(max_per_day)) else max(1, int(max_per_day))
        async with self._lock:
            conn = self._require_conn()
            async with conn.execute(
                "SELECT COUNT(*) AS cnt FROM bili_write_budget WHERE refunded = 0 AND created_at >= ?",
                (now - 60.0,),
            ) as cur:
                r_min = await cur.fetchone()
                min_used = int(r_min["cnt"] or 0) if r_min is not None else 0
            async with conn.execute(
                "SELECT COUNT(*) AS cnt FROM bili_write_budget WHERE refunded = 0 AND day_local = ?",
                (day_local,),
            ) as cur:
                r_day = await cur.fetchone()
                day_used = int(r_day["cnt"] or 0) if r_day is not None else 0
        return {
            "minute_used": min_used,
            "minute_limit": min_cap,
            "day_used": day_used,
            "day_limit": day_cap,
        }

    async def list_recent_outbound_bili_comments(
        self,
        *,
        limit: int = 30,
        hours: int = 24,
    ) -> list[str]:
        """Return recent non-empty outbound Bilibili reply texts for repetition detection."""
        cutoff = float(self._clock()) - max(1, int(hours or 24)) * 3600.0
        eff_limit = max(1, min(100, int(limit or 30)))
        async with self._lock:
            conn = self._require_conn()
            async with conn.execute(
                """
                SELECT reply_text
                FROM replied_comments
                WHERE decision = 'reply'
                  AND reply_text != ''
                  AND created_at >= ?
                ORDER BY created_at DESC, rpid DESC
                LIMIT ?
                """,
                (cutoff, eff_limit),
            ) as cur:
                rows = await cur.fetchall()
        return [str(r["reply_text"] or "").strip() for r in rows if str(r["reply_text"] or "").strip()]

    async def count_bili_replies_for_target(
        self,
        *,
        oid: int = 0,
        user_mid: str | int = 0,
        hours: int = 24,
    ) -> dict[str, int]:
        """Count recent Bilibili `decision='reply'` interactions per video (`oid`) and per user (`sender_mid`)."""
        cutoff = float(self._clock()) - max(1, int(hours or 24)) * 3600.0
        eff_oid = max(0, int(oid or 0))
        eff_mid = str(user_mid or "").strip()
        if eff_mid == "0":
            eff_mid = ""

        oid_count = 0
        user_count = 0
        async with self._lock:
            conn = self._require_conn()
            if eff_oid > 0:
                async with conn.execute(
                    """
                    SELECT COUNT(*) AS cnt
                    FROM replied_comments
                    WHERE decision = 'reply'
                      AND oid = ?
                      AND created_at >= ?
                    """,
                    (eff_oid, cutoff),
                ) as cur:
                    r_oid = await cur.fetchone()
                    oid_count = int(r_oid["cnt"] or 0) if r_oid is not None else 0
            if eff_mid:
                async with conn.execute(
                    """
                    SELECT COUNT(*) AS cnt
                    FROM replied_comments
                    WHERE decision = 'reply'
                      AND sender_mid = ?
                      AND created_at >= ?
                    """,
                    (eff_mid, cutoff),
                ) as cur:
                    r_usr = await cur.fetchone()
                    user_count = int(r_usr["cnt"] or 0) if r_usr is not None else 0
        return {"oid_count": oid_count, "user_count": user_count}
