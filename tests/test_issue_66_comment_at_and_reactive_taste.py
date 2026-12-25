"""Regression tests for Issue #66:
1. `video_comment_at_owner` / `ProactiveBrowseOrchestrator.comment_at_owner_from_chat`:
   - Explicit named `video` without explicit `min_score > 0` bypasses `bili_comment_at_min_score`
     (both `self_score=None` from reactive watches and low scores < config threshold), honoring
     direct owner commands while preserving ALL 9 safety guardrails (`video_not_watched`,
     `metadata_only_not_supported`, `already_commented`, `quota_exceeded`, `role_gate_blocked`,
     `emergency_read_only`, etc.).
   - Explicit named `video` WITH explicit `min_score > 0` still enforces `score_below_threshold`
     with actionable reason text.
   - Auto-pick mode (`video=""`) strictly preserves `bili_comment_at_min_score` filtering.
2. `VideoWatchService.watch_media` (`reactive.py`):
   - Persists scored / affinity-tagged interactive watches (`reactive`, `llm_tool`, `command_watch`)
     into `watch_taste` with `source_tag="reactive"` fail-open.
   - Never writes `watch_taste` for `proactive*`, `watchlist`, `comment_context*`, `web_sandbox`,
     `manual_share`, unrated (`self_score=None` & no affinity), pure ads, or uncacheable digests.
   - Low-scored `reactive` watches never trigger `store.get_skipped_ups()` UP auto-ban.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from video_watch.companion.proactive import (
    ProactiveBrowseOrchestrator,
    ProactiveConfig,
)
from video_watch.companion.reactive import ReactiveConfig, VideoWatchService
from video_watch.companion.role_gate import RoleBrowseDecision
from video_watch.models import VideoAuthor, VideoDigest, VideoMedia, WatchConfig
from video_watch.store import WatchStore


def _make_digest(
    bvid: str,
    *,
    title: str = "测试长视频解析",
    self_score: float | None = 8.4,
    mode_used: str = "keyframes_audio",
    confidence: str = "high",
    cacheable: bool = True,
    is_pure_ad: bool = False,
    persona_affinity: str = "",
    taste_reason: str = "",
    tname: str = "影视",
    up_mid: str = "888001",
    author_name: str = "影评UP",
) -> VideoDigest:
    return VideoDigest(
        platform="bilibili",
        media_id=bvid,
        media_key=f"bilibili:{bvid}",
        title_or_desc=title,
        author_name=author_name,
        share_url=f"https://www.bilibili.com/video/{bvid}",
        summary="视频拆解了开场镜头的经典反差与剪辑节奏。",
        visual_highlights=["开场霓虹夜景天台对峙画面"],
        spoken_points=["讲解了经典台词的反转铺垫"],
        impression="开场那段反差太乐了",
        self_score=self_score,
        persona_affinity=persona_affinity,
        taste_reason=taste_reason,
        tname=tname,
        up_mid=up_mid,
        mode_used=mode_used,
        confidence=confidence,
        cacheable=cacheable,
        is_pure_ad=is_pure_ad,
    )


def _make_media(bvid: str, *, aid: int = 660001, title: str = "测试长视频解析", uid: str = "888001") -> VideoMedia:
    return VideoMedia(
        platform="bilibili",
        media_id=bvid,
        aid=aid,
        cid=112233,
        title=title,
        desc=title,
        tname="影视",
        author=VideoAuthor(uid=uid, nickname="影评UP"),
        share_url=f"https://www.bilibili.com/video/{bvid}",
    )


class _StubBiliAuth:
    def is_logged_in(self) -> bool:
        return True


class _StubBiliCommentClient:
    def __init__(self) -> None:
        self.auth = _StubBiliAuth()
        self.posts: list[dict[str, Any]] = []
        self._rpid = 660100

    async def post_video_comment(
        self,
        oid: int,
        message: str,
        *,
        reply_type: int = 1,
        uri: str = "",
        at_name_to_mid: dict[str, int] | None = None,
    ) -> dict[str, Any]:
        self._rpid += 1
        self.posts.append(
            {
                "oid": oid,
                "message": message,
                "reply_type": reply_type,
                "uri": uri,
                "at_name_to_mid": dict(at_name_to_mid or {}),
            }
        )
        return {
            "ok": True,
            "rpid": self._rpid,
            "oid": oid,
            "at_verified": True,
            "reply_state": 0,
            "invisible": False,
        }


class _StubBiliHttp:
    def __init__(self, aid_map: dict[str, int]) -> None:
        self.aid_map = dict(aid_map)

    async def fetch_media(self, ref: str, **_kwargs: Any) -> VideoMedia:
        bvid = str(ref).split(":", 1)[0]
        return _make_media(bvid, aid=self.aid_map.get(bvid, 660001))


def _make_orch(
    store: WatchStore,
    *,
    comment_client: _StubBiliCommentClient,
    bili_http: _StubBiliHttp,
    min_score: float = 6.5,
    daily_limit: int = 10,
    role_gate: Any = None,
    risk_hub: Any = None,
) -> ProactiveBrowseOrchestrator:
    pcfg = ProactiveConfig(
        enable_bili_comment_at_share=True,
        bili_comment_at_owner_mid="12345678",
        bili_comment_at_owner_name="测试主人",
        bili_comment_at_min_score=min_score,
        bili_comment_at_daily_limit=daily_limit,
        bili_comment_verify_enabled=False,
        daily_share_limit=daily_limit,
    )
    bridge = SimpleNamespace(
        config=SimpleNamespace(prefer_private_companion=False, standalone_fallback_umos=()),
        record_watch_to_companion=None,
    )
    return ProactiveBrowseOrchestrator(
        watch_service=SimpleNamespace(),
        http_transport=None,
        browser_transport=None,
        bridge=bridge,
        store=store,
        watch_config=WatchConfig(),
        proactive_config=pcfg,
        bili_http_client=bili_http,
        bili_comment_client=comment_client,
        role_gate=role_gate,
        risk_hub=risk_hub,
    )


@pytest.mark.asyncio
async def test_explicit_video_bypasses_score_floor_for_unrated_and_low_score_and_honors_explicit_min_score(
    tmp_path: Path,
) -> None:
    """Issue #66 core: owner-named video succeeds when unrated/low-score, unless explicit min_score > 0."""
    store = WatchStore(tmp_path / "issue66_comment_at.sqlite3")
    await store.initialize()
    try:
        # 1. Exact Issue #66 scenario: reactive-watched video with self_score=None
        d_unrated = _make_digest("BV1b7UQzYEkW", title="无间道开场反差名场面", self_score=None)
        # 2. Owner-named video with low self_score=5.2 (< configured 6.5)
        d_low = _make_digest("BV1lowSco660", title="有点抽象但主人点名要评", self_score=5.2)
        # 3. metadata_only video MUST still be blocked even when named
        d_meta = _make_digest(
            "BV1metaNo660",
            title="仅有元数据未看",
            self_score=None,
            mode_used="metadata_only",
            confidence="metadata_only",
        )
        for d in (d_unrated, d_low, d_meta):
            await store.mark_watched(d.media_key, d, platform="bilibili", source_channel="reactive")

        client = _StubBiliCommentClient()
        bili_http = _StubBiliHttp(
            {"BV1b7UQzYEkW": 700111, "BV1lowSco660": 700222, "BV1metaNo660": 700333}
        )
        orch = _make_orch(store, comment_client=client, bili_http=bili_http, min_score=6.5)

        # Auto-pick (video="") MUST still enforce config threshold 6.5 -> neither unrated nor 5.2 picked!
        r_auto = await orch.comment_at_owner_from_chat(video="", recent_days=1)
        assert r_auto["ok"] is False
        assert r_auto["status"] == "no_candidate"
        assert len(client.posts) == 0

        # Explicit named video + explicit min_score=6.5 -> still blocked with actionable guidance
        r_unrated_explicit = await orch.comment_at_owner_from_chat(
            video="BV1b7UQzYEkW",
            min_score=6.5,
            comment="无间道那开场乐死我了",
        )
        assert r_unrated_explicit["ok"] is False
        assert r_unrated_explicit["status"] == "score_below_threshold"
        assert "暂无自评分" in r_unrated_explicit["reason"]
        assert "min_score" in r_unrated_explicit["reason"]

        r_low_explicit = await orch.comment_at_owner_from_chat(
            video="BV1lowSco660",
            min_score=6.5,
        )
        assert r_low_explicit["ok"] is False
        assert r_low_explicit["status"] == "score_below_threshold"
        assert "5.2" in r_low_explicit["reason"]
        assert "min_score" in r_low_explicit["reason"]

        # Dry-run precheck with empty comment works for unrated named video
        r_dry = await orch.comment_at_owner_from_chat(
            video="BV1b7UQzYEkW",
            comment="",
            dry_run=True,
        )
        assert r_dry["ok"] is True
        assert r_dry["status"] == "dry_run"
        assert r_dry["self_score"] is None
        assert "@测试主人" in r_dry["comment_text"]
        assert len(client.posts) == 0

        # Real post for unrated named video with crafted comment -> SUCCEEDS!
        r_sent = await orch.comment_at_owner_from_chat(
            video="BV1b7UQzYEkW",
            comment="《无间道》那开场乐死我了，节奏反转太绝了！",
        )
        assert r_sent["ok"] is True
        assert r_sent["status"] == "sent"
        assert r_sent["bvid"] == "BV1b7UQzYEkW"
        assert r_sent["self_score"] is None
        assert "@测试主人" in r_sent["comment_text"]
        assert "《无间道》那开场乐死我了" in r_sent["comment_text"]
        assert len(client.posts) == 1

        # Dedup guardrail still blocks duplicate post on same named video
        r_dup = await orch.comment_at_owner_from_chat(video="BV1b7UQzYEkW", comment="再来一条")
        assert r_dup["ok"] is False
        assert r_dup["status"] == "already_commented"

        # Real post for low-score named video (without explicit min_score) -> SUCCEEDS!
        r_low_ok = await orch.comment_at_owner_from_chat(
            video="BV1lowSco660",
            comment="虽然有点抽象但确实把我逗乐了",
        )
        assert r_low_ok["ok"] is True
        assert r_low_ok["status"] == "sent"
        assert r_low_ok["self_score"] == pytest.approx(5.2)
        assert len(client.posts) == 2

        # Guardrails: metadata_only & unwatched MUST still be blocked
        r_meta = await orch.comment_at_owner_from_chat(video="BV1metaNo660", comment="硬发")
        assert r_meta["ok"] is False
        assert r_meta["status"] == "metadata_only_not_supported"

        r_unseen = await orch.comment_at_owner_from_chat(video="BV1unseen660", comment="硬发")
        assert r_unseen["ok"] is False
        assert r_unseen["status"] == "video_not_watched"
        assert len(client.posts) == 2
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_explicit_video_still_enforces_risk_hub_role_gate_and_quota(tmp_path: Path) -> None:
    """Bypassing score floor for explicit video MUST NOT relax emergency_read_only, role_gate, or quota."""
    store = WatchStore(tmp_path / "issue66_guards.sqlite3")
    await store.initialize()
    try:
        d = _make_digest("BV1grdChk660", title="护栏测试视频", self_score=None)
        await store.mark_watched(d.media_key, d, platform="bilibili", source_channel="reactive")
        client = _StubBiliCommentClient()
        bili_http = _StubBiliHttp({"BV1grdChk660": 700444})

        # 1. Emergency read-only blocks
        ro_hub = SimpleNamespace(
            is_emergency_read_only=lambda: (True, "manual_emergency_lock"),
            is_cooling_down=lambda _ep: (False, 0.0, ""),
        )
        orch_ro = _make_orch(store, comment_client=client, bili_http=bili_http, risk_hub=ro_hub)
        r_ro = await orch_ro.comment_at_owner_from_chat(video="BV1grdChk660", comment="看看")
        assert r_ro["ok"] is False
        assert r_ro["status"] == "emergency_read_only"

        # 2. Role gate (e.g. sleeping) blocks
        class _SleepGate:
            async def evaluate(self, **_kwargs: Any) -> RoleBrowseDecision:
                return RoleBrowseDecision(allow_browse=False, allow_share=False, reason="sleeping")

        orch_rg = _make_orch(store, comment_client=client, bili_http=bili_http, role_gate=_SleepGate())
        r_rg = await orch_rg.comment_at_owner_from_chat(video="BV1grdChk660", comment="看看")
        assert r_rg["ok"] is False
        assert r_rg["status"] == "role_gate_blocked"

        # 3. Exhausted quota blocks
        orch_q = _make_orch(store, comment_client=client, bili_http=bili_http, daily_limit=0)
        r_q = await orch_q.comment_at_owner_from_chat(video="BV1grdChk660", comment="看看")
        assert r_q["ok"] is False
        assert r_q["status"] == "quota_exceeded"
        assert len(client.posts) == 0
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_reactive_watch_media_records_watch_taste_only_for_scored_interactive_sources(
    tmp_path: Path,
) -> None:
    """`watch_media()` writes `watch_taste` with `source_tag='reactive'` only for interactive scored watches."""
    store = WatchStore(tmp_path / "issue66_reactive_taste.sqlite3")
    await store.initialize()
    try:
        digests_by_bvid: dict[str, VideoDigest] = {
            "BV1rctScr001": _make_digest(
                "BV1rctScr001",
                title="私聊发来的高分电影解析",
                self_score=8.3,
                persona_affinity="like",
                taste_reason="剪辑很有张力",
                up_mid="551100",
            ),
            "BV1toolAf002": _make_digest(
                "BV1toolAf002",
                title="工具看片仅带亲和度",
                self_score=None,
                persona_affinity="love",
                up_mid="552200",
            ),
            "BV1cmdScr003": _make_digest(
                "BV1cmdScr003",
                title="命令看片带分",
                self_score=7.4,
                up_mid="553300",
            ),
            "BV1unrtd0004": _make_digest(
                "BV1unrtd0004",
                title="无评分无亲和度不写taste",
                self_score=None,
                persona_affinity="",
                up_mid="554400",
            ),
            "BV1pureAd005": _make_digest(
                "BV1pureAd005",
                title="纯广告不写taste",
                self_score=2.0,
                is_pure_ad=True,
                up_mid="555500",
            ),
            "BV1noCach006": _make_digest(
                "BV1noCach006",
                title="不可缓存不写taste",
                self_score=8.0,
                cacheable=False,
                up_mid="556600",
            ),
            "BV1proact007": _make_digest(
                "BV1proact007",
                title="主动刷片不重复写taste",
                self_score=8.9,
                up_mid="557700",
            ),
            "BV1sandbx008": _make_digest(
                "BV1sandbx008",
                title="控制台沙盒不污染taste",
                self_score=9.1,
                up_mid="558800",
            ),
            "BV1lowUpA009": _make_digest(
                "BV1lowUpA009",
                title="低分私聊视频1",
                self_score=2.5,
                persona_affinity="dislike",
                up_mid="999000",
            ),
            "BV1lowUpB010": _make_digest(
                "BV1lowUpB010",
                title="低分私聊视频2",
                self_score=2.8,
                persona_affinity="dislike",
                up_mid="999000",
            ),
            "BV1lowUpC011": _make_digest(
                "BV1lowUpC011",
                title="低分私聊视频3",
                self_score=2.2,
                persona_affinity="dislike",
                up_mid="999000",
            ),
        }

        class _FakeUnderstandEngine:
            async def understand(self, media: VideoMedia, **_kwargs: Any) -> VideoDigest:
                return digests_by_bvid[media.media_id]

        svc = VideoWatchService(
            context=None,
            http_transport=None,  # type: ignore[arg-type]
            browser_transport=None,
            understand_engine=_FakeUnderstandEngine(),  # type: ignore[arg-type]
            store=store,
            watch_config=WatchConfig(temp_dir=str(tmp_path / "tmp")),
            reactive_config=ReactiveConfig(inject_keyframes_to_chat=False),
            thumb_cache_dir=tmp_path / "thumbs",
        )

        # Interactive sources -> should write with source_tag='reactive'
        await svc.watch_media(_make_media("BV1rctScr001", uid="551100"), source_channel="reactive", collect_thumbs=False)
        await svc.watch_media(_make_media("BV1toolAf002", uid="552200"), source_channel="llm_tool", collect_thumbs=False)
        await svc.watch_media(_make_media("BV1cmdScr003", uid="553300"), source_channel="command_watch", collect_thumbs=False)

        # Unrated / pure_ad / uncacheable / non-interactive sources -> MUST NOT write
        await svc.watch_media(_make_media("BV1unrtd0004", uid="554400"), source_channel="reactive", collect_thumbs=False)
        await svc.watch_media(_make_media("BV1pureAd005", uid="555500"), source_channel="reactive", collect_thumbs=False)
        await svc.watch_media(_make_media("BV1noCach006", uid="556600"), source_channel="reactive", collect_thumbs=False)
        await svc.watch_media(_make_media("BV1proact007", uid="557700"), source_channel="proactive_bilibili", collect_thumbs=False)
        await svc.watch_media(_make_media("BV1proact007", uid="557700"), source_channel="watchlist", force_refresh=True, collect_thumbs=False)
        await svc.watch_media(_make_media("BV1proact007", uid="557700"), source_channel="comment_context:owner", force_refresh=True, collect_thumbs=False)
        await svc.watch_media(_make_media("BV1sandbx008", uid="558800"), source_channel="web_sandbox", collect_thumbs=False)
        await svc.watch_media(_make_media("BV1sandbx008", uid="558800"), source_channel="manual_share", force_refresh=True, collect_thumbs=False)

        summary = await store.get_recent_taste_summary(days=7)
        by_key = {item["media_key"]: item for item in summary["recent_items"]}
        assert set(by_key.keys()) == {
            "bilibili:BV1rctScr001",
            "bilibili:BV1toolAf002",
            "bilibili:BV1cmdScr003",
        }
        assert by_key["bilibili:BV1rctScr001"]["source_tag"] == "reactive"
        assert by_key["bilibili:BV1rctScr001"]["self_score"] == pytest.approx(8.3)
        assert by_key["bilibili:BV1rctScr001"]["persona_affinity"] == "like"
        assert by_key["bilibili:BV1rctScr001"]["taste_reason"] == "剪辑很有张力"
        assert by_key["bilibili:BV1toolAf002"]["source_tag"] == "reactive"
        assert by_key["bilibili:BV1cmdScr003"]["source_tag"] == "reactive"

        # 3 low-score reactive watches for same UP MUST NEVER trigger get_skipped_ups() UP auto-ban
        for bvid in ("BV1lowUpA009", "BV1lowUpB010", "BV1lowUpC011"):
            await svc.watch_media(_make_media(bvid, uid="999000"), source_channel="reactive", collect_thumbs=False)
        skipped_ups = await store.get_skipped_ups(min_videos=2, max_avg=5.0)
        assert "999000" not in skipped_ups
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_reactive_watch_media_taste_write_is_fail_open_on_minimal_or_failing_store(
    tmp_path: Path,
) -> None:
    """Minimal mock stores (no `record_watch_taste`) or failing taste writes never break `watch_media`."""

    class _MinimalStore:
        async def get_cached_digest(self, *_args: Any, **_kwargs: Any) -> None:
            return None

        async def mark_watched(self, *_args: Any, **_kwargs: Any) -> bool:
            return True

        async def increment_usage(self, **_kwargs: Any) -> None:
            return None

    class _FailingTasteStore(_MinimalStore):
        async def record_watch_taste(self, *_args: Any, **_kwargs: Any) -> int:
            raise RuntimeError("transient taste db error")

    digest = _make_digest("BV1flOpn001", title="兜底测试", self_score=8.5)

    class _Engine:
        async def understand(self, *_args: Any, **_kwargs: Any) -> VideoDigest:
            return digest

    for fake_store in (_MinimalStore(), _FailingTasteStore()):
        svc = VideoWatchService(
            context=None,
            http_transport=None,  # type: ignore[arg-type]
            browser_transport=None,
            understand_engine=_Engine(),  # type: ignore[arg-type]
            store=fake_store,  # type: ignore[arg-type]
            watch_config=WatchConfig(temp_dir=str(tmp_path / "tmp")),
            reactive_config=ReactiveConfig(inject_keyframes_to_chat=False),
            thumb_cache_dir=tmp_path / "thumbs",
        )
        res = await svc.watch_media(
            _make_media("BV1flOpn001"), source_channel="reactive", collect_thumbs=False
        )
        assert res.digest.media_id == "BV1flOpn001"
        assert res.digest.self_score == pytest.approx(8.5)


def test_video_comment_at_owner_docstring_clarifies_explicit_video_and_dry_run_precheck() -> None:
    main_src = (Path(__file__).resolve().parent.parent / "main.py").read_text(encoding="utf-8")
    idx = main_src.index('@filter.llm_tool(name="video_comment_at_owner")')
    doc_slice = main_src[idx : idx + 1500]
    assert "默认不受配置自评分门槛限制" in doc_slice
    assert "min_score > 0" in doc_slice
    assert "dry_run=true" in doc_slice
