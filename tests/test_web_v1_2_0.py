"""v1.2.0 Web API & private_companion-style Dashboard tests.

Covers:
- 4 new REST routes: GET /watchlist, POST /watchlist/add, POST /watchlist/delete, GET /taste
- Operator auth guard on all 4 new routes
- STT visibility in GET /status and GET /providers (probing get_all_stt_providers & get_using_stt_provider)
- v1.2.0 VideoDigest fields in POST /test/watch (timeline, audio_status, impression, self_score, tname, is_pure_ad)
- v1.2.0 config schema keys persistence via POST /config
- Redesigned private_companion-style Dashboard static & theme contracts (Courtyard + Dawn + Night)
"""

from __future__ import annotations

import json
import re
import types
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from video_watch.companion.bridge import CompanionBridge
from video_watch.companion.reactive import WatchResult
from video_watch.models import BiliAccountInfo, VideoDigest, WatchConfig
from video_watch.store import WatchStore
from video_watch.web.api import API_PREFIX, VideoWatchWebAPI

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
DASHBOARD_DIR = PLUGIN_ROOT / "views" / "dashboard"


class _FakeReq:
    def __init__(
        self,
        *,
        username: str = "admin",
        query: dict[str, str] | None = None,
        body: dict[str, Any] | None = None,
    ) -> None:
        self.username = username
        self.query = dict(query or {})
        self._body = dict(body or {})

    async def json(self, default: Any = None) -> Any:
        return self._body if self._body is not None else default


class _FakeSaveableDict(dict):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.save_count = 0

    def save_config(self) -> None:
        self.save_count += 1


class _FakeContextV12:
    def __init__(self, *, with_stt: bool = True) -> None:
        self.registered_web_apis: list[tuple[str, Any, list[str], str]] = []
        self.core_cfg = _FakeSaveableDict({"platform": []})
        self.platform_manager = types.SimpleNamespace(
            platforms_config=self.core_cfg["platform"],
            get_all_stats=lambda: {"platforms": []},
            get_insts=lambda: [],
        )
        self._with_stt = with_stt
        self._stt_prov = types.SimpleNamespace(
            meta=lambda: types.SimpleNamespace(
                id="whisper_default", model="whisper-1", type="openai_stt"
            )
        )

    def register_web_api(self, route: str, handler: Any, methods: list[str], desc: str) -> None:
        self.registered_web_apis.append((route, handler, methods, desc))

    def get_config(self) -> _FakeSaveableDict:
        return self.core_cfg

    def get_all_providers(self) -> list[Any]:
        return [
            types.SimpleNamespace(
                meta=lambda: types.SimpleNamespace(
                    id="gemini_main", model="gemini-2.5-flash", type="googlegenai"
                ),
                modalities=["text", "image", "video", "audio"],
            )
        ]

    def get_using_provider(self) -> Any:
        return self.get_all_providers()[0]

    def get_all_stt_providers(self) -> list[Any]:
        return [self._stt_prov] if self._with_stt else []

    def get_using_stt_provider(self) -> Any:
        return self._stt_prov if self._with_stt else None


def _make_plugin(store: WatchStore, ctx: _FakeContextV12) -> Any:
    class _FakePluginV12:
        PLUGIN_VERSION = "1.2.0"

        def __init__(self) -> None:
            self.context = ctx
            self.config = _FakeSaveableDict()
            self.watch_config = WatchConfig()
            self.store = store
            self.bridge = CompanionBridge(ctx, {})
            self.bili_auth = types.SimpleNamespace(
                is_logged_in=lambda: True,
                get_account_info=lambda: BiliAccountInfo(
                    logged_in=True, uid=10086, nickname="测试B站小号", level=5
                ),
            )
            self.shared_browser = types.SimpleNamespace(
                is_logged_in=False,
                captcha_tripped=False,
                status_snapshot=lambda: {"is_logged_in": False, "captcha_tripped": False},
            )
            self.dm_client = None
            self.reactive = types.SimpleNamespace(watch_ref=self._watch_ref)

        async def _watch_ref(self, url: str, **_kwargs: Any) -> WatchResult:
            digest = VideoDigest(
                platform="bilibili",
                media_id="BV1v120test1",
                title_or_desc="手冲咖啡入门测试视频",
                author_name="测试咖啡馆",
                share_url="https://www.bilibili.com/video/BV1v120test1",
                duration_s=112.0,
                summary="讲解了水温控制与注水节奏两个关键点。",
                visual_highlights=["开头特写展示滤杯与温度计"],
                spoken_points=["水温建议控制在 90~92 度"],
                mood_and_bgm="轻快木吉他伴奏",
                notable_comments=["终于看懂闷蒸了"],
                mode_used="keyframes_stt",
                confidence="high",
                timeline=(
                    {"at": 8, "text": "介绍豆子研磨度与滤杯"},
                    {"at": 62, "text": "演示三段式注水与收尾"},
                ),
                audio_status="speech",
                impression="干货很足而且节奏舒服。",
                self_score=8.5,
                tname="美食",
                is_pure_ad=False,
            )
            return WatchResult(digest=digest)

        async def apply_config_update(self) -> None:
            return None

    return _FakePluginV12()


@pytest.mark.asyncio
async def test_v1_2_0_watchlist_taste_stt_and_watch_digest(tmp_path: Path) -> None:
    now_ref = {"t": 1_760_000_000.0}
    store = WatchStore(tmp_path / "v120.sqlite3", clock=lambda: now_ref["t"])
    await store.initialize()
    ctx = _FakeContextV12(with_stt=True)
    plugin = _make_plugin(store, ctx)

    req_holder: dict[str, Any] = {"req": _FakeReq(username="admin")}
    api = VideoWatchWebAPI(plugin, request_getter=lambda: req_holder["req"])

    try:
        assert api.register() == 42

        # 1. Auth guard blocks unauthenticated operator on all 6 new v1.2.0 routes
        new_routes = (
            f"{API_PREFIX}/watchlist",
            f"{API_PREFIX}/watchlist/add",
            f"{API_PREFIX}/watchlist/delete",
            f"{API_PREFIX}/taste",
            f"{API_PREFIX}/comment-interact/status",
            f"{API_PREFIX}/comment-interact/run",
        )
        route_map = {r: h for r, h, _m, _d in ctx.registered_web_apis}
        req_holder["req"] = _FakeReq(username="")
        for route in new_routes:
            assert route in route_map
            res = await route_map[route]()
            assert res["status"] == "error"
            assert res["data"]["code"] == "unauthorized"

        # 2. Watchlist CRUD: add -> list -> delete
        req_holder["req"] = _FakeReq(
            username="admin",
            body={"target": "https://www.bilibili.com/video/BV1GJ411x7h7", "note": "晚饭后一起看"},
        )
        r_add1 = await api.api_watchlist_add()
        assert r_add1["status"] == "ok"
        assert r_add1["data"]["added"] is True
        item1_id = r_add1["data"]["item"]["id"]
        assert r_add1["data"]["item"]["platform"] == "bilibili"
        assert r_add1["data"]["item"]["note"] == "晚饭后一起看"

        req_holder["req"] = _FakeReq(
            username="admin",
            body={"target": "独立游戏纪录片", "note": "有空搜搜"},
        )
        r_add2 = await api.api_watchlist_add()
        assert r_add2["status"] == "ok"
        item2_id = r_add2["data"]["item"]["id"]

        # Reject empty target cleanly via wrapped handler
        req_holder["req"] = _FakeReq(username="admin", body={"target": "   "})
        r_bad = await route_map[f"{API_PREFIX}/watchlist/add"]()
        assert r_bad["status"] == "error"
        assert r_bad["data"]["code"] == "invalid_argument"

        req_holder["req"] = _FakeReq(username="admin", query={"state": "pending"})
        r_list = await api.api_watchlist()
        assert r_list["status"] == "ok"
        assert r_list["data"]["pending_count"] == 2
        assert len(r_list["data"]["items"]) == 2

        # Delete first item
        req_holder["req"] = _FakeReq(username="admin", body={"id": item1_id})
        r_del = await api.api_watchlist_delete()
        assert r_del["status"] == "ok"
        assert r_del["data"]["deleted"] is True

        req_holder["req"] = _FakeReq(username="admin", query={"state": "pending"})
        r_list2 = await api.api_watchlist()
        assert r_list2["data"]["pending_count"] == 1
        assert [i["id"] for i in r_list2["data"]["items"]] == [item2_id]

        # 3. Taste summary + 30-day skipped UPs
        await store.record_watch_taste(
            "bilibili:BV1good00001",
            platform="bilibili",
            tname="动物圈",
            up_mid="1001",
            up_name="猫猫日记",
            title="橘猫伸懒腰",
            self_score=8.8,
            source_tag="rcmd",
        )
        await store.record_watch_taste(
            "bilibili:BV1good00002",
            platform="bilibili",
            tname="动物圈",
            up_mid="1002",
            up_name="小狗散步",
            title="雨后小狗踩水坑",
            self_score=8.2,
            source_tag="zone",
        )
        for idx in range(3):
            await store.record_watch_taste(
                f"bilibili:BV1skip0000{idx}",
                platform="bilibili",
                tname="娱乐",
                up_mid="9009",
                up_name="低分营销号",
                title=f"震惊标题党 {idx}",
                self_score=3.2,
                source_tag="rcmd",
            )

        req_holder["req"] = _FakeReq(username="admin", query={"days": "7"})
        r_taste = await api.api_taste()
        assert r_taste["status"] == "ok"
        tdata = r_taste["data"]
        assert tdata["total_count"] == 5
        assert "动物圈" in tdata["liked"]
        assert "娱乐" in tdata["disliked"]
        assert len(tdata["zones"]) == 2
        assert len(tdata["recent_watches"]) == 5
        assert len(tdata["skipped_ups"]) == 1
        assert tdata["skipped_ups"][0]["up_mid"] == "9009"
        assert tdata["skipped_ups"][0]["up_name"] == "低分营销号"
        assert tdata["skipped_ups"][0]["remaining_days"] == 30.0

        # 4. GET /status exposes STT availability + provider + watchlist pending count
        req_holder["req"] = _FakeReq(username="admin")
        r_status = await api.api_status()
        assert r_status["status"] == "ok"
        sdata = r_status["data"]
        assert sdata["plugin_version"] == "1.2.0"
        assert sdata["stt_available"] is True
        assert sdata["stt_provider_id"] == "whisper_default"
        assert sdata["watchlist_pending_count"] == 1
        assert sdata["model"]["stt_available"] is True
        assert sdata["model"]["stt_provider_id"] == "whisper_default"
        assert sdata["model"]["stt_provider_label"] == "whisper-1"
        assert sdata["model"]["use_stt_fallback"] is True

        # GET /providers includes active flag on STT providers
        r_prov = await api.api_providers()
        assert r_prov["status"] == "ok"
        assert r_prov["data"]["stt_providers"][0]["id"] == "whisper_default"
        assert r_prov["data"]["stt_providers"][0]["is_active"] is True
        assert r_prov["data"]["active_stt_provider_id"] == "whisper_default"

        # 5. POST /test/watch returns v1.2.0 VideoDigest fields (timeline, audio_status, self_score, impression)
        req_holder["req"] = _FakeReq(
            username="admin", body={"url": "https://www.bilibili.com/video/BV1v120test1"}
        )
        r_watch = await api.api_test_watch()
        assert r_watch["status"] == "ok"
        wdata = r_watch["data"]
        assert wdata["self_score"] == 8.5
        assert wdata["audio_status"] == "speech"
        assert wdata["tname"] == "美食"
        assert wdata["impression"] == "干货很足而且节奏舒服。"
        assert wdata["is_pure_ad"] is False
        assert len(wdata["timeline"]) == 2
        assert wdata["timeline"][0]["at"] == 8

        # 6. POST /config saves v1.2.0 proactive/understanding/role_gate keys cleanly
        req_holder["req"] = _FakeReq(
            username="admin",
            body={
                "understanding": {
                    "enable_ad_filter": False,
                    "enable_scene_keyframes": True,
                    "stt_provider_id": "whisper_default",
                    "use_stt_fallback": False,
                },
                "proactive": {
                    "bili_zone_names": ["生活", "动物圈", "美食"],
                    "enable_bili_rcmd": True,
                    "enable_frequent_up_follow": False,
                    "explore_rate": 0.25,
                    "share_min_score": 7.5,
                    "max_bili_gets_per_run": 10,
                    "enable_watch_heartbeat": True,
                },
                "role_gate": {
                    "min_promote_score": 7.0,
                },
            },
        )
        r_cfg = await api.api_save_config()
        assert r_cfg["status"] == "ok"
        cfg = r_cfg["data"]["config"]
        assert cfg["understanding"]["enable_ad_filter"] is False
        assert cfg["understanding"]["stt_provider_id"] == "whisper_default"
        assert cfg["understanding"]["use_stt_fallback"] is False
        assert cfg["proactive"]["bili_zone_names"] == ["生活", "动物圈", "美食"]
        assert cfg["proactive"]["explore_rate"] == 0.25
        assert cfg["proactive"]["share_min_score"] == 7.5
        assert cfg["proactive"]["max_bili_gets_per_run"] == 10
        assert cfg["proactive"]["enable_watch_heartbeat"] is True
        assert cfg["role_gate"]["min_promote_score"] == 7.0

        assert api.unregister() == 42
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_v1_2_0_comment_interact_routes_and_dual_role_gate(tmp_path: Path) -> None:
    store = WatchStore(tmp_path / "ci.sqlite3")
    await store.initialize()
    ctx = _FakeContextV12(with_stt=True)
    plugin = _make_plugin(store, ctx)

    run_calls: list[dict[str, Any]] = []
    comment_gate_calls: list[dict[str, Any]] = []

    class _FakeCommentGate:
        def status(self) -> dict[str, Any]:
            return {"gate_mode": "auto", "allow_silent_browse": True}

        async def evaluate_role_gate_preview(self, *, user_id=None, share_quota_remaining=None, **kwargs):
            return {"allow_browse": True, "allow_share": True, "reason": "ok", "tier": "tier1_llm"}

        async def evaluate_comment_gate_preview(self, *, user_id=None, pending_count=1, pending_preview=""):
            comment_gate_calls.append(
                {"user_id": user_id, "pending_count": pending_count, "pending_preview": pending_preview}
            )
            return {
                "allow_reply": True,
                "max_replies_this_round": 2,
                "tone_hint": "温和自然",
                "reason": "角色当前清醒空闲，可以回复评论区 @ 提及。",
                "suggested_recheck_minutes": 30,
                "tier": "tier1_llm",
                "provider_used": "gemini_main",
                "cached": False,
                "snapshot_summary": {"companion_connected": True, "role_name": "测试角色"},
            }

    class _FakeCommentInteractor:
        def status(self) -> dict[str, Any]:
            return {
                "enabled": True,
                "running": True,
                "poll_interval_minutes": 15,
                "reply_scope": "owner_only",
                "daily_reply_limit": 8,
                "today_replies": 2,
            }

        async def run_once(self, *, respect_role_gate: bool = True, dry_run: bool = False) -> dict[str, Any]:
            run_calls.append({"respect_role_gate": respect_role_gate, "dry_run": dry_run})
            return {
                "dry_run": dry_run,
                "fetched": 3,
                "actionable": 1,
                "replied": 0 if dry_run else 1,
                "would_reply": 1,
                "skipped": 2,
                "gate_allowed": True,
                "gate_reason": "演练通过",
            }

    plugin.role_gate = _FakeCommentGate()
    plugin.comment_interactor = _FakeCommentInteractor()
    req_holder: dict[str, Any] = {"req": _FakeReq(username="admin")}
    api = VideoWatchWebAPI(plugin, request_getter=lambda: req_holder["req"])

    try:
        # 1. POST /test/role-gate with mode="comment_reply"
        req_holder["req"] = _FakeReq(
            username="admin",
            body={"mode": "comment_reply", "pending_count": 2, "pending_preview": "测试提及"},
        )
        r_cg = await api.api_test_role_gate()
        assert r_cg["status"] == "ok"
        assert r_cg["data"]["mode"] == "comment_reply"
        assert r_cg["data"]["allow_reply"] is True
        assert r_cg["data"]["max_replies_this_round"] == 2
        assert r_cg["data"]["tone_hint"] == "温和自然"
        assert comment_gate_calls[-1]["pending_count"] == 2

        # 2. GET /comment-interact/status
        req_holder["req"] = _FakeReq(username="admin", query={"limit": "15"})
        r_st = await api.api_comment_interact_status()
        assert r_st["status"] == "ok"
        assert r_st["data"]["status"]["enabled"] is True
        assert r_st["data"]["status"]["reply_scope"] == "owner_only"
        assert r_st["data"]["daily_reply_limit"] == 8
        assert r_st["data"]["today_replies"] == 2
        assert isinstance(r_st["data"]["interactions"], list)

        # 3. POST /comment-interact/run (dry_run=True)
        req_holder["req"] = _FakeReq(
            username="admin",
            body={"respect_role_gate": True, "dry_run": True},
        )
        r_run = await api.api_comment_interact_run()
        assert r_run["status"] == "ok"
        assert r_run["data"]["dry_run"] is True
        assert r_run["data"]["would_reply"] == 1
        assert run_calls == [{"respect_role_gate": True, "dry_run": True}]

        # 4. GET /status surfaces comment_interact summary
        r_ov = await api.api_status()
        assert r_ov["status"] == "ok"
        assert r_ov["data"]["comment_interact"]["enabled"] is True
        assert r_ov["data"]["comment_interact"]["today_replies"] == 2

        # 5. POST /config persists comment_interact section cleanly against _conf_schema.json
        req_holder["req"] = _FakeReq(
            username="admin",
            body={
                "comment_interact": {
                    "enabled": True,
                    "reply_scope": "whitelist",
                    "owner_mid": "12345678",
                    "whitelist_mids": ["12345678", "87654321"],
                    "daily_reply_limit": 6,
                    "poll_interval_minutes": 20,
                    "handle_at": True,
                    "handle_reply": False,
                    "watch_video_before_reply": True,
                    "record_to_companion": True,
                }
            },
        )
        r_cfg = await api.api_save_config()
        assert r_cfg["status"] == "ok"
        ci_saved = r_cfg["data"]["config"]["comment_interact"]
        assert ci_saved["enabled"] is True
        assert ci_saved["reply_scope"] == "whitelist"
        assert ci_saved["owner_mid"] == "12345678"
        assert ci_saved["whitelist_mids"] == ["12345678", "87654321"]
        assert ci_saved["daily_reply_limit"] == 6
        assert ci_saved["handle_reply"] is False
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_v1_2_0_status_reports_stt_unavailable_cleanly(tmp_path: Path) -> None:
    store = WatchStore(tmp_path / "no_stt.sqlite3")
    await store.initialize()
    ctx = _FakeContextV12(with_stt=False)
    plugin = _make_plugin(store, ctx)
    api = VideoWatchWebAPI(plugin, request_getter=lambda: _FakeReq(username="admin"))
    try:
        res = await api.api_status()
        assert res["status"] == "ok"
        assert res["data"]["stt_available"] is False
        assert res["data"]["stt_provider_id"] == ""
        assert res["data"]["model"]["stt_available"] is False
    finally:
        await store.close()


def test_dashboard_v1_2_0_private_companion_style_and_features() -> None:
    """Verify redesigned private_companion palette, 5 tabs, watchlist/taste/STT controls, and zero jargon."""
    html = (DASHBOARD_DIR / "index.html").read_text(encoding="utf-8")
    css = (DASHBOARD_DIR / "styles.css").read_text(encoding="utf-8")
    js = (DASHBOARD_DIR / "app.js").read_text(encoding="utf-8")

    # 1. private_companion palette tokens (Courtyard light + Dawn + Night dark)
    assert "#eef3ec" in css  # Courtyard soft-sage canvas
    assert "#fdfefb" in css  # Warm paper surface
    assert "#46754c" in css  # Solid sage accent button
    assert "#15171f" in css  # Night dark canvas
    assert 'data-theme="dawn"' in css
    assert 'data-theme="dark"' in css

    # 2. 5 numbered tabs including Tab 03 Watchlist, Taste & Comment @-Interact
    for tab in ("overview", "wizard", "taste", "sandbox", "settings"):
        assert f'data-tab="{tab}"' in html
        assert f'id="panel-{tab}"' in html
    assert "口味、待看与 @ 互动" in html
    assert "待看备忘录" in html
    assert "近期刷片口味画像（近 7 天）" in html
    assert "自动暂避的创作者（近 30 天）" in html
    assert "B 站评论区 @ 互动" in html
    assert "试测此刻 @ 回复判断" in html
    assert "演练巡检一次（不发评论）" in html

    # 3. STT visibility (#164) in Dashboard HTML & JS
    assert "视觉模型不支持原生视频/音频、且视频无内置字幕时，自动调用 STT 转写音频口播" in html
    assert 'data-cfg="understanding.use_stt_fallback"' in html
    assert 'data-cfg="understanding.stt_provider_id"' in html
    assert "自动使用 AstrBot 默认 STT" in html
    assert "populateSttProviderSelect" in js

    # 4. Bilibili zone chips & v1.2.0 controls present
    assert 'id="bili-zone-chips"' in html
    assert 'data-cfg="proactive.enable_bili_rcmd"' in html
    assert 'data-cfg="proactive.explore_rate"' in html
    assert 'data-cfg="proactive.share_min_score"' in html
    assert 'data-cfg="role_gate.min_promote_score"' in html
    assert 'data-cfg="understanding.enable_ad_filter"' in html
    assert 'data-cfg="understanding.enable_scene_keyframes"' in html

    # 5. All 6 new v1.2.0 endpoints wired cleanly without leading slash
    for ep in (
        "watchlist",
        "watchlist/add",
        "watchlist/delete",
        "taste",
        "comment-interact/status",
        "comment-interact/run",
    ):
        assert f'"{ep}"' in js
    assert not re.search(r'\bapi(?:Get|Post)\(\s*"/', js)

    # 6. 4-step private_companion-style Guided Config + plain-Chinese Open/Close consequences (#174/#175)
    for step_num in (1, 2, 3, 4):
        assert f'id="step-pill-{step_num}"' in html
        assert f'id="wizard-step-{step_num}"' in html
    assert "wiz-step2-consequence-list" in html
    assert "wiz-step3-consequence-list" in html
    assert html.count("打开后：") >= 20
    assert html.count("关闭后：") >= 15
    assert "right: 20px; bottom: 20px;" in css
    # Overview sequential section index pills 01, 02, 03, 04
    overview_html = html.split('id="panel-overview"', 1)[1].split('id="panel-wizard"', 1)[0]
    overview_pills = re.findall(r'class="section-index">(\d+)<', overview_html)
    assert overview_pills == ["01", "02", "03", "04"], f"Unexpected overview pills: {overview_pills}"


# ==============================================================================
# v1.2.1 Bugfix Regression Tests (#204 / audit #200)
# ==============================================================================


@pytest.mark.asyncio
async def test_v1_2_1_config_validation_atomic_and_status_safe_casts(tmp_path: Path) -> None:
    store = WatchStore(tmp_path / "val.sqlite3")
    await store.initialize()
    ctx = _FakeContextV12(with_stt=True)
    plugin = _make_plugin(store, ctx)
    plugin.config["role_gate"] = {"gate_mode": "auto", "daily_activity_cap": 0}
    plugin.config["proactive"] = {"daily_watch_limit": 20, "daily_share_limit": 0}
    plugin.config["comment_interact"] = {"enabled": False, "daily_reply_limit": 0}

    req_holder: dict[str, Any] = {"req": _FakeReq(username="admin")}
    api = VideoWatchWebAPI(plugin, request_getter=lambda: req_holder["req"])

    try:
        # 1. Explicit 0 on daily_activity_cap / daily_share_limit / daily_reply_limit is preserved (never clobbered)
        r_st = await api.api_status()
        assert r_st["status"] == "ok"
        assert r_st["data"]["role_gate"]["daily_activity_cap"] == 0
        assert r_st["data"]["usage"]["daily_share_limit"] == 0
        assert r_st["data"]["comment_interact"]["daily_reply_limit"] == 0

        r_ci = await api.api_comment_interact_status()
        assert r_ci["status"] == "ok"
        assert r_ci["data"]["daily_reply_limit"] == 0

        # 2. Invalid patches raise ValueError atomically WITHOUT mutating plugin.config
        bad_patches = [
            {"proactive": {"daily_watch_limit": "not_an_int"}},
            {"proactive": {"daily_watch_limit": True}},
            {"proactive": {"explore_rate": "nan"}},
            {"proactive": {"explore_rate": float("inf")}},
            {"proactive": {"auto_browse_enabled": "yes"}},
            {"role_gate": {"gate_mode": "invalid_mode"}},
            {"douyin_dm": {"watched_conversations": "not_a_list"}},
            {"proactive": "not_a_mapping"},
        ]
        for bad in bad_patches:
            req_holder["req"] = _FakeReq(username="admin", body=bad)
            with pytest.raises(ValueError):
                await api.api_save_config()

        # Verify zero mutation occurred
        assert plugin.config["proactive"]["daily_watch_limit"] == 20
        assert plugin.config["role_gate"]["gate_mode"] == "auto"

        # 3. Corrupted pre-existing config values never crash GET /status or GET /comment-interact/status
        plugin.config["proactive"]["daily_watch_limit"] = "broken"
        plugin.config["proactive"]["explore_rate"] = "NaN"
        plugin.config["role_gate"]["daily_activity_cap"] = "oops"
        plugin.config["comment_interact"]["daily_reply_limit"] = "bad"
        r_safe = await api.api_status()
        assert r_safe["status"] == "ok"
        assert r_safe["data"]["usage"]["daily_watch_limit"] == 20
        assert r_safe["data"]["config_summary"]["explore_rate"] == 0.2
        assert r_safe["data"]["role_gate"]["daily_activity_cap"] == 2
        assert r_safe["data"]["comment_interact"]["daily_reply_limit"] == 10
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_v1_2_1_douyin_dm_sync_and_platform_toggle_preserves_settings(tmp_path: Path) -> None:
    store = WatchStore(tmp_path / "dy_sync.sqlite3")
    await store.initialize()
    ctx = _FakeContextV12(with_stt=True)
    ctx.core_cfg["platform"] = [
        {
            "id": "douyin_main",
            "type": "douyin",
            "enable": True,
            "watched_conversations": ["旧好友"],
            "active_poll_seconds": 4,
            "idle_poll_seconds": 18,
        }
    ]
    live_adapter = SimpleNamespace(
        meta=lambda: SimpleNamespace(name="douyin", id="douyin_main"),
        status="running",
        config={"watched_conversations": ["旧好友"], "active_poll_seconds": 4, "idle_poll_seconds": 18},
    )
    ctx.platform_manager = SimpleNamespace(
        get_all_stats=lambda: {"platforms": [{"id": "douyin_main", "type": "douyin", "status": "running"}]},
        get_insts=lambda: [live_adapter],
        reload=AsyncMock(),
    )

    plugin = _make_plugin(store, ctx)
    req_holder: dict[str, Any] = {"req": _FakeReq(username="admin")}
    api = VideoWatchWebAPI(plugin, request_getter=lambda: req_holder["req"])

    try:
        # 1. POST /config with douyin_dm immediately syncs core_cfg["platform"] and live adapter config
        req_holder["req"] = _FakeReq(
            username="admin",
            body={
                "douyin_dm": {
                    "watched_conversations": ["好友A", "好友B"],
                    "active_poll_seconds": 7,
                    "idle_poll_seconds": 25,
                }
            },
        )
        r_cfg = await api.api_save_config()
        assert r_cfg["status"] == "ok"
        plat_entry = ctx.core_cfg["platform"][0]
        assert plat_entry["watched_conversations"] == ["好友A", "好友B"]
        assert plat_entry["active_poll_seconds"] == 7
        assert plat_entry["idle_poll_seconds"] == 25
        assert live_adapter.config["watched_conversations"] == ["好友A", "好友B"]
        assert live_adapter.config["active_poll_seconds"] == 7
        assert live_adapter.config["idle_poll_seconds"] == 25

        # 2. POST /platform/toggle creating a brand-new entry preserves douyin_dm settings
        ctx.core_cfg["platform"] = []
        req_holder["req"] = _FakeReq(
            username="admin",
            body={"platform": "douyin", "enable": True, "watched_friend": "好友C"},
        )
        r_tog = await api.api_platform_toggle()
        assert r_tog["status"] == "ok"
        created = ctx.core_cfg["platform"][0]
        assert created["watched_conversations"] == ["好友C", "好友A", "好友B"]
        assert created["active_poll_seconds"] == 7
        assert created["idle_poll_seconds"] == 25
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_v1_2_1_presets_distinct_and_card_dm_disables_auto_browse(tmp_path: Path) -> None:
    store = WatchStore(tmp_path / "presets.sqlite3")
    await store.initialize()
    ctx = _FakeContextV12(with_stt=True)
    plugin = _make_plugin(store, ctx)
    req_holder: dict[str, Any] = {"req": _FakeReq(username="admin")}
    api = VideoWatchWebAPI(plugin, request_getter=lambda: req_holder["req"])

    try:
        # full_auto enables auto_browse_enabled
        req_holder["req"] = _FakeReq(username="admin", body={"preset": "full_auto"})
        r_full = await api.api_apply_preset()
        assert r_full["data"]["config"]["proactive"]["auto_browse_enabled"] is True

        # Switching to card_dm_chat_qq must turn auto_browse_enabled back to False
        req_holder["req"] = _FakeReq(username="admin", body={"preset": "card_dm_chat_qq"})
        r_card = await api.api_apply_preset()
        assert r_card["data"]["config"]["proactive"]["auto_browse_enabled"] is False
        assert r_card["data"]["config"]["proactive"]["douyin_share_mode"] == "card_only"

        # qq_watch_only is genuinely distinct from qq_smart_bili
        req_holder["req"] = _FakeReq(username="admin", body={"preset": "qq_watch_only"})
        r_watch = await api.api_apply_preset()
        pro_watch = r_watch["data"]["config"]["proactive"]
        assert pro_watch["auto_browse_enabled"] is False
        assert pro_watch["qq_share_mode"] == "off"
        assert pro_watch["bilibili_qq_share_mode"] == "off"
        assert pro_watch["douyin_share_mode"] == "off"

        req_holder["req"] = _FakeReq(username="admin", body={"preset": "qq_smart_bili"})
        r_smart = await api.api_apply_preset()
        pro_smart = r_smart["data"]["config"]["proactive"]
        assert pro_smart["qq_share_mode"] == "message_only"
        assert pro_smart["bilibili_qq_share_mode"] == "smart_video_miniapp_link"
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_v1_2_1_ensure_init_breaker_reset_cooldown_and_watchlist_expiry(tmp_path: Path) -> None:
    now_holder = {"ts": 1_700_000_000.0}
    store = WatchStore(tmp_path / "ops.sqlite3", clock=lambda: now_holder["ts"])
    await store.initialize()
    ctx = _FakeContextV12(with_stt=True)
    plugin = _make_plugin(store, ctx)
    plugin.config["policy"] = {"captcha_cooldown_minutes": 45}

    init_count = 0

    async def _ensure_init() -> None:
        nonlocal init_count
        init_count += 1

    risk_reset = MagicMock()
    comment_cd_clear = MagicMock()
    runtime_reset = MagicMock()
    captcha_clear = MagicMock()

    plugin._ensure_initialized = _ensure_init
    plugin.reset_all_runtime_breakers = runtime_reset
    plugin.bili_http_client = SimpleNamespace(risk_gate=SimpleNamespace(reset=risk_reset))
    plugin.bili_comment_client = SimpleNamespace(clear_cooldowns=comment_cd_clear)
    plugin.bili_auth.logout = AsyncMock()
    plugin.shared_browser.logout = AsyncMock()
    plugin.shared_browser.clear_captcha = captcha_clear

    class _CaptchaErr(RuntimeError):
        pass

    plugin.shared_browser.capture_login_qr_bytes = AsyncMock(side_effect=_CaptchaErr("captcha triggered"))

    req_holder: dict[str, Any] = {"req": _FakeReq(username="admin")}
    api = VideoWatchWebAPI(plugin, request_getter=lambda: req_holder["req"])

    try:
        # 1. _ensure_initialized called on save_config, apply_preset, bili_logout, douyin_logout
        req_holder["req"] = _FakeReq(username="admin", body={"policy": {"captcha_cooldown_minutes": 45}})
        await api.api_save_config()
        req_holder["req"] = _FakeReq(username="admin", body={"preset": "qq_smart_bili"})
        await api.api_apply_preset()
        req_holder["req"] = _FakeReq(username="admin", body={})
        await api.api_bili_logout()
        await api.api_douyin_logout()
        assert init_count == 4

        # 2. Captcha circuit breaker uses policy.captcha_cooldown_minutes * 60 (2700s, not hardcoded 7200s)
        req_holder["req"] = _FakeReq(username="admin", body={})
        r_qr = await api.api_douyin_qr_start()
        assert r_qr["status"] == "ok"
        assert r_qr["data"]["status"] == "captcha"
        circuits = await store.list_open_circuits()
        assert len(circuits) == 1
        assert circuits[0]["key"] == "browser_captcha"
        assert 2690 <= int(circuits[0]["remaining_s"]) <= 2700

        # 3. Breaker reset clears SQLite circuits + runtime risk gate + comment cooldowns + browser captcha
        req_holder["req"] = _FakeReq(username="admin", body={})
        r_rst = await api.api_breaker_reset()
        assert r_rst["status"] == "ok"
        assert await store.list_open_circuits() == []
        risk_reset.assert_called_once()
        comment_cd_clear.assert_called_once()
        runtime_reset.assert_called_once()
        captcha_clear.assert_called_once()

        # 4. GET /watchlist?state=all expires stale pending rows before returning them
        await store.add_watchlist_item(
            "https://www.bilibili.com/video/BV1stale1234",
            ttl_seconds=60,
        )
        now_holder["ts"] += 120.0
        req_holder["req"] = _FakeReq(username="admin", query={"state": "all", "limit": "20"})
        r_wl = await api.api_watchlist()
        assert r_wl["status"] == "ok"
        assert r_wl["data"]["pending_count"] == 0
        assert len(r_wl["data"]["items"]) == 1
        assert r_wl["data"]["items"][0]["state"] == "expired"
    finally:
        await store.close()


def test_dashboard_v1_2_1_bugfix_contracts() -> None:
    """Verify static CSS/JS fixes from audit #200."""
    css = (DASHBOARD_DIR / "styles.css").read_text(encoding="utf-8")
    js = (DASHBOARD_DIR / "app.js").read_text(encoding="utf-8")

    # Connection pill states match JS dataset.state values
    assert '.connection-pill[data-state="ok"]' in css
    assert '.connection-pill[data-state="warn"]' in css
    assert '.connection-pill[data-state="offline"]' in css

    # Real comment-interact/run payload fields & status handling
    for tok in (
        "fetched_count",
        "actionable_count",
        "replied_count",
        "skipped_count",
        "failed_count",
        "deferred_by_role_gate",
        "not_logged_in",
        "daily_cap_reached",
        "feed_error",
    ):
        assert tok in js, f"Missing comment-interact dry-run token in app.js: {tok}"

    # Comment history failed badge, 0 daily_activity_cap label, dropdown hydration guard, null chat recency
    assert "发送失败" in js
    assert "pill-danger" in js
    assert "仅本地记录（不写陪伴日记）" in js
    assert "dataset.hydrated" in js
    assert "recentMsgMin !== null" in js

