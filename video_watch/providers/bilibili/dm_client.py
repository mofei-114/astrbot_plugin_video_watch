"""Pure-HTTP Bilibili Web DM client (`api.vc.bilibili.com`, zero browser required).

RETIRED / DEPRECATED (v1.5.x):
- Bilibili DM proactive sharing and platform adapter integration have been retired.
- This module is intentionally retained during the v1.5.x patch cycle to preserve
  compatibility with existing risk-hub hooks and low-level unit tests; full removal
  is deferred to a future major release.

Supports:
- Recent DM friend list + batch nickname/avatar resolution (for Visual Setup Wizard)
- Incremental inbound polling (`fetch_session_msgs`) decoding text, images, stickers,
  native video cards (`msg_type=7`), and share/opus cards (`msg_type=10..16`)
- WBI-signed text send (`send_msg`, <=500 chars/bubble, 1.2-2.5s pacing, ZERO timeout retry!)
- Image send (`upload_bfs` with Pillow WEBP->PNG auto-conversion + `msg_type=2`)
- Native clickable video card share (`msg_type=7`) with clean fallback signaling
"""

from __future__ import annotations

import asyncio
import io
import json
import math
import random
import time
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import httpx
from astrbot.api import logger
from PIL import Image

from ...models import (
    DmMessage,
    DmShareCardResult,
    FriendContact,
    VideoMedia,
    WatchConfig,
)
from ...network import build_httpx_client
from ...url_parser import extract_video_refs_from_text, is_valid_bvid
from ..base import (
    AuthExpiredError,
    BilibiliTransportError,
    InvalidMediaRefError,
    RateLimitError,
)
from .auth import BILI_DESKTOP_UA, BilibiliAuthManager
from .http_client import BilibiliHttpClient, normalize_bili_url
from .wbi import WbiSigner

BILI_DM_GET_SESSIONS_URL = (
    "https://api.vc.bilibili.com/session_svr/v1/session_svr/get_sessions"
)
BILI_DM_FETCH_MSGS_URL = (
    "https://api.vc.bilibili.com/svr_sync/v1/svr_sync/fetch_session_msgs"
)
BILI_DM_SEND_MSG_URL = "https://api.vc.bilibili.com/web_im/v1/web_im/send_msg"
BILI_USER_CARDS_URL = "https://api.vc.bilibili.com/account/v1/user/cards"
BILI_WEB_CARD_URL = "https://api.bilibili.com/x/web-interface/card"
BILI_UPLOAD_BFS_URL = "https://api.bilibili.com/x/dynamic/feed/draw/upload_bfs"

BILI_DM_HEADERS: dict[str, str] = {
    "User-Agent": BILI_DESKTOP_UA,
    "Origin": "https://message.bilibili.com",
    "Referer": "https://message.bilibili.com/",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

_SHARE_CARD_MSG_TYPES: frozenset[int] = frozenset((10, 11, 12, 13, 14, 16))


def _check_bili_dm_code(
    code: int,
    message: str,
    *,
    wbi_signer: WbiSigner | None = None,
) -> None:
    if code == 0:
        return
    if code in (-101, -111):
        raise AuthExpiredError(f"Bilibili DM auth expired (code={code}): {message}")
    if code == -352:
        if wbi_signer is not None:
            wbi_signer.invalidate()
        raise RateLimitError(f"Bilibili DM WBI/risk control (code=-352): {message}")
    if code in (-412, -509, 21046, 21047):
        raise RateLimitError(f"Bilibili DM rate limited (code={code}): {message}")
    if code == 21026:
        raise BilibiliTransportError("cannot_dm_self")
    raise BilibiliTransportError(f"Bilibili DM API error (code={code}): {message}")


def chunk_bili_dm_text(text: str, *, max_chars: int = 500) -> list[str]:
    """Split outgoing Bilibili DM text cleanly into <= 500-char bubbles."""
    cleaned = (text or "").strip()
    if not cleaned:
        return []
    limit = max(50, int(max_chars))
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


def convert_image_for_bili_dm(
    image_bytes_or_path: bytes | str | Path,
) -> tuple[bytes, str, str, int, int, str]:
    """Prepare image for Bilibili `upload_bfs`, converting WEBP/exotic formats to PNG.

    Returns:
        `(image_bytes, filename, mime_type, width, height, image_type)`
    """
    if isinstance(image_bytes_or_path, (bytes, bytearray)):
        raw = bytes(image_bytes_or_path)
        src_ext = ""
    else:
        path = Path(image_bytes_or_path)
        if not path.is_file():
            raise FileNotFoundError(f"Bilibili DM image file not found: {path}")
        raw = path.read_bytes()
        src_ext = path.suffix.lower()

    with Image.open(io.BytesIO(raw)) as im:
        width, height = im.size
        fmt = (im.format or "").upper()
        is_webp = src_ext == ".webp" or fmt == "WEBP"
        if not is_webp and fmt == "PNG":
            return raw, "image.png", "image/png", width, height, "png"
        if not is_webp and fmt in ("JPEG", "JPG"):
            return raw, "image.jpg", "image/jpeg", width, height, "jpeg"
        if not is_webp and fmt == "GIF":
            return raw, "image.gif", "image/gif", width, height, "gif"

        buf = io.BytesIO()
        im.convert("RGBA").save(buf, format="PNG")
        return buf.getvalue(), "image.png", "image/png", width, height, "png"


def _parse_dm_content_json(raw_content: Any) -> dict[str, Any]:
    if isinstance(raw_content, Mapping):
        return dict(raw_content)
    text = str(raw_content or "").strip()
    if not text:
        return {}
    try:
        parsed = json.loads(text)
        if isinstance(parsed, Mapping):
            return dict(parsed)
    except json.JSONDecodeError:
        return {"content": text}
    return {"content": text}


def _summarize_last_msg(last_msg: Any) -> str:
    if not isinstance(last_msg, Mapping):
        return ""
    msg_type = int(last_msg.get("msg_type") or 0)
    cj = _parse_dm_content_json(last_msg.get("content"))
    if msg_type == 1:
        return str(cj.get("content") or "").strip()[:60]
    if msg_type == 2:
        return "[图片]"
    if msg_type == 6:
        return "[表情]"
    if msg_type == 7:
        title = str(cj.get("title") or "").strip()
        return f"[视频] {title[:40]}" if title else "[视频卡片]"
    if msg_type == 5:
        return "[撤回了一条消息]"
    title = str(cj.get("title") or cj.get("text") or cj.get("content") or "").strip()
    return title[:60] if title else ""


def parse_bili_dm_message(
    raw: Mapping[str, Any],
    *,
    talker_uid: int | str,
    self_mid: int = 0,
    sender_nickname: str = "",
    include_self: bool = False,
) -> DmMessage | None:
    """Decode one `fetch_session_msgs` item into a normalized `DmMessage`."""
    msg_status = int(raw.get("msg_status") or 0)
    if msg_status != 0:
        return None
    msg_type = int(raw.get("msg_type") or 0)
    if msg_type == 5:
        return None

    sender_uid_int = int(raw.get("sender_uid") or 0)
    if not include_self and self_mid > 0 and sender_uid_int == self_mid:
        return None

    seqno = int(raw.get("msg_seqno") or 0)
    msg_key = int(raw.get("msg_key") or seqno or 0)
    if msg_key <= 0 and seqno <= 0:
        return None

    ts_sec = int(raw.get("timestamp") or 0)
    created_at_ms = ts_sec * 1000 if 0 < ts_sec < 10**11 else ts_sec
    cj = _parse_dm_content_json(raw.get("content"))

    msg = DmMessage(
        platform="bilibili",
        server_id=msg_key,
        seqno=seqno,
        conv_id=str(talker_uid),
        sender_uid=str(sender_uid_int),
        sender_nickname=sender_nickname,
        created_at_ms=created_at_ms,
        type_code=msg_type,
        raw_content_json=cj,
    )

    if msg_type == 1:
        msg.text = str(cj.get("content") or "").strip()
        return msg

    if msg_type == 2:
        img_url = normalize_bili_url(str(cj.get("url") or ""))
        if img_url:
            msg.image_urls.append(img_url)
        msg.text = "[图片]"
        return msg

    if msg_type == 6:
        label = str(cj.get("text") or "").strip()
        img_url = normalize_bili_url(str(cj.get("url") or ""))
        if img_url:
            msg.image_urls.append(img_url)
        msg.text = f"[表情:{label}]" if label else "[表情]"
        return msg

    if msg_type == 7:
        bvid = str(cj.get("bvid") or "").strip()
        aid = int(cj.get("id") or 0)
        title = str(cj.get("title") or "").strip()
        author = str(cj.get("author") or "").strip()
        media_id = bvid if is_valid_bvid(bvid) else (f"av{aid}" if aid > 0 else "")
        if media_id:
            msg.shared_media_id = media_id
            msg.shared_platform = "bilibili"
            msg.shared_media_hint = "video"
        msg.shared_title = title
        msg.shared_author = author
        extra = f"《{title}》" if title else ""
        url_part = msg.shared_canonical_url
        msg.text = f"[分享了B站视频{extra}] {url_part}".strip()
        return msg

    if msg_type in _SHARE_CARD_MSG_TYPES:
        title = str(cj.get("title") or cj.get("text") or "").strip()
        bvid = str(cj.get("bvid") or "").strip()
        raw_url = str(cj.get("url") or cj.get("jump_url") or cj.get("uri") or "").strip()
        if is_valid_bvid(bvid):
            msg.shared_media_id = bvid
            msg.shared_platform = "bilibili"
            msg.shared_media_hint = "video"
        elif raw_url:
            refs = extract_video_refs_from_text(raw_url)
            if refs:
                msg.shared_platform = refs[0].platform
                msg.shared_media_id = refs[0].media_id or (
                    f"av{refs[0].aid}" if refs[0].aid > 0 else ""
                )
                msg.shared_media_hint = refs[0].media_hint
        msg.shared_title = title
        msg.shared_author = str(cj.get("author") or cj.get("uname") or "").strip()
        extra = f"《{title}》" if title else ""
        link = msg.shared_canonical_url or raw_url
        msg.text = f"[分享卡片{extra}] {link}".strip()
        return msg

    # Generic fallback for other DM types
    msg.text = str(cj.get("content") or cj.get("text") or cj.get("title") or "").strip()
    return msg


class BilibiliDmClient:
    """Pure-HTTP Bilibili Web DM client backed by `BilibiliAuthManager` and `WbiSigner`."""

    def __init__(
        self,
        auth: BilibiliAuthManager,
        config: WatchConfig | None = None,
        *,
        http_client: BilibiliHttpClient | None = None,
        wbi_signer: WbiSigner | None = None,
        raw_http_client: httpx.AsyncClient | None = None,
        risk_hub: Any | None = None,
        store: Any | None = None,
    ) -> None:
        self.auth = auth
        self.config = config or WatchConfig()
        self.http_client = http_client
        self.wbi_signer = (
            wbi_signer
            or (http_client.wbi_signer if http_client is not None else WbiSigner())
        )
        self._client = raw_http_client
        self._owns_client = raw_http_client is None
        self.risk_hub = risk_hub
        self.store = store
        self._last_bubble_sent_at: float = 0.0

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = build_httpx_client(
                self.config,
                headers=dict(BILI_DM_HEADERS),
                follow_redirects=True,
                timeout=self.config.http_timeout_s,
            )
            self._owns_client = True
        return self._client

    async def close(self) -> None:
        if self._client is not None and self._owns_client:
            await self._client.aclose()
            self._client = None

    @property
    def is_ready(self) -> bool:
        return self.auth.is_logged_in()

    def _record_hub_request(self, method: str, url: str) -> None:
        hub = getattr(self, "risk_hub", None)
        rec_fn = getattr(hub, "record_request", None) if hub is not None else None
        if callable(rec_fn):
            try:
                rec_fn(method, url)
            except Exception:
                pass

    def _capture_auth_cookies(self, resp: httpx.Response | None) -> None:
        cap_fn = getattr(self.auth, "capture_response_cookies", None)
        if callable(cap_fn):
            try:
                cap_fn(resp)
            except Exception:
                pass

    async def _report_hub_risk(
        self,
        source: str,
        code: int,
        *,
        detail: str = "",
        channel: str = "",
        is_write: bool = False,
    ) -> None:
        hub = getattr(self, "risk_hub", None)
        rep_fn = getattr(hub, "record_risk_event", None) if hub is not None else None
        if callable(rep_fn):
            try:
                await rep_fn(
                    source,
                    code,
                    detail=detail,
                    channel=channel,
                    is_write=is_write,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                pass

    def _report_hub_healthy(self) -> None:
        hub = getattr(self, "risk_hub", None)
        ok_fn = getattr(hub, "record_healthy_call", None) if hub is not None else None
        if callable(ok_fn):
            try:
                ok_fn()
            except Exception:
                pass

    def _write_budget_limits(self) -> tuple[int, int]:
        hub = getattr(self, "risk_hub", None)
        if hub is not None:
            return (
                max(1, int(getattr(hub, "write_max_per_minute", 8) or 8)),
                int(getattr(hub, "write_max_per_day", 60)),
            )
        risk_cfg = getattr(self.config, "bilibili_risk", None)
        if risk_cfg is not None:
            return (
                max(1, int(getattr(risk_cfg, "write_max_per_minute", 8) or 8)),
                int(getattr(risk_cfg, "write_max_per_day", 60)),
            )
        return 8, 60

    async def _refund_write_slot(self, slot_id: int) -> None:
        if slot_id <= 0 or self.store is None:
            return
        fn = getattr(self.store, "refund_bili_write_slot", None)
        if callable(fn):
            try:
                await fn(slot_id)
            except asyncio.CancelledError:
                raise
            except Exception:
                pass

    async def _require_auth_headers(self) -> tuple[dict[str, str], dict[str, str]]:
        if not self.auth.is_logged_in():
            raise AuthExpiredError("Bilibili DM requires a logged-in Bilibili session.")
        try:
            await self.auth.ensure_buvid()
        except Exception as exc:
            logger.debug("Non-fatal buvid refresh before DM request: %s", exc)
        cookies = self.auth.get_cookies_dict(include_auth=True)
        headers = dict(BILI_DM_HEADERS)
        headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items())
        return headers, cookies

    async def _ensure_self_mid(self) -> int:
        if self.auth.self_mid > 0:
            return self.auth.self_mid
        try:
            await self.auth.refresh_account_profile()
        except Exception as exc:
            logger.debug("Failed to hydrate Bilibili self_mid: %s", exc)
        return self.auth.self_mid

    # ------------------------------------------------------------------
    # Friend Discovery for Visual Setup Wizard
    # ------------------------------------------------------------------

    async def _resolve_user_cards(
        self, uids: list[int], headers: Mapping[str, str]
    ) -> dict[int, tuple[str, str]]:
        """Batch-resolve `{uid: (nickname, avatar)}` via `user/cards` with `x/web-interface/card` fallback."""
        if not uids:
            return {}
        client = self._get_client()
        resolved: dict[int, tuple[str, str]] = {}

        # Batch up to 50 UIDs per call.
        for start in range(0, len(uids), 50):
            batch = uids[start : start + 50]
            try:
                resp = await client.get(
                    BILI_USER_CARDS_URL,
                    params={"uids": ",".join(str(u) for u in batch)},
                    headers=headers,
                    timeout=self.config.http_timeout_s,
                )
                if resp.status_code == 200:
                    payload = resp.json()
                    if int(payload.get("code", -1)) == 0 and isinstance(
                        payload.get("data"), list
                    ):
                        for item in payload["data"]:
                            if not isinstance(item, Mapping):
                                continue
                            uid = int(item.get("mid") or 0)
                            name = str(item.get("name") or "").strip()
                            face = normalize_bili_url(str(item.get("face") or ""))
                            if uid > 0 and name:
                                resolved[uid] = (name, face)
            except Exception as exc:
                logger.debug("Batch user/cards lookup skipped: %s", exc)

        # Fallback for any unresolved UIDs (bounded to first 10 to keep wizard fast).
        missing = [u for u in uids if u not in resolved][:10]
        for uid in missing:
            try:
                resp = await client.get(
                    BILI_WEB_CARD_URL,
                    params={"mid": uid},
                    headers=headers,
                    timeout=self.config.http_timeout_s,
                )
                if resp.status_code == 200:
                    payload = resp.json()
                    card = (
                        (payload.get("data") or {}).get("card")
                        if isinstance(payload.get("data"), Mapping)
                        else None
                    )
                    if isinstance(card, Mapping):
                        name = str(card.get("name") or "").strip()
                        face = normalize_bili_url(str(card.get("face") or ""))
                        if name:
                            resolved[uid] = (name, face)
            except Exception:
                continue
        return resolved

    async def list_recent_friends(self, limit: int = 30) -> list[FriendContact]:
        """List recent 1:1 Bilibili DM contacts with nickname, avatar, and last-message snippet."""
        headers, _cookies = await self._require_auth_headers()
        self_mid = await self._ensure_self_mid()
        cap = max(1, min(50, int(limit)))

        client = self._get_client()
        self._record_hub_request("GET", BILI_DM_GET_SESSIONS_URL)
        try:
            resp = await client.get(
                BILI_DM_GET_SESSIONS_URL,
                params={
                    "session_type": 1,
                    "group_fold": 1,
                    "unfollow_fold": 0,
                    "sort_rule": 2,
                    "size": cap,
                    "build": 0,
                    "mobi_app": "web",
                },
                headers=headers,
                timeout=self.config.http_timeout_s,
            )
        except httpx.HTTPError as exc:
            raise BilibiliTransportError(f"get_sessions failed: {exc}") from exc

        self._capture_auth_cookies(resp)

        if resp.status_code == 412:
            await self._report_hub_risk(
                "bili_dm:get_sessions", 412, detail="http_412", channel="dm_poll"
            )
            raise RateLimitError("Bilibili DM get_sessions returned HTTP 412")
        if resp.status_code != 200:
            raise BilibiliTransportError(
                f"Bilibili DM get_sessions returned HTTP {resp.status_code}"
            )
        payload = resp.json()
        sess_code = int(payload.get("code", -1))
        sess_msg = str(payload.get("message") or payload.get("msg") or "")
        if sess_code in (-352, -412, -509, 21046, 21047, -101, -111):
            await self._report_hub_risk(
                "bili_dm:get_sessions", sess_code, detail=sess_msg, channel="dm_poll"
            )
        _check_bili_dm_code(
            sess_code,
            sess_msg,
            wbi_signer=self.wbi_signer,
        )
        self._report_hub_healthy()

        data = payload.get("data") if isinstance(payload.get("data"), Mapping) else {}
        sessions = data.get("session_list") or []
        raw_peers: list[tuple[int, str, str, str]] = []
        seen_uids: set[int] = set()
        for sess in sessions:
            if not isinstance(sess, Mapping):
                continue
            if int(sess.get("session_type") or 1) != 1:
                continue
            uid = int(sess.get("talker_id") or 0)
            if uid <= 0 or uid == self_mid or uid in seen_uids:
                continue
            seen_uids.add(uid)
            acc_info = (
                sess.get("account_info")
                if isinstance(sess.get("account_info"), Mapping)
                else {}
            )
            inline_name = str(acc_info.get("name") or "").strip()
            inline_face = normalize_bili_url(str(acc_info.get("pic_url") or ""))
            preview = _summarize_last_msg(sess.get("last_msg"))
            raw_peers.append((uid, inline_name, inline_face, preview))
            if len(raw_peers) >= cap:
                break

        need_lookup = [uid for uid, name, _face, _prev in raw_peers if not name]
        card_map = await self._resolve_user_cards(need_lookup, headers)

        contacts: list[FriendContact] = []
        for uid, inline_name, inline_face, preview in raw_peers:
            card_name, card_face = card_map.get(uid, ("", ""))
            nickname = inline_name or card_name or f"UID {uid}"
            avatar = inline_face or card_face
            contacts.append(
                FriendContact(
                    platform="bilibili",
                    id=str(uid),
                    nickname=nickname,
                    avatar=avatar,
                    subtitle=preview or "最近私信好友",
                )
            )
        return contacts

    # ------------------------------------------------------------------
    # Incremental Inbound Polling (`fetch_session_msgs`)
    # ------------------------------------------------------------------

    async def poll_conversation(
        self,
        talker_uid: int | str,
        *,
        begin_seqno: int = 0,
        size: int = 20,
        sender_nickname: str = "",
        include_self: bool = False,
    ) -> list[DmMessage]:
        """Poll new inbound messages from a whitelisted Bilibili DM peer."""
        try:
            peer_uid = int(str(talker_uid).strip())
        except (TypeError, ValueError) as exc:
            raise InvalidMediaRefError(f"Invalid Bilibili talker_uid: {talker_uid!r}") from exc
        if peer_uid <= 0:
            raise InvalidMediaRefError(f"Invalid Bilibili talker_uid: {talker_uid!r}")

        if self.risk_hub is not None:
            cd_fn = getattr(self.risk_hub, "is_cooling_down", None)
            if callable(cd_fn):
                cooling, acct_rem, acct_reason = cd_fn("dm_poll")
                if cooling:
                    raise RateLimitError(
                        f"Bilibili account risk bus cooling down before DM poll ({acct_rem}s remaining: {acct_reason})"
                    )

        headers, _cookies = await self._require_auth_headers()
        self_mid = await self._ensure_self_mid()
        if not include_self and self_mid <= 0:
            logger.warning(
                "Bilibili DM self_mid is unknown for peer %s; failing closed to prevent echo loop.",
                peer_uid,
            )
            return []

        client = self._get_client()
        last_exc: Exception | None = None
        for attempt in range(2):
            self._record_hub_request("GET", BILI_DM_FETCH_MSGS_URL)
            try:
                resp = await client.get(
                    BILI_DM_FETCH_MSGS_URL,
                    params={
                        "talker_id": peer_uid,
                        "session_type": 1,
                        "begin_seqno": max(0, int(begin_seqno)),
                        "size": max(1, min(50, int(size))),
                        "sender_device_id": 1,
                        "build": 0,
                        "mobi_app": "web",
                    },
                    headers=headers,
                    timeout=self.config.http_timeout_s,
                )
            except httpx.HTTPError as exc:
                raise BilibiliTransportError(f"fetch_session_msgs failed: {exc}") from exc

            self._capture_auth_cookies(resp)

            if resp.status_code == 412:
                if attempt == 0:
                    try:
                        await self.auth.ensure_buvid(force_refresh=True)
                        headers, _cookies = await self._require_auth_headers()
                    except Exception:
                        pass
                    continue
                await self._report_hub_risk(
                    "bili_dm:fetch_session_msgs", 412, detail="http_412", channel="dm_poll"
                )
                raise RateLimitError("Bilibili DM fetch_session_msgs returned HTTP 412")
            if resp.status_code != 200:
                raise BilibiliTransportError(
                    f"Bilibili DM fetch_session_msgs returned HTTP {resp.status_code}"
                )

            payload = resp.json()
            code = int(payload.get("code", -1))
            msg_txt = str(payload.get("message") or payload.get("msg") or "")
            if code == -352 and attempt == 0:
                self.wbi_signer.invalidate()
                try:
                    await self.auth.ensure_buvid(force_refresh=True)
                    headers, _cookies = await self._require_auth_headers()
                except Exception:
                    pass
                continue
            if code in (-352, -412, -509, 21046, 21047, -101, -111):
                await self._report_hub_risk(
                    "bili_dm:fetch_session_msgs", code, detail=msg_txt, channel="dm_poll"
                )
            _check_bili_dm_code(
                code,
                msg_txt,
                wbi_signer=self.wbi_signer,
            )
            self._report_hub_healthy()
            break
        _ = last_exc

        data = payload.get("data") if isinstance(payload.get("data"), Mapping) else {}
        raw_msgs = data.get("messages") or []
        parsed: list[DmMessage] = []
        for raw in raw_msgs:
            if not isinstance(raw, Mapping):
                continue
            seqno = int(raw.get("msg_seqno") or 0)
            if seqno > 0 and seqno <= begin_seqno:
                continue
            msg = parse_bili_dm_message(
                raw,
                talker_uid=peer_uid,
                self_mid=self_mid,
                sender_nickname=sender_nickname,
                include_self=include_self,
            )
            if msg is not None:
                parsed.append(msg)

        parsed.sort(key=lambda m: (m.seqno, m.created_at_ms, m.server_id))
        return parsed

    # ------------------------------------------------------------------
    # Outbound WBI-Signed Send (`send_msg`, NEVER auto-retried on timeout!)
    # ------------------------------------------------------------------

    async def _send_msg_raw(
        self,
        receiver_uid: int | str,
        *,
        msg_type: int,
        content_obj: Mapping[str, Any],
    ) -> int:
        try:
            target_uid = int(str(receiver_uid).strip())
        except (TypeError, ValueError) as exc:
            raise InvalidMediaRefError(
                f"Invalid Bilibili receiver_uid: {receiver_uid!r}"
            ) from exc
        if target_uid <= 0:
            raise InvalidMediaRefError(f"Invalid Bilibili receiver_uid: {receiver_uid!r}")

        if self.risk_hub is not None:
            ro_fn = getattr(self.risk_hub, "is_emergency_read_only", None)
            if callable(ro_fn):
                ro_on, ro_reason = ro_fn()
                if ro_on:
                    raise RateLimitError(
                        f"Bilibili emergency read-only mode active; DM send blocked ({ro_reason})"
                    )
            cd_fn = getattr(self.risk_hub, "is_cooling_down", None)
            if callable(cd_fn):
                cooling, acct_rem, acct_reason = cd_fn("dm_send")
                if cooling:
                    raise RateLimitError(
                        f"Bilibili account risk bus cooling down; DM send blocked ({acct_rem}s: {acct_reason})"
                    )

        headers, cookies = await self._require_auth_headers()
        self_mid = await self._ensure_self_mid()
        if self_mid <= 0:
            raise AuthExpiredError("Cannot send Bilibili DM: self_mid unknown.")
        if target_uid == self_mid:
            raise BilibiliTransportError("cannot_dm_self")

        csrf = self.auth.csrf
        if not csrf:
            raise AuthExpiredError("Cannot send Bilibili DM: missing bili_jct CSRF token.")

        slot_id = 0
        if self.store is not None:
            reserve_fn = getattr(self.store, "reserve_bili_write_slot", None)
            if callable(reserve_fn):
                max_min, max_day = self._write_budget_limits()
                res_slot = await reserve_fn(
                    "dm_send",
                    max_per_minute=max_min,
                    max_per_day=max_day,
                )
                if isinstance(res_slot, tuple) and len(res_slot) >= 3:
                    allowed, raw_rid, slot_reason = res_slot[0], res_slot[1], str(res_slot[2] or "")
                    if not allowed:
                        raise RateLimitError(
                            f"Bilibili global write budget reached ({slot_reason or 'budget_exceeded'})"
                        )
                    slot_id = int(raw_rid or 0)
                elif isinstance(res_slot, Mapping):
                    if not res_slot.get("allowed"):
                        raise RateLimitError(
                            f"Bilibili global write budget reached ({res_slot.get('reason') or 'budget_exceeded'})"
                        )
                    slot_id = int(res_slot.get("slot_id") or res_slot.get("reservation_id") or 0)

        client = self._get_client()
        payload: Mapping[str, Any] = {}
        # CRITICAL: NEVER auto-retry send_msg on network timeout/ambiguity to avoid duplicate DMs.
        # Only on explicit pre-delivery JSON code=-352 (stale WBI key), refresh WBI once and resend.
        for attempt in range(2):
            dev_id = str(uuid.uuid4()).upper()
            try:
                signed_query = await self.wbi_signer.sign(
                    {
                        "w_sender_uid": self_mid,
                        "w_receiver_id": target_uid,
                        "w_dev_id": dev_id,
                    },
                    client,
                    headers=headers,
                    cookies=cookies,
                    force_refresh=(attempt > 0),
                    timeout_s=self.config.http_timeout_s,
                )
            except Exception:
                await self._refund_write_slot(slot_id)
                raise

            form_data = {
                "msg[sender_uid]": str(self_mid),
                "msg[receiver_id]": str(target_uid),
                "msg[receiver_type]": "1",
                "msg[msg_type]": str(int(msg_type)),
                "msg[msg_status]": "0",
                "msg[content]": json.dumps(
                    content_obj, ensure_ascii=False, separators=(",", ":")
                ),
                "msg[timestamp]": str(int(time.time())),
                "msg[new_face_version]": "0",
                "msg[dev_id]": dev_id,
                "from_firework": "0",
                "build": "0",
                "mobi_app": "web",
                "csrf": csrf,
                "csrf_token": csrf,
            }

            self._record_hub_request("POST", BILI_DM_SEND_MSG_URL)
            try:
                resp = await client.post(
                    BILI_DM_SEND_MSG_URL,
                    params=signed_query,
                    data=form_data,
                    headers=headers,
                    timeout=self.config.http_timeout_s,
                )
            except (
                httpx.ConnectTimeout,
                httpx.PoolTimeout,
                httpx.ConnectError,
                httpx.ProxyError,
                httpx.LocalProtocolError,
                httpx.UnsupportedProtocol,
            ) as exc:
                # Confirmed pre-delivery failure -> safe to refund write slot
                await self._refund_write_slot(slot_id)
                raise BilibiliTransportError(f"Bilibili send_msg failed (not retried): {exc}") from exc
            except httpx.HTTPError as exc:
                # Timeout / read stream error -> delivery uncertain, do NOT refund slot
                raise BilibiliTransportError(f"Bilibili send_msg failed (not retried): {exc}") from exc

            self._capture_auth_cookies(resp)

            if resp.status_code == 412:
                self.wbi_signer.invalidate()
                await self._refund_write_slot(slot_id)
                await self._report_hub_risk(
                    "bili_dm:send_msg", 412, detail="http_412", channel="dm_send", is_write=True
                )
                raise RateLimitError("Bilibili send_msg returned HTTP 412")
            if resp.status_code != 200:
                await self._refund_write_slot(slot_id)
                raise BilibiliTransportError(
                    f"Bilibili send_msg returned HTTP {resp.status_code}"
                )

            try:
                payload = resp.json()
            except ValueError as exc:
                # HTTP 200 with unreadable JSON -> delivery uncertain, keep slot consumed
                raise BilibiliTransportError("Bilibili send_msg returned invalid JSON") from exc

            code = int(payload.get("code", -1))
            msg_txt = str(payload.get("message") or payload.get("msg") or "")
            if code == -352 and attempt == 0:
                logger.warning(
                    "Bilibili send_msg got code=-352 (WBI stale/risk); refreshing WBI keys & retrying once."
                )
                self.wbi_signer.invalidate()
                try:
                    await self.auth.ensure_buvid(force_refresh=True)
                    headers, cookies = await self._require_auth_headers()
                except Exception:
                    pass
                continue

            if code != 0:
                await self._refund_write_slot(slot_id)
                if code in (-352, -412, -509, 21046, 21047, -101, -111):
                    await self._report_hub_risk(
                        "bili_dm:send_msg", code, detail=msg_txt, channel="dm_send", is_write=True
                    )
            _check_bili_dm_code(
                code,
                msg_txt,
                wbi_signer=self.wbi_signer,
            )
            self._report_hub_healthy()
            break

        data = payload.get("data") if isinstance(payload.get("data"), Mapping) else {}
        return int(data.get("msg_key") or 0)

    async def send_text(
        self,
        receiver_uid: int | str,
        text: str,
        *,
        inter_bubble_sleep: bool = True,
    ) -> list[int]:
        """Send text via Bilibili DM (<= 500 chars/bubble, 1.2-2.5s pacing)."""
        chunks = chunk_bili_dm_text(text, max_chars=500)
        if not chunks:
            return []

        msg_keys: list[int] = []
        for chunk in chunks:
            if inter_bubble_sleep and self._last_bubble_sent_at > 0:
                min_d = self.config.bili_inter_bubble_delay_min_s
                max_d = max(min_d, self.config.bili_inter_bubble_delay_max_s)
                target_gap = random.uniform(min_d, max_d)
                elapsed = time.monotonic() - self._last_bubble_sent_at
                if elapsed < target_gap:
                    await asyncio.sleep(target_gap - elapsed)

            msg_key = await self._send_msg_raw(
                receiver_uid,
                msg_type=1,
                content_obj={"content": chunk},
            )
            self._last_bubble_sent_at = time.monotonic()
            msg_keys.append(msg_key)
        return msg_keys

    async def send_image(
        self,
        receiver_uid: int | str,
        image_bytes_or_path: bytes | str | Path,
    ) -> int:
        """Upload image via `upload_bfs` (converting WEBP->PNG) and send as `msg_type=2`."""
        if self.risk_hub is not None:
            ro_fn = getattr(self.risk_hub, "is_emergency_read_only", None)
            if callable(ro_fn):
                ro_on, ro_reason = ro_fn()
                if ro_on:
                    raise RateLimitError(
                        f"Bilibili emergency read-only mode active; DM image send blocked ({ro_reason})"
                    )
        img_bytes, filename, mime_type, width, height, image_type = (
            convert_image_for_bili_dm(image_bytes_or_path)
        )
        headers, _cookies = await self._require_auth_headers()
        csrf = self.auth.csrf
        client = self._get_client()

        self._record_hub_request("POST", BILI_UPLOAD_BFS_URL)
        try:
            resp = await client.post(
                BILI_UPLOAD_BFS_URL,
                data={"category": "daily", "biz": "new_dyn", "csrf": csrf},
                files={"file_up": (filename, img_bytes, mime_type)},
                headers=headers,
                timeout=self.config.download_timeout_s,
            )
        except httpx.HTTPError as exc:
            raise BilibiliTransportError(f"Bilibili upload_bfs failed: {exc}") from exc

        self._capture_auth_cookies(resp)

        if resp.status_code == 412:
            await self._report_hub_risk(
                "bili_dm:upload_bfs", 412, detail="http_412", channel="dm_send", is_write=True
            )
            raise RateLimitError("Bilibili upload_bfs returned HTTP 412")
        if resp.status_code != 200:
            raise BilibiliTransportError(
                f"Bilibili upload_bfs returned HTTP {resp.status_code}"
            )
        payload = resp.json()
        _check_bili_dm_code(
            int(payload.get("code", -1)),
            str(payload.get("message") or payload.get("msg") or ""),
            wbi_signer=self.wbi_signer,
        )
        data = payload.get("data") if isinstance(payload.get("data"), Mapping) else {}
        image_url = normalize_bili_url(str(data.get("image_url") or ""))
        if not image_url:
            raise BilibiliTransportError("Bilibili upload_bfs returned empty image_url")

        out_w = int(data.get("image_width") or width or 0)
        out_h = int(data.get("image_height") or height or 0)
        size_kb = max(1, math.ceil(len(img_bytes) / 1024))
        return await self._send_msg_raw(
            receiver_uid,
            msg_type=2,
            content_obj={
                "url": image_url,
                "height": out_h,
                "width": out_w,
                "imageType": image_type,
                "original": 1,
                "size": size_kb,
            },
        )

    async def share_video_card(
        self,
        receiver_uid: int | str,
        media_or_bvid: VideoMedia | str,
        *,
        aid: int = 0,
        title: str = "",
        author: str = "",
        thumb: str = "",
    ) -> DmShareCardResult:
        """Send a native clickable Bilibili video card (`msg_type=7`) via pure HTTP."""
        target_str = str(receiver_uid or "").strip()
        bvid = ""
        resolved_aid = int(aid or 0)
        resolved_title = title.strip()
        resolved_author = author.strip()
        resolved_thumb = thumb.strip()

        if isinstance(media_or_bvid, VideoMedia):
            if media_or_bvid.platform != "bilibili":
                return DmShareCardResult(
                    ok=False,
                    media_id=media_or_bvid.media_id,
                    platform="bilibili",
                    target_friend=target_str,
                    mode="card",
                    error="CROSS_PLATFORM_NOT_SUPPORTED_AS_NATIVE_CARD",
                    fallback_recommended=True,
                )
            bvid = media_or_bvid.bvid or media_or_bvid.media_id
            resolved_aid = resolved_aid or media_or_bvid.aid
            resolved_title = resolved_title or media_or_bvid.title or media_or_bvid.display_title
            resolved_author = resolved_author or media_or_bvid.author.nickname
            resolved_thumb = resolved_thumb or media_or_bvid.cover_url
        else:
            bvid = str(media_or_bvid or "").strip()
            if resolved_aid <= 0 and self.http_client is not None and is_valid_bvid(bvid):
                try:
                    fetched = await self.http_client.fetch_media(
                        bvid,
                        include_comments=False,
                        include_subtitles=False,
                        include_danmaku=False,
                    )
                    resolved_aid = fetched.aid
                    resolved_title = resolved_title or fetched.title
                    resolved_author = resolved_author or fetched.author.nickname
                    resolved_thumb = resolved_thumb or fetched.cover_url
                except Exception as exc:
                    return DmShareCardResult(
                        ok=False,
                        media_id=bvid,
                        platform="bilibili",
                        target_friend=target_str,
                        mode="card",
                        error=f"RESOLVE_FAILED:{exc}",
                        fallback_recommended=True,
                    )

        if not is_valid_bvid(bvid) or resolved_aid <= 0:
            return DmShareCardResult(
                ok=False,
                media_id=bvid,
                platform="bilibili",
                target_friend=target_str,
                mode="card",
                error="INVALID_BILI_VIDEO_CARD_META",
                fallback_recommended=True,
            )

        card_content = {
            "author": resolved_author,
            "headline": "",
            "id": int(resolved_aid),
            "source": 5,
            "thumb": resolved_thumb,
            "title": resolved_title,
            "bvid": bvid,
        }

        try:
            msg_key = await self._send_msg_raw(
                target_str,
                msg_type=7,
                content_obj=card_content,
            )
            return DmShareCardResult(
                ok=True,
                media_id=bvid,
                platform="bilibili",
                target_friend=target_str,
                mode="card",
                msg_key=msg_key,
            )
        except (AuthExpiredError, RateLimitError):
            raise
        except Exception as exc:
            return DmShareCardResult(
                ok=False,
                media_id=bvid,
                platform="bilibili",
                target_friend=target_str,
                mode="card",
                error=str(exc),
                fallback_recommended=True,
            )
