"""Clean-Room unit & integration tests for Bilibili P0+P1+P2 Risk Governance core layer."""

from __future__ import annotations

import json
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest

from video_watch.models import BilibiliRiskConfig, WatchConfig
from video_watch.network import (
    ProxyDeliveryError,
    StrictProxyAsyncClient,
    build_httpx_client,
)
from video_watch.providers.base import RateLimitError
from video_watch.providers.bilibili.auth import BILI_DESKTOP_UA, BilibiliAuthManager
from video_watch.providers.bilibili.comment_client import (
    BILI_REPLY_ADD_URL,
    BilibiliCommentClient,
)
from video_watch.providers.bilibili.comment_verify import CommentVisibilityVerifier
from video_watch.providers.bilibili.dm_adapter import BilibiliPlatformAdapter
from video_watch.providers.bilibili.dm_client import (
    BILI_DM_SEND_MSG_URL,
    BilibiliDmClient,
)
from video_watch.providers.bilibili.http_client import (
    BILI_VIEW_URL,
    BilibiliHttpClient,
    EndpointRiskGate,
)
from video_watch.providers.bilibili.risk_hub import (
    ACCOUNT_RISK_BREAKER_KEY,
    POLLING_FLOOR_STEPS_S,
    BilibiliRiskHub,
    validate_local_quiet_hours,
    validate_outbound_comment,
)
from video_watch.providers.bilibili.wbi import _DEFAULT_HEADERS as WBI_DEFAULT_HEADERS
from video_watch.providers.bilibili.wbi import WbiSigner
from video_watch.store import WatchStore
from video_watch.web.api import VideoWatchWebAPI


class _FakeClock:
    def __init__(self, start: float = 1_750_000_000.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


def _make_logged_in_auth(
    tmp_path: Path,
    *,
    http_client: httpx.AsyncClient | None = None,
) -> BilibiliAuthManager:
    auth = BilibiliAuthManager(tmp_path, http_client=http_client)
    auth.buvid3 = "TEST-BUVID3"
    auth.buvid4 = "TEST-BUVID4"
    auth.buvid_fetched_at = 9_999_999_999.0
    auth._sessdata = "fake_sessdata_token"
    auth._bili_jct = "fake_csrf_token"
    auth._dede_user_id = "100001"
    auth._mid = 100001
    auth._uname = "TestBot"
    return auth


class _FakeReq:
    def __init__(self, *, username: str = "admin", body: dict[str, Any] | None = None, query: dict[str, str] | None = None) -> None:
        self.username = username
        self._body = dict(body or {})
        self.query = dict(query or {})

    async def json(self, default: Any = None) -> Any:
        return dict(self._body) if self._body is not None else default


# ---------------------------------------------------------------------------
# 1. Shared Account Cooldown Bus (+ 10s Burst Merge + Backoff + Persistence)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_account_bus_burst_merge_backoff_dm_floor_reset_and_persistence(tmp_path: Path) -> None:
    clk = _FakeClock(1_750_000_000.0)
    store = WatchStore(tmp_path / "risk_bus.sqlite3", clock=clk)
    await store.initialize()
    try:
        hub = BilibiliRiskHub(store=store, clock=clk, mono_clock=clk)

        # 1st hit -> 300s, streak=1
        r1 = await hub.record_risk_event("bili_http:search", -412, channel="http_search")
        assert r1["cooldown_s"] == 300.0
        assert r1["backoff_streak"] == 1
        assert r1["merged_burst"] is False
        cooling, rem, _ = hub.is_cooling_down()
        assert cooling is True
        assert 299.0 <= rem <= 300.0

        # 2nd hit within 10s -> merged burst, no double-escalation!
        clk.advance(5.0)
        r2 = await hub.record_risk_event("bili_comment:msgfeed_at", 412, channel="comment_poll")
        assert r2["merged_burst"] is True
        assert r2["backoff_streak"] == 1
        assert r2["cooldown_s"] == 300.0

        # 3rd hit after >10s -> escalates to streak=2 (600s)
        clk.advance(15.0)
        r3 = await hub.record_risk_event("bili_http:space", -352, channel="http_space")
        assert r3["merged_burst"] is False
        assert r3["backoff_streak"] == 2
        assert r3["cooldown_s"] == 600.0

        # Persistence across hub reload
        hub_reloaded = BilibiliRiskHub(store=store, clock=clk, mono_clock=clk)
        await hub_reloaded.load_persisted_state()
        c2, rem2, reason2 = hub_reloaded.is_cooling_down()
        assert c2 is True
        assert rem2 >= 590.0
        assert "bili_http:space" in reason2

        # After >=1800s quiet, backoff streak resets back to 1 (300s)
        clk.advance(1850.0)
        r4 = await hub.record_risk_event("bili_http:view", -509, channel="http_view")
        assert r4["backoff_streak"] == 1
        assert r4["cooldown_s"] == 300.0

        # Fresh hub DM channel starts at >= 600s
        hub_dm = BilibiliRiskHub(store=store, clock=clk, mono_clock=clk)
        r_dm = await hub_dm.record_risk_event("bili_dm:poll", -509, channel="dm_poll")
        assert r_dm["cooldown_s"] == 600.0
        assert r_dm["backoff_streak"] == 1
    finally:
        await store.close()


# ---------------------------------------------------------------------------
# 2. Emergency Read-Only Persistence + Write Blocking + Reads Unaffected
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_emergency_read_only_persists_blocks_writes_and_allows_reads(tmp_path: Path) -> None:
    clk = _FakeClock()
    store = WatchStore(tmp_path / "ro.sqlite3", clock=clk)
    await store.initialize()
    calls: list[tuple[str, str]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, str(request.url)))
        if "/x/web-interface/view" in str(request.url):
            return httpx.Response(200, json={"code": 0, "data": {"bvid": "BV1xx411c7mD", "aid": 170001}})
        return httpx.Response(200, json={"code": 0, "data": {"rpid": 999, "msg_key": 888}})

    transport = httpx.MockTransport(_handler)
    try:
        hub = BilibiliRiskHub(store=store, clock=clk, mono_clock=clk)
        await hub.set_emergency_read_only(True, reason="人工紧急演练", triggered_by="manual")

        # Reload verifies SQLite ui_preferences persistence
        hub2 = BilibiliRiskHub(store=store, clock=clk, mono_clock=clk)
        await hub2.load_persisted_state()
        ro_on, ro_reason = hub2.is_emergency_read_only()
        assert ro_on is True
        assert "人工紧急演练" in ro_reason

        async with httpx.AsyncClient(transport=transport) as raw_client:
            auth = _make_logged_in_auth(tmp_path, http_client=raw_client)
            comment_client = BilibiliCommentClient(auth, http_client=raw_client, risk_hub=hub2)
            dm_client = BilibiliDmClient(
                auth,
                raw_http_client=raw_client,
                wbi_signer=WbiSigner(),
                risk_hub=hub2,
                store=store,
            )
            http_client = BilibiliHttpClient(auth, http_client=raw_client, risk_hub=hub2)

            # 1) Comment POST blocked before hitting network
            res_c = await comment_client.post_video_comment(oid=170001, message="hello")
            assert res_c["ok"] is False
            assert res_c["status"] == "emergency_read_only"
            assert res_c["abort_round"] is True

            # 2) DM POST blocked before hitting network
            with pytest.raises(RateLimitError, match="read-only"):
                await dm_client.send_text("200002", "hi there", inter_bubble_sleep=False)

            # 3) HTTP POST (e.g. watch heartbeat) blocked before hitting network
            with pytest.raises(RateLimitError, match="read-only"):
                await http_client._api_post("https://api.bilibili.com/x/click-interface/web/heartbeat", data={"aid": 1})

            assert len(calls) == 0

            # 4) Passive video reading GET stays unaffected!
            view_payload = await http_client._api_get(BILI_VIEW_URL, params={"bvid": "BV1xx411c7mD"})
            assert view_payload["code"] == 0
            assert len(calls) == 1
    finally:
        await store.close()


# ---------------------------------------------------------------------------
# 3. Consecutive shadow_hidden (state=17) & 12015 Auto-Pause + Alert Dedup
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_shadow_hidden_streak_and_captcha_12015_auto_pause_with_alert_dedup(tmp_path: Path) -> None:
    clk = _FakeClock()
    store = WatchStore(tmp_path / "auto_pause.sqlite3", clock=clk)
    await store.initialize()
    alerts: list[tuple[str, str, dict[str, Any]]] = []

    async def _on_alert(kind: str, msg: str, meta: dict[str, Any]) -> None:
        alerts.append((kind, msg, meta))

    try:
        hub = BilibiliRiskHub(
            store=store,
            config={"auto_pause_on_risk": True, "shadow_hidden_pause_threshold": 2},
            alert_callback=_on_alert,
            clock=clk,
            mono_clock=clk,
        )

        class _MockCommentClient:
            def __init__(self, state_seq: list[int]) -> None:
                self._states = list(state_seq)

            async def check_comment_visibility(self, **kwargs: Any) -> dict[str, Any]:
                st = self._states.pop(0)
                return {
                    "checked": True,
                    "found": True,
                    "auth_found": True,
                    "anon_found": (st == 0),
                    "anon_skipped": False,
                    "remote_state": st,
                    "root_state": 0,
                    "auth_invisible": (st == 17),
                    "code": 0,
                    "auth_check": {"checked": True, "found": True, "remote_state": st},
                    "anon_check": {"checked": True, "found": (st == 0), "remote_state": 0 if st == 0 else None},
                }

        mc = _MockCommentClient([17, 17, 17, 0])
        verifier = CommentVisibilityVerifier(mc, store=store, risk_hub=hub)

        # 1st state=17: streak=1, not paused yet
        await verifier.verify_interaction_now(source_rpid=101, oid=1, posted_rpid=201, persist=False)
        assert hub.is_emergency_read_only()[0] is False
        assert len(alerts) == 0

        # 2nd consecutive state=17: hits threshold=2 -> auto-pause + 1 alert
        await verifier.verify_interaction_now(source_rpid=102, oid=1, posted_rpid=202, persist=False)
        assert hub.is_emergency_read_only()[0] is True
        assert hub._emergency_triggered_by == "shadow_hidden"
        assert len(alerts) == 1
        assert alerts[0][0] == "shadow_hidden_streak"

        # 3rd state=17 within 1800s -> alert deduplicated!
        clk.advance(60.0)
        await verifier.verify_interaction_now(source_rpid=103, oid=1, posted_rpid=203, persist=False)
        assert len(alerts) == 1

        # Visible resets shadow_hidden_streak
        await verifier.verify_interaction_now(source_rpid=104, oid=1, posted_rpid=204, persist=False)
        assert hub._shadow_hidden_streak == 0

        # Reset RO and test 12015 captcha auto-pause through BilibiliCommentClient
        await hub.set_emergency_read_only(False)

        def _cap_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"code": 12015, "message": "需要验证码"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(_cap_handler)) as raw_client:
            auth = _make_logged_in_auth(tmp_path, http_client=raw_client)
            cc = BilibiliCommentClient(auth, http_client=raw_client, risk_hub=hub)
            res = await cc.post_video_comment(oid=12345, message="test comment")
            assert res["code"] == 12015
            assert res["status"] == "captcha_required"
            assert hub.is_emergency_read_only()[0] is True
            assert hub._emergency_triggered_by == "captcha_12015"
            assert hub.is_cooling_down()[0] is True
            assert any(k == "captcha_12015" for k, _, _ in alerts)
    finally:
        await store.close()


# ---------------------------------------------------------------------------
# 4. Adaptive 8-Step Polling Floor Ladder & 6-Hour Clean Relaxation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_adaptive_polling_floor_ladder_and_6h_relaxation_persistence(tmp_path: Path) -> None:
    clk = _FakeClock()
    store = WatchStore(tmp_path / "floors.sqlite3", clock=clk)
    await store.initialize()
    try:
        hub = BilibiliRiskHub(store=store, clock=clk, mono_clock=clk)
        assert hub.effective_poll_interval("comment_poll", 30.0) == 30.0

        for expected in POLLING_FLOOR_STEPS_S:
            clk.advance(20.0)  # outside 10s burst merge window
            await hub.record_risk_event("bili_comment:msgfeed_at", 412, channel="comment_poll")
            assert hub.effective_poll_interval("comment_poll", 30.0) == float(expected)

        # Extra hit stays capped at 1800s
        clk.advance(20.0)
        await hub.record_risk_event("bili_comment:msgfeed_at", 412, channel="comment_poll")
        assert hub.effective_poll_interval("comment_poll", 30.0) == 1800.0

        # Reload persists step 8 (1800s)
        hub2 = BilibiliRiskHub(store=store, clock=clk, mono_clock=clk)
        await hub2.load_persisted_state()
        assert hub2.effective_poll_interval("comment_poll", 30.0) == 1800.0

        # 5 hours clean -> still 1800s
        clk.advance(5 * 3600.0)
        assert await hub2.maybe_relax_polling_floor("comment_poll") == 1800

        # +1.5 hours (>= 6h total) -> relaxes 1 step to 1200s and persists!
        clk.advance(1.5 * 3600.0)
        assert await hub2.maybe_relax_polling_floor("comment_poll") == 1200
        hub3 = BilibiliRiskHub(store=store, clock=clk, mono_clock=clk)
        await hub3.load_persisted_state()
        assert hub3.effective_poll_interval("comment_poll", 30.0) == 1200.0
    finally:
        await store.close()


# ---------------------------------------------------------------------------
# 5. 5-Minute Request Ring Buffer Top-8 Attribution (Zero Secret Leakage)
# ---------------------------------------------------------------------------


def test_request_ring_buffer_top8_attribution_and_no_secret_leak() -> None:
    clk = _FakeClock(1000.0)
    hub = BilibiliRiskHub(clock=clk, mono_clock=clk)

    for idx in range(10):
        for _ in range(idx + 1):
            hub.record_request(
                "GET" if idx % 2 == 0 else "POST",
                f"https://api.bilibili.com/x/ep/{idx}?SESSDATA=topsecret&bili_jct=csrf123",
            )

    top = hub.top_recent_requests(limit=8)
    assert len(top) == 8
    assert top[0]["path"] == "/x/ep/9"
    assert top[0]["count"] == 10
    assert top[-1]["path"] == "/x/ep/2"
    serialized = json.dumps(top)
    assert "topsecret" not in serialized
    assert "csrf123" not in serialized
    assert "?" not in serialized

    # Advance past 5 minutes (300s) -> ring drains cleanly
    clk.advance(301.0)
    assert hub.top_recent_requests(limit=8) == []


# ---------------------------------------------------------------------------
# 6. SQLite Atomic Write Budget, Refund Semantics & Comment Queries
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_store_bili_write_budget_atomic_caps_refund_and_comment_queries(tmp_path: Path) -> None:
    clk = _FakeClock()
    store = WatchStore(tmp_path / "budget.sqlite3", clock=clk)
    await store.initialize()
    try:
        # Minute cap = 2, day cap = 3
        ok1, id1, r1 = await store.reserve_bili_write_slot("comment_reply", max_per_minute=2, max_per_day=3)
        ok2, id2, r2 = await store.reserve_bili_write_slot("dm_send", max_per_minute=2, max_per_day=3)
        ok3, id3, r3 = await store.reserve_bili_write_slot("comment_at", max_per_minute=2, max_per_day=3)
        assert ok1 is True and int(id1 or 0) > 0 and r1 == ""
        assert ok2 is True and int(id2 or 0) > 0 and r2 == ""
        assert ok3 is False and id3 is None and r3.startswith("minute_cap_reached")

        # Refund slot 2 (confirmed failure) -> slot frees up
        refunded = await store.refund_bili_write_slot(id2)
        assert refunded is True
        ok4, id4, _ = await store.reserve_bili_write_slot("comment_at", max_per_minute=2, max_per_day=3)
        assert ok4 is True and int(id4 or 0) > 0

        # Advance 65s (next minute): 2 used today, 1 left for day cap=3
        clk.advance(65.0)
        ok5, id5, _ = await store.reserve_bili_write_slot("comment_reply", max_per_minute=2, max_per_day=3)
        ok6, id6, r6 = await store.reserve_bili_write_slot("comment_reply", max_per_minute=2, max_per_day=3)
        assert ok5 is True and int(id5 or 0) > 0
        assert ok6 is False and id6 is None and r6.startswith("day_cap_reached")

        # Unlimited day cap (-1) allows reserving beyond 3
        ok7, id7, _ = await store.reserve_bili_write_slot("comment_reply", max_per_minute=5, max_per_day=-1)
        assert ok7 is True and int(id7 or 0) > 0

        snap = await store.get_bili_write_budget_snapshot(max_per_minute=5, max_per_day=-1)
        assert snap["minute_used"] == 2
        assert snap["day_used"] == 4
        assert snap["day_limit"] == -1

        # Recent outbound comments & per-target 24h counters
        await store.record_comment_interaction(
            9001,
            oid=55555,
            reply_type=1,
            feed_kind="reply",
            bvid="BV1xx411c7mD",
            sender_mid="777888",
            sender_name="Passerby",
            incoming_text="原评论",
            decision="reply",
            reply_text="哈哈这段剪辑节奏太妙了",
            posted_rpid=9101,
        )
        await store.record_comment_interaction(
            9002,
            oid=55555,
            reply_type=1,
            feed_kind="reply",
            bvid="BV1xx411c7mD",
            sender_mid="777888",
            sender_name="Passerby",
            incoming_text="原评论2",
            decision="reply",
            reply_text="这个BGM一出来就绷不住了",
            posted_rpid=9102,
        )
        recent = await store.list_recent_outbound_bili_comments(limit=10, hours=24)
        assert len(recent) == 2
        assert "这个BGM一出来就绷不住了" in recent

        counts = await store.count_bili_replies_for_target(oid=55555, user_mid="777888", hours=24)
        assert counts["oid_count"] == 2
        assert counts["user_count"] == 2
    finally:
        await store.close()


# ---------------------------------------------------------------------------
# 7. Strict Proxy No-Silent-Direct-Fallback + Credential Redaction
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_strict_proxy_no_silent_direct_fallback_and_credential_redaction() -> None:
    cfg = WatchConfig(proxy_url="http://alice:super_secret_pw@127.0.0.1:7890")
    transport_calls = 0

    def _failing_proxy(_request: httpx.Request) -> httpx.Response:
        nonlocal transport_calls
        transport_calls += 1
        raise httpx.ProxyError("407 Proxy Authentication Required for http://alice:super_secret_pw@127.0.0.1:7890")

    client = build_httpx_client(cfg, transport=httpx.MockTransport(_failing_proxy))
    assert isinstance(client, StrictProxyAsyncClient)
    assert isinstance(client, httpx.AsyncClient)
    try:
        with pytest.raises(ProxyDeliveryError) as exc_info:
            await client.get("https://api.bilibili.com/x/web-interface/nav")
        msg = str(exc_info.value)
        assert "super_secret_pw" not in msg
        assert "127.0.0.1:7890" in msg
        assert transport_calls == 1  # Strictly zero silent direct retry!
    finally:
        await client.aclose()


# ---------------------------------------------------------------------------
# 8. Auth `b_nut` Set-Cookie Capture/Persistence + Chrome/136 UA
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_auth_bnut_capture_persistence_and_chrome_136_ua(tmp_path: Path) -> None:
    assert "Chrome/136.0.0.0" in BILI_DESKTOP_UA
    assert "Chrome/131" not in BILI_DESKTOP_UA
    assert "Chrome/136.0.0.0" in WBI_DEFAULT_HEADERS["User-Agent"]

    def _spi_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"code": 0, "data": {"b_3": "BUVID3_OK", "b_4": "BUVID4_OK"}},
            headers=[("Set-Cookie", "b_nut=1745001234; Path=/; Domain=.bilibili.com")],
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(_spi_handler)) as raw:
        auth = BilibiliAuthManager(tmp_path, http_client=raw)
        await auth.ensure_buvid(force_refresh=True)
        assert auth.b_nut == "1745001234"
        cookies = auth.get_cookies_dict(include_auth=False)
        assert cookies["b_nut"] == "1745001234"
        assert cookies["buvid3"] == "BUVID3_OK"

        # Persists across reload and survives logout
        auth._sessdata = "s"
        auth._bili_jct = "c"
        auth._save_session()
        await auth.logout()
        reloaded = BilibiliAuthManager(tmp_path, http_client=raw)
        assert reloaded.b_nut == "1745001234"
        assert reloaded.is_logged_in() is False


# ---------------------------------------------------------------------------
# 9. Outbound Comment Validation & Local Quiet Hours
# ---------------------------------------------------------------------------


def test_validate_outbound_comment_url_strip_empty_and_dice_dedup() -> None:
    # Strips bare URLs while preserving natural prose
    res_url = validate_outbound_comment("快看这个超可爱 https://b23.tv/BV1xx411c7mD www.bilibili.com/video/123 笑死我了")
    assert res_url["ok"] is True
    assert "https://" not in res_url["text"]
    assert "www.bilibili.com" not in res_url["text"]
    assert len(res_url["stripped_urls"]) == 2

    # Empty / punctuation-only / URL-only rejected
    assert validate_outbound_comment("   ")["ok"] is False
    assert validate_outbound_comment("。。。！！！~~~")["ok"] is False
    res_only_url = validate_outbound_comment("https://b23.tv/abc123")
    assert res_only_url["ok"] is False
    assert res_only_url["reason"] == "empty_after_url_strip"

    # Character 2-gram Dice >= 0.72 near-duplicate rejected
    recent = ["这个剪辑转场也太丝滑了吧，看得我停不下来！"]
    res_dup = validate_outbound_comment("这个剪辑转场也太丝滑了吧，看得我根本停不下来", recent_texts=recent)
    assert res_dup["ok"] is False
    assert res_dup["reason"].startswith("duplicate_similarity:")
    assert res_dup["max_similarity"] >= 0.72

    # Distinct comment allowed
    res_ok = validate_outbound_comment("猫猫突然跳起来拍镜头那一下把我都逗乐了", recent_texts=recent)
    assert res_ok["ok"] is True


def test_local_quiet_hours_same_day_overnight_empty_and_invalid() -> None:
    tz = timezone(timedelta(hours=8))

    # Same-day window
    hub = BilibiliRiskHub(config={"local_quiet_hours": "13:00-15:00"})
    assert hub.is_local_quiet_hours(datetime(2026, 6, 1, 13, 30, tzinfo=tz)) == (True, "13:00-15:00")
    assert hub.is_local_quiet_hours(datetime(2026, 6, 1, 15, 0, tzinfo=tz))[0] is False

    # Overnight cross-midnight window
    hub_night = BilibiliRiskHub(config={"local_quiet_hours": "23:30-07:00"})
    assert hub_night.is_local_quiet_hours(datetime(2026, 6, 1, 23, 45, tzinfo=tz))[0] is True
    assert hub_night.is_local_quiet_hours(datetime(2026, 6, 2, 3, 15, tzinfo=tz))[0] is True
    assert hub_night.is_local_quiet_hours(datetime(2026, 6, 2, 7, 0, tzinfo=tz))[0] is False
    assert hub_night.is_local_quiet_hours(datetime(2026, 6, 2, 12, 0, tzinfo=tz))[0] is False

    # Empty disabled
    assert validate_local_quiet_hours("") == ""
    hub_off = BilibiliRiskHub(config={"local_quiet_hours": ""})
    assert hub_off.is_local_quiet_hours(datetime(2026, 6, 2, 3, 0, tzinfo=tz)) == (False, "")

    # Invalid formats rejected
    for bad in ("25:00-07:00", "01:60-07:00", "02:00-02:00", "not-a-range"):
        with pytest.raises(ValueError):
            validate_local_quiet_hours(bad)


# ---------------------------------------------------------------------------
# 10. HTTP -509, DM Budget Refund vs Uncertain Timeout, & DM Adapter Floor
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_http_509_code_and_dm_client_budget_and_adapter_polling_floor(tmp_path: Path) -> None:
    clk = _FakeClock()
    store = WatchStore(tmp_path / "dm_http.sqlite3", clock=clk)
    await store.initialize()
    hub = BilibiliRiskHub(store=store, clock=clk, mono_clock=clk)
    signer = WbiSigner()
    signer.set_keys("imgkey12345678901234567890123456", "subkey12345678901234567890123456")

    mode = {"step": "http_509"}

    def _handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/x/web-interface/nav" in url:
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "wbi_img": {
                            "img_url": "https://i0.hdslb.com/bfs/wbi/imgkey12345678901234567890123456.png",
                            "sub_url": "https://i0.hdslb.com/bfs/wbi/subkey12345678901234567890123456.png",
                        }
                    },
                },
            )
        if "/x/web-interface/view" in url:
            return httpx.Response(200, json={"code": -509, "message": "请求过于频繁"})
        if BILI_DM_SEND_MSG_URL in url:
            if mode["step"] == "dm_412":
                return httpx.Response(412, text="risk")
            if mode["step"] == "dm_timeout":
                raise httpx.ReadTimeout("read timed out after send")
            return httpx.Response(200, json={"code": 0, "data": {"msg_key": 777}})
        return httpx.Response(200, json={"code": 0, "data": {}})

    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as raw:
            auth = _make_logged_in_auth(tmp_path, http_client=raw)
            http_client = BilibiliHttpClient(auth, http_client=raw, risk_hub=hub)

            # HTTP -509 trips EndpointRiskGate & RiskHub
            with pytest.raises(RateLimitError, match="-509"):
                await http_client._api_get(BILI_VIEW_URL, params={"bvid": "BV1xx411c7mD"})
            assert http_client.risk_gate.is_blocked("view") is True
            assert hub.is_cooling_down()[0] is True

            await hub.reset_all()

            dm_client = BilibiliDmClient(
                auth,
                raw_http_client=raw,
                wbi_signer=signer,
                risk_hub=hub,
                store=store,
            )

            # Confirmed failure (HTTP 412) refunds write slot
            mode["step"] = "dm_412"
            with pytest.raises(RateLimitError):
                await dm_client.send_text("200002", "hello", inter_bubble_sleep=False)
            snap_after_412 = await store.get_bili_write_budget_snapshot()
            assert snap_after_412["day_used"] == 0

            # Clear bus so next send runs; ReadTimeout (uncertain) MUST NOT refund slot!
            await hub.reset_all()
            mode["step"] = "dm_timeout"
            with pytest.raises(Exception):
                await dm_client.send_text("200002", "hello uncertain", inter_bubble_sleep=False)
            snap_after_timeout = await store.get_bili_write_budget_snapshot()
            assert snap_after_timeout["day_used"] == 1

            # DM adapter respects adaptive polling floor & exposes snapshot_rate_limit
            import asyncio

            adapter = BilibiliPlatformAdapter(
                {"id": "bili_test", "idle_poll_seconds": 18, "active_poll_seconds": 4},
                {},
                asyncio.Queue(),
            )
            adapter.attach_shared_runtime(auth, dm_client, risk_hub=hub)
            await hub.record_risk_event("bili_dm_poll", 412, channel="dm_poll")
            assert adapter._next_poll_delay() >= 60.0
            adapter._rate_limited_until = 9_999_999_999.0
            adapter._last_error_text = "http_412"
            assert adapter.snapshot_rate_limit()["rate_limited"] is True
            adapter.clear_rate_limit()
            assert adapter.snapshot_rate_limit()["rate_limited"] is False
    finally:
        await store.close()


# ---------------------------------------------------------------------------
# 11. main.reset_all_runtime_breakers() Clears All 4 Layers
# ---------------------------------------------------------------------------


def test_main_reset_all_runtime_breakers_clears_all_layers(tmp_path: Path) -> None:
    import main as plugin_main

    plugin = object.__new__(plugin_main.VideoWatchPlugin)
    plugin.context = types.SimpleNamespace(platform_manager=None)
    plugin.shared_browser = types.SimpleNamespace(
        captcha_cleared=False,
        clear_captcha=lambda: setattr(plugin.shared_browser, "captcha_cleared", True),
    )

    auth = _make_logged_in_auth(tmp_path)
    gate = EndpointRiskGate()
    gate.record_risk_hit("search")
    plugin.bili_http_client = BilibiliHttpClient(auth, risk_gate=gate)

    cc = BilibiliCommentClient(auth)
    cc._trip_backoff("reply_add", "http_412")
    plugin.bili_comment_client = cc

    dm_cleared = {"called": False}
    plugin.bili_dm_adapter = types.SimpleNamespace(
        clear_rate_limit=lambda: dm_cleared.__setitem__("called", True)
    )

    cleared = plugin.reset_all_runtime_breakers()
    assert cleared["douyin_browser_captcha"] is True
    assert cleared["bili_http_risk_gate"] is True
    assert cleared["bili_comment_cooldowns"] is True
    assert cleared["bili_dm_rate_limit"] is True
    assert gate.is_blocked("search") is False
    assert cc.snapshot_cooldowns() == []
    assert dm_cleared["called"] is True


# ---------------------------------------------------------------------------
# 12. Web API: 43 Routes Invariant, GET /status, POST /breaker/reset, POST /config
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_web_api_status_breaker_reset_config_validation_and_43_routes_invariant(tmp_path: Path) -> None:
    # Verify _conf_schema.json leaf count == 172 and bilibili_risk has 5 keys
    schema_path = Path(__file__).resolve().parent.parent / "_conf_schema.json"
    schema_raw = json.loads(schema_path.read_text(encoding="utf-8"))
    assert "bilibili_risk" in schema_raw
    assert set(schema_raw["bilibili_risk"]["items"].keys()) == {
        "auto_pause_on_risk",
        "shadow_hidden_pause_threshold",
        "write_max_per_minute",
        "write_max_per_day",
        "local_quiet_hours",
    }
    leaf_count = sum(len(sec.get("items") or {}) for sec in schema_raw.values() if isinstance(sec, dict))
    assert leaf_count == 172

    clk = _FakeClock()
    store = WatchStore(tmp_path / "web_api.sqlite3", clock=clk)
    await store.initialize()
    try:
        hub = BilibiliRiskHub(store=store, clock=clk, mono_clock=clk)
        auth = _make_logged_in_auth(tmp_path)
        gate = EndpointRiskGate()
        gate.record_risk_hit("space")
        bili_http = BilibiliHttpClient(auth, risk_gate=gate, risk_hub=hub)
        bili_comment = BilibiliCommentClient(auth, risk_hub=hub)
        bili_comment._trip_backoff("msgfeed_at", "http_412")
        dm_state = {"rate_limited": True}
        fake_dm_adapter = types.SimpleNamespace(
            snapshot_rate_limit=lambda: {
                "rate_limited": dm_state["rate_limited"],
                "remaining_s": 120.0 if dm_state["rate_limited"] else 0.0,
                "reason": "dm_412" if dm_state["rate_limited"] else "",
            },
            clear_rate_limit=lambda: dm_state.__setitem__("rate_limited", False),
        )
        await hub.record_risk_event("bili_http:space", -412, channel="http_space")
        hub.record_request("GET", "https://api.bilibili.com/x/msgfeed/at?platform=web")

        applied_updates = {"count": 0}

        class _FakePlugin:
            PLUGIN_VERSION = "1.5.5"
            context = types.SimpleNamespace(platform_manager=None)
            config: dict[str, Any] = {}
            watch_config = WatchConfig()
            bili_auth = auth
            bili_http_client = bili_http
            bili_comment_client = bili_comment
            bili_risk_hub = hub
            bili_dm_adapter = fake_dm_adapter
            shared_browser = None
            dm_client = None
            bridge = None
            role_gate = None
            proactive = None
            comment_interactor = None
            douyin_comment_interactor = None

            def __init__(self) -> None:
                self.store = store
                self.config = {}

            def _find_live_bili_dm_adapters(self) -> list[Any]:
                return [fake_dm_adapter]

            def reset_all_runtime_breakers(self) -> dict[str, bool]:
                gate.clear_all()
                bili_comment.clear_cooldowns()
                fake_dm_adapter.clear_rate_limit()
                return {
                    "douyin_browser_captcha": False,
                    "bili_http_risk_gate": True,
                    "bili_comment_cooldowns": True,
                    "bili_dm_rate_limit": True,
                }

            async def apply_config_update(self) -> None:
                applied_updates["count"] += 1
                self.bili_risk_hub.update_config(self.config)

        plugin = _FakePlugin()
        current_req = {"req": _FakeReq()}
        api = VideoWatchWebAPI(plugin, request_getter=lambda: current_req["req"])

        # Strict route count invariant: 43 upstream + 1 local room-access route
        assert len(api.route_specs()) == 44

        # 1) GET /status exposes locked bili_risk schema + all 4 active cooldown layers
        st_resp = await api.api_status()
        assert st_resp["status"] == "ok"
        br = st_resp["data"]["bili_risk"]
        expected_keys = {
            "emergency_read_only",
            "emergency_reason",
            "emergency_triggered_by",
            "emergency_updated_at",
            "account_cooldown_remaining_s",
            "account_cooldown_reason",
            "account_backoff_streak",
            "shadow_hidden_streak",
            "shadow_hidden_threshold",
            "auto_pause_on_risk",
            "local_quiet_hours",
            "in_local_quiet_hours",
            "polling_floors",
            "write_budget",
            "active_cooldowns",
            "recent_top_endpoints",
            "last_alert",
        }
        assert expected_keys.issubset(br.keys())
        layers = {item["layer"] for item in br["active_cooldowns"]}
        assert layers == {"account_bus", "http_endpoint_gate", "comment_client", "dm_adapter"}
        assert br["recent_top_endpoints"][0]["path"] == "/x/msgfeed/at"

        # 2) POST /breaker/reset action="set_emergency_read_only" toggles RO on & off
        current_req["req"] = _FakeReq(
            body={"action": "set_emergency_read_only", "enabled": True, "reason": "控制台手动开启"}
        )
        ro_on_resp = await api.api_breaker_reset()
        assert ro_on_resp["status"] == "ok"
        assert ro_on_resp["data"]["emergency_read_only"] is True
        assert ro_on_resp["data"]["bili_risk"]["emergency_read_only"] is True

        current_req["req"] = _FakeReq(body={"action": "set_emergency_read_only", "enabled": False})
        ro_off_resp = await api.api_breaker_reset()
        assert ro_off_resp["status"] == "ok"
        assert ro_off_resp["data"]["emergency_read_only"] is False

        # 3) POST /breaker/reset {} clears ALL 4 layers + SQLite circuit
        current_req["req"] = _FakeReq(body={})
        reset_resp = await api.api_breaker_reset()
        assert reset_resp["status"] == "ok"
        assert reset_resp["data"]["cleared"] is True
        assert reset_resp["data"]["bili_risk"]["active_cooldowns"] == []
        assert reset_resp["data"]["bili_risk"]["account_cooldown_remaining_s"] == 0.0
        assert (await store.is_circuit_open(ACCOUNT_RISK_BREAKER_KEY))[0] is False

        # 4) POST /config validates bilibili_risk.* strictly
        current_req["req"] = _FakeReq(
            body={
                "bilibili_risk": {
                    "auto_pause_on_risk": False,
                    "shadow_hidden_pause_threshold": 3,
                    "write_max_per_minute": 10,
                    "write_max_per_day": -1,
                    "local_quiet_hours": "1:30-7:30",
                }
            }
        )
        cfg_ok = await api.api_save_config()
        assert cfg_ok["status"] == "ok"
        assert plugin.config["bilibili_risk"]["local_quiet_hours"] == "01:30-07:30"
        assert plugin.config["bilibili_risk"]["write_max_per_day"] == -1
        assert hub.local_quiet_hours == "01:30-07:30"
        assert hub.write_max_per_day == -1

        # Invalid quiet hours rejected
        current_req["req"] = _FakeReq(body={"bilibili_risk": {"local_quiet_hours": "25:00-07:00"}})
        with pytest.raises(ValueError):
            await api.api_save_config()

        # Out-of-range shadow_hidden_pause_threshold rejected
        current_req["req"] = _FakeReq(body={"bilibili_risk": {"shadow_hidden_pause_threshold": 99}})
        with pytest.raises(ValueError):
            await api.api_save_config()

        # Invalid write_max_per_day=0 rejected (must be -1 or >= 1)
        current_req["req"] = _FakeReq(body={"bilibili_risk": {"write_max_per_day": 0}})
        with pytest.raises(ValueError):
            await api.api_save_config()
    finally:
        await store.close()


# ---------------------------------------------------------------------------
# 13. Verifier P1 Regression: Manual Recheck Visibility & rpid Dedup
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_manual_recheck_visibility_and_rpid_dedup_never_retrigger_emergency_ro(tmp_path: Path) -> None:
    clk = _FakeClock()
    store = WatchStore(tmp_path / "manual_recheck.sqlite3", clock=clk)
    await store.initialize()
    alerts: list[tuple[str, str, dict[str, Any]]] = []

    async def _on_alert(kind: str, msg: str, meta: dict[str, Any]) -> None:
        alerts.append((kind, msg, meta))

    try:
        hub = BilibiliRiskHub(
            store=store,
            config={"auto_pause_on_risk": True, "shadow_hidden_pause_threshold": 2},
            alert_callback=_on_alert,
            clock=clk,
            mono_clock=clk,
        )

        # Seed 2 historical replied_comments rows whose live visibility probe returns state=17
        for src_rpid, post_rpid in ((1001, 2001), (1002, 2002)):
            await store.record_comment_interaction(
                src_rpid,
                oid=88001,
                reply_type=1,
                feed_kind="reply",
                bvid="BV1xx411c7mD",
                sender_mid="300001",
                sender_name="Peer",
                incoming_text="原评论",
                decision="reply",
                reply_text="自动回复内容",
                posted_rpid=post_rpid,
                visibility_status="shadow_hidden",
                remote_state=17,
            )

        class _AlwaysHiddenCommentClient:
            async def check_comment_visibility(self, **kwargs: Any) -> dict[str, Any]:
                return {
                    "checked": True,
                    "found": True,
                    "auth_found": True,
                    "anon_found": False,
                    "anon_skipped": False,
                    "remote_state": 17,
                    "root_state": 0,
                    "auth_invisible": True,
                    "code": 0,
                    "auth_check": {"checked": True, "found": True, "remote_state": 17},
                    "anon_check": {"checked": True, "found": False, "remote_state": None},
                }

        verifier = CommentVisibilityVerifier(
            _AlwaysHiddenCommentClient(),
            store=store,
            risk_hub=hub,
        )

        # Defense-in-depth 1: direct rpid deduplication in BilibiliRiskHub
        r1 = await hub.record_visibility_outcome(
            "shadow_hidden", source="comment_interact", remote_state=17, rpid=2001
        )
        assert r1["shadow_hidden_streak"] == 1
        assert r1["deduplicated"] is False
        assert hub.is_emergency_read_only()[0] is False

        r1_dup = await hub.record_visibility_outcome(
            "shadow_hidden", source="comment_interact", remote_state=17, rpid=2001
        )
        assert r1_dup["deduplicated"] is True
        assert r1_dup["shadow_hidden_streak"] == 1
        assert hub.is_emergency_read_only()[0] is False

        # Defense-in-depth 2: Web API single + batch manual recheck passes notify_risk_hub=False
        class _MiniPlugin:
            PLUGIN_VERSION = "1.5.5"
            context = types.SimpleNamespace(platform_manager=None)
            config: dict[str, Any] = {}
            watch_config = WatchConfig()
            bili_risk_hub = hub
            comment_verifier = verifier
            bili_comment_client = _AlwaysHiddenCommentClient()
            comment_interactor = None

            def __init__(self) -> None:
                self.store = store

        current_req = {"req": _FakeReq(body={"action": "recheck_visibility", "rpid": 1001})}
        api = VideoWatchWebAPI(_MiniPlugin(), request_getter=lambda: current_req["req"])

        # Single manual recheck on rpid=1001 must NOT increment streak (stays 1) or trip RO
        single_resp = await api.api_comment_interact_run()
        assert single_resp["status"] == "ok"
        assert single_resp["data"]["checked_count"] == 1
        assert hub._shadow_hidden_streak == 1
        assert hub.is_emergency_read_only()[0] is False
        assert len(alerts) == 0

        # Simulate operator recovery (streak cleared to 0), then batch manual recheck (2 hidden rows)
        await hub.set_emergency_read_only(False)
        assert hub._shadow_hidden_streak == 0
        current_req["req"] = _FakeReq(body={"action": "recheck_visibility"})
        batch_resp = await api.api_comment_interact_run()
        assert batch_resp["status"] == "ok"
        assert batch_resp["data"]["checked_count"] == 2
        assert hub._shadow_hidden_streak == 0
        assert hub.is_emergency_read_only()[0] is False
        assert len(alerts) == 0
    finally:
        await store.close()


# ---------------------------------------------------------------------------
# 14. Verifier P2 Regression: 10s Burst Merge Suppresses Spurious Risk Alert
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_burst_merge_window_suppresses_spurious_risk_burst_alert(tmp_path: Path) -> None:
    clk = _FakeClock(1_750_000_000.0)
    store = WatchStore(tmp_path / "burst_alert.sqlite3", clock=clk)
    await store.initialize()
    alerts: list[tuple[str, str, dict[str, Any]]] = []

    async def _on_alert(kind: str, msg: str, meta: dict[str, Any]) -> None:
        alerts.append((kind, msg, meta))

    try:
        hub = BilibiliRiskHub(store=store, alert_callback=_on_alert, clock=clk, mono_clock=clk)

        # 3 concurrent -412 hits within 1 second (all inside 10s merge window) -> 1 burst, 0 alerts!
        b1 = await hub.record_risk_event("bili_http:search", -412, channel="http_search")
        clk.advance(0.5)
        b2 = await hub.record_risk_event("bili_dm:poll", -412, channel="dm_poll")
        clk.advance(0.5)
        b3 = await hub.record_risk_event("bili_comment:at", -412, channel="comment_poll")

        assert (b1["merged_burst"], b2["merged_burst"], b3["merged_burst"]) == (False, True, True)
        assert hub._account_backoff_streak == 1
        assert hub._consecutive_risk_events == 1
        assert len(alerts) == 0

        # 2nd distinct burst (>10s later) -> still < 3 bursts, 0 alerts
        clk.advance(15.0)
        b4 = await hub.record_risk_event("bili_http:space", -412, channel="http_space")
        assert b4["merged_burst"] is False
        assert hub._consecutive_risk_events == 2
        assert len(alerts) == 0

        # 3rd distinct burst (>10s later) -> hits consecutive==3 -> emits 1 risk_burst alert!
        clk.advance(15.0)
        b5 = await hub.record_risk_event("bili_http:rcmd", -412, channel="http_rcmd")
        assert b5["merged_burst"] is False
        assert hub._consecutive_risk_events == 3
        assert b5["alert_sent"] is True
        assert len(alerts) == 1
        assert alerts[0][0] == "risk_burst"
    finally:
        await store.close()

