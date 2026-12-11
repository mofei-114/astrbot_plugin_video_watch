"""Unit tests for Douyin core: http_fast, SharedBrowserManager, imapi_proto, and DouyinDmClient."""

from __future__ import annotations

import asyncio
import base64
import builtins
import io
import json
import os
import sys
import types
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from PIL import Image

from video_watch.models import DmLoginResult, MediaRef, WatchConfig
from video_watch.providers.base import BrowserUnavailableError, CaptchaError
from video_watch.providers.douyin.browser_xhr import BrowserXhrTransport
from video_watch.providers.douyin.dm_client import (
    DouyinDmClient,
    clean_conversation_title,
    match_conversation_title,
)
from video_watch.providers.douyin.http_fast import HttpFastTransport
from video_watch.providers.douyin.imapi_proto import (
    build_get_by_conversation_request,
    decode_get_by_conversation_response,
    decrypt_dm_image_bytes,
    encode_field_bytes,
    encode_field_string,
    encode_field_varint,
    parse_conv_request_body,
    parse_dm_message,
)
from video_watch.providers.douyin.shared_browser import (
    CAPTCHA_DOM_SELECTORS,
    FRIENDLY_BROWSER_NOT_FOUND_MSG,
    SharedBrowserManager,
    _extract_douyin_qr_payload,
    _import_patchright_async,
    _is_douyin_qrcode_response_url,
    _parse_douyin_profile_probe_json,
    _read_loopback_cdp_endpoint,
    _render_qr_url_png,
    _validate_loopback_cdp_url,
    build_browser_launch_candidates,
    extract_data_uri_png,
    launch_persistent_browser_context,
    parse_cookies,
)


@pytest.mark.asyncio
async def test_douyin_http_fast_slidesinfo_without_request_source_first() -> None:
    calls: list[str] = []
    aweme_id = "7582910482910482910"

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        calls.append(url)
        if "slidesinfo" in url:
            assert "request_source=200" not in url
            return httpx.Response(
                200,
                json={
                    "aweme_details": [
                        {
                            "aweme_id": aweme_id,
                            "desc": "测试抖音短视频 #猫猫",
                            "author": {"uid": "1001", "nickname": "测试作者"},
                            "statistics": {"digg_count": 42, "comment_count": 3},
                            "video": {
                                "duration": 12000,
                                "play_addr_lowbr": {
                                    "url_list": ["https://cdn.example.test/lowbr/playwm/?id=1"]
                                },
                            },
                        }
                    ]
                },
            )
        if "comment/list" in url:
            return httpx.Response(
                200,
                json={
                    "comments": [
                        {
                            "cid": "c1",
                            "text": "太可爱了",
                            "digg_count": 9,
                            "user": {"nickname": "路人甲"},
                        }
                    ]
                },
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        tr = HttpFastTransport(WatchConfig(), client=client)
        media = await tr.fetch_media(
            MediaRef(platform="douyin", raw_url=f"https://www.douyin.com/video/{aweme_id}", media_id=aweme_id)
        )
        assert media.platform == "douyin"
        assert media.media_id == aweme_id
        assert media.media_key == f"douyin:{aweme_id}"
        assert media.lowbr_video_urls == ["https://cdn.example.test/lowbr/play/?id=1"]
        assert len(media.comments) == 1 and media.comments[0].text == "太可爱了"
        assert len(calls) == 2


def test_imapi_proto_roundtrip_and_aes_gcm_image_decrypt() -> None:
    req = build_get_by_conversation_request("0:1:100:200", 987654321, limit=25)
    parsed = parse_conv_request_body(req)
    assert parsed == ("0:1:100:200", 987654321)

    # Encode a protobuf response with a video card + text message
    card_json = json.dumps(
        {
            "aweType": 800,
            "itemId": "7582910482910482910",
            "content_title": "猫咪打翻水杯",
            "content_name": "萌宠日常",
        },
        ensure_ascii=False,
    )
    msg_body = b"".join(
        (
            encode_field_string(1, "0:1:100:200"),
            encode_field_varint(3, 555001),
            encode_field_varint(4, 1_700_000_000_000_000),
            encode_field_varint(6, 8),
            encode_field_varint(7, 200),
            encode_field_string(8, card_json),
            encode_field_varint(11, 0),
        )
    )
    inner = encode_field_bytes(1, msg_body) + encode_field_varint(2, 12345) + encode_field_varint(3, 0)
    resp = encode_field_bytes(6, encode_field_bytes(301, inner))

    raw_msgs, next_ts, has_more = decode_get_by_conversation_response(resp)
    assert len(raw_msgs) == 1 and next_ts == 12345 and not has_more

    dm = parse_dm_message(raw_msgs[0], expected_conv_id="0:1:100:200", self_uid="100")
    assert dm is not None
    assert dm.platform == "douyin"
    assert dm.shared_platform == "douyin"
    assert dm.shared_media_id == "7582910482910482910"
    assert dm.shared_aweme_id == "7582910482910482910"
    assert "猫咪打翻水杯" in dm.text

    # AES-256-GCM decrypt check
    key = os.urandom(32)
    nonce = os.urandom(12)
    png_plain = b"\x89PNG\r\n\x1a\n" + b"payload"
    cipher = nonce + AESGCM(key).encrypt(nonce, png_plain, None)
    out_bytes, ext = decrypt_dm_image_bytes(cipher, key.hex())
    assert out_bytes == png_plain and ext == ".png"


class _FakeLocator:
    def __init__(self, png_bytes: bytes = b"\x89PNG\r\n\x1a\nfakeqr") -> None:
        self._png = png_bytes
        self.first = self

    async def count(self) -> int:
        return 1

    async def is_visible(self) -> bool:
        return True

    async def screenshot(self, path: str | None = None) -> bytes:
        if path:
            Path(path).write_bytes(self._png)
        return self._png


class _FakePage:
    def __init__(self, *, url: str = "https://www.douyin.com/chat") -> None:
        self.url = url
        self.closed = False
        self.eval_responses: list[Any] = []

    def is_closed(self) -> bool:
        return self.closed

    async def goto(self, url: str, **_kwargs: Any) -> None:
        self.url = url

    async def close(self) -> None:
        self.closed = True

    def locator(self, sel: str) -> _FakeLocator:
        if "captcha" in sel or "verify" in sel or "secsdk" in sel:
            loc = _FakeLocator(b"")
            loc.count = self._zero_count  # type: ignore[method-assign]
            return loc
        return _FakeLocator()

    async def _zero_count(self) -> int:
        return 0

    async def screenshot(self, path: str | None = None) -> bytes:
        data = b"\x89PNG\r\n\x1a\npageqr"
        if path:
            Path(path).write_bytes(data)
        return data

    async def evaluate(self, _script: str, *_args: Any) -> Any:
        if self.eval_responses:
            return self.eval_responses.pop(0)
        return {}


class _FakeContext:
    def __init__(self, cookies: list[dict[str, Any]]) -> None:
        self._cookies = list(cookies)
        self.pages: list[_FakePage] = []
        self.cleared = False

    async def cookies(self, _url: str = "") -> list[dict[str, Any]]:
        return list(self._cookies)

    async def add_cookies(self, items: list[dict[str, Any]]) -> None:
        self._cookies.extend(items)

    async def clear_cookies(self) -> None:
        self._cookies.clear()
        self.cleared = True

    async def new_page(self) -> _FakePage:
        p = _FakePage()
        self.pages.append(p)
        return p

    async def close(self) -> None:
        for p in self.pages:
            p.closed = True


@pytest.mark.asyncio
async def test_shared_browser_qr_bytes_and_logout(tmp_path: Path) -> None:
    cfg = WatchConfig(browser_user_data_dir=str(tmp_path / "profile"), browser_enabled=True)
    mgr = SharedBrowserManager(cfg)
    fake_ctx = _FakeContext(cookies=[])
    mgr._context = fake_ctx  # type: ignore[assignment]

    png, res = await mgr.capture_login_qr_bytes()
    assert res.ok and res.reason == "qr_captured"
    assert png is not None and png.startswith(b"\x89PNG")

    # Simulate user scanning -> sessionid cookie appears
    fake_ctx._cookies.append({"name": "sessionid", "value": "mock_session_val"})
    poll_res = await mgr.poll_login_once()
    assert poll_res.ok and poll_res.reason == "logged_in"
    assert mgr.is_logged_in is True

    # Logout must clear cookies and reset state
    await mgr.logout()
    assert fake_ctx.cleared is True
    assert mgr.is_logged_in is False
    assert mgr.self_uid == ""


@pytest.mark.asyncio
async def test_douyin_dm_list_recent_conversations_and_empty_uid_fail_closed(tmp_path: Path) -> None:
    cfg = WatchConfig(browser_user_data_dir=str(tmp_path / "profile"))
    mgr = SharedBrowserManager(cfg)
    fake_page = _FakePage(url="https://www.douyin.com/chat")
    fake_ctx = _FakeContext(cookies=[{"name": "sessionid", "value": "sess_ok"}])
    mgr._context = fake_ctx  # type: ignore[assignment]
    mgr._chat_page = fake_page  # type: ignore[assignment]

    client = DouyinDmClient(mgr, cfg)
    fake_page.eval_responses = [
        [
            {
                "title": "阿明\n12:30\n2",
                "subtitle": "这个视频太好笑了",
                "full_text": "阿明\n这个视频太好笑了\n12:30",
                "avatar": "https://img.example.test/a.jpg",
            },
            {
                "title": "阿明\n12:30",
                "subtitle": "重复条目应去重",
                "full_text": "阿明",
                "avatar": "",
            },
            {
                "title": "小红",
                "subtitle": "",
                "full_text": "小红\n刚刚发了条语音\n昨天",
                "avatar": "https://img.example.test/b.jpg",
            },
        ]
    ]
    contacts = await client.list_recent_conversations(limit=10)
    assert len(contacts) == 2
    assert contacts[0].platform == "douyin"
    assert contacts[0].nickname == "阿明"
    assert contacts[0].avatar == "https://img.example.test/a.jpg"
    assert contacts[0].subtitle == "这个视频太好笑了"
    assert contacts[1].nickname == "小红" and contacts[1].subtitle == "刚刚发了条语音"

    # Fail-closed guard when self_uid stays empty during poll_conversation
    client.conv_cache["阿明"] = ("0:1:100:200", 123456)
    msg_body = (
        encode_field_string(1, "0:1:100:200")
        + encode_field_varint(3, 999)
        + encode_field_varint(4, 1_700_000_000_000_000)
        + encode_field_varint(6, 7)
        + encode_field_varint(7, 200)
        + encode_field_string(8, '{"text":"hello"}')
    )
    resp_proto = encode_field_bytes(6, encode_field_bytes(301, encode_field_bytes(1, msg_body)))
    resp_b64 = base64.b64encode(resp_proto).decode("ascii")

    @asynccontextmanager
    async def _fast_chat_tab(ensure_url: bool = True):
        yield fake_page

    mgr.chat_tab = _fast_chat_tab  # type: ignore[method-assign]

    async def _empty_self(_page: Any) -> tuple[str, str]:
        return "", ""

    mgr._read_self_user_info = _empty_self  # type: ignore[method-assign]
    fake_page.eval_responses = [resp_b64, {}]
    # Use very short self_uid hydration wait via monkeypatched method
    async def _fast_hydrate(page: Any, **_kw: Any) -> tuple[str, str]:
        return "", ""

    client._hydrate_self_user_info_locked = _fast_hydrate  # type: ignore[method-assign]
    polled = await client.poll_conversation("阿明", decrypt_images=False)
    assert polled == []

    assert clean_conversation_title("小明\n昨天\n3+") == "小明"
    assert match_conversation_title(["大明", "小明\n10:00"], "小明") == 1


# ---------------------------------------------------------------------------
# Multi-channel browser fallback, auto-headless, lock cleanup & fast QR tests
# ---------------------------------------------------------------------------


def test_build_browser_launch_candidates_order_and_dedup() -> None:
    win_env = {
        "ProgramFiles": r"C:\Program Files",
        "ProgramFiles(x86)": r"C:\Program Files (x86)",
        "LOCALAPPDATA": r"C:\Users\tester\AppData\Local",
    }
    chrome_exe = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
    edge_exe = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
    existing = {chrome_exe.lower(), edge_exe.lower()}

    cands_edge = build_browser_launch_candidates(
        "msedge",
        platform_name="win32",
        env=win_env,
        exists_fn=lambda p: p.lower() in existing,
        which_fn=lambda _cmd: None,
    )
    assert cands_edge[0].channel == "msedge" and cands_edge[0].executable_path is None
    assert cands_edge[1].executable_path == edge_exe and cands_edge[1].channel is None
    assert cands_edge[2].channel == "chrome" and cands_edge[2].executable_path is None
    assert cands_edge[3].executable_path == chrome_exe and cands_edge[3].channel is None
    assert cands_edge[4].label == "chromium-bundled"
    assert cands_edge[4].channel is None and cands_edge[4].executable_path is None
    assert cands_edge[5].channel == "chromium"
    # Deduplicated: no duplicate (channel, executable_path)
    keys = [(c.channel, (c.executable_path or "").lower()) for c in cands_edge]
    assert len(keys) == len(set(keys))

    # preferred == "chromium" MUST try omitting `channel` (bundled) FIRST, then channel="chromium"
    cands_chr = build_browser_launch_candidates(
        "chromium",
        platform_name="win32",
        env=win_env,
        exists_fn=lambda _p: False,
        which_fn=lambda _cmd: None,
    )
    assert cands_chr[0].label == "chromium-bundled"
    assert cands_chr[0].channel is None and cands_chr[0].executable_path is None
    assert cands_chr[1].channel == "chromium"

    # Linux `which` + auto order
    cands_linux = build_browser_launch_candidates(
        "auto",
        platform_name="linux",
        env={},
        exists_fn=lambda p: p == "/usr/bin/google-chrome-stable",
        which_fn=lambda cmd: "/usr/bin/google-chrome-stable" if cmd == "google-chrome-stable" else None,
    )
    assert cands_linux[0].channel == "msedge"
    assert cands_linux[1].channel == "chrome"
    assert any(c.executable_path == "/usr/bin/google-chrome-stable" for c in cands_linux)
    assert any(c.label == "chromium-bundled" and c.channel is None for c in cands_linux)


def _make_fake_playwright_factory(launch_fn: Any) -> Any:
    class _FakeChromium:
        async def launch_persistent_context(self, **kwargs: Any) -> Any:
            return await launch_fn(**kwargs)

    class _FakePw:
        chromium = _FakeChromium()

    class _FakePwMgr:
        async def __aenter__(self) -> _FakePw:
            return _FakePw()

        async def __aexit__(self, *_a: Any) -> None:
            return None

    return lambda: _FakePwMgr()


@pytest.mark.asyncio
async def test_shared_browser_fallback_chain_and_friendly_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict[str, Any]] = []
    fake_ctx = _FakeContext(cookies=[])

    async def _launch_msedge_missing_chrome_ok(**kwargs: Any) -> Any:
        calls.append(dict(kwargs))
        if kwargs.get("channel") == "msedge":
            raise RuntimeError(
                "BrowserType.launch_persistent_context: Chromium distribution 'msedge' is not found at "
                r"C:\Users\Administrator\AppData\Local\Microsoft\Edge\Application\msedge.exe"
            )
        if kwargs.get("channel") == "chrome":
            return fake_ctx
        raise RuntimeError("Executable doesn't exist")

    monkeypatch.setattr(
        "video_watch.providers.douyin.shared_browser.detect_browser_executables",
        lambda *_a, **_kw: [],
    )
    cfg = WatchConfig(
        browser_user_data_dir=str(tmp_path / "profile"),
        browser_channel="msedge",
        browser_headless=True,
    )
    mgr = SharedBrowserManager(
        cfg, playwright_factory=_make_fake_playwright_factory(_launch_msedge_missing_chrome_ok)
    )
    status = await mgr.health_check()
    assert status.ok is True
    assert mgr.active_browser_channel == "chrome"
    assert status.details["active_browser_channel"] == "chrome"
    assert calls[0]["channel"] == "msedge" and calls[0]["timeout"] == 12_000
    assert calls[1]["channel"] == "chrome"
    await mgr.close()

    # Now fail ALL candidates with missing errors -> concise friendly Chinese error, no path dump!
    async def _launch_all_missing(**kwargs: Any) -> Any:
        raise RuntimeError(
            "BrowserType.launch_persistent_context: Chromium distribution 'msedge' is not found at "
            r"C:\Users\Administrator\AppData\Local\Microsoft\Edge\Application\msedge.exe"
        )

    mgr2 = SharedBrowserManager(
        cfg, playwright_factory=_make_fake_playwright_factory(_launch_all_missing)
    )
    with pytest.raises(BrowserUnavailableError) as exc_info:
        async with mgr2.temp_tab():
            pass
    msg = str(exc_info.value)
    assert msg == FRIENDLY_BROWSER_NOT_FOUND_MSG
    assert "应急导入" in msg
    assert "Administrator" not in msg


@pytest.mark.asyncio
async def test_browser_xhr_chromium_omitted_channel_and_timeout_kwarg_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict[str, Any]] = []
    fake_ctx = _FakeContext(cookies=[])

    # Explicit signature without `timeout` to verify TypeError fallback for fake/mock tests
    class _StrictChromium:
        async def launch_persistent_context(
            self,
            *,
            user_data_dir: str,
            headless: bool = False,
            locale: str = "zh-CN",
            viewport: dict[str, int] | None = None,
            args: list[str] | None = None,
            channel: str | None = None,
            executable_path: str | None = None,
        ) -> Any:
            calls.append(
                {
                    "user_data_dir": user_data_dir,
                    "headless": headless,
                    "channel": channel,
                    "executable_path": executable_path,
                }
            )
            return fake_ctx

    class _StrictPwMgr:
        async def __aenter__(self) -> Any:
            return types.SimpleNamespace(chromium=_StrictChromium())

        async def __aexit__(self, *_a: Any) -> None:
            return None

    monkeypatch.setattr(
        "video_watch.providers.douyin.shared_browser.detect_browser_executables",
        lambda *_a, **_kw: [],
    )
    cfg = WatchConfig(
        browser_user_data_dir=str(tmp_path / "profile_xhr"),
        browser_channel="chromium",
        browser_headless=True,
    )
    tr = BrowserXhrTransport(cfg, playwright_factory=lambda: _StrictPwMgr())
    health = await tr.health_check()
    assert health.ok is True
    assert tr.active_browser_channel == "chromium-bundled"
    assert health.details["active_browser_channel"] == "chromium-bundled"
    # First attempt omitted `channel` completely!
    assert calls[0]["channel"] is None and calls[0]["executable_path"] is None
    await tr.close()


@pytest.mark.asyncio
async def test_browser_auto_headless_and_stale_profile_lock_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile_dir = tmp_path / "isolated_profile"
    profile_dir.mkdir(parents=True, exist_ok=True)
    for fname in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
        (profile_dir / fname).write_text("stale", encoding="utf-8")

    fake_ctx = _FakeContext(cookies=[])
    seen_calls: list[dict[str, Any]] = []

    async def _launch_with_display_then_lock(**kwargs: Any) -> Any:
        seen_calls.append(dict(kwargs))
        if len(seen_calls) == 1:
            assert kwargs["headless"] is False
            raise RuntimeError("Missing X server or $DISPLAY (ozone platform failed)")
        if len(seen_calls) == 2:
            assert kwargs["headless"] is True
            raise RuntimeError("ProcessSingleton: Profile appears to be in use by another Chromium process")
        return fake_ctx

    pw = types.SimpleNamespace(
        chromium=types.SimpleNamespace(launch_persistent_context=_launch_with_display_then_lock)
    )
    monkeypatch.setattr(
        "video_watch.providers.douyin.shared_browser.detect_browser_executables",
        lambda *_a, **_kw: [],
    )

    ctx, active_ch, eff_headless = await launch_persistent_browser_context(
        pw,
        profile_dir=profile_dir,
        preferred_channel="msedge",
        headless=False,
        platform_name="linux",
        env={"DISPLAY": ":99"},
    )
    assert ctx is fake_ctx
    assert active_ch == "msedge"
    assert eff_headless is True
    assert len(seen_calls) == 3
    for fname in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
        assert not (profile_dir / fname).exists()

    # Linux with NO DISPLAY and NO WAYLAND_DISPLAY switches headless=True BEFORE first launch!
    pre_headless_calls: list[bool] = []

    async def _launch_check_pre_headless(**kwargs: Any) -> Any:
        pre_headless_calls.append(bool(kwargs["headless"]))
        return fake_ctx

    pw2 = types.SimpleNamespace(
        chromium=types.SimpleNamespace(launch_persistent_context=_launch_check_pre_headless)
    )
    _ctx2, _ch2, eff2 = await launch_persistent_browser_context(
        pw2,
        profile_dir=profile_dir,
        preferred_channel="msedge",
        headless=False,
        platform_name="linux",
        env={},
    )
    assert pre_headless_calls == [True]
    assert eff2 is True


@pytest.mark.asyncio
async def test_douyin_qr_direct_base64_fastpath_and_captcha_selector_tightening(
    tmp_path: Path,
) -> None:
    # 1. Verify SMS verify-code selector is NOT in CAPTCHA_DOM_SELECTORS
    assert 'div[class*="verify"]' not in CAPTCHA_DOM_SELECTORS
    assert 'div[class*="secsdk"]' in CAPTCHA_DOM_SELECTORS

    # 2. Build a real >500B JPEG data URI and verify instant Pillow conversion to PNG
    img = Image.new("RGB", (240, 240), (250, 250, 250))
    for x in range(0, 240, 6):
        for y in range(0, 240, 6):
            if (x * 7 + y * 13) % 11 < 5:
                img.putpixel((x, y), (15, 15, 15))
    jpg_buf = io.BytesIO()
    img.save(jpg_buf, format="JPEG", quality=90)
    jpg_bytes = jpg_buf.getvalue()
    assert len(jpg_bytes) > 500
    jpg_data_uri = "data:image/jpeg;base64," + base64.b64encode(jpg_bytes).decode("ascii")

    converted = extract_data_uri_png(jpg_data_uri)
    assert converted is not None and converted.startswith(b"\x89PNG\r\n\x1a\n")
    # Tiny <=500B data URI must be rejected by fast-path
    tiny_uri = "data:image/png;base64," + base64.b64encode(b"\x89PNG\r\n\x1a\ntiny").decode("ascii")
    assert extract_data_uri_png(tiny_uri) is None

    # 3. End-to-end _capture_qr_core_locked fast-path: MUST NOT call target.screenshot()
    screenshot_called = {"count": 0}

    class _DataUriImgLocator:
        def __init__(self, src: str) -> None:
            self._src = src
            self.first = self

        async def count(self) -> int:
            return 1

        async def is_visible(self) -> bool:
            return True

        async def get_attribute(self, name: str, timeout: int = 1500) -> str | None:
            return self._src if name == "src" else None

        async def screenshot(self, **_kw: Any) -> bytes:
            screenshot_called["count"] += 1
            return b"\x89PNG\r\n\x1a\nfallback"

    class _EmptyLoc:
        first: Any

        def __init__(self) -> None:
            self.first = self

        async def count(self) -> int:
            return 0

        async def is_visible(self) -> bool:
            return False

    class _FastQrPage(_FakePage):
        def locator(self, sel: str) -> Any:
            if sel == 'img[alt*="二维码"]':
                return _DataUriImgLocator(jpg_data_uri)
            return _EmptyLoc()

    class _FastQrCtx(_FakeContext):
        async def new_page(self) -> Any:
            p = _FastQrPage(url="https://www.douyin.com/")
            self.pages.append(p)
            return p

    cfg = WatchConfig(browser_user_data_dir=str(tmp_path / "profile_qr"), browser_enabled=True)
    mgr = SharedBrowserManager(cfg)
    mgr._context = _FastQrCtx(cookies=[])  # type: ignore[assignment]

    png_bytes, res = await mgr.capture_login_qr_bytes()
    assert res.ok and res.reason == "qr_captured"
    assert png_bytes is not None and png_bytes.startswith(b"\x89PNG\r\n\x1a\n")
    assert screenshot_called["count"] == 0


@pytest.mark.asyncio
async def test_douyin_qr_lock_busy_timeout_and_tab_cleanup_on_error(tmp_path: Path) -> None:
    cfg = WatchConfig(browser_user_data_dir=str(tmp_path / "profile_busy"), browser_enabled=True)
    mgr = SharedBrowserManager(cfg)
    mgr._qr_lock_timeout_s = 0.05

    # 1. Busy lock raises concise Chinese BrowserUnavailableError immediately after timeout
    await mgr.lock.acquire()
    try:
        with pytest.raises(BrowserUnavailableError) as exc_info:
            await mgr.capture_login_qr_bytes()
        assert "正忙" in str(exc_info.value)
    finally:
        mgr.lock.release()

    # 2. Captcha/error inside _capture_qr_core_locked MUST close leaked _login_page
    created_pages: list[Any] = []

    class _CaptchaQrPage(_FakePage):
        def locator(self, sel: str) -> Any:
            if "secsdk" in sel:
                return _FakeLocator(b"")
            loc = _FakeLocator(b"")
            loc.count = self._zero_count  # type: ignore[method-assign]
            return loc

    class _CaptchaCtx(_FakeContext):
        async def new_page(self) -> Any:
            p = _CaptchaQrPage(url="https://www.douyin.com/")
            created_pages.append(p)
            return p

    mgr._context = _CaptchaCtx(cookies=[])  # type: ignore[assignment]
    with pytest.raises(CaptchaError):
        await mgr.capture_login_qr_bytes()
    assert len(created_pages) == 1
    assert created_pages[0].closed is True
    assert mgr._login_page is None


@pytest.mark.asyncio
async def test_douyin_qr_proactive_click_chat_fallback_and_oversized_downscale(
    tmp_path: Path,
) -> None:
    # Build an oversized (>250KB) noisy 1280x800 PNG to trigger full-page downscale to max_width=640
    noisy = Image.frombytes("RGB", (1280, 800), os.urandom(1280 * 800 * 3))
    big_buf = io.BytesIO()
    noisy.save(big_buf, format="PNG")
    big_png = big_buf.getvalue()
    assert len(big_png) > 250 * 1024

    visited_urls: list[str] = []
    clicked_selectors: list[str] = []

    class _ClickLoc:
        def __init__(self, sel: str, visible: bool) -> None:
            self._sel = sel
            self._visible = visible
            self.first = self

        async def count(self) -> int:
            return 1 if self._visible else 0

        async def is_visible(self) -> bool:
            return self._visible

        async def click(self, timeout: int = 1200) -> None:
            clicked_selectors.append(self._sel)

    class _FallbackQrPage(_FakePage):
        async def goto(self, url: str, **_kwargs: Any) -> None:
            self.url = url
            visited_urls.append(url)

        def locator(self, sel: str) -> Any:
            if sel in ('button:has-text("登录")', 'text="扫码登录"'):
                return _ClickLoc(sel, visible=True)
            return _ClickLoc(sel, visible=False)

        async def screenshot(self, path: str | None = None, **_kwargs: Any) -> bytes:
            if path:
                Path(path).write_bytes(big_png)
            return big_png

    class _FallbackCtx(_FakeContext):
        async def new_page(self) -> Any:
            p = _FallbackQrPage(url="https://www.douyin.com/")
            self.pages.append(p)
            return p

    cfg = WatchConfig(browser_user_data_dir=str(tmp_path / "profile_fb"), browser_enabled=True)
    mgr = SharedBrowserManager(cfg)
    mgr._context = _FallbackCtx(cookies=[])  # type: ignore[assignment]
    mgr._qr_login_trigger_delay_s = 0.02
    mgr._qr_chat_fallback_delay_s = 0.05
    mgr._qr_capture_budget_s = 0.12
    mgr._qr_poll_interval_s = 0.02

    png_bytes, res = await mgr.capture_login_qr_bytes()
    assert res.ok and res.reason == "qr_captured"
    assert png_bytes is not None and png_bytes.startswith(b"\x89PNG\r\n\x1a\n")
    assert 'button:has-text("登录")' in clicked_selectors
    assert 'text="扫码登录"' in clicked_selectors
    assert "https://www.douyin.com/" in visited_urls
    assert "https://www.douyin.com/chat" in visited_urls
    with Image.open(io.BytesIO(png_bytes)) as out_img:
        assert out_img.width == 640


def test_import_patchright_async_playwright_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    sentinel = object()
    real_import = builtins.__import__

    def _fake_import_pw_fallback(name: str, *args: Any, **kwargs: Any) -> Any:
        if name.startswith("patchright"):
            raise ImportError("no patchright")
        if name == "playwright.async_api":
            return types.SimpleNamespace(async_playwright=sentinel)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _fake_import_pw_fallback)
    assert _import_patchright_async() is sentinel

    def _fake_import_none(name: str, *args: Any, **kwargs: Any) -> Any:
        if name.startswith("patchright") or name.startswith("playwright"):
            raise ImportError("missing both")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _fake_import_none)
    with pytest.raises(BrowserUnavailableError) as exc_info:
        _import_patchright_async()
    assert "应急导入" in str(exc_info.value)
    assert sys.modules is not None


# ---------------------------------------------------------------------------
# Tier 1 Login: /get_qrcode interception, universal parser & offline cache
# ---------------------------------------------------------------------------


def _make_valid_qr_png_bytes() -> bytes:
    img = Image.new("RGB", (200, 200), (255, 255, 255))
    for x in range(0, 200, 5):
        for y in range(0, 200, 5):
            if (x * 11 + y * 7) % 9 < 4:
                img.putpixel((x, y), (10, 10, 10))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    raw = buf.getvalue()
    assert len(raw) > 500
    return raw


def test_dm_login_result_qr_url_and_payload_helpers() -> None:
    empty_res = DmLoginResult(ok=True, platform="douyin")
    assert empty_res.qr_url == ""
    assert empty_res.to_dict()["qr_url"] == ""

    pop_res = DmLoginResult(
        ok=True,
        platform="douyin",
        reason="qr_captured",
        qr_url="https://aweme.snssdk.com/mock/qr?token=abc",
    )
    assert pop_res.to_dict()["qr_url"] == "https://aweme.snssdk.com/mock/qr?token=abc"

    # Endpoint URL matcher accepts get_qrcode / passport qrcode and rejects check_qrconnect
    assert _is_douyin_qrcode_response_url("https://sso.douyin.com/get_qrcode/?aid=6383")
    assert _is_douyin_qrcode_response_url("https://passport.douyin.com/web/get_qrcode/")
    assert not _is_douyin_qrcode_response_url("https://sso.douyin.com/check_qrconnect/?token=123")
    assert not _is_douyin_qrcode_response_url("https://www.douyin.com/aweme/v1/web/feed/")

    # Tiny PNG rejected while valid raw base64 PNG + URL extracted
    valid_png = _make_valid_qr_png_bytes()
    url, png = _extract_douyin_qr_payload(
        {
            "error_code": 0,
            "data": {
                "qrcode_index_url": "https://aweme.snssdk.com/qr/index?token=tok1",
                "qrcode": base64.b64encode(valid_png).decode("ascii"),
            },
        }
    )
    assert url == "https://aweme.snssdk.com/qr/index?token=tok1"
    assert png is not None and png.startswith(b"\x89PNG\r\n\x1a\n")

    url2, png2 = _extract_douyin_qr_payload(
        {
            "data": {
                "app_url": "snssdk1128://qrcode/confirm?token=tok2",
                "qrcode": base64.b64encode(b"\x89PNG\r\n\x1a\ntiny").decode("ascii"),
            }
        }
    )
    assert url2 == "snssdk1128://qrcode/confirm?token=tok2"
    assert png2 is None

    assert _render_qr_url_png("") is None
    rendered = _render_qr_url_png("https://aweme.snssdk.com/qr/index?token=tok_synth")
    assert rendered is not None and rendered.startswith(b"\x89PNG\r\n\x1a\n")


@pytest.mark.asyncio
async def test_douyin_qr_response_interception_fastpath_and_listener_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    valid_png = _make_valid_qr_png_bytes()
    expected_url = "https://aweme.snssdk.com/passport/qr?token=fake_tok_1"
    screenshot_calls = {"count": 0}
    listener_events: list[str] = []

    class _FakeResponse:
        def __init__(self, url: str, payload: dict[str, Any], status: int = 200) -> None:
            self.url = url
            self.status = status
            self._payload = payload

        async def json(self) -> dict[str, Any]:
            return self._payload

    class _InterceptPage(_FakePage):
        def __init__(self, responses: list[_FakeResponse]) -> None:
            super().__init__(url="https://www.douyin.com/")
            self._responses = list(responses)
            self._handlers: dict[str, list[Any]] = {}

        def on(self, event: str, handler: Any) -> None:
            listener_events.append(f"on:{event}")
            self._handlers.setdefault(event, []).append(handler)

        def remove_listener(self, event: str, handler: Any) -> None:
            listener_events.append(f"remove:{event}")
            if event in self._handlers and handler in self._handlers[event]:
                self._handlers[event].remove(handler)

        async def goto(self, url: str, **_kwargs: Any) -> None:
            self.url = url
            for resp in list(self._responses):
                for cb in list(self._handlers.get("response", ())):
                    cb(resp)

        def locator(self, _sel: str) -> Any:
            class _NoMatchLoc:
                first: Any

                def __init__(self) -> None:
                    self.first = self

                async def count(self) -> int:
                    return 0

                async def is_visible(self) -> bool:
                    return False

            return _NoMatchLoc()

        async def screenshot(self, path: str | None = None, **_kwargs: Any) -> bytes:
            screenshot_calls["count"] += 1
            return await super().screenshot(path=path)

    # 1. Fast-path: /get_qrcode delivers valid PNG + qrcode_index_url; check_qrconnect ignored!
    fast_resps = [
        _FakeResponse(
            "https://sso.douyin.com/check_qrconnect/?token=ignore_me",
            {"data": {"qrcode_index_url": "https://wrong.example.test/poll"}},
        ),
        _FakeResponse(
            "https://sso.douyin.com/get_qrcode/?aid=6383",
            {
                "error_code": 0,
                "data": {
                    "qrcode_index_url": expected_url,
                    "qrcode": base64.b64encode(valid_png).decode("ascii"),
                },
            },
        ),
    ]

    class _InterceptCtx(_FakeContext):
        def __init__(self, responses: list[_FakeResponse]) -> None:
            super().__init__(cookies=[])
            self._responses = responses

        async def new_page(self) -> Any:
            p = _InterceptPage(self._responses)
            self.pages.append(p)
            return p

    cfg = WatchConfig(browser_user_data_dir=str(tmp_path / "profile_intercept"), browser_enabled=True)
    mgr = SharedBrowserManager(cfg)
    mgr._context = _InterceptCtx(fast_resps)  # type: ignore[assignment]

    out_png = tmp_path / "saved_qr.png"
    res = await mgr.capture_login_qr(out_png)
    assert res.ok and res.reason == "qr_captured"
    assert res.qr_url == expected_url
    assert res.qr_path == str(out_png)
    assert out_png.read_bytes() == valid_png
    assert screenshot_calls["count"] == 0
    assert "on:response" in listener_events and "remove:response" in listener_events

    # 2. Instant URL short-circuit: /get_qrcode delivers qrcode_index_url/app_url without valid qrcode
    # -> synthesizes PNG immediately via _render_qr_url_png and breaks WITHOUT DOM screenshot or budget wait!
    app_url = "https://aweme.snssdk.com/passport/app_confirm?token=fake_tok_2"
    url_only_resps = [
        _FakeResponse(
            "https://passport.douyin.com/web/get_qrcode/",
            {"data": {"app_url": app_url, "qrcode": "bad_short"}},
        )
    ]
    mgr2 = SharedBrowserManager(cfg)
    mgr2._qr_capture_budget_s = 15.0
    mgr2._qr_poll_interval_s = 0.02
    mgr2._context = _InterceptCtx(url_only_resps)  # type: ignore[assignment]

    out_synth_png = tmp_path / "synth_qr.png"
    res2 = await mgr2.capture_login_qr(out_synth_png)
    assert res2.ok and res2.reason == "qr_captured"
    assert res2.qr_url == app_url
    assert res2.qr_path == str(out_synth_png)
    assert out_synth_png.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
    assert screenshot_calls["count"] == 0

    # 3. Graceful fallback when qrcode renderer is unavailable -> DOM/page screenshot still returns qr_url!
    monkeypatch.setattr(
        "video_watch.providers.douyin.shared_browser._render_qr_url_png",
        lambda _url: None,
    )
    mgr3 = SharedBrowserManager(cfg)
    mgr3._qr_capture_budget_s = 0.08
    mgr3._qr_poll_interval_s = 0.02
    mgr3._context = _InterceptCtx(url_only_resps)  # type: ignore[assignment]

    png3, res3 = await mgr3.capture_login_qr_bytes()
    assert res3.ok and res3.reason == "qr_captured"
    assert res3.qr_url == app_url
    assert png3 is not None and png3.startswith(b"\x89PNG")
    assert screenshot_calls["count"] == 1


@pytest.mark.asyncio
async def test_douyin_offline_cookie_cache_autoinject_and_logout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile_dir = tmp_path / "plugin_data" / "browser_profile"
    expected_cache = profile_dir.parent / "douyin_cookies.json"

    # 1. browser_enabled=False -> invalid cookie missing sessionid MUST fail BEFORE writing cache
    cfg_disabled = WatchConfig(browser_user_data_dir=str(profile_dir), browser_enabled=False)
    mgr = SharedBrowserManager(cfg_disabled)

    async def _offline_probe(_cookies: list[dict[str, Any]]) -> dict[str, Any]:
        return {"state": "unverified", "uid": "", "nickname": "", "avatar": ""}

    monkeypatch.setattr(mgr, "_probe_douyin_account_http", _offline_probe)
    bad_res = await mgr.import_cookies("ttwid=abc123; odin_tt=xyz")
    assert bad_res.ok is False and bad_res.reason == "missing_non_empty_sessionid_cookie"
    assert not expected_cache.exists()
    assert mgr.is_logged_in is False

    # 2. Valid cURL / cookie import when browser_enabled=False -> caches offline cleanly!
    curl_input = (
        "curl 'https://www.douyin.com/aweme/v1/web/im/user/info/' "
        "-H 'Cookie: ttwid=mock_ttwid_1; sessionid=mock_offline_sess_99'"
    )
    ok_res = await mgr.import_cookies(curl_input)
    assert ok_res.ok is True
    assert ok_res.reason == "cookies_cached_browser_unavailable"
    assert mgr.is_logged_in is True
    assert mgr._cookie_cache_path() == expected_cache
    assert expected_cache.is_file()
    assert await mgr.check_login_session(launch_if_needed=False) is True

    # 3. Later when browser_enabled=True and a fresh context launches, cached cookies auto-inject!
    monkeypatch.setattr(
        "video_watch.providers.douyin.shared_browser.detect_browser_executables",
        lambda *_a, **_kw: [],
    )
    fresh_ctx = _FakeContext(cookies=[])

    async def _launch_fresh(**_kwargs: Any) -> Any:
        return fresh_ctx

    cfg_enabled = WatchConfig(
        browser_user_data_dir=str(profile_dir),
        browser_enabled=True,
        browser_headless=True,
    )
    mgr_live = SharedBrowserManager(
        cfg_enabled,
        playwright_factory=_make_fake_playwright_factory(_launch_fresh),
    )
    logged_in = await mgr_live.check_login_session(launch_if_needed=True)
    assert logged_in is True
    assert mgr_live.is_logged_in is True
    injected_map = {c["name"]: c["value"] for c in fresh_ctx._cookies}
    assert injected_map.get("sessionid") == "mock_offline_sess_99"
    assert injected_map.get("ttwid") == "mock_ttwid_1"

    # 4. If a fresh context ALREADY has a newer sessionid, cached cookies must NOT overwrite it
    existing_ctx = _FakeContext(cookies=[{"name": "sessionid", "value": "newer_live_sess"}])

    async def _launch_existing(**_kwargs: Any) -> Any:
        return existing_ctx

    mgr_existing = SharedBrowserManager(
        cfg_enabled,
        playwright_factory=_make_fake_playwright_factory(_launch_existing),
    )
    async with mgr_existing.temp_tab():
        pass
    assert existing_ctx._cookies == [{"name": "sessionid", "value": "newer_live_sess"}]
    await mgr_existing.close()

    # 5. Logout MUST clear browser cookies AND remove douyin_cookies.json
    await mgr_live.logout()
    assert fresh_ctx.cleared is True
    assert not expected_cache.exists()
    assert mgr_live.is_logged_in is False
    assert await mgr_live.check_login_session(launch_if_needed=False) is False
    await mgr_live.close()


def test_douyin_parse_cookies_universal_netscape_and_curl() -> None:
    # Netscape cookies.txt with #HttpOnly_ prefix and multi-site domain filtering
    netscape_txt = "\n".join(
        [
            "# Netscape HTTP Cookie File",
            "#HttpOnly_.douyin.com\tTRUE\t/\tTRUE\t1893456000\tsessionid\tnetscape_sess_42",
            ".bytedance.com\tTRUE\t/\tFALSE\t1893456000\tttwid\tnetscape_ttwid_7",
            ".example-other.org\tTRUE\t/\tTRUE\t1893456000\tunrelated\tshould_drop",
        ]
    )
    ns_cookies = parse_cookies(netscape_txt)
    ns_map = {c["name"]: c for c in ns_cookies}
    assert "sessionid" in ns_map and ns_map["sessionid"]["value"] == "netscape_sess_42"
    assert ns_map["sessionid"].get("httpOnly") is True
    assert ns_map["sessionid"]["domain"] == ".douyin.com"
    assert "ttwid" in ns_map and ns_map["ttwid"]["value"] == "netscape_ttwid_7"
    assert "unrelated" not in ns_map

    # Copy as cURL (bash multiline)
    curl_bash = (
        "curl 'https://www.douyin.com/chat' \\\n"
        "  -H 'accept: application/json' \\\n"
        "  -H 'cookie: sessionid=bash_sess_1; s_v_web_id=verify_abc' \\\n"
        "  -b 'ttwid=bash_ttwid_2'"
    )
    bash_map = {c["name"]: c["value"] for c in parse_cookies(curl_bash)}
    assert bash_map["sessionid"] == "bash_sess_1"
    assert bash_map["s_v_web_id"] == "verify_abc"
    assert bash_map["ttwid"] == "bash_ttwid_2"

    # Copy as cURL (Windows cmd with ^ line continuations and ^" escapes)
    curl_cmd = (
        'curl ^"https://www.douyin.com/^" ^\n'
        '  -H ^"cookie: sessionid=cmd_sess_9; odin_tt=cmd_odin^"'
    )
    cmd_map = {c["name"]: c["value"] for c in parse_cookies(curl_cmd)}
    assert cmd_map["sessionid"] == "cmd_sess_9"
    assert cmd_map["odin_tt"] == "cmd_odin"


@pytest.mark.asyncio
async def test_douyin_qr_login_and_teardown_persist_cookie_cache_and_health_check_refreshes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile_dir = tmp_path / "plugin_data" / "browser_profile"
    cache_path = profile_dir.parent / "douyin_cookies.json"
    cfg = WatchConfig(
        browser_user_data_dir=str(profile_dir),
        browser_enabled=True,
        browser_headless=True,
    )

    # 1. QR login via poll_login_once MUST automatically persist douyin_cookies.json
    mgr = SharedBrowserManager(cfg)
    live_ctx = _FakeContext(cookies=[])
    mgr._context = live_ctx  # type: ignore[assignment]

    _png, cap_res = await mgr.capture_login_qr_bytes()
    assert cap_res.ok and cap_res.reason == "qr_captured"
    assert not cache_path.exists()

    live_ctx._cookies.append({"name": "sessionid", "value": "qr_scanned_sess_777"})
    poll_res = await mgr.poll_login_once()
    assert poll_res.ok and poll_res.reason == "logged_in"
    assert cache_path.is_file()
    saved_after_qr = json.loads(cache_path.read_text(encoding="utf-8"))
    assert any(
        c.get("name") == "sessionid" and c.get("value") == "qr_scanned_sess_777"
        for c in saved_after_qr.get("cookies", [])
    )

    # 2. If cache file was missing before close()/_teardown_locked(), teardown MUST flush live cookies!
    cache_path.unlink()
    assert not cache_path.exists()
    await mgr.close()
    assert cache_path.is_file()
    saved_after_close = json.loads(cache_path.read_text(encoding="utf-8"))
    assert any(
        c.get("name") == "sessionid" and c.get("value") == "qr_scanned_sess_777"
        for c in saved_after_close.get("cookies", [])
    )

    # 3. Cold restart: brand-new manager recovers is_logged_in=True AND health_check refreshes it live
    monkeypatch.setattr(
        "video_watch.providers.douyin.shared_browser.detect_browser_executables",
        lambda *_a, **_kw: [],
    )
    restart_ctx = _FakeContext(cookies=[])

    async def _launch_restart(**_kwargs: Any) -> Any:
        return restart_ctx

    mgr_restarted = SharedBrowserManager(
        cfg, playwright_factory=_make_fake_playwright_factory(_launch_restart)
    )
    assert mgr_restarted.is_logged_in is False
    assert await mgr_restarted.check_login_session(launch_if_needed=False) is True

    # Reset in-memory flag to prove health_check actively refreshes live login status via _check_login_cookies_locked
    mgr_restarted.is_logged_in = False
    health_ok = await mgr_restarted.health_check()
    assert health_ok.ok is True
    assert mgr_restarted.is_logged_in is True
    assert health_ok.details["logged_in"] is True
    assert health_ok.details["is_logged_in"] is True
    assert "logged_in=True" in health_ok.message

    # 4. Logout followed by close() MUST NOT resurrect douyin_cookies.json
    await mgr_restarted.logout()
    assert not cache_path.exists()
    await mgr_restarted.close()
    assert not cache_path.exists()

    # 5. Logged-out health_check keeps ok=True for browser engine while reporting logged_in=False
    logged_out_ctx = _FakeContext(cookies=[])

    async def _launch_logged_out(**_kwargs: Any) -> Any:
        return logged_out_ctx

    mgr_out = SharedBrowserManager(
        cfg, playwright_factory=_make_fake_playwright_factory(_launch_logged_out)
    )
    health_out = await mgr_out.health_check()
    assert health_out.ok is True
    assert mgr_out.is_logged_in is False
    assert health_out.details["logged_in"] is False
    assert "logged_in=False" in health_out.message
    await mgr_out.close()


@pytest.mark.asyncio
async def test_douyin_import_http_probe_verified_invalid_and_restart_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Pure parser unit checks
    assert _parse_douyin_profile_probe_json(
        {"status_code": 8, "status_msg": "用户未登录"}
    )["state"] == "invalid"
    parsed_ok = _parse_douyin_profile_probe_json(
        {
            "status_code": 0,
            "user": {
                "uid": "889900",
                "nickname": "小橘同学",
                "avatar_thumb": {"url_list": ["https://img.example.test/av.jpg"]},
            },
        }
    )
    assert parsed_ok["state"] == "verified"
    assert parsed_ok["uid"] == "889900"
    assert parsed_ok["nickname"] == "小橘同学"
    assert parsed_ok["avatar"] == "https://img.example.test/av.jpg"

    profile_dir = tmp_path / "plugin_data" / "browser_profile"
    cache_path = profile_dir.parent / "douyin_cookies.json"

    # 2. HTTP probe returns status_code=8 -> MUST reject expired cookie without writing cache!
    cfg_off = WatchConfig(browser_user_data_dir=str(profile_dir), browser_enabled=False)
    mgr_invalid = SharedBrowserManager(cfg_off)

    def _invalid_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status_code": 8, "status_msg": "用户未登录"})

    real_async_client = httpx.AsyncClient

    def _mock_invalid_client(**kwargs: Any) -> httpx.AsyncClient:
        kwargs.pop("proxy", None)
        return real_async_client(transport=httpx.MockTransport(_invalid_handler), **kwargs)

    monkeypatch.setattr("video_watch.providers.douyin.shared_browser.httpx.AsyncClient", _mock_invalid_client)
    bad_res = await mgr_invalid.import_cookies("sessionid=expired_sess_001; ttwid=t1")
    assert bad_res.ok is False and bad_res.reason == "cookie_expired_or_invalid"
    assert not cache_path.exists()
    assert mgr_invalid.is_logged_in is False
    assert mgr_invalid.account_verified is False

    # 3. HTTP probe returns verified nickname/uid -> populates real username & survives cold restart!
    def _valid_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "status_code": 0,
                "user": {
                    "uid": "889900",
                    "nickname": "小橘同学",
                    "avatar_thumb": {"url_list": ["https://img.example.test/av.jpg"]},
                },
            },
        )

    def _mock_valid_client(**kwargs: Any) -> httpx.AsyncClient:
        kwargs.pop("proxy", None)
        return real_async_client(transport=httpx.MockTransport(_valid_handler), **kwargs)

    monkeypatch.setattr("video_watch.providers.douyin.shared_browser.httpx.AsyncClient", _mock_valid_client)
    mgr_ok = SharedBrowserManager(cfg_off)
    ok_res = await mgr_ok.import_cookies("sessionid=live_sess_8899; ttwid=t2")
    assert ok_res.ok is True
    assert ok_res.reason == "cookies_cached_browser_unavailable"
    assert ok_res.self_uid == "889900"
    assert ok_res.self_nickname == "小橘同学"
    assert ok_res.avatar == "https://img.example.test/av.jpg"
    assert mgr_ok.account_verified is True
    assert mgr_ok.status_snapshot()["account_verified"] is True
    assert cache_path.is_file()

    # Cold restart: new manager restores is_logged_in, nickname, uid, avatar, account_verified!
    mgr_restarted = SharedBrowserManager(cfg_off)
    assert mgr_restarted.is_logged_in is False
    assert await mgr_restarted.check_login_session(launch_if_needed=False) is True
    assert mgr_restarted.self_uid == "889900"
    assert mgr_restarted.self_nickname == "小橘同学"
    assert mgr_restarted.self_avatar == "https://img.example.test/av.jpg"
    assert mgr_restarted.account_verified is True

    # 4. In-page fallback fetch: if HTTP was unverified & page fetch returns status_code=8 -> reject & clean!
    cfg_on = WatchConfig(browser_user_data_dir=str(tmp_path / "p_inpage" / "browser_profile"), browser_enabled=True)
    mgr_page = SharedBrowserManager(cfg_on)
    mgr_page._import_hydrate_wait_s = 0.05

    async def _unverified_probe(_cookies: list[dict[str, Any]]) -> dict[str, Any]:
        return {"state": "unverified", "uid": "", "nickname": "", "avatar": ""}

    monkeypatch.setattr(mgr_page, "_probe_douyin_account_http", _unverified_probe)
    chat_p = _FakePage(url="https://www.douyin.com/chat")
    chat_p.eval_responses = [{}, {"status_code": 8, "status_msg": "用户未登录", "uid": "", "nickname": "", "avatar": ""}]
    ctx_page = _FakeContext(cookies=[])
    mgr_page._context = ctx_page  # type: ignore[assignment]
    mgr_page._chat_page = chat_p  # type: ignore[assignment]

    rej_res = await mgr_page.import_cookies("sessionid=stale_in_page_cookie")
    assert rej_res.ok is False and rej_res.reason == "cookie_expired_or_invalid"
    assert ctx_page.cleared is True
    assert mgr_page.is_logged_in is False
    assert not mgr_page._cookie_cache_path().exists()


@pytest.mark.asyncio
async def test_douyin_logout_wipes_disk_profile_cookies_and_handles_locked_browser_nonblocking(
    tmp_path: Path,
) -> None:
    profile_dir = tmp_path / "plugin_data" / "browser_profile"
    net_dir = profile_dir / "Default" / "Network"
    net_dir.mkdir(parents=True, exist_ok=True)
    c1 = net_dir / "Cookies"
    c2 = net_dir / "Cookies-journal"
    c3 = profile_dir / "Default" / "Cookies"
    for f in (c1, c2, c3):
        f.write_bytes(b"sqlite-dummy")
    cache_path = profile_dir.parent / "douyin_cookies.json"
    cache_path.write_text('{"cookies":[{"name":"sessionid","value":"s1"}]}', encoding="utf-8")

    cfg = WatchConfig(browser_user_data_dir=str(profile_dir), browser_enabled=True)
    mgr = SharedBrowserManager(cfg)
    mgr.is_logged_in = True
    mgr.account_verified = True
    mgr.self_uid = "101"
    mgr.self_nickname = "旧昵称"

    dm = DouyinDmClient(mgr, cfg)
    dm.self_uid = "101"
    dm.self_nickname = "旧昵称"
    dm.self_avatar = "https://img.example.test/old.jpg"
    dm.conv_cache["好友"] = ("0:1:101:202", 99)

    # 1. Logout with _context=None wipes persisted disk profile Cookies* AND douyin_cookies.json
    await mgr.logout()
    dm.reset_session_state()
    assert not c1.exists() and not c2.exists() and not c3.exists()
    assert not cache_path.exists()
    assert mgr.is_logged_in is False and mgr.account_verified is False
    assert mgr.self_uid == "" and mgr.self_nickname == ""
    assert dm.self_uid == "" and dm.self_nickname == "" and dm.self_avatar == "" and dm.conv_cache == {}

    # 2. Logout while lock is held -> does NOT deadlock, sets _pending_cookie_wipe=True,
    #    and next cookie check wipes stale sessionid and returns False!
    mgr._logout_lock_timeout_s = 0.05
    mgr.is_logged_in = True
    mgr.self_nickname = "锁住状态"
    cache_path.write_text('{"cookies":[{"name":"sessionid","value":"s2"}]}', encoding="utf-8")
    stale_ctx = _FakeContext(cookies=[{"name": "sessionid", "value": "stale_surviving_sess"}])
    mgr._context = stale_ctx  # type: ignore[assignment]

    await mgr.lock.acquire()
    try:
        await mgr.logout()
        assert mgr.is_logged_in is False
        assert mgr.self_nickname == ""
        assert not cache_path.exists()
        assert mgr._pending_cookie_wipe is True
    finally:
        mgr.lock.release()

    assert await mgr.check_login_session(launch_if_needed=False) is False
    assert stale_ctx.cleared is True
    assert mgr._pending_cookie_wipe is False
    assert mgr.is_logged_in is False


@pytest.mark.asyncio
async def test_douyin_qr_preemption_cancels_active_task_on_retry_import_and_logout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = WatchConfig(browser_user_data_dir=str(tmp_path / "profile_preempt"), browser_enabled=True)
    mgr = SharedBrowserManager(cfg)
    mgr._qr_capture_budget_s = 10.0
    mgr._qr_poll_interval_s = 0.05
    mgr._qr_lock_timeout_s = 0.5
    mgr._import_hydrate_wait_s = 0.05

    class _SlowEmptyPage(_FakePage):
        def locator(self, _sel: str) -> Any:
            class _NoneLoc:
                first: Any

                def __init__(self) -> None:
                    self.first = self

                async def count(self) -> int:
                    return 0

                async def is_visible(self) -> bool:
                    return False

            return _NoneLoc()

    class _SwitchableCtx(_FakeContext):
        def __init__(self) -> None:
            super().__init__(cookies=[])
            self.fast_mode = False

        async def new_page(self) -> Any:
            p = _FakePage(url="https://www.douyin.com/") if self.fast_mode else _SlowEmptyPage(url="https://www.douyin.com/")
            self.pages.append(p)
            return p

    ctx = _SwitchableCtx()
    mgr._context = ctx  # type: ignore[assignment]

    # 1. Start slow QR capture, then retry -> cancels old task cleanly & succeeds without busy error!
    t1 = asyncio.create_task(mgr.capture_login_qr_bytes())
    await asyncio.sleep(0.08)
    assert mgr._active_qr_task is t1
    assert mgr.status_snapshot()["lock_holder"] == "qr_capture"

    ctx.fast_mode = True
    png, res = await mgr.capture_login_qr_bytes()
    assert res.ok and res.reason == "qr_captured" and png is not None
    assert t1.cancelled() or t1.done()

    # 2. Start slow QR capture, then import_cookies -> preempts QR task cleanly!
    async def _ok_probe(_cookies: list[dict[str, Any]]) -> dict[str, Any]:
        return {"state": "verified", "uid": "5566", "nickname": "导入小号", "avatar": ""}

    monkeypatch.setattr(mgr, "_probe_douyin_account_http", _ok_probe)
    ctx.fast_mode = False
    t2 = asyncio.create_task(mgr.capture_login_qr_bytes())
    await asyncio.sleep(0.08)
    assert mgr._active_qr_task is t2

    imp_res = await mgr.import_cookies("sessionid=preempt_sess_5566")
    assert imp_res.ok and imp_res.self_nickname == "导入小号"
    assert t2.cancelled() or t2.done()

    # 3. Reset cookies, start slow QR capture, then logout -> preempts QR task cleanly!
    await mgr.logout()
    t3 = asyncio.create_task(mgr.capture_login_qr_bytes())
    await asyncio.sleep(0.08)
    assert mgr._active_qr_task is t3
    await mgr.logout()
    assert t3.cancelled() or t3.done()
    assert mgr.is_logged_in is False


@pytest.mark.asyncio
async def test_douyin_strict_qr_selectors_ignore_empty_login_modal_and_launch_total_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    valid_png = _make_valid_qr_png_bytes()
    expected_url = "https://aweme.snssdk.com/passport/qr?token=delayed_real_qr"
    broad_shots = {"count": 0}

    class _ModalOnlyLoc:
        def __init__(self, visible: bool) -> None:
            self._visible = visible
            self.first = self

        async def count(self) -> int:
            return 1 if self._visible else 0

        async def is_visible(self) -> bool:
            return self._visible

        async def screenshot(self, **_kw: Any) -> bytes:
            broad_shots["count"] += 1
            return b"\x89PNG\r\n\x1a\nbroad_empty_modal"

    class _DelayedResp:
        url = "https://sso.douyin.com/get_qrconnect/?aid=6383"
        status = 200

        async def json(self) -> dict[str, Any]:
            return {
                "error_code": 0,
                "data": {
                    "qrcode_index_url": expected_url,
                    "qrcode": base64.b64encode(valid_png).decode("ascii"),
                },
            }

    class _ModalFirstPage(_FakePage):
        def __init__(self) -> None:
            super().__init__(url="https://www.douyin.com/")
            self._handlers: dict[str, list[Any]] = {}

        def on(self, event: str, handler: Any) -> None:
            self._handlers.setdefault(event, []).append(handler)

        def remove_listener(self, event: str, handler: Any) -> None:
            if event in self._handlers and handler in self._handlers[event]:
                self._handlers[event].remove(handler)

        async def goto(self, url: str, **_kwargs: Any) -> None:
            self.url = url

            async def _emit_later() -> None:
                await asyncio.sleep(0.06)
                for cb in list(self._handlers.get("response", ())):
                    cb(_DelayedResp())

            asyncio.create_task(_emit_later())

        def locator(self, sel: str) -> Any:
            if sel in ('div[class*="login-modal"]', "#login-pannel"):
                return _ModalOnlyLoc(visible=True)
            return _ModalOnlyLoc(visible=False)

    class _ModalFirstCtx(_FakeContext):
        async def new_page(self) -> Any:
            p = _ModalFirstPage()
            self.pages.append(p)
            return p

    cfg = WatchConfig(browser_user_data_dir=str(tmp_path / "profile_modal"), browser_enabled=True)
    mgr = SharedBrowserManager(cfg)
    mgr._qr_capture_budget_s = 2.0
    mgr._qr_poll_interval_s = 0.02
    mgr._context = _ModalFirstCtx(cookies=[])  # type: ignore[assignment]

    png, res = await mgr.capture_login_qr_bytes()
    assert res.ok and res.reason == "qr_captured"
    assert res.qr_url == expected_url
    assert png == valid_png
    # Empty login-modal div MUST NOT be captured during the main loop!
    assert broad_shots["count"] == 0

    # Verify launch_persistent_browser_context enforces total_timeout_s budget
    async def _slow_launch(**_kwargs: Any) -> Any:
        await asyncio.sleep(1.0)
        return _FakeContext(cookies=[])

    pw_slow = types.SimpleNamespace(
        chromium=types.SimpleNamespace(launch_persistent_context=_slow_launch)
    )
    monkeypatch.setattr(
        "video_watch.providers.douyin.shared_browser.detect_browser_executables",
        lambda *_a, **_kw: [],
    )
    with pytest.raises(BrowserUnavailableError) as exc_info:
        await launch_persistent_browser_context(
            pw_slow,
            profile_dir=tmp_path / "profile_timeout",
            preferred_channel="msedge",
            headless=True,
            launch_timeout_ms=5_000,
            total_timeout_s=0.15,
        )
    assert "超时" in str(exc_info.value)


@pytest.mark.asyncio
async def test_douyin_dm_resolve_react_fiber_64bit_idb_delayed_list_and_switch_back(
    tmp_path: Path,
) -> None:
    cfg = WatchConfig(browser_user_data_dir=str(tmp_path / "profile_dm_resolve"), browser_enabled=True)
    mgr = SharedBrowserManager(cfg)
    ctx = _FakeContext(cookies=[{"name": "sessionid", "value": "dm_sess_ok"}])
    mgr._context = ctx  # type: ignore[assignment]

    # 1. React Fiber instant 64-bit short_id extraction (> Number.MAX_SAFE_INTEGER) + delayed /chat list mount
    big_short_id = 7582910482910482913  # > 2^53 (9007199254740991)

    class _FiberDelayedPage(_FakePage):
        def __init__(self) -> None:
            super().__init__(url="https://www.douyin.com/chat")
            self.list_reads = 0
            self.clicks: list[int] = []

        def on(self, _event: str, _handler: Any) -> None:
            return None

        def remove_listener(self, _event: str, _handler: Any) -> None:
            return None

        async def evaluate(self, script: str, *args: Any) -> Any:
            arg = args[0] if args else {}
            if isinstance(arg, dict) and "titleSels" in arg:
                self.list_reads += 1
                # First 2 reads return empty (DOM hydrating), 3rd read mounts conversation list
                if self.list_reads < 3:
                    return []
                return [{"idx": 0, "title": "猫\n刚刚"}]
            if isinstance(arg, dict) and "index" in arg:
                self.clicks.append(int(arg["index"]))
                return True
            if isinstance(arg, dict) and "matchedIdx" in arg:
                return {
                    "conv_id": "0:1:100:200",
                    "short_id": str(big_short_id),
                    "source": "react",
                }
            return None

    page1 = _FiberDelayedPage()
    mgr._chat_page = page1  # type: ignore[assignment]
    dm1 = DouyinDmClient(mgr, cfg)
    dm1._conv_list_wait_s = 2.0

    conv_id, short_id = await dm1.resolve_conversation("猫", capture_timeout_s=10.0)
    assert page1.list_reads == 3
    assert page1.clicks == [0]
    assert conv_id == "0:1:100:200"
    assert short_id == big_short_id  # Exact 64-bit integer precision preserved!
    assert dm1.conv_cache["猫"] == ("0:1:100:200", big_short_id)

    # 2. IndexedDB extraction path
    idb_short_id = 7582910482910482999

    class _IdbPage(_FakePage):
        def on(self, _event: str, _handler: Any) -> None:
            return None

        def remove_listener(self, _event: str, _handler: Any) -> None:
            return None

        async def evaluate(self, script: str, *args: Any) -> Any:
            arg = args[0] if args else {}
            if isinstance(arg, dict) and "titleSels" in arg:
                return [{"idx": 0, "title": "好友B"}, {"idx": 1, "title": "猫"}]
            if isinstance(arg, dict) and "index" in arg:
                return True
            if isinstance(arg, dict) and "matchedIdx" in arg:
                return {
                    "conv_id": "0:1:100:300",
                    "short_id": str(idb_short_id),
                    "source": "idb",
                }
            return None

    mgr._chat_page = _IdbPage(url="https://www.douyin.com/chat")  # type: ignore[assignment]
    dm2 = DouyinDmClient(mgr, cfg)
    c_idb, s_idb = await dm2.resolve_conversation("猫", capture_timeout_s=1.0)
    assert (c_idb, s_idb) == ("0:1:100:300", idb_short_id)

    # 3. Already-selected conversation: first click fires no XHR -> switch away to other_idx (MUST NOT
    #    capture other_idx's conv_id!) -> switch back to matched_idx -> captures exact target conv_id!
    other_body = build_get_by_conversation_request("0:1:100:999", 999999)
    target_short_id = 7582910482910482917
    target_body = build_get_by_conversation_request("0:1:100:200", target_short_id)

    class _FakeReq:
        method = "POST"
        url = "https://imapi.snssdk.com/v1/message/get_by_conversation"

        def __init__(self, body: bytes) -> None:
            self.post_data_buffer = body

    class _SwitchBackPage(_FakePage):
        def __init__(self) -> None:
            super().__init__(url="https://www.douyin.com/chat")
            self._handlers: dict[str, list[Any]] = {}
            self.selected_idx = 0  # Target '猫' (idx 0) is ALREADY selected!
            self.clicks: list[int] = []

        def on(self, event: str, handler: Any) -> None:
            self._handlers.setdefault(event, []).append(handler)

        def remove_listener(self, event: str, handler: Any) -> None:
            if event in self._handlers and handler in self._handlers[event]:
                self._handlers[event].remove(handler)

        async def evaluate(self, script: str, *args: Any) -> Any:
            arg = args[0] if args else {}
            if isinstance(arg, dict) and "titleSels" in arg:
                return [{"idx": 0, "title": "猫"}, {"idx": 1, "title": "其他好友"}]
            if isinstance(arg, dict) and "index" in arg:
                idx = int(arg["index"])
                self.clicks.append(idx)
                if idx != self.selected_idx:
                    self.selected_idx = idx
                    req = _FakeReq(other_body if idx == 1 else target_body)
                    for cb in list(self._handlers.get("request", ())):
                        cb(req)
                return True
            if isinstance(arg, dict) and "matchedIdx" in arg:
                return None
            return None

    sw_page = _SwitchBackPage()
    mgr._chat_page = sw_page  # type: ignore[assignment]
    dm3 = DouyinDmClient(mgr, cfg)
    c_sw, s_sw = await dm3.resolve_conversation("猫", capture_timeout_s=0.15)
    assert sw_page.clicks == [0, 1, 0]
    assert (c_sw, s_sw) == ("0:1:100:200", target_short_id)
    assert dm3.conv_cache["猫"] == ("0:1:100:200", target_short_id)


def test_douyin_save_cookie_cache_dedup_and_rewrite_after_external_delete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile_dir = tmp_path / "plugin_data" / "browser_profile"
    cfg = WatchConfig(browser_user_data_dir=str(profile_dir), browser_enabled=True)
    mgr = SharedBrowserManager(cfg)
    cache_path = mgr._cookie_cache_path()

    replace_calls = {"count": 0}
    real_replace = os.replace

    def _counting_replace(src: Any, dst: Any) -> None:
        replace_calls["count"] += 1
        real_replace(src, dst)

    monkeypatch.setattr("video_watch.providers.douyin.shared_browser.os.replace", _counting_replace)

    cookies = [
        {"name": "sessionid", "value": "sess_dedup_1", "domain": ".douyin.com", "path": "/"},
        {"name": "ttwid", "value": "ttwid_1", "domain": ".douyin.com", "path": "/"},
    ]
    # 1. First save writes disk
    mgr._save_cookie_cache(cookies)
    assert replace_calls["count"] == 1
    assert cache_path.is_file()

    # 2. Second save with identical cookies (even in different order) skips disk write!
    mgr._save_cookie_cache(list(reversed(cookies)))
    assert replace_calls["count"] == 1

    # 3. Account metadata change (nickname updated) DOES rewrite disk
    mgr.self_nickname = "新用户名"
    mgr._save_cookie_cache(cookies)
    assert replace_calls["count"] == 2

    # 4. External deletion of douyin_cookies.json MUST cause next save to rewrite disk!
    cache_path.unlink()
    assert not cache_path.exists()
    mgr._save_cookie_cache(cookies)
    assert replace_calls["count"] == 3
    assert cache_path.is_file()

    # 5. _clear_cookie_cache resets digest cleanly
    mgr._clear_cookie_cache()
    assert mgr._last_saved_cookie_digest == ""
    assert not cache_path.exists()
    mgr._save_cookie_cache(cookies)
    assert replace_calls["count"] == 4


def test_douyin_dm_page_extract_js_no_fiber_cross_contamination_and_exact_match_priority() -> None:
    """Execute the real JS inside `_extract_conv_from_page_locked` via Node to prevent regression."""
    import ast
    import inspect
    import shutil
    import subprocess

    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node binary not available")

    src = inspect.getsource(DouyinDmClient._extract_conv_from_page_locked)
    tree = ast.parse(src.lstrip())
    js_script = ""
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and "async (args) =>" in node.value:
            js_script = node.value
            break
    assert js_script, "Could not locate JS extractor script in _extract_conv_from_page_locked"

    harness = f"""
const fn = ({js_script});

async function runCase(setup, args) {{
  globalThis.window = setup.window || {{}};
  globalThis.document = {{
    querySelectorAll: (sel) => (setup.dom && setup.dom[sel]) || [],
  }};
  globalThis.indexedDB = setup.indexedDB;
  return await fn(args);
}}

(async () => {{
  const results = {{}};

  // Case 1: Parent React Fiber array has wrong peer at index 0 ("抖音小助手") and target ("猫") at index 1
  const parentFiber1 = {{
    memoizedProps: {{
      conversations: [
        {{ id: "0:1:100:999", shortId: "999999999999999999", name: "抖音小助手" }},
        {{ id: "0:1:100:200", shortId: "7582910482910482913", name: "猫" }},
      ],
    }},
    return: null,
  }};
  const leafEl1 = {{
    __reactFiber$test: {{ memoizedProps: {{ title: "猫" }}, return: {{ return: {{ return: parentFiber1 }} }} }},
  }};
  results.case1_fiber_array = await runCase(
    {{ dom: {{ '[data-e2e="conversation-item"]': [{{}}, leafEl1] }} }},
    {{ itemSels: ['[data-e2e="conversation-item"]'], cleanName: "猫", matchedIdx: 1, idbTimeoutMs: 200 }}
  );

  // Case 2: Ancestor fiber (hop > 2) has ONLY anonymous activeConversation -> MUST reject (null)
  const parentAnon = {{
    memoizedProps: {{ activeConversation: {{ id: "0:1:100:999", shortId: "999999" }} }},
    return: null,
  }};
  const leafEl2 = {{
    __reactFiber$test: {{ return: {{ return: {{ return: {{ return: parentAnon }} }} }} }},
  }};
  results.case2_ancestor_anon = await runCase(
    {{ dom: {{ '[data-e2e="conversation-item"]': [{{}}, leafEl2] }} }},
    {{ itemSels: ['[data-e2e="conversation-item"]'], cleanName: "猫", matchedIdx: 1, idbTimeoutMs: 200 }}
  );

  // Case 3: IM store has prefix/substring match ("猫猫头") BEFORE exact match ("猫") -> exact MUST win!
  results.case3_store_exact = await runCase(
    {{
      window: {{
        imStore: {{
          conversations: [
            {{ name: "猫猫头", id: "0:1:100:888", shortId: "888888" }},
            {{ name: "猫", id: "0:1:100:200", shortId: "7582910482910482913" }},
          ],
        }},
      }},
    }},
    {{ itemSels: ['[data-e2e="conversation-item"]'], cleanName: "猫", matchedIdx: 0, idbTimeoutMs: 200 }}
  );

  // Case 4: userInfoStore exact peer UID beats substring peer UID when store entries lack name
  results.case4_uid_exact = await runCase(
    {{
      window: {{
        userInfoStore: {{
          usersInfoMap: {{
            "888": {{ uid: "888", nickname: "猫猫头" }},
            "200": {{ uid: "200", nickname: "猫" }},
          }},
        }},
        imStore: {{
          conversations: [
            {{ id: "0:1:100:888", shortId: "888888" }},
            {{ id: "0:1:100:200", shortId: "7582910482910482913" }},
          ],
        }},
      }},
    }},
    {{ itemSels: ['[data-e2e="conversation-item"]'], cleanName: "猫", matchedIdx: 0, idbTimeoutMs: 200 }}
  );

  // Case 5: Direct row prop (hop=0, non-array) with conflicting name MUST reject (null)
  const leafConflict = {{
    __reactProps$test: {{ conversation: {{ id: "0:1:100:999", shortId: "999", name: "抖音小助手" }} }},
  }};
  results.case5_direct_conflict = await runCase(
    {{ dom: {{ '[data-e2e="conversation-item"]': [leafConflict] }} }},
    {{ itemSels: ['[data-e2e="conversation-item"]'], cleanName: "猫", matchedIdx: 0, idbTimeoutMs: 200 }}
  );

  process.stdout.write(JSON.stringify(results));
}})().catch((e) => {{ console.error(e); process.exit(1); }});
"""
    proc = subprocess.run(
        [node_bin, "-e", harness],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        check=True,
    )
    out = json.loads(proc.stdout)
    assert out["case1_fiber_array"] == {
        "conv_id": "0:1:100:200",
        "short_id": "7582910482910482913",
        "source": "react",
    }
    assert out["case2_ancestor_anon"] is None
    assert out["case3_store_exact"] == {
        "conv_id": "0:1:100:200",
        "short_id": "7582910482910482913",
        "source": "store",
    }
    assert out["case4_uid_exact"] == {
        "conv_id": "0:1:100:200",
        "short_id": "7582910482910482913",
        "source": "store",
    }
    assert out["case5_direct_conflict"] is None


@pytest.mark.asyncio
async def test_douyin_dm_identifier_uid_and_handle_resolve_poll_nick_and_share_fallback(
    tmp_path: Path,
) -> None:
    cfg = WatchConfig(browser_user_data_dir=str(tmp_path / "profile_dm_uid"), browser_enabled=True)
    mgr = SharedBrowserManager(cfg)
    ctx = _FakeContext(cookies=[{"name": "sessionid", "value": "dm_uid_sess"}])
    mgr._context = ctx  # type: ignore[assignment]

    uid_short_id = 7582910482910482955
    handle_short_id = 7582910482910482966

    # Build a protobuf DM response with a message from peer 200001 (no nickname in lookup)
    msg_body = (
        encode_field_string(1, "0:1:100:200001")
        + encode_field_varint(3, 888111)
        + encode_field_varint(4, 1_700_000_000_000_000)
        + encode_field_varint(6, 7)
        + encode_field_varint(7, 200001)
        + encode_field_string(8, '{"text":"哈喽，换了新昵称还能认出我吗"}')
    )
    resp_proto = encode_field_bytes(6, encode_field_bytes(301, encode_field_bytes(1, msg_body)))
    resp_b64 = base64.b64encode(resp_proto).decode("ascii")

    class _IdentifierChatPage(_FakePage):
        def __init__(self) -> None:
            super().__init__(url="https://www.douyin.com/chat")
            self.clicks: list[int] = []

        def on(self, _event: str, _handler: Any) -> None:
            return None

        def remove_listener(self, _event: str, _handler: Any) -> None:
            return None

        async def evaluate(self, script: str, *args: Any) -> Any:
            arg = args[0] if args else {}
            if isinstance(arg, dict) and "titleSels" in arg:
                return [
                    {"idx": 0, "title": "小猫昵称\n昨天"},
                    {"idx": 1, "title": "改名后的小猫🐱\n刚刚"},
                ]
            if isinstance(arg, dict) and "isNumericUid" in arg and "matchedIdx" not in arg:
                # _match_conversation_by_identifier_locked
                if arg["target"] == "200001":
                    return {"matchedIdx": 1, "resolvedNames": []}
                if arg["target"] == "Cat_Handle_99":
                    return {"matchedIdx": -1, "resolvedNames": ["小猫昵称"]}
                return {"matchedIdx": -1, "resolvedNames": []}
            if isinstance(arg, dict) and "index" in arg:
                self.clicks.append(int(arg["index"]))
                return True
            if isinstance(arg, dict) and "matchedIdx" in arg:
                if arg.get("rawTarget") == "200001":
                    return {"conv_id": "0:1:100:200001", "short_id": str(uid_short_id), "source": "react"}
                if arg.get("rawTarget") == "Cat_Handle_99":
                    return {"conv_id": "0:1:100:300002", "short_id": str(handle_short_id), "source": "store"}
                return None
            if isinstance(arg, dict) and "reqB64" in arg:
                return resp_b64
            if "curLoginUserInfo" in script:
                return {"uid": "100", "nickname": "我自己", "avatar": ""}
            if "usersInfoMap" in script:
                return {}
            return None

    chat_page = _IdentifierChatPage()
    mgr._chat_page = chat_page  # type: ignore[assignment]
    dm = DouyinDmClient(mgr, cfg)
    dm.self_uid = "100"

    # 1. Numeric UID resolves row 1, caches real nickname, and poll_conversation backfills real nickname!
    cid1, sid1 = await dm.resolve_conversation("200001", capture_timeout_s=1.0)
    assert (cid1, sid1) == ("0:1:100:200001", uid_short_id)
    assert dm._peer_nick_cache["200001"] == "改名后的小猫🐱"
    assert chat_page.clicks[-1] == 1

    msgs = await dm.poll_conversation("200001", decrypt_images=False)
    assert len(msgs) == 1
    assert msgs[0].sender_nickname == "改名后的小猫🐱"

    # 2. Douyin handle (unique_id) resolves via resolvedNames -> clicks row 0 & caches real nickname!
    cid2, sid2 = await dm.resolve_conversation("Cat_Handle_99", capture_timeout_s=1.0)
    assert (cid2, sid2) == ("0:1:100:300002", handle_short_id)
    assert dm._peer_nick_cache["Cat_Handle_99"] == "小猫昵称"
    assert chat_page.clicks[-1] == 0

    # 3. share_video_to_friend with numeric UID falls back to cached real nickname when hover panel misses UID!
    tried_share_targets: list[str] = []
    confirmed_targets: list[str] = []

    class _FakeMouse:
        async def move(self, _x: float, _y: float) -> None:
            return None

    class _ShareTab(_FakePage):
        mouse = _FakeMouse()

        async def evaluate(self, script: str, *args: Any) -> Any:
            arg = args[0] if args else None
            if isinstance(arg, list):  # share icon box
                return {"cx": 500.0, "cy": 400.0}
            if isinstance(arg, dict) and "target" in arg:
                t = str(arg["target"])
                if "CLICKED" in script:
                    tried_share_targets.append(t)
                    if t == "改名后的小猫🐱":
                        return {"status": "CLICKED", "matched": t}
                    return {"status": "FRIEND_NOT_FOUND"}
                confirmed_targets.append(t)
                return t == "改名后的小猫🐱"
            return True  # panel_open

    @asynccontextmanager
    async def _fake_temp_tab(**_kw: Any):
        yield _ShareTab(url="https://www.douyin.com/video/7582910482910482910")

    mgr.temp_tab = _fake_temp_tab  # type: ignore[method-assign]
    share_res = await dm.share_video_card(
        "7582910482910482910",
        "200001",
        hover_wait_s=0.01,
        confirm_wait_s=0.01,
        poll_interval_s=0.01,
    )
    assert share_res.ok is True and share_res.mode == "card"
    assert tried_share_targets == ["200001", "改名后的小猫🐱"]
    assert confirmed_targets == ["改名后的小猫🐱"]

    # 4. reset_session_state clears _peer_nick_cache cleanly
    dm.reset_session_state()
    assert dm._peer_nick_cache == {}


def test_douyin_dm_identifier_js_match_and_extract_no_cross_contamination() -> None:
    """Execute real AST-extracted JS for both identifier matching and UID/handle extraction via Node."""
    import ast
    import inspect
    import shutil
    import subprocess

    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node binary not available")

    def _extract_js(method: Any, marker: str) -> str:
        src = inspect.getsource(method)
        tree = ast.parse(src.lstrip())
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and marker in node.value:
                return node.value
        raise AssertionError(f"JS with marker {marker!r} not found")

    match_js = _extract_js(DouyinDmClient._match_conversation_by_identifier_locked, "(args) =>")
    extract_js = _extract_js(DouyinDmClient._extract_conv_from_page_locked, "async (args) =>")

    harness = f"""
const matchFn = ({match_js});
const extractFn = ({extract_js});

async function runWith(setup, runner) {{
  globalThis.window = setup.window || {{}};
  globalThis.document = {{
    querySelectorAll: (sel) => (setup.dom && setup.dom[sel]) || [],
  }};
  globalThis.indexedDB = setup.indexedDB;
  return await runner();
}}

(async () => {{
  const out = {{}};

  // 1. Numeric UID locates row 1 via own Fiber convId segment, ignoring parent array with wrong peer!
  const parentList = {{
    memoizedProps: {{
      conversations: [
        {{ id: "0:1:100:200001", shortId: "7582910482910482955" }},
      ],
    }},
    return: null,
  }};
  const row0 = {{
    __reactProps$t: {{ conversation: {{ id: "0:1:100:999999", shortId: "99999" }} }},
    __reactFiber$t: {{ return: {{ return: {{ return: parentList }} }} }},
  }};
  const row1 = {{
    __reactFiber$t: {{
      memoizedProps: {{ item: {{ conversationId: "0:1:100:200001", shortId: "7582910482910482955" }} }},
      return: null,
    }},
  }};
  out.match_uid = await runWith(
    {{ dom: {{ '[data-e2e="conversation-item"]': [row0, row1] }} }},
    () => matchFn({{ itemSels: ['[data-e2e="conversation-item"]'], target: "200001", isNumericUid: true }})
  );

  // 2. Numeric UID not on any row (only inside parent array at hop=3) MUST NOT falsely match row 0!
  out.match_no_parent_leak = await runWith(
    {{ dom: {{ '[data-e2e="conversation-item"]': [row0] }} }},
    () => matchFn({{ itemSels: ['[data-e2e="conversation-item"]'], target: "200001", isNumericUid: true }})
  );

  // 3. unique_id (case-insensitive) via userInfoStore resolves nickname & extracts exact conv from IM store!
  const storeSetup = {{
    window: {{
      userInfoStore: {{
        usersInfoMap: {{
          "999999": {{ uid: "999999", unique_id: "other_user", nickname: "路人甲" }},
          "300002": {{ uid: "300002", unique_id: "cat_handle_99", short_id: "66554433", nickname: "小猫昵称" }},
        }},
      }},
      imStore: {{
        conversations: [
          {{ id: "0:1:100:999999", shortId: "111111" }},
          {{ id: "0:1:100:300002", shortId: "7582910482910482966" }},
        ],
      }},
    }},
  }};
  out.match_handle = await runWith(
    storeSetup,
    () => matchFn({{ itemSels: ['[data-e2e="conversation-item"]'], target: "Cat_Handle_99", isNumericUid: false }})
  );
  out.extract_handle = await runWith(
    storeSetup,
    () => extractFn({{
      itemSels: ['[data-e2e="conversation-item"]'],
      cleanName: "cat_handle_99",
      cachedName: "小猫昵称",
      rawTarget: "Cat_Handle_99",
      isNumericUid: false,
      matchedIdx: 0,
      idbTimeoutMs: 200,
    }})
  );
  out.extract_short_id = await runWith(
    storeSetup,
    () => extractFn({{
      itemSels: ['[data-e2e="conversation-item"]'],
      cleanName: "66554433",
      cachedName: "",
      rawTarget: "66554433",
      isNumericUid: true,
      matchedIdx: 0,
      idbTimeoutMs: 200,
    }})
  );

  process.stdout.write(JSON.stringify(out));
}})().catch((e) => {{ console.error(e); process.exit(1); }});
"""
    proc = subprocess.run(
        [node_bin, "-e", harness],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        check=True,
    )
    res = json.loads(proc.stdout)
    assert res["match_uid"]["matchedIdx"] == 1
    assert res["match_no_parent_leak"]["matchedIdx"] == -1
    assert res["match_handle"]["matchedIdx"] == -1
    assert "小猫昵称" in res["match_handle"]["resolvedNames"]
    assert res["extract_handle"] == {
        "conv_id": "0:1:100:300002",
        "short_id": "7582910482910482966",
        "source": "store",
    }
    assert res["extract_short_id"] == {
        "conv_id": "0:1:100:300002",
        "short_id": "7582910482910482966",
        "source": "store",
    }


# ---------------------------------------------------------------------------
# Issue #25: Loopback CDP Reattach, Disconnect Exponential Backoff & Storm Alert
# ---------------------------------------------------------------------------


def test_read_loopback_cdp_endpoint_and_validation(tmp_path: Path) -> None:
    profile = tmp_path / "profile_cdp"
    profile.mkdir(parents=True, exist_ok=True)
    assert _read_loopback_cdp_endpoint(profile) == ""

    port_file = profile / "DevToolsActivePort"
    port_file.write_text("9222\n/devtools/browser/abc-123\n", encoding="utf-8")
    assert _read_loopback_cdp_endpoint(profile) == "http://127.0.0.1:9222"

    for bad in ("", "\n  \n", "0\n/x", "65536\n/x", "-9222", "192.168.1.5:9222", "http://evil.test:9222", "９２２２"):
        port_file.write_text(bad, encoding="utf-8")
        assert _read_loopback_cdp_endpoint(profile) == ""

    assert _validate_loopback_cdp_url("http://127.0.0.1:9222") == "http://127.0.0.1:9222"
    assert _validate_loopback_cdp_url("ws://localhost:9333/devtools/browser/1") != ""
    assert _validate_loopback_cdp_url("http://[::1]:9222") == "http://[::1]:9222"
    for unsafe in (
        "",
        "http://192.168.1.10:9222",
        "http://0.0.0.0:9222",
        "http://example.invalid:9222",
        "https://127.0.0.1:9222",
        "http://127.0.0.1",
        "http://127.0.0.1:70000",
    ):
        assert _validate_loopback_cdp_url(unsafe) == ""


class _DisconnectableBrowser:
    def __init__(self, *, connected: bool = True, pid: int = 0) -> None:
        self.connected = connected
        self._impl_obj = (
            types.SimpleNamespace(_process=types.SimpleNamespace(pid=pid)) if pid > 0 else None
        )

    def is_connected(self) -> bool:
        return self.connected


class _DisconnectableContext(_FakeContext):
    def __init__(self, cookies: list[dict[str, Any]], *, connected: bool = True, pid: int = 0) -> None:
        super().__init__(cookies)
        self.browser = _DisconnectableBrowser(connected=connected, pid=pid)
        self.closed_called = False

    async def close(self) -> None:
        self.closed_called = True
        await super().close()


@pytest.mark.asyncio
async def test_shared_browser_cdp_reconnect_preserves_process_and_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile = tmp_path / "profile_reattach"
    profile.mkdir(parents=True, exist_ok=True)
    (profile / "DevToolsActivePort").write_text("9333\n/devtools/browser/live-1\n", encoding="utf-8")

    launch_calls: list[dict[str, Any]] = []
    cdp_calls: list[tuple[str, int | None]] = []
    reap_calls: list[int] = []

    initial_ctx = _DisconnectableContext(
        cookies=[{"name": "sessionid", "value": "live_sess_cdp"}],
        connected=True,
        pid=43210,
    )
    reattached_ctx = _DisconnectableContext(
        cookies=[{"name": "sessionid", "value": "live_sess_cdp"}],
        connected=True,
        pid=43210,
    )

    class _CdpChromium:
        async def launch_persistent_context(self, **kwargs: Any) -> Any:
            launch_calls.append(dict(kwargs))
            return initial_ctx

        async def connect_over_cdp(self, endpoint_url: str, timeout: int | None = None) -> Any:
            cdp_calls.append((endpoint_url, timeout))
            return types.SimpleNamespace(contexts=[reattached_ctx])

    class _CdpPwMgr:
        async def __aenter__(self) -> Any:
            return types.SimpleNamespace(chromium=_CdpChromium())

        async def __aexit__(self, *_a: Any) -> None:
            return None

    monkeypatch.setattr(
        "video_watch.providers.douyin.shared_browser.detect_browser_executables",
        lambda *_a, **_kw: [],
    )
    monkeypatch.setattr(
        "video_watch.providers.douyin.shared_browser._get_process_create_time",
        lambda _pid: 12345.0,
    )
    monkeypatch.setattr(
        "video_watch.providers.douyin.shared_browser._is_same_process_alive",
        lambda pid, ctime=None: pid == 43210 and ctime == 12345.0,
    )

    cfg = WatchConfig(
        browser_user_data_dir=str(profile),
        browser_channel="msedge",
        browser_headless=True,
    )
    mgr = SharedBrowserManager(cfg, playwright_factory=lambda: _CdpPwMgr())

    async def _track_reap() -> None:
        reap_calls.append(1)

    monkeypatch.setattr(mgr, "_reap_browser_pid", _track_reap)

    async with mgr.temp_tab():
        pass
    assert len(launch_calls) == 1
    assert mgr.context_generation == 1
    assert mgr._browser_pid == 43210
    assert mgr._cdp_endpoint == "http://127.0.0.1:9333"

    # Inject stale page handles AND an unsafe non-loopback endpoint (must be rejected in favor of DevToolsActivePort)
    mgr._chat_page = _FakePage()
    mgr._login_page = _FakePage()
    mgr._cdp_endpoint = "http://192.168.1.99:9999"
    initial_ctx.browser.connected = False

    async with mgr.temp_tab() as tab:
        assert tab in reattached_ctx.pages

    assert cdp_calls == [("http://127.0.0.1:9333", 5000)]
    assert len(launch_calls) == 1  # Never relaunched!
    assert reap_calls == []  # Never killed the live Edge process!
    assert initial_ctx.closed_called is False
    assert mgr._context is reattached_ctx
    assert mgr._chat_page is None and mgr._login_page is None
    assert mgr.context_generation == 1  # Unchanged on CDP reattach!
    assert mgr.cdp_reconnected_count == 1
    assert mgr.disconnect_recycle_count == 0
    snap = mgr.status_snapshot()
    assert snap["context_generation"] == 1
    assert snap["cdp_reconnected_count"] == 1
    assert snap["disconnect_recycle_count"] == 0
    assert snap["recent_disconnect_count"] == 0
    assert snap["disconnect_cooldown_remaining_s"] == 0.0
    await mgr.close()


@pytest.mark.asyncio
async def test_shared_browser_disconnect_backoff_storm_warning_normal_recycle_and_qr_reset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [1000.0]
    rss_box = [100.0]
    profile = tmp_path / "plugin_data" / "browser_profile"
    profile.mkdir(parents=True, exist_ok=True)
    cache_path = profile.parent / "douyin_cookies.json"
    cache_path.write_text(
        json.dumps({"cookies": [{"name": "sessionid", "value": "cached_sess_25"}]}),
        encoding="utf-8",
    )

    launched: list[_DisconnectableContext] = []

    async def _launch_fresh(**_kwargs: Any) -> Any:
        ctx = _DisconnectableContext(cookies=[], connected=True, pid=50000 + len(launched))
        launched.append(ctx)
        return ctx

    monkeypatch.setattr(
        "video_watch.providers.douyin.shared_browser.detect_browser_executables",
        lambda *_a, **_kw: [],
    )
    monkeypatch.setattr(
        "video_watch.providers.douyin.shared_browser._get_process_create_time",
        lambda _pid: 100.0,
    )
    monkeypatch.setattr(
        "video_watch.providers.douyin.shared_browser._is_same_process_alive",
        lambda _pid, _ctime=None: False,
    )

    warnings: list[str] = []
    monkeypatch.setattr(
        "video_watch.providers.douyin.shared_browser.logger.warning",
        lambda msg, *args: warnings.append(msg % args if args else str(msg)),
    )

    cfg = WatchConfig(
        browser_user_data_dir=str(profile),
        browser_channel="msedge",
        browser_headless=True,
        dm_max_rss_mb=500,
    )
    mgr = SharedBrowserManager(
        cfg,
        playwright_factory=_make_fake_playwright_factory(_launch_fresh),
        clock=lambda: now[0],
        rss_provider=lambda: rss_box[0],
    )

    # 1. Cold start -> context_generation=1 & auto-inject records last_cookie_inject_at
    async with mgr.temp_tab():
        pass
    assert len(launched) == 1
    assert mgr.context_generation == 1
    assert mgr.last_cookie_inject_at == 1000.0
    assert mgr.disconnect_cooldown_remaining_s() == 0.0

    # 2. First browser_disconnected (process dead, no CDP) -> allowed rebuild + 60s cooldown
    now[0] = 1010.0
    launched[-1].browser.connected = False
    async with mgr.temp_tab():
        pass
    assert len(launched) == 2
    assert mgr.context_generation == 2
    assert mgr.disconnect_recycle_count == 1
    assert mgr.disconnect_cooldown_remaining_s() == 60.0
    assert warnings == []

    # 3. Disconnect again inside 60s cooldown -> blocked with BrowserUnavailableError, NO relaunch!
    now[0] = 1030.0
    launched[-1].browser.connected = False
    with pytest.raises(BrowserUnavailableError) as exc_info:
        async with mgr.temp_tab():
            pass
    assert "冷却退避" in str(exc_info.value)
    assert "40" in str(exc_info.value)
    assert len(launched) == 2
    assert mgr._context is None

    # Subsequent call while _context is None and cooldown still active -> still blocked!
    now[0] = 1045.0
    with pytest.raises(BrowserUnavailableError) as exc_info2:
        async with mgr.temp_tab():
            pass
    assert "25" in str(exc_info2.value)
    assert len(launched) == 2

    # 4. After 60s cooldown expires -> rebuild succeeds cleanly
    now[0] = 1075.0
    async with mgr.temp_tab():
        pass
    assert len(launched) == 3
    assert mgr.context_generation == 3

    # 5. Disconnect #2 -> 120s backoff
    now[0] = 1080.0
    launched[-1].browser.connected = False
    async with mgr.temp_tab():
        pass
    assert mgr.disconnect_recycle_count == 2
    assert mgr.disconnect_cooldown_remaining_s() == 120.0
    assert warnings == []

    # 6. Disconnect #3 (within 15m window -> threshold=3) -> 240s backoff + storm warning!
    now[0] = 1210.0
    launched[-1].browser.connected = False
    async with mgr.temp_tab():
        pass
    assert mgr.disconnect_recycle_count == 3
    assert mgr.disconnect_cooldown_remaining_s() == 240.0
    assert any("频繁断连告警" in w for w in warnings)

    # 7. Disconnect #4 (within 15m window) -> backoff capped at 300s!
    now[0] = 1460.0
    launched[-1].browser.connected = False
    async with mgr.temp_tab():
        pass
    assert mgr.disconnect_recycle_count == 4
    assert mgr.disconnect_cooldown_remaining_s() == 300.0
    snap = mgr.status_snapshot()
    assert snap["context_generation"] == mgr.context_generation
    assert snap["disconnect_recycle_count"] == 4
    assert snap["recent_disconnect_count"] == 4
    assert snap["cdp_reconnected_count"] == 0
    assert snap["disconnect_cooldown_remaining_s"] == 300.0

    # 8. Normal rss_limit recycle during disconnect cooldown MUST NOT be blocked!
    now[0] = 1470.0
    prev_launches = len(launched)
    rss_box[0] = 900.0
    async with mgr.temp_tab():
        pass
    assert len(launched) == prev_launches + 1
    rss_box[0] = 100.0

    # 9. Explicit recycle() clears cooldown and is NEVER blocked!
    mgr._disconnect_cooldown_until = now[0] + 200.0
    await mgr.recycle()
    assert mgr.disconnect_cooldown_remaining_s() == 0.0

    # 10. Manual capture_login_qr_bytes() resets active disconnect cooldown so user is never blocked!
    mgr._disconnect_cooldown_until = now[0] + 250.0
    mgr._context = None
    _png, qr_res = await mgr.capture_login_qr_bytes()
    assert qr_res.ok is True
    assert mgr.disconnect_cooldown_remaining_s() == 0.0
    await mgr.close()
