"""Tests for proactive share routing (QQ × Douyin DM × Bilibili comment-@) and legacy config compatibility."""

from __future__ import annotations

import types
from pathlib import Path
from typing import Any

import pytest

from tests.test_companion_bridge import (
    FakeAudienceRef,
    FakeCompanionAPI,
    FakeScopeKind,
    FakeScopeRef,
    FakeTargetContext,
    _install_fake_companion_modules,
    _sample_bili_media,
    _sample_digest,
    _sample_douyin_media,
)
from video_watch.companion.bridge import CompanionBridge
from video_watch.companion.proactive import ProactiveBrowseOrchestrator, ProactiveConfig
from video_watch.companion.reactive import ReactiveConfig, VideoWatchService
from video_watch.models import BrowseCandidate, DmShareCardResult, VideoMedia, WatchConfig
from video_watch.store import WatchStore


class _TriPlatformCompanionAPI(FakeCompanionAPI):
    def __init__(self) -> None:
        super().__init__(targets=("10001", "88801"))

    def mobile_target_context(self, user_id: str) -> tuple[Any, Any, FakeTargetContext] | None:
        table = {
            "10001": ("default", "onebot-user:10001"),
            "88801": ("douyin_main", "douyin-user:88801"),
        }
        if user_id not in table:
            return None
        plat, subj = table[user_id]
        scope = FakeScopeRef("inst-1", plat, FakeScopeKind.PRIVATE, user_id)
        ctx = FakeTargetContext(
            key=f"private:{plat}:{user_id}",
            scope=scope,
            audience=FakeAudienceRef(scope=scope, recipients=(subj,)),
            role_binding={"role": "girlfriend", "revision": 1},
        )
        return self.controller.session, self.application, ctx


class _FakeCtx:
    def __init__(self) -> None:
        self.sent_messages: list[tuple[str, Any]] = []

    def get_platform_inst(self, platform_id: str) -> Any:
        mapping = {"default": "aiocqhttp", "douyin_main": "douyin"}
        if platform_id in mapping:
            return types.SimpleNamespace(
                meta=lambda name=mapping[platform_id], pid=platform_id: types.SimpleNamespace(name=name, id=pid)
            )
        return None

    async def send_message(self, umo: str, chain: Any) -> bool:
        self.sent_messages.append((umo, chain))
        return True


class _FakeMediaProvider:
    def __init__(self, media: VideoMedia) -> None:
        self.media = media
        self.downloaded: list[Path] = []

    async def fetch_media(self, _ref: Any, **_kwargs: Any) -> VideoMedia:
        return self.media

    async def download_video(self, _media: VideoMedia, dst: Path, **_kwargs: Any) -> Path:
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(b"\x00" * 2048)
        self.downloaded.append(dst)
        return dst

    async def fetch_popular(self, *, limit: int = 10) -> list[BrowseCandidate]:
        return [BrowseCandidate.from_media(self.media, source_channel="popular")]

    async def fetch_hot_search(self, limit: int = 10) -> list[Any]:
        return []


class _FakeDouyinDm:
    def __init__(self, *, ok: bool = True) -> None:
        self.ok = ok
        self.card_calls: list[tuple[str, str]] = []
        self.text_calls: list[tuple[str, str]] = []

    async def share_video_card(self, aweme_id: str, friend_name: str) -> DmShareCardResult:
        self.card_calls.append((aweme_id, friend_name))
        return DmShareCardResult(
            ok=self.ok,
            media_id=aweme_id,
            platform="douyin",
            target_friend=friend_name,
            error="" if self.ok else "CARD_FAIL",
            fallback_recommended=not self.ok,
        )

    async def send_text(self, friend_name: str, text: str) -> bool:
        self.text_calls.append((friend_name, text))
        return True


async def _build_routing_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    qq_mode: str = "off",
    dy_mode: str = "off",
    bili_qq_mode: str = "smart_video_miniapp_link",
    dy_card_ok: bool = True,
    daily_share_limit: int = 5,
    enable_bili_comment_at: bool = False,
):
    api = _TriPlatformCompanionAPI()
    _install_fake_companion_modules(monkeypatch, api)
    ctx = _FakeCtx()
    dy_http = _FakeMediaProvider(_sample_douyin_media())
    bi_http = _FakeMediaProvider(_sample_bili_media())
    dy_dm = _FakeDouyinDm(ok=dy_card_ok)
    store = WatchStore(tmp_path / "share_routing.sqlite3")
    await store.initialize()

    wcfg = WatchConfig(temp_dir=str(tmp_path / "work"))
    reactive = VideoWatchService(
        context=ctx,
        http_transport=dy_http,  # type: ignore[arg-type]
        browser_transport=None,
        bili_http_client=bi_http,  # type: ignore[arg-type]
        understand_engine=types.SimpleNamespace(),  # type: ignore[arg-type]
        store=store,
        watch_config=wcfg,
        reactive_config=ReactiveConfig(inject_keyframes_to_chat=False),
        thumb_cache_dir=tmp_path / "thumbs",
    )
    bridge = CompanionBridge(ctx, {"companion": {"prefer_private_companion": True}})
    pcfg = ProactiveConfig(
        qq_share_mode=qq_mode,  # type: ignore[arg-type]
        bilibili_qq_share_mode=bili_qq_mode,  # type: ignore[arg-type]
        douyin_share_mode=dy_mode,  # type: ignore[arg-type]
        douyin_target_friend_name="小明",
        douyin_card_fallback_to_link=True,
        cross_channel_context_hint=True,
        daily_share_limit=daily_share_limit,
        enable_bili_comment_at_share=enable_bili_comment_at,
    )
    orch = ProactiveBrowseOrchestrator(
        http_transport=dy_http,  # type: ignore[arg-type]
        browser_transport=None,
        bili_http_client=bi_http,  # type: ignore[arg-type]
        watch_service=reactive,
        bridge=bridge,
        store=store,
        watch_config=wcfg,
        proactive_config=pcfg,
        dm_client=dy_dm,  # type: ignore[arg-type]
    )
    return orch, api, ctx, dy_dm, bi_http, store


@pytest.mark.asyncio
async def test_douyin_card_only_plus_qq_message_only_with_cross_channel_hint(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    orch, api, ctx, dy_dm, _bi_http, store = await _build_routing_env(
        monkeypatch, tmp_path, qq_mode="message_only", dy_mode="card_only"
    )
    try:
        out = await orch.deliver_cross_channel_share(
            _sample_digest("douyin"), media=_sample_douyin_media()
        )
        assert out.accepted is True
        assert out.channel == "douyin+qq"
        assert out.delivered_count == 2
        assert len(dy_dm.card_calls) == 1
        assert dy_dm.card_calls[0][1] == "小明"

        assert len(api.proactive.contact_calls) == 1
        call = api.proactive.contact_calls[0]
        assert call["context"].scope.platform == "default"
        assert "我刚在抖音私信里把这条视频卡片分享给了对方" in call["intents"][0].thought.summary
        assert ctx.sent_messages == []
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_qq_bili_video_cleanup_and_retired_bili_dm_override_noop(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    orch, api, ctx, dy_dm, bi_http, store = await _build_routing_env(
        monkeypatch,
        tmp_path,
        qq_mode="video_and_message",
        dy_mode="off",
        enable_bili_comment_at=False,
    )
    try:
        # Bilibili DM is retired: channel_override="bilibili" with comment-@ off safely reports off.
        out_off = await orch.deliver_cross_channel_share(
            _sample_digest("bilibili"), channel_override="bilibili"
        )
        assert out_off.accepted is False
        assert out_off.reason == "all_share_channels_off"
        assert dy_dm.card_calls == []

        # Bilibili video sent to QQ video_and_message -> downloads via BilibiliHttpClient & cleans up MP4!
        out_qq = await orch.deliver_cross_channel_share(
            _sample_digest("bilibili"), media=_sample_bili_media(), channel_override="qq"
        )
        assert out_qq.accepted is True
        assert len(ctx.sent_messages) == 1
        assert ctx.sent_messages[0][0] == "default:FriendMessage:10001"
        assert len(bi_http.downloaded) == 1
        assert not bi_http.downloaded[0].exists()
        assert len(api.proactive.contact_calls) == 1
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_proactive_run_once_records_discovered_watches_and_shares(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    orch, api, _ctx, _dy_dm, _bi_http, store = await _build_routing_env(
        monkeypatch,
        tmp_path,
        qq_mode="message_only",
        dy_mode="off",
        bili_qq_mode="link_only",
    )
    orch.watch_service.understand_engine = types.SimpleNamespace(
        understand=lambda media, **_kw: _async_return(_sample_digest(media.platform, media.media_id))
    )
    try:
        res1 = await orch.run_once(respect_min_gap=False)
        assert res1.status == "shared"
        assert res1.candidates_discovered >= 1
        assert res1.candidates_after_triage == 1
        assert res1.share_outcome is not None and res1.share_outcome.accepted is True
        assert len(api.proactive.contact_calls) == 1

        # Second run deduplicates the already-shared Bilibili candidate cleanly
        res2 = await orch.run_once(respect_min_gap=False)
        assert res2.status == "no_new_candidates"
        assert res2.candidates_after_triage == 0
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_legacy_config_with_retired_bilibili_dm_keys_silently_ignored(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Issue #60 regression: legacy configs containing retired Bilibili DM keys load cleanly."""
    legacy_cfg: dict[str, Any] = {
        "proactive": {
            "qq_share_mode": "message_only",
            "bilibili_qq_share_mode": "link_only",
            "douyin_share_mode": "card_only",
            "bilibili_share_mode": "card_and_message",
            "bilibili_target_uid": "99901",
            "bilibili_target_name": "旧好友",
            "bilibili_card_fallback_to_link": False,
            "enable_bili_comment_at_share": True,
        },
        "bilibili_dm": {
            "watched_uids": ["99901"],
            "active_poll_seconds": 6,
            "legacy_extra_flag": True,
        },
        # Also tolerate retired flat top-level keys from older snapshots
        "bilibili_share_mode": "card_only",
        "bilibili_target_uid": "99901",
        "bilibili_target_name": "旧好友",
        "bilibili_card_fallback_to_link": False,
    }

    wcfg = WatchConfig.from_mapping(legacy_cfg)
    pcfg = ProactiveConfig.from_plugin_config(legacy_cfg)

    # Active fields still parse normally
    assert wcfg.qq_share_mode == "message_only"
    assert wcfg.bilibili_qq_share_mode == "link_only"
    assert wcfg.douyin_share_mode == "card_only"
    assert pcfg.qq_share_mode == "message_only"
    assert pcfg.bilibili_qq_share_mode == "link_only"
    assert pcfg.douyin_share_mode == "card_only"
    assert pcfg.enable_bili_comment_at_share is True

    # Retired share attributes are no longer exposed on WatchConfig / ProactiveConfig / status()
    for retired_watch_attr in (
        "bilibili_share_mode",
        "bili_share_target_uid",
        "bili_share_target_name",
        "bili_card_fallback_to_link",
    ):
        assert not hasattr(wcfg, retired_watch_attr)
    for retired_pro_attr in (
        "bilibili_share_mode",
        "bilibili_card_fallback_to_link",
        "bilibili_target_uid",
        "bilibili_target_name",
    ):
        assert not hasattr(pcfg, retired_pro_attr)

    orch, _api, _ctx, _dy_dm, _bi_http, store = await _build_routing_env(
        monkeypatch, tmp_path, qq_mode="message_only", dy_mode="off"
    )
    try:
        st = orch.status()
        assert "bilibili_share_mode" not in st
        assert "bilibili_card_fallback_to_link" not in st
    finally:
        await store.close()


async def _async_return(val: Any) -> Any:
    return val
