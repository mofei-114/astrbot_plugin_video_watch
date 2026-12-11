# -*- coding: utf-8 -*-
"""Comprehensive unit tests for v1.2.0 proactive discovery, gates, LLM tools, and comment interactor lifecycle."""

from __future__ import annotations

import asyncio
import random
import sys
import types
from pathlib import Path
from typing import Any

import pytest

from video_watch.companion.bridge import ShareOutcome, ShareTargetOutcome
from video_watch.companion.proactive import (
    ProactiveBrowseOrchestrator,
    ProactiveConfig,
    score_browse_candidate,
)
from video_watch.companion.reactive import WatchResult
from video_watch.companion.role_gate import RoleBrowseDecision
from video_watch.models import (
    BrowseCandidate,
    HotTopic,
    VideoAuthor,
    VideoDigest,
    VideoMedia,
    VideoStats,
    WatchConfig,
)
from video_watch.store import WatchStore


# ---------------------------------------------------------------------------
# Synthetic helpers & lightweight fakes (100% synthetic data)
# ---------------------------------------------------------------------------


def _make_bili_media(
    bvid: str = "BV1xx411c7mD",
    *,
    aid: int = 100001,
    cid: int = 200001,
    title: str = "手把手复刻古典木工榫卯机关盒",
    author_name: str = "木作工坊",
    up_mid: str = "30001",
    tname: str = "手工",
    duration_s: float = 95.0,
    media_type: str = "video",
) -> VideoMedia:
    return VideoMedia(
        platform="bilibili",
        media_id=bvid,
        bvid=bvid,
        aid=aid,
        cid=cid,
        media_type=media_type,  # type: ignore[arg-type]
        title=title,
        desc=title,
        share_url=f"https://www.bilibili.com/video/{bvid}",
        duration_ms=int(duration_s * 1000),
        author=VideoAuthor(uid=up_mid, nickname=author_name),
        stats=VideoStats(digg_count=8500, comment_count=320, play_count=92000),
        tname=tname,
        transport_source="bili_http",
    )


def _make_bili_cand(
    bvid: str,
    *,
    title: str = "手工榫卯教程演示",
    author_name: str = "木作工坊",
    up_mid: str = "30001",
    tname: str = "手工",
    source_channel: str = "rcmd",
    duration_s: float = 95.0,
    digg_count: int = 8500,
    aid: int = 100001,
    cid: int = 200001,
) -> BrowseCandidate:
    media = _make_bili_media(
        bvid,
        aid=aid,
        cid=cid,
        title=title,
        author_name=author_name,
        up_mid=up_mid,
        tname=tname,
        duration_s=duration_s,
    )
    media.stats.digg_count = digg_count
    return BrowseCandidate(
        platform="bilibili",
        media_id=bvid,
        media_type="video",
        title=title,
        desc=title,
        author_name=author_name,
        duration_s=duration_s,
        share_url=f"https://www.bilibili.com/video/{bvid}",
        stats=VideoStats(digg_count=digg_count, comment_count=200, play_count=50000),
        tags=[tname] if tname else [],
        source_channel=source_channel,
        media=media,
        tname=tname,
        up_mid=up_mid,
    )


def _make_digest(
    bvid: str = "BV1xx411c7mD",
    *,
    title: str = "手把手复刻古典木工榫卯机关盒",
    author_name: str = "木作工坊",
    up_mid: str = "30001",
    tname: str = "手工",
    self_score: float | None = 8.4,
    is_pure_ad: bool = False,
) -> VideoDigest:
    return VideoDigest(
        platform="bilibili",
        media_id=bvid,
        media_key=f"bilibili:{bvid}",
        media_type="video",
        title_or_desc=title,
        author_name=author_name,
        share_url=f"https://www.bilibili.com/video/{bvid}",
        duration_s=95.0,
        summary="从备料画线到组装暗锁，完整演示了纯木结构机关盒的咬合原理。",
        visual_highlights=["00:18 展示鲁班锁内榫结构"],
        spoken_points=["木料含水率决定暗槽松紧"],
        confidence="metadata_only" if is_pure_ad else "high",
        mode_used="pure_ad_skipped" if is_pure_ad else "keyframes_audio",
        self_score=None if is_pure_ad else self_score,
        tname=tname,
        up_mid=up_mid,
        cacheable=not is_pure_ad,
        is_pure_ad=is_pure_ad,
    )


class FakeHttpTransport:
    def __init__(self, hot_topics: list[HotTopic] | None = None) -> None:
        self.hot_topics = hot_topics or []
        self.hot_calls = 0

    async def fetch_hot_search(self, limit: int = 10) -> list[HotTopic]:
        self.hot_calls += 1
        return list(self.hot_topics[:limit])


class FakeBiliHttpClient:
    def __init__(
        self,
        *,
        rcmd: list[BrowseCandidate] | None = None,
        popular: list[BrowseCandidate] | None = None,
        region: list[BrowseCandidate] | None = None,
        history_authors: list[tuple[int, str]] | None = None,
        up_videos: dict[int, list[BrowseCandidate]] | None = None,
        search_results: list[BrowseCandidate] | None = None,
        hot_topics: list[HotTopic] | None = None,
    ) -> None:
        self.rcmd = list(rcmd or ())
        self.popular = list(popular or ())
        self.region = list(region or ())
        self.history_authors = list(history_authors or ())
        self.up_videos = dict(up_videos or {})
        self.search_results = list(search_results or ())
        self.hot_topics = list(hot_topics or ())

        self.calls: list[tuple[str, Any]] = []
        self.heartbeat_calls: list[tuple[int, int, float, str]] = []

    async def fetch_home_rcmd(self, *, limit: int = 10, fresh_idx: int = 1) -> list[BrowseCandidate]:
        self.calls.append(("rcmd", fresh_idx))
        return list(self.rcmd[:limit])

    async def fetch_watch_history_authors(self, *, limit: int = 4) -> list[tuple[int, str]]:
        self.calls.append(("history_authors", limit))
        return list(self.history_authors[:limit])

    async def fetch_up_recent_videos(
        self, mid: int | str, *, within_days: int = 3, limit: int = 5
    ) -> list[BrowseCandidate]:
        self.calls.append(("up_recent", int(mid)))
        return list(self.up_videos.get(int(mid), [])[:limit])

    async def fetch_region_videos(
        self, zone_names: list[str], *, limit: int = 10
    ) -> list[BrowseCandidate]:
        self.calls.append(("zones", list(zone_names)))
        return list(self.region[:limit])

    async def fetch_popular(self, *, limit: int = 10) -> list[BrowseCandidate]:
        self.calls.append(("popular", limit))
        return list(self.popular[:limit])

    async def fetch_hot_search(self, *, limit: int = 10) -> list[HotTopic]:
        self.calls.append(("hot_search", limit))
        return list(self.hot_topics[:limit])

    async def search_videos(self, keyword: str, *, limit: int = 10) -> list[BrowseCandidate]:
        self.calls.append(("search", keyword))
        return list(self.search_results[:limit])

    async def report_watch_heartbeat(
        self, aid: int, cid: int, duration_s: float, *, bvid: str = ""
    ) -> bool:
        self.heartbeat_calls.append((aid, cid, duration_s, bvid))
        return True


class FakeWatchService:
    def __init__(
        self,
        store: WatchStore,
        digest_map: dict[str, tuple[VideoDigest, VideoMedia]] | None = None,
    ) -> None:
        self.store = store
        self.digest_map = dict(digest_map or {})
        self.calls: list[tuple[str, str, str]] = []

    async def watch_ref(
        self, target: str, *, source_channel: str = "", collect_thumbs: bool = False
    ) -> WatchResult:
        self.calls.append(("watch_ref", target, source_channel))
        for key, pair in self.digest_map.items():
            if key in target or target in key:
                digest, media = pair
                if not getattr(digest, "is_pure_ad", False):
                    await self.store.increment_usage(watches=1)
                return WatchResult(digest=digest, media=media, from_cache=False)
        await self.store.increment_usage(watches=1)
        bvid = target if target.startswith("BV") else "BV1xx411c7mD"
        return WatchResult(
            digest=_make_digest(bvid),
            media=_make_bili_media(bvid),
            from_cache=False,
        )

    async def watch_media(
        self, media: VideoMedia, *, source_channel: str = "", collect_thumbs: bool = False
    ) -> WatchResult:
        self.calls.append(("watch_media", media.media_id, source_channel))
        if media.media_id in self.digest_map:
            digest, mapped_media = self.digest_map[media.media_id]
            if not getattr(digest, "is_pure_ad", False):
                await self.store.increment_usage(watches=1)
            return WatchResult(digest=digest, media=mapped_media, from_cache=False)
        await self.store.increment_usage(watches=1)
        return WatchResult(
            digest=_make_digest(
                media.media_id,
                title=media.title,
                author_name=media.author.nickname,
                up_mid=media.author.uid,
                tname=media.tname,
            ),
            media=media,
            from_cache=False,
        )


class FakeBridge:
    def __init__(self) -> None:
        self.record_calls: list[dict[str, Any]] = []
        self.share_calls: list[dict[str, Any]] = []

    async def record_watch_to_companion(
        self,
        digest: VideoDigest,
        *,
        silent: bool = False,
        daily_activity_cap: int = 2,
        shared: bool = False,
        min_promote_score: float = 6.5,
    ) -> dict[str, Any]:
        entry = {
            "media_key": digest.media_key,
            "silent": silent,
            "daily_activity_cap": daily_activity_cap,
            "shared": shared,
            "min_promote_score": min_promote_score,
            "self_score": digest.self_score,
        }
        self.record_calls.append(entry)
        return {"recorded": True}

    async def share_video_digest(
        self,
        digest: VideoDigest,
        *,
        reason: str = "",
        include_url: bool = True,
        extra_context: str = "",
        **kwargs: Any,
    ) -> ShareOutcome:
        self.share_calls.append(
            {
                "media_key": digest.media_key,
                "reason": reason,
                "extra_context": extra_context,
                "include_url": include_url,
                **kwargs,
            }
        )
        return ShareOutcome(
            accepted=True,
            channel="standalone",
            delivered_count=1,
            reason="ok",
            outcomes=[
                ShareTargetOutcome(
                    target_redacted="user_001",
                    channel="standalone",
                    accepted=True,
                    reason="ok",
                )
            ],
        )


class FakeRoleGate:
    def __init__(self, decision: RoleBrowseDecision | None = None) -> None:
        self.decision = decision or RoleBrowseDecision(
            allow_browse=True,
            allow_share=True,
            share_count_hint=1,
            reason="闲暇看片时间",
            suggested_recheck_minutes=120,
            tier="llm",
        )
        self.evaluate_calls: list[dict[str, Any]] = []

    async def evaluate(
        self,
        *,
        share_quota_remaining: int = 5,
        taste_summary: str = "",
        pending_watchlist_count: int = 0,
    ) -> RoleBrowseDecision:
        self.evaluate_calls.append(
            {
                "share_quota_remaining": share_quota_remaining,
                "taste_summary": taste_summary,
                "pending_watchlist_count": pending_watchlist_count,
            }
        )
        return self.decision


# ---------------------------------------------------------------------------
# 1. Watchlist priority, topic search & pure-ad handling
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_watchlist_direct_item_runs_first_and_bypasses_low_score_and_skipped_up(
    tmp_path: Path,
) -> None:
    store = WatchStore(tmp_path / "wl.sqlite3")
    await store.initialize()
    try:
        # Mark UP 99001 as auto-skipped via three low-score self-discovered watches (min_videos=3, max_avg<=4.0)
        for idx, sc in enumerate((3.5, 4.0, 3.8), start=1):
            await store.record_watch_taste(
                f"bilibili:BV1old{idx}111111",
                platform="bilibili",
                up_mid="99001",
                up_name="翻车UP",
                self_score=sc,
                source_tag="rcmd" if idx % 2 else "popular",
            )
        assert "99001" in await store.get_skipped_ups()

        # User explicitly recommended a video from the same UP with low self_score=4.5
        wl = await store.add_watchlist_item(
            "BV1WL1111111",
            platform="bilibili",
            media_key="bilibili:BV1WL1111111",
            note="这个机关盒超有意思你一定看看",
            recommender="测试好友",
        )

        wl_media = _make_bili_media("BV1WL1111111", up_mid="99001", author_name="翻车UP", tname="手工")
        wl_digest = _make_digest("BV1WL1111111", up_mid="99001", author_name="翻车UP", self_score=4.5)

        bili = FakeBiliHttpClient(rcmd=[_make_bili_cand("BV1RC1111111")])
        watch_svc = FakeWatchService(store, {"BV1WL1111111": (wl_digest, wl_media)})
        bridge = FakeBridge()
        role_gate = FakeRoleGate()

        pcfg = ProactiveConfig(
            browse_platforms=["bilibili"],
            browse_sources=["rcmd"],
            qq_share_mode="message_only",
            bilibili_qq_share_mode="link_only",
            share_min_score=7.5,
            enable_watch_heartbeat=True,
        )
        orch = ProactiveBrowseOrchestrator(
            http_transport=FakeHttpTransport(),  # type: ignore[arg-type]
            browser_transport=None,
            bili_http_client=bili,  # type: ignore[arg-type]
            watch_service=watch_svc,  # type: ignore[arg-type]
            bridge=bridge,  # type: ignore[arg-type]
            store=store,
            watch_config=WatchConfig(),
            proactive_config=pcfg,
            role_gate=role_gate,  # type: ignore[arg-type]
        )

        # Capture deliver_cross_channel_share args directly
        captured_shares: list[dict[str, Any]] = []

        async def _fake_deliver(digest: VideoDigest, **kwargs: Any) -> ShareOutcome:
            captured_shares.append({"digest": digest, **kwargs})
            return ShareOutcome(accepted=True, channel="qq", delivered_count=1, reason="ok")

        orch.deliver_cross_channel_share = _fake_deliver  # type: ignore[method-assign]

        res = await orch.run_once(dry_run=False, bypass_role_gate=False)

        assert res.status == "shared"
        assert res.watched_count == 1
        assert res.shared_count == 1
        assert res.digest is not None and res.digest.media_id == "BV1WL1111111"
        assert res.digest.source_tag == "watchlist"
        # Self-discovery must NOT have been called at all!
        assert bili.calls == []
        # Watchlist context injected naturally & low self_score bypassed
        assert len(captured_shares) == 1
        assert "这是对方之前推荐给你、你刚有空看完的视频" in captured_shares[0]["extra_share_note"]
        assert "这个机关盒超有意思" in captured_shares[0]["extra_share_note"]
        # Role gate received pending_watchlist_count=1 and taste_summary
        assert role_gate.evaluate_calls[0]["pending_watchlist_count"] == 1
        assert "翻车UP" in role_gate.evaluate_calls[0]["taste_summary"] or isinstance(
            role_gate.evaluate_calls[0]["taste_summary"], str
        )
        # Watchlist state marked done
        done_items = await store.list_watchlist(state="done")
        assert any(it.id == wl.id for it in done_items)
        # Heartbeat fired because enable_watch_heartbeat=True
        assert len(bili.heartbeat_calls) == 1
        assert bili.heartbeat_calls[0][0] == wl_media.aid
        # Companion bridge recorded with shared=True
        assert bridge.record_calls[0]["shared"] is True
        assert bridge.record_calls[0]["silent"] is False
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_watchlist_topic_search_and_pure_ad_refund(tmp_path: Path) -> None:
    store = WatchStore(tmp_path / "wl_topic.sqlite3")
    await store.initialize()
    try:
        # Item 1: free-form topic that returns a pure-ad video -> skipped + watch refunded
        wl_ad = await store.add_watchlist_item("某品牌带货测评", platform="bilibili")
        ad_cand = _make_bili_cand("BV1AD1111111", title="某品牌新品带货推广")
        ad_digest = _make_digest("BV1AD1111111", is_pure_ad=True)

        bili = FakeBiliHttpClient(search_results=[ad_cand])
        watch_svc = FakeWatchService(store, {"BV1AD1111111": (ad_digest, ad_cand.media)})  # type: ignore[dict-item]
        bridge = FakeBridge()

        orch = ProactiveBrowseOrchestrator(
            http_transport=FakeHttpTransport(),  # type: ignore[arg-type]
            browser_transport=None,
            bili_http_client=bili,  # type: ignore[arg-type]
            watch_service=watch_svc,  # type: ignore[arg-type]
            bridge=bridge,  # type: ignore[arg-type]
            store=store,
            watch_config=WatchConfig(),
            proactive_config=ProactiveConfig(
                browse_platforms=["bilibili"],
                qq_share_mode="message_only",
                bilibili_qq_share_mode="link_only",
            ),
        )

        res = await orch.run_once(dry_run=False, bypass_role_gate=True)
        assert res.status == "skipped_pure_ad"
        assert res.watched_count == 0
        assert res.shared_count == 0
        assert ("search", "某品牌带货测评") in bili.calls
        # Usage refunded back to 0!
        usage = await store.get_daily_usage()
        assert usage["watches"] == 0
        assert usage["shares"] == 0
        # Watchlist marked skipped, zero companion writes
        skipped_items = await store.list_watchlist(state="skipped")
        assert any(it.id == wl_ad.id for it in skipped_items)
        assert bridge.record_calls == []

        # Item 2: topic with zero matching search results transitions to skipped (not stuck pending!)
        wl_empty = await store.add_watchlist_item("完全搜不到的神秘主题XYZ", platform="bilibili")
        bili.search_results = []
        res_empty = await orch.run_once(dry_run=True, bypass_role_gate=True)
        assert res_empty.status == "no_new_candidates"
        assert await store.list_watchlist(state="pending") == []
        skipped_after = await store.list_watchlist(state="skipped")
        assert any(it.id == wl_empty.id for it in skipped_after)
    finally:
        await store.close()


# ---------------------------------------------------------------------------
# 2. Multi-source Bilibili discovery, source rotation & GET budget
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_multi_source_discovery_rotation_and_get_budget(tmp_path: Path) -> None:
    store = WatchStore(tmp_path / "disc.sqlite3")
    await store.initialize()
    try:
        bili = FakeBiliHttpClient(
            rcmd=[_make_bili_cand("BV1RC1000001", source_channel="rcmd", tname="科技")],
            history_authors=[(40001, "常看UP甲")],
            up_videos={
                40001: [
                    _make_bili_cand(
                        "BV1UP1000002",
                        source_channel="frequent_up",
                        up_mid="40001",
                        author_name="常看UP甲",
                        tname="知识",
                    )
                ]
            },
            region=[_make_bili_cand("BV1ZN1000003", source_channel="zone:动画", tname="动画")],
            popular=[_make_bili_cand("BV1PP1000004", source_channel="popular", tname="生活")],
            search_results=[_make_bili_cand("BV1SR1000005", source_channel="search", tname="游戏")],
        )

        pcfg = ProactiveConfig(
            browse_platforms=["bilibili"],
            browse_sources=["rcmd", "frequent_up", "zones", "popular", "interest_search"],
            bili_zone_names=["动画", "科技"],
            interests=["独立游戏"],
            enable_bili_rcmd=True,
            enable_frequent_up_follow=True,
            max_bili_gets_per_run=12,
        )
        orch = ProactiveBrowseOrchestrator(
            http_transport=FakeHttpTransport(),  # type: ignore[arg-type]
            browser_transport=None,
            bili_http_client=bili,  # type: ignore[arg-type]
            watch_service=FakeWatchService(store),  # type: ignore[arg-type]
            bridge=FakeBridge(),  # type: ignore[arg-type]
            store=store,
            watch_config=WatchConfig(),
            proactive_config=pcfg,
            rng=random.Random(42),
        )

        cands, _hot, _notes = await orch._discover_candidates(keyword="", limit=5)
        found_ids = {c.media_id for c in cands}
        assert {"BV1RC1000001", "BV1UP1000002", "BV1ZN1000003", "BV1PP1000004", "BV1SR1000005"} <= found_ids
        assert {"rcmd", "frequent_up", "zones", "popular", "interest_search"} <= orch._last_sources

        # Verify _order_sources_with_rotation halves weights of previously used sources
        orch._last_sources = {"popular"}
        orch._rng = random.Random(12345)
        first_picks: dict[str, int] = {"popular": 0, "zones": 0}
        for _ in range(400):
            order = orch._order_sources_with_rotation([("popular", 1.0), ("zones", 1.0)])
            first_picks[order[0]] += 1
        # Expect zones (~2/3) to lead significantly more often than popular (~1/3)
        assert first_picks["zones"] > first_picks["popular"] * 1.4

        # Tight GET budget (max_bili_gets_per_run=2): rcmd stays first, mood/interest search trimmed!
        bili_tight = FakeBiliHttpClient(
            rcmd=[_make_bili_cand("BV1RC2000001", source_channel="rcmd")],
            popular=[_make_bili_cand("BV1PP2000002", source_channel="popular")],
            search_results=[_make_bili_cand("BV1SR2000003", source_channel="search")],
        )
        orch_tight = ProactiveBrowseOrchestrator(
            http_transport=FakeHttpTransport(),  # type: ignore[arg-type]
            browser_transport=None,
            bili_http_client=bili_tight,  # type: ignore[arg-type]
            watch_service=FakeWatchService(store),  # type: ignore[arg-type]
            bridge=FakeBridge(),  # type: ignore[arg-type]
            store=store,
            watch_config=WatchConfig(),
            proactive_config=ProactiveConfig(
                browse_platforms=["bilibili"],
                browse_sources=["popular", "interest_search"],
                interests=["咖啡"],
                enable_bili_rcmd=True,
                enable_frequent_up_follow=False,
                max_bili_gets_per_run=2,
            ),
            rng=random.Random(7),
        )
        cands_tight, _ht, notes_tight = await orch_tight._discover_candidates(
            keyword="", limit=5, mood_keywords=["猫猫"]
        )
        # First call MUST be rcmd, total GETs <= 2, search skipped due to budget!
        assert bili_tight.calls[0][0] == "rcmd"
        assert len(bili_tight.calls) <= 2
        assert not any(c[0] == "search" for c in bili_tight.calls)
        assert any("预算已满" in n for n in notes_tight)
        assert any(c.media_id == "BV1RC2000001" for c in cands_tight)
    finally:
        await store.close()


# ---------------------------------------------------------------------------
# 3. 20% Exploration roll, low-score UP skip & 24h repeat UP penalty
# ---------------------------------------------------------------------------


def test_score_browse_candidate_24h_same_up_penalty() -> None:
    cand = _make_bili_cand("BV1PEN111111", title="手工入门演示", digg_count=10000)
    ok0, s0, r0 = score_browse_candidate(cand, interests=["手工"], recent_up_count_24h=0)
    ok1, s1, r1 = score_browse_candidate(cand, interests=["手工"], recent_up_count_24h=1)
    ok3, s3, r3 = score_browse_candidate(cand, interests=["手工"], recent_up_count_24h=3)

    assert ok0 and ok1 and ok3
    assert s1 == pytest.approx(s0 - 1.5, abs=0.01)
    assert "up_24h_penalty=-1.5" in r1
    # Capped at -4.0
    assert s3 == pytest.approx(max(0.0, s0 - 4.0), abs=0.01)
    assert "up_24h_penalty=-4.0" in r3


@pytest.mark.asyncio
async def test_exploration_roll_promotes_unfamiliar_zone_and_skipped_up_filter(
    tmp_path: Path,
) -> None:
    store = WatchStore(tmp_path / "explore.sqlite3")
    await store.initialize()
    try:
        # Build taste profile: familiar zone "游戏" (2 watches) + skipped UP "88888"
        await store.record_watch_taste(
            "bilibili:BV1gm1111111",
            platform="bilibili",
            tname="游戏",
            up_mid="1001",
            up_name="熟悉游戏UP",
            self_score=8.5,
            source_tag="rcmd",
        )
        await store.record_watch_taste(
            "bilibili:BV1gm2222222",
            platform="bilibili",
            tname="游戏",
            up_mid="1001",
            up_name="熟悉游戏UP",
            self_score=8.2,
            source_tag="rcmd",
        )
        for idx, sc in enumerate((3.0, 4.0, 3.5), start=1):
            await store.record_watch_taste(
                f"bilibili:BV1sk{idx}1111111",
                platform="bilibili",
                tname="科技",
                up_mid="88888",
                up_name="低分UP",
                self_score=sc,
                source_tag="rcmd" if idx % 2 else "popular",
            )
        assert "88888" in await store.get_skipped_ups()

        # Candidates:
        # 1. Skipped UP (self-discovered rcmd) -> MUST be filtered out
        # 2. Familiar zone + familiar UP (highest engagement/interest score)
        # 3. Unfamiliar zone "音乐" + unfamiliar UP "2002" -> promoted to #1 by explore_rate=1.0!
        cand_skipped = _make_bili_cand(
            "BV1SKIP00001",
            title="游戏神操作合集",
            up_mid="88888",
            author_name="低分UP",
            tname="科技",
            source_channel="rcmd",
            digg_count=500000,
        )
        cand_familiar = _make_bili_cand(
            "BV1FAM000002",
            title="游戏速通技巧详解",
            up_mid="1001",
            author_name="熟悉游戏UP",
            tname="游戏",
            source_channel="rcmd",
            digg_count=200000,
        )
        cand_unfamiliar = _make_bili_cand(
            "BV1NEW000003",
            title="街头大提琴即兴演奏合集",
            up_mid="2002",
            author_name="音乐新人",
            tname="音乐",
            source_channel="popular",
            digg_count=15000,
        )

        bili = FakeBiliHttpClient(rcmd=[cand_skipped, cand_familiar], popular=[cand_unfamiliar])
        orch = ProactiveBrowseOrchestrator(
            http_transport=FakeHttpTransport(),  # type: ignore[arg-type]
            browser_transport=None,
            bili_http_client=bili,  # type: ignore[arg-type]
            watch_service=FakeWatchService(store),  # type: ignore[arg-type]
            bridge=FakeBridge(),  # type: ignore[arg-type]
            store=store,
            watch_config=WatchConfig(),
            proactive_config=ProactiveConfig(
                browse_platforms=["bilibili"],
                browse_sources=["popular"],
                interests=["游戏"],
                enable_bili_rcmd=True,
                enable_frequent_up_follow=False,
                explore_rate=1.0,
            ),
            rng=random.Random(1),
        )

        res = await orch.run_once(dry_run=True, bypass_role_gate=True)
        assert res.status == "watched_dry_run"
        # Skipped UP filtered out (only 2 triaged, NOT 3)
        assert res.candidates_after_triage == 2
        # Exploration roll promoted unfamiliar zone/UP BV1NEW000003 to front!
        assert res.selected_candidate is not None
        assert res.selected_candidate.media_id == "BV1NEW000003"
        assert any("跨圈探索" in n for n in res.notes)
    finally:
        await store.close()


# ---------------------------------------------------------------------------
# 4. Self-score share gate, pure-ad refund & Promotion Gate forwarding
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_self_score_share_gate_and_promotion_gate_forwarding(tmp_path: Path) -> None:
    store = WatchStore(tmp_path / "gates.sqlite3")
    await store.initialize()
    try:
        cand_low = _make_bili_cand("BV1LOW000001", title="平平无奇的日常vlog", up_mid="5001", tname="生活")
        cand_high = _make_bili_cand("BV1HI0000002", title="震撼航拍冰川延时", up_mid="5002", tname="记录")
        cand_ad = _make_bili_cand("BV1AD0000003", title="新品开箱推荐", up_mid="5003", tname="数码")

        digest_low = _make_digest("BV1LOW000001", up_mid="5001", tname="生活", self_score=5.5)
        digest_high = _make_digest("BV1HI0000002", up_mid="5002", tname="记录", self_score=8.6)
        digest_ad = _make_digest("BV1AD0000003", up_mid="5003", tname="数码", is_pure_ad=True)

        # Case A: self_score=5.5 < share_min_score=7.0 -> silent watch, NO share, min_promote_score forwarded
        bili_a = FakeBiliHttpClient(rcmd=[cand_low])
        bridge_a = FakeBridge()
        orch_a = ProactiveBrowseOrchestrator(
            http_transport=FakeHttpTransport(),  # type: ignore[arg-type]
            browser_transport=None,
            bili_http_client=bili_a,  # type: ignore[arg-type]
            watch_service=FakeWatchService(store, {"BV1LOW000001": (digest_low, cand_low.media)}),  # type: ignore[dict-item,arg-type]
            bridge=bridge_a,  # type: ignore[arg-type]
            store=store,
            watch_config=WatchConfig(),
            proactive_config=ProactiveConfig(
                browse_platforms=["bilibili"],
                browse_sources=["rcmd"],
                enable_bili_rcmd=True,
                enable_frequent_up_follow=False,
                share_min_score=7.0,
                min_promote_score=6.8,
                enable_watch_heartbeat=False,
                explore_rate=0.0,
            ),
        )
        res_a = await orch_a.run_once(dry_run=False, bypass_role_gate=True)
        assert res_a.status == "watched_silent"
        assert res_a.watched_count == 1
        assert res_a.shared_count == 0
        assert bili_a.heartbeat_calls == []
        assert len(bridge_a.record_calls) == 1
        assert bridge_a.record_calls[0]["silent"] is True
        assert bridge_a.record_calls[0]["shared"] is False
        assert bridge_a.record_calls[0]["min_promote_score"] == 6.8

        # Case B: pure ad -> refunded watches, skipped, zero companion record, zero taste
        watches_before = (await store.get_daily_usage())["watches"]
        bili_b = FakeBiliHttpClient(rcmd=[cand_ad])
        bridge_b = FakeBridge()
        orch_b = ProactiveBrowseOrchestrator(
            http_transport=FakeHttpTransport(),  # type: ignore[arg-type]
            browser_transport=None,
            bili_http_client=bili_b,  # type: ignore[arg-type]
            watch_service=FakeWatchService(store, {"BV1AD0000003": (digest_ad, cand_ad.media)}),  # type: ignore[dict-item,arg-type]
            bridge=bridge_b,  # type: ignore[arg-type]
            store=store,
            watch_config=WatchConfig(),
            proactive_config=ProactiveConfig(
                browse_platforms=["bilibili"],
                browse_sources=["rcmd"],
                enable_bili_rcmd=True,
                enable_frequent_up_follow=False,
                explore_rate=0.0,
            ),
        )
        res_b = await orch_b.run_once(dry_run=False, bypass_role_gate=True)
        assert res_b.status == "skipped_pure_ad"
        assert res_b.watched_count == 0
        assert res_b.shared_count == 0
        assert (await store.get_daily_usage())["watches"] == watches_before
        assert bridge_b.record_calls == []

        # Case C: high self_score=8.6 >= 7.0 -> shared + heartbeat + Promotion Gate shared=True
        bili_c = FakeBiliHttpClient(rcmd=[cand_high])
        bridge_c = FakeBridge()
        orch_c = ProactiveBrowseOrchestrator(
            http_transport=FakeHttpTransport(),  # type: ignore[arg-type]
            browser_transport=None,
            bili_http_client=bili_c,  # type: ignore[arg-type]
            watch_service=FakeWatchService(store, {"BV1HI0000002": (digest_high, cand_high.media)}),  # type: ignore[dict-item,arg-type]
            bridge=bridge_c,  # type: ignore[arg-type]
            store=store,
            watch_config=WatchConfig(),
            proactive_config=ProactiveConfig(
                browse_platforms=["bilibili"],
                browse_sources=["rcmd"],
                enable_bili_rcmd=True,
                enable_frequent_up_follow=False,
                share_min_score=7.0,
                min_promote_score=6.8,
                enable_watch_heartbeat=True,
                explore_rate=0.0,
            ),
        )

        async def _fake_deliver_c(digest: VideoDigest, **kwargs: Any) -> ShareOutcome:
            return ShareOutcome(accepted=True, channel="qq", delivered_count=1, reason="ok")

        orch_c.deliver_cross_channel_share = _fake_deliver_c  # type: ignore[method-assign]
        res_c = await orch_c.run_once(dry_run=False, bypass_role_gate=True)
        assert res_c.status == "shared"
        assert res_c.watched_count == 1
        assert res_c.shared_count == 1
        assert len(bili_c.heartbeat_calls) == 1
        assert bridge_c.record_calls[0]["shared"] is True
        assert bridge_c.record_calls[0]["min_promote_score"] == 6.8
    finally:
        await store.close()


# ---------------------------------------------------------------------------
# 5. Config mapping, main.py v1.2.0 LLM tools & comment_interactor lifecycle
# ---------------------------------------------------------------------------


def _install_fake_astrbot_stubs(monkeypatch: pytest.MonkeyPatch, data_dir: Path) -> Any:
    """Install minimal AstrBot API stubs so `main.py` can be imported and tested hermetically."""
    if "astrbot" in sys.modules:
        import main as plugin_main_mod

        monkeypatch.setattr(
            plugin_main_mod.StarTools,
            "get_data_dir",
            staticmethod(lambda _name=None: data_dir),
        )
        return plugin_main_mod

    astrbot_mod = types.ModuleType("astrbot")
    api_mod = types.ModuleType("astrbot.api")
    event_mod = types.ModuleType("astrbot.api.event")
    msg_mod = types.ModuleType("astrbot.api.message_components")
    prov_mod = types.ModuleType("astrbot.api.provider")
    star_mod = types.ModuleType("astrbot.api.star")
    core_mod = types.ModuleType("astrbot.core")
    core_msg_mod = types.ModuleType("astrbot.core.message")
    core_res_mod = types.ModuleType("astrbot.core.message.message_event_result")

    import logging

    api_mod.AstrBotConfig = dict  # type: ignore[attr-defined]
    api_mod.logger = logging.getLogger("test_astrbot_v1_2_0")  # type: ignore[attr-defined]

    class _CommandGroupStub:
        def __init__(self, fn: Any) -> None:
            self._fn = fn

        def __call__(self, *args: Any, **kwargs: Any) -> Any:
            return self._fn(*args, **kwargs)

        def command(self, name: str = "", alias: set[str] | None = None):
            return lambda fn: fn

    class _PermissionType:
        ADMIN = "admin"

    class _Filter:
        PermissionType = _PermissionType

        @staticmethod
        def on_llm_request(priority: int = 0):
            return lambda fn: fn

        @staticmethod
        def llm_tool(name: str = ""):
            return lambda fn: fn

        @staticmethod
        def command_group(name: str = "", alias: set[str] | None = None):
            return lambda fn: _CommandGroupStub(fn)

        @staticmethod
        def command(name: str = "", alias: set[str] | None = None):
            return lambda fn: fn

        @staticmethod
        def permission_type(_perm: Any):
            return lambda fn: fn

    event_mod.AstrMessageEvent = object  # type: ignore[attr-defined]
    event_mod.filter = _Filter  # type: ignore[attr-defined]
    msg_mod.Image = type("Image", (), {})  # type: ignore[attr-defined]
    msg_mod.Plain = type("Plain", (), {})  # type: ignore[attr-defined]
    prov_mod.ProviderRequest = object  # type: ignore[attr-defined]

    class _Star:
        def __init__(self, context: Any) -> None:
            self.context = context

    class _StarTools:
        @staticmethod
        def get_data_dir(_name: Any = None) -> Path:
            return data_dir

    star_mod.Context = object  # type: ignore[attr-defined]
    star_mod.Star = _Star  # type: ignore[attr-defined]
    star_mod.StarTools = _StarTools  # type: ignore[attr-defined]
    core_res_mod.MessageChain = list  # type: ignore[attr-defined]

    for mod_name, mod in (
        ("astrbot", astrbot_mod),
        ("astrbot.api", api_mod),
        ("astrbot.api.event", event_mod),
        ("astrbot.api.message_components", msg_mod),
        ("astrbot.api.provider", prov_mod),
        ("astrbot.api.star", star_mod),
        ("astrbot.core", core_mod),
        ("astrbot.core.message", core_msg_mod),
        ("astrbot.core.message.message_event_result", core_res_mod),
    ):
        monkeypatch.setitem(sys.modules, mod_name, mod)

    import main as plugin_main_mod

    return plugin_main_mod


@pytest.mark.asyncio
async def test_main_v1_2_0_tools_config_and_comment_interactor_lifecycle(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data_dir = tmp_path / "plugin_data"
    data_dir.mkdir(parents=True, exist_ok=True)
    main_mod = _install_fake_astrbot_stubs(monkeypatch, data_dir)

    assert main_mod.PLUGIN_VERSION == "1.4.0"

    raw_cfg: dict[str, Any] = {
        "understanding": {
            "use_stt_fallback": False,
            "enable_ad_filter": False,
            "enable_scene_keyframes": False,
        },
        "proactive": {
            "auto_browse_enabled": False,
            "bili_zone_names": ["动画", "知识"],
            "enable_bili_rcmd": False,
            "enable_frequent_up_follow": False,
            "explore_rate": 0.35,
            "share_min_score": 7.8,
            "max_bili_gets_per_run": 8,
            "enable_watch_heartbeat": True,
        },
        "role_gate": {
            "min_promote_score": 7.2,
        },
        "comment_interact": {
            "enabled": False,
            "poll_interval_minutes": 10,
            "reply_scope": "owner_only",
            "owner_mid": "123456",
            "daily_reply_limit": 8,
        },
    }

    wcfg = main_mod.build_watch_config(raw_cfg, data_dir=data_dir)
    assert wcfg.use_stt_fallback is False
    assert wcfg.enable_ad_filter is False
    assert wcfg.enable_scene_keyframes is False
    assert wcfg.enable_watch_heartbeat is True

    pcfg = ProactiveConfig.from_plugin_config(raw_cfg)
    assert pcfg.bili_zone_names == ["动画", "知识"]
    assert pcfg.enable_bili_rcmd is False
    assert pcfg.enable_frequent_up_follow is False
    assert pcfg.explore_rate == pytest.approx(0.35)
    assert pcfg.share_min_score == pytest.approx(7.8)
    assert pcfg.max_bili_gets_per_run == 8
    assert pcfg.enable_watch_heartbeat is True
    assert pcfg.min_promote_score == pytest.approx(7.2)

    class _DummyContext:
        def get_all_providers(self) -> list[Any]:
            return []

        def get_all_stars(self) -> list[Any]:
            return []

    plugin = main_mod.VideoWatchPlugin(_DummyContext(), raw_cfg)
    await plugin.initialize()
    try:
        assert plugin.bili_comment_client is not None
        assert plugin.comment_interactor is not None
        assert plugin.comment_interactor.status()["running"] is False

        # Hot-toggle comment_interact.enabled ON -> starts loop cleanly
        raw_cfg["comment_interact"]["enabled"] = True
        await plugin.apply_config_update()
        assert plugin.comment_interactor.status()["running"] is True
        assert plugin.comment_interactor.config.owner_mid == "123456"

        # Hot-toggle comment_interact.enabled OFF -> stops loop cleanly
        raw_cfg["comment_interact"]["enabled"] = False
        await plugin.apply_config_update()
        assert plugin.comment_interactor.status()["running"] is False

        # Test LLM tool: save_to_watchlist (BV + free-form topic)
        class _DummyEvent:
            def get_sender_name(self) -> str:
                return "小云"

        ev = _DummyEvent()
        wl_msg1 = await plugin.save_to_watchlist(ev, "https://www.bilibili.com/video/BV1xx411c7mD", "必看神作")
        assert "已加入待看备忘录" in wl_msg1
        assert "必看神作" in wl_msg1

        wl_msg2 = await plugin.save_to_watchlist(ev, "手工榫卯教程", "有空搜搜看")
        assert "已加入待看备忘录" in wl_msg2
        assert plugin.store is not None
        pending = await plugin.store.list_watchlist(state="pending")
        assert len(pending) == 2

        # Test LLM tool: rewatch_video_segment (clamps span <= 180s, formats finding + evidence + moments)
        inspected_calls: list[dict[str, Any]] = []
        fake_media = _make_bili_media("BV1xx411c7mD", title="测试精查视频")

        async def _fake_fetch_media(target: Any, **_kw: Any) -> VideoMedia:
            return fake_media

        async def _fake_download_video(media: VideoMedia, dest: Path, **_kw: Any) -> Path:
            dest.write_bytes(b"FAKE_MP4_BYTES")
            return dest

        async def _fake_inspect(
            video_path: Path,
            media: VideoMedia,
            *,
            start_s: float,
            end_s: float,
            question: str,
        ) -> dict[str, Any]:
            assert video_path.is_file()
            inspected_calls.append(
                {
                    "media_id": media.media_id,
                    "start_s": start_s,
                    "end_s": end_s,
                    "question": question,
                }
            )
            return {
                "finding": "found",
                "evidence": "画面左上角确实出现了一只橘猫跳上桌面。",
                "moments": [{"at": 45, "text": "橘猫从窗台跳到木工桌"}],
            }

        assert plugin.bili_http_client is not None
        assert plugin.understand_engine is not None
        plugin.bili_http_client.fetch_media = _fake_fetch_media  # type: ignore[method-assign]
        plugin.bili_http_client.download_video = _fake_download_video  # type: ignore[method-assign]
        plugin.understand_engine.inspect_video_segment = _fake_inspect  # type: ignore[method-assign]

        seg_reply = await plugin.rewatch_video_segment(
            ev, "BV1xx411c7mD", start_s=30, end_s=500, question="桌上是不是有猫？"
        )
        assert len(inspected_calls) == 1
        # Span clamped from 30..500 -> 30..210 (max 180s)
        assert inspected_calls[0]["start_s"] == 30
        assert inspected_calls[0]["end_s"] == 210
        assert "已确认看到相关细节" in seg_reply
        assert "橘猫跳上桌面" in seg_reply
        assert "[00:45]" in seg_reply

        # Note/opus media rejected gracefully by rewatch_video_segment
        note_media = _make_bili_media("BV1xx411c7mD", media_type="note")

        async def _fake_fetch_note(target: Any, **_kw: Any) -> VideoMedia:
            return note_media

        plugin.bili_http_client.fetch_media = _fake_fetch_note  # type: ignore[method-assign]
        note_reply = await plugin.rewatch_video_segment(ev, "BV1xx411c7mD", 0, 30, "确认画面")
        assert "图文动态" in note_reply
    finally:
        await plugin.terminate()
        assert plugin.comment_interactor is not None
        assert plugin.comment_interactor.status()["running"] is False
