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
import inspect
import time
from typing import Any, Literal

from astrbot.api import logger

VisibilityStatus = Literal[
    "pending",
    "visible",
    "folded",
    "under_review",
    "shadow_hidden",
    "deleted_or_filtered",
    "target_hidden",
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
    media_key: str = ""
    sole_share: bool = False
    share_date: str = ""
    rolled_back: bool = False
    created_at: float = 0.0
    updated_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _opt_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def classify_dual_view_visibility(
    anon_check: Mapping[str, Any] | None,
    auth_check: Mapping[str, Any] | None,
    *,
    remote_state: int | None = None,
    root_state: int | None = None,
    auth_invisible: bool = False,
    anon_skipped: bool = False,
) -> VisibilityStatus:
    """Classify comment visibility from anonymous + authenticated probes & server `state`.

    Authoritative server-side flags from logged-in view (`state=17`, `state=11`,
    `invisible=True`, or non-zero hidden states) take precedence even when the guest
    probe was skipped or rate-limited.
    """
    anon_ok = bool(isinstance(anon_check, Mapping) and anon_check.get("checked"))
    auth_ok = bool(isinstance(auth_check, Mapping) and auth_check.get("checked"))
    anon_found = bool(anon_ok and anon_check.get("found"))  # type: ignore[union-attr]
    anon_folded = bool(anon_ok and anon_check.get("folded"))  # type: ignore[union-attr]
    anon_invisible = bool(anon_ok and anon_check.get("invisible"))  # type: ignore[union-attr]
    auth_found = bool(auth_ok and auth_check.get("found"))  # type: ignore[union-attr]
    auth_folded = bool(auth_ok and auth_check.get("folded"))  # type: ignore[union-attr]

    eff_remote_state = _opt_int(remote_state)
    if eff_remote_state is None and isinstance(auth_check, Mapping) and auth_found:
        eff_remote_state = _opt_int(auth_check.get("remote_state"))
    if eff_remote_state is None and isinstance(anon_check, Mapping) and anon_found:
        eff_remote_state = _opt_int(anon_check.get("remote_state"))

    eff_root_state = _opt_int(root_state)
    if eff_root_state is None and isinstance(auth_check, Mapping) and auth_ok:
        eff_root_state = _opt_int(auth_check.get("root_state"))

    eff_auth_inv = bool(
        auth_invisible
        or (
            isinstance(auth_check, Mapping)
            and auth_found
            and (auth_check.get("invisible") or auth_check.get("auth_invisible"))
        )
    )

    # 1. Authoritative Avalon / moderation state from server (`state=17` / `state=11` / `invisible`)
    if (
        eff_remote_state == 17
        or eff_root_state == 17
        or eff_auth_inv
        or (eff_remote_state is not None and eff_remote_state not in (0, 11))
        or (eff_root_state is not None and eff_root_state not in (0, 11))
    ):
        return "shadow_hidden"
    if eff_remote_state == 11 or eff_root_state == 11:
        return "under_review"

    # 2. Dual-view guest visibility
    if anon_found:
        if anon_invisible:
            return "shadow_hidden"
        if anon_folded:
            return "folded"
        return "visible"

    if anon_ok and auth_ok and not anon_skipped:
        if auth_found:
            return "shadow_hidden"
        return "deleted_or_filtered"

    # 3. Logged-in authoritative fallback when guest probe was skipped / rate-limited
    auth_code = _opt_int(auth_check.get("code")) if isinstance(auth_check, Mapping) else None
    if auth_ok and not auth_found and auth_code in (12006, 12022):
        return "deleted_or_filtered"
    if auth_ok and auth_found and anon_skipped:
        if auth_folded:
            return "folded"
        if eff_remote_state == 0 and eff_root_state in (None, 0):
            return "visible"

    return "inconclusive"


class CommentVisibilityVerifier:
    """Bounded two-checkpoint background verifier with strong task lifecycle management."""

    def __init__(
        self,
        comment_client: Any,
        *,
        store: Any | None = None,
        risk_hub: Any | None = None,
        checkpoint1_delay_s: float = 35.0,
        checkpoint2_delay_s: float = 600.0,
        max_inflight: int = 16,
        clock: Callable[[], float] | None = None,
        sleep_fn: Callable[[float], Any] | None = None,
    ) -> None:
        self.comment_client = comment_client
        self.store = store
        self.risk_hub = risk_hub
        self.checkpoint1_delay_s = max(0.0, float(checkpoint1_delay_s))
        self.checkpoint2_delay_s = max(self.checkpoint1_delay_s, float(checkpoint2_delay_s))
        self.max_inflight = max(1, int(max_inflight))
        self._clock = clock or time.time
        self._sleep = sleep_fn or asyncio.sleep
        self._tasks: set[asyncio.Task[Any]] = set()
        self._interaction_tasks: dict[int, asyncio.Task[Any]] = {}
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

    async def _notify_risk_hub_visibility(
        self,
        status: str,
        *,
        source: str,
        remote_state: int | None = None,
        bvid: str = "",
        rpid: int = 0,
    ) -> None:
        if self.risk_hub is None:
            return
        if status not in ("visible", "shadow_hidden") and remote_state != 17:
            return
        fn = getattr(self.risk_hub, "record_visibility_outcome", None)
        if not callable(fn):
            return
        kwargs: dict[str, Any] = {
            "source": source,
            "remote_state": remote_state,
            "bvid": str(bvid or ""),
        }
        try:
            params = inspect.signature(fn).parameters
            if "rpid" in params or any(
                p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
            ):
                kwargs["rpid"] = max(0, int(rpid or 0))
        except (TypeError, ValueError):
            pass
        try:
            await fn(status, **kwargs)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("Reporting visibility outcome to risk_hub failed (fail-open): %s", exc)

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
            and _opt_int(anon_res.get("remote_state")) in (None, 0)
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
            await self._notify_risk_hub_visibility(
                "visible", source="bili_comment_at", remote_state=0, bvid=bvid, rpid=int(rpid)
            )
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
        final_state = (
            _opt_int(auth_res.get("remote_state"))
            if isinstance(auth_res, Mapping)
            else None
        )
        await self._notify_risk_hub_visibility(
            status, source="bili_comment_at", remote_state=final_state, bvid=bvid, rpid=int(rpid)
        )
        return rec

    async def _reconcile_swallowed_comment_share(
        self,
        rec: CommentVerificationRecord,
        *,
        media_key: str = "",
        sole_comment_at_share: bool = False,
        share_date: str = "",
    ) -> bool:
        """Roll back `videos.state` and refund daily share quota when sole `bili_comment_at` was swallowed."""
        if not sole_comment_at_share or rec.rolled_back or self.store is None:
            return False
        if rec.status not in ("shadow_hidden", "deleted_or_filtered"):
            return False

        eff_media_key = str(media_key or rec.media_key or "").strip()
        if not eff_media_key and rec.bvid:
            eff_media_key = f"bilibili:{rec.bvid}"
        if not eff_media_key:
            return False

        unmark_fn = getattr(self.store, "unmark_shared", None)
        if not callable(unmark_fn):
            return False

        # Atomic DB idempotency guard when supported by store (prevents double rollback across retries)
        claim_fn = getattr(self.store, "mark_comment_verification_rolled_back", None)
        if callable(claim_fn):
            try:
                claimed = await claim_fn(rec.rpid)
                if not claimed:
                    return False
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "mark_comment_verification_rolled_back failed for rpid=%s (fail-closed, skipping rollback): %s",
                    rec.rpid,
                    exc,
                )
                return False

        try:
            unmark_res = await unmark_fn(eff_media_key)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "Rolling back swallowed bili_comment_at share failed for rpid=%s media_key=%s: %s",
                rec.rpid,
                eff_media_key,
                exc,
            )
            return False

        unmark_ok = True
        prev_state = "shared"
        new_state = "watched"
        prev_shares = 1
        new_shares = 0
        unmark_reason = "ok"
        if isinstance(unmark_res, Mapping):
            if "rolled_back" in unmark_res:
                unmark_ok = bool(unmark_res.get("rolled_back"))
            prev_state = str(unmark_res.get("prev_state") or prev_state)
            new_state = str(unmark_res.get("new_state") or new_state)
            prev_shares = int(unmark_res.get("prev_share_count") or 0)
            new_shares = int(unmark_res.get("new_share_count") or 0)
            unmark_reason = str(unmark_res.get("reason") or "ok")
        elif unmark_res is False:
            unmark_ok = False
            unmark_reason = "not_shared"

        if not unmark_ok:
            logger.info(
                "Skipped rollback for swallowed bili_comment_at rpid=%s bvid=%s media_key=%s: reason=%s",
                rec.rpid,
                rec.bvid,
                eff_media_key,
                unmark_reason,
            )
            return False

        eff_share_date = str(share_date or rec.share_date or "").strip()
        refunded = False
        refund_fn = getattr(self.store, "refund_usage", None)
        if callable(refund_fn):
            try:
                await refund_fn(shares=1, date_str=eff_share_date or None)
                refunded = True
            except TypeError:
                try:
                    await refund_fn(shares=1)
                    refunded = True
                except Exception as exc:
                    logger.debug("refund_usage fallback failed for rpid=%s: %s", rec.rpid, exc)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "Refunding share quota for swallowed bili_comment_at failed rpid=%s: %s",
                    rec.rpid,
                    exc,
                )

        rec.rolled_back = True
        rec.updated_at = self._clock()
        await self._persist_record(rec)
        logger.warning(
            "Rolled back sole bili_comment_at share for swallowed comment rpid=%s bvid=%s media_key=%s status=%s (state=%s->%s share_count=%d->%d quota_refunded=%s share_date=%s)",
            rec.rpid,
            rec.bvid,
            eff_media_key,
            rec.status,
            prev_state,
            new_state,
            prev_shares,
            new_shares,
            refunded,
            eff_share_date or "today",
        )
        return True

    async def _record_terminal_visibility_alert(
        self,
        rec: CommentVerificationRecord,
        *,
        oid: int,
        rpid: int,
        bvid: str,
        owner_mid: str,
        remote_state: int | None,
        media_key: str = "",
        sole_comment_at_share: bool = False,
        share_date: str = "",
    ) -> None:
        await self._notify_risk_hub_visibility(
            rec.status,
            source="bili_comment_at",
            remote_state=remote_state,
            bvid=bvid,
            rpid=int(rpid),
        )
        if rec.status in ("shadow_hidden", "deleted_or_filtered"):
            logger.warning(
                "Bilibili comment visibility alert rpid=%s oid=%s bvid=%s status=%s (%s)",
                rpid,
                oid,
                bvid,
                rec.status,
                rec.note,
            )
            audit_fn = getattr(self.store, "record_gate_audit", None) if self.store is not None else None
            if callable(audit_fn):
                try:
                    await audit_fn(
                        media_key=media_key or (f"bilibili:{bvid}" if bvid else f"bilibili:av{oid}"),
                        gate="comment_visibility",
                        decision=rec.status,
                        reason=rec.note,
                        inputs={"rpid": int(rpid), "oid": int(oid), "owner_mid": str(owner_mid or "")},
                    )
                except Exception:
                    pass
            await self._reconcile_swallowed_comment_share(
                rec,
                media_key=media_key,
                sole_comment_at_share=sole_comment_at_share,
                share_date=share_date,
            )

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
        media_key: str = "",
        sole_comment_at_share: bool = False,
        share_date: str = "",
        ready_event: asyncio.Event | None = None,
    ) -> CommentVerificationRecord:
        """Execute Checkpoint 1 (short delay) and Checkpoint 2 (long delay) dual-view verification."""
        if ready_event is not None:
            await ready_event.wait()
        d1 = self.checkpoint1_delay_s if checkpoint1_delay_s is None else max(0.0, float(checkpoint1_delay_s))
        d2 = self.checkpoint2_delay_s if checkpoint2_delay_s is None else max(d1, float(checkpoint2_delay_s))
        created_at = self._clock()
        eff_media_key = str(media_key or "").strip() or (f"bilibili:{bvid}" if bvid else "")
        eff_share_date = str(share_date or "").strip()
        if not eff_share_date and self.store is not None:
            date_fn = getattr(self.store, "_date_fn", None)
            if callable(date_fn):
                try:
                    eff_share_date = str(date_fn() or "").strip()
                except Exception:
                    eff_share_date = ""
        rec = CommentVerificationRecord(
            rpid=int(rpid),
            oid=int(oid),
            reply_type=int(reply_type),
            bvid=str(bvid or ""),
            owner_mid=str(owner_mid or ""),
            at_verified=bool(at_verified),
            status="pending",
            media_key=eff_media_key,
            sole_share=bool(sole_comment_at_share),
            share_date=eff_share_date,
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
            and _opt_int(cp1_anon.get("remote_state")) in (None, 0)
        ):
            rec.status = "visible"
            rec.checkpoint1_status = "visible"
            rec.anon_found = True
            rec.auth_found = True
            rec.note = "cp1_anonymous_visible"
            rec.updated_at = self._clock()
            await self._persist_record(rec)
            await self._notify_risk_hub_visibility(
                "visible", source="bili_comment_at", remote_state=0, bvid=bvid, rpid=int(rpid)
            )
            return rec

        cp1_auth = await self.comment_client.check_comment_visibility(
            oid=oid,
            rpid=rpid,
            reply_type=reply_type,
            authenticated=True,
        )
        cp1_status = classify_dual_view_visibility(cp1_anon, cp1_auth)
        cp1_state = (
            _opt_int(cp1_auth.get("remote_state"))
            if isinstance(cp1_auth, Mapping)
            else None
        )
        cp1_root_state = (
            _opt_int(cp1_auth.get("root_state"))
            if isinstance(cp1_auth, Mapping)
            else None
        )
        cp1_auth_code = (
            _opt_int(cp1_auth.get("code"))
            if isinstance(cp1_auth, Mapping)
            else None
        )
        cp1_auth_inv = bool(
            isinstance(cp1_auth, Mapping)
            and cp1_auth.get("found")
            and (cp1_auth.get("invisible") or cp1_auth.get("auth_invisible"))
        )
        rec.checkpoint1_status = cp1_status
        rec.status = cp1_status
        rec.anon_found = bool(isinstance(cp1_anon, Mapping) and cp1_anon.get("found"))
        rec.auth_found = bool(isinstance(cp1_auth, Mapping) and cp1_auth.get("found"))

        cp1_authoritative_terminal = (
            (
                cp1_status == "shadow_hidden"
                and (cp1_state == 17 or cp1_root_state == 17 or cp1_auth_inv)
            )
            or (
                cp1_status == "deleted_or_filtered"
                and cp1_auth_code in (12006, 12022)
            )
        )
        if cp1_authoritative_terminal:
            rec.note = (
                f"cp1:{cp1_status}(state={cp1_state})"
                if cp1_state is not None
                else f"cp1:{cp1_status}(code={cp1_auth_code})"
            )
            rec.updated_at = self._clock()
            await self._persist_record(rec)
            await self._record_terminal_visibility_alert(
                rec,
                oid=oid,
                rpid=rpid,
                bvid=bvid,
                owner_mid=owner_mid,
                remote_state=cp1_state,
                media_key=eff_media_key,
                sole_comment_at_share=sole_comment_at_share,
                share_date=eff_share_date,
            )
            return rec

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
        cp2_state = (
            _opt_int(cp2_auth.get("remote_state"))
            if isinstance(cp2_auth, Mapping)
            else None
        )
        await self._record_terminal_visibility_alert(
            rec,
            oid=oid,
            rpid=rpid,
            bvid=bvid,
            owner_mid=owner_mid,
            remote_state=cp2_state,
            media_key=eff_media_key,
            sole_comment_at_share=sole_comment_at_share,
            share_date=eff_share_date,
        )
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
        media_key: str = "",
        sole_comment_at_share: bool = False,
        share_date: str = "",
        ready_event: asyncio.Event | None = None,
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
                media_key=media_key,
                sole_comment_at_share=sole_comment_at_share,
                share_date=share_date,
                ready_event=ready_event,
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

    @staticmethod
    def _build_interaction_detail(
        *,
        status: VisibilityStatus,
        remote_state: int | None,
        root_state: int | None,
        auth_invisible: bool,
        anon_found: bool,
        auth_found: bool,
        anon_skipped: bool,
        code: int,
        error: str = "",
    ) -> str:
        if status == "shadow_hidden":
            if remote_state == 17:
                return "登录态返回 state=17（阿瓦隆隐藏，仅自己可见，对方看不到也收不到通知）"
            if root_state == 17:
                return "主楼评论状态为 state=17（仅作者可见，楼中楼对方看不到）"
            if auth_invisible:
                return "服务端标记 invisible=true（仅自己可见）"
            if remote_state is not None and remote_state not in (0, 11):
                return f"登录态返回受限状态 state={remote_state}（他人不可见）"
            if auth_found and not anon_found and not anon_skipped:
                return "登录态可见但游客视角不可见（疑似仅自己可见/吞评）"
            return "疑似仅自己可见"
        if status == "under_review":
            return "服务端返回 state=11（评论审核中，稍后自动复核）"
        if status == "folded":
            return "评论已公开但被折叠（可见性正常）"
        if status == "visible":
            if anon_found:
                return "登录态与游客双视角均正常公开可见 (state=0)"
            if anon_skipped:
                return "登录态确认 state=0 正常（游客探针受限跳过）"
            return "评论正常公开可见"
        if status == "deleted_or_filtered":
            if code in (12006, 12022):
                return f"评论不存在或已被删除/拦截 (code={code})"
            return "登录态与游客视角均未找到该回复（可能已被删除或拦截）"
        err_note = f"（{error[:80]}）" if error else ""
        return f"暂未能确认最终可见性{err_note}"

    async def _probe_interaction_visibility(
        self,
        *,
        oid: int,
        target_rpid: int,
        reply_type: int = 1,
        root_rpid: int = 0,
        bvid: str = "",
        check_anonymous: bool = True,
    ) -> dict[str, Any]:
        check_fn = getattr(self.comment_client, "check_comment_visibility", None)
        if not callable(check_fn):
            return {
                "checked": False,
                "status": "inconclusive",
                "remote_state": None,
                "root_state": None,
                "auth_invisible": False,
                "anon_found": False,
                "auth_found": False,
                "anon_skipped": True,
                "code": -1,
                "error": "comment_client_unavailable",
            }

        supports_unified = False
        try:
            params = inspect.signature(check_fn).parameters
            has_varkw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
            supports_unified = has_varkw or ("root_id" in params and "check_anonymous" in params)
        except (TypeError, ValueError):
            supports_unified = False

        if supports_unified:
            raw = await check_fn(
                oid=int(oid),
                rpid=int(target_rpid),
                reply_type=int(reply_type),
                root_id=max(0, int(root_rpid or 0)),
                check_anonymous=bool(check_anonymous),
                bvid=str(bvid or ""),
            )
            if isinstance(raw, Mapping) and ("auth_check" in raw or "anon_skipped" in raw):
                auth_check = raw.get("auth_check") if isinstance(raw.get("auth_check"), Mapping) else raw
                anon_check = raw.get("anon_check") if isinstance(raw.get("anon_check"), Mapping) else None
                remote_state = _opt_int(raw.get("remote_state"))
                root_state = _opt_int(raw.get("root_state"))
                auth_invisible = bool(raw.get("auth_invisible", raw.get("invisible", False)))
                anon_skipped = bool(raw.get("anon_skipped", not bool(check_anonymous)))
                status = classify_dual_view_visibility(
                    anon_check,
                    auth_check,
                    remote_state=remote_state,
                    root_state=root_state,
                    auth_invisible=auth_invisible,
                    anon_skipped=anon_skipped,
                )
                return {
                    "checked": bool(raw.get("checked", False)),
                    "status": status,
                    "remote_state": remote_state,
                    "root_state": root_state,
                    "auth_invisible": auth_invisible,
                    "anon_found": bool(raw.get("anon_found", False)),
                    "auth_found": bool(raw.get("auth_found", raw.get("found", False))),
                    "anon_skipped": anon_skipped,
                    "code": int(raw.get("code", 0) or 0),
                    "error": str(raw.get("error") or ""),
                }

        # Fallback for legacy mock comment_clients accepting only `authenticated=True/False`
        auth_res = await check_fn(
            oid=int(oid),
            rpid=int(target_rpid),
            reply_type=int(reply_type),
            authenticated=True,
        )
        auth_map = auth_res if isinstance(auth_res, Mapping) else {}
        remote_state = _opt_int(auth_map.get("remote_state"))
        root_state = _opt_int(auth_map.get("root_state"))
        auth_invisible = bool(auth_map.get("invisible", False))
        auth_found = bool(auth_map.get("checked") and auth_map.get("found"))

        anon_map: Mapping[str, Any] | None = None
        anon_skipped = True
        if (
            check_anonymous
            and auth_found
            and remote_state in (None, 0)
            and root_state in (None, 0)
            and not auth_invisible
        ):
            anon_res = await check_fn(
                oid=int(oid),
                rpid=int(target_rpid),
                reply_type=int(reply_type),
                authenticated=False,
            )
            if isinstance(anon_res, Mapping):
                anon_map = anon_res
                anon_skipped = not bool(anon_res.get("checked"))

        status = classify_dual_view_visibility(
            anon_map,
            auth_map,
            remote_state=remote_state,
            root_state=root_state,
            auth_invisible=auth_invisible,
            anon_skipped=anon_skipped,
        )
        return {
            "checked": bool(auth_map.get("checked") or (anon_map and anon_map.get("checked"))),
            "status": status,
            "remote_state": remote_state,
            "root_state": root_state,
            "auth_invisible": auth_invisible,
            "anon_found": bool(anon_map and anon_map.get("checked") and anon_map.get("found")),
            "auth_found": auth_found,
            "anon_skipped": anon_skipped,
            "code": int(auth_map.get("code", 0) or 0),
            "error": str(auth_map.get("error") or (anon_map.get("error") if anon_map else "") or ""),
        }

    async def verify_interaction_now(
        self,
        *,
        source_rpid: int,
        oid: int,
        posted_rpid: int,
        reply_type: int = 1,
        root_rpid: int = 0,
        bvid: str = "",
        platform: str = "bilibili",
        check_anonymous: bool = True,
        persist: bool = True,
        notify_risk_hub: bool = True,
    ) -> dict[str, Any]:
        """Immediately probe a `comment_interact` reply and persist ONLY to `replied_comments`.

        Strictly never writes to `comment_verifications` so `bili_comment_at` quotas and
        video-dedup queries stay 100% isolated.
        """
        src_rpid = int(source_rpid or 0)
        post_rpid = int(posted_rpid or 0)
        target_rpid = post_rpid if post_rpid > 0 else src_rpid
        eff_root = max(0, int(root_rpid or 0))
        if eff_root <= 0 and post_rpid > 0 and src_rpid > 0 and post_rpid != src_rpid:
            eff_root = src_rpid

        probe = await self._probe_interaction_visibility(
            oid=int(oid),
            target_rpid=target_rpid,
            reply_type=int(reply_type or 1),
            root_rpid=eff_root,
            bvid=str(bvid or ""),
            check_anonymous=check_anonymous,
        )
        now = float(self._clock())
        status: VisibilityStatus = probe["status"]
        remote_state = probe["remote_state"]
        detail = self._build_interaction_detail(
            status=status,
            remote_state=remote_state,
            root_state=probe["root_state"],
            auth_invisible=bool(probe["auth_invisible"]),
            anon_found=bool(probe["anon_found"]),
            auth_found=bool(probe["auth_found"]),
            anon_skipped=bool(probe["anon_skipped"]),
            code=int(probe["code"]),
            error=str(probe["error"]),
        )

        if persist and self.store is not None and src_rpid > 0:
            upd_fn = getattr(self.store, "update_comment_interaction_visibility", None)
            if callable(upd_fn):
                try:
                    await upd_fn(
                        src_rpid,
                        visibility_status=status,
                        remote_state=remote_state,
                        visibility_checked_at=now,
                        visibility_detail=detail,
                        posted_rpid=post_rpid if post_rpid > 0 else None,
                        root_rpid=eff_root if eff_root > 0 else None,
                        platform=str(platform or "bilibili"),
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.debug(
                        "Updating replied_comments visibility failed for source_rpid=%s: %s",
                        src_rpid,
                        exc,
                    )

        if status in ("shadow_hidden", "deleted_or_filtered"):
            logger.warning(
                "Bilibili comment_interact visibility alert source_rpid=%s posted_rpid=%s oid=%s status=%s remote_state=%s",
                src_rpid,
                post_rpid,
                oid,
                status,
                remote_state,
            )

        if notify_risk_hub and str(platform or "bilibili").strip().lower() == "bilibili":
            await self._notify_risk_hub_visibility(
                status,
                source="comment_interact",
                remote_state=remote_state,
                bvid=bvid,
                rpid=target_rpid,
            )

        return {
            "source_rpid": src_rpid,
            "posted_rpid": post_rpid,
            "oid": int(oid),
            "reply_type": int(reply_type or 1),
            "root_rpid": eff_root,
            "bvid": str(bvid or ""),
            "platform": str(platform or "bilibili"),
            "visibility_status": status,
            "remote_state": remote_state,
            "root_state": probe["root_state"],
            "visibility_checked_at": now,
            "visibility_detail": detail,
            "anon_found": bool(probe["anon_found"]),
            "auth_found": bool(probe["auth_found"]),
            "anon_skipped": bool(probe["anon_skipped"]),
            "code": int(probe["code"]),
        }

    def schedule_interaction_verification(
        self,
        *,
        source_rpid: int,
        oid: int,
        posted_rpid: int,
        reply_type: int = 1,
        root_rpid: int = 0,
        bvid: str = "",
        platform: str = "bilibili",
        checkpoint1_delay_s: float | None = None,
        checkpoint2_delay_s: float | None = None,
    ) -> bool:
        """Schedule bounded CP1+CP2 background verification updating ONLY `replied_comments`."""
        src_rpid = int(source_rpid or 0)
        post_rpid = int(posted_rpid or 0)
        oid_i = int(oid or 0)
        if self._closed or src_rpid <= 0 or post_rpid <= 0 or oid_i <= 0:
            return False

        existing = self._interaction_tasks.get(src_rpid)
        if existing is not None and not existing.done():
            return True

        if len(self._tasks) >= self.max_inflight:
            logger.debug(
                "Skipping background interaction verification for source_rpid=%s: max_inflight=%d reached.",
                src_rpid,
                self.max_inflight,
            )
            return False

        d1 = self.checkpoint1_delay_s if checkpoint1_delay_s is None else max(0.0, float(checkpoint1_delay_s))
        d2 = self.checkpoint2_delay_s if checkpoint2_delay_s is None else max(d1, float(checkpoint2_delay_s))

        async def _runner() -> dict[str, Any]:
            if d1 > 0:
                await self._sleep(d1)
            cp1 = await self.verify_interaction_now(
                source_rpid=src_rpid,
                oid=oid_i,
                posted_rpid=post_rpid,
                reply_type=reply_type,
                root_rpid=root_rpid,
                bvid=bvid,
                platform=platform,
                check_anonymous=True,
                persist=True,
                notify_risk_hub=False,
            )
            cp1_status = str(cp1.get("visibility_status") or "")
            cp1_state = _opt_int(cp1.get("remote_state"))
            cp1_code = int(cp1.get("code", 0) or 0)
            # Early-exit only on confirmed authoritative Avalon hide (state=17) or hard delete (12006/12022)
            if (cp1_status == "shadow_hidden" and cp1_state == 17) or (
                cp1_status == "deleted_or_filtered" and cp1_code in (12006, 12022)
            ):
                if str(platform or "bilibili").strip().lower() == "bilibili":
                    await self._notify_risk_hub_visibility(
                        cp1_status,
                        source="comment_interact",
                        remote_state=cp1_state,
                        bvid=bvid,
                        rpid=post_rpid,
                    )
                return cp1

            rem_d2 = max(0.0, d2 - d1)
            if rem_d2 > 0:
                await self._sleep(rem_d2)
            return await self.verify_interaction_now(
                source_rpid=src_rpid,
                oid=oid_i,
                posted_rpid=post_rpid,
                reply_type=reply_type,
                root_rpid=root_rpid,
                bvid=bvid,
                platform=platform,
                check_anonymous=True,
                persist=True,
                notify_risk_hub=True,
            )

        task = asyncio.create_task(_runner())
        self._tasks.add(task)
        self._interaction_tasks[src_rpid] = task

        def _cleanup(done_task: asyncio.Task[Any]) -> None:
            self._tasks.discard(done_task)
            if self._interaction_tasks.get(src_rpid) is done_task:
                self._interaction_tasks.pop(src_rpid, None)
            if done_task.cancelled():
                return
            exc = done_task.exception()
            if exc is not None:
                logger.debug(
                    "Background interaction verification failed for source_rpid=%s: %s",
                    src_rpid,
                    exc,
                )

        task.add_done_callback(_cleanup)
        return True

    async def close(self) -> None:
        """Cancel and await all active verification tasks cleanly on plugin shutdown."""
        self._closed = True
        pending = list(self._tasks)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self._tasks.clear()
        self._interaction_tasks.clear()


__all__ = [
    "CommentVerificationRecord",
    "CommentVisibilityVerifier",
    "VisibilityStatus",
    "classify_dual_view_visibility",
]
