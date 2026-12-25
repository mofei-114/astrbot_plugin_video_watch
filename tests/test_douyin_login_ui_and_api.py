"""Comprehensive tests for Douyin Mainstream Login, CDP Config Validation, and Dashboard UX.

Covers:
1. POST /auth/douyin/qr/start & GET /auth/douyin/qr/poll:
   - Desktop headed `manual_verify_required` keeps session alive and does NOT trip 120m circuit breaker;
     subsequent poll completing login resets stale circuits and returns logged_in.
   - Headless `headless_captcha` stops cleanly with honest credential import guidance and opens circuit.
   - Backward compatibility with legacy stubs lacking `allow_manual_verify` / `hydrate_chat` kwargs.
2. POST /auth/douyin/cookie:
   - Resets SQLite `browser_captcha` & `browser_login_wall` circuits + `shared_browser.clear_captcha()`.
   - Never touches `dm_client.ensure_chat_ready()` when Douyin DM adapter is disabled.
   - Honestly returns `dm_warning` & `captcha_triggered` when Douyin DM is enabled and fails/hits captcha,
     with zero raw secret echo.
3. POST /config (`browser.cdp_url`):
   - Strict loopback whitelist (`127.0.0.1` / `localhost` / `[::1]` + port `1..65535`) & SSRF rejection.
4. GET /status (`accounts.douyin`):
   - Exposes `effective_headless`, `cdp_mode`, `cdp_connected`, `captcha_remaining_s`, `http_watch_available`.
   - Merges SQLite `browser_captcha` remaining cooldown with snapshot.
5. Dashboard HTML / JS / CSS contracts:
   - Zero banned visible jargon (`Cookie`, `document.cookie`, `SESSDATA`, `UMO`, `provider_id`, etc.).
   - Zero duplicate HTML IDs, zero inline `on*=`, zero `target="_blank"`, zero `<11.5px` CSS fonts.
   - `API_ROUTES == 43`, `SETTINGS_SUBPAGES == 7`, `browser.cdp_url` wired, `node --check` passes.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from tests.test_web_api import _FakeAstrBotContext, _FakeReq, _FakeSaveableDict
from video_watch.models import DmLoginResult, WatchConfig
from video_watch.store import WatchStore
from video_watch.web.api import API_PREFIX, VideoWatchWebAPI

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
DASHBOARD_DIR = PLUGIN_ROOT / "views" / "dashboard"


def _make_plugin_and_api(
    tmp_path: Path,
    *,
    store: WatchStore,
    shared_browser: Any,
    dm_client: Any = None,
    douyin_dm_enabled: bool = False,
    watch_config: WatchConfig | None = None,
) -> tuple[Any, VideoWatchWebAPI, dict[str, Any]]:
    ctx = _FakeAstrBotContext()
    if douyin_dm_enabled:
        ctx.core_cfg["platform"] = [
            {"id": "douyin_main", "type": "douyin", "enable": True},
        ]
    else:
        ctx.core_cfg["platform"] = []

    class _PluginStub:
        PLUGIN_VERSION = "1.5.6"

        def __init__(self) -> None:
            self.context = ctx
            self.data_dir = tmp_path
            self.config = _FakeSaveableDict()
            self.watch_config = watch_config or WatchConfig()
            self.store = store
            self.shared_browser = shared_browser
            self.dm_client = dm_client
            self.bridge = None
            self.bili_auth = None

    plugin = _PluginStub()
    req_holder: dict[str, Any] = {"req": _FakeReq(username="admin", body={})}
    api = VideoWatchWebAPI(plugin, request_getter=lambda: req_holder["req"])
    return plugin, api, req_holder


@pytest.mark.asyncio
async def test_douyin_qr_manual_verify_required_preserves_session_and_no_circuit(
    tmp_path: Path,
) -> None:
    """Desktop headed `manual_verify_required` keeps session alive, opens NO circuit, and finishes on login."""
    store = WatchStore(tmp_path / "dy_manual_verify.sqlite3")
    await store.initialize()

    class _HeadedBrowserStub:
        def __init__(self) -> None:
            self.is_logged_in = False
            self.account_verified = False
            self.captcha_tripped = False
            self.clear_captcha_calls = 0
            self.start_kwargs: list[bool] = []
            self.poll_kwargs: list[bool] = []
            self.poll_phase = 0

        def status_snapshot(self) -> dict[str, Any]:
            return {
                "is_logged_in": self.is_logged_in,
                "account_verified": self.account_verified,
                "captcha_tripped": self.captcha_tripped,
                "effective_headless": False,
                "cdp_mode": False,
                "cdp_connected": False,
                "captcha_remaining_s": 0.0,
                "self_uid": "889900" if self.is_logged_in else "",
                "self_nickname": "桌面手验成功号" if self.is_logged_in else "",
                "self_avatar": "https://example.invalid/dy.jpg" if self.is_logged_in else "",
            }

        def clear_captcha(self) -> None:
            self.clear_captcha_calls += 1
            self.captcha_tripped = False

        async def capture_login_qr_bytes(
            self,
            *,
            allow_manual_verify: bool = False,
        ) -> tuple[bytes | None, DmLoginResult]:
            self.start_kwargs.append(allow_manual_verify)
            return (
                None,
                DmLoginResult(
                    ok=False,
                    platform="douyin",
                    reason="manual_verify_required",
                    effective_headless=False,
                    captcha_triggered=True,
                ),
            )

        async def poll_login_once(
            self,
            *,
            allow_manual_verify: bool = False,
        ) -> DmLoginResult:
            self.poll_kwargs.append(allow_manual_verify)
            self.poll_phase += 1
            if self.poll_phase == 1:
                return DmLoginResult(
                    ok=False,
                    platform="douyin",
                    reason="manual_verify_required",
                    effective_headless=False,
                    captcha_triggered=True,
                )
            self.is_logged_in = True
            self.account_verified = True
            return DmLoginResult(
                ok=True,
                platform="douyin",
                self_uid="889900",
                self_nickname="桌面手验成功号",
                avatar="https://example.invalid/dy.jpg",
                reason="logged_in",
                effective_headless=False,
            )

    class _DmSpy:
        def __init__(self) -> None:
            self.ensure_calls = 0

        async def ensure_chat_ready(self) -> None:
            self.ensure_calls += 1

    browser = _HeadedBrowserStub()
    dm_spy = _DmSpy()
    _, api, req_holder = _make_plugin_and_api(
        tmp_path,
        store=store,
        shared_browser=browser,
        dm_client=dm_spy,
        douyin_dm_enabled=False,
    )

    try:
        # 1. Start returns manual_verify_required with live session_id and ZERO circuit breaker!
        r_start = await api.api_douyin_qr_start()
        assert r_start["status"] == "ok"
        assert browser.start_kwargs == [True]
        assert r_start["data"]["status"] == "manual_verify_required"
        assert r_start["data"]["effective_headless"] is False
        assert r_start["data"]["captcha_triggered"] is True
        sid = r_start["data"]["session_id"]
        assert sid.startswith("dy_")
        assert sid in api._douyin_qr_sessions
        is_open, _, _ = await store.is_circuit_open("browser_captcha")
        assert is_open is False

        # 2. Poll #1 still waiting on user manual verification -> session preserved, NO circuit!
        req_holder["req"] = _FakeReq(username="admin", query={"session_id": sid})
        r_poll1 = await api.api_douyin_qr_poll()
        assert r_poll1["status"] == "ok"
        assert browser.poll_kwargs == [True]
        assert r_poll1["data"]["status"] == "manual_verify_required"
        assert r_poll1["data"]["session_id"] == sid
        assert sid in api._douyin_qr_sessions
        is_open_after_poll1, _, _ = await store.is_circuit_open("browser_captcha")
        assert is_open_after_poll1 is False

        # 3. Poll #2 user completes official verification & login -> logged_in, session closed, DM untouched!
        await store.open_circuit("browser_login_wall", "stale_wall", cooldown_seconds=3600)
        r_poll2 = await api.api_douyin_qr_poll()
        assert r_poll2["status"] == "ok"
        assert r_poll2["data"]["status"] == "logged_in"
        assert r_poll2["data"]["account"]["uid"] == "889900"
        assert r_poll2["data"]["account"]["nickname"] == "桌面手验成功号"
        assert r_poll2["data"]["dm_warning"] == ""
        assert r_poll2["data"]["captcha_triggered"] is False
        assert sid not in api._douyin_qr_sessions
        assert browser.clear_captcha_calls == 1
        assert dm_spy.ensure_calls == 0  # Douyin DM is disabled -> must NOT touch /chat!
        wall_open, _, _ = await store.is_circuit_open("browser_login_wall")
        assert wall_open is False
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_douyin_qr_headless_captcha_on_start_and_poll(tmp_path: Path) -> None:
    """Headless mode returns honest `headless_captcha` with credential import guidance and opens circuit."""
    store = WatchStore(tmp_path / "dy_headless_cap.sqlite3")
    await store.initialize()

    class _HeadlessBrowserStub:
        def __init__(self) -> None:
            self.start_mode = "headless_captcha"

        def status_snapshot(self) -> dict[str, Any]:
            return {
                "is_logged_in": False,
                "captcha_tripped": False,
                "effective_headless": True,
                "cdp_mode": False,
                "cdp_connected": False,
                "captcha_remaining_s": 0.0,
            }

        async def capture_login_qr_bytes(
            self,
            *,
            allow_manual_verify: bool = False,
        ) -> tuple[bytes | None, DmLoginResult]:
            assert allow_manual_verify is True
            if self.start_mode == "headless_captcha":
                return (
                    None,
                    DmLoginResult(
                        ok=False,
                        platform="douyin",
                        reason="headless_captcha",
                        effective_headless=True,
                        captcha_triggered=True,
                    ),
                )
            return (
                b"\x89PNG\r\n\x1a\nQR",
                DmLoginResult(ok=True, platform="douyin", reason="qr_captured", effective_headless=True),
            )

        async def poll_login_once(
            self,
            *,
            allow_manual_verify: bool = False,
        ) -> DmLoginResult:
            assert allow_manual_verify is True
            return DmLoginResult(
                ok=False,
                platform="douyin",
                reason="headless_captcha",
                effective_headless=True,
                captcha_triggered=True,
            )

    browser = _HeadlessBrowserStub()
    _, api, req_holder = _make_plugin_and_api(
        tmp_path,
        store=store,
        shared_browser=browser,
        watch_config=WatchConfig(browser_headless=True),
    )

    try:
        # 1. Start directly hits headless_captcha
        r_start = await api.api_douyin_qr_start()
        assert r_start["status"] == "ok"
        assert r_start["data"]["status"] == "headless_captcha"
        assert r_start["data"]["session_id"] == ""
        assert r_start["data"]["effective_headless"] is True
        assert r_start["data"]["captcha_triggered"] is True
        assert "凭证 / 文件导入" in r_start["data"]["message"]
        is_open, _, _ = await store.is_circuit_open("browser_captcha")
        assert is_open is True

        # 2. Poll hits headless_captcha after QR capture
        await store.reset_circuit("browser_captcha")
        browser.start_mode = "qr_ok"
        r_start2 = await api.api_douyin_qr_start()
        sid = r_start2["data"]["session_id"]
        assert sid in api._douyin_qr_sessions

        req_holder["req"] = _FakeReq(username="admin", query={"session_id": sid})
        r_poll = await api.api_douyin_qr_poll()
        assert r_poll["status"] == "ok"
        assert r_poll["data"]["status"] == "headless_captcha"
        assert r_poll["data"]["effective_headless"] is True
        assert sid not in api._douyin_qr_sessions
        is_open2, _, _ = await store.is_circuit_open("browser_captcha")
        assert is_open2 is True
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_douyin_qr_and_cookie_backward_compat_with_legacy_stubs(tmp_path: Path) -> None:
    """Legacy mocks without `allow_manual_verify` / `hydrate_chat` kwargs continue working with zero TypeError."""
    store = WatchStore(tmp_path / "dy_legacy_stub.sqlite3")
    await store.initialize()

    class _LegacyStub:
        def status_snapshot(self) -> dict[str, Any]:
            return {"is_logged_in": False, "captcha_tripped": False}

        async def capture_login_qr_bytes(self) -> tuple[bytes | None, DmLoginResult]:
            return b"\x89PNG\r\n\x1a\nLEGACY", DmLoginResult(ok=True, platform="douyin", reason="qr_captured")

        async def poll_login_once(self) -> DmLoginResult:
            return DmLoginResult(ok=False, platform="douyin", reason="waiting")

        async def import_cookies(self, raw_cookie: str) -> DmLoginResult:
            return DmLoginResult(ok=True, platform="douyin", self_uid="11", self_nickname="旧桩号", reason="cookies_imported")

    _, api, req_holder = _make_plugin_and_api(tmp_path, store=store, shared_browser=_LegacyStub())
    try:
        r_start = await api.api_douyin_qr_start()
        assert r_start["status"] == "ok"
        sid = r_start["data"]["session_id"]
        req_holder["req"] = _FakeReq(username="admin", query={"session_id": sid})
        r_poll = await api.api_douyin_qr_poll()
        assert r_poll["status"] == "ok"
        assert r_poll["data"]["status"] == "waiting"

        req_holder["req"] = _FakeReq(username="admin", body={"cookie_str": "sessionid=LEGACY_SECRET_999"})
        r_ck = await api.api_douyin_cookie()
        assert r_ck["status"] == "ok"
        assert r_ck["data"]["ok"] is True
        assert "LEGACY_SECRET_999" not in json.dumps(r_ck, ensure_ascii=False)
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_douyin_cookie_clears_circuits_skips_disabled_dm_and_reports_honest_dm_warning(
    tmp_path: Path,
) -> None:
    """Verify api_douyin_cookie resets SQLite breakers, skips /chat when DM off, and reports honest dm_warning."""
    store = WatchStore(tmp_path / "dy_cookie_honest.sqlite3")
    await store.initialize()

    class _CookieBrowserStub:
        def __init__(self) -> None:
            self.is_logged_in = False
            self.account_verified = False
            self.captcha_tripped = True
            self.clear_calls = 0
            self.hydrate_flags: list[bool] = []
            self.return_dm_warning = ""
            self.return_captcha_triggered = False

        def status_snapshot(self) -> dict[str, Any]:
            return {
                "is_logged_in": self.is_logged_in,
                "account_verified": self.account_verified,
                "captcha_tripped": self.captcha_tripped,
                "self_uid": "556677",
                "self_nickname": "导入验证号",
                "self_avatar": "",
            }

        def clear_captcha(self) -> None:
            self.clear_calls += 1
            self.captcha_tripped = False

        async def import_cookies(
            self,
            raw_cookie: str,
            *,
            hydrate_chat: bool = False,
        ) -> DmLoginResult:
            self.hydrate_flags.append(hydrate_chat)
            self.is_logged_in = True
            self.account_verified = True
            if self.return_captcha_triggered:
                self.captcha_tripped = True
            return DmLoginResult(
                ok=True,
                platform="douyin",
                self_uid="556677",
                self_nickname="导入验证号",
                reason="cookies_imported",
                dm_warning=self.return_dm_warning,
                captcha_triggered=self.return_captcha_triggered,
            )

    class _FailingDmClient:
        def __init__(self) -> None:
            self.calls = 0
            self.fail_exc: Exception | None = None

        async def ensure_chat_ready(self) -> None:
            self.calls += 1
            if self.fail_exc is not None:
                raise self.fail_exc

    # Case A: Douyin DM disabled -> clears BOTH SQLite circuits + memory captcha, NEVER calls ensure_chat_ready()!
    browser_a = _CookieBrowserStub()
    dm_a = _FailingDmClient()
    dm_a.fail_exc = RuntimeError("should_never_be_called")
    await store.open_circuit("browser_captcha", "old_captcha", cooldown_seconds=7200)
    await store.open_circuit("browser_login_wall", "old_wall", cooldown_seconds=3600)

    _, api_a, req_a = _make_plugin_and_api(
        tmp_path,
        store=store,
        shared_browser=browser_a,
        dm_client=dm_a,
        douyin_dm_enabled=False,
    )
    try:
        req_a["req"] = _FakeReq(username="admin", body={"cookie_str": "sessionid=TOP_SECRET_DY_A"})
        res_a = await api_a.api_douyin_cookie()
        assert res_a["status"] == "ok"
        assert res_a["data"]["ok"] is True
        assert res_a["data"]["dm_warning"] == ""
        assert res_a["data"]["captcha_triggered"] is False
        assert browser_a.hydrate_flags == [False]
        assert browser_a.clear_calls == 1
        assert browser_a.captcha_tripped is False
        assert dm_a.calls == 0
        cap_open, _, _ = await store.is_circuit_open("browser_captcha")
        wall_open, _, _ = await store.is_circuit_open("browser_login_wall")
        assert cap_open is False
        assert wall_open is False
        assert "TOP_SECRET_DY_A" not in json.dumps(res_a, ensure_ascii=False)

        # Case B: Douyin DM enabled + ensure_chat_ready raises captcha -> honest dm_warning + captcha_triggered=True!
        browser_b = _CookieBrowserStub()
        dm_b = _FailingDmClient()
        dm_b.fail_exc = RuntimeError("captcha challenge on /chat")
        await store.open_circuit("browser_captcha", "stale_cap", cooldown_seconds=7200)
        _, api_b, req_b = _make_plugin_and_api(
            tmp_path,
            store=store,
            shared_browser=browser_b,
            dm_client=dm_b,
            douyin_dm_enabled=True,
        )
        req_b["req"] = _FakeReq(username="admin", body={"cookie_str": "sessionid=TOP_SECRET_DY_B"})
        res_b = await api_b.api_douyin_cookie()
        assert res_b["status"] == "ok"
        assert res_b["data"]["ok"] is True
        assert browser_b.hydrate_flags == [True]
        assert dm_b.calls == 1
        assert res_b["data"]["captcha_triggered"] is True
        assert "安全验证" in res_b["data"]["dm_warning"]
        assert "TOP_SECRET_DY_B" not in json.dumps(res_b, ensure_ascii=False)

        # Case C: Douyin DM enabled + import_cookies itself hits fresh captcha during hydrate_chat -> preserved!
        browser_c = _CookieBrowserStub()
        browser_c.return_dm_warning = "私信页触发平台验证，已暂停私信"
        browser_c.return_captcha_triggered = True
        dm_c = _FailingDmClient()
        _, api_c, req_c = _make_plugin_and_api(
            tmp_path,
            store=store,
            shared_browser=browser_c,
            dm_client=dm_c,
            douyin_dm_enabled=True,
        )
        req_c["req"] = _FakeReq(username="admin", body={"cookie_str": "sessionid=TOP_SECRET_DY_C"})
        res_c = await api_c.api_douyin_cookie()
        assert res_c["status"] == "ok"
        assert res_c["data"]["ok"] is True
        assert browser_c.clear_calls == 0  # Do NOT wipe brand-new captcha triggered inside import_cookies!
        assert res_c["data"]["dm_warning"] == "私信页触发平台验证，已暂停私信"
        assert res_c["data"]["captcha_triggered"] is True
        assert "TOP_SECRET_DY_C" not in json.dumps(res_c, ensure_ascii=False)
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_config_cdp_url_loopback_whitelist_and_ssrf_rejection(tmp_path: Path) -> None:
    """Verify POST /config validates browser.cdp_url strictly to local loopback and blocks SSRF."""
    store = WatchStore(tmp_path / "dy_cdp_cfg.sqlite3")
    await store.initialize()
    plugin, api, req_holder = _make_plugin_and_api(tmp_path, store=store, shared_browser=None)

    try:
        assert api.register() == 44
        post_config = next(
            handler
            for route, handler, methods, _desc in plugin.context.registered_web_apis
            if route == f"{API_PREFIX}/config" and "POST" in methods
        )
        # Allowed loopback & empty values
        for raw, expected in (
            ("", ""),
            ("   ", ""),
            ("http://127.0.0.1:9222", "http://127.0.0.1:9222"),
            ("http://127.0.0.1:9222/", "http://127.0.0.1:9222"),
            ("http://localhost:9222", "http://localhost:9222"),
            ("http://[::1]:9222", "http://[::1]:9222"),
            ("ws://127.0.0.1:9222/devtools/browser/abc123", "ws://127.0.0.1:9222/devtools/browser/abc123"),
        ):
            req_holder["req"] = _FakeReq(username="admin", body={"browser": {"cdp_url": raw}})
            res = await post_config()
            assert res["status"] == "ok", f"Expected valid cdp_url {raw!r}, got {res}"
            assert res["data"]["config"]["browser"]["cdp_url"] == expected

        # Rejected SSRF / non-loopback / malformed URLs
        for bad_url in (
            "http://192.168.1.5:9222",
            "http://169.254.169.254:80",
            "http://0.0.0.0:9222",
            "http://evil.example:9222",
            "http://[::ffff:127.0.0.1]:9222",
            "https://127.0.0.1:9222",
            "file:///etc/passwd",
            "http://user:pass@127.0.0.1:9222",
            "http://127.0.0.1",
            "http://127.0.0.1:9222/arbitrary",
            "ws://127.0.0.1:9222/not-devtools",
            "http://127.0.0.1:9222?q=1",
            "http://127.0.0.1:9222#frag",
        ):
            req_holder["req"] = _FakeReq(username="admin", body={"browser": {"cdp_url": bad_url}})
            res = await post_config()
            assert res["status"] == "error", f"SSRF/invalid cdp_url {bad_url!r} MUST be rejected!"
            assert res["data"]["code"] == "invalid_argument"
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_api_status_exposes_douyin_mainstream_fields_and_merges_cooldown(
    tmp_path: Path,
) -> None:
    """Verify GET /status exposes all 5 new Douyin fields, merges SQLite cooldown, and keeps 43 routes."""
    store = WatchStore(tmp_path / "dy_status_mainstream.sqlite3")
    await store.initialize()
    await store.open_circuit("browser_captcha", "secsdk", cooldown_seconds=1800)

    class _StatusBrowserStub:
        def status_snapshot(self) -> dict[str, Any]:
            return {
                "is_logged_in": True,
                "account_verified": True,
                "captcha_tripped": False,  # Memory cleared, SQLite still open -> must merge!
                "effective_headless": True,
                "cdp_mode": True,
                "cdp_connected": True,
                "captcha_remaining_s": 120.0,
                "self_uid": "424242",
                "self_nickname": "接管测试号",
                "self_avatar": "",
            }

    _, api, _ = _make_plugin_and_api(
        tmp_path,
        store=store,
        shared_browser=_StatusBrowserStub(),
        watch_config=WatchConfig(browser_headless=True, browser_cdp_url="http://127.0.0.1:9222"),
    )

    try:
        assert api.register() == 44
        r_status = await api.api_status()
        assert r_status["status"] == "ok"
        dy = r_status["data"]["accounts"]["douyin"]
        assert dy["effective_headless"] is True
        assert dy["cdp_mode"] is True
        assert dy["cdp_connected"] is True
        assert dy["http_watch_available"] is True
        assert dy["captcha_tripped"] is True
        assert dy["captcha_remaining_s"] >= 1700
        assert "仅暂停抖音自动刷片与抖音私信" in dy["status_text"]
        assert "粘贴抖音链接看片" in dy["status_text"]
    finally:
        await store.close()


def test_dashboard_douyin_mainstream_ui_contracts_and_redlines() -> None:
    """Verify HTML/JS/CSS contracts: zero banned jargon, zero duplicate IDs, CDP control, QR UX, node --check."""
    html = (DASHBOARD_DIR / "index.html").read_text(encoding="utf-8")
    js = (DASHBOARD_DIR / "app.js").read_text(encoding="utf-8")
    css = (DASHBOARD_DIR / "styles.css").read_text(encoding="utf-8")

    # 1. Zero duplicate HTML element IDs
    ids = re.findall(r'\bid="([^"]+)"', html)
    dup_ids = {k: c for k, c in Counter(ids).items() if c > 1}
    assert dup_ids == {}, f"Duplicate HTML IDs detected: {dup_ids}"

    # 2. Strict BANNED_VISIBLE redline (including Cookie / document.cookie!)
    visible_html = re.sub(r"<[^>]+>", " ", html)
    for forbidden in (
        "SESSDATA",
        "bili_jct",
        "DedeUserID",
        "Cookie",
        "document.cookie",
        "provider_id",
        "UMO",
        "aweme_id",
        "bilibili_dm",
        "bilibili_share_mode",
    ):
        assert not re.search(forbidden, visible_html, re.IGNORECASE), (
            f"Forbidden visible text token found in index.html: {forbidden}"
        )

    # 3. Zero inline on*= handlers, zero target="_blank", zero external CDN URLs, zero <11.5px CSS fonts
    assert not re.search(r"\son[a-z]+\s*=", html, re.IGNORECASE)
    assert 'target="_blank"' not in html
    assert not re.search(r'(?:src|href)="https?://', html, re.IGNORECASE)
    assert re.findall(r"font-size:\s*(?:10(?:\.\d+)?|11(?:\.[0-4]\d*)?)px\b", css) == []

    # 4. SETTINGS_SUBPAGES == 7 & browser.cdp_url inside #settings-page-douyin-advanced
    subpages = re.findall(r'data-settings-pane="([^"]+)"', html)
    assert len(subpages) == 7
    m_dy_adv = re.search(r'<div id="settings-page-douyin-advanced"[\s\S]*?</form>', html)
    assert m_dy_adv is not None
    dy_adv_html = m_dy_adv.group(0)
    assert 'id="cfg-browser-cdp-url"' in dy_adv_html
    assert 'data-cfg="browser.cdp_url"' in dy_adv_html
    assert "--remote-debugging-port=9222" in dy_adv_html
    assert "复用真实浏览器环境" in dy_adv_html
    assert "复写真实浏览器环境" not in html

    # 4b. Regression guard: handleResetBreakers must ignore Event objects & never bind directly as listener
    assert 'typeof key === "string"' in js
    assert not re.search(r'addEventListener\(\s*"click"\s*,\s*handleResetBreakers\s*\)', js)

    # 5. Smart QR modal & transparent cooldown markers in HTML / JS / CSS
    for html_marker in (
        'id="dy-cdp-badge"',
        'id="dy-cooldown-strip"',
        'id="btn-dy-reset-cooldown"',
        'id="qr-headless-notice"',
        'id="qr-manual-verify-card"',
        'id="qr-import-httponly-tip"',
        "HttpOnly",
    ):
        assert html_marker in html, f"Missing HTML marker: {html_marker}"

    for js_marker in (
        'mode: "link"',
        "isDouyinEffectiveHeadless",
        "manual_verify_required",
        "headless_captcha",
        "dm_warning",
        "btn-dy-reset-cooldown",
        "dy-cdp-badge",
        "dy-cooldown-strip",
        "qr-headless-notice",
        "qr-manual-verify-card",
    ):
        assert js_marker in js, f"Missing JS marker: {js_marker}"

    for css_marker in (
        ".dy-cooldown-strip",
        ".qr-env-banner.is-headless",
        ".qr-manual-verify-card",
        ".qr-import-tip",
    ):
        assert css_marker in css, f"Missing CSS marker: {css_marker}"

    # 6. JS syntax verification via node --check
    node_bin = shutil.which("node")
    if node_bin:
        proc = subprocess.run(
            [node_bin, "--check", str(DASHBOARD_DIR / "app.js")],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"node --check failed: {proc.stderr}"
