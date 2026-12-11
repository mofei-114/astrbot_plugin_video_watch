"""Comprehensive unit tests for `-1 = 无上限` (unlimited hard caps) and post-PR #9-#12 fixes."""

from __future__ import annotations

import asyncio
import json
import random
import types
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.test_companion_bridge import _sample_digest
from tests.test_web_api import _FakeAstrBotContext, _FakeReq, _FakeSaveableDict
from video_watch.companion.bridge import CompanionBridge, CompanionBridgeConfig
from video_watch.companion.comment_interact import (
    BilibiliCommentInteractor,
    CommentInteractConfig,
)
from video_watch.companion.proactive import (
    ProactiveBrowseOrchestrator,
    ProactiveConfig,
    choose_organic_session_share_count,
    score_browse_candidate,
)
from video_watch.companion.role_gate import RoleBrowseDecision, RoleCommentDecision
from video_watch.models import (
    UNLIMITED_CAP,
    BrowseCandidate,
    VideoDigest,
    VideoMedia,
    WatchConfig,
    format_cap_display,
    is_unlimited_cap,
    parse_cap_int,
)
from video_watch.providers.bilibili.comment_client import CommentInboxItem
from video_watch.store import WatchStore
from video_watch.web.api import _UNLIMITED_CAP_KEYS, VideoWatchWebAPI


def test_unlimited_cap_helpers_and_schema_hints() -> None:
    assert UNLIMITED_CAP == -1
    assert is_unlimited_cap(-1) is True
    assert is_unlimited_cap(-1.0) is True
    assert is_unlimited_cap(0) is False
    assert is_unlimited_cap(10) is False
    assert is_unlimited_cap(None) is False
    assert is_unlimited_cap(True) is False
    assert is_unlimited_cap(float("nan")) is False

    # parse_cap_int edge cases
    assert parse_cap_int(-1, 20, min_positive=1) == -1
    assert parse_cap_int("-1", 20, min_positive=1) == -1
    assert parse_cap_int(0, 5, min_positive=0) == 0
    assert parse_cap_int(0, 20, min_positive=1) == 1
    assert parse_cap_int(-2, 20, min_positive=1) == 20
    assert parse_cap_int(-99, 5, min_positive=0) == 5
    assert parse_cap_int(True, 20, min_positive=1) == 20
    assert parse_cap_int("invalid", 20, min_positive=1) == 20
    assert parse_cap_int(999, 24, min_positive=1, max_positive=168) == 168
    assert parse_cap_int(-1, 24, min_positive=1, max_positive=168) == -1

    assert format_cap_display(-1) == "不限"
    assert format_cap_display(0) == "0"
    assert format_cap_display(20) == "20"

    # Verify all 18 hard-cap keys in _conf_schema.json mention `-1` and keep options/labels parity
    schema_path = Path(__file__).resolve().parent.parent / "_conf_schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    assert len(_UNLIMITED_CAP_KEYS) == 18
    assert ("comment_interact", "douyin_daily_reply_limit") in _UNLIMITED_CAP_KEYS
    for sec, key in _UNLIMITED_CAP_KEYS:
        item = schema[sec]["items"][key]
        assert "-1" in str(item.get("hint") or ""), f"{sec}.{key} hint missing -1 guidance"
    for sec_obj in schema.values():
        for item in (sec_obj.get("items") or {}).values():
            if "labels" in item and "options" in item:
                assert len(item["labels"]) == len(item["options"])


def test_all_15_caps_mapping_across_watch_proactive_comment_and_main(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_main_v1_3_0 import _load_main_with_stubs

    plugin_main = _load_main_with_stubs(monkeypatch, tmp_path)

    nested_unlimited = {
        "extract": {
            "max_video_bytes_mb": -1,
            "max_duration_s": -1,
            "max_note_images": -1,
        },
        "browser": {
            "max_runs_before_recycle": -1,
        },
        "proactive": {
            "daily_watch_limit": -1,
            "daily_share_limit": -1,
            "max_shares_per_session": -1,
            "max_bili_gets_per_run": -1,
            "max_candidates_per_run": -1,
            "max_bili_watch_duration_s": -1,
            "qq_video_max_mb": -1,
            "qq_video_max_duration_s": -1,
            "watchlist_ttl_hours": -1,
            "watchlist_nudge_lead_hours": -1,
        },
        "role_gate": {
            "daily_activity_cap": -1,
        },
        "comment_interact": {
            "daily_reply_limit": -1,
            "max_item_age_hours": -1,
        },
    }

    wcfg_direct = WatchConfig.from_mapping(nested_unlimited)
    assert wcfg_direct.max_download_bytes == -1
    assert wcfg_direct.native_video_max_duration_s == -1.0
    assert wcfg_direct.max_video_duration_s == -1.0
    assert wcfg_direct.max_note_images == -1
    assert wcfg_direct.browser_max_runs_before_restart == -1
    assert wcfg_direct.daily_watch_soft_cap == -1
    assert wcfg_direct.daily_watch_hard_cap == -1
    assert wcfg_direct.daily_share_cap == -1
    assert wcfg_direct.qq_video_max_duration_s == -1
    assert wcfg_direct.max_bili_watch_duration_s == -1.0
    assert wcfg_direct.max_shares_per_session == -1
    assert wcfg_direct.daily_activity_cap == -1

    wcfg_main = plugin_main.build_watch_config(nested_unlimited, data_dir=tmp_path)
    assert wcfg_main.daily_watch_soft_cap == -1
    assert wcfg_main.daily_watch_hard_cap == -1  # NEVER clamped to 40!
    assert wcfg_main.daily_share_cap == -1
    assert wcfg_main.max_download_bytes == -1
    assert wcfg_main.native_video_max_duration_s == -1.0
    assert wcfg_main.max_video_duration_s == -1.0
    assert wcfg_main.max_note_images == -1
    assert wcfg_main.browser_max_runs_before_restart == -1
    assert wcfg_main.qq_video_max_duration_s == -1
    assert wcfg_main.max_bili_watch_duration_s == -1.0
    assert wcfg_main.max_shares_per_session == -1
    assert wcfg_main.daily_activity_cap == -1
    # Watchlist -1 normalizes cleanly to 0 (= never expire / disabled)
    assert wcfg_main.watchlist_ttl_hours == 0
    assert wcfg_main.watchlist_nudge_lead_hours == 0

    pcfg = ProactiveConfig.from_plugin_config(nested_unlimited)
    assert pcfg.daily_watch_limit == -1
    assert pcfg.daily_share_limit == -1
    assert pcfg.max_shares_per_session == -1
    assert pcfg.max_bili_gets_per_run == -1
    assert pcfg.max_candidates_per_run == -1
    assert pcfg.max_bili_watch_duration_s == -1
    assert pcfg.qq_video_max_mb == -1
    assert pcfg.qq_video_max_duration_s == -1
    assert pcfg.daily_activity_cap == -1
    assert pcfg.watchlist_ttl_hours == 0
    assert pcfg.watchlist_nudge_lead_hours == 0

    ccfg = CommentInteractConfig.from_plugin_config(nested_unlimited)
    assert ccfg.daily_reply_limit == -1
    assert ccfg.max_item_age_hours == -1
    assert ccfg.daily_activity_cap == -1

    # Explicit 0 preserves disabled semantics for share/activity/reply limits
    zero_cfg = {
        "proactive": {"daily_share_limit": 0},
        "role_gate": {"daily_activity_cap": 0},
        "comment_interact": {"daily_reply_limit": 0},
    }
    assert ProactiveConfig.from_plugin_config(zero_cfg).daily_share_limit == 0
    assert ProactiveConfig.from_plugin_config(zero_cfg).daily_activity_cap == 0
    assert CommentInteractConfig.from_plugin_config(zero_cfg).daily_reply_limit == 0


@pytest.mark.asyncio
async def test_store_check_daily_budget_unlimited_vs_zero(tmp_path: Path) -> None:
    store = WatchStore(tmp_path / "budget.sqlite3")
    await store.initialize()
    try:
        await store.increment_usage(watches=120, shares=80, tokens_est=999_999)

        unlimited_cfg = WatchConfig(
            daily_watch_soft_cap=-1,
            daily_watch_hard_cap=-1,
            daily_share_cap=-1,
            daily_token_soft_cap=-1,
            daily_token_hard_cap=-1,
        )
        b_watch = await store.check_daily_budget(unlimited_cfg, for_share=False)
        assert b_watch.allowed is True
        assert b_watch.soft_exceeded is False
        assert b_watch.hard_exceeded is False

        b_share = await store.check_daily_budget(unlimited_cfg, for_share=True)
        assert b_share.allowed is True
        assert b_share.hard_exceeded is False

        # Explicit 0 still disables sharing!
        zero_share_cfg = WatchConfig(
            daily_watch_soft_cap=-1,
            daily_watch_hard_cap=-1,
            daily_share_cap=0,
        )
        b_zero = await store.check_daily_budget(zero_share_cfg, for_share=True)
        assert b_zero.allowed is False
        assert b_zero.hard_exceeded is True
        assert "shares_cap" in b_zero.reason
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_proactive_unlimited_caps_and_zero_share_disabled(tmp_path: Path) -> None:
    # 1. choose_organic_session_share_count lifts hard 3 ceiling when max_shares_per_session == -1
    assert (
        choose_organic_session_share_count(
            5,
            max_shares_per_session=-1,
            remaining_daily_cap=-1,
            available_candidates=6,
            rng=random.Random(1),
        )
        == 5
    )
    assert (
        choose_organic_session_share_count(
            6,
            max_shares_per_session=-1,
            remaining_daily_cap=4,
            available_candidates=8,
            rng=random.Random(1),
        )
        == 4
    )
    assert (
        choose_organic_session_share_count(
            3,
            max_shares_per_session=-1,
            remaining_daily_cap=0,
            available_candidates=5,
            rng=random.Random(1),
        )
        == 0
    )

    # 2. score_browse_candidate skips duration filter when max_duration_s == -1
    long_cand = BrowseCandidate(
        platform="bilibili",
        media_id="BV1long123456",
        title="超长公开课全集",
        author_name="课堂君",
        duration_s=7200.0,
    )
    ok_long, _score, _reason = score_browse_candidate(
        long_cand, interests=[], max_duration_s=-1.0
    )
    assert ok_long is True

    # 3. ProactiveBrowseOrchestrator run_once with daily_watch_limit=-1 & daily_share_limit=-1
    store = WatchStore(tmp_path / "pro.sqlite3")
    await store.initialize()
    try:
        await store.increment_usage(watches=60, shares=60)

        seen_role_gate_quota: list[int | None] = []
        seen_discover_limits: list[int] = []

        class _FakeRoleGate:
            async def evaluate(self, **kwargs: Any) -> RoleBrowseDecision:
                seen_role_gate_quota.append(kwargs.get("share_quota_remaining"))
                return RoleBrowseDecision(
                    allow_browse=True,
                    allow_share=True,
                    share_count_hint=1,
                    reason="空闲",
                )

        class _FakeWatchService:
            async def watch_media(self, *_a: Any, **_kw: Any) -> Any:
                return SimpleNamespace(digest=_sample_digest("bilibili"), media=None)

            async def watch_ref(self, *_a: Any, **_kw: Any) -> Any:
                return SimpleNamespace(digest=_sample_digest("bilibili"), media=None)

        class _FakeHttp:
            async def fetch_hot_topics(self, limit: int = 10) -> list[Any]:
                return []

        bridge = CompanionBridge(context=None, config=CompanionBridgeConfig())

        orch = ProactiveBrowseOrchestrator(
            http_transport=_FakeHttp(),  # type: ignore[arg-type]
            browser_transport=None,
            watch_service=_FakeWatchService(),  # type: ignore[arg-type]
            bridge=bridge,
            store=store,
            watch_config=WatchConfig(max_note_images=-1, max_video_duration_s=-1.0),
            proactive_config=ProactiveConfig(
                daily_watch_limit=-1,
                daily_share_limit=-1,
                max_shares_per_session=-1,
                max_candidates_per_run=-1,
                max_bili_gets_per_run=-1,
                max_bili_watch_duration_s=-1,
                qq_video_max_mb=-1,
                qq_video_max_duration_s=-1,
                daily_activity_cap=-1,
            ),
            role_gate=_FakeRoleGate(),  # type: ignore[arg-type]
        )

        async def _fake_discover(**kwargs: Any) -> tuple[list[BrowseCandidate], list[Any], list[str]]:
            seen_discover_limits.append(int(kwargs.get("limit", 0)))
            return [long_cand], [], []

        async def _fake_deliver(*_a: Any, **_kw: Any) -> Any:
            return SimpleNamespace(
                accepted=True,
                channel="qq",
                reason="ok",
                delivered_count=1,
                skipped_count=0,
                failed_count=0,
                outcomes=[],
            )

        orch._discover_candidates = _fake_discover  # type: ignore[method-assign]
        orch.deliver_cross_channel_share = _fake_deliver  # type: ignore[method-assign]

        res = await orch.run_once(dry_run=False)
        assert res.status == "shared"
        assert res.shared_count == 1
        # Passed None to role_gate so role_gate doesn't falsely block on <= 0!
        assert seen_role_gate_quota == [None]
        # Internal memory guard 50 when max_candidates_per_run == -1
        assert seen_discover_limits == [50]

        # 4. Explicit daily_share_limit == 0 MUST still block sharing (`watched_share_capped`)
        orch.proactive_config.daily_share_limit = 0
        long_cand2 = BrowseCandidate(
            platform="bilibili",
            media_id="BV1long223456",
            title="另一条视频",
            author_name="课堂君2",
            duration_s=100.0,
        )

        async def _fake_discover2(**_kw: Any) -> tuple[list[BrowseCandidate], list[Any], list[str]]:
            return [long_cand2], [], []

        orch._discover_candidates = _fake_discover2  # type: ignore[method-assign]
        res_zero = await orch.run_once(dry_run=False, bypass_role_gate=True)
        assert res_zero.status == "watched_share_capped"
        assert res_zero.shared_count == 0
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_comment_interact_unlimited_reply_limit_and_age(tmp_path: Path) -> None:
    now_ts = datetime(2025, 10, 9, 4, 0, tzinfo=timezone.utc).timestamp()
    store = WatchStore(
        tmp_path / "ci.sqlite3",
        clock=lambda: now_ts,
        date_fn=lambda: "2025-10-09",
    )
    await store.initialize()
    try:
        # Seed 25 replies today (way above default 10)
        for idx in range(25):
            await store.record_comment_interaction(
                rpid=1000 + idx,
                feed_kind="at",
                bvid="BV1xx411c7mD",
                oid=100,
                sender_mid="2000",
                sender_name="路人",
                incoming_text="hi",
                reply_text="hello",
                decision="reply",
                created_at=now_ts - 60.0,
            )
        assert await store.count_comment_replies_today() == 25

        # Very old comment (500 hours ago!) should NOT be dropped when max_item_age_hours == -1
        old_item = CommentInboxItem(
            feed_kind="at",
            rpid=999001,
            oid=100,
            reply_type=1,
            root_id=999001,
            parent_id=999001,
            business_id=1,
            bvid="BV1xx411c7mD",
            sender_mid="3000",
            sender_name="老朋友",
            content="这条视频真不错",
            title="测试视频",
            event_time=int(now_ts - 500 * 3600),
        )

        posted: list[str] = []

        class _FakeCommentClient:
            auth = SimpleNamespace(is_logged_in=lambda: True, self_mid=10001)

            async def fetch_at_feed(self, limit: int = 20) -> list[CommentInboxItem]:
                return [old_item]

            async def fetch_reply_feed(self, limit: int = 20) -> list[CommentInboxItem]:
                return []

            async def post_comment_reply(self, item: CommentInboxItem, text: str) -> dict[str, Any]:
                posted.append(text)
                return {"ok": True, "rpid": 888888}

            def status(self) -> dict[str, Any]:
                return {}

        class _FakeRoleGate:
            async def evaluate_comment_interaction(self, **_kw: Any) -> RoleCommentDecision:
                return RoleCommentDecision(
                    allow_reply=True,
                    max_replies_this_round=2,
                    reason="空闲",
                )

        bridge = CompanionBridge(context=None, config=CompanionBridgeConfig())
        interactor = BilibiliCommentInteractor(
            comment_client=_FakeCommentClient(),  # type: ignore[arg-type]
            watch_service=None,
            bridge=bridge,
            role_gate=_FakeRoleGate(),  # type: ignore[arg-type]
            store=store,
            config=CommentInteractConfig(
                enabled=True,
                daily_reply_limit=-1,
                max_item_age_hours=-1,
                watch_video_before_reply=False,
                record_to_companion=False,
                min_reply_interval_s=45,
            ),
            clock=lambda: now_ts,
        )

        async def _fake_compose(*_a: Any, **_kw: Any) -> tuple[str, str, str, str, str]:
            return "reply", "确实很耐看！", "ok", "p1", "chat"

        interactor._compose_reply_decision = _fake_compose  # type: ignore[method-assign]

        summary = await interactor.run_once(respect_role_gate=True, dry_run=False)
        assert summary["status"] == "ok"
        assert summary["replied_count"] == 1
        assert summary["daily_reply_limit"] == -1
        assert summary["reply_quota_remaining"] == -1
        assert posted == ["确实很耐看！"]

        # Explicit 0 still blocks via daily_cap_reached
        interactor.config.daily_reply_limit = 0
        summary_zero = await interactor.run_once(respect_role_gate=True, dry_run=False)
        assert summary_zero["status"] == "daily_cap_reached"
        assert summary_zero["reply_quota_remaining"] == 0
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_bridge_unlimited_activity_cap_dedup_and_qq_media_unlimited(tmp_path: Path) -> None:
    calls: list[dict[str, Any]] = []

    class _FakeMC:
        async def record_persona_life(self, *, content: str, **kwargs: Any) -> str:
            calls.append({"content": content, **kwargs})
            return f"mc-{len(calls)}"

    class _FakeCtx:
        def __init__(self) -> None:
            self.sent_chains: list[Any] = []

        def get_registered_star(self, name: str) -> Any:
            if name == "astrbot_plugin_memory_companion":
                return SimpleNamespace(star_cls=SimpleNamespace(memory_companion=_FakeMC()))
            return None

        def get_all_stars(self) -> list[Any]:
            return []

        async def send_message(self, umo: str, chain: Any) -> None:
            self.sent_chains.append((umo, chain))

    fake_ctx = _FakeCtx()
    bridge = CompanionBridge(
        context=fake_ctx,
        config=CompanionBridgeConfig(standalone_fallback_umos=["aiocqhttp:FriendMessage:123456"]),
    )
    at = datetime(2026, 12, 9, 10, 0, tzinfo=timezone.utc)

    # 1. daily_activity_cap=-1 allows >2 distinct writes while still deduping identical media_id
    for i in range(4):
        d = VideoDigest(
            platform="bilibili",
            media_id=f"BV1unlim0000{i}",
            title_or_desc=f"作品{i}",
            author_name="作者",
            summary="好看",
            self_score=8.5,
        )
        res = await bridge.record_watch_to_companion(d, silent=True, daily_activity_cap=-1, now=at)
        assert res["ok"] is True and res["w2_pushed"] is True
    assert len(calls) == 4

    # Duplicate of item 0 MUST still be deduplicated!
    dup_d = VideoDigest(
        platform="bilibili",
        media_id="BV1unlim00000",
        title_or_desc="作品0",
        author_name="作者",
        summary="好看",
        self_score=8.5,
    )
    dup_res = await bridge.record_watch_to_companion(
        dup_d, silent=True, daily_activity_cap=-1, now=at
    )
    assert dup_res["w3_status"] == "already_recorded"
    assert len(calls) == 4

    # Explicit daily_activity_cap=0 MUST stay disabled
    zero_res = await bridge.record_watch_to_companion(
        VideoDigest(
            platform="bilibili",
            media_id="BV1zero000001",
            title_or_desc="禁用测试",
            author_name="作者",
            summary="好看",
            self_score=9.0,
        ),
        silent=True,
        daily_activity_cap=0,
        now=at,
    )
    assert zero_res["ok"] is False and zero_res["w3_status"] == "cap_disabled"

    # 2. send_qq_video_media(max_mb=-1) accepts >1MB video AND passes >6 note images without truncating!
    big_mp4 = tmp_path / "big.mp4"
    big_mp4.write_bytes(b"\x00" * 1_500_000)
    out_vid = await bridge.send_qq_video_media(
        _sample_digest("bilibili"),
        media_file_path=big_mp4,
        max_mb=-1,
        target_umos=["aiocqhttp:FriendMessage:123456"],
    )
    assert out_vid.accepted is True
    assert out_vid.outcomes[0].reason == "video_mp4"

    note_imgs = []
    for idx in range(8):
        p = tmp_path / f"img_{idx}.png"
        p.write_bytes(b"\x89PNG\r\n\x1a\n" + b"x" * 64)
        note_imgs.append(p)
    note_digest = VideoDigest(
        platform="douyin",
        media_id="7582910482910482910",
        media_type="note",
        title_or_desc="8张图集",
        summary="图集摘要",
    )
    out_note = await bridge.send_qq_video_media(
        note_digest,
        note_image_paths=note_imgs,
        max_mb=-1,
        target_umos=["aiocqhttp:FriendMessage:123456"],
    )
    assert out_note.accepted is True
    assert out_note.outcomes[0].reason == "note_images"
    last_chain = fake_ctx.sent_chains[-1][1]
    assert len(getattr(last_chain, "chain", [])) == 8


@pytest.mark.asyncio
async def test_web_api_unlimited_caps_validation_status_and_routes(tmp_path: Path) -> None:
    store = WatchStore(tmp_path / "api_caps.sqlite3")
    await store.initialize()
    ctx = _FakeAstrBotContext()
    preview_calls: list[dict[str, Any]] = []

    class _FakeRoleGate:
        def status(self) -> dict[str, Any]:
            return {"gate_mode": "auto"}

        async def evaluate_role_gate_preview(self, **kwargs: Any) -> dict[str, Any]:
            preview_calls.append(dict(kwargs))
            return {"allow_browse": True, "allow_share": True}

        async def evaluate_comment_gate_preview(self, **_kw: Any) -> dict[str, Any]:
            return {"allow_reply": True}

    class _MiniPlugin:
        PLUGIN_VERSION = "1.3.3"

        def __init__(self) -> None:
            self.context = ctx
            self.config = _FakeSaveableDict()
            self.watch_config = WatchConfig()
            self.store = store
            self.role_gate = _FakeRoleGate()
            self.comment_interactor = SimpleNamespace(
                status=lambda: {
                    "enabled": True,
                    "running": False,
                    "reply_scope": "all",
                    "daily_reply_limit": self.config.get("comment_interact", {}).get("daily_reply_limit", 10),
                }
            )

        async def apply_config_update(self) -> None:
            return None

    plugin = _MiniPlugin()
    req_holder: dict[str, Any] = {"req": _FakeReq(username="admin", body={})}
    api = VideoWatchWebAPI(plugin, request_getter=lambda: req_holder["req"])
    try:
        assert len(api.route_specs()) == 42

        # 1. Save -1 on ALL 15 unlimited cap keys + watchlist -1 -> 0 normalization
        patch: dict[str, dict[str, Any]] = {}
        for sec, key in _UNLIMITED_CAP_KEYS:
            patch.setdefault(sec, {})[key] = -1
        patch["proactive"]["watchlist_ttl_hours"] = -1
        patch["proactive"]["watchlist_nudge_lead_hours"] = -1

        req_holder["req"] = _FakeReq(username="admin", body=patch)
        save_res = await api.api_save_config()
        assert save_res["status"] == "ok"
        saved_cfg = save_res["data"]["config"]
        for sec, key in _UNLIMITED_CAP_KEYS:
            assert saved_cfg[sec][key] == -1
        assert saved_cfg["comment_interact"]["douyin_daily_reply_limit"] == -1
        assert saved_cfg["proactive"]["watchlist_ttl_hours"] == 0
        assert saved_cfg["proactive"]["watchlist_nudge_lead_hours"] == 0

        # 1b. Douyin comment daily_reply_limit also accepts 0 (pause) and rejects >50 or <-1
        req_holder["req"] = _FakeReq(username="admin", body={"comment_interact": {"douyin_daily_reply_limit": 0}})
        zero_dy = await api.api_save_config()
        assert zero_dy["status"] == "ok"
        assert zero_dy["data"]["config"]["comment_interact"]["douyin_daily_reply_limit"] == 0
        req_holder["req"] = _FakeReq(username="admin", body={"comment_interact": {"douyin_daily_reply_limit": 51}})
        with pytest.raises(ValueError):
            await api.api_save_config()
        req_holder["req"] = _FakeReq(username="admin", body={"comment_interact": {"douyin_daily_reply_limit": -1}})
        restore_dy = await api.api_save_config()
        assert restore_dy["data"]["config"]["comment_interact"]["douyin_daily_reply_limit"] == -1

        # 2. Reject < -1 with clear Chinese error
        req_holder["req"] = _FakeReq(username="admin", body={"proactive": {"daily_watch_limit": -2}})
        with pytest.raises(ValueError) as exc_info:
            await api.api_save_config()
        assert "仅支持 -1（无上限）或不小于 1 的整数" in str(exc_info.value)

        # 3. api_status, api_comment_interact_status, and api_test_role_gate preserve -1
        req_holder["req"] = _FakeReq(username="admin")
        st = await api.api_status()
        assert st["data"]["usage"]["daily_watch_limit"] == -1
        assert st["data"]["usage"]["daily_share_limit"] == -1
        assert st["data"]["role_gate"]["daily_activity_cap"] == -1
        assert st["data"]["comment_interact"]["daily_reply_limit"] == -1

        ci_st = await api.api_comment_interact_status()
        assert ci_st["data"]["daily_reply_limit"] == -1
        assert ci_st["data"]["reply_quota_remaining"] == -1

        req_holder["req"] = _FakeReq(username="admin", body={"mode": "comment_reply"})
        rg_ci = await api.api_test_role_gate()
        assert rg_ci["data"]["daily_reply_limit"] == -1
        assert rg_ci["data"]["reply_quota_remaining"] == -1

        req_holder["req"] = _FakeReq(username="admin", body={"mode": "browse"})
        rg_br = await api.api_test_role_gate()
        assert rg_br["data"]["daily_share_limit"] == -1
        assert rg_br["data"]["share_quota_remaining"] == -1
        assert preview_calls[-1]["share_quota_remaining"] is None
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_main_proxy_update_recycles_browser_debounced_headers_and_status_display(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_main_v1_3_0 import _load_main_with_stubs

    plugin_main = _load_main_with_stubs(monkeypatch, tmp_path)

    plugin = object.__new__(plugin_main.VideoWatchPlugin)
    plugin.context = _FakeAstrBotContext()
    plugin.data_dir = tmp_path
    plugin.config = {
        "network": {"proxy_url": "http://127.0.0.1:7890", "respect_env_proxy": False},
        "proactive": {
            "daily_watch_limit": -1,
            "daily_share_limit": -1,
            "max_shares_per_session": -1,
            "qq_video_max_mb": -1,
            "qq_video_max_duration_s": -1,
        },
        "role_gate": {"daily_activity_cap": -1},
    }
    plugin.watch_config = WatchConfig(proxy_url="", respect_env_proxy=False)
    plugin.bridge = CompanionBridge(plugin.context, CompanionBridgeConfig())
    plugin.role_gate = None
    plugin.topic_synthesizer = None
    plugin.store = None
    plugin.understand_engine = None
    plugin.reactive = None
    plugin.proactive = None
    plugin.comment_interactor = None
    plugin.douyin_comment_client = None
    plugin.douyin_comment_interactor = None

    events: list[str] = []

    async def _mk_closer(name: str) -> None:
        events.append(name)

    plugin.http_transport = SimpleNamespace(config=plugin.watch_config, close=lambda: _mk_closer("http_close"))
    plugin.browser_transport = SimpleNamespace(config=plugin.watch_config, close=lambda: _mk_closer("xhr_close"))
    plugin.bili_auth = SimpleNamespace(config=plugin.watch_config, close=lambda: _mk_closer("auth_close"))
    plugin.bili_http_client = SimpleNamespace(config=plugin.watch_config, close=lambda: _mk_closer("bili_http_close"))
    plugin.bili_comment_client = SimpleNamespace(config=plugin.watch_config, close=lambda: _mk_closer("bili_comment_close"))
    plugin.shared_browser = SimpleNamespace(
        config=plugin.watch_config,
        is_shutting_down=False,
        recycle=lambda: _mk_closer("shared_browser_recycle"),
    )
    plugin.dm_client = SimpleNamespace(config=plugin.watch_config, close=lambda: _mk_closer("dm_close"))

    await plugin.apply_config_update()
    assert "shared_browser_recycle" in events
    assert "xhr_close" in events
    assert "http_close" in events
    assert plugin.shared_browser.is_shutting_down is False

    # 2. get_bilibili_media_headers calls debounced maybe_auto_refresh(force_probe=False)
    auth_calls: list[tuple[str, Any]] = []

    class _FakeAuth:
        def is_logged_in(self) -> bool:
            return True

        async def ensure_buvid(self) -> None:
            return None

        async def maybe_auto_refresh(self, *, force_probe: bool = False) -> dict[str, Any]:
            auth_calls.append(("maybe_auto_refresh", force_probe))
            return {"ok": True}

        async def check_cookie_health(self, *, auto_refresh: bool = False) -> dict[str, Any]:
            auth_calls.append(("check_cookie_health", auto_refresh))
            return {"ok": True}

        def get_media_headers(self, *, include_auth: bool = True) -> dict[str, str]:
            return {"Cookie": "buvid3=B3; SESSDATA=ok", "User-Agent": "UA"}

    async def _noop_init() -> None:
        return None

    plugin.bili_auth = _FakeAuth()
    plugin._ensure_initialized = _noop_init  # type: ignore[method-assign]
    hdrs = await plugin.get_bilibili_media_headers(auto_refresh=True)
    assert "Cookie" in hdrs
    assert auth_calls == [("maybe_auto_refresh", False)]

    # 3. _build_status_report displays 不限 instead of -1
    store = WatchStore(tmp_path / "status_disp.sqlite3")
    await store.initialize()
    try:
        plugin.store = store
        plugin.proactive = SimpleNamespace(
            status=lambda: {
                "allow_silent_browse": True,
                "record_watch_to_companion": True,
                "daily_activity_cap": -1,
                "next_recheck_minutes": 180,
                "interval_minutes": 180,
                "jitter_minutes": 25,
                "auto_browse_enabled": False,
                "loop_running": False,
                "browse_platforms": ["douyin", "bilibili"],
                "max_shares_per_session": -1,
                "dry_run": False,
                "last_status": "idle",
                "bilibili_qq_share_mode": "smart_video_miniapp_link",
                "enable_qq_miniapp_card": True,
                "qq_video_max_duration_s": -1,
                "qq_video_max_mb": -1,
                "qq_share_mode": "message_only",
                "douyin_share_mode": "off",
            }
        )
        report = await plugin._build_status_report()
        assert "0/不限" in report
        assert "W3 cap=不限" in report
        assert "max_per_session=不限" in report
        assert "/-1" not in report
        assert "=-1" not in report
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_proactive_initial_browse_delay_persists_across_reloads_and_clamps_overdue(
    tmp_path: Path,
) -> None:
    """Reloads must resume persisted `proactive:next_browse_at` instead of resetting a 3h sleep."""
    now_box = {"ts": 1_760_000_000.0}
    store = WatchStore(tmp_path / "proactive_timer.sqlite3", clock=lambda: now_box["ts"])
    await store.initialize()

    def _make_orch(*, interval_minutes: int = 180, jitter_minutes: int = 0, use_store: Any = None) -> ProactiveBrowseOrchestrator:
        return ProactiveBrowseOrchestrator(
            http_transport=SimpleNamespace(),  # type: ignore[arg-type]
            browser_transport=None,
            watch_service=SimpleNamespace(),  # type: ignore[arg-type]
            bridge=SimpleNamespace(),  # type: ignore[arg-type]
            store=store if use_store is None else use_store,
            watch_config=WatchConfig(),
            proactive_config=ProactiveConfig(
                interval_minutes=interval_minutes,
                jitter_minutes=jitter_minutes,
            ),
        )

    try:
        # 1. First run ever: gentle initial delay (25% of 180m = 45m, not 180m) + persisted immediately
        orch1 = _make_orch(interval_minutes=180, jitter_minutes=0)
        d1 = await orch1._compute_initial_browse_delay()
        assert d1 == pytest.approx(2700.0, abs=0.5)
        persisted_raw = await store.get_ui_pref("proactive:next_browse_at", "")
        assert float(persisted_raw) == pytest.approx(now_box["ts"] + 2700.0, abs=0.5)
        assert orch1.status()["next_browse_at"] == pytest.approx(now_box["ts"] + 2700.0, abs=0.5)

        # 2. Reload 20 minutes later -> resumes exact 25 minutes remaining without resetting
        now_box["ts"] += 1200.0
        orch2 = _make_orch(interval_minutes=180, jitter_minutes=0)
        d2 = await orch2._compute_initial_browse_delay()
        assert d2 == pytest.approx(1500.0, abs=0.5)

        # 3. Reload when user shortens interval to 10m -> clamps down to 600s and updates store
        orch_short = _make_orch(interval_minutes=10, jitter_minutes=0)
        d_short = await orch_short._compute_initial_browse_delay()
        assert d_short == pytest.approx(600.0, abs=0.5)
        assert float(await store.get_ui_pref("proactive:next_browse_at", "")) == pytest.approx(
            now_box["ts"] + 600.0, abs=0.5
        )

        # 4. Reload with only 20s remaining -> safe 60s boot warmup floor
        now_box["ts"] += 580.0
        orch_near = _make_orch(interval_minutes=180, jitter_minutes=0)
        d_near = await orch_near._compute_initial_browse_delay()
        assert d_near == pytest.approx(60.0, abs=0.5)

        # 5. Reload when already overdue by hours -> safe 60s warmup (never instant t=0 spam)
        now_box["ts"] += 7200.0
        orch_overdue = _make_orch(interval_minutes=180, jitter_minutes=0)
        d_overdue = await orch_overdue._compute_initial_browse_delay()
        assert d_overdue == pytest.approx(60.0, abs=0.5)

        # 6. Mock store without get_ui_pref / set_ui_pref degrades cleanly
        orch_mock = _make_orch(interval_minutes=60, jitter_minutes=0, use_store=SimpleNamespace())
        d_mock = await orch_mock._compute_initial_browse_delay(now=now_box["ts"])
        assert d_mock == pytest.approx(900.0, abs=0.5)
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_proactive_background_loop_persists_next_browse_at_after_run(
    tmp_path: Path,
) -> None:
    """After every scheduled run_once(), _background_loop persists next_browse_at BEFORE sleeping."""
    now_box = {"ts": 1_760_100_000.0}
    store = WatchStore(tmp_path / "proactive_loop.sqlite3", clock=lambda: now_box["ts"])
    await store.initialize()

    orch = ProactiveBrowseOrchestrator(
        http_transport=SimpleNamespace(),  # type: ignore[arg-type]
        browser_transport=None,
        watch_service=SimpleNamespace(),  # type: ignore[arg-type]
        bridge=SimpleNamespace(),  # type: ignore[arg-type]
        store=store,
        watch_config=WatchConfig(),
        proactive_config=ProactiveConfig(interval_minutes=180, jitter_minutes=0),
    )

    run_calls = 0

    async def _fast_initial_delay(**_kwargs: Any) -> float:
        orch._next_browse_at = now_box["ts"] + 0.005
        return 0.005

    async def _fake_run_once(**_kwargs: Any) -> Any:
        nonlocal run_calls
        run_calls += 1
        orch._next_recheck_minutes = 45
        return SimpleNamespace(
            status="role_gate_blocked",
            candidates_discovered=0,
            candidates_after_triage=0,
            watched_count=0,
            shared_count=0,
        )

    orig_save = orch._save_persisted_next_browse_at
    saved_values: list[float] = []

    async def _spy_save(next_ts: float) -> None:
        await orig_save(next_ts)
        saved_values.append(next_ts)
        # Stop right after post-run persistence so the loop exits immediately without hanging
        orch._stop_event.set()

    orch._compute_initial_browse_delay = _fast_initial_delay  # type: ignore[method-assign]
    orch.run_once = _fake_run_once  # type: ignore[method-assign]
    orch._save_persisted_next_browse_at = _spy_save  # type: ignore[method-assign]

    try:
        await asyncio.wait_for(orch._background_loop(), timeout=2.0)
        assert run_calls == 1
        assert len(saved_values) == 1
        expected_next = now_box["ts"] + 45.0 * 60.0
        assert saved_values[0] == pytest.approx(expected_next, abs=1.0)
        persisted = float(await store.get_ui_pref("proactive:next_browse_at", ""))
        assert persisted == pytest.approx(expected_next, abs=1.0)
    finally:
        await store.close()
