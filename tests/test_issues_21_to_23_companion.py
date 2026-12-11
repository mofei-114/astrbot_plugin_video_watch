"""Unit tests for Issues #21, #22 (bridge), and #23 across models, bridge, reactive, and proactive.

All user IDs, MIDs, UMOs, BV IDs, and aweme IDs are 100% synthetic.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
import sys
import types
from typing import Any

import pytest

from video_watch.companion.bridge import (
    CompanionBridge,
    CompanionBridgeConfig,
    ShareOutcome,
    WATCH_BOUNDARY_MARKER_W2,
    WATCH_BOUNDARY_MARKER_W3,
    WATCH_EXPERIENCE_BOUNDARY,
)
from video_watch.companion.proactive import (
    BrowseCandidate,
    ProactiveBrowseOrchestrator,
    ProactiveConfig,
    compute_owner_taste_bonus,
    score_browse_candidate,
)
from video_watch.companion.reactive import (
    QUOTA_EXEMPT_SOURCES,
    ReactiveConfig,
    VideoWatchService,
    WatchResult,
    is_quota_exempt_source,
)
from video_watch.companion.role_gate import RoleBrowseDecision
from video_watch.models import (
    VideoAuthor,
    VideoDigest,
    VideoMedia,
    VideoStats,
    WatchConfig,
)
from video_watch.providers.bilibili.comment_client import CommentInboxItem
from video_watch.store import WatchStore


# ---------------------------------------------------------------------------
# Strict private_companion v2 Fakes (matching real RoleActivity fixed signature)
# ---------------------------------------------------------------------------


@dataclass
class _FakeScope:
    platform: str = "default"
    bot_id: str = "bot-synth-1"
    installation_id: str = "inst-synth-1"
    native_scope_id: str = "14000099"


@dataclass
class _FakeRole:
    subject_id: str = "role-xiaotao"


@dataclass
class _FakeRoleBinding:
    role: _FakeRole = field(default_factory=_FakeRole)
    persona_id: str = "persona-xiaotao"


@dataclass
class _FakeTargetContext:
    scope: _FakeScope = field(default_factory=_FakeScope)
    role_binding: _FakeRoleBinding = field(default_factory=_FakeRoleBinding)
    key: str = "private:default:14000099"


class _FakeMemoryPushPort:
    def __init__(self) -> None:
        self.records: list[Any] = []

    async def push(self, record: Any) -> str:
        self.records.append(record)
        return f"mem-{len(self.records)}"


class _StrictRoleLifeService:
    """Mimics real companion_v2 RoleLifeService with fixed RoleActivity / transition_activity args."""

    def __init__(self) -> None:
        self.activities: dict[str, Any] = {}
        self.transitions: list[dict[str, Any]] = []

    def activity(self, activity_id: str, *, owner: Any = None) -> Any:
        return self.activities.get(activity_id)

    def list_activities(self, *, owner: Any = None, **kwargs: Any) -> list[Any]:
        return list(self.activities.values())

    def add_activity(self, act: Any) -> None:
        self.activities[act.activity_id] = act

    def transition_activity(
        self,
        activity_id: str,
        *,
        owner: Any,
        expected_revision: int,
        state: str,
        operation_id: str,
        checkpoint: str = "",
        observed_at: Any = None,
    ) -> None:
        # Strictly rejects unknown kwargs (source/metadata/detail_level) just like real PC!
        self.transitions.append(
            {
                "activity_id": activity_id,
                "owner": owner,
                "expected_revision": expected_revision,
                "state": state,
                "operation_id": operation_id,
                "checkpoint": checkpoint,
                "observed_at": observed_at,
            }
        )
        act = self.activities.get(activity_id)
        if act is not None:
            act.state = state
            act.checkpoint = checkpoint


def _install_strict_v2_modules(monkeypatch: pytest.MonkeyPatch, pkg_root: str) -> None:
    @dataclass(frozen=True)
    class _MemoryPushRecord:
        memory_id: str
        content: str
        kind: str = "persona_life"
        scope: str = "unknown"
        session_id: str = ""
        platform: str = ""
        occurred_at: str = ""
        tags: tuple[str, ...] = ()
        metadata: tuple[tuple[str, object], ...] = ()
        confidence: float | None = None
        importance: float | None = None
        context: Any = None
        visibility: str = ""

    @dataclass(frozen=True)
    class _RoleOwnerRef:
        installation_id: str
        bot_id: str
        role_id: str

    class _RoleActivityState:
        ACTIVE = "active"
        COMPLETED = "completed"

    @dataclass
    class _StrictRoleActivity:
        """Exact fixed parameter list — raises TypeError if unknown fields are passed."""

        activity_id: str
        role_id: str
        scope: Any
        started_at: Any
        state: str
        description: str
        checkpoint: str = ""
        work: Any = None

        @property
        def owner(self) -> _RoleOwnerRef:
            return _RoleOwnerRef(
                self.scope.installation_id,
                self.scope.bot_id,
                self.role_id,
            )

    async def _push_memory(port: Any, record: Any) -> str | None:
        return await port.push(record)

    def _push_memory_id(kind: str, *identity: Any) -> str:
        return f"companion_v2_{kind}_" + "_".join(str(x) for x in identity)

    mp_mod = types.ModuleType(f"{pkg_root}.companion_v2.capabilities.memory_push")
    mp_mod.MemoryPushRecord = _MemoryPushRecord
    mp_mod.push_memory = _push_memory
    mp_mod.push_memory_id = _push_memory_id
    mp_mod.PUSH_PERSONA_LIFE = "persona_life"
    mp_mod.PUSH_SHARED_EXPERIENCE = "shared_experience"

    exec_mod = types.ModuleType(f"{pkg_root}.companion_v2.execution.models")
    exec_mod.TaskContext = _FakeTargetContext

    rw_mod = types.ModuleType(f"{pkg_root}.companion_v2.role_work.models")
    rw_mod.RoleActivity = _StrictRoleActivity
    rw_mod.RoleActivityState = _RoleActivityState

    refs_mod = types.ModuleType(f"{pkg_root}.companion_v2.foundation.refs")
    refs_mod.RoleOwnerRef = _RoleOwnerRef

    for name, mod in (
        (pkg_root, types.ModuleType(pkg_root)),
        (f"{pkg_root}.companion_v2", types.ModuleType(f"{pkg_root}.companion_v2")),
        (f"{pkg_root}.companion_v2.capabilities", types.ModuleType(f"{pkg_root}.companion_v2.capabilities")),
        (f"{pkg_root}.companion_v2.capabilities.memory_push", mp_mod),
        (f"{pkg_root}.companion_v2.execution", types.ModuleType(f"{pkg_root}.companion_v2.execution")),
        (f"{pkg_root}.companion_v2.execution.models", exec_mod),
        (f"{pkg_root}.companion_v2.role_work", types.ModuleType(f"{pkg_root}.companion_v2.role_work")),
        (f"{pkg_root}.companion_v2.role_work.models", rw_mod),
        (f"{pkg_root}.companion_v2.foundation", types.ModuleType(f"{pkg_root}.companion_v2.foundation")),
        (f"{pkg_root}.companion_v2.foundation.refs", refs_mod),
    ):
        monkeypatch.setitem(sys.modules, name, mod)


class _FakeCompanionAPI:
    def __init__(self, *, targets: dict[str, tuple[Any, Any, _FakeTargetContext]]) -> None:
        self.version = "7.5.2"
        self._targets = dict(targets)
        self.controller = types.SimpleNamespace(
            topology=types.SimpleNamespace(
                private_session_id=lambda platform_id, account_id, participant_id: str(participant_id)
            )
        )

    def mobile_pairing_candidates(self) -> list[str]:
        return list(self._targets.keys())

    def mobile_target_context(self, user_id: str) -> Any:
        return self._targets.get(str(user_id))


def _make_bridge_with_strict_pc(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[CompanionBridge, _FakeMemoryPushPort, _StrictRoleLifeService]:
    pkg_root = "fake_pc_issue23"
    _install_strict_v2_modules(monkeypatch, pkg_root)
    monkeypatch.setattr(_FakeCompanionAPI, "__module__", f"{pkg_root}.astrbot_host.extension_api")

    mem_port = _FakeMemoryPushPort()
    role_life = _StrictRoleLifeService()
    app = types.SimpleNamespace(
        memory_push=mem_port,
        role_life=role_life,
        clock=types.SimpleNamespace(
            now=lambda: datetime(2026, 12, 12, 10, 0, 0, tzinfo=timezone.utc)
        ),
    )
    tctx = _FakeTargetContext()
    api = _FakeCompanionAPI(targets={"14000099": (object(), app, tctx)})
    ctx = types.SimpleNamespace(
        get_platform_inst=lambda pid: (
            types.SimpleNamespace(meta=lambda: types.SimpleNamespace(name="aiocqhttp"))
            if pid == "default"
            else None
        )
    )
    bridge = CompanionBridge(ctx, CompanionBridgeConfig(prefer_private_companion=True))
    monkeypatch.setattr(bridge, "discover_api", lambda: (api, "test_mock", "7.5.2"))
    return bridge, mem_port, role_life


# ---------------------------------------------------------------------------
# Issue #23: W3 checkpoint & W2 content boundary (zero plot summary leak)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_issue_23_w3_checkpoint_and_w2_content_never_leak_plot_summary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bridge, mem_port, role_life = _make_bridge_with_strict_pc(monkeypatch)
    plot_secret = "PLOT_SECRET_I_FELL_IN_RIVER_AND_LOST_MY_KEYS"

    # Case 1: Titled owner-recommended watchlist video
    digest_titled = VideoDigest(
        platform="bilibili",
        media_id="BV1xx411c7mD",
        media_type="video",
        author_name="山林露营阿杰",
        title_or_desc="深秋雨夜单人露营做热汤",
        summary=f"博主讲述{plot_secret}的惊险经过，最后在帐篷里煮了姜汤。",
        taste_reason="氛围很治愈",
        tags=["露营", "美食", "治愈", "雨声", "户外", "多余标签6"],
        self_score=8.5,
        mode_used="keyframes",
        confidence="high",
    )
    res1 = await bridge.record_watch_to_companion(
        digest_titled,
        silent=True,
        shared=False,
        daily_activity_cap=5,
        source_tag="watchlist",
        owner_recommended=True,
    )
    assert res1["ok"] is True
    assert res1["w2_pushed"] is True
    assert res1["w3_recorded"] is True
    assert res1["owner_recommended"] is True

    # W3 RoleActivity: strictly fixed fields, zero plot summary, zero taste narrative, <=400 chars
    assert len(role_life.transitions) == 1
    w3_cp = role_life.transitions[0]["checkpoint"]
    w3_act = role_life.activities[res1["w3_activity_id"]]
    assert w3_cp.startswith(WATCH_BOUNDARY_MARKER_W3)
    assert len(w3_cp) <= 400
    assert plot_secret not in w3_cp
    assert plot_secret not in w3_act.description
    assert "氛围很治愈" not in w3_cp
    assert "平台：B站" in w3_cp
    assert "《深秋雨夜单人露营做热汤》" in w3_cp
    assert "作者：山林露营阿杰" in w3_cp
    assert "来源：主人推荐（待看清单）" in w3_cp
    assert "多余标签6" not in w3_cp
    assert "链接：" in w3_cp

    # W2 MemoryPushRecord: explicit boundary marker, zero plot summary, structured metadata & tags
    assert len(mem_port.records) == 1
    w2_rec = mem_port.records[0]
    assert w2_rec.content.startswith(WATCH_BOUNDARY_MARKER_W2)
    assert plot_secret not in w2_rec.content
    assert "观感：氛围很治愈" in w2_rec.content
    meta_dict = dict(w2_rec.metadata)
    assert meta_dict["source"] == "watched"
    assert meta_dict["detail_level"] == "title_only"
    assert meta_dict["experience_boundary"] == WATCH_EXPERIENCE_BOUNDARY
    assert meta_dict["source_tag"] == "watchlist"
    assert meta_dict["owner_recommended"] is True
    assert "third_party_watched" in w2_rec.tags
    assert "owner_recommended" in w2_rec.tags

    # Case 2: Untitled video — description headline MUST NOT fall back to summary[:40]!
    digest_untitled = VideoDigest(
        platform="douyin",
        media_id="7410000000000009876",
        media_type="video",
        author_name="手工小陈",
        title_or_desc="",
        summary=f"{plot_secret} 完整剧情细节",
        self_score=8.0,
        mode_used="keyframes",
        confidence="high",
        source_tag="comment_context:owner",
    )
    res2 = await bridge.record_watch_to_companion(
        digest_untitled,
        silent=True,
        shared=False,
        daily_activity_cap=5,
    )
    assert res2["w3_recorded"] is True
    assert res2["owner_recommended"] is True
    w3_act2 = role_life.activities[res2["w3_activity_id"]]
    assert plot_secret not in w3_act2.description
    assert "手工小陈的抖音视频" in w3_act2.description
    assert plot_secret not in w3_act2.checkpoint
    assert "来源：主人推荐（评论区@）" in w3_act2.checkpoint

    # Case 3: Standalone memory_companion fallback ALSO enforces W2 boundary & zero summary
    monkeypatch.setattr(bridge, "discover_api", lambda: (None, "none", ""))
    fb_calls: list[dict[str, Any]] = []

    async def _fake_fallback(**kw: Any) -> tuple[bool, str, str]:
        fb_calls.append(kw)
        return True, "fb-mem-1", "recorded"

    monkeypatch.setattr(bridge, "_fallback_record_to_memory_companion", _fake_fallback)
    res3 = await bridge.record_watch_to_companion(
        digest_titled,
        silent=True,
        shared=False,
        daily_activity_cap=5,
        source_tag="proactive_bilibili",
    )
    assert res3["w2_pushed"] is True
    assert len(fb_calls) == 1
    assert fb_calls[0]["content"].startswith(WATCH_BOUNDARY_MARKER_W2)
    assert plot_secret not in fb_calls[0]["content"]
    assert fb_calls[0]["metadata"]["source"] == "watched"
    assert fb_calls[0]["metadata"]["detail_level"] == "title_only"
    assert fb_calls[0]["metadata"]["experience_boundary"] == WATCH_EXPERIENCE_BOUNDARY
    assert "owner_recommended" not in fb_calls[0]["metadata"]
    assert "third_party_watched" in fb_calls[0]["tags"]
    assert "owner_recommended" not in fb_calls[0]["tags"]


# ---------------------------------------------------------------------------
# Issue #22 (bridge): Douyin + Bilibili comment interaction write-back
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_issue_22_bridge_record_comment_interaction_douyin_and_bilibili_compat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bridge, mem_port, role_life = _make_bridge_with_strict_pc(monkeypatch)

    douyin_item = types.SimpleNamespace(
        platform="douyin",
        cid="7410000000000001234",
        notice_id="notice-99",
        feed_kind="at",
        sender_name="阿泽抖音号",
        aweme_title="深夜烤冷面摊",
        content="@小桃 这家看起来超香",
    )
    res_dy = await bridge.record_comment_interaction_to_companion(
        douyin_item,
        "哇这个加双蛋太诱人了！",
        daily_activity_cap=5,
        user_id="14000099",
        umo="default:FriendMessage:14000099",
        bound_user_label="阿泽",
    )
    assert res_dy["ok"] is True
    assert res_dy["w2_pushed"] is True
    assert res_dy["w3_recorded"] is True
    assert len(mem_port.records) == 1
    dy_rec = mem_port.records[0]
    assert dy_rec.scope == "private"
    assert dy_rec.session_id == "default:FriendMessage:14000099"
    assert "douyin_comment" in dy_rec.memory_id
    assert "douyin" in dy_rec.tags
    assert "抖音评论区" in dy_rec.content
    assert "阿泽（抖音：阿泽抖音号）" in dy_rec.content
    dy_meta = dict(dy_rec.metadata)
    assert dy_meta["event_type"] == "douyin_comment_reply"
    assert dy_meta["action_label"] == "抖音评论互动"
    assert dy_meta["comment_platform"] == "douyin"
    assert dy_meta["rpid"] == "7410000000000001234"

    # Bilibili item preserves exact legacy event_type, memory_id namespace, and labels
    bili_item = CommentInboxItem(
        feed_kind="at",
        rpid=88001,
        oid=170001,
        reply_type=1,
        root_id=88001,
        parent_id=0,
        business_id=1,
        bvid="BV1xx411c7mD",
        title="猫咪拆箱合集",
        sender_mid="39000069",
        sender_name="阿泽B站号",
        content="@小桃 好可爱",
    )
    res_bi = await bridge.record_comment_interaction_to_companion(
        bili_item,
        "哈哈橘猫钻箱子太萌了！",
        daily_activity_cap=5,
        user_id="14000099",
        umo="default:FriendMessage:14000099",
        bound_user_label="阿泽",
    )
    assert res_bi["ok"] is True
    assert res_bi["w3_activity_id"] != res_dy["w3_activity_id"]
    bi_rec = mem_port.records[1]
    assert "bili_comment" in bi_rec.memory_id
    assert "bilibili" in bi_rec.tags
    assert "阿泽（B站：阿泽B站号）" in bi_rec.content
    assert dict(bi_rec.metadata)["event_type"] == "bili_comment_reply"

    # Standalone memory_companion fallback for Douyin
    monkeypatch.setattr(bridge, "discover_api", lambda: (None, "none", ""))
    fb_calls: list[dict[str, Any]] = []

    async def _fake_fb(**kw: Any) -> tuple[bool, str, str]:
        fb_calls.append(kw)
        return True, "fb-dy-1", "recorded"

    monkeypatch.setattr(bridge, "_fallback_record_to_memory_companion", _fake_fb)
    res_fb = await bridge.record_comment_interaction_to_companion(
        douyin_item, "确实香！", daily_activity_cap=5
    )
    assert res_fb["w2_pushed"] is True
    assert fb_calls[0]["platform"] == "douyin"
    assert fb_calls[0]["external_event_id"] == "video_watch:douyin_comment:7410000000000001234"
    assert fb_calls[0]["metadata"]["event_type"] == "douyin_comment_reply"


# ---------------------------------------------------------------------------
# Issue #21: Config parsing, quota exemption, watchlist bypass & owner bias
# ---------------------------------------------------------------------------


def test_issue_21_config_models_parsing_and_clamping() -> None:
    assert "comment_context" in QUOTA_EXEMPT_SOURCES
    assert "watchlist" in QUOTA_EXEMPT_SOURCES
    assert is_quota_exempt_source("comment_context") is True
    assert is_quota_exempt_source("comment_context:owner") is True
    assert is_quota_exempt_source("comment_context:public") is True
    assert is_quota_exempt_source("watchlist") is True
    assert is_quota_exempt_source("proactive") is False
    assert is_quota_exempt_source("reactive") is False

    # Defaults
    wc_def = WatchConfig.from_mapping({})
    pc_def = ProactiveConfig.from_plugin_config({})
    rc_def = ReactiveConfig.from_plugin_config({})
    assert wc_def.exempt_social_watch_from_limit is True
    assert wc_def.owner_taste_bias_weight == 0.8
    assert pc_def.exempt_social_watch_from_limit is True
    assert pc_def.owner_taste_bias_weight == 0.8
    assert rc_def.exempt_social_watch_from_limit is True

    # Explicit overrides & clamping (0.0..3.0)
    wc_hi = WatchConfig.from_mapping(
        {"proactive": {"exempt_social_watch_from_limit": False, "owner_taste_bias_weight": 9.5}}
    )
    assert wc_hi.exempt_social_watch_from_limit is False
    assert wc_hi.owner_taste_bias_weight == 3.0

    wc_lo = WatchConfig.from_mapping(
        {"proactive": {"owner_taste_bias_weight": -2.0}}
    )
    assert wc_lo.owner_taste_bias_weight == 0.0

    pc_clamped = ProactiveConfig.from_plugin_config(
        {"proactive": {"exempt_social_watch_from_limit": False, "owner_taste_bias_weight": 5.0}}
    )
    assert pc_clamped.exempt_social_watch_from_limit is False
    assert pc_clamped.owner_taste_bias_weight == 3.0

    rc_off = ReactiveConfig.from_plugin_config(
        {"proactive": {"exempt_social_watch_from_limit": False}}
    )
    assert rc_off.exempt_social_watch_from_limit is False


@pytest.mark.asyncio
async def test_issue_21_reactive_quota_exemption_tracks_tokens_without_billing_watches(
    tmp_path: Path,
) -> None:
    store = WatchStore(tmp_path / "issue21_quota.sqlite3")
    await store.initialize()
    try:
        class _FakeUnderstand:
            async def understand(self, media: VideoMedia, **kwargs: Any) -> VideoDigest:
                return VideoDigest(
                    platform=media.platform,
                    media_id=media.media_id,
                    media_type=media.media_type,
                    author_name=media.author.nickname,
                    title_or_desc=media.title,
                    summary="测试摘要。",
                    tokens_est=250,
                    mode_used="note_images",
                    confidence="high",
                )

        class _DummyTransport:
            async def download_note_images(self, media: Any, out_dir: Path, max_images: int = 6) -> list[Path]:
                return []

        svc = VideoWatchService(
            context=None,
            http_transport=_DummyTransport(),  # type: ignore[arg-type]
            browser_transport=None,
            understand_engine=_FakeUnderstand(),  # type: ignore[arg-type]
            store=store,
            watch_config=WatchConfig(exempt_social_watch_from_limit=True),
            reactive_config=ReactiveConfig(
                cache_ttl_hours=0,
                inject_keyframes_to_chat=False,
                exempt_social_watch_from_limit=True,
            ),
            thumb_cache_dir=tmp_path / "thumbs",
        )

        def _note(mid: str) -> VideoMedia:
            return VideoMedia(
                platform="douyin",
                media_id=mid,
                media_type="note",
                title=f"测试图文-{mid}",
                author=VideoAuthor(uid="u-1", nickname="作者"),
                stats=VideoStats(),
            )

        # 1. Exempt sources: watches stays 0, tokens_est STILL accumulates!
        for idx, src in enumerate(("comment_context", "comment_context:owner", "comment_context:public", "watchlist"), start=1):
            await svc.watch_media(_note(f"741000000000000000{idx}"), source_channel=src, collect_thumbs=False)
        usage = await store.get_daily_usage()
        assert usage["watches"] == 0
        assert usage["tokens_est"] == 1000

        # 2. Normal proactive source bills watches=1
        await svc.watch_media(_note("7410000000000000010"), source_channel="proactive", collect_thumbs=False)
        usage = await store.get_daily_usage()
        assert usage["watches"] == 1
        assert usage["tokens_est"] == 1250

        # 3. Explicit bill_to_watch_limit overrides
        await svc.watch_media(
            _note("7410000000000000011"),
            source_channel="proactive",
            collect_thumbs=False,
            bill_to_watch_limit=False,
        )
        assert (await store.get_daily_usage())["watches"] == 1

        await svc.watch_media(
            _note("7410000000000000012"),
            source_channel="watchlist",
            collect_thumbs=False,
            bill_to_watch_limit=True,
        )
        assert (await store.get_daily_usage())["watches"] == 2

        # 4. Toggle OFF -> comment_context bills watches=1
        svc.reactive_config.exempt_social_watch_from_limit = False
        await svc.watch_media(
            _note("7410000000000000013"),
            source_channel="comment_context",
            collect_thumbs=False,
        )
        usage = await store.get_daily_usage()
        assert usage["watches"] == 3
        assert usage["tokens_est"] == 2000
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_issue_21_proactive_watchlist_runs_when_watch_cap_full_and_marks_owner_recommended(
    tmp_path: Path,
) -> None:
    store = WatchStore(tmp_path / "issue21_wl.sqlite3")
    await store.initialize()
    try:
        # Saturate daily_watch_limit (20 / 20)
        await store.increment_usage(watches=20)
        await store.add_watchlist_item(
            "bilibili:BV1xx411c7mD",
            platform="bilibili",
            title_hint="主人发来的手工视频",
            note="超有趣快看",
            recommender="阿泽",
        )

        digest = VideoDigest(
            platform="bilibili",
            media_id="BV1xx411c7mD",
            media_type="video",
            author_name="手工阿橘",
            up_mid="200009",
            title_or_desc="主人发来的手工视频",
            summary="完整的微缩模型制作过程。",
            self_score=8.2,
            persona_affinity="love",
            tname="手工",
            mode_used="keyframes",
            confidence="high",
        )
        media = VideoMedia(
            platform="bilibili",
            media_id="BV1xx411c7mD",
            media_type="video",
            title="主人发来的手工视频",
            author=VideoAuthor(uid="200009", nickname="手工阿橘"),
            stats=VideoStats(play_count=20_000, digg_count=1_500),
            duration_ms=70_000,
            tname="手工",
        )

        class _FakeWatchSvc:
            context = None

            async def watch_ref(self, target: Any, **kwargs: Any) -> WatchResult:
                return WatchResult(digest=digest, media=media)

        companion_write_calls: list[dict[str, Any]] = []

        class _FakeBridge:
            context = None

            async def build_persona_taste_profile_async(self, **kwargs: Any) -> dict[str, str]:
                return {"profile_text": "喜欢手工", "persona_name": "小桃", "source": "test"}

            async def submit_proactive_share(self, d: Any, **kwargs: Any) -> ShareOutcome:
                return ShareOutcome(accepted=True, channel="private_companion", reason="ok", delivered_count=1)

            async def record_watch_to_companion(
                self,
                d: Any,
                *,
                silent: bool = True,
                shared: bool | None = None,
                source_tag: str | None = None,
                owner_recommended: bool = False,
                **kwargs: Any,
            ) -> dict[str, Any]:
                companion_write_calls.append(
                    {
                        "silent": silent,
                        "shared": shared,
                        "source_tag": source_tag,
                        "owner_recommended": owner_recommended,
                    }
                )
                return {"ok": True}

            def resolve_qq_target_umos(self) -> list[str]:
                return []

            def status(self) -> dict[str, Any]:
                return {"loaded": True}

        role_gate_calls = 0

        class _AllowGate:
            async def evaluate(self, **kwargs: Any) -> RoleBrowseDecision:
                nonlocal role_gate_calls
                role_gate_calls += 1
                return RoleBrowseDecision(
                    allow_browse=True,
                    allow_share=True,
                    share_count_hint=1,
                    reason="free",
                    suggested_recheck_minutes=60,
                )

        orch = ProactiveBrowseOrchestrator(
            http_transport=types.SimpleNamespace(),  # type: ignore[arg-type]
            browser_transport=None,
            watch_service=_FakeWatchSvc(),  # type: ignore[arg-type]
            bridge=_FakeBridge(),  # type: ignore[arg-type]
            store=store,
            watch_config=WatchConfig(exempt_social_watch_from_limit=True),
            proactive_config=ProactiveConfig(
                daily_watch_limit=20,
                daily_share_limit=5,
                exempt_social_watch_from_limit=True,
                bilibili_qq_share_mode="link_only",
            ),
            role_gate=_AllowGate(),  # type: ignore[arg-type]
        )

        # 1. Even at 20/20 watches, pending watchlist item runs (AND still checks RoleGate!)
        res_wl = await orch.run_once()
        assert res_wl.status == "shared"
        assert role_gate_calls == 1
        assert len(companion_write_calls) == 1
        assert companion_write_calls[0]["source_tag"] == "watchlist"
        assert companion_write_calls[0]["owner_recommended"] is True

        # 2. Now watchlist is empty -> 20/20 returns watch_cap_reached without running discovery
        res_cap = await orch.run_once()
        assert res_cap.status == "watch_cap_reached"
        assert role_gate_calls == 1

        # 3. With exempt_social_watch_from_limit=False -> blocked even if a new watchlist item exists
        await store.add_watchlist_item("bilibili:BV17x411w7KC", platform="bilibili", title_hint="第二条")
        orch.proactive_config.exempt_social_watch_from_limit = False
        res_strict = await orch.run_once()
        assert res_strict.status == "watch_cap_reached"
    finally:
        await store.close()


def test_issue_21_owner_taste_bias_scoring_cap_zero_disable_and_prompt_hint() -> None:
    cand = BrowseCandidate(
        platform="bilibili",
        media_id="BV1GJ411x7h7",
        title="手冲浅烘咖啡拉花教程",
        author_name="咖啡老王",
        up_mid="300001",
        tname="美食",
        duration_s=95.0,
        stats=VideoStats(play_count=10_000, digg_count=800, comment_count=120),
    )
    ok_base, score_base, reason_base = score_browse_candidate(cand, interests=[])
    assert ok_base is True
    assert "owner_pref=" not in reason_base

    # UP-only hit -> +0.8
    ok_up, score_up, reason_up = score_browse_candidate(
        cand,
        interests=[],
        owner_taste_hints={"owner_up_mids": {"300001"}},
        owner_taste_bias_weight=0.8,
    )
    assert ok_up is True
    assert round(score_up - score_base, 3) == 0.8
    assert "owner_pref=+0.80" in reason_up

    # Zone-only hit -> +0.4
    assert (
        compute_owner_taste_bonus(
            cand, owner_taste_hints={"owner_zones": {"美食"}}, weight=0.8
        )
        == 0.4
    )

    # Keyword-only hit -> +0.28
    assert (
        compute_owner_taste_bonus(
            cand, owner_taste_hints={"owner_keywords": {"拉花"}}, weight=0.8
        )
        == 0.28
    )

    # All three hits (0.8 + 0.4 + 0.28 = 1.48) MUST be capped at 1.5 * 0.8 = 1.2!
    ok_all, score_all, reason_all = score_browse_candidate(
        cand,
        interests=[],
        owner_taste_hints={
            "owner_ups": {"咖啡老王"},
            "owner_zones": {"美食"},
            "owner_keywords": {"拉花"},
        },
        owner_taste_bias_weight=0.8,
    )
    assert ok_all is True
    assert round(score_all - score_base, 3) == 1.2
    assert "owner_pref=+1.20" in reason_all

    # Weight <= 0 disables bias completely
    ok_zero, score_zero, reason_zero = score_browse_candidate(
        cand,
        interests=[],
        owner_taste_hints={
            "owner_ups": {"咖啡老王"},
            "owner_zones": {"美食"},
            "owner_keywords": {"拉花"},
        },
        owner_taste_bias_weight=0.0,
    )
    assert ok_zero is True
    assert score_zero == score_base
    assert "owner_pref=" not in reason_zero

    # _format_taste_summary_for_prompt appends low-weight owner hint when signals exist
    prompt_with = ProactiveBrowseOrchestrator._format_taste_summary_for_prompt(
        {
            "summary_text": "近7天看过3条",
            "owner_signals": {
                "owner_zones": ["美食", "手工"],
                "owner_ups": ["咖啡老王"],
                "owner_keywords": ["手冲", "拉花"],
            },
        }
    )
    assert "主人推荐/爱看方向：" in prompt_with
    assert "可适当留意，仍按自己真实喜好判断" in prompt_with
    assert "咖啡老王" in prompt_with

    prompt_without = ProactiveBrowseOrchestrator._format_taste_summary_for_prompt(
        {"summary_text": "近7天看过3条"}
    )
    assert "主人推荐/爱看方向" not in prompt_without
