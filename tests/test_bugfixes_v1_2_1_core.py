# -*- coding: utf-8 -*-
"""Regression tests for v1.2.1 core-builder bugfixes (#199 #2/#6/#7/#8, #200 #2/#10b, #197 #5)."""

from __future__ import annotations

import asyncio
import sys
import types
from pathlib import Path
from typing import Any

import pytest

from video_watch.companion.bridge import (
    DeliveryWaitResult,
    ShareOutcome,
    ShareTargetOutcome,
)
from video_watch.companion.proactive import (
    ProactiveBrowseOrchestrator,
    ProactiveConfig,
)
from video_watch.companion.reactive import WatchResult
from video_watch.models import (
    BrowseCandidate,
    VideoAuthor,
    VideoDigest,
    VideoMedia,
    VideoStats,
    WatchConfig,
)
from video_watch.providers.douyin.dm_adapter import (
    DouyinPlatformAdapter,
    unbind_shared_runtime,
)
from video_watch.store import WatchStore


def _make_media(
    platform: str = "bilibili",
    media_id: str = "BV1AD9999999",
    *,
    title: str = "测试作品标题",
    duration_s: float = 45.0,
) -> VideoMedia:
    return VideoMedia(
        platform=platform,  # type: ignore[arg-type]
        media_id=media_id,
        bvid=media_id if platform == "bilibili" else "",
        aid=555001 if platform == "bilibili" else 0,
        cid=666001 if platform == "bilibili" else 0,
        media_type="video",
        title=title,
        desc=title,
        share_url=(
            f"https://www.bilibili.com/video/{media_id}"
            if platform == "bilibili"
            else f"https://www.douyin.com/video/{media_id}"
        ),
        duration_ms=int(duration_s * 1000),
        author=VideoAuthor(uid="70001", nickname="测试作者"),
        stats=VideoStats(digg_count=5000, comment_count=100, play_count=40000),
        video_urls=["https://example.invalid/video.mp4"],
        lowbr_video_urls=["https://example.invalid/video_low.mp4"],
        video_codec="avc",
        estimated_video_bytes=3_000_000,
    )


def _make_cand(bvid: str = "BV1AD9999999", *, title: str = "测试广告视频") -> BrowseCandidate:
    media = _make_media("bilibili", bvid, title=title)
    return BrowseCandidate(
        platform="bilibili",
        media_id=bvid,
        media_type="video",
        title=title,
        desc=title,
        author_name="测试作者",
        duration_s=45.0,
        share_url=media.share_url,
        stats=media.stats,
        source_channel="rcmd",
        media=media,
        tname="数码",
        up_mid="70001",
    )


def _make_digest(
    platform: str = "bilibili",
    media_id: str = "BV1AD9999999",
    *,
    is_pure_ad: bool = False,
) -> VideoDigest:
    return VideoDigest(
        platform=platform,  # type: ignore[arg-type]
        media_id=media_id,
        media_key=f"{platform}:{media_id}",
        media_type="video",
        title_or_desc="测试作品标题",
        author_name="测试作者",
        share_url=(
            f"https://www.bilibili.com/video/{media_id}"
            if platform == "bilibili"
            else f"https://www.douyin.com/video/{media_id}"
        ),
        duration_s=45.0,
        summary="纯商业推广视频摘要" if is_pure_ad else "画面清晰的实拍演示内容。",
        confidence="metadata_only" if is_pure_ad else "high",
        mode_used="pure_ad_skipped" if is_pure_ad else "keyframes_audio",
        self_score=None if is_pure_ad else 8.5,
        cacheable=not is_pure_ad,
        is_pure_ad=is_pure_ad,
    )


# ---------------------------------------------------------------------------
# 1. Pure-ad MUST NOT double-refund legitimate watches (#199 #2)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pure_ad_never_decrements_legitimate_watch_usage(tmp_path: Path) -> None:
    store = WatchStore(tmp_path / "ad_no_refund.sqlite3")
    await store.initialize()
    try:
        # Simulate 5 legitimate prior watches already recorded today
        await store.increment_usage(watches=5)
        assert (await store.get_daily_usage())["watches"] == 5

        class _NoIncrementPureAdWatchService:
            """Mirrors real reactive.py:963-964 (skips increment_usage when is_pure_ad=True)."""

            async def watch_ref(self, target: str, **_kw: Any) -> WatchResult:
                return WatchResult(
                    digest=_make_digest("bilibili", "BV1AD1111111", is_pure_ad=True),
                    media=_make_media("bilibili", "BV1AD1111111"),
                    from_cache=False,
                )

            async def watch_media(self, media: VideoMedia, **_kw: Any) -> WatchResult:
                return WatchResult(
                    digest=_make_digest("bilibili", media.media_id, is_pure_ad=True),
                    media=media,
                    from_cache=False,
                )

        class _FakeBili:
            def __init__(self, cands: list[BrowseCandidate]) -> None:
                self.cands = cands

            async def fetch_home_rcmd(self, **_kw: Any) -> list[BrowseCandidate]:
                return list(self.cands)

        class _FakeHttp:
            async def fetch_hot_search(self, limit: int = 10) -> list[Any]:
                return []

        class _FakeBridge:
            async def record_watch_to_companion(self, *a: Any, **kw: Any) -> dict[str, Any]:
                raise AssertionError("pure_ad must never write to companion")

        # Branch 1: watchlist pure-ad
        await store.add_watchlist_item("BV1AD1111111", platform="bilibili")
        orch = ProactiveBrowseOrchestrator(
            http_transport=_FakeHttp(),  # type: ignore[arg-type]
            browser_transport=None,
            bili_http_client=_FakeBili([]),  # type: ignore[arg-type]
            watch_service=_NoIncrementPureAdWatchService(),  # type: ignore[arg-type]
            bridge=_FakeBridge(),  # type: ignore[arg-type]
            store=store,
            watch_config=WatchConfig(),
            proactive_config=ProactiveConfig(
                browse_platforms=["bilibili"],
                browse_sources=["rcmd"],
                enable_bili_rcmd=True,
                enable_frequent_up_follow=False,
            ),
        )
        r1 = await orch.run_once(dry_run=False, bypass_role_gate=True)
        assert r1.status == "skipped_pure_ad"
        assert (await store.get_daily_usage())["watches"] == 5

        # Branch 2: dry_run / silent pure-ad
        orch.bili_http_client = _FakeBili([_make_cand("BV1AD2222222")])  # type: ignore[assignment]
        r2 = await orch.run_once(dry_run=True, bypass_role_gate=True)
        assert r2.status == "skipped_pure_ad"
        assert (await store.get_daily_usage())["watches"] == 5

        # Branch 3: active share pure-ad
        orch.bili_http_client = _FakeBili([_make_cand("BV1AD3333333")])  # type: ignore[assignment]
        r3 = await orch.run_once(dry_run=False, bypass_role_gate=True)
        assert r3.status == "skipped_pure_ad"
        assert (await store.get_daily_usage())["watches"] == 5
    finally:
        await store.close()


# ---------------------------------------------------------------------------
# 2. Multi-target QQ delivery wait & attachment fan-out isolation (#199 #8)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_multi_target_qq_delivery_waits_with_exact_uid_and_filters_attachments(
    tmp_path: Path,
) -> None:
    store = WatchStore(tmp_path / "qq_fanout.sqlite3")
    await store.initialize()
    try:
        wait_calls: list[tuple[str | None, str]] = []
        sent_media_umos: list[list[str] | None] = []

        class _MultiTargetBridge:
            context = object()

            def resolve_qq_target_umos(self, explicit: Any = None) -> list[str]:
                if explicit is not None:
                    return list(explicit)
                return [
                    "aiocqhttp:FriendMessage:user_a",
                    "aiocqhttp:FriendMessage:user_b",
                ]

            def discover_api(self) -> tuple[Any, str, str]:
                return None, "", ""

            async def submit_proactive_share(self, *_a: Any, **_kw: Any) -> ShareOutcome:
                # Target A skipped synchronously; Target B accepted with contact_id
                out_a = ShareTargetOutcome(
                    target_redacted="us***_a",
                    channel="companion_v2",
                    accepted=False,
                    skipped=True,
                    reason="proactive_denied",
                )
                setattr(out_a, "target_user_id", "user_a")
                out_b = ShareTargetOutcome(
                    target_redacted="us***_b",
                    channel="companion_v2",
                    accepted=True,
                    contact_id="cid_b",
                    reason="queued",
                )
                setattr(out_b, "target_user_id", "user_b")
                return ShareOutcome(
                    accepted=True,
                    channel="companion_v2",
                    reason="queued",
                    delivered_count=1,
                    skipped_count=1,
                    outcomes=[out_a, out_b],
                )

            async def wait_for_companion_delivery(
                self, user_id: str | None, contact_id: str, *, timeout_s: float = 35.0
            ) -> DeliveryWaitResult:
                wait_calls.append((user_id, contact_id))
                if user_id == "user_b" and contact_id == "cid_b":
                    return DeliveryWaitResult(delivered=True, status="delivered", reason="ok")
                return DeliveryWaitResult(delivered=False, status="not_found", reason="wrong_uid")

            async def send_qq_video_media(
                self,
                digest: Any,
                *,
                media_file_path: Any = None,
                note_image_paths: Any = None,
                cover_image_path: Any = None,
                max_mb: int = 40,
                target_umos: list[str] | None = None,
            ) -> ShareOutcome:
                sent_media_umos.append(list(target_umos) if target_umos is not None else None)
                return ShareOutcome(accepted=True, channel="qq_media", delivered_count=len(target_umos or []), reason="video_mp4")

        class _FakeBiliDownload:
            async def download_video(self, media: VideoMedia, dest: Path, **_kw: Any) -> Path:
                dest.write_bytes(b"FAKE_H264_MP4_DATA")
                return dest

        orch = ProactiveBrowseOrchestrator(
            http_transport=types.SimpleNamespace(),  # type: ignore[arg-type]
            browser_transport=None,
            bili_http_client=_FakeBiliDownload(),  # type: ignore[arg-type]
            watch_service=types.SimpleNamespace(),  # type: ignore[arg-type]
            bridge=_MultiTargetBridge(),  # type: ignore[arg-type]
            store=store,
            watch_config=WatchConfig(temp_dir=str(tmp_path / "tmp")),
            proactive_config=ProactiveConfig(
                qq_share_mode="message_only",
                bilibili_qq_share_mode="smart_video_miniapp_link",
            ),
        )

        media = _make_media("bilibili", "BV1QQ1111111", duration_s=30.0)
        digest = _make_digest("bilibili", "BV1QQ1111111", is_pure_ad=False)
        res = await orch._deliver_qq_share(
            digest=digest,
            media=media,
            reason="test",
            douyin_card_sent=False,
            bili_card_sent=False,
            administrator_test=False,
        )
        assert res.accepted is True
        assert res.reason == "tier1_video_mp4"
        # wait_for_companion_delivery received exact user_id="user_b", NOT None!
        assert wait_calls == [("user_b", "cid_b")]
        # Phase 4 MP4 sent ONLY to user_b (ZERO orphan video to skipped user_a!)
        assert sent_media_umos == [["aiocqhttp:FriendMessage:user_b"]]

        # Scenario B: Douyin zero-orphan where both accepted synchronously,
        # but user_b is skipped asynchronously during delivery wait!
        wait_calls.clear()
        sent_media_umos.clear()

        class _PartialAsyncSkipBridge(_MultiTargetBridge):
            async def submit_proactive_share(self, *_a: Any, **_kw: Any) -> ShareOutcome:
                out_a = ShareTargetOutcome(
                    target_redacted="us***_a",
                    channel="companion_v2",
                    accepted=True,
                    contact_id="cid_a",
                    reason="queued",
                )
                setattr(out_a, "target_user_id", "user_a")
                out_b = ShareTargetOutcome(
                    target_redacted="us***_b",
                    channel="companion_v2",
                    accepted=True,
                    contact_id="cid_b",
                    reason="queued",
                )
                setattr(out_b, "target_user_id", "user_b")
                return ShareOutcome(
                    accepted=True,
                    channel="companion_v2",
                    reason="queued",
                    delivered_count=2,
                    outcomes=[out_a, out_b],
                )

            async def wait_for_companion_delivery(
                self, user_id: str | None, contact_id: str, *, timeout_s: float = 35.0
            ) -> DeliveryWaitResult:
                wait_calls.append((user_id, contact_id))
                if user_id == "user_a":
                    return DeliveryWaitResult(delivered=True, status="delivered", reason="ok")
                return DeliveryWaitResult(delivered=False, status="skipped", reason="persona_judge_skip")

        class _FakeDyHttp:
            async def download_video(self, media: VideoMedia, dest: Path, **_kw: Any) -> Path:
                dest.write_bytes(b"FAKE_DOUYIN_MP4")
                return dest

        orch.bridge = _PartialAsyncSkipBridge()  # type: ignore[assignment]
        orch.http_transport = _FakeDyHttp()  # type: ignore[assignment]
        dy_media = _make_media("douyin", "7123456789012345678", duration_s=20.0)
        dy_digest = _make_digest("douyin", "7123456789012345678")

        res_dy = await orch._deliver_douyin_qq_zero_orphan(
            digest=dy_digest,
            media=dy_media,
            reason="test",
            douyin_card_sent=False,
            administrator_test=False,
        )
        assert res_dy.accepted is True
        assert wait_calls == [("user_a", "cid_a"), ("user_b", "cid_b")]
        # Only user_a confirmed delivered -> MP4 sent ONLY to user_a!
        assert sent_media_umos == [["aiocqhttp:FriendMessage:user_a"]]
    finally:
        await store.close()


# ---------------------------------------------------------------------------
# 3. DouyinPlatformAdapter hot-syncs douyin_dm.* config (#200 #2)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_douyin_adapter_attach_shared_runtime_syncs_watch_config() -> None:
    unbind_shared_runtime()
    adapter = DouyinPlatformAdapter(
        {
            "id": "douyin_main",
            "type": "douyin",
            "enable": True,
            "watched_conversations": ["A"],
            "active_poll_seconds": 4,
            "idle_poll_seconds": 18,
        },
        {},
        asyncio.Queue(),
    )
    try:
        assert adapter.get_watched_conversations() == ["A"]
        assert adapter._active_poll_interval() == 4.0
        assert adapter._idle_poll_interval() == 18.0

        fake_mgr = types.SimpleNamespace(
            is_shutting_down=False,
            set_dm_pinned=lambda _pinned: None,
        )
        fake_dm = types.SimpleNamespace()

        # Dashboard edits watched_conversations=["B"], active=10s, idle=45s -> takes effect live!
        adapter.attach_shared_runtime(
            fake_mgr,  # type: ignore[arg-type]
            fake_dm,  # type: ignore[arg-type]
            watch_config=WatchConfig(
                dm_watched_conversations=["B"],
                dm_active_poll_seconds=10.0,
                dm_idle_poll_seconds=45.0,
            ),
        )
        assert adapter.get_watched_conversations() == ["B"]
        assert adapter._active_poll_interval() == 10.0
        assert adapter._idle_poll_interval() == 45.0

        # Clearing watched_conversations=[] on subsequent hot-reload clears live adapter too!
        adapter.attach_shared_runtime(
            fake_mgr,  # type: ignore[arg-type]
            fake_dm,  # type: ignore[arg-type]
            watch_config=WatchConfig(
                dm_watched_conversations=[],
                dm_active_poll_seconds=6.0,
                dm_idle_poll_seconds=25.0,
            ),
        )
        assert adapter.get_watched_conversations() == []
        assert adapter._active_poll_interval() == 6.0
        assert adapter._idle_poll_interval() == 25.0
    finally:
        await adapter.terminate()
        unbind_shared_runtime()


# ---------------------------------------------------------------------------
# 4. main.py v1.2.1: browser_transport hot-reload, rewatch routing/timestamps,
#    media drop handler detach on terminate, and reset_all_runtime_breakers
# ---------------------------------------------------------------------------


def _load_main_with_stubs(monkeypatch: pytest.MonkeyPatch, data_dir: Path) -> Any:
    if "astrbot" in sys.modules:
        import main as plugin_main_mod

        monkeypatch.setattr(
            plugin_main_mod.StarTools,
            "get_data_dir",
            staticmethod(lambda _name=None: data_dir),
        )
        return plugin_main_mod

    import logging

    astrbot_mod = types.ModuleType("astrbot")
    api_mod = types.ModuleType("astrbot.api")
    event_mod = types.ModuleType("astrbot.api.event")
    msg_mod = types.ModuleType("astrbot.api.message_components")
    prov_mod = types.ModuleType("astrbot.api.provider")
    star_mod = types.ModuleType("astrbot.api.star")
    core_mod = types.ModuleType("astrbot.core")
    core_msg_mod = types.ModuleType("astrbot.core.message")
    core_res_mod = types.ModuleType("astrbot.core.message.message_event_result")

    api_mod.AstrBotConfig = dict  # type: ignore[attr-defined]
    api_mod.logger = logging.getLogger("test_astrbot_v1_2_1")  # type: ignore[attr-defined]

    class _CmdGrp:
        def __init__(self, fn: Any) -> None:
            self._fn = fn

        def __call__(self, *a: Any, **kw: Any) -> Any:
            return self._fn(*a, **kw)

        def command(self, name: str = "", alias: set[str] | None = None):
            return lambda fn: fn

    class _Perm:
        ADMIN = "admin"

    class _Filter:
        PermissionType = _Perm

        @staticmethod
        def on_llm_request(priority: int = 0):
            return lambda fn: fn

        @staticmethod
        def llm_tool(name: str = ""):
            return lambda fn: fn

        @staticmethod
        def command_group(name: str = "", alias: set[str] | None = None):
            return lambda fn: _CmdGrp(fn)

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
async def test_main_v1_2_1_browser_hot_reload_rewatch_douyin_breakers_and_detach(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data_dir = tmp_path / "data_v121"
    data_dir.mkdir(parents=True, exist_ok=True)
    main_mod = _load_main_with_stubs(monkeypatch, data_dir)

    assert main_mod.PLUGIN_VERSION == "1.4.0"
    # Timestamp parser edge cases
    assert main_mod._parse_segment_timestamp(30) == 30
    assert main_mod._parse_segment_timestamp("01:20") == 80
    assert main_mod._parse_segment_timestamp("01:02:03") == 3723
    assert main_mod._parse_segment_timestamp("1分25秒") == 85
    assert main_mod._parse_segment_timestamp("45s") == 45
    assert main_mod._parse_segment_timestamp(float("nan")) is None
    assert main_mod._parse_segment_timestamp("not-a-time") is None
    assert main_mod._parse_segment_timestamp(True) is None

    raw_cfg: dict[str, Any] = {
        "browser": {
            "enable_browser_fallback": False,
            "page_timeout_s": 25,
        }
    }

    class _DummyCtx:
        def get_all_providers(self) -> list[Any]:
            return []

        def get_all_stars(self) -> list[Any]:
            return []

    plugin = main_mod.VideoWatchPlugin(_DummyCtx(), raw_cfg)
    await plugin.initialize()

    try:
        # 1. apply_config_update() MUST hot-reload browser_transport.config (#199 #6)
        assert plugin.browser_transport is not None
        assert plugin.browser_transport.config.browser_enabled is False
        raw_cfg["browser"]["enable_browser_fallback"] = True
        raw_cfg["browser"]["page_timeout_s"] = 40
        await plugin.apply_config_update()
        assert plugin.browser_transport.config.browser_enabled is True
        assert plugin.browser_transport.config.browser_nav_timeout_s == 40.0

        # 2. rewatch_video_segment handles douyin:<id>, routes through reactive._fetch_media_with_fallback,
        #    parses MM:SS, swaps reversed timestamps, and handles invalid timestamps cleanly (#199 #7)
        fallback_refs: list[Any] = []
        inspected: list[dict[str, Any]] = []
        dy_media = _make_media("douyin", "7123456789012345678", title="抖音测试实拍")

        async def _fake_fetch_fallback(ref: Any, *, include_comments: bool, comment_count: int) -> VideoMedia:
            fallback_refs.append((ref.platform, ref.media_id))
            return dy_media

        async def _fake_dy_download(media: VideoMedia, dest: Path, **_kw: Any) -> Path:
            dest.write_bytes(b"FAKE_DY_MP4")
            return dest

        async def _fake_inspect(
            video_path: Path, media: VideoMedia, *, start_s: float, end_s: float, question: str
        ) -> dict[str, Any]:
            inspected.append({"platform": media.platform, "start_s": start_s, "end_s": end_s})
            return {"finding": "found", "evidence": "镜头切到了街角咖啡馆。", "moments": [{"at": 90, "text": "咖啡杯特写"}]}

        assert plugin.reactive is not None
        assert plugin.http_transport is not None
        assert plugin.understand_engine is not None
        plugin.reactive._fetch_media_with_fallback = _fake_fetch_fallback  # type: ignore[method-assign]
        plugin.http_transport.download_video = _fake_dy_download  # type: ignore[method-assign]
        plugin.understand_engine.inspect_video_segment = _fake_inspect  # type: ignore[method-assign]

        # Reversed MM:SS timestamps ("02:00" .. "01:20") -> swapped to 80..120, routed to Douyin!
        out_dy = await plugin.rewatch_video_segment(
            object(), "douyin:7123456789012345678", "02:00", "01:20", "确认杯子颜色"
        )
        assert fallback_refs == [("douyin", "7123456789012345678")]
        assert inspected == [{"platform": "douyin", "start_s": 80, "end_s": 120}]
        assert "已确认看到相关细节" in out_dy
        assert "街角咖啡馆" in out_dy

        # Invalid timestamp returns friendly error instead of crashing
        out_bad = await plugin.rewatch_video_segment(
            object(), "douyin:7123456789012345678", "bad_ts", "90", "检查"
        )
        assert "格式无效" in out_bad

        # 3. reset_all_runtime_breakers resets bili_http_client.risk_gate + bili_comment_client cooldowns (#200 #10b)
        assert plugin.bili_http_client is not None
        plugin.bili_http_client.risk_gate.record_risk_hit("search")
        assert plugin.bili_http_client.risk_gate.is_blocked("search") is True

        comment_cleared = False

        def _fake_clear_cooldowns() -> None:
            nonlocal comment_cleared
            comment_cleared = True

        assert plugin.bili_comment_client is not None
        monkeypatch.setattr(
            plugin.bili_comment_client,
            "clear_cooldowns",
            _fake_clear_cooldowns,
            raising=False,
        )
        cleared = plugin.reset_all_runtime_breakers()
        assert cleared["bili_http_risk_gate"] is True
        assert cleared["bili_comment_cooldowns"] is True
        assert plugin.bili_http_client.risk_gate.is_blocked("search") is False
        assert comment_cleared is True
    finally:
        await plugin.terminate()

    # 4. _resolve_data_dir falls back to data/plugin_data/<plugin_name> (NEVER system temp dir!)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        main_mod.StarTools,
        "get_data_dir",
        staticmethod(lambda _name: (_ for _ in ()).throw(RuntimeError("no StarTools"))),
    )
    resolved_fb = plugin._resolve_data_dir()
    assert resolved_fb == Path("data") / "plugin_data" / main_mod.PLUGIN_NAME
    assert resolved_fb.is_dir()
