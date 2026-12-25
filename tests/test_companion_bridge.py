"""Integration & unit tests for multi-platform CompanionBridge, reactive hook, schema & i18n."""

from __future__ import annotations

import asyncio
import hashlib
import json
import sys
import types
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from video_watch.companion.bridge import (
    PRIVATE_COMPANION_MAIN_MODULE,
    CompanionBridge,
    CompanionBridgeConfig,
    VideoExtensionAPI,
    redact_identifier,
)
from video_watch.companion.reactive import (
    CIRCUIT_BROWSER_CAPTCHA,
    ReactiveConfig,
    ThumbnailLruCache,
    VideoWatchService,
)
from video_watch.models import (
    MediaRef,
    VideoAuthor,
    VideoComment,
    VideoDigest,
    VideoMedia,
    VideoStats,
    WatchConfig,
)
from video_watch.store import WatchStore

PLUGIN_ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# Strict Fake private_companion v7.5.2+ Dataclasses & Runtime
# ---------------------------------------------------------------------------


class FakeScopeKind(str, Enum):
    PRIVATE = "private"
    GROUP = "group"


@dataclass(frozen=True)
class FakeScopeRef:
    installation_id: str
    platform: str
    kind: FakeScopeKind
    native_scope_id: str


@dataclass(frozen=True)
class FakeAudienceRef:
    scope: FakeScopeRef
    recipients: tuple[str, ...]


@dataclass(frozen=True)
class FakeVersionRef:
    lineage_id: str
    revision: int


@dataclass(frozen=True)
class FakeSourceRef:
    source_id: str
    owner: str
    scope: FakeScopeRef
    version: FakeVersionRef
    issued_at: datetime
    expires_at: datetime | None = None


class FakeGovernanceState(str, Enum):
    ACTIVE = "active"


@dataclass(frozen=True)
class FakeSourceRecord:
    reference: FakeSourceRef
    audience: FakeAudienceRef
    content_hash: str
    payload: str
    state: FakeGovernanceState = FakeGovernanceState.ACTIVE
    governance_revision: int = 1


@dataclass(frozen=True)
class FakeOpportunity:
    opportunity_id: str
    scope: FakeScopeRef
    opened_at: datetime
    expires_at: datetime


@dataclass(frozen=True)
class FakeEvidenceSnapshot:
    scope: FakeScopeRef
    captured_at: datetime
    sources: tuple[FakeSourceRef, ...] = ()
    assets: tuple[Any, ...] = ()


class FakeThoughtKind(str, Enum):
    CONVERSATION = "conversation"


@dataclass(frozen=True)
class FakeThought:
    thought_id: str
    opportunity: FakeOpportunity
    kind: FakeThoughtKind
    summary: str
    evidence: FakeEvidenceSnapshot
    weight: float = 1.0


@dataclass(frozen=True)
class FakeContactIntent:
    purpose: str
    thought: FakeThought


def _real_companion_encode(value: Any) -> str:
    return json.dumps(
        value,
        sort_keys=True,
        ensure_ascii=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _real_companion_digest(value: Any) -> str:
    return hashlib.sha256(_real_companion_encode(value).encode("utf-8")).hexdigest()


@dataclass
class FakeFailure:
    code: str
    reason: str = ""


@dataclass
class FakeTaskRecord:
    task_id: str = "task-vw-001"
    state: str = "succeeded"
    result_ref: str = "contact-delivered:001"
    reason: str = ""


@dataclass
class FakeRunResult:
    task: FakeTaskRecord | None = field(default_factory=FakeTaskRecord)
    failure_code: str | None = None
    refused: str | None = None

    @property
    def stop_code(self) -> str | None:
        if self.failure_code:
            return self.failure_code
        if self.task is None:
            return self.refused or "task_not_admitted"
        return None if self.task.state == "succeeded" else (self.task.reason or "task_stopped")


@dataclass
class FakeOutcome:
    is_success: bool
    value: Any = None
    failure: FakeFailure | None = None


@dataclass
class FakeTargetContext:
    key: str
    scope: FakeScopeRef
    audience: FakeAudienceRef
    role_binding: dict[str, Any]


class FakeSourcesPort:
    def __init__(self) -> None:
        self.published: list[tuple[FakeSourceRecord, datetime]] = []

    def publish(self, record: FakeSourceRecord, *, observed_at: datetime) -> FakeOutcome:
        self.published.append((record, observed_at))
        return FakeOutcome(is_success=True, value=record)


class FakeProactiveContacts:
    def __init__(
        self,
        *,
        denied: bool = False,
        contact_outcome: FakeOutcome | None = None,
    ) -> None:
        self.denied = denied
        self.contact_outcome = contact_outcome or FakeOutcome(
            is_success=True,
            value=FakeRunResult(task=FakeTaskRecord()),
        )
        self.sources = FakeSourcesPort()
        self.contact_calls: list[dict[str, Any]] = []

    def proactive_denied(self, target_ctx: Any, *, at: datetime | None = None) -> bool:
        return self.denied

    async def contact(
        self,
        context: Any,
        opportunity: FakeOpportunity,
        intents: tuple[FakeContactIntent, ...],
        *,
        role_instruction: str,
        selection_seed: str | None = None,
        automatic_origin: str | None = None,
        administrator_test: bool = False,
    ) -> FakeOutcome:
        self.contact_calls.append(
            {
                "context": context,
                "opportunity": opportunity,
                "intents": intents,
                "role_instruction": role_instruction,
                "selection_seed": selection_seed,
                "automatic_origin": automatic_origin,
                "administrator_test": administrator_test,
            }
        )
        return self.contact_outcome


class FakeCompanionAPI:
    def __init__(
        self,
        *,
        targets: tuple[str, ...] = ("1000123456",),
        denied: bool = False,
        contact_outcome: FakeOutcome | None = None,
        terminated: bool = False,
        version: str = "7.5.9",
    ) -> None:
        self.version = version
        self._targets = targets
        self.proactive = FakeProactiveContacts(denied=denied, contact_outcome=contact_outcome)
        self.application = types.SimpleNamespace(
            proactive=self.proactive,
            now=lambda: datetime(2026, 12, 8, 5, 0, tzinfo=timezone.utc),
            contact_schedule=types.SimpleNamespace(
                latest_conversation=lambda _ctx: {"role_instruction": "fallback persona"}
            ),
        )
        self.controller = types.SimpleNamespace(
            _terminated=terminated,
            session=types.SimpleNamespace(application=self.application),
            native_extensions=types.SimpleNamespace(
                active_service=lambda _k: None,
                persona_guard=self._persona_guard,
            ),
        )

    async def _persona_guard(self, _scope: Any, _role_binding: Any) -> dict[str, Any]:
        return {"prompt": "你是一位温柔自然的中文陪伴伙伴。"}

    def mobile_pairing_candidates(self) -> tuple[str, ...]:
        return self._targets

    def mobile_target_context(self, user_id: str) -> tuple[Any, Any, FakeTargetContext] | None:
        if user_id not in self._targets:
            return None
        scope = FakeScopeRef("inst-1", "default", FakeScopeKind.PRIVATE, user_id)
        ctx = FakeTargetContext(
            key=f"private:default:{user_id}",
            scope=scope,
            audience=FakeAudienceRef(scope=scope, recipients=(f"onebot-user:{user_id}",)),
            role_binding={"role": "girlfriend", "revision": 1},
        )
        return self.controller.session, self.application, ctx


def _install_fake_companion_modules(
    monkeypatch: pytest.MonkeyPatch,
    api: FakeCompanionAPI | None,
) -> None:
    refs_mod = types.ModuleType("companion_v2.foundation.refs")
    refs_mod.SourceRef = FakeSourceRef  # type: ignore[attr-defined]
    refs_mod.VersionRef = FakeVersionRef  # type: ignore[attr-defined]

    sources_mod = types.ModuleType("companion_v2.sources.models")
    sources_mod.SourceRecord = FakeSourceRecord  # type: ignore[attr-defined]
    sources_mod.GovernanceState = FakeGovernanceState  # type: ignore[attr-defined]

    proactive_mod = types.ModuleType("companion_v2.proactive.models")
    proactive_mod.Opportunity = FakeOpportunity  # type: ignore[attr-defined]
    proactive_mod.EvidenceSnapshot = FakeEvidenceSnapshot  # type: ignore[attr-defined]
    proactive_mod.Thought = FakeThought  # type: ignore[attr-defined]
    proactive_mod.ThoughtKind = FakeThoughtKind  # type: ignore[attr-defined]

    contact_mod = types.ModuleType("companion_v2.proactive.contact_models")
    contact_mod.ContactIntent = FakeContactIntent  # type: ignore[attr-defined]

    exec_mod = types.ModuleType("companion_v2.execution.models")
    exec_mod.encode = _real_companion_encode  # type: ignore[attr-defined]
    exec_mod.digest = _real_companion_digest  # type: ignore[attr-defined]

    main_mod = types.ModuleType(PRIVATE_COMPANION_MAIN_MODULE)
    main_mod.PLUGIN_VERSION = api.version if api is not None else "7.5.9"  # type: ignore[attr-defined]
    main_mod.get_private_companion_api = lambda: api  # type: ignore[attr-defined]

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
        (PRIVATE_COMPANION_MAIN_MODULE, main_mod),
    ):
        monkeypatch.setitem(sys.modules, name, mod)


def _sample_douyin_media(media_id: str = "7660875690212492466") -> VideoMedia:
    return VideoMedia(
        platform="douyin",
        media_id=media_id,
        media_type="video",
        title="橘猫追激光笔翻车",
        desc="一只橘猫在客厅追激光笔，最后撞进纸箱里 #萌宠",
        share_url=f"https://www.douyin.com/video/{media_id}",
        duration_ms=15200,
        author=VideoAuthor(uid="u-dy-1", nickname="阿橘铲屎官"),
        stats=VideoStats(digg_count=12800, comment_count=320),
        tags=["萌宠", "橘猫"],
        music_title="轻快猫咪进行曲",
        video_urls=["https://example.invalid/dy.mp4"],
        cover_url="https://example.invalid/dy_cover.jpg",
        comments=[VideoComment(cid="c1", text="这胖橘刹不住车太可爱了", author_name="热评1", digg_count=520)],
    )


def _sample_bili_media(bvid: str = "BV1GJ411x7h7", aid: int = 80433022) -> VideoMedia:
    return VideoMedia(
        platform="bilibili",
        media_id=bvid,
        media_type="video",
        title="【官方MV】经典名场面高燃混剪",
        desc="B站经典测试视频，含完整官方AI字幕和弹幕",
        share_url=f"https://www.bilibili.com/video/{bvid}",
        duration_ms=42000,
        author=VideoAuthor(uid="99001", nickname="测试UP主"),
        stats=VideoStats(play_count=980000, digg_count=45000, danmaku_count=3200, coin_count=8900),
        tags=["音乐", "经典"],
        aid=aid,
        cid=137649199,
        bvid=bvid,
        subtitles=["[00:01] 大家好欢迎收看本期视频", "[00:10] 前方高能名场面来袭"],
        danmaku=["前方高能", "梦回童年", "太经典了"],
        video_urls=["https://example.invalid/bili.mp4"],
        cover_url="https://example.invalid/bili_cover.jpg",
    )


def _sample_digest(
    platform: str = "douyin",
    media_id: str | None = None,
) -> VideoDigest:
    if platform == "bilibili":
        mid = media_id or "BV1GJ411x7h7"
        return VideoDigest(
            platform="bilibili",
            media_id=mid,
            media_key=f"bilibili:{mid}",
            media_type="video",
            title_or_desc="【官方MV】经典名场面高燃混剪",
            author_name="测试UP主",
            share_url=f"https://www.bilibili.com/video/{mid}",
            duration_s=42.0,
            summary="UP主分享了一段节奏明快的经典名场面视频，弹幕满屏前方高能。",
            visual_highlights=["开场霓虹舞台灯光", "副歌部分经典舞步"],
            spoken_points=["欢迎收看本期视频"],
            mood_and_bgm="轻快复古流行乐",
            notable_comments=["前方高能", "梦回童年"],
            tags=["音乐", "经典"],
            confidence="high",
            mode_used="native_video_gemini",
            tokens_est=1400,
        )
    mid = media_id or "7660875690212492466"
    return VideoDigest(
        platform="douyin",
        media_id=mid,
        media_key=f"douyin:{mid}",
        media_type="video",
        title_or_desc="一只橘猫在客厅追激光笔",
        author_name="阿橘铲屎官",
        share_url=f"https://www.douyin.com/video/{mid}",
        duration_s=15.2,
        summary="胖橘猫在木地板上狂追红点，拐弯打滑一头扎进纸箱里。",
        visual_highlights=["橘猫起跳扑红点", "打滑钻进纸箱只剩尾巴"],
        spoken_points=["哈哈刹不住车啦"],
        mood_and_bgm="轻松搞笑配乐",
        notable_comments=["热评都说这只橘猫刹车片该换了"],
        tags=["萌宠", "橘猫"],
        confidence="high",
        mode_used="native_video_gemini",
        tokens_est=1100,
    )


# ---------------------------------------------------------------------------
# 1. CompanionBridge Tests (3 Platforms + Exact Digest + RunResult + Fallback)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bridge_path_1a_exact_digest_and_bilibili_platform_filter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _TriPlatformAPI(FakeCompanionAPI):
        def __init__(self) -> None:
            super().__init__(targets=("10001", "20002", "30003"))

        def mobile_target_context(self, user_id: str) -> tuple[Any, Any, FakeTargetContext] | None:
            mapping = {
                "10001": ("default", "onebot-user:10001"),
                "20002": ("douyin_main", "douyin-user:20002"),
                "30003": ("bilibili_main", "bilibili-user:30003"),
            }
            if user_id not in mapping:
                return None
            plat, subj = mapping[user_id]
            scope = FakeScopeRef("inst-1", plat, FakeScopeKind.PRIVATE, user_id)
            ctx = FakeTargetContext(
                key=f"private:{plat}:{user_id}",
                scope=scope,
                audience=FakeAudienceRef(scope=scope, recipients=(subj,)),
                role_binding={"role": "girlfriend", "revision": 1},
            )
            return self.controller.session, self.application, ctx

    api = _TriPlatformAPI()
    _install_fake_companion_modules(monkeypatch, api)

    bridge = CompanionBridge(
        context=None,
        config={"companion": {"prefer_private_companion": True, "source_owner": "video.watch"}},
    )
    ext = VideoExtensionAPI("1.0.0", bridge)
    st = ext.companion_v2_status()
    assert st["plugin"] == "astrbot_plugin_video_watch"
    assert st["bridge"]["target_platforms"] == {"aiocqhttp": 1, "douyin": 1, "bilibili": 1}

    targets = bridge.list_companion_targets()
    assert {t["platform"] for t in targets} == {"aiocqhttp", "douyin", "bilibili"}

    bili_digest = _sample_digest("bilibili")
    out = await bridge.submit_proactive_share(bili_digest, platform_filter="bilibili", reason="超好玩")
    assert out.accepted is True
    assert out.delivered_count == 1
    assert len(api.proactive.contact_calls) == 1
    call = api.proactive.contact_calls[0]
    assert call["context"].scope.platform == "bilibili_main"

    # Verify SourceRecord.content_hash matches real companion_v2.execution.models.digest(payload_json)
    record, _observed = api.proactive.sources.published[0]
    assert record.content_hash == _real_companion_digest(record.payload)
    decoded_payload = json.loads(record.payload)
    assert decoded_payload["platform"] == "bilibili"
    assert decoded_payload["media_key"] == "bilibili:BV1GJ411x7h7"


@pytest.mark.asyncio
async def test_bridge_respects_proactive_denied_and_stop_codes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. proactive_denied skips without touching standalone fallback
    api_denied = FakeCompanionAPI(targets=("10001",), denied=True)
    _install_fake_companion_modules(monkeypatch, api_denied)
    bridge = CompanionBridge(
        context=None,
        config={"proactive": {"standalone_fallback_umos": ["default:FriendMessage:10001"]}},
    )
    out = await bridge.submit_proactive_share(_sample_digest("douyin"))
    assert out.accepted is False
    assert out.channel == "private_companion"
    assert out.skipped_count == 1
    assert out.reason == "no_authorized_target"

    # 2. RunResult stop_code / contact-skipped counted as skipped, not delivered
    api_skip = FakeCompanionAPI(
        targets=("10001",),
        contact_outcome=FakeOutcome(
            is_success=True,
            value=FakeRunResult(
                task=FakeTaskRecord(state="succeeded", result_ref="contact-skipped:quiet")
            ),
        ),
    )
    _install_fake_companion_modules(monkeypatch, api_skip)
    out2 = await bridge.submit_proactive_share(_sample_digest("bilibili"))
    assert out2.accepted is False
    assert out2.skipped_count == 1
    assert out2.delivered_count == 0


def test_bridge_rejects_reserved_source_owner_and_redacts_ids() -> None:
    cfg = CompanionBridgeConfig.from_plugin_config({"companion": {"source_owner": "proactive.news"}})
    assert cfg.source_owner == "video.watch"
    assert redact_identifier("1234567890") == "12***90"


# ---------------------------------------------------------------------------
# 2. Multi-Platform Reactive Hook (Douyin + Bilibili) & Thumbnail LRU Cache
# ---------------------------------------------------------------------------


class _FakeDouyinHttp:
    def __init__(self, media: VideoMedia) -> None:
        self.media = media
        self.fetch_calls = 0

    async def resolve_ref(self, ref_or_url: str | MediaRef) -> MediaRef:
        if isinstance(ref_or_url, MediaRef):
            return ref_or_url
        return MediaRef(platform="douyin", raw_url=str(ref_or_url), media_id=self.media.media_id)

    async def fetch_media(self, _ref: Any, **_kwargs: Any) -> VideoMedia:
        self.fetch_calls += 1
        return self.media

    async def download_video(self, _media: VideoMedia, dst: Path, **_kwargs: Any) -> Path:
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(b"\x00" * 1024)
        return dst


class _FakeBiliHttp:
    def __init__(self, media: VideoMedia) -> None:
        self.media = media
        self.fetch_calls = 0

    async def resolve_ref(self, ref_or_url: str | MediaRef) -> MediaRef:
        if isinstance(ref_or_url, MediaRef):
            return ref_or_url
        return MediaRef(platform="bilibili", raw_url=str(ref_or_url), media_id=self.media.media_id)

    async def fetch_media(self, _ref: Any, **_kwargs: Any) -> VideoMedia:
        self.fetch_calls += 1
        return self.media

    async def download_video(self, _media: VideoMedia, dst: Path, **_kwargs: Any) -> Path:
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(b"\x00" * 1024)
        return dst


class _FakeUnderstandEngine:
    async def understand(self, media: VideoMedia, **_kwargs: Any) -> VideoDigest:
        return _sample_digest(media.platform, media.media_id)


@pytest.mark.asyncio
async def test_reactive_handles_both_douyin_and_bilibili_and_overrides_web_read(
    tmp_path: Path,
) -> None:
    store = WatchStore(tmp_path / "reactive.sqlite3")
    await store.initialize()
    try:
        dy_http = _FakeDouyinHttp(_sample_douyin_media())
        bi_http = _FakeBiliHttp(_sample_bili_media())
        svc = VideoWatchService(
            context=None,
            http_transport=dy_http,  # type: ignore[arg-type]
            browser_transport=None,
            bili_http_client=bi_http,  # type: ignore[arg-type]
            understand_engine=_FakeUnderstandEngine(),  # type: ignore[arg-type]
            store=store,
            watch_config=WatchConfig(temp_dir=str(tmp_path / "work")),
            reactive_config=ReactiveConfig(inject_keyframes_to_chat=False),
            thumb_cache_dir=tmp_path / "thumbs",
        )

        # Turn 1: Bilibili BV link
        bili_event = types.SimpleNamespace(
            message_str="快看这个 https://www.bilibili.com/video/BV1GJ411x7h7",
            unified_msg_origin="default:FriendMessage:10001",
            message_obj=types.SimpleNamespace(message=[], type="FriendMessage", group_id=""),
        )
        req1 = types.SimpleNamespace(extra_user_content_parts=[])
        res1 = await svc.handle_llm_request(bili_event, req1)
        assert len(res1) == 1
        assert res1[0].digest.platform == "bilibili"
        assert res1[0].from_cache is False
        assert bi_http.fetch_calls == 1
        injected1 = str(req1.extra_user_content_parts[0]["text"] if isinstance(req1.extra_user_content_parts[0], dict) else req1.extra_user_content_parts[0].text)
        assert "专用视频观看插件" in injected1
        assert "B站视频" in injected1
        assert "测试UP主" in injected1

        # Turn 2: Same Bilibili link hits SQLite cache (0 extra fetch_media calls!)
        req2 = types.SimpleNamespace(extra_user_content_parts=[])
        res2 = await svc.handle_llm_request(bili_event, req2)
        assert len(res2) == 1
        assert res2[0].from_cache is True
        assert bi_http.fetch_calls == 1

        # Turn 3: Douyin link in same service
        dy_event = types.SimpleNamespace(
            message_str="再看看这条 https://www.douyin.com/video/7660875690212492466",
            unified_msg_origin="default:FriendMessage:10001",
            message_obj=types.SimpleNamespace(message=[], type="FriendMessage", group_id=""),
        )
        req3 = types.SimpleNamespace(extra_user_content_parts=[])
        res3 = await svc.handle_llm_request(dy_event, req3)
        assert len(res3) == 1
        assert res3[0].digest.platform == "douyin"
        assert dy_http.fetch_calls == 1

        # History contains BOTH platforms cleanly!
        hist_all = await store.list_history(limit=10)
        assert {item["platform"] for item in hist_all} == {"douyin", "bilibili"}
    finally:
        await store.close()


def test_thumbnail_lru_cache_separates_platforms(tmp_path: Path) -> None:
    cache = ThumbnailLruCache(tmp_path / "thumbs", max_bytes=2_000_000)
    src = tmp_path / "sample.png"
    Image.new("RGB", (120, 90), color=(255, 100, 50)).save(src)
    saved_dy = cache.save_images("douyin:12345", [src], limit=2)
    saved_bi = cache.save_images("bilibili:BV1GJ411x7h7", [src], limit=2)
    assert len(saved_dy) == 1
    assert len(saved_bi) == 1
    assert saved_dy[0] != saved_bi[0]
    assert cache.get_for_key("bilibili:BV1GJ411x7h7", limit=2) == saved_bi


# ---------------------------------------------------------------------------
# 3. Schema, Metadata, i18n, Zero-Jargon & Zero Dead Keys Validation
# ---------------------------------------------------------------------------


def test_conf_schema_metadata_i18n_and_zero_dead_keys() -> None:
    schema_path = PLUGIN_ROOT / "_conf_schema.json"
    meta_path = PLUGIN_ROOT / "metadata.yaml"
    req_path = PLUGIN_ROOT / "requirements.txt"
    zh_i18n = PLUGIN_ROOT / ".astrbot-plugin" / "i18n" / "zh-CN.json"
    en_i18n = PLUGIN_ROOT / ".astrbot-plugin" / "i18n" / "en-US.json"

    for p in (schema_path, meta_path, req_path, zh_i18n, en_i18n, PLUGIN_ROOT / "main.py"):
        raw = p.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"{p.name} must be UTF-8 without BOM"

    schema_text = schema_path.read_text(encoding="utf-8")
    # Strict zero-jargon / zero-secret-field guarantee in _conf_schema.json!
    for forbidden in ("SESSDATA", "bili_jct", "DedeUserID", "gemini-3.8-flash"):
        assert forbidden not in schema_text, f"{forbidden} must NOT appear in _conf_schema.json"

    schema = json.loads(schema_text)
    for section in (
        "reactive",
        "extract",
        "understanding",
        "browser",
        "proactive",
        "douyin_dm",
        "role_gate",
        "comment_interact",
        "memory",
        "companion",
        "policy",
    ):
        assert section in schema, f"Missing schema section {section}"
    assert "bilibili_dm" not in schema

    # Verify provider card-pickers & v1.1.0 defaults
    assert schema["reactive"]["items"]["request_timeout_s"]["default"] == 45
    assert ReactiveConfig.from_plugin_config({}).request_timeout_s == 45.0
    assert schema["understanding"]["items"]["vision_provider_id"]["_special"] == "select_provider"
    assert schema["understanding"]["items"]["fallback_provider_ids"]["_special"] == "select_providers"
    assert schema["understanding"]["items"]["stt_provider_id"]["_special"] == "select_provider_stt"
    assert "stream_native_video" not in schema["understanding"]["items"]
    assert "stream_chunk_idle_timeout_s" not in schema["understanding"]["items"]
    assert schema["proactive"]["items"]["qq_share_mode"]["default"] == "message_only"
    assert schema["proactive"]["items"]["bilibili_qq_share_mode"]["default"] == "smart_video_miniapp_link"
    assert schema["proactive"]["items"]["douyin_share_mode"]["default"] == "off"
    assert "bilibili_share_mode" not in schema["proactive"]["items"]
    assert schema["proactive"]["items"]["browse_platforms"]["default"] == ["douyin", "bilibili"]
    assert schema["role_gate"]["items"]["gate_mode"]["default"] == "auto"
    assert schema["role_gate"]["items"]["judge_provider_id"]["_special"] == "select_provider"
    emb_schema = schema["memory"]["items"]["embedding_provider_id"]
    assert emb_schema["type"] == "string"
    assert emb_schema["default"] == ""
    assert "_special" not in emb_schema

    # Verify i18n titles (metadata + views.* + pages.* for AstrBot sidebar + iframe context)
    zh_obj = json.loads(zh_i18n.read_text(encoding="utf-8"))
    en_obj = json.loads(en_i18n.read_text(encoding="utf-8"))
    assert zh_obj["metadata"]["display_name"] == "我会陪你刷视频"
    assert zh_obj["views"]["dashboard"]["title"] == "我会陪你刷视频"
    assert zh_obj["pages"]["dashboard"]["title"] == "我会陪你刷视频"
    assert en_obj["metadata"]["display_name"] == "Watch With You (我会陪你刷视频)"
    assert en_obj["views"]["dashboard"]["title"] == "Watch With You"
    assert en_obj["pages"]["dashboard"]["title"] == "Watch With You"

    meta_text = meta_path.read_text(encoding="utf-8")
    assert "name: astrbot_plugin_video_watch" in meta_text
    assert "display_name: 我会陪你刷视频" in meta_text
    assert "version: 1.5.5" in meta_text
    assert "category: media" in meta_text
    assert 'astrbot_version: ">=4.27.2"' in meta_text
    assert 'PLUGIN_VERSION = "1.5.5"' in (PLUGIN_ROOT / "main.py").read_text(encoding="utf-8")

    # Guarantee ZERO unreferenced leaf schema keys across non-test plugin Python code!
    source_blobs = [
        py.read_text(encoding="utf-8")
        for py in PLUGIN_ROOT.rglob("*.py")
        if "tests" not in py.parts and "__pycache__" not in py.parts
    ]
    combined = "\n".join(source_blobs)
    unreferenced = [
        f"{sec}.{key}"
        for sec, sec_obj in schema.items()
        for key in (sec_obj.get("items") or {})
        if f'"{key}"' not in combined and f"'{key}'" not in combined
    ]
    assert unreferenced == [], f"Unreferenced _conf_schema.json keys found: {unreferenced}"
