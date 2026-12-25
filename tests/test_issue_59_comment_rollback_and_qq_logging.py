"""Regression & integration tests for Issue #59:
1. Atomic `WatchStore.unmark_shared` + Layer-1 dedup preservation + `list_history()` batched O(1)
   `comment_verification_status` enrichment + idempotent `comment_verifications` migration.
2. `CommentVisibilityVerifier` sole-channel rollback + `refund_usage(shares=1, date_str=...)`
   on CP2 `shadow_hidden`/`deleted_or_filtered` and authoritative CP1 `remote_state==17`, with
   strict sole-channel guard (MUST NOT roll back when QQ/Douyin DM succeeded) and idempotency.
3. Sibling fix: `ProactiveBrowseOrchestrator` lazy fallback `CommentVisibilityVerifier` injects
   `risk_hub=self.risk_hub`.
4. `CompanionBridge` unified `_PROACTIVE_POLICY_SKIP_TOKENS` (`lane_busy`, `lane_full`,
   `concurrency`, `skipped` across both `stop_code` & `err_code`) + redacted per-target
   `INFO` (policy skip) / `WARNING` (non-skip failure) logging.
5. `ProactiveBrowseOrchestrator` (`deliver_cross_channel_share`, `_background_loop`, `run_once`,
   `comment_at_owner_from_chat`) partial-success per-channel summary logging (`channels=...`)
   and `notes`/`session_items` surfacing.
6. WebUI `labelHistoryState` verification state pills (`评论核验中` / `评论被吞 · 未送达`) and
   6-theme WCAG AA contrast (`>= 4.5:1`).
"""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import sqlite3
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import video_watch.companion.bridge as bridge_mod
import video_watch.companion.proactive as proactive_mod
import video_watch.providers.bilibili.comment_verify as verify_mod
from video_watch.companion.bridge import (
    CompanionBridge,
    CompanionBridgeConfig,
    ShareOutcome,
    ShareTargetOutcome,
    _CompanionV2Types,
    _PROACTIVE_POLICY_SKIP_TOKENS,
    _is_proactive_policy_skip,
)
from video_watch.companion.proactive import (
    BrowseRunResult,
    ProactiveBrowseOrchestrator,
    ProactiveConfig,
)
from video_watch.models import VideoAuthor, VideoDigest, VideoMedia, WatchConfig
from video_watch.providers.bilibili.comment_verify import CommentVisibilityVerifier
from video_watch.store import WatchStore

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
DASHBOARD_DIR = PLUGIN_ROOT / "views" / "dashboard"


class _CaptureLogger:
    """Deterministic logger double that works both with and without real `astrbot` installed."""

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


def _sample_bili_digest(
    bvid: str = "BV1Iss590001",
    *,
    media_key: str = "",
    self_score: float = 8.8,
    title: str = "一只猫猫在研究机械键盘",
) -> VideoDigest:
    return VideoDigest(
        platform="bilibili",
        media_id=bvid,
        media_key=media_key or f"bilibili:{bvid}",
        title_or_desc=title,
        author_name="测试UP",
        share_url=f"https://www.bilibili.com/video/{bvid}",
        summary="很可爱的猫猫视频",
        impression="很治愈",
        self_score=self_score,
        mode_used="video",
        cacheable=True,
    )


def _sample_bili_media(bvid: str = "BV1Iss590001", *, aid: int = 590001) -> VideoMedia:
    return VideoMedia(
        platform="bilibili",
        media_id=bvid,
        aid=aid,
        cid=123456,
        title="一只猫猫在研究机械键盘",
        desc="一只猫猫在研究机械键盘",
        author=VideoAuthor(nickname="测试UP"),
        share_url=f"https://www.bilibili.com/video/{bvid}",
    )


# ---------------------------------------------------------------------------
# 1. Store: Atomic `unmark_shared`, migration idempotency & batched `list_history`
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_store_unmark_shared_reverts_state_recomputes_importance_and_keeps_layer1_dedup(
    tmp_path: Path,
) -> None:
    now = 1_760_000_100.0
    store = WatchStore(tmp_path / "unmark.db", clock=lambda: now, date_fn=lambda: "2026-12-24")
    await store.initialize()
    try:
        digest = _sample_bili_digest("BV1RollBack1", self_score=8.0)
        await store.mark_watched(digest.media_key, digest, platform="bilibili")
        watched_row = await store.get_video(digest.media_key)
        assert watched_row is not None
        watched_importance = float(watched_row["importance"])

        await store.mark_shared(digest.media_key, platform="bilibili", digest=digest)
        await store.upsert_comment_verification(
            {
                "rpid": 5901001,
                "oid": 5901,
                "bvid": "BV1RollBack1",
                "owner_mid": "123456",
                "at_verified": True,
                "status": "shadow_hidden",
                "media_key": digest.media_key,
                "sole_share": True,
                "share_date": "2026-12-24",
            }
        )

        shared_row = await store.get_video(digest.media_key)
        assert shared_row is not None
        assert shared_row["state"] == "shared"
        assert int(shared_row["share_count"]) == 1
        assert float(shared_row["importance"]) > watched_importance
        shared_ts = float(shared_row["shared_at"])

        # Mismatched expected_shared_at refuses rollback
        mismatch = await store.unmark_shared(
            digest.media_key, expected_shared_at=shared_ts - 60.0
        )
        assert mismatch["rolled_back"] is False
        assert mismatch["reason"] == "shared_at_mismatch"
        still_shared = await store.get_video(digest.media_key)
        assert still_shared is not None and still_shared["state"] == "shared"

        # Matching rollback reverts state -> 'watched', clears shared_at, recomputes importance
        res = await store.unmark_shared(digest.media_key, expected_shared_at=shared_ts)
        assert res["rolled_back"] is True
        assert res["reverted_to_fallback"] is True
        assert res["prev_state"] == "shared"
        assert res["new_state"] == "watched"
        assert res["prev_share_count"] == 1
        assert res["new_share_count"] == 0

        reverted = await store.get_video(digest.media_key)
        assert reverted is not None
        assert reverted["state"] == "watched"
        assert reverted["shared_at"] is None
        assert int(reverted["share_count"]) == 0
        assert float(reverted["importance"]) == pytest.approx(watched_importance)

        # Layer-1 dedup MUST stay intact so Avalon-flagged video is never re-commented!
        dedup = await store.get_bili_comment_at_status("BV1RollBack1", owner_mid="123456")
        assert dedup["already_commented"] is True
        assert dedup["verification_status"] == "shadow_hidden"
        assert dedup["already_shared"] is False

        # Candidate selector MUST also exclude it via Layer-1 comment_verifications
        cands = await store.list_bili_comment_at_candidates(
            recent_days=7, min_score=6.0, owner_mid="123456"
        )
        assert all(c["base_bvid"] != "BV1RollBack1" for c in cands)

        # Calling unmark_shared again on already-watched row is a safe no-op
        again = await store.unmark_shared(digest.media_key)
        assert again["rolled_back"] is False
        assert again["reason"] == "not_shared"

        # Invalid fallback_state raises ValueError
        with pytest.raises(ValueError):
            await store.unmark_shared(digest.media_key, fallback_state="bogus")  # type: ignore[arg-type]
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_store_unmark_shared_multi_share_keeps_shared_and_handles_page_suffix(
    tmp_path: Path,
) -> None:
    store = WatchStore(tmp_path / "multi_share.db")
    await store.initialize()
    try:
        # Shared twice (e.g. earlier QQ share + later bili_comment_at): decrement 2 -> 1 stays 'shared'
        d_multi = _sample_bili_digest("BV1MultiShr1")
        await store.mark_shared(d_multi.media_key, platform="bilibili", digest=d_multi)
        await store.mark_shared(d_multi.media_key, platform="bilibili", digest=d_multi)
        res = await store.unmark_shared(d_multi.media_key)
        assert res["rolled_back"] is True
        assert res["reverted_to_fallback"] is False
        assert res["new_state"] == "shared"
        assert res["new_share_count"] == 1
        row = await store.get_video(d_multi.media_key)
        assert row is not None
        assert row["state"] == "shared"
        assert int(row["share_count"]) == 1
        assert row["shared_at"] is not None

        # Multi-page :p2 video unmarked via base bvid fallback
        d_page = _sample_bili_digest("BV1PageVid02", media_key="bilibili:BV1PageVid02:p2")
        await store.mark_shared("bilibili:BV1PageVid02:p2", platform="bilibili", digest=d_page)
        res_page = await store.unmark_shared("bilibili:BV1PageVid02")
        assert res_page["rolled_back"] is True
        assert res_page["media_key"] == "bilibili:BV1PageVid02:p2"
        assert res_page["new_state"] == "watched"
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_store_comment_verifications_legacy_migration_and_atomic_rollback_claim(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "legacy_cv.db"
    # Pre-seed an old-schema comment_verifications table missing the 4 new columns
    raw_conn = sqlite3.connect(str(db_file))
    raw_conn.execute(
        """
        CREATE TABLE comment_verifications (
            rpid INTEGER PRIMARY KEY,
            oid INTEGER NOT NULL DEFAULT 0,
            reply_type INTEGER NOT NULL DEFAULT 1,
            bvid TEXT NOT NULL DEFAULT '',
            owner_mid TEXT NOT NULL DEFAULT '',
            at_verified INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'pending',
            checkpoint1_status TEXT NOT NULL DEFAULT '',
            checkpoint2_status TEXT NOT NULL DEFAULT '',
            anon_found INTEGER NOT NULL DEFAULT 0,
            auth_found INTEGER NOT NULL DEFAULT 0,
            note TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        )
        """
    )
    raw_conn.execute(
        """
        INSERT INTO comment_verifications (rpid, oid, bvid, owner_mid, status, created_at, updated_at)
        VALUES (777001, 100, 'BV1Legacy001', '888', 'pending', 1000.0, 1000.0)
        """
    )
    raw_conn.commit()
    raw_conn.close()

    store = WatchStore(db_file)
    await store.initialize()
    try:
        rows = await store.list_comment_verifications(limit=10)
        assert len(rows) == 1
        assert rows[0]["rpid"] == 777001
        assert rows[0]["media_key"] == ""
        assert rows[0]["sole_share"] is False
        assert rows[0]["rolled_back"] is False

        # Upsert preserves existing media_key/sole_share/share_date/rolled_back on later status updates
        await store.upsert_comment_verification(
            {
                "rpid": 777001,
                "oid": 100,
                "bvid": "BV1Legacy001",
                "owner_mid": "888",
                "status": "under_review",
                "media_key": "bilibili:BV1Legacy001",
                "sole_share": True,
                "share_date": "2026-12-24",
            }
        )
        assert await store.mark_comment_verification_rolled_back(777001) is True
        assert await store.mark_comment_verification_rolled_back(777001) is False

        # Subsequent upsert without rollback flags MUST keep rolled_back=True & metadata intact
        await store.upsert_comment_verification(
            {
                "rpid": 777001,
                "oid": 100,
                "bvid": "BV1Legacy001",
                "owner_mid": "888",
                "status": "shadow_hidden",
            }
        )
        rows2 = await store.list_comment_verifications(limit=10)
        assert rows2[0]["media_key"] == "bilibili:BV1Legacy001"
        assert rows2[0]["sole_share"] is True
        assert rows2[0]["share_date"] == "2026-12-24"
        assert rows2[0]["rolled_back"] is True
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_store_list_history_batched_comment_verification_lookup_zero_n_plus_1(
    tmp_path: Path,
) -> None:
    store = WatchStore(tmp_path / "hist_batch.db")
    await store.initialize()
    try:
        # Insert 8 Bilibili videos + 1 Douyin video
        for i in range(1, 9):
            bvid = f"BV1Batch0000{i}"
            mkey = f"bilibili:{bvid}:p1" if i == 2 else f"bilibili:{bvid}"
            d = _sample_bili_digest(bvid, media_key=mkey)
            await store.mark_watched(mkey, d, platform="bilibili")
        dy_digest = VideoDigest(
            platform="douyin",
            media_id="7400000000000000001",
            media_key="douyin:7400000000000000001",
            title_or_desc="抖音测试",
            author_name="抖音作者",
            summary="摘要",
            self_score=8.0,
            cacheable=True,
        )
        await store.mark_watched(dy_digest.media_key, dy_digest, platform="douyin")

        # Older + newer verification rows for BV1Batch00001 (latest by created_at must win!)
        await store.upsert_comment_verification(
            {
                "rpid": 1001,
                "oid": 1,
                "bvid": "BV1Batch00001",
                "owner_mid": "42",
                "status": "pending",
                "created_at": 1000.0,
                "updated_at": 1000.0,
            }
        )
        await store.upsert_comment_verification(
            {
                "rpid": 1002,
                "oid": 1,
                "bvid": "BV1Batch00001",
                "owner_mid": "42",
                "status": "shadow_hidden",
                "created_at": 2000.0,
                "updated_at": 2000.0,
            }
        )
        # :p1 video matches base bvid in comment_verifications
        await store.upsert_comment_verification(
            {
                "rpid": 2001,
                "oid": 2,
                "bvid": "BV1Batch00002",
                "owner_mid": "42",
                "status": "under_review",
                "created_at": 1500.0,
                "updated_at": 1500.0,
            }
        )

        # Count SQL queries hitting `comment_verifications` during list_history()
        cv_query_count = 0
        orig_execute = store._conn.execute  # type: ignore[union-attr]

        def _counting_execute(sql: str, *args: Any, **kwargs: Any) -> Any:
            nonlocal cv_query_count
            if "comment_verifications" in sql:
                cv_query_count += 1
            return orig_execute(sql, *args, **kwargs)

        store._conn.execute = _counting_execute  # type: ignore[union-attr,method-assign]
        items = await store.list_history(limit=20)
        assert cv_query_count == 1  # Strictly 1 batched O(1) query for all 8 Bilibili items!

        by_key = {it["media_key"]: it for it in items}
        assert by_key["bilibili:BV1Batch00001"]["comment_verification_status"] == "shadow_hidden"
        assert by_key["bilibili:BV1Batch00001"]["comment_verification_rpid"] == 1002
        assert by_key["bilibili:BV1Batch00002:p1"]["comment_verification_status"] == "under_review"
        assert by_key["bilibili:BV1Batch00002:p1"]["comment_verification_rpid"] == 2001
        assert by_key["bilibili:BV1Batch00003"]["comment_verification_status"] == ""
        assert by_key["bilibili:BV1Batch00003"]["comment_verification_rpid"] == 0
        assert by_key["douyin:7400000000000000001"]["comment_verification_status"] == ""
    finally:
        await store.close()


# ---------------------------------------------------------------------------
# 2. CommentVisibilityVerifier: Sole-channel rollback, quota refund & guards
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_verifier_cp2_shadow_hidden_rolls_back_sole_channel_and_refunds_share_date(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cap = _CaptureLogger()
    monkeypatch.setattr(verify_mod, "logger", cap)

    # Simulate posting on 2026-12-24 and CP2 running after midnight on 2026-12-25!
    current_day = ["2026-12-24"]
    store = WatchStore(tmp_path / "ver_cp2.db", date_fn=lambda: current_day[0])
    await store.initialize()
    try:
        digest = _sample_bili_digest("BV1Swallow01")
        await store.mark_watched(digest.media_key, digest, platform="bilibili")
        await store.mark_shared(digest.media_key, platform="bilibili", digest=digest)
        await store.increment_usage(shares=1, date_str="2026-12-24")

        # Advance clock past midnight before CP2 resolves
        current_day[0] = "2026-12-25"
        await store.increment_usage(shares=2, date_str="2026-12-25")

        class _ShadowAtCp2Client:
            async def check_comment_visibility(
                self, *, oid: int, rpid: int, reply_type: int = 1, authenticated: bool = False
            ) -> dict[str, Any]:
                # Non-state-17 dual-view shadowban -> waits for CP2
                return {"checked": True, "found": bool(authenticated), "folded": False, "invisible": False, "code": 0}

        sleeps: list[float] = []

        async def _fake_sleep(sec: float) -> None:
            sleeps.append(sec)

        verifier = CommentVisibilityVerifier(
            _ShadowAtCp2Client(),
            store=store,
            checkpoint1_delay_s=35.0,
            checkpoint2_delay_s=600.0,
            sleep_fn=_fake_sleep,
        )
        rec = await verifier.run_two_checkpoint_verification(
            oid=59010,
            rpid=880010,
            bvid="BV1Swallow01",
            owner_mid="10086",
            at_verified=True,
            media_key=digest.media_key,
            sole_comment_at_share=True,
            share_date="2026-12-24",
        )
        assert rec.status == "shadow_hidden"
        assert rec.rolled_back is True
        assert sleeps == [35.0, 565.0]

        # Video rolled back to 'watched'
        row = await store.get_video(digest.media_key)
        assert row is not None
        assert row["state"] == "watched"
        assert int(row["share_count"]) == 0
        assert row["shared_at"] is None

        # Original share_date refunded (1 -> 0); next day's quota untouched (2)!
        assert (await store.get_daily_usage("2026-12-24"))["shares"] == 0
        assert (await store.get_daily_usage("2026-12-25"))["shares"] == 2

        # History exposes watched + shadow_hidden for danger pill
        hist = await store.list_history(limit=10)
        assert hist[0]["state"] == "watched"
        assert hist[0]["comment_verification_status"] == "shadow_hidden"

        # Clear WARNING logged
        assert any(
            lvl == "WARNING" and "Rolled back sole bili_comment_at share" in msg
            for lvl, msg in cap.records
        )

        # Idempotency: re-running same rpid MUST NOT double-rollback or double-refund
        await store.mark_shared(digest.media_key, platform="bilibili", digest=digest)
        await store.increment_usage(shares=1, date_str="2026-12-24")
        await verifier.run_two_checkpoint_verification(
            oid=59010,
            rpid=880010,
            bvid="BV1Swallow01",
            owner_mid="10086",
            at_verified=True,
            media_key=digest.media_key,
            sole_comment_at_share=True,
            share_date="2026-12-24",
        )
        row_after = await store.get_video(digest.media_key)
        assert row_after is not None and row_after["state"] == "shared"
        assert (await store.get_daily_usage("2026-12-24"))["shares"] == 1
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_verifier_cp1_authoritative_state17_early_exits_and_rolls_back(
    tmp_path: Path,
) -> None:
    store = WatchStore(tmp_path / "ver_cp1.db", date_fn=lambda: "2026-12-24")
    await store.initialize()
    try:
        digest = _sample_bili_digest("BV1State1701")
        await store.mark_watched(digest.media_key, digest, platform="bilibili")
        await store.mark_shared(digest.media_key, platform="bilibili", digest=digest)
        await store.increment_usage(shares=1, date_str="2026-12-24")

        risk_events: list[tuple[str, dict[str, Any]]] = []

        class _FakeRiskHub:
            async def record_visibility_outcome(self, status: str, **kwargs: Any) -> None:
                risk_events.append((status, kwargs))

        class _State17AtCp1Client:
            async def check_comment_visibility(
                self, *, oid: int, rpid: int, reply_type: int = 1, authenticated: bool = False
            ) -> dict[str, Any]:
                if not authenticated:
                    return {"checked": True, "found": False, "code": 0}
                return {"checked": True, "found": True, "remote_state": 17, "code": 0}

        sleeps: list[float] = []

        async def _fake_sleep(sec: float) -> None:
            sleeps.append(sec)

        verifier = CommentVisibilityVerifier(
            _State17AtCp1Client(),
            store=store,
            risk_hub=_FakeRiskHub(),
            checkpoint1_delay_s=35.0,
            checkpoint2_delay_s=600.0,
            sleep_fn=_fake_sleep,
        )
        rec = await verifier.run_two_checkpoint_verification(
            oid=59017,
            rpid=880017,
            bvid="BV1State1701",
            owner_mid="10086",
            media_key=digest.media_key,
            sole_comment_at_share=True,
            share_date="2026-12-24",
        )
        assert rec.status == "shadow_hidden"
        assert rec.rolled_back is True
        assert sleeps == [35.0]  # Authoritative state=17 exited at CP1 without waiting for CP2!
        assert len(risk_events) == 1
        assert risk_events[0][0] == "shadow_hidden"
        assert risk_events[0][1]["remote_state"] == 17

        row = await store.get_video(digest.media_key)
        assert row is not None and row["state"] == "watched"
        assert (await store.get_daily_usage("2026-12-24"))["shares"] == 0
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_verifier_sole_channel_guard_never_rolls_back_when_qq_or_dm_succeeded(
    tmp_path: Path,
) -> None:
    store = WatchStore(tmp_path / "ver_guard.db", date_fn=lambda: "2026-12-24")
    await store.initialize()
    try:
        digest = _sample_bili_digest("BV1GuardQQ01")
        await store.mark_watched(digest.media_key, digest, platform="bilibili")
        await store.mark_shared(digest.media_key, platform="bilibili", digest=digest)
        await store.increment_usage(shares=1, date_str="2026-12-24")

        class _DeletedClient:
            async def check_comment_visibility(
                self, *, oid: int, rpid: int, reply_type: int = 1, authenticated: bool = False
            ) -> dict[str, Any]:
                return {"checked": True, "found": False, "code": 12006 if authenticated else 0}

        verifier = CommentVisibilityVerifier(
            _DeletedClient(),
            store=store,
            checkpoint1_delay_s=0.0,
            checkpoint2_delay_s=0.0,
        )
        rec = await verifier.run_two_checkpoint_verification(
            oid=59020,
            rpid=880020,
            bvid="BV1GuardQQ01",
            owner_mid="10086",
            media_key=digest.media_key,
            sole_comment_at_share=False,  # QQ already delivered!
            share_date="2026-12-24",
        )
        assert rec.status == "deleted_or_filtered"
        assert rec.rolled_back is False

        # MUST NOT roll back videos.state or refund daily_usage.shares!
        row = await store.get_video(digest.media_key)
        assert row is not None
        assert row["state"] == "shared"
        assert int(row["share_count"]) == 1
        assert (await store.get_daily_usage("2026-12-24"))["shares"] == 1
    finally:
        await store.close()


# ---------------------------------------------------------------------------
# 3. Orchestrator: Lazy `risk_hub` injection + partial-success QQ logging + E2E rollback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_proactive_lazy_comment_verifier_injects_risk_hub_and_reports_visibility(
    tmp_path: Path,
) -> None:
    store = WatchStore(tmp_path / "lazy_rh.db")
    await store.initialize()
    try:
        risk_events: list[tuple[str, dict[str, Any]]] = []

        class _FakeRiskHub:
            async def record_visibility_outcome(self, status: str, **kwargs: Any) -> None:
                risk_events.append((status, kwargs))

            def check_comment_at_guard(self, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
                return {"allowed": True}

            def is_emergency_read_only(self) -> bool:
                return False

            def is_account_cooling_down(self) -> bool:
                return False

        class _FakeCommentClient:
            auth = SimpleNamespace(is_logged_in=lambda: True)

            async def post_video_comment(self, **_kwargs: Any) -> dict[str, Any]:
                return {
                    "ok": True,
                    "rpid": 9905901,
                    "at_verified_in_response": True,
                    "reply_state": 0,
                    "reply_invisible": False,
                }

            async def check_comment_visibility(
                self, *, oid: int, rpid: int, reply_type: int = 1, authenticated: bool = False
            ) -> dict[str, Any]:
                if not authenticated:
                    return {"checked": True, "found": False, "code": 0}
                return {"checked": True, "found": True, "remote_state": 17, "code": 0}

        fake_hub = _FakeRiskHub()
        pcfg = ProactiveConfig(
            enable_bili_comment_at_share=True,
            bili_comment_at_owner_mid="123456",
            bili_comment_at_owner_name="测试主人",
            bili_comment_at_min_score=7.0,
            bili_comment_verify_enabled=True,
        )
        orch = ProactiveBrowseOrchestrator(
            http_transport=None,  # type: ignore[arg-type]
            browser_transport=None,  # type: ignore[arg-type]
            watch_service=SimpleNamespace(),  # type: ignore[arg-type]
            bridge=SimpleNamespace(),  # type: ignore[arg-type]
            store=store,
            watch_config=WatchConfig(),
            proactive_config=pcfg,
            bili_comment_client=_FakeCommentClient(),
            comment_verifier=None,  # Lazy fallback path!
            risk_hub=fake_hub,
        )
        digest = _sample_bili_digest("BV1LazyHub01")
        media = _sample_bili_media("BV1LazyHub01", aid=59100)
        out = await orch.share_via_bili_comment_at(
            digest, media=media, comment_text="快看这条超可爱的视频"
        )
        assert out.accepted is True
        assert orch.comment_verifier is not None
        # Sibling bug fix: lazy fallback MUST wire risk_hub=self.risk_hub!
        assert orch.comment_verifier.risk_hub is fake_hub
        await orch.comment_verifier.close()
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_proactive_partial_success_qq_skipped_bili_comment_at_sole_rollback_and_logging(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cap = _CaptureLogger()
    monkeypatch.setattr(proactive_mod, "logger", cap)
    monkeypatch.setattr(verify_mod, "logger", cap)

    store = WatchStore(tmp_path / "e2e_partial.db", date_fn=lambda: "2026-12-24")
    await store.initialize()
    try:
        digest = _sample_bili_digest("BV1PartSuc01", self_score=9.1)
        media = _sample_bili_media("BV1PartSuc01", aid=59200)

        class _FakeCommentClient:
            auth = SimpleNamespace(is_logged_in=lambda: True)

            async def post_video_comment(self, **_kwargs: Any) -> dict[str, Any]:
                return {
                    "ok": True,
                    "rpid": 9905902,
                    "at_verified_in_response": True,
                    "reply_state": 0,
                    "reply_invisible": False,
                }

            async def check_comment_visibility(
                self, *, oid: int, rpid: int, reply_type: int = 1, authenticated: bool = False
            ) -> dict[str, Any]:
                return {
                    "checked": True,
                    "found": bool(authenticated),
                    "folded": False,
                    "invisible": False,
                    "code": 0,
                }

        verifier = CommentVisibilityVerifier(
            _FakeCommentClient(),
            store=store,
            checkpoint1_delay_s=0.0,
            checkpoint2_delay_s=0.0,
        )

        class _FakeBridge:
            async def submit_proactive_share(self, *_args: Any, **_kwargs: Any) -> ShareOutcome:
                return ShareOutcome(
                    accepted=False,
                    channel="private_companion",
                    reason="task_lane_full",
                    delivered_count=0,
                    skipped_count=1,
                    failed_count=0,
                    outcomes=[
                        ShareTargetOutcome(
                            target_redacted="ai***88",
                            channel="private_companion",
                            accepted=False,
                            skipped=True,
                            reason="task_lane_full",
                        )
                    ],
                )

            async def record_watch_to_companion(self, *_args: Any, **_kwargs: Any) -> None:
                return None

        class _FakeWatchService:
            async def watch_ref(self, *_args: Any, **_kwargs: Any) -> Any:
                await store.mark_watched(digest.media_key, digest, platform="bilibili")
                return SimpleNamespace(digest=digest, media=media)

        pcfg = ProactiveConfig(
            qq_share_mode="message_only",
            bilibili_qq_share_mode="link_only",
            bilibili_share_mode="off",
            douyin_share_mode="off",
            enable_bili_comment_at_share=True,
            bili_comment_at_owner_mid="123456",
            bili_comment_at_owner_name="主人",
            bili_comment_at_min_score=7.0,
            bili_comment_verify_enabled=True,
        )
        orch = ProactiveBrowseOrchestrator(
            http_transport=None,  # type: ignore[arg-type]
            browser_transport=None,  # type: ignore[arg-type]
            watch_service=_FakeWatchService(),  # type: ignore[arg-type]
            bridge=_FakeBridge(),  # type: ignore[arg-type]
            store=store,
            watch_config=WatchConfig(),
            proactive_config=pcfg,
            bili_comment_client=_FakeCommentClient(),
            comment_verifier=verifier,
        )

        run_res = await orch.share_url_or_keyword("BV1PartSuc01")
        assert run_res.status == "shared"
        assert run_res.shared_count == 1
        # Wait for scheduled verifier task to finish CP1 + CP2
        if verifier._tasks:
            await asyncio.gather(*list(verifier._tasks))

        # 1. Partial-success QQ skip reason MUST be logged & surfaced in notes + session_items!
        assert any(
            lvl == "INFO" and "channels=" in msg and "task_lane_full" in msg
            for lvl, msg in cap.records
        )
        assert any("task_lane_full" in n for n in run_res.notes)
        assert run_res.session_items[0]["shared_channels"] == ["bili_comment_at"]
        assert run_res.session_items[0]["channel_failures"] == [
            {
                "channel": "qq:private_companion",
                "status": "skipped",
                "reason": "task_lane_full",
            }
        ]
        # `_summarize_run_result_channels` surfaces QQ skip on `_background_loop` INFO line
        bg_channels = orch._summarize_run_result_channels(run_res)
        assert "qq:private_companion=skipped(task_lane_full)" in bg_channels
        assert "bili_comment_at=ok(" in bg_channels

        # 2. Because QQ skipped, bili_comment_at was the SOLE channel -> CP2 shadow_hidden rolled it back!
        row = await store.get_video(digest.media_key)
        assert row is not None
        assert row["state"] == "watched"
        assert int(row["share_count"]) == 0
        assert (await store.get_daily_usage("2026-12-24"))["shares"] == 0
        await verifier.close()
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_proactive_qq_succeeded_plus_bili_comment_at_swallowed_does_not_rollback(
    tmp_path: Path,
) -> None:
    store = WatchStore(tmp_path / "e2e_qq_ok.db", date_fn=lambda: "2026-12-24")
    await store.initialize()
    try:
        digest = _sample_bili_digest("BV1BothCh001", self_score=9.2)
        media = _sample_bili_media("BV1BothCh001", aid=59201)

        class _FakeCommentClient:
            auth = SimpleNamespace(is_logged_in=lambda: True)

            async def post_video_comment(self, **_kwargs: Any) -> dict[str, Any]:
                return {
                    "ok": True,
                    "rpid": 9905903,
                    "at_verified_in_response": True,
                    "reply_state": 0,
                    "reply_invisible": False,
                }

            async def check_comment_visibility(
                self, *, oid: int, rpid: int, reply_type: int = 1, authenticated: bool = False
            ) -> dict[str, Any]:
                return {"checked": True, "found": bool(authenticated), "remote_state": 17 if authenticated else 0, "code": 0}

        verifier = CommentVisibilityVerifier(
            _FakeCommentClient(),
            store=store,
            checkpoint1_delay_s=0.0,
            checkpoint2_delay_s=0.0,
        )

        class _SuccessBridge:
            async def submit_proactive_share(self, *_args: Any, **_kwargs: Any) -> ShareOutcome:
                return ShareOutcome(
                    accepted=True,
                    channel="private_companion",
                    reason="ok",
                    delivered_count=1,
                    skipped_count=0,
                    failed_count=0,
                    outcomes=[
                        ShareTargetOutcome(
                            target_redacted="ai***88",
                            channel="private_companion",
                            accepted=True,
                            reason="ok",
                        )
                    ],
                )

            async def record_watch_to_companion(self, *_args: Any, **_kwargs: Any) -> None:
                return None

        class _FakeWatchService:
            async def watch_ref(self, *_args: Any, **_kwargs: Any) -> Any:
                await store.mark_watched(digest.media_key, digest, platform="bilibili")
                return SimpleNamespace(digest=digest, media=media)

        pcfg = ProactiveConfig(
            qq_share_mode="message_only",
            bilibili_qq_share_mode="link_only",
            bilibili_share_mode="off",
            douyin_share_mode="off",
            enable_bili_comment_at_share=True,
            bili_comment_at_owner_mid="123456",
            bili_comment_at_owner_name="主人",
            bili_comment_at_min_score=7.0,
            bili_comment_verify_enabled=True,
        )
        orch = ProactiveBrowseOrchestrator(
            http_transport=None,  # type: ignore[arg-type]
            browser_transport=None,  # type: ignore[arg-type]
            watch_service=_FakeWatchService(),  # type: ignore[arg-type]
            bridge=_SuccessBridge(),  # type: ignore[arg-type]
            store=store,
            watch_config=WatchConfig(),
            proactive_config=pcfg,
            bili_comment_client=_FakeCommentClient(),
            comment_verifier=verifier,
        )

        run_res = await orch.share_url_or_keyword("BV1BothCh001")
        assert run_res.status == "shared"
        if verifier._tasks:
            await asyncio.gather(*list(verifier._tasks))

        # QQ succeeded -> MUST NOT roll back `videos.state` or refund `daily_usage.shares`!
        row = await store.get_video(digest.media_key)
        assert row is not None
        assert row["state"] == "shared"
        assert int(row["share_count"]) == 1
        assert (await store.get_daily_usage("2026-12-24"))["shares"] == 1
        await verifier.close()
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_proactive_comment_at_owner_from_chat_swallowed_cp1_rolls_back_and_refunds(
    tmp_path: Path,
) -> None:
    store = WatchStore(tmp_path / "e2e_chat_at.db", date_fn=lambda: "2026-12-24")
    await store.initialize()
    try:
        digest = _sample_bili_digest("BV1ChatAt001", self_score=9.0)
        await store.mark_watched(digest.media_key, digest, platform="bilibili")

        class _FakeBiliHttp:
            async def fetch_media(self, ref: Any, **_kwargs: Any) -> VideoMedia:
                return _sample_bili_media("BV1ChatAt001", aid=59301)

        class _FakeCommentClient:
            auth = SimpleNamespace(is_logged_in=lambda: True)

            async def post_video_comment(self, **_kwargs: Any) -> dict[str, Any]:
                return {
                    "ok": True,
                    "rpid": 9905904,
                    "at_verified_in_response": True,
                    "reply_state": 0,
                    "reply_invisible": False,
                }

            async def check_comment_visibility(
                self, *, oid: int, rpid: int, reply_type: int = 1, authenticated: bool = False
            ) -> dict[str, Any]:
                if not authenticated:
                    return {"checked": True, "found": False, "code": 0}
                return {"checked": True, "found": True, "remote_state": 17, "code": 0}

        verifier = CommentVisibilityVerifier(
            _FakeCommentClient(),
            store=store,
            checkpoint1_delay_s=0.0,
            checkpoint2_delay_s=0.0,
        )
        pcfg = ProactiveConfig(
            enable_bili_comment_at_share=True,
            bili_comment_at_owner_mid="123456",
            bili_comment_at_owner_name="主人",
            bili_comment_at_min_score=7.0,
            bili_comment_verify_enabled=True,
        )
        orch = ProactiveBrowseOrchestrator(
            http_transport=None,  # type: ignore[arg-type]
            browser_transport=None,  # type: ignore[arg-type]
            watch_service=SimpleNamespace(),  # type: ignore[arg-type]
            bridge=SimpleNamespace(),  # type: ignore[arg-type]
            store=store,
            watch_config=WatchConfig(),
            proactive_config=pcfg,
            bili_http_client=_FakeBiliHttp(),  # type: ignore[arg-type]
            bili_comment_client=_FakeCommentClient(),
            comment_verifier=verifier,
        )
        res = await orch.comment_at_owner_from_chat(
            video="BV1ChatAt001", comment="这条机械键盘猫猫太可爱啦"
        )
        assert res["ok"] is True
        assert res["status"] == "sent"
        if verifier._tasks:
            await asyncio.gather(*list(verifier._tasks))

        # Chat tool is sole bili_comment_at channel -> CP1 state=17 rolls back state & refunds quota!
        row = await store.get_video(digest.media_key)
        assert row is not None
        assert row["state"] == "watched"
        assert int(row["share_count"]) == 0
        assert (await store.get_daily_usage("2026-12-24"))["shares"] == 0
        await verifier.close()
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_background_loop_logs_channels_summary_on_partial_success(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cap = _CaptureLogger()
    monkeypatch.setattr(proactive_mod, "logger", cap)
    store = WatchStore(tmp_path / "bg_log.db")
    await store.initialize()
    try:
        orch = ProactiveBrowseOrchestrator(
            http_transport=None,  # type: ignore[arg-type]
            browser_transport=None,  # type: ignore[arg-type]
            watch_service=SimpleNamespace(),  # type: ignore[arg-type]
            bridge=SimpleNamespace(),  # type: ignore[arg-type]
            store=store,
            watch_config=WatchConfig(),
            proactive_config=ProactiveConfig(interval_minutes=30),
        )

        async def _zero_delay() -> float:
            return 0.0

        async def _fake_run_once(**_kwargs: Any) -> BrowseRunResult:
            orch._stop_event.set()
            return BrowseRunResult(
                status="shared",
                candidates_discovered=3,
                candidates_after_triage=1,
                watched_count=1,
                shared_count=1,
                share_outcome=ShareOutcome(
                    accepted=True,
                    channel="qq+bili_comment_at",
                    reason="ok",
                    delivered_count=1,
                    skipped_count=1,
                    failed_count=0,
                    outcomes=[
                        ShareTargetOutcome(
                            target_redacted="ai***99",
                            channel="qq:private_companion",
                            accepted=False,
                            skipped=True,
                            reason="proactive_lane_busy",
                        ),
                        ShareTargetOutcome(
                            target_redacted="12***56",
                            channel="bili_comment_at",
                            accepted=True,
                            reason="posted_rpid=42:at_verified=True",
                        ),
                    ],
                ),
            )

        orch._compute_initial_browse_delay = _zero_delay  # type: ignore[method-assign]
        orch.run_once = _fake_run_once  # type: ignore[method-assign]
        await orch._background_loop()

        assert any(
            lvl == "INFO"
            and "Scheduled video browse finished:" in msg
            and "status=shared" in msg
            and "channels=qq:private_companion=skipped(proactive_lane_busy), bili_comment_at=ok(" in msg
            for lvl, msg in cap.records
        )
    finally:
        await store.close()


# ---------------------------------------------------------------------------
# 4. Bridge: Unified `_PROACTIVE_POLICY_SKIP_TOKENS` & redacted rejection logs
# ---------------------------------------------------------------------------


def test_bridge_unified_policy_skip_tokens_cover_lane_busy_full_concurrency_and_skipped() -> None:
    for required in ("lane_busy", "lane_full", "concurrency", "skipped"):
        assert required in _PROACTIVE_POLICY_SKIP_TOKENS
    for skip_code in (
        "proactive_lane_busy",
        "task_lane_full",
        "contact_recent_cooldown",
        "proactive_disabled",
        "concurrency_limit_reached",
        "task_skipped",
        "no_feasible_intent",
    ):
        assert _is_proactive_policy_skip(skip_code) is True
    for hard_err in ("internal_server_error", "upstream_timeout", "network_reset"):
        assert _is_proactive_policy_skip(hard_err) is False


@pytest.mark.asyncio
async def test_bridge_path_1a_classifies_lane_busy_consistently_and_logs_redacted_rejections(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cap = _CaptureLogger()
    monkeypatch.setattr(bridge_mod, "logger", cap)

    class _FakeGovernanceState:
        ACTIVE = "active"

    class _FakeThoughtKind:
        CONVERSATION = "conversation"

    def _make_obj(*args: Any, **kwargs: Any) -> Any:
        obj = SimpleNamespace(**kwargs)
        obj._args = args
        if args and "opportunity_id" not in kwargs:
            obj.opportunity_id = args[0]
        return obj

    fake_v2_types = _CompanionV2Types(
        SourceRef=_make_obj,
        VersionRef=_make_obj,
        SourceRecord=_make_obj,
        GovernanceState=_FakeGovernanceState,
        Opportunity=_make_obj,
        EvidenceSnapshot=_make_obj,
        Thought=_make_obj,
        ThoughtKind=_FakeThoughtKind,
        ContactIntent=_make_obj,
    )

    class _FakeOutcome:
        def __init__(
            self,
            *,
            is_success: bool,
            stop_code: str | None = None,
            failure_code: str | None = None,
            failure_reason: str | None = None,
            result_ref: str = "",
        ) -> None:
            self.is_success = is_success
            self.value = SimpleNamespace(
                stop_code=stop_code,
                failure_code=None,
                refused=None,
                task=SimpleNamespace(task_id="t-59", state="succeeded", reason="", result_ref=result_ref),
            )
            self.failure = (
                SimpleNamespace(code=failure_code, reason=failure_reason)
                if (failure_code or failure_reason)
                else None
            )

    raw_user_secret = "987654321098"
    cases: list[tuple[str, _FakeOutcome, bool, str]] = [
        # (label, contact outcome, expected_skipped, expected_log_level)
        ("err_lane_busy", _FakeOutcome(is_success=False, failure_code="proactive_lane_busy"), True, "INFO"),
        ("err_lane_full", _FakeOutcome(is_success=False, failure_code="task_lane_full"), True, "INFO"),
        ("err_concurrency", _FakeOutcome(is_success=False, failure_code="concurrency_limit"), True, "INFO"),
        ("err_skipped", _FakeOutcome(is_success=False, failure_code="proactive_skipped"), True, "INFO"),
        ("err_hard_fail", _FakeOutcome(is_success=False, failure_code="upstream_502"), False, "WARNING"),
        ("stop_lane_busy", _FakeOutcome(is_success=True, stop_code="proactive_lane_busy"), True, "INFO"),
        ("stop_hard_fail", _FakeOutcome(is_success=True, stop_code="compose_crashed"), False, "WARNING"),
        ("pre_compose_skip", _FakeOutcome(is_success=True, result_ref="pre-compose-skip:busy"), True, "INFO"),
        ("contact_skipped", _FakeOutcome(is_success=True, result_ref="contact-skipped:cid-1"), True, "INFO"),
    ]

    for label, fake_res, exp_skipped, exp_lvl in cases:
        cap.records.clear()

        async def _fake_contact(*_args: Any, **_kwargs: Any) -> Any:
            return fake_res

        async def _fake_publish_source(*_args: Any, **_kwargs: Any) -> Any:
            return SimpleNamespace(is_success=True)

        fake_app = SimpleNamespace(
            proactive=SimpleNamespace(
                sources=SimpleNamespace(publish=_fake_publish_source),
                contact=_fake_contact,
            ),
        )
        fake_ctx = SimpleNamespace(
            scope=SimpleNamespace(platform="aiocqhttp"),
            audience=SimpleNamespace(recipients=(raw_user_secret,)),
        )
        fake_api = SimpleNamespace(
            mobile_target_context=lambda _uid: (None, fake_app, fake_ctx),
        )

        bridge = CompanionBridge(context=SimpleNamespace(), config=CompanionBridgeConfig())
        bridge._has_proactive_contract = lambda _app: True  # type: ignore[method-assign]
        bridge._is_target_proactive_authorized = lambda *_a, **_kw: True  # type: ignore[method-assign]

        async def _fake_role_instr(**_kw: Any) -> str:
            return "模拟角色指令"

        bridge._resolve_role_instruction = _fake_role_instr  # type: ignore[method-assign]

        out = await bridge._submit_via_path_1a(
            api=fake_api,
            v2_types=fake_v2_types,
            digest=_sample_bili_digest("BV1Bridge001"),
            target_ids=[raw_user_secret],
            purpose="chat",
            reason="测试",
            now=datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc),
            administrator_test=False,
            platform_filter="aiocqhttp",
        )
        assert out.accepted is False, label
        assert len(out.outcomes) == 1, label
        assert out.outcomes[0].skipped is exp_skipped, label
        assert (out.skipped_count == 1 and out.failed_count == 0) if exp_skipped else (
            out.failed_count == 1 and out.skipped_count == 0
        ), label

        # Emits expected INFO vs WARNING log with redacted target (NEVER leaks raw user ID!)
        matching_logs = [
            msg for lvl, msg in cap.records if lvl == exp_lvl and "Path 1A proactive share" in msg
        ]
        assert matching_logs, f"Missing {exp_lvl} log for {label}; got {cap.records}"
        for _lvl, msg in cap.records:
            assert raw_user_secret not in msg, f"Unredacted target leaked in log for {label}: {msg}"


# ---------------------------------------------------------------------------
# 5. WebUI: `labelHistoryState` pills & 6-theme WCAG AA contrast (`>= 4.5:1`)
# ---------------------------------------------------------------------------


def _relative_luminance(hex_color: str) -> float:
    h = hex_color.lstrip("#")
    rgb = [int(h[i : i + 2], 16) / 255.0 for i in (0, 2, 4)]
    lin = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in rgb]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def _contrast_ratio(fg_hex: str, bg_hex: str) -> float:
    l1 = _relative_luminance(fg_hex)
    l2 = _relative_luminance(bg_hex)
    return (max(l1, l2) + 0.05) / (min(l1, l2) + 0.05)


def test_webui_label_history_state_pills_and_six_theme_wcag_aa_contrast() -> None:
    js = (DASHBOARD_DIR / "app.js").read_text(encoding="utf-8")
    css = (DASHBOARD_DIR / "styles.css").read_text(encoding="utf-8")

    # 1. All 3 history rendering sites pass item.comment_verification_status & sole_share
    assert (
        js.count(
            "labelHistoryState(item.state, item.comment_verification_status, item.comment_verification_sole_share)"
        )
        == 3
    )
    assert "评论核验中" in js
    assert "评论被吞 · 未送达" in js

    # 2. Execute exact labelHistoryState function via Node when available
    node_bin = shutil.which("node")
    if node_bin:
        m = re.search(
            r"function labelHistoryState\([\s\S]*?\n  \}",
            js,
        )
        assert m is not None, "Could not locate labelHistoryState in app.js"
        script = (
            m.group(0)
            + "\nconst cases = ["
            + "['shared','pending'],['shared','under_review'],"
            + "['watched','shadow_hidden'],['watched','deleted_or_filtered'],"
            + "['shared','visible'],['shared','shadow_hidden'],['watched','']];"
            + "console.log(JSON.stringify(cases.map(([s,v]) => labelHistoryState(s, v))));"
        )
        proc = subprocess.run(
            [node_bin, "-e", script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )
        results = json.loads(proc.stdout)
        assert results[0] == {"text": "评论核验中", "cls": "pill-info"}
        assert results[1] == {"text": "评论核验中", "cls": "pill-info"}
        assert results[2] == {"text": "评论被吞 · 未送达", "cls": "pill-danger"}
        assert results[3] == {"text": "评论被吞 · 未送达", "cls": "pill-danger"}
        assert results[4] == {"text": "已分享", "cls": "pill-success"}
        assert results[5] == {"text": "已分享", "cls": "pill-success"}
        assert results[6] == {"text": "已看懂", "cls": "pill-info"}

    # 3. Verify .pill-* borders, nowrap/no-shrink mobile protection, and WCAG AA >= 4.5:1 across all 6 themes
    assert ".pill-success { background: var(--ok-soft); color: var(--ok-ink); border: 1px solid var(--ok-border); }" in css
    assert ".pill-warning { background: var(--warn-soft); color: var(--warn-ink); border: 1px solid var(--warn-border); }" in css
    assert ".pill-danger { background: var(--danger-soft); color: var(--danger-ink); border: 1px solid var(--danger-border); }" in css
    assert ".pill-info { background: var(--info-soft); color: var(--info); border: 1px solid var(--info-border); }" in css

    pill_rule = re.search(r"\.status-pill\s*\{([^}]+)\}", css)
    assert pill_rule is not None
    assert "white-space: nowrap;" in pill_rule.group(1)
    assert "flex-shrink: 0;" in pill_rule.group(1)

    hist_top = re.search(r"\.history-item-top\s*\{([^}]+)\}", css)
    assert hist_top is not None
    assert "align-items: flex-start;" in hist_top.group(1)
    assert "flex-wrap: wrap;" in hist_top.group(1)
    assert re.search(r"\.history-item-top\s*>\s*div\s*\{[^}]*min-width:\s*0;[^}]*flex:\s*1 1 180px;", css)

    cover_top = re.search(r"\.cover-card-overlay-top\s*\{([^}]+)\}", css)
    assert cover_top is not None
    assert "align-items: flex-start;" in cover_top.group(1)
    assert "flex-wrap: wrap;" in cover_top.group(1)
    cover_left = re.search(r"\.cover-card-overlay-top-left\s*\{([^}]+)\}", css)
    assert cover_left is not None
    assert "min-width: 0;" in cover_left.group(1)
    assert "flex: 1 1 auto;" in cover_left.group(1)

    def _extract_block(selector_marker: str) -> dict[str, str]:
        idx = css.index(selector_marker)
        brace_open = css.index("{", idx)
        brace_close = css.index("}", brace_open)
        body = css[brace_open + 1 : brace_close]
        return dict(re.findall(r"(--[a-z0-9-]+):\s*(#[0-9a-fA-F]{6})\s*;", body))

    base_vars = _extract_block(':root[data-theme="courtyard"]')
    theme_markers = {
        "courtyard": ':root[data-theme="courtyard"]',
        "dawn": ':root[data-theme="dawn"]',
        "dusk": ':root[data-theme="dusk"]',
        "night": ':root[data-theme="night"]',
        "walnut": ':root[data-theme="walnut"]',
        "contrast": ':root[data-theme="contrast"]',
    }
    for theme_name, marker in theme_markers.items():
        merged = dict(base_vars)
        merged.update(_extract_block(marker))
        info_cr = _contrast_ratio(merged["--info"], merged["--info-soft"])
        danger_cr = _contrast_ratio(merged["--danger-ink"], merged["--danger-soft"])
        assert info_cr >= 4.5, f"{theme_name} .pill-info contrast {info_cr:.2f} < 4.5"
        assert danger_cr >= 4.5, f"{theme_name} .pill-danger contrast {danger_cr:.2f} < 4.5"
