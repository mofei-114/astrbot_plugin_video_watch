"""Pure AstrBot `ProviderType.DECISION` client for astrbot_plugin_video_watch.

Directly discovers and invokes AstrBot-configured `DecisionProvider` instances
(e.g., `gemini_decision`, `system_one_decision`) without importing any third-party
plugin bus and without top-level AstrBot >= 4.29 imports so the plugin remains
100% backward-compatible on AstrBot >= 4.27.2 and standalone CI environments.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
import importlib
import inspect
import io
import json
import math
import re
import time
from typing import Any

from astrbot.api import logger

from .models import ALL_DECISION_SCENES, VALID_DECISION_SCENES, WatchConfig
from .usage_tracker import DECISION_SCENE_MAP, record_llm_call

OFF_PROVIDER_SENTINELS: frozenset[str] = frozenset({"__off__", "off", "disabled", "none"})
_PAID_DECISION_TYPES: frozenset[str] = frozenset(
    {"openai_decision", "openai_chat_decision", "anthropic_decision"}
)
_FAST_DECISION_TYPES: frozenset[str] = frozenset(
    {"gemini_decision", "gemini-decision", "system_one_decision", "system_one", "laya", "jev"}
)
_SYSTEM_ONE_DECISION_TYPES: frozenset[str] = frozenset(
    {"system_one_decision", "system_one", "laya", "jev"}
)
_GEMINI_DECISION_TYPES: frozenset[str] = frozenset(
    {"gemini_decision", "gemini-decision"}
)
_SYSTEM_ONE_MAX_QUESTIONS = 16
_GEMINI_DECISION_MAX_QUESTIONS = 128
_SAFE_KEY_RE = re.compile(r"\A[A-Za-z0-9_-]{1,64}\Z")

_DEFAULT_TIMEOUT_S = 12.0
_DEFAULT_MAX_IMAGE_EDGE = 512
_DEFAULT_MAX_IMAGE_LONG_EDGE = 1024
_DEFAULT_MAX_IMAGES = 6
_DEFAULT_IMAGE_RESOLUTION = "low"
_VALID_IMAGE_RESOLUTIONS: frozenset[str] = frozenset(
    {"low", "medium", "high", "ultra_high"}
)
_DEFAULT_BREAKER_FAILURES = 3
_DEFAULT_BREAKER_COOLDOWN_S = 60.0
_FLOAT32_SUM_REL_TOL = 2e-2
_FLOAT32_SUM_ABS_TOL = 2e-2
_SINGLE_ANSWER_SUM_TOL = 1e-2
_SINGLE_ANSWER_CHOICE_MAX_TOL = 1e-2
_SINGLE_ANSWER_HEAD_RE = re.compile(
    r"\binvalid\s+(?:score|choice|boolean)\s+answer\s+for\s+([A-Za-z0-9_.-]+)\s*:",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Portable Question Specs & Normalized Answer Models
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class BooleanQuestionSpec:
    """Portable yes/no decision spec (criteria folded into `instructions`, never passed as kwarg)."""

    instructions: str


@dataclass(frozen=True, slots=True)
class ChoiceQuestionSpec:
    """Portable discrete choice spec (`options` may be a mapping `key -> desc` or sequence of keys)."""

    instructions: str
    options: Mapping[str, str] | Sequence[str]

    def normalized_options(self) -> dict[str, str]:
        if isinstance(self.options, Mapping):
            out: dict[str, str] = {}
            for k, v in self.options.items():
                key = str(k or "").strip()
                if key:
                    out[key] = str(v or key).strip() or key
            return out
        out_seq: dict[str, str] = {}
        for item in self.options:
            key = str(item or "").strip()
            if key and key not in out_seq:
                out_seq[key] = key
        return out_seq


@dataclass(frozen=True, slots=True)
class ScoreQuestionSpec:
    """Portable ordered-scale score spec (`2 <= len(criteria) <= 10` for full cross-provider portability)."""

    instructions: str
    criteria: tuple[str, ...]

    def __init__(self, instructions: str, criteria: Sequence[str]) -> None:
        cleaned = tuple(str(c or "").strip() for c in criteria if str(c or "").strip())
        if len(cleaned) < 2 or len(cleaned) > 10:
            raise ValueError(
                f"ScoreQuestionSpec requires 2..10 criteria entries (got {len(cleaned)})"
            )
        object.__setattr__(self, "instructions", str(instructions or "").strip())
        object.__setattr__(self, "criteria", cleaned)


QuestionSpec = BooleanQuestionSpec | ChoiceQuestionSpec | ScoreQuestionSpec


def score_to_1_10(raw_score: float, *, num_levels: int = 10) -> float:
    """Map an expected 0..(num_levels-1) DecisionScoreAnswer value cleanly to 1.0..10.0 (0.1 step)."""
    if not math.isfinite(float(raw_score)):
        return 5.5
    levels = max(2, min(10, int(num_levels)))
    clamped = max(0.0, min(float(levels - 1), float(raw_score)))
    if levels == 10:
        return round(1.0 + clamped, 1)
    scaled = 1.0 + (clamped / float(levels - 1)) * 9.0
    return round(max(1.0, min(10.0, scaled)), 1)


@dataclass(frozen=True, slots=True)
class NormalizedAnswer:
    """Normalized provider-independent decision answer for a single question key."""

    kind: str  # "boolean" | "choice" | "score"
    probability: float | None = None
    choice: str | None = None
    probabilities: dict[str, float] = field(default_factory=dict)
    score: float | None = None
    num_levels: int = 0
    confidence: float | None = None


@dataclass(slots=True)
class DecisionBatchResult:
    """Aggregated result from a single batched `AstrBotDecisionClient.ask_batch` call."""

    provider_id: str
    provider_type: str
    supports_multimodal: bool
    used_images: bool
    answers: dict[str, NormalizedAnswer] = field(default_factory=dict)
    recovered_from_float32: bool = False
    latency_ms: float = 0.0

    def bool_prob(self, key: str, default: float | None = None) -> float | None:
        ans = self.answers.get(key)
        if ans is None or ans.probability is None or not math.isfinite(ans.probability):
            return default
        return max(0.0, min(1.0, float(ans.probability)))

    def bool_val(
        self,
        key: str,
        *,
        threshold: float = 0.5,
        default: bool | None = None,
    ) -> bool | None:
        prob = self.bool_prob(key)
        if prob is None:
            return default
        return prob >= float(threshold)

    def choice(self, key: str, default: str | None = None) -> str | None:
        ans = self.answers.get(key)
        if ans is None or not ans.choice:
            return default
        return ans.choice

    def choice_probs(self, key: str) -> dict[str, float]:
        ans = self.answers.get(key)
        if ans is None or not ans.probabilities:
            return {}
        return dict(ans.probabilities)

    def score_raw(self, key: str, default: float | None = None) -> float | None:
        ans = self.answers.get(key)
        if ans is None or ans.score is None or not math.isfinite(ans.score):
            return default
        return float(ans.score)

    def score_1_to_10(self, key: str, default: float | None = None) -> float | None:
        ans = self.answers.get(key)
        if ans is None or ans.score is None or not math.isfinite(ans.score):
            return default
        return score_to_1_10(ans.score, num_levels=ans.num_levels or 10)


# ---------------------------------------------------------------------------
# Lazy AstrBot Runtime Type Discovery (Zero Top-Level >=4.29 Imports)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class DecisionRuntimeTypes:
    """Host AstrBot `Decision*` classes loaded dynamically at runtime."""

    DecisionBooleanQuestion: Any
    DecisionChoiceQuestion: Any
    DecisionScoreQuestion: Any
    DecisionProvider: Any
    DecisionError: type[BaseException]
    ProviderType: Any = None


def load_decision_runtime_types() -> DecisionRuntimeTypes | None:
    """Lazily resolve host AstrBot `Decision*` classes; return None on AstrBot < 4.29 or bare CI."""
    api_mod: Any = None
    ent_mod: Any = None
    prov_mod: Any = None
    try:
        api_mod = importlib.import_module("astrbot.api.provider")
    except Exception:
        api_mod = None
    try:
        ent_mod = importlib.import_module("astrbot.core.provider.entities")
    except Exception:
        ent_mod = None
    try:
        prov_mod = importlib.import_module("astrbot.core.provider.provider")
    except Exception:
        prov_mod = None

    def _pick(name: str) -> Any:
        for mod in (api_mod, ent_mod, prov_mod):
            if mod is None:
                continue
            val = getattr(mod, name, None)
            if val is not None:
                return val
        return None

    bool_q = _pick("DecisionBooleanQuestion")
    choice_q = _pick("DecisionChoiceQuestion")
    score_q = _pick("DecisionScoreQuestion")
    dec_prov = _pick("DecisionProvider")
    dec_err = _pick("DecisionError")
    ptype_enum = _pick("ProviderType")

    if not all((bool_q, choice_q, score_q, dec_prov)):
        return None
    err_cls: type[BaseException] = (
        dec_err if isinstance(dec_err, type) and issubclass(dec_err, BaseException) else RuntimeError
    )
    return DecisionRuntimeTypes(
        DecisionBooleanQuestion=bool_q,
        DecisionChoiceQuestion=choice_q,
        DecisionScoreQuestion=score_q,
        DecisionProvider=dec_prov,
        DecisionError=err_cls,
        ProviderType=ptype_enum,
    )


# ---------------------------------------------------------------------------
# Silent Read-Only AstrBot Decision Provider Catalog & Resolution
# ---------------------------------------------------------------------------


def _provider_meta_and_cfg(prov: Any) -> tuple[Any, Mapping[str, Any]]:
    meta = None
    meta_fn = getattr(prov, "meta", None)
    if callable(meta_fn):
        try:
            meta = meta_fn()
        except Exception:
            meta = None
    p_cfg = getattr(prov, "provider_config", None)
    return meta, (p_cfg if isinstance(p_cfg, Mapping) else {})


def extract_decision_provider_id(prov: Any) -> str:
    if prov is None:
        return ""
    meta, p_cfg = _provider_meta_and_cfg(prov)
    return str(
        getattr(meta, "id", "")
        or getattr(prov, "id", "")
        or p_cfg.get("id")
        or ""
    ).strip()


def extract_decision_provider_type(prov: Any) -> str:
    if prov is None:
        return ""
    meta, p_cfg = _provider_meta_and_cfg(prov)
    return str(
        getattr(meta, "type", "")
        or p_cfg.get("type")
        or getattr(prov, "provider_type_name", "")
        or ""
    ).strip()


def extract_decision_provider_model(prov: Any) -> str:
    if prov is None:
        return ""
    meta, p_cfg = _provider_meta_and_cfg(prov)
    get_model = getattr(prov, "get_model", None)
    model_val = ""
    if callable(get_model):
        try:
            model_val = str(get_model() or "").strip()
        except Exception:
            model_val = ""
    return str(
        model_val
        or getattr(prov, "model", "")
        or getattr(prov, "model_name", "")
        or p_cfg.get("model")
        or getattr(meta, "model", "")
        or ""
    ).strip()


def provider_supports_multimodal(prov: Any) -> bool:
    """Detect whether a DecisionProvider instance natively accepts inline images."""
    if prov is None:
        return False
    for attr in ("supports_multimodal", "supports_images"):
        val = getattr(prov, attr, None)
        if isinstance(val, bool):
            if val:
                return True
            if attr == "supports_multimodal":
                return False
    p_cfg = getattr(prov, "provider_config", None)
    if isinstance(p_cfg, Mapping) and "supports_multimodal" in p_cfg:
        return bool(p_cfg.get("supports_multimodal"))
    return False


def is_paid_decision_provider(prov: Any) -> bool:
    """Return True for token-billed LLM-wrapper decision providers (e.g. `openai_decision`)."""
    ptype = extract_decision_provider_type(prov).lower()
    cls_name = type(prov).__name__.lower()
    if ptype in _FAST_DECISION_TYPES:
        return False
    if ptype in _PAID_DECISION_TYPES:
        return True
    if "openai" in ptype or "openai" in cls_name:
        return True
    return False


def is_fast_decision_provider(prov: Any) -> bool:
    """Return True for dedicated 0-output-token decision providers (`gemini_decision` / `system_one`)."""
    if prov is None or is_paid_decision_provider(prov):
        return False
    if is_gemini_decision_provider(prov):
        return True
    ptype = extract_decision_provider_type(prov).lower()
    cls_name = type(prov).__name__.lower()
    if ptype in _FAST_DECISION_TYPES:
        return True
    return any(
        tok in ptype or tok in cls_name
        for tok in ("gemini_decision", "gemini-decision", "system_one", "laya", "jev")
    )


def _is_system_one_provider(prov: Any, ptype: str = "") -> bool:
    """Return True when the provider uses the SystemOne / JEV endpoint (max 16 questions/request)."""
    pt = str(ptype or extract_decision_provider_type(prov) or "").strip().lower()
    cls_name = type(prov).__name__.lower() if prov is not None else ""
    if pt in _SYSTEM_ONE_DECISION_TYPES:
        return True
    return any(
        tok in pt or tok in cls_name
        for tok in ("system_one", "systemone", "laya", "jev")
    )


def is_gemini_decision_provider(prov: Any, ptype: str = "") -> bool:
    """Return True when the provider targets Google's Gemini Decision API (`gemini_decision`)."""
    if prov is None and not ptype:
        return False
    if prov is not None and is_paid_decision_provider(prov):
        return False
    if _is_system_one_provider(prov, ptype):
        return False
    pt = str(ptype or extract_decision_provider_type(prov) or "").strip().lower()
    cls_name = type(prov).__name__.lower() if prov is not None else ""
    model_name = extract_decision_provider_model(prov).lower() if prov is not None else ""
    if pt in _GEMINI_DECISION_TYPES:
        return True
    return any(
        tok in pt or tok in cls_name or tok in model_name
        for tok in ("gemini_decision", "gemini-decision")
    )


def _resolve_provider_max_questions(prov: Any) -> int | None:
    """Read an optional positive `max_questions` limit advertised by a DecisionProvider."""
    if prov is None:
        return None
    val = getattr(prov, "max_questions", None)
    if isinstance(val, int) and not isinstance(val, bool) and val > 0:
        return val
    p_cfg = getattr(prov, "provider_config", None)
    if isinstance(p_cfg, Mapping):
        cfg_val = p_cfg.get("max_questions")
        if isinstance(cfg_val, int) and not isinstance(cfg_val, bool) and cfg_val > 0:
            return cfg_val
    return None


def _resolve_max_chunk(prov: Any, ptype: str = "", total_questions: int = 0) -> int:
    """Resolve the safe per-request question chunk cap for `prov`."""
    if _is_system_one_provider(prov, ptype):
        return _SYSTEM_ONE_MAX_QUESTIONS
    if is_gemini_decision_provider(prov, ptype):
        advertised = _resolve_provider_max_questions(prov)
        if advertised is not None:
            return min(advertised, _GEMINI_DECISION_MAX_QUESTIONS)
        return _GEMINI_DECISION_MAX_QUESTIONS
    advertised = _resolve_provider_max_questions(prov)
    if advertised is not None:
        return advertised
    return max(1, int(total_questions))


def _normalize_image_resolution(resolution: str | None) -> str:
    """Normalize Google `DecisionInputContent` image resolution (`low` default = 256 tok/img)."""
    cleaned = str(resolution or _DEFAULT_IMAGE_RESOLUTION).strip().lower()
    if cleaned in _VALID_IMAGE_RESOLUTIONS:
        return cleaned
    return _DEFAULT_IMAGE_RESOLUTION


def _inspect_ask_kwargs(fn: Callable[..., Any]) -> dict[str, bool]:
    """Inspect supported optional kwargs on `DecisionService.ask` / `DecisionProvider.ask`."""
    flags = {
        "request_max_retries": False,
        "images": False,
        "image_resolution": False,
        "provider_id": False,
    }
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return flags
    params = sig.parameters
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    flags["request_max_retries"] = "request_max_retries" in params or has_var_kw
    flags["images"] = "images" in params
    flags["image_resolution"] = "image_resolution" in params
    flags["provider_id"] = "provider_id" in params
    return flags


def format_decision_display_label(provider_type: str, provider_id: str) -> str:
    """Format decision provider label following AstrBot `<type>/<id>` channel convention."""
    ptype = str(provider_type or "").strip()
    pid = str(provider_id or "").strip()
    if ptype and pid and ptype != pid:
        return f"{ptype}/{pid}"
    return pid or ptype


def _is_decision_provider_instance(
    prov: Any,
    *,
    runtime_types: DecisionRuntimeTypes | None,
) -> bool:
    if prov is None or not callable(getattr(prov, "ask", None)):
        return False
    if runtime_types is not None:
        try:
            if isinstance(prov, runtime_types.DecisionProvider):
                return True
        except TypeError:
            pass
    meta, p_cfg = _provider_meta_and_cfg(prov)
    raw_pt = getattr(meta, "provider_type", None) or p_cfg.get("provider_type") or ""
    pt_str = str(getattr(raw_pt, "value", raw_pt) or "").strip().lower()
    if pt_str == "decision":
        return True
    ptype = extract_decision_provider_type(prov).lower()
    if ptype.endswith("_decision") or ptype in _FAST_DECISION_TYPES:
        return True
    return False


def inspect_decision_providers(
    context: Any,
    *,
    configured_provider_id: str = "",
    runtime_types: DecisionRuntimeTypes | None = None,
    extra_providers: Sequence[Any] = (),
) -> dict[str, Any]:
    """Silently inspect AstrBot's `ProviderType.DECISION` catalog without triggering core warnings.

    NEVER calls synchronous `context.get_provider_by_id()`.
    """
    rtypes = runtime_types if runtime_types is not None else load_decision_runtime_types()
    pm = getattr(context, "provider_manager", None) if context is not None else None
    has_decision_attr = bool(
        (context is not None and getattr(context, "decision", None) is not None)
        or (pm is not None and hasattr(pm, "decision_provider_insts"))
        or bool(extra_providers)
    )
    decision_supported = bool(rtypes is not None or has_decision_attr)

    raw_providers: list[Any] = []
    if extra_providers:
        raw_providers.extend(p for p in extra_providers if p is not None)

    if context is not None:
        get_all_dec = getattr(context, "get_all_decision_providers", None)
        if callable(get_all_dec):
            try:
                res = get_all_dec()
                if isinstance(res, (list, tuple)):
                    raw_providers.extend(res)
            except Exception as exc:
                logger.debug("get_all_decision_providers skipped: %s", exc)

    if pm is not None:
        pm_insts = getattr(pm, "decision_provider_insts", None)
        if isinstance(pm_insts, (list, tuple)):
            raw_providers.extend(pm_insts)

    active_inst = getattr(pm, "curr_decision_provider_inst", None) if pm is not None else None
    active_id = extract_decision_provider_id(active_inst)
    if not active_id and pm is not None:
        active_id = str(getattr(pm, "curr_decision_provider_id", "") or "").strip()
    if active_inst is not None:
        raw_providers.append(active_inst)

    # Deduplicated catalog preserving discovery order
    inst_by_id: dict[str, Any] = {}
    items: list[dict[str, Any]] = []
    for prov in raw_providers:
        if prov is None:
            continue
        pid = extract_decision_provider_id(prov)
        if not pid or pid in inst_by_id:
            continue
        if not _is_decision_provider_instance(prov, runtime_types=rtypes):
            continue
        inst_by_id[pid] = prov
        ptype = extract_decision_provider_type(prov)
        model_name = extract_decision_provider_model(prov)
        multimodal = provider_supports_multimodal(prov)
        fast = is_fast_decision_provider(prov)
        items.append(
            {
                "id": pid,
                "model": model_name,
                "type": ptype,
                "provider_type": "decision",
                "display_label": format_decision_display_label(ptype, pid),
                "is_active": bool(active_id and pid == active_id),
                "supports_multimodal": multimodal,
                "is_fast": fast,
            }
        )

    if not active_id and items:
        active_id = items[0]["id"]
        items[0]["is_active"] = True

    configured = str(configured_provider_id or "").strip()
    configured_low = configured.lower()

    effective_id = ""
    effective_inst: Any = None

    if configured_low in OFF_PROVIDER_SENTINELS:
        effective_id = ""
        effective_inst = None
    elif configured:
        # Explicit ID: match discovered decision_provider_insts or silent pm.inst_map lookup
        cand = inst_by_id.get(configured)
        if cand is None and pm is not None:
            inst_map = getattr(pm, "inst_map", None)
            if isinstance(inst_map, Mapping):
                maybe = inst_map.get(configured)
                if _is_decision_provider_instance(maybe, runtime_types=rtypes):
                    cand = maybe
                    inst_by_id[configured] = cand
                    ptype = extract_decision_provider_type(cand)
                    items.append(
                        {
                            "id": configured,
                            "model": extract_decision_provider_model(cand),
                            "type": ptype,
                            "provider_type": "decision",
                            "display_label": format_decision_display_label(ptype, configured),
                            "is_active": bool(active_id and configured == active_id),
                            "supports_multimodal": provider_supports_multimodal(cand),
                            "is_fast": is_fast_decision_provider(cand),
                        }
                    )
        if cand is not None:
            effective_id = configured
            effective_inst = cand
    else:
        # Auto-follow host default: prefer non-paid curr_decision_provider_inst;
        # if default is paid (openai_decision), prefer fast non-paid source first;
        # otherwise first available non-paid decision provider.
        curr = inst_by_id.get(active_id) if active_id else None
        if curr is not None and not is_paid_decision_provider(curr):
            effective_id = active_id
            effective_inst = curr
        else:
            fast_cands = [
                it["id"]
                for it in items
                if it["is_fast"] and not is_paid_decision_provider(inst_by_id[it["id"]])
            ]
            non_paid_cands = [
                it["id"]
                for it in items
                if not is_paid_decision_provider(inst_by_id[it["id"]])
            ]
            chosen = fast_cands[0] if fast_cands else (non_paid_cands[0] if non_paid_cands else "")
            if chosen:
                effective_id = chosen
                effective_inst = inst_by_id[chosen]

    effective_item = next((it for it in items if it["id"] == effective_id), None)
    effective_label = effective_item["display_label"] if effective_item is not None else ""
    effective_supports_multimodal = (
        bool(effective_item["supports_multimodal"]) if effective_item is not None else False
    )

    return {
        "decision_supported": decision_supported,
        "decision_providers": items,
        "active_decision_provider_id": active_id,
        "configured_decision_provider_id": configured,
        "effective_decision_provider_id": effective_id,
        "effective_decision_provider_label": effective_label,
        "effective_decision_supports_multimodal": effective_supports_multimodal,
        "effective_provider_inst": effective_inst,
        "available": bool(effective_id and effective_inst is not None),
    }


# ---------------------------------------------------------------------------
# Multimodal Image Scaling (In-Memory Pillow, Zero Temp Files)
# ---------------------------------------------------------------------------


def _encode_scaled_images(
    images: Sequence[bytes | tuple[str, bytes]],
    *,
    max_short_edge: int = _DEFAULT_MAX_IMAGE_EDGE,
    max_long_edge: int = _DEFAULT_MAX_IMAGE_LONG_EDGE,
    max_images: int = _DEFAULT_MAX_IMAGES,
) -> list[tuple[str, str]]:
    """Resize raw image bytes so short edge <= 512px via Pillow and return `(mime, base64)` pairs."""
    if not images:
        return []
    try:
        from PIL import Image  # type: ignore[import-not-found]
    except Exception:
        Image = None  # type: ignore[assignment]

    encoded: list[tuple[str, str]] = []
    for raw_item in list(images)[: max(1, int(max_images))]:
        mime_hint = ""
        if isinstance(raw_item, tuple) and len(raw_item) == 2:
            mime_hint = str(raw_item[0] or "").strip().lower()
            raw_bytes = raw_item[1]
        else:
            raw_bytes = raw_item
        if not isinstance(raw_bytes, (bytes, bytearray)) or not raw_bytes:
            continue
        blob = bytes(raw_bytes)

        if Image is not None:
            try:
                with Image.open(io.BytesIO(blob)) as im:
                    im.load()
                    w, h = im.size
                    if w <= 0 or h <= 0:
                        continue
                    short_edge = min(w, h)
                    long_edge = max(w, h)
                    scale = 1.0
                    if short_edge > max_short_edge:
                        scale = min(scale, float(max_short_edge) / float(short_edge))
                    if long_edge * scale > max_long_edge:
                        scale = min(scale, float(max_long_edge) / float(long_edge))
                    if scale < 1.0:
                        new_w = max(1, int(round(w * scale)))
                        new_h = max(1, int(round(h * scale)))
                        resample = getattr(getattr(Image, "Resampling", Image), "LANCZOS", 1)
                        im = im.resize((new_w, new_h), resample)
                    has_alpha = im.mode in ("RGBA", "LA") or (
                        im.mode == "P" and "transparency" in im.info
                    )
                    buf = io.BytesIO()
                    if has_alpha or mime_hint == "image/png":
                        if im.mode not in ("RGB", "RGBA"):
                            im = im.convert("RGBA" if has_alpha else "RGB")
                        im.save(buf, format="PNG", optimize=True)
                        out_mime = "image/png"
                    else:
                        if im.mode != "RGB":
                            im = im.convert("RGB")
                        im.save(buf, format="JPEG", quality=82, optimize=True)
                        out_mime = "image/jpeg"
                    out_bytes = buf.getvalue()
                encoded.append((out_mime, base64.b64encode(out_bytes).decode("ascii")))
                continue
            except Exception as exc:
                logger.debug("Decision image Pillow resize skipped: %s", exc)
                continue

        # Fallback if Pillow unavailable (only allow standard raster mimes)
        fallback_mime = mime_hint if mime_hint in ("image/jpeg", "image/png", "image/webp") else "image/jpeg"
        encoded.append((fallback_mime, base64.b64encode(blob).decode("ascii")))
    return encoded


# ---------------------------------------------------------------------------
# Float32 Softmax Recovery & Answer Normalization
# ---------------------------------------------------------------------------


def _extract_embedded_json_objects(text: str) -> list[dict[str, Any]]:
    """Scan a `DecisionError` message for embedded JSON objects using `JSONDecoder.raw_decode`."""
    raw = str(text or "")
    if "{" not in raw:
        return []
    decoder = json.JSONDecoder()
    found: list[dict[str, Any]] = []
    pos = 0
    n = len(raw)
    while pos < n:
        idx = raw.find("{", pos)
        if idx < 0:
            break
        try:
            obj, end = decoder.raw_decode(raw, idx)
            if isinstance(obj, dict):
                found.append(obj)
            pos = max(idx + 1, end)
        except json.JSONDecodeError:
            pos = idx + 1
    return found


def _coerce_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        f = float(val)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _normalize_probability_map(raw_probs: Mapping[str, Any]) -> dict[str, float] | None:
    probs: dict[str, float] = {}
    total = 0.0
    for k, v in raw_probs.items():
        fv = _coerce_float(v)
        if fv is None or fv < -1e-4 or fv > 1.0 + 1e-4:
            return None
        clamped = max(0.0, min(1.0, fv))
        probs[str(k)] = clamped
        total += clamped
    if not probs:
        return None
    if not math.isclose(total, 1.0, rel_tol=_FLOAT32_SUM_REL_TOL, abs_tol=_FLOAT32_SUM_ABS_TOL):
        return None
    if total > 0.0:
        probs = {k: v / total for k, v in probs.items()}
    return probs


def _parse_single_host_raw_answer(
    raw_answer: Mapping[str, Any],
    *,
    spec: QuestionSpec,
    option_restore: Mapping[str, str],
) -> NormalizedAnswer | None:
    """Strictly validate and recover a single AstrBot `raw_answer` dict from `DecisionError`.

    Requires complete keys/legend matching the question spec and tight float32 drift tolerance
    (`<= 1e-2`), refusing truncated, mismatched, or out-of-tolerance payloads.
    """
    if not isinstance(raw_answer, Mapping):
        return None

    if isinstance(spec, ChoiceQuestionSpec):
        raw_choice = raw_answer.get("choice")
        raw_probs = raw_answer.get("probabilities")
        if not isinstance(raw_choice, str) or not isinstance(raw_probs, Mapping):
            return None
        expected_safe_keys = (
            set(option_restore.keys())
            if option_restore
            else set(spec.normalized_options().keys())
        )
        if not expected_safe_keys:
            return None
        actual_keys = {str(k) for k in raw_probs.keys()}
        if actual_keys != expected_safe_keys or raw_choice not in expected_safe_keys:
            return None
        conf_raw = raw_answer.get("confidence")
        conf: float | None = None
        if conf_raw is not None:
            conf = _coerce_float(conf_raw)
            if conf is None or conf < -1e-4 or conf > 1.0 + 1e-4:
                return None
            conf = max(0.0, min(1.0, conf))

        clamped_probs: dict[str, float] = {}
        total = 0.0
        for k, v in raw_probs.items():
            fv = _coerce_float(v)
            if fv is None or fv < -1e-4 or fv > 1.0 + 1e-4:
                return None
            cv = max(0.0, min(1.0, fv))
            clamped_probs[str(k)] = cv
            total += cv
        if total <= 0.0 or abs(total - 1.0) > _SINGLE_ANSWER_SUM_TOL:
            return None
        max_p = max(clamped_probs.values())
        if abs(clamped_probs[raw_choice] - max_p) > _SINGLE_ANSWER_CHOICE_MAX_TOL:
            return None

        restored: dict[str, float] = {
            option_restore.get(sk, sk): pv / total for sk, pv in clamped_probs.items()
        }
        restored_choice = option_restore.get(raw_choice, raw_choice)
        return NormalizedAnswer(
            kind="choice",
            choice=restored_choice,
            probability=restored[restored_choice],
            probabilities=restored,
            confidence=conf,
        )

    if isinstance(spec, ScoreQuestionSpec):
        raw_score = raw_answer.get("score")
        raw_probs = raw_answer.get("probabilities")
        raw_legend = raw_answer.get("legend")
        if not isinstance(raw_probs, Mapping) or not isinstance(raw_legend, Mapping):
            return None
        expected_legend = {str(i): str(level) for i, level in enumerate(spec.criteria)}
        if not expected_legend:
            return None
        if {str(k): str(v) for k, v in raw_legend.items()} != expected_legend:
            return None
        if {str(k) for k in raw_probs.keys()} != set(expected_legend.keys()):
            return None
        score_val = _coerce_float(raw_score)
        max_idx = float(len(spec.criteria) - 1)
        if score_val is None or score_val < -_SINGLE_ANSWER_SUM_TOL or score_val > max_idx + _SINGLE_ANSWER_SUM_TOL:
            return None
        conf_raw = raw_answer.get("confidence")
        conf: float | None = None
        if conf_raw is not None:
            conf = _coerce_float(conf_raw)
            if conf is None or conf < -1e-4 or conf > 1.0 + 1e-4:
                return None
            conf = max(0.0, min(1.0, conf))

        clamped_probs = {}
        total = 0.0
        for k, v in raw_probs.items():
            fv = _coerce_float(v)
            if fv is None or fv < -1e-4 or fv > 1.0 + 1e-4:
                return None
            cv = max(0.0, min(1.0, fv))
            clamped_probs[str(k)] = cv
            total += cv
        if total <= 0.0 or abs(total - 1.0) > _SINGLE_ANSWER_SUM_TOL:
            return None
        norm_probs = {k: v / total for k, v in clamped_probs.items()}
        return NormalizedAnswer(
            kind="score",
            score=max(0.0, min(max_idx, score_val)),
            probabilities=norm_probs,
            num_levels=len(spec.criteria),
            confidence=conf,
        )

    if isinstance(spec, BooleanQuestionSpec):
        if "noul" not in raw_answer:
            return None
        prob = _coerce_float(raw_answer.get("noul"))
        if prob is None or prob < -_SINGLE_ANSWER_SUM_TOL or prob > 1.0 + _SINGLE_ANSWER_SUM_TOL:
            return None
        return NormalizedAnswer(kind="boolean", probability=max(0.0, min(1.0, prob)))

    return None


def _looks_like_single_host_raw_answer(obj: Mapping[str, Any]) -> bool:
    if not isinstance(obj, Mapping) or not obj:
        return False
    if "choice" in obj and "probabilities" in obj:
        return True
    if "score" in obj and "probabilities" in obj and "legend" in obj:
        return True
    if "noul" in obj:
        return True
    return False


def _recover_answers_from_error(
    exc: BaseException,
    *,
    safe_q_to_orig: Mapping[str, str],
    spec_by_orig: Mapping[str, QuestionSpec],
    choice_safe_to_orig: Mapping[str, Mapping[str, str]],
) -> dict[str, NormalizedAnswer] | None:
    """Zero-cost recovery of valid float32-drifted answers embedded inside `DecisionError` text."""
    err_text = str(exc)
    objs = _extract_embedded_json_objects(err_text)
    if not objs:
        return None

    candidate_maps: list[Mapping[str, Any]] = []
    for obj in objs:
        inner = obj.get("answers")
        if isinstance(inner, Mapping):
            candidate_maps.append(inner)
        candidate_maps.append(obj)

    for cmap in candidate_maps:
        recovered: dict[str, NormalizedAnswer] = {}
        for safe_k, orig_k in safe_q_to_orig.items():
            raw_entry = cmap.get(safe_k)
            if raw_entry is None and orig_k in cmap:
                raw_entry = cmap.get(orig_k)
            if raw_entry is None:
                continue
            spec = spec_by_orig[orig_k]
            parsed = _parse_raw_json_answer(
                raw_entry,
                spec=spec,
                option_restore=choice_safe_to_orig.get(orig_k, {}),
            )
            if parsed is not None:
                recovered[orig_k] = parsed
        if recovered:
            return recovered

    # Host AstrBot `system_one_decision_source.py` single-question `raw_answer` format:
    # "System One endpoint returned an invalid <kind> answer for <head>: {raw_answer}"
    head_match = _SINGLE_ANSWER_HEAD_RE.search(err_text)
    target_orig: str | None = None
    candidate_single_objs: list[dict[str, Any]] = []

    if head_match is not None:
        head_key = head_match.group(1).strip()
        if head_key in safe_q_to_orig:
            target_orig = safe_q_to_orig[head_key]
        else:
            orig_matches = [ok for ok in safe_q_to_orig.values() if ok == head_key]
            if len(orig_matches) == 1:
                target_orig = orig_matches[0]
        if target_orig is None:
            return None
        candidate_single_objs = _extract_embedded_json_objects(err_text[head_match.end() :])
    elif len(safe_q_to_orig) == 1:
        target_orig = next(iter(safe_q_to_orig.values()))
        candidate_single_objs = objs
    else:
        return None

    spec = spec_by_orig.get(target_orig)
    if spec is None:
        return None
    for obj in candidate_single_objs:
        if not _looks_like_single_host_raw_answer(obj):
            continue
        parsed = _parse_single_host_raw_answer(
            obj,
            spec=spec,
            option_restore=choice_safe_to_orig.get(target_orig, {}),
        )
        if parsed is not None:
            return {target_orig: parsed}
    return None


def _parse_raw_json_answer(
    entry: Any,
    *,
    spec: QuestionSpec,
    option_restore: Mapping[str, str],
) -> NormalizedAnswer | None:
    if isinstance(spec, BooleanQuestionSpec):
        prob: float | None = None
        if isinstance(entry, Mapping):
            for k in ("noul", "probability", "yes", "true", "prob"):
                prob = _coerce_float(entry.get(k))
                if prob is not None:
                    break
        else:
            prob = _coerce_float(entry)
        if prob is None or prob < -1e-4 or prob > 1.0 + 1e-4:
            return None
        return NormalizedAnswer(kind="boolean", probability=max(0.0, min(1.0, prob)))

    if isinstance(spec, ChoiceQuestionSpec):
        if not isinstance(entry, Mapping):
            return None
        raw_probs = entry.get("probabilities") or entry.get("choice") or entry.get("probs")
        if not isinstance(raw_probs, Mapping):
            # Some raw SystemOne payloads return `{opt_key: float, ...}` directly
            if all(_coerce_float(v) is not None for v in entry.values()) and len(entry) >= 2:
                raw_probs = entry
            else:
                return None
        probs = _normalize_probability_map(raw_probs)
        if not probs:
            return None
        restored: dict[str, float] = {}
        for sk, pv in probs.items():
            restored[option_restore.get(sk, sk)] = pv
        best_opt, best_p = max(restored.items(), key=lambda kv: kv[1])
        conf = _coerce_float(entry.get("confidence"))
        return NormalizedAnswer(
            kind="choice",
            choice=best_opt,
            probability=best_p,
            probabilities=restored,
            confidence=conf,
        )

    if isinstance(spec, ScoreQuestionSpec):
        num_levels = len(spec.criteria)
        if not isinstance(entry, Mapping):
            sv = _coerce_float(entry)
            if sv is None:
                return None
            return NormalizedAnswer(kind="score", score=sv, num_levels=num_levels)
        raw_probs = entry.get("probabilities") or entry.get("probs")
        if raw_probs is None and isinstance(entry.get("score"), Mapping):
            raw_probs = entry.get("score")
        if (
            raw_probs is None
            and len(entry) >= 2
            and all(str(k).isdigit() and _coerce_float(v) is not None for k, v in entry.items())
        ):
            raw_probs = entry
        probs_map: dict[str, float] = {}
        score_val = _coerce_float(entry.get("score"))
        if isinstance(raw_probs, Mapping):
            norm_p = _normalize_probability_map(raw_probs)
            if norm_p:
                probs_map = norm_p
                if score_val is None:
                    expected = 0.0
                    valid_idx = True
                    for k, pv in norm_p.items():
                        try:
                            expected += float(int(str(k))) * pv
                        except ValueError:
                            valid_idx = False
                            break
                    if valid_idx:
                        score_val = expected
        if score_val is None:
            return None
        conf = _coerce_float(entry.get("confidence"))
        return NormalizedAnswer(
            kind="score",
            score=score_val,
            probabilities=probs_map,
            num_levels=num_levels,
            confidence=conf,
        )

    return None


def _normalize_host_answer(
    ans: Any,
    *,
    spec: QuestionSpec,
    option_restore: Mapping[str, str],
) -> NormalizedAnswer | None:
    """Convert a host AstrBot `DecisionAnswer` (or dict stub) into a `NormalizedAnswer`."""
    if ans is None:
        return None
    if isinstance(ans, Mapping):
        return _parse_raw_json_answer(ans, spec=spec, option_restore=option_restore)

    if isinstance(spec, BooleanQuestionSpec):
        prob = _coerce_float(getattr(ans, "probability", None))
        if prob is None:
            return None
        return NormalizedAnswer(kind="boolean", probability=max(0.0, min(1.0, prob)))

    if isinstance(spec, ChoiceQuestionSpec):
        raw_choice = str(getattr(ans, "choice", "") or "").strip()
        raw_probs = getattr(ans, "probabilities", None)
        restored: dict[str, float] = {}
        if isinstance(raw_probs, Mapping):
            for k, v in raw_probs.items():
                fv = _coerce_float(v)
                if fv is not None:
                    restored[option_restore.get(str(k), str(k))] = max(0.0, min(1.0, fv))
        choice_key = option_restore.get(raw_choice, raw_choice)
        prob = _coerce_float(getattr(ans, "probability", None))
        if not choice_key and restored:
            choice_key, prob = max(restored.items(), key=lambda kv: kv[1])
        if not choice_key:
            return None
        return NormalizedAnswer(
            kind="choice",
            choice=choice_key,
            probability=prob,
            probabilities=restored,
            confidence=_coerce_float(getattr(ans, "confidence", None)),
        )

    if isinstance(spec, ScoreQuestionSpec):
        num_levels = len(spec.criteria)
        score_val = _coerce_float(getattr(ans, "score", None))
        raw_probs = getattr(ans, "probabilities", None)
        probs_map: dict[str, float] = {}
        if isinstance(raw_probs, Mapping):
            for k, v in raw_probs.items():
                fv = _coerce_float(v)
                if fv is not None:
                    probs_map[str(k)] = max(0.0, min(1.0, fv))
        if score_val is None:
            return None
        return NormalizedAnswer(
            kind="score",
            score=score_val,
            probabilities=probs_map,
            num_levels=num_levels,
            confidence=_coerce_float(getattr(ans, "confidence", None)),
        )

    return None


# ---------------------------------------------------------------------------
# Lightweight 3-State Circuit Breaker
# ---------------------------------------------------------------------------


class _DecisionCircuitBreaker:
    """Lightweight 3-state (`closed` -> `open` -> `half_open`) in-memory circuit breaker."""

    def __init__(
        self,
        *,
        failure_threshold: int = _DEFAULT_BREAKER_FAILURES,
        cooldown_s: float = _DEFAULT_BREAKER_COOLDOWN_S,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.failure_threshold = max(1, int(failure_threshold))
        self.cooldown_s = max(1.0, float(cooldown_s))
        self._clock = clock or time.monotonic
        self._state: str = "closed"
        self._consecutive_failures: int = 0
        self._open_until: float = 0.0
        self._probe_in_flight: bool = False

    @property
    def state(self) -> str:
        if self._state == "open" and self._clock() >= self._open_until:
            return "half_open"
        return self._state

    def try_acquire(self) -> tuple[bool, bool]:
        """Return `(allowed, is_half_open_probe)`."""
        now = self._clock()
        if self._state == "closed":
            return True, False
        if self._state == "open":
            if now < self._open_until:
                return False, False
            self._state = "half_open"
            self._probe_in_flight = True
            return True, True
        # half_open: allow strictly one concurrent probe
        if self._probe_in_flight:
            return False, False
        self._probe_in_flight = True
        return True, True

    def record_success(self) -> None:
        self._state = "closed"
        self._consecutive_failures = 0
        self._open_until = 0.0
        self._probe_in_flight = False

    def record_failure(self) -> None:
        now = self._clock()
        if self._state == "half_open":
            self._probe_in_flight = False
            self._state = "open"
            self._open_until = now + self.cooldown_s
            return
        self._consecutive_failures += 1
        if self._consecutive_failures >= self.failure_threshold:
            self._state = "open"
            self._open_until = now + self.cooldown_s

    def release_cancelled(self, *, was_probe: bool) -> None:
        if was_probe:
            self._probe_in_flight = False

    def reset(self) -> None:
        self._state = "closed"
        self._consecutive_failures = 0
        self._open_until = 0.0
        self._probe_in_flight = False

    def snapshot(self) -> dict[str, Any]:
        cur = self.state
        remaining = max(0.0, self._open_until - self._clock()) if cur == "open" else 0.0
        return {
            "state": cur,
            "consecutive_failures": self._consecutive_failures,
            "cooldown_remaining_s": round(remaining, 1),
        }


# ---------------------------------------------------------------------------
# AstrBotDecisionClient
# ---------------------------------------------------------------------------


class AstrBotDecisionClient:
    """Pure AstrBot `ProviderType.DECISION` batch client with scene gating & 3-state circuit breaker."""

    def __init__(
        self,
        context: Any | None,
        config: WatchConfig | Mapping[str, Any] | None = None,
        *,
        runtime_types: DecisionRuntimeTypes | None = None,
        mock_providers: Sequence[Any] = (),
        clock: Callable[[], float] | None = None,
        failure_threshold: int = _DEFAULT_BREAKER_FAILURES,
        cooldown_s: float = _DEFAULT_BREAKER_COOLDOWN_S,
    ) -> None:
        self.context = context
        self._injected_types = runtime_types
        self._mock_providers: tuple[Any, ...] = tuple(p for p in mock_providers if p is not None)
        self._provider_id: str = ""
        self._enabled_scenes: tuple[str, ...] = ALL_DECISION_SCENES
        self._breaker_failure_threshold: int = max(1, int(failure_threshold))
        self._breaker_cooldown_s: float = max(1.0, float(cooldown_s))
        self._breaker_clock: Callable[[], float] | None = clock
        self._scene_breakers: dict[str, _DecisionCircuitBreaker] = {}
        self.update_config(config)

    @property
    def configured_provider_id(self) -> str:
        return self._provider_id

    @property
    def enabled_scenes(self) -> tuple[str, ...]:
        return self._enabled_scenes

    @staticmethod
    def _normalize_breaker_scene(scene: str) -> str:
        return str(scene or "").strip().lower() or "default"

    def _get_breaker(self, scene: str) -> _DecisionCircuitBreaker:
        key = self._normalize_breaker_scene(scene)
        breaker = self._scene_breakers.get(key)
        if breaker is None:
            breaker = _DecisionCircuitBreaker(
                failure_threshold=self._breaker_failure_threshold,
                cooldown_s=self._breaker_cooldown_s,
                clock=self._breaker_clock,
            )
            self._scene_breakers[key] = breaker
        return breaker

    def breaker_state_for(self, scene: str) -> str:
        """Return the isolated 3-state breaker status (`closed`/`open`/`half_open`) for `scene`."""
        key = self._normalize_breaker_scene(scene)
        breaker = self._scene_breakers.get(key)
        return breaker.state if breaker is not None else "closed"

    @property
    def breaker_state(self) -> str:
        """Aggregate breaker status across scenes (`open` > `half_open` > `closed`)."""
        states = [b.state for b in self._scene_breakers.values()]
        if "open" in states:
            return "open"
        if "half_open" in states:
            return "half_open"
        return "closed"

    def _breaker_snapshot(self) -> dict[str, Any]:
        scenes_map: dict[str, dict[str, Any]] = {}
        overall_state = "closed"
        max_failures = 0
        max_remaining = 0.0
        for sc, brk in sorted(self._scene_breakers.items()):
            snap = brk.snapshot()
            scenes_map[sc] = snap
            st = str(snap["state"])
            if st == "open":
                overall_state = "open"
            elif st == "half_open" and overall_state != "open":
                overall_state = "half_open"
            max_failures = max(max_failures, int(snap["consecutive_failures"]))
            max_remaining = max(max_remaining, float(snap["cooldown_remaining_s"]))
        return {
            "state": overall_state,
            "consecutive_failures": max_failures,
            "cooldown_remaining_s": round(max_remaining, 1),
            "scenes": scenes_map,
        }

    def update_config(self, config: WatchConfig | Mapping[str, Any] | None) -> None:
        """Hot-sync `decision.provider_id` and `decision.enabled_scenes` cleanly."""
        prev_pid = self._provider_id
        new_pid = ""
        new_scenes: tuple[str, ...] = ALL_DECISION_SCENES

        if isinstance(config, WatchConfig):
            new_pid = str(config.decision_provider_id or "").strip()
            new_scenes = tuple(
                s for s in config.decision_enabled_scenes if s in VALID_DECISION_SCENES
            )
        elif isinstance(config, Mapping):
            dec = config.get("decision") if isinstance(config.get("decision"), Mapping) else config
            if isinstance(dec, Mapping):
                new_pid = str(
                    dec.get("provider_id")
                    if "provider_id" in dec
                    else dec.get("decision_provider_id", "")
                    or ""
                ).strip()
                raw_scenes = (
                    dec.get("enabled_scenes")
                    if "enabled_scenes" in dec
                    else dec.get("decision_enabled_scenes", None)
                )
                if raw_scenes is not None:
                    seen: set[str] = set()
                    cleaned: list[str] = []
                    items = (
                        [p.strip() for p in raw_scenes.split(",")]
                        if isinstance(raw_scenes, str)
                        else (raw_scenes if isinstance(raw_scenes, (list, tuple, set)) else [])
                    )
                    for item in items:
                        sc = str(item or "").strip().lower()
                        if sc in VALID_DECISION_SCENES and sc not in seen:
                            seen.add(sc)
                            cleaned.append(sc)
                    new_scenes = tuple(cleaned)

        self._provider_id = new_pid
        self._enabled_scenes = new_scenes
        if new_pid != prev_pid:
            for brk in self._scene_breakers.values():
                brk.reset()
            self._scene_breakers.clear()

    def is_scene_enabled(self, scene: str) -> bool:
        """Return True when `scene` is enabled and decision model is not explicitly disabled."""
        clean_scene = str(scene or "").strip().lower()
        if clean_scene not in VALID_DECISION_SCENES:
            return False
        if self._provider_id.lower() in OFF_PROVIDER_SENTINELS:
            return False
        return clean_scene in self._enabled_scenes

    def inspect_catalog(self) -> dict[str, Any]:
        """Inspect current AstrBot decision provider catalog & effective selection."""
        return inspect_decision_providers(
            self.context,
            configured_provider_id=self._provider_id,
            runtime_types=self._injected_types,
            extra_providers=self._mock_providers,
        )

    def resolve_provider(self) -> tuple[str, Any | None, dict[str, Any]]:
        """Resolve `(effective_provider_id, provider_instance, catalog_dict)`."""
        info = self.inspect_catalog()
        return (
            str(info.get("effective_decision_provider_id") or ""),
            info.get("effective_provider_inst"),
            info,
        )

    def diagnose_availability(self, scene: str, *, require_fast: bool = False) -> str:
        """Read-only availability reason code for `scene`.

        Returns `"ok"` when ready, or one of `"scene_disabled"`, `"breaker_open"`,
        `"runtime_unsupported"`, `"no_provider"`, `"not_fast_provider"`.
        """
        if not self.is_scene_enabled(scene):
            return "scene_disabled"
        if self.breaker_state_for(scene) == "open":
            return "breaker_open"
        rtypes = (
            self._injected_types
            if self._injected_types is not None
            else load_decision_runtime_types()
        )
        if rtypes is None:
            return "runtime_unsupported"
        eff_id, prov, _info = self.resolve_provider()
        if not eff_id or prov is None:
            return "no_provider"
        if require_fast and not is_fast_decision_provider(prov):
            return "not_fast_provider"
        return "ok"

    def is_available_for(self, scene: str, *, require_fast: bool = False) -> bool:
        """Fast check whether `scene` can currently execute via a ready decision provider."""
        return self.diagnose_availability(scene, require_fast=require_fast) == "ok"

    def status(self) -> dict[str, Any]:
        info = self.inspect_catalog()
        return {
            "decision_supported": info["decision_supported"],
            "available": info["available"],
            "configured_provider_id": info["configured_decision_provider_id"],
            "active_provider_id": info["active_decision_provider_id"],
            "effective_provider_id": info["effective_decision_provider_id"],
            "effective_provider_label": info["effective_decision_provider_label"],
            "supports_multimodal": info["effective_decision_supports_multimodal"],
            "enabled_scenes": list(self._enabled_scenes),
            "breaker": self._breaker_snapshot(),
        }

    async def ask_batch(
        self,
        *,
        scene: str,
        state: str | Mapping[str, Any] | Sequence[Any],
        questions: Mapping[str, QuestionSpec],
        images: Sequence[bytes | tuple[str, bytes]] | None = None,
        timeout_s: float = _DEFAULT_TIMEOUT_S,
        require_fast: bool = False,
        max_image_edge: int = _DEFAULT_MAX_IMAGE_EDGE,
        image_resolution: str = _DEFAULT_IMAGE_RESOLUTION,
        max_images: int = _DEFAULT_MAX_IMAGES,
    ) -> DecisionBatchResult | None:
        """Execute a portable multi-question decision batch on AstrBot's `DecisionProvider`.

        Fail-open guarantee:
        - Returns `None` if scene is disabled, provider unavailable, circuit open, or any runtime error occurs.
        - Re-raises `asyncio.CancelledError` untouched.
        """
        if not questions or not self.is_scene_enabled(scene):
            return None

        rtypes = self._injected_types if self._injected_types is not None else load_decision_runtime_types()
        if rtypes is None:
            return None

        eff_id, provider, info = self.resolve_provider()
        if not eff_id or provider is None:
            return None
        if require_fast and not is_fast_decision_provider(provider):
            return None

        breaker = self._get_breaker(scene)
        allowed, is_probe = breaker.try_acquire()
        if not allowed:
            return None

        # Build host-native question instances with sanitized ASCII keys
        q_map: dict[str, Any] = {}
        safe_q_to_orig: dict[str, str] = {}
        spec_by_orig: dict[str, QuestionSpec] = {}
        choice_safe_to_orig: dict[str, dict[str, str]] = {}

        try:
            for idx, (orig_k, spec) in enumerate(questions.items()):
                orig_key = str(orig_k or "").strip()
                if not orig_key:
                    continue
                safe_q = (
                    orig_key
                    if (_SAFE_KEY_RE.match(orig_key) and orig_key not in safe_q_to_orig)
                    else f"q{idx}"
                )
                while safe_q in safe_q_to_orig:
                    safe_q = f"q{idx}_{len(safe_q_to_orig)}"
                safe_q_to_orig[safe_q] = orig_key
                spec_by_orig[orig_key] = spec

                if isinstance(spec, BooleanQuestionSpec):
                    # NEVER pass `criteria=` to DecisionBooleanQuestion (AstrBot <= 4.29.4 compat)
                    q_map[safe_q] = rtypes.DecisionBooleanQuestion(instructions=spec.instructions)
                elif isinstance(spec, ChoiceQuestionSpec):
                    norm_opts = spec.normalized_options()
                    if len(norm_opts) < 2:
                        raise ValueError(f"Choice question {orig_key!r} requires >= 2 options")
                    safe_opts: dict[str, str] = {}
                    opt_restore: dict[str, str] = {}
                    for oidx, (ok, odesc) in enumerate(norm_opts.items()):
                        safe_ok = (
                            ok
                            if (_SAFE_KEY_RE.match(ok) and ok not in safe_opts)
                            else f"o{oidx}"
                        )
                        while safe_ok in safe_opts:
                            safe_ok = f"o{oidx}_{len(safe_opts)}"
                        safe_opts[safe_ok] = odesc
                        opt_restore[safe_ok] = ok
                    choice_safe_to_orig[orig_key] = opt_restore
                    q_map[safe_q] = rtypes.DecisionChoiceQuestion(
                        instructions=spec.instructions,
                        criteria=safe_opts,
                    )
                elif isinstance(spec, ScoreQuestionSpec):
                    q_map[safe_q] = rtypes.DecisionScoreQuestion(
                        instructions=spec.instructions,
                        criteria=list(spec.criteria),
                    )
                else:
                    raise TypeError(f"Unsupported question spec type: {type(spec).__name__}")
        except Exception as exc:
            breaker.release_cancelled(was_probe=is_probe)
            logger.debug("Decision question construction failed for scene=%s: %s", scene, exc)
            return None

        if not q_map:
            breaker.release_cancelled(was_probe=is_probe)
            return None

        eff_resolution = _normalize_image_resolution(image_resolution)
        supports_mm = bool(info.get("effective_decision_supports_multimodal", False))
        used_images = False
        image_blocks: list[dict[str, Any]] = []
        payload: Any = state
        if images and supports_mm:
            try:
                encoded = await asyncio.to_thread(
                    _encode_scaled_images,
                    images,
                    max_short_edge=max_image_edge,
                    max_images=max_images,
                )
            except asyncio.CancelledError:
                breaker.release_cancelled(was_probe=is_probe)
                raise
            except Exception as exc:
                logger.debug("Decision multimodal image encoding skipped: %s", exc)
                encoded = []
            if encoded:
                state_text = (
                    state
                    if isinstance(state, str)
                    else json.dumps(state, ensure_ascii=False, separators=(",", ":"), default=str)
                )
                image_blocks = [
                    {
                        "type": "image",
                        "mime_type": mime,
                        "data": b64,
                        "resolution": eff_resolution,
                    }
                    for mime, b64 in encoded
                ]
                payload = [
                    {"type": "text", "text": state_text.strip() or "{}"},
                    *image_blocks,
                ]
                used_images = True

        # Inspect whether AstrBot's `DecisionService.ask` or `provider.ask` natively accepts
        # `images=` / `image_resolution=` / `request_max_retries=`, falling back seamlessly to
        # passing official `DecisionInputContent` blocks in `state` for legacy AstrBot cores.
        is_mock_provider = any(p is provider for p in self._mock_providers)
        decision_service = (
            getattr(self.context, "decision", None)
            if (self.context is not None and not is_mock_provider)
            else None
        )
        service_ask = (
            getattr(decision_service, "ask", None)
            if decision_service is not None
            else None
        )
        service_flags = _inspect_ask_kwargs(service_ask) if callable(service_ask) else {}
        use_decision_service = bool(
            used_images
            and callable(service_ask)
            and service_flags.get("images")
            and service_flags.get("provider_id")
        )

        ask_fn = provider.ask
        provider_flags = _inspect_ask_kwargs(ask_fn)
        pass_retries = bool(provider_flags.get("request_max_retries"))

        eff_timeout = max(0.5, float(timeout_s))
        started = time.monotonic()
        deadline = started + eff_timeout
        ptype = extract_decision_provider_type(provider)
        pmodel = extract_decision_provider_model(provider)
        usage_scene = DECISION_SCENE_MAP.get(
            str(scene or "").strip(),
            f"decision_{str(scene or '').strip()}" if str(scene or "").strip() else "decision_triage",
        )
        is_fast = is_fast_decision_provider(provider)
        is_paid = is_paid_decision_provider(provider)

        # Enforce provider-specific per-request question caps:
        # - SystemOne / JEV: hard cap 16 questions/request (HTTP 422 on >=17).
        # - Gemini Decision: safety cap 128 questions/request (prevents HTTP 400 on relays
        #   enforcing <=128 questions per request).
        max_chunk = _resolve_max_chunk(provider, ptype, total_questions=len(q_map))
        if max_chunk > 0 and len(q_map) > max_chunk:
            q_items = list(q_map.items())
            chunks = [
                dict(q_items[i : i + max_chunk])
                for i in range(0, len(q_items), max_chunk)
            ]
        else:
            chunks = [q_map]

        usage_meta = {
            "chunks": len(chunks),
            "questions": len(q_map),
            "has_images": used_images,
            "image_count": len(image_blocks),
            "fast": is_fast,
            "paid": is_paid,
        }

        async def _invoke_chunk(chunk_questions: dict[str, Any]) -> Any:
            if use_decision_service and callable(service_ask):
                svc_kwargs: dict[str, Any] = {
                    "provider_id": eff_id,
                    "images": image_blocks,
                }
                if service_flags.get("image_resolution"):
                    svc_kwargs["image_resolution"] = eff_resolution
                if service_flags.get("request_max_retries"):
                    svc_kwargs["request_max_retries"] = 1
                try:
                    return await service_ask(chunk_questions, state, **svc_kwargs)
                except TypeError:
                    pass

            if used_images and provider_flags.get("images"):
                prov_kwargs: dict[str, Any] = {"images": image_blocks}
                if provider_flags.get("image_resolution"):
                    prov_kwargs["image_resolution"] = eff_resolution
                if pass_retries:
                    prov_kwargs["request_max_retries"] = 1
                try:
                    return await ask_fn(chunk_questions, state, **prov_kwargs)
                except TypeError:
                    pass

            if pass_retries:
                return await ask_fn(chunk_questions, payload, request_max_retries=1)
            return await ask_fn(chunk_questions, payload)

        async def _record_decision(*, status: str, error_type: str = "") -> None:
            await record_llm_call(
                scene=usage_scene,
                call_kind="decision",
                provider_id=eff_id,
                model_name=pmodel,
                latency_ms=int(round((time.monotonic() - started) * 1000.0)),
                status=status,
                error_type=error_type,
                meta=usage_meta,
            )

        normalized: dict[str, NormalizedAnswer] = {}
        recovered_any = False

        for chunk_idx, chunk_q_map in enumerate(chunks):
            chunk_timeout = eff_timeout if chunk_idx == 0 else (deadline - time.monotonic())
            if chunk_timeout <= 0.05:
                breaker.record_failure()
                await _record_decision(status="error", error_type="TimeoutError")
                logger.warning(
                    "Decision batch timed out before chunk %d/%d (scene=%s, provider=%s, breaker=%s)",
                    chunk_idx + 1,
                    len(chunks),
                    scene,
                    eff_id,
                    breaker.state,
                )
                return None

            chunk_safe_to_orig = {k: safe_q_to_orig[k] for k in chunk_q_map}
            chunk_spec_by_orig = {
                orig: spec_by_orig[orig] for orig in chunk_safe_to_orig.values()
            }

            try:
                raw_answers = await asyncio.wait_for(
                    _invoke_chunk(chunk_q_map), timeout=chunk_timeout
                )
            except asyncio.CancelledError:
                breaker.release_cancelled(was_probe=is_probe)
                raise
            except Exception as exc:
                # Attempt zero-cost recovery for SystemOne float32 softmax DecisionError
                if isinstance(exc, rtypes.DecisionError) or type(exc).__name__ == "DecisionError":
                    recovered = _recover_answers_from_error(
                        exc,
                        safe_q_to_orig=chunk_safe_to_orig,
                        spec_by_orig=chunk_spec_by_orig,
                        choice_safe_to_orig=choice_safe_to_orig,
                    )
                    if recovered:
                        normalized.update(recovered)
                        recovered_any = True
                        continue
                breaker.record_failure()
                await _record_decision(status="error", error_type=type(exc).__name__)
                safe_err = " ".join(str(exc or "").split())[:160]
                logger.warning(
                    "Decision batch failed (scene=%s, provider=%s, chunk=%d/%d, breaker=%s): %s%s",
                    scene,
                    eff_id,
                    chunk_idx + 1,
                    len(chunks),
                    breaker.state,
                    type(exc).__name__,
                    (f": {safe_err}" if safe_err else ""),
                )
                return None

            if not isinstance(raw_answers, Mapping):
                breaker.record_failure()
                await _record_decision(status="error", error_type="InvalidResponse")
                return None

            chunk_norm_count = 0
            for safe_k, orig_k in chunk_safe_to_orig.items():
                raw_ans = raw_answers.get(safe_k)
                if raw_ans is None and orig_k in raw_answers:
                    raw_ans = raw_answers.get(orig_k)
                parsed = _normalize_host_answer(
                    raw_ans,
                    spec=spec_by_orig[orig_k],
                    option_restore=choice_safe_to_orig.get(orig_k, {}),
                )
                if parsed is not None:
                    normalized[orig_k] = parsed
                    chunk_norm_count += 1

            if chunk_norm_count == 0:
                breaker.record_failure()
                await _record_decision(status="error", error_type="EmptyDecisionAnswers")
                return None

        if not normalized:
            breaker.record_failure()
            await _record_decision(status="error", error_type="EmptyDecisionAnswers")
            return None

        breaker.record_success()
        latency_ms_val = round((time.monotonic() - started) * 1000.0, 1)
        await _record_decision(status="ok")
        return DecisionBatchResult(
            provider_id=eff_id,
            provider_type=ptype,
            supports_multimodal=supports_mm,
            used_images=used_images,
            answers=normalized,
            recovered_from_float32=recovered_any,
            latency_ms=latency_ms_val,
        )


__all__ = [
    "ALL_DECISION_SCENES",
    "AstrBotDecisionClient",
    "BooleanQuestionSpec",
    "ChoiceQuestionSpec",
    "DecisionBatchResult",
    "DecisionRuntimeTypes",
    "NormalizedAnswer",
    "OFF_PROVIDER_SENTINELS",
    "QuestionSpec",
    "ScoreQuestionSpec",
    "extract_decision_provider_id",
    "extract_decision_provider_model",
    "extract_decision_provider_type",
    "format_decision_display_label",
    "inspect_decision_providers",
    "is_fast_decision_provider",
    "is_gemini_decision_provider",
    "is_paid_decision_provider",
    "load_decision_runtime_types",
    "provider_supports_multimodal",
    "score_to_1_10",
]
