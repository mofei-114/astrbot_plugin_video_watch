"""Unified LLM / Decision / STT / Embedding token usage extraction and recording (v1.5.1).

Design contract:
- 7-path priority usage extraction covering AstrBot SDK `TokenUsage` (skipping all-zero
  sentinels and refusing to treat SDK `input_cached==0` as provider-reported cache),
  OpenAI / DeepSeek / OpenRouter, Anthropic, and Gemini `usage_metadata` (folding
  `thoughts_token_count` into `output_tokens` while also preserving `reasoning_tokens`).
- Dirty cache values (`cached > input` or `cached + cache_write > input`) trip a safety
  breaker and mark `cache_reported=False`.
- Strictly separates provider-reported (`reported`), missing-receipt (`unconfirmed`), and
  non-token auxiliary channels (`non_token`, e.g. decision / STT / embedding) — never mixes
  rough text estimates into confirmed totals.
- Fail-open recording: exceptions are swallowed and logged via `astrbot.api.logger`, while
  `asyncio.CancelledError` always propagates untouched.
- Never persists raw prompts, replies, cookies, or credentials in `meta`.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import asdict, dataclass
import math
from typing import Any

from astrbot.api import logger

# ---------------------------------------------------------------------------
# 23-Scene Chinese Catalog (100% aligned with Dashboard & Companion hooks)
# ---------------------------------------------------------------------------

SCENE_CATALOG: dict[str, dict[str, str]] = {
    "video_understand_native": {"label": "视频直看理解", "call_kind": "llm"},
    "video_understand_long": {"label": "长视频独立通道理解", "call_kind": "llm"},
    "video_understand_keyframes": {"label": "关键帧与音轨理解", "call_kind": "llm"},
    "video_understand_fallback": {"label": "封面与字幕兜底理解", "call_kind": "llm"},
    "note_understand": {"label": "图文作品理解", "call_kind": "llm"},
    "video_rewatch": {"label": "视频片段精准复看", "call_kind": "llm"},
    "taste_refine": {"label": "看片后口味精评", "call_kind": "llm"},
    "role_gate_llm": {"label": "角色作息与分享门禁", "call_kind": "llm"},
    "proactive_rerank": {"label": "自主刷片候选挑片", "call_kind": "llm"},
    "proactive_share": {"label": "主动分享自然文案", "call_kind": "llm"},
    "comment_at_owner": {"label": "B站评论区 @ 主人文案", "call_kind": "llm"},
    "bili_comment_reply": {"label": "B站评论区互动回复", "call_kind": "llm"},
    "douyin_comment_reply": {"label": "抖音评论区互动回复", "call_kind": "llm"},
    "interest_profile_draft": {"label": "人设兴趣画像草稿", "call_kind": "llm"},
    "topic_digest": {"label": "跨视频主题汇总", "call_kind": "llm"},
    "decision_role_gate": {"label": "决策模型 · 状态门禁", "call_kind": "decision"},
    "decision_triage": {"label": "决策模型 · 候选初筛", "call_kind": "decision"},
    "decision_taste": {"label": "决策模型 · 喜好校准", "call_kind": "decision"},
    "decision_comment_gate": {"label": "决策模型 · 评论分流", "call_kind": "decision"},
    "decision_memory_recall": {"label": "决策模型 · 记忆召回", "call_kind": "decision"},
    "decision_digest_refresh": {"label": "决策模型 · 摘要刷新选优", "call_kind": "decision"},
    "stt_transcribe": {"label": "语音转写识别", "call_kind": "stt"},
    "embedding_search": {"label": "语义向量检索", "call_kind": "embedding"},
}

DECISION_SCENE_MAP: dict[str, str] = {
    "role_gate": "decision_role_gate",
    "candidate_triage": "decision_triage",
    "taste_and_gate": "decision_taste",
    "comment_gate": "decision_comment_gate",
    "memory_recall": "decision_memory_recall",
    "digest_refresh": "decision_digest_refresh",
}

_SENSITIVE_META_FRAGMENTS: tuple[str, ...] = (
    "cookie",
    "sessdata",
    "bili_jct",
    "dedeuserid",
    "secret",
    "password",
    "passwd",
    "apikey",
    "api_key",
    "authorization",
    "bearer",
    "prompt_text",
    "system_prompt",
    "user_prompt",
    "raw_text",
    "reply_text",
    "message_text",
)
_SAFE_META_KEYS: frozenset[str] = frozenset(
    {
        "tier",
        "mode",
        "depth",
        "chunks",
        "questions",
        "has_images",
        "image_count",
        "frame_count",
        "has_audio",
        "audio_s",
        "audio_bytes",
        "audio_segments",
        "chars",
        "output_chars",
        "fast",
        "paid",
        "channel",
        "provider_type",
        "fallback",
        "long_video",
        "video_bytes",
        "duration_s",
        "dim",
        "candidate_count",
    }
)


def get_scene_label(scene: str) -> str:
    key = str(scene or "").strip()
    meta = SCENE_CATALOG.get(key)
    if meta:
        return meta["label"]
    return key or "其他调用"


def get_scene_call_kind(scene: str, default: str = "llm") -> str:
    key = str(scene or "").strip()
    meta = SCENE_CATALOG.get(key)
    if meta and meta.get("call_kind"):
        return meta["call_kind"]
    cleaned = str(default or "llm").strip().lower()
    return cleaned if cleaned in ("llm", "decision", "stt", "embedding") else "llm"


def split_model_identity(
    provider_id: str = "",
    model_name: str = "",
) -> tuple[str, str, str]:
    """Normalize `(model_key, provider_name, model_name)` into `渠道/模型` without duplicate prefixes."""
    prov = str(provider_id or "").strip().strip("/")
    model = str(model_name or "").strip().strip("/")

    if prov and model:
        low_prov = prov.lower()
        low_model = model.lower()
        if low_model == low_prov:
            return prov, prov, model
        if low_model.startswith(low_prov + "/"):
            trimmed_model = model[len(prov) + 1 :].strip("/")
            if trimmed_model:
                return f"{prov}/{trimmed_model}", prov, trimmed_model
            return prov, prov, model
        if low_prov.endswith("/" + low_model):
            return prov, prov, model
        return f"{prov}/{model}", prov, model
    if model:
        if "/" in model:
            head, tail = model.split("/", 1)
            head_c = head.strip()
            tail_c = tail.strip()
            if head_c and tail_c:
                return f"{head_c}/{tail_c}", head_c, tail_c
        return model, "", model
    if prov:
        return prov, prov, ""
    return "默认模型", "", ""


def format_model_key(provider_id: str = "", model_name: str = "") -> str:
    """Return canonical `渠道/模型` display key with duplicate leading prefix removed."""
    key, _prov, _model = split_model_identity(provider_id, model_name)
    return key


def sanitize_usage_meta(meta: Mapping[str, Any] | None) -> dict[str, Any]:
    """Strip sensitive/text-heavy fields so `meta_json` never leaks prompts, replies, or secrets."""
    if not isinstance(meta, Mapping):
        return {}
    clean: dict[str, Any] = {}
    for raw_k, raw_v in meta.items():
        key = str(raw_k or "").strip()[:48]
        if not key:
            continue
        low_k = key.lower()
        if any(frag in low_k for frag in _SENSITIVE_META_FRAGMENTS):
            continue
        if low_k not in _SAFE_META_KEYS and ("prompt" in low_k or "token" in low_k or "text" in low_k or "content" in low_k):
            continue
        if raw_v is None or isinstance(raw_v, bool):
            clean[key] = raw_v
        elif isinstance(raw_v, int):
            clean[key] = raw_v
        elif isinstance(raw_v, float):
            if math.isfinite(raw_v):
                clean[key] = round(raw_v, 3)
        elif isinstance(raw_v, str):
            val = " ".join(raw_v.split()).strip()
            if val:
                clean[key] = val[:80]
        if len(clean) >= 16:
            break
    return clean


# ---------------------------------------------------------------------------
# 7-Path Multi-Provider Token Usage Extractor
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class ExtractedTokenUsage:
    input_tokens: int = 0
    cached_input_tokens: int = 0
    cache_write_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    total_tokens: int = 0
    cache_reported: bool = False
    usage_source: str = "unconfirmed"  # "reported" | "unconfirmed" | "non_token"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _get_field(obj: Any, name: str) -> Any:
    if obj is None:
        return None
    if isinstance(obj, Mapping):
        return obj.get(name)
    return getattr(obj, name, None)


def _to_nonneg_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = int(val)
    except (TypeError, ValueError):
        return None
    return num if num >= 0 else None


def _has_any_field(obj: Any, names: tuple[str, ...]) -> bool:
    for n in names:
        if _get_field(obj, n) is not None:
            return True
    return False


def _is_sdk_token_usage(obj: Any) -> bool:
    """Detect AstrBot SDK `TokenUsage(input_other, input_cached, output)`."""
    return (
        _get_field(obj, "input_other") is not None
        and _get_field(obj, "output") is not None
    )


def _parse_single_usage_node(node: Any) -> ExtractedTokenUsage | None:
    """Normalize one usage payload (Gemini / OpenAI / Anthropic / AstrBot SDK TokenUsage)."""
    if node is None or isinstance(node, (str, bytes, bytearray, int, float, bool)):
        return None

    # 1. Gemini `usage_metadata`
    if _has_any_field(
        node,
        (
            "prompt_token_count",
            "candidates_token_count",
            "cached_content_token_count",
            "thoughts_token_count",
        ),
    ):
        inp = _to_nonneg_int(_get_field(node, "prompt_token_count")) or 0
        cand = _to_nonneg_int(_get_field(node, "candidates_token_count")) or 0
        thoughts = _to_nonneg_int(_get_field(node, "thoughts_token_count")) or 0
        total_raw = _to_nonneg_int(_get_field(node, "total_token_count")) or 0
        cached_raw = _to_nonneg_int(_get_field(node, "cached_content_token_count"))
        out = cand + thoughts
        if inp == 0 and out == 0 and total_raw == 0:
            return None
        cached = cached_raw or 0
        cache_reported = cached_raw is not None
        total = (inp + out) if (inp + out) > 0 else total_raw
        return _finalize_usage(
            input_tokens=inp,
            cached_input_tokens=cached,
            cache_write_tokens=0,
            output_tokens=out,
            reasoning_tokens=thoughts,
            total_tokens=total,
            cache_reported=cache_reported,
        )

    # 2. AstrBot SDK `TokenUsage(input_other, input_cached, output)`
    if _is_sdk_token_usage(node):
        in_other = _to_nonneg_int(_get_field(node, "input_other")) or 0
        in_cached = _to_nonneg_int(_get_field(node, "input_cached")) or 0
        out = _to_nonneg_int(_get_field(node, "output")) or 0
        # Skip AstrBot's all-zero sentinel TokenUsage(0, 0, 0)
        if in_other == 0 and in_cached == 0 and out == 0:
            return None
        inp = in_other + in_cached
        # SDK `input_cached == 0` MUST NOT be treated as provider-reported cache=0
        cache_reported = in_cached > 0
        return _finalize_usage(
            input_tokens=inp,
            cached_input_tokens=in_cached if cache_reported else 0,
            cache_write_tokens=0,
            output_tokens=out,
            reasoning_tokens=0,
            total_tokens=inp + out,
            cache_reported=cache_reported,
        )

    # 3. Anthropic (`input_tokens` without `prompt_tokens`, with Anthropic cache fields or pure input/output)
    prompt_tokens = _to_nonneg_int(_get_field(node, "prompt_tokens"))
    input_tokens = _to_nonneg_int(_get_field(node, "input_tokens"))
    completion_tokens = _to_nonneg_int(_get_field(node, "completion_tokens"))
    output_tokens = _to_nonneg_int(_get_field(node, "output_tokens"))
    total_tokens = _to_nonneg_int(_get_field(node, "total_tokens"))

    is_anthropic = (
        prompt_tokens is None
        and input_tokens is not None
        and (
            _has_any_field(
                node,
                (
                    "cache_read_input_tokens",
                    "cache_creation_input_tokens",
                    "cache_creation",
                ),
            )
            or (
                _get_field(node, "input_tokens_details") is None
                and _get_field(node, "output_tokens_details") is None
                and _get_field(node, "prompt_tokens_details") is None
                and _get_field(node, "completion_tokens_details") is None
                and _get_field(node, "prompt_cache_hit_tokens") is None
            )
        )
    )
    if is_anthropic:
        base_in = input_tokens or 0
        cache_read_raw = _to_nonneg_int(_get_field(node, "cache_read_input_tokens"))
        cache_write_raw = _to_nonneg_int(_get_field(node, "cache_creation_input_tokens"))
        if cache_write_raw is None:
            cc_obj = _get_field(node, "cache_creation")
            if cc_obj is not None:
                e5 = _to_nonneg_int(_get_field(cc_obj, "ephemeral_5m_input_tokens"))
                e1 = _to_nonneg_int(_get_field(cc_obj, "ephemeral_1h_input_tokens"))
                if e5 is not None or e1 is not None:
                    cache_write_raw = (e5 or 0) + (e1 or 0)
        cache_read = cache_read_raw or 0
        cache_write = cache_write_raw or 0
        # Merge Anthropic non-cached + cache_read + cache_creation into unified total input
        unified_in = base_in + cache_read + cache_write
        out = output_tokens if output_tokens is not None else (completion_tokens or 0)
        if unified_in == 0 and out == 0 and (total_tokens or 0) == 0:
            return None
        cache_reported = cache_read_raw is not None or cache_write_raw is not None
        reasoning = _to_nonneg_int(_get_field(node, "reasoning_tokens")) or 0
        if reasoning > out and out > 0:
            reasoning = out
        total = (unified_in + out) if (unified_in + out) > 0 else (total_tokens or 0)
        return _finalize_usage(
            input_tokens=unified_in,
            cached_input_tokens=cache_read,
            cache_write_tokens=cache_write,
            output_tokens=out,
            reasoning_tokens=reasoning,
            total_tokens=total,
            cache_reported=cache_reported,
        )

    # 4. OpenAI / DeepSeek / OpenRouter / OpenAI Responses API
    if (
        prompt_tokens is not None
        or input_tokens is not None
        or completion_tokens is not None
        or output_tokens is not None
        or total_tokens is not None
    ):
        inp = prompt_tokens if prompt_tokens is not None else (input_tokens or 0)
        out = completion_tokens if completion_tokens is not None else (output_tokens or 0)
        tot = total_tokens or 0
        if inp == 0 and out == 0 and tot == 0:
            return None

        p_details = _get_field(node, "prompt_tokens_details")
        i_details = _get_field(node, "input_tokens_details")
        c_details = _get_field(node, "completion_tokens_details")
        o_details = _get_field(node, "output_tokens_details")

        cached_raw = _to_nonneg_int(_get_field(p_details, "cached_tokens"))
        if cached_raw is None:
            cached_raw = _to_nonneg_int(_get_field(i_details, "cached_tokens"))
        if cached_raw is None:
            cached_raw = _to_nonneg_int(_get_field(node, "prompt_cache_hit_tokens"))
        if cached_raw is None:
            cached_raw = _to_nonneg_int(_get_field(node, "cached_tokens"))

        cache_write_raw = _to_nonneg_int(_get_field(node, "cache_creation_tokens"))
        if cache_write_raw is None:
            cache_write_raw = _to_nonneg_int(_get_field(p_details, "cache_creation_tokens"))
        if cache_write_raw is None:
            cache_write_raw = _to_nonneg_int(_get_field(node, "cache_creation_input_tokens"))

        reasoning_raw = _to_nonneg_int(_get_field(c_details, "reasoning_tokens"))
        if reasoning_raw is None:
            reasoning_raw = _to_nonneg_int(_get_field(o_details, "reasoning_tokens"))
        if reasoning_raw is None:
            reasoning_raw = _to_nonneg_int(_get_field(node, "reasoning_tokens"))
        reasoning = reasoning_raw or 0
        if out > 0 and reasoning > out:
            reasoning = out

        cache_reported = cached_raw is not None or cache_write_raw is not None
        final_total = (inp + out) if (inp + out) > 0 else tot
        return _finalize_usage(
            input_tokens=inp,
            cached_input_tokens=cached_raw or 0,
            cache_write_tokens=cache_write_raw or 0,
            output_tokens=out,
            reasoning_tokens=reasoning,
            total_tokens=final_total,
            cache_reported=cache_reported,
        )

    return None


def _finalize_usage(
    *,
    input_tokens: int,
    cached_input_tokens: int,
    cache_write_tokens: int,
    output_tokens: int,
    reasoning_tokens: int,
    total_tokens: int,
    cache_reported: bool,
) -> ExtractedTokenUsage:
    inp = max(0, int(input_tokens))
    out = max(0, int(output_tokens))
    tot = max(0, int(total_tokens))
    if tot == 0 and (inp + out) > 0:
        tot = inp + out
    cached = max(0, int(cached_input_tokens))
    c_write = max(0, int(cache_write_tokens))
    reasoning = max(0, int(reasoning_tokens))
    if out > 0 and reasoning > out:
        reasoning = out

    # Dirty cache circuit breaker: discard impossible cache claims (> input)
    eff_cache_reported = bool(cache_reported)
    if eff_cache_reported and (cached > inp or (cached + c_write) > inp):
        cached = 0
        c_write = 0
        eff_cache_reported = False

    if inp == 0 and out == 0 and tot == 0:
        return ExtractedTokenUsage(usage_source="unconfirmed")

    return ExtractedTokenUsage(
        input_tokens=inp,
        cached_input_tokens=cached,
        cache_write_tokens=c_write,
        output_tokens=out,
        reasoning_tokens=reasoning,
        total_tokens=tot,
        cache_reported=eff_cache_reported,
        usage_source="reported",
    )


def extract_token_usage(
    resp: Any,
    *,
    call_kind: str = "llm",
) -> ExtractedTokenUsage:
    """Extract normalized token usage via 7-path priority probe across all supported providers."""
    kind = str(call_kind or "llm").strip().lower()
    if kind in ("decision", "stt", "embedding"):
        return ExtractedTokenUsage(usage_source="non_token")
    if resp is None:
        return ExtractedTokenUsage(usage_source="unconfirmed")

    raw_completion = _get_field(resp, "raw_completion")
    raw_response = _get_field(resp, "raw_response")

    # 7-path priority probe (raw provider payloads first, AstrBot SDK TokenUsage fallback last)
    candidates: list[Any] = [
        _get_field(raw_completion, "usage"),
        _get_field(raw_completion, "usage_metadata"),
        _get_field(raw_response, "usage"),
        _get_field(raw_response, "usage_metadata"),
        _get_field(raw_response, "token_usage"),
        _get_field(resp, "usage_metadata"),
        _get_field(resp, "raw_usage"),
        _get_field(resp, "token_usage"),
        _get_field(resp, "usage"),
        resp,
    ]

    sdk_fallback: ExtractedTokenUsage | None = None
    seen_ids: set[int] = set()
    for node in candidates:
        if node is None:
            continue
        nid = id(node)
        if nid in seen_ids:
            continue
        seen_ids.add(nid)
        parsed = _parse_single_usage_node(node)
        if parsed is None or parsed.usage_source != "reported":
            continue
        if _is_sdk_token_usage(node):
            if sdk_fallback is None:
                sdk_fallback = parsed
            continue
        return parsed

    if sdk_fallback is not None:
        return sdk_fallback
    return ExtractedTokenUsage(usage_source="unconfirmed")


# ---------------------------------------------------------------------------
# Process-Level Default Recorder & Unified Fail-Open Recording API
# ---------------------------------------------------------------------------


class TokenUsageRecorder:
    """Thin async recorder binding `WatchStore` + local timezone + companion summary snapshot."""

    def __init__(
        self,
        store: Any,
        *,
        tz_name: str = "Asia/Shanghai",
    ) -> None:
        self.store = store
        self.tz_name = str(tz_name or "Asia/Shanghai").strip() or "Asia/Shanghai"
        self._cached_companion_summary: dict[str, Any] = {
            "available": False,
            "display_name": "我会陪你刷视频",
            "totals": {},
            "by_provider": [],
            "by_task": [],
            "by_day": [],
            "by_day_provider": {},
            "by_day_task": {},
            "by_hour": [],
            "recent": [],
        }

    def get_cached_companion_summary(self) -> dict[str, Any]:
        return dict(self._cached_companion_summary)

    async def refresh_companion_summary(self) -> dict[str, Any]:
        fn = getattr(self.store, "get_token_usage_summary_dict", None)
        if not callable(fn):
            return self.get_cached_companion_summary()
        try:
            summary = await fn(tz_name=self.tz_name)
            if isinstance(summary, Mapping):
                self._cached_companion_summary = dict(summary)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("refresh_companion_summary failed (fail-open): %s", exc)
        return self.get_cached_companion_summary()

    async def record(
        self,
        *,
        scene: str,
        call_kind: str = "llm",
        provider_id: str = "",
        model_name: str = "",
        response: Any = None,
        latency_ms: int = 0,
        status: str = "ok",
        error_type: str = "",
        platform: str = "",
        media_key: str = "",
        meta: Mapping[str, Any] | None = None,
        usage_source_override: str = "",
    ) -> None:
        eff_kind = get_scene_call_kind(scene, default=call_kind)
        usage = extract_token_usage(response, call_kind=eff_kind)
        eff_source = str(usage_source_override or "").strip().lower()
        if eff_source in ("reported", "unconfirmed", "non_token"):
            usage.usage_source = eff_source

        model_key, prov_name, mod_name = split_model_identity(provider_id, model_name)
        safe_meta = sanitize_usage_meta(meta)
        rec_fn = getattr(self.store, "record_token_usage", None)
        if not callable(rec_fn):
            return
        await rec_fn(
            scene=str(scene or "").strip() or "unknown",
            call_kind=eff_kind,
            provider_name=prov_name,
            model_name=mod_name,
            model_key=model_key,
            status="error" if str(status or "").strip().lower() == "error" else "ok",
            error_type=str(error_type or "").strip()[:80],
            usage_source=usage.usage_source,
            input_tokens=usage.input_tokens,
            cached_input_tokens=usage.cached_input_tokens,
            cache_write_tokens=usage.cache_write_tokens,
            output_tokens=usage.output_tokens,
            reasoning_tokens=usage.reasoning_tokens,
            total_tokens=usage.total_tokens,
            cache_reported=usage.cache_reported,
            latency_ms=max(0, int(latency_ms or 0)),
            platform=str(platform or "").strip().lower()[:24],
            media_key=str(media_key or "").strip()[:160],
            meta=safe_meta,
            tz_name=self.tz_name,
        )
        await self.refresh_companion_summary()


_ACTIVE_USAGE_RECORDER: TokenUsageRecorder | None = None


def set_active_usage_recorder(recorder: TokenUsageRecorder | None) -> None:
    global _ACTIVE_USAGE_RECORDER
    _ACTIVE_USAGE_RECORDER = recorder


def get_active_usage_recorder() -> TokenUsageRecorder | None:
    return _ACTIVE_USAGE_RECORDER


async def record_llm_call(
    recorder_or_store: Any = None,
    *,
    scene: str,
    call_kind: str = "llm",
    provider_id: str = "",
    model_name: str = "",
    response: Any = None,
    latency_ms: int = 0,
    status: str = "ok",
    error_type: str = "",
    platform: str = "",
    media_key: str = "",
    meta: dict[str, Any] | None = None,
) -> None:
    """Unified fail-open entry point to record any LLM / Decision / STT / Embedding call.

    Resolution order:
    1. `TokenUsageRecorder` passed as `recorder_or_store`
    2. `WatchStore` (exposing `record_token_usage`) passed as `recorder_or_store`
    3. Process-level default `get_active_usage_recorder()`
    4. Safe no-op when uninitialized (e.g., isolated unit tests)
    """
    try:
        target = recorder_or_store
        if target is None:
            target = get_active_usage_recorder()
        if target is None:
            return

        if isinstance(target, TokenUsageRecorder):
            await target.record(
                scene=scene,
                call_kind=call_kind,
                provider_id=provider_id,
                model_name=model_name,
                response=response,
                latency_ms=latency_ms,
                status=status,
                error_type=error_type,
                platform=platform,
                media_key=media_key,
                meta=meta,
            )
            return

        rec_method = getattr(target, "record", None)
        if callable(rec_method) and hasattr(target, "store"):
            await rec_method(
                scene=scene,
                call_kind=call_kind,
                provider_id=provider_id,
                model_name=model_name,
                response=response,
                latency_ms=latency_ms,
                status=status,
                error_type=error_type,
                platform=platform,
                media_key=media_key,
                meta=meta,
            )
            return

        store_method = getattr(target, "record_token_usage", None)
        if callable(store_method):
            temp_rec = TokenUsageRecorder(target)
            await temp_rec.record(
                scene=scene,
                call_kind=call_kind,
                provider_id=provider_id,
                model_name=model_name,
                response=response,
                latency_ms=latency_ms,
                status=status,
                error_type=error_type,
                platform=platform,
                media_key=media_key,
                meta=meta,
            )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.debug("record_llm_call skipped (fail-open, scene=%s): %s", scene, exc)
