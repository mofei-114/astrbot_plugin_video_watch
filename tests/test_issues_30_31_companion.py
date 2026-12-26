"""Tests for Issue #31 (proactive target auth filtering & CORE priority) and Issue #30 (Tier-3.5 fallback & watch timeout)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from video_watch.companion.bridge import CompanionBridge, CompanionBridgeConfig
from video_watch.companion.comment_interact import (
    BilibiliCommentInteractor,
    CommentInteractConfig,
    DouyinCommentInteractor,
)
from video_watch.companion.proactive import ProactiveBrowseOrchestrator, ProactiveConfig
from video_watch.companion.reactive import ReactiveConfig, VideoWatchService
from video_watch.media.understand import (
    VideoUnderstandingEngine,
    _validate_public_cover_url,
    build_metadata_only_digest,
)
from video_watch.models import (
    VideoAuthor,
    VideoComment,
    VideoDigest,
    VideoMedia,
    WatchConfig,
)
from video_watch.providers.base import MediaTooLargeError
from video_watch.providers.bilibili.comment_client import CommentInboxItem
from video_watch.providers.douyin.comment_client import DouyinCommentInboxItem
from video_watch.store import WatchStore


# ---------------------------------------------------------------------------
# Issue #31 Fakes (Zero real UIDs / cookies / secrets)
# ---------------------------------------------------------------------------


@dataclass
class _FakeScope:
    platform: str
    native_scope_id: str
    platform_name: str = "aiocqhttp"


@dataclass
class _FakeRoleBinding:
    persona_id: str = "persona_default"


@dataclass
class _FakeTargetContext:
    scope: _FakeScope
    audience: str = "private"
    key: str = ""
    role_binding: _FakeRoleBinding = field(default_factory=_FakeRoleBinding)

    def __post_init__(self) -> None:
        if not self.key:
            self.key = f"{self.scope.platform}:{self.scope.native_scope_id}"


@dataclass
class _FakeOutcome:
    is_success: bool = True
    value: Any = None
    error: Any = None


@dataclass
class _FakeTaskRecord:
    task_id: str = "task-31"
    state: str = "succeeded"
    result_ref: str = "contact-ok-31"


@dataclass
class _FakeRunResult:
    task: _FakeTaskRecord = field(default_factory=_FakeTaskRecord)


class _FakeSources:
    def __init__(self) -> None:
        self.published: list[Any] = []

    def publish(self, record: Any, *, observed_at: datetime | None = None) -> _FakeOutcome:
        self.published.append((record, observed_at))
        return _FakeOutcome(is_success=True)


class _FakeProactiveService:
    def __init__(self, *, denied_ids: set[str] | None = None) -> None:
        self.denied_ids = set(denied_ids or ())
        self.sources = _FakeSources()
        self.contact_calls: list[dict[str, Any]] = []

    def proactive_denied(self, ctx: Any, *, at: datetime | None = None) -> bool:
        _ = at
        uid = str(getattr(getattr(ctx, "scope", None), "native_scope_id", "") or "")
        return uid in self.denied_ids

    async def contact(self, ctx: Any, opportunity: Any, intents: Any, **kwargs: Any) -> _FakeOutcome:
        self.contact_calls.append(
            {"ctx": ctx, "opportunity": opportunity, "intents": intents, "kwargs": kwargs}
        )
        return _FakeOutcome(is_success=True, value=_FakeRunResult())


class _FakeMultiTargetPCAPI:
    version = "7.5.2"

    def __init__(
        self,
        *,
        candidates: tuple[str, ...],
        core_candidates: tuple[str, ...] = (),
        denied_ids: set[str] | None = None,
        platforms: dict[str, str] | None = None,
        expose_core_api: bool = True,
        expose_proactive_denied: bool = True,
    ) -> None:
        self._candidates = tuple(candidates)
        self._core_candidates = tuple(core_candidates)
        self._platforms = dict(platforms or {})
        svc = _FakeProactiveService(denied_ids=denied_ids)
        self.proactive: Any = (
            svc
            if expose_proactive_denied
            else SimpleNamespace(sources=svc.sources, contact=svc.contact, contact_calls=svc.contact_calls)
        )
        self._expose_core_api = expose_core_api
        self.application = SimpleNamespace(
            proactive=self.proactive,
            now=lambda: datetime(2026, 12, 14, 1, 0, tzinfo=timezone.utc),
            runtime=None,
        )
        self.controller = SimpleNamespace(
            native_extensions=SimpleNamespace(
                persona_guard=lambda _s, _r: {"prompt": "自然活泼的陪伴角色人设"}
            )
        )

    def mobile_pairing_candidates(self) -> tuple[str, ...]:
        return self._candidates

    def __getattr__(self, name: str) -> Any:
        if name == "mobile_core_pairing_candidates" and self._expose_core_api:
            return lambda: self._core_candidates
        raise AttributeError(name)

    def mobile_target_context(self, user_id: str) -> tuple[Any, Any, Any] | None:
        if user_id not in self._candidates and user_id not in self._core_candidates:
            return None
        plat = self._platforms.get(user_id, "aiocqhttp_main")
        return SimpleNamespace(user_id=user_id), self.application, _FakeTargetContext(_FakeScope(plat, user_id))


def _install_fake_pc(monkeypatch: pytest.MonkeyPatch, api: Any) -> None:
    import sys
    import types

    mod_main = "data.plugins.astrbot_plugin_private_companion.main"
    main_mod = types.ModuleType(mod_main)
    main_mod.PLUGIN_VERSION = getattr(api, "version", "7.5.2")  # type: ignore[attr-defined]
    main_mod.get_private_companion_api = lambda: api  # type: ignore[attr-defined]

    @dataclass
    class VersionRef:
        lineage_id: str
        revision: int

    @dataclass
    class SourceRef:
        source_id: str
        owner: str
        scope: Any
        version: Any
        issued_at: Any
        expires_at: Any

    @dataclass
    class SourceRecord:
        reference: Any
        audience: Any
        content_hash: str
        payload: str
        state: Any
        governance_revision: int

    @dataclass
    class Opportunity:
        opportunity_id: str
        scope: Any
        opened_at: Any
        expires_at: Any

    @dataclass
    class EvidenceSnapshot:
        scope: Any
        captured_at: Any
        sources: tuple[Any, ...]

    class ThoughtKind:
        CONVERSATION = "conversation"

    @dataclass
    class Thought:
        thought_id: str
        opportunity: Any
        kind: str
        summary: str
        evidence: Any
        confidence: float

    @dataclass
    class ContactIntent:
        purpose: str
        thought: Any

    class GovernanceState:
        ACTIVE = "active"

    refs_mod = types.ModuleType("companion_v2.foundation.refs")
    refs_mod.SourceRef = SourceRef  # type: ignore[attr-defined]
    refs_mod.VersionRef = VersionRef  # type: ignore[attr-defined]

    sources_mod = types.ModuleType("companion_v2.sources.models")
    sources_mod.SourceRecord = SourceRecord  # type: ignore[attr-defined]
    sources_mod.GovernanceState = GovernanceState  # type: ignore[attr-defined]

    proactive_mod = types.ModuleType("companion_v2.proactive.models")
    proactive_mod.Opportunity = Opportunity  # type: ignore[attr-defined]
    proactive_mod.EvidenceSnapshot = EvidenceSnapshot  # type: ignore[attr-defined]
    proactive_mod.Thought = Thought  # type: ignore[attr-defined]
    proactive_mod.ThoughtKind = ThoughtKind  # type: ignore[attr-defined]

    contact_mod = types.ModuleType("companion_v2.proactive.contact_models")
    contact_mod.ContactIntent = ContactIntent  # type: ignore[attr-defined]

    exec_mod = types.ModuleType("companion_v2.execution.models")
    exec_mod.encode = lambda obj: json.dumps(obj, ensure_ascii=False, sort_keys=True)  # type: ignore[attr-defined]
    exec_mod.digest = lambda s: hashlib.sha256(str(s).encode("utf-8")).hexdigest()  # type: ignore[attr-defined]

    for name, mod in (
        ("companion_v2", types.ModuleType("companion_v2")),
        ("companion_v2.foundation", types.ModuleType("companion_v2.foundation")),
        ("companion_v2.foundation.refs", refs_mod),
        ("companion_v2.sources", types.ModuleType("companion_v2.sources")),
        ("companion_v2.sources.models", sources_mod),
        ("companion_v2.proactive", types.ModuleType("companion_v2.proactive")),
        ("companion_v2.proactive.models", proactive_mod),
        ("companion_v2.proactive.contact_models", contact_mod),
        ("companion_v2.execution", types.ModuleType("companion_v2.execution")),
        ("companion_v2.execution.models", exec_mod),
        (mod_main, main_mod),
    ):
        monkeypatch.setitem(sys.modules, name, mod)


def _sample_digest(platform: str = "bilibili", media_id: str = "BV1test310001") -> VideoDigest:
    return VideoDigest(
        platform=platform,  # type: ignore[arg-type]
        media_id=media_id,
        title_or_desc="测试分享视频标题",
        author_name="测试UP主",
        summary="一条用于验证主动分享目标过滤的测试视频摘要。",
        confidence="high",
        mode_used="native_video",
        self_score=8.5,
    )


# ---------------------------------------------------------------------------
# Issue #31 Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_issue_31_core_priority_and_stranger_filtering_across_bridge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Stranger "270000022" sorts BEFORE regular user "888888" and CORE owner "999999"!
    api = _FakeMultiTargetPCAPI(
        candidates=("270000022", "888888", "999999"),
        core_candidates=("999999",),
        denied_ids={"270000022"},
    )
    _install_fake_pc(monkeypatch, api)
    bridge = CompanionBridge(context=None, config=CompanionBridgeConfig())

    auth_ids, denied_ids = bridge._discover_authorized_pairing_targets(api, prefer_platform="aiocqhttp")
    assert auth_ids == ["999999", "888888"]
    assert denied_ids == ["270000022"]

    # Primary target & readonly user_id MUST pick CORE authorized "999999", NOT lexicographic stranger!
    assert bridge.resolve_primary_user_id() == "999999"
    primary = bridge._resolve_primary_target(api)
    assert primary is not None and primary[0] == "999999"
    ro_uid, _triple = bridge._resolve_readonly_user_id(api)
    assert ro_uid == "999999"

    # Rich target list surfaces proactive_authorized & is_core, sorting authorized+CORE on top
    rich = bridge.list_companion_targets_rich()
    assert [t["id"] for t in rich] == ["999999", "888888", "270000022"]
    assert rich[0]["proactive_authorized"] is True and rich[0]["is_core"] is True
    assert rich[1]["proactive_authorized"] is True and rich[1]["is_core"] is False
    assert rich[2]["proactive_authorized"] is False and rich[2]["is_core"] is False
    assert "未授权主动联系" in rich[2]["note"]

    # Auto-discovery submit_proactive_share ONLY delivers to authorized targets (0 publishes to stranger!)
    out = await bridge.submit_proactive_share(_sample_digest(), reason="好有趣")
    assert out.accepted is True
    assert out.reason == "ok"
    assert out.delivered_count == 2
    assert out.skipped_count == 0
    contacted_uids = [c["ctx"].scope.native_scope_id for c in api.proactive.contact_calls]
    assert contacted_uids == ["999999", "888888"]
    assert "270000022" not in contacted_uids


@pytest.mark.asyncio
async def test_issue_31_all_denied_returns_no_authorized_target_without_standalone_bypass(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    api = _FakeMultiTargetPCAPI(
        candidates=("270000022", "270000033"),
        core_candidates=(),
        denied_ids={"270000022", "270000033"},
    )
    _install_fake_pc(monkeypatch, api)

    sent_standalone: list[str] = []

    class _FakeCtx:
        async def send_message(self, umo: str, _chain: Any) -> None:
            sent_standalone.append(umo)

    bridge = CompanionBridge(
        context=_FakeCtx(),
        config={
            "proactive": {
                "standalone_fallback_umos": ["aiocqhttp_main:FriendMessage:270000022"],
            }
        },
    )

    out = await bridge.submit_proactive_share(_sample_digest(), reason="测试全拒")
    assert out.accepted is False
    assert out.channel == "private_companion"
    assert out.reason == "no_authorized_target"
    assert out.skipped_count == 2
    assert sent_standalone == []
    assert api.proactive.contact_calls == []

    # resolve_qq_target_umos default require_proactive_auth=True MUST return [] (no result=16 spam!)
    assert bridge.resolve_qq_target_umos() == []
    # Escape hatch require_proactive_auth=False still works for manual QR push
    assert bridge.resolve_qq_target_umos(require_proactive_auth=False) == [
        "aiocqhttp_main:FriendMessage:270000022",
        "aiocqhttp_main:FriendMessage:270000033",
    ]

    # Proactive orchestrator multi-channel share preserves no_authorized_target (not all_targets_skipped)
    store = WatchStore(tmp_path / "pro_31.sqlite3")
    await store.initialize()
    try:
        orch = ProactiveBrowseOrchestrator(
            http_transport=SimpleNamespace(),  # type: ignore[arg-type]
            browser_transport=None,
            watch_service=SimpleNamespace(),  # type: ignore[arg-type]
            bridge=bridge,
            store=store,
            watch_config=WatchConfig(),
            proactive_config=ProactiveConfig(
                qq_share_mode="message_only",
                bilibili_qq_share_mode="link_only",
                douyin_share_mode="off",
            ),
        )
        mc_out = await orch.deliver_cross_channel_share(
            digest=_sample_digest(),
            media=None,
            reason="测试",
            administrator_test=False,
        )
        assert mc_out.accepted is False
        assert mc_out.reason == "no_authorized_target"
        assert sent_standalone == []
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_issue_31_multi_target_partial_denial_does_not_block_owner_and_legacy_mock_compat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Explicit target list includes BOTH denied stranger and authorized owner -> owner MUST succeed!
    api = _FakeMultiTargetPCAPI(
        candidates=("270000022", "999999"),
        core_candidates=("999999",),
        denied_ids={"270000022"},
    )
    _install_fake_pc(monkeypatch, api)
    bridge = CompanionBridge(
        context=None,
        config={"companion": {"target_user_ids": ["270000022", "999999"]}},
    )

    out = await bridge.submit_proactive_share(_sample_digest(), reason="显式双目标")
    assert out.accepted is True
    assert out.reason == "ok"
    assert out.delivered_count == 1
    assert out.skipped_count == 1
    assert [c["ctx"].scope.native_scope_id for c in api.proactive.contact_calls] == ["999999"]
    # resolve_qq_target_umos also filters out denied target even from explicit target_user_ids
    assert bridge.resolve_qq_target_umos() == ["aiocqhttp_main:FriendMessage:999999"]

    # Legacy PC mock lacking mobile_core_pairing_candidates & proactive_denied -> fail-open compatible!
    legacy_api = _FakeMultiTargetPCAPI(
        candidates=("10001",),
        expose_core_api=False,
        expose_proactive_denied=False,
    )
    _install_fake_pc(monkeypatch, legacy_api)
    legacy_bridge = CompanionBridge(context=None, config=CompanionBridgeConfig())
    assert legacy_bridge.resolve_qq_target_umos() == ["aiocqhttp_main:FriendMessage:10001"]
    assert legacy_bridge.resolve_primary_user_id() == "10001"


# ---------------------------------------------------------------------------
# Issue #30 Tests
# ---------------------------------------------------------------------------


def test_issue_30_metadata_only_digest_keeps_comments_danmaku_uniform_subtitles_and_cover() -> None:
    media = VideoMedia(
        platform="bilibili",
        media_id="BV1meta300001",
        title="深度评测：开源项目如何优化下载并发",
        desc="实测单线程 vs 分片 Range 下载速度对比",
        author=VideoAuthor(uid="12345", nickname="极客测试君"),
        duration_ms=180_000,
        cover_url="https://i0.hdslb.com/bfs/archive/test_cover.jpg",
        subtitles=[f"第{i:02d}句字幕内容" for i in range(30)],
        danmaku=[
            "太实用了学会了",
            "太实用了学会了",
            "666",
            "Range分片确实快好多",
            "感谢UP主分享干货",
            "前面的字幕讲得很清楚",
        ],
        comments=[
            VideoComment(cid="c1", author_name="热心观众1", text="这个对比测试很严谨"),
            VideoComment(cid="c2", author_name="热心观众2", text="我也遇到过单连接限速"),
            VideoComment(cid="c3", author_name="热心观众3", text="支持开源！"),
            VideoComment(cid="c4", author_name="热心观众4", text="收藏了慢慢看"),
            VideoComment(cid="c5", author_name="热心观众5", text="第五条应被截断"),
        ],
    )

    digest = build_metadata_only_digest(media, reason="下载超时")
    assert digest.confidence == "metadata_only"
    assert digest.cacheable is False
    assert digest.cover_url == media.cover_url
    # Uniformly sampled 10 subtitle lines across full 0..29 timeline (includes first and last!)
    assert len(digest.spoken_points) == 10
    assert digest.spoken_points[0] == "第00句字幕内容"
    assert digest.spoken_points[-1] == "第29句字幕内容"
    # Both top 4 comments AND purified [弹幕] items preserved simultaneously!
    assert any("热心观众1: 这个对比测试很严谨" in c for c in digest.notable_comments)
    assert not any("第五条应被截断" in c for c in digest.notable_comments)
    assert any(c.startswith("[弹幕]") for c in digest.notable_comments)
    assert "字幕要点" in digest.summary
    assert "弹幕热议" in digest.summary


@pytest.mark.asyncio
async def test_issue_30_cover_url_ssrf_validation_rejects_private_loopback_and_cgnat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for unsafe_url in (
        "",
        "file:///etc/passwd",
        "ftp://example.com/a.jpg",
        "http://127.0.0.1/cover.jpg",
        "http://[::1]/cover.jpg",
        "http://localhost/cover.jpg",
        "http://10.0.0.5/cover.jpg",
        "http://192.168.1.8/cover.jpg",
        "http://169.254.169.254/latest/meta-data",
        "http://100.64.0.10/cover.jpg",
        "http://[::ffff:127.0.0.1]/cover.jpg",
        "https://user:pass@i0.hdslb.com/cover.jpg",
        "https://i0.hdslb.com:8443/cover.jpg",
    ):
        with pytest.raises(ValueError):
            await _validate_public_cover_url(unsafe_url)

    # DNS resolving to private IP must also be rejected
    monkeypatch.setattr(
        "video_watch.media.understand.socket.getaddrinfo",
        lambda *_a, **_kw: [(2, 1, 6, "", ("10.20.30.40", 443))],
    )
    with pytest.raises(ValueError):
        await _validate_public_cover_url("https://rebind.example.test/cover.jpg")

    # DNS resolving to public IP passes
    monkeypatch.setattr(
        "video_watch.media.understand.socket.getaddrinfo",
        lambda *_a, **_kw: [(2, 1, 6, "", ("93.184.216.34", 443))],
    )
    assert await _validate_public_cover_url("//i0.hdslb.com/bfs/archive/ok.jpg") == (
        "https://i0.hdslb.com/bfs/archive/ok.jpg"
    )


@pytest.mark.asyncio
async def test_issue_30_reactive_download_failure_falls_back_to_tier35_with_cover_subtitles_danmaku(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_llm_calls: list[dict[str, Any]] = []
    seen_cover_headers: list[dict[str, str]] = []
    valid_jpeg = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"

    monkeypatch.setattr(
        "video_watch.media.understand.socket.getaddrinfo",
        lambda *_a, **_kw: [(2, 1, 6, "", ("93.184.216.34", 443))],
    )

    real_async_client = httpx.AsyncClient

    def _cover_handler(request: httpx.Request) -> httpx.Response:
        seen_cover_headers.append(dict(request.headers))
        return httpx.Response(200, content=valid_jpeg, headers={"content-type": "image/jpeg"})

    def _mock_cover_client(**kwargs: Any) -> httpx.AsyncClient:
        kwargs.pop("proxy", None)
        return real_async_client(transport=httpx.MockTransport(_cover_handler), **kwargs)

    monkeypatch.setattr("video_watch.media.understand.httpx.AsyncClient", _mock_cover_client)

    class _FakeVisionProvider:
        def meta(self) -> Any:
            return SimpleNamespace(id="chat_vlm_test", model="gpt-4o-mini")

    class _FakeAstrBotCtx:
        def get_all_providers(self) -> list[Any]:
            return [_FakeVisionProvider()]

        def get_provider_by_id(self, pid: str) -> Any:
            return _FakeVisionProvider() if pid == "chat_vlm_test" else None

        async def llm_generate(self, **kwargs: Any) -> Any:
            seen_llm_calls.append(dict(kwargs))
            return SimpleNamespace(
                completion_text=json.dumps(
                    {
                        "summary": "UP主用字幕详细讲解了 Range 分段下载原理，弹幕纷纷表示很实用。",
                        "impression": "干货很足的网络优化教程。",
                        "timeline": [],
                        "audio_status": "inaudible",
                        "persona_affinity": "like",
                        "self_score": 8.0,
                        "taste_reason": "技术干货清晰",
                        "visual_highlights": ["[封面] 蓝色科技感测速对比图"],
                        "spoken_points": ["单连接限速约 0.9MB/s", "并发分片后速度提升数倍"],
                        "mood_and_bgm": "",
                        "notable_comments": ["热心观众: 实测有效"],
                        "tags": ["教程", "网络"],
                    },
                    ensure_ascii=False,
                )
            )

    class _TooLargeBiliClient:
        def __init__(self) -> None:
            self.received_timeouts: list[float | None] = []

        async def download_video(
            self,
            _media: VideoMedia,
            _dest: Path,
            *,
            max_bytes: int = -1,
            prefer_lowbr: bool = True,
            timeout_s: float | None = None,
        ) -> Path:
            self.received_timeouts.append(timeout_s)
            raise MediaTooLargeError("video exceeds max_bytes limit")

    store = WatchStore(tmp_path / "tier35.sqlite3")
    await store.initialize()
    try:
        wcfg = WatchConfig(temp_dir=str(tmp_path / "tmp"), provider_id="chat_vlm_test")
        engine = VideoUnderstandingEngine(_FakeAstrBotCtx(), wcfg)
        bili_client = _TooLargeBiliClient()
        svc = VideoWatchService(
            context=_FakeAstrBotCtx(),
            http_transport=SimpleNamespace(),  # type: ignore[arg-type]
            browser_transport=None,
            bili_http_client=bili_client,  # type: ignore[arg-type]
            understand_engine=engine,
            store=store,
            watch_config=wcfg,
            reactive_config=ReactiveConfig(inject_keyframes_to_chat=False),
            thumb_cache_dir=tmp_path / "thumbs",
        )
        media = VideoMedia(
            platform="bilibili",
            media_id="BV1tier350001",
            title="B站限速优化实测",
            author=VideoAuthor(uid="9001", nickname="极客UP"),
            duration_ms=120_000,
            cover_url="https://i0.hdslb.com/bfs/archive/speed_test.jpg",
            video_urls=["https://upos.example.test/video.mp4"],
            subtitles=["大家好今天测一下单连接限速", "开启4线程Range分片后速度翻倍"],
            danmaku=["Range分片确实猛", "学会了这就去改"],
            comments=[VideoComment(cid="1", author_name="热心观众", text="实测有效")],
        )

        res = await svc.watch_media(
            media,
            source_channel="comment_context",
            collect_thumbs=False,
            download_timeout_override=22.5,
        )
        assert bili_client.received_timeouts == [22.5]
        assert res.digest.mode_used == "subtitles_danmaku_fallback"
        assert res.digest.confidence == "medium"
        assert res.digest.cacheable is True
        assert res.digest.audio_status == "inaudible"
        assert res.digest.cover_url == media.cover_url
        assert "Range 分段下载原理" in res.digest.summary
        assert any("[弹幕]" in c for c in res.digest.notable_comments)
        assert len(seen_llm_calls) == 1
        assert "未看到视频动态画面" in seen_llm_calls[0]["prompt"]
        assert "[官方/AI字幕]" in seen_llm_calls[0]["prompt"]
        assert "[精选弹幕]" in seen_llm_calls[0]["prompt"]
        assert len(seen_llm_calls[0]["image_urls"]) == 1
        # Cover download sent zero cookies!
        assert len(seen_cover_headers) == 1
        assert "cookie" not in {k.lower() for k in seen_cover_headers[0]}

        # Cover + metadata only (no subtitles/danmaku) -> cover_metadata_fallback
        media_no_sub = VideoMedia(
            platform="bilibili",
            media_id="BV1tier350002",
            title="纯风景航拍混剪",
            author=VideoAuthor(uid="9002", nickname="航拍君"),
            cover_url="https://i0.hdslb.com/bfs/archive/scenery.jpg",
            video_urls=["https://upos.example.test/scenery.mp4"],
            comments=[VideoComment(cid="2", author_name="观众", text="构图太美了")],
        )
        res2 = await svc.watch_media(media_no_sub, collect_thumbs=False)
        assert res2.digest.mode_used == "cover_metadata_fallback"
        assert res2.digest.audio_status == "inaudible"
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_issue_30_comment_interact_watch_timeout_config_and_graceful_fallback(
    tmp_path: Path,
) -> None:
    # 1. Config parsing & clamping (from_plugin_config + from_dict)
    assert CommentInteractConfig.from_plugin_config({}).watch_video_timeout_s == 60
    assert CommentInteractConfig.from_dict({"watch_video_timeout_s": 5}).watch_video_timeout_s == 15
    assert CommentInteractConfig.from_dict({"watch_video_timeout_s": 999}).watch_video_timeout_s == 300
    assert CommentInteractConfig.from_dict({"watch_video_timeout_s": 90}).watch_video_timeout_s == 90

    # 2. Both Bilibili & Douyin comment interactors pass download_timeout_override & honor watch_video_timeout_s
    captured_calls: list[dict[str, Any]] = []

    class _CapturingWatchService:
        async def watch_ref(
            self,
            target: str,
            *,
            source_channel: str = "reactive",
            collect_thumbs: bool = True,
            download_timeout_override: float | None = None,
        ) -> Any:
            captured_calls.append(
                {
                    "target": target,
                    "source_channel": source_channel,
                    "collect_thumbs": collect_thumbs,
                    "download_timeout_override": download_timeout_override,
                }
            )
            return SimpleNamespace(
                digest=_sample_digest(media_id="BV1ci300001"),
                media=None,
                from_cache=False,
            )

    store = WatchStore(tmp_path / "ci30.sqlite3")
    await store.initialize()
    try:
        cfg = CommentInteractConfig(
            enabled=True,
            douyin_enabled=True,
            watch_video_before_reply=True,
            watch_video_timeout_s=90,
        )
        bili_interactor = BilibiliCommentInteractor(
            comment_client=SimpleNamespace(auth=SimpleNamespace(self_mid=1), status=lambda: {}),  # type: ignore[arg-type]
            watch_service=_CapturingWatchService(),
            bridge=SimpleNamespace(),  # type: ignore[arg-type]
            role_gate=SimpleNamespace(),  # type: ignore[arg-type]
            store=store,
            config=cfg,
        )
        assert bili_interactor.status()["watch_video_timeout_s"] == 90
        g_bili = await bili_interactor._resolve_video_grounding(
            CommentInboxItem(
                feed_kind="at",
                rpid=101,
                oid=202,
                reply_type=1,
                root_id=0,
                parent_id=0,
                business_id=1,
                bvid="BV1ci300001",
                title="测试视频",
            )
        )
        assert g_bili["watched_digest"] is not None
        # For total=90s -> min(90*0.6=54, 90-15=75) = 54.0s
        assert captured_calls[-1]["download_timeout_override"] == 54.0

        dy_interactor = DouyinCommentInteractor(
            comment_client=SimpleNamespace(status=lambda: {}),  # type: ignore[arg-type]
            watch_service=_CapturingWatchService(),
            bridge=SimpleNamespace(),  # type: ignore[arg-type]
            role_gate=SimpleNamespace(),  # type: ignore[arg-type]
            store=store,
            config=cfg,
        )
        assert dy_interactor.status()["watch_video_timeout_s"] == 90
        g_dy = await dy_interactor._resolve_douyin_grounding(
            DouyinCommentInboxItem(
                feed_kind="at",
                cid="7311000000000000999",
                aweme_id="7399000000000000999",
                aweme_title="抖音评论视频",
            )
        )
        assert g_dy["watched_digest"] is not None
        assert captured_calls[-1]["download_timeout_override"] == 54.0

        # 3. End-to-end slow CDN timeout inside reactive.watch_media -> gracefully degrades to Tier-3.5
        #    WITHOUT cancelling the outer watch_video_timeout_s coroutine!
        class _HangingProvider:
            async def download_video(self, _media: VideoMedia, _dest: Path, **_kw: Any) -> Path:
                await asyncio.sleep(5.0)
                return _dest

        class _NoProviderCtx:
            def get_all_providers(self) -> list[Any]:
                return []

        wcfg = WatchConfig(temp_dir=str(tmp_path / "tmp2"))
        svc = VideoWatchService(
            context=_NoProviderCtx(),
            http_transport=SimpleNamespace(),  # type: ignore[arg-type]
            browser_transport=None,
            bili_http_client=_HangingProvider(),  # type: ignore[arg-type]
            understand_engine=VideoUnderstandingEngine(_NoProviderCtx(), wcfg),
            store=store,
            watch_config=wcfg,
            reactive_config=ReactiveConfig(inject_keyframes_to_chat=False),
            thumb_cache_dir=tmp_path / "thumbs2",
        )
        slow_media = VideoMedia(
            platform="bilibili",
            media_id="BV1slow300001",
            title="慢速CDN视频",
            author=VideoAuthor(uid="777", nickname="慢网UP"),
            video_urls=["https://slow.example.test/v.mp4"],
            subtitles=["第一句关键字幕", "最后一句总结字幕"],
            danmaku=["高能弹幕打卡"],
            comments=[VideoComment(cid="1", author_name="观众A", text="讲得很透彻")],
        )
        slow_res = await asyncio.wait_for(
            svc.watch_media(slow_media, collect_thumbs=False, download_timeout_override=0.05),
            timeout=2.0,
        )
        assert slow_res.digest is not None
        assert slow_res.digest.spoken_points == ["第一句关键字幕", "最后一句总结字幕"]
        assert any("[弹幕]" in c for c in slow_res.digest.notable_comments)
        assert any("观众A: 讲得很透彻" in c for c in slow_res.digest.notable_comments)
    finally:
        await store.close()
