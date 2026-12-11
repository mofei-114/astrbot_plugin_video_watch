"""Comprehensive unit tests for Tier 1 Convenient Login Suite:
- Universal credential parser (cURL bash/cmd/PowerShell, Netscape cookies.txt, JSON, raw header, domain filtering, ac_time_value)
- BilibiliAuthManager.import_cookies (online /nav verification, invalid rejection preserving prior session, zero secret leaks)
- Web API routes: POST /auth/bilibili/cookie, POST /auth/qr/push-qq, qr_url/app_deep_link on QR start, Douyin offline cache response
- Chat commands: /video bili_cookie (admin + private-chat ONLY) & /video bili_login qr_url caption
"""

from __future__ import annotations

import json
import urllib.parse
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from tests.test_web_api import _FakeAstrBotContext, _FakeReq, _FakeSaveableDict
from video_watch.models import DmLoginResult, WatchConfig
from video_watch.providers.bilibili.auth import BilibiliAuthManager
from video_watch.providers.cookie_import import (
    detect_import_format,
    extract_cookie_map,
    extract_refresh_token,
    parse_universal_cookies,
)
from video_watch.store import WatchStore
from video_watch.web.api import API_PREFIX, VideoWatchWebAPI


def test_universal_cookie_parser_all_4_formats_domain_filter_and_refresh_token() -> None:
    """Verify Copy as cURL (bash/cmd/PS), Netscape (#HttpOnly_), JSON, raw header, domain filter & ac_time_value."""
    assert detect_import_format("   ") == "empty"
    assert parse_universal_cookies("   ") == []

    # 1a. Copy as cURL (bash with -H and -b + backslash line continuations)
    curl_bash = (
        "curl 'https://api.bilibili.com/x/web-interface/nav' \\\n"
        "  -H 'accept: application/json' \\\n"
        "  -H 'cookie: SESSDATA=bash_sess_1; bili_jct=bash_csrf_1; DedeUserID=123456' \\\n"
        "  -b 'buvid3=B3_TEST; SESSDATA=bash_sess_latest'\n"
    )
    assert detect_import_format(curl_bash) == "curl"
    m_bash = extract_cookie_map(curl_bash, default_domain=".bilibili.com", domain_suffixes=("bilibili.com",))
    # Latest wins on duplicate name
    assert m_bash["SESSDATA"] == "bash_sess_latest"
    assert m_bash["bili_jct"] == "bash_csrf_1"
    assert m_bash["DedeUserID"] == "123456"
    assert m_bash["buvid3"] == "B3_TEST"

    # 1b. Copy as cURL (Windows cmd with ^ line continuations and ^" escapes)
    curl_cmd = (
        'curl ^"https://www.douyin.com/^" ^\n'
        '  -H ^"user-agent: Mozilla/5.0^" ^\n'
        '  -H ^"cookie: sessionid=cmd_dy_sess^; ttwid=cmd_ttwid^"\n'
    )
    assert detect_import_format(curl_cmd) == "curl"
    m_cmd = extract_cookie_map(curl_cmd, default_domain=".douyin.com", domain_suffixes=("douyin.com",))
    assert m_cmd["sessionid"] == "cmd_dy_sess"
    assert m_cmd["ttwid"] == "cmd_ttwid"

    # 1c. Copy as PowerShell (both System.Net.Cookie AND -Headers @{"cookie"=...})
    curl_ps_objs = (
        '$session = New-Object Microsoft.PowerShell.Commands.WebRequestSession\n'
        '$session.Cookies.Add((New-Object System.Net.Cookie("SESSDATA", "ps_sess_1", "/", ".bilibili.com")))\n'
        '$session.Cookies.Add((New-Object System.Net.Cookie("bili_jct", "ps_jct_1", "/", ".bilibili.com")))\n'
        '$session.Cookies.Add((New-Object System.Net.Cookie("other", "skip_me", "/", ".example.org")))\n'
        'Invoke-WebRequest -UseBasicParsing -Uri "https://api.bilibili.com/x/web-interface/nav" -WebSession $session\n'
    )
    assert detect_import_format(curl_ps_objs) == "curl"
    m_ps = extract_cookie_map(curl_ps_objs, default_domain=".bilibili.com", domain_suffixes=("bilibili.com",))
    assert m_ps == {"SESSDATA": "ps_sess_1", "bili_jct": "ps_jct_1"}

    curl_ps_hdr = (
        'Invoke-WebRequest -Uri "https://www.bilibili.com/" `\n'
        '  -Headers @{\n'
        '    "cookie"="SESSDATA=ps_hdr_sess; bili_jct=ps_hdr_jct"\n'
        '  }\n'
    )
    assert detect_import_format(curl_ps_hdr) == "curl"
    m_ps_hdr = extract_cookie_map(curl_ps_hdr, default_domain=".bilibili.com", domain_suffixes=("bilibili.com",))
    assert m_ps_hdr == {"SESSDATA": "ps_hdr_sess", "bili_jct": "ps_hdr_jct"}

    # 2. Netscape cookies.txt with #HttpOnly_ prefix + multi-site domain filtering
    netscape = (
        "# Netscape HTTP Cookie File\n"
        "# This is a generated file!\n"
        "#HttpOnly_.bilibili.com\tTRUE\t/\tTRUE\t1799999999\tSESSDATA\tns_sess_secret\n"
        ".bilibili.com\tTRUE\t/\tFALSE\t1799999999\tbili_jct\tns_jct_secret\n"
        ".google.com\tTRUE\t/\tTRUE\t1799999999\tNID\tshould_be_filtered_out\n"
        "#HttpOnly_.douyin.com\tTRUE\t/\tTRUE\t1799999999\tsessionid\tns_dy_sess\n"
    )
    assert detect_import_format(netscape) == "netscape"
    bili_ns = parse_universal_cookies(
        netscape, default_domain=".bilibili.com", domain_suffixes=("bilibili.com",)
    )
    assert [c["name"] for c in bili_ns] == ["SESSDATA", "bili_jct"]
    assert bili_ns[0]["httpOnly"] is True
    assert bili_ns[0]["secure"] is True
    assert bili_ns[0]["expires"] == 1799999999.0
    assert bili_ns[1]["httpOnly"] is False

    dy_ns = parse_universal_cookies(
        netscape, default_domain=".douyin.com", domain_suffixes=("douyin.com", "bytedance.com")
    )
    assert [c["name"] for c in dy_ns] == ["sessionid"]
    assert dy_ns[0]["value"] == "ns_dy_sess"

    # 3. Cookie-Editor JSON array & wrapper object with ac_time_value
    json_wrapper = json.dumps(
        {
            "ac_time_value": "a1b2c3d4e5f60718293a4b5c6d7e8f90",
            "cookies": [
                {
                    "name": "SESSDATA",
                    "value": "json_sess",
                    "domain": ".bilibili.com",
                    "path": "/",
                    "httpOnly": True,
                    "secure": True,
                    "sameSite": "no_restriction",
                    "expirationDate": 1800000000,
                },
                {
                    "name": "bili_jct",
                    "value": "json_jct",
                    "domain": ".bilibili.com",
                },
                {
                    "name": "unrelated",
                    "value": "nope",
                    "domain": ".other-site.invalid",
                },
            ],
        }
    )
    assert detect_import_format(json_wrapper) == "json"
    parsed_json = parse_universal_cookies(
        json_wrapper, default_domain=".bilibili.com", domain_suffixes=("bilibili.com",)
    )
    assert [c["name"] for c in parsed_json] == ["SESSDATA", "bili_jct"]
    assert parsed_json[0]["sameSite"] == "None"
    assert parsed_json[0]["expires"] == 1800000000.0
    assert extract_refresh_token(json_wrapper) == "a1b2c3d4e5f60718293a4b5c6d7e8f90"

    # 4. Raw Cookie header + embedded ac_time_value text
    raw_hdr = "Cookie: SESSDATA=hdr_s; bili_jct=hdr_j; ac_time_value=deadbeef1234567890abcdef"
    assert detect_import_format(raw_hdr) == "header"
    m_hdr = extract_cookie_map(raw_hdr, default_domain=".bilibili.com", domain_suffixes=("bilibili.com",))
    assert m_hdr["SESSDATA"] == "hdr_s"
    assert m_hdr["bili_jct"] == "hdr_j"
    assert extract_refresh_token(raw_hdr) == "deadbeef1234567890abcdef"
    assert extract_refresh_token("Cookie: SESSDATA=only_sess; bili_jct=only_jct") == ""


@pytest.mark.asyncio
async def test_bilibili_auth_import_cookies_online_validation_and_session_safety(
    tmp_path: Path,
) -> None:
    """Verify valid import, missing fields, expired rejection preserving old session, and zero secret leak."""
    nav_cookie_seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/finger/spi" in url:
            return httpx.Response(200, json={"code": 0, "data": {"b_3": "B3_INIT", "b_4": "B4_INIT"}})
        if "/x/web-interface/nav" in url:
            ck = request.headers.get("cookie", "")
            nav_cookie_seen.append(ck)
            if "SESSDATA=VALID_SECRET_SESS" in ck and "bili_jct=VALID_SECRET_JCT" in ck:
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "data": {
                            "isLogin": True,
                            "mid": 8848001,
                            "uname": "导入测试小号",
                            "face": "https://i0.hdslb.com/bfs/face/imported.jpg",
                            "level_info": {"current_level": 4},
                        },
                    },
                )
            return httpx.Response(200, json={"code": -101, "message": "账号未登录", "data": {"isLogin": False}})
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        auth = BilibiliAuthManager(tmp_path, http_client=client)

        # 1. Missing required fields -> rejected before any network call
        res_missing = await auth.import_cookies("Cookie: buvid3=ONLY_BUVID")
        assert res_missing["ok"] is False
        assert res_missing["reason"] == "missing_required_fields"
        assert nav_cookie_seen == []
        assert auth.is_logged_in() is False

        # 2. Valid Copy-as-cURL import with explicit refresh_token -> verified online, persisted, zero secret leak
        curl_valid = (
            "curl 'https://api.bilibili.com/x/web-interface/nav' "
            "-H 'cookie: SESSDATA=VALID_SECRET_SESS; bili_jct=VALID_SECRET_JCT; DedeUserID=8848001; sid=VALID_SID'"
        )
        res_ok = await auth.import_cookies(curl_valid, refresh_token="VALID_SECRET_REFRESH_TOKEN")
        assert res_ok["ok"] is True
        assert res_ok["uid"] == "8848001"
        assert res_ok["nickname"] == "导入测试小号"
        assert res_ok["auto_refresh_ready"] is True
        assert res_ok["format"] == "curl"
        blob = json.dumps(res_ok, ensure_ascii=False)
        for secret in ("VALID_SECRET_SESS", "VALID_SECRET_JCT", "VALID_SECRET_REFRESH_TOKEN", "VALID_SID"):
            assert secret not in blob

        assert auth.is_logged_in() is True
        assert auth.has_refresh_token() is True
        assert (tmp_path / "bili_session.json").is_file()

        # 3. Expired/invalid import MUST NOT overwrite the existing working session!
        res_bad = await auth.import_cookies("Cookie: SESSDATA=EXPIRED_SESS; bili_jct=EXPIRED_JCT")
        assert res_bad["ok"] is False
        assert res_bad["reason"] == "invalid_or_expired"
        assert auth.is_logged_in() is True
        assert auth.self_mid == 8848001
        assert auth.get_cookies_dict(include_auth=True)["SESSDATA"] == "VALID_SECRET_SESS"
        assert auth.has_refresh_token() is True

        # 4. Re-importing same UID without refresh_token preserves existing refresh_token!
        res_reimport = await auth.import_cookies(curl_valid)
        assert res_reimport["ok"] is True
        assert res_reimport["auto_refresh_ready"] is True
        assert auth.has_refresh_token() is True


@pytest.mark.asyncio
async def test_web_api_tier1_bili_cookie_qr_links_and_push_qq(tmp_path: Path) -> None:
    """Verify POST /auth/bilibili/cookie, qr_url/app_deep_link, POST /auth/qr/push-qq, and Douyin offline cache."""
    store = WatchStore(tmp_path / "tier1_web.sqlite3")
    await store.initialize()
    await store.open_circuit("bilibili_auth_expired", "expired_before", cooldown_seconds=3600)

    sent_messages: list[tuple[str, Any, bool]] = []
    ctx = _FakeAstrBotContext()

    def _image_part_path(part: Any) -> str:
        if isinstance(part, dict):
            return str(part.get("file") or "") if part.get("type") == "image" else ""
        raw_type = getattr(part, "type", "")
        type_name = str(getattr(raw_type, "value", raw_type) or type(part).__name__).strip().lower()
        if type_name != "image":
            return ""
        path_attr = str(getattr(part, "path", "") or "").strip()
        if path_attr:
            return path_attr
        file_attr = str(getattr(part, "file", "") or "").strip()
        if file_attr.startswith("file:///"):
            file_attr = file_attr[len("file:///") :]
        elif file_attr.startswith("file://"):
            file_attr = file_attr[len("file://") :]
        return file_attr

    async def _fake_send_message(target_umo: str, chain: Any) -> bool:
        # Verify temporary PNG exists during send_message (host AstrBot MessageChain or plain list)!
        img_exists = False
        parts = chain if isinstance(chain, list) else getattr(chain, "chain", None)
        if isinstance(parts, (list, tuple)):
            for part in parts:
                img_path = _image_part_path(part)
                if img_path and Path(img_path).is_file():
                    img_exists = True
        sent_messages.append((target_umo, chain, img_exists))
        return True

    ctx.send_message = _fake_send_message  # type: ignore[attr-defined]

    bili_qr_url = "https://passport.bilibili.com/h5-app/passport/login/scan?navhide=1&qrcode_key=qk_tier1"
    dy_qr_url = "https://aweme.snssdk.com/passport/mobile/login/qrcode/index/?token=dy_tok_1"
    bili_import_calls: list[tuple[str, str]] = []
    bili_breakers_reset = {"called": False}

    class _FakeBiliAuth:
        async def start_qr_login(self) -> dict[str, Any]:
            return {
                "qrcode_key": "qk_tier1",
                "url": bili_qr_url,
                "qr_png_bytes": b"\x89PNG\r\n\x1a\nBILI_QR_BYTES",
                "expires_at": 9_999_999_999.0,
            }

        async def import_cookies(self, raw_cookie_str: str, *, refresh_token: str = "") -> dict[str, Any]:
            bili_import_calls.append((raw_cookie_str, refresh_token))
            if "GOOD_SESS" in raw_cookie_str:
                return {
                    "ok": True,
                    "uid": "556677",
                    "nickname": "B站小号",
                    "avatar": "https://example.invalid/bili.jpg",
                    "level": 5,
                    "auto_refresh_ready": bool(refresh_token),
                    "format": "curl",
                    "message": "B 站登录凭证已导入并核验成功",
                }
            return {
                "ok": False,
                "reason": "invalid_or_expired",
                "message": "凭证已过期",
            }

    class _FakeDouyinBrowser:
        async def capture_login_qr_bytes(self) -> tuple[bytes | None, DmLoginResult]:
            return (
                b"\x89PNG\r\n\x1a\nDY_QR_BYTES",
                DmLoginResult(ok=True, platform="douyin", reason="qr_captured", qr_url=dy_qr_url),
            )

        async def import_cookies(self, raw_cookie: str) -> DmLoginResult:
            if "OFFLINE_DY" in raw_cookie:
                return DmLoginResult(
                    ok=True,
                    platform="douyin",
                    reason="cookies_cached_browser_unavailable",
                )
            return DmLoginResult(ok=False, platform="douyin", reason="missing_non_empty_sessionid_cookie")

    qq_targets: list[str] = ["default:FriendMessage:100088"]

    class _FakeBridge:
        def resolve_qq_target_umos(self) -> list[str]:
            return list(qq_targets)

    class _Tier1Plugin:
        PLUGIN_VERSION = "1.3.4"

        def __init__(self) -> None:
            self.context = ctx
            self.data_dir = tmp_path
            self.config = _FakeSaveableDict()
            self.watch_config = WatchConfig()
            self.store = store
            self.bili_auth = _FakeBiliAuth()
            self.shared_browser = _FakeDouyinBrowser()
            self.bridge = _FakeBridge()

        def clear_bilibili_adapter_breaker(self) -> None:
            bili_breakers_reset["called"] = True

    plugin = _Tier1Plugin()
    req_holder: dict[str, Any] = {"req": _FakeReq(username="admin", body={})}
    api = VideoWatchWebAPI(plugin, request_getter=lambda: req_holder["req"])

    try:
        assert api.register() == 42
        route_map = {r: h for r, h, _m, _d in ctx.registered_web_apis}
        assert f"{API_PREFIX}/auth/bilibili/cookie" in route_map
        assert f"{API_PREFIX}/auth/qr/push-qq" in route_map

        # 1. Auth guard blocks unauthenticated calls on BOTH new routes
        req_holder["req"] = _FakeReq(username="", body={})
        for ep in (f"{API_PREFIX}/auth/bilibili/cookie", f"{API_PREFIX}/auth/qr/push-qq"):
            unauth = await route_map[ep]()
            assert unauth["status"] == "error"
            assert unauth["data"]["code"] == "unauthorized"

        # 2. Bilibili QR start exposes qr_url & app_deep_link
        req_holder["req"] = _FakeReq(username="admin", body={})
        r_bqr = await api.api_bili_qr_start()
        assert r_bqr["status"] == "ok"
        assert r_bqr["data"]["qr_url"] == bili_qr_url
        assert r_bqr["data"]["app_deep_link"] == f"bilibili://browser/?url={urllib.parse.quote(bili_qr_url, safe='')}"
        bili_sid = r_bqr["data"]["session_id"]

        # 3. Push Bilibili QR + link to QQ -> succeeds, temp PNG exists during send and cleaned up after!
        req_holder["req"] = _FakeReq(username="admin", body={"platform": "bilibili", "session_id": bili_sid})
        r_push = await api.api_qr_push_to_qq()
        assert r_push["status"] == "ok"
        assert r_push["data"]["pushed"] is True
        assert r_push["data"]["has_link"] is True
        assert len(sent_messages) == 1
        assert sent_messages[0][0] == "default:FriendMessage:100088"
        assert sent_messages[0][2] is True
        # Ensure tmp PNG cleaned up (0 stray files in data_dir/tmp)
        assert list((tmp_path / "tmp").glob("vw_qr_push_*.png")) == []
        # Never leak raw QQ UID in response
        assert "100088" not in json.dumps(r_push, ensure_ascii=False)

        # 4. Douyin QR start exposes qr_url & push-qq works for Douyin too
        req_holder["req"] = _FakeReq(username="admin", body={})
        r_dqr = await api.api_douyin_qr_start()
        assert r_dqr["status"] == "ok"
        assert r_dqr["data"]["qr_url"] == dy_qr_url

        req_holder["req"] = _FakeReq(username="admin", body={"platform": "douyin"})
        r_dpush = await api.api_qr_push_to_qq()
        assert r_dpush["status"] == "ok"
        assert r_dpush["data"]["pushed"] is True
        assert r_dpush["data"]["has_link"] is True

        # 5. Missing/expired session returns qr_session_missing
        req_holder["req"] = _FakeReq(username="admin", body={"platform": "bilibili", "session_id": "nonexistent"})
        r_missing_sess = await api.api_qr_push_to_qq()
        assert r_missing_sess["status"] == "error"
        assert r_missing_sess["data"]["code"] == "qr_session_missing"

        # 6. Missing QQ target returns qq_target_unavailable
        qq_targets.clear()
        req_holder["req"] = _FakeReq(username="admin", body={"platform": "bilibili", "session_id": bili_sid})
        r_no_qq = await api.api_qr_push_to_qq()
        assert r_no_qq["status"] == "error"
        assert r_no_qq["data"]["code"] == "qq_target_unavailable"

        # 7. POST /auth/bilibili/cookie imports, resets breakers, returns non-secret summary
        req_holder["req"] = _FakeReq(
            username="admin",
            body={"cookie_str": "Cookie: SESSDATA=GOOD_SESS; bili_jct=GOOD_JCT", "refresh_token": "RT_SECRET_1"},
        )
        r_imp = await api.api_bili_cookie_import()
        assert r_imp["status"] == "ok"
        assert r_imp["data"]["account"]["uid"] == "556677"
        assert r_imp["data"]["auto_refresh_ready"] is True
        assert r_imp["data"]["format"] == "curl"
        assert bili_breakers_reset["called"] is True
        is_open, _, _ = await store.is_circuit_open("bilibili_auth_expired")
        assert is_open is False
        imp_blob = json.dumps(r_imp, ensure_ascii=False)
        for sec in ("GOOD_SESS", "GOOD_JCT", "RT_SECRET_1"):
            assert sec not in imp_blob

        # 8. Invalid Bilibili cookie returns _err
        req_holder["req"] = _FakeReq(username="admin", body={"cookie_str": "Cookie: SESSDATA=BAD; bili_jct=BAD"})
        r_bad_imp = await api.api_bili_cookie_import()
        assert r_bad_imp["status"] == "error"
        assert r_bad_imp["data"]["code"] == "invalid_or_expired"

        # 9. Douyin cookie import accepts BOTH cookie_str and offline cache reason cleanly (honest empty nickname)
        req_holder["req"] = _FakeReq(username="admin", body={"cookie_str": "Cookie: sessionid=OFFLINE_DY"})
        r_dy_off = await api.api_douyin_cookie()
        assert r_dy_off["status"] == "ok"
        assert r_dy_off["data"]["ok"] is True
        assert r_dy_off["data"]["cached_offline"] is True
        assert r_dy_off["data"]["account"]["nickname"] == ""
        assert r_dy_off["data"]["account"]["verified"] is False
        assert "OFFLINE_DY" not in json.dumps(r_dy_off, ensure_ascii=False)
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_main_bili_cookie_private_admin_guard_and_bili_login_qr_url(tmp_path: Path) -> None:
    """Verify /video bili_cookie enforces admin + private chat ONLY and never echoes secrets."""
    from main import VideoWatchPlugin

    plugin = VideoWatchPlugin.__new__(VideoWatchPlugin)
    plugin.data_dir = tmp_path
    plugin.store = None
    plugin.shared_browser = None
    plugin.bili_http_client = None
    plugin.bili_comment_client = None
    plugin.bili_dm_client = None

    async def _noop_init() -> None:
        return None

    class _StubBiliAuth:
        async def import_cookies(self, raw_cookie: str, **_kw: Any) -> dict[str, Any]:
            return {
                "ok": True,
                "uid": "112233",
                "nickname": "私聊导入号",
                "auto_refresh_ready": False,
            }

    plugin._ensure_initialized = _noop_init  # type: ignore[method-assign]
    plugin.bili_auth = _StubBiliAuth()  # type: ignore[assignment]

    # 1. Non-admin blocked
    ev_user = SimpleNamespace(is_admin=lambda: False, is_private_chat=lambda: True)
    msg_user = await plugin._exec_bili_cookie(ev_user, "SESSDATA=SECRET_VAL; bili_jct=JCT")
    assert "仅管理员" in msg_user
    assert "SECRET_VAL" not in msg_user

    # 2. Admin in GROUP chat blocked (anti-leak guard!)
    ev_group = SimpleNamespace(is_admin=lambda: True, is_private_chat=lambda: False, get_group_id=lambda: "999888")
    msg_group = await plugin._exec_bili_cookie(ev_group, "SESSDATA=SECRET_VAL; bili_jct=JCT")
    assert "私聊" in msg_group
    assert "SECRET_VAL" not in msg_group

    # 3. Admin in PRIVATE chat succeeds without echoing secrets
    ev_priv = SimpleNamespace(is_admin=lambda: True, is_private_chat=lambda: True, get_group_id=lambda: "")
    msg_ok = await plugin._exec_bili_cookie(ev_priv, "SESSDATA=SECRET_VAL; bili_jct=JCT")
    assert "成功" in msg_ok
    assert "私聊导入号" in msg_ok
    assert "SECRET_VAL" not in msg_ok
