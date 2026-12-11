"""Allowlisted video cover URL normalization, SSRF-safe proxy, and lazy Bilibili backfill.

Provides three clean, general-purpose utilities for the Visual Cover Card Wall:
1. `normalize_cover_url`: upgrades protocol-relative (`//`) and known-CDN `http://`
   cover URLs to `https://` while rejecting non-HTTP(S) schemes.
2. `CoverProxyFetcher`: operator-authenticated, strictly domain-allowlisted,
   SSRF-hardened cover image proxy returning base64 data URIs for raster images
   (JPEG/PNG/WebP/GIF/AVIF; SVG explicitly disallowed) with bounded in-memory LRU+TTL cache.
3. `CoverBackfillManager`: rate-limited, deduplicated, negative-cached lazy backfill
   that populates `cover_url` on legacy Bilibili history rows via `x/web-interface/view`
   and persists each result once to SQLite without touching `updated_at`.
"""

from __future__ import annotations

import asyncio
import base64
import ipaddress
import re
import socket
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from typing import Any
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx
from astrbot.api import logger

from ..network import build_httpx_client

BILI_COVER_HOST_SUFFIXES: tuple[str, ...] = (
    "hdslb.com",
    "bilibili.com",
    "bilivideo.com",
    "bilivideo.cn",
    "biliimg.com",
)

DOUYIN_COVER_HOST_SUFFIXES: tuple[str, ...] = (
    "douyinpic.com",
    "byteimg.com",
    "bytedance.com",
    "pstatp.com",
    "snssdk.com",
    "iesdouyin.com",
    "amemv.com",
    "ibytedtos.com",
    "douyincdn.com",
    "zjcdn.com",
)

ALL_ALLOWED_COVER_SUFFIXES: tuple[str, ...] = (
    BILI_COVER_HOST_SUFFIXES + DOUYIN_COVER_HOST_SUFFIXES
)

ALLOWED_IMAGE_MIMES: frozenset[str] = frozenset(
    (
        "image/jpeg",
        "image/png",
        "image/webp",
        "image/gif",
        "image/avif",
    )
)

_BVID_RE = re.compile(r"\b(BV[0-9A-Za-z]{10})\b")

MAX_COVER_URL_LEN = 600
MAX_COVER_PROXY_BYTES = 2 * 1024 * 1024  # 2 MiB hard streaming cap
MAX_COVER_REDIRECTS = 2
DEFAULT_COVER_FETCH_TIMEOUT_S = 8.0

_DEFAULT_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


def _match_host_suffix(host: str, suffixes: tuple[str, ...]) -> bool:
    clean = host.strip().lower().rstrip(".")
    if not clean:
        return False
    for suffix in suffixes:
        if clean == suffix or clean.endswith("." + suffix):
            return True
    return False


def _is_ip_literal(host: str) -> bool:
    clean = host.strip().strip("[]")
    if not clean:
        return True
    try:
        ipaddress.ip_address(clean)
        return True
    except ValueError:
        return False


def classify_allowed_cover_host(host: str) -> str:
    """Return `'bilibili'` or `'douyin'` if *host* is on the strict CDN allowlist, else `''`."""
    clean = str(host or "").strip().lower().rstrip(".")
    if not clean or _is_ip_literal(clean):
        return ""
    if _match_host_suffix(clean, BILI_COVER_HOST_SUFFIXES):
        return "bilibili"
    if _match_host_suffix(clean, DOUYIN_COVER_HOST_SUFFIXES):
        return "douyin"
    return ""


def normalize_cover_url(raw_url: str) -> str:
    """Normalize a cover URL (`//` -> `https://`, CDN `http://` -> `https://`)."""
    cleaned = str(raw_url or "").strip()
    if not cleaned:
        return ""
    if cleaned.startswith("//"):
        cleaned = "https:" + cleaned
    try:
        parsed = urlsplit(cleaned)
    except ValueError:
        return ""
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        return ""
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return ""
    if scheme == "http" and classify_allowed_cover_host(host):
        cleaned = urlunsplit(("https", parsed.netloc, parsed.path, parsed.query, ""))
    else:
        cleaned = urlunsplit((scheme, parsed.netloc, parsed.path, parsed.query, ""))
    return cleaned[:MAX_COVER_URL_LEN]


def validate_cover_proxy_url(raw_url: str) -> tuple[str, str]:
    """Validate *raw_url* against the strict cover CDN allowlist.

    Returns `(normalized_url, platform_hint)` or raises `ValueError`.
    """
    normalized = normalize_cover_url(raw_url)
    if not normalized:
        raise ValueError("封面链接格式无效")
    parsed = urlsplit(normalized)
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("不允许包含认证信息的封面链接")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("封面链接端口无效") from exc
    if port not in (None, 80, 443):
        raise ValueError("仅允许标准 HTTP/HTTPS 端口的封面链接")
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    platform_hint = classify_allowed_cover_host(host)
    if not platform_hint:
        raise ValueError("该域名不在允许的视频封面 CDN 白名单内")
    return normalized, platform_hint


def _is_disallowed_ip(ip_str: str) -> bool:
    try:
        ip_obj = ipaddress.ip_address(str(ip_str or "").split("%", 1)[0])
    except ValueError:
        return True
    mapped = getattr(ip_obj, "ipv4_mapped", None)
    if mapped is not None:
        ip_obj = mapped
    return bool(
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
        or not ip_obj.is_global
    )


async def verify_host_public_dns(hostname: str) -> None:
    """Resolve *hostname* and verify every resolved IP is globally routable (SSRF guard)."""
    clean = str(hostname or "").strip().rstrip(".")
    if not clean or _is_ip_literal(clean):
        raise ValueError("禁止直接请求 IP 地址或空主机名")
    try:
        infos = await asyncio.to_thread(
            socket.getaddrinfo, clean, 443, 0, socket.SOCK_STREAM
        )
    except OSError as exc:
        raise ValueError(f"无法解析封面主机名：{clean}") from exc
    if not infos:
        raise ValueError(f"封面主机名未返回可用地址：{clean}")
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        ip_text = str(sockaddr[0])
        if _is_disallowed_ip(ip_text):
            raise ValueError("拦截了指向内网或保留地址的封面请求")


def sniff_raster_image_mime(data: bytes, content_type_header: str = "") -> str:
    """Validate and return a safe raster image MIME type, or `''` if unsupported/unsafe.

    The returned MIME is ALWAYS derived from real magic bytes; a spoofed `Content-Type`
    header (e.g. `image/png` on an SVG/HTML payload) is never trusted on its own.
    """
    header_mime = (
        str(content_type_header or "").split(";", 1)[0].strip().lower()
    )
    if header_mime == "image/svg+xml" or "svg" in header_mime:
        return ""
    raw = bytes(data or b"")
    head = raw[:256].lstrip(b"\xef\xbb\xbf\x00\t\r\n \x0b\x0c").lower()
    if head.startswith(_MARKUP_PREFIXES):
        return ""

    sniffed = ""
    if raw.startswith(b"\xff\xd8\xff"):
        sniffed = "image/jpeg"
    elif raw.startswith(b"\x89PNG\r\n\x1a\n"):
        sniffed = "image/png"
    elif len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        sniffed = "image/webp"
    elif raw.startswith((b"GIF87a", b"GIF89a")):
        sniffed = "image/gif"
    elif len(raw) >= 12 and raw[4:8] == b"ftyp" and raw[8:12] in (
        b"avif",
        b"avis",
        b"mif1",
    ):
        sniffed = "image/avif"

    if sniffed in ALLOWED_IMAGE_MIMES:
        return sniffed
    return ""


_MARKUP_PREFIXES: tuple[bytes, ...] = (
    b"<svg",
    b"<?xml",
    b"<html",
    b"<!doctype",
    b"<head",
    b"<body",
    b"<script",
)


def extract_bvid_from_item(item: Mapping[str, Any]) -> str:
    """Extract a Bilibili BV ID from a history card dict (returns `''` for non-BV / Douyin)."""
    platform = str(item.get("platform") or "").strip().lower()
    if platform != "bilibili":
        return ""
    media_type = str(item.get("media_type") or "").strip().lower()
    if media_type == "note":
        return ""
    for candidate in (
        item.get("media_id"),
        item.get("media_key"),
        item.get("share_url"),
    ):
        text = str(candidate or "").strip()
        if not text:
            continue
        m = _BVID_RE.search(text)
        if m:
            return m.group(1)
    return ""


class CoverProxyFetcher:
    """SSRF-hardened, bounded-LRU cover image proxy returning base64 data URIs."""

    def __init__(
        self,
        *,
        max_entries: int = 128,
        max_total_bytes: int = 16 * 1024 * 1024,
        ttl_s: float = 3600.0,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._max_entries = max(8, int(max_entries))
        self._max_total_bytes = max(512 * 1024, int(max_total_bytes))
        self._ttl_s = max(60.0, float(ttl_s))
        self._clock = clock or time.monotonic
        # url -> (stored_at, data_uri, content_type, byte_len)
        self._cache: OrderedDict[str, tuple[float, str, str, int]] = OrderedDict()
        self._total_bytes = 0

    def _evict_if_needed(self) -> None:
        now = self._clock()
        expired = [
            k for k, (ts, _u, _m, _n) in self._cache.items() if now - ts >= self._ttl_s
        ]
        for k in expired:
            _, _, _, n = self._cache.pop(k)
            self._total_bytes = max(0, self._total_bytes - n)
        while len(self._cache) > self._max_entries or (
            self._total_bytes > self._max_total_bytes and len(self._cache) > 1
        ):
            _k, (_ts, _u, _m, n) = self._cache.popitem(last=False)
            self._total_bytes = max(0, self._total_bytes - n)

    def _get_cached(self, key: str) -> dict[str, Any] | None:
        entry = self._cache.get(key)
        if entry is None:
            return None
        ts, data_uri, content_type, byte_len = entry
        if self._clock() - ts >= self._ttl_s:
            self._cache.pop(key, None)
            self._total_bytes = max(0, self._total_bytes - byte_len)
            return None
        self._cache.move_to_end(key)
        return {
            "data_uri": data_uri,
            "content_type": content_type,
            "bytes": byte_len,
            "cached": True,
        }

    def _put_cached(self, key: str, data_uri: str, content_type: str, byte_len: int) -> None:
        old = self._cache.pop(key, None)
        if old is not None:
            self._total_bytes = max(0, self._total_bytes - old[3])
        self._cache[key] = (self._clock(), data_uri, content_type, byte_len)
        self._total_bytes += byte_len
        self._evict_if_needed()

    def clear(self) -> None:
        self._cache.clear()
        self._total_bytes = 0

    async def fetch_data_uri(
        self,
        raw_url: str,
        *,
        config: Any | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        skip_dns_check: bool = False,
        timeout_s: float = DEFAULT_COVER_FETCH_TIMEOUT_S,
    ) -> dict[str, Any]:
        """Fetch an allowlisted cover image and return `{data_uri, content_type, bytes, cached}`."""
        target_url, platform_hint = validate_cover_proxy_url(raw_url)
        cached = self._get_cached(target_url)
        if cached is not None:
            return cached

        should_check_dns = (not skip_dns_check) and (transport is None)
        current_url = target_url
        current_platform = platform_hint

        client_kwargs: dict[str, Any] = {
            "timeout": httpx.Timeout(timeout_s),
            "follow_redirects": False,
        }
        if transport is not None:
            client_kwargs["transport"] = transport

        raw_bytes = b""
        content_type_hdr = ""

        async with build_httpx_client(config, **client_kwargs) as client:
            for hop in range(MAX_COVER_REDIRECTS + 1):
                if should_check_dns:
                    host = (urlsplit(current_url).hostname or "").strip()
                    await verify_host_public_dns(host)

                referer = (
                    "https://www.douyin.com/"
                    if current_platform == "douyin"
                    else "https://www.bilibili.com/"
                )
                headers = {
                    "User-Agent": _DEFAULT_BROWSER_UA,
                    "Referer": referer,
                    "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
                }
                try:
                    async with client.stream("GET", current_url, headers=headers) as resp:
                        if resp.status_code in (301, 302, 303, 307, 308):
                            loc = str(resp.headers.get("location") or "").strip()
                            if not loc or hop >= MAX_COVER_REDIRECTS:
                                raise ValueError("封面重定向次数过多或目标缺失")
                            next_raw = urljoin(current_url, loc)
                            current_url, current_platform = validate_cover_proxy_url(next_raw)
                            continue

                        if resp.status_code != 200:
                            raise RuntimeError(f"上游封面返回 HTTP {resp.status_code}")

                        content_type_hdr = str(resp.headers.get("content-type") or "")
                        chunks: list[bytes] = []
                        total = 0
                        async for chunk in resp.aiter_bytes(32768):
                            if not chunk:
                                continue
                            total += len(chunk)
                            if total > MAX_COVER_PROXY_BYTES:
                                raise ValueError("封面图片体积超过 2MB 上限")
                            chunks.append(chunk)
                        raw_bytes = b"".join(chunks)
                        break
                except httpx.HTTPError as exc:
                    raise RuntimeError(f"拉取封面失败：{type(exc).__name__}") from exc

        if not raw_bytes:
            raise RuntimeError("上游封面返回空内容")

        mime = sniff_raster_image_mime(raw_bytes, content_type_hdr)
        if not mime:
            raise ValueError("上游返回的不是受支持的安全图片格式")

        b64 = base64.b64encode(raw_bytes).decode("ascii")
        data_uri = f"data:{mime};base64,{b64}"
        self._put_cached(target_url, data_uri, mime, len(raw_bytes))
        return {
            "data_uri": data_uri,
            "content_type": mime,
            "bytes": len(raw_bytes),
            "cached": False,
        }


class CoverBackfillManager:
    """Rate-limited, negative-cached lazy cover backfill for legacy Bilibili DB rows."""

    def __init__(
        self,
        *,
        max_concurrency: int = 4,
        inline_limit: int = 12,
        inline_timeout_s: float = 2.5,
        bg_pacing_s: float = 0.12,
        max_bg_batch: int = 40,
        negative_ttl_s: float = 1800.0,
        rate_limit_cooldown_s: float = 120.0,
        per_item_timeout_s: float = 5.0,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._sem = asyncio.Semaphore(max(1, int(max_concurrency)))
        self._inline_limit = max(1, int(inline_limit))
        self._inline_timeout_s = max(0.2, float(inline_timeout_s))
        self._bg_pacing_s = max(0.0, float(bg_pacing_s))
        self._max_bg_batch = max(1, int(max_bg_batch))
        self._negative_ttl_s = max(30.0, float(negative_ttl_s))
        self._rate_limit_cooldown_s = max(10.0, float(rate_limit_cooldown_s))
        self._per_item_timeout_s = max(1.0, float(per_item_timeout_s))
        self._clock = clock or time.monotonic

        self._negative_cache: dict[str, float] = {}
        self._in_flight: dict[str, asyncio.Task[str]] = {}
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._rate_limit_until: float = 0.0

    def _is_negatively_cached(self, media_key: str) -> bool:
        ts = self._negative_cache.get(media_key)
        if ts is None:
            return False
        if self._clock() - ts >= self._negative_ttl_s:
            self._negative_cache.pop(media_key, None)
            return False
        return True

    def _mark_negative(self, media_key: str) -> None:
        if len(self._negative_cache) >= 512:
            now = self._clock()
            stale = [
                k for k, v in self._negative_cache.items() if now - v >= self._negative_ttl_s
            ]
            for k in stale:
                self._negative_cache.pop(k, None)
            if len(self._negative_cache) >= 512:
                self._negative_cache.clear()
        self._negative_cache[media_key] = self._clock()

    def _is_rate_limited(self) -> bool:
        return self._clock() < self._rate_limit_until

    async def _fetch_cover_via_client(self, bili_http_client: Any, bvid: str) -> str:
        fetch_cover_fn = getattr(bili_http_client, "fetch_cover_url", None)
        if callable(fetch_cover_fn):
            res = fetch_cover_fn(bvid)
            if asyncio.iscoroutine(res) or hasattr(res, "__await__"):
                res = await res
            return normalize_cover_url(str(res or ""))

        api_get = getattr(bili_http_client, "_api_get", None)
        if callable(api_get):
            payload = await api_get(
                "https://api.bilibili.com/x/web-interface/view",
                params={"bvid": bvid},
                signed=False,
                include_auth=False,
            )
            code_raw = payload.get("code") if isinstance(payload, Mapping) else None
            if code_raw is not None and int(code_raw) == 0:
                data = payload.get("data")
                if isinstance(data, Mapping):
                    return normalize_cover_url(str(data.get("pic") or ""))
        return ""

    async def _fetch_and_persist_one(
        self,
        media_key: str,
        bvid: str,
        *,
        store: Any,
        bili_http_client: Any,
        pacing_s: float = 0.0,
    ) -> str:
        if self._is_rate_limited() or self._is_negatively_cached(media_key):
            return ""
        try:
            async with self._sem:
                if self._is_rate_limited():
                    return ""
                if pacing_s > 0.0:
                    await asyncio.sleep(pacing_s)
                cover_url = await asyncio.wait_for(
                    self._fetch_cover_via_client(bili_http_client, bvid),
                    timeout=self._per_item_timeout_s,
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            exc_name = type(exc).__name__
            if "RateLimit" in exc_name or "412" in str(exc) or "-352" in str(exc):
                self._rate_limit_until = self._clock() + self._rate_limit_cooldown_s
                logger.debug(
                    "Cover backfill paused %.0fs due to Bilibili rate limit: %s",
                    self._rate_limit_cooldown_s,
                    exc,
                )
            else:
                self._mark_negative(media_key)
                logger.debug("Cover backfill skipped for %s (%s): %s", media_key, bvid, exc)
            return ""

        if not cover_url:
            self._mark_negative(media_key)
            return ""

        update_fn = getattr(store, "update_cover_url", None)
        if callable(update_fn):
            try:
                await update_fn(media_key, cover_url, platform="bilibili")
            except TypeError:
                try:
                    await update_fn(media_key, cover_url)
                except Exception:
                    pass
            except Exception as exc:
                logger.debug("Failed to persist backfilled cover_url for %s: %s", media_key, exc)
        return cover_url

    def _get_or_create_item_task(
        self,
        media_key: str,
        bvid: str,
        *,
        store: Any,
        bili_http_client: Any,
        pacing_s: float = 0.0,
    ) -> asyncio.Task[str]:
        existing = self._in_flight.get(media_key)
        if existing is not None and not existing.done():
            return existing
        task = asyncio.create_task(
            self._fetch_and_persist_one(
                media_key,
                bvid,
                store=store,
                bili_http_client=bili_http_client,
                pacing_s=pacing_s,
            )
        )
        self._in_flight[media_key] = task

        def _cleanup(done_task: asyncio.Task[str]) -> None:
            if self._in_flight.get(media_key) is done_task:
                self._in_flight.pop(media_key, None)
            if not done_task.cancelled():
                _ = done_task.exception()

        task.add_done_callback(_cleanup)
        return task

    def _schedule_background_batch(
        self,
        targets: list[tuple[str, str]],
        *,
        store: Any,
        bili_http_client: Any,
    ) -> None:
        if not targets or self._is_rate_limited():
            return

        async def _runner() -> None:
            for mk, bvid in targets[: self._max_bg_batch]:
                if self._is_rate_limited():
                    break
                if self._is_negatively_cached(mk):
                    continue
                task = self._get_or_create_item_task(
                    mk,
                    bvid,
                    store=store,
                    bili_http_client=bili_http_client,
                    pacing_s=self._bg_pacing_s,
                )
                try:
                    await task
                except asyncio.CancelledError:
                    raise
                except Exception:
                    pass

        bg_task = asyncio.create_task(_runner())
        self._bg_tasks.add(bg_task)

        def _done(t: asyncio.Task[Any]) -> None:
            self._bg_tasks.discard(t)
            if not t.cancelled():
                _ = t.exception()

        bg_task.add_done_callback(_done)

    async def backfill_items_for_response(
        self,
        items: list[dict[str, Any]],
        *,
        store: Any,
        bili_http_client: Any,
    ) -> int:
        """Backfill missing Bilibili covers in *items*, persisting each once to SQLite.

        Fetches up to `inline_limit` items concurrently within `inline_timeout_s` so the
        first Cover Wall paint has real thumbnails immediately, and schedules any overflow
        on the page in a deduplicated background task.

        Returns the number of missing items still pending background completion.
        """
        if not items or bili_http_client is None or self._is_rate_limited():
            return 0
        if not (
            callable(getattr(bili_http_client, "fetch_cover_url", None))
            or callable(getattr(bili_http_client, "_api_get", None))
        ):
            return 0

        missing_entries: list[tuple[dict[str, Any], str, str]] = []
        seen_keys: set[str] = set()
        for item in items:
            if not isinstance(item, dict):
                continue
            existing_cover = normalize_cover_url(str(item.get("cover_url") or ""))
            if existing_cover:
                item["cover_url"] = existing_cover
                continue
            mk = str(item.get("media_key") or "").strip()
            if not mk or mk in seen_keys or self._is_negatively_cached(mk):
                continue
            bvid = extract_bvid_from_item(item)
            if not bvid:
                continue
            seen_keys.add(mk)
            missing_entries.append((item, mk, bvid))

        if not missing_entries:
            return 0

        inline_entries = missing_entries[: self._inline_limit]
        overflow_entries = missing_entries[self._inline_limit : self._inline_limit + self._max_bg_batch]

        task_map: dict[asyncio.Task[str], dict[str, Any]] = {}
        for item, mk, bvid in inline_entries:
            t = self._get_or_create_item_task(
                mk,
                bvid,
                store=store,
                bili_http_client=bili_http_client,
                pacing_s=0.0,
            )
            task_map[t] = item

        done, pending = await asyncio.wait(
            list(task_map.keys()),
            timeout=self._inline_timeout_s,
        )
        for t in done:
            if t.cancelled():
                continue
            try:
                resolved_url = str(t.result() or "")
            except Exception:
                resolved_url = ""
            if resolved_url:
                task_map[t]["cover_url"] = resolved_url

        if overflow_entries and not self._is_rate_limited():
            self._schedule_background_batch(
                [(mk, bvid) for _item, mk, bvid in overflow_entries],
                store=store,
                bili_http_client=bili_http_client,
            )

        return len(pending) + (len(overflow_entries) if not self._is_rate_limited() else 0)

    def cancel_all(self) -> None:
        """Cancel all in-flight and background backfill tasks on plugin reload/shutdown."""
        for t in list(self._bg_tasks):
            if not t.done():
                t.cancel()
        self._bg_tasks.clear()
        for t in list(self._in_flight.values()):
            if not t.done():
                t.cancel()
        self._in_flight.clear()
