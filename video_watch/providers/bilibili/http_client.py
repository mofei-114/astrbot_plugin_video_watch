"""Pure-HTTP Bilibili provider (b23 resolve, view, tags, WBI AI/CC subtitles, deflate danmaku, playurl, popular, search)."""

from __future__ import annotations

import asyncio
import html
import re
import time
import urllib.parse
import xml.etree.ElementTree as ET
import zlib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from ...media.extractor import MediaExtractionError, mux_dash_streams, probe_video
from ...models import (
    BrowseCandidate,
    HealthStatus,
    HotTopic,
    MediaRef,
    VideoAuthor,
    VideoComment,
    VideoMedia,
    VideoStats,
    WatchConfig,
)
from ...network import build_httpx_client
from ...url_parser import is_valid_bvid, parse_single_url
from ..base import (
    AuthExpiredError,
    BilibiliTransportError,
    InvalidMediaRefError,
    MediaDownloadError,
    MediaTooLargeError,
    NotFoundError,
    RateLimitError,
)
from .auth import BILI_DEFAULT_HEADERS, BILI_DESKTOP_UA, BilibiliAuthManager
from .wbi import WbiSigner

from astrbot.api import logger

BILI_VIEW_URL = "https://api.bilibili.com/x/web-interface/view"
BILI_TAGS_URL = "https://api.bilibili.com/x/tag/archive/tags"
BILI_PLAYER_WBI_V2_URL = "https://api.bilibili.com/x/player/wbi/v2"
BILI_PLAYURL_WBI_URL = "https://api.bilibili.com/x/player/wbi/playurl"
BILI_REPLY_WBI_URL = "https://api.bilibili.com/x/v2/reply/wbi/main"
BILI_REPLY_FALLBACK_URL = "https://api.bilibili.com/x/v2/reply"
BILI_DANMAKU_XML_TEMPLATE = "https://comment.bilibili.com/{cid}.xml"
BILI_POPULAR_URL = "https://api.bilibili.com/x/web-interface/popular"
BILI_SEARCH_WBI_URL = "https://api.bilibili.com/x/web-interface/wbi/search/type"
BILI_HOT_SEARCH_WBI_URL = "https://api.bilibili.com/x/web-interface/wbi/search/square"
BILI_HOT_SEARCH_FALLBACK_URL = "https://s.search.bilibili.com/main/hotword"
BILI_OPUS_DYNAMIC_URL = "https://api.bilibili.com/x/polymer/web-dynamic/v1/detail"
BILI_OPUS_DETAIL_URL = "https://api.bilibili.com/x/polymer/web-dynamic/v1/opus/detail"
BILI_DYNAMIC_FEED_ALL_URL = "https://api.bilibili.com/x/polymer/web-dynamic/v1/feed/all"
BILI_HOME_RCMD_WBI_URL = "https://api.bilibili.com/x/web-interface/wbi/index/top/feed/rcmd"
BILI_HISTORY_CURSOR_URL = "https://api.bilibili.com/x/web-interface/history/cursor"
BILI_SPACE_ARC_SEARCH_WBI_URL = "https://api.bilibili.com/x/space/wbi/arc/search"
BILI_REGION_NEWLIST_URL = "https://api.bilibili.com/x/web-interface/newlist"
BILI_RANKING_V2_URL = "https://api.bilibili.com/x/web-interface/ranking/v2"
BILI_REGION_DYNAMIC_URL = "https://api.bilibili.com/x/web-interface/dynamic/region"
BILI_REGION_RANKING_URL = "https://api.bilibili.com/x/web-interface/ranking/region"
BILI_HEARTBEAT_URL = "https://api.bilibili.com/x/click-interface/web/heartbeat"
BILI_FAV_RESOURCE_LIST_URL = "https://api.bilibili.com/x/v3/fav/resource/list"

_FAV_FID_URL_RE = re.compile(r"(?:[?&](?:fid|media_id)=|/medialist/detail/ml|/favlist\?[^#]*?fid=)(\d{4,20})", re.IGNORECASE)
_FAV_ML_RE = re.compile(r"^(?:ml|fid|media_id)[:=]?\s*(\d{4,20})$", re.IGNORECASE)


def parse_bili_fav_folder_id(raw: Any) -> str:
    """Extract canonical numeric Bilibili favorites folder `media_id` from ID or URL."""
    if raw is None or isinstance(raw, bool):
        return ""
    if isinstance(raw, int):
        return str(raw) if raw > 0 and len(str(raw)) <= 20 else ""
    text = str(raw).strip()
    if not text:
        return ""
    if text.isdigit() and 4 <= len(text) <= 20:
        return text
    m = _FAV_ML_RE.fullmatch(text)
    if m:
        return m.group(1)
    m = _FAV_FID_URL_RE.search(text)
    if m:
        return m.group(1)
    return ""

# Official Bilibili primary partition IDs keyed by canonical Chinese zone name.
CHINESE_ZONE_MAP: dict[str, int] = {
    "动画": 1,
    "番剧": 13,
    "音乐": 3,
    "舞蹈": 129,
    "游戏": 4,
    "知识": 36,
    "科技": 188,
    "运动": 234,
    "汽车": 223,
    "生活": 160,
    "美食": 211,
    "动物圈": 217,
    "鬼畜": 119,
    "时尚": 155,
    "资讯": 202,
    "影视": 181,
}

_ZONE_ALIASES: dict[str, str] = {
    "动物": "动物圈",
    "萌宠": "动物圈",
    "宠物": "动物圈",
    "数码": "科技",
    "科普": "知识",
    "电影": "影视",
    "体育": "运动",
    "健身": "运动",
    "新闻": "资讯",
    "美妆": "时尚",
    "穿搭": "时尚",
}

ZONE_ID_TO_NAME: dict[int, str] = {rid: name for name, rid in CHINESE_ZONE_MAP.items()}

# Standard Bilibili sub-partition `tid`/`typeid` -> primary Chinese zone name mapping
# (2026 `/view` and `/space/arc/search` frequently return empty `tname` with numeric sub-`tid`).
SUB_TID_TO_ZONE_NAME: dict[int, str] = {
    **ZONE_ID_TO_NAME,
    # 科技
    95: "科技", 189: "科技", 190: "科技", 191: "科技", 230: "科技", 231: "科技", 232: "科技", 233: "科技",
    # 生活
    21: "生活", 138: "生活", 161: "生活", 162: "生活", 163: "生活", 174: "生活", 250: "生活", 251: "生活", 254: "生活",
    # 音乐
    28: "音乐", 29: "音乐", 30: "音乐", 31: "音乐", 59: "音乐", 130: "音乐", 193: "音乐", 194: "音乐",
    243: "音乐", 244: "音乐", 265: "音乐", 266: "音乐", 267: "音乐",
    # 运动
    164: "运动", 235: "运动", 236: "运动", 237: "运动", 238: "运动", 239: "运动", 249: "运动",
    # 动物圈
    75: "动物圈", 218: "动物圈", 219: "动物圈", 220: "动物圈", 221: "动物圈", 222: "动物圈",
    # 美食
    76: "美食", 212: "美食", 213: "美食", 214: "美食", 215: "美食",
    # 游戏
    17: "游戏", 19: "游戏", 65: "游戏", 121: "游戏", 136: "游戏", 171: "游戏", 172: "游戏", 173: "游戏",
    # 动画
    24: "动画", 25: "动画", 27: "动画", 47: "动画", 86: "动画", 210: "动画", 253: "动画",
    # 番剧
    32: "番剧", 33: "番剧", 51: "番剧", 152: "番剧",
    # 知识
    122: "知识", 124: "知识", 201: "知识", 207: "知识", 208: "知识", 209: "知识", 228: "知识", 229: "知识",
    # 鬼畜
    22: "鬼畜", 26: "鬼畜", 126: "鬼畜", 127: "鬼畜", 216: "鬼畜",
    # 影视
    85: "影视", 182: "影视", 183: "影视", 184: "影视",
    # 时尚
    157: "时尚", 158: "时尚", 159: "时尚", 192: "时尚", 252: "时尚",
    # 汽车
    176: "汽车", 227: "汽车", 240: "汽车", 245: "汽车", 246: "汽车", 247: "汽车", 248: "汽车",
    # 舞蹈
    20: "舞蹈", 154: "舞蹈", 156: "舞蹈", 198: "舞蹈", 199: "舞蹈", 200: "舞蹈", 255: "舞蹈",
    # 资讯
    203: "资讯", 204: "资讯", 205: "资讯", 206: "资讯",
    # 娱乐
    5: "娱乐", 71: "娱乐", 137: "娱乐", 241: "娱乐", 242: "娱乐",
}

_AUTH_COOKIE_NAMES: frozenset[str] = frozenset(
    ("SESSDATA", "bili_jct", "DedeUserID", "DedeUserID__ckMd5", "sid")
)
_SUBTITLE_TS_RE = re.compile(r"^\s*\[(?:(\d{1,2}):)?(\d{1,2}):(\d{2})\]\s*(.*)$")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
_KANA_RE = re.compile(r"[\u3040-\u30ff]")
_LATIN_CHAR_RE = re.compile(r"[a-zA-Z]")
_ASCII_WORD_RE = re.compile(r"[a-z0-9]{2,}")
_ILLEGAL_XML_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_CDN_HEADERS: dict[str, str] = {
    "User-Agent": BILI_DESKTOP_UA,
    "Referer": "https://www.bilibili.com/",
}


def _safe_int(value: Any, default: int = 0) -> int:
    """Parse Bilibili stat/timestamp integers safely (handles `'--'`, None, floats, booleans)."""
    if value is None or isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    s = str(value).strip()
    if not s or s == "--":
        return default
    try:
        return int(s)
    except ValueError:
        try:
            return int(float(s))
        except ValueError:
            return default


def resolve_zone_name_from_tid(
    tname: Any = "",
    *,
    tid: Any = 0,
    typeid: Any = 0,
    fallback: str = "",
) -> str:
    """Resolve a non-empty Chinese zone name from `tname`, falling back to `SUB_TID_TO_ZONE_NAME`."""
    cleaned = str(tname or "").strip()
    if cleaned:
        return cleaned
    for raw_id in (tid, typeid):
        num = _safe_int(raw_id, 0)
        if num > 0 and num in SUB_TID_TO_ZONE_NAME:
            return SUB_TID_TO_ZONE_NAME[num]
    return (fallback or "").strip()


def resolve_zone_ids(zone_names: Sequence[str]) -> list[tuple[int, str]]:
    """Resolve Chinese Bilibili zone names into deduplicated `(rid, canonical_name)` tuples."""
    resolved: list[tuple[int, str]] = []
    seen_rids: set[int] = set()
    for raw in zone_names or ():
        name = str(raw or "").strip()
        if not name:
            continue
        canonical = name if name in CHINESE_ZONE_MAP else _ZONE_ALIASES.get(name, "")
        if not canonical:
            continue
        rid = CHINESE_ZONE_MAP[canonical]
        if rid not in seen_rids:
            seen_rids.add(rid)
            resolved.append((rid, canonical))
    return resolved


def _parse_bili_stat_text(value: Any) -> int:
    """Parse Bilibili formatted stat counts like `'1.2万'`, `'3.4亿'`, or `'532'` into ints."""
    if value is None or isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        return max(0, int(value))
    text = str(value).strip()
    if not text or text == "--":
        return 0
    mult = 1.0
    if text.endswith("万"):
        mult = 10_000.0
        text = text[:-1].strip()
    elif text.endswith("亿"):
        mult = 100_000_000.0
        text = text[:-1].strip()
    try:
        return max(0, int(round(float(text) * mult)))
    except ValueError:
        return 0


def classify_endpoint_group(url: str) -> str:
    """Map a Bilibili URL to its isolated EndpointRiskGate group name."""
    low = (url or "").lower()
    if "/web-dynamic/v1/feed/all" in low:
        return "following"
    if "/top/feed/rcmd" in low:
        return "rcmd"
    if "/search/" in low or "hotword" in low:
        return "search"
    if "/x/space/" in low:
        return "space"
    if (
        "/popular" in low
        or "/newlist" in low
        or "/ranking/v2" in low
        or "/dynamic/region" in low
        or "/ranking/region" in low
    ):
        return "popular"
    if "/web-interface/view" in low or "/archive/tags" in low:
        return "view"
    if "/playurl" in low:
        return "playurl"
    if "/player/wbi/v2" in low or "aisubtitle" in low:
        return "subtitle"
    if "comment.bilibili.com" in low or "danmaku" in low:
        return "danmaku"
    if "/history/cursor" in low or "/heartbeat" in low:
        return "history"
    if "/x/v3/fav/" in low:
        return "fav"
    return "other"


@dataclass(slots=True)
class _RiskGroupState:
    strikes: int = 0
    blocked_until: float = 0.0
    last_cooldown_s: float = 0.0


class EndpointRiskGate:
    """Per-endpoint-group 412 / -352 risk isolation with progressive cooldowns (30->60->120->300s).

    A single rate-limited endpoint group (e.g. `space` or `search`) enters progressive
    cooldown independently without blocking unrelated groups (e.g. `view`, `popular`, `rcmd`).
    """

    COOLDOWN_STEPS: tuple[float, ...] = (30.0, 60.0, 120.0, 300.0)
    KNOWN_GROUPS: frozenset[str] = frozenset(
        ("rcmd", "search", "space", "popular", "view", "playurl", "subtitle", "danmaku", "history", "fav")
    )

    def __init__(
        self,
        *,
        cooldown_steps: Sequence[float] = COOLDOWN_STEPS,
        clock: Callable[[], float] | None = None,
    ) -> None:
        steps = tuple(max(1.0, float(s)) for s in cooldown_steps if float(s) > 0)
        self._steps: tuple[float, ...] = steps or self.COOLDOWN_STEPS
        self._clock: Callable[[], float] = clock or time.monotonic
        self._states: dict[str, _RiskGroupState] = {}

    def _norm_group(self, group: str) -> str:
        g = (group or "other").strip().lower()
        return g or "other"

    def remaining_cooldown(self, group: str) -> float:
        key = self._norm_group(group)
        st = self._states.get(key)
        if st is None or st.blocked_until <= 0.0:
            return 0.0
        rem = st.blocked_until - self._clock()
        if rem <= 0.0:
            st.blocked_until = 0.0
            return 0.0
        return rem

    def is_blocked(self, group: str) -> bool:
        return self.remaining_cooldown(group) > 0.0

    def record_risk_hit(self, group: str) -> float:
        """Record a 412 / -352 / -412 hit for `group` and return the applied cooldown in seconds."""
        key = self._norm_group(group)
        st = self._states.get(key)
        if st is None:
            st = _RiskGroupState()
            self._states[key] = st
        step_idx = min(st.strikes, len(self._steps) - 1)
        cooldown = self._steps[step_idx]
        st.strikes += 1
        st.last_cooldown_s = cooldown
        st.blocked_until = self._clock() + cooldown
        return cooldown

    def record_success(self, group: str) -> None:
        """Reset strike count and cooldown for `group` after a healthy response."""
        key = self._norm_group(group)
        st = self._states.get(key)
        if st is not None:
            st.strikes = 0
            st.blocked_until = 0.0
            st.last_cooldown_s = 0.0

    def reset(self, group: str | None = None) -> None:
        if group is None:
            self._states.clear()
        else:
            self._states.pop(self._norm_group(group), None)

    def status(self) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for key, st in self._states.items():
            rem = self.remaining_cooldown(key)
            out[key] = {
                "blocked": rem > 0.0,
                "remaining_s": round(rem, 1),
                "strikes": st.strikes,
                "last_cooldown_s": st.last_cooldown_s,
            }
        return out


def _extract_topical_2grams(text: str) -> set[str]:
    """Extract CJK character 2-grams and lowercase alphanumeric tokens for topical overlap checks."""
    low = (text or "").lower()
    grams: set[str] = set()
    for run in _CJK_RUN_RE.findall(low):
        if len(run) >= 2:
            for i in range(len(run) - 1):
                grams.add(run[i : i + 2])
    for word in _ASCII_WORD_RE.findall(low):
        grams.add(word)
    return grams


def _has_script_mismatch(ref_text: str, sub_text: str) -> bool:
    """Return True when title/desc and subtitle are predominantly in different scripts (e.g. CJK vs EN/JP)."""
    ref_cjk = sum(len(m) for m in _CJK_RUN_RE.findall(ref_text))
    ref_latin = len(_LATIN_CHAR_RE.findall(ref_text))
    ref_kana = len(_KANA_RE.findall(ref_text))
    ref_total = ref_cjk + ref_latin + ref_kana

    sub_cjk = sum(len(m) for m in _CJK_RUN_RE.findall(sub_text))
    sub_latin = len(_LATIN_CHAR_RE.findall(sub_text))
    sub_kana = len(_KANA_RE.findall(sub_text))
    sub_total = sub_cjk + sub_latin + sub_kana

    if ref_total < 4 or sub_total < 8:
        return False
    ref_cjk_ratio = ref_cjk / float(ref_total)
    sub_cjk_ratio = sub_cjk / float(sub_total)
    ref_kana_ratio = ref_kana / float(ref_total)
    sub_kana_ratio = sub_kana / float(sub_total)

    # CJK Chinese title vs English/Latin subtitle (or vice versa)
    if ref_cjk_ratio >= 0.40 and sub_cjk_ratio < 0.15:
        return True
    if sub_cjk_ratio >= 0.40 and ref_cjk_ratio < 0.15:
        return True
    # Chinese title (no kana) vs Japanese subtitle (significant kana)
    if ref_kana_ratio < 0.05 and sub_kana_ratio >= 0.12:
        return True
    return False


def validate_subtitle_track(
    cues: Any,
    *,
    title: str = "",
    desc: str = "",
    duration_s: float = 0.0,
    min_overlap: float = 0.02,
    is_ai_subtitle: bool = True,
) -> tuple[bool, str]:
    """Validate Bilibili subtitle cues for timestamp sanity, encoding integrity, and AI 2-gram overlap.

    Accepts either raw Bilibili subtitle JSON `body` (`list[Mapping]` with `from`/`to`/`content`)
    or pre-formatted subtitle lines (`list[str]` such as `"[00:01] ..."`).
    Skips the 2-gram title overlap check for official human CC tracks (`is_ai_subtitle=False`)
    and when title vs subtitle scripts mismatch (e.g. Chinese title + English/Japanese CC).
    Returns `(is_valid, reason)`.
    """
    if not isinstance(cues, (list, tuple)) or not cues:
        return False, "empty_subtitles"

    texts: list[str] = []
    start_times: list[float] = []
    inverted_ranges = 0
    range_checks = 0

    for entry in cues:
        if isinstance(entry, Mapping):
            content = " ".join(str(entry.get("content") or "").split()).strip()
            if not content:
                continue
            texts.append(content)
            raw_from = entry.get("from")
            raw_to = entry.get("to")
            try:
                if raw_from is not None:
                    t_from = float(raw_from)
                    start_times.append(t_from)
                    if raw_to is not None:
                        t_to = float(raw_to)
                        range_checks += 1
                        if t_from > t_to + 1.0:
                            inverted_ranges += 1
            except (TypeError, ValueError):
                pass
        elif isinstance(entry, str):
            line = entry.strip()
            if not line:
                continue
            m = _SUBTITLE_TS_RE.match(line)
            if m:
                hrs = int(m.group(1) or 0)
                mins = int(m.group(2))
                secs = int(m.group(3))
                body = m.group(4).strip()
                if body:
                    start_times.append(float(hrs * 3600 + mins * 60 + secs))
                    texts.append(body)
            else:
                texts.append(line)

    if not texts:
        return False, "empty_subtitles"

    joined = " ".join(texts)
    total_chars = len(joined)
    bad_chars = joined.count("\ufffd") + sum(
        1 for ch in joined if ord(ch) < 32 and ch not in ("\n", "\r", "\t")
    )
    if total_chars > 0 and (bad_chars / float(total_chars)) > 0.15:
        return False, "corrupt_encoding"

    if start_times:
        if any(ts < -1.0 for ts in start_times):
            return False, "negative_timestamp"
        if range_checks >= 3 and (inverted_ranges / float(range_checks)) > 0.5:
            return False, "invalid_cue_ranges"
        if len(start_times) >= 4:
            backwards = sum(
                1
                for prev, curr in zip(start_times, start_times[1:])
                if curr + 2.0 < prev
            )
            if (backwards / float(len(start_times) - 1)) > 0.35:
                return False, "timestamps_unordered"
        if duration_s > 0.0:
            max_ts = max(start_times)
            allowed_max = max(duration_s * 1.35 + 15.0, duration_s + 30.0)
            if max_ts > allowed_max:
                return False, f"timestamp_exceeds_duration:{max_ts:.1f}s>{duration_s:.1f}s"

    ref_text = f"{title or ''} {desc or ''}".strip()
    if is_ai_subtitle and ref_text and not _has_script_mismatch(ref_text, joined):
        ref_grams = _extract_topical_2grams(ref_text)
        sub_grams = _extract_topical_2grams(joined)
        if len(ref_grams) >= 6 and len(sub_grams) >= 12:
            denom = float(min(len(ref_grams), len(sub_grams)))
            overlap = len(ref_grams & sub_grams) / denom if denom > 0 else 0.0
            if overlap < min_overlap:
                return False, f"low_topical_overlap:{overlap:.3f}"

    return True, "ok"


def strip_html_tags(text: str) -> str:
    """Strip Bilibili search `<em class=\"keyword\">` highlights and unescape HTML entities."""
    if not text:
        return ""
    cleaned = _HTML_TAG_RE.sub("", str(text))
    return html.unescape(cleaned).strip()


def normalize_bili_url(url: str) -> str:
    """Normalize protocol-relative `//...` Bilibili asset/subtitle URLs to `https://`."""
    cleaned = (url or "").strip()
    if cleaned.startswith("//"):
        return "https:" + cleaned
    if cleaned.startswith("http://"):
        return "https://" + cleaned[len("http://") :]
    return cleaned


def is_valid_ai_subtitle_url(sub_url: str, aid: int, cid: int) -> bool:
    """Guard against Bilibili's stale/wrong-video AI subtitle bug.

    For `/ai_subtitle/` URLs whose filename stem is at least 20 chars, the stem MUST
    begin with `f"{aid}{cid}"`.
    """
    url = normalize_bili_url(sub_url)
    if not url:
        return False
    if "/ai_subtitle/" not in url:
        return True
    parsed = urllib.parse.urlparse(url)
    stem = Path(parsed.path).stem
    if len(stem) >= 20 and aid > 0 and cid > 0:
        return stem.startswith(f"{aid}{cid}")
    return True


def _format_sec(sec: float) -> str:
    s = max(0, int(sec))
    mins, rem = divmod(s, 60)
    return f"{mins:02d}:{rem:02d}"


def format_subtitle_lines(
    body: Any,
    *,
    max_lines: int = 80,
    max_chars: int = 3200,
) -> list[str]:
    """Convert Bilibili subtitle JSON `body[]` into compact, deduplicated lines."""
    if not isinstance(body, list):
        return []
    lines: list[str] = []
    total_chars = 0
    last_text = ""
    for entry in body:
        if not isinstance(entry, Mapping):
            continue
        text = " ".join(str(entry.get("content") or "").split()).strip()
        if not text or text == last_text:
            continue
        last_text = text
        try:
            ts = float(entry.get("from", 0.0) or 0.0)
            line = f"[{_format_sec(ts)}] {text}"
        except (TypeError, ValueError):
            line = text
        if total_chars + len(line) > max_chars:
            break
        lines.append(line)
        total_chars += len(line)
        if len(lines) >= max_lines:
            break
    return lines


def parse_danmaku_xml(
    raw_bytes: bytes,
    *,
    max_items: int = 18,
    deduplicate: bool = True,
) -> list[str]:
    """Decompress raw-deflate (or plain) Bilibili danmaku XML and evenly sample lines."""
    if not raw_bytes:
        return []
    xml_bytes = raw_bytes
    stripped = raw_bytes.lstrip()
    if not stripped.startswith(b"<"):
        decompressed: bytes | None = None
        for wbits in (-zlib.MAX_WBITS, zlib.MAX_WBITS, zlib.MAX_WBITS | 16):
            try:
                decompressed = zlib.decompress(raw_bytes, wbits)
                break
            except zlib.error:
                continue
        if decompressed is None:
            return []
        xml_bytes = decompressed

    try:
        xml_text = _ILLEGAL_XML_CHARS_RE.sub(
            "", xml_bytes.decode("utf-8", errors="replace")
        )
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []

    entries: list[tuple[float, str]] = []
    seen_texts: set[str] = set()
    for elem in root.iter("d"):
        txt = " ".join((elem.text or "").split()).strip()
        if not txt or len(txt) < 2:
            continue
        if deduplicate:
            norm_key = txt.lower()
            if norm_key in seen_texts:
                continue
            seen_texts.add(norm_key)
        p_attr = str(elem.attrib.get("p") or "")
        sec = 0.0
        if p_attr:
            first_part = p_attr.split(",", 1)[0]
            try:
                sec = max(0.0, float(first_part))
            except ValueError:
                sec = 0.0
        entries.append((sec, txt[:80]))

    if not entries:
        return []
    entries.sort(key=lambda item: item[0])

    cap = max(1, int(max_items))
    if len(entries) <= cap:
        selected = entries
    else:
        step = (len(entries) - 1) / float(cap - 1)
        selected = [entries[round(i * step)] for i in range(cap)]

    return [f"[{_format_sec(sec)}] {txt}" for sec, txt in selected]


def _parse_duration_str_to_s(raw: Any) -> float:
    if isinstance(raw, (int, float)):
        return max(0.0, float(raw))
    text = str(raw or "").strip()
    if not text:
        return 0.0
    if text.isdigit():
        return float(int(text))
    parts = text.split(":")
    try:
        nums = [int(p) for p in parts]
    except ValueError:
        return 0.0
    if len(nums) == 2:
        return float(nums[0] * 60 + nums[1])
    if len(nums) == 3:
        return float(nums[0] * 3600 + nums[1] * 60 + nums[2])
    return 0.0


def is_h264_codec(codec: str) -> bool:
    """Return True if codec label is H.264/AVC or unspecified (safe for QQ playback)."""
    low = (codec or "").strip().lower()
    if not low:
        return True
    return any(tag in low for tag in ("h264", "avc", "x264"))


def estimate_qq_video_feasibility(
    media: VideoMedia,
    *,
    max_bytes: int,
    max_duration_s: float = 180.0,
    require_h264: bool = True,
) -> tuple[bool, str]:
    """Pre-check whether a Bilibili video is feasible for QQ direct H.264 MP4 delivery."""
    if media.media_type == "note":
        return False, "note_not_video"
    if max_duration_s > 0 and media.duration_s > max_duration_s:
        return False, f"duration_exceeded:{media.duration_s:.0f}s>{max_duration_s:.0f}s"
    if not media.preferred_download_urls(prefer_lowbr=True):
        return False, "no_play_urls"
    if require_h264 and media.video_codec and not is_h264_codec(media.video_codec):
        return False, f"non_h264_codec:{media.video_codec}"
    if max_bytes > 0 and media.estimated_video_bytes > max_bytes:
        return False, f"estimated_size_exceeded:{media.estimated_video_bytes}>{max_bytes}"
    return True, "feasible"


def _collect_durl_info(durl_list: Any) -> tuple[list[str], int, str]:
    urls: list[str] = []
    seen: set[str] = set()
    total_size = 0
    if not isinstance(durl_list, list):
        return urls, 0, ""
    for entry in durl_list:
        if not isinstance(entry, Mapping):
            continue
        try:
            total_size += max(0, int(entry.get("size") or 0))
        except (TypeError, ValueError):
            pass
        for candidate in (entry.get("url"), *(entry.get("backup_url") or ())):
            if isinstance(candidate, str):
                u = normalize_bili_url(candidate)
                if u.startswith("https://") and u not in seen:
                    seen.add(u)
                    urls.append(u)
    codec = "avc" if urls else ""
    return urls, total_size, codec


def _collect_durl_urls(durl_list: Any) -> list[str]:
    urls, _size, _codec = _collect_durl_info(durl_list)
    return urls


def _normalize_dash_codec(track: Mapping[str, Any]) -> str:
    codecs = str(track.get("codecs") or "").lower()
    try:
        codecid = int(track.get("codecid") or 0)
    except (TypeError, ValueError):
        codecid = 0
    if "avc" in codecs or "h264" in codecs or codecid == 7:
        return "avc"
    if "hev" in codecs or "hvc" in codecs or "h265" in codecs or codecid == 12:
        return "hevc"
    if "av01" in codecs or "av1" in codecs or codecid == 13:
        return "av01"
    return codecs[:16]


def _pick_compact_dash_tracks_with_meta(
    dash: Mapping[str, Any],
    *,
    duration_s: float = 0.0,
) -> tuple[list[str], list[str], int, str]:
    """Select smallest H.264/AVC (strictly preferred over HEVC/AV1 for QQ playback) DASH tracks."""
    videos = [v for v in (dash.get("video") or []) if isinstance(v, Mapping)]
    audios = [a for a in (dash.get("audio") or []) if isinstance(a, Mapping)]

    def _vid_sort_key(v: Mapping[str, Any]) -> tuple[int, int, int]:
        qn = int(v.get("id") or 999)
        norm_codec = _normalize_dash_codec(v)
        is_avc = 0 if norm_codec == "avc" else 1
        over_480 = 0 if qn <= 32 else 1
        bw = int(v.get("bandwidth") or 0)
        # Strictly prefer H.264/AVC so QQ never renders HEVC/AV1 black screens!
        return (is_avc, over_480, bw)

    videos.sort(key=_vid_sort_key)
    audios.sort(key=lambda a: int(a.get("bandwidth") or 0))

    avc_videos = [v for v in videos if _normalize_dash_codec(v) == "avc"]
    chosen_videos = avc_videos[:2] if avc_videos else videos[:2]
    chosen_codec = _normalize_dash_codec(chosen_videos[0]) if chosen_videos else ""

    v_urls: list[str] = []
    for v in chosen_videos:
        for cand in (
            v.get("baseUrl"),
            v.get("base_url"),
            *(v.get("backupUrl") or ()),
            *(v.get("backup_url") or ()),
        ):
            if isinstance(cand, str):
                u = normalize_bili_url(cand)
                if u.startswith("https://") and u not in v_urls:
                    v_urls.append(u)

    a_urls: list[str] = []
    for a in audios[:2]:
        for cand in (
            a.get("baseUrl"),
            a.get("base_url"),
            *(a.get("backupUrl") or ()),
            *(a.get("backup_url") or ()),
        ):
            if isinstance(cand, str):
                u = normalize_bili_url(cand)
                if u.startswith("https://") and u not in a_urls:
                    a_urls.append(u)

    eff_dur = float(dash.get("duration") or duration_s or 0.0)
    v_bw = int(chosen_videos[0].get("bandwidth") or 0) if chosen_videos else 0
    a_bw = int(audios[0].get("bandwidth") or 0) if audios else 0
    est_bytes = (
        int(((v_bw + a_bw) * eff_dur / 8.0) * 1.05)
        if (eff_dur > 0 and v_bw > 0)
        else 0
    )
    return v_urls, a_urls, est_bytes, chosen_codec


def _pick_compact_dash_tracks(dash: Mapping[str, Any]) -> tuple[list[str], list[str]]:
    """Select smallest H.264/AVC DASH video & smallest audio URLs."""
    v_urls, a_urls, _est, _codec = _pick_compact_dash_tracks_with_meta(dash)
    return v_urls, a_urls


def _parse_bili_comments(payload: Mapping[str, Any], *, limit: int) -> list[VideoComment]:
    data = payload.get("data")
    if not isinstance(data, Mapping):
        return []
    raw_items: list[Mapping[str, Any]] = []
    for key in ("top_replies", "replies"):
        node = data.get(key)
        if isinstance(node, list):
            for item in node:
                if isinstance(item, Mapping):
                    raw_items.append(item)

    comments: list[VideoComment] = []
    seen: set[str] = set()
    for item in raw_items:
        rpid = str(item.get("rpid_str") or item.get("rpid") or "").strip()
        content = item.get("content")
        text = (
            str(content.get("message") or "").strip()
            if isinstance(content, Mapping)
            else ""
        )
        if not text:
            continue
        dedup_key = rpid or text
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        member = item.get("member") if isinstance(item.get("member"), Mapping) else {}
        reply_ctrl = (
            item.get("reply_control")
            if isinstance(item.get("reply_control"), Mapping)
            else {}
        )
        comments.append(
            VideoComment(
                cid=rpid,
                text=text,
                author_name=str(member.get("uname") or "").strip(),
                digg_count=int(item.get("like") or 0),
                create_time=int(item.get("ctime") or 0),
                ip_label=str(reply_ctrl.get("location") or "").replace("IP属地：", "").strip(),
                reply_comment_total=int(item.get("rcount") or item.get("count") or 0),
            )
        )
        if len(comments) >= limit:
            break
    return comments


def _format_error_detail(exc: BaseException | None) -> str:
    """Format an exception with its class name so empty-message errors never render blank."""
    if exc is None:
        return "unknown error"
    detail = str(exc).strip()
    exc_type = type(exc).__name__
    return f"{exc_type}: {detail}" if detail else exc_type


class BilibiliHttpClient:
    """Pure-HTTP Bilibili video, opus, subtitle, danmaku, popular & search provider."""

    platform = "bilibili"

    def __init__(
        self,
        auth: BilibiliAuthManager,
        config: WatchConfig | None = None,
        *,
        wbi_signer: WbiSigner | None = None,
        http_client: httpx.AsyncClient | None = None,
        risk_gate: EndpointRiskGate | None = None,
    ) -> None:
        self.auth = auth
        self.config = config or WatchConfig()
        self.wbi_signer = wbi_signer or WbiSigner()
        self._client = http_client
        self._owns_client = http_client is None
        self._cdn_client: httpx.AsyncClient | None = None
        self._owns_cdn_transport: bool = False
        self.risk_gate = risk_gate or EndpointRiskGate()

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = build_httpx_client(
                self.config,
                headers=dict(BILI_DEFAULT_HEADERS),
                follow_redirects=True,
                timeout=self.config.http_timeout_s,
            )
            self._owns_client = True
        return self._client

    def _get_cdn_client(self) -> httpx.AsyncClient:
        """Dedicated cookie-less httpx client for CDN fetches so auth cookies NEVER leak on 301/302 redirects."""
        if self._cdn_client is None:
            shared_transport = (
                getattr(self._client, "_transport", None)
                if (self._client is not None and not self._owns_client)
                else None
            )

            async def _strip_cdn_cookies(request: httpx.Request) -> None:
                for hdr in list(request.headers.keys()):
                    if hdr.lower() == "cookie":
                        del request.headers[hdr]

            kwargs: dict[str, Any] = {
                "headers": dict(_CDN_HEADERS),
                "follow_redirects": True,
                "timeout": self.config.download_timeout_s,
                "event_hooks": {"request": [_strip_cdn_cookies]},
            }
            if shared_transport is not None:
                kwargs["transport"] = shared_transport
                self._owns_cdn_transport = False
            else:
                self._owns_cdn_transport = True
            self._cdn_client = build_httpx_client(self.config, **kwargs)
        # Ensure CDN client jar stays permanently cookie-free across requests/redirects.
        if self._cdn_client.cookies:
            self._cdn_client.cookies.clear()
        return self._cdn_client

    async def close(self) -> None:
        if self._cdn_client is not None:
            if self._owns_cdn_transport:
                await self._cdn_client.aclose()
            self._cdn_client = None
            self._owns_cdn_transport = False
        if self._client is not None and self._owns_client:
            await self._client.aclose()
            self._client = None

    async def __aenter__(self) -> BilibiliHttpClient:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()

    # ------------------------------------------------------------------
    # Core API Request Helpers (EndpointRiskGate + buvid + WBI + 1x retry)
    # ------------------------------------------------------------------

    def _build_api_headers(
        self,
        *,
        cookies: Mapping[str, str] | None = None,
        referer: str | None = None,
    ) -> dict[str, str]:
        headers = dict(BILI_DEFAULT_HEADERS)
        if referer:
            headers["Referer"] = referer
            parsed = urllib.parse.urlparse(referer)
            if parsed.scheme and parsed.netloc:
                headers["Origin"] = f"{parsed.scheme}://{parsed.netloc}"
        if cookies:
            headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items())
        return headers

    def _build_cdn_request(
        self,
        url: str,
        *,
        timeout_s: float,
        extra_headers: Mapping[str, str] | None = None,
    ) -> httpx.Request:
        """Build a strictly cookie-free CDN request so auth cookies NEVER leak to media CDNs."""
        headers = dict(_CDN_HEADERS)
        if extra_headers:
            for k, v in extra_headers.items():
                if k.lower() != "cookie":
                    headers[k] = v
        req = httpx.Request("GET", url, headers=headers)
        req.extensions["timeout"] = httpx.Timeout(timeout_s).as_dict()
        return req

    async def _api_get(
        self,
        url: str,
        *,
        params: Mapping[str, Any] | None = None,
        signed: bool = False,
        include_auth: bool = True,
        raise_on_auth_expired: bool = False,
        risk_group: str | None = None,
        referer: str | None = None,
    ) -> dict[str, Any]:
        group = risk_group or classify_endpoint_group(url)
        rem_cd = self.risk_gate.remaining_cooldown(group)
        if rem_cd > 0.0:
            raise RateLimitError(
                f"Bilibili endpoint group '{group}' in risk cooldown ({rem_cd:.1f}s remaining)"
            )

        client = self._get_client()
        await self.auth.ensure_buvid()
        if self.auth.last_wbi_urls[0] and not self.wbi_signer.has_valid_keys:
            self.wbi_signer.set_keys_from_urls(*self.auth.last_wbi_urls)

        last_err: Exception | None = None
        for attempt in range(2):
            cookies = self.auth.get_cookies_dict(include_auth=include_auth)
            headers = self._build_api_headers(cookies=cookies, referer=referer)

            req_params: dict[str, Any] = dict(params or {})
            if signed:
                req_params = await self.wbi_signer.sign(
                    req_params,
                    client,
                    headers=headers,
                    cookies=cookies,
                    force_refresh=(attempt > 0),
                    timeout_s=self.config.http_timeout_s,
                )

            try:
                resp = await client.get(
                    url,
                    params=req_params,
                    headers=headers,
                    timeout=self.config.http_timeout_s,
                )
            except httpx.HTTPError as exc:
                last_err = BilibiliTransportError(
                    f"Bilibili HTTP GET failed ({url}): {_format_error_detail(exc)}"
                )
                if attempt == 0:
                    continue
                raise last_err from exc

            if resp.status_code == 412:
                self.wbi_signer.invalidate()
                if attempt == 0:
                    try:
                        await self.auth.ensure_buvid(force_refresh=True)
                    except Exception:
                        pass
                    continue
                cd = self.risk_gate.record_risk_hit(group)
                raise RateLimitError(
                    f"Bilibili HTTP 412 risk control on {url} (group={group}, cooldown={cd:.0f}s)"
                )

            if resp.status_code == 404:
                raise NotFoundError(f"Bilibili resource not found (HTTP 404): {url}")
            if resp.status_code != 200:
                raise BilibiliTransportError(
                    f"Bilibili HTTP {resp.status_code} on {url}"
                )

            try:
                payload = resp.json()
            except ValueError as exc:
                raise BilibiliTransportError(
                    f"Bilibili returned invalid JSON on {url}"
                ) from exc
            if not isinstance(payload, Mapping):
                raise BilibiliTransportError(
                    f"Bilibili returned non-object JSON on {url}"
                )

            code = int(payload.get("code", 0) or 0)
            message = str(payload.get("message") or payload.get("msg") or "")
            if code == -352:
                self.wbi_signer.invalidate()
                if attempt == 0:
                    try:
                        await self.auth.ensure_buvid(force_refresh=True)
                    except Exception:
                        pass
                    continue
                cd = self.risk_gate.record_risk_hit(group)
                raise RateLimitError(
                    f"Bilibili WBI risk control (-352) on {url} (group={group}, cooldown={cd:.0f}s): {message}"
                )
            if code == -412:
                cd = self.risk_gate.record_risk_hit(group)
                raise RateLimitError(
                    f"Bilibili risk control (-412) on {url} (group={group}, cooldown={cd:.0f}s): {message}"
                )
            if code == -101 and raise_on_auth_expired:
                raise AuthExpiredError(f"Bilibili auth expired (-101): {message}")
            if code in (-404, 62002, 62004, 62012):
                raise NotFoundError(f"Bilibili video unavailable (code={code}): {message}")

            self.risk_gate.record_success(group)
            return dict(payload)

        if last_err is not None:
            raise last_err
        raise BilibiliTransportError(f"Bilibili request failed on {url}")

    async def _api_post(
        self,
        url: str,
        *,
        data: Mapping[str, Any] | None = None,
        include_auth: bool = True,
        risk_group: str | None = None,
        referer: str | None = None,
    ) -> dict[str, Any]:
        group = risk_group or classify_endpoint_group(url)
        rem_cd = self.risk_gate.remaining_cooldown(group)
        if rem_cd > 0.0:
            raise RateLimitError(
                f"Bilibili endpoint group '{group}' in risk cooldown ({rem_cd:.1f}s remaining)"
            )

        client = self._get_client()
        await self.auth.ensure_buvid()
        cookies = self.auth.get_cookies_dict(include_auth=include_auth)
        headers = self._build_api_headers(cookies=cookies, referer=referer)

        try:
            resp = await client.post(
                url,
                data=dict(data or {}),
                headers=headers,
                timeout=self.config.http_timeout_s,
            )
        except httpx.HTTPError as exc:
            raise BilibiliTransportError(
                f"Bilibili HTTP POST failed ({url}): {_format_error_detail(exc)}"
            ) from exc

        if resp.status_code == 412:
            cd = self.risk_gate.record_risk_hit(group)
            raise RateLimitError(
                f"Bilibili HTTP 412 risk control on {url} (group={group}, cooldown={cd:.0f}s)"
            )
        if resp.status_code != 200:
            raise BilibiliTransportError(f"Bilibili HTTP {resp.status_code} on {url}")

        try:
            payload = resp.json()
        except ValueError as exc:
            raise BilibiliTransportError(f"Bilibili returned invalid JSON on {url}") from exc
        if not isinstance(payload, Mapping):
            raise BilibiliTransportError(f"Bilibili returned non-object JSON on {url}")

        code = int(payload.get("code", 0) or 0)
        if code in (-352, -412):
            cd = self.risk_gate.record_risk_hit(group)
            raise RateLimitError(
                f"Bilibili risk control ({code}) on {url} (group={group}, cooldown={cd:.0f}s)"
            )

        self.risk_gate.record_success(group)
        return dict(payload)

    # ------------------------------------------------------------------
    # URL / Short-Link Resolution
    # ------------------------------------------------------------------

    async def resolve_ref(self, ref_or_url: MediaRef | str) -> MediaRef:
        """Resolve `b23.tv` / `bili2233.cn` short links or normalize a Bilibili ref."""
        if isinstance(ref_or_url, MediaRef):
            ref = ref_or_url
        else:
            parsed = parse_single_url(str(ref_or_url))
            if parsed is None or parsed.platform != "bilibili":
                raise InvalidMediaRefError(f"Not a valid Bilibili reference: {ref_or_url!r}")
            ref = parsed

        if not ref.is_short_link:
            return ref

        await self.auth.ensure_buvid()
        client = self._get_client()
        headers = dict(BILI_DEFAULT_HEADERS)
        cookie_hdr = self.auth.get_cookie_header(include_auth=False)
        if cookie_hdr:
            headers["Cookie"] = cookie_hdr

        try:
            resp = await client.get(
                ref.raw_url,
                headers=headers,
                follow_redirects=True,
                timeout=self.config.http_timeout_s,
            )
        except httpx.HTTPError as exc:
            raise BilibiliTransportError(
                f"Failed to resolve Bilibili short link {ref.raw_url}: {_format_error_detail(exc)}"
            ) from exc

        final_url = str(resp.url)
        resolved = parse_single_url(final_url)
        if resolved is None or resolved.platform != "bilibili" or resolved.is_short_link:
            raise InvalidMediaRefError(
                f"Bilibili short link did not redirect to a video/opus: {final_url}"
            )
        resolved.source = ref.source
        if ref.title_hint and not resolved.title_hint:
            resolved.title_hint = ref.title_hint
        return resolved

    # ------------------------------------------------------------------
    # Media Detail, Subtitles, Danmaku & Playurl
    # ------------------------------------------------------------------

    async def _fetch_opus_media(self, ref: MediaRef) -> VideoMedia:
        opus_id = (ref.media_id or "").strip()
        if not opus_id:
            raise InvalidMediaRefError("Missing Bilibili opus/dynamic ID")

        data: Mapping[str, Any] | None = None
        for url, params in (
            (BILI_OPUS_DYNAMIC_URL, {"id": opus_id, "features": "itemOpusStyle"}),
            (BILI_OPUS_DETAIL_URL, {"id": opus_id}),
        ):
            try:
                payload = await self._api_get(url, params=params, signed=False)
                if int(payload.get("code", -1)) == 0 and isinstance(payload.get("data"), Mapping):
                    data = payload["data"]
                    break
            except NotFoundError:
                raise
            except Exception as exc:
                logger.debug(
                    "Opus fetch attempt failed (%s): %s", url, _format_error_detail(exc)
                )

        if data is None:
            raise NotFoundError(f"Bilibili opus/dynamic {opus_id} not found")

        item = data.get("item") if isinstance(data.get("item"), Mapping) else data
        modules = item.get("modules") if isinstance(item.get("modules"), Mapping) else {}
        mod_author = modules.get("module_author") if isinstance(modules.get("module_author"), Mapping) else {}
        mod_dyn = modules.get("module_dynamic") if isinstance(modules.get("module_dynamic"), Mapping) else {}
        mod_stat = modules.get("module_stat") if isinstance(modules.get("module_stat"), Mapping) else {}

        title = ""
        desc = ""
        image_urls: list[str] = []

        desc_node = mod_dyn.get("desc")
        if isinstance(desc_node, Mapping):
            desc = str(desc_node.get("text") or "").strip()

        major = mod_dyn.get("major") if isinstance(mod_dyn.get("major"), Mapping) else {}
        opus_node = major.get("opus") if isinstance(major.get("opus"), Mapping) else {}
        if opus_node:
            title = str(opus_node.get("title") or "").strip()
            summary_node = opus_node.get("summary")
            if isinstance(summary_node, Mapping) and not desc:
                desc = str(summary_node.get("text") or "").strip()
            for pic in opus_node.get("pics") or ():
                if isinstance(pic, Mapping) and pic.get("url"):
                    u = normalize_bili_url(str(pic["url"]))
                    if u and u not in image_urls:
                        image_urls.append(u)

        draw_node = major.get("draw") if isinstance(major.get("draw"), Mapping) else {}
        for pic in draw_node.get("items") or ():
            if isinstance(pic, Mapping) and pic.get("src"):
                u = normalize_bili_url(str(pic["src"]))
                if u and u not in image_urls:
                    image_urls.append(u)

        author = VideoAuthor(
            uid=str(mod_author.get("mid") or ""),
            nickname=str(mod_author.get("name") or "").strip(),
            avatar_url=normalize_bili_url(str(mod_author.get("face") or "")),
        )
        stats = VideoStats(
            digg_count=int((mod_stat.get("like") or {}).get("count") or 0)
            if isinstance(mod_stat.get("like"), Mapping)
            else 0,
            comment_count=int((mod_stat.get("comment") or {}).get("count") or 0)
            if isinstance(mod_stat.get("comment"), Mapping)
            else 0,
            share_count=int((mod_stat.get("forward") or {}).get("count") or 0)
            if isinstance(mod_stat.get("forward"), Mapping)
            else 0,
        )

        return VideoMedia(
            platform="bilibili",
            media_id=opus_id,
            media_type="note",
            title=title or ref.title_hint,
            desc=desc,
            share_url=f"https://www.bilibili.com/opus/{opus_id}",
            author=author,
            stats=stats,
            cover_url=image_urls[0] if image_urls else "",
            image_urls=image_urls,
            transport_source="bili_http",
        )

    async def _fetch_tags(self, bvid: str) -> list[str]:
        try:
            payload = await self._api_get(BILI_TAGS_URL, params={"bvid": bvid}, signed=False)
            if int(payload.get("code", -1)) != 0:
                return []
            tags: list[str] = []
            for item in payload.get("data") or ():
                if isinstance(item, Mapping):
                    name = str(item.get("tag_name") or "").strip()
                    if name and name not in tags:
                        tags.append(name)
            return tags
        except Exception as exc:
            logger.debug(
                "Bilibili tags fetch skipped for %s: %s", bvid, _format_error_detail(exc)
            )
            return []

    async def _fetch_comments(self, aid: int, *, limit: int) -> list[VideoComment]:
        if aid <= 0 or limit <= 0:
            return []
        try:
            payload = await self._api_get(
                BILI_REPLY_WBI_URL,
                params={"oid": aid, "type": 1, "mode": 3, "ps": limit},
                signed=True,
            )
            if int(payload.get("code", -1)) == 0:
                parsed = _parse_bili_comments(payload, limit=limit)
                if parsed:
                    return parsed
        except Exception as exc:
            logger.debug(
                "Bilibili WBI reply fetch fell back for aid=%s: %s",
                aid,
                _format_error_detail(exc),
            )

        try:
            payload = await self._api_get(
                BILI_REPLY_FALLBACK_URL,
                params={"oid": aid, "type": 1, "sort": 2, "ps": limit},
                signed=False,
            )
            if int(payload.get("code", -1)) == 0:
                return _parse_bili_comments(payload, limit=limit)
        except Exception as exc:
            logger.debug(
                "Bilibili fallback reply fetch skipped for aid=%s: %s",
                aid,
                _format_error_detail(exc),
            )
        return []

    async def _fetch_subtitles(
        self,
        aid: int,
        cid: int,
        *,
        title: str = "",
        desc: str = "",
        duration_s: float = 0.0,
    ) -> list[str]:
        """Fetch official CC or AI subtitles via WBI `/x/player/wbi/v2` with `aid+cid` & track validation."""
        if aid <= 0 or cid <= 0:
            return []
        try:
            payload = await self._api_get(
                BILI_PLAYER_WBI_V2_URL,
                params={"aid": aid, "cid": cid},
                signed=True,
                risk_group="subtitle",
            )
            if int(payload.get("code", -1)) != 0:
                return []
            data = payload.get("data") if isinstance(payload.get("data"), Mapping) else {}
            sub_node = data.get("subtitle") if isinstance(data.get("subtitle"), Mapping) else {}
            sub_list = sub_node.get("subtitles")
            if not isinstance(sub_list, list) or not sub_list:
                return []

            # Prefer Chinese subtitles (`zh-CN` / `ai-zh` / `zh-Hans`), validating `aid+cid` stem!
            def _sub_priority(entry: Mapping[str, Any]) -> int:
                lan = str(entry.get("lan") or "").lower()
                if lan in ("zh-cn", "zh-hans"):
                    return 0
                if lan == "ai-zh":
                    return 1
                if lan.startswith("zh"):
                    return 2
                return 3

            ordered = sorted(
                [s for s in sub_list if isinstance(s, Mapping) and s.get("subtitle_url")],
                key=_sub_priority,
            )
            cdn_client = self._get_cdn_client()
            for entry in ordered:
                raw_url = str(entry.get("subtitle_url") or "")
                sub_url = normalize_bili_url(raw_url)
                if not is_valid_ai_subtitle_url(sub_url, aid, cid):
                    logger.debug(
                        "Rejected mismatched Bilibili AI subtitle URL for aid=%s cid=%s: %s",
                        aid,
                        cid,
                        sub_url,
                    )
                    continue
                # Never send SESSDATA or client-jar auth cookies to subtitle CDN (even on redirects)!
                cdn_req = self._build_cdn_request(
                    sub_url, timeout_s=self.config.http_timeout_s
                )
                resp = await cdn_client.send(cdn_req, follow_redirects=True)
                if resp.status_code != 200:
                    continue
                sub_json = resp.json()
                raw_body = sub_json.get("body") if isinstance(sub_json, Mapping) else None
                valid_track, track_reason = validate_subtitle_track(
                    raw_body,
                    title=title,
                    desc=desc,
                    duration_s=duration_s,
                    is_ai_subtitle=("/ai_subtitle/" in sub_url),
                )
                if not valid_track:
                    logger.debug(
                        "Rejected invalid/mismatched subtitle track for aid=%s cid=%s (%s)",
                        aid,
                        cid,
                        track_reason,
                    )
                    continue
                lines = format_subtitle_lines(raw_body)
                if lines:
                    return lines
        except Exception as exc:
            logger.debug(
                "Bilibili subtitle fetch skipped for aid=%s cid=%s: %s",
                aid,
                cid,
                _format_error_detail(exc),
            )
        return []

    async def _fetch_danmaku(self, cid: int, *, max_items: int = 350) -> list[str]:
        if cid <= 0 or self.risk_gate.is_blocked("danmaku"):
            return []
        try:
            cdn_client = self._get_cdn_client()
            cdn_req = self._build_cdn_request(
                BILI_DANMAKU_XML_TEMPLATE.format(cid=cid),
                timeout_s=self.config.http_timeout_s,
            )
            resp = await cdn_client.send(cdn_req, follow_redirects=True)
            if resp.status_code == 412:
                self.risk_gate.record_risk_hit("danmaku")
                return []
            if resp.status_code != 200 or not resp.content:
                return []
            self.risk_gate.record_success("danmaku")
            return parse_danmaku_xml(
                resp.content, max_items=max_items, deduplicate=False
            )
        except Exception as exc:
            logger.debug(
                "Bilibili danmaku fetch skipped for cid=%s: %s",
                cid,
                _format_error_detail(exc),
            )
            return []

    async def _fetch_playurl_with_meta(
        self, bvid: str, cid: int, *, duration_s: float = 0.0
    ) -> tuple[list[str], list[str], list[str], int, str]:
        """Fetch compact single-file H.264 MP4 (`fnval=1, platform=html5`) or DASH fallback + size/codec metadata."""
        lowbr_urls: list[str] = []
        video_urls: list[str] = []
        dash_audio_urls: list[str] = []
        estimated_bytes = 0
        video_codec = ""

        if not bvid or cid <= 0:
            return lowbr_urls, video_urls, dash_audio_urls, estimated_bytes, video_codec

        for qn in (32, 16, 64):
            try:
                payload = await self._api_get(
                    BILI_PLAYURL_WBI_URL,
                    params={
                        "bvid": bvid,
                        "cid": cid,
                        "qn": qn,
                        "fnval": 1,
                        "platform": "html5",
                    },
                    signed=True,
                )
                if int(payload.get("code", -1)) != 0:
                    continue
                data = payload.get("data") if isinstance(payload.get("data"), Mapping) else {}
                urls, durl_size, durl_codec = _collect_durl_info(data.get("durl"))
                if urls:
                    if qn <= 32:
                        lowbr_urls.extend(u for u in urls if u not in lowbr_urls)
                    else:
                        video_urls.extend(u for u in urls if u not in video_urls)
                    estimated_bytes = durl_size
                    video_codec = durl_codec or "avc"
                    break
            except Exception as exc:
                logger.debug(
                    "Bilibili playurl qn=%s failed for %s: %s",
                    qn,
                    bvid,
                    _format_error_detail(exc),
                )

        if not lowbr_urls and not video_urls:
            try:
                payload = await self._api_get(
                    BILI_PLAYURL_WBI_URL,
                    params={
                        "bvid": bvid,
                        "cid": cid,
                        "qn": 32,
                        "fnval": 16,
                    },
                    signed=True,
                )
                if int(payload.get("code", -1)) == 0:
                    data = payload.get("data") if isinstance(payload.get("data"), Mapping) else {}
                    dash = data.get("dash")
                    if isinstance(dash, Mapping):
                        v_urls, a_urls, dash_est, dash_codec = _pick_compact_dash_tracks_with_meta(
                            dash, duration_s=duration_s
                        )
                        lowbr_urls.extend(v_urls)
                        dash_audio_urls.extend(a_urls)
                        estimated_bytes = dash_est
                        video_codec = dash_codec
            except Exception as exc:
                logger.debug(
                    "Bilibili DASH playurl fallback failed for %s: %s",
                    bvid,
                    _format_error_detail(exc),
                )

        return lowbr_urls, video_urls, dash_audio_urls, estimated_bytes, video_codec

    async def _fetch_playurl(
        self, bvid: str, cid: int
    ) -> tuple[list[str], list[str], list[str]]:
        """Fetch compact single-file MP4 (`fnval=1, platform=html5`) or DASH fallback."""
        lowbr_urls, video_urls, dash_audio_urls, _est, _codec = await self._fetch_playurl_with_meta(
            bvid, cid
        )
        return lowbr_urls, video_urls, dash_audio_urls

    async def fetch_cover_url(self, bvid: str) -> str:
        """Lightweight metadata lookup returning only the normalized HTTPS cover URL for a BV video."""
        cleaned = str(bvid or "").strip()
        if not is_valid_bvid(cleaned):
            return ""
        payload = await self._api_get(
            BILI_VIEW_URL,
            params={"bvid": cleaned},
            signed=False,
            include_auth=False,
        )
        code_raw = payload.get("code")
        if code_raw is None or int(code_raw) != 0:
            return ""
        data = payload.get("data")
        if not isinstance(data, Mapping):
            return ""
        return normalize_bili_url(str(data.get("pic") or ""))

    async def fetch_media(
        self,
        ref_or_url: MediaRef | str,
        *,
        include_comments: bool = True,
        include_subtitles: bool | None = None,
        include_danmaku: bool | None = None,
    ) -> VideoMedia:
        """Fetch full Bilibili video or opus metadata, comments, AI subtitles, danmaku, and play URLs."""
        ref = await self.resolve_ref(ref_or_url)
        if ref.media_hint == "opus":
            return await self._fetch_opus_media(ref)

        view_params: dict[str, Any] = {}
        if ref.media_id and is_valid_bvid(ref.media_id):
            view_params["bvid"] = ref.media_id
        elif ref.aid > 0:
            view_params["aid"] = ref.aid
        else:
            raise InvalidMediaRefError(f"Unsupported Bilibili reference: {ref.raw_url!r}")

        payload = await self._api_get(BILI_VIEW_URL, params=view_params, signed=False)
        code = int(payload.get("code", -1))
        if code != 0:
            raise BilibiliTransportError(
                f"Bilibili /view returned code={code}: {payload.get('message', '')}"
            )
        data = payload.get("data")
        if not isinstance(data, Mapping):
            raise NotFoundError("Bilibili /view returned empty data")

        bvid = str(data.get("bvid") or ref.media_id or "").strip()
        aid = int(data.get("aid") or ref.aid or 0)
        if not bvid:
            raise NotFoundError("Bilibili /view missing bvid")

        pages = [p for p in (data.get("pages") or []) if isinstance(p, Mapping)]
        page_num = max(1, ref.page_num)
        cid = int(data.get("cid") or 0)
        duration_s = float(data.get("duration") or 0.0)
        part_title = ""
        if pages:
            matched_page = None
            for p in pages:
                if int(p.get("page") or 0) == page_num:
                    matched_page = p
                    break
            if matched_page is None and page_num <= len(pages):
                matched_page = pages[page_num - 1]
            if matched_page is not None:
                cid = int(matched_page.get("cid") or cid or 0)
                if matched_page.get("duration"):
                    duration_s = float(matched_page["duration"])
                if len(pages) > 1 and matched_page.get("part"):
                    part_title = str(matched_page["part"]).strip()

        owner = data.get("owner") if isinstance(data.get("owner"), Mapping) else {}
        stat = data.get("stat") if isinstance(data.get("stat"), Mapping) else {}
        title = str(data.get("title") or ref.title_hint or "").strip()
        if part_title and part_title != title:
            title = f"{title} [P{page_num}: {part_title}]"
        desc = str(data.get("desc") or "").strip()
        dynamic_text = str(data.get("dynamic") or "").strip()
        tname = resolve_zone_name_from_tid(
            data.get("tname") or data.get("tname_v2"),
            tid=data.get("tid"),
        )

        share_url = f"https://www.bilibili.com/video/{bvid}"
        if page_num > 1:
            share_url = f"{share_url}?p={page_num}"

        media = VideoMedia(
            platform="bilibili",
            media_id=bvid,
            media_type="video",
            title=title,
            desc=desc,
            caption=dynamic_text,
            share_url=share_url,
            create_time=_safe_int(data.get("pubdate")),
            duration_ms=int(round(max(0.0, duration_s) * 1000)),
            author=VideoAuthor(
                uid=str(owner.get("mid") or ""),
                nickname=str(owner.get("name") or "").strip(),
                avatar_url=normalize_bili_url(str(owner.get("face") or "")),
            ),
            stats=VideoStats(
                digg_count=_safe_int(stat.get("like")),
                comment_count=_safe_int(stat.get("reply")),
                share_count=_safe_int(stat.get("share")),
                collect_count=_safe_int(stat.get("favorite")),
                play_count=_safe_int(stat.get("view")),
                danmaku_count=_safe_int(stat.get("danmaku")),
                coin_count=_safe_int(stat.get("coin")),
            ),
            cover_url=normalize_bili_url(str(data.get("pic") or "")),
            aid=aid,
            cid=cid,
            bvid=bvid,
            page_num=page_num,
            tname=tname,
            transport_source="bili_http",
        )

        # Fetch enrichments (tags, comments, AI/CC subtitles, danmaku, playurl).
        media.tags = await self._fetch_tags(bvid)
        if include_comments and self.config.comment_count > 0:
            media.comments = await self._fetch_comments(
                aid, limit=self.config.comment_count
            )

        want_subs = (
            self.config.bili_include_subtitles
            if include_subtitles is None
            else bool(include_subtitles)
        )
        if want_subs:
            media.subtitles = await self._fetch_subtitles(
                aid,
                cid,
                title=title,
                desc=desc,
                duration_s=duration_s,
            )

        want_dm = (
            self.config.bili_include_danmaku
            if include_danmaku is None
            else bool(include_danmaku)
        )
        if want_dm:
            media.danmaku = await self._fetch_danmaku(cid)

        (
            lowbr_urls,
            video_urls,
            dash_audio_urls,
            estimated_bytes,
            video_codec,
        ) = await self._fetch_playurl_with_meta(bvid, cid, duration_s=duration_s)
        media.lowbr_video_urls = lowbr_urls
        media.video_urls = video_urls
        media.dash_audio_urls = dash_audio_urls
        media.estimated_video_bytes = estimated_bytes
        media.video_codec = video_codec
        return media

    # ------------------------------------------------------------------
    # Safe Media Downloads (ZERO SESSDATA sent to *.bilivideo.com CDN!)
    # ------------------------------------------------------------------

    async def _stream_cdn_file(
        self,
        urls: list[str],
        dest_path: Path,
        *,
        max_bytes: int,
    ) -> tuple[Path, int]:
        cdn_client = self._get_cdn_client()
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        last_error: Exception | None = None

        for url in urls:
            total = 0
            resp: httpx.Response | None = None
            try:
                # Dedicated cookie-less CDN client prevents SESSDATA/bili_jct leaks even on 301/302 redirects.
                cdn_req = self._build_cdn_request(
                    url, timeout_s=self.config.download_timeout_s
                )
                resp = await cdn_client.send(
                    cdn_req, stream=True, follow_redirects=True
                )
                try:
                    if resp.status_code != 200:
                        last_error = MediaDownloadError(
                            f"Bilibili CDN HTTP {resp.status_code} for {url[:80]}"
                        )
                        continue
                    content_len = resp.headers.get("content-length")
                    if (
                        max_bytes > 0
                        and content_len
                        and content_len.isdigit()
                        and int(content_len) > max_bytes
                    ):
                        raise MediaTooLargeError(
                            f"Bilibili stream exceeds cap ({int(content_len)} > {max_bytes} bytes)"
                        )
                    fh = await asyncio.to_thread(dest_path.open, "wb")
                    buf = bytearray()
                    flush_threshold = 262_144
                    try:
                        async for chunk in resp.aiter_bytes(chunk_size=65_536):
                            if not chunk:
                                continue
                            total += len(chunk)
                            if max_bytes > 0 and total > max_bytes:
                                raise MediaTooLargeError(
                                    f"Bilibili stream exceeded max_bytes ({max_bytes})"
                                )
                            buf.extend(chunk)
                            if len(buf) >= flush_threshold:
                                payload = bytes(buf)
                                buf.clear()
                                await asyncio.to_thread(fh.write, payload)
                        if buf:
                            payload = bytes(buf)
                            buf.clear()
                            await asyncio.to_thread(fh.write, payload)
                    finally:
                        await asyncio.to_thread(fh.close)
                finally:
                    await resp.aclose()
                if total >= 512:
                    return dest_path, total
                dest_path.unlink(missing_ok=True)
                last_error = MediaDownloadError(f"Bilibili CDN returned tiny payload ({total}B)")
            except MediaTooLargeError:
                dest_path.unlink(missing_ok=True)
                raise
            except Exception as exc:
                dest_path.unlink(missing_ok=True)
                last_error = exc

        raise MediaDownloadError(
            f"All Bilibili CDN download URLs failed: {_format_error_detail(last_error)}"
        ) from last_error

    def estimate_qq_video_feasibility(
        self,
        media: VideoMedia,
        *,
        max_bytes: int | None = None,
        max_duration_s: float = 180.0,
        require_h264: bool = True,
    ) -> tuple[bool, str]:
        """Pre-check whether a Bilibili VideoMedia is compact & H.264-compatible for QQ Video send."""
        cap = int(max_bytes) if max_bytes is not None else int(self.config.max_download_bytes)
        return estimate_qq_video_feasibility(
            media,
            max_bytes=cap,
            max_duration_s=max_duration_s,
            require_h264=require_h264,
        )

    async def download_video(
        self,
        media: VideoMedia,
        dest_path: str | Path,
        *,
        max_bytes: int | None = None,
        prefer_lowbr: bool = True,
        require_h264: bool = False,
        existing_path: str | Path | None = None,
    ) -> Path:
        """Download compact MP4 (or mux DASH tracks) without sending SESSDATA to CDN.

        When `require_h264=True`, non-H.264/AVC streams (e.g. HEVC/AV1) are rejected
        cleanly so QQ clients never render a black screen. When `existing_path` points
        to an already-downloaded file within `max_bytes`, it is reused directly.
        """
        raw_cap = int(
            self.config.max_download_bytes if max_bytes is None else max_bytes
        )
        cap = -1 if raw_cap <= 0 else max(1_000_000, raw_cap)
        dst = Path(dest_path)

        if require_h264 and media.video_codec and not is_h264_codec(media.video_codec):
            raise MediaDownloadError(
                f"Bilibili stream codec '{media.video_codec}' is not H.264/AVC (QQ incompatible)"
            )

        if existing_path is not None:
            cand_existing = Path(existing_path)
            if cand_existing.is_file():
                existing_size = cand_existing.stat().st_size
                if existing_size >= 512 and (cap <= 0 or existing_size <= cap):
                    if require_h264:
                        await self._verify_h264_if_probeable(cand_existing)
                    return cand_existing

        urls = media.preferred_download_urls(prefer_lowbr=prefer_lowbr)
        if not urls:
            raise MediaDownloadError(f"No Bilibili play URLs available for {media.media_id}")

        if not media.dash_audio_urls:
            saved_path, _ = await self._stream_cdn_file(urls, dst, max_bytes=cap)
            if require_h264:
                try:
                    await self._verify_h264_if_probeable(saved_path)
                except MediaDownloadError:
                    saved_path.unlink(missing_ok=True)
                    raise
            return saved_path

        # DASH fallback: download compact video + audio tracks separately and mux via FFmpeg.
        vid_tmp = dst.with_suffix(".dash_v.m4s")
        aud_tmp = dst.with_suffix(".dash_a.m4s")
        try:
            _, vid_bytes = await self._stream_cdn_file(urls, vid_tmp, max_bytes=cap)
            remaining = -1 if cap <= 0 else max(512_000, cap - vid_bytes)
            try:
                await self._stream_cdn_file(
                    list(media.dash_audio_urls), aud_tmp, max_bytes=remaining
                )
            except Exception as exc:
                logger.debug(
                    "DASH audio download failed (%s); muxing video-only",
                    _format_error_detail(exc),
                )
                aud_tmp.unlink(missing_ok=True)

            await mux_dash_streams(
                vid_tmp,
                aud_tmp if aud_tmp.is_file() else None,
                dst,
                ffmpeg_bin=self.config.ffmpeg_path,
            )
            if cap > 0 and dst.is_file() and dst.stat().st_size > cap:
                dst.unlink(missing_ok=True)
                raise MediaTooLargeError(
                    f"Muxed Bilibili MP4 exceeded max_bytes ({cap})"
                )
            if require_h264:
                try:
                    await self._verify_h264_if_probeable(dst)
                except MediaDownloadError:
                    dst.unlink(missing_ok=True)
                    raise
            return dst
        finally:
            vid_tmp.unlink(missing_ok=True)
            aud_tmp.unlink(missing_ok=True)

    async def _verify_h264_if_probeable(self, file_path: Path) -> None:
        """If ffprobe is available and reports a real non-H.264 video codec, reject cleanly."""
        try:
            info = await probe_video(file_path, ffprobe_bin=self.config.ffprobe_path)
        except MediaExtractionError:
            return
        if info.has_video and info.video_codec and not is_h264_codec(info.video_codec):
            raise MediaDownloadError(
                f"Downloaded Bilibili MP4 uses non-H.264 codec '{info.video_codec}' (QQ incompatible)"
            )

    async def download_note_images(
        self,
        media: VideoMedia,
        out_dir: str | Path,
        *,
        max_images: int | None = None,
    ) -> list[Path]:
        """Download Bilibili opus images without auth cookies."""
        raw_limit = int(
            self.config.max_note_images if max_images is None else max_images
        )
        if raw_limit == 0 or not media.image_urls:
            return []
        selected_urls = (
            list(media.image_urls) if raw_limit < 0 else list(media.image_urls[:raw_limit])
        )
        target_dir = Path(out_dir)
        target_dir.mkdir(parents=True, exist_ok=True)
        cdn_client = self._get_cdn_client()

        paths: list[Path] = []
        for idx, raw_url in enumerate(selected_urls, start=1):
            url = normalize_bili_url(raw_url)
            if not url:
                continue
            try:
                cdn_req = self._build_cdn_request(
                    url, timeout_s=self.config.http_timeout_s
                )
                resp = await cdn_client.send(cdn_req, follow_redirects=True)
                if resp.status_code != 200 or len(resp.content) < 128:
                    continue
                ctype = str(resp.headers.get("content-type") or "").lower()
                ext = ".png" if "png" in ctype else ".webp" if "webp" in ctype else ".jpg"
                out_file = target_dir / f"opus_{idx:02d}{ext}"
                out_file.write_bytes(resp.content)
                paths.append(out_file)
            except Exception as exc:
                logger.debug(
                    "Failed to download Bilibili opus image %s: %s",
                    url,
                    _format_error_detail(exc),
                )
        return paths

    # ------------------------------------------------------------------
    # Browse Discovery: Hot Search, Popular Feed & Keyword Search
    # ------------------------------------------------------------------

    async def fetch_hot_search(self, limit: int = 20) -> list[HotTopic]:
        """Fetch live Bilibili hot search topics."""
        cap = max(1, min(50, int(limit)))
        topics: list[HotTopic] = []
        try:
            payload = await self._api_get(
                BILI_HOT_SEARCH_WBI_URL,
                params={"limit": cap},
                signed=True,
            )
            if int(payload.get("code", -1)) == 0:
                data = payload.get("data") if isinstance(payload.get("data"), Mapping) else {}
                trending = data.get("trending") if isinstance(data.get("trending"), Mapping) else {}
                raw_list = trending.get("list") or []
                for idx, item in enumerate(raw_list, start=1):
                    if not isinstance(item, Mapping):
                        continue
                    word = str(item.get("keyword") or item.get("show_name") or "").strip()
                    if not word:
                        continue
                    topics.append(
                        HotTopic(
                            word=word,
                            platform="bilibili",
                            hot_value=int(item.get("heat_score") or 0),
                            position=int(item.get("position") or idx),
                            show_name=str(item.get("show_name") or word).strip(),
                        )
                    )
                    if len(topics) >= cap:
                        return topics
        except Exception as exc:
            logger.debug("Bilibili WBI hot search fell back: %s", _format_error_detail(exc))

        try:
            payload = await self._api_get(BILI_HOT_SEARCH_FALLBACK_URL, signed=False)
            for idx, item in enumerate(payload.get("list") or (), start=1):
                if not isinstance(item, Mapping):
                    continue
                word = str(item.get("keyword") or item.get("show_name") or "").strip()
                if not word:
                    continue
                topics.append(
                    HotTopic(
                        word=word,
                        platform="bilibili",
                        position=idx,
                        show_name=str(item.get("show_name") or word).strip(),
                    )
                )
                if len(topics) >= cap:
                    break
        except Exception as exc:
            logger.debug("Bilibili fallback hot search failed: %s", _format_error_detail(exc))
        return topics

    async def fetch_popular(
        self,
        *,
        limit: int = 20,
        page: int = 1,
    ) -> list[BrowseCandidate]:
        """Fetch Bilibili popular/trending video feed."""
        cap = max(1, min(50, int(limit)))
        payload = await self._api_get(
            BILI_POPULAR_URL,
            params={"ps": cap, "pn": max(1, int(page))},
            signed=False,
            risk_group="popular",
        )
        if int(payload.get("code", -1)) != 0:
            return []
        data = payload.get("data") if isinstance(payload.get("data"), Mapping) else {}
        candidates: list[BrowseCandidate] = []
        for item in data.get("list") or ():
            if not isinstance(item, Mapping):
                continue
            bvid = str(item.get("bvid") or "").strip()
            if not is_valid_bvid(bvid):
                continue
            owner = item.get("owner") if isinstance(item.get("owner"), Mapping) else {}
            stat = item.get("stat") if isinstance(item.get("stat"), Mapping) else {}
            tname = resolve_zone_name_from_tid(
                item.get("tname") or item.get("tname_v2"),
                tid=item.get("tid"),
            )
            up_mid = str(owner.get("mid") or "").strip()
            author_name = str(owner.get("name") or "").strip()
            title = str(item.get("title") or "").strip()
            desc = str(item.get("desc") or title).strip()
            duration_s = _parse_duration_str_to_s(item.get("duration"))
            cover_url = normalize_bili_url(str(item.get("pic") or ""))
            share_url = f"https://www.bilibili.com/video/{bvid}"
            stats = VideoStats(
                digg_count=_safe_int(stat.get("like")),
                comment_count=_safe_int(stat.get("reply")),
                share_count=_safe_int(stat.get("share")),
                collect_count=_safe_int(stat.get("favorite")),
                play_count=_safe_int(stat.get("view")),
                danmaku_count=_safe_int(stat.get("danmaku")),
                coin_count=_safe_int(stat.get("coin")),
            )
            media_stub = VideoMedia(
                platform="bilibili",
                media_id=bvid,
                bvid=bvid,
                aid=_safe_int(item.get("aid")),
                cid=_safe_int(item.get("cid")),
                title=title,
                desc=desc,
                share_url=share_url,
                create_time=_safe_int(item.get("pubdate")),
                duration_ms=int(round(max(0.0, duration_s) * 1000)),
                author=VideoAuthor(
                    uid=up_mid,
                    nickname=author_name,
                    avatar_url=normalize_bili_url(str(owner.get("face") or "")),
                ),
                stats=stats,
                cover_url=cover_url,
                tname=tname,
                transport_source="bili_http",
            )
            candidates.append(
                BrowseCandidate(
                    platform="bilibili",
                    media_id=bvid,
                    media_type="video",
                    title=title,
                    desc=desc,
                    author_name=author_name,
                    duration_s=duration_s,
                    cover_url=cover_url,
                    share_url=share_url,
                    stats=stats,
                    tags=[tname] if tname else [],
                    source_channel="popular",
                    media=media_stub,
                    tname=tname,
                    up_mid=up_mid,
                )
            )
            if len(candidates) >= cap:
                break
        return candidates

    async def fetch_home_rcmd(
        self,
        limit: int = 10,
        *,
        fresh_idx: int = 1,
    ) -> list[BrowseCandidate]:
        """Fetch Bilibili WBI home recommendation feed, strictly filtering `goto == 'av'` & skipping ads."""
        cap = max(1, min(30, int(limit)))
        payload = await self._api_get(
            BILI_HOME_RCMD_WBI_URL,
            params={
                "ps": cap,
                "fresh_idx": max(1, int(fresh_idx)),
                "fresh_idx_1h": max(1, int(fresh_idx)),
                "feed_version": "V8",
                "fetch_row": 1,
                "fresh_type": 4,
            },
            signed=True,
            risk_group="rcmd",
        )
        if int(payload.get("code", -1)) != 0:
            return []
        data = payload.get("data") if isinstance(payload.get("data"), Mapping) else {}
        candidates: list[BrowseCandidate] = []
        seen_bvids: set[str] = set()
        for item in data.get("item") or ():
            if not isinstance(item, Mapping):
                continue
            # Strictly accept organic video cards (`goto == "av"`) and drop in-feed ads.
            if str(item.get("goto") or "").strip().lower() != "av":
                continue
            if item.get("business_info") or item.get("ad_info") or item.get("is_ad"):
                continue
            rcmd_reason = item.get("rcmd_reason")
            if isinstance(rcmd_reason, Mapping):
                reason_txt = str(rcmd_reason.get("content") or "")
                if any(k in reason_txt for k in ("广告", "商业推广", "推广")):
                    continue
            bvid = str(item.get("bvid") or "").strip()
            if not is_valid_bvid(bvid) or bvid in seen_bvids:
                continue
            seen_bvids.add(bvid)

            owner = item.get("owner") if isinstance(item.get("owner"), Mapping) else {}
            stat = item.get("stat") if isinstance(item.get("stat"), Mapping) else {}
            tname = resolve_zone_name_from_tid(
                item.get("tname") or item.get("tname_v2"),
                tid=item.get("tid"),
            )
            up_mid = str(owner.get("mid") or "").strip()
            author_name = str(owner.get("name") or "").strip()
            title = str(item.get("title") or "").strip()
            duration_s = _parse_duration_str_to_s(item.get("duration"))
            cover_url = normalize_bili_url(str(item.get("pic") or ""))
            share_url = f"https://www.bilibili.com/video/{bvid}"
            stats = VideoStats(
                digg_count=_safe_int(stat.get("like")),
                comment_count=_safe_int(stat.get("reply")),
                share_count=_safe_int(stat.get("share")),
                collect_count=_safe_int(stat.get("favorite")),
                play_count=_safe_int(stat.get("view")),
                danmaku_count=_safe_int(stat.get("danmaku")),
                coin_count=_safe_int(stat.get("coin")),
            )
            media_stub = VideoMedia(
                platform="bilibili",
                media_id=bvid,
                bvid=bvid,
                aid=_safe_int(item.get("id") or item.get("aid")),
                cid=_safe_int(item.get("cid")),
                title=title,
                desc=title,
                share_url=share_url,
                create_time=_safe_int(item.get("pubdate")),
                duration_ms=int(round(max(0.0, duration_s) * 1000)),
                author=VideoAuthor(
                    uid=up_mid,
                    nickname=author_name,
                    avatar_url=normalize_bili_url(str(owner.get("face") or "")),
                ),
                stats=stats,
                cover_url=cover_url,
                tname=tname,
                transport_source="bili_http",
            )
            candidates.append(
                BrowseCandidate(
                    platform="bilibili",
                    media_id=bvid,
                    media_type="video",
                    title=title,
                    desc=title,
                    author_name=author_name,
                    duration_s=duration_s,
                    cover_url=cover_url,
                    share_url=share_url,
                    stats=stats,
                    tags=[tname] if tname else [],
                    source_channel="rcmd",
                    media=media_stub,
                    tname=tname,
                    up_mid=up_mid,
                )
            )
            if len(candidates) >= cap:
                break
        return candidates

    async def fetch_watch_history_authors(
        self,
        limit: int = 8,
        *,
        max_items: int = 30,
    ) -> list[tuple[int, str]]:
        """Fetch frequently watched `(mid, name)` creators from authenticated Bilibili watch history."""
        if not self.auth.is_logged_in():
            return []
        cap = max(1, min(30, int(limit)))
        ps = max(cap, min(50, int(max_items)))
        payload = await self._api_get(
            BILI_HISTORY_CURSOR_URL,
            params={"ps": ps, "type": "archive"},
            signed=False,
            include_auth=True,
            risk_group="history",
        )
        if int(payload.get("code", -1)) != 0:
            return []
        data = payload.get("data") if isinstance(payload.get("data"), Mapping) else {}
        counts: dict[int, int] = {}
        names: dict[int, str] = {}
        first_idx: dict[int, int] = {}
        for idx, item in enumerate(data.get("list") or ()):
            if not isinstance(item, Mapping):
                continue
            hist = item.get("history") if isinstance(item.get("history"), Mapping) else {}
            biz = str(hist.get("business") or item.get("business") or "archive").lower()
            if biz and biz != "archive":
                continue
            try:
                mid = int(item.get("author_mid") or 0)
            except (TypeError, ValueError):
                mid = 0
            name = str(item.get("author_name") or "").strip()
            if mid <= 0 or not name:
                continue
            counts[mid] = counts.get(mid, 0) + 1
            if mid not in names:
                names[mid] = name
                first_idx[mid] = idx

        ranked = sorted(counts.keys(), key=lambda m: (-counts[m], first_idx[m]))
        return [(m, names[m]) for m in ranked[:cap]]

    async def fetch_following_videos(
        self,
        *,
        max_age_days: int = 7,
        limit: int = 20,
        now_ts: float | None = None,
    ) -> list[BrowseCandidate]:
        """Fetch recent videos from the logged-in Bilibili account's following dynamic feed."""
        if not self.auth.is_logged_in():
            return []
        cap = max(1, min(50, int(limit)))
        payload = await self._api_get(
            BILI_DYNAMIC_FEED_ALL_URL,
            params={"type": "video"},
            signed=False,
            include_auth=True,
            risk_group="following",
            referer="https://t.bilibili.com/",
        )
        if int(payload.get("code", -1)) != 0:
            return []

        data = payload.get("data") if isinstance(payload.get("data"), Mapping) else {}
        raw_items = data.get("items") or ()
        cutoff = 0.0
        if max_age_days > 0:
            now = float(now_ts) if now_ts is not None else time.time()
            cutoff = now - float(max_age_days) * 86_400.0

        candidates: list[BrowseCandidate] = []
        seen_bvids: set[str] = set()
        for item in raw_items:
            if not isinstance(item, Mapping):
                continue
            if str(item.get("type") or "").strip() != "DYNAMIC_TYPE_AV":
                continue
            modules = item.get("modules")
            if not isinstance(modules, Mapping):
                continue
            mod_author = (
                modules.get("module_author")
                if isinstance(modules.get("module_author"), Mapping)
                else {}
            )
            mod_dyn = (
                modules.get("module_dynamic")
                if isinstance(modules.get("module_dynamic"), Mapping)
                else {}
            )
            major = (
                mod_dyn.get("major")
                if isinstance(mod_dyn.get("major"), Mapping)
                else {}
            )
            archive = major.get("archive")
            if not isinstance(archive, Mapping):
                continue

            bvid = str(archive.get("bvid") or "").strip()
            if not is_valid_bvid(bvid) or bvid in seen_bvids:
                continue

            pub_ts = _safe_int(mod_author.get("pub_ts"))
            if cutoff > 0.0 and pub_ts > 0 and pub_ts < cutoff:
                continue

            seen_bvids.add(bvid)
            title = str(archive.get("title") or "").strip()
            desc = str(archive.get("desc") or title).strip()
            duration_s = _parse_duration_str_to_s(archive.get("duration_text"))
            author_id = str(mod_author.get("mid") or "").strip()
            author_name = str(mod_author.get("name") or "").strip()
            cover_url = normalize_bili_url(str(archive.get("cover") or ""))
            share_url = f"https://www.bilibili.com/video/{bvid}"
            raw_stat = archive.get("stat") if isinstance(archive.get("stat"), Mapping) else {}
            stats = VideoStats(
                play_count=_parse_bili_stat_text(raw_stat.get("play")),
                danmaku_count=_parse_bili_stat_text(raw_stat.get("danmaku")),
            )
            candidates.append(
                BrowseCandidate(
                    platform="bilibili",
                    media_id=bvid,
                    media_type="video",
                    title=title,
                    desc=desc,
                    author_name=author_name,
                    duration_s=duration_s,
                    cover_url=cover_url,
                    share_url=share_url,
                    stats=stats,
                    source_channel="following",
                    media=None,
                    up_mid=author_id,
                )
            )
            if len(candidates) >= cap:
                break
        return candidates

    async def fetch_up_recent_videos(
        self,
        mid: int | str,
        *,
        within_days: int = 3,
        limit: int = 5,
        now_ts: float | None = None,
    ) -> list[BrowseCandidate]:
        """Fetch a creator's recent uploads via WBI `/x/space/wbi/arc/search` with space Referer."""
        try:
            mid_int = int(mid)
        except (TypeError, ValueError):
            return []
        if mid_int <= 0:
            return []

        cap = max(1, min(20, int(limit)))
        space_referer = f"https://space.bilibili.com/{mid_int}/"
        payload = await self._api_get(
            BILI_SPACE_ARC_SEARCH_WBI_URL,
            params={
                "mid": mid_int,
                "ps": max(cap, 10),
                "pn": 1,
                "order": "pubdate",
            },
            signed=True,
            risk_group="space",
            referer=space_referer,
        )
        if int(payload.get("code", -1)) != 0:
            return []
        data = payload.get("data") if isinstance(payload.get("data"), Mapping) else {}
        list_node = data.get("list") if isinstance(data.get("list"), Mapping) else {}
        vlist = list_node.get("vlist") or ()

        cutoff = 0.0
        if within_days > 0:
            now = float(now_ts) if now_ts is not None else time.time()
            cutoff = now - float(within_days) * 86_400.0

        candidates: list[BrowseCandidate] = []
        for item in vlist:
            if not isinstance(item, Mapping):
                continue
            bvid = str(item.get("bvid") or "").strip()
            if not is_valid_bvid(bvid):
                continue
            created = _safe_int(item.get("created"))
            if cutoff > 0.0 and created > 0 and created < cutoff:
                continue
            title = str(item.get("title") or "").strip()
            desc = str(item.get("description") or title).strip()
            author_name = str(item.get("author") or "").strip()
            item_mid = str(item.get("mid") or mid_int).strip()
            tname = resolve_zone_name_from_tid(
                item.get("tname"),
                tid=item.get("tid"),
                typeid=item.get("typeid"),
            )
            duration_s = _parse_duration_str_to_s(item.get("length"))
            cover_url = normalize_bili_url(str(item.get("pic") or ""))
            share_url = f"https://www.bilibili.com/video/{bvid}"
            stats = VideoStats(
                comment_count=_safe_int(item.get("comment")),
                play_count=_safe_int(item.get("play")),
                danmaku_count=_safe_int(item.get("video_review")),
            )
            media_stub = VideoMedia(
                platform="bilibili",
                media_id=bvid,
                bvid=bvid,
                aid=_safe_int(item.get("aid")),
                title=title,
                desc=desc,
                share_url=share_url,
                create_time=created,
                duration_ms=int(round(max(0.0, duration_s) * 1000)),
                author=VideoAuthor(uid=item_mid, nickname=author_name),
                stats=stats,
                cover_url=cover_url,
                tname=tname,
                transport_source="bili_http",
            )
            candidates.append(
                BrowseCandidate(
                    platform="bilibili",
                    media_id=bvid,
                    media_type="video",
                    title=title,
                    desc=desc,
                    author_name=author_name,
                    duration_s=duration_s,
                    cover_url=cover_url,
                    share_url=share_url,
                    stats=stats,
                    tags=[tname] if tname else [],
                    source_channel="frequent_up",
                    media=media_stub,
                    tname=tname,
                    up_mid=item_mid,
                )
            )
            if len(candidates) >= cap:
                break
        return candidates

    async def fetch_region_videos(
        self,
        zone_names: Sequence[str],
        *,
        limit: int = 10,
    ) -> list[BrowseCandidate]:
        """Fetch fresh Bilibili videos per Chinese zone via `/x/web-interface/newlist` (round-robin interleaved)."""
        zones = resolve_zone_ids(zone_names)
        if not zones:
            return []
        cap = max(1, min(40, int(limit)))
        per_zone = max(3, min(20, (cap + len(zones) - 1) // len(zones) + 2))

        all_site_ranking_cache: list[Mapping[str, Any]] | None = None
        zone_buckets: list[list[BrowseCandidate]] = []

        for rid, zone_name in zones:
            raw_items: list[Mapping[str, Any]] = []
            try:
                payload = await self._api_get(
                    BILI_REGION_NEWLIST_URL,
                    params={"rid": rid, "ps": per_zone, "pn": 1},
                    signed=False,
                    risk_group="popular",
                )
                if _safe_int(payload.get("code"), -1) == 0:
                    data = payload.get("data")
                    if isinstance(data, Mapping) and isinstance(data.get("archives"), list):
                        raw_items = [x for x in data["archives"] if isinstance(x, Mapping)]
            except RateLimitError:
                raise
            except Exception as exc:
                logger.debug(
                    "Bilibili newlist failed for %s(%s): %s",
                    zone_name,
                    rid,
                    _format_error_detail(exc),
                )

            if not raw_items:
                # Fallback: live all-site `/x/web-interface/ranking/v2?rid=0&type=all` filtered by zone.
                if all_site_ranking_cache is None:
                    all_site_ranking_cache = []
                    try:
                        payload = await self._api_get(
                            BILI_RANKING_V2_URL,
                            params={"rid": 0, "type": "all"},
                            signed=True,
                            risk_group="popular",
                        )
                        if _safe_int(payload.get("code"), -1) == 0:
                            data = payload.get("data")
                            if isinstance(data, Mapping) and isinstance(data.get("list"), list):
                                all_site_ranking_cache = [
                                    x for x in data["list"] if isinstance(x, Mapping)
                                ]
                    except RateLimitError:
                        raise
                    except Exception as exc:
                        logger.debug(
                            "Bilibili all-site ranking/v2 fallback failed: %s",
                            _format_error_detail(exc),
                        )

                for cand_item in all_site_ranking_cache:
                    mapped_zone = resolve_zone_name_from_tid(
                        "",
                        tid=cand_item.get("tid"),
                        typeid=cand_item.get("typeid"),
                    )
                    item_tname = str(cand_item.get("tname") or "").strip()
                    if mapped_zone == zone_name or item_tname == zone_name:
                        raw_items.append(cand_item)

            bucket: list[BrowseCandidate] = []
            bucket_seen: set[str] = set()
            for item in raw_items:
                bvid = str(item.get("bvid") or "").strip()
                if not is_valid_bvid(bvid) or bvid in bucket_seen:
                    continue
                bucket_seen.add(bvid)
                owner = item.get("owner") if isinstance(item.get("owner"), Mapping) else {}
                stat = item.get("stat") if isinstance(item.get("stat"), Mapping) else {}
                tname = resolve_zone_name_from_tid(
                    item.get("tname") or item.get("tname_v2"),
                    tid=item.get("tid"),
                    typeid=item.get("typeid"),
                    fallback=zone_name,
                )
                up_mid = str(owner.get("mid") or item.get("mid") or "").strip()
                author_name = str(owner.get("name") or item.get("author") or "").strip()
                title = str(item.get("title") or "").strip()
                desc = str(item.get("desc") or item.get("description") or title).strip()
                duration_s = _parse_duration_str_to_s(item.get("duration"))
                cover_url = normalize_bili_url(str(item.get("pic") or ""))
                share_url = f"https://www.bilibili.com/video/{bvid}"
                stats = VideoStats(
                    digg_count=_safe_int(stat.get("like") if "like" in stat else item.get("like")),
                    comment_count=_safe_int(stat.get("reply") if "reply" in stat else item.get("review")),
                    share_count=_safe_int(stat.get("share")),
                    collect_count=_safe_int(stat.get("favorite") if "favorite" in stat else item.get("favorites")),
                    play_count=_safe_int(stat.get("view") if "view" in stat else item.get("play")),
                    danmaku_count=_safe_int(stat.get("danmaku") if "danmaku" in stat else item.get("video_review")),
                    coin_count=_safe_int(stat.get("coin") if "coin" in stat else item.get("coins")),
                )
                media_stub = VideoMedia(
                    platform="bilibili",
                    media_id=bvid,
                    bvid=bvid,
                    aid=_safe_int(item.get("aid")),
                    cid=_safe_int(item.get("cid")),
                    title=title,
                    desc=desc,
                    share_url=share_url,
                    create_time=_safe_int(item.get("pubdate")),
                    duration_ms=int(round(max(0.0, duration_s) * 1000)),
                    author=VideoAuthor(
                        uid=up_mid,
                        nickname=author_name,
                        avatar_url=normalize_bili_url(str(owner.get("face") or "")),
                    ),
                    stats=stats,
                    cover_url=cover_url,
                    tname=tname,
                    transport_source="bili_http",
                )
                bucket.append(
                    BrowseCandidate(
                        platform="bilibili",
                        media_id=bvid,
                        media_type="video",
                        title=title,
                        desc=desc,
                        author_name=author_name,
                        duration_s=duration_s,
                        cover_url=cover_url,
                        share_url=share_url,
                        stats=stats,
                        tags=list(dict.fromkeys([t for t in (zone_name, tname) if t])),
                        source_channel=f"zone:{zone_name}",
                        media=media_stub,
                        tname=tname,
                        up_mid=up_mid,
                    )
                )
                if len(bucket) >= per_zone:
                    break
            if bucket:
                zone_buckets.append(bucket)

        # Round-robin interleave across zones before slicing to `cap` so no zone starves.
        candidates: list[BrowseCandidate] = []
        seen_bvids: set[str] = set()
        if zone_buckets:
            max_depth = max(len(b) for b in zone_buckets)
            for idx in range(max_depth):
                for bucket in zone_buckets:
                    if idx >= len(bucket):
                        continue
                    cand = bucket[idx]
                    if cand.media_id in seen_bvids:
                        continue
                    seen_bvids.add(cand.media_id)
                    candidates.append(cand)
                    if len(candidates) >= cap:
                        return candidates
        return candidates

    async def report_watch_heartbeat(
        self,
        aid: int,
        cid: int,
        duration_s: float,
        *,
        bvid: str = "",
    ) -> bool:
        """Opt-in two-step Bilibili watch progress heartbeat (fail-open, never raises)."""
        if not self.auth.is_logged_in() or not self.auth.csrf:
            return False
        if aid <= 0 or cid <= 0:
            return False
        if self.risk_gate.is_blocked("history"):
            return False

        referer = (
            f"https://www.bilibili.com/video/{bvid}"
            if bvid and is_valid_bvid(bvid)
            else f"https://www.bilibili.com/video/av{aid}"
        )
        base_form: dict[str, Any] = {
            "aid": int(aid),
            "cid": int(cid),
            "csrf": self.auth.csrf,
        }
        if bvid and is_valid_bvid(bvid):
            base_form["bvid"] = bvid

        end_played = max(1, int(round(max(0.0, float(duration_s)) * 0.85)))
        try:
            # Step 1: start-of-play heartbeat
            p1 = await self._api_post(
                BILI_HEARTBEAT_URL,
                data={**base_form, "played_time": 0, "play_type": 1},
                include_auth=True,
                risk_group="history",
                referer=referer,
            )
            if int(p1.get("code", -1)) != 0:
                return False
            # Step 2: progressed watch heartbeat
            p2 = await self._api_post(
                BILI_HEARTBEAT_URL,
                data={**base_form, "played_time": end_played, "play_type": 0},
                include_auth=True,
                risk_group="history",
                referer=referer,
            )
            return int(p2.get("code", -1)) == 0
        except Exception as exc:
            logger.debug(
                "Bilibili watch heartbeat skipped softly for aid=%s cid=%s: %s",
                aid,
                cid,
                _format_error_detail(exc),
            )
            return False

    async def search_videos(
        self,
        keyword: str,
        *,
        limit: int = 15,
        page: int = 1,
    ) -> list[BrowseCandidate]:
        """Search Bilibili videos via WBI-signed `/x/web-interface/wbi/search/type`."""
        kw = (keyword or "").strip()
        if not kw:
            return []
        cap = max(1, min(30, int(limit)))
        payload = await self._api_get(
            BILI_SEARCH_WBI_URL,
            params={
                "search_type": "video",
                "keyword": kw,
                "page": max(1, int(page)),
                "page_size": cap,
            },
            signed=True,
            risk_group="search",
        )
        if int(payload.get("code", -1)) != 0:
            return []
        data = payload.get("data") if isinstance(payload.get("data"), Mapping) else {}
        candidates: list[BrowseCandidate] = []
        for item in data.get("result") or ():
            if not isinstance(item, Mapping):
                continue
            bvid = str(item.get("bvid") or "").strip()
            if not is_valid_bvid(bvid):
                continue
            title = strip_html_tags(str(item.get("title") or ""))
            desc = strip_html_tags(str(item.get("description") or title))
            raw_tags = str(item.get("tag") or "")
            tags = [t.strip() for t in raw_tags.split(",") if t.strip()]
            tname = str(item.get("typename") or "").strip()
            up_mid = str(item.get("mid") or "").strip()
            author_name = str(item.get("author") or "").strip()
            duration_s = _parse_duration_str_to_s(item.get("duration"))
            cover_url = normalize_bili_url(str(item.get("pic") or ""))
            share_url = f"https://www.bilibili.com/video/{bvid}"
            stats = VideoStats(
                digg_count=_safe_int(item.get("like")),
                comment_count=_safe_int(item.get("review")),
                collect_count=_safe_int(item.get("favorites")),
                play_count=_safe_int(item.get("play")),
                danmaku_count=_safe_int(item.get("video_review")),
            )
            media_stub = VideoMedia(
                platform="bilibili",
                media_id=bvid,
                bvid=bvid,
                aid=_safe_int(item.get("aid") or item.get("id")),
                title=title,
                desc=desc,
                share_url=share_url,
                create_time=_safe_int(item.get("pubdate")),
                duration_ms=int(round(max(0.0, duration_s) * 1000)),
                author=VideoAuthor(uid=up_mid, nickname=author_name),
                stats=stats,
                tags=tags[:8],
                cover_url=cover_url,
                tname=tname,
                transport_source="bili_http",
            )
            candidates.append(
                BrowseCandidate(
                    platform="bilibili",
                    media_id=bvid,
                    media_type="video",
                    title=title,
                    desc=desc,
                    author_name=author_name,
                    duration_s=duration_s,
                    cover_url=cover_url,
                    share_url=share_url,
                    stats=stats,
                    tags=tags[:8],
                    source_channel="search",
                    keyword=kw,
                    media=media_stub,
                    tname=tname,
                    up_mid=up_mid,
                )
            )
            if len(candidates) >= cap:
                break
        return candidates

    async def fetch_fav_folder_videos(
        self,
        folder_id: str | int,
        *,
        page: int = 1,
        page_size: int = 20,
        limit: int = 15,
    ) -> list[BrowseCandidate]:
        """Fetch valid videos from a public/accessible Bilibili favorites folder feed pool.

        Automatically skips invalidated/deleted entries (`attr == 9` or `已失效视频`) and
        uses the isolated `fav` EndpointRiskGate bucket.
        """
        fid = parse_bili_fav_folder_id(folder_id)
        if not fid:
            return []
        cap = max(1, min(40, int(limit)))
        ps = max(1, min(20, int(page_size)))
        pn = max(1, int(page))

        payload = await self._api_get(
            BILI_FAV_RESOURCE_LIST_URL,
            params={
                "media_id": fid,
                "pn": str(pn),
                "ps": str(ps),
                "keyword": "",
                "order": "mtime",
                "type": "0",
                "tid": "0",
                "platform": "web",
            },
            signed=False,
        )
        data = payload.get("data")
        if not isinstance(data, Mapping):
            return []
        medias = data.get("medias")
        if not isinstance(medias, list):
            return []

        info = data.get("info") if isinstance(data.get("info"), Mapping) else {}
        folder_title = str(info.get("title") or "").strip()[:60]
        candidates: list[BrowseCandidate] = []
        seen: set[str] = set()

        for item in medias:
            if not isinstance(item, Mapping):
                continue
            attr = _safe_int(item.get("attr"), 0)
            title = str(item.get("title") or "").strip()
            if attr == 9 or title == "已失效视频":
                continue
            # Type 2 = video archive in Bilibili fav resource list
            item_type = _safe_int(item.get("type"), 2)
            if item_type not in (0, 2):
                continue
            bvid = str(item.get("bvid") or item.get("bv_id") or "").strip()
            if not is_valid_bvid(bvid) or bvid in seen:
                continue
            seen.add(bvid)

            upper = item.get("upper") if isinstance(item.get("upper"), Mapping) else {}
            cnt_info = item.get("cnt_info") if isinstance(item.get("cnt_info"), Mapping) else {}
            author_name = str(upper.get("name") or "").strip()
            up_mid = str(upper.get("mid") or "").strip()
            desc = str(item.get("intro") or title).strip()
            duration_s = float(_safe_int(item.get("duration"), 0))
            cover_url = normalize_bili_url(str(item.get("cover") or ""))
            share_url = f"https://www.bilibili.com/video/{bvid}"
            tname = resolve_zone_name_from_tid(
                item.get("tname"),
                tid=item.get("tid"),
            )
            stats = VideoStats(
                digg_count=_safe_int(cnt_info.get("thumb_up") or cnt_info.get("like")),
                comment_count=_safe_int(cnt_info.get("reply")),
                collect_count=_safe_int(cnt_info.get("collect")),
                play_count=_safe_int(cnt_info.get("play")),
                danmaku_count=_safe_int(cnt_info.get("danmaku")),
            )
            media_stub = VideoMedia(
                platform="bilibili",
                media_id=bvid,
                bvid=bvid,
                aid=_safe_int(item.get("id")),
                title=title,
                desc=desc,
                share_url=share_url,
                create_time=_safe_int(item.get("pubtime") or item.get("ctime")),
                duration_ms=int(round(max(0.0, duration_s) * 1000)),
                author=VideoAuthor(
                    uid=up_mid,
                    nickname=author_name,
                    avatar_url=normalize_bili_url(str(upper.get("face") or "")),
                ),
                stats=stats,
                cover_url=cover_url,
                tname=tname,
                transport_source="bili_http",
            )
            candidates.append(
                BrowseCandidate(
                    platform="bilibili",
                    media_id=bvid,
                    media_type="video",
                    title=title,
                    desc=desc,
                    author_name=author_name,
                    duration_s=duration_s,
                    cover_url=cover_url,
                    share_url=share_url,
                    stats=stats,
                    tags=[folder_title] if folder_title else [],
                    source_channel="bili_fav",
                    keyword=folder_title or f"fav:{fid}",
                    media=media_stub,
                    tname=tname,
                    up_mid=up_mid,
                )
            )
            if len(candidates) >= cap:
                break
        return candidates

    async def health_check(self) -> HealthStatus:
        started = time.perf_counter()
        try:
            b3, _ = await self.auth.ensure_buvid()
            items = await self.fetch_popular(limit=1)
            latency_ms = (time.perf_counter() - started) * 1000.0
            return HealthStatus(
                ok=True,
                component="bilibili_http",
                message=(
                    f"OK (buvid={'ready' if b3 else 'missing'}, "
                    f"logged_in={self.auth.is_logged_in()}, popular={len(items)})"
                ),
                latency_ms=round(latency_ms, 1),
                details={
                    "logged_in": self.auth.is_logged_in(),
                    "has_buvid": bool(b3),
                },
            )
        except Exception as exc:
            latency_ms = (time.perf_counter() - started) * 1000.0
            return HealthStatus(
                ok=False,
                component="bilibili_http",
                message=_format_error_detail(exc),
                latency_ms=round(latency_ms, 1),
            )
