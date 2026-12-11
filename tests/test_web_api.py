"""Tests for all 34 AstrBot built-in Dashboard Web API routes, auth guard, and route cleanup."""

from __future__ import annotations

import asyncio
import json
import types
from pathlib import Path
from typing import Any

import pytest

from tests.test_companion_bridge import _sample_digest
from video_watch.companion.bridge import CompanionBridge
from video_watch.companion.reactive import WatchResult
from video_watch.models import BiliAccountInfo, DmLoginResult, FriendContact, WatchConfig
from video_watch.providers.base import CaptchaError
from video_watch.store import WatchStore
import video_watch.web.api as web_api_mod
from video_watch.web.api import API_PREFIX, PRESET_DEFINITIONS, VideoWatchWebAPI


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


class _FakePlatformManager:
    def __init__(self) -> None:
        self.reloaded: list[dict[str, Any]] = []
        self.running_types: set[str] = set()
        self.platforms_config: list[dict[str, Any]] = []

    async def reload(self, plat_cfg: dict[str, Any]) -> None:
        self.reloaded.append(dict(plat_cfg))
        if plat_cfg.get("enable"):
            self.running_types.add(str(plat_cfg["type"]))
        else:
            self.running_types.discard(str(plat_cfg["type"]))

    def get_all_stats(self) -> dict[str, Any]:
        return {
            "platforms": [
                {"id": f"{t}_main", "type": t, "status": "running"}
                for t in sorted(self.running_types)
            ]
        }


class _FakeAstrBotContext:
    def __init__(self) -> None:
        self.registered_web_apis: list[tuple[str, Any, list[str], str]] = [
            ("/other_plugin/ping", object(), ["GET"], "unrelated")
        ]
        self.core_cfg = _FakeSaveableDict({"platform": []})
        self.platform_manager = _FakePlatformManager()

    def register_web_api(self, route: str, handler: Any, methods: list[str], desc: str) -> None:
        self.registered_web_apis.append((route, handler, methods, desc))

    def get_config(self) -> _FakeSaveableDict:
        return self.core_cfg

    def get_all_providers(self) -> list[Any]:
        p1 = types.SimpleNamespace(
            meta=lambda: types.SimpleNamespace(id="gemini_main", model="gemini-3.6-flash", type="googlegenai"),
            modalities=["text", "image", "video", "audio"],
        )
        p2 = types.SimpleNamespace(
            meta=lambda: types.SimpleNamespace(id="text_only", model="plain-text-llm", type="openai_chat_completion"),
            modalities=["text"],
        )
        return [p1, p2]

    def get_all_stt_providers(self) -> list[Any]:
        return [
            types.SimpleNamespace(
                meta=lambda: types.SimpleNamespace(id="whisper_stt", model="whisper-1", type="openai_stt")
            )
        ]

    def get_using_provider(self) -> Any:
        return self.get_all_providers()[0]


class _FakeBiliAuthForWeb:
    def __init__(self) -> None:
        self.logged_in = False
        self.poll_step = 0
        self._sessdata = "SECRET_SESSDATA_DO_NOT_LEAK"
        self._bili_jct = "SECRET_CSRF_DO_NOT_LEAK"

    def is_logged_in(self) -> bool:
        return self.logged_in

    def get_account_info(self) -> BiliAccountInfo:
        if not self.logged_in:
            return BiliAccountInfo(logged_in=False)
        return BiliAccountInfo(
            logged_in=True,
            uid=556677,
            nickname="阿B小号",
            avatar="https://i0.hdslb.com/face.jpg",
            level=5,
            need_refresh=False,
            status_text="已登录",
        )

    async def start_qr_login(self) -> dict[str, Any]:
        return {
            "qrcode_key": "bili-qr-key-001",
            "url": "https://passport.bilibili.com/h5-app/passport/login/scan?key=1",
            "qr_png_bytes": b"\x89PNG\r\n\x1a\nFAKEQR",
            "expires_at": 9999999999.0,
        }

    async def poll_qr_login(self, qrcode_key: str) -> dict[str, Any]:
        self.poll_step += 1
        if self.poll_step == 1:
            return {"status": "scanned", "message": "已扫码，请确认"}
        self.logged_in = True
        return {"status": "logged_in", "message": "登录成功", "account": self.get_account_info().to_dict()}

    async def logout(self) -> None:
        self.logged_in = False


class _FakeDouyinBrowserForWeb:
    def __init__(self) -> None:
        self.is_logged_in = False
        self.captcha_tripped = False
        self.cleared_captcha = False
        self.poll_once_calls = 0
        self.raise_captcha_on_poll = False

    def status_snapshot(self) -> dict[str, Any]:
        return {
            "context_open": True,
            "is_logged_in": self.is_logged_in,
            "captcha_tripped": self.captcha_tripped,
            "self_uid": "778899" if self.is_logged_in else "",
            "self_nickname": "抖小号" if self.is_logged_in else "",
            "self_avatar": "https://example.invalid/dy_avatar.jpg" if self.is_logged_in else "",
        }

    async def capture_login_qr_bytes(self) -> tuple[bytes | None, DmLoginResult]:
        return b"\x89PNG\r\n\x1a\nDYQR", DmLoginResult(ok=True, platform="douyin")

    async def poll_login_once(self) -> DmLoginResult:
        self.poll_once_calls += 1
        if self.raise_captcha_on_poll:
            self.captcha_tripped = True
            raise CaptchaError("post-scan slider challenge")
        if self.is_logged_in:
            return DmLoginResult(
                ok=True,
                platform="douyin",
                self_uid="778899",
                self_nickname="抖小号",
                avatar="https://example.invalid/dy_avatar.jpg",
                reason="logged_in",
            )
        return DmLoginResult(ok=False, platform="douyin", reason="waiting")

    async def check_login_session(self, *, launch_if_needed: bool = False) -> bool:
        return self.is_logged_in

    async def import_cookies(self, raw_cookie: str) -> DmLoginResult:
        self.is_logged_in = "sessionid=" in raw_cookie
        return DmLoginResult(
            ok=self.is_logged_in,
            platform="douyin",
            self_uid="778899",
            self_nickname="抖小号",
            avatar="https://example.invalid/dy_avatar.jpg",
        )

    async def logout(self) -> None:
        self.is_logged_in = False

    def clear_captcha(self) -> None:
        self.captcha_tripped = False
        self.cleared_captcha = True


@pytest.mark.asyncio
async def test_web_api_all_18_routes_auth_guard_secrets_and_unregister(tmp_path: Path) -> None:
    store = WatchStore(tmp_path / "web.sqlite3")
    await store.initialize()
    await store.mark_watched("bilibili:BV1GJ411x7h7", _sample_digest("bilibili"))
    await store.open_circuit("browser_captcha", "slider", cooldown_seconds=600)

    ctx = _FakeAstrBotContext()
    bili_auth = _FakeBiliAuthForWeb()
    dy_browser = _FakeDouyinBrowserForWeb()
    config_applied = {"count": 0}
    bili_breaker_cleared = {"called": False}

    class _FakePlugin:
        PLUGIN_VERSION = "1.0.0"

        def __init__(self) -> None:
            self.context = ctx
            self.config = _FakeSaveableDict()
            self.watch_config = WatchConfig()
            self.store = store
            self.bridge = CompanionBridge(ctx, {})
            self.bili_auth = bili_auth
            self.shared_browser = dy_browser
            self.dm_client = types.SimpleNamespace(
                self_uid="778899",
                self_nickname="抖小号",
                self_avatar="",
                ensure_chat_ready=self._noop,
                list_recent_conversations=self._dy_friends,
            )
            self.bili_dm_client = types.SimpleNamespace(
                list_recent_friends=self._bi_friends,
            )
            self.reactive = types.SimpleNamespace(watch_ref=self._watch_ref)

        async def _noop(self) -> None:
            return None

        async def _dy_friends(self, limit: int = 25) -> list[FriendContact]:
            return [FriendContact(platform="douyin", id="小明", nickname="小明", subtitle="最近聊天")]

        async def _bi_friends(self, limit: int = 30) -> list[FriendContact]:
            return [FriendContact(platform="bilibili", id="22222", nickname="小哔", subtitle="发了条视频")]

        async def _watch_ref(self, url: str, **_kwargs: Any) -> WatchResult:
            plat = "bilibili" if "BV" in url else "douyin"
            return WatchResult(digest=_sample_digest(plat))

        async def apply_config_update(self) -> None:
            config_applied["count"] += 1

        async def run_structured_selftest(self) -> dict[str, Any]:
            return {
                "summary_text": "全链路自检通过",
                "checks": [{"name": "B站纯 HTTP 通道", "ok": True, "detail": "OK", "latency_ms": 42.0}],
            }

        def clear_bilibili_adapter_breaker(self) -> None:
            bili_breaker_cleared["called"] = True

    req_holder: dict[str, Any] = {"req": _FakeReq(username="admin")}
    api = VideoWatchWebAPI(_FakePlugin(), request_getter=lambda: req_holder["req"])

    try:
        # 1. Registration & exact 41 routes under /astrbot_plugin_video_watch/...
        count = api.register()
        assert count == 42
        assert len(ctx.registered_web_apis) == 43  # 1 unrelated + 42 ours
        for route, _h, _m, _d in ctx.registered_web_apis[1:]:
            assert route.startswith(f"{API_PREFIX}/")

        # 2. Auth guard blocks unauthenticated request cleanly
        req_holder["req"] = _FakeReq(username="")
        wrapped_status = ctx.registered_web_apis[1][1]
        unauth = await wrapped_status()
        assert unauth["status"] == "error"
        assert unauth["data"]["code"] == "unauthorized"

        # Restore authenticated operator
        req_holder["req"] = _FakeReq(username="admin")
        all_responses: list[Any] = []

        # 3. GET /status
        r_status = await api.api_status()
        all_responses.append(r_status)
        assert r_status["status"] == "ok"
        assert r_status["data"]["plugin_version"] == "1.0.0"
        assert len(r_status["data"]["breakers"]) == 1

        # 4. GET /providers
        r_prov = await api.api_providers()
        all_responses.append(r_prov)
        assert len(r_prov["data"]["chat_providers"]) == 2
        assert r_prov["data"]["chat_providers"][0]["recommended"] is True
        assert r_prov["data"]["chat_providers"][0]["is_active"] is True
        assert len(r_prov["data"]["stt_providers"]) == 1

        # 5. GET & POST /config (whitelist enforced + save_config + hot-apply)
        r_cfg = await api.api_get_config()
        all_responses.append(r_cfg)
        assert r_cfg["data"]["reactive"]["request_timeout_s"] == 45
        req_holder["req"] = _FakeReq(
            body={
                "understanding": {"vision_provider_id": "gemini_main"},
                "evil_section": {"SESSDATA": "blocked"},
            }
        )
        r_save = await api.api_save_config()
        all_responses.append(r_save)
        assert r_save["data"]["saved"] is True
        assert r_save["data"]["config"]["understanding"]["vision_provider_id"] == "gemini_main"
        assert "evil_section" not in r_save["data"]["config"]
        assert config_applied["count"] == 1

        # 6. POST /preset (test all 4 presets)
        for preset_name in PRESET_DEFINITIONS:
            req_holder["req"] = _FakeReq(body={"preset": preset_name})
            r_pre = await api.api_apply_preset()
            all_responses.append(r_pre)
            assert r_pre["status"] == "ok"
            assert r_pre["data"]["preset"] == preset_name

        # 7. Bilibili QR start -> poll (scanned -> logged_in) -> logout
        req_holder["req"] = _FakeReq(body={})
        r_bstart = await api.api_bili_qr_start()
        all_responses.append(r_bstart)
        assert r_bstart["data"]["qr_data_uri"].startswith("data:image/png;base64,")
        sid = r_bstart["data"]["session_id"]

        req_holder["req"] = _FakeReq(query={"session_id": sid})
        r_bpoll1 = await api.api_bili_qr_poll()
        all_responses.append(r_bpoll1)
        assert r_bpoll1["data"]["status"] == "scanned"

        r_bpoll2 = await api.api_bili_qr_poll()
        all_responses.append(r_bpoll2)
        assert r_bpoll2["data"]["status"] == "logged_in"
        assert r_bpoll2["data"]["account"]["nickname"] == "阿B小号"

        # 8. Douyin QR start -> poll_login_once (logged_in + captcha path!) -> cookie import (zero echo!)
        req_holder["req"] = _FakeReq(body={})
        r_dstart = await api.api_douyin_qr_start()
        all_responses.append(r_dstart)
        dy_sid = r_dstart["data"]["session_id"]
        assert r_dstart["data"]["qr_data_uri"].startswith("data:image/png;base64,")

        dy_browser.is_logged_in = True
        req_holder["req"] = _FakeReq(query={"session_id": dy_sid})
        r_dpoll = await api.api_douyin_qr_poll()
        all_responses.append(r_dpoll)
        assert dy_browser.poll_once_calls == 1
        assert r_dpoll["data"]["status"] == "logged_in"
        assert r_dpoll["data"]["account"]["uid"] == "778899"
        assert r_dpoll["data"]["account"]["avatar"] == "https://example.invalid/dy_avatar.jpg"

        # Verify post-scan CaptchaError in poll_login_once returns status=captcha and opens circuit!
        dy_browser.is_logged_in = False
        req_holder["req"] = _FakeReq(body={})
        r_dstart2 = await api.api_douyin_qr_start()
        dy_browser.raise_captcha_on_poll = True
        req_holder["req"] = _FakeReq(query={"session_id": r_dstart2["data"]["session_id"]})
        r_dpoll_cap = await api.api_douyin_qr_poll()
        all_responses.append(r_dpoll_cap)
        assert r_dpoll_cap["data"]["status"] == "captcha"
        dy_browser.raise_captcha_on_poll = False
        dy_browser.captcha_tripped = False

        req_holder["req"] = _FakeReq(body={"raw_cookie": "sessionid=SUPER_SECRET_COOKIE_123;"})
        r_dcookie = await api.api_douyin_cookie()
        all_responses.append(r_dcookie)
        assert r_dcookie["data"]["ok"] is True
        assert r_dcookie["data"]["account"]["avatar"] == "https://example.invalid/dy_avatar.jpg"

        # 9. GET /friends (Douyin recent friends + empty bilibili list since Bilibili DM is retired)
        req_holder["req"] = _FakeReq(query={"platform": "all"})
        r_friends = await api.api_friends()
        all_responses.append(r_friends)
        assert r_friends["data"]["douyin"][0]["nickname"] == "小明"
        assert r_friends["data"]["bilibili"] == []

        # 10. POST /platform/toggle rejects retired bilibili DM cleanly, enables douyin_main cleanly!
        req_holder["req"] = _FakeReq(body={"platform": "bilibili", "enable": True})
        r_tog_bili = await api.api_platform_toggle()
        all_responses.append(r_tog_bili)
        assert r_tog_bili["status"] == "error"
        assert r_tog_bili["data"]["code"] == "bilibili_dm_retired"
        assert "QQ" in r_tog_bili["message"]

        ctx.core_cfg.pop("platform", None)  # Force fresh list initialization path
        req_holder["req"] = _FakeReq(
            body={"platform": "douyin", "enable": True, "watched_friend": "小明"}
        )
        r_tog = await api.api_platform_toggle()
        all_responses.append(r_tog)
        assert r_tog["data"]["enabled"] is True
        assert r_tog["data"]["running"] is True
        assert ctx.core_cfg.save_count == 1
        assert ctx.platform_manager.platforms_config is ctx.core_cfg["platform"]
        assert len(ctx.platform_manager.reloaded) == 1

        # 11. POST /test/watch & POST /test/selftest
        req_holder["req"] = _FakeReq(body={"url": "https://www.bilibili.com/video/BV1GJ411x7h7", "depth": "lean"})
        r_watch = await api.api_test_watch()
        all_responses.append(r_watch)
        assert r_watch["data"]["ok"] is True
        assert r_watch["data"]["platform"] == "bilibili"

        req_holder["req"] = _FakeReq(body={})
        r_self = await api.api_test_selftest()
        all_responses.append(r_self)
        assert r_self["data"]["checks"][0]["ok"] is True

        # 12. POST /breaker/reset
        req_holder["req"] = _FakeReq(body={})
        r_brk = await api.api_breaker_reset()
        all_responses.append(r_brk)
        assert r_brk["data"]["cleared"] is True
        assert dy_browser.cleared_captcha is True
        assert bili_breaker_cleared["called"] is True
        assert await store.list_open_circuits() == []

        # 13. GET /history
        req_holder["req"] = _FakeReq(query={"platform": "bilibili", "limit": "10"})
        r_hist = await api.api_history()
        all_responses.append(r_hist)
        assert len(r_hist["data"]["items"]) == 1
        assert r_hist["data"]["items"][0]["media_id"] == "BV1GJ411x7h7"

        # 14. Logout both accounts
        req_holder["req"] = _FakeReq(body={})
        assert (await api.api_bili_logout())["data"]["logged_out"] is True
        assert (await api.api_douyin_logout())["data"]["logged_out"] is True

        # 15. Secret hygiene check across EVERY Web API response!
        blob = json.dumps(all_responses, ensure_ascii=False)
        for secret in ("SECRET_SESSDATA_DO_NOT_LEAK", "SECRET_CSRF_DO_NOT_LEAK", "SUPER_SECRET_COOKIE_123"):
            assert secret not in blob, f"Secret leaked in Web API response: {secret}"

        # 16. Clean unregister preserves unrelated plugin routes
        removed = api.unregister()
        assert removed == 42
        assert len(ctx.registered_web_apis) == 1
        assert ctx.registered_web_apis[0][0] == "/other_plugin/ping"
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_douyin_qr_start_timeout_and_auto_browser_channel_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = WatchStore(tmp_path / "web_timeout.sqlite3")
    await store.initialize()
    ctx = _FakeAstrBotContext()

    class _HangingDouyinBrowser(_FakeDouyinBrowserForWeb):
        def __init__(self) -> None:
            super().__init__()
            self.cancel_calls = 0

        async def capture_login_qr_bytes(self) -> tuple[bytes | None, DmLoginResult]:
            await asyncio.sleep(5.0)
            return b"\x89PNG\r\n\x1a\nLATE", DmLoginResult(ok=True, platform="douyin")

        async def cancel_active_qr_capture(self) -> None:
            self.cancel_calls += 1

    class _MiniPlugin:
        PLUGIN_VERSION = "1.3.3"

        def __init__(self) -> None:
            self.context = ctx
            self.config = _FakeSaveableDict()
            self.watch_config = WatchConfig()
            self.store = store
            self.shared_browser = _HangingDouyinBrowser()

        async def apply_config_update(self) -> None:
            return None

    req_holder: dict[str, Any] = {"req": _FakeReq(username="admin", body={})}
    api = VideoWatchWebAPI(_MiniPlugin(), request_getter=lambda: req_holder["req"])
    monkeypatch.setattr(web_api_mod, "DOUYIN_QR_START_TIMEOUT_S", 0.05)

    try:
        assert len(api.route_specs()) == 42

        # 1. Hanging Douyin QR capture returns clean timeout envelope with code=douyin_qr_timeout & cancels task
        res = await api.api_douyin_qr_start()
        assert res["status"] == "error"
        assert res["data"]["code"] == "douyin_qr_timeout"
        assert "45 秒" in res["message"]
        assert "应急导入" in res["message"]
        assert api.plugin.shared_browser.cancel_calls == 1

        # 2. Schema default remains "msedge", while "auto" is accepted by POST /config
        cfg_view = await api.api_get_config()
        assert cfg_view["data"]["browser"]["channel"] == "msedge"

        req_holder["req"] = _FakeReq(username="admin", body={"browser": {"channel": "auto"}})
        save_res = await api.api_save_config()
        assert save_res["status"] == "ok"
        assert save_res["data"]["config"]["browser"]["channel"] == "auto"
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_long_video_channel_config_providers_roundtrip_and_validation(
    tmp_path: Path,
) -> None:
    """Verify POST /config, GET /config, GET /providers, WatchConfig, and build_watch_config for long-video channel."""
    from main import build_watch_config

    store = WatchStore(tmp_path / "web_long_video.sqlite3")
    await store.initialize()
    ctx = _FakeAstrBotContext()

    class _LongVideoPlugin:
        PLUGIN_VERSION = "1.3.3"

        def __init__(self) -> None:
            self.context = ctx
            self.config = _FakeSaveableDict()
            self.watch_config = WatchConfig()
            self.store = store

        async def apply_config_update(self) -> None:
            self.watch_config = build_watch_config(self.config, data_dir=tmp_path)

    plugin = _LongVideoPlugin()
    req_holder: dict[str, Any] = {"req": _FakeReq(username="admin", body={})}
    api = VideoWatchWebAPI(plugin, request_getter=lambda: req_holder["req"])

    try:
        assert len(api.route_specs()) == 42

        # 1. Defaults in GET /config & GET /providers
        cfg_default = await api.api_get_config()
        assert cfg_default["data"]["understanding"]["long_video_provider_id"] == ""
        assert cfg_default["data"]["understanding"]["long_video_threshold_s"] == 180

        prov_default = await api.api_providers()
        assert prov_default["data"]["configured_vision_provider_id"] == ""
        assert prov_default["data"]["configured_long_video_provider_id"] == ""
        assert prov_default["data"]["long_video_threshold_s"] == 180

        # 2. Valid POST /config round-trip updates GET /config, GET /providers, and WatchConfig
        req_holder["req"] = _FakeReq(
            username="admin",
            body={
                "understanding": {
                    "vision_provider_id": "gemini_main",
                    "long_video_provider_id": "per_call_long_video",
                    "long_video_threshold_s": 240,
                }
            },
        )
        r_save = await api.api_save_config()
        assert r_save["status"] == "ok"
        assert r_save["data"]["config"]["understanding"]["long_video_provider_id"] == "per_call_long_video"
        assert r_save["data"]["config"]["understanding"]["long_video_threshold_s"] == 240
        assert plugin.watch_config.provider_id == "gemini_main"
        assert plugin.watch_config.long_video_provider_id == "per_call_long_video"
        assert plugin.watch_config.long_video_threshold_s == 240

        r_get = await api.api_get_config()
        assert r_get["data"]["understanding"]["long_video_provider_id"] == "per_call_long_video"
        assert r_get["data"]["understanding"]["long_video_threshold_s"] == 240

        r_prov = await api.api_providers()
        assert r_prov["data"]["configured_vision_provider_id"] == "gemini_main"
        assert r_prov["data"]["configured_long_video_provider_id"] == "per_call_long_video"
        assert r_prov["data"]["long_video_threshold_s"] == 240

        # WatchConfig.from_mapping supports both nested understanding and flat keys with 30..3600 clamp
        wc_nested = WatchConfig.from_mapping(
            {"understanding": {"long_video_provider_id": "lv_nested", "long_video_threshold_s": 10}}
        )
        assert wc_nested.long_video_provider_id == "lv_nested"
        assert wc_nested.long_video_threshold_s == 30
        wc_flat = WatchConfig.from_mapping(
            {"long_video_provider_id": "lv_flat", "long_video_threshold_s": 9999}
        )
        assert wc_flat.long_video_provider_id == "lv_flat"
        assert wc_flat.long_video_threshold_s == 3600

        # 3. Validation rejects out-of-range thresholds (< 30 or > 3600) and non-string provider IDs
        for bad_patch in (
            {"understanding": {"long_video_threshold_s": 29}},
            {"understanding": {"long_video_threshold_s": 0}},
            {"understanding": {"long_video_threshold_s": -1}},
            {"understanding": {"long_video_threshold_s": 3601}},
            {"understanding": {"long_video_threshold_s": True}},
            {"understanding": {"long_video_provider_id": 123}},
        ):
            req_holder["req"] = _FakeReq(username="admin", body=bad_patch)
            with pytest.raises(ValueError):
                await api.api_save_config()

        # Rejected writes must not mutate saved config
        assert plugin.config["understanding"]["long_video_provider_id"] == "per_call_long_video"
        assert plugin.config["understanding"]["long_video_threshold_s"] == 240
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_douyin_login_web_api_fixes_logout_friends_cookie_and_status(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify logout resets dm_client, api_friends skips cold-launch & bounds timeout,
    api_douyin_cookie rejects expired & reports honest verified/nickname, and api_status exposes verified."""
    store = WatchStore(tmp_path / "web_dy_fixes.sqlite3")
    await store.initialize()
    ctx = _FakeAstrBotContext()

    class _DouyinBrowserStub:
        def __init__(self) -> None:
            self.is_logged_in = True
            self.account_verified = False
            self.captcha_tripped = False
            self.context_open = False
            self._context: Any = None
            self.self_uid = ""
            self.self_nickname = ""
            self.self_avatar = ""
            self.logout_calls = 0

        def status_snapshot(self) -> dict[str, Any]:
            return {
                "context_open": self.context_open,
                "is_logged_in": self.is_logged_in,
                "account_verified": self.account_verified,
                "captcha_tripped": self.captcha_tripped,
                "self_uid": self.self_uid,
                "self_nickname": self.self_nickname,
                "self_avatar": self.self_avatar,
            }

        async def logout(self) -> None:
            self.logout_calls += 1
            self.is_logged_in = False
            self.account_verified = False
            self.self_uid = ""
            self.self_nickname = ""
            self.self_avatar = ""

        async def import_cookies(self, raw_cookie: str) -> DmLoginResult:
            if "EXPIRED" in raw_cookie:
                return DmLoginResult(ok=False, platform="douyin", reason="cookie_expired_or_invalid")
            if "OFFLINE_VERIFIED" in raw_cookie:
                self.is_logged_in = True
                self.account_verified = True
                self.self_uid = "998877"
                self.self_nickname = "真实抖小号"
                self.self_avatar = "https://example.invalid/real.jpg"
                return DmLoginResult(
                    ok=True,
                    platform="douyin",
                    self_uid="998877",
                    self_nickname="真实抖小号",
                    avatar="https://example.invalid/real.jpg",
                    reason="cookies_cached_browser_unavailable",
                )
            if "OFFLINE_UNVERIFIED" in raw_cookie:
                self.is_logged_in = True
                self.account_verified = False
                self.self_uid = ""
                self.self_nickname = ""
                self.self_avatar = ""
                return DmLoginResult(
                    ok=True,
                    platform="douyin",
                    reason="cookies_cached_browser_unavailable",
                )
            # Online browser import without resolved nickname
            self.is_logged_in = True
            self.account_verified = False
            self.self_uid = ""
            self.self_nickname = ""
            self.self_avatar = ""
            return DmLoginResult(ok=True, platform="douyin", reason="cookies_imported")

    class _DmClientWithReset:
        def __init__(self) -> None:
            self.self_uid = "777"
            self.self_nickname = "旧缓存昵称"
            self.self_avatar = "https://example.invalid/old.jpg"
            self.conv_cache: dict[str, Any] = {"a": 1}
            self.reset_calls = 0
            self.list_calls = 0
            self.hang_list = False

        def reset_session_state(self) -> None:
            self.reset_calls += 1
            self.self_uid = ""
            self.self_nickname = ""
            self.self_avatar = ""
            self.conv_cache.clear()

        async def ensure_chat_ready(self) -> None:
            return None

        async def list_recent_conversations(self, limit: int = 25) -> list[Any]:
            self.list_calls += 1
            if self.hang_list:
                await asyncio.sleep(5.0)
            return [types.SimpleNamespace(id="f1", nickname="好友甲", avatar="", subtitle="最近私信好友")]

    dy_browser = _DouyinBrowserStub()
    dm_client = _DmClientWithReset()

    class _PluginStub:
        PLUGIN_VERSION = "1.3.4"

        def __init__(self) -> None:
            self.context = ctx
            self.config = _FakeSaveableDict({"douyin_dm": {"watched_conversations": ["配置好友A"]}})
            self.watch_config = WatchConfig()
            self.store = store
            self.shared_browser = dy_browser
            self.dm_client = dm_client

    plugin = _PluginStub()
    req_holder: dict[str, Any] = {"req": _FakeReq(username="admin", body={})}
    api = VideoWatchWebAPI(plugin, request_getter=lambda: req_holder["req"])

    try:
        assert len(api.route_specs()) == 42

        # 1. api_friends MUST NOT cold-launch browser / call list_recent_conversations when context_open=False & DM disabled
        req_holder["req"] = _FakeReq(username="admin", query={"platform": "douyin"})
        r_fr_cold = await api.api_friends()
        assert r_fr_cold["status"] == "ok"
        assert dm_client.list_calls == 0
        assert [x["nickname"] for x in r_fr_cold["data"]["douyin"]] == ["配置好友A"]

        # 2. api_friends bounds hanging list_recent_conversations with timeout when context_open=True
        dy_browser.context_open = True
        dm_client.hang_list = True
        orig_wait_for = asyncio.wait_for

        async def _short_wait_for(aw: Any, timeout: float | None = None) -> Any:
            return await orig_wait_for(aw, timeout=0.05)

        monkeypatch.setattr(asyncio, "wait_for", _short_wait_for)
        r_fr_hang = await api.api_friends()
        monkeypatch.setattr(asyncio, "wait_for", orig_wait_for)
        assert r_fr_hang["status"] == "ok"
        assert dm_client.list_calls == 1
        assert [x["nickname"] for x in r_fr_hang["data"]["douyin"]] == ["配置好友A"]

        # 3. api_douyin_logout clears shared_browser, calls dm_client.reset_session_state(), and clears QR sessions
        api._douyin_qr_sessions["dy_old"] = {"created_at": 1.0, "expires_at": 9_999_999_999.0}
        req_holder["req"] = _FakeReq(username="admin", body={})
        r_out = await api.api_douyin_logout()
        assert r_out["status"] == "ok"
        assert dy_browser.logout_calls == 1
        assert dm_client.reset_calls == 1
        assert dm_client.self_nickname == ""
        assert dm_client.conv_cache == {}
        assert api._douyin_qr_sessions == {}

        # Also test fallback clearing when dm_client has no reset_session_state()
        legacy_dm = types.SimpleNamespace(
            self_uid="u2", self_nickname="n2", self_avatar="a2", conv_cache={"x": 1}
        )
        plugin.dm_client = legacy_dm  # type: ignore[assignment]
        await api.api_douyin_logout()
        assert legacy_dm.self_uid == ""
        assert legacy_dm.self_nickname == ""
        assert legacy_dm.self_avatar == ""
        assert legacy_dm.conv_cache == {}
        plugin.dm_client = dm_client

        # 4. api_douyin_cookie rejects expired cookie with explicit code & Chinese message
        req_holder["req"] = _FakeReq(username="admin", body={"cookie_str": "sessionid=EXPIRED_TOKEN"})
        r_exp = await api.api_douyin_cookie()
        assert r_exp["status"] == "ok"
        assert r_exp["data"]["ok"] is False
        assert r_exp["data"]["code"] == "cookie_expired_or_invalid"
        assert "过期" in r_exp["data"]["message"]
        assert "EXPIRED_TOKEN" not in json.dumps(r_exp, ensure_ascii=False)

        # 5. Offline cached + verified -> returns real nickname + verified=True + 当前账号 in message
        req_holder["req"] = _FakeReq(username="admin", body={"cookie_str": "sessionid=OFFLINE_VERIFIED"})
        r_ov = await api.api_douyin_cookie()
        assert r_ov["data"]["ok"] is True
        assert r_ov["data"]["cached_offline"] is True
        assert r_ov["data"]["account"]["nickname"] == "真实抖小号"
        assert r_ov["data"]["account"]["uid"] == "998877"
        assert r_ov["data"]["account"]["verified"] is True
        assert "当前账号：真实抖小号" in r_ov["data"]["message"]

        # Verify api_status reports verified=True and real nickname
        r_st_v = await api.api_status()
        dy_st_v = r_st_v["data"]["accounts"]["douyin"]
        assert dy_st_v["logged_in"] is True
        assert dy_st_v["verified"] is True
        assert dy_st_v["nickname"] == "真实抖小号"
        assert "已在线核验" in dy_st_v["status_text"]

        # 6. Offline cached + unverified -> honest empty nickname + verified=False (no fake nickname!)
        req_holder["req"] = _FakeReq(username="admin", body={"cookie_str": "sessionid=OFFLINE_UNVERIFIED"})
        r_ou = await api.api_douyin_cookie()
        assert r_ou["data"]["ok"] is True
        assert r_ou["data"]["cached_offline"] is True
        assert r_ou["data"]["account"]["nickname"] == ""
        assert r_ou["data"]["account"]["verified"] is False
        assert "暂未在线拉取到用户名" in r_ou["data"]["message"]

        # Verify api_status reports verified=False and empty nickname (no fake 已登录抖音小号!)
        r_st_u = await api.api_status()
        dy_st_u = r_st_u["data"]["accounts"]["douyin"]
        assert dy_st_u["logged_in"] is True
        assert dy_st_u["verified"] is False
        assert dy_st_u["nickname"] == ""
        assert "尚未在线核验用户名" in dy_st_u["status_text"]

        # 7. Online import without nickname -> honest empty nickname (no fake 已验证抖音账号!)
        req_holder["req"] = _FakeReq(username="admin", body={"cookie_str": "sessionid=ONLINE_NONICK"})
        r_on = await api.api_douyin_cookie()
        assert r_on["data"]["ok"] is True
        assert r_on["data"]["account"]["nickname"] == ""
        assert r_on["data"]["account"]["verified"] is False
        assert "已验证抖音账号" not in r_on["data"]["account"]["nickname"]
    finally:
        await store.close()
