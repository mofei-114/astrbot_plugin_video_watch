"""Focused unit tests for Issues #46 & #47 across bridge, role_gate, and proactive."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import sys
import types
from typing import Any

import pytest

from video_watch.companion.bridge import (
    PRIVATE_COMPANION_MAIN_MODULE,
    CompanionBridge,
    CompanionBridgeConfig,
    ShareOutcome,
)
from video_watch.companion.proactive import (
    BrowseRunResult,
    ProactiveBrowseOrchestrator,
    ProactiveConfig,
)
from video_watch.companion.role_gate import (
    RoleBrowseDecision,
    RoleBrowseGate,
    RoleContextSnapshot,
    RoleGateConfig,
    build_role_gate_prompts,
    classify_share_block_source,
    format_share_block_reason,
    parse_role_gate_response,
)
from video_watch.models import (
    BrowseCandidate,
    VideoAuthor,
    VideoDigest,
    VideoMedia,
    WatchConfig,
)


# ---------------------------------------------------------------------------
# Shared test doubles (strictly synthetic IDs, zero PII)
# ---------------------------------------------------------------------------


class _FakeLLMResp:
    def __init__(self, text: str) -> None:
        self.completion_text = text


class _FakeContext:
    def __init__(self, responses: list[str] | None = None) -> None:
        self._responses = list(responses or [])
        self.calls: list[dict[str, Any]] = []

    def get_using_provider(self) -> Any:
        return types.SimpleNamespace(meta=lambda: types.SimpleNamespace(id="mock_chat_provider"))

    def get_all_providers(self) -> list[Any]:
        return [self.get_using_provider()]

    async def llm_generate(
        self,
        *,
        chat_provider_id: str,
        prompt: str,
        system_prompt: str = "",
        **_kwargs: Any,
    ) -> _FakeLLMResp:
        self.calls.append(
            {
                "provider_id": chat_provider_id,
                "prompt": prompt,
                "system_prompt": system_prompt,
            }
        )
        text = self._responses.pop(0) if self._responses else ""
        return _FakeLLMResp(text)


def _mount_fake_pc(monkeypatch: pytest.MonkeyPatch, api_obj: Any) -> None:
    mod = types.ModuleType(PRIVATE_COMPANION_MAIN_MODULE)
    mod.get_private_companion_api = lambda: api_obj  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, PRIVATE_COMPANION_MAIN_MODULE, mod)


def _clear_fake_pc(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delitem(sys.modules, PRIVATE_COMPANION_MAIN_MODULE, raising=False)


def _make_target_triple(
    *,
    scope_kind: str = "private",
    denied: bool = False,
) -> tuple[Any, Any, Any]:
    scope = types.SimpleNamespace(kind=scope_kind, platform="qq_main", native_scope_id="owner_1")
    target_ctx = types.SimpleNamespace(scope=scope)
    proactive = types.SimpleNamespace(proactive_denied=lambda _ctx, _at=None: denied)
    application = types.SimpleNamespace(proactive=proactive)
    return object(), application, target_ctx


def _sample_bili_digest(
    bvid: str = "BV1testAlpha1",
    *,
    title: str = "猫咪深夜拆快递全过程",
    author: str = "橘猫观察员",
    self_score: float | None = 8.4,
    mode_used: str = "keyframes",
    summary: str = "一只橘猫对着刚到的纸箱研究半天，最后自己钻进去睡着了。",
    impression: str = "橘猫钻箱子那段太治愈了，越看越想笑。",
    taste_reason: str = "画面轻松治愈，节奏刚好",
    persona_affinity: str = "like",
    is_pure_ad: bool = False,
) -> VideoDigest:
    base_bvid = bvid.split(":p", 1)[0]
    return VideoDigest(
        platform="bilibili",
        media_id=bvid,
        media_key=f"bilibili:{bvid}",
        media_type="video",
        title_or_desc=title,
        author_name=author,
        share_url=f"https://www.bilibili.com/video/{base_bvid}",
        duration_s=95.0,
        summary=summary,
        visual_highlights=["橘猫歪头盯纸箱", "钻进纸箱只露尾巴"],
        spoken_points=["这箱子比猫窝还香"],
        mode_used=mode_used,
        confidence="high",
        impression=impression,
        self_score=self_score,
        taste_reason=taste_reason,
        persona_affinity=persona_affinity,
        is_pure_ad=is_pure_ad,
    )


class _FakeWatchStore:
    """In-memory store implementing existing + locked #46/#47 contract methods."""

    def __init__(self) -> None:
        self.watches_today = 0
        self.shares_today = 0
        self.shared_keys: list[str] = []
        self.comment_verifications: list[dict[str, Any]] = []
        self.pending_reconcile: dict[str, dict[str, Any]] = {}
        self.watched_rows: dict[str, dict[str, Any]] = {}
        self.skipped_keys: list[str] = []

    def add_watched(
        self,
        digest: VideoDigest,
        *,
        state: str = "watched",
        watched_at: float = 1_800_000_000.0,
        share_count: int = 0,
    ) -> None:
        base_bvid = digest.media_id.split(":p", 1)[0]
        row = {
            "media_key": digest.media_key,
            "media_id": digest.media_id,
            "base_bvid": base_bvid,
            "title": digest.title_or_desc,
            "author_name": digest.author_name,
            "share_url": digest.share_url,
            "self_score": digest.self_score,
            "mode_used": digest.mode_used,
            "digest_dict": digest.to_dict(),
            "watched_at": watched_at,
            "updated_at": watched_at,
            "share_count": share_count,
            "shared_at": watched_at if share_count > 0 else None,
            "state": state,
        }
        self.watched_rows[digest.media_key] = row

    async def get_daily_usage(self) -> dict[str, int]:
        return {"watches": self.watches_today, "shares": self.shares_today}

    async def increment_usage(self, *, watches: int = 0, shares: int = 0) -> None:
        self.watches_today += watches
        self.shares_today += shares

    async def is_duplicate(self, media_key: str, *, content_hash: str = "") -> tuple[bool, str]:
        return False, ""

    async def is_circuit_open(self, _name: str) -> tuple[bool, str, float]:
        return False, "", 0.0

    async def open_circuit(self, _name: str, _reason: str, *, cooldown_seconds: int = 60) -> None:
        return None

    async def record_discovered(self, _media_key: str, **_kwargs: Any) -> None:
        return None

    async def mark_failed(self, _media_key: str, **_kwargs: Any) -> None:
        return None

    async def mark_skipped(self, media_key: str, **_kwargs: Any) -> None:
        self.skipped_keys.append(media_key)

    async def mark_shared(self, media_key: str, **_kwargs: Any) -> None:
        self.shared_keys.append(media_key)
        if media_key in self.watched_rows:
            self.watched_rows[media_key]["share_count"] += 1
            self.watched_rows[media_key]["state"] = "shared"

    async def upsert_comment_verification(self, record: dict[str, Any]) -> None:
        self.comment_verifications.append(dict(record))

    async def count_comment_verifications_today(self) -> int:
        return len(self.comment_verifications)

    async def record_bili_comment_at_pending_reconcile(
        self,
        *,
        bvid: str,
        oid: int = 0,
        owner_mid: str = "",
        comment_prefix: str = "",
        reason: str = "uncertain_post_outcome",
        ttl_seconds: float = 172_800.0,
    ) -> dict[str, Any]:
        base = bvid.split(":p", 1)[0]
        entry = {
            "bvid": base,
            "oid": oid,
            "owner_mid": owner_mid,
            "comment_prefix": comment_prefix,
            "reason": reason,
            "ttl_seconds": ttl_seconds,
        }
        self.pending_reconcile[base] = entry
        return entry

    async def get_bili_comment_at_pending_reconcile_map(
        self, *, ttl_seconds: float = 172_800.0
    ) -> dict[str, dict[str, Any]]:
        return dict(self.pending_reconcile)

    async def clear_bili_comment_at_pending_reconcile(self, bvid: str) -> bool:
        base = bvid.split(":p", 1)[0]
        return self.pending_reconcile.pop(base, None) is not None

    async def count_bili_comment_at_today(
        self, *, tz_name: str = "Asia/Shanghai", include_pending_reconcile: bool = True
    ) -> int:
        total = len(self.comment_verifications)
        if include_pending_reconcile:
            total += len(self.pending_reconcile)
        return total

    async def get_bili_comment_at_status(
        self, bvid_or_media_key: str, *, owner_mid: str = ""
    ) -> dict[str, Any]:
        raw = str(bvid_or_media_key or "").strip()
        if raw.startswith("bilibili:"):
            raw = raw.split(":", 1)[1]
        base = raw.split(":p", 1)[0]
        commented = None
        for rec in reversed(self.comment_verifications):
            if str(rec.get("bvid", "")).split(":p", 1)[0] == base:
                if not owner_mid or str(rec.get("owner_mid", "")) == owner_mid:
                    commented = rec
                    break
        row = self.watched_rows.get(f"bilibili:{base}") or self.watched_rows.get(bvid_or_media_key)
        share_cnt = int((row or {}).get("share_count", 0))
        return {
            "base_bvid": base,
            "already_commented": commented is not None,
            "pending_reconcile": base in self.pending_reconcile,
            "already_shared": share_cnt > 0,
            "rpid": int((commented or {}).get("rpid", 0)),
            "verification_status": str((commented or {}).get("status", "")),
            "shared_at": (row or {}).get("shared_at"),
            "share_count": share_cnt,
        }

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
        out: list[dict[str, Any]] = []
        for row in self.watched_rows.values():
            if row.get("state") not in ("watched", "shared"):
                continue
            if exclude_shared and int(row.get("share_count", 0)) > 0:
                continue
            if not include_metadata_only and row.get("mode_used") == "metadata_only":
                continue
            sc = row.get("self_score")
            if sc is None or float(sc) < float(min_score):
                continue
            if exclude_commented:
                st = await self.get_bili_comment_at_status(row["base_bvid"], owner_mid=owner_mid)
                if st["already_commented"] or st["pending_reconcile"]:
                    continue
            out.append(dict(row))
        out.sort(key=lambda r: (float(r.get("self_score") or 0.0), float(r.get("watched_at") or 0.0)), reverse=True)
        return out[:limit]

    async def find_watched_bili_video(self, query: str) -> dict[str, Any] | None:
        q = str(query or "").strip()
        if not q:
            return None
        for row in self.watched_rows.values():
            if (
                q == row["media_key"]
                or q == row["media_id"]
                or q == row["base_bvid"]
                or row["base_bvid"] in q
                or q.lower() in str(row.get("title", "")).lower()
            ):
                return dict(row)
        return None


class _FakeBiliHttpClient:
    def __init__(self, *, aid_by_bvid: dict[str, int] | None = None, cands: list[BrowseCandidate] | None = None) -> None:
        self.aid_by_bvid = dict(aid_by_bvid or {})
        self.cands = list(cands or [])
        self.fetch_media_calls: list[str] = []
        self.search_calls: list[str] = []
        self.rcmd_calls: int = 0

    async def fetch_media(self, ref: str, **_kwargs: Any) -> VideoMedia:
        self.fetch_media_calls.append(ref)
        aid = self.aid_by_bvid.get(ref, 991234)
        return VideoMedia(
            platform="bilibili",
            media_id=ref,
            bvid=ref,
            aid=aid,
            title="B站测试视频",
            author=VideoAuthor(uid="10086", nickname="UP测试"),
        )

    async def search_videos(self, keyword: str, *, limit: int = 5) -> list[BrowseCandidate]:
        self.search_calls.append(keyword)
        return self.cands[:limit]

    async def fetch_home_rcmd(self, *, limit: int = 5, fresh_idx: int = 1) -> list[BrowseCandidate]:
        self.rcmd_calls += 1
        return self.cands[:limit]

    async def fetch_popular(self, *, limit: int = 5) -> list[BrowseCandidate]:
        return self.cands[:limit]


class _FakeBiliCommentClient:
    def __init__(self, *, logged_in: bool = True, post_result: dict[str, Any] | None = None) -> None:
        self.auth = types.SimpleNamespace(is_logged_in=lambda: logged_in)
        self.post_result = dict(
            post_result
            if post_result is not None
            else {
                "ok": True,
                "rpid": 778899,
                "code": 0,
                "status": "posted",
                "uncertain": False,
                "at_verified_in_response": True,
            }
        )
        self.posts: list[dict[str, Any]] = []

    async def post_video_comment(self, **kwargs: Any) -> dict[str, Any]:
        self.posts.append(dict(kwargs))
        return dict(self.post_result)


class _FakeCommentVerifier:
    def __init__(self) -> None:
        self.scheduled: list[dict[str, Any]] = []

    def schedule_verification(self, **kwargs: Any) -> None:
        self.scheduled.append(dict(kwargs))


class _FakeDouyinHttpTransport:
    def __init__(self) -> None:
        self.hot_calls = 0

    async def fetch_hot_search(self, *, limit: int = 10) -> list[Any]:
        self.hot_calls += 1
        return []


class _FakeDouyinBrowserTransport:
    def __init__(self, cands: list[BrowseCandidate] | None = None) -> None:
        self.cands = list(cands or [])
        self.search_calls: list[str] = []
        self.feed_calls = 0

    async def search_videos(self, keyword: str, *, limit: int = 5) -> list[BrowseCandidate]:
        self.search_calls.append(keyword)
        return self.cands[:limit]

    async def browse_feed(self, *, limit: int = 5) -> list[BrowseCandidate]:
        self.feed_calls += 1
        return self.cands[:limit]


class _FakeWatchService:
    def __init__(self, digest_by_key: dict[str, VideoDigest] | None = None) -> None:
        self.digest_by_key = dict(digest_by_key or {})
        self.watched: list[str] = []
        self.context = _FakeContext()

    async def watch_media(self, media: VideoMedia, **_kwargs: Any) -> Any:
        self.watched.append(media.media_key)
        d = self.digest_by_key.get(media.media_key) or _sample_bili_digest(media.media_id)
        return types.SimpleNamespace(digest=d, media=media)

    async def watch_ref(self, ref: str, **_kwargs: Any) -> Any:
        self.watched.append(ref)
        for d in self.digest_by_key.values():
            if d.media_id == ref or d.media_key == ref:
                return types.SimpleNamespace(digest=d, media=None)
        return types.SimpleNamespace(digest=_sample_bili_digest(), media=None)


# ===========================================================================
# 1. bridge.verify_private_owner_access (Fail-Closed Authorization)
# ===========================================================================


def test_verify_private_owner_access_rejects_non_private_always(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_api = types.SimpleNamespace(
        mobile_core_pairing_candidates=lambda: ["u_owner_1"],
        mobile_pairing_candidates=lambda: ["u_owner_1"],
    )
    _mount_fake_pc(monkeypatch, fake_api)
    bridge = CompanionBridge(_FakeContext(), CompanionBridgeConfig())

    assert bridge.verify_private_owner_access(
        sender_id="u_owner_1", umo="qq:FriendMessage:u_owner_1", is_private=False, is_admin=True
    ) == (False, "private_chat_required")
    assert bridge.verify_private_owner_access(
        sender_id="u_owner_1", umo="qq:GroupMessage:g_999", is_private=True, is_admin=True
    ) == (False, "private_chat_required")
    assert bridge.verify_private_owner_access(
        sender_id="u_owner_1", umo="discord:GuildMessage:ch_1", is_private=True, is_admin=True
    ) == (False, "private_chat_required")
    assert bridge.verify_private_owner_access(
        sender_id="u_owner_1", umo="discord:guild:g_1", is_private=True, is_admin=True
    ) == (False, "private_chat_required")
    assert bridge.verify_private_owner_access(
        sender_id="u_owner_1", umo="slack:channel:c_1", is_private=True, is_admin=True
    ) == (False, "private_chat_required")


def test_verify_private_owner_access_with_companion_core_and_explicit_targets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    triples = {
        "u_core": _make_target_triple(scope_kind="private", denied=False),
        "u_explicit_ok": _make_target_triple(scope_kind="private", denied=False),
        "u_explicit_denied": _make_target_triple(scope_kind="private", denied=True),
        "u_stranger": _make_target_triple(scope_kind="private", denied=True),
    }
    fake_api = types.SimpleNamespace(
        mobile_core_pairing_candidates=lambda: ["u_core"],
        mobile_pairing_candidates=lambda: list(triples.keys()),
        mobile_target_context=lambda uid: triples.get(uid),
    )
    _mount_fake_pc(monkeypatch, fake_api)

    # Default (no explicit target_user_ids): ONLY CORE allowed
    bridge_default = CompanionBridge(_FakeContext(), CompanionBridgeConfig())
    assert bridge_default.verify_private_owner_access(
        sender_id="u_core", umo="qq:FriendMessage:u_core", is_private=True
    ) == (True, "companion_core_owner")
    assert bridge_default.verify_private_owner_access(
        sender_id="u_explicit_ok", umo="qq:FriendMessage:u_explicit_ok", is_private=True
    ) == (False, "not_authorized_owner")
    assert bridge_default.verify_private_owner_access(
        sender_id="u_stranger", umo="qq:FriendMessage:u_stranger", is_private=True, is_admin=True
    ) == (False, "not_authorized_owner")

    # Explicit target_user_ids: CORE allowed, authorized explicit allowed, denied explicit REJECTED
    bridge_explicit = CompanionBridge(
        _FakeContext(),
        CompanionBridgeConfig(target_user_ids=("u_explicit_ok", "u_explicit_denied")),
    )
    assert bridge_explicit.verify_private_owner_access(
        sender_id="u_core", umo="qq:FriendMessage:u_core", is_private=True
    ) == (True, "companion_core_owner")
    assert bridge_explicit.verify_private_owner_access(
        sender_id="u_explicit_ok", umo="qq:FriendMessage:u_explicit_ok", is_private=True
    ) == (True, "explicit_authorized_target")
    assert bridge_explicit.verify_private_owner_access(
        sender_id="u_explicit_denied", umo="qq:FriendMessage:u_explicit_denied", is_private=True
    ) == (False, "not_authorized_owner")


def test_verify_private_owner_access_legacy_pc_without_core_method(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    triples = {
        "u_auth": _make_target_triple(scope_kind="private", denied=False),
        "u_denied": _make_target_triple(scope_kind="private", denied=True),
    }
    fake_api = types.SimpleNamespace(
        mobile_pairing_candidates=lambda: ["u_auth", "u_denied"],
        mobile_target_context=lambda uid: triples.get(uid),
    )
    _mount_fake_pc(monkeypatch, fake_api)
    bridge = CompanionBridge(_FakeContext(), CompanionBridgeConfig())

    assert bridge.verify_private_owner_access(
        sender_id="u_auth", umo="qq:FriendMessage:u_auth", is_private=True
    ) == (True, "companion_authorized_target")
    assert bridge.verify_private_owner_access(
        sender_id="u_denied", umo="qq:FriendMessage:u_denied", is_private=True
    ) == (False, "not_authorized_owner")


def test_verify_private_owner_access_standalone_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_fake_pc(monkeypatch)

    # Configured standalone owner via UMO / target_user_ids
    bridge_cfg = CompanionBridge(
        _FakeContext(),
        CompanionBridgeConfig(
            standalone_fallback_umos=("qq:FriendMessage:u_solo_1", "qq:GroupMessage:g_bad")
        ),
    )
    assert bridge_cfg.verify_private_owner_access(
        sender_id="u_solo_1", umo="qq:FriendMessage:u_solo_1", is_private=True
    ) == (True, "standalone_configured_owner")
    assert bridge_cfg.verify_private_owner_access(
        sender_id="u_other", umo="qq:FriendMessage:u_other", is_private=True, is_admin=True
    ) == (False, "not_authorized_owner")

    # Unconfigured standalone: admin only, non-admin fail-closed
    bridge_bare = CompanionBridge(_FakeContext(), CompanionBridgeConfig())
    assert bridge_bare.verify_private_owner_access(
        sender_id="u_admin", umo="qq:FriendMessage:u_admin", is_private=True, is_admin=True
    ) == (True, "standalone_admin")
    assert bridge_bare.verify_private_owner_access(
        sender_id="u_guest", umo="qq:FriendMessage:u_guest", is_private=True, is_admin=False
    ) == (False, "owner_binding_required")


# ===========================================================================
# 2. role_gate: Budget Reason Distinction, ignore_foreground_busy, ignore_companion_qq_budget
# ===========================================================================


def test_role_gate_budget_reason_distinction_and_misstatement_guard() -> None:
    snap = RoleContextSnapshot(
        companion_connected=True,
        local_time={"iso": "2026-12-21T16:00+08:00", "hour": 16, "period": "下午"},
        role_state={"state": "saved", "age_minutes": 10, "mood": "轻松", "busy": "空闲"},
        chat_context={
            "foreground_busy": False,
            "proactive_denied": False,
            "quiet_hours_active": False,
            "unanswered_paused": False,
            "companion_daily_used": 10,
            "companion_daily_limit": 10,
            "share_channel_available": False,
        },
    )

    ok_qq, reason_qq = snap.is_share_channel_available(share_quota_remaining=None)
    assert ok_qq is False
    assert reason_qq == "companion_daily_budget_reached"
    assert classify_share_block_source(reason_qq) == "companion_proactive_budget"
    assert "陪伴插件 24h 主动联系预算已满" in format_share_block_reason(reason_qq)

    # Ignoring PC QQ budget (e.g. for Bilibili comment @) allows sharing when VW quota is unlimited
    ok_bili, reason_bili = snap.is_share_channel_available(
        share_quota_remaining=None, ignore_companion_qq_budget=True
    )
    assert ok_bili is True
    assert reason_bili == ""

    # Ignoring PC QQ budget STILL enforces video_watch daily_share_limit == 0
    ok_vw_cap, reason_vw_cap = snap.is_share_channel_available(
        share_quota_remaining=0, ignore_companion_qq_budget=True
    )
    assert ok_vw_cap is False
    assert reason_vw_cap == "video_watch_daily_share_cap_reached"
    assert classify_share_block_source(reason_vw_cap) == "video_watch_share_cap"
    assert "视频插件今日分享次数已达上限" in format_share_block_reason(reason_vw_cap)

    # Prompt carries source + label + unlimited flag, and parser fixes misleading LLM text
    cfg = RoleGateConfig(allow_silent_browse=True)
    sys_p, user_p = build_role_gate_prompts(
        snap,
        cfg,
        share_channel_available=False,
        share_block_reason="companion_daily_budget_reached",
        share_quota_remaining=None,
    )
    assert "companion_daily_budget_reached" in sys_p
    assert "陪伴插件 24h 主动联系预算已满" in sys_p
    assert '"share_block_source":"companion_proactive_budget"' in user_p
    assert '"video_watch_share_quota_unlimited":true' in user_p

    misleading_raw = json.dumps(
        {
            "allow_browse": True,
            "allow_share": False,
            "share_count_hint": 0,
            "reason": "今日分享额度已用完，先自己静默刷一会儿",
            "suggested_recheck_minutes": 60,
            "mood_keywords": ["猫猫"],
            "platform_preference": "bilibili",
        },
        ensure_ascii=False,
    )
    dec = parse_role_gate_response(
        misleading_raw,
        cfg,
        share_channel_available=False,
        share_block_reason="companion_daily_budget_reached",
    )
    assert dec.share_block_reason == "companion_daily_budget_reached"
    assert "今日分享额度已用完" not in dec.reason
    assert "陪伴插件 24h 主动联系预算已满" in dec.reason


@pytest.mark.asyncio
async def test_role_gate_ignore_foreground_busy_and_ignore_pc_budget() -> None:
    snap = RoleContextSnapshot(
        companion_connected=True,
        local_time={"iso": "2026-12-21T16:00+08:00", "hour": 16, "period": "下午"},
        role_state={"state": "saved", "age_minutes": 5, "mood": "开心", "busy": "空闲"},
        chat_context={
            "foreground_busy": True,
            "proactive_denied": False,
            "quiet_hours_active": False,
            "unanswered_paused": False,
            "companion_daily_used": 10,
            "companion_daily_limit": 10,
            "share_channel_available": False,
        },
    )

    class _SnapBridge:
        def __init__(self, cur_snap: RoleContextSnapshot) -> None:
            self.cur_snap = cur_snap
            self.context = _FakeContext()

        async def collect_role_context_snapshot(self, **_kwargs: Any) -> RoleContextSnapshot:
            return self.cur_snap

        async def resolve_judge_provider_id_async(self, **_kwargs: Any) -> str:
            return "mock_judge"

        def discover_api(self) -> tuple[Any, str, str]:
            return object(), "test", "7.5.8"

    ctx = _FakeContext(
        [
            json.dumps(
                {
                    "allow_browse": True,
                    "allow_share": True,
                    "share_count_hint": 1,
                    "reason": "下午清闲可以分享",
                    "suggested_recheck_minutes": 60,
                    "mood_keywords": ["萌宠"],
                    "platform_preference": "bilibili",
                },
                ensure_ascii=False,
            )
        ]
    )
    bridge = _SnapBridge(snap)
    gate = RoleBrowseGate(
        bridge=bridge,  # type: ignore[arg-type]
        context=ctx,
        config=RoleGateConfig(gate_mode="auto", allow_silent_browse=False),
    )

    # Normal background tick: Tier 0 blocked by foreground_busy
    dec_bg = await gate.evaluate(share_quota_remaining=None)
    assert dec_bg.allow_browse is False
    assert dec_bg.tier == "tier0"
    assert len(ctx.calls) == 0

    # Chat tool ignoring foreground_busy ONLY (still respects PC QQ budget -> Tier 0 clear Chinese reason)
    dec_pc_budget = await gate.evaluate(
        share_quota_remaining=None,
        ignore_foreground_busy=True,
        ignore_companion_qq_budget=False,
    )
    assert dec_pc_budget.allow_browse is False
    assert dec_pc_budget.tier == "tier0"
    assert dec_pc_budget.share_block_reason == "companion_daily_budget_reached"
    assert "陪伴插件 24h 主动联系预算已满" in dec_pc_budget.reason
    assert len(ctx.calls) == 0

    # Chat tool for Bilibili comment @ ignoring BOTH foreground_busy AND PC QQ budget -> passes!
    dec_bili = await gate.evaluate(
        share_quota_remaining=None,
        ignore_foreground_busy=True,
        ignore_companion_qq_budget=True,
    )
    assert dec_bili.allow_browse is True
    assert dec_bili.allow_share is True
    assert dec_bili.tier == "tier1_llm"
    assert len(ctx.calls) == 1

    # Sleep execution ALWAYS hard-blocks at Tier 0 even with ignore_foreground_busy=True & ignore_companion_qq_budget=True
    bridge.cur_snap = RoleContextSnapshot(
        companion_connected=True,
        local_time={"iso": "2026-12-21T02:00+08:00", "hour": 2, "period": "凌晨"},
        sleep_execution={"state": "sleeping"},
        chat_context={"foreground_busy": True, "share_channel_available": True},
    )
    dec_sleep = await gate.evaluate(
        share_quota_remaining=None,
        ignore_foreground_busy=True,
        ignore_companion_qq_budget=True,
    )
    assert dec_sleep.allow_browse is False
    assert dec_sleep.allow_share is False
    assert dec_sleep.tier == "tier0"


# ===========================================================================
# 3. ProactiveBrowseOrchestrator.run_once (#47 — video_proactive_browse)
# ===========================================================================


def _build_orchestrator(
    *,
    store: _FakeWatchStore | None = None,
    pcfg: ProactiveConfig | None = None,
    bili_http: _FakeBiliHttpClient | None = None,
    bili_comment: _FakeBiliCommentClient | None = None,
    dy_http: _FakeDouyinHttpTransport | None = None,
    dy_browser: _FakeDouyinBrowserTransport | None = None,
    watch_svc: _FakeWatchService | None = None,
    role_gate: Any = None,
    bridge: Any = None,
    clock_box: list[float] | None = None,
) -> ProactiveBrowseOrchestrator:
    st = store or _FakeWatchStore()
    cfg = pcfg or ProactiveConfig(
        browse_platforms=("douyin", "bilibili"),
        browse_sources=("rcmd", "feed"),
        min_gap_seconds=60,
        daily_watch_limit=20,
        daily_share_limit=5,
        qq_share_mode="message_only",
        bilibili_qq_share_mode="link_only",
        bilibili_share_mode="off",
        douyin_share_mode="off",
        allow_silent_browse=True,
        record_watch_to_companion=False,
    )
    now_box = clock_box if clock_box is not None else [1000.0]

    class _StubBridge:
        def __init__(self) -> None:
            self.context = _FakeContext()
            self.cooldown_checks: int = 0
            self.in_cooldown: bool = False
            self.submitted: list[VideoDigest] = []

        async def check_proactive_share_cooldown(
            self, *, platform_filter: str | None = None
        ) -> tuple[bool, str]:
            self.cooldown_checks += 1
            if self.in_cooldown:
                return True, "contact_recent_cooldown"
            return False, ""

        async def submit_proactive_share(self, digest: VideoDigest, **_kwargs: Any) -> ShareOutcome:
            self.submitted.append(digest)
            return ShareOutcome(
                accepted=True,
                channel="companion_v2",
                reason="ok",
                delivered_count=1,
            )

        async def resolve_qq_target_umos(self, **_kwargs: Any) -> list[str]:
            return ["qq:FriendMessage:u_owner_1"]

    return ProactiveBrowseOrchestrator(
        http_transport=dy_http if dy_http is not None else _FakeDouyinHttpTransport(),  # type: ignore[arg-type]
        browser_transport=dy_browser,  # type: ignore[arg-type]
        watch_service=watch_svc or _FakeWatchService(),  # type: ignore[arg-type]
        bridge=bridge or _StubBridge(),  # type: ignore[arg-type]
        store=st,  # type: ignore[arg-type]
        watch_config=WatchConfig(browser_enabled=dy_browser is not None),
        proactive_config=cfg,
        bili_http_client=bili_http,  # type: ignore[arg-type]
        bili_comment_client=bili_comment,  # type: ignore[arg-type]
        role_gate=role_gate,
        clock=lambda: now_box[0],
    )


@pytest.mark.asyncio
async def test_run_once_fail_fast_if_busy_and_min_gap_retry_after() -> None:
    now_box = [1000.0]
    bili_cand = BrowseCandidate(
        platform="bilibili",
        media_id="BV1busyTest01",
        title="轻松有趣的动物视频",
        author_name="萌宠日常",
        duration_s=60.0,
        source_channel="bili_rcmd",
    )
    bili_http = _FakeBiliHttpClient(cands=[bili_cand])
    orch = _build_orchestrator(bili_http=bili_http, clock_box=now_box)

    # Hold lock -> fail_fast_if_busy returns already_running immediately without touching state
    orch._last_run_mono = 950.0
    orch._last_status = "shared"
    async with orch._run_lock:
        busy_res = await orch.run_once(fail_fast_if_busy=True, respect_min_gap=True)
    assert busy_res.status == "already_running"
    assert orch._last_run_mono == 950.0
    assert orch._last_status == "shared"
    busy_tool = busy_res.to_tool_dict()
    assert busy_tool["ok"] is False
    assert busy_tool["status"] == "already_running"

    # Now release lock -> respect_min_gap=True with 10s left (950 + 60 - 1000 = 10)
    gap_res = await orch.run_once(respect_min_gap=True)
    assert gap_res.status == "min_gap_throttled"
    assert gap_res.retry_after_seconds == 10
    gap_tool = gap_res.to_tool_dict()
    assert gap_tool["ok"] is False
    assert gap_tool["retry_after_seconds"] == 10
    assert "10" in gap_tool["reason"]


@pytest.mark.asyncio
async def test_run_once_platform_filter_strict_and_unavailable() -> None:
    bili_cand = BrowseCandidate(
        platform="bilibili",
        media_id="BV1onlyBili01",
        title="B站精选机械键盘组装",
        author_name="极客工坊",
        duration_s=90.0,
        source_channel="bili_rcmd",
    )
    dy_cand = BrowseCandidate(
        platform="douyin",
        media_id="7412345678901234567",
        title="抖音热门街头美食",
        author_name="夜市小哥",
        duration_s=35.0,
        source_channel="feed",
    )
    bili_http = _FakeBiliHttpClient(cands=[bili_cand])
    dy_browser = _FakeDouyinBrowserTransport(cands=[dy_cand])
    dy_http = _FakeDouyinHttpTransport()
    digest = _sample_bili_digest("BV1onlyBili01", title="B站精选机械键盘组装", self_score=8.6)
    watch_svc = _FakeWatchService({digest.media_key: digest})

    orch = _build_orchestrator(
        bili_http=bili_http,
        dy_http=dy_http,
        dy_browser=dy_browser,
        watch_svc=watch_svc,
    )

    # Filter strictly to bilibili with channel="none" -> zero Douyin calls, silent watch
    res = await orch.run_once(
        platform_filter="bilibili",
        channel_override="none",
        bypass_role_gate=True,
    )
    assert res.status == "watched_silent"
    assert res.watched_count == 1
    assert res.shared_count == 0
    assert bili_http.rcmd_calls == 1
    assert dy_browser.feed_calls == 0
    assert dy_http.hot_calls == 0

    tool_doc = res.to_tool_dict()
    assert tool_doc["ok"] is True
    assert tool_doc["watched_count"] == 1
    assert tool_doc["shared_count"] == 0
    assert len(tool_doc["items"]) == 1
    item0 = tool_doc["items"][0]
    assert item0["platform"] == "bilibili"
    assert item0["media_key"] == "bilibili:BV1onlyBili01"
    assert item0["title"] == "B站精选机械键盘组装"
    assert item0["self_score"] == pytest.approx(8.6)
    assert item0["shared_channels"] == []

    # Requesting a disabled platform returns platform_unavailable cleanly
    orch_bili_only = _build_orchestrator(
        pcfg=ProactiveConfig(browse_platforms=("bilibili",)),
        bili_http=bili_http,
    )
    unavail = await orch_bili_only.run_once(platform_filter="douyin")
    assert unavail.status == "platform_unavailable"
    assert unavail.to_tool_dict()["ok"] is False

    # Filter strictly to douyin with channel="none" -> zero additional Bilibili calls
    dy_digest = VideoDigest(
        platform="douyin",
        media_id="7412345678901234567",
        media_key="douyin:7412345678901234567",
        title_or_desc="抖音热门街头美食",
        author_name="夜市小哥",
        share_url="https://www.douyin.com/video/7412345678901234567",
        summary="夜市炭烤冷面制作过程",
        impression="看着好香",
        self_score=8.2,
        mode_used="keyframes",
    )
    watch_svc.digest_by_key[dy_digest.media_key] = dy_digest
    res_dy = await orch.run_once(
        platform_filter="douyin",
        channel_override="none",
        bypass_role_gate=True,
    )
    assert res_dy.status == "watched_silent"
    assert res_dy.watched_count == 1
    assert dy_browser.feed_calls == 1
    assert bili_http.rcmd_calls == 1  # unchanged from earlier Bilibili-only run!
    assert res_dy.to_tool_dict()["items"][0]["platform"] == "douyin"


@pytest.mark.asyncio
async def test_run_once_bypass_browse_gate_and_is_background_cooldown_preserved() -> None:
    bili_cand = BrowseCandidate(
        platform="bilibili",
        media_id="BV1gateTest01",
        title="轻松钢琴即兴演奏",
        author_name="白键诗人",
        duration_s=80.0,
        source_channel="bili_rcmd",
    )
    bili_http = _FakeBiliHttpClient(cands=[bili_cand])
    digest = _sample_bili_digest("BV1gateTest01", title="轻松钢琴即兴演奏", self_score=8.8)
    watch_svc = _FakeWatchService({digest.media_key: digest})

    seen_gate_kwargs: list[dict[str, Any]] = []

    class _BlockingBrowseGate:
        async def evaluate(self, **kwargs: Any) -> RoleBrowseDecision:
            seen_gate_kwargs.append(dict(kwargs))
            return RoleBrowseDecision(
                allow_browse=False,
                allow_share=False,
                share_count_hint=0,
                reason="此刻偏累，不太想主动刷视频",
                tier="tier1_llm",
            )

    orch = _build_orchestrator(
        bili_http=bili_http,
        watch_svc=watch_svc,
        role_gate=_BlockingBrowseGate(),
    )

    # Without bypass_browse_gate -> blocked before download
    res_blocked = await orch.run_once(platform_filter="bilibili", is_background=True)
    assert res_blocked.status == "role_gate_blocked"
    assert len(watch_svc.watched) == 0

    # With bypass_browse_gate=True & ignore_foreground_busy=True -> watches silently, keeps allow_share=False!
    res_chat = await orch.run_once(
        platform_filter="bilibili",
        bypass_browse_gate=True,
        ignore_foreground_busy=True,
        is_background=False,
    )
    assert res_chat.status == "watched_silent"
    assert res_chat.watched_count == 1
    assert res_chat.shared_count == 0
    assert seen_gate_kwargs[-1].get("ignore_foreground_busy") is True

    # Baseline preservation: is_background=True STILL checks proactive cooldown before watch!
    orch_cd = _build_orchestrator(bili_http=bili_http, watch_svc=_FakeWatchService({digest.media_key: digest}))
    orch_cd.bridge.in_cooldown = True  # type: ignore[attr-defined]
    res_bg_cd = await orch_cd.run_once(bypass_role_gate=True, is_background=True)
    assert res_bg_cd.status == "share_contact_recent_cooldown"
    assert res_bg_cd.watched_count == 0
    assert orch_cd.bridge.cooldown_checks == 1  # type: ignore[attr-defined]

    # Chat tool (is_background=False) skips pre-watch cooldown precheck
    res_fg = await orch_cd.run_once(
        platform_filter="bilibili",
        channel_override="none",
        bypass_role_gate=True,
        is_background=False,
    )
    assert res_fg.status == "watched_silent"
    assert orch_cd.bridge.cooldown_checks == 1  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_deliver_cross_channel_share_reaches_bili_comment_at_when_dm_off() -> None:
    store = _FakeWatchStore()
    bili_http = _FakeBiliHttpClient(aid_by_bvid={"BV1onlyAt0001": 556677})
    bili_comment = _FakeBiliCommentClient(logged_in=True)
    pcfg = ProactiveConfig(
        qq_share_mode="off",
        bilibili_qq_share_mode="off",
        bilibili_share_mode="off",
        douyin_share_mode="off",
        enable_bili_comment_at_share=True,
        bili_comment_at_owner_mid="12345678",
        bili_comment_at_owner_name="测试主人",
        bili_comment_at_min_score=7.5,
        bili_comment_at_daily_limit=3,
        bili_comment_verify_enabled=False,
    )
    orch = _build_orchestrator(
        store=store,
        pcfg=pcfg,
        bili_http=bili_http,
        bili_comment=bili_comment,
    )

    # High-score video reaches bili_comment_at even though bilibili_share_mode == "off"!
    high_digest = _sample_bili_digest("BV1onlyAt0001", self_score=8.9)
    out = await orch.deliver_cross_channel_share(high_digest, channel_override="bilibili")
    assert out.accepted is True
    assert out.channel == "bili_comment_at"
    assert len(bili_comment.posts) == 1
    assert bili_comment.posts[0]["at_name_to_mid"] == {"测试主人": 12345678}

    # Low-score video when bili_comment_at is the sole channel reports skipped reason (not delivery_failed!)
    low_digest = _sample_bili_digest("BV1lowScore01", self_score=5.0)
    out_low = await orch.deliver_cross_channel_share(low_digest, channel_override="bilibili")
    assert out_low.accepted is False
    assert out_low.skipped_count == 1
    assert out_low.reason == "below_comment_at_min_score"


# ===========================================================================
# 4. comment_at_owner_from_chat & share_via_bili_comment_at (#46)
# ===========================================================================


def _make_comment_at_orch(
    *,
    store: _FakeWatchStore,
    bili_http: _FakeBiliHttpClient | None = None,
    bili_comment: _FakeBiliCommentClient | None = None,
    role_gate: Any = None,
    llm_responses: list[str] | None = None,
    enable: bool = True,
    owner_mid: str = "12345678",
    owner_name: str = "测试主人",
    min_score: float = 7.5,
    at_daily_limit: int = 2,
    vw_daily_share_limit: int = 5,
    verify_enabled: bool = True,
) -> ProactiveBrowseOrchestrator:
    pcfg = ProactiveConfig(
        enable_bili_comment_at_share=enable,
        bili_comment_at_owner_mid=owner_mid,
        bili_comment_at_owner_name=owner_name,
        bili_comment_at_min_score=min_score,
        bili_comment_at_daily_limit=at_daily_limit,
        daily_share_limit=vw_daily_share_limit,
        bili_comment_verify_enabled=verify_enabled,
        record_watch_to_companion=False,
    )
    ctx = _FakeContext(llm_responses)

    class _BridgeWithCtx:
        def __init__(self) -> None:
            self.context = ctx

        async def resolve_judge_provider_id_async(self, **_kwargs: Any) -> str:
            return "mock_copy_provider"

    orch = _build_orchestrator(
        store=store,
        pcfg=pcfg,
        bili_http=bili_http or _FakeBiliHttpClient(),
        bili_comment=bili_comment if bili_comment is not None else _FakeBiliCommentClient(),
        role_gate=role_gate,
        bridge=_BridgeWithCtx(),
    )
    orch.comment_verifier = _FakeCommentVerifier()  # type: ignore[assignment]
    return orch


@pytest.mark.asyncio
async def test_comment_at_owner_auto_pick_llm_copy_dry_run_and_send() -> None:
    store = _FakeWatchStore()
    d_low = _sample_bili_digest("BV1pickLow001", title="普通科普", self_score=7.6)
    d_high = _sample_bili_digest("BV1pickTop002", title="超可爱橘猫拆纸箱", self_score=9.1)
    store.add_watched(d_low, watched_at=1_800_000_010.0)
    store.add_watched(d_high, watched_at=1_800_000_020.0)

    bili_http = _FakeBiliHttpClient(aid_by_bvid={"BV1pickTop002": 445566})
    bili_comment = _FakeBiliCommentClient(logged_in=True)
    orch = _make_comment_at_orch(
        store=store,
        bili_http=bili_http,
        bili_comment=bili_comment,
        llm_responses=[
            "刚看完这只橘猫钻箱子笑死我了，快来看看！",
            "刚看完这只橘猫钻箱子笑死我了，快来看看！",
        ],
    )

    # Dry run: returns preview with all 15 keys, ZERO post, ZERO store mutation
    dry = await orch.comment_at_owner_from_chat(dry_run=True)
    expected_keys = {
        "ok",
        "status",
        "reason",
        "bvid",
        "media_key",
        "title",
        "share_url",
        "self_score",
        "comment_text",
        "rpid",
        "verification_status",
        "pending_reconcile",
        "dry_run",
        "candidates_checked",
        "remaining_daily_quota",
    }
    assert set(dry.keys()) == expected_keys
    assert dry["ok"] is True
    assert dry["status"] == "dry_run"
    assert dry["bvid"] == "BV1pickTop002"
    assert dry["dry_run"] is True
    assert dry["candidates_checked"] == 2
    assert dry["remaining_daily_quota"] == 2
    assert "@测试主人" in dry["comment_text"]
    assert "橘猫钻箱子" in dry["comment_text"]
    assert len(bili_comment.posts) == 0
    assert store.shares_today == 0

    # Real send: posts once, schedules verification, marks shared & increments usage
    sent = await orch.comment_at_owner_from_chat(dry_run=False)
    assert set(sent.keys()) == expected_keys
    assert sent["ok"] is True
    assert sent["status"] == "sent"
    assert sent["bvid"] == "BV1pickTop002"
    assert sent["rpid"] == 778899
    assert sent["verification_status"] == "scheduled"
    assert sent["pending_reconcile"] is False
    assert sent["remaining_daily_quota"] == 1
    assert len(bili_comment.posts) == 1
    assert bili_comment.posts[0]["oid"] == 445566
    assert bili_comment.posts[0]["at_name_to_mid"] == {"测试主人": 12345678}
    assert "bilibili:BV1pickTop002" in store.shared_keys
    assert store.shares_today == 1
    assert len(orch.comment_verifier.scheduled) == 1  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_comment_at_owner_explicit_video_multipage_and_guards() -> None:
    store = _FakeWatchStore()
    d_multi = _sample_bili_digest("BV1multiPage1:p2", title="长教程第二集", self_score=8.5)
    d_meta = _sample_bili_digest(
        "BV1metaOnly01", title="未真看视频", self_score=8.5, mode_used="metadata_only"
    )
    d_low = _sample_bili_digest("BV1tooLow0001", title="一般般", self_score=6.0)
    store.add_watched(d_multi)
    store.add_watched(d_meta)
    store.add_watched(d_low)

    bili_http = _FakeBiliHttpClient(aid_by_bvid={"BV1multiPage1": 334455})
    bili_comment = _FakeBiliCommentClient(logged_in=True)
    orch = _make_comment_at_orch(
        store=store,
        bili_http=bili_http,
        bili_comment=bili_comment,
        verify_enabled=False,
    )

    # Unwatched BV rejected
    r_unwatched = await orch.comment_at_owner_from_chat(video="BV1neverSeen9")
    assert r_unwatched["ok"] is False
    assert r_unwatched["status"] == "video_not_watched"

    # metadata_only / confidence=metadata_only / cacheable=False / pure_ad_skipped / empty-list rejected
    r_meta = await orch.comment_at_owner_from_chat(video="BV1metaOnly01")
    assert r_meta["ok"] is False
    assert r_meta["status"] == "metadata_only_not_supported"

    d_conf_meta = _sample_bili_digest("BV1confMeta01", title="低置信元数据", self_score=8.5)
    d_conf_meta.confidence = "metadata_only"
    store.add_watched(d_conf_meta)
    assert (await orch.comment_at_owner_from_chat(video="BV1confMeta01"))["status"] == "metadata_only_not_supported"

    d_nocache = _sample_bili_digest("BV1noCache001", title="不可缓存记录", self_score=8.5)
    d_nocache.cacheable = False
    store.add_watched(d_nocache)
    assert (await orch.comment_at_owner_from_chat(video="BV1noCache001"))["status"] == "metadata_only_not_supported"

    d_ad_mode = _sample_bili_digest(
        "BV1adMode0001", title="广告跳过模式", self_score=8.5, mode_used="pure_ad_skipped"
    )
    store.add_watched(d_ad_mode)
    assert (await orch.comment_at_owner_from_chat(video="BV1adMode0001"))["status"] == "metadata_only_not_supported"

    d_empty_lists = _sample_bili_digest(
        "BV1emptyLst01", title="空列表壳记录", self_score=8.5, summary=""
    )
    d_empty_lists.visual_highlights = [""]
    d_empty_lists.spoken_points = ["   "]
    store.add_watched(d_empty_lists)
    assert (await orch.comment_at_owner_from_chat(video="BV1emptyLst01"))["status"] == "metadata_only_not_supported"

    # Explicit min_score > 0 still rejects score below threshold on named video
    r_low = await orch.comment_at_owner_from_chat(video="BV1tooLow0001", min_score=8.0)
    assert r_low["ok"] is False
    assert r_low["status"] == "score_below_threshold"

    # Multi-page BV strips `:p2` before fetch_media & uses custom comment override
    r_ok = await orch.comment_at_owner_from_chat(
        video="BV1multiPage1",
        comment="这一节讲得太透彻了，快来看！",
    )
    assert r_ok["ok"] is True
    assert r_ok["status"] == "sent"
    assert r_ok["bvid"] == "BV1multiPage1"
    assert bili_http.fetch_media_calls == ["BV1multiPage1"]
    assert "@测试主人 这一节讲得太透彻了，快来看！" == r_ok["comment_text"]

    # Second attempt on same video blocked by already_commented dedup
    r_dup = await orch.comment_at_owner_from_chat(video="BV1multiPage1")
    assert r_dup["ok"] is False
    assert r_dup["status"] == "already_commented"
    assert len(bili_comment.posts) == 1


@pytest.mark.asyncio
async def test_comment_at_owner_uncertain_post_persists_pending_reconcile_and_blocks_retry() -> None:
    store = _FakeWatchStore()
    d = _sample_bili_digest("BV1uncertain1", title="容易超时的视频", self_score=8.7)
    store.add_watched(d)

    bili_http = _FakeBiliHttpClient(aid_by_bvid={"BV1uncertain1": 771122})
    bili_comment = _FakeBiliCommentClient(
        logged_in=True,
        post_result={
            "ok": False,
            "rpid": 0,
            "code": -1,
            "status": "timeout_uncertain",
            "uncertain": True,
            "error": "read timeout",
        },
    )
    orch = _make_comment_at_orch(
        store=store,
        bili_http=bili_http,
        bili_comment=bili_comment,
    )

    first = await orch.comment_at_owner_from_chat(video="BV1uncertain1")
    assert first["ok"] is False
    assert first["status"] == "pending_reconcile"
    assert first["pending_reconcile"] is True
    assert "BV1uncertain1" in store.pending_reconcile
    assert len(bili_comment.posts) == 1
    assert store.shares_today == 0  # uncertain post did NOT falsely mark shared

    # Immediate second call MUST fail-closed with pending_reconcile and ZERO second POST
    second = await orch.comment_at_owner_from_chat(video="BV1uncertain1")
    assert second["ok"] is False
    assert second["status"] == "pending_reconcile"
    assert second["pending_reconcile"] is True
    assert len(bili_comment.posts) == 1


@pytest.mark.asyncio
async def test_comment_at_owner_quotas_unlimited_login_and_role_gate() -> None:
    store = _FakeWatchStore()
    d = _sample_bili_digest("BV1quotaTest1", self_score=8.8)
    store.add_watched(d)

    # Disabled toggle
    orch_off = _make_comment_at_orch(store=store, enable=False)
    assert (await orch_off.comment_at_owner_from_chat())["status"] == "disabled"

    # Not logged in
    orch_nologin = _make_comment_at_orch(
        store=store,
        bili_comment=_FakeBiliCommentClient(logged_in=False),
    )
    assert (await orch_nologin.comment_at_owner_from_chat())["status"] == "not_logged_in"

    # VW daily_share_limit exhausted
    store.shares_today = 5
    orch_vw_cap = _make_comment_at_orch(store=store, vw_daily_share_limit=5, at_daily_limit=-1)
    r_vw_cap = await orch_vw_cap.comment_at_owner_from_chat()
    assert r_vw_cap["status"] == "quota_exceeded"
    assert r_vw_cap["remaining_daily_quota"] == 0

    # Both limits set to -1 (unlimited) + PC 24h QQ budget FULL -> MUST STILL SUCCEED!
    snap_pc_full = RoleContextSnapshot(
        companion_connected=True,
        local_time={"iso": "2026-12-21T16:30+08:00", "hour": 16, "period": "下午"},
        role_state={"state": "saved", "age_minutes": 5, "mood": "愉快", "busy": "空闲"},
        chat_context={
            "foreground_busy": True,
            "proactive_denied": False,
            "quiet_hours_active": False,
            "companion_daily_used": 10,
            "companion_daily_limit": 10,
            "share_channel_available": False,
        },
    )

    class _FullPcBridge:
        def __init__(self) -> None:
            self.context = _FakeContext()

        async def collect_role_context_snapshot(self, **_kwargs: Any) -> RoleContextSnapshot:
            return snap_pc_full

        async def resolve_judge_provider_id_async(self, **_kwargs: Any) -> str:
            return "mock_judge"

        def discover_api(self) -> tuple[Any, str, str]:
            return object(), "test", "7.5.8"

    gate_ctx = _FakeContext(
        [
            json.dumps(
                {
                    "allow_browse": True,
                    "allow_share": True,
                    "share_count_hint": 1,
                    "reason": "角色空闲适合在评论区互动",
                    "suggested_recheck_minutes": 60,
                    "mood_keywords": [],
                    "platform_preference": "bilibili",
                },
                ensure_ascii=False,
            )
        ]
    )
    real_gate = RoleBrowseGate(
        bridge=_FullPcBridge(),  # type: ignore[arg-type]
        context=gate_ctx,
        config=RoleGateConfig(gate_mode="auto", allow_silent_browse=False),
    )
    bili_comment = _FakeBiliCommentClient(logged_in=True)
    orch_unlim = _make_comment_at_orch(
        store=store,
        bili_comment=bili_comment,
        role_gate=real_gate,
        vw_daily_share_limit=-1,
        at_daily_limit=-1,
        verify_enabled=False,
    )
    r_ok = await orch_unlim.comment_at_owner_from_chat(video="BV1quotaTest1")
    assert r_ok["ok"] is True
    assert r_ok["status"] == "sent"
    assert r_ok["remaining_daily_quota"] is None
    assert len(bili_comment.posts) == 1

    # Sleeping role MUST block comment_at_owner_from_chat
    class _SleepGate:
        async def evaluate(self, **_kwargs: Any) -> RoleBrowseDecision:
            return RoleBrowseDecision(
                allow_browse=False,
                allow_share=False,
                share_count_hint=0,
                reason="角色当前处于睡眠执行中，暂不刷视频",
                tier="tier0",
            )

    orch_sleep = _make_comment_at_orch(
        store=store,
        role_gate=_SleepGate(),
        vw_daily_share_limit=-1,
        at_daily_limit=-1,
    )
    r_sleep = await orch_sleep.comment_at_owner_from_chat(video="BV1quotaTest1")
    assert r_sleep["ok"] is False
    assert r_sleep["status"] == "role_gate_blocked"
    assert "睡眠" in r_sleep["reason"]

    # Empty store -> no_candidate
    empty_store = _FakeWatchStore()
    orch_empty = _make_comment_at_orch(store=empty_store)
    r_none = await orch_empty.comment_at_owner_from_chat()
    assert r_none["ok"] is False
    assert r_none["status"] == "no_candidate"
    assert r_none["candidates_checked"] == 0

    # bili_comment_at_daily_limit hit (counting pending_reconcile too) -> quota_exceeded
    store_at_cap = _FakeWatchStore()
    store_at_cap.add_watched(_sample_bili_digest("BV1atCap00001", self_score=8.9))
    await store_at_cap.record_bili_comment_at_pending_reconcile(bvid="BV1otherPend1", oid=1)
    orch_at_cap = _make_comment_at_orch(
        store=store_at_cap,
        vw_daily_share_limit=-1,
        at_daily_limit=1,
    )
    r_at_cap = await orch_at_cap.comment_at_owner_from_chat()
    assert r_at_cap["ok"] is False
    assert r_at_cap["status"] == "quota_exceeded"
    assert r_at_cap["remaining_daily_quota"] == 0


@pytest.mark.asyncio
async def test_role_gate_decision_provider_distinct_budget_label() -> None:
    snap = RoleContextSnapshot(
        companion_connected=True,
        local_time={"iso": "2026-12-21T16:00+08:00", "hour": 16, "period": "下午"},
        role_state={"state": "saved", "age_minutes": 5, "mood": "轻松", "busy": "空闲"},
        chat_context={
            "foreground_busy": False,
            "proactive_denied": False,
            "quiet_hours_active": False,
            "companion_daily_used": 6,
            "companion_daily_limit": 6,
            "share_channel_available": False,
        },
    )

    class _FakeBatch:
        provider_id = "mock_decision_prov"

        def bool_prob(self, key: str) -> float:
            return 0.85 if key == "allow_browse" else 0.10

        def choice(self, key: str, default: str = "") -> str:
            return {"recheck_bucket": "60", "platform_preference": "bilibili"}.get(key, default)

    class _FakeDecisionClient:
        async def ask_batch(self, **_kwargs: Any) -> _FakeBatch:
            return _FakeBatch()

    class _SnapBridge:
        context = _FakeContext()

        async def collect_role_context_snapshot(self, **_kwargs: Any) -> RoleContextSnapshot:
            return snap

        def discover_api(self) -> tuple[Any, str, str]:
            return object(), "test", "7.5.8"

    gate = RoleBrowseGate(
        bridge=_SnapBridge(),  # type: ignore[arg-type]
        context=_FakeContext(),
        config=RoleGateConfig(gate_mode="auto", allow_silent_browse=True),
    )
    gate.decision_client = _FakeDecisionClient()

    dec = await gate.evaluate(share_quota_remaining=None)
    assert dec.tier == "tier1_decision"
    assert dec.allow_browse is True
    assert dec.allow_share is False
    assert dec.share_block_reason == "companion_daily_budget_reached"
    assert "陪伴插件 24h 主动联系预算已满" in dec.reason
    assert "今日分享额度" not in dec.reason


@pytest.mark.asyncio
async def test_comment_at_owner_real_sqlite_store_end_to_end(tmp_path: Any) -> None:
    from video_watch.store import WatchStore

    store = WatchStore(tmp_path / "watch_e2e.db")
    await store.initialize()
    try:
        d1 = _sample_bili_digest("BV1realE2E01", title="真实SQLite联动测试一", self_score=8.9)
        d2 = _sample_bili_digest("BV1realE2E02", title="真实SQLite联动测试二", self_score=8.2)
        await store.mark_watched(d1.media_key, d1, platform="bilibili")
        await store.mark_watched(d2.media_key, d2, platform="bilibili")

        bili_http = _FakeBiliHttpClient(
            aid_by_bvid={"BV1realE2E01": 110011, "BV1realE2E02": 220022}
        )
        bili_comment = _FakeBiliCommentClient(logged_in=True)
        orch = _make_comment_at_orch(
            store=store,  # type: ignore[arg-type]
            bili_http=bili_http,
            bili_comment=bili_comment,
            at_daily_limit=3,
            vw_daily_share_limit=5,
            verify_enabled=False,
            llm_responses=["这段太有趣了快来看！"],
        )

        # Auto-pick highest score (BV1realE2E01) and post
        r1 = await orch.comment_at_owner_from_chat(dry_run=False)
        assert r1["ok"] is True
        assert r1["status"] == "sent"
        assert r1["bvid"] == "BV1realE2E01"
        assert r1["rpid"] == 778899
        assert r1["remaining_daily_quota"] == 2

        # Explicit re-attempt on BV1realE2E01 blocked via real SQLite comment_verifications
        r1_dup = await orch.comment_at_owner_from_chat(video="BV1realE2E01")
        assert r1_dup["ok"] is False
        assert r1_dup["status"] == "already_commented"

        # Uncertain post on BV1realE2E02 persists pending_reconcile in real SQLite ui_prefs
        bili_comment.post_result = {
            "ok": False,
            "rpid": 0,
            "code": -1,
            "status": "timeout_uncertain",
            "uncertain": True,
            "error": "read timeout",
        }
        r2_unc = await orch.comment_at_owner_from_chat(video="BV1realE2E02")
        assert r2_unc["ok"] is False
        assert r2_unc["status"] == "pending_reconcile"
        assert r2_unc["pending_reconcile"] is True

        # Retry on BV1realE2E02 blocked without second POST, and daily count includes pending_reconcile
        r2_retry = await orch.comment_at_owner_from_chat(video="BV1realE2E02")
        assert r2_retry["ok"] is False
        assert r2_retry["status"] == "pending_reconcile"
        assert len(bili_comment.posts) == 2
        assert await store.count_bili_comment_at_today() == 2
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_run_once_platform_filter_skips_other_platform_topic_and_leased_watchlist() -> None:
    store = _FakeWatchStore()
    wl_items = [
        types.SimpleNamespace(
            id=1,
            target_ref="街头美食合集",
            platform="douyin",
            note="抖音主题待看",
            claimed_until=0.0,
        ),
        types.SimpleNamespace(
            id=2,
            target_ref="BV1leased0001",
            platform="bilibili",
            note="已租约中的B站待看",
            claimed_until=9_999_999_999.0,
        ),
    ]
    marked_states: list[tuple[int, str]] = []

    async def _list_watchlist(**_kwargs: Any) -> list[Any]:
        return list(wl_items)

    async def _mark_watchlist_state(item_id: int, state: str, **_kwargs: Any) -> None:
        marked_states.append((item_id, state))

    store.list_watchlist = _list_watchlist  # type: ignore[attr-defined]
    store.mark_watchlist_state = _mark_watchlist_state  # type: ignore[attr-defined]

    bili_cand = BrowseCandidate(
        platform="bilibili",
        media_id="BV1normalBi01",
        title="B站正常推荐视频",
        author_name="科技君",
        duration_s=70.0,
        source_channel="bili_rcmd",
    )
    bili_http = _FakeBiliHttpClient(cands=[bili_cand])
    dy_browser = _FakeDouyinBrowserTransport()
    digest = _sample_bili_digest("BV1normalBi01", title="B站正常推荐视频", self_score=8.3)
    watch_svc = _FakeWatchService({digest.media_key: digest})

    orch = _build_orchestrator(
        store=store,
        bili_http=bili_http,
        dy_browser=dy_browser,
        watch_svc=watch_svc,
    )

    res = await orch.run_once(
        platform_filter="bilibili",
        channel_override="none",
        bypass_role_gate=True,
    )
    assert res.status == "watched_silent"
    assert res.digest is not None
    assert res.digest.media_id == "BV1normalBi01"
    # Neither the douyin-tagged topic watchlist item nor the leased bilibili item was consumed!
    assert marked_states == []
    assert dy_browser.search_calls == []
    assert bili_http.search_calls == []
