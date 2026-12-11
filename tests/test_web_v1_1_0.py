"""v1.1.0 Web API & Visual Dashboard contract tests (Role Gate preview, QQ-first Bilibili, retired Bilibili DM)."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import types
from pathlib import Path
from typing import Any

import pytest

from video_watch.companion.bridge import CompanionBridge
from video_watch.models import BiliAccountInfo, WatchConfig
from video_watch.store import WatchStore
from video_watch.web.api import API_PREFIX, PRESET_DEFINITIONS, VideoWatchWebAPI

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
DASHBOARD_DIR = PLUGIN_ROOT / "views" / "dashboard"
SCHEMA_PATH = PLUGIN_ROOT / "_conf_schema.json"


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


class _FakeRoleGate:
    def __init__(self) -> None:
        self.preview_calls: list[dict[str, Any]] = []
        self._last: dict[str, Any] | None = None

    def status(self) -> dict[str, Any]:
        return {
            "gate_mode": "auto",
            "judge_provider_id": "light_judge_llm",
            "allow_silent_browse": True,
            "fail_closed": True,
            "consecutive_errors": 0,
            "cache_active": False,
            "cache_remaining_s": 0.0,
            "last_decision": self._last,
        }

    async def evaluate_role_gate_preview(
        self,
        *,
        user_id: str | None = None,
        share_quota_remaining: int | None = None,
    ) -> dict[str, Any]:
        self.preview_calls.append(
            {"user_id": user_id, "share_quota_remaining": share_quota_remaining}
        )
        decision = {
            "allow_browse": True,
            "allow_share": True,
            "share_count_hint": 2,
            "reason": "角色刚忙完安排，此刻轻松有空，适合刷 B 站并顺手发 2 条到 QQ。",
            "suggested_recheck_minutes": 95,
            "mood_keywords": ["治愈猫咪", "独立游戏"],
            "platform_preference": "bilibili",
            "tier": "tier1_llm",
            "provider_used": "light_judge_llm",
            "cached": False,
            "evaluated_at": 12345.0,
            "snapshot_fingerprint": "abc123",
            "snapshot_summary": {
                "companion_connected": True,
                "companion_version": "7.5.9",
                "target_redacted": "12***89",
                "role_name": "测试角色",
                "local_time": {"iso": "2026-12-08T15:30+08:00", "weekday": "周二", "period": "下午"},
                "role_state": {
                    "state": "active",
                    "stale": False,
                    "energy": "high",
                    "busy": "free",
                    "mood": "relaxed",
                    "location": "书房",
                },
                "sleep_execution_state": "awake",
                "life_lease": None,
                "calendar_count": 1,
                "calendar_preview": [{"kind": "role_plan", "title": "傍晚散步", "start": "18:30", "end": "19:15"}],
                "active_activities_count": 0,
                "foreground_busy": False,
                "quiet_hours_active": False,
                "proactive_denied": False,
                "minutes_since_last_user_msg": 35,
                "unanswered_proactive_count": 0,
            },
        }
        self._last = decision
        return decision


class _FakeContext:
    def __init__(self) -> None:
        self.registered_web_apis: list[tuple[str, Any, list[str], str]] = []
        self.core_cfg = _FakeSaveableDict({"platform": []})
        self.platform_manager = types.SimpleNamespace(
            platforms_config=self.core_cfg["platform"],
            get_all_stats=lambda: {"platforms": []},
            get_insts=lambda: [],
        )

    def register_web_api(self, route: str, handler: Any, methods: list[str], desc: str) -> None:
        self.registered_web_apis.append((route, handler, methods, desc))

    def get_config(self) -> _FakeSaveableDict:
        return self.core_cfg

    def get_using_provider(self) -> Any:
        return types.SimpleNamespace(
            meta=lambda: types.SimpleNamespace(id="gemini_main", model="gemini-2.5-flash", type="google")
        )


@pytest.mark.asyncio
async def test_role_gate_preview_endpoint_and_status_summary(tmp_path: Path) -> None:
    store = WatchStore(tmp_path / "v110.sqlite3")
    await store.initialize()

    ctx = _FakeContext()
    fake_gate = _FakeRoleGate()

    class _FakePlugin:
        PLUGIN_VERSION = "1.1.0"

        def __init__(self) -> None:
            self.context = ctx
            self.config = _FakeSaveableDict()
            self.watch_config = WatchConfig()
            self.store = store
            self.bridge = CompanionBridge(ctx, {})
            self.role_gate = fake_gate
            self.proactive = types.SimpleNamespace(
                status=lambda: {
                    "bilibili_qq_share_mode": "smart_video_miniapp_link",
                    "next_recheck_minutes": 95,
                }
            )
            self.bili_auth = types.SimpleNamespace(
                is_logged_in=lambda: True,
                get_account_info=lambda: BiliAccountInfo(
                    logged_in=True, uid=10001, nickname="B站测试号", level=6
                ),
            )
            self.shared_browser = types.SimpleNamespace(
                is_logged_in=False,
                captcha_tripped=False,
                status_snapshot=lambda: {"is_logged_in": False, "captcha_tripped": False},
            )
            self.dm_client = None

        async def apply_config_update(self) -> None:
            return None

    req_holder: dict[str, Any] = {"req": _FakeReq(username="admin")}
    api = VideoWatchWebAPI(_FakePlugin(), request_getter=lambda: req_holder["req"])

    try:
        assert api.register() == 42
        routes = {r for r, _h, _m, _d in ctx.registered_web_apis}
        assert f"{API_PREFIX}/test/role-gate" in routes
        assert f"{API_PREFIX}/watchlist" in routes
        assert f"{API_PREFIX}/watchlist/add" in routes
        assert f"{API_PREFIX}/watchlist/delete" in routes
        assert f"{API_PREFIX}/taste" in routes
        assert f"{API_PREFIX}/comment-interact/status" in routes
        assert f"{API_PREFIX}/comment-interact/run" in routes

        # 1. GET /status exposes role_gate, QQ-first Bilibili summary, and omits retired bilibili DM platform
        r_status = await api.api_status()
        assert r_status["status"] == "ok"
        data = r_status["data"]
        assert data["plugin_version"] == "1.1.0"
        assert "bilibili" not in data["platforms"]
        assert "douyin" in data["platforms"]
        assert data["role_gate"]["gate_mode"] == "auto"
        assert data["role_gate"]["allow_silent_browse"] is True
        assert data["role_gate"]["record_watch_to_companion"] is True
        assert data["role_gate"]["next_recheck_minutes"] == 95
        assert data["config_summary"]["bilibili_qq_share_mode"] == "smart_video_miniapp_link"
        assert "bilibili_share_mode" not in data["config_summary"]
        assert "QQ" in data["accounts"]["bilibili"]["status_text"]

        # 2. POST /test/role-gate invokes evaluate_role_gate_preview with computed share_quota_remaining
        req_holder["req"] = _FakeReq(username="admin", body={})
        r_rg = await api.api_test_role_gate()
        assert r_rg["status"] == "ok"
        assert r_rg["data"]["allow_browse"] is True
        assert r_rg["data"]["allow_share"] is True
        assert r_rg["data"]["share_count_hint"] == 2
        assert r_rg["data"]["daily_share_limit"] == 5
        assert r_rg["data"]["share_quota_remaining"] == 5
        assert r_rg["data"]["snapshot_summary"]["role_name"] == "测试角色"
        assert fake_gate.preview_calls[-1]["share_quota_remaining"] == 5

        # 3. Unauthenticated operator blocked on wrapped /test/role-gate route
        rg_handler = [h for r, h, _m, _d in ctx.registered_web_apis if r == f"{API_PREFIX}/test/role-gate"][0]
        req_holder["req"] = _FakeReq(username="")
        r_unauth = await rg_handler()
        assert r_unauth["status"] == "error"
        assert r_unauth["data"]["code"] == "unauthorized"

        # 4. POST /config saves new role_gate & QQ-first Bilibili keys and drops retired bilibili_dm keys
        req_holder["req"] = _FakeReq(
            username="admin",
            body={
                "reactive": {"inject_recent_browse_memory": False},
                "proactive": {
                    "bilibili_qq_share_mode": "smart_video_or_link",
                    "enable_qq_miniapp_card": False,
                    "qq_video_max_duration_s": 120,
                    "max_shares_per_session": 2,
                    "multi_share_gap_min_s": 60,
                    "multi_share_gap_max_s": 240,
                    "bilibili_share_mode": "card_only",
                },
                "role_gate": {
                    "gate_mode": "llm",
                    "judge_provider_id": "fast_judge",
                    "allow_silent_browse": False,
                    "daily_activity_cap": 1,
                },
                "bilibili_dm": {"watched_uids": ["999999"]},
            },
        )
        r_cfg = await api.api_save_config()
        assert r_cfg["status"] == "ok"
        saved_cfg = r_cfg["data"]["config"]
        assert saved_cfg["reactive"]["inject_recent_browse_memory"] is False
        assert saved_cfg["proactive"]["bilibili_qq_share_mode"] == "smart_video_or_link"
        assert saved_cfg["proactive"]["enable_qq_miniapp_card"] is False
        assert saved_cfg["proactive"]["max_shares_per_session"] == 2
        assert saved_cfg["role_gate"]["gate_mode"] == "llm"
        assert saved_cfg["role_gate"]["judge_provider_id"] == "fast_judge"
        assert saved_cfg["role_gate"]["daily_activity_cap"] == 1
        assert "bilibili_dm" not in saved_cfg
        assert "bilibili_share_mode" not in saved_cfg["proactive"]

        # 5. All QQ-first presets + legacy dual_dm_companion alias work cleanly
        assert "qq_smart_bili" in PRESET_DEFINITIONS
        for pname in (*PRESET_DEFINITIONS.keys(), "dual_dm_companion"):
            req_holder["req"] = _FakeReq(username="admin", body={"preset": pname})
            r_pre = await api.api_apply_preset()
            assert r_pre["status"] == "ok"
            expected_bili_mode = "off" if pname == "qq_watch_only" else "smart_video_miniapp_link"
            assert r_pre["data"]["config"]["proactive"]["bilibili_qq_share_mode"] == expected_bili_mode

        # 6. POST /platform/toggle rejects bilibili with clear QQ message
        req_holder["req"] = _FakeReq(username="admin", body={"platform": "bilibili", "enable": True})
        r_bili_tog = await api.api_platform_toggle()
        assert r_bili_tog["status"] == "error"
        assert r_bili_tog["data"]["code"] == "bilibili_dm_retired"
        assert "B站已统一在 QQ 内完成双向分享与观看" in r_bili_tog["message"]

        assert api.unregister() == 42
    finally:
        await store.close()


def test_dashboard_static_contracts_v1_1_0() -> None:
    """Verify UTF-8 no-BOM, DOM IDs, schema keys, 19/19 plugin-relative endpoints, zero jargon, and JS syntax."""
    html_bytes = (DASHBOARD_DIR / "index.html").read_bytes()
    css_bytes = (DASHBOARD_DIR / "styles.css").read_bytes()
    js_bytes = (DASHBOARD_DIR / "app.js").read_bytes()

    for name, raw in (("index.html", html_bytes), ("styles.css", css_bytes), ("app.js", js_bytes)):
        assert not raw.startswith(b"\xef\xbb\xbf"), f"{name} must not have UTF-8 BOM"

    html = html_bytes.decode("utf-8")
    css = css_bytes.decode("utf-8")
    js = js_bytes.decode("utf-8")

    # 1. Every $("id") in app.js exists in index.html, and no duplicate IDs in HTML
    html_ids_list = re.findall(r'\bid="([^"]+)"', html)
    assert len(html_ids_list) == len(set(html_ids_list)), "Duplicate DOM IDs in index.html"
    html_ids = set(html_ids_list)
    js_ids = set(re.findall(r'\$\("([^"]+)"\)', js))
    missing_ids = sorted(js_ids - html_ids)
    assert missing_ids == [], f"Missing DOM IDs referenced in app.js: {missing_ids}"

    # 2. All 41 backend routes exist in app.js as plugin-relative strings (no leading slash / plugin prefix)
    api_py_text = (PLUGIN_ROOT / "video_watch" / "web" / "api.py").read_text(encoding="utf-8")
    backend_routes = re.findall(r'f"\{API_PREFIX\}/([^"]+)"', api_py_text)
    assert len(backend_routes) == 42
    for route in backend_routes:
        assert f'"{route}"' in js, f"Backend route not wired in app.js: {route}"
    static_eps = re.findall(r'\bapi(?:Get|Post)\(\s*"([^"]+)"', js)
    for ep in static_eps:
        assert not ep.startswith("/"), f"Endpoint must not start with '/': {ep}"
        assert not ep.startswith("astrbot_plugin_video_watch"), f"Endpoint must not include plugin prefix: {ep}"

    # 3. Every data-cfg attribute in index.html maps to a real leaf key in _conf_schema.json
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    cfg_paths = re.findall(r'data-cfg="([^"]+)"', html)
    assert len(cfg_paths) >= 50
    for path in cfg_paths:
        sec, key = path.split(".", 1)
        assert sec in schema and key in schema[sec]["items"], f"Invalid schema key in index.html: {path}"
    assert "bilibili_dm" not in html
    assert "bilibili_share_mode" not in html
    assert "toggle-overview-bili-dm" not in html
    assert "toggle-wiz-bili-dm" not in html

    # 4. Zero external CDNs, zero inline HTML handlers, zero forbidden jargon in visible HTML text
    assert not re.search(r'(?:src|href)="https?://', html, re.IGNORECASE)
    assert not re.search(r'url\(\s*[\'"]?https?://', css, re.IGNORECASE)
    assert not re.search(r'\son[a-z]+\s*=', html, re.IGNORECASE)
    visible_text = re.sub(r"<[^>]+>", " ", html)
    for jargon in ("SESSDATA", "bili_jct", "DedeUserID", "Cookie", "provider_id", "UMO", "aweme_id"):
        assert not re.search(jargon, visible_text, re.IGNORECASE), f"Forbidden jargon in HTML: {jargon}"

    # 5. Verify Role Gate preview button & Bilibili QQ-first label exist
    assert "试测此刻状态判断" in html
    assert "B 站账号登录（用于高清视频 / AI 字幕 / 热门刷片与防风控，分享均在 QQ 进行）" in html

    # 6. Verify `node --check views/dashboard/app.js` passes cleanly when node is installed
    node_bin = shutil.which("node")
    if node_bin:
        proc = subprocess.run(
            [node_bin, "--check", str(DASHBOARD_DIR / "app.js")],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"node --check failed: {proc.stderr}"
