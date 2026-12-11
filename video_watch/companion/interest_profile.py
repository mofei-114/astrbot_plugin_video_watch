"""Clean-room editable persona-driven interest profile & soft candidate ranking (MIT).

Provides:
- Structured `InterestProfile` with three user-editable buckets:
  - `interests`: topics/creators/styles the persona actively enjoys
  - `dislikes`: topics/styles the persona prefers to see less of
  - `explore_seeds`: fresh curiosity topics for cross-domain discovery
- Non-destructive draft merging (`merge_draft_entries`): appends user-approved LLM draft
  candidates without ever overwriting manually authored entries.
- Semantic LLM drafting (`draft_interest_profile_from_persona`): summarizes candidate
  interest/dislike/explore entries (each with a short `evidence` snippet) directly from the
  active persona prompt — zero hardcoded preference wordlists.
- Soft candidate re-ranking (`soft_rank_adjustment`): adjusts discovery candidate priority
  without hard-filtering or suppressing user-shared/watchlist videos.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
import inspect
import json
import re
import time
from typing import Any, Literal

from astrbot.api import logger

EntrySource = Literal["manual", "persona_draft"]

MAX_ENTRIES_PER_BUCKET = 30
MAX_TOPIC_CHARS = 48
MAX_EVIDENCE_CHARS = 120

_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", re.IGNORECASE | re.DOTALL)
_CODE_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)

_DRAFT_SYSTEM_PROMPT = (
    "你是一个根据角色设定提炼刷视频兴趣画像的助手。\n"
    "请严格基于给定角色设定文本，提炼该角色刷视频时的三类偏好候选：\n"
    "1. interests（多留意/喜欢，3-8条）：角色真正会主动点开看的题材、领域或氛围。\n"
    "2. dislikes（少看/避雷，2-6条）：不符合该角色性格或明显会劝退的题材或风格。\n"
    "3. explore_seeds（探索种子，2-5条）：角色可能产生新鲜感、值得偶尔拓宽视野的相邻领域。\n"
    "每条必须包含简短清晰的 topic（<=20字）和来自原设定的 evidence（<=60字，说明依据）。\n"
    "仅输出一个严格合法的 JSON 对象，不要包含额外解释：\n"
    '{"interests":[{"topic":"...","evidence":"..."}],'
    '"dislikes":[{"topic":"...","evidence":"..."}],'
    '"explore_seeds":[{"topic":"...","evidence":"..."}]}'
)


def _clean_text(raw: Any, *, max_chars: int) -> str:
    if raw is None or isinstance(raw, (bool, Mapping, list, tuple, set)):
        return ""
    cleaned = " ".join(str(raw).split()).strip()
    return cleaned[:max_chars].rstrip()


@dataclass(slots=True)
class InterestEntry:
    """Single editable interest, dislike, or exploration seed entry."""

    topic: str
    evidence: str = ""
    source: EntrySource = "manual"

    def to_dict(self) -> dict[str, str]:
        return {
            "topic": self.topic,
            "evidence": self.evidence,
            "source": self.source,
        }

    @classmethod
    def from_raw(
        cls,
        raw: Any,
        *,
        default_source: EntrySource = "manual",
    ) -> InterestEntry | None:
        if isinstance(raw, InterestEntry):
            topic = _clean_text(raw.topic, max_chars=MAX_TOPIC_CHARS)
            if not topic:
                return None
            return cls(
                topic=topic,
                evidence=_clean_text(raw.evidence, max_chars=MAX_EVIDENCE_CHARS),
                source="persona_draft" if raw.source == "persona_draft" else "manual",
            )
        if isinstance(raw, str):
            topic = _clean_text(raw, max_chars=MAX_TOPIC_CHARS)
            if not topic:
                return None
            return cls(topic=topic, evidence="", source=default_source)
        if isinstance(raw, Mapping):
            topic = _clean_text(
                raw.get("topic") or raw.get("label") or raw.get("name") or raw.get("text"),
                max_chars=MAX_TOPIC_CHARS,
            )
            if not topic:
                return None
            evidence = _clean_text(
                raw.get("evidence") or raw.get("reason") or raw.get("note") or "",
                max_chars=MAX_EVIDENCE_CHARS,
            )
            raw_src = str(raw.get("source") or default_source).strip().lower()
            src: EntrySource = "persona_draft" if raw_src == "persona_draft" else "manual"
            return cls(topic=topic, evidence=evidence, source=src)
        return None


def _normalize_bucket(
    raw_items: Any,
    *,
    default_source: EntrySource = "manual",
    limit: int = MAX_ENTRIES_PER_BUCKET,
) -> list[InterestEntry]:
    if not isinstance(raw_items, (list, tuple)):
        return []
    out: list[InterestEntry] = []
    seen: set[str] = set()
    for raw in raw_items:
        entry = InterestEntry.from_raw(raw, default_source=default_source)
        if entry is None:
            continue
        key = entry.topic.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(entry)
        if len(out) >= max(1, int(limit)):
            break
    return out


@dataclass(slots=True)
class InterestProfile:
    """User-editable, persona-driven video interest profile."""

    interests: list[InterestEntry] = field(default_factory=list)
    dislikes: list[InterestEntry] = field(default_factory=list)
    explore_seeds: list[InterestEntry] = field(default_factory=list)
    persona_name: str = ""
    updated_at: float = 0.0

    def is_empty(self) -> bool:
        return not (self.interests or self.dislikes or self.explore_seeds)

    def all_interest_topics(self) -> list[str]:
        return [e.topic for e in self.interests]

    def all_dislike_topics(self) -> list[str]:
        return [e.topic for e in self.dislikes]

    def all_explore_topics(self) -> list[str]:
        return [e.topic for e in self.explore_seeds]

    def to_dict(self) -> dict[str, Any]:
        return {
            "interests": [e.to_dict() for e in self.interests],
            "dislikes": [e.to_dict() for e in self.dislikes],
            "explore_seeds": [e.to_dict() for e in self.explore_seeds],
            "persona_name": self.persona_name,
            "updated_at": float(self.updated_at or 0.0),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | None) -> InterestProfile:
        if not isinstance(data, Mapping):
            return cls()
        try:
            updated_at = float(data.get("updated_at") or 0.0)
        except (TypeError, ValueError):
            updated_at = 0.0
        return cls(
            interests=_normalize_bucket(data.get("interests")),
            dislikes=_normalize_bucket(data.get("dislikes")),
            explore_seeds=_normalize_bucket(data.get("explore_seeds")),
            persona_name=_clean_text(data.get("persona_name") or "", max_chars=48),
            updated_at=updated_at,
        )

    def merge_draft_entries(
        self,
        *,
        interests: Sequence[Any] = (),
        dislikes: Sequence[Any] = (),
        explore_seeds: Sequence[Any] = (),
        persona_name: str = "",
        now_ts: float | None = None,
    ) -> InterestProfile:
        """Append selected draft entries without overwriting existing manual entries."""

        def _append_unique(
            existing: list[InterestEntry],
            additions: Sequence[Any],
        ) -> list[InterestEntry]:
            merged = list(existing)
            seen = {e.topic.casefold() for e in merged}
            for raw in additions:
                entry = InterestEntry.from_raw(raw, default_source="persona_draft")
                if entry is None:
                    continue
                key = entry.topic.casefold()
                if key in seen:
                    continue
                seen.add(key)
                merged.append(entry)
                if len(merged) >= MAX_ENTRIES_PER_BUCKET:
                    break
            return merged

        return InterestProfile(
            interests=_append_unique(self.interests, interests),
            dislikes=_append_unique(self.dislikes, dislikes),
            explore_seeds=_append_unique(self.explore_seeds, explore_seeds),
            persona_name=_clean_text(persona_name or self.persona_name, max_chars=48),
            updated_at=float(time.time() if now_ts is None else now_ts),
        )

    def to_prompt_summary(self, *, max_chars: int = 360) -> str:
        """Format editable preferences into a concise supplement for VLM/LLM prompts."""
        if self.is_empty():
            return ""
        parts: list[str] = []
        if self.interests:
            parts.append("偏好留意：" + "、".join(e.topic for e in self.interests[:10]))
        if self.dislikes:
            parts.append("偏好避雷：" + "、".join(e.topic for e in self.dislikes[:8]))
        if self.explore_seeds:
            parts.append("探索兴趣：" + "、".join(e.topic for e in self.explore_seeds[:6]))
        text = "；".join(parts)
        return text[: max(40, int(max_chars))].rstrip()

    def soft_rank_adjustment(self, candidate_haystack: str) -> tuple[float, str]:
        """Compute soft score delta for discovery ranking (re-ranks only, never hard-filters)."""
        if self.is_empty():
            return 0.0, ""
        hay = str(candidate_haystack or "").casefold()
        if not hay:
            return 0.0, ""

        delta = 0.0
        notes: list[str] = []

        interest_hits = 0
        for entry in self.interests:
            tok = entry.topic.casefold()
            if tok and tok in hay:
                interest_hits += 1
        if interest_hits:
            boost = min(4.5, interest_hits * 2.2)
            delta += boost
            notes.append(f"profile_interest=+{boost:.1f}")

        explore_hits = 0
        for entry in self.explore_seeds:
            tok = entry.topic.casefold()
            if tok and tok in hay:
                explore_hits += 1
        if explore_hits:
            boost = min(2.4, explore_hits * 1.2)
            delta += boost
            notes.append(f"profile_explore=+{boost:.1f}")

        dislike_hits = 0
        for entry in self.dislikes:
            tok = entry.topic.casefold()
            if tok and tok in hay:
                dislike_hits += 1
        if dislike_hits:
            penalty = min(5.0, dislike_hits * 2.5)
            delta -= penalty
            notes.append(f"profile_dislike=-{penalty:.1f}")

        return round(delta, 3), ",".join(notes)


def parse_interest_draft_json(raw_text: str) -> dict[str, list[dict[str, str]]]:
    """Parse strict JSON candidate buckets returned by LLM persona interest drafting."""
    cleaned = _THINK_BLOCK_RE.sub("", str(raw_text or "")).strip()
    cleaned = _CODE_FENCE_RE.sub("", cleaned).strip()
    start = cleaned.find("{")
    if start < 0:
        return {"interests": [], "dislikes": [], "explore_seeds": []}
    try:
        obj, _end = json.JSONDecoder().raw_decode(cleaned, start)
    except json.JSONDecodeError:
        return {"interests": [], "dislikes": [], "explore_seeds": []}
    if not isinstance(obj, Mapping):
        return {"interests": [], "dislikes": [], "explore_seeds": []}

    return {
        "interests": [
            e.to_dict()
            for e in _normalize_bucket(obj.get("interests"), default_source="persona_draft", limit=12)
        ],
        "dislikes": [
            e.to_dict()
            for e in _normalize_bucket(obj.get("dislikes"), default_source="persona_draft", limit=10)
        ],
        "explore_seeds": [
            e.to_dict()
            for e in _normalize_bucket(obj.get("explore_seeds"), default_source="persona_draft", limit=8)
        ],
    }


async def draft_interest_profile_from_persona(
    persona_text: str,
    *,
    persona_name: str = "",
    llm_fn: Callable[[str, str], Any] | None = None,
    context: Any = None,
    provider_id: str = "",
    timeout_s: float = 25.0,
) -> dict[str, list[dict[str, str]]]:
    """Generate candidate interest/dislike/explore entries from persona text via LLM."""
    clean_persona = _clean_text(persona_text, max_chars=2400)
    if not clean_persona:
        return {"interests": [], "dislikes": [], "explore_seeds": []}

    user_prompt = (
        f"角色名：{persona_name or '当前角色'}\n"
        "【角色人设文本】\n"
        f"{clean_persona}\n\n"
        "请仅输出 JSON（interests / dislikes / explore_seeds，每条含 topic 与 evidence）。"
    )
    eff_timeout = max(2.0, float(timeout_s))
    raw_text = ""

    try:
        if callable(llm_fn):
            res = llm_fn(_DRAFT_SYSTEM_PROMPT, user_prompt)
            if inspect.isawaitable(res):
                res = await asyncio.wait_for(res, timeout=eff_timeout)
            raw_text = str(res or "").strip()
        elif context is not None:
            pid = str(provider_id or "").strip()
            if not pid:
                get_cur = getattr(context, "get_current_chat_provider_id", None)
                if callable(get_cur):
                    try:
                        maybe = get_cur("")
                        if inspect.isawaitable(maybe):
                            maybe = await asyncio.wait_for(maybe, timeout=5.0)
                        pid = str(maybe or "").strip()
                    except Exception:
                        pid = ""
            if not pid:
                get_using = getattr(context, "get_using_provider", None)
                if callable(get_using):
                    try:
                        prov = get_using()
                        meta_fn = getattr(prov, "meta", None)
                        if callable(meta_fn):
                            pid = str(getattr(meta_fn(), "id", "") or "").strip()
                    except Exception:
                        pid = ""
            if not pid:
                get_all = getattr(context, "get_all_providers", None)
                if callable(get_all):
                    try:
                        for prov in list(get_all() or ()):
                            meta_fn = getattr(prov, "meta", None)
                            cand_id = str(getattr(meta_fn(), "id", "") or "").strip() if callable(meta_fn) else ""
                            if cand_id:
                                pid = cand_id
                                break
                    except Exception:
                        pid = ""
            llm_generate = getattr(context, "llm_generate", None)
            if callable(llm_generate) and pid:
                resp = await asyncio.wait_for(
                    llm_generate(
                        chat_provider_id=pid,
                        prompt=user_prompt,
                        system_prompt=_DRAFT_SYSTEM_PROMPT,
                    ),
                    timeout=eff_timeout,
                )
                raw_text = (
                    resp.strip()
                    if isinstance(resp, str)
                    else str(getattr(resp, "completion_text", None) or "").strip()
                )
    except Exception as exc:
        logger.debug("Persona interest profile draft failed (fail-open): %s", exc)
        return {"interests": [], "dislikes": [], "explore_seeds": []}

    return parse_interest_draft_json(raw_text)


__all__ = [
    "EntrySource",
    "InterestEntry",
    "InterestProfile",
    "MAX_ENTRIES_PER_BUCKET",
    "draft_interest_profile_from_persona",
    "parse_interest_draft_json",
]
