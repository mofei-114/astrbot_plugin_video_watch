"""Stage 2A follow-up hardening tests for PR #61 (decision_client, ad_filter, understand)."""

from __future__ import annotations

import asyncio
import io
import json
import threading
import types
from pathlib import Path
from types import SimpleNamespace as NS
from typing import Any

from PIL import Image
import pytest

from tests.test_decision_client_and_api import (
    _FakeDecisionProvider,
    _HostBooleanAns,
    _fake_runtime_types,
)
from video_watch import decision_client as decision_client_mod
from video_watch.decision_client import (
    AstrBotDecisionClient,
    BooleanQuestionSpec,
    is_fast_decision_provider,
    is_gemini_decision_provider,
    is_paid_decision_provider,
)
from video_watch.media.ad_filter import (
    AdFilterResult,
    filter_sponsored_segments,
    filter_sponsored_segments_async,
)
from video_watch.media.understand import ANALYSIS_DEPTH_PRESETS, VideoUnderstandingEngine
from video_watch.models import VideoMedia, WatchConfig


def _make_jpeg_bytes(rgb: tuple[int, int, int] = (40, 120, 200), size: tuple[int, int] = (640, 360)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color=rgb).save(buf, format="JPEG", quality=85)
    return buf.getvalue()


# ===========================================================================
# 1. Zero hardcoded third-party relay domains in decision_client.py
# ===========================================================================


def test_decision_client_has_zero_hardcoded_relay_domain() -> None:
    src = Path(decision_client_mod.__file__).read_text(encoding="utf-8")
    assert "165201" not in src
    assert "hajimi" not in src.lower()


# ===========================================================================
# 2. is_fast_decision_provider aligns with hyphenated / model_name GD2 providers
# ===========================================================================


@pytest.mark.asyncio
async def test_is_fast_decision_provider_aligns_with_hyphenated_and_model_gemini_decision() -> None:
    rtypes = _fake_runtime_types()

    def _ad_handler(questions: dict[str, Any], _state: Any, _retries: Any) -> dict[str, Any]:
        return {
            k: _HostBooleanAns(probability=0.92 if k == "seg_1_is_ad" else 0.02)
            for k in questions
        }

    # Case A: hyphenated `type="gemini-decision"`
    hyphen_prov = _FakeDecisionProvider(
        "gd2-hyphen",
        ptype="gemini-decision",
        model="custom-router",
        supports_multimodal=True,
        handler=_ad_handler,
    )
    assert is_paid_decision_provider(hyphen_prov) is False
    assert is_gemini_decision_provider(hyphen_prov) is True
    assert is_fast_decision_provider(hyphen_prov) is True

    # Case B: generic provider type whose model name identifies `gemini-decision-2`
    model_prov = _FakeDecisionProvider(
        "gd2-model",
        ptype="custom_decision",
        model="gemini-decision-2",
        supports_multimodal=True,
        handler=_ad_handler,
    )
    assert is_paid_decision_provider(model_prov) is False
    assert is_gemini_decision_provider(model_prov) is True
    assert is_fast_decision_provider(model_prov) is True

    # Case C: paid OpenAI decision provider remains paid & non-fast even if model mentions gemini-decision
    paid_prov = _FakeDecisionProvider(
        "paid-oai",
        ptype="openai_decision",
        model="gemini-decision-proxy",
        supports_multimodal=True,
        handler=_ad_handler,
    )
    assert is_paid_decision_provider(paid_prov) is True
    assert is_gemini_decision_provider(paid_prov) is False
    assert is_fast_decision_provider(paid_prov) is False

    # End-to-end: `filter_sponsored_segments_async` (which sets `require_fast=True`) succeeds on both A & B
    sample_lines = [
        "[00:00] 今天分享一段异步事件循环排查笔记",
        "[00:20] 顺便安利下我桌上这款零糖气泡饮真的超级解腻",
        "[00:40] 回到正题我们继续看慢回调日志定位技巧",
    ]
    for pid, prov in (("gd2-hyphen", hyphen_prov), ("gd2-model", model_prov)):
        dc = AstrBotDecisionClient(
            context=None,
            config=WatchConfig(decision_provider_id=pid),
            runtime_types=rtypes,
            mock_providers=[prov],
        )
        res = await filter_sponsored_segments_async(
            sample_lines,
            title="Python 异步性能实战",
            decision_client=dc,
        )
        assert res.source == "gd2", f"Provider {pid} should not be rejected by require_fast=True"
        assert res.removed_count == 1
        assert "零糖气泡饮" not in res.text
        assert len(prov.calls) == 1


# ===========================================================================
# 3. _encode_scaled_images offloaded via asyncio.to_thread in ask_batch
# ===========================================================================


@pytest.mark.asyncio
async def test_ask_batch_offloads_pillow_image_encoding_to_worker_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rtypes = _fake_runtime_types()
    loop_tid = threading.get_ident()
    encode_tids: list[int] = []
    orig_encode = decision_client_mod._encode_scaled_images

    def _tracked_encode(*args: Any, **kwargs: Any) -> list[tuple[str, str]]:
        encode_tids.append(threading.get_ident())
        return orig_encode(*args, **kwargs)

    monkeypatch.setattr(decision_client_mod, "_encode_scaled_images", _tracked_encode)

    prov = _FakeDecisionProvider(
        "gd2-threaded",
        ptype="gemini_decision",
        model="gemini-decision-2",
        supports_multimodal=True,
        handler=lambda q, _s, _r: {k: _HostBooleanAns(probability=0.8) for k in q},
    )
    dc = AstrBotDecisionClient(
        context=None,
        config=WatchConfig(decision_provider_id="gd2-threaded"),
        runtime_types=rtypes,
        mock_providers=[prov],
    )

    frames = [("image/jpeg", _make_jpeg_bytes((20 * i, 100, 180))) for i in range(6)]
    res = await dc.ask_batch(
        scene="taste_and_gate",
        state={"title": "线程卸载测试"},
        questions={"ok": BooleanQuestionSpec("ok?")},
        images=frames,
    )
    assert res is not None and res.used_images is True
    assert len(encode_tids) == 1
    assert encode_tids[0] != loop_tid, "_encode_scaled_images must run in worker thread via asyncio.to_thread"
    assert len(prov.calls[0]["state"]) == 7  # 1 text + 6 image blocks

    # CancelledError during image encoding propagates & releases breaker cleanly
    async def _cancel_to_thread(*_a: Any, **_kw: Any) -> Any:
        raise asyncio.CancelledError()

    monkeypatch.setattr(asyncio, "to_thread", _cancel_to_thread)
    with pytest.raises(asyncio.CancelledError):
        await dc.ask_batch(
            scene="taste_and_gate",
            state={"title": "取消透传"},
            questions={"ok": BooleanQuestionSpec("ok?")},
            images=frames[:1],
        )
    assert dc.breaker_state_for("taste_and_gate") == "closed"


# ===========================================================================
# 4. _try_audio_cover_fallback Path 2 STT wired to GD2 + _GD2VettedText
# ===========================================================================


@pytest.mark.asyncio
async def test_audio_cover_fallback_path2_stt_uses_gd2_ad_filter_and_prevents_regex_reoverride(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rtypes = _fake_runtime_types()
    audio_file = tmp_path / "long_audio.m4a"
    audio_file.write_bytes(b"FAKE_M4A_AUDIO_" * 64)

    vlm_prov = NS(
        meta=lambda: NS(id="vlm_1", model="gpt-4o", type="openai_chat_completion"),
        modalities=["text", "image"],
    )

    class _Ctx:
        def get_all_providers(self) -> list[Any]:
            return [vlm_prov]

        def get_provider_by_id(self, pid: str) -> Any | None:
            return vlm_prov if pid == "vlm_1" else None

        def get_using_provider(self) -> Any:
            return vlm_prov

    media = VideoMedia(
        platform="bilibili",
        media_id="BV1AUDGD201",
        bvid="BV1AUDGD201",
        media_type="video",
        title="反诈科普与长视频讲解",
        duration_ms=900_000,
    )

    # Case A: GD2 strips subtle sponsor line AND protects anti-scam line mentioning "评论区蓝链" from regex re-strip
    def _gd2_stt_handler(questions: dict[str, Any], state: Any, _r: Any) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for ln in str(state.get("transcript") or "").splitlines():
            if ln.startswith("[seg_"):
                idx = ln.split("]", 1)[0][5:]
                out[f"seg_{idx}_is_ad"] = _HostBooleanAns(
                    probability=0.94 if "零糖气泡饮" in ln else 0.02
                )
        return out

    gd2_prov = _FakeDecisionProvider(
        "gd2-audio-stt",
        ptype="gemini_decision",
        model="gemini-decision-2",
        supports_multimodal=True,
        handler=_gd2_stt_handler,
    )
    dc = AstrBotDecisionClient(
        context=None,
        config=WatchConfig(decision_provider_id="gd2-audio-stt"),
        runtime_types=rtypes,
        mock_providers=[gd2_prov],
    )
    eng = VideoUnderstandingEngine(
        _Ctx(),
        WatchConfig(enable_ad_filter=True, use_stt_fallback=True),
        decision_client=dc,
    )
    monkeypatch.setattr(
        eng,
        "select_vision_providers",
        lambda require_audio=False, **_kw: [] if require_audio else [("vlm_1", vlm_prov)],
    )
    monkeypatch.setattr(
        eng,
        "_download_cover_image_safe",
        lambda *_a, **_kw: asyncio.sleep(0, result=None),
    )

    async def _fake_stt(*_a: Any, **_kw: Any) -> str:
        return (
            "[00:00] 骗子最常见的套路是诱导点击评论区蓝链领券下单买三无保健品\n"
            "[00:25] 顺便安利下我桌边常备这款零糖气泡饮真的太好喝啦快去尝尝\n"
            "[00:50] 大家遇到类似诱导千万提高警惕不要轻信"
        )

    captured_prompts: list[str] = []

    async def _fake_vlm(_pid: str, _prov: Any, *, prompt: str, **_kw: Any) -> tuple[str, int]:
        captured_prompts.append(prompt)
        return json.dumps({"summary": "反诈讲解摘要", "spoken_points": ["识破蓝链骗局"]}), 55

    monkeypatch.setattr(eng, "_try_stt_transcribe", _fake_stt)
    monkeypatch.setattr(eng, "_call_vlm_for_provider", _fake_vlm)

    digest = await eng._try_audio_cover_fallback(
        media,
        audio_path=audio_file,
        workdir=tmp_path,
        preset=ANALYSIS_DEPTH_PRESETS["standard"],
        max_output_tokens=512,
    )
    assert digest is not None
    assert digest.is_pure_ad is False
    assert digest.mode_used == "audio_cover_stt_fallback"
    assert len(gd2_prov.calls) == 1
    assert len(captured_prompts) == 1
    # Subtle ad stripped, anti-scam "评论区蓝链" survived `_build_metadata_context` intact!
    assert "零糖气泡饮" not in captured_prompts[0]
    assert "评论区蓝链" in captured_prompts[0]

    # Case B: Pure-ad STT detected by GD2 short-circuits before VLM call
    gd2_prov._handler = lambda q, _s, _r: {k: _HostBooleanAns(probability=0.96) for k in q}
    vlm_before = len(captured_prompts)
    digest_ad = await eng._try_audio_cover_fallback(
        media,
        audio_path=audio_file,
        workdir=tmp_path,
        preset=ANALYSIS_DEPTH_PRESETS["standard"],
        max_output_tokens=512,
    )
    assert digest_ad is not None
    assert digest_ad.is_pure_ad is True
    assert digest_ad.mode_used == "pure_ad_skipped"
    assert len(captured_prompts) == vlm_before

    # Case C: Without decision_client -> strict fail-open to regex fallback
    eng_no_dc = VideoUnderstandingEngine(
        _Ctx(),
        WatchConfig(enable_ad_filter=True, use_stt_fallback=True),
        decision_client=None,
    )
    monkeypatch.setattr(
        eng_no_dc,
        "select_vision_providers",
        lambda require_audio=False, **_kw: [] if require_audio else [("vlm_1", vlm_prov)],
    )
    monkeypatch.setattr(
        eng_no_dc,
        "_download_cover_image_safe",
        lambda *_a, **_kw: asyncio.sleep(0, result=None),
    )
    monkeypatch.setattr(eng_no_dc, "_try_stt_transcribe", _fake_stt)
    monkeypatch.setattr(eng_no_dc, "_call_vlm_for_provider", _fake_vlm)
    digest_fallback = await eng_no_dc._try_audio_cover_fallback(
        media,
        audio_path=audio_file,
        workdir=tmp_path,
        preset=ANALYSIS_DEPTH_PRESETS["standard"],
        max_output_tokens=512,
    )
    assert digest_fallback is not None
    assert digest_fallback.mode_used == "audio_cover_stt_fallback"


# ===========================================================================
# 5. Long-transcript truncation aligns segments & questions (no blind tail queries)
# ===========================================================================


@pytest.mark.asyncio
async def test_ad_filter_truncates_segments_with_max_transcript_chars_no_out_of_bounds_questions() -> None:
    rtypes = _fake_runtime_types()
    observed_calls: list[tuple[dict[str, Any], dict[str, Any]]] = []

    def _inspecting_handler(questions: dict[str, Any], state: Any, _r: Any) -> dict[str, Any]:
        observed_calls.append((dict(questions), dict(state)))
        tr = str(state["transcript"])
        # EVERY asked question MUST correspond to a segment present in state["transcript"]!
        for qk in questions:
            seg_tag = "[" + qk.removesuffix("_is_ad") + "]"
            assert seg_tag in tr, f"Asked {qk} but {seg_tag} was truncated out of transcript!"
        return {
            qk: _HostBooleanAns(probability=0.95 if qk == "seg_0_is_ad" else 0.02)
            for qk in questions
        }

    prov = _FakeDecisionProvider(
        "gd2-trunc",
        ptype="gemini_decision",
        model="gemini-decision-2",
        supports_multimodal=True,
        handler=_inspecting_handler,
    )
    dc = AstrBotDecisionClient(
        context=None,
        config=WatchConfig(decision_provider_id="gd2-trunc"),
        runtime_types=rtypes,
        mock_providers=[prov],
    )

    # 20 lines of ~40 chars each (~800 chars total), capped at max_transcript_chars=300
    lines = [f"[00:{i:02d}] 第{i:02d}段正常科普讲解内容这是一段足够长的字幕正文用于测试截断" for i in range(20)]
    res = await filter_sponsored_segments_async(
        lines,
        title="超长讲座实录",
        decision_client=dc,
        max_transcript_chars=300,
    )
    assert res.source == "gd2"
    assert len(observed_calls) == 1
    asked_q, sent_state = observed_calls[0]
    assert len(sent_state["transcript"]) <= 300
    assert sent_state["segment_count"] == len(asked_q)
    assert 1 <= len(asked_q) < len(lines)
    # Only seg_0 was flagged; unqueried tail lines MUST remain intact (never falsely stripped)
    assert res.removed_count == 1
    assert lines[-1] in res.lines

    # Also verify real >120_000-char default cap truncates cleanly with zero out-of-bounds questions
    observed_calls.clear()
    huge_lines = [
        f"[{i // 60:02d}:{i % 60:02d}] 第{i:04d}段：" + ("这是一段很长的播客转录文本内容" * 6)
        for i in range(1500)
    ]
    res_huge = await filter_sponsored_segments_async(
        huge_lines,
        title="八小时技术播客全程",
        decision_client=dc,
    )
    assert res_huge.source == "gd2"
    assert len(observed_calls) >= 1
    total_asked = sum(len(q) for q, _s in observed_calls)
    assert observed_calls[0][1]["segment_count"] == total_asked
    assert total_asked < len(huge_lines)
    assert len(observed_calls[0][1]["transcript"]) <= 120_000
    assert huge_lines[-1] in res_huge.lines


# ===========================================================================
# 6. Topic exemption includes "评测" & GD2 short-transcript pure_ad floor
# ===========================================================================


@pytest.mark.asyncio
async def test_ad_filter_exempts_pingce_title_and_gates_short_gd2_pure_ad() -> None:
    rtypes = _fake_runtime_types()
    prov = _FakeDecisionProvider(
        "gd2-guard",
        ptype="gemini_decision",
        model="gemini-decision-2",
        supports_multimodal=True,
        handler=lambda q, _s, _r: {k: _HostBooleanAns(probability=0.97) for k in q},
    )
    dc = AstrBotDecisionClient(
        context=None,
        config=WatchConfig(decision_provider_id="gd2-guard"),
        runtime_types=rtypes,
        mock_providers=[prov],
    )

    # 1) "评测" in title bypasses BOTH async GD2 (0 decision calls) and sync regex
    review_lines = [
        "[00:00] 这款耳机低频下潜表现不错，点评论区蓝链可以看到官方参数",
        "[00:15] 综合续航和佩戴舒适度我给八点五分",
    ]
    res_async = await filter_sponsored_segments_async(
        review_lines,
        title="深度评测：三款旗舰降噪耳机横向对比",
        decision_client=dc,
    )
    assert res_async.source == "topic_exempt"
    assert res_async.reason == "topic_exempt:评测"
    assert res_async.is_pure_ad is False
    assert res_async.removed_count == 0
    assert len(prov.calls) == 0

    res_sync = filter_sponsored_segments(
        review_lines,
        title="手机影像深度评测",
    )
    assert res_sync.reason == "topic_exempt:评测"
    assert res_sync.removed_count == 0

    # 2) Very short 1-line or <60-char transcript WITHOUT meta disclosure MUST NOT trigger is_pure_ad
    res_one_line = await filter_sponsored_segments_async(
        ["[00:00] 这款键盘手感真的超赞推荐大家去看看"],
        title="日常桌面开箱",
        decision_client=dc,
    )
    assert res_one_line.source == "gd2"
    assert res_one_line.is_pure_ad is False

    res_two_short = await filter_sponsored_segments_async(
        ["[00:00] 这款面霜很滋润", "[00:10] 秋冬涂完不拔干"],
        title="日常护肤记录",
        decision_client=dc,
    )
    assert res_two_short.source == "gd2"
    assert res_two_short.is_pure_ad is False

    # 3) Explicit meta pure-ad tag (【纯广】) STILL triggers is_pure_ad even on short transcript
    res_meta_short = await filter_sponsored_segments_async(
        ["[00:00] 姐妹们冲这款新款保湿精华"],
        title="【纯广】秋季新品首发",
        decision_client=dc,
    )
    assert res_meta_short.source == "gd2"
    assert res_meta_short.is_pure_ad is True
    assert res_meta_short.reason.startswith("gd2_pure_ad_declared:")

    # 4) Substantive transcript (>=60 chars and >=2 segments) with >=65% flagged STILL triggers is_pure_ad
    res_real_pure = await filter_sponsored_segments_async(
        [
            "[00:00] 姐妹们今天必须给你们安利这支我回购三次的保湿精华质地轻薄完全不黏腻",
            "[00:15] 换季泛红涂两晚就稳住了现在官方活动力度超大预算有限直接冲礼盒套装",
        ],
        title="日常护肤分享",
        decision_client=dc,
    )
    assert res_real_pure.source == "gd2"
    assert res_real_pure.is_pure_ad is True
    assert res_real_pure.reason.startswith("gd2_ad_ratio_exceeded:")
