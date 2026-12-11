"""Douyin Web DM client over SharedBrowserManager (imapi polling, DOM paste send, hover-share, friend discovery)."""

from __future__ import annotations

import asyncio
import base64
import io
import random
import re
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import httpx
from PIL import Image

from ...models import DmMessage, DmShareCardResult, FriendContact, WatchConfig
from ...network import build_httpx_client
from ...url_parser import is_valid_aweme_id
from ..base import (
    CaptchaError,
    DouyinNotFoundError,
    DouyinTransportError,
    InvalidDouyinRefError,
    LoginWallError,
)
from .browser_xhr import detect_block_signal
from .imapi_proto import (
    IMAPI_GET_BY_CONVERSATION_URL,
    build_get_by_conversation_request,
    decode_get_by_conversation_response,
    decrypt_dm_image_bytes,
    parse_conv_request_body,
    parse_dm_message,
    sniff_image_ext,
)
from .shared_browser import DOUYIN_CHAT_URL, SharedBrowserManager

from astrbot.api import logger

# Case-sensitive selector fallback chains verified on live Douyin Web /chat.
SEL_CONV_ITEMS: tuple[str, ...] = (
    '[data-e2e="conversation-item"]',
    'div[class*="conversationConversationItemwrapper"]',
    '[class*="ConversationItemwrapper"]',
    '[class*="conversationItem"]',
    '[class*="ConversationItem"]',
)

SEL_CONV_TITLES: tuple[str, ...] = (
    '[data-e2e="conversation-title"]',
    'div[class*="conversationConversationItemtitle"]',
)

SEL_CONV_SUBTITLES: tuple[str, ...] = (
    '[data-e2e="conversation-last-message"]',
    'div[class*="conversationConversationItemcontent"]',
    'div[class*="ConversationItemcontent"]',
    'div[class*="lastMessage"]',
)

SEL_MSG_INPUTS: tuple[str, ...] = (
    '[data-e2e="msg-input"] [contenteditable="true"]',
    'div[class*="messageEditorinputArea"][contenteditable="true"]',
    'div[class*="messageEditorimChatEditorContainer"] [contenteditable="true"]',
    'div[class*="messageMsgInput"] [contenteditable="true"]',
    '[contenteditable="true"]',
)

SEL_SEND_FILE_CONFIRM: tuple[str, ...] = (
    "button.MsgInputSendFileModalbtnSure",
    '[class*="MsgInputSendFileModalbtnSure"]',
)

SEL_VIDEO_SHARE_ICONS: tuple[str, ...] = (
    '[data-e2e="video-share-icon-container"]',
    '[data-e2e="share-icon"]',
)

_DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/130.0.0.0 Safari/537.36 Edg/130.0.0.0"
)

_TIME_LINE_RE = re.compile(
    r"^(?:\d{1,2}:\d{2}|昨天|前天|星期[一二三四五六日天]|\d{1,2}[-/]\d{1,2}|\d{4}[-/]\d{1,2}[-/]\d{1,2})$"
)
_UNREAD_NUM_RE = re.compile(r"^\d{1,3}\+?$")
_TRAILING_SHARE_RE = re.compile(r"\s*(?:分享|捎句话)\s*$")
_TRAILING_BADGE_RE = re.compile(r"\s+\d{1,3}\+?\s*$")
_CONV_ID_STRICT_RE = re.compile(r"^\d+:\d+:\d+:\d+$")


def _validate_conv_pair(raw_conv_id: Any, raw_short_id: Any) -> tuple[str, int] | None:
    """Validate `(real_conv_id, short_id)` extracted from page Fiber/Store/IndexedDB."""
    conv_id = str(raw_conv_id or "").strip()
    if not conv_id or ":" not in conv_id or any(ch.isspace() for ch in conv_id):
        return None
    if not _CONV_ID_STRICT_RE.match(conv_id) and len(conv_id) < 5:
        return None
    short_str = str(raw_short_id or "").strip()
    if not short_str:
        return None
    try:
        short_id = int(short_str, 10)
    except ValueError:
        return None
    if short_id <= 0:
        return None
    return conv_id, short_id


def clean_conversation_title(raw: str) -> str:
    """Strip trailing unread count badges and timestamp lines from a DOM conversation title."""
    if not raw:
        return ""
    lines = [line.strip() for line in str(raw).splitlines() if line.strip()]
    while len(lines) > 1 and (
        _TIME_LINE_RE.match(lines[-1]) or _UNREAD_NUM_RE.match(lines[-1])
    ):
        lines.pop()
    return lines[0] if lines else ""


def match_conversation_title(candidates: list[str], target_name: str) -> int | None:
    """Score exact -> prefix -> substring match; return None if unmatched to prevent wrong-peer send."""
    target = clean_conversation_title(target_name).strip().lower()
    if not target:
        return None
    cleaned = [clean_conversation_title(c).strip().lower() for c in candidates]

    for idx, cand in enumerate(cleaned):
        if cand == target:
            return idx
    for idx, cand in enumerate(cleaned):
        if cand and (cand.startswith(target) or target.startswith(cand)):
            return idx
    for idx, cand in enumerate(cleaned):
        if cand and (target in cand or cand in target):
            return idx
    return None


def parse_share_panel_friend_name(row_text: str) -> str:
    """Normalize a hover-share popup row label into a clean friend nickname."""
    text = " ".join((row_text or "").strip().split())
    text = _TRAILING_SHARE_RE.sub("", text).strip()
    text = _TRAILING_BADGE_RE.sub("", text).strip()
    return text


def chunk_dm_text(text: str, *, max_chars: int = 2000) -> list[str]:
    """Split outgoing DM text cleanly into <= max_chars bubbles."""
    cleaned = (text or "").strip()
    if not cleaned:
        return []
    limit = max(100, int(max_chars))
    if len(cleaned) <= limit:
        return [cleaned]

    chunks: list[str] = []
    remaining = cleaned
    while remaining:
        if len(remaining) <= limit:
            chunks.append(remaining)
            break
        split_at = remaining.rfind("\n", 0, limit)
        if split_at < limit // 2:
            split_at = remaining.rfind("。", 0, limit)
            if split_at >= limit // 2:
                split_at += 1
        if split_at < limit // 2:
            split_at = limit
        part = remaining[:split_at].strip()
        if part:
            chunks.append(part)
        remaining = remaining[split_at:].strip()
    return chunks


def convert_image_for_douyin_dm(
    image_bytes_or_path: bytes | str | Path,
) -> tuple[bytes, str, str]:
    """Prepare image bytes for Douyin DM upload, auto-converting WEBP -> PNG via Pillow."""
    if isinstance(image_bytes_or_path, (bytes, bytearray)):
        raw = bytes(image_bytes_or_path)
        src_ext = sniff_image_ext(raw)
    else:
        path = Path(image_bytes_or_path)
        if not path.is_file():
            raise FileNotFoundError(f"DM image file not found: {path}")
        raw = path.read_bytes()
        src_ext = path.suffix.lower() or sniff_image_ext(raw)

    is_webp = src_ext == ".webp" or sniff_image_ext(raw) == ".webp"
    if is_webp:
        with Image.open(io.BytesIO(raw)) as im:
            buf = io.BytesIO()
            im.convert("RGBA").save(buf, format="PNG")
            return buf.getvalue(), "image.png", "image/png"

    ext = sniff_image_ext(raw)
    if ext == ".png":
        return raw, "image.png", "image/png"
    if ext == ".jpg":
        return raw, "image.jpg", "image/jpeg"

    with Image.open(io.BytesIO(raw)) as im:
        buf = io.BytesIO()
        im.convert("RGBA").save(buf, format="PNG")
        return buf.getvalue(), "image.png", "image/png"


class DouyinDmClient:
    """High-level Douyin Web DM client backed by SharedBrowserManager."""

    def __init__(
        self,
        shared_browser: SharedBrowserManager,
        config: WatchConfig | None = None,
        *,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.shared_browser = shared_browser
        self.config = config or shared_browser.config
        self._http_client = http_client
        self._owns_http = http_client is None
        self.self_uid: str = ""
        self.self_nickname: str = ""
        self.self_avatar: str = ""
        self.conv_cache: dict[str, tuple[str, int]] = {}
        self._peer_nick_cache: dict[str, str] = {}
        self._last_bubble_sent_at: float = 0.0
        self._conv_list_wait_s: float = 5.0
        self._seen_context_generation: int = -1
        self._post_rebuild_ready_wait_s: float = 5.0

    def _get_http_client(self) -> httpx.AsyncClient:
        if self._http_client is None:
            self._http_client = build_httpx_client(
                self.config,
                headers={"User-Agent": _DESKTOP_UA},
                follow_redirects=True,
                timeout=self.config.http_timeout_s,
            )
            self._owns_http = True
        return self._http_client

    async def close(self) -> None:
        """Close owned HTTP client (does NOT close the shared browser manager)."""
        if self._http_client is not None and self._owns_http:
            await self._http_client.aclose()
            self._http_client = None

    def reset_session_state(self) -> None:
        """Clear cached Douyin DM account identity and conversation mappings on logout."""
        self.self_uid = ""
        self.self_nickname = ""
        self.self_avatar = ""
        self.conv_cache.clear()
        self._peer_nick_cache.clear()
        self._seen_context_generation = -1

    @property
    def is_ready(self) -> bool:
        if (
            self.shared_browser.is_closed()
            or not self.shared_browser.is_logged_in
            or self.shared_browser.captcha_tripped
        ):
            return False
        cur_gen = int(getattr(self.shared_browser, "context_generation", 0) or 0)
        if cur_gen > 0 and cur_gen != self._seen_context_generation:
            return False
        return True

    # ------------------------------------------------------------------
    # Chat Readiness, Friend Discovery & Conversation Resolution
    # ------------------------------------------------------------------

    async def _check_page_captcha_locked(self, page: Any) -> None:
        hit = await self.shared_browser._page_has_captcha(page)
        if hit:
            self.shared_browser.mark_captcha(hit)
            raise CaptchaError(hit)

    async def _hydrate_self_user_info_locked(
        self,
        page: Any,
        *,
        wait_s: float = 2.5,
        poll_interval_s: float = 0.25,
    ) -> tuple[str, str]:
        """Read `self_uid`/`self_nickname`/`self_avatar`, waiting briefly for `/chat` store hydration."""
        deadline = time.monotonic() + max(0.0, float(wait_s))
        while True:
            uid, nick = await self.shared_browser._read_self_user_info(page)
            if uid:
                self.self_uid = uid
            if nick:
                self.self_nickname = nick
            if self.shared_browser.self_avatar:
                self.self_avatar = self.shared_browser.self_avatar
            if self.self_uid or time.monotonic() >= deadline:
                return self.self_uid, self.self_nickname
            await asyncio.sleep(max(0.02, float(poll_interval_s)))

    async def _detect_chat_login_wall_locked(self, page: Any) -> bool:
        """Return True if `/chat` redirected to a login wall, dropped sessionid, or shows a login modal."""
        page_url = str(getattr(page, "url", "") or "").strip().lower()
        if any(tok in page_url for tok in ("sso.douyin.com", "passport.douyin.com", "/login")):
            return True
        if not await self.shared_browser._check_login_cookies_locked():
            return True
        evaluate_fn = getattr(page, "evaluate", None)
        if not callable(evaluate_fn):
            return False
        try:
            hit = await evaluate_fn(
                """(args) => {
                    try {
                        const href = String((window.location && window.location.href) || '').toLowerCase();
                        if (
                            href.includes('sso.douyin.com')
                            || href.includes('passport.douyin.com')
                            || href.includes('/login')
                        ) {
                            return true;
                        }
                        for (const sel of args.itemSels) {
                            if (document.querySelectorAll(sel).length > 0) {
                                return false;
                            }
                        }
                        const loginSels = [
                            '[id*="login-full-panel"]',
                            '[class*="login-modal"]',
                            '[class*="LoginModal"]',
                            '[class*="web-login"]',
                            '[data-e2e="login-button"]',
                            '[data-e2e="dy-account-close"]',
                        ];
                        for (const sel of loginSels) {
                            const el = document.querySelector(sel);
                            if (el) {
                                const st = window.getComputedStyle ? window.getComputedStyle(el) : null;
                                if (!st || (st.display !== 'none' && st.visibility !== 'hidden')) {
                                    return true;
                                }
                            }
                        }
                        const bodyText = String((document.body && document.body.innerText) || '');
                        if (
                            bodyText.includes('扫码登录')
                            || bodyText.includes('登录后即可')
                            || bodyText.includes('请先登录')
                            || bodyText.includes('验证码登录')
                        ) {
                            return true;
                        }
                    } catch (_e) {}
                    return false;
                }""",
                {"itemSels": list(SEL_CONV_ITEMS)},
            )
        except Exception:
            return False
        return hit is True

    async def ensure_chat_ready(
        self,
        *,
        self_uid_wait_s: float = 2.5,
        self_uid_poll_s: float = 0.25,
    ) -> tuple[str, str]:
        """Ensure Tab 0 is on `/chat`, logged in, captcha-free, and load `self_uid`/`self_nickname`."""
        async with self.shared_browser.chat_tab(ensure_url=True) as page:
            await self._check_page_captcha_locked(page)
            if not await self.shared_browser._check_login_cookies_locked():
                raise LoginWallError(
                    "Douyin DM session is not logged in (missing non-empty sessionid cookie)."
                )
            self.shared_browser.set_dm_pinned(True)

            cur_gen = int(getattr(self.shared_browser, "context_generation", 0) or 0)
            if cur_gen > 0 and cur_gen != self._seen_context_generation:
                self.conv_cache.clear()
                self._peer_nick_cache.clear()
                self.self_uid = ""
                self.self_nickname = ""
                last_inject = float(
                    getattr(self.shared_browser, "last_cookie_inject_at", 0.0) or 0.0
                )
                if last_inject > 0.0:
                    wait_budget = max(0.0, float(self._post_rebuild_ready_wait_s))
                    poll_step = max(0.02, float(self_uid_poll_s))
                    deadline = time.monotonic() + wait_budget
                    while True:
                        await self._check_page_captcha_locked(page)
                        if await self._detect_chat_login_wall_locked(page):
                            raise LoginWallError(
                                "Douyin /chat redirected to login wall after browser rebuild"
                            )
                        uid, nick = await self.shared_browser._read_self_user_info(page)
                        if uid:
                            self.self_uid = uid
                        if nick:
                            self.self_nickname = nick
                        if getattr(self.shared_browser, "self_avatar", ""):
                            self.self_avatar = self.shared_browser.self_avatar
                        conv_entries: list[dict[str, Any]] = []
                        if not self.self_uid:
                            try:
                                conv_entries = await self._read_conversation_titles_locked(page)
                            except Exception:
                                conv_entries = []
                        if self.self_uid or conv_entries or time.monotonic() >= deadline:
                            break
                        await asyncio.sleep(
                            min(poll_step, max(0.01, deadline - time.monotonic()))
                        )
                else:
                    if await self._detect_chat_login_wall_locked(page):
                        raise LoginWallError(
                            "Douyin /chat redirected to login wall after browser rebuild"
                        )
                    await self._hydrate_self_user_info_locked(
                        page,
                        wait_s=self_uid_wait_s,
                        poll_interval_s=self_uid_poll_s,
                    )

                self._seen_context_generation = cur_gen
                logger.info(
                    "Douyin DM /chat session stabilized after browser rebuild (gen=%d, uid=%s).",
                    cur_gen,
                    self.self_uid or "pending",
                )
                return self.self_uid, self.self_nickname

            return await self._hydrate_self_user_info_locked(
                page,
                wait_s=0.0 if self.self_uid else self_uid_wait_s,
                poll_interval_s=self_uid_poll_s,
            )

    async def list_recent_conversations(self, limit: int = 20) -> list[FriendContact]:
        """Read visible `/chat` sidebar conversations for the Visual Setup Wizard friend picker."""
        cap = max(1, min(50, int(limit)))
        async with self.shared_browser.chat_tab(ensure_url=True) as page:
            await self._check_page_captcha_locked(page)
            if not await self.shared_browser._check_login_cookies_locked():
                raise LoginWallError("Douyin DM session is not logged in.")

            rows = await page.evaluate(
                """(args) => {
                    let items = [];
                    for (const sel of args.itemSels) {
                        const found = Array.from(document.querySelectorAll(sel));
                        if (found.length > 0) { items = found; break; }
                    }
                    return items.slice(0, args.limit).map((el) => {
                        let titleText = '';
                        for (const tsel of args.titleSels) {
                            const tn = el.querySelector(tsel);
                            if (tn && tn.innerText) { titleText = tn.innerText; break; }
                        }
                        let subText = '';
                        for (const ssel of args.subSels) {
                            const sn = el.querySelector(ssel);
                            if (sn && sn.innerText) { subText = sn.innerText; break; }
                        }
                        const img = el.querySelector('img');
                        const avatar = img && img.src ? String(img.src) : '';
                        const fullText = el.innerText || '';
                        return {title: titleText, subtitle: subText, full_text: fullText, avatar: avatar};
                    });
                }""",
                {
                    "itemSels": list(SEL_CONV_ITEMS),
                    "titleSels": list(SEL_CONV_TITLES),
                    "subSels": list(SEL_CONV_SUBTITLES),
                    "limit": cap,
                },
            )

        contacts: list[FriendContact] = []
        seen: set[str] = set()
        for row in rows or ():
            if not isinstance(row, Mapping):
                continue
            raw_title = str(row.get("title") or row.get("full_text") or "")
            nickname = clean_conversation_title(raw_title)
            if not nickname or nickname in seen:
                continue
            if self.self_nickname and nickname == self.self_nickname:
                continue

            subtitle = " ".join(str(row.get("subtitle") or "").split()).strip()
            if not subtitle:
                lines = [
                    ln.strip()
                    for ln in str(row.get("full_text") or "").splitlines()
                    if ln.strip()
                ]
                for ln in lines[1:]:
                    if not _TIME_LINE_RE.match(ln) and not _UNREAD_NUM_RE.match(ln):
                        if ln != nickname:
                            subtitle = ln
                            break

            avatar = str(row.get("avatar") or "").strip()
            if avatar and not avatar.startswith(("http://", "https://")):
                avatar = ""

            seen.add(nickname)
            contacts.append(
                FriendContact(
                    platform="douyin",
                    id=nickname,
                    nickname=nickname,
                    avatar=avatar,
                    subtitle=subtitle[:80],
                )
            )
            if len(contacts) >= cap:
                break
        return contacts

    async def _read_conversation_titles_locked(self, page: Any) -> list[dict[str, Any]]:
        titles_result = await page.evaluate(
            """(args) => {
                const itemSels = args.itemSels;
                const titleSels = args.titleSels;
                let items = [];
                for (const sel of itemSels) {
                    const found = Array.from(document.querySelectorAll(sel));
                    if (found.length > 0) { items = found; break; }
                }
                return items.map((el, idx) => {
                    let titleText = '';
                    for (const tsel of titleSels) {
                        const tn = el.querySelector(tsel);
                        if (tn && tn.innerText) { titleText = tn.innerText; break; }
                    }
                    if (!titleText) titleText = el.innerText || '';
                    return {idx, title: titleText};
                });
            }""",
            {"itemSels": list(SEL_CONV_ITEMS), "titleSels": list(SEL_CONV_TITLES)},
        )
        return [dict(e) for e in (titles_result or ()) if isinstance(e, Mapping)]

    async def _wait_for_conversation_list_locked(
        self,
        page: Any,
        *,
        timeout_s: float | None = None,
        poll_interval_s: float = 0.25,
    ) -> list[dict[str, Any]]:
        """Read visible `/chat` conversation list immediately; only poll if empty (DOM hydrating)."""
        entries = await self._read_conversation_titles_locked(page)
        if entries:
            return entries
        eff_timeout = (
            float(self._conv_list_wait_s) if timeout_s is None else max(0.0, float(timeout_s))
        )
        if eff_timeout <= 0.0:
            return entries
        deadline = time.monotonic() + eff_timeout
        interval = max(0.02, float(poll_interval_s))
        while time.monotonic() < deadline:
            await asyncio.sleep(min(interval, max(0.01, deadline - time.monotonic())))
            entries = await self._read_conversation_titles_locked(page)
            if entries:
                return entries
        return entries

    async def _click_conversation_index_locked(self, page: Any, idx: int) -> bool:
        clicked = await page.evaluate(
            """(args) => {
                for (const sel of args.itemSels) {
                    const found = Array.from(document.querySelectorAll(sel));
                    if (found.length > args.index) {
                        found[args.index].click();
                        return true;
                    }
                }
                return false;
            }""",
            {"itemSels": list(SEL_CONV_ITEMS), "index": int(idx)},
        )
        return bool(clicked)

    async def _match_conversation_by_identifier_locked(
        self,
        page: Any,
        identifier: str,
        candidates: list[str],
    ) -> int | None:
        """Locate a `/chat` row by numeric UID or Douyin handle (`unique_id` / `short_id`)."""
        raw_target = str(identifier or "").strip()
        if not raw_target:
            return None
        is_numeric_uid = raw_target.isdigit() and len(raw_target) >= 5
        try:
            res = await page.evaluate(
                """(args) => {
                    const target = String(args.target || '').trim();
                    const targetLower = target.toLowerCase();
                    const isNumUid = Boolean(args.isNumericUid);
                    if (!target) return { matchedIdx: -1, resolvedNames: [] };

                    const resolvedNames = new Set();
                    const resolvedUids = new Set();

                    const eqId = (val) => {
                        const s = String(val === null || val === undefined ? '' : val).trim();
                        return Boolean(s && s.toLowerCase() === targetLower);
                    };

                    // (a) Lookup exact key / uid / short_id / unique_id in window.userInfoStore.usersInfoMap
                    try {
                        const ustore = window.userInfoStore && window.userInfoStore.usersInfoMap;
                        const udata = ustore && (ustore.data_ || ustore);
                        const inspectUser = (rawVal, k) => {
                            if (!rawVal || typeof rawVal !== 'object') return;
                            const v = (rawVal.value && typeof rawVal.value === 'object') ? rawVal.value : rawVal;
                            const matched = (
                                eqId(k)
                                || eqId(v.uid) || eqId(v.userId) || eqId(v.id)
                                || eqId(v.short_id) || eqId(v.shortId)
                                || eqId(v.unique_id) || eqId(v.uniqueId)
                            );
                            if (!matched) return;
                            for (const nf of [v.remarkName, v.remark_name, v.nickname, v.nickName, rawVal.nickname]) {
                                const ns = String(nf || '').trim();
                                if (ns) resolvedNames.add(ns);
                            }
                            for (const uf of [v.uid, v.userId, v.id, k]) {
                                const us = String(uf === null || uf === undefined ? '' : uf).trim();
                                if (us && /^\\d+$/.test(us)) resolvedUids.add(us);
                            }
                        };
                        if (udata && typeof udata.forEach === 'function') {
                            udata.forEach((v, k) => inspectUser(v, k));
                        } else if (udata && typeof udata === 'object') {
                            for (const [k, v] of Object.entries(udata)) inspectUser(v, k);
                        }
                    } catch (_e) {}

                    // (b) Inspect each visible conversation DOM node's own React Props / Fiber (hop <= 2, ZERO array traversal!)
                    const nodeMatchesTarget = (root) => {
                        if (!root || typeof root !== 'object' || Array.isArray(root)) return false;
                        const seen = new WeakSet();
                        const queue = [[root, 0]];
                        let visited = 0;
                        while (queue.length > 0 && visited < 120) {
                            const [cur, depth] = queue.shift();
                            if (!cur || typeof cur !== 'object' || Array.isArray(cur) || seen.has(cur)) continue;
                            seen.add(cur);
                            visited += 1;

                            const rawCid = cur.conversationId || cur.conversation_id || cur.convId || cur.conv_id || cur.id;
                            if (typeof rawCid === 'string' && rawCid.includes(':')) {
                                const parts = rawCid.trim().split(':');
                                for (const p of parts) {
                                    if ((isNumUid && p === target) || resolvedUids.has(p)) {
                                        return true;
                                    }
                                }
                            }
                            const userNodes = [cur, cur.otherUser, cur.user, cur.peer, cur.toUser, cur.member];
                            for (const u of userNodes) {
                                if (!u || typeof u !== 'object' || Array.isArray(u)) continue;
                                if (
                                    eqId(u.uid) || eqId(u.userId) || eqId(u.id)
                                    || eqId(u.short_id) || eqId(u.shortId)
                                    || eqId(u.unique_id) || eqId(u.uniqueId)
                                ) {
                                    return true;
                                }
                                for (const uf of [u.uid, u.userId, u.id]) {
                                    const us = String(uf === null || uf === undefined ? '' : uf).trim();
                                    if (us && resolvedUids.has(us)) return true;
                                }
                            }
                            if (depth >= 3) continue;
                            let keys;
                            try { keys = Object.keys(cur); } catch (_e) { continue; }
                            for (let j = 0; j < Math.min(keys.length, 32); j++) {
                                const k = keys[j];
                                if (k.startsWith('_owner') || k === 'children' || k === 'stateNode' || k === 'window' || k === 'document') continue;
                                let v;
                                try { v = cur[k]; } catch (_e) { continue; }
                                if (v && typeof v === 'object' && !Array.isArray(v)) {
                                    queue.push([v, depth + 1]);
                                }
                            }
                        }
                        return false;
                    };

                    try {
                        let items = [];
                        for (const sel of args.itemSels) {
                            const found = Array.from(document.querySelectorAll(sel));
                            if (found.length > 0) { items = found; break; }
                        }
                        for (let i = 0; i < items.length; i++) {
                            const el = items[i];
                            if (!el || typeof el !== 'object') continue;
                            const keys = Object.keys(el);
                            for (const k of keys) {
                                if (k.startsWith('__reactProps$') && nodeMatchesTarget(el[k])) {
                                    return { matchedIdx: i, resolvedNames: Array.from(resolvedNames) };
                                }
                            }
                            for (const k of keys) {
                                if (k.startsWith('__reactFiber$') || k.startsWith('__reactInternalInstance$')) {
                                    let fiber = el[k];
                                    for (let hop = 0; hop <= 2 && fiber; hop++) {
                                        for (const slot of [fiber.memoizedProps, fiber.pendingProps, fiber.memoizedState]) {
                                            if (nodeMatchesTarget(slot)) {
                                                return { matchedIdx: i, resolvedNames: Array.from(resolvedNames) };
                                            }
                                        }
                                        fiber = fiber.return;
                                    }
                                }
                            }
                        }
                    } catch (_e) {}

                    return { matchedIdx: -1, resolvedNames: Array.from(resolvedNames) };
                }""",
                {
                    "itemSels": list(SEL_CONV_ITEMS),
                    "target": raw_target,
                    "isNumericUid": is_numeric_uid,
                },
            )
            if isinstance(res, Mapping):
                idx = res.get("matchedIdx")
                if isinstance(idx, int) and 0 <= idx < len(candidates):
                    return idx
                for rname in res.get("resolvedNames") or ():
                    rn = str(rname or "").strip()
                    if not rn:
                        continue
                    idx2 = match_conversation_title(candidates, rn)
                    if idx2 is not None:
                        return idx2
        except Exception as exc:
            logger.debug("Douyin identifier match fallback skipped for %r: %s", raw_target, exc)
        return None

    async def _locate_and_click_conversation_locked(
        self, page: Any, friend_name: str
    ) -> tuple[str, int, list[str]]:
        """Wait for `/chat` list mount, locate target conversation (nickname/UID/handle), and click it."""
        entries = await self._wait_for_conversation_list_locked(page)
        candidates = [
            str(e.get("title") or "") for e in entries if isinstance(e, Mapping)
        ]
        key = friend_name.strip()
        matched_idx = match_conversation_title(candidates, key)
        if matched_idx is None and candidates:
            matched_idx = await self._match_conversation_by_identifier_locked(
                page, key, candidates
            )
        if matched_idx is None:
            raise DouyinNotFoundError(
                f"Conversation {friend_name!r} not found in visible /chat list "
                f"(candidates={len(candidates)})"
            )
        if not await self._click_conversation_index_locked(page, matched_idx):
            raise DouyinNotFoundError(
                f"Failed to click matched conversation index {matched_idx} for {friend_name!r}"
            )
        cleaned_title = clean_conversation_title(candidates[matched_idx])
        if cleaned_title and key:
            self._peer_nick_cache[key] = cleaned_title
        return cleaned_title, matched_idx, candidates

    async def _list_and_click_conversation_locked(
        self, page: Any, friend_name: str
    ) -> str:
        """Find target conversation in DOM with strict match guard and click it."""
        cleaned, _idx, _cands = await self._locate_and_click_conversation_locked(
            page, friend_name
        )
        return cleaned

    async def _extract_conv_from_page_locked(
        self,
        page: Any,
        friend_name: str,
        matched_idx: int,
    ) -> tuple[str, int] | None:
        """Zero-network extraction of `(real_conv_id, short_id)` via React Fiber, IM store, or IndexedDB."""
        raw_target = friend_name.strip()
        clean_name = clean_conversation_title(raw_target).strip().lower()
        cached_nick = self._peer_nick_cache.get(raw_target, "")
        cached_clean = clean_conversation_title(cached_nick).strip().lower() if cached_nick else ""
        is_numeric_uid = raw_target.isdigit() and len(raw_target) >= 5
        try:
            res = await page.evaluate(
                """async (args) => {
                    const cleanTarget = String(args.cleanName || '').trim().toLowerCase();
                    const cachedTarget = String(args.cachedName || '').trim().toLowerCase();
                    const rawTarget = String(args.rawTarget || '').trim();
                    const rawTargetLower = rawTarget.toLowerCase();
                    const isNumericUid = Boolean(args.isNumericUid);
                    const targetNames = [];
                    if (cleanTarget) targetNames.push(cleanTarget);
                    if (cachedTarget && cachedTarget !== cleanTarget) targetNames.push(cachedTarget);
                    const convIdRe = /^\\d+:\\d+:\\d+:\\d+$/;

                    const eqId = (val) => {
                        if (!rawTargetLower) return false;
                        const s = String(val === null || val === undefined ? '' : val).trim();
                        return Boolean(s && s.toLowerCase() === rawTargetLower);
                    };

                    const toIdStr = (val) => {
                        if (val === null || val === undefined) return '';
                        if (typeof val === 'bigint') return val.toString();
                        if (typeof val === 'string') return val.trim();
                        if (typeof val === 'number' && Number.isFinite(val) && val > 0) {
                            return String(Math.trunc(val));
                        }
                        if (typeof val === 'object') {
                            if (typeof val.toString === 'function') {
                                const s = String(val.toString()).trim();
                                if (/^\\d+$/.test(s)) return s;
                            }
                            if (typeof val.low === 'number' && typeof val.high === 'number') {
                                try {
                                    const bi = (BigInt(val.high >>> 0) << 32n) | BigInt(val.low >>> 0);
                                    if (bi > 0n) return bi.toString();
                                } catch (_e) {}
                            }
                        }
                        return '';
                    };

                    const pickPair = (obj) => {
                        if (!obj || typeof obj !== 'object') return null;
                        const rawCid = obj.conversationId || obj.conversation_id || obj.convId || obj.conv_id || obj.id;
                        const rawSid = obj.shortId || obj.conversationShortId || obj.conversation_short_id || obj.short_id;
                        const cid = typeof rawCid === 'string' ? rawCid.trim() : '';
                        const sid = toIdStr(rawSid);
                        if (cid && cid.includes(':') && !/\\s/.test(cid) && (convIdRe.test(cid) || cid.length >= 5) && /^\\d+$/.test(sid) && sid !== '0') {
                            return { conv_id: cid, short_id: sid };
                        }
                        return null;
                    };

                    const scanObj = (root, maxDepth, maxNodes, requirePositive) => {
                        if (!root || typeof root !== 'object') return null;
                        const seen = new WeakSet();
                        const queue = [[root, 0, Array.isArray(root)]];
                        let visited = 0;
                        let bestHit = null;
                        let bestScore = -1;
                        while (queue.length > 0 && visited < maxNodes) {
                            const [cur, depth, inArr] = queue.shift();
                            if (!cur || typeof cur !== 'object' || seen.has(cur)) continue;
                            seen.add(cur);
                            visited += 1;
                            const hit = pickPair(cur);
                            if (hit) {
                                const sc = scorePeerMatch(cur, hit.conv_id);
                                const needPos = Boolean(requirePositive || inArr);
                                if (sc >= 0 && (!needPos || sc > 0)) {
                                    if (sc > bestScore) {
                                        bestScore = sc;
                                        bestHit = { ...hit, _score: sc };
                                        if (sc >= 3) return bestHit;
                                    }
                                }
                            }
                            if (depth >= maxDepth) continue;
                            if (Array.isArray(cur)) {
                                for (let i = 0; i < Math.min(cur.length, 40); i++) {
                                    const v = cur[i];
                                    if (v && typeof v === 'object') queue.push([v, depth + 1, true]);
                                }
                                continue;
                            }
                            let keys;
                            try { keys = Object.keys(cur); } catch (_e) { continue; }
                            for (let i = 0; i < Math.min(keys.length, 40); i++) {
                                const k = keys[i];
                                if (k.startsWith('_owner') || k === 'children' || k === 'stateNode' || k === 'window' || k === 'document') continue;
                                let v;
                                try { v = cur[k]; } catch (_e) { continue; }
                                if (v && typeof v === 'object') {
                                    queue.push([v, depth + 1, Boolean(inArr || Array.isArray(v))]);
                                }
                            }
                        }
                        return bestHit;
                    };

                    // Collect tiered peer UIDs (exact > prefix > substring) from window.userInfoStore.usersInfoMap
                    const exactPeerUids = new Set();
                    const prefixPeerUids = new Set();
                    const subPeerUids = new Set();
                    try {
                        const ustore = window.userInfoStore && window.userInfoStore.usersInfoMap;
                        const udata = ustore && (ustore.data_ || ustore);
                        const checkUser = (rawVal, k) => {
                            if (!rawVal || typeof rawVal !== 'object') return;
                            const v = (rawVal.value && typeof rawVal.value === 'object') ? rawVal.value : rawVal;
                            const uid = String(v.uid || v.userId || v.id || k || '').trim();
                            if (!uid || !/^\\d+$/.test(uid)) return;
                            if (
                                eqId(k)
                                || eqId(v.uid) || eqId(v.userId) || eqId(v.id)
                                || eqId(v.short_id) || eqId(v.shortId)
                                || eqId(v.unique_id) || eqId(v.uniqueId)
                            ) {
                                exactPeerUids.add(uid);
                                return;
                            }
                            const nick = String(v.nickname || v.nickName || v.remarkName || v.remark_name || '').trim().toLowerCase();
                            if (!nick || targetNames.length === 0) return;
                            for (const tn of targetNames) {
                                if (nick === tn) {
                                    exactPeerUids.add(uid);
                                    return;
                                }
                            }
                            for (const tn of targetNames) {
                                if (nick.startsWith(tn) || tn.startsWith(nick)) {
                                    prefixPeerUids.add(uid);
                                    return;
                                }
                            }
                            for (const tn of targetNames) {
                                if (nick.includes(tn) || tn.includes(nick)) {
                                    subPeerUids.add(uid);
                                    return;
                                }
                            }
                        };
                        if (udata && typeof udata.forEach === 'function') {
                            udata.forEach((v, k) => checkUser(v, k));
                        } else if (udata && typeof udata === 'object') {
                            for (const [k, v] of Object.entries(udata)) checkUser(v, k);
                        }
                    } catch (_e) {}

                    // Score candidate match: 3=exact, 2=prefix, 1=substring, 0=neutral (anonymous), -1=conflict
                    const scorePeerMatch = (rec, cid) => {
                        let best = 0;
                        let sawExplicitName = false;
                        let directIdHit = false;

                        if (rec && typeof rec === 'object') {
                            const userNodes = [rec, rec.otherUser, rec.user, rec.peer, rec.toUser, rec.member];
                            for (const u of userNodes) {
                                if (!u || typeof u !== 'object' || Array.isArray(u)) continue;
                                if (
                                    eqId(u.uid) || eqId(u.userId) || eqId(u.id)
                                    || eqId(u.short_id) || eqId(u.shortId)
                                    || eqId(u.unique_id) || eqId(u.uniqueId)
                                ) {
                                    directIdHit = true;
                                    best = 3;
                                    break;
                                }
                            }
                            if (targetNames.length > 0) {
                                const nameFields = [
                                    rec.name, rec.title, rec.nickname, rec.nickName, rec.convName,
                                    rec.remarkName, rec.remark_name,
                                    rec.coreInfo && rec.coreInfo.name,
                                    rec.coreInfo && rec.coreInfo.ext && rec.coreInfo.ext.name,
                                    rec.otherUser && rec.otherUser.nickname,
                                    rec.user && rec.user.nickname,
                                ];
                                for (const nf of nameFields) {
                                    const s = String(nf || '').trim().toLowerCase();
                                    if (!s) continue;
                                    sawExplicitName = true;
                                    for (const tn of targetNames) {
                                        if (s === tn) {
                                            best = Math.max(best, 3);
                                        } else if (s.startsWith(tn) || tn.startsWith(s)) {
                                            best = Math.max(best, 2);
                                        } else if (s.includes(tn) || tn.includes(s)) {
                                            best = Math.max(best, 1);
                                        }
                                    }
                                }
                            }
                        }

                        let uidScore = 0;
                        let exactUidHit = false;
                        if (cid) {
                            const parts = String(cid).split(':');
                            for (const p of parts) {
                                if (isNumericUid && p === rawTarget) {
                                    directIdHit = true;
                                    exactUidHit = true;
                                    uidScore = Math.max(uidScore, 3);
                                } else if (exactPeerUids.has(p)) {
                                    exactUidHit = true;
                                    uidScore = Math.max(uidScore, 3);
                                } else if (exactPeerUids.size === 0 && prefixPeerUids.has(p)) {
                                    uidScore = Math.max(uidScore, 2);
                                } else if (exactPeerUids.size === 0 && prefixPeerUids.size === 0 && subPeerUids.has(p)) {
                                    uidScore = Math.max(uidScore, 1);
                                }
                            }
                        }
                        if (directIdHit) {
                            return 3;
                        }
                        if (exactPeerUids.size > 0 && cid && !exactUidHit && best < 3) {
                            return -1;
                        }
                        const combined = Math.max(best, uidScore);
                        if (sawExplicitName && best === 0) {
                            return -1;
                        }
                        return combined;
                    };

                    // (a) React Fiber / Props on matched conversation DOM item
                    try {
                        let targetEl = null;
                        for (const sel of args.itemSels) {
                            const found = Array.from(document.querySelectorAll(sel));
                            if (found.length > args.matchedIdx) {
                                targetEl = found[args.matchedIdx];
                                break;
                            }
                        }
                        if (targetEl) {
                            let bestReact = null;
                            let bestReactScore = -1;
                            const considerReact = (cand) => {
                                if (!cand) return false;
                                const sc = typeof cand._score === 'number' ? cand._score : 0;
                                if (sc > bestReactScore) {
                                    bestReactScore = sc;
                                    bestReact = { conv_id: cand.conv_id, short_id: cand.short_id, source: 'react' };
                                }
                                return bestReactScore >= 3;
                            };
                            const keys = Object.keys(targetEl);
                            for (const k of keys) {
                                if (k.startsWith('__reactProps$')) {
                                    if (considerReact(scanObj(targetEl[k], 5, 200, false))) {
                                        return bestReact;
                                    }
                                }
                            }
                            for (const k of keys) {
                                if (k.startsWith('__reactFiber$') || k.startsWith('__reactInternalInstance$')) {
                                    let fiber = targetEl[k];
                                    for (let hop = 0; hop < 15 && fiber; hop++) {
                                        const reqPos = hop > 2;
                                        for (const slot of [fiber.memoizedProps, fiber.pendingProps, fiber.memoizedState]) {
                                            if (considerReact(scanObj(slot, 4, 150, reqPos))) {
                                                return bestReact;
                                            }
                                        }
                                        fiber = fiber.return;
                                    }
                                }
                            }
                            if (bestReact) return bestReact;
                        }
                    } catch (_e) {}

                    // (b) In-page IM store / window globals (best score wins; exact=3 early-exits)
                    try {
                        let bestStore = null;
                        let bestStoreScore = 0;
                        const storeCandidates = [
                            window.imStore,
                            window.__IM_STORE__,
                            window.conversationStore,
                            window.userInfoStore && window.userInfoStore.conversationMap,
                            window.userInfoStore && window.userInfoStore.conversations,
                        ];
                        for (const st of storeCandidates) {
                            if (!st || typeof st !== 'object') continue;
                            const entries = [];
                            const rawMap = st.conversationMap || st.conversations || st.convMap || st;
                            if (rawMap && typeof rawMap.forEach === 'function') {
                                rawMap.forEach((v) => entries.push(v));
                            } else if (Array.isArray(rawMap)) {
                                for (const v of rawMap) entries.push(v);
                            } else if (rawMap && typeof rawMap === 'object') {
                                for (const v of Object.values(rawMap)) entries.push(v);
                            }
                            for (const rec of entries.slice(0, 150)) {
                                const hit = pickPair(rec);
                                if (!hit) continue;
                                const sc = scorePeerMatch(rec, hit.conv_id);
                                if (sc > bestStoreScore) {
                                    bestStoreScore = sc;
                                    bestStore = { conv_id: hit.conv_id, short_id: hit.short_id, source: 'store' };
                                    if (sc >= 3) return bestStore;
                                }
                            }
                        }
                        if (bestStore) return bestStore;
                    } catch (_e) {}

                    // (c) Browser IndexedDB read-only scan bounded by idbTimeoutMs (best score wins; exact=3 early-exits)
                    if (typeof indexedDB !== 'undefined' && typeof indexedDB.databases === 'function') {
                        const idbScan = async () => {
                            let bestIdb = null;
                            let bestIdbScore = 0;
                            const dbs = await indexedDB.databases();
                            for (const dbInfo of (dbs || [])) {
                                const dbName = String((dbInfo && dbInfo.name) || '');
                                if (!dbName || !/(im|conv|chat|byted|douyin)/i.test(dbName)) continue;
                                const db = await new Promise((resolve) => {
                                    try {
                                        const req = indexedDB.open(dbName);
                                        req.onsuccess = () => resolve(req.result);
                                        req.onerror = () => resolve(null);
                                        req.onblocked = () => resolve(null);
                                    } catch (_e) { resolve(null); }
                                });
                                if (!db) continue;
                                try {
                                    const storeNames = Array.from(db.objectStoreNames || []).filter((n) =>
                                        /(conv|session|chat|dialog|thread)/i.test(String(n))
                                    );
                                    for (const sName of storeNames) {
                                        const rows = await new Promise((resolve) => {
                                            try {
                                                const tx = db.transaction(sName, 'readonly');
                                                const os = tx.objectStore(sName);
                                                const req = os.getAll(null, 200);
                                                req.onsuccess = () => resolve(req.result || []);
                                                req.onerror = () => resolve([]);
                                            } catch (_e) { resolve([]); }
                                        });
                                        for (const rec of (rows || [])) {
                                            const hit = pickPair(rec) || scanObj(rec, 2, 30, true);
                                            if (!hit) continue;
                                            const sc = typeof hit._score === 'number' ? hit._score : scorePeerMatch(rec, hit.conv_id);
                                            if (sc > bestIdbScore) {
                                                bestIdbScore = sc;
                                                bestIdb = { conv_id: hit.conv_id, short_id: hit.short_id, source: 'idb' };
                                                if (sc >= 3) return bestIdb;
                                            }
                                        }
                                    }
                                } finally {
                                    try { db.close(); } catch (_e) {}
                                }
                            }
                            return bestIdb;
                        };
                        try {
                            const idbHit = await Promise.race([
                                idbScan(),
                                new Promise((resolve) => setTimeout(() => resolve(null), args.idbTimeoutMs || 1500)),
                            ]);
                            if (idbHit) return idbHit;
                        } catch (_e) {}
                    }

                    return null;
                }""",
                {
                    "itemSels": list(SEL_CONV_ITEMS),
                    "cleanName": clean_name,
                    "cachedName": cached_clean,
                    "rawTarget": raw_target,
                    "isNumericUid": is_numeric_uid,
                    "matchedIdx": int(matched_idx),
                    "idbTimeoutMs": 1500,
                },
            )
            if isinstance(res, Mapping):
                pair = _validate_conv_pair(res.get("conv_id"), res.get("short_id"))
                if pair is not None:
                    logger.debug(
                        "Resolved Douyin conversation %r via in-page %s extraction.",
                        friend_name,
                        str(res.get("source") or "page"),
                    )
                    return pair
        except Exception as exc:
            logger.debug("In-page Douyin conversation extraction skipped: %s", exc)
        return None

    async def resolve_conversation(
        self,
        friend_name: str,
        *,
        force_refresh: bool = False,
        capture_timeout_s: float = 6.0,
    ) -> tuple[str, int]:
        """Resolve and cache `(real_conv_id, short_id)` via page Fiber/Store/IDB or XHR capture."""
        key = friend_name.strip()
        if not key:
            raise InvalidDouyinRefError("Conversation friend_name must not be empty.")
        if not force_refresh and key in self.conv_cache:
            return self.conv_cache[key]

        async with self.shared_browser.chat_tab(ensure_url=True) as page:
            await self._check_page_captcha_locked(page)
            if not await self.shared_browser._check_login_cookies_locked():
                raise LoginWallError("Douyin DM session is not logged in.")

            for attempt in range(2):
                captured: list[tuple[str, int]] = []
                got_event = asyncio.Event()
                listener_active = False

                def _on_request(req: Any) -> None:
                    if not listener_active:
                        return
                    try:
                        method = str(getattr(req, "method", "") or "").upper()
                        url = str(getattr(req, "url", "") or "")
                        if method != "POST" or "get_by_conversation" not in url:
                            return
                        raw_buf = getattr(req, "post_data_buffer", None)
                        if isinstance(raw_buf, (bytes, bytearray)):
                            parsed = parse_conv_request_body(bytes(raw_buf))
                            if parsed is not None:
                                captured.append(parsed)
                                got_event.set()
                    except Exception:
                        return

                on_fn = getattr(page, "on", None)
                rem_fn = getattr(page, "remove_listener", None) or getattr(page, "off", None)
                if callable(on_fn):
                    on_fn("request", _on_request)
                    listener_active = True

                try:
                    _cleaned, matched_idx, candidates = (
                        await self._locate_and_click_conversation_locked(page, key)
                    )

                    # Fast path 1: zero-network extraction (React Fiber / IM store / IndexedDB)
                    extracted = await self._extract_conv_from_page_locked(
                        page, key, matched_idx
                    )
                    if extracted is not None:
                        self.conv_cache[key] = extracted
                        return extracted

                    # Fast path 2: XHR triggered directly by first click
                    if not captured:
                        try:
                            await asyncio.wait_for(
                                got_event.wait(),
                                timeout=min(float(capture_timeout_s), 3.0),
                            )
                        except asyncio.TimeoutError:
                            pass
                    if captured:
                        self.conv_cache[key] = captured[0]
                        return captured[0]

                    # Fallback 3: Target may already be selected (React skips duplicate click).
                    # Pause/detach listener -> switch to a different conversation -> clear -> re-attach -> click target!
                    listener_active = False
                    if callable(rem_fn):
                        try:
                            rem_fn("request", _on_request)
                        except Exception:
                            pass

                    other_idx = next(
                        (i for i in range(len(candidates)) if i != matched_idx), None
                    )
                    if other_idx is not None:
                        await self._click_conversation_index_locked(page, other_idx)
                        await asyncio.sleep(0.35)

                    captured.clear()
                    got_event.clear()
                    if callable(on_fn):
                        on_fn("request", _on_request)
                        listener_active = True

                    await self._click_conversation_index_locked(page, matched_idx)
                    if other_idx is None:
                        try:
                            await page.evaluate(
                                """() => {
                                    const els = document.querySelectorAll(
                                        '[class*="messageList"], [class*="MessageList"], [data-e2e="message-list"]'
                                    );
                                    for (const el of els) {
                                        if (el && typeof el.scrollTop === 'number') el.scrollTop = 0;
                                    }
                                }"""
                            )
                        except Exception:
                            pass

                    try:
                        await asyncio.wait_for(
                            got_event.wait(), timeout=float(capture_timeout_s)
                        )
                    except asyncio.TimeoutError:
                        pass

                    if captured:
                        self.conv_cache[key] = captured[0]
                        return captured[0]

                    extracted_retry = await self._extract_conv_from_page_locked(
                        page, key, matched_idx
                    )
                    if extracted_retry is not None:
                        self.conv_cache[key] = extracted_retry
                        return extracted_retry
                finally:
                    listener_active = False
                    if callable(rem_fn):
                        try:
                            rem_fn("request", _on_request)
                        except Exception:
                            pass

                if attempt == 0:
                    await page.goto(
                        DOUYIN_CHAT_URL,
                        wait_until="domcontentloaded",
                        timeout=int(self.config.browser_nav_timeout_s * 1000),
                    )
                    await self._wait_for_conversation_list_locked(page)

        raise DouyinNotFoundError(
            f"Could not capture get_by_conversation (real_conv_id, short_id) for {friend_name!r}"
        )

    # ------------------------------------------------------------------
    # In-Page imapi Protobuf Polling
    # ------------------------------------------------------------------

    async def _post_imapi_in_page_locked(self, page: Any, req_bytes: bytes) -> bytes:
        req_b64 = base64.b64encode(req_bytes).decode("ascii")
        resp_b64 = await page.evaluate(
            """async (args) => {
                const raw = atob(args.reqB64);
                const body = new Uint8Array(raw.length);
                for (let i = 0; i < raw.length; i++) body[i] = raw.charCodeAt(i);
                return await new Promise((resolve, reject) => {
                    const xhr = new XMLHttpRequest();
                    xhr.open('POST', args.url, true);
                    xhr.responseType = 'arraybuffer';
                    xhr.withCredentials = true;
                    xhr.setRequestHeader('Content-Type', 'application/x-protobuf');
                    xhr.setRequestHeader('Accept', 'application/x-protobuf');
                    xhr.onload = () => {
                        if (xhr.status < 200 || xhr.status >= 300) {
                            reject(new Error('imapi HTTP ' + xhr.status));
                            return;
                        }
                        const bytes = new Uint8Array(xhr.response || new ArrayBuffer(0));
                        let bin = '';
                        const chunk = 8192;
                        for (let i = 0; i < bytes.length; i += chunk) {
                            bin += String.fromCharCode(...bytes.subarray(i, i + chunk));
                        }
                        resolve(btoa(bin));
                    };
                    xhr.onerror = () => reject(new Error('imapi network error'));
                    xhr.send(body);
                });
            }""",
            {"url": IMAPI_GET_BY_CONVERSATION_URL, "reqB64": req_b64},
        )
        if not resp_b64:
            return b""
        return base64.b64decode(str(resp_b64))

    async def _read_nickname_map_locked(self, page: Any) -> dict[str, str]:
        try:
            raw_map = await page.evaluate(
                """() => {
                    const out = {};
                    const store = window.userInfoStore && window.userInfoStore.usersInfoMap;
                    const data = store && (store.data_ || store);
                    if (data && typeof data.forEach === 'function') {
                        data.forEach((v, k) => {
                            const nick = v && (v.nickname || v.nickName || (v.value && v.value.nickname));
                            if (nick) out[String(k)] = String(nick);
                        });
                    } else if (data && typeof data === 'object') {
                        for (const [k, v] of Object.entries(data)) {
                            const nick = v && (v.nickname || v.nickName);
                            if (nick) out[String(k)] = String(nick);
                        }
                    }
                    return out;
                }"""
            )
            if isinstance(raw_map, Mapping):
                return {str(k): str(v) for k, v in raw_map.items() if v}
        except Exception:
            pass
        return {}

    async def _decrypt_message_images(self, msg: DmMessage) -> None:
        if not msg.encrypted_image_specs:
            return
        client = self._get_http_client()
        for spec in msg.encrypted_image_specs:
            urls = list(spec.get("urls") or ())
            skey = str(spec.get("skey") or "")
            if not urls or not skey:
                continue
            for url in urls:
                try:
                    resp = await client.get(url, timeout=self.config.http_timeout_s)
                    if resp.status_code != 200 or len(resp.content) <= 12:
                        continue
                    plain, ext = decrypt_dm_image_bytes(resp.content, skey)
                    msg.image_bytes_list.append((plain, ext))
                    break
                except Exception as exc:
                    logger.debug("DM image download/decrypt failed for %s: %s", url, exc)
                    continue

    async def poll_conversation(
        self,
        friend_name: str,
        *,
        since_server_id: int = 0,
        limit: int = 50,
        decrypt_images: bool = True,
        include_self: bool = False,
    ) -> list[DmMessage]:
        """Poll `imapi` in-page for new messages in a whitelisted conversation."""
        await self.ensure_chat_ready()
        real_conv_id, short_id = await self.resolve_conversation(friend_name)
        req_bytes = build_get_by_conversation_request(
            real_conv_id, short_id, limit=limit
        )

        async with self.shared_browser.chat_tab(ensure_url=True) as page:
            await self._check_page_captcha_locked(page)
            if not self.self_uid:
                await self._hydrate_self_user_info_locked(
                    page, wait_s=1.0, poll_interval_s=0.2
                )
            resp_bytes = await self._post_imapi_in_page_locked(page, req_bytes)
            nickname_map = await self._read_nickname_map_locked(page)

        if not include_self and not self.self_uid:
            logger.warning(
                "Douyin DM self_uid is still empty for conversation %r; "
                "failing closed to prevent bot echo loop.",
                friend_name,
            )
            return []

        raw_msgs, _next_ts, _has_more = decode_get_by_conversation_response(resp_bytes)

        if raw_msgs and all(
            str(m.get("conv_id") or "") not in ("", real_conv_id) for m in raw_msgs
        ):
            self.conv_cache.pop(friend_name.strip(), None)
            return []

        parsed: list[DmMessage] = []
        for raw in raw_msgs:
            msg = parse_dm_message(
                raw,
                expected_conv_id=real_conv_id,
                self_uid=self.self_uid,
                nickname_lookup=nickname_map,
                include_self=include_self,
            )
            if msg is None:
                continue
            if msg.server_id <= since_server_id:
                continue
            if not msg.sender_nickname and msg.sender_uid != self.self_uid:
                msg.sender_nickname = (
                    self._peer_nick_cache.get(friend_name.strip()) or friend_name.strip()
                )
            parsed.append(msg)

        parsed.sort(key=lambda m: (m.created_at_ms, m.server_id))
        if decrypt_images:
            for msg in parsed:
                await self._decrypt_message_images(msg)
        return parsed

    # ------------------------------------------------------------------
    # Outbound /chat Text & Image Send
    # ------------------------------------------------------------------

    async def _find_editor_selector_locked(self, page: Any) -> str:
        found = await page.evaluate(
            """(sels) => {
                for (const sel of sels) {
                    const el = document.querySelector(sel);
                    if (el) return sel;
                }
                return '';
            }""",
            list(SEL_MSG_INPUTS),
        )
        if not found:
            raise DouyinTransportError("Douyin /chat message input editor not found")
        return str(found)

    async def _paste_text_into_editor_locked(
        self, page: Any, editor_sel: str, text: str
    ) -> None:
        loc = page.locator(editor_sel).first
        await loc.click()
        await page.keyboard.press("ControlOrMeta+a")
        await page.keyboard.press("Backspace")
        await asyncio.sleep(0.15)

        dispatched = await page.evaluate(
            """(args) => {
                const el = document.querySelector(args.sel);
                if (!el) return false;
                el.focus();
                try {
                    const dt = new DataTransfer();
                    dt.setData('text/plain', args.text);
                    const ev = new ClipboardEvent('paste', {
                        clipboardData: dt,
                        bubbles: true,
                        cancelable: true,
                    });
                    el.dispatchEvent(ev);
                    return (el.innerText || '').trim().length > 0;
                } catch (e) {
                    return false;
                }
            }""",
            {"sel": editor_sel, "text": text},
        )
        if not dispatched:
            await page.keyboard.insert_text(text)

    async def _verify_text_delivered_locked(
        self, page: Any, friend_name: str, chunk: str
    ) -> bool:
        needle = chunk[:20].strip()
        if not needle:
            return True
        cached = self.conv_cache.get(friend_name.strip())
        if cached is not None:
            real_conv_id, short_id = cached
            try:
                req = build_get_by_conversation_request(
                    real_conv_id, short_id, limit=15
                )
                resp_bytes = await self._post_imapi_in_page_locked(page, req)
                raw_msgs, _, _ = decode_get_by_conversation_response(resp_bytes)
                for raw in reversed(raw_msgs):
                    parsed = parse_dm_message(
                        raw,
                        expected_conv_id=real_conv_id,
                        self_uid=self.self_uid,
                        include_self=True,
                    )
                    if parsed is None:
                        continue
                    if self.self_uid and parsed.sender_uid != self.self_uid:
                        continue
                    if needle in parsed.text:
                        return True
            except Exception as exc:
                logger.debug("imapi delivery verification fallback to DOM: %s", exc)

        try:
            dom_ok = await page.evaluate(
                """(needle) => {
                    const boxes = Array.from(
                        document.querySelectorAll('div[class*="messageMessageBoxmessageBox"]')
                    ).slice(-6);
                    return boxes.some((b) => (b.innerText || '').includes(needle));
                }""",
                needle,
            )
            return bool(dom_ok)
        except Exception:
            return False

    async def send_text(
        self,
        friend_name: str,
        text: str,
        *,
        verify_delivery: bool = True,
        inter_bubble_sleep: bool = True,
    ) -> bool:
        """Send text to a target Douyin DM friend with chunking, pacing, and imapi verification."""
        chunks = chunk_dm_text(text, max_chars=2000)
        if not chunks:
            return False

        await self.ensure_chat_ready()
        async with self.shared_browser.chat_tab(ensure_url=True) as page:
            await self._check_page_captcha_locked(page)
            await self._list_and_click_conversation_locked(page, friend_name)
            editor_sel = await self._find_editor_selector_locked(page)

            all_ok = True
            for chunk in chunks:
                if inter_bubble_sleep and self._last_bubble_sent_at > 0:
                    min_d = self.config.dm_inter_bubble_delay_min_s
                    max_d = max(min_d, self.config.dm_inter_bubble_delay_max_s)
                    target_gap = random.uniform(min_d, max_d)
                    elapsed = time.monotonic() - self._last_bubble_sent_at
                    if elapsed < target_gap:
                        await asyncio.sleep(target_gap - elapsed)

                await self._paste_text_into_editor_locked(page, editor_sel, chunk)
                await page.keyboard.press("Enter")
                self._last_bubble_sent_at = time.monotonic()
                await asyncio.sleep(1.3)

                if verify_delivery:
                    delivered = await self._verify_text_delivered_locked(
                        page, friend_name, chunk
                    )
                    if not delivered:
                        all_ok = False
            return all_ok

    async def send_image(
        self,
        friend_name: str,
        image_bytes_or_path: bytes | str | Path,
    ) -> bool:
        """Send an image in Douyin DM (auto-converting WEBP -> PNG via Pillow)."""
        img_bytes, filename, mime_type = convert_image_for_douyin_dm(image_bytes_or_path)
        img_b64 = base64.b64encode(img_bytes).decode("ascii")

        await self.ensure_chat_ready()
        async with self.shared_browser.chat_tab(ensure_url=True) as page:
            await self._check_page_captcha_locked(page)
            await self._list_and_click_conversation_locked(page, friend_name)
            editor_sel = await self._find_editor_selector_locked(page)
            await page.locator(editor_sel).first.click()

            await page.evaluate(
                """(args) => {
                    const el = document.querySelector(args.sel);
                    if (!el) return false;
                    el.focus();
                    const raw = atob(args.b64);
                    const arr = new Uint8Array(raw.length);
                    for (let i = 0; i < raw.length; i++) arr[i] = raw.charCodeAt(i);
                    const file = new File([arr], args.filename, {type: args.mime});
                    const dt = new DataTransfer();
                    dt.items.add(file);
                    const ev = new ClipboardEvent('paste', {
                        clipboardData: dt,
                        bubbles: true,
                        cancelable: true,
                    });
                    el.dispatchEvent(ev);
                    return true;
                }""",
                {
                    "sel": editor_sel,
                    "b64": img_b64,
                    "filename": filename,
                    "mime": mime_type,
                },
            )

            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                for sel in SEL_SEND_FILE_CONFIRM:
                    try:
                        loc = page.locator(sel)
                        if await loc.count() > 0:
                            btn = loc.first if hasattr(loc, "first") else loc
                            await btn.click(timeout=3000)
                            await asyncio.sleep(1.3)
                            return True
                    except Exception:
                        continue
                get_by_role = getattr(page, "get_by_role", None)
                if callable(get_by_role):
                    try:
                        btn = get_by_role("button", name="发送")
                        if await btn.count() > 0:
                            await btn.first.click(timeout=3000)
                            await asyncio.sleep(1.3)
                            return True
                    except Exception:
                        pass
                await asyncio.sleep(0.3)

            return False

    # ------------------------------------------------------------------
    # Native Video Card Hover-Share Flow
    # ------------------------------------------------------------------

    async def share_video_card(
        self,
        aweme_id: str,
        target_friend_name: str,
        *,
        poll_interval_s: float = 1.0,
        page_wait_s: float = 15.0,
        hover_wait_s: float = 2.5,
        confirm_wait_s: float = 2.5,
    ) -> DmShareCardResult:
        """Share a native clickable Douyin video card via `/video/{id}` hover-share popup."""
        friend = (target_friend_name or "").strip()
        if not is_valid_aweme_id(aweme_id):
            return DmShareCardResult(
                ok=False,
                media_id=str(aweme_id or ""),
                platform="douyin",
                target_friend=friend,
                error="INVALID_AWEME_ID",
                fallback_recommended=False,
            )
        if not friend:
            return DmShareCardResult(
                ok=False,
                media_id=aweme_id,
                platform="douyin",
                target_friend="",
                error="MISSING_TARGET_FRIEND",
                fallback_recommended=True,
            )

        video_url = f"https://www.douyin.com/video/{aweme_id}"
        self_nick = (
            self.self_nickname or self.shared_browser.self_nickname or ""
        ).strip()

        async with self.shared_browser.temp_tab(
            viewport={"width": 1440, "height": 900}
        ) as tab:
            if not await self.shared_browser._check_login_cookies_locked():
                return DmShareCardResult(
                    ok=False,
                    media_id=aweme_id,
                    platform="douyin",
                    target_friend=friend,
                    error="NOT_LOGGED_IN",
                    fallback_recommended=True,
                )

            try:
                await tab.goto(
                    video_url,
                    wait_until="domcontentloaded",
                    timeout=int(self.config.browser_nav_timeout_s * 1000),
                )
            except Exception as exc:
                return DmShareCardResult(
                    ok=False,
                    media_id=aweme_id,
                    platform="douyin",
                    target_friend=friend,
                    error=f"NAV_FAILED:{exc}",
                    fallback_recommended=True,
                )

            share_center: tuple[float, float] | None = None
            non_video_streak = 0
            deadline = time.monotonic() + float(page_wait_s)

            while time.monotonic() < deadline:
                cur_url = str(getattr(tab, "url", "") or "")
                block_kind, block_reason = detect_block_signal(url=cur_url)
                if block_kind == "captcha":
                    self.shared_browser.mark_captcha(block_reason)
                    raise CaptchaError(block_reason)
                captcha_dom = await self.shared_browser._page_has_captcha(tab)
                if captcha_dom:
                    self.shared_browser.mark_captcha(captcha_dom)
                    raise CaptchaError(captcha_dom)

                if "/video/" not in cur_url:
                    non_video_streak += 1
                    if non_video_streak >= 3:
                        return DmShareCardResult(
                            ok=False,
                            media_id=aweme_id,
                            platform="douyin",
                            target_friend=friend,
                            error="VIDEO_UNAVAILABLE",
                            fallback_recommended=True,
                        )
                else:
                    non_video_streak = 0
                    box = await tab.evaluate(
                        """(sels) => {
                            for (const sel of sels) {
                                const el = document.querySelector(sel);
                                if (!el) continue;
                                const r = el.getBoundingClientRect();
                                if (r && r.width > 0 && r.height > 0) {
                                    return {cx: r.left + r.width / 2, cy: r.top + r.height / 2};
                                }
                            }
                            return null;
                        }""",
                        list(SEL_VIDEO_SHARE_ICONS),
                    )
                    if isinstance(box, Mapping) and box.get("cx") and box.get("cy"):
                        share_center = (float(box["cx"]), float(box["cy"]))
                        break

                await asyncio.sleep(max(0.05, float(poll_interval_s)))

            if share_center is None:
                return DmShareCardResult(
                    ok=False,
                    media_id=aweme_id,
                    platform="douyin",
                    target_friend=friend,
                    error="SHARE_ICON_NOT_FOUND",
                    fallback_recommended=True,
                )

            panel_open = False
            cx, cy = share_center
            for _ in range(3):
                await tab.mouse.move(100, 100)
                await asyncio.sleep(min(0.6, max(0.05, hover_wait_s * 0.25)))
                await tab.mouse.move(cx, cy)
                await asyncio.sleep(max(0.05, float(hover_wait_s)))
                panel_open = bool(
                    await tab.evaluate(
                        """() => {
                            const divs = Array.from(document.querySelectorAll('div'));
                            return divs.some((d) => {
                                const st = window.getComputedStyle(d);
                                if (st.position !== 'fixed' && st.position !== 'absolute') return false;
                                const r = d.getBoundingClientRect();
                                if (r.width < 150 || r.width > 700 || r.height < 100) return false;
                                const txt = d.innerText || '';
                                return /分享给朋友|复制链接/.test(txt);
                            });
                        }"""
                    )
                )
                if panel_open:
                    break

            if not panel_open:
                return DmShareCardResult(
                    ok=False,
                    media_id=aweme_id,
                    platform="douyin",
                    target_friend=friend,
                    error="PANEL_NOT_OPEN",
                    fallback_recommended=True,
                )

            cached_nick = self._peer_nick_cache.get(friend, "").strip()
            share_targets = [friend]
            if cached_nick and cached_nick.lower() != friend.lower():
                share_targets.append(cached_nick)

            for _ in range(3):
                active_target = friend
                click_result: dict[str, Any] = {}
                for cand_target in share_targets:
                    active_target = cand_target
                    click_result = await tab.evaluate(
                        """(args) => {
                            const target = args.target.toLowerCase();
                            const selfNick = args.selfNick.toLowerCase();
                            const divs = Array.from(document.querySelectorAll('div'));
                            const panel = divs.find((d) => {
                                const st = window.getComputedStyle(d);
                                if (st.position !== 'fixed' && st.position !== 'absolute') return false;
                                const r = d.getBoundingClientRect();
                                if (r.width < 150 || r.width > 700 || r.height < 100) return false;
                                return /分享给朋友|复制链接/.test(d.innerText || '');
                            });
                            if (!panel) return {status: 'PANEL_LOST'};
                            const nodes = Array.from(panel.querySelectorAll('*'));
                            const leaves = nodes.filter((el) => {
                                if (el.children && el.children.length > 0) return false;
                                const txt = (el.innerText || '').trim();
                                if (txt !== '分享' && txt !== '捎句话') return false;
                                const r = el.getBoundingClientRect();
                                return r.width > 0 && r.height > 0;
                            });
                            for (const leaf of leaves) {
                                let cur = leaf.parentElement;
                                let rowText = '';
                                for (let depth = 0; depth < 4 && cur; depth++) {
                                    const t = (cur.innerText || '').trim().replace(/\\s+/g, ' ');
                                    if (t.length > 2 && t.length < 40) {
                                        rowText = t;
                                        break;
                                    }
                                    cur = cur.parentElement;
                                }
                                const cleaned = rowText
                                    .replace(/\\s*(?:分享|捎句话)\\s*$/, '')
                                    .replace(/\\s+\\d{1,3}\\+?\\s*$/, '')
                                    .trim();
                                if (!cleaned) continue;
                                if (selfNick && cleaned.toLowerCase() === selfNick) continue;
                                if (cleaned.toLowerCase() === target) {
                                    const label = (leaf.innerText || '').trim();
                                    if (label === '捎句话') {
                                        return {status: 'ALREADY_SENT', matched: cleaned};
                                    }
                                    leaf.click();
                                    return {status: 'CLICKED', matched: cleaned};
                                }
                            }
                            return {status: 'FRIEND_NOT_FOUND'};
                        }""",
                        {"target": cand_target, "selfNick": self_nick},
                    )
                    if str((click_result or {}).get("status") or "") != "FRIEND_NOT_FOUND":
                        break
                status = str((click_result or {}).get("status") or "")
                if status == "ALREADY_SENT":
                    return DmShareCardResult(
                        ok=True,
                        media_id=aweme_id,
                        platform="douyin",
                        target_friend=friend,
                        mode="card",
                    )
                if status == "FRIEND_NOT_FOUND":
                    return DmShareCardResult(
                        ok=False,
                        media_id=aweme_id,
                        platform="douyin",
                        target_friend=friend,
                        error="FRIEND_NOT_FOUND",
                        fallback_recommended=True,
                    )
                if status == "PANEL_LOST":
                    return DmShareCardResult(
                        ok=False,
                        media_id=aweme_id,
                        platform="douyin",
                        target_friend=friend,
                        error="PANEL_LOST",
                        fallback_recommended=True,
                    )

                await asyncio.sleep(max(0.05, float(confirm_wait_s)))
                confirmed = bool(
                    await tab.evaluate(
                        """(args) => {
                            const target = args.target.toLowerCase();
                            const selfNick = args.selfNick.toLowerCase();
                            const divs = Array.from(document.querySelectorAll('div'));
                            const panel = divs.find((d) => {
                                const st = window.getComputedStyle(d);
                                if (st.position !== 'fixed' && st.position !== 'absolute') return false;
                                const r = d.getBoundingClientRect();
                                if (r.width < 150 || r.width > 700 || r.height < 100) return false;
                                return /分享给朋友|复制链接/.test(d.innerText || '');
                            });
                            if (!panel) return false;
                            const leaves = Array.from(panel.querySelectorAll('*')).filter(
                                (el) => (!el.children || el.children.length === 0) && (el.innerText || '').trim() === '捎句话'
                            );
                            for (const leaf of leaves) {
                                let cur = leaf.parentElement;
                                for (let depth = 0; depth < 4 && cur; depth++) {
                                    const t = (cur.innerText || '').trim().replace(/\\s+/g, ' ');
                                    const cleaned = t
                                        .replace(/\\s*(?:分享|捎句话)\\s*$/, '')
                                        .replace(/\\s+\\d{1,3}\\+?\\s*$/, '')
                                        .trim();
                                    if (selfNick && cleaned.toLowerCase() === selfNick) break;
                                    if (cleaned.toLowerCase() === target) return true;
                                    cur = cur.parentElement;
                                }
                            }
                            return false;
                        }""",
                        {"target": active_target, "selfNick": self_nick},
                    )
                )
                if confirmed:
                    return DmShareCardResult(
                        ok=True,
                        media_id=aweme_id,
                        platform="douyin",
                        target_friend=friend,
                        mode="card",
                    )

            return DmShareCardResult(
                ok=False,
                media_id=aweme_id,
                platform="douyin",
                target_friend=friend,
                error="SHARE_CONFIRM_TIMEOUT",
                fallback_recommended=True,
            )
