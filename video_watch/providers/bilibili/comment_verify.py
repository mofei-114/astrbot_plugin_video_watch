"""Clean-room two-checkpoint dual-view Bilibili comment visibility verifier.

After posting a comment (for example, an `@` mention recommending a video to the owner),
Bilibili's moderation pipeline may silently hide a comment from guests while keeping it
visible to the author ("shadow_hidden" / self-only visibility) or drop it altogether.

This module schedules a bounded, cancellable two-checkpoint check:
- Checkpoint 1 (default ~35s): checks anonymous view first; exits early if already visible,
  otherwise records a logged-in check and awaits Checkpoint 2.
- Checkpoint 2 (default ~600s): runs both anonymous (no cookies) and authenticated `seek_rpid`
  checks and classifies the final status into:
    - `visible`: visible to anonymous guests and not folded
    - `folded`: visible to anonymous guests but folded
    - `shadow_hidden`: invisible to anonymous guests, visible only when logged in
    - `deleted_or_filtered`: absent from both anonymous and logged-in views
    - `inconclusive`: network/rate-limit prevented definitive classification

All background tasks are held in a strong-reference set and cancelled cleanly on `close()`.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
import time
from typing import Any, Literal

from astrbot.api import logger

VisibilityStatus = Literal[
    "pending",
    "visible",
    "folded",
    "shadow_hidden",
    "deleted_or_filtered",
    "inconclusive",
]


@dataclass(slots=True)
class CommentVerificationRecord:
    """Persisted audit state for a posted Bilibili comment's visibility checks."""

    rpid: int
    oid: int
    reply_type: int = 1
    bvid: str = ""
    owner_mid: str = ""
    at_verified: bool = False
    status: VisibilityStatus = "pending"
    checkpoint1_status: str = ""
    checkpoint2_status: str = ""
    anon_found: bool = False
    auth_found: bool = False
    note: str = ""
    created_at: float = 0.0
    updated_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def classify_dual_view_visibility(
    anon_check: Mapping[str, Any] | None,
    auth_check: Mapping[str, Any] | None,
) -> VisibilityStatus:
    """Classify comment visibility from anonymous and authenticated `seek_rpid` probes."""
    anon_ok = bool(isinstance(anon_check, Mapping) and anon_check.get("checked"))
    auth_ok = bool(isinstance(auth_check, Mapping) and auth_check.get("checked"))
    anon_found = bool(anon_ok and anon_check.get("found"))  # type: ignore[union-attr]
    anon_folded = bool(anon_ok and anon_check.get("folded"))  # type: ignore[union-attr]
    anon_invisible = bool(anon_ok and anon_check.get("invisible"))  # type: ignore[union-attr]
    auth_found = bool(auth_ok and auth_check.get("found"))  # type: ignore[union-attr]

    if anon_found:
        if anon_invisible:
            return "shadow_hidden"
        if anon_folded:
            return "folded"
        return "visible"

    if anon_ok and auth_ok:
        if auth_found:
            return "shadow_hidden"
        return "deleted_or_filtered"

    return "inconclusive"


class CommentVisibilityVerifier:
    """Bounded two-checkpoint background verifier with strong task lifecycle management."""

    def __init__(
        self,
        comment_client: Any,
        *,
        store: Any | None = None,
        checkpoint1_delay_s: float = 35.0,
        checkpoint2_delay_s: float = 600.0,
        max_inflight: int = 16,
        clock: Callable[[], float] | None = None,
        sleep_fn: Callable[[float], Any] | None = None,
    ) -> None:
        self.comment_client = comment_client
        self.store = store
        self.checkpoint1_delay_s = max(0.0, float(checkpoint1_delay_s))
        self.checkpoint2_delay_s = max(self.checkpoint1_delay_s, float(checkpoint2_delay_s))
        self.max_inflight = max(1, int(max_inflight))
        self._clock = clock or time.time
        self._sleep = sleep_fn or asyncio.sleep
        self._tasks: set[asyncio.Task[Any]] = set()
        self._records: dict[int, CommentVerificationRecord] = {}
        self._closed = False

    @property
    def inflight_count(self) -> int:
        return len(self._tasks)

    def get_recent_records(self, *, limit: int = 20) -> list[dict[str, Any]]:
        ordered = sorted(
            self._records.values(),
            key=lambda rec: rec.updated_at,
            reverse=True,
        )
        return [rec.to_dict() for rec in ordered[: max(1, int(limit))]]

    async def _persist_record(self, rec: CommentVerificationRecord) -> None:
        self._records[rec.rpid] = rec
        # Keep in-memory cache bounded
        if len(self._records) > 100:
            oldest_key = min(self._records, key=lambda k: self._records[k].updated_at)
            if oldest_key != rec.rpid:
                self._records.pop(oldest_key, None)

        if self.store is None:
            return
        upsert_fn = getattr(self.store, "upsert_comment_verification", None)
        if callable(upsert_fn):
            try:
                await upsert_fn(rec.to_dict())
            except Exception as exc:
                logger.debug("Persisting comment verification failed for rpid=%s: %s", rec.rpid, exc)

    async def verify_now(
        self,
        *,
        oid: int,
        rpid: int,
        reply_type: int = 1,
        bvid: str = "",
        owner_mid: str = "",
        at_verified: bool = False,
        early_exit_on_visible: bool = True,
    ) -> CommentVerificationRecord:
        """Run a single dual-view visibility probe immediately and return its classification."""
        now = self._clock()
        anon_res = await self.comment_client.check_comment_visibility(
            oid=oid,
            rpid=rpid,
            reply_type=reply_type,
            authenticated=False,
        )
        if (
            early_exit_on_visible
            and isinstance(anon_res, Mapping)
            and anon_res.get("checked")
            and anon_res.get("found")
            and not anon_res.get("folded")
            and not anon_res.get("invisible")
        ):
            rec = CommentVerificationRecord(
                rpid=int(rpid),
                oid=int(oid),
                reply_type=int(reply_type),
                bvid=str(bvid or ""),
                owner_mid=str(owner_mid or ""),
                at_verified=bool(at_verified),
                status="visible",
                checkpoint1_status="visible",
                anon_found=True,
                auth_found=True,
                note="anonymous_visible",
                created_at=now,
                updated_at=now,
            )
            await self._persist_record(rec)
            return rec

        auth_res = await self.comment_client.check_comment_visibility(
            oid=oid,
            rpid=rpid,
            reply_type=reply_type,
            authenticated=True,
        )
        status = classify_dual_view_visibility(anon_res, auth_res)
        note_bits: list[str] = []
        if isinstance(anon_res, Mapping) and anon_res.get("error"):
            note_bits.append(f"anon:{anon_res['error']}")
        if isinstance(auth_res, Mapping) and auth_res.get("error"):
            note_bits.append(f"auth:{auth_res['error']}")
        rec = CommentVerificationRecord(
            rpid=int(rpid),
            oid=int(oid),
            reply_type=int(reply_type),
            bvid=str(bvid or ""),
            owner_mid=str(owner_mid or ""),
            at_verified=bool(at_verified),
            status=status,
            checkpoint1_status=status,
            anon_found=bool(isinstance(anon_res, Mapping) and anon_res.get("found")),
            auth_found=bool(isinstance(auth_res, Mapping) and auth_res.get("found")),
            note="; ".join(note_bits)[:200],
            created_at=now,
            updated_at=now,
        )
        await self._persist_record(rec)
        return rec

    async def run_two_checkpoint_verification(
        self,
        *,
        oid: int,
        rpid: int,
        reply_type: int = 1,
        bvid: str = "",
        owner_mid: str = "",
        at_verified: bool = False,
        checkpoint1_delay_s: float | None = None,
        checkpoint2_delay_s: float | None = None,
    ) -> CommentVerificationRecord:
        """Execute Checkpoint 1 (short delay) and Checkpoint 2 (long delay) dual-view verification."""
        d1 = self.checkpoint1_delay_s if checkpoint1_delay_s is None else max(0.0, float(checkpoint1_delay_s))
        d2 = self.checkpoint2_delay_s if checkpoint2_delay_s is None else max(d1, float(checkpoint2_delay_s))
        created_at = self._clock()
        rec = CommentVerificationRecord(
            rpid=int(rpid),
            oid=int(oid),
            reply_type=int(reply_type),
            bvid=str(bvid or ""),
            owner_mid=str(owner_mid or ""),
            at_verified=bool(at_verified),
            status="pending",
            created_at=created_at,
            updated_at=created_at,
        )
        await self._persist_record(rec)

        if d1 > 0:
            await self._sleep(d1)

        # Checkpoint 1: guest probe first; skip auth probe + checkpoint 2 if cleanly visible
        cp1_anon = await self.comment_client.check_comment_visibility(
            oid=oid,
            rpid=rpid,
            reply_type=reply_type,
            authenticated=False,
        )
        if (
            isinstance(cp1_anon, Mapping)
            and cp1_anon.get("checked")
            and cp1_anon.get("found")
            and not cp1_anon.get("folded")
            and not cp1_anon.get("invisible")
        ):
            rec.status = "visible"
            rec.checkpoint1_status = "visible"
            rec.anon_found = True
            rec.auth_found = True
            rec.note = "cp1_anonymous_visible"
            rec.updated_at = self._clock()
            await self._persist_record(rec)
            return rec

        cp1_auth = await self.comment_client.check_comment_visibility(
            oid=oid,
            rpid=rpid,
            reply_type=reply_type,
            authenticated=True,
        )
        cp1_status = classify_dual_view_visibility(cp1_anon, cp1_auth)
        rec.checkpoint1_status = cp1_status
        rec.status = cp1_status
        rec.anon_found = bool(isinstance(cp1_anon, Mapping) and cp1_anon.get("found"))
        rec.auth_found = bool(isinstance(cp1_auth, Mapping) and cp1_auth.get("found"))
        rec.note = f"cp1:{cp1_status}; awaiting_cp2"
        rec.updated_at = self._clock()
        await self._persist_record(rec)

        remaining_d2 = max(0.0, d2 - d1)
        if remaining_d2 > 0:
            await self._sleep(remaining_d2)

        # Checkpoint 2: definitive dual-view check
        cp2_anon = await self.comment_client.check_comment_visibility(
            oid=oid,
            rpid=rpid,
            reply_type=reply_type,
            authenticated=False,
        )
        cp2_auth = await self.comment_client.check_comment_visibility(
            oid=oid,
            rpid=rpid,
            reply_type=reply_type,
            authenticated=True,
        )
        cp2_status = classify_dual_view_visibility(cp2_anon, cp2_auth)
        rec.checkpoint2_status = cp2_status
        rec.status = cp2_status
        rec.anon_found = bool(isinstance(cp2_anon, Mapping) and cp2_anon.get("found"))
        rec.auth_found = bool(isinstance(cp2_auth, Mapping) and cp2_auth.get("found"))
        rec.note = f"cp1:{cp1_status} -> cp2:{cp2_status}"
        rec.updated_at = self._clock()
        await self._persist_record(rec)

        if cp2_status in ("shadow_hidden", "deleted_or_filtered"):
            logger.warning(
                "Bilibili comment visibility alert rpid=%s oid=%s bvid=%s status=%s (%s)",
                rpid,
                oid,
                bvid,
                cp2_status,
                rec.note,
            )
            audit_fn = getattr(self.store, "record_gate_audit", None) if self.store is not None else None
            if callable(audit_fn):
                try:
                    await audit_fn(
                        media_key=f"bilibili:{bvid}" if bvid else f"bilibili:av{oid}",
                        gate="comment_visibility",
                        decision=cp2_status,
                        reason=rec.note,
                        inputs={"rpid": int(rpid), "oid": int(oid), "owner_mid": str(owner_mid or "")},
                    )
                except Exception:
                    pass
        return rec

    def schedule_verification(
        self,
        *,
        oid: int,
        rpid: int,
        reply_type: int = 1,
        bvid: str = "",
        owner_mid: str = "",
        at_verified: bool = False,
        checkpoint1_delay_s: float | None = None,
        checkpoint2_delay_s: float | None = None,
    ) -> asyncio.Task[CommentVerificationRecord] | None:
        """Schedule two-checkpoint verification in the background with strong task tracking."""
        if self._closed or int(rpid) <= 0 or int(oid) <= 0:
            return None
        if len(self._tasks) >= self.max_inflight:
            logger.debug(
                "Skipping background comment verification for rpid=%s: max_inflight=%d reached.",
                rpid,
                self.max_inflight,
            )
            return None

        async def _runner() -> CommentVerificationRecord:
            return await self.run_two_checkpoint_verification(
                oid=oid,
                rpid=rpid,
                reply_type=reply_type,
                bvid=bvid,
                owner_mid=owner_mid,
                at_verified=at_verified,
                checkpoint1_delay_s=checkpoint1_delay_s,
                checkpoint2_delay_s=checkpoint2_delay_s,
            )

        task = asyncio.create_task(_runner())
        self._tasks.add(task)

        def _cleanup(done_task: asyncio.Task[Any]) -> None:
            self._tasks.discard(done_task)
            if done_task.cancelled():
                return
            exc = done_task.exception()
            if exc is not None:
                logger.debug(
                    "Background comment verification failed for rpid=%s: %s",
                    rpid,
                    exc,
                )

        task.add_done_callback(_cleanup)
        return task

    async def close(self) -> None:
        """Cancel and await all active verification tasks cleanly on plugin shutdown."""
        self._closed = True
        pending = list(self._tasks)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self._tasks.clear()


__all__ = [
    "CommentVerificationRecord",
    "CommentVisibilityVerifier",
    "VisibilityStatus",
    "classify_dual_view_visibility",
]
