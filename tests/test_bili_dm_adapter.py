"""Tests for BilibiliPlatformAdapter (pure HTTP) and DouyinPlatformAdapter parity."""

from __future__ import annotations

import asyncio
import types
from pathlib import Path
from typing import Any

import pytest

from video_watch.models import DmMessage, WatchConfig
from video_watch.providers.base import (
    AuthExpiredError,
    BilibiliTransportError,
    BrowserUnavailableError,
    CaptchaError,
    DouyinTransportError,
    LoginWallError,
    RateLimitError,
)
from video_watch.providers.bilibili.dm_adapter import (
    BilibiliMessageEvent,
    BilibiliPlatformAdapter,
    Image,
    MessageChain,
    Plain,
    bind_bilibili_runtime,
    build_astrbot_message_from_bili_dm,
    unbind_bilibili_runtime,
)
from video_watch.providers.douyin import dm_adapter as douyin_dm_adapter_mod
from video_watch.providers.douyin.dm_client import DouyinDmClient
from video_watch.providers.douyin.dm_adapter import (
    DouyinPlatformAdapter,
    bind_shared_runtime,
    build_astrbot_message_from_dm,
    extract_peer_uid_from_conv_id,
    unbind_shared_runtime,
)
from video_watch.url_parser import extract_media_refs_from_event


class _FakeBiliAuth:
    def __init__(self, *, logged_in: bool = True, self_mid: int = 11111) -> None:
        self._logged = logged_in
        self.self_mid = self_mid

    def is_logged_in(self) -> bool:
        return self._logged


class _FakeBiliDmClient:
    def __init__(self, batches: list[list[DmMessage]] | None = None) -> None:
        self.batches = list(batches or [])
        self.poll_include_self_flags: list[bool] = []
        self.sent_texts: list[tuple[str, str]] = []
        self.sent_images: list[tuple[str, Any]] = []
        self.fail_send_text = False
        self.raise_on_send: Exception | None = None

    async def poll_conversation(
        self,
        talker_uid: int | str,
        *,
        begin_seqno: int = 0,
        sender_nickname: str = "",
        include_self: bool = False,
        **_kwargs: Any,
    ) -> list[DmMessage]:
        self.poll_include_self_flags.append(bool(include_self))
        if not self.batches:
            return []
        return self.batches.pop(0)

    async def send_text(self, receiver_uid: int | str, text: str, **_kwargs: Any) -> list[int]:
        if self.raise_on_send is not None:
            raise self.raise_on_send
        if self.fail_send_text:
            return []
        self.sent_texts.append((str(receiver_uid), text))
        return [9001]

    async def send_image(self, receiver_uid: int | str, payload: Any) -> int:
        if self.raise_on_send is not None:
            raise self.raise_on_send
        self.sent_images.append((str(receiver_uid), payload))
        return 9002


@pytest.mark.asyncio
async def test_bili_adapter_contract_bootstrap_card_and_peer_persistence(tmp_path: Path) -> None:
    auth = _FakeBiliAuth(logged_in=True, self_mid=11111)
    boot_msg = DmMessage(
        platform="bilibili",
        server_id=1001,
        seqno=10,
        conv_id="22222",
        sender_uid="22222",
        sender_nickname="小哔",
        type_code=1,
        text="历史消息不应重放",
    )
    boot_self_msg = DmMessage(
        platform="bilibili",
        server_id=10015,
        seqno=12,
        conv_id="22222",
        sender_uid="11111",
        sender_nickname="我自己",
        type_code=1,
        text="我刚发出的历史消息",
    )
    card_msg = DmMessage(
        platform="bilibili",
        server_id=1002,
        seqno=13,
        conv_id="22222",
        sender_uid="22222",
        sender_nickname="小哔",
        type_code=7,
        text="[分享了B站视频《高能剪辑》] https://www.bilibili.com/video/BV1GJ411x7h7",
        shared_media_id="BV1GJ411x7h7",
        shared_platform="bilibili",
        shared_media_hint="video",
        shared_title="高能剪辑",
        shared_author="测试UP",
    )
    dm_client = _FakeBiliDmClient(batches=[[boot_msg, boot_self_msg], [card_msg]])
    peer_map = tmp_path / "bili_peer_map.json"
    bind_bilibili_runtime(
        auth,  # type: ignore[arg-type]
        dm_client,  # type: ignore[arg-type]
        watch_config=WatchConfig(bili_inter_bubble_delay_min_s=0.0, bili_inter_bubble_delay_max_s=0.0),
        temp_dir=tmp_path / "tmp",
        peer_map_path=peer_map,
    )
    try:
        queue: asyncio.Queue[Any] = asyncio.Queue()
        adapter = BilibiliPlatformAdapter(
            {"id": "bilibili_main", "type": "bilibili", "enable": True, "watched_uids": ["22222"]},
            {},
            queue,
        )
        # Verify exact AstrBot + private_companion contract
        meta = adapter.meta()
        assert meta.name == "bilibili"
        assert meta.id == "bilibili_main"
        assert meta.support_streaming_message is False
        assert meta.support_proactive_message is True
        assert adapter.appid == "bilibili_main"
        assert adapter.app_id == "bilibili_main"

        client1 = adapter.get_client()
        client2 = adapter.get_client()
        assert client1 is not None and client1 is client2
        assert client1.is_shutting_down is False
        assert client1.is_closed() is False

        # Poll 1: bootstrap passes include_self=True, captures self-sent seqno=12, preserves peer nickname="小哔"
        assert await adapter.poll_once() == 0
        assert dm_client.poll_include_self_flags == [True]
        assert adapter._high_water_seqnos["22222"] == 12
        assert adapter._peer_nicknames["22222"] == "小哔"
        assert queue.empty()
        assert peer_map.is_file()

        # Poll 2: subsequent poll uses include_self=False and commits BilibiliMessageEvent
        assert await adapter.poll_once() == 1
        assert dm_client.poll_include_self_flags == [True, False]
        ev = queue.get_nowait()
        assert isinstance(ev, BilibiliMessageEvent)
        assert ev.bot is client1
        assert ev.adapter is adapter
        assert ev.session_id == "22222"
        assert ev.message_str.count("https://www.bilibili.com/video/BV1GJ411x7h7") == 1
        refs = extract_media_refs_from_event(ev)
        assert len(refs) == 1
        assert refs[0].platform == "bilibili"
        assert refs[0].media_id == "BV1GJ411x7h7"

        # Restart adapter -> loads persisted peer nickname from bili_peer_map.json
        adapter2 = BilibiliPlatformAdapter(
            {"id": "bilibili_main", "type": "bilibili", "enable": True, "watched_uids": ["22222"]},
            {},
            asyncio.Queue(),
        )
        assert adapter2._peer_nicknames.get("22222") == "小哔"
        await adapter2.terminate()
        await adapter.terminate()
        assert adapter.get_client() is None
        assert client1.is_closed() is True
    finally:
        unbind_bilibili_runtime()


@pytest.mark.asyncio
async def test_bili_adapter_outbound_send_streaming_and_fail_loud(tmp_path: Path) -> None:
    auth = _FakeBiliAuth(logged_in=True, self_mid=11111)
    dm_client = _FakeBiliDmClient()
    bind_bilibili_runtime(
        auth,  # type: ignore[arg-type]
        dm_client,  # type: ignore[arg-type]
        watch_config=WatchConfig(bili_inter_bubble_delay_min_s=0.0, bili_inter_bubble_delay_max_s=0.0),
    )
    try:
        adapter = BilibiliPlatformAdapter(
            {"id": "bilibili_main", "type": "bilibili", "enable": True, "watched_uids": ["22222"]},
            {},
            asyncio.Queue(),
        )
        img_file = tmp_path / "pic.png"
        img_file.write_bytes(b"\x89PNG\r\n\x1a\nfake")

        # 1. Text + Image + droppable Record/Poke
        record_comp = types.SimpleNamespace(type="Record", file="voice.wav")
        poke_comp = types.SimpleNamespace(type="Poke")
        chain = MessageChain([Plain("你好呀"), record_comp, poke_comp, Image.fromFileSystem(str(img_file))])
        session = types.SimpleNamespace(session_id="22222")
        await adapter.send_by_session(session, chain)
        assert dm_client.sent_texts == [("22222", "你好呀")]
        assert len(dm_client.sent_images) == 1

        # 2. Streaming chunk collection via BilibiliMessageEvent.send_streaming
        abm = build_astrbot_message_from_bili_dm(
            DmMessage(platform="bilibili", server_id=5, seqno=5, conv_id="22222", sender_uid="22222", text="hi"),
            peer_nickname="小哔",
            self_id="11111",
        )
        ev = BilibiliMessageEvent(
            "hi", abm, adapter.meta(), "22222", adapter=adapter, client=adapter.get_client()
        )

        async def _gen():
            yield MessageChain([Plain("第一段")])
            yield MessageChain([Plain("第二段")])

        await ev.send_streaming(_gen())
        assert dm_client.sent_texts[-1] == ("22222", "第一段第二段")

        # 3. Fail-loud on non-numeric session_id
        with pytest.raises(BilibiliTransportError):
            await adapter.send_by_session(types.SimpleNamespace(session_id="not_a_uid"), MessageChain([Plain("hi")]))

        # 4. Fail-loud on empty send_text return
        dm_client.fail_send_text = True
        with pytest.raises(BilibiliTransportError):
            await adapter.send_by_session(session, MessageChain([Plain("hi")]))
        dm_client.fail_send_text = False

        # 5. AuthExpiredError flips get_client() -> None
        dm_client.raise_on_send = AuthExpiredError("expired")
        with pytest.raises(AuthExpiredError):
            await adapter.send_by_session(session, MessageChain([Plain("hi")]))
        assert adapter.get_client() is None

        # 6. RateLimitError marks rate-limited & get_client() -> None until cleared
        adapter.clear_rate_limit()
        assert adapter.get_client() is not None
        dm_client.raise_on_send = RateLimitError("21046")
        with pytest.raises(RateLimitError):
            await adapter.send_by_session(session, MessageChain([Plain("hi")]))
        assert adapter.is_rate_limited() is True
        assert adapter.get_client() is None
        adapter.clear_rate_limit()
        assert adapter.get_client() is not None
        await adapter.terminate()
    finally:
        unbind_bilibili_runtime()


@pytest.mark.asyncio
async def test_douyin_adapter_regression_parity(tmp_path: Path) -> None:
    assert extract_peer_uid_from_conv_id("0:1:100:200", "100") == "200"
    msg = DmMessage(
        platform="douyin",
        server_id=103,
        conv_id="0:1:100:200",
        sender_uid="200",
        shared_media_id="7660875690212492466",
        shared_platform="douyin",
        shared_media_hint="video",
        text="[转发视频] https://www.douyin.com/video/7660875690212492466",
        image_bytes_list=[(b"\xff\xd8\xff\xe0JPEG", ".jpg")],
    )
    abm = build_astrbot_message_from_dm(
        msg, friend_name="小明", self_id="100", inbound_image_dir=tmp_path / "imgs"
    )
    assert abm.message_str.count("https://www.douyin.com/video/7660875690212492466") == 1
    assert (tmp_path / "imgs" / "dm_103_01.jpg").is_file()

    # Fail-loud when unhealthy
    unbind_shared_runtime()
    dy_adapter = DouyinPlatformAdapter({"id": "douyin_main", "type": "douyin"}, {}, asyncio.Queue())
    with pytest.raises(DouyinTransportError):
        await dy_adapter.send_by_session(types.SimpleNamespace(session_id="200"), MessageChain([Plain("hi")]))
    await dy_adapter.terminate()


@pytest.mark.asyncio
async def test_douyin_adapter_poll_error_exponential_backoff_and_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unbind_shared_runtime()
    adapter = DouyinPlatformAdapter(
        {
            "id": "douyin_main",
            "type": "douyin",
            "enable": True,
            "watched_conversations": ["测试好友"],
            "active_poll_seconds": 4,
            "idle_poll_seconds": 30,
        },
        {},
        asyncio.Queue(),
    )
    try:
        # 1. Direct _next_poll_delay formula checks: 30 -> 60 -> 120 -> 180 -> 180
        adapter._poll_state = "idle"
        expected_delays = [30.0, 60.0, 120.0, 180.0, 180.0]
        for err_count, expected in enumerate(expected_delays, start=1):
            adapter._consecutive_poll_errors = err_count
            assert adapter._next_poll_delay() == expected

        # Waiting / captcha states are never overridden by normal error backoff
        adapter._consecutive_poll_errors = 4
        for waiting_state in ("waiting_runtime", "waiting_login", "no_watched_conversations", "waiting_custom"):
            adapter._poll_state = waiting_state
            assert adapter._next_poll_delay() == 8.0
        adapter._poll_state = "captcha_paused"
        assert adapter._next_poll_delay() == 30.0

        # 2. Full run() loop: 5 consecutive failures -> exponential backoff -> 6th success resets to 0
        adapter._poll_state = "idle"
        adapter._reset_poll_error_state()
        outcomes: list[Any] = [
            DouyinTransportError("transient error"),
            DouyinTransportError("transient error"),
            DouyinTransportError("transient error"),
            DouyinTransportError("transient error"),
            DouyinTransportError("transient error"),
            0,
        ]
        recorded_delays: list[float] = []
        poll_idx = 0

        async def _fake_poll_once() -> int:
            nonlocal poll_idx
            item = outcomes[poll_idx]
            poll_idx += 1
            if isinstance(item, BaseException):
                raise item
            adapter._poll_state = "idle"
            return int(item)

        async def _fake_wait_for(coro: Any, timeout: float) -> Any:
            coro.close()
            recorded_delays.append(float(timeout))
            if poll_idx >= len(outcomes):
                adapter._stop_event.set()
                return True
            raise asyncio.TimeoutError

        monkeypatch.setattr(adapter, "poll_once", _fake_poll_once)
        monkeypatch.setattr(douyin_dm_adapter_mod.asyncio, "wait_for", _fake_wait_for)

        await adapter.run()
        assert recorded_delays == [30.0, 60.0, 120.0, 180.0, 180.0, 30.0]
        assert adapter._consecutive_poll_errors == 0
        assert adapter._last_warn_error_key == ""
        assert adapter._same_error_streak == 0
        assert adapter.status_snapshot()["consecutive_poll_errors"] == 0

        # 3. CaptchaError & LoginWallError keep existing states and do NOT increment _consecutive_poll_errors
        captcha_marks: list[str] = []
        fake_mgr = types.SimpleNamespace(
            is_logged_in=True,
            is_shutting_down=False,
            set_dm_pinned=lambda _p: None,
            mark_captcha=lambda reason: captcha_marks.append(reason),
        )
        adapter._shared_browser = fake_mgr  # type: ignore[assignment]
        special_outcomes: list[BaseException] = [
            LoginWallError("need login"),
            CaptchaError("verify slider"),
        ]
        special_delays: list[float] = []
        s_idx = 0

        async def _fake_poll_special() -> int:
            nonlocal s_idx
            exc = special_outcomes[s_idx]
            s_idx += 1
            raise exc

        async def _fake_wait_special(coro: Any, timeout: float) -> Any:
            coro.close()
            special_delays.append(float(timeout))
            if s_idx >= len(special_outcomes):
                adapter._stop_event.set()
                return True
            raise asyncio.TimeoutError

        monkeypatch.setattr(adapter, "poll_once", _fake_poll_special)
        monkeypatch.setattr(douyin_dm_adapter_mod.asyncio, "wait_for", _fake_wait_special)

        await adapter.run()
        assert adapter._consecutive_poll_errors == 0
        assert adapter._poll_state == "captcha_paused"
        assert captcha_marks == ["verify slider"]
        assert special_delays == [8.0, 30.0]

        # 4. Transition from waiting_login -> logged in -> poll_conversation error engages backoff
        adapter2 = DouyinPlatformAdapter(
            {
                "id": "douyin_main",
                "type": "douyin",
                "enable": True,
                "watched_conversations": ["测试好友"],
                "idle_poll_seconds": 30,
            },
            {},
            asyncio.Queue(),
        )
        try:
            adapter2._poll_state = "waiting_login"
            adapter2._shared_browser = types.SimpleNamespace(
                is_logged_in=True,
                captcha_tripped=False,
                is_shutting_down=False,
                set_dm_pinned=lambda _p: None,
            )  # type: ignore[assignment]

            class _FailingDmClient:
                is_ready = True

                async def poll_conversation(self, *_a: Any, **_kw: Any) -> list[Any]:
                    raise DouyinTransportError("Conversation '测试好友' not found in visible /chat list")

            adapter2._dm_client = _FailingDmClient()  # type: ignore[assignment]
            with pytest.raises(DouyinTransportError):
                await adapter2.poll_once()
            assert adapter2._poll_state == "polling"
            adapter2._record_poll_error(DouyinTransportError("Conversation '测试好友' not found in visible /chat list"))
            assert adapter2._next_poll_delay() == 30.0
            adapter2._record_poll_error(DouyinTransportError("Conversation '测试好友' not found in visible /chat list"))
            assert adapter2._next_poll_delay() == 60.0
        finally:
            await adapter2.terminate()
    finally:
        await adapter.terminate()
        unbind_shared_runtime()


@pytest.mark.asyncio
async def test_douyin_adapter_poll_error_warn_throttling_and_chinese_hint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unbind_shared_runtime()
    adapter = DouyinPlatformAdapter(
        {
            "id": "douyin_main",
            "type": "douyin",
            "enable": True,
            "watched_conversations": ["测试好友"],
            "idle_poll_seconds": 30,
        },
        {},
        asyncio.Queue(),
    )
    warns: list[str] = []
    debugs: list[str] = []

    class _CaptureLogger:
        def info(self, msg: str, *args: Any) -> None:
            pass

        def warning(self, msg: str, *args: Any) -> None:
            warns.append(msg % args if args else str(msg))

        def debug(self, msg: str, *args: Any) -> None:
            debugs.append(msg % args if args else str(msg))

    monkeypatch.setattr(douyin_dm_adapter_mod, "logger", _CaptureLogger())
    try:
        adapter._poll_state = "idle"
        chat_missing_err = "Conversation '测试好友' not found in visible /chat list (seen 3 items)"
        get_conv_err = "Could not capture get_by_conversation (real_conv_id, short_id) for '测试好友'"
        generic_err = "temporary network reset"

        # 1st..6th identical errors:
        # #1 -> WARN + Chinese hint
        # #2..#4 -> DEBUG only
        # #5 -> summary WARN ("Douyin DM poll still failing (streak=5, next_retry=180s): ...")
        # #6 -> DEBUG only
        for step in range(1, 7):
            adapter._record_poll_error(DouyinTransportError(chat_missing_err))
            if step == 1:
                assert len(warns) == 1
                assert len(debugs) == 0
                assert "排查提示" in warns[0]
                assert "/chat" in warns[0]
                assert "昵称" in warns[0]
            elif step in (2, 3, 4):
                assert len(warns) == 1
                assert len(debugs) == step - 1
            elif step == 5:
                assert len(warns) == 2
                assert len(debugs) == 3
                assert "Douyin DM poll still failing (streak=5, next_retry=180s):" in warns[1]
                assert chat_missing_err in warns[1]
            elif step == 6:
                assert len(warns) == 2
                assert len(debugs) == 4

        # Different error with get_by_conversation -> resets same_error_streak to 1, fresh WARN + Chinese hint
        adapter._record_poll_error(DouyinTransportError(get_conv_err))
        assert adapter._same_error_streak == 1
        assert adapter._consecutive_poll_errors == 7
        assert len(warns) == 3
        assert "排查提示" in warns[2]
        assert "get_by_conversation" in warns[2]

        # Generic error -> resets same_error_streak to 1, fresh WARN without /chat hint
        adapter._record_poll_error(RuntimeError(generic_err))
        assert adapter._same_error_streak == 1
        assert adapter._consecutive_poll_errors == 8
        assert len(warns) == 4
        assert "排查提示" not in warns[3]
        assert generic_err in warns[3]

        # Success resets error state so next identical error logs fresh 1st-occurrence WARN
        adapter._reset_poll_error_state()
        assert adapter._consecutive_poll_errors == 0
        assert adapter._last_warn_error_key == ""
        assert adapter._same_error_streak == 0

        adapter._record_poll_error(DouyinTransportError(chat_missing_err))
        assert adapter._consecutive_poll_errors == 1
        assert adapter._same_error_streak == 1
        assert len(warns) == 5
        assert "排查提示" in warns[4]
    finally:
        await adapter.terminate()
        unbind_shared_runtime()


@pytest.mark.asyncio
async def test_douyin_dm_client_ensure_chat_ready_rebuild_stabilization_and_login_wall() -> None:
    from contextlib import asynccontextmanager

    class _FakePage:
        def __init__(self, url: str = "https://www.douyin.com/chat") -> None:
            self.url = url
            self.login_modal = False
            self.conv_sequence: list[list[dict[str, Any]]] = []

        async def evaluate(self, script: str, args: Any = None) -> Any:
            if "loginSels" in script:
                return self.login_modal
            if self.conv_sequence:
                return self.conv_sequence.pop(0)
            return []

    class _FakeSharedBrowser:
        def __init__(self, page: _FakePage) -> None:
            self.config = WatchConfig()
            self.page = page
            self.is_logged_in = True
            self.captcha_tripped = False
            self.self_avatar = ""
            self.context_generation = 1
            self.last_cookie_inject_at = 1_700_000_000.0
            self.cookies_ok = True
            self.uid_sequence: list[tuple[str, str]] = []
            self.dm_pinned = False

        def is_closed(self) -> bool:
            return False

        def set_dm_pinned(self, pinned: bool) -> None:
            self.dm_pinned = pinned

        async def _page_has_captcha(self, _page: Any) -> str:
            return ""

        async def _check_login_cookies_locked(self) -> bool:
            return self.cookies_ok

        async def _read_self_user_info(self, _page: Any) -> tuple[str, str]:
            if self.uid_sequence:
                return self.uid_sequence.pop(0)
            return "", ""

        @asynccontextmanager
        async def chat_tab(self, ensure_url: bool = True):
            yield self.page

    # Scenario A: rebuild + cookie injection clears stale conv_cache and waits for /chat list hydration
    page = _FakePage()
    page.conv_sequence = [[], [{"idx": 0, "title": "测试好友"}]]
    mgr = _FakeSharedBrowser(page)
    mgr.uid_sequence = [("", ""), ("", "")]

    client = DouyinDmClient(mgr, WatchConfig())  # type: ignore[arg-type]
    client._post_rebuild_ready_wait_s = 1.0
    client.conv_cache["测试好友"] = ("0:1:100:200", 999)
    client._peer_nick_cache["200"] = "测试好友"

    assert client.is_ready is False
    uid, nick = await client.ensure_chat_ready(self_uid_poll_s=0.02)
    assert (uid, nick) == ("", "")
    assert client.conv_cache == {}
    assert client._peer_nick_cache == {}
    assert client._seen_context_generation == 1
    assert client.is_ready is True

    # Scenario A2: subsequent generation bump clears cache again and hydrates self_uid immediately
    mgr.context_generation = 2
    client.conv_cache["测试好友"] = ("0:1:100:200", 1000)
    mgr.uid_sequence = [("10086", "测试小号")]
    assert client.is_ready is False
    uid2, nick2 = await client.ensure_chat_ready(self_uid_poll_s=0.02)
    assert (uid2, nick2) == ("10086", "测试小号")
    assert client.conv_cache == {}
    assert client._seen_context_generation == 2
    assert client.is_ready is True

    # reset_session_state resets _seen_context_generation to -1
    client.reset_session_state()
    assert client._seen_context_generation == -1

    # Scenario B1: rebuild redirected to sso/login URL -> explicit LoginWallError (does NOT advance generation)
    mgr.context_generation = 3
    page.url = "https://sso.douyin.com/login/?next=/chat"
    with pytest.raises(LoginWallError, match="login wall after browser rebuild"):
        await client.ensure_chat_ready(self_uid_poll_s=0.02)
    assert client._seen_context_generation == -1

    # Scenario B2: rebuild stays on /chat but shows visible login modal -> explicit LoginWallError
    page.url = "https://www.douyin.com/chat"
    page.login_modal = True
    with pytest.raises(LoginWallError, match="login wall after browser rebuild"):
        await client.ensure_chat_ready(self_uid_poll_s=0.02)
    assert client._seen_context_generation == -1

    # Scenario C: legacy mock shared_browser without context_generation -> 0ms backward compatible path
    class _LegacySharedBrowser:
        config = WatchConfig()
        is_logged_in = True
        captcha_tripped = False
        self_avatar = ""

        def is_closed(self) -> bool:
            return False

        def set_dm_pinned(self, _pinned: bool) -> None:
            pass

        async def _page_has_captcha(self, _page: Any) -> str:
            return ""

        async def _check_login_cookies_locked(self) -> bool:
            return True

        async def _read_self_user_info(self, _page: Any) -> tuple[str, str]:
            return "99999", "旧桩"

        @asynccontextmanager
        async def chat_tab(self, ensure_url: bool = True):
            yield _FakePage()

    legacy_client = DouyinDmClient(_LegacySharedBrowser(), WatchConfig())  # type: ignore[arg-type]
    legacy_client.conv_cache["旧好友"] = ("0:1:99999:88888", 777)
    assert legacy_client.is_ready is True
    assert await legacy_client.ensure_chat_ready() == ("99999", "旧桩")
    assert "旧好友" in legacy_client.conv_cache


@pytest.mark.asyncio
async def test_douyin_adapter_browser_cooldown_delay_and_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unbind_shared_runtime()
    adapter = DouyinPlatformAdapter(
        {
            "id": "douyin_main",
            "type": "douyin",
            "enable": True,
            "watched_conversations": ["测试好友"],
            "active_poll_seconds": 4,
            "idle_poll_seconds": 18,
        },
        {},
        asyncio.Queue(),
    )
    cooldown_state = {"rem": 65.0}
    fake_mgr = types.SimpleNamespace(
        is_logged_in=True,
        is_shutting_down=False,
        captcha_tripped=False,
        set_dm_pinned=lambda _p: None,
        disconnect_cooldown_remaining_s=lambda: cooldown_state["rem"],
    )
    adapter._shared_browser = fake_mgr  # type: ignore[assignment]

    try:
        # Direct _next_poll_delay floor check for short cooldown vs long cooldown
        adapter._poll_state = "browser_cooldown"
        adapter._browser_cooldown_s = 60.0
        assert adapter._next_poll_delay() == 62.0
        adapter._browser_cooldown_s = 5.0
        assert adapter._next_poll_delay() == 18.0  # max(15, 7, idle=18)

        adapter._poll_state = "idle"
        adapter._reset_poll_error_state()

        # Full run() loop:
        # 1) BrowserUnavailableError during 65s cooldown -> delay=67s, _consecutive_poll_errors stays 0
        # 2) BrowserUnavailableError during 120s cooldown -> delay=122s, _consecutive_poll_errors stays 0
        # 3) BrowserUnavailableError with rem=0 -> normal error handling, _consecutive_poll_errors=1, delay=18s
        # 4) Recovery poll_once()=0 -> _browser_cooldown_s=0.0, _consecutive_poll_errors=0, delay=18s
        step = {"idx": 0}
        delays: list[float] = []
        states_after: list[tuple[str, float, int]] = []

        async def _fake_poll_once() -> int:
            idx = step["idx"]
            step["idx"] += 1
            if idx == 0:
                cooldown_state["rem"] = 65.0
                raise BrowserUnavailableError("冷却退避 65 秒后再重连")
            if idx == 1:
                cooldown_state["rem"] = 120.0
                raise BrowserUnavailableError("冷却退避 120 秒后再重连")
            if idx == 2:
                cooldown_state["rem"] = 0.0
                raise BrowserUnavailableError("browser binary missing")
            cooldown_state["rem"] = 0.0
            adapter._poll_state = "idle"
            return 0

        async def _fake_wait_for(coro: Any, timeout: float) -> Any:
            coro.close()
            delays.append(float(timeout))
            states_after.append(
                (adapter._poll_state, adapter._browser_cooldown_s, adapter._consecutive_poll_errors)
            )
            if step["idx"] >= 4:
                adapter._stop_event.set()
                return True
            raise asyncio.TimeoutError

        monkeypatch.setattr(adapter, "poll_once", _fake_poll_once)
        monkeypatch.setattr(douyin_dm_adapter_mod.asyncio, "wait_for", _fake_wait_for)

        await adapter.run()
        assert delays == [67.0, 122.0, 18.0, 18.0]
        assert states_after == [
            ("browser_cooldown", 65.0, 0),
            ("browser_cooldown", 120.0, 0),
            ("polling", 0.0, 1),
            ("idle", 0.0, 0),
        ]
        assert adapter._browser_cooldown_s == 0.0
        assert adapter._consecutive_poll_errors == 0
        assert adapter.status_snapshot()["browser_cooldown_s"] == 0.0
    finally:
        await adapter.terminate()
        unbind_shared_runtime()
