"""Issue #21 / #22 persistence + Web API + cover_helper hardening regression tests (#493)."""

from __future__ import annotations

import time
import types
from pathlib import Path
from typing import Any

import pytest

from video_watch.models import UNLIMITED_CAP, WatchConfig
from video_watch.store import (
    COMMENT_CONTEXT_TASTE_DEDUP_S,
    EXEMPT_SKIP_SOURCES,
    WatchStore,
    _is_self_browsed_source,
)
from video_watch.web import cover_helper
from video_watch.web.api import (
    _UNLIMITED_CAP_KEYS,
    VideoWatchWebAPI,
    _validate_config_value,
)


class _FakeReq:
    def __init__(self, *, username: str = "admin", body: dict[str, Any] | None = None) -> None:
        self.username = username
        self.query: dict[str, str] = {}
        self._body = dict(body or {})

    async def json(self, default: Any = None) -> Any:
        return self._body if self._body is not None else default


class _FakeSaveableDict(dict):
    def save_config(self) -> None:
        return None


class _FakeCtx:
    def __init__(self) -> None:
        self.registered_web_apis: list[tuple[str, Any, list[str], str]] = []

    def register_web_api(self, route: str, handler: Any, methods: list[str], desc: str) -> None:
        self.registered_web_apis.append((route, handler, methods, desc))

    def get_all_providers(self) -> list[Any]:
        return []

    def get_using_provider(self) -> Any:
        return None


class _FakeDouyinInteractor:
    def __init__(self) -> None:
        self.run_calls: list[dict[str, Any]] = []
        self.updated: list[Any] = []

    def status(self) -> dict[str, Any]:
        return {"enabled": True, "running": True, "last_run_at": 123.0, "last_error": ""}

    async def run_once(self, *, dry_run: bool = False, respect_role_gate: bool = True) -> dict[str, Any]:
        self.run_calls.append({"dry_run": dry_run, "respect_role_gate": respect_role_gate})
        return {"status": "ok", "replied": 0, "items": [{"cid": "7300000000000000001", "decision": "dry_run"}]}

    def update_config(self, cfg: Any) -> None:
        self.updated.append(cfg)


class _FakeBiliInteractor:
    def __init__(self) -> None:
        self.run_calls = 0

    def status(self) -> dict[str, Any]:
        return {"enabled": False, "running": False}

    async def run_once(self, *, respect_role_gate: bool = True, dry_run: bool = False) -> dict[str, Any]:
        self.run_calls += 1
        return {"status": "ok", "items": []}


# ---------------------------------------------------------------------------
# 1. Store: douyin_replied_comments ledger (independent from Bilibili replied_comments)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_douyin_replied_comments_crud_today_count_and_isolation(tmp_path: Path) -> None:
    store = WatchStore(tmp_path / "dy_comments.sqlite3")
    await store.initialize()
    try:
        cid_long = "7312345678901234567"  # 19-digit opaque Douyin cid must never lose precision
        assert await store.is_douyin_comment_handled(cid_long) is False
        assert await store.is_douyin_comment_handled("") is False
        assert await store.record_douyin_comment_interaction("") is False
        assert await store.record_douyin_comment_interaction(None) is False  # type: ignore[arg-type]

        ok = await store.record_douyin_comment_interaction(
            cid_long,
            notice_id="n_001",
            feed_kind="reply",
            aweme_id="7300000000000000009",
            root_cid="7300000000000000001",
            sender_uid="10001",
            sender_sec_uid="MS4wLjABAAAA_test",
            sender_name="测试主人",
            incoming_text="@小助手 这个视频讲了啥",
            reply_text="是一段街头美食探店～",
            decision="reply",
            reason="owner_only",
            companion_umo="aiocqhttp:FriendMessage:10001",
            bound_user_label="主人",
            provider_used="test_provider",
            unknown_future_field="ignored",
        )
        assert ok is True
        assert await store.is_douyin_comment_handled(cid_long) is True

        # Upsert keeps previous non-empty reply_text when re-recorded with empty text
        await store.record_douyin_comment_interaction(cid_long, decision="reply", reason="dup", reply_text="")
        await store.record_douyin_comment_interaction("7312345678901234568", decision="skip", reason="stranger")
        await store.record_douyin_comment_interaction(
            "7312345678901234569", decision="reply", created_at=time.time() - 3 * 86_400.0
        )

        assert await store.count_douyin_comment_replies_today() == 1

        rows = await store.list_douyin_comment_interactions(limit=10)
        assert len(rows) == 3
        by_cid = {r["cid"]: r for r in rows}
        assert by_cid[cid_long]["reply_text"] == "是一段街头美食探店～"
        assert by_cid[cid_long]["feed_kind"] == "reply"
        assert by_cid[cid_long]["root_cid"] == "7300000000000000001"
        assert by_cid[cid_long]["sender_sec_uid"] == "MS4wLjABAAAA_test"
        assert by_cid[cid_long]["platform"] == "douyin"
        assert by_cid["7312345678901234568"]["decision"] == "skip"
        assert len(await store.list_douyin_comment_interactions(limit=1)) == 1

        # Bilibili ledger stays fully isolated (different table, integer rpid key)
        assert await store.count_comment_replies_today() == 0
        assert await store.list_comment_interactions(limit=10) == []
        await store.record_comment_interaction(555, decision="reply", reply_text="B站回复")
        assert await store.count_comment_replies_today() == 1
        assert await store.count_douyin_comment_replies_today() == 1
    finally:
        await store.close()


# ---------------------------------------------------------------------------
# 2. Store: owner-recommended signals, comment_context dedup & exempt sources (Issue #21)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_owner_recommended_signals_filter_dislike_low_score_and_public(tmp_path: Path) -> None:
    store = WatchStore(tmp_path / "owner_signals.sqlite3")
    await store.initialize()
    try:
        now = time.time()
        await store.record_watch_taste(
            "bilibili:BV1OWN000001",
            platform="bilibili",
            tname="美食",
            up_mid="9001",
            up_name="探店阿强",
            title="深夜街头烧烤探店合集",
            self_score=8.0,
            source_tag="watchlist",
            persona_affinity="love",
        )
        await store.record_watch_taste(
            "douyin:7300000000000000011",
            platform="douyin",
            up_mid="9002",
            up_name="手工木匠",
            title="木工雕刻 治愈 慢生活",
            self_score=None,
            source_tag="comment_context:owner",
        )
        # Excluded: explicit dislike
        await store.record_watch_taste(
            "bilibili:BV1OWN000003",
            tname="鬼畜",
            up_name="讨厌的UP",
            title="鬼畜循环",
            self_score=7.0,
            source_tag="watchlist",
            persona_affinity="dislike",
        )
        # Excluded: low self_score <= 4.0
        await store.record_watch_taste(
            "bilibili:BV1OWN000004",
            tname="游戏",
            up_name="低分UP",
            title="无聊攻略",
            self_score=3.5,
            source_tag="comment_context",
        )
        # Excluded: public stranger @ must never bias owner taste
        await store.record_watch_taste(
            "bilibili:BV1OWN000005",
            tname="舞蹈",
            up_name="路人UP",
            title="路人推荐舞蹈",
            self_score=9.0,
            source_tag="comment_context:public",
        )
        # Excluded: self-browsed rcmd source
        await store.record_watch_taste(
            "bilibili:BV1OWN000006",
            tname="科技",
            up_name="自刷UP",
            title="自刷科技",
            self_score=9.0,
            source_tag="rcmd",
        )
        # Excluded: older than 30 days
        await store.record_watch_taste(
            "bilibili:BV1OWN000007",
            tname="历史",
            up_name="很久以前",
            title="古早推荐",
            self_score=9.0,
            source_tag="watchlist",
            watched_at=now - 40 * 86_400.0,
        )

        sig = await store.get_owner_recommended_signals(days=30)
        assert sig["count"] == 2
        assert sig["owner_ups"] == {"探店阿强", "手工木匠"}
        assert sig["owner_up_mids"] == {"9001", "9002"}
        assert sig["owner_zones"] == {"美食"}
        assert "木工雕刻" in sig["owner_keywords"]
        assert "治愈" in sig["owner_keywords"]
        assert len(sig["owner_keywords"]) <= 30
        assert not ({"鬼畜循环", "无聊攻略", "路人推荐舞蹈", "自刷科技", "古早推荐"} & set(sig["recent_titles"]))
        assert "深夜街头烧烤探店合集" in sig["recent_titles"]

        empty_store = WatchStore(tmp_path / "owner_empty.sqlite3")
        await empty_store.initialize()
        try:
            empty_sig = await empty_store.get_owner_recommended_signals()
            assert empty_sig == {
                "owner_ups": set(),
                "owner_up_mids": set(),
                "owner_zones": set(),
                "owner_keywords": set(),
                "recent_titles": [],
                "count": 0,
            }
        finally:
            await empty_store.close()
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_comment_context_taste_24h_dedup_and_exempt_skip_sources(tmp_path: Path) -> None:
    clock = {"now": 1_800_000_000.0}
    store = WatchStore(tmp_path / "taste_dedup.sqlite3", clock=lambda: clock["now"])
    await store.initialize()
    try:
        first = await store.record_watch_taste(
            "bilibili:BV1DEDUP0001", title="评论区看的视频", source_tag="comment_context:owner"
        )
        dup = await store.record_watch_taste(
            "bilibili:BV1DEDUP0001", title="评论区看的视频", source_tag="comment_context:owner"
        )
        assert first > 0 and dup == first

        # Different source_tag for the same media is a separate row
        other_tag = await store.record_watch_taste(
            "bilibili:BV1DEDUP0001", title="评论区看的视频", source_tag="comment_context:public"
        )
        assert other_tag not in (0, first)

        # Watchlist rows are never deduplicated (legacy behaviour preserved)
        wl1 = await store.record_watch_taste("bilibili:BV1DEDUP0002", source_tag="watchlist")
        wl2 = await store.record_watch_taste("bilibili:BV1DEDUP0002", source_tag="watchlist")
        assert wl1 != wl2

        # After the 24h window a fresh comment_context row is recorded again
        clock["now"] += COMMENT_CONTEXT_TASTE_DEDUP_S + 1.0
        later = await store.record_watch_taste(
            "bilibili:BV1DEDUP0001", title="评论区看的视频", source_tag="comment_context:owner"
        )
        assert later not in (0, first, other_tag)

        for tag in ("comment_context", "comment_context:owner", "comment_context:public", "watchlist", "bili_fav"):
            assert tag in EXEMPT_SKIP_SOURCES
            assert _is_self_browsed_source(tag) is False
        assert _is_self_browsed_source("rcmd") is True
    finally:
        await store.close()


# ---------------------------------------------------------------------------
# 3. cover_helper hardening: spoofed Content-Type & CGNAT / IPv4-mapped SSRF guard
# ---------------------------------------------------------------------------


def test_cover_helper_rejects_spoofed_markup_and_non_global_ips() -> None:
    sniff = cover_helper.sniff_raster_image_mime
    assert sniff(b"\xff\xd8\xff\xe0real-jpeg", "image/jpeg") == "image/jpeg"
    assert sniff(b"\x89PNG\r\n\x1a\nreal-png", "application/octet-stream") == "image/png"
    assert sniff(b"RIFF\x00\x00\x00\x00WEBPVP8 ", "") == "image/webp"
    # Spoofed raster Content-Type on markup payloads is rejected
    assert sniff(b"<svg xmlns='http://www.w3.org/2000/svg' onload='alert(1)'/>", "image/png") == ""
    assert sniff(b"  \n<?xml version='1.0'?><svg/>", "image/jpeg") == ""
    assert sniff(b"<!DOCTYPE html><html><body>x</body></html>", "image/webp") == ""
    assert sniff(b"\xef\xbb\xbf<HTML>bom prefixed</HTML>", "image/gif") == ""
    # Unknown bytes are never trusted solely because of the header
    assert sniff(b"not-an-image-at-all", "image/jpeg") == ""
    assert sniff(b"", "image/png") == ""

    blocked = cover_helper._is_disallowed_ip
    assert blocked("100.64.0.1") is True  # CGNAT
    assert blocked("100.127.255.254") is True
    assert blocked("127.0.0.1") is True
    assert blocked("10.1.2.3") is True
    assert blocked("169.254.169.254") is True
    assert blocked("::ffff:127.0.0.1") is True  # IPv4-mapped loopback
    assert blocked("::ffff:100.64.0.9") is True
    assert blocked("::1") is True
    assert blocked("fe80::1%eth0") is True
    assert blocked("not-an-ip") is True
    assert blocked("8.8.8.8") is False
    assert blocked("::ffff:8.8.8.8") is False
    assert blocked("2001:4860:4860::8888") is False


# ---------------------------------------------------------------------------
# 4. Web API: config validation, exact 42 routes, douyin status & run platform routing
# ---------------------------------------------------------------------------


def test_validate_new_issue_21_22_config_values() -> None:
    v = _validate_config_value
    assert ("comment_interact", "douyin_daily_reply_limit") in _UNLIMITED_CAP_KEYS
    assert len(_UNLIMITED_CAP_KEYS) == 18

    assert v("proactive", "exempt_social_watch_from_limit", True, {"type": "bool"}) is True
    with pytest.raises(ValueError):
        v("proactive", "exempt_social_watch_from_limit", "yes", {"type": "bool"})
    assert v("proactive", "owner_taste_bias_weight", 0.8, {"type": "float"}) == 0.8
    assert v("proactive", "owner_taste_bias_weight", 0, {"type": "float"}) == 0.0
    with pytest.raises(ValueError):
        v("proactive", "owner_taste_bias_weight", 3.5, {"type": "float"})
    with pytest.raises(ValueError):
        v("proactive", "owner_taste_bias_weight", -0.1, {"type": "float"})

    assert v("comment_interact", "douyin_enabled", False, {"type": "bool"}) is False
    assert v("comment_interact", "douyin_poll_interval_minutes", 20, {"type": "int"}) == 20
    for bad in (9, 241):
        with pytest.raises(ValueError):
            v("comment_interact", "douyin_poll_interval_minutes", bad, {"type": "int"})
    assert v("comment_interact", "douyin_min_reply_interval_s", 180, {"type": "int"}) == 180
    for bad in (59, 1801):
        with pytest.raises(ValueError):
            v("comment_interact", "douyin_min_reply_interval_s", bad, {"type": "int"})

    assert v("comment_interact", "douyin_daily_reply_limit", -1, {"type": "int"}) == UNLIMITED_CAP
    assert v("comment_interact", "douyin_daily_reply_limit", 0, {"type": "int"}) == 0
    assert v("comment_interact", "douyin_daily_reply_limit", 50, {"type": "int"}) == 50
    for bad in (-2, 51):
        with pytest.raises(ValueError):
            v("comment_interact", "douyin_daily_reply_limit", bad, {"type": "int"})

    scope_meta = {"type": "string", "options": ["owner_only", "whitelist"]}
    assert v("comment_interact", "douyin_reply_scope", " Whitelist ", scope_meta) == "whitelist"
    with pytest.raises(ValueError):
        v("comment_interact", "douyin_reply_scope", "all", scope_meta)

    assert v("comment_interact", "douyin_owner_id", "  dy_owner_01 ", {"type": "string"}) == "dy_owner_01"
    assert v("comment_interact", "douyin_owner_id", "", {"type": "string"}) == ""
    with pytest.raises(ValueError):
        v("comment_interact", "douyin_owner_id", "a=b", {"type": "string"})
    with pytest.raises(ValueError):
        v("comment_interact", "douyin_owner_id", ["x"], {"type": "string"})

    assert v(
        "comment_interact", "douyin_whitelist_ids", ["10001", " 10001 ", "", "测试好友"], {"type": "list"}
    ) == ["10001", "测试好友"]
    with pytest.raises(ValueError):
        v("comment_interact", "douyin_whitelist_ids", "10001", {"type": "list"})

    bindings = v(
        "comment_interact",
        "douyin_whitelist_bindings",
        [
            "10001=aiocqhttp:FriendMessage:20001|主人|抖音主人|",
            "10001=aiocqhttp:FriendMessage:20002",
            {"douyin_id": "dy_friend", "companion_umo": "aiocqhttp:FriendMessage:20003", "label": "好友"},
            "",
        ],
        {"type": "list"},
    )
    assert bindings == [
        "10001=aiocqhttp:FriendMessage:20002",
        "dy_friend=aiocqhttp:FriendMessage:20003|好友",
    ]
    for bad_line in ("no_equal_sign", "=aiocqhttp:FriendMessage:1", "10001="):
        with pytest.raises(ValueError):
            v("comment_interact", "douyin_whitelist_bindings", [bad_line], {"type": "list"})


@pytest.mark.asyncio
async def test_web_api_douyin_comment_status_and_run_platform_routing(tmp_path: Path) -> None:
    store = WatchStore(tmp_path / "api_dy_comment.sqlite3")
    await store.initialize()
    await store.record_douyin_comment_interaction(
        "7312345678901234567", decision="reply", reply_text="好呀", sender_name="测试主人"
    )
    ctx = _FakeCtx()
    dy_interactor = _FakeDouyinInteractor()
    bili_interactor = _FakeBiliInteractor()

    class _Plugin:
        PLUGIN_VERSION = "1.3.3"

        def __init__(self) -> None:
            self.context = ctx
            self.config = _FakeSaveableDict(
                {
                    "comment_interact": {
                        "douyin_enabled": True,
                        "douyin_reply_scope": "whitelist",
                        "douyin_owner_id": "dy_owner_01",
                        "douyin_daily_reply_limit": 3,
                        "douyin_poll_interval_minutes": 30,
                        "douyin_whitelist_ids": ["10001", "10002"],
                    }
                }
            )
            self.watch_config = WatchConfig()
            self.store = store
            self.comment_interactor = bili_interactor
            self.douyin_comment_interactor = dy_interactor
            self.bridge = types.SimpleNamespace(status=lambda: {})

        async def apply_config_update(self) -> None:
            return None

    req_holder: dict[str, Any] = {"req": _FakeReq(username="admin")}
    api = VideoWatchWebAPI(_Plugin(), request_getter=lambda: req_holder["req"])
    try:
        assert len(api.route_specs()) == 42
        routes = {spec[0] for spec in api.route_specs()}
        assert any(r.endswith("/comment-interact/status") for r in routes)
        assert any(r.endswith("/comment-interact/run") for r in routes)

        # GET /comment-interact/status exposes the douyin sub-block end-to-end
        r_ci_status = await api.api_comment_interact_status()
        assert r_ci_status["status"] == "ok"
        dy_block = r_ci_status["data"]["douyin"]
        assert dy_block["available"] is True
        assert dy_block["running"] is True
        assert dy_block["reply_scope"] == "whitelist"
        assert dy_block["owner_id"] == "dy_owner_01"
        assert dy_block["daily_reply_limit"] == 3
        assert dy_block["today_replies"] == 1
        assert dy_block["reply_quota_remaining"] == 2
        assert dy_block["recent_interactions"][0]["cid"] == "7312345678901234567"

        # GET /status & POST /config roundtrip all 10 Issue #21/#22 config keys
        r_ov = await api.api_status()
        assert r_ov["status"] == "ok"
        assert r_ov["data"]["comment_interact"]["douyin"]["today_replies"] == 1
        assert r_ov["data"]["social_watch"]["exempt_social_watch_from_limit"] is True
        assert r_ov["data"]["social_watch"]["owner_taste_bias_weight"] == 0.8

        req_holder["req"] = _FakeReq(
            username="admin",
            body={
                "proactive": {
                    "exempt_social_watch_from_limit": False,
                    "owner_taste_bias_weight": 1.5,
                },
                "comment_interact": {
                    "douyin_enabled": False,
                    "douyin_poll_interval_minutes": 45,
                    "douyin_reply_scope": "owner_only",
                    "douyin_owner_id": "dy_owner_02",
                    "douyin_whitelist_ids": ["10009"],
                    "douyin_whitelist_bindings": ["10009=aiocqhttp:FriendMessage:888|好友"],
                    "douyin_daily_reply_limit": -1,
                    "douyin_min_reply_interval_s": 240,
                },
            },
        )
        r_save = await api.api_save_config()
        assert r_save["status"] == "ok"
        saved_cfg = r_save["data"]["config"]
        assert saved_cfg["proactive"]["exempt_social_watch_from_limit"] is False
        assert saved_cfg["proactive"]["owner_taste_bias_weight"] == 1.5
        assert saved_cfg["comment_interact"]["douyin_enabled"] is False
        assert saved_cfg["comment_interact"]["douyin_poll_interval_minutes"] == 45
        assert saved_cfg["comment_interact"]["douyin_reply_scope"] == "owner_only"
        assert saved_cfg["comment_interact"]["douyin_owner_id"] == "dy_owner_02"
        assert saved_cfg["comment_interact"]["douyin_whitelist_ids"] == ["10009"]
        assert saved_cfg["comment_interact"]["douyin_whitelist_bindings"] == [
            "10009=aiocqhttp:FriendMessage:888|好友"
        ]
        assert saved_cfg["comment_interact"]["douyin_daily_reply_limit"] == -1
        assert saved_cfg["comment_interact"]["douyin_min_reply_interval_s"] == 240
        assert len(dy_interactor.updated) == 1

        # POST /comment-interact/run defaults to bilibili (100% backward compatible)
        req_holder["req"] = _FakeReq(username="admin", body={"dry_run": True})
        r_bili = await api.api_comment_interact_run()
        assert r_bili["status"] == "ok"
        assert bili_interactor.run_calls == 1
        assert dy_interactor.run_calls == []

        # platform=douyin routes ONLY to the Douyin interactor
        req_holder["req"] = _FakeReq(username="admin", body={"platform": "douyin", "dry_run": True})
        r_dy = await api.api_comment_interact_run()
        assert r_dy["status"] == "ok"
        assert r_dy["data"]["platform"] == "douyin"
        assert r_dy["data"]["items"][0]["matched_companion_user"] == ""
        assert dy_interactor.run_calls == [{"dry_run": True, "respect_role_gate": True}]
        assert bili_interactor.run_calls == 1

        # platform=all runs both
        req_holder["req"] = _FakeReq(username="admin", body={"platform": "all"})
        r_all = await api.api_comment_interact_run()
        assert r_all["status"] == "ok"
        assert bili_interactor.run_calls == 2
        assert len(dy_interactor.run_calls) == 2
        assert r_all["data"]["douyin"]["status"] == "ok"

        # Invalid platform is rejected cleanly
        req_holder["req"] = _FakeReq(username="admin", body={"platform": "kuaishou"})
        r_bad = await api.api_comment_interact_run()
        assert r_bad["status"] == "error"
        assert r_bad["data"]["code"] == "invalid_argument"

        # platform=douyin when interactor missing -> friendly unavailable error
        api.plugin.douyin_comment_interactor = None
        req_holder["req"] = _FakeReq(username="admin", body={"platform": "douyin"})
        r_missing = await api.api_comment_interact_run()
        assert r_missing["status"] == "error"
        assert r_missing["data"]["code"] == "douyin_comment_interact_unavailable"
        missing_block = await api._build_douyin_comment_status(api._build_full_config_view()["comment_interact"])
        assert missing_block["available"] is False
        assert missing_block["running"] is False
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_main_douyin_comment_interactor_lifecycle_default_off_and_hot_reload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_bugfixes_v1_2_1_core import _load_main_with_stubs

    data_dir = tmp_path / "main_dy_ci"
    data_dir.mkdir(parents=True, exist_ok=True)
    main_mod = _load_main_with_stubs(monkeypatch, data_dir)

    events: list[str] = []

    class _StubDyCommentClient:
        def __init__(self, shared_browser: Any, watch_config: Any, *, store: Any = None) -> None:
            self.shared_browser = shared_browser
            self.config = watch_config
            self.store = store
            events.append("client_init")

        async def close(self) -> None:
            events.append("client_close")

    class _StubDyCommentInteractor:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs
            self.running = False
            events.append("interactor_init")

        def update_config(self, cfg: Any) -> None:
            events.append(f"update:{bool(getattr(cfg, 'douyin_enabled', False))}")

        def start(self) -> bool:
            self.running = True
            events.append("start")
            return True

        async def stop(self) -> None:
            self.running = False
            events.append("stop")

    monkeypatch.setattr(
        main_mod,
        "_load_douyin_comment_classes",
        lambda: (_StubDyCommentClient, _StubDyCommentInteractor),
    )

    class _DummyCtx:
        def get_all_providers(self) -> list[Any]:
            return []

        def get_all_stars(self) -> list[Any]:
            return []

    raw_cfg: dict[str, Any] = {"comment_interact": {"douyin_enabled": False}}
    plugin = main_mod.VideoWatchPlugin(_DummyCtx(), raw_cfg)
    await plugin.initialize()
    try:
        # Constructed on initialize, but NOT started when douyin_enabled=False (default)
        assert isinstance(plugin.douyin_comment_client, _StubDyCommentClient)
        assert isinstance(plugin.douyin_comment_interactor, _StubDyCommentInteractor)
        assert plugin.douyin_comment_interactor.running is False
        assert "start" not in events

        # Hot-enable -> starts loop
        raw_cfg["comment_interact"]["douyin_enabled"] = True
        await plugin.apply_config_update()
        assert plugin.douyin_comment_interactor.running is True
        assert "start" in events

        # Hot-disable -> stops loop cleanly
        raw_cfg["comment_interact"]["douyin_enabled"] = False
        await plugin.apply_config_update()
        assert plugin.douyin_comment_interactor.running is False
        assert "stop" in events
    finally:
        await plugin.terminate()

    assert "client_close" in events
