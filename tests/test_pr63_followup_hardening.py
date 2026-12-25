"""Stage 2B follow-up hardening tests for PR #63 (Issue #59).

Covers:
1. `proactive.py` per-coroutine `ready_event` isolation (`_SHARE_COMMIT_READY_EVENT` ContextVar
   + explicit `ready_event` kwarg, removal of shared mutable `_pending_share_commit_event`),
   verifying concurrent `share_url_or_keyword` / `comment_at_owner_from_chat` / `run_once` calls
   never clobber each other's commit barrier.
2. `comment_verify.py` fail-closed idempotency guard when
   `store.mark_comment_verification_rolled_back(rpid)` raises an unexpected error (logs WARNING
   and refuses to run `unmark_shared` / `refund_usage`), while still propagating `CancelledError`.
3. `store.py` batched `comment_verification_status`, `comment_verification_rpid`, and
   `comment_verification_sole_share` (bool) enrichment on both `list_history()` and
   `search_watched()` (FTS5 + fallback paths, 1 batched query, zero N+1).
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import video_watch.companion.proactive as proactive_mod
import video_watch.providers.bilibili.comment_verify as verify_mod
from video_watch.companion.bridge import ShareOutcome, ShareTargetOutcome
from video_watch.companion.proactive import (
    ProactiveBrowseOrchestrator,
    ProactiveConfig,
    _SHARE_COMMIT_READY_EVENT,
)
from video_watch.models import VideoAuthor, VideoDigest, VideoMedia, WatchConfig
from video_watch.providers.bilibili.comment_verify import (
    CommentVerificationRecord,
    CommentVisibilityVerifier,
)
from video_watch.store import WatchStore


class _CaptureLogger:
    def __init__(self) -> None:
        self.records: list[tuple[str, str]] = []

    def _rec(self, level: str, msg: Any, *args: Any, **_kwargs: Any) -> None:
        text = str(msg)
        if args:
            try:
                text = text % args
            except Exception:
                text = f"{text} {args!r}"
        self.records.append((level, text))

    def debug(self, msg: Any, *args: Any, **kwargs: Any) -> None:
        self._rec("DEBUG", msg, *args, **kwargs)

    def info(self, msg: Any, *args: Any, **kwargs: Any) -> None:
        self._rec("INFO", msg, *args, **kwargs)

    def warning(self, msg: Any, *args: Any, **kwargs: Any) -> None:
        self._rec("WARNING", msg, *args, **kwargs)

    warn = warning

    def error(self, msg: Any, *args: Any, **kwargs: Any) -> None:
        self._rec("ERROR", msg, *args, **kwargs)

    def exception(self, msg: Any, *args: Any, **kwargs: Any) -> None:
        self._rec("ERROR", msg, *args, **kwargs)


def _sample_digest(bvid: str, *, title: str, score: float = 8.5) -> VideoDigest:
    return VideoDigest(
        platform="bilibili",
        media_id=bvid,
        title_or_desc=title,
        author_name="测试UP",
        summary=f"这是关于 {title} 的完整视频摘要。",
        impression="节奏清晰有趣",
        self_score=score,
        share_url=f"https://www.bilibili.com/video/{bvid}",
        mode_used="keyframes_audio",
        confidence="high",
    )


def _sample_media(bvid: str, *, aid: int, title: str) -> VideoMedia:
    return VideoMedia(
        platform="bilibili",
        media_id=bvid,
        aid=aid,
        cid=123456,
        title=title,
        desc=title,
        author=VideoAuthor(nickname="测试UP"),
        share_url=f"https://www.bilibili.com/video/{bvid}",
    )


class _StubBiliCommentClient:
    def __init__(self) -> None:
        self._next_rpid = 70001
        self.posts: list[tuple[int, str]] = []

    async def post_video_comment(
        self,
        oid: int,
        message: str,
        *,
        reply_type: int = 1,
        uri: str = "",
        at_name_to_mid: dict[str, int] | None = None,
    ) -> dict[str, Any]:
        del reply_type, uri, at_name_to_mid
        rpid = self._next_rpid
        self._next_rpid += 1
        self.posts.append((oid, message))
        return {
            "ok": True,
            "rpid": rpid,
            "oid": oid,
            "at_verified": True,
            "reply_state": 0,
            "invisible": False,
        }


class _RecordingVerifier:
    def __init__(self) -> None:
        self.scheduled: list[dict[str, Any]] = []

    def schedule_verification(self, **kwargs: Any) -> None:
        ev = kwargs.get("ready_event")
        self.scheduled.append(
            {
                **kwargs,
                "ready_event_set_at_schedule": bool(ev.is_set()) if ev is not None else None,
            }
        )


def _make_orchestrator(
    store: WatchStore,
    *,
    watch_service: Any,
    comment_client: Any,
    verifier: Any,
    clock: Any = None,
) -> ProactiveBrowseOrchestrator:
    pcfg = ProactiveConfig(
        qq_share_mode="message_only",
        bilibili_qq_share_mode="link_only",
        enable_bili_comment_at_share=True,
        bili_comment_at_owner_mid="12345678",
        bili_comment_at_owner_name="主人测试名",
        bili_comment_at_min_score=6.0,
        bili_comment_at_daily_limit=10,
        bili_comment_verify_enabled=True,
        daily_share_limit=10,
        daily_watch_limit=20,
    )
    bridge = SimpleNamespace(
        config=SimpleNamespace(prefer_private_companion=False, standalone_fallback_umos=()),
        record_watch_to_companion=None,
    )
    return ProactiveBrowseOrchestrator(
        watch_service=watch_service,
        http_transport=None,
        browser_transport=None,
        bridge=bridge,
        store=store,
        watch_config=WatchConfig(),
        proactive_config=pcfg,
        bili_comment_client=comment_client,
        comment_verifier=verifier,
        clock=clock,
    )


@pytest.mark.asyncio
async def test_proactive_concurrent_share_ready_events_are_isolated(tmp_path: Path) -> None:
    """Concurrent share flows must never overwrite each other's per-coroutine commit barrier."""
    now_box = [1_750_000_000.0]
    store = WatchStore(tmp_path / "concurrent_events.sqlite3", clock=lambda: now_box[0])
    await store.initialize()
    try:
        bv_a = "BV1concAAA11"
        bv_b = "BV1concBBB22"
        d_a = _sample_digest(bv_a, title="并发视频A")
        m_a = _sample_media(bv_a, aid=10001, title="并发视频A")
        d_b = _sample_digest(bv_b, title="并发视频B")
        m_b = _sample_media(bv_b, aid=10002, title="并发视频B")

        async def _watch_ref(ref: str, **_kwargs: Any) -> Any:
            if ref == bv_a:
                return SimpleNamespace(digest=d_a, media=m_a)
            return SimpleNamespace(digest=d_b, media=m_b)

        comment_client = _StubBiliCommentClient()
        verifier = _RecordingVerifier()
        orch = _make_orchestrator(
            store,
            watch_service=SimpleNamespace(watch_ref=_watch_ref),
            comment_client=comment_client,
            verifier=verifier,
            clock=lambda: now_box[0],
        )

        # Shared mutable instance attribute MUST be gone
        assert not hasattr(orch, "_pending_share_commit_event")

        a_paused_in_qq = asyncio.Event()
        release_a_qq = asyncio.Event()

        async def _fake_deliver_qq(**kwargs: Any) -> ShareOutcome:
            dig = kwargs["digest"]
            if dig.media_id == bv_a:
                a_paused_in_qq.set()
                await release_a_qq.wait()
            return ShareOutcome(
                accepted=False,
                channel="private_companion",
                reason="proactive_lane_busy",
                skipped_count=1,
                outcomes=[
                    ShareTargetOutcome(
                        target_redacted="12***78",
                        channel="private_companion",
                        accepted=False,
                        skipped=True,
                        reason="proactive_lane_busy",
                    )
                ],
            )

        orch._deliver_qq_share = _fake_deliver_qq  # type: ignore[method-assign]

        task_a = asyncio.create_task(orch.share_url_or_keyword(bv_a))
        try:
            await asyncio.wait_for(a_paused_in_qq.wait(), timeout=5.0)
        except TimeoutError:
            if task_a.done():
                raise AssertionError(f"task_a ended before QQ gate: {task_a.result()!r}")
            task_a.cancel()
            raise

        # While Task A is paused mid-flight inside QQ delivery, Task B starts AND finishes completely
        res_b = await orch.share_url_or_keyword(bv_b)
        assert res_b.status == "shared"
        assert len(verifier.scheduled) == 1
        rec_b = verifier.scheduled[0]
        ev_b = rec_b["ready_event"]
        assert isinstance(ev_b, asyncio.Event)
        assert rec_b["ready_event_set_at_schedule"] is False
        assert ev_b.is_set() is True

        # Advance fake clock past comment_at min interval before Task A resumes its comment post
        now_box[0] += 3600.0
        orch._last_bili_comment_at_ts = 0.0
        release_a_qq.set()
        res_a = await task_a
        assert res_a.status == "shared"
        assert len(verifier.scheduled) == 2
        rec_a = verifier.scheduled[1]
        ev_a = rec_a["ready_event"]
        assert isinstance(ev_a, asyncio.Event)
        assert ev_a is not ev_b
        assert rec_a["ready_event_set_at_schedule"] is False
        assert ev_a.is_set() is True

        # ContextVar must be cleanly reset to None after completion
        assert _SHARE_COMMIT_READY_EVENT.get() is None
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_proactive_explicit_ready_event_kwarg_and_error_reset(tmp_path: Path) -> None:
    """Explicit `ready_event` kwarg propagates to verifier and ContextVar resets even on failure."""
    store = WatchStore(tmp_path / "explicit_event.sqlite3")
    await store.initialize()
    try:
        bv = "BV1explCCC33"
        digest = _sample_digest(bv, title="显式屏障测试")
        media = _sample_media(bv, aid=10003, title="显式屏障测试")
        comment_client = _StubBiliCommentClient()
        verifier = _RecordingVerifier()
        orch = _make_orchestrator(
            store,
            watch_service=SimpleNamespace(watch_ref=None),
            comment_client=comment_client,
            verifier=verifier,
        )

        explicit_ev = asyncio.Event()
        out = await orch.deliver_cross_channel_share(
            digest,
            media=media,
            channel_override="bilibili",
            ready_event=explicit_ev,
        )
        assert out.accepted is True
        assert len(verifier.scheduled) == 1
        assert verifier.scheduled[0]["ready_event"] is explicit_ev
        assert _SHARE_COMMIT_READY_EVENT.get() is None

        # Verify ContextVar resets cleanly when deliver_cross_channel_share raises
        async def _boom(*_args: Any, **_kwargs: Any) -> Any:
            raise RuntimeError("boom")

        async def _watch_ref(_ref: str, **_kwargs: Any) -> Any:
            return SimpleNamespace(digest=digest, media=media)

        orch.watch_service = SimpleNamespace(watch_ref=_watch_ref)
        orch.deliver_cross_channel_share = _boom  # type: ignore[method-assign]
        with pytest.raises(RuntimeError, match="boom"):
            await orch.share_url_or_keyword(bv)
        assert _SHARE_COMMIT_READY_EVENT.get() is None
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_verifier_rollback_claim_error_fails_closed_and_propagates_cancel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If atomic rollback claim raises DB error, verifier MUST fail closed without unmark/refund."""
    cap = _CaptureLogger()
    monkeypatch.setattr(verify_mod, "logger", cap)

    calls: list[str] = []

    class _ErrorClaimStore:
        def __init__(self, exc: BaseException) -> None:
            self._exc = exc

        async def mark_comment_verification_rolled_back(self, rpid: int) -> bool:
            calls.append(f"claim:{rpid}")
            raise self._exc

        async def unmark_shared(self, media_key: str) -> dict[str, Any]:
            calls.append(f"unmark:{media_key}")
            return {"rolled_back": True}

        async def refund_usage(self, **kwargs: Any) -> dict[str, int]:
            calls.append(f"refund:{kwargs}")
            return {"watches": 0, "shares": 0, "tokens_est": 0}

    # 1. Unexpected DB error -> fail-closed (returns False, logs WARNING, skips unmark & refund)
    verifier = CommentVisibilityVerifier(
        comment_client=SimpleNamespace(),
        store=_ErrorClaimStore(RuntimeError("database is locked")),
    )
    rec = CommentVerificationRecord(
        rpid=88001,
        oid=20001,
        bvid="BV1lockFai01",
        status="shadow_hidden",
        media_key="bilibili:BV1lockFai01",
        sole_share=True,
        share_date="2026-12-25",
    )
    ok = await verifier._reconcile_swallowed_comment_share(
        rec,
        media_key="bilibili:BV1lockFai01",
        sole_comment_at_share=True,
        share_date="2026-12-25",
    )
    assert ok is False
    assert rec.rolled_back is False
    assert calls == ["claim:88001"]
    assert any(
        lvl == "WARNING" and "88001" in msg and "fail-closed" in msg
        for lvl, msg in cap.records
    )

    # 2. asyncio.CancelledError MUST propagate untouched without calling unmark/refund
    calls.clear()
    verifier_cancel = CommentVisibilityVerifier(
        comment_client=SimpleNamespace(),
        store=_ErrorClaimStore(asyncio.CancelledError()),
    )
    with pytest.raises(asyncio.CancelledError):
        await verifier_cancel._reconcile_swallowed_comment_share(
            rec,
            media_key="bilibili:BV1lockFai01",
            sole_comment_at_share=True,
            share_date="2026-12-25",
        )
    assert calls == ["claim:88001"]


@pytest.mark.asyncio
async def test_store_list_history_and_search_watched_attach_verification_status_and_sole_share(
    tmp_path: Path,
) -> None:
    """Both `list_history()` and `search_watched()` attach status, rpid, and sole_share in 1 batch query."""
    store = WatchStore(tmp_path / "search_and_history_cv.sqlite3")
    await store.initialize()
    try:
        # 1. Sole comment share pending verification
        d_sole = _sample_digest("BV1solePen01", title="咖啡手冲指南唯一通道")
        await store.mark_watched(d_sole.media_key, d_sole, source_channel="proactive")
        await store.mark_shared(d_sole.media_key, platform="bilibili", digest=d_sole)
        await store.upsert_comment_verification(
            {
                "rpid": 91001,
                "oid": 31001,
                "bvid": "BV1solePen01",
                "status": "pending",
                "media_key": d_sole.media_key,
                "sole_share": True,
                "share_date": "2026-12-25",
                "created_at": 1000.0,
                "updated_at": 1000.0,
            }
        )

        # 2. Multi-channel share (QQ succeeded + comment under_review, sole_share=False)
        #    Also insert an older verification row to ensure newest rpid wins.
        d_multi = _sample_digest("BV1multRv002", title="咖啡手冲指南多通道")
        await store.mark_watched(d_multi.media_key, d_multi, source_channel="proactive")
        await store.mark_shared(d_multi.media_key, platform="bilibili", digest=d_multi)
        await store.upsert_comment_verification(
            {
                "rpid": 91002,
                "oid": 31002,
                "bvid": "BV1multRv002",
                "status": "shadow_hidden",
                "media_key": d_multi.media_key,
                "sole_share": True,
                "share_date": "2026-12-24",
                "created_at": 900.0,
                "updated_at": 900.0,
            }
        )
        await store.upsert_comment_verification(
            {
                "rpid": 91003,
                "oid": 31002,
                "bvid": "BV1multRv002",
                "status": "under_review",
                "media_key": d_multi.media_key,
                "sole_share": False,
                "share_date": "2026-12-25",
                "created_at": 1100.0,
                "updated_at": 1100.0,
            }
        )

        # 3. Swallowed & rolled back video (state=watched, status=shadow_hidden, sole_share=True)
        d_swal = _sample_digest("BV1swalBk003", title="咖啡手冲指南吞评回滚")
        await store.mark_watched(d_swal.media_key, d_swal, source_channel="proactive")
        await store.upsert_comment_verification(
            {
                "rpid": 91004,
                "oid": 31003,
                "bvid": "BV1swalBk003",
                "status": "shadow_hidden",
                "media_key": d_swal.media_key,
                "sole_share": True,
                "rolled_back": True,
                "share_date": "2026-12-25",
                "created_at": 1200.0,
                "updated_at": 1200.0,
            }
        )

        # 4. Douyin video (no comment verification row -> default empty / 0 / False)
        d_dy = VideoDigest(
            platform="douyin",
            media_id="740000009999",
            title_or_desc="咖啡手冲指南抖音原片",
            author_name="抖音咖啡师",
            summary="抖音手冲视频摘要",
            self_score=8.0,
            share_url="https://www.douyin.com/video/740000009999",
            mode_used="keyframes_audio",
            confidence="high",
        )
        await store.mark_watched(d_dy.media_key, d_dy, source_channel="proactive")

        expected = {
            d_sole.media_key: ("pending", 91001, True),
            d_multi.media_key: ("under_review", 91003, False),
            d_swal.media_key: ("shadow_hidden", 91004, True),
            d_dy.media_key: ("", 0, False),
        }

        def _assert_matches(items: list[dict[str, Any]]) -> None:
            by_key = {it["media_key"]: it for it in items}
            for mkey, (st, rpid, sole) in expected.items():
                assert mkey in by_key
                row = by_key[mkey]
                assert row["comment_verification_status"] == st
                assert row["comment_verification_rpid"] == rpid
                assert row["comment_verification_sole_share"] is sole

        # A. list_history()
        hist = await store.list_history(limit=20)
        _assert_matches(hist)

        # B. search_watched() FTS5 primary path + 1 batched comment_verifications query check
        cv_queries: list[str] = []
        orig_conn = store._require_conn()

        class _CountingConn:
            def __getattr__(self, name: str) -> Any:
                return getattr(orig_conn, name)

            def execute(self, sql: str, *args: Any, **kwargs: Any) -> Any:
                if "FROM comment_verifications" in sql:
                    cv_queries.append(sql)
                return orig_conn.execute(sql, *args, **kwargs)

        store._conn = _CountingConn()  # type: ignore[assignment]
        try:
            searched_fts = await store.search_watched("咖啡手冲指南", top_k=10)
            _assert_matches(searched_fts)
            assert len(cv_queries) == 1

            # C. search_watched() fail-open fallback path (FTS5 disabled)
            cv_queries.clear()
            store._fts5_enabled = False
            searched_fb = await store.search_watched("咖啡手冲指南", top_k=10)
            _assert_matches(searched_fb)
            assert len(cv_queries) == 1
        finally:
            store._conn = orig_conn
    finally:
        await store.close()
