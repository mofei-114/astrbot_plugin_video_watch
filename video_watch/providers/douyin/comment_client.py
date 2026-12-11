"""Douyin Web comment-notice (`@我的` / 评论回复) reader & reply publisher (Issue #22).

Design guarantees:
- Reuses the plugin's single `SharedBrowserManager` (zero extra browser processes); every
  network call runs inside a same-origin `www.douyin.com` page so cookies and the page's own
  request signing are reused instead of being forged.
- Verification / slider / risk-control signals are NEVER bypassed: the browser is marked via
  `shared_browser.mark_captcha(...)` and `CaptchaError` is raised so the caller can open a
  long cool-down circuit.
- Publishing is strictly single-attempt: timeouts / unknown outcomes are reported back as
  `timeout` / `unknown` and are never retried automatically (prevents duplicate comments).
- Raw cookies, tokens and full user identifiers are never logged.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlencode

from astrbot.api import logger

from ..base import CaptchaError, LoginWallError

DouyinCommentFeedKind = Literal["at", "reply"]

DOUYIN_WEB_HOME_URL = "https://www.douyin.com/"
DOUYIN_NOTICE_API_PATH = "/aweme/v1/web/notice/"
DOUYIN_COMMENT_PUBLISH_API_PATH = "/aweme/v1/web/comment/publish"
_WEB_COMMON_QUERY: dict[str, str] = {
    "device_platform": "webapp",
    "aid": "6383",
    "channel": "channel_pc_web",
}

# Response cues indicating verification / risk control (never bypassed!)
_RISK_TEXT_CUES: tuple[str, ...] = (
    "verify_check",
    "verifycenter",
    "captcha",
    "secsdk",
    "验证码",
    "滑块",
    "安全验证",
    "人机验证",
    "请完成验证",
    "完成验证",
    "风险",
    "环境异常",
    "操作异常",
)
_LOGIN_TEXT_CUES: tuple[str, ...] = ("未登录", "请先登录", "登录失效", "not login")
_DUPLICATE_TEXT_CUES: tuple[str, ...] = ("重复", "已经评论过", "duplicate")
_RATE_TEXT_CUES: tuple[str, ...] = ("频繁", "太快", "稍后再试", "too frequent")
_PERMANENT_TEXT_CUES: tuple[str, ...] = ("已删除", "不存在", "关闭评论", "无法评论", "权限", "仅作者")

_AT_NOTICE_KEYS: tuple[str, ...] = ("at", "at_info", "at_notice", "comment_at")
_REPLY_NOTICE_KEYS: tuple[str, ...] = ("comment", "comment_info", "reply", "reply_notice", "comment_reply")


def _s(value: Any) -> str:
    if value is None or isinstance(value, bool):
        return ""
    return str(value).strip()


def _id_str(value: Any) -> str:
    """Normalize opaque numeric IDs (keeps `"0"` as empty, never loses 64-bit precision)."""
    text = _s(value)
    if not text or text == "0":
        return ""
    return text


def _as_int(value: Any) -> int:
    if value is None or isinstance(value, bool):
        return 0
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return 0


def _first_mapping(*candidates: Any) -> Mapping[str, Any]:
    for cand in candidates:
        if isinstance(cand, Mapping) and cand:
            return cand
        if isinstance(cand, (list, tuple)):
            for sub in cand:
                if isinstance(sub, Mapping) and sub:
                    return sub
    return {}


def _text_of(node: Any) -> str:
    if isinstance(node, Mapping):
        for key in ("text", "content", "comment_text", "message"):
            val = _s(node.get(key))
            if val:
                return val
        return ""
    return _s(node)


@dataclass(slots=True)
class DouyinCommentInboxItem:
    """Normalized Douyin comment-section `@` mention or reply notification."""

    cid: str
    aweme_id: str
    feed_kind: DouyinCommentFeedKind = "at"
    platform: str = "douyin"
    notice_id: str = ""
    root_cid: str = ""
    reply_to_cid: str = ""
    sender_uid: str = ""
    sender_sec_uid: str = ""
    sender_unique_id: str = ""
    sender_short_id: str = ""
    sender_name: str = ""
    content: str = ""
    parent_content: str = ""
    aweme_title: str = ""
    aweme_author_uid: str = ""
    event_time: int = 0

    @property
    def item_key(self) -> str:
        return f"douyin:{self.cid}"

    @property
    def media_key(self) -> str:
        return f"douyin:{self.aweme_id}" if self.aweme_id else ""

    @property
    def title(self) -> str:
        return self.aweme_title

    @property
    def sender_mid(self) -> str:
        return self.sender_uid

    @property
    def video_url(self) -> str:
        return f"https://www.douyin.com/video/{self.aweme_id}" if self.aweme_id else ""

    @property
    def is_sub_comment(self) -> bool:
        return bool(self.root_cid and self.root_cid != self.cid)

    def to_dict(self) -> dict[str, Any]:
        return {
            "platform": self.platform,
            "notice_id": self.notice_id,
            "cid": self.cid,
            "aweme_id": self.aweme_id,
            "root_cid": self.root_cid,
            "reply_to_cid": self.reply_to_cid,
            "feed_kind": self.feed_kind,
            "sender_name": self.sender_name,
            "content": self.content,
            "parent_content": self.parent_content,
            "aweme_title": self.aweme_title,
            "event_time": self.event_time,
        }


def _iter_notice_entries(payload: Any) -> Iterable[Mapping[str, Any]]:
    if not isinstance(payload, Mapping):
        return ()
    containers: list[Any] = [payload]
    data = payload.get("data")
    if isinstance(data, Mapping):
        containers.append(data)
    for container in containers:
        for key in ("notice_list_v2", "notice_list", "notices", "list"):
            raw = container.get(key)
            if isinstance(raw, list) and raw:
                return [e for e in raw if isinstance(e, Mapping)]
    return ()


def _detect_feed_kind(entry: Mapping[str, Any]) -> tuple[DouyinCommentFeedKind | None, Mapping[str, Any]]:
    """Return `(feed_kind, kind_node)` for a notice entry (None when not a comment notice)."""
    explicit = _s(entry.get("feed_kind") or entry.get("notice_kind")).lower()
    for key in _AT_NOTICE_KEYS:
        node = entry.get(key)
        if isinstance(node, Mapping) and node:
            return "at", node
    for key in _REPLY_NOTICE_KEYS:
        node = entry.get(key)
        if isinstance(node, Mapping) and node:
            if explicit == "at" or bool(node.get("is_at") or node.get("at_me")):
                return "at", node
            return "reply", node
    general = entry.get("general_notice")
    if isinstance(general, Mapping) and general:
        kind_hint = _s(general.get("notice_kind") or general.get("kind") or explicit).lower()
        if kind_hint in ("at", "mention"):
            return "at", general
        if kind_hint in ("reply", "comment"):
            return "reply", general
    if explicit in ("at", "mention"):
        return "at", entry
    if explicit in ("reply", "comment"):
        return "reply", entry
    return None, {}


def parse_notice_list_payload(
    payload: Any,
    *,
    handle_at: bool = True,
    handle_reply: bool = True,
    self_uid: str = "",
    limit: int = 50,
) -> list[DouyinCommentInboxItem]:
    """Parse a Douyin `/aweme/v1/web/notice/` JSON payload into actionable comment items.

    Pure function (zero I/O). Tolerates `notice_list_v2` / `notice_list` shapes with
    `at` / `comment` / `general_notice` nodes, nested `comment` / `aweme` / `from_user`
    objects, filters self-authored comments, and deduplicates by `cid`.
    """
    me = _s(self_uid)
    items: list[DouyinCommentInboxItem] = []
    seen: set[str] = set()
    cap = max(1, int(limit))

    for entry in _iter_notice_entries(payload):
        kind, node = _detect_feed_kind(entry)
        if kind is None:
            continue
        if kind == "at" and not handle_at:
            continue
        if kind == "reply" and not handle_reply:
            continue

        comment = _first_mapping(
            node.get("comment"),
            node.get("comment_info"),
            entry.get("comment_info"),
            node if node.get("cid") else None,
        )
        cid = _id_str(comment.get("cid") or comment.get("comment_id") or node.get("cid"))
        if not cid:
            continue

        aweme = _first_mapping(
            node.get("aweme"),
            node.get("aweme_info"),
            entry.get("aweme"),
            entry.get("aweme_info"),
        )
        aweme_id = _id_str(
            comment.get("aweme_id")
            or node.get("aweme_id")
            or aweme.get("aweme_id")
            or entry.get("aweme_id")
        )
        if not aweme_id:
            continue

        user = _first_mapping(
            entry.get("from_user"),
            node.get("from_user"),
            node.get("user"),
            node.get("user_info"),
            comment.get("user"),
            entry.get("user_info"),
        )
        sender_uid = _id_str(user.get("uid") or user.get("user_id") or comment.get("user_id"))
        if me and sender_uid and sender_uid == me:
            continue

        root_raw = _id_str(comment.get("reply_id") or comment.get("root_cid") or node.get("reply_id"))
        root_cid = root_raw if root_raw and root_raw != cid else ""
        reply_to_raw = _id_str(
            comment.get("reply_to_reply_id")
            or comment.get("reply_to_cid")
            or node.get("reply_to_reply_id")
        )
        reply_to_cid = reply_to_raw if reply_to_raw and reply_to_raw != cid else ""

        parent_node = _first_mapping(
            node.get("reply_to_comment"),
            node.get("parent_comment"),
            comment.get("reply_comment"),
            node.get("reply_comment") if node.get("comment") else None,
        )
        parent_content = _text_of(parent_node)[:300]

        content = _text_of(comment) or _text_of(node)
        author = aweme.get("author") if isinstance(aweme.get("author"), Mapping) else {}
        event_time = _as_int(
            comment.get("create_time")
            or node.get("create_time")
            or entry.get("create_time")
            or entry.get("time")
        )
        if cid in seen:
            continue
        seen.add(cid)
        items.append(
            DouyinCommentInboxItem(
                cid=cid,
                aweme_id=aweme_id,
                feed_kind=kind,
                notice_id=_id_str(entry.get("nid") or entry.get("notice_id") or entry.get("id")),
                root_cid=root_cid,
                reply_to_cid=reply_to_cid,
                sender_uid=sender_uid,
                sender_sec_uid=_s(user.get("sec_uid")),
                sender_unique_id=_s(user.get("unique_id")),
                sender_short_id=_id_str(user.get("short_id")),
                sender_name=_s(user.get("nickname") or user.get("name"))[:80],
                content=content[:500],
                parent_content=parent_content,
                aweme_title=_s(aweme.get("desc") or aweme.get("title") or aweme.get("preview_title"))[:200],
                aweme_author_uid=_id_str(author.get("uid") or aweme.get("author_user_id")),
                event_time=event_time,
            )
        )
        if len(items) >= cap:
            break

    items.sort(key=lambda it: it.event_time, reverse=True)
    return items


def build_reply_publish_params(item: DouyinCommentInboxItem, reply_text: str) -> dict[str, str]:
    """Build Douyin `/comment/publish` form params enforcing the anti-misthread rule.

    - Reply to a top-level comment: `reply_id = item.cid`, `reply_to_reply_id = "0"`.
    - Reply to a sub-comment: `reply_id = item.root_cid`, `reply_to_reply_id = item.cid`.
    """
    text = " ".join(str(reply_text or "").split()).strip()
    if not text:
        raise ValueError("reply_text must not be empty")
    if not item.aweme_id or not item.cid:
        raise ValueError("douyin comment item must carry aweme_id and cid")
    if item.is_sub_comment:
        reply_id = item.root_cid
        reply_to_reply_id = item.cid
    else:
        reply_id = item.cid
        reply_to_reply_id = "0"
    return {
        "aweme_id": item.aweme_id,
        "text": text,
        "reply_id": reply_id,
        "reply_to_reply_id": reply_to_reply_id,
        "text_extra": "[]",
    }


def detect_payload_risk(payload: Any, raw_text: str = "") -> str:
    """Return a non-empty reason when a JSON payload/text carries verification or risk signals."""
    blob = raw_text or ""
    if isinstance(payload, Mapping):
        for key in ("verify_check", "verify_ticket", "captcha", "decision_conf"):
            if payload.get(key):
                return f"risk_field:{key}"
        nested = payload.get("extra") if isinstance(payload.get("extra"), Mapping) else {}
        if nested.get("verify_check") or nested.get("captcha"):
            return "risk_field:extra"
        blob = f"{blob} {_s(payload.get('status_msg'))} {_s(payload.get('message'))}"
    low = blob.lower()
    for cue in _RISK_TEXT_CUES:
        if cue.lower() in low:
            return f"risk_text:{cue}"
    return ""


def _contains_any(text: str, cues: tuple[str, ...]) -> bool:
    low = str(text or "").lower()
    return any(cue.lower() in low for cue in cues)


_NOTICE_FETCH_JS = """async (args) => {
    try {
        const r = await fetch(args.url, { credentials: 'include', headers: { 'Accept': 'application/json, text/plain, */*' } });
        const txt = await r.text();
        return { http_status: r.status, text: String(txt || '').slice(0, 400000) };
    } catch (e) {
        return { http_status: -1, text: '', error: String(e && e.message || e) };
    }
}"""

_PUBLISH_JS = """async (args) => {
    try {
        const body = new URLSearchParams(args.form).toString();
        const r = await fetch(args.url, {
            method: 'POST',
            credentials: 'include',
            headers: {
                'Content-Type': 'application/x-www-form-urlencoded;charset=UTF-8',
                'Accept': 'application/json, text/plain, */*',
            },
            body,
        });
        const txt = await r.text();
        return { http_status: r.status, text: String(txt || '').slice(0, 200000) };
    } catch (e) {
        return { http_status: -1, text: '', error: String(e && e.message || e) };
    }
}"""


class DouyinCommentClient:
    """Douyin Web comment-notice reader & reply publisher over the shared Patchright browser."""

    def __init__(
        self,
        shared_browser: Any,
        config: Any | None = None,
        *,
        store: Any | None = None,
        nav_timeout_ms: int = 15_000,
        passive_wait_s: float = 2.5,
        fetch_timeout_s: float = 12.0,
        publish_timeout_s: float = 15.0,
    ) -> None:
        self.shared_browser = shared_browser
        self.config = config
        self.store = store
        self.nav_timeout_ms = max(3_000, int(nav_timeout_ms))
        self.passive_wait_s = max(0.0, float(passive_wait_s))
        self.fetch_timeout_s = max(0.05, float(fetch_timeout_s))
        self.publish_timeout_s = max(0.05, float(publish_timeout_s))
        self._last_fetch_at: float = 0.0
        self._last_fetch_count: int = 0
        self._last_post_at: float = 0.0
        self._last_error: str = ""

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def status(self) -> dict[str, Any]:
        sb = self.shared_browser
        return {
            "platform": "douyin",
            "logged_in": bool(getattr(sb, "is_logged_in", False)),
            "captcha_tripped": bool(getattr(sb, "captcha_tripped", False)),
            "last_fetch_at": self._last_fetch_at,
            "last_fetch_count": self._last_fetch_count,
            "last_post_at": self._last_post_at,
            "last_error": self._last_error,
        }

    async def close(self) -> None:
        """No-op lifecycle hook; the shared browser singleton is closed separately."""
        return None

    @property
    def self_uid(self) -> str:
        return _s(getattr(self.shared_browser, "self_uid", ""))

    def _raise_captcha(self, reason: str) -> None:
        mark = getattr(self.shared_browser, "mark_captcha", None)
        if callable(mark):
            try:
                mark(reason)
            except Exception:
                pass
        self._last_error = f"captcha:{reason[:120]}"
        raise CaptchaError(reason)

    async def _guard_page(self, page: Any) -> None:
        if bool(getattr(self.shared_browser, "captcha_tripped", False)):
            raise CaptchaError(
                str(getattr(self.shared_browser, "captcha_reason", "") or "douyin captcha cooldown")
            )
        check_fn = getattr(self.shared_browser, "_page_has_captcha", None)
        if callable(check_fn):
            hit = await check_fn(page)
            if hit:
                self._raise_captcha(str(hit))

    async def _ensure_logged_in(self) -> None:
        check = getattr(self.shared_browser, "_check_login_cookies_locked", None)
        if callable(check) and not await check():
            self._last_error = "not_logged_in"
            raise LoginWallError("Douyin comment client requires a logged-in Douyin session.")

    @staticmethod
    def _api_url(path: str, extra: Mapping[str, Any] | None = None) -> str:
        params = dict(_WEB_COMMON_QUERY)
        for key, val in (extra or {}).items():
            params[str(key)] = str(val)
        return f"{path}?{urlencode(params)}"

    # ------------------------------------------------------------------
    # Notice Feed
    # ------------------------------------------------------------------

    async def fetch_notice_feed(
        self,
        *,
        handle_at: bool = True,
        handle_reply: bool = True,
        limit: int = 20,
    ) -> list[DouyinCommentInboxItem]:
        """Fetch `@我的` / comment-reply notices (passive XHR capture first, same-origin fetch fallback)."""
        if not handle_at and not handle_reply:
            return []
        cap = max(1, min(50, int(limit)))
        if bool(getattr(self.shared_browser, "captcha_tripped", False)):
            raise CaptchaError(
                str(getattr(self.shared_browser, "captcha_reason", "") or "douyin captcha cooldown")
            )

        captured: list[Any] = []
        pending: set[asyncio.Task[Any]] = set()

        async def _consume(resp: Any) -> None:
            try:
                status_attr = getattr(resp, "status", 200)
                status = status_attr() if callable(status_attr) else status_attr
                if isinstance(status, int) and status >= 400:
                    return
                json_fn = getattr(resp, "json", None)
                data: Any = None
                if callable(json_fn):
                    res = json_fn()
                    data = await res if inspect.isawaitable(res) else res
                else:
                    text_fn = getattr(resp, "text", None)
                    if callable(text_fn):
                        res = text_fn()
                        raw_txt = await res if inspect.isawaitable(res) else res
                        if isinstance(raw_txt, str) and raw_txt.strip():
                            data = json.loads(raw_txt)
                if isinstance(data, Mapping):
                    captured.append(data)
            except Exception as exc:
                logger.debug("Douyin notice passive capture parse skipped: %s", type(exc).__name__)

        def _on_response(resp: Any) -> None:
            try:
                url = str(getattr(resp, "url", "") or "")
            except Exception:
                return
            if DOUYIN_NOTICE_API_PATH not in url:
                return
            try:
                task = asyncio.create_task(_consume(resp))
            except RuntimeError:
                return
            pending.add(task)
            task.add_done_callback(pending.discard)

        async with self.shared_browser.temp_tab() as page:
            await self._ensure_logged_in()
            on_fn = getattr(page, "on", None)
            rem_fn = getattr(page, "remove_listener", None) or getattr(page, "off", None)
            attached = False
            if callable(on_fn):
                try:
                    on_fn("response", _on_response)
                    attached = True
                except Exception:
                    attached = False
            try:
                try:
                    await page.goto(
                        DOUYIN_WEB_HOME_URL,
                        wait_until="domcontentloaded",
                        timeout=self.nav_timeout_ms,
                    )
                except Exception as exc:
                    logger.debug("Douyin notice page navigation soft-failed: %s", type(exc).__name__)
                await self._guard_page(page)

                if self.passive_wait_s > 0 and not captured:
                    deadline = time.monotonic() + self.passive_wait_s
                    while time.monotonic() < deadline and not captured:
                        await asyncio.sleep(0.1)
                        if pending:
                            await asyncio.wait(set(pending), timeout=0.2)

                payloads: list[Any] = list(captured)
                if not payloads:
                    url = self._api_url(
                        DOUYIN_NOTICE_API_PATH,
                        {"count": cap, "min_time": 0, "max_time": 0, "is_new_notice": 1},
                    )
                    raw = await asyncio.wait_for(
                        page.evaluate(_NOTICE_FETCH_JS, {"url": url}),
                        timeout=self.fetch_timeout_s,
                    )
                    text = _s((raw or {}).get("text")) if isinstance(raw, Mapping) else ""
                    http_status = _as_int((raw or {}).get("http_status")) if isinstance(raw, Mapping) else 0
                    payload: Any = None
                    if text:
                        try:
                            payload = json.loads(text)
                        except ValueError:
                            payload = None
                    risk = detect_payload_risk(payload, "" if payload is not None else text)
                    if risk or http_status in (403, 429):
                        self._raise_captcha(risk or f"http_{http_status}")
                    if isinstance(payload, Mapping):
                        sc = _as_int(payload.get("status_code"))
                        msg = _s(payload.get("status_msg"))
                        if sc == 8 or _contains_any(msg, _LOGIN_TEXT_CUES):
                            self._last_error = "not_logged_in"
                            raise LoginWallError("Douyin notice API reports not logged in.")
                        payloads.append(payload)
                else:
                    for p in payloads:
                        risk = detect_payload_risk(p)
                        if risk:
                            self._raise_captcha(risk)
            finally:
                if attached and callable(rem_fn):
                    try:
                        rem_fn("response", _on_response)
                    except Exception:
                        pass
                for task in list(pending):
                    if not task.done():
                        task.cancel()

        merged: list[DouyinCommentInboxItem] = []
        seen: set[str] = set()
        me = self.self_uid
        for payload in payloads:
            for it in parse_notice_list_payload(
                payload,
                handle_at=handle_at,
                handle_reply=handle_reply,
                self_uid=me,
                limit=cap,
            ):
                if it.cid in seen:
                    continue
                seen.add(it.cid)
                merged.append(it)
        merged.sort(key=lambda it: it.event_time, reverse=True)
        merged = merged[:cap]
        self._last_fetch_at = time.time()
        self._last_fetch_count = len(merged)
        self._last_error = ""
        return merged

    # ------------------------------------------------------------------
    # Reply Publish (single-attempt, zero auto-retry)
    # ------------------------------------------------------------------

    async def post_comment_reply(
        self,
        item: DouyinCommentInboxItem,
        reply_text: str,
    ) -> dict[str, Any]:
        """Publish a reply under the original comment thread (never retried automatically)."""
        result: dict[str, Any] = {
            "ok": False,
            "status": "failed",
            "error": "",
            "cid": "",
            "abort_round": False,
        }
        try:
            form = build_reply_publish_params(item, reply_text)
        except ValueError as exc:
            result.update(status="skipped_permanent", error=str(exc))
            return result

        if bool(getattr(self.shared_browser, "captcha_tripped", False)):
            raise CaptchaError(
                str(getattr(self.shared_browser, "captcha_reason", "") or "douyin captcha cooldown")
            )

        async with self.shared_browser.temp_tab() as page:
            await self._ensure_logged_in()
            try:
                await page.goto(
                    item.video_url,
                    wait_until="domcontentloaded",
                    timeout=self.nav_timeout_ms,
                )
            except Exception as exc:
                logger.debug("Douyin reply page navigation soft-failed: %s", type(exc).__name__)
            await self._guard_page(page)

            url = self._api_url(DOUYIN_COMMENT_PUBLISH_API_PATH)
            try:
                raw = await asyncio.wait_for(
                    page.evaluate(_PUBLISH_JS, {"url": url, "form": form}),
                    timeout=self.publish_timeout_s,
                )
            except asyncio.TimeoutError:
                self._last_error = "publish_timeout"
                result.update(status="timeout", error="publish_timeout_no_retry")
                return result

        self._last_post_at = time.time()
        text = _s((raw or {}).get("text")) if isinstance(raw, Mapping) else ""
        http_status = _as_int((raw or {}).get("http_status")) if isinstance(raw, Mapping) else 0
        payload: Any = None
        if text:
            try:
                payload = json.loads(text)
            except ValueError:
                payload = None

        risk = detect_payload_risk(payload, "" if payload is not None else text)
        if risk or http_status in (403, 429):
            self._raise_captcha(risk or f"http_{http_status}")

        if not isinstance(payload, Mapping):
            # Request completed but outcome unknown -> caller records it and NEVER retries.
            self._last_error = f"unknown_response:{http_status}"
            result.update(status="unknown", error=f"non_json_response_http_{http_status}")
            return result

        sc = _as_int(payload.get("status_code"))
        msg = _s(payload.get("status_msg"))
        if sc == 0:
            comment = payload.get("comment") if isinstance(payload.get("comment"), Mapping) else {}
            result.update(ok=True, status="posted", cid=_id_str(comment.get("cid")))
            self._last_error = ""
            return result
        if sc == 8 or _contains_any(msg, _LOGIN_TEXT_CUES):
            result.update(status="auth_expired", error=msg or f"status_code={sc}", abort_round=True)
        elif _contains_any(msg, _DUPLICATE_TEXT_CUES):
            result.update(status="duplicate", error=msg or f"status_code={sc}")
        elif _contains_any(msg, _RATE_TEXT_CUES):
            result.update(status="rate_limited", error=msg or f"status_code={sc}", abort_round=True)
        elif _contains_any(msg, _PERMANENT_TEXT_CUES):
            result.update(status="skipped_permanent", error=msg or f"status_code={sc}")
        else:
            result.update(status="failed", error=msg or f"status_code={sc}")
        self._last_error = str(result["status"])
        return result


__all__ = [
    "DOUYIN_COMMENT_PUBLISH_API_PATH",
    "DOUYIN_NOTICE_API_PATH",
    "DouyinCommentClient",
    "DouyinCommentFeedKind",
    "DouyinCommentInboxItem",
    "build_reply_publish_params",
    "detect_payload_risk",
    "parse_notice_list_payload",
]
