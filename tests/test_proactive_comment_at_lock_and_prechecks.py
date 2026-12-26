"""Regression tests for Bilibili comment-@ serialization, pre-watch channel/min-gap checks, and atomic platform watchlist leasing."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from video_watch.companion.proactive import (
    ProactiveBrowseOrchestrator,
    ProactiveConfig,
)
from video_watch.companion.role_gate import RoleBrowseDecision
from video_watch.models import VideoAuthor, VideoDigest, VideoMedia, WatchConfig
from video_watch.store import WatchStore


class _FakeBridge:
    def __init__(self, *, cooldown: tuple[bool, str] = (False, "")) -> None:
        self.cooldown = cooldown
        self.context = None

    async def check_proactive_share_cooldown(
        self,
        *,
        platform_filter: str | None = None,
        **_kwargs: Any,
    ) -> tuple[bool, str]:
        _ = platform_filter
        return self.cooldown

    async def record_watch_activity(self, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"ok": True}

    async def build_persona_taste_profile(self, *_args: Any, **_kwargs: Any) -> str:
        return ""


class _FakeBiliAuth:
    def is_logged_in(self) -> bool:
        return True


class _SlowBiliCommentClient:
    """Deliberately yields during POST to surface any concurrent check-then-post race."""

    def __init__(self, *, delay_s: float = 0.03) -> None:
        self.auth = _FakeBiliAuth()
        self.delay_s = delay_s
        self.calls: list[dict[str, Any]] = []
        self._rpid = 70000

    async def post_video_comment(
        self,
        oid: int,
        message: str,
        *,
        uri: str = "",
        at_name_to_mid: dict[str, str] | None = None,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        await asyncio.sleep(self.delay_s)
        self._rpid += 1
        self.calls.append(
            {
                "oid": oid,
                "message": message,
                "uri": uri,
                "at_name_to_mid": dict(at_name_to_mid or {}),
            }
        )
        return {
            "ok": True,
            "rpid": self._rpid,
            "at_verified_in_response": True,
        }


class _FakeBiliHttpClient:
    def __init__(self) -> None:
        self.fetch_calls: list[str] = []
        self.rcmd_calls: int = 0

    async def fetch_media(self, ref: str, **_kwargs: Any) -> VideoMedia:
        self.fetch_calls.append(ref)
        return VideoMedia(
            platform="bilibili",
            media_id=ref,
            bvid=ref,
            aid=12345678,
            title=f"测试视频 {ref}",
            author=VideoAuthor(uid="10086", nickname="测试UP"),
        )

    async def fetch_home_rcmd(self, **_kwargs: Any) -> list[Any]:
        self.rcmd_calls += 1
        return []

    async def fetch_popular(self, **_kwargs: Any) -> list[Any]:
        return []


class _DeferredVerifier:
    """Mimics CommentVisibilityVerifier.schedule_verification without immediate DB persistence."""

    def __init__(self) -> None:
        self.scheduled: list[dict[str, Any]] = []

    def schedule_verification(self, **kwargs: Any) -> None:
        self.scheduled.append(dict(kwargs))


class _TrackingWatchService:
    def __init__(self, digests: dict[str, VideoDigest] | None = None) -> None:
        self.digests = dict(digests or {})
        self.calls: list[str] = []

    async def watch_ref(self, ref: Any, **_kwargs: Any) -> Any:
        raw = str(getattr(ref, "media_id", "") or getattr(ref, "raw_url", "") or ref)
        self.calls.append(raw)
        for key, digest in self.digests.items():
            if raw in key or digest.media_id in raw:
                return type("WatchRes", (), {"digest": digest, "media": None})()
        return None

    async def watch_url(self, ref: str, **_kwargs: Any) -> Any:
        return await self.watch_ref(ref, **_kwargs)

    async def watch_by_ref(self, ref: Any, **_kwargs: Any) -> Any:
        return await self.watch_ref(ref, **_kwargs)

    async def watch_reference(self, ref: Any, **_kwargs: Any) -> Any:
        return await self.watch_ref(ref, **_kwargs)


def _make_bili_digest(bvid: str, *, score: float = 9.0, title: str = "精彩B站视频") -> VideoDigest:
    return VideoDigest(
        platform="bilibili",
        media_id=bvid,
        media_key=f"bilibili:{bvid}",
        title_or_desc=title,
        author_name="UP主",
        share_url=f"https://www.bilibili.com/video/{bvid}",
        summary="画面很清晰，讲解非常有条理",
        visual_highlights=["开场实验演示"],
        spoken_points=["核心原理拆解"],
        impression="太有意思了",
        taste_reason="内容干货满满",
        self_score=score,
        mode_used="native_video",
        confidence="high",
    )


async def _seed_watched_video(store: WatchStore, digest: VideoDigest) -> None:
    await store.mark_watched(
        digest.media_key,
        digest,
        platform="bilibili",
        content_hash=f"hash_{digest.media_id}",
    )


@pytest.mark.asyncio
async def test_concurrent_comment_at_owner_calls_never_duplicate_or_exceed_daily_cap(
    tmp_path: Path,
) -> None:
    """Fix 1: Concurrent chat tool calls + verify_enabled=True must serialize and enforce dedup/quota."""
    now_wall = 1_766_390_000.0
    store = WatchStore(tmp_path / "vw.sqlite3", clock=lambda: now_wall)
    await store.initialize()
    try:
        digest1 = _make_bili_digest("BV1LockRac01", score=9.2, title="视频一")
        digest2 = _make_bili_digest("BV1LockRac02", score=9.1, title="视频二")
        await _seed_watched_video(store, digest1)
        await _seed_watched_video(store, digest2)

        comment_client = _SlowBiliCommentClient(delay_s=0.04)
        verifier = _DeferredVerifier()
        bili_http = _FakeBiliHttpClient()

        pcfg = ProactiveConfig(
            enable_bili_comment_at_share=True,
            bili_comment_at_owner_mid="100001",
            bili_comment_at_owner_name="TestOwner",
            bili_comment_at_min_score=8.0,
            bili_comment_at_daily_limit=1,
            bili_comment_verify_enabled=True,
            daily_share_limit=5,
        )
        orch = ProactiveBrowseOrchestrator(
            watch_service=_TrackingWatchService(),  # type: ignore[arg-type]
            store=store,
            bridge=_FakeBridge(),  # type: ignore[arg-type]
            watch_config=WatchConfig(),
            http_transport=None,  # type: ignore[arg-type]
            browser_transport=None,  # type: ignore[arg-type]
            proactive_config=pcfg,
            bili_http_client=bili_http,  # type: ignore[arg-type]
            bili_comment_client=comment_client,  # type: ignore[arg-type]
            comment_verifier=verifier,  # type: ignore[arg-type]
        )

        # Fire 3 concurrent calls targeting the exact same video; only 1 may post even while verifier is deferred!
        same_video_results = await asyncio.gather(
            orch.comment_at_owner_from_chat(video="BV1LockRac01", comment="快来看这个"),
            orch.comment_at_owner_from_chat(video="BV1LockRac01", comment="快来看这个"),
            orch.comment_at_owner_from_chat(video="BV1LockRac01", comment="快来看这个"),
        )
        sent = [r for r in same_video_results if r["ok"] and r["status"] == "sent"]
        blocked = [r for r in same_video_results if not r["ok"]]
        assert len(sent) == 1
        assert len(blocked) == 2
        assert len(comment_client.calls) == 1
        assert len(verifier.scheduled) == 1
        assert all(r["status"] in ("quota_exceeded", "already_commented") for r in blocked)

        # Second video must also see the persisted daily_limit=1 synchronously before verifier runs.
        second = await orch.comment_at_owner_from_chat(video="BV1LockRac02", comment="第二个")
        assert not second["ok"]
        assert second["status"] == "quota_exceeded"
        assert len(comment_client.calls) == 1
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_concurrent_share_via_bili_comment_at_and_chat_tool_never_race_or_deadlock(
    tmp_path: Path,
) -> None:
    """Fix 1: Background `share_via_bili_comment_at` + chat `comment_at_owner_from_chat` serialize cleanly."""
    now_wall = 1_766_390_000.0
    store = WatchStore(tmp_path / "vw.sqlite3", clock=lambda: now_wall)
    await store.initialize()
    try:
        digest = _make_bili_digest("BV1BothPat01", score=9.3)
        await _seed_watched_video(store, digest)

        comment_client = _SlowBiliCommentClient(delay_s=0.04)
        verifier = _DeferredVerifier()
        pcfg = ProactiveConfig(
            enable_bili_comment_at_share=True,
            bili_comment_at_owner_mid="100001",
            bili_comment_at_owner_name="TestOwner",
            bili_comment_at_min_score=8.0,
            bili_comment_at_daily_limit=3,
            bili_comment_verify_enabled=True,
            daily_share_limit=5,
        )
        orch = ProactiveBrowseOrchestrator(
            watch_service=_TrackingWatchService(),  # type: ignore[arg-type]
            store=store,
            bridge=_FakeBridge(),  # type: ignore[arg-type]
            watch_config=WatchConfig(),
            http_transport=None,  # type: ignore[arg-type]
            browser_transport=None,  # type: ignore[arg-type]
            proactive_config=pcfg,
            bili_http_client=_FakeBiliHttpClient(),  # type: ignore[arg-type]
            bili_comment_client=comment_client,  # type: ignore[arg-type]
            comment_verifier=verifier,  # type: ignore[arg-type]
        )

        # Simulate background run holding `_run_lock` while calling `share_via_bili_comment_at`
        # concurrently with a chat `comment_at_owner_from_chat` call on the same video.
        async def _bg_path() -> Any:
            async with orch._run_lock:
                return await orch.share_via_bili_comment_at(digest, comment_text="后台推荐")

        bg_out, chat_out = await asyncio.wait_for(
            asyncio.gather(
                _bg_path(),
                orch.comment_at_owner_from_chat(video="BV1BothPat01", comment="聊天推荐"),
            ),
            timeout=5.0,
        )
        assert len(comment_client.calls) == 1
        assert int(bg_out.accepted) + int(chat_out["ok"] and chat_out["status"] == "sent") == 1
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_run_once_bilibili_channel_fast_fails_when_all_bili_share_channels_disabled(
    tmp_path: Path,
) -> None:
    """Fix 2(a): `channel_override='bilibili'` fast-fails with 0 downloads/watches when Bili share is off."""
    store = WatchStore(tmp_path / "vw.sqlite3")
    await store.initialize()
    try:
        bili_http = _FakeBiliHttpClient()
        watch_svc = _TrackingWatchService()
        pcfg = ProactiveConfig(
            browse_platforms=("bilibili",),
            enable_bili_comment_at_share=False,
            qq_share_mode="message_only",
            bilibili_qq_share_mode="smart_video_miniapp_link",
        )
        orch = ProactiveBrowseOrchestrator(
            watch_service=watch_svc,  # type: ignore[arg-type]
            store=store,
            bridge=_FakeBridge(),  # type: ignore[arg-type]
            watch_config=WatchConfig(),
            http_transport=None,  # type: ignore[arg-type]
            browser_transport=None,  # type: ignore[arg-type]
            proactive_config=pcfg,
            bili_http_client=bili_http,  # type: ignore[arg-type]
            clock=lambda: 1000.0,
        )

        res = await orch.run_once(
            platform_filter="bilibili",
            channel_override="bilibili",
            dry_run=False,
            bypass_browse_gate=True,
            ignore_foreground_busy=True,
        )
        assert res.status == "all_channels_disabled"
        assert res.watched_count == 0
        assert res.shared_count == 0
        assert bili_http.rcmd_calls == 0
        assert bili_http.fetch_calls == []
        assert watch_svc.calls == []
        assert orch._last_run_mono == 0.0
        tool_payload = res.to_tool_dict()
        assert tool_payload["ok"] is False
        assert tool_payload["status"] == "all_channels_disabled"
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_background_early_skip_does_not_throttle_immediate_user_proactive_browse(
    tmp_path: Path,
) -> None:
    """Fix 2(b): Background `role_gate_blocked` or pre-watch cooldown skip must not advance `_last_run_mono`."""
    store = WatchStore(tmp_path / "vw.sqlite3")
    await store.initialize()
    try:
        clock_now = [1000.0]

        class _GateStub:
            def __init__(self, allow_browse: bool) -> None:
                self.allow_browse = allow_browse

            async def evaluate(self, **_kwargs: Any) -> RoleBrowseDecision:
                return RoleBrowseDecision(
                    allow_browse=self.allow_browse,
                    allow_share=self.allow_browse,
                    share_count_hint=1 if self.allow_browse else 0,
                    reason="休息中暂不刷片" if not self.allow_browse else "可以刷片",
                    suggested_recheck_minutes=30,
                    tier="tier0",
                )

        # Case 1: Background tick exits early on `role_gate_blocked`
        orch_rg = ProactiveBrowseOrchestrator(
            watch_service=_TrackingWatchService(),  # type: ignore[arg-type]
            store=store,
            bridge=_FakeBridge(),  # type: ignore[arg-type]
            watch_config=WatchConfig(),
            http_transport=None,  # type: ignore[arg-type]
            browser_transport=None,  # type: ignore[arg-type]
            proactive_config=ProactiveConfig(
                browse_platforms=("bilibili",),
                min_gap_seconds=60,
            ),
            bili_http_client=_FakeBiliHttpClient(),  # type: ignore[arg-type]
            role_gate=_GateStub(allow_browse=False),  # type: ignore[arg-type]
            clock=lambda: clock_now[0],
        )
        bg_blocked = await orch_rg.run_once(is_background=True)
        assert bg_blocked.status == "role_gate_blocked"
        assert orch_rg._last_run_mono == 0.0

        # 5 seconds later, owner triggers `video_proactive_browse` -> must NOT hit `min_gap_throttled`!
        clock_now[0] = 1005.0
        user_res = await orch_rg.run_once(
            platform_filter="bilibili",
            channel_override="none",
            respect_min_gap=True,
            bypass_browse_gate=True,
            ignore_foreground_busy=True,
            is_background=False,
        )
        assert user_res.status != "min_gap_throttled"

        # Case 2: Background tick exits early on pre-watch companion cooldown skip
        clock_now[0] = 2000.0
        orch_cd = ProactiveBrowseOrchestrator(
            watch_service=_TrackingWatchService(),  # type: ignore[arg-type]
            store=store,
            bridge=_FakeBridge(cooldown=(True, "contact_recent_cooldown")),  # type: ignore[arg-type]
            watch_config=WatchConfig(),
            http_transport=None,  # type: ignore[arg-type]
            browser_transport=None,  # type: ignore[arg-type]
            proactive_config=ProactiveConfig(
                browse_platforms=("bilibili",),
                qq_share_mode="message_only",
                bilibili_qq_share_mode="smart_video_miniapp_link",
                min_gap_seconds=60,
            ),
            bili_http_client=_FakeBiliHttpClient(),  # type: ignore[arg-type]
            role_gate=_GateStub(allow_browse=True),  # type: ignore[arg-type]
            clock=lambda: clock_now[0],
        )
        bg_cd = await orch_cd.run_once(is_background=True)
        assert bg_cd.status == "share_contact_recent_cooldown"
        assert orch_cd._last_run_mono == 0.0

        clock_now[0] = 2005.0
        user_res2 = await orch_cd.run_once(
            platform_filter="bilibili",
            channel_override="none",
            respect_min_gap=True,
            bypass_browse_gate=True,
            ignore_foreground_busy=True,
            is_background=False,
        )
        assert user_res2.status != "min_gap_throttled"
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_platform_filtered_watchlist_selection_claims_atomic_lease(
    tmp_path: Path,
) -> None:
    """Fix 3: Platform-filtered watchlist pop atomically sets `claimed_until` and prevents double claim."""
    now_wall = [1_766_390_000.0]
    store = WatchStore(tmp_path / "vw.sqlite3", clock=lambda: now_wall[0])
    await store.initialize()
    try:
        dy_item = await store.add_watchlist_item(
            "7350000000000000001",
            platform="douyin",
            title_hint="抖音待看",
        )
        bi_item = await store.add_watchlist_item(
            "BV1LeaseBi01",
            platform="bilibili",
            title_hint="B站待看",
        )

        # Direct store atomic claim with platform_filter="bilibili" skips douyin item and leases bilibili item
        claimed = await store.pop_next_watchlist_item(
            claim_ttl_seconds=300.0,
            platform_filter="bilibili",
        )
        assert claimed is not None
        assert claimed.id == bi_item.id
        async with store._lock:
            conn = store._require_conn()
            async with conn.execute(
                "SELECT claimed_until FROM watchlist WHERE id = ?",
                (bi_item.id,),
            ) as cur:
                row = await cur.fetchone()
        assert row is not None and row["claimed_until"] is not None and float(row["claimed_until"]) > now_wall[0]

        # Second concurrent/immediate bilibili claim sees the lease and returns None (douyin remains unclaimed)
        assert (
            await store.pop_next_watchlist_item(
                claim_ttl_seconds=300.0,
                platform_filter="bilibili",
            )
            is None
        )
        claimed_dy = await store.pop_next_watchlist_item(
            claim_ttl_seconds=300.0,
            platform_filter="douyin",
        )
        assert claimed_dy is not None
        assert claimed_dy.id == dy_item.id

        # End-to-end through ProactiveBrowseOrchestrator.run_once(platform_filter="bilibili"):
        # Verify the watchlist row is leased in SQLite BEFORE `_run_watchlist_item` starts watching!
        now_wall[0] += 400.0  # expire leases
        observed_claimed_until: list[float | None] = []
        digest = _make_bili_digest("BV1LeaseBi01", score=8.6)

        class _InspectingWatchService(_TrackingWatchService):
            async def watch_ref(self, ref: Any, **_kwargs: Any) -> Any:
                async with store._lock:
                    conn = store._require_conn()
                    async with conn.execute(
                        "SELECT claimed_until FROM watchlist WHERE id = ?",
                        (bi_item.id,),
                    ) as cur:
                        r = await cur.fetchone()
                observed_claimed_until.append(
                    float(r["claimed_until"]) if (r is not None and r["claimed_until"] is not None) else None
                )
                return await super().watch_ref(ref, **_kwargs)

        orch = ProactiveBrowseOrchestrator(
            watch_service=_InspectingWatchService({digest.media_key: digest}),  # type: ignore[arg-type]
            store=store,
            bridge=_FakeBridge(),  # type: ignore[arg-type]
            watch_config=WatchConfig(),
            http_transport=None,  # type: ignore[arg-type]
            browser_transport=None,  # type: ignore[arg-type]
            proactive_config=ProactiveConfig(browse_platforms=("bilibili", "douyin")),
            bili_http_client=_FakeBiliHttpClient(),  # type: ignore[arg-type]
        )
        res = await orch.run_once(
            platform_filter="bilibili",
            channel_override="none",
            bypass_role_gate=True,
        )
        assert res.status == "watched_silent"
        assert observed_claimed_until and observed_claimed_until[0] is not None
        assert observed_claimed_until[0] > now_wall[0]
    finally:
        await store.close()
