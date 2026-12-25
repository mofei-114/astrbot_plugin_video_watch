"""v1.3.0 Web API (9 new routes = 34 total) & 「我会陪你刷视频」 Dashboard tests.

Covers:
- All 9 new REST routes:
  1. GET  /history/search (FTS5 CJK + optional fail-open embedding hook)
  2. POST /history/pin
  3. GET  /history/refresh-candidates
  4. POST /history/refresh
  5. GET  /history/rejected (rejected_videos + gate_audit + content_hash_collisions)
  6. POST /history/restore
  7. POST /history/archive (dry_run & execute, protecting pinned videos)
  8. GET  /topics
  9. POST /topics/synthesize
- Operator auth guard on all 9 new routes
- Extended GET /history?sort=recent|ranked, GET /status memory summary, POST /watchlist/add with ttl_hours=0,
  POST /test/watch & GET /taste returning taste_reason
- Atomic POST /config validation for all 14 new v1.3.0 schema keys
- Brand rename 「我会陪你刷视频」 + logo.png + 6 private_companion themes + always-visible topbar theme switcher
"""

from __future__ import annotations

import json
import re
import types
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from video_watch.companion.bridge import CompanionBridge
from video_watch.companion.reactive import WatchResult
from video_watch.companion.topic_digest import TopicDigestConfig, TopicDigestSynthesizer
from video_watch.models import BiliAccountInfo, VideoDigest, WatchConfig
from video_watch.store import WatchStore
from video_watch.web.api import API_PREFIX, VideoWatchWebAPI

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
DASHBOARD_DIR = PLUGIN_ROOT / "views" / "dashboard"
SCHEMA_PATH = PLUGIN_ROOT / "_conf_schema.json"


class _FakeReq:
    def __init__(
        self,
        *,
        username: str = "admin",
        body: dict[str, Any] | None = None,
        query: dict[str, str] | None = None,
    ) -> None:
        self.username = username
        self._body = body or {}
        self.query = query or {}

    async def json(self, default: Any = None) -> Any:
        return self._body if self._body is not None else default


class _FakeContextV13:
    def __init__(self) -> None:
        self.registered_web_apis: list[tuple[Any, ...]] = []
        self.core_cfg: dict[str, Any] = {"platform": []}
        self.platform_manager = None

    def register_web_api(self, route: str, view_handler: Any, methods: list[str], desc: str) -> None:
        self.registered_web_apis.append((route, view_handler, methods, desc))

    def get_config(self) -> dict[str, Any]:
        return self.core_cfg

    def get_all_providers(self) -> list[Any]:
        return []

    def get_using_provider(self) -> Any:
        return None

    def get_all_stt_providers(self) -> list[Any]:
        return []

    def get_using_stt_provider(self) -> Any:
        return None


def _make_plugin(store: WatchStore, ctx: _FakeContextV13) -> Any:
    p = types.SimpleNamespace()
    p.PLUGIN_VERSION = "1.5.6"
    p.context = ctx
    p.config = {
        "reactive": {"enable": True},
        "understanding": {"vision_provider_id": ""},
        "proactive": {
            "bilibili_qq_share_mode": "smart_video_miniapp_link",
            "watchlist_ttl_hours": 72,
            "watchlist_nudge_lead_hours": 24,
            "watchlist_soft_demote_expired": False,
        },
        "role_gate": {
            "gate_mode": "auto",
            "min_promote_score": 6.5,
            "promote_score_soft_mode": False,
        },
        "memory": {
            "keep_rejected_digests": True,
            "enable_embedding_search": False,
            "enable_digest_refresh": True,
            "digest_refresh_ttl_hours": 168,
            "refresh_candidate_min_age_days": 7,
            "enable_topic_digest": True,
            "topic_digest_every_n": 20,
            "enable_video_archive": False,
            "archive_after_days": 180,
            "archive_max_importance": 0.6,
        },
    }
    p.watch_config = WatchConfig()
    p.store = store
    p.bridge = CompanionBridge(ctx)
    p.role_gate = None
    p.proactive = None
    p.comment_interactor = None
    p.topic_synthesizer = None
    p.shared_browser = types.SimpleNamespace(
        is_logged_in=False,
        captcha_tripped=False,
        status_snapshot=lambda: {"is_logged_in": False, "captcha_tripped": False},
    )
    p.dm_client = None
    p.bili_auth = types.SimpleNamespace(get_account_info=lambda: BiliAccountInfo())

    async def _watch_ref(url: str, *, depth: str = "standard", **_kw: Any) -> WatchResult:
        digest = VideoDigest(
            platform="bilibili",
            media_id="BV1taste12345",
            title_or_desc="冬日手冲咖啡指南",
            author_name="咖啡实验室",
            duration_s=120.0,
            summary="讲透水温、研磨度与闷蒸时间三个核心变量。",
            impression="很适合周末早上照着做一杯。",
            self_score=8.7,
            taste_reason="步骤清晰又治愈，画面质感很好",
            digest_version=2,
            tname="美食",
            mode_used="native_video_stream",
            confidence="high",
            share_url="https://www.bilibili.com/video/BV1taste12345",
        )
        return WatchResult(digest=digest, from_cache=False)

    p.reactive = types.SimpleNamespace(
        watch_ref=_watch_ref,
        refresh_digest=AsyncMock(
            return_value={
                "ok": True,
                "media_key": "bilibili:BV1oldmeta01",
                "digest_version": 2,
                "skipped": False,
            }
        ),
    )

    async def _ensure() -> None:
        return None

    async def _apply_update() -> None:
        return None

    p._ensure_initialized = _ensure
    p.apply_config_update = _apply_update
    return p


@pytest.mark.asyncio
async def test_v1_3_0_all_9_new_routes_end_to_end(tmp_path: Path) -> None:
    now_holder = {"ts": 1_750_000_000.0}
    store = WatchStore(tmp_path / "v13.sqlite3", clock=lambda: now_holder["ts"])
    await store.initialize()
    ctx = _FakeContextV13()
    plugin = _make_plugin(store, ctx)

    async def _fake_topic_llm(system_prompt: str, user_prompt: str) -> str:
        return json.dumps(
            {
                "summary": "两条咖啡与猫咖视频都偏治愈暖色调，兼顾实用技巧与反差萌。",
                "bullets": [
                    "[视频1] 展示低温手冲萃茶与咖啡水温控制",
                    "[视频2] 分享雨夜猫咖拿铁与橘猫擦嘴名场面",
                ],
            },
            ensure_ascii=False,
        )

    plugin.topic_synthesizer = TopicDigestSynthesizer(
        store,
        ctx,
        TopicDigestConfig.from_plugin_config(plugin.config),
        llm_fn=_fake_topic_llm,
        clock=lambda: now_holder["ts"],
    )

    req_holder: dict[str, Any] = {"req": _FakeReq(username="admin")}
    api = VideoWatchWebAPI(plugin, request_getter=lambda: req_holder["req"])

    try:
        # 1. Exact 44 routes registered (43 upstream + 1 local room-access route)
        assert api.register() == 44

        # Seed aged low-quality video (eligible for refresh & archive)
        now_holder["ts"] = 1_750_000_000.0 - 200 * 86_400
        d_old = VideoDigest(
            platform="bilibili",
            media_id="BV1oldmeta01",
            title_or_desc="早期仅简介拉取的普通杂谈",
            author_name="普通作者",
            summary="早期仅依据标题和简介生成的简单记录。",
            self_score=4.2,
            tname="生活",
            mode_used="metadata_only",
            confidence="low",
            share_url="https://www.bilibili.com/video/BV1oldmeta01",
        )
        await store.mark_watched(d_old.media_key, d_old, source_channel="proactive")

        # Seed two recent high-score videos in same topic ("咖啡日常") + one gate-rejected video
        now_holder["ts"] = 1_750_000_000.0 - 3600
        d_cat = VideoDigest(
            platform="bilibili",
            media_id="BV1coffee001",
            title_or_desc="雨夜猫咖的橘猫偷喝手冲拿铁",
            author_name="猫咖日记",
            summary="雨夜咖啡馆里橘猫悄悄偷舔拿铁奶泡并淡定擦嘴。",
            self_score=8.9,
            taste_reason="橘猫反差萌太治愈",
            tname="咖啡日常",
            tags=("手冲", "拿铁"),
            mode_used="native_video_stream",
            confidence="high",
            share_url="https://www.bilibili.com/video/BV1coffee001",
        )
        await store.mark_watched(d_cat.media_key, d_cat, source_channel="reactive")
        await store.record_watch_taste(
            "bilibili:BV1coffee001",
            platform="bilibili",
            tname="咖啡日常",
            up_mid="101",
            up_name="猫咖日记",
            title=d_cat.title_or_desc,
            self_score=8.9,
            taste_reason="橘猫反差萌太治愈",
        )

        now_holder["ts"] = 1_750_000_000.0
        d_brew = VideoDigest(
            platform="douyin",
            media_id="740000000102",
            title_or_desc="手冲咖啡水温控制与闷蒸实战",
            author_name="手冲师阿木",
            summary="用92度水温慢注闷蒸30秒，风味干净不苦涩。",
            self_score=8.2,
            taste_reason="干货满满节奏舒服",
            tname="咖啡日常",
            tags=("手冲", "咖啡"),
            mode_used="keyframes_audio",
            confidence="high",
            share_url="https://www.douyin.com/video/740000000102",
        )
        await store.mark_watched(d_brew.media_key, d_brew, source_channel="reactive")

        d_rej = VideoDigest(
            platform="bilibili",
            media_id="BV1rej000001",
            title_or_desc="被误判成推广的测评视频",
            author_name="数码测评君",
            summary="其实主要是正常参数实测。",
            is_pure_ad=True,
            cacheable=False,
            mode_used="keyframes_audio",
            confidence="medium",
        )
        saved_rej = await store.mark_watched(
            d_rej.media_key, d_rej, keep_rejected=True, reject_reason="is_pure_ad"
        )
        assert saved_rej is False

        # 2. Operator auth guard blocks all 9 new routes when unauthenticated
        req_holder["req"] = _FakeReq(username="")
        for fn in (
            api.api_history_search,
            api.api_history_pin,
            api.api_history_refresh_candidates,
            api.api_history_refresh,
            api.api_history_rejected,
            api.api_history_restore,
            api.api_history_archive,
            api.api_topics,
            api.api_topics_synthesize,
        ):
            with pytest.raises(PermissionError):
                await fn()

        # 3. POST /history/pin + GET /history?sort=ranked vs recent
        req_holder["req"] = _FakeReq(
            username="admin",
            body={"media_key": "bilibili:BV1coffee001", "pinned": True},
        )
        r_pin = await api.api_history_pin()
        assert r_pin["status"] == "ok"
        assert r_pin["data"]["pinned"] is True

        req_holder["req"] = _FakeReq(username="admin", query={"platform": "all", "sort": "ranked", "limit": "10"})
        r_ranked = await api.api_history()
        assert r_ranked["status"] == "ok"
        assert r_ranked["data"]["sort"] == "ranked"
        assert r_ranked["data"]["items"][0]["media_key"] == "bilibili:BV1coffee001"
        assert r_ranked["data"]["items"][0]["pinned"] is True
        assert r_ranked["data"]["items"][0]["taste_reason"] == "橘猫反差萌太治愈"

        # 4. GET /history/search (CJK FTS5 search)
        req_holder["req"] = _FakeReq(username="admin", query={"q": "手冲", "platform": "all", "top_k": "10"})
        r_search = await api.api_history_search()
        assert r_search["status"] == "ok"
        assert r_search["data"]["total"] >= 2
        found_keys = {item["media_key"] for item in r_search["data"]["items"]}
        assert "bilibili:BV1coffee001" in found_keys
        assert "douyin:740000000102" in found_keys

        # 5. GET /history/refresh-candidates & POST /history/refresh
        req_holder["req"] = _FakeReq(username="admin", query={"min_age_days": "7", "limit": "20", "platform": "all"})
        r_cands = await api.api_history_refresh_candidates()
        assert r_cands["status"] == "ok"
        assert any(c["media_key"] == "bilibili:BV1oldmeta01" for c in r_cands["data"]["items"])

        req_holder["req"] = _FakeReq(
            username="admin",
            body={"media_key": "bilibili:BV1oldmeta01", "reason": "manual", "force": True},
        )
        r_ref = await api.api_history_refresh()
        assert r_ref["status"] == "ok"
        assert r_ref["data"]["digest_version"] == 2
        plugin.reactive.refresh_digest.assert_awaited_once_with(
            "bilibili:BV1oldmeta01", reason="manual", force=True
        )

        # 6. GET /history/rejected & POST /history/restore
        req_holder["req"] = _FakeReq(username="admin", query={"limit": "30"})
        r_rej = await api.api_history_rejected()
        assert r_rej["status"] == "ok"
        assert len(r_rej["data"]["rejected_videos"]) == 1
        assert r_rej["data"]["rejected_videos"][0]["media_key"] == "bilibili:BV1rej000001"
        assert len(r_rej["data"]["gate_audit"]) >= 1
        assert "GROUP BY" in r_rej["data"]["collision_sql"]

        req_holder["req"] = _FakeReq(username="admin", body={"media_key": "bilibili:BV1rej000001"})
        r_rest = await api.api_history_restore()
        assert r_rest["status"] == "ok"
        assert r_rest["data"]["restored"] is True
        assert r_rest["data"]["state"] == "watched"

        # 7. POST /topics/synthesize & GET /topics
        req_holder["req"] = _FakeReq(username="admin", body={"topic": "咖啡日常", "force": True})
        r_syn = await api.api_topics_synthesize()
        assert r_syn["status"] == "ok"
        assert len(r_syn["data"]["synthesized"]) == 1

        req_holder["req"] = _FakeReq(username="admin", query={"limit": "20"})
        r_topics = await api.api_topics()
        assert r_topics["status"] == "ok"
        assert r_topics["data"]["count"] == 1
        assert r_topics["data"]["items"][0]["topic"] == "咖啡日常"
        assert len(r_topics["data"]["items"][0]["bullets"]) == 2

        # 8. POST /history/archive (dry_run=True then dry_run=False archives old unpinned low-importance row only)
        req_holder["req"] = _FakeReq(
            username="admin",
            body={"dry_run": True, "max_age_days": 180, "max_importance": 0.6},
        )
        r_arch_dry = await api.api_history_archive()
        assert r_arch_dry["status"] == "ok"
        assert r_arch_dry["data"]["dry_run"] is True
        assert r_arch_dry["data"]["candidate_count"] == 1
        assert r_arch_dry["data"]["archived_count"] == 0

        req_holder["req"] = _FakeReq(
            username="admin",
            body={"dry_run": False, "max_age_days": 180, "max_importance": 0.6},
        )
        r_arch_run = await api.api_history_archive()
        assert r_arch_run["status"] == "ok"
        assert r_arch_run["data"]["archived_count"] == 1
        assert "bilibili:BV1oldmeta01" in r_arch_run["data"]["media_keys"]

        # 9. GET /status memory summary + POST /test/watch taste_reason + GET /taste taste_reason
        req_holder["req"] = _FakeReq(username="admin")
        r_status = await api.api_status()
        assert r_status["status"] == "ok"
        assert r_status["data"]["plugin_version"] == "1.5.6"
        mem = r_status["data"]["memory"]
        assert mem["topic_count"] == 1
        assert mem["archived_count"] == 1
        assert mem["pinned_count"] == 1
        assert mem["rejected_count"] == 0

        req_holder["req"] = _FakeReq(username="admin", body={"url": "https://www.bilibili.com/video/BV1taste12345"})
        r_watch = await api.api_test_watch()
        assert r_watch["status"] == "ok"
        assert r_watch["data"]["taste_reason"] == "步骤清晰又治愈，画面质感很好"
        assert r_watch["data"]["digest_version"] == 2

        req_holder["req"] = _FakeReq(username="admin", query={"days": "7"})
        r_taste = await api.api_taste()
        assert r_taste["status"] == "ok"
        assert r_taste["data"]["recent_items"][0]["taste_reason"] == "橘猫反差萌太治愈"
        assert "橘猫反差萌太治愈" in r_taste["data"]["recent_reasons"]

        assert api.unregister() == 44
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_v1_3_0_config_validation_14_new_keys_and_watchlist_ttl_zero(tmp_path: Path) -> None:
    now_holder = {"ts": 1_750_000_000.0}
    store = WatchStore(tmp_path / "cfg13.sqlite3", clock=lambda: now_holder["ts"])
    await store.initialize()
    ctx = _FakeContextV13()
    plugin = _make_plugin(store, ctx)
    req_holder: dict[str, Any] = {"req": _FakeReq(username="admin")}
    api = VideoWatchWebAPI(plugin, request_getter=lambda: req_holder["req"])

    try:
        # 1. Valid save of ALL 14 new keys
        valid_patch = {
            "memory": {
                "keep_rejected_digests": True,
                "enable_embedding_search": True,
                "enable_digest_refresh": True,
                "digest_refresh_ttl_hours": 72,
                "refresh_candidate_min_age_days": 3,
                "enable_topic_digest": True,
                "topic_digest_every_n": 15,
                "enable_video_archive": True,
                "archive_after_days": 90,
                "archive_max_importance": 0.55,
            },
            "role_gate": {
                "promote_score_soft_mode": True,
            },
            "proactive": {
                "watchlist_ttl_hours": 0,
                "watchlist_nudge_lead_hours": 12,
                "watchlist_soft_demote_expired": True,
            },
        }
        req_holder["req"] = _FakeReq(username="admin", body=valid_patch)
        r_ok = await api.api_save_config()
        assert r_ok["status"] == "ok"
        saved = r_ok["data"]["config"]
        assert saved["memory"]["keep_rejected_digests"] is True
        assert saved["memory"]["archive_after_days"] == 90
        assert saved["memory"]["archive_max_importance"] == 0.55
        assert saved["role_gate"]["promote_score_soft_mode"] is True
        assert saved["proactive"]["watchlist_ttl_hours"] == 0
        assert saved["proactive"]["watchlist_nudge_lead_hours"] == 12
        assert saved["proactive"]["watchlist_soft_demote_expired"] is True

        # 1b. watchlist_ttl_hours == -1 gracefully normalizes to 0 (0 = 永不过期)
        req_holder["req"] = _FakeReq(username="admin", body={"proactive": {"watchlist_ttl_hours": -1}})
        r_norm = await api.api_save_config()
        assert r_norm["status"] == "ok"
        assert r_norm["data"]["config"]["proactive"]["watchlist_ttl_hours"] == 0
        assert plugin.config["proactive"]["watchlist_ttl_hours"] == 0

        # 2. Invalid values on new keys raise ValueError atomically without mutating plugin.config
        invalid_patches = [
            {"proactive": {"watchlist_ttl_hours": -2}},
            {"proactive": {"watchlist_nudge_lead_hours": -2}},
            {"proactive": {"watchlist_soft_demote_expired": "yes"}},
            {"role_gate": {"promote_score_soft_mode": 1}},
            {"memory": {"keep_rejected_digests": "true"}},
            {"memory": {"digest_refresh_ttl_hours": 0}},
            {"memory": {"refresh_candidate_min_age_days": -1}},
            {"memory": {"topic_digest_every_n": 0}},
            {"memory": {"archive_after_days": 0}},
            {"memory": {"archive_max_importance": -0.1}},
            {"memory": {"archive_max_importance": 2.5}},
        ]
        for bad in invalid_patches:
            req_holder["req"] = _FakeReq(username="admin", body=bad)
            with pytest.raises(ValueError):
                await api.api_save_config()

        # Verify zero mutation occurred after rejected writes
        assert plugin.config["proactive"]["watchlist_ttl_hours"] == 0
        assert plugin.config["memory"]["archive_after_days"] == 90

        # 3. POST /watchlist/add respects watchlist_ttl_hours == 0 (never expires!)
        req_holder["req"] = _FakeReq(
            username="admin",
            body={"target": "https://www.bilibili.com/video/BV1forever01", "note": "永久保留"},
        )
        r_add = await api.api_watchlist_add()
        assert r_add["status"] == "ok"
        assert float(r_add["data"]["item"]["expires_at"]) == 0.0

        # Even 30 days later, item stays pending!
        now_holder["ts"] += 30 * 86_400
        req_holder["req"] = _FakeReq(username="admin", query={"state": "pending", "limit": "20"})
        r_wl = await api.api_watchlist()
        assert r_wl["status"] == "ok"
        assert r_wl["data"]["pending_count"] == 1
        assert r_wl["data"]["items"][0]["state"] == "pending"
    finally:
        await store.close()


def test_v1_3_0_dashboard_brand_themes_routes_and_static_parity() -> None:
    """Verify 「我会陪你刷视频」 brand, logo.png, 6 themes + visible topbar switcher, 34 routes, and all 14 new data-cfg keys."""
    html = (DASHBOARD_DIR / "index.html").read_text(encoding="utf-8")
    css = (DASHBOARD_DIR / "styles.css").read_text(encoding="utf-8")
    js = (DASHBOARD_DIR / "app.js").read_text(encoding="utf-8")
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))

    # 1. Brand rename 「我会陪你刷视频」 + v1.5.6 + local logo.png
    assert "<title>我会陪你刷视频" in html
    assert '<h1 class="brand-title">我会陪你刷视频</h1>' in html
    assert 'src="./logo.png"' in html
    assert ">v1.5.6<" in html
    logo_bytes = (DASHBOARD_DIR / "logo.png").read_bytes()
    assert logo_bytes.startswith(b"\x89PNG\r\n\x1a\n"), "views/dashboard/logo.png must be a valid PNG"

    # 2. Always-visible topbar theme switcher + all 6 private_companion themes + auto
    assert 'id="theme-switcher"' in html
    assert 'id="btn-theme-menu"' in html
    assert 'id="theme-popover"' in html
    for theme_id in ("courtyard", "dawn", "dusk", "night", "walnut", "contrast"):
        assert f'data-theme-choice="{theme_id}"' in html
        assert f'[data-theme="{theme_id}"]' in css
        assert f"{theme_id}:" in js
    assert 'data-theme-choice="auto"' in html
    assert "video-watch-theme" in js

    # 3. All 10 new routes wired cleanly without leading slash or prefix
    new_routes = (
        "history/search",
        "history/pin",
        "history/refresh-candidates",
        "history/refresh",
        "history/rejected",
        "history/restore",
        "history/archive",
        "topics",
        "topics/synthesize",
        "ui/theme",
    )
    for route in new_routes:
        assert f'"{route}"' in js, f"Missing route in app.js: {route}"
    assert "persistThemeToServer" in js

    # 4. All 14 new v1.3.0 config keys wired in index.html and valid in _conf_schema.json
    new_cfg_keys = (
        "memory.keep_rejected_digests",
        "memory.enable_embedding_search",
        "memory.enable_digest_refresh",
        "memory.digest_refresh_ttl_hours",
        "memory.refresh_candidate_min_age_days",
        "memory.enable_topic_digest",
        "memory.topic_digest_every_n",
        "memory.enable_video_archive",
        "memory.archive_after_days",
        "memory.archive_max_importance",
        "role_gate.promote_score_soft_mode",
        "proactive.watchlist_ttl_hours",
        "proactive.watchlist_nudge_lead_hours",
        "proactive.watchlist_soft_demote_expired",
    )
    for key_path in new_cfg_keys:
        assert f'data-cfg="{key_path}"' in html, f"Missing data-cfg in index.html: {key_path}"
        sec, leaf = key_path.split(".", 1)
        assert leaf in schema[sec]["items"], f"Key missing from _conf_schema.json: {key_path}"

    # 5. Zero forbidden jargon in visible HTML text
    visible_html = re.sub(r"<[^>]+>", " ", html)
    for forbidden in ("SESSDATA", "bili_jct", "DedeUserID", "Cookie", "provider_id", "UMO", "aweme_id"):
        assert forbidden not in visible_html, f"Forbidden jargon leaked into visible HTML: {forbidden}"


@pytest.mark.asyncio
async def test_v1_3_0_ui_theme_persistence_survives_opaque_iframe_reopen(tmp_path: Path) -> None:
    """Theme preference persists via SQLite backend across restarts & opaque-origin iframe reloads."""
    db_path = tmp_path / "theme_persist.sqlite3"
    store1 = WatchStore(db_path)
    await store1.initialize()
    ctx1 = _FakeContextV13()
    plugin1 = _make_plugin(store1, ctx1)
    req_holder: dict[str, Any] = {"req": _FakeReq(username="admin")}
    api1 = VideoWatchWebAPI(plugin1, request_getter=lambda: req_holder["req"])

    try:
        # Initially unset -> empty string so client falls back to auto/host
        st0 = await api1.api_status()
        assert st0["status"] == "ok"
        assert st0["data"]["ui"]["theme"] == ""

        # Reject invalid theme names without corrupting state
        req_holder["req"] = _FakeReq(username="admin", body={"theme": "invalid_neon"})
        bad = await api1.api_set_ui_theme()
        assert bad["status"] == "error"
        assert bad["data"]["code"] == "invalid_argument"

        # Save a dark theme ("walnut") -> returns ok & appears immediately in GET /status
        req_holder["req"] = _FakeReq(username="admin", body={"theme": "walnut"})
        saved = await api1.api_set_ui_theme()
        assert saved["status"] == "ok"
        assert saved["data"]["theme"] == "walnut"

        req_holder["req"] = _FakeReq(username="admin")
        st1 = await api1.api_status()
        assert st1["data"]["ui"]["theme"] == "walnut"
    finally:
        await store1.close()

    # Re-open fresh WatchStore + fresh VideoWatchWebAPI (simulating iframe reopen & plugin reload)
    store2 = WatchStore(db_path)
    await store2.initialize()
    ctx2 = _FakeContextV13()
    plugin2 = _make_plugin(store2, ctx2)
    req_holder2: dict[str, Any] = {"req": _FakeReq(username="admin")}
    api2 = VideoWatchWebAPI(plugin2, request_getter=lambda: req_holder2["req"])
    try:
        st2 = await api2.api_status()
        assert st2["status"] == "ok"
        assert st2["data"]["ui"]["theme"] == "walnut"

        # Switching back to "auto" persists cleanly too
        req_holder2["req"] = _FakeReq(username="admin", body={"theme": "auto"})
        saved2 = await api2.api_set_ui_theme()
        assert saved2["status"] == "ok"
        assert saved2["data"]["theme"] == "auto"
        req_holder2["req"] = _FakeReq(username="admin")
        st3 = await api2.api_status()
        assert st3["data"]["ui"]["theme"] == "auto"
    finally:
        await store2.close()


# ============================================================================
# v1.3.1 Web API & Dashboard Tests (35 routes preserved, 6 new schema keys)
# ============================================================================


@pytest.mark.asyncio
async def test_v1_3_1_config_validation_bindings_and_5_llm_slots(tmp_path: Path) -> None:
    """Validate POST /config for whitelist_bindings (dict/str/space URL/dedup/reject) and 5 LLM slots + hot-sync."""
    store = WatchStore(tmp_path / "cfg131.sqlite3")
    await store.initialize()
    ctx = _FakeContextV13()
    plugin = _make_plugin(store, ctx)
    synced: dict[str, Any] = {}

    class _FakeInteractor:
        def update_config(self, cfg: dict[str, Any]) -> None:
            synced["comment_interact"] = dict(cfg.get("comment_interact", {}))

    class _FakeTopicSynth:
        def update_config(self, cfg: dict[str, Any]) -> None:
            synced["memory"] = dict(cfg.get("memory", {}))

    plugin.comment_interactor = _FakeInteractor()
    plugin.topic_synthesizer = _FakeTopicSynth()
    plugin.proactive = types.SimpleNamespace(proactive_config=None)

    req_holder: dict[str, Any] = {"req": _FakeReq(username="admin")}
    api = VideoWatchWebAPI(plugin, request_getter=lambda: req_holder["req"])

    try:
        assert api.register() == 44

        # 1. Save whitelist_bindings as list[dict] with space.bilibili.com URL + dedup + 5 LLM slots
        patch_dict = {
            "understanding": {"taste_provider_id": "__chat__"},
            "proactive": {
                "pick_provider_id": "light-picker-1",
                "share_copy_provider_id": "",
            },
            "memory": {"topic_digest_provider_id": "summary-llm-1"},
            "comment_interact": {
                "reply_provider_id": "chat-main-1",
                "owner_mid": "https://space.bilibili.com/778899",
                "whitelist_mids": ["https://space.bilibili.com/112233", "UID:445566"],
                "whitelist_bindings": [
                    {
                        "bili_mid": "https://space.bilibili.com/123456",
                        "companion_umo": "aiocqhttp:FriendMessage:10001",
                        "user_label": "旧称呼",
                    },
                    {
                        "bili_mid": "123456",
                        "companion_umo": "aiocqhttp:FriendMessage:10001",
                        "user_label": "小陈",
                        "bili_name": "阿橘",
                        "note": "猫咖好友",
                    },
                    "https://space.bilibili.com/654321=aiocqhttp:FriendMessage:20002|阿明",
                ],
            },
        }
        req_holder["req"] = _FakeReq(username="admin", body=patch_dict)
        r_ok = await api.api_save_config()
        assert r_ok["status"] == "ok"
        saved = r_ok["data"]["config"]

        assert saved["understanding"]["taste_provider_id"] == "__chat__"
        assert saved["proactive"]["pick_provider_id"] == "light-picker-1"
        assert saved["proactive"]["share_copy_provider_id"] == ""
        assert saved["memory"]["topic_digest_provider_id"] == "summary-llm-1"
        assert saved["comment_interact"]["reply_provider_id"] == "chat-main-1"
        assert saved["comment_interact"]["owner_mid"] == "778899"
        assert saved["comment_interact"]["whitelist_mids"] == ["112233", "445566"]
        assert saved["comment_interact"]["whitelist_bindings"] == [
            "123456=aiocqhttp:FriendMessage:10001|小陈|阿橘|猫咖好友",
            "654321=aiocqhttp:FriendMessage:20002|阿明",
        ]

        # Hot-sync hooks fired
        assert synced["comment_interact"]["reply_provider_id"] == "chat-main-1"
        assert synced["memory"]["topic_digest_provider_id"] == "summary-llm-1"
        assert plugin.proactive.proactive_config is not None

        # 2. Invalid bindings / MIDs / provider slot types raise ValueError atomically
        invalid_patches = [
            {"comment_interact": {"whitelist_bindings": ["not_a_mid=aiocqhttp:FriendMessage:1"]}},
            {"comment_interact": {"whitelist_bindings": [{"bili_mid": "abc", "companion_umo": "aiocqhttp:FriendMessage:1"}]}},
            {"comment_interact": {"whitelist_bindings": [{"bili_mid": "123456", "companion_umo": "", "companion_user_id": ""}]}},
            {"comment_interact": {"whitelist_bindings": "123456=qq:1"}},
            {"comment_interact": {"reply_provider_id": 123}},
            {"understanding": {"taste_provider_id": ["bad"]}},
            {"proactive": {"pick_provider_id": True}},
            {"proactive": {"share_copy_provider_id": 99}},
            {"memory": {"topic_digest_provider_id": {}}},
        ]
        for bad in invalid_patches:
            req_holder["req"] = _FakeReq(username="admin", body=bad)
            with pytest.raises(ValueError):
                await api.api_save_config()

        # Verify zero mutation after rejected writes
        assert plugin.config["comment_interact"]["whitelist_bindings"] == [
            "123456=aiocqhttp:FriendMessage:10001|小陈|阿橘|猫咖好友",
            "654321=aiocqhttp:FriendMessage:20002|阿明",
        ]
        assert plugin.config["understanding"]["taste_provider_id"] == "__chat__"
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_v1_3_1_providers_friends_comment_interact_and_taste_enrichment(tmp_path: Path) -> None:
    """Verify v1.3.1 enriched responses for GET /providers, /friends, /comment-interact/status, POST /comment-interact/run, GET /taste."""
    store = WatchStore(tmp_path / "enrich131.sqlite3")
    await store.initialize()

    class _FakeProv:
        def __init__(self, pid: str, model: str, ptype: str = "openai") -> None:
            self._meta = types.SimpleNamespace(id=pid, model=model, type=ptype)
            self.modalities = ["text", "image"]

        def meta(self) -> Any:
            return self._meta

    chat_main = _FakeProv("chat-main-1", "gpt-4o-mini", "openai")
    vision_prov = _FakeProv("vision-1", "gemini-2.5-flash", "google")

    class _RichContext(_FakeContextV13):
        def get_all_providers(self) -> list[Any]:
            return [chat_main, vision_prov]

        def get_using_provider(self, umo: str | None = None) -> Any:
            if umo and "10001" in umo:
                return chat_main
            return vision_prov

    ctx = _RichContext()
    plugin = _make_plugin(store, ctx)
    plugin.config["comment_interact"] = {
        "enabled": True,
        "reply_scope": "whitelist",
        "reply_provider_id": "",
        "whitelist_bindings": ["123456=aiocqhttp:FriendMessage:10001|小陈|阿橘|熟人"],
        "daily_reply_limit": 10,
    }
    plugin.bridge = types.SimpleNamespace(
        detect=lambda: True,
        companion_version=lambda: "7.5.9",
        path_1a_ready=lambda: True,
        list_companion_targets_rich=lambda: [
            {
                "id": "10001",
                "umo": "aiocqhttp:FriendMessage:10001",
                "label": "小陈 · QQ私聊",
                "display_name": "小陈",
                "call_name": "小陈",
                "role_name": "雪乃",
                "platform": "aiocqhttp",
            }
        ],
        list_companion_targets=lambda: [{"id": "10001", "label": "小陈 · QQ私聊", "platform": "aiocqhttp"}],
        build_persona_taste_profile_async=AsyncMock(
            return_value={
                "persona_name": "雪乃",
                "profile_text": "喜欢治愈系猫咪、咖啡与安静的纪录片，对广告引流不感冒。",
                "source": "companion",
            }
        ),
    )

    async def _fake_run_once(*, respect_role_gate: bool = True, dry_run: bool = False) -> dict[str, Any]:
        return {
            "status": "ok",
            "dry_run": dry_run,
            "fetched_count": 1,
            "actionable_count": 1,
            "replied_count": 1,
            "skipped_count": 0,
            "failed_count": 0,
            "items": [
                {
                    "rpid": 9001,
                    "bvid": "BV1cat001",
                    "sender_name": "阿橘",
                    "reply_text": "小陈你也刷到这只橘猫啦！",
                    "decision": "dry_run_reply",
                    "matched_companion_user": "小陈",
                    "provider_used": "chat-main-1",
                    "provider_source": "session_chat",
                    "persona_name": "雪乃",
                }
            ],
        }

    plugin.comment_interactor = types.SimpleNamespace(
        status=lambda: {"enabled": True, "running": True, "reply_scope": "whitelist", "daily_reply_limit": 10},
        run_once=_fake_run_once,
    )

    # Seed taste with persona_affinity + comment interaction with companion attribution
    await store.record_watch_taste(
        "bilibili:BV1cat001",
        platform="bilibili",
        tname="动物圈",
        up_mid="101",
        up_name="猫咖日记",
        title="雨夜猫咖橘猫",
        self_score=9.1,
        taste_reason="太治愈了",
        persona_affinity="love",
    )
    await store.record_watch_taste(
        "bilibili:BV1ad002",
        platform="bilibili",
        tname="娱乐",
        up_mid="202",
        up_name="搬运号",
        title="硬广合集",
        self_score=3.2,
        taste_reason="太水了",
        persona_affinity="dislike",
    )
    await store.record_comment_interaction(
        "9001",
        feed_kind="at",
        oid=1001,
        bvid="BV1cat001",
        sender_mid="123456",
        sender_name="阿橘",
        incoming_text="@小号 快看橘猫",
        reply_text="哈哈太可爱了！",
        decision="replied",
        reason="熟人互动",
        companion_umo="aiocqhttp:FriendMessage:10001",
        bound_user_label="小陈",
        provider_used="chat-main-1",
    )

    req_holder: dict[str, Any] = {"req": _FakeReq(username="admin")}
    api = VideoWatchWebAPI(plugin, request_getter=lambda: req_holder["req"])

    try:
        # 1. GET /providers
        r_prov = await api.api_providers()
        assert r_prov["status"] == "ok"
        assert r_prov["data"]["active_chat_provider_id"] == "vision-1"
        assert r_prov["data"]["active_chat_provider_name"] == "gemini-2.5-flash"

        # 2. GET /friends
        req_holder["req"] = _FakeReq(username="admin", query={"platform": "all"})
        r_fr = await api.api_friends()
        assert r_fr["status"] == "ok"
        ct = r_fr["data"]["companion_targets"]
        assert len(ct) == 1
        assert ct[0]["umo"] == "aiocqhttp:FriendMessage:10001"
        assert ct[0]["call_name"] == "小陈"
        assert ct[0]["role_name"] == "雪乃"

        # 3. GET /comment-interact/status
        req_holder["req"] = _FakeReq(username="admin", query={"limit": "20"})
        r_ci = await api.api_comment_interact_status()
        assert r_ci["status"] == "ok"
        ci_data = r_ci["data"]
        assert len(ci_data["bindings"]) == 1
        b0 = ci_data["bindings"][0]
        assert b0["bili_mid"] == "123456"
        assert b0["resolved_label"] == "小陈"
        assert b0["resolved_role"] == "雪乃"
        assert b0["resolved_provider_id"] == "chat-main-1"
        assert b0["resolved_provider_name"] == "gpt-4o-mini"
        assert ci_data["resolved_default_provider"]["provider_id"] == "vision-1"
        assert ci_data["companion_targets"][0]["call_name"] == "小陈"
        assert ci_data["interactions"][0]["companion_umo"] == "aiocqhttp:FriendMessage:10001"
        assert ci_data["interactions"][0]["bound_user_label"] == "小陈"
        assert ci_data["interactions"][0]["provider_used"] == "chat-main-1"

        # 4. POST /comment-interact/run
        req_holder["req"] = _FakeReq(username="admin", body={"dry_run": True})
        r_run = await api.api_comment_interact_run()
        assert r_run["status"] == "ok"
        item0 = r_run["data"]["items"][0]
        assert item0["matched_companion_user"] == "小陈"
        assert item0["provider_used"] == "chat-main-1"
        assert item0["provider_source"] == "session_chat"
        assert item0["persona_name"] == "雪乃"

        # 5. GET /taste
        req_holder["req"] = _FakeReq(username="admin", query={"days": "7"})
        r_taste = await api.api_taste()
        assert r_taste["status"] == "ok"
        t_data = r_taste["data"]
        assert t_data["affinity_counts"]["love"] == 1
        assert t_data["affinity_counts"]["dislike"] == 1
        assert t_data["persona_aligned_count"] == 2
        assert t_data["active_persona_taste"]["persona_name"] == "雪乃"
        assert "治愈系猫咪" in t_data["active_persona_taste"]["profile_text"]
        affs = {it["persona_affinity"] for it in t_data["recent_items"]}
        assert {"love", "dislike"}.issubset(affs)
    finally:
        await store.close()


def test_v1_3_1_dashboard_static_parity_and_smart_llm_slots() -> None:
    """Verify v1.3.1 Dashboard UI exposes all 5 new provider slots, Bilibili bindings panel, Taste persona badges, and zero jargon."""
    html = (DASHBOARD_DIR / "index.html").read_text(encoding="utf-8")
    css = (DASHBOARD_DIR / "styles.css").read_text(encoding="utf-8")
    js = (DASHBOARD_DIR / "app.js").read_text(encoding="utf-8")
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))

    # 1. Version v1.5.6 + brand intact
    assert ">v1.5.6<" in html
    assert '<h1 class="brand-title">我会陪你刷视频</h1>' in html

    # 2. All 5 new v1.3.1 LLM slot data-cfg keys exist in index.html & _conf_schema.json
    new_slot_keys = (
        "understanding.taste_provider_id",
        "proactive.pick_provider_id",
        "proactive.share_copy_provider_id",
        "memory.topic_digest_provider_id",
        "comment_interact.reply_provider_id",
    )
    for key_path in new_slot_keys:
        assert f'data-cfg="{key_path}"' in html, f"Missing v1.3.1 slot data-cfg in index.html: {key_path}"
        sec, leaf = key_path.split(".", 1)
        assert leaf in schema[sec]["items"], f"Key missing from _conf_schema.json: {key_path}"
    assert "whitelist_bindings" in schema["comment_interact"]["items"]

    # 3. Interactive Bilibili bindings, Taste persona callout & Smart LLM Slots section
    for required_id in (
        "taste-persona-callout",
        "taste-affinity-row",
        "ci-reply-provider",
        "ci-reply-provider-hint",
        "ci-bindings-section",
        "ci-bind-mid",
        "ci-bind-target",
        "ci-bind-label",
        "btn-ci-bind-add",
        "ci-bindings-list",
        "settings-sec-llm-slots",
        "llm-slots-active-pill",
        "cfg-taste-provider",
        "cfg-pick-provider",
        "cfg-share-copy-provider",
        "cfg-topic-provider",
    ):
        assert f'id="{required_id}"' in html, f"Missing v1.3.1 DOM id: {required_id}"

    for token in ("populateSmartLlmSlotSelects", "renderCommentInteractBindings", "handleAddBinding", "handleRemoveBinding", "renderPersonaAffinityBadge"):
        assert token in js, f"Missing v1.3.1 JS helper: {token}"

    for css_cls in (".persona-taste-callout", ".affinity-pill.is-love", ".ci-bindings-box", ".ci-binding-row", ".llm-slot-card"):
        assert css_cls in css, f"Missing v1.3.1 CSS class: {css_cls}"

    # 4. Zero forbidden technical jargon in visible HTML
    visible_html = re.sub(r"<[^>]+>", " ", html)
    for forbidden in ("SESSDATA", "bili_jct", "DedeUserID", "Cookie", "provider_id", "UMO", "aweme_id"):
        assert not re.search(forbidden, visible_html, re.IGNORECASE), f"Forbidden jargon in HTML: {forbidden}"


def test_v1_3_1_guided_wizard_editorial_polish_contracts() -> None:
    """Verify the polished 4-step Guided Setup Wizard matches private_companion editorial craft with 0 new routes."""
    html = (DASHBOARD_DIR / "index.html").read_text(encoding="utf-8")
    css = (DASHBOARD_DIR / "styles.css").read_text(encoding="utf-8")
    js = (DASHBOARD_DIR / "app.js").read_text(encoding="utf-8")

    # 1. All new editorial wizard sections, inline Bilibili bind controls, 6-theme swatch strip & eco grid IDs exist
    for wiz_id in (
        "wiz-readiness-chip",
        "wiz-inline-notice",
        "wiz-companion-identity-card",
        "wiz-slot-disclosure",
        "wiz-slot-taste",
        "wiz-slot-pick",
        "btn-wiz-step1-skip",
        "wiz-persona-taste-strip",
        "wiz-rg-disclosure",
        "wiz-step3-live-summary",
        "wiz-ci-quick-card",
        "wiz-ci-scope",
        "wiz-ci-bind-mid",
        "wiz-ci-bind-target",
        "btn-wiz-ci-bind-add",
        "wiz-ci-bindings-pills",
        "wiz-channels-disclosure",
        "wiz-douyin-disclosure",
        "wiz-theme-strip",
        "wiz-eco-grid",
        "wiz-finish-banner",
        "btn-wiz-goto-sandbox",
    ):
        assert f'id="{wiz_id}"' in html, f"Missing polished wizard DOM id: {wiz_id}"

    # 2. Exact 6 private_companion theme swatches + auto in Step 4
    for theme_id in ("courtyard", "dawn", "dusk", "contrast", "night", "walnut", "auto"):
        assert f'data-wiz-theme="{theme_id}"' in html, f"Missing Step 4 theme swatch: {theme_id}"

    # 3. Zero inline style="" inside #wizard-step-4 and zero inline on*= handlers anywhere
    m_s4 = re.search(r'<div id="wizard-step-4"[\s\S]*?</section>', html)
    assert m_s4 is not None
    assert "style=" not in m_s4.group(0), "Step 4 must not contain inline style attributes"
    assert not re.search(r"\son[a-z]+\s*=", html, re.IGNORECASE)

    # 4. Editorial wizard CSS classes & JS helpers present
    for css_sel in (".wiz-notice", ".wiz-identity-card", ".wiz-disclosure", ".wiz-live-summary", ".wiz-ci-card", ".wiz-theme-strip", ".wiz-eco-grid", ".wiz-finish-banner"):
        assert css_sel in css, f"Missing wizard CSS selector: {css_sel}"
    for js_fn in ("showWizardNotice", "renderWizardIdentityCard", "populateWizardSlotSelects", "renderWizardPersonaStrip", "renderWizardStep3LiveSummary", "renderWizardCommentInteractQuick", "handleWizardAddBinding", "renderWizardStep4"):
        assert js_fn in js, f"Missing wizard JS function: {js_fn}"


@pytest.mark.asyncio
async def test_v1_3_3_embedding_provider_discovery_config_and_search_forwarding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify v1.3.3 embedding provider discovery, status summary, config validation, search forwarding, and non-streaming status."""
    store = WatchStore(tmp_path / "watch_v133.db")
    await store.initialize()
    try:
        ctx = _FakeContextV13()

        class _FakeEmbProvider:
            def __init__(self, pid: str, model: str, ptype: str, dim: int) -> None:
                self._meta = types.SimpleNamespace(id=pid, model=model, type=ptype)
                self._dim = dim

            def meta(self) -> Any:
                return self._meta

            def get_model(self) -> str:
                return self._meta.model

            def get_dim(self) -> int:
                return self._dim

        emb_default = _FakeEmbProvider("openai-emb-small", "text-embedding-3-small", "openai_embedding", 1536)
        emb_local = _FakeEmbProvider("bge-m3-local", "bge-m3", "openai_embedding", 1024)
        ctx.get_all_embedding_providers = lambda: [emb_default, emb_local]
        ctx.get_using_embedding_provider = lambda: emb_default

        plugin = _make_plugin(store, ctx)
        # Simulate legacy keys present in an old user JSON file
        plugin.config["understanding"]["stream_native_video"] = True
        plugin.config["understanding"]["stream_chunk_idle_timeout_s"] = 15

        req_holder: dict[str, Any] = {"req": _FakeReq(username="admin")}
        web_api = VideoWatchWebAPI(plugin, request_getter=lambda: req_holder["req"])
        assert web_api.register() == 44
        assert len(ctx.registered_web_apis) == 44

        # 1. GET /providers exposes embedding_providers + active/effective IDs
        prov_resp = await web_api.api_providers()
        assert prov_resp["status"] == "ok"
        pdata = prov_resp["data"]
        assert len(pdata["embedding_providers"]) == 2
        assert pdata["active_embedding_provider_id"] == "openai-emb-small"
        assert pdata["effective_embedding_provider_id"] == "openai-emb-small"
        assert pdata["embedding_providers"][0]["is_active"] is True
        assert pdata["embedding_providers"][0]["dim"] == 1536
        assert pdata["embedding_providers"][1]["id"] == "bge-m3-local"

        # 2. GET /status exposes memory embedding flags and omits removed streaming fields
        st_resp = await web_api.api_status()
        assert st_resp["status"] == "ok"
        sdata = st_resp["data"]
        assert sdata["plugin_version"] == "1.5.6"
        assert sdata["memory"]["embedding_available"] is True
        assert sdata["memory"]["embedding_provider_id"] == ""
        assert sdata["memory"]["effective_embedding_provider_id"] == "openai-emb-small"
        assert sdata["memory"]["embedding_provider_label"] == "text-embedding-3-small"
        assert "stream_native_video" not in sdata["model"]
        assert "stream_chunk_idle_timeout_s" not in sdata["model"]

        # 3. POST /config validates memory.embedding_provider_id & understanding.fallback_provider_ids
        for bad_val in (123, True, ["bad"]):
            req_holder["req"] = _FakeReq(username="admin", body={"memory": {"embedding_provider_id": bad_val}})
            with pytest.raises(ValueError):
                await web_api.api_save_config()

        for bad_fb in ("not-a-list", [123], [True], [{"id": "x"}]):
            req_holder["req"] = _FakeReq(username="admin", body={"understanding": {"fallback_provider_ids": bad_fb}})
            with pytest.raises(ValueError):
                await web_api.api_save_config()

        req_holder["req"] = _FakeReq(
            username="admin",
            body={
                "memory": {
                    "enable_embedding_search": True,
                    "embedding_provider_id": "  bge-m3-local  ",
                },
                "comment_interact": {
                    "reply_provider_id": "  chat-reply-pro  ",
                },
                # Legacy keys in an old client payload are silently skipped
                "understanding": {
                    "vision_provider_id": "  gemini-2.5-pro  ",
                    "fallback_provider_ids": [" gpt-4o ", "qwen2.5-vl", "gpt-4o", "  ", "claude-sonnet-4"],
                    "understanding_timeout_s": 75,
                    "stream_native_video": True,
                    "stream_chunk_idle_timeout_s": 20,
                },
            },
        )
        ok_resp = await web_api.api_save_config()
        assert ok_resp["status"] == "ok"
        assert ok_resp["data"]["config"]["memory"]["embedding_provider_id"] == "bge-m3-local"
        assert ok_resp["data"]["config"]["understanding"]["vision_provider_id"] == "gemini-2.5-pro"
        assert ok_resp["data"]["config"]["understanding"]["fallback_provider_ids"] == [
            "gpt-4o",
            "qwen2.5-vl",
            "claude-sonnet-4",
        ]
        assert ok_resp["data"]["config"]["comment_interact"]["reply_provider_id"] == "chat-reply-pro"
        assert ok_resp["data"]["config"]["understanding"]["understanding_timeout_s"] == 75
        assert "stream_native_video" not in ok_resp["data"]["config"]["understanding"]

        req_holder["req"] = _FakeReq(username="admin")
        st2 = await web_api.api_status()
        assert st2["data"]["memory"]["embedding_provider_id"] == "bge-m3-local"
        assert st2["data"]["memory"]["effective_embedding_provider_id"] == "bge-m3-local"
        assert st2["data"]["memory"]["embedding_provider_label"] == "bge-m3"

        # 4. GET /history/search forwards memory.embedding_provider_id to embed_text_fail_open
        captured: dict[str, Any] = {}

        async def _fake_embed(context: Any, text: str, *, provider_id: str = "") -> list[float]:
            captured["text"] = text
            captured["provider_id"] = provider_id
            return [0.1, 0.2, 0.3]

        import video_watch.media.embedding as mem_embed_mod

        monkeypatch.setattr(mem_embed_mod, "embed_text_fail_open", _fake_embed)
        req_holder["req"] = _FakeReq(username="admin", query={"q": "手冲咖啡"})
        search_resp = await web_api.api_history_search()
        assert search_resp["status"] == "ok"
        assert captured == {"text": "手冲咖啡", "provider_id": "bge-m3-local"}

        # 5. Fallback discovery via ctx.provider_manager.embedding_provider_insts
        ctx_pm = _FakeContextV13()
        ctx_pm.provider_manager = types.SimpleNamespace(embedding_provider_insts=[emb_local])
        plugin_pm = _make_plugin(store, ctx_pm)
        req_holder["req"] = _FakeReq(username="admin")
        web_api_pm = VideoWatchWebAPI(plugin_pm, request_getter=lambda: req_holder["req"])
        prov_pm = await web_api_pm.api_providers()
        assert prov_pm["status"] == "ok"
        assert len(prov_pm["data"]["embedding_providers"]) == 1
        assert prov_pm["data"]["embedding_providers"][0]["id"] == "bge-m3-local"
    finally:
        await store.close()


def test_v1_3_3_settings_6_scoped_pages_compact_picker_and_non_streaming_contracts() -> None:
    """Verify v1.3.3 6-page scoped Settings, embedding selector, compact Step 1 vision picker, and zero LLM streaming."""
    from collections import Counter

    html_path = DASHBOARD_DIR / "index.html"
    css_path = DASHBOARD_DIR / "styles.css"
    js_path = DASHBOARD_DIR / "app.js"
    api_path = PLUGIN_ROOT / "video_watch" / "web" / "api.py"

    for p in (html_path, css_path, js_path, api_path):
        assert not p.read_bytes().startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM forbidden: {p.name}"

    html = html_path.read_text(encoding="utf-8")
    css = css_path.read_text(encoding="utf-8")
    js = js_path.read_text(encoding="utf-8")
    api_src = api_path.read_text(encoding="utf-8")
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))

    # 1. Exact 7 scoped Settings sub-pages (4 groups: Models / General / Bilibili / Douyin) inside <form id="settings-form">
    form_match = re.search(r'<form id="settings-form"[\s\S]*?</form>', html)
    assert form_match is not None
    form_html = form_match.group(0)
    expected_pages = (
        "models",
        "general-basic",
        "general-advanced",
        "bili-basic",
        "bili-advanced",
        "douyin-basic",
        "douyin-advanced",
    )
    assert 'id="settings-subnav"' in html
    for page_id in expected_pages:
        assert f'data-settings-page="{page_id}"' in html, f"Missing settings sub-tab: {page_id}"
        assert f'id="settings-page-{page_id}"' in form_html, f"Missing settings pane: {page_id}"
        assert f'data-settings-pane="{page_id}"' in form_html

    # 2. Embedding selector + 6 newly exposed Douyin advanced keys, zero duplicates, all in schema
    assert 'id="cfg-embedding-provider"' in form_html
    assert 'data-cfg="memory.embedding_provider_id"' in form_html
    assert 'id="embedding-availability-hint"' in form_html
    for dy_key in (
        "browser.channel",
        "browser.headless",
        "browser.cdp_url",
        "browser.max_runs_before_recycle",
        "browser.page_timeout_s",
        "douyin_dm.daily_recycle_hour",
        "douyin_dm.login_timeout_s",
    ):
        assert f'data-cfg="{dy_key}"' in form_html, f"Missing newly exposed Douyin key: {dy_key}"

    form_keys = re.findall(r'data-cfg="([^"]+)"', form_html)
    all_keys = re.findall(r'data-cfg="([^"]+)"', html)
    dups = {k: c for k, c in Counter(form_keys).items() if c > 1}
    all_dups = {k: c for k, c in Counter(all_keys).items() if c > 1}
    assert dups == {}, f"Duplicate data-cfg inside #settings-form: {dups}"
    assert all_dups == {}, f"Duplicate data-cfg across index.html: {all_dups}"
    assert len(form_keys) == 144
    assert len(all_keys) == 145

    # 2b. Verify ALL 9 model controls live in dedicated `models` sub-page, and other sub-pages stay clean
    m_models = re.search(r'<div id="settings-page-models"[\s\S]*?(?=<div id="settings-page-general-basic")', form_html)
    m_gen_basic = re.search(r'<div id="settings-page-general-basic"[\s\S]*?(?=<div id="settings-page-general-advanced")', form_html)
    m_gen_adv = re.search(r'<div id="settings-page-general-advanced"[\s\S]*?(?=<div id="settings-page-bili-basic")', form_html)
    m_bili_basic = re.search(r'<div id="settings-page-bili-basic"[\s\S]*?(?=<div id="settings-page-bili-advanced")', form_html)
    assert m_models and m_gen_basic and m_gen_adv and m_bili_basic

    models_html = m_models.group(0)
    for model_id in (
        "llm-slots-active-pill",
        "btn-settings-refresh-providers",
        "cfg-vision-provider",
        "vision-availability-hint",
        "cfg-long-video-provider",
        "cfg-long-video-threshold",
        "long-video-availability-hint",
        "cfg-stt-provider",
        "stt-availability-hint",
        "cfg-rg-judge-provider",
        "cfg-bili-reply-provider",
        "cfg-bili-reply-provider-hint",
        "cfg-embedding-provider",
        "embedding-availability-hint",
        "decision-model-slot-card",
        "decision-provider-status-pill",
        "cfg-decision-provider",
        "cfg-decision-scenes",
        "decision-availability-hint",
        "settings-sec-llm-slots",
        "cfg-taste-provider",
        "cfg-pick-provider",
        "cfg-share-copy-provider",
        "cfg-topic-provider",
        "cfg-fallback-provider-select",
        "btn-cfg-fallback-add",
        "cfg-fallback-providers-pills",
    ):
        assert f'id="{model_id}"' in models_html, f"Expected #{model_id} inside #settings-page-models"
    assert 'data-cfg="comment_interact.reply_provider_id"' not in models_html
    assert 'data-cfg="understanding.long_video_provider_id"' in models_html
    assert 'data-cfg="understanding.long_video_threshold_s"' in models_html
    assert 'data-cfg="decision.provider_id"' in models_html
    for scene_id in (
        "role_gate",
        "candidate_triage",
        "taste_and_gate",
        "comment_gate",
        "memory_recall",
        "digest_refresh",
    ):
        assert f'data-decision-scene="{scene_id}"' in models_html, f"Missing decision scene chip: {scene_id}"

    assert 'id="cfg-vision-provider"' not in m_gen_basic.group(0)
    assert 'id="cfg-stt-provider"' not in m_gen_basic.group(0)
    assert 'id="cfg-rg-judge-provider"' not in m_gen_basic.group(0)
    assert 'id="cfg-embedding-provider"' not in m_gen_adv.group(0)
    assert 'id="btn-memory-goto-models"' in m_gen_adv.group(0)
    assert 'id="cfg-bili-reply-provider"' not in m_bili_basic.group(0)
    assert 'id="btn-settings-goto-bili-ci"' in m_bili_basic.group(0)

    schema_keys = {
        f"{sec}.{k}"
        for sec, sobj in schema.items()
        if isinstance(sobj, dict)
        for k in (sobj.get("items") or {})
    }
    assert set(all_keys).issubset(schema_keys)

    # 3. Removed streaming keys absent from api.py, index.html, and app.js
    for removed in ("stream_native_video", "stream_chunk_idle_timeout_s"):
        assert removed not in api_src
        assert removed not in html
        assert removed not in js

    # 4. Compact Step 1 vision picker (single active summary + <select>, no multi-card provider wall)
    assert 'id="provider-cards-grid"' in html
    assert 'id="wiz-vision-provider-select"' in html
    assert 'id="wiz-vision-active-name"' in html
    assert "provider-picker-card" in css
    assert "data-provider-id=" not in js

    # 5. Zero forbidden jargon in visible HTML & zero inline on*= handlers
    visible_html = re.sub(r"<[^>]+>", " ", html)
    for forbidden in ("SESSDATA", "bili_jct", "DedeUserID", "Cookie", "provider_id", "UMO", "aweme_id"):
        assert not re.search(forbidden, visible_html, re.IGNORECASE), f"Forbidden jargon in HTML: {forbidden}"
    assert not re.search(r"\son[a-z]+\s*=", html, re.IGNORECASE)

    # 6. Settings navigation, search, unit pills, structured hints & JS ergonomics helpers present
    for css_tok in (
        ".settings-subnav",
        ".settings-subtab.is-active",
        ".settings-scope-banner.is-bili",
        ".settings-scope-banner.is-douyin",
        ".settings-search-bar",
        ".input-unit-wrap",
        ".input-unit",
        ".hint-line",
        ".toggle-row.is-on",
        ".subtab-dirty-badge",
        ".modal-dialog.qr-dialog",
        ".qr-status-bar.is-danger",
        ".qr-status-bar.is-warning",
        ".qr-link-box",
        ".qr-import-dropzone",
        ".qr-mode-tabs",
        ".qr-mode-tab.is-active",
        ".qr-link-loading",
        ".llm-slot-subrow",
        "overflow-wrap: anywhere",
        "max-width: 100%",
    ):
        assert css_tok in css, f"Missing CSS selector/rule: {css_tok}"

    for html_tok in (
        'id="settings-search-bar"',
        'id="settings-search"',
        'id="btn-settings-search-clear"',
        'id="settings-search-status"',
        'id="settings-search-empty"',
        'id="qr-loading-text"',
        'id="qr-status-bar"',
        'id="qr-mode-tabs"',
        'data-qr-mode="link"',
        'data-qr-mode="qr"',
        'data-qr-mode="import"',
        'id="qr-link-loading"',
        'id="qr-link-box"',
        'id="btn-qr-copy-link"',
        'id="btn-qr-copy-deeplink"',
        'id="btn-qr-download"',
        'id="btn-qr-push-qq"',
        'id="qr-import-file"',
        'id="qr-bili-refresh-input"',
        'data-cfg="understanding.thinking_mode"',
        'data-cfg="extract.download_timeout_s"',
        'data-cfg="extract.http_timeout_s"',
        'data-cfg="extract.download_concurrency"',
        'data-cfg="extract.bilibili_preferred_qn" data-type="int"',
        'data-cfg="comment_interact.watch_video_timeout_s"',
        'data-cfg="proactive.bili_following_only"',
        'data-cfg="proactive.exempt_social_watch_from_limit"',
        'data-cfg="proactive.owner_taste_bias_weight"',
        'data-cfg="comment_interact.web_search_enabled"',
        'data-cfg="comment_interact.web_search_daily_limit"',
        'data-cfg="comment_interact.web_search_timeout_s"',
        'data-cfg="comment_interact.douyin_enabled"',
        'data-cfg="comment_interact.douyin_poll_interval_minutes"',
        'data-cfg="comment_interact.douyin_reply_scope"',
        'data-cfg="comment_interact.douyin_owner_id"',
        'data-cfg="comment_interact.douyin_whitelist_ids"',
        'data-cfg="comment_interact.douyin_whitelist_bindings"',
        'data-cfg="comment_interact.douyin_daily_reply_limit"',
        'data-cfg="comment_interact.douyin_min_reply_interval_s"',
        'id="ci-douyin-bar"',
        'id="btn-ci-dy-run"',
        '<option value="auto">自动检测（Edge → Chrome → 内置 Chromium）</option>',
        'class="input-unit"',
        'class="hint-line hint-on"',
        'class="hint-line hint-off"',
        'class="hint-line hint-role"',
        'class="hint-line hint-def"',
    ):
        assert html_tok in html, f"Missing HTML ergonomics marker: {html_tok}"

    # Issue #39: bilibili_qq_share_mode 5-option parity across _conf_schema.json, Settings & Wizard selects
    expected_bili_qq_modes = [
        "smart_video_miniapp_link",
        "smart_miniapp_video_link",
        "smart_video_or_link",
        "link_only",
        "off",
    ]
    bili_qq_schema = schema["proactive"]["items"]["bilibili_qq_share_mode"]
    assert bili_qq_schema["options"] == expected_bili_qq_modes
    assert len(bili_qq_schema["labels"]) == len(expected_bili_qq_modes)
    assert bili_qq_schema["default"] == "smart_video_miniapp_link"
    for sel_pat, sel_name in (
        (r'<select\b[^>]*data-cfg="proactive\.bilibili_qq_share_mode"[^>]*>([\s\S]*?)</select>', "settings bilibili_qq_share_mode"),
        (r'<select\b[^>]*id="wiz-mode-bili-qq"[^>]*>([\s\S]*?)</select>', "wizard #wiz-mode-bili-qq"),
    ):
        m_sel = re.search(sel_pat, html)
        assert m_sel, f"Missing select for {sel_name}"
        assert re.findall(r'<option\s+value="([^"]+)"', m_sel.group(1)) == expected_bili_qq_modes

    # Verify zero <11.5px tiny font sizes remain in styles.css
    assert re.findall(r"font-size:\s*(?:10(?:\.\d+)?|11(?:\.[0-4]\d*)?)px\b", css) == []

    for js_tok in (
        "switchSettingsPage",
        "populateEmbeddingProviderSelect",
        "updateEmbeddingAvailabilityHint",
        "populateDecisionProviderSelect",
        "updateDecisionAvailabilityAndCrossSlotHints",
        "decision_providers",
        "formatProviderLabel",
        "syncSettingsToggleRows",
        "computeSettingsDiff",
        "recomputeSettingsDirty",
        "applySettingsSearch",
        "clearSettingsSearch",
        "extractErrorMessage",
        "setQrRefreshBusy",
        "loadingInFlight",
        "openDouyinEmergencyImportIfAvailable",
        "formatCapDisplay",
        "populateLongVideoProviderSelect",
        "updateLongVideoAvailabilityHint",
        "copyTextInSandbox",
        "handleQrEmergencyImport",
        "setQrMode",
        "applyQrModeUi",
        'mode: "link"',
        '"auth/bilibili/cookie"',
        '"auth/qr/push-qq"',
        "resolveAudioStatusBadge",
        "renderCommentInteractDouyinStatus",
        "handleRunDouyinCommentInteract",
        "smart_miniapp_video_link",
        "小程序卡片优先（卡片 → 短 MP4 → 链接）",
        "proactive_authorized",
        "is_core",
        "核心主人",
        "未授权主动联系",
        "未直听音频 · STT 已转写",
        "未听到音频 · STT 无口播",
    ):
        assert js_tok in js, f"Missing JS helper: {js_tok}"

    # 7. Hard-cap -1=unlimited HTML controls & network.respect_env_proxy two-line .hint-line polish
    unlimited_cfg_keys = (
        "proactive.daily_watch_limit",
        "proactive.daily_share_limit",
        "proactive.max_shares_per_session",
        "proactive.max_bili_gets_per_run",
        "proactive.max_bili_watch_duration_s",
        "proactive.qq_video_max_mb",
        "proactive.qq_video_max_duration_s",
        "role_gate.daily_activity_cap",
        "extract.max_video_bytes_mb",
        "extract.max_duration_s",
        "browser.max_runs_before_recycle",
        "comment_interact.web_search_daily_limit",
        "comment_interact.douyin_daily_reply_limit",
    )
    for cap_key in unlimited_cfg_keys:
        assert re.search(
            rf'<input\b[^>]*\bmin="-1"[^>]*\bdata-cfg="{re.escape(cap_key)}"',
            html,
        ), f"Expected min='-1' on input for {cap_key}"
    assert re.search(r'<input\b[^>]*\bid="ci-daily-limit"[^>]*\bmin="-1"', html), (
        "Expected min='-1' on #ci-daily-limit"
    )
    assert html.count("-1 代表") >= 12
    m_net_row = re.search(
        r'<label class="toggle-row">[\s\S]*?data-cfg="network\.respect_env_proxy"[\s\S]*?</label>',
        html,
    )
    assert m_net_row and 'class="hint-line hint-on"' in m_net_row.group(0) and 'class="hint-line hint-off"' in m_net_row.group(0)


@pytest.mark.asyncio
async def test_v1_3_3_multichannel_astrbot_provider_labels(tmp_path: Path) -> None:
    """Verify multi-channel providers sharing identical model names retain distinct `<channel>/<model>` AstrBot labels."""
    from video_watch.web.api import _format_provider_label

    # 1. Direct formatter unit checks
    assert _format_provider_label("gemini/gemini-4-hydrogen", "gemini-4-hydrogen") == "gemini/gemini-4-hydrogen"
    assert _format_provider_label("gemini1/gemini-4-hydrogen", "gemini-4-hydrogen") == "gemini1/gemini-4-hydrogen"
    assert _format_provider_label("备用渠道/gemini-3.6-flash", "gemini-3.6-flash") == "备用渠道/gemini-3.6-flash"
    assert _format_provider_label("relay-a/cn/deepseek-v4.1-flash", "deepseek-v4.1-flash") == "relay-a/cn/deepseek-v4.1-flash"
    assert _format_provider_label("渠道A/自定义名", "deepseek-v4") == "渠道A/自定义名 (deepseek-v4)"
    assert _format_provider_label("openai_embedding", "@cf/baai/bge-m3") == "openai_embedding/@cf/baai/bge-m3"
    assert _format_provider_label("Qwen/Qwen3-Embedding-8B", "Qwen3-Embedding-8B") == "Qwen/Qwen3-Embedding-8B"

    store = WatchStore(tmp_path / "multichannel_v133.db")
    await store.initialize()
    try:
        ctx = _FakeContextV13()

        class _FakeChatProv:
            def __init__(self, pid: str, model: str, ptype: str = "googlegenai_chat_completion") -> None:
                self._meta = types.SimpleNamespace(id=pid, model=model, type=ptype)
                self.modalities = ["text", "image", "video"]

            def meta(self) -> Any:
                return self._meta

            def get_model(self) -> str:
                return self._meta.model

        class _FakeEmbProv:
            def __init__(self, pid: str, model: str, ptype: str = "openai_embedding", dim: int = 1024) -> None:
                self._meta = types.SimpleNamespace(id=pid, model=model, type=ptype)
                self._dim = dim

            def meta(self) -> Any:
                return self._meta

            def get_model(self) -> str:
                return self._meta.model

            def get_dim(self) -> int:
                return self._dim

        ch0 = _FakeChatProv("gemini/gemini-4-hydrogen", "gemini-4-hydrogen")
        ch1 = _FakeChatProv("gemini1/gemini-4-hydrogen", "gemini-4-hydrogen")
        ch2 = _FakeChatProv("gemini2/gemini-4-hydrogen", "gemini-4-hydrogen")
        ch3 = _FakeChatProv("备用渠道/gemini-3.6-flash", "gemini-3.6-flash")
        ch4 = _FakeChatProv("渠道A/自定义名", "deepseek-v4", "openai_chat_completion")
        emb0 = _FakeEmbProv("openai_embedding", "@cf/baai/bge-m3", "openai_embedding", 1024)
        emb1 = _FakeEmbProv("Qwen/Qwen3-Embedding-8B", "Qwen3-Embedding-8B", "openai_embedding", 4096)

        ctx.get_all_providers = lambda: [ch0, ch1, ch2, ch3, ch4]
        ctx.get_using_provider = lambda umo=None: ch1 if umo == "aiocqhttp:FriendMessage:10001" else ch0
        ctx.get_all_embedding_providers = lambda: [emb0, emb1]
        ctx.get_using_embedding_provider = lambda: emb0

        plugin = _make_plugin(store, ctx)
        plugin.config["comment_interact"] = {
            "enabled": True,
            "reply_scope": "whitelist",
            "reply_provider_id": "",
            "whitelist_bindings": ["123456=aiocqhttp:FriendMessage:10001|小陈"],
        }
        req_holder: dict[str, Any] = {"req": _FakeReq(username="admin")}
        web_api = VideoWatchWebAPI(plugin, request_getter=lambda: req_holder["req"])

        # 2. GET /providers preserves full `<channel>/<model>` on active_chat_provider_name
        p_resp = await web_api.api_providers()
        assert p_resp["status"] == "ok"
        assert p_resp["data"]["active_chat_provider_id"] == "gemini/gemini-4-hydrogen"
        assert p_resp["data"]["active_chat_provider_name"] == "gemini/gemini-4-hydrogen"

        # 3. GET /status preserves `<source>/<model>` for embedding_provider_label
        st_resp = await web_api.api_status()
        assert st_resp["status"] == "ok"
        assert st_resp["data"]["memory"]["embedding_provider_label"] == "openai_embedding/@cf/baai/bge-m3"

        # 4. GET /comment-interact/status preserves distinct channel prefix for binding resolved_provider_name
        req_holder["req"] = _FakeReq(username="admin", query={"limit": "10"})
        ci_resp = await web_api.api_comment_interact_status()
        assert ci_resp["status"] == "ok"
        assert ci_resp["data"]["resolved_default_provider"]["provider_name"] == "gemini/gemini-4-hydrogen"
        assert ci_resp["data"]["bindings"][0]["resolved_provider_id"] == "gemini1/gemini-4-hydrogen"
        assert ci_resp["data"]["bindings"][0]["resolved_provider_name"] == "gemini1/gemini-4-hydrogen"
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_video_cards_expose_duration_and_replace_external_links_with_copy_buttons(
    tmp_path: Path,
) -> None:
    """Video cards return duration_s end-to-end and replace target=_blank links with sandbox copy buttons."""
    store = WatchStore(tmp_path / "cards_duration_copy.db")
    await store.initialize()
    try:
        d_bili = VideoDigest(
            platform="bilibili",
            media_id="BV1dur000001",
            title_or_desc="时长展示与复制按钮测试",
            author_name="测试UP",
            share_url="https://www.bilibili.com/video/BV1dur000001",
            duration_s=185.4,
            summary="验证历史记录与检索结果卡片均透出原视频时长。",
            mode_used="native_video_stream",
            confidence="high",
        )
        d_no_dur = VideoDigest(
            platform="douyin",
            media_id="739000000009",
            title_or_desc="无时长兜底测试",
            author_name="测试作者",
            share_url="https://www.douyin.com/video/739000000009",
            duration_s=0.0,
            summary="验证无时长记录安全返回 0.0。",
            mode_used="keyframes_audio",
            confidence="medium",
        )
        await store.mark_watched(d_bili.media_key, d_bili, source_channel="web_sandbox")
        await store.mark_watched(d_no_dur.media_key, d_no_dur, source_channel="reactive")

        ctx = _FakeContextV13()
        plugin = _make_plugin(store, ctx)
        req_holder: dict[str, Any] = {"req": _FakeReq(username="admin")}
        api = VideoWatchWebAPI(plugin, request_getter=lambda: req_holder["req"])

        # 1. GET /history exposes duration_s
        req_holder["req"] = _FakeReq(username="admin", query={"platform": "all", "sort": "recent", "limit": "10"})
        r_hist = await api.api_history()
        assert r_hist["status"] == "ok"
        by_key = {item["media_key"]: item for item in r_hist["data"]["items"]}
        assert by_key["bilibili:BV1dur000001"]["duration_s"] == pytest.approx(185.4)
        assert by_key["douyin:739000000009"]["duration_s"] == 0.0

        # 2. GET /history/search exposes duration_s
        req_holder["req"] = _FakeReq(username="admin", query={"q": "时长展示", "platform": "all", "top_k": "10"})
        r_search = await api.api_history_search()
        assert r_search["status"] == "ok"
        assert r_search["data"]["items"][0]["media_key"] == "bilibili:BV1dur000001"
        assert r_search["data"]["items"][0]["duration_s"] == pytest.approx(185.4)

        # 3. POST /test/watch exposes duration_s
        req_holder["req"] = _FakeReq(
            username="admin",
            body={"url": "https://www.bilibili.com/video/BV1taste12345"},
        )
        r_watch = await api.api_test_watch()
        assert r_watch["status"] == "ok"
        assert r_watch["data"]["duration_s"] == pytest.approx(120.0)
    finally:
        await store.close()

    # 4. Dashboard static parity: no target=_blank links, copy-url buttons + duration badge wired
    html = (DASHBOARD_DIR / "index.html").read_text(encoding="utf-8")
    js = (DASHBOARD_DIR / "app.js").read_text(encoding="utf-8")
    css = (DASHBOARD_DIR / "styles.css").read_text(encoding="utf-8")

    assert 'target="_blank"' not in html
    assert 'target="_blank"' not in js
    assert "打开原视频 ↗" not in js
    assert "原链接 ↗" not in js

    for tok in (
        "handleCopyShareUrl",
        'data-copy-url="',
        "复制原链接",
        "duration-badge",
        "时长 ${escapeHtml(dur)}",
        '$("sandbox-result"), $("wiz-try-result")',
    ):
        assert tok in js, f"Missing JS token for card duration/copy: {tok}"

    for css_tok in (".duration-badge", ".btn-copy-url.is-copied"):
        assert css_tok in css, f"Missing CSS token for card duration/copy: {css_tok}"
