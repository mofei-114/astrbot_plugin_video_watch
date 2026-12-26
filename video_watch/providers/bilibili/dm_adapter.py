"""AstrBot native platform adapter for Bilibili DM (@register_platform_adapter("bilibili")).

RETIRED / DEPRECATED (v1.5.x):
- Bilibili DM platform integration is retired (`POST /platform/toggle` returns
  `code="bilibili_dm_retired"`).
- This module is intentionally retained during the v1.5.x patch cycle to keep
  the v1.5.3 risk-hub hooks and compatibility tests stable; physical removal is
  deferred to a future major release.

100% pure HTTP (`api.vc.bilibili.com` — ZERO browser required!) implementing every
AstrBot 4.29.4 and `private_companion` contract:
- Exact 3-arg Platform.__init__(platform_config, platform_settings, event_queue)
- support_streaming_message=False + send_streaming chunk collection fallback
- support_proactive_message=True + send_by_session with 1.2-2.5s multi-bubble pacing
- Persistent BilibiliClientHandle exposed by get_client() (`is_shutting_down`, `is_closed()`),
  returning None when unlogged, auth-expired, stopped, or rate-limit-tripped
- Inbound BilibiliMessageEvent carries BOTH event.bot = client AND event.adapter = self
- Inbound `msg_type=7` native video cards synthesize canonical `https://www.bilibili.com/video/{bvid}`
  so `reactive.py` watches them automatically via BilibiliHttpClient + AI subtitles + VLM!
- Persists `bili_peer_map.json` (`uid <-> nickname`) across restarts
- Fail-loud `BilibiliTransportError` on failed sends so `private_companion` never records false delivery
"""

from __future__ import annotations

import asyncio
import base64
import json
import random
import time
from collections.abc import AsyncGenerator, Mapping
from pathlib import Path
from typing import Any

import httpx
from astrbot.api import logger

from ...models import DmMessage, WatchConfig
from ...network import build_httpx_client
from ..base import AuthExpiredError, BilibiliTransportError, RateLimitError
from .auth import BILI_DESKTOP_UA, BilibiliAuthManager
from .dm_client import BilibiliDmClient, chunk_bili_dm_text

try:
    from astrbot.api.message_components import Image, Plain
    from astrbot.api.platform import (
        AstrBotMessage,
        AstrMessageEvent,
        MessageMember,
        MessageType,
        Platform,
        PlatformMetadata,
        register_platform_adapter,
    )
    from astrbot.core.message.message_event_result import MessageChain
    from astrbot.core.platform.platform import PlatformStatus
    from astrbot.core.platform.register import platform_cls_map

    _HAS_ASTRBOT = True
except ImportError:  # pragma: no cover - isolated test env without astrbot installed
    _HAS_ASTRBOT = False
    platform_cls_map = {}  # type: ignore[assignment]

    class PlatformStatus:  # type: ignore[no-redef]
        PENDING = "pending"
        RUNNING = "running"
        ERROR = "error"
        STOPPED = "stopped"

    class MessageType:  # type: ignore[no-redef]
        FRIEND_MESSAGE = "FriendMessage"
        GROUP_MESSAGE = "GroupMessage"

    class MessageMember:  # type: ignore[no-redef]
        def __init__(self, user_id: str, nickname: str = "") -> None:
            self.user_id = user_id
            self.nickname = nickname

    class Plain:  # type: ignore[no-redef]
        type = "Plain"

        def __init__(self, text: str) -> None:
            self.text = text

    class Image:  # type: ignore[no-redef]
        type = "Image"

        def __init__(self, file: str = "", path: str = "", url: str = "") -> None:
            self.file = file
            self.path = path
            self.url = url

        @staticmethod
        def fromFileSystem(path: str) -> Image:
            return Image(file=Path(path).resolve(strict=False).as_uri(), path=str(Path(path)))

        @staticmethod
        def fromBytes(data: bytes) -> Image:
            return Image(file="base64://" + base64.b64encode(data).decode("ascii"))

        @staticmethod
        def fromURL(url: str) -> Image:
            return Image(file=url, url=url)

    class MessageChain:  # type: ignore[no-redef]
        def __init__(self, chain: list[Any] | None = None) -> None:
            self.chain = list(chain or [])

    class AstrBotMessage:  # type: ignore[no-redef]
        def __init__(self) -> None:
            self.type: Any = MessageType.FRIEND_MESSAGE
            self.self_id: str = ""
            self.session_id: str = ""
            self.message_id: str = ""
            self.sender: Any = None
            self.message: list[Any] = []
            self.message_str: str = ""
            self.raw_message: Any = None
            self.group_id: str = ""

    class PlatformMetadata:  # type: ignore[no-redef]
        def __init__(self, **kwargs: Any) -> None:
            for k, v in kwargs.items():
                setattr(self, k, v)

    class AstrMessageEvent:  # type: ignore[no-redef]
        def __init__(
            self,
            message_str: str,
            message_obj: AstrBotMessage,
            platform_meta: PlatformMetadata,
            session_id: str,
        ) -> None:
            self.message_str = message_str
            self.message_obj = message_obj
            self.platform_meta = platform_meta
            self.session_id = session_id
            self.session = type("_Session", (), {"session_id": session_id, "platform_id": platform_meta.id})()
            self.unified_msg_origin = f"{platform_meta.id}:FriendMessage:{session_id}"
            self._has_send_oper = False

        async def send(self, message: MessageChain) -> None:
            self._has_send_oper = True

        async def send_streaming(
            self, generator: AsyncGenerator[MessageChain, None], use_fallback: bool = False
        ) -> None:
            self._has_send_oper = True

    class Platform:  # type: ignore[no-redef]
        def __init__(self, config: dict[str, Any], event_queue: asyncio.Queue[Any]) -> None:
            self.config = config
            self._event_queue = event_queue
            self._status: Any = PlatformStatus.PENDING

        @property
        def status(self) -> Any:
            return self._status

        @status.setter
        def status(self, value: Any) -> None:
            self._status = value

        def commit_event(self, event: Any) -> None:
            self._event_queue.put_nowait(event)

    def register_platform_adapter(*_args: Any, **_kwargs: Any):  # type: ignore[no-redef]
        def _decorator(cls: type) -> type:
            return cls

        return _decorator


# ---------------------------------------------------------------------------
# Module-Level Shared Runtime Registry (Plugin <-> Platform Adapter)
# ---------------------------------------------------------------------------

_SHARED_BILI_AUTH: BilibiliAuthManager | None = None
_SHARED_BILI_DM_CLIENT: BilibiliDmClient | None = None
_SHARED_WATCH_CONFIG: WatchConfig | None = None
_SHARED_TEMP_DIR: Path | None = None
_SHARED_PEER_MAP_PATH: Path | None = None
_SHARED_RISK_HUB: Any | None = None
_ACTIVE_BILI_ADAPTER: BilibiliPlatformAdapter | None = None


def bind_bilibili_runtime(
    auth: BilibiliAuthManager,
    dm_client: BilibiliDmClient,
    *,
    watch_config: WatchConfig | None = None,
    temp_dir: str | Path | None = None,
    peer_map_path: str | Path | None = None,
    risk_hub: Any | None = None,
) -> None:
    """Bind the plugin's single BilibiliAuthManager & BilibiliDmClient for the platform adapter."""
    global _SHARED_BILI_AUTH, _SHARED_BILI_DM_CLIENT, _SHARED_WATCH_CONFIG, _SHARED_TEMP_DIR, _SHARED_PEER_MAP_PATH, _SHARED_RISK_HUB
    _SHARED_BILI_AUTH = auth
    _SHARED_BILI_DM_CLIENT = dm_client
    _SHARED_WATCH_CONFIG = watch_config
    _SHARED_TEMP_DIR = Path(temp_dir) if temp_dir else None
    _SHARED_PEER_MAP_PATH = Path(peer_map_path) if peer_map_path else None
    _SHARED_RISK_HUB = risk_hub
    if _ACTIVE_BILI_ADAPTER is not None:
        _ACTIVE_BILI_ADAPTER.attach_shared_runtime(
            auth,
            dm_client,
            watch_config=watch_config,
            temp_dir=_SHARED_TEMP_DIR,
            peer_map_path=_SHARED_PEER_MAP_PATH,
            risk_hub=risk_hub,
        )


def unbind_bilibili_runtime() -> None:
    """Clear shared Bilibili DM runtime references during plugin unload/terminate."""
    global _SHARED_BILI_AUTH, _SHARED_BILI_DM_CLIENT, _SHARED_WATCH_CONFIG, _SHARED_TEMP_DIR, _SHARED_PEER_MAP_PATH, _SHARED_RISK_HUB
    _SHARED_BILI_AUTH = None
    _SHARED_BILI_DM_CLIENT = None
    _SHARED_WATCH_CONFIG = None
    _SHARED_TEMP_DIR = None
    _SHARED_PEER_MAP_PATH = None
    _SHARED_RISK_HUB = None


def get_active_bilibili_adapter() -> BilibiliPlatformAdapter | None:
    """Return the currently running BilibiliPlatformAdapter instance, if any."""
    return _ACTIVE_BILI_ADAPTER


# ---------------------------------------------------------------------------
# Client Handle & Message Event (private_companion Liveness Contract)
# ---------------------------------------------------------------------------


class BilibiliClientHandle:
    """Persistent client handle exposed by BilibiliPlatformAdapter.get_client()."""

    def __init__(self, adapter: BilibiliPlatformAdapter) -> None:
        self._adapter = adapter

    @property
    def is_shutting_down(self) -> bool:
        return self._adapter._is_shutting_down()

    def is_closed(self) -> bool:
        return not self._adapter.is_client_healthy()


class BilibiliMessageEvent(AstrMessageEvent):
    """Inbound Bilibili DM message event carrying `event.bot` and `event.adapter`."""

    def __init__(
        self,
        message_str: str,
        message_obj: AstrBotMessage,
        platform_meta: PlatformMetadata,
        session_id: str,
        *,
        adapter: BilibiliPlatformAdapter,
        client: BilibiliClientHandle | None,
        peer_nickname: str = "",
    ) -> None:
        super().__init__(message_str, message_obj, platform_meta, session_id)
        self.adapter = adapter
        self.bot = client
        self.peer_nickname = peer_nickname

    async def send(self, message: MessageChain) -> None:
        if message is not None and getattr(message, "chain", None):
            await self.adapter.send_by_session(self.session, message)
        await super().send(message)

    async def send_streaming(
        self,
        generator: AsyncGenerator[MessageChain, None],
        use_fallback: bool = False,
    ) -> None:
        """Collect streaming LLM chunks and deliver as clean Bilibili DM bubbles."""
        text_parts: list[str] = []
        extra_components: list[Any] = []
        async for chunk in generator:
            for comp in getattr(chunk, "chain", ()) or ():
                if _is_plain_component(comp):
                    t = str(getattr(comp, "text", "") or "")
                    if t:
                        text_parts.append(t)
                elif _is_image_component(comp):
                    extra_components.append(comp)

        merged_chain: list[Any] = []
        merged_text = "".join(text_parts).strip()
        if merged_text:
            merged_chain.append(Plain(merged_text))
        merged_chain.extend(extra_components)

        if merged_chain:
            await self.send(MessageChain(merged_chain))
        else:
            await super().send_streaming(generator, use_fallback=use_fallback)


# ---------------------------------------------------------------------------
# Pure Helpers for Inbound & Outbound Message Conversion
# ---------------------------------------------------------------------------


def _component_type_name(comp: Any) -> str:
    raw_type = getattr(comp, "type", "")
    if hasattr(raw_type, "value"):
        raw_type = raw_type.value
    return str(raw_type or type(comp).__name__).strip().lower()


def _is_plain_component(comp: Any) -> bool:
    return _component_type_name(comp) in ("plain", "text")


def _is_image_component(comp: Any) -> bool:
    return _component_type_name(comp) == "image"


def _is_droppable_component(comp: Any) -> bool:
    return _component_type_name(comp) in ("record", "poke", "at", "atall", "reply")


async def _extract_image_payload(comp: Any) -> bytes | Path | None:
    """Resolve an AstrBot Image component into raw bytes or a local file Path."""
    path_attr = getattr(comp, "path", None)
    if isinstance(path_attr, str) and path_attr.strip():
        p = Path(path_attr.strip())
        if p.is_file():
            return p

    file_attr = str(getattr(comp, "file", "") or getattr(comp, "url", "") or "").strip()
    if file_attr.startswith("base64://"):
        try:
            return base64.b64decode(file_attr[len("base64://") :])
        except Exception:
            pass
    if file_attr.startswith("file://"):
        from urllib.parse import unquote, urlparse

        parsed = urlparse(file_attr)
        p_str = unquote(parsed.path)
        if len(p_str) >= 3 and p_str[0] == "/" and p_str[2] == ":":
            p_str = p_str[1:]
        p = Path(p_str)
        if p.is_file():
            return p
    elif file_attr and not file_attr.startswith(("http://", "https://")):
        p = Path(file_attr)
        if p.is_file():
            return p

    conv_b64 = getattr(comp, "convert_to_base64", None)
    if callable(conv_b64):
        try:
            b64_str = await conv_b64()
            if isinstance(b64_str, str) and b64_str:
                return base64.b64decode(b64_str)
        except Exception as exc:
            logger.debug("Bili Image.convert_to_base64 failed: %s", exc)

    conv_path = getattr(comp, "convert_to_file_path", None)
    if callable(conv_path):
        try:
            local = await conv_path()
            if local and Path(local).is_file():
                return Path(local)
        except Exception as exc:
            logger.debug("Bili Image.convert_to_file_path failed: %s", exc)

    return None


async def _download_bili_inbound_image(
    url: str,
    dst_path: Path,
    *,
    timeout_s: float = 12.0,
    config: WatchConfig | None = None,
) -> Path | None:
    """Download a Bilibili DM inbound image (`hdslb.com`) with proper Referer header."""
    cleaned = (url or "").strip()
    if not cleaned:
        return None
    try:
        async with build_httpx_client(
            config,
            headers={
                "User-Agent": BILI_DESKTOP_UA,
                "Referer": "https://message.bilibili.com/",
            },
            follow_redirects=True,
            timeout=timeout_s,
        ) as client:
            resp = await client.get(cleaned)
            if resp.status_code != 200 or len(resp.content) < 64:
                return None
            dst_path.parent.mkdir(parents=True, exist_ok=True)
            dst_path.write_bytes(resp.content)
            return dst_path
    except Exception as exc:
        logger.debug("Bilibili inbound image download failed (%s): %s", cleaned[:60], exc)
        return None


def build_astrbot_message_from_bili_dm(
    msg: DmMessage,
    *,
    peer_nickname: str,
    self_id: str,
    saved_image_paths: list[Path] | None = None,
) -> AstrBotMessage:
    """Convert an inbound Bilibili DmMessage into an AstrBotMessage.

    For native `msg_type=7` (and `10..16`) shared video cards, ensures the canonical
    `https://www.bilibili.com/video/{bvid}` URL appears cleanly ONCE in both `Plain`
    and `message_str` so `reactive.py` automatically watches it!
    """
    abm = AstrBotMessage()
    abm.type = MessageType.FRIEND_MESSAGE
    abm.self_id = str(self_id or "bilibili")
    peer_id = str(msg.sender_uid or msg.conv_id).strip()
    peer_nick = str(msg.sender_nickname or peer_nickname or peer_id).strip()
    abm.session_id = peer_id
    abm.message_id = str(msg.server_id or msg.seqno or int(time.time() * 1000))
    abm.sender = MessageMember(user_id=peer_id, nickname=peer_nick)
    abm.raw_message = msg
    abm.group_id = ""

    text_chunks: list[str] = []
    components: list[Any] = []

    shared_id = msg.shared_media_id
    canonical_url = msg.shared_canonical_url
    if shared_id and canonical_url:
        plat = msg.shared_platform or "bilibili"
        kind_label = "B站视频" if plat == "bilibili" else "视频"
        meta_bits: list[str] = []
        if msg.shared_author:
            meta_bits.append(f"@{msg.shared_author}")
        if msg.shared_title:
            meta_bits.append(msg.shared_title[:120])
        meta_str = " ".join(meta_bits).strip()
        card_line = (
            f"[转发{kind_label}] {meta_str} {canonical_url}".strip()
            if meta_str
            else f"[转发{kind_label}] {canonical_url}"
        )
        text_chunks.append(card_line)

    if msg.text:
        cleaned_text = msg.text.strip()
        # Avoid duplicating canonical URL when parse_bili_dm_message already placed it in msg.text
        if not (shared_id and canonical_url and canonical_url in cleaned_text):
            if not (cleaned_text == "[图片]" and (saved_image_paths or msg.image_urls)):
                text_chunks.append(cleaned_text)

    if saved_image_paths:
        for img_path in saved_image_paths:
            if img_path.is_file():
                components.append(Image.fromFileSystem(str(img_path)))
    elif msg.image_urls:
        for img_url in msg.image_urls:
            if hasattr(Image, "fromURL"):
                components.append(Image.fromURL(img_url))

    merged_text = "\n".join(chunk for chunk in text_chunks if chunk).strip()
    if merged_text:
        components.insert(0, Plain(merged_text))

    abm.message = components
    abm.message_str = merged_text
    return abm


def merge_burst_bili_messages(messages: list[DmMessage]) -> list[DmMessage]:
    """Merge consecutive plain-text Bilibili DM bubbles from the same sender inside one poll."""
    if len(messages) <= 1:
        return list(messages)

    merged: list[DmMessage] = []
    for msg in messages:
        is_plain_only = (
            bool(msg.text)
            and msg.type_code == 1
            and not msg.shared_media_id
            and not msg.image_urls
            and not msg.image_paths
        )
        if merged and is_plain_only:
            prev = merged[-1]
            prev_plain_only = (
                bool(prev.text)
                and prev.type_code == 1
                and not prev.shared_media_id
                and not prev.image_urls
                and not prev.image_paths
            )
            if prev_plain_only and prev.sender_uid == msg.sender_uid and prev.conv_id == msg.conv_id:
                prev.text = f"{prev.text}\n{msg.text}"
                prev.server_id = max(prev.server_id, msg.server_id)
                prev.seqno = max(prev.seqno, msg.seqno)
                prev.created_at_ms = max(prev.created_at_ms, msg.created_at_ms)
                continue
        merged.append(msg)
    return merged


# ---------------------------------------------------------------------------
# BilibiliPlatformAdapter
# ---------------------------------------------------------------------------

_DEFAULT_BILI_CONFIG_TMPL: dict[str, Any] = {
    "id": "bilibili_main",
    "type": "bilibili",
    "enable": False,
    "watched_uids": [],
    "active_poll_seconds": 4,
    "idle_poll_seconds": 18,
}

_BILI_CONFIG_METADATA: dict[str, Any] = {
    "watched_uids": {
        "description": "B 站私信白名单好友列表",
        "hint": "留空则继承视频观看插件配置中的 bilibili_dm.watched_uids（推荐在「视频观看中心」可视化点选）。",
        "type": "list",
        "items": {"type": "string"},
        "default": [],
    },
    "active_poll_seconds": {
        "description": "活跃聊天轮询间隔（秒）",
        "hint": "收到或发送私信后 60 秒内的快速轮询间隔。",
        "type": "int",
        "default": 4,
    },
    "idle_poll_seconds": {
        "description": "静默空闲轮询间隔（秒）",
        "hint": "无活跃对话时自动降频后的轮询间隔。",
        "type": "int",
        "default": 18,
    },
}


def _safe_register_bilibili_adapter(cls: type) -> type:
    """Register `bilibili` adapter on AstrBot while remaining idempotent on repeated test imports."""
    if not _HAS_ASTRBOT:
        return cls
    existing = platform_cls_map.get("bilibili")
    if existing is cls:
        return cls
    if existing is not None and existing.__name__ == cls.__name__:
        platform_cls_map["bilibili"] = cls
        return cls
    return register_platform_adapter(
        "bilibili",
        "哔哩哔哩私信（免浏览器纯 HTTP 传输）",
        default_config_tmpl=dict(_DEFAULT_BILI_CONFIG_TMPL),
        adapter_display_name="哔哩哔哩私信",
        support_streaming_message=False,
        config_metadata=dict(_BILI_CONFIG_METADATA),
    )(cls)


@_safe_register_bilibili_adapter
class BilibiliPlatformAdapter(Platform):
    """Native AstrBot Platform adapter for two-way Bilibili Web DM (pure HTTP, zero browser)."""

    def __init__(
        self,
        platform_config: dict[str, Any],
        platform_settings: dict[str, Any],
        event_queue: asyncio.Queue[Any],
    ) -> None:
        super().__init__(platform_config, event_queue)
        self.platform_settings = platform_settings or {}
        self.appid: str = str(self.config.get("id") or "bilibili").strip() or "bilibili"
        self.app_id: str = self.appid
        self._stop_event = asyncio.Event()
        self._send_lock = asyncio.Lock()
        self._shutting_down = False
        self._last_activity_mono: float = 0.0
        self._last_send_mono: float = 0.0
        self._rate_limited_until: float = 0.0
        self._auth_expired: bool = False
        self._consecutive_rate_limits: int = 0
        self._consecutive_auth_errors: int = 0
        self._poll_state: str = "init"
        self._last_error_text: str = ""

        # Persistent client handle identity required by private_companion native.py
        self._client_handle = BilibiliClientHandle(self)

        # High-water sequence cursors & uid <-> nickname persistence
        self._high_water_seqnos: dict[str, int] = {}
        self._bootstrapped_uids: set[str] = set()
        self._peer_nicknames: dict[str, str] = {}

        # Runtime references bound from VideoWatchPlugin
        self._auth: BilibiliAuthManager | None = _SHARED_BILI_AUTH
        self._dm_client: BilibiliDmClient | None = _SHARED_BILI_DM_CLIENT
        self._watch_config: WatchConfig | None = _SHARED_WATCH_CONFIG
        self._temp_dir: Path | None = _SHARED_TEMP_DIR
        self._peer_map_path: Path | None = _SHARED_PEER_MAP_PATH
        self._risk_hub: Any | None = _SHARED_RISK_HUB
        self._load_peer_map()

        global _ACTIVE_BILI_ADAPTER
        _ACTIVE_BILI_ADAPTER = self

    def attach_shared_runtime(
        self,
        auth: BilibiliAuthManager,
        dm_client: BilibiliDmClient,
        *,
        watch_config: WatchConfig | None = None,
        temp_dir: Path | None = None,
        peer_map_path: Path | None = None,
        risk_hub: Any | None = None,
    ) -> None:
        self._auth = auth
        self._dm_client = dm_client
        self._auth_expired = False
        if watch_config is not None:
            self._watch_config = watch_config
        if temp_dir is not None:
            self._temp_dir = temp_dir
        if peer_map_path is not None:
            self._peer_map_path = Path(peer_map_path)
            self._load_peer_map()
        if risk_hub is not None:
            self._risk_hub = risk_hub

    def attach_risk_hub(self, risk_hub: Any | None) -> None:
        self._risk_hub = risk_hub

    def meta(self) -> PlatformMetadata:
        return PlatformMetadata(
            name="bilibili",
            description="哔哩哔哩私信（免浏览器纯 HTTP 传输）",
            id=str(self.config.get("id") or "bilibili_main"),
            adapter_display_name="哔哩哔哩私信",
            support_streaming_message=False,
            support_proactive_message=True,
        )

    def _is_shutting_down(self) -> bool:
        return self._shutting_down or self._stop_event.is_set()

    def is_rate_limited(self) -> bool:
        return self._rate_limited_until > time.monotonic()

    def clear_rate_limit(self) -> None:
        self._rate_limited_until = 0.0
        self._auth_expired = False
        self._consecutive_rate_limits = 0
        self._consecutive_auth_errors = 0
        self._last_error_text = ""

    def snapshot_rate_limit(self) -> dict[str, Any]:
        """Return active DM adapter rate-limit cooldown for unified Dashboard RiskHub projection."""
        rem = max(0.0, self._rate_limited_until - time.monotonic())
        return {
            "rate_limited": rem > 0.0,
            "remaining_s": round(rem, 1),
            "consecutive": self._consecutive_rate_limits,
            "reason": self._last_error_text[:140] if rem > 0.0 else "",
        }

    def _compute_rate_limit_backoff_s(self) -> float:
        """Progressive short backoff (60s -> 300s -> 900s) instead of instant 2h lockout."""
        cap = (
            min(900.0, float(self._watch_config.circuit_breaker_cooldown_s))
            if self._watch_config is not None
            else 900.0
        )
        cap = max(60.0, cap)
        steps = (60.0, 300.0, 900.0)
        idx = max(0, min(len(steps) - 1, self._consecutive_rate_limits - 2))
        return min(cap, steps[idx])

    def _handle_poll_auth_expired(self, exc: Exception) -> None:
        """Mark auth expired immediately when credentials are missing, or after 2 consecutive hits."""
        self._consecutive_auth_errors += 1
        self._last_error_text = str(exc)
        if self._auth is None or not self._auth.is_logged_in() or self._consecutive_auth_errors >= 2:
            self._auth_expired = True
            self._poll_state = "waiting_login"
            logger.warning(
                "Bilibili DM auth expired (consecutive=%d): %s",
                self._consecutive_auth_errors,
                exc,
            )
        else:
            logger.warning(
                "Bilibili DM transient auth error (#1, keeping handle alive until re-verified): %s",
                exc,
            )

    def _handle_poll_rate_limit(self, exc: Exception) -> None:
        """Tolerate a single transient poll hiccup without breaking in-flight replies or client identity."""
        self._consecutive_rate_limits += 1
        self._last_error_text = str(exc)
        if self._consecutive_rate_limits < 2:
            logger.warning(
                "Bilibili DM transient rate limit (#1, slowing next poll without dropping client): %s",
                exc,
            )
            return
        cooldown = self._compute_rate_limit_backoff_s()
        self._rate_limited_until = time.monotonic() + cooldown
        self._poll_state = "rate_limited"
        logger.warning(
            "Bilibili DM rate limited (consecutive=%d); pausing for %.0fs: %s",
            self._consecutive_rate_limits,
            cooldown,
            exc,
        )

    def is_client_healthy(self) -> bool:
        """True iff Bilibili auth is logged in, DM client bound, not stopped/expired/rate-limited."""
        if self._is_shutting_down():
            return False
        if self._auth is None or self._dm_client is None:
            return False
        if self._auth_expired or not self._auth.is_logged_in():
            return False
        if self.is_rate_limited():
            return False
        return True

    def get_client(self) -> BilibiliClientHandle | None:
        """Return persistent client handle when logged in & healthy; None otherwise."""
        if not self.is_client_healthy():
            return None
        return self._client_handle

    def get_watched_uids(self) -> list[str]:
        raw = self.config.get("watched_uids")
        if isinstance(raw, (list, tuple)):
            cleaned = [str(x).strip() for x in raw if str(x).strip()]
            if cleaned:
                return cleaned
        if self._watch_config is not None and self._watch_config.bili_watched_uids:
            return [str(x).strip() for x in self._watch_config.bili_watched_uids if str(x).strip()]
        return []

    def _active_poll_interval(self) -> float:
        raw = self.config.get("active_poll_seconds")
        if raw is not None:
            try:
                return max(2.0, float(raw))
            except (TypeError, ValueError):
                pass
        if self._watch_config is not None:
            return max(2.0, float(self._watch_config.bili_active_poll_seconds))
        return 4.0

    def _idle_poll_interval(self) -> float:
        raw = self.config.get("idle_poll_seconds")
        if raw is not None:
            try:
                return max(5.0, float(raw))
            except (TypeError, ValueError):
                pass
        if self._watch_config is not None:
            return max(5.0, float(self._watch_config.bili_idle_poll_seconds))
        return 18.0

    def _bubble_delay_bounds(self) -> tuple[float, float]:
        lo = 1.2
        hi = 2.5
        if self._watch_config is not None:
            lo = max(0.0, float(self._watch_config.bili_inter_bubble_delay_min_s))
            hi = max(lo, float(self._watch_config.bili_inter_bubble_delay_max_s))
        return lo, hi

    def _load_peer_map(self) -> None:
        path = self._peer_map_path
        if path is None or not path.is_file():
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        raw_map = data.get("uid_to_nickname") if isinstance(data, Mapping) else None
        if not isinstance(raw_map, Mapping):
            return
        for uid, nick in raw_map.items():
            u = str(uid or "").strip()
            n = str(nick or "").strip()
            if u and n:
                self._peer_nicknames[u] = n

    def _save_peer_map(self) -> None:
        path = self._peer_map_path
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            payload = json.dumps(
                {"uid_to_nickname": dict(self._peer_nicknames)},
                ensure_ascii=False,
                indent=2,
            )
            path.write_text(payload, encoding="utf-8")
        except OSError as exc:
            logger.debug("Failed to persist bili_peer_map.json: %s", exc)

    def register_peer_nickname(self, uid: str, nickname: str) -> None:
        u = str(uid or "").strip()
        n = str(nickname or "").strip()
        if u and n and self._peer_nicknames.get(u) != n:
            self._peer_nicknames[u] = n
            self._save_peer_map()

    def _inbound_image_dir(self) -> Path:
        base = self._temp_dir or (
            Path("data") / "plugin_data" / "astrbot_plugin_video_watch" / "tmp"
        )
        return base / "bili_dm_inbound"

    async def poll_once(self) -> int:
        """Execute one pure-HTTP polling sweep over whitelisted Bilibili UIDs."""
        auth = self._auth
        dm_client = self._dm_client
        if auth is None or dm_client is None:
            self._poll_state = "waiting_runtime"
            return 0

        if self.is_rate_limited():
            self._poll_state = "rate_limited"
            return 0
        if self._risk_hub is not None:
            cd_fn = getattr(self._risk_hub, "is_cooling_down", None)
            if callable(cd_fn) and cd_fn("dm_poll")[0]:
                self._poll_state = "rate_limited"
                return 0

        if not auth.is_logged_in():
            self._poll_state = "waiting_login"
            return 0

        self._auth_expired = False
        watched = self.get_watched_uids()
        if not watched:
            self._poll_state = "no_watched_uids"
            return 0

        committed = 0
        for uid_str in watched:
            if self._is_shutting_down():
                break
            begin_seq = self._high_water_seqnos.get(uid_str, 0)
            known_nick = self._peer_nicknames.get(uid_str, "")
            is_bootstrap = uid_str not in self._bootstrapped_uids
            messages = await dm_client.poll_conversation(
                uid_str,
                begin_seqno=begin_seq,
                sender_nickname=known_nick,
                include_self=is_bootstrap,
            )

            # First poll after boot establishes sequence cursor without replaying old history
            if is_bootstrap:
                self._bootstrapped_uids.add(uid_str)
                if messages:
                    latest_seq = max(m.seqno or m.server_id for m in messages)
                    self._high_water_seqnos[uid_str] = latest_seq
                    for m in reversed(messages):
                        if str(m.sender_uid) == uid_str and m.sender_nickname:
                            self.register_peer_nickname(uid_str, m.sender_nickname)
                            break
                continue

            if not messages:
                continue

            max_seq = max(m.seqno for m in messages)
            if max_seq > begin_seq:
                self._high_water_seqnos[uid_str] = max_seq

            merged_msgs = merge_burst_bili_messages(messages)
            for dm_msg in merged_msgs:
                if dm_msg.sender_nickname:
                    self.register_peer_nickname(uid_str, dm_msg.sender_nickname)

                saved_imgs: list[Path] = []
                if dm_msg.image_urls:
                    img_dir = self._inbound_image_dir()
                    for idx, img_url in enumerate(dm_msg.image_urls[:4], start=1):
                        dst = img_dir / f"bili_dm_{dm_msg.server_id}_{idx:02d}.jpg"
                        downloaded = await _download_bili_inbound_image(img_url, dst)
                        if downloaded is not None:
                            saved_imgs.append(downloaded)

                abm = build_astrbot_message_from_bili_dm(
                    dm_msg,
                    peer_nickname=self._peer_nicknames.get(uid_str, ""),
                    self_id=str(auth.self_mid or self.meta().id),
                    saved_image_paths=saved_imgs,
                )
                event = BilibiliMessageEvent(
                    message_str=abm.message_str,
                    message_obj=abm,
                    platform_meta=self.meta(),
                    session_id=abm.session_id,
                    adapter=self,
                    client=self.get_client(),
                    peer_nickname=self._peer_nicknames.get(uid_str, ""),
                )
                self.commit_event(event)
                self._last_activity_mono = time.monotonic()
                committed += 1

        self._consecutive_rate_limits = 0
        self._consecutive_auth_errors = 0
        self._poll_state = "active" if self._is_active_chat() else "idle"
        self._last_error_text = ""
        if self._risk_hub is not None:
            relax_fn = getattr(self._risk_hub, "maybe_relax_polling_floor", None)
            if callable(relax_fn):
                try:
                    await relax_fn("dm_poll")
                except asyncio.CancelledError:
                    raise
                except Exception:
                    pass
        return committed

    def _is_active_chat(self) -> bool:
        return self._last_activity_mono > 0 and (time.monotonic() - self._last_activity_mono) <= 60.0

    def _next_poll_delay(self) -> float:
        if self._poll_state in ("waiting_runtime", "waiting_login", "no_watched_uids"):
            return min(8.0, self._idle_poll_interval())
        if self._poll_state == "rate_limited":
            base = max(30.0, self._idle_poll_interval())
        elif self._consecutive_rate_limits > 0 or self._consecutive_auth_errors > 0:
            base = max(15.0, self._idle_poll_interval())
        else:
            base = self._active_poll_interval() if self._is_active_chat() else self._idle_poll_interval()
        if self._risk_hub is not None:
            eff_fn = getattr(self._risk_hub, "effective_poll_interval", None)
            if callable(eff_fn):
                try:
                    return float(eff_fn("dm_poll", base))
                except Exception:
                    pass
        return base

    async def run(self) -> None:
        """Long-running adaptive Bilibili DM polling loop (zero browser!)."""
        self._shutting_down = False
        self._stop_event.clear()
        self.status = PlatformStatus.RUNNING
        logger.info("BilibiliPlatformAdapter[%s] started (pure HTTP)", self.meta().id)

        try:
            while not self._stop_event.is_set():
                try:
                    await self.poll_once()
                except AuthExpiredError as exc:
                    self._handle_poll_auth_expired(exc)
                    if self._risk_hub is not None:
                        rep_fn = getattr(self._risk_hub, "record_risk_event", None)
                        if callable(rep_fn):
                            try:
                                await rep_fn("bili_dm_poll", -101, detail=str(exc), channel="dm_poll")
                            except asyncio.CancelledError:
                                raise
                            except Exception:
                                pass
                except RateLimitError as exc:
                    self._handle_poll_rate_limit(exc)
                    if self._risk_hub is not None:
                        rep_fn = getattr(self._risk_hub, "record_risk_event", None)
                        if callable(rep_fn):
                            try:
                                await rep_fn("bili_dm_poll", -412, detail=str(exc), channel="dm_poll")
                            except asyncio.CancelledError:
                                raise
                            except Exception:
                                pass
                except asyncio.CancelledError:
                    raise
                except (BilibiliTransportError, Exception) as exc:
                    self._last_error_text = str(exc)
                    logger.warning("Bilibili DM poll iteration error: %s", exc)

                delay = self._next_poll_delay()
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=delay)
                    break
                except asyncio.TimeoutError:
                    continue
        except asyncio.CancelledError:
            raise
        finally:
            self._shutting_down = True
            self.status = PlatformStatus.STOPPED
            logger.info("BilibiliPlatformAdapter[%s] stopped", self.meta().id)

    async def terminate(self) -> None:
        self._shutting_down = True
        self._stop_event.set()
        self.status = PlatformStatus.STOPPED
        global _ACTIVE_BILI_ADAPTER
        if _ACTIVE_BILI_ADAPTER is self:
            _ACTIVE_BILI_ADAPTER = None

    async def send_by_session(
        self,
        session: Any,
        message_chain: MessageChain,
    ) -> None:
        """Send outbound text/image bubbles to Bilibili DM with multi-bubble pacing.

        Raises `BilibiliTransportError` when unhealthy, invalid target UID, or delivery
        fails so `private_companion` never falsely marks an undelivered message as delivered.
        """
        dm_client = self._dm_client
        if self._risk_hub is not None:
            ro_fn = getattr(self._risk_hub, "is_emergency_read_only", None)
            if callable(ro_fn):
                ro_on, ro_reason = ro_fn()
                if ro_on:
                    raise BilibiliTransportError(
                        f"Bilibili emergency read-only mode blocked DM send: {ro_reason}"
                    )
        if dm_client is None or not self.is_client_healthy():
            reason_bits = [
                f"dm_client={dm_client is not None}",
                f"shutting_down={self._is_shutting_down()}",
                f"auth_bound={self._auth is not None}",
                f"logged_in={bool(self._auth and self._auth.is_logged_in())}",
                f"auth_expired={self._auth_expired}",
                f"rate_limited={self.is_rate_limited()}",
            ]
            raise BilibiliTransportError(
                f"Bilibili DM client is not logged in or healthy ({', '.join(reason_bits)})"
            )

        session_id = str(getattr(session, "session_id", "") or "").strip()
        if not session_id or not session_id.isdigit():
            raise BilibiliTransportError(
                f"Invalid Bilibili target session_id (expected numeric UID): {session_id!r}"
            )

        chain_items = list(getattr(message_chain, "chain", ()) or ())
        if not chain_items:
            return

        deliverables: list[tuple[str, Any]] = []
        pending_text: list[str] = []

        def _flush_text() -> None:
            if pending_text:
                joined = "".join(pending_text).strip()
                pending_text.clear()
                if joined:
                    for piece in chunk_bili_dm_text(joined, max_chars=500):
                        deliverables.append(("text", piece))

        for comp in chain_items:
            if _is_plain_component(comp):
                t = str(getattr(comp, "text", "") or "")
                if t:
                    pending_text.append(t)
            elif _is_image_component(comp):
                _flush_text()
                deliverables.append(("image", comp))
            elif _is_droppable_component(comp):
                # Gracefully drop Record / Poke / At / Reply on Bilibili Web DM
                continue
            else:
                fallback_txt = getattr(comp, "text", None)
                if isinstance(fallback_txt, str) and fallback_txt.strip():
                    pending_text.append(fallback_txt)

        _flush_text()
        if not deliverables:
            return

        lo_delay, hi_delay = self._bubble_delay_bounds()
        async with self._send_lock:
            for kind, item in deliverables:
                if self._last_send_mono > 0 and lo_delay > 0:
                    elapsed = time.monotonic() - self._last_send_mono
                    target_gap = random.uniform(lo_delay, hi_delay)
                    if elapsed < target_gap:
                        await asyncio.sleep(target_gap - elapsed)

                try:
                    if kind == "text":
                        keys = await dm_client.send_text(
                            session_id, item, inter_bubble_sleep=False
                        )
                        if not keys:
                            raise BilibiliTransportError(
                                f"Bilibili DM text delivery returned no msg_key for UID {session_id}"
                            )
                    elif kind == "image":
                        payload = await _extract_image_payload(item)
                        if payload is None:
                            raise BilibiliTransportError(
                                f"Bilibili DM image payload could not be decoded for UID {session_id}"
                            )
                        msg_key = await dm_client.send_image(session_id, payload)
                        if not msg_key:
                            raise BilibiliTransportError(
                                f"Bilibili DM image delivery failed for UID {session_id}"
                            )
                except AuthExpiredError:
                    self._auth_expired = True
                    self._last_error_text = "Bilibili DM auth expired during send"
                    raise
                except RateLimitError as exc:
                    self._consecutive_rate_limits = max(2, self._consecutive_rate_limits + 1)
                    cooldown = self._compute_rate_limit_backoff_s()
                    self._rate_limited_until = time.monotonic() + cooldown
                    self._poll_state = "rate_limited"
                    self._last_error_text = str(exc)
                    raise

                now_mono = time.monotonic()
                self._last_send_mono = now_mono
                self._last_activity_mono = now_mono

        if _HAS_ASTRBOT:
            try:
                await super().send_by_session(session, message_chain)
            except Exception:
                pass

    def status_snapshot(self) -> dict[str, Any]:
        return {
            "platform_id": self.meta().id,
            "platform_name": self.meta().name,
            "status": getattr(self.status, "value", str(self.status)),
            "poll_state": self._poll_state,
            "client_healthy": self.is_client_healthy(),
            "watched_uids": self.get_watched_uids(),
            "active_poll_seconds": self._active_poll_interval(),
            "idle_poll_seconds": self._idle_poll_interval(),
            "mapped_peers_count": len(self._peer_nicknames),
            "rate_limited": self.is_rate_limited(),
            "last_error": self._last_error_text,
        }
