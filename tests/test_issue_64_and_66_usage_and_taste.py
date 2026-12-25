"""Regression tests for Issue #64 / PR #65 usage model_key healing and Issue #66 taste diagnostics."""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path
from types import SimpleNamespace as NS
from typing import Any

import pytest

from tests.test_decision_client_and_api import (
    _FakeDecisionProvider,
    _HostBooleanAns,
    _HostChoiceAns,
    _HostScoreAns,
    _fake_runtime_types,
)
from video_watch import decision_client as decision_client_mod
from video_watch.decision_client import AstrBotDecisionClient, BooleanQuestionSpec
from video_watch.media import understand as understand_mod
from video_watch.media.understand import (
    VideoUnderstandingEngine,
    calibrate_digest_with_decision_client,
)
from video_watch.models import VideoDigest, WatchConfig
from video_watch.store import WatchStore
from video_watch.usage_tracker import format_model_key, split_model_identity


class _SpyLogger:
    def __init__(self) -> None:
        self.records: list[tuple[str, str]] = []

    def _rec(self, level: str, msg: Any, *args: Any) -> None:
        text = str(msg)
        if args:
            try:
                text = text % args
            except Exception:
                pass
        self.records.append((level, text))

    def debug(self, msg: Any, *args: Any, **_kw: Any) -> None:
        self._rec("DEBUG", msg, *args)

    def info(self, msg: Any, *args: Any, **_kw: Any) -> None:
        self._rec("INFO", msg, *args)

    def warning(self, msg: Any, *args: Any, **_kw: Any) -> None:
        self._rec("WARNING", msg, *args)

    warn = warning

    def error(self, msg: Any, *args: Any, **_kw: Any) -> None:
        self._rec("ERROR", msg, *args)


# ===========================================================================
# 1. PR #65 / Issue #64: split_model_identity & format_model_key edge cases
# ===========================================================================


@pytest.mark.parametrize(
    ("provider_id", "model_name", "expected"),
    [
        # Suffix already present in provider_id (Issue #64)
        ("magpie/glm-5.3-flash", "glm-5.3-flash", ("magpie/glm-5.3-flash", "magpie/glm-5.3-flash", "glm-5.3-flash")),
        ("magpie/auto/qwen4-max", "auto/qwen4-max", ("magpie/auto/qwen4-max", "magpie/auto/qwen4-max", "auto/qwen4-max")),
        ("magpie/auto/qwen4-max", "qwen4-max", ("magpie/auto/qwen4-max", "magpie/auto/qwen4-max", "qwen4-max")),
        # Empty model_name
        ("magpie/glm-5.3-flash", "", ("magpie/glm-5.3-flash", "magpie/glm-5.3-flash", "")),
        # Leading prefix in model_name
        ("magpie", "magpie/glm-5.3-flash", ("magpie/glm-5.3-flash", "magpie", "glm-5.3-flash")),
        # Mixed case + surrounding spaces / slashes
        ("  /Magpie/GLM-5.3-Flash/ ", " /glm-5.3-flash/ ", ("Magpie/GLM-5.3-Flash", "Magpie/GLM-5.3-Flash", "glm-5.3-flash")),
        # Exact match
        ("decider-v1.3", "decider-v1.3", ("decider-v1.3", "decider-v1.3", "decider-v1.3")),
        # Partial non-segment suffix MUST NOT falsely collapse
        (
            "magpie/my-glm-5.3-flash",
            "glm-5.3-flash",
            ("magpie/my-glm-5.3-flash/glm-5.3-flash", "magpie/my-glm-5.3-flash", "glm-5.3-flash"),
        ),
    ],
)
def test_split_model_identity_handles_pr65_and_all_edge_cases(
    provider_id: str,
    model_name: str,
    expected: tuple[str, str, str],
) -> None:
    assert split_model_identity(provider_id, model_name) == expected
    assert format_model_key(provider_id, model_name) == expected[0]


# ===========================================================================
# 2. Issue #64: WatchStore mixed-provider merge + idempotent historical healing
# ===========================================================================


@pytest.mark.asyncio
async def test_store_merges_mixed_providers_and_heals_legacy_duplicate_model_keys(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "usage_heal.sqlite3"
    now_ts = 1_766_600_000.0  # deterministic timestamp

    # Step 1: Boot fresh store so schema tables exist
    store = WatchStore(db_path, clock=lambda: now_ts)
    await store.initialize()
    await store.close()

    # Step 2: Inject legacy pre-PR#65 dirty rows into BOTH token_usage_events and token_usage_daily_rollups
    # including a PK-collision pair in token_usage_daily_rollups (old dirty row + clean canonical row on same day)
    con = sqlite3.connect(db_path)
    try:
        con.execute(
            """
            INSERT INTO token_usage_events (
                created_at, day_local, hour_local, scene, call_kind,
                provider_name, model_name, model_key, status, error_type,
                usage_source, input_tokens, cached_input_tokens, cache_write_tokens,
                output_tokens, reasoning_tokens, total_tokens, cache_reported,
                latency_ms, platform, media_key, meta_json
            ) VALUES
            (?, '2026-12-25', '2026-12-25 10', 'video_understand_fallback', 'llm',
             'magpie/glm-5.3-flash', 'glm-5.3-flash', 'magpie/glm-5.3-flash/glm-5.3-flash', 'ok', '',
             'reported', 1000, 200, 0, 300, 0, 1300, 1, 500, 'bilibili', 'bilibili:BV1', '{}'),
            (?, '2026-12-25', '2026-12-25 11', 'video_understand_fallback', 'llm',
             'magpie', 'glm-5.3-flash', 'magpie/glm-5.3-flash', 'ok', '',
             'reported', 500, 100, 0, 200, 0, 700, 1, 300, 'bilibili', 'bilibili:BV2', '{}'),
            (?, '2026-12-25', '2026-12-25 12', 'video_understand_fallback', 'llm',
             'magpie/auto/qwen4-max', 'auto/qwen4-max', 'magpie/auto/qwen4-max/auto/qwen4-max', 'ok', '',
             'reported', 800, 0, 0, 200, 0, 1000, 0, 400, 'bilibili', 'bilibili:BV3', '{}')
            """,
            (now_ts - 3600, now_ts - 1800, now_ts - 600),
        )
        # Rollup collision on 2026-12-20: BOTH dirty key and already-clean key exist for same (day, scene, prov, mod)
        con.execute(
            """
            INSERT INTO token_usage_daily_rollups (
                day_local, scene, call_kind, model_key, provider_name, model_name,
                input_tokens, cached_input_tokens, cache_write_tokens,
                output_tokens, reasoning_tokens, total_tokens,
                cache_input_tokens, cache_reported_calls,
                total_calls, ok_calls, error_calls,
                reported_calls, unconfirmed_calls, non_token_calls,
                latency_ms_sum, updated_at
            ) VALUES
            ('2026-12-20', 'video_understand_fallback', 'llm',
             'magpie/glm-5.3-flash/glm-5.3-flash', 'magpie/glm-5.3-flash', 'glm-5.3-flash',
             2000, 400, 0, 500, 0, 2500, 2000, 1, 2, 2, 0, 2, 0, 0, 900, 1000.0),
            ('2026-12-20', 'video_understand_fallback', 'llm',
             'magpie/glm-5.3-flash', 'magpie/glm-5.3-flash', 'glm-5.3-flash',
             1000, 100, 0, 300, 0, 1300, 1000, 1, 1, 1, 0, 1, 0, 0, 450, 2000.0),
            ('2026-12-21', 'video_understand_fallback', 'llm',
             'magpie/auto/qwen4-max/auto/qwen4-max', 'magpie/auto/qwen4-max', 'auto/qwen4-max',
             600, 0, 0, 150, 0, 750, 0, 0, 1, 1, 0, 1, 0, 0, 250, 1500.0)
            """
        )
        con.commit()
    finally:
        con.close()

    # Step 3: Re-initialize WatchStore -> heals events & merges rollups atomically
    store2 = WatchStore(db_path, clock=lambda: now_ts)
    await store2.initialize()
    try:
        # Also record a fresh post-PR#65 call
        await store2.record_token_usage(
            scene="video_understand_fallback",
            provider_name="magpie/glm-5.3-flash",
            model_name="glm-5.3-flash",
            usage_source="reported",
            input_tokens=400,
            output_tokens=100,
            total_tokens=500,
            latency_ms=200,
        )

        report = await store2.query_token_usage(period="all")
        # filters.models MUST NOT contain any duplicated model_key
        assert report["filters"]["models"] == ["magpie/auto/qwen4-max", "magpie/glm-5.3-flash"]

        by_model = {m["model_key"]: m for m in report["by_model"]}
        assert set(by_model.keys()) == {"magpie/glm-5.3-flash", "magpie/auto/qwen4-max"}

        # magpie/glm-5.3-flash totals:
        # events: (1300 + 700 + 500) = 2500 (3 calls)
        # rollups merged: (2500 + 1300) = 3800 (3 calls) -> combined 6300 tokens, 6 calls!
        glm = by_model["magpie/glm-5.3-flash"]
        assert glm["total_tokens"] == 6300
        assert glm["input_tokens"] == 4900
        assert glm["cached_input_tokens"] == 800
        assert glm["output_tokens"] == 1400
        assert glm["total_calls"] == 6

        qwen = by_model["magpie/auto/qwen4-max"]
        assert qwen["total_tokens"] == 1750
        assert qwen["total_calls"] == 2

        # Cross-plugin summary dict also merges cleanly under normalized model_key
        summary_dict = await store2.get_token_usage_summary_dict()
        by_prov = {item["key"]: item for item in summary_dict["by_provider"]}
        assert set(by_prov.keys()) == {
            "magpie/glm-5.3-flash",
            "magpie/auto/qwen4-max",
        }
        assert by_prov["magpie/glm-5.3-flash"]["total_tokens"] == 6300
        assert by_prov["magpie/glm-5.3-flash"]["calls"] == 6
    finally:
        await store2.close()

    # Step 4: Re-initialize a third time -> strictly idempotent (zero double-counting!)
    store3 = WatchStore(db_path, clock=lambda: now_ts)
    await store3.initialize()
    try:
        report_again = await store3.query_token_usage(period="all")
        by_model_again = {m["model_key"]: m for m in report_again["by_model"]}
        assert by_model_again["magpie/glm-5.3-flash"]["total_tokens"] == 6300
        assert by_model_again["magpie/glm-5.3-flash"]["total_calls"] == 6
        assert by_model_again["magpie/auto/qwen4-max"]["total_tokens"] == 1750
        assert by_model_again["magpie/auto/qwen4-max"]["total_calls"] == 2
    finally:
        await store3.close()


# ===========================================================================
# 3. Issue #66: _SYSTEM_PROMPT self_score requirement + Decision/Taste diagnostics
# ===========================================================================


def test_system_prompt_requests_non_optional_self_score() -> None:
    prompt = understand_mod._SYSTEM_PROMPT
    assert "- self_score (number, 可选)" not in prompt
    assert "- self_score (number):" in prompt
    assert "请始终给出数值" in prompt


@pytest.mark.asyncio
async def test_decision_client_diagnose_availability_and_warning_logs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rtypes = _fake_runtime_types()
    spy_log = _SpyLogger()
    monkeypatch.setattr(decision_client_mod, "logger", spy_log)

    # 1) scene_disabled
    dc_off = AstrBotDecisionClient(
        context=None,
        config=WatchConfig(decision_provider_id="off"),
        runtime_types=rtypes,
    )
    assert dc_off.diagnose_availability("taste_and_gate") == "scene_disabled"
    assert dc_off.is_available_for("taste_and_gate") is False

    # 2) runtime_unsupported
    dc_legacy = AstrBotDecisionClient(
        context=None,
        config=WatchConfig(decision_provider_id="gd2"),
        runtime_types=None,
    )
    dc_legacy._injected_types = None
    monkeypatch.setattr(decision_client_mod, "load_decision_runtime_types", lambda: None)
    assert dc_legacy.diagnose_availability("taste_and_gate") == "runtime_unsupported"

    # 3) no_provider
    dc_none = AstrBotDecisionClient(
        context=None,
        config=WatchConfig(decision_provider_id="missing_pid"),
        runtime_types=rtypes,
        mock_providers=[],
    )
    assert dc_none.diagnose_availability("taste_and_gate") == "no_provider"

    # 4) ok -> failing ask_batch logs WARNING -> opens breaker -> diagnose returns breaker_open
    def _boom(_q: dict[str, Any], _s: Any, _r: Any) -> dict[str, Any]:
        raise RuntimeError("upstream gateway 503")

    prov = _FakeDecisionProvider(
        "gd2-fail",
        ptype="gemini_decision",
        model="gemini-decision-2",
        supports_multimodal=True,
        handler=_boom,
    )
    dc_fail = AstrBotDecisionClient(
        context=None,
        config=WatchConfig(decision_provider_id="gd2-fail"),
        runtime_types=rtypes,
        mock_providers=[prov],
    )
    assert dc_fail.diagnose_availability("taste_and_gate") == "ok"

    for _ in range(3):
        res = await dc_fail.ask_batch(
            scene="taste_and_gate",
            state={"title": "secret-should-not-log"},
            questions={"ok": BooleanQuestionSpec("ok?")},
        )
        assert res is None

    assert dc_fail.diagnose_availability("taste_and_gate") == "breaker_open"
    warn_msgs = [msg for lvl, msg in spy_log.records if lvl == "WARNING"]
    assert any("Decision batch failed" in m and "taste_and_gate" in m and "RuntimeError" in m for m in warn_msgs)
    assert all("secret-should-not-log" not in m for m in warn_msgs)

    # 5) Chunked batch timeout before chunk 2 also emits WARNING
    spy_log.records.clear()

    class _SlowChunkProvider(_FakeDecisionProvider):
        async def ask(
            self,
            questions: dict[str, Any],
            state: Any = None,
            *,
            request_max_retries: int = 0,
        ) -> dict[str, Any]:
            await asyncio.sleep(0.55)
            return {k: _HostBooleanAns(probability=0.5) for k in questions}

    slow_prov = _SlowChunkProvider(
        "sysone-slow",
        ptype="system_one_decision",
        model="jev",
        supports_multimodal=False,
    )
    dc_slow = AstrBotDecisionClient(
        context=None,
        config=WatchConfig(decision_provider_id="sysone-slow"),
        runtime_types=rtypes,
        mock_providers=[slow_prov],
    )
    res_to = await dc_slow.ask_batch(
        scene="taste_and_gate",
        state={"title": "chunk-timeout"},
        questions={f"q{i}": BooleanQuestionSpec(f"q{i}?") for i in range(20)},
        timeout_s=0.5,
    )
    assert res_to is None
    to_warns = [msg for lvl, msg in spy_log.records if lvl == "WARNING"]
    assert any("Decision batch" in m and "taste_and_gate" in m for m in to_warns)


@pytest.mark.asyncio
async def test_maybe_refine_taste_logs_structured_info_on_missing_score_and_partial_decision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rtypes = _fake_runtime_types()
    spy_log = _SpyLogger()
    monkeypatch.setattr(understand_mod, "logger", spy_log)

    def _base_digest(*, self_score: float | None = None) -> VideoDigest:
        return VideoDigest(
            platform="bilibili",
            media_id="BV1b7UQzYEkW",
            media_key="bilibili:BV1b7UQzYEkW",
            title_or_desc="测试长视频",
            summary="一段客观摘要",
            mode_used="keyframes_audio",
            confidence="high",
            cacheable=True,
            self_score=self_score,
        )

    # Case A: No decision provider + taste_provider_id="" + pass1 self_score=None -> logs diagnostic INFO
    dc_missing = AstrBotDecisionClient(
        context=None,
        config=WatchConfig(decision_provider_id=""),
        runtime_types=rtypes,
        mock_providers=[],
    )
    eng_missing = VideoUnderstandingEngine(
        NS(),
        WatchConfig(taste_provider_id=""),
        decision_client=dc_missing,
    )
    spy_log.records.clear()
    out_a = await eng_missing._maybe_refine_taste(_base_digest(self_score=None))
    assert out_a.self_score is None
    info_a = [msg for lvl, msg in spy_log.records if lvl == "INFO"]
    assert any(
        "bilibili:BV1b7UQzYEkW" in m
        and "mode=keyframes_audio" in m
        and "decision_reason=no_provider" in m
        and "taste_provider_configured=False" in m
        for m in info_a
    )

    # Case B: Partial decision response (affinity ok, calibrated_score missing) -> logs calibrated_score_missing
    def _partial_handler(_q: dict[str, Any], _s: Any, _r: Any) -> dict[str, Any]:
        return {
            "persona_affinity": _HostChoiceAns(
                choice="like", probability=0.82, probabilities={"like": 0.82, "neutral": 0.18}
            ),
            "is_commercial_ad": _HostBooleanAns(probability=0.04),
            "should_share_qq": _HostBooleanAns(probability=0.75),
            "worth_companion_memory": _HostBooleanAns(probability=0.70),
        }

    prov_partial = _FakeDecisionProvider(
        "gd2-partial",
        ptype="gemini_decision",
        model="gemini-decision-2",
        supports_multimodal=True,
        handler=_partial_handler,
    )
    dc_partial = AstrBotDecisionClient(
        context=None,
        config=WatchConfig(decision_provider_id="gd2-partial"),
        runtime_types=rtypes,
        mock_providers=[prov_partial],
    )
    eng_partial = VideoUnderstandingEngine(
        NS(),
        WatchConfig(taste_provider_id=""),
        decision_client=dc_partial,
    )
    spy_log.records.clear()
    out_b = await eng_partial._maybe_refine_taste(_base_digest(self_score=None))
    assert out_b.self_score is None
    assert out_b.persona_affinity == "like"
    info_b = [msg for lvl, msg in spy_log.records if lvl == "INFO"]
    assert any(
        "bilibili:BV1b7UQzYEkW" in m and "decision_reason=calibrated_score_missing" in m
        for m in info_b
    )

    # Case C: Healthy decision calibration with calibrated_score -> NO noisy INFO log
    def _full_handler(_q: dict[str, Any], _s: Any, _r: Any) -> dict[str, Any]:
        return {
            "persona_affinity": _HostChoiceAns(
                choice="love", probability=0.9, probabilities={"love": 0.9, "like": 0.1}
            ),
            "calibrated_score": _HostScoreAns(score=8.6, legend={}, probabilities={}),
            "is_commercial_ad": _HostBooleanAns(probability=0.02),
            "should_share_qq": _HostBooleanAns(probability=0.88),
            "worth_companion_memory": _HostBooleanAns(probability=0.85),
        }

    prov_ok = _FakeDecisionProvider(
        "gd2-ok",
        ptype="gemini_decision",
        model="gemini-decision-2",
        supports_multimodal=True,
        handler=_full_handler,
    )
    dc_ok = AstrBotDecisionClient(
        context=None,
        config=WatchConfig(decision_provider_id="gd2-ok"),
        runtime_types=rtypes,
        mock_providers=[prov_ok],
    )
    diag_ok: dict[str, Any] = {}
    res_cal = await calibrate_digest_with_decision_client(
        _base_digest(self_score=None),
        decision_client=dc_ok,
        diag_out=diag_ok,
    )
    assert res_cal is not None and res_cal.self_score is not None and diag_ok["reason"] == "ok"

    eng_ok = VideoUnderstandingEngine(
        NS(),
        WatchConfig(taste_provider_id=""),
        decision_client=dc_ok,
    )
    spy_log.records.clear()
    out_c = await eng_ok._maybe_refine_taste(_base_digest(self_score=None))
    assert out_c.self_score is not None
    info_c = [msg for lvl, msg in spy_log.records if lvl == "INFO"]
    assert not any("Taste calibration" in m for m in info_c)
