"""Unit tests for Pass-1 VLM taste hitchhiking deduplication & temporary `_no_save` keyframes."""

from __future__ import annotations

import asyncio
import json
import sys
import types
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from video_watch.companion.reactive import (
    ReactiveConfig,
    VideoWatchService,
    WatchResult,
    _ensure_part_no_save,
    _make_image_url_part,
    _make_text_part,
)
from video_watch.media.understand import (
    VideoUnderstandingEngine,
    refine_digest_taste_with_llm,
)
from video_watch.models import VideoAuthor, VideoDigest, VideoMedia, WatchConfig
from video_watch.store import WatchStore


def _make_media(idx: int = 1, *, media_type: str = "note") -> VideoMedia:
    bvid = f"BV1hh411c9{idx:02d}"[-12:]
    return VideoMedia(
        platform="bilibili",
        media_id=bvid,
        media_type=media_type,  # type: ignore[arg-type]
        title=f"顺风车品味与关键帧测试 #{idx}",
        desc="测试内容描述",
        share_url=f"https://www.bilibili.com/video/{bvid}",
        duration_ms=65_000,
        author=VideoAuthor(uid=f"77000{idx}", nickname=f"测试UP_{idx}"),
        tags=["音乐", "日常"],
        tname="音乐",
        bvid=bvid,
    )


def _make_digest(
    *,
    provider_id: str = "vision_primary",
    persona_affinity: str = "like",
    self_score: float | None = 8.2,
    taste_reason: str = "编曲干净很合胃口",
) -> VideoDigest:
    return VideoDigest(
        platform="bilibili",
        media_id="BV1hh411c901",
        media_key="bilibili:BV1hh411c901",
        media_type="video",
        title_or_desc="钢琴独奏翻弹",
        author_name="演奏者",
        share_url="https://www.bilibili.com/video/BV1hh411c901",
        duration_s=65.0,
        summary="一段安静克制的钢琴独奏翻弹。",
        visual_highlights=["[画面] 琴键特写"],
        spoken_points=[],
        mood_and_bgm="清澈柔和",
        notable_comments=["音色真好听"],
        tags=["钢琴", "音乐"],
        confidence="high",
        mode_used="native_video_gemini",
        analysis_depth="standard",
        provider_id=provider_id,
        tokens_est=320,
        audio_status="music_only",
        impression="很耐听的独奏",
        persona_affinity=persona_affinity,  # type: ignore[arg-type]
        self_score=self_score,
        taste_reason=taste_reason,
        tname="音乐",
        up_mid="770001",
        cacheable=True,
        is_pure_ad=False,
    )


class TestTasteHitchhikeDedup:
    def test_same_provider_explicit_or_chat_sentinel_skips_second_stage(
        self, tmp_path: Path
    ) -> None:
        img_path = tmp_path / "frame.jpg"
        img_path.write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 64)
        media = _make_media(1, media_type="note")

        vlm_calls: list[str] = []
        taste_calls: list[dict[str, Any]] = []

        class _FakeProvider:
            def __init__(self, pid: str) -> None:
                self._pid = pid

            def meta(self) -> Any:
                return SimpleNamespace(id=self._pid, type="openai_chat_completion", model="mock-vlm")

        class _FakeContext:
            def __init__(self, active_chat_pid: str) -> None:
                self._active_chat_pid = active_chat_pid

            def get_all_providers(self) -> list[Any]:
                return [_FakeProvider("main_vlm"), _FakeProvider("separate_taste")]

            async def get_current_chat_provider_id(self, umo: str = "") -> str:
                return self._active_chat_pid

            async def llm_generate(
                self,
                *,
                chat_provider_id: str,
                prompt: str,
                system_prompt: str = "",
                image_urls: list[str] | None = None,
                **kwargs: Any,
            ) -> Any:
                if image_urls:
                    vlm_calls.append(chat_provider_id)
                    return SimpleNamespace(
                        completion_text=json.dumps(
                            {
                                "summary": "一段干净的钢琴独奏图文展示。",
                                "impression": "光影和旋律氛围都很舒服。",
                                "timeline": [],
                                "audio_status": "inaudible",
                                "persona_affinity": "love",
                                "self_score": 9.1,
                                "taste_reason": "钢琴主题非常合角色胃口",
                                "visual_highlights": ["[帧1] 黑色三角钢琴特写"],
                                "spoken_points": [],
                                "mood_and_bgm": "安静克制",
                                "notable_comments": ["好听"],
                                "tags": ["钢琴"],
                            },
                            ensure_ascii=False,
                        )
                    )
                taste_calls.append({"pid": chat_provider_id, "kwargs": dict(kwargs)})
                return SimpleNamespace(
                    completion_text=json.dumps(
                        {
                            "persona_affinity": "like",
                            "self_score": 7.5,
                            "taste_reason": "独立品味模型复评结果",
                        },
                        ensure_ascii=False,
                    )
                )

        # 1. Explicit taste_provider_id == VLM provider_id -> 0 extra LLM calls
        ctx_same = _FakeContext(active_chat_pid="main_vlm")
        engine_same = VideoUnderstandingEngine(
            ctx_same, WatchConfig(provider_id="main_vlm", taste_provider_id="main_vlm")
        )
        d1 = asyncio.run(
            engine_same.understand(
                media,
                local_image_paths=[img_path],
                persona_taste_profile="角色名：测试；喜欢钢琴与古典音乐",
            )
        )
        assert len(vlm_calls) == 1
        assert len(taste_calls) == 0
        assert d1.persona_affinity == "love"
        assert d1.self_score == pytest.approx(9.1)

        # 2. taste_provider_id == "__chat__" resolving to SAME VLM provider -> 0 extra LLM calls
        engine_chat_same = VideoUnderstandingEngine(
            ctx_same, WatchConfig(provider_id="main_vlm", taste_provider_id="__chat__")
        )
        d2 = asyncio.run(
            engine_chat_same.understand(
                media,
                local_image_paths=[img_path],
                persona_taste_profile="角色名：测试；喜欢钢琴与古典音乐",
            )
        )
        assert len(vlm_calls) == 2
        assert len(taste_calls) == 0
        assert d2.persona_affinity == "love"

        # 3. Separate explicit taste_provider_id -> runs 2nd stage & passes reasoning_effort="low"
        engine_sep = VideoUnderstandingEngine(
            ctx_same, WatchConfig(provider_id="main_vlm", taste_provider_id="separate_taste")
        )
        d3 = asyncio.run(
            engine_sep.understand(
                media,
                local_image_paths=[img_path],
                persona_taste_profile="角色名：测试；喜欢钢琴与古典音乐",
            )
        )
        assert len(vlm_calls) == 3
        assert len(taste_calls) == 1
        assert taste_calls[0]["pid"] == "separate_taste"
        assert taste_calls[0]["kwargs"].get("reasoning_effort") == "low"
        assert d3.persona_affinity == "like"
        assert d3.self_score == pytest.approx(7.5)

    def test_same_provider_still_backfills_when_pass1_omitted_taste(self) -> None:
        digest_no_taste = _make_digest(
            provider_id="main_vlm",
            persona_affinity="",
            self_score=None,
            taste_reason="",
        )
        calls = 0

        async def _llm(_sys: str, _usr: str) -> str:
            nonlocal calls
            calls += 1
            return json.dumps(
                {
                    "persona_affinity": "love",
                    "self_score": 8.8,
                    "taste_reason": "补全缺失的品味字段",
                },
                ensure_ascii=False,
            )

        res = asyncio.run(
            refine_digest_taste_with_llm(
                digest_no_taste,
                persona_taste_profile="喜欢古典音乐",
                provider_id="main_vlm",
                llm_fn=_llm,
            )
        )
        assert calls == 1
        assert res.persona_affinity == "love"
        assert res.self_score == pytest.approx(8.8)

    def test_second_stage_falls_back_cleanly_when_reasoning_effort_unsupported(self) -> None:
        digest = _make_digest(provider_id="vision_primary")
        seen: list[str] = []

        class _StrictLegacyContext:
            async def llm_generate(
                self,
                *,
                chat_provider_id: str,
                prompt: str,
                system_prompt: str,
            ) -> Any:
                seen.append(chat_provider_id)
                return SimpleNamespace(
                    completion_text=json.dumps(
                        {
                            "persona_affinity": "neutral",
                            "self_score": 6.0,
                            "taste_reason": "旧版签名兼容通过",
                        },
                        ensure_ascii=False,
                    )
                )

        res = asyncio.run(
            refine_digest_taste_with_llm(
                digest,
                persona_taste_profile="偏好轻音乐",
                provider_id="separate_taste_model",
                context=_StrictLegacyContext(),
            )
        )
        assert seen == ["separate_taste_model"]
        assert res.persona_affinity == "neutral"
        assert res.self_score == pytest.approx(6.0)


class TestInjectedKeyframesNoSave:
    def test_make_image_url_part_and_text_part_always_mark_no_save(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        img_part = _make_image_url_part("data:image/jpeg;base64,AAAA")
        txt_part = _make_text_part("临时视频提示")

        if isinstance(img_part, dict):
            assert img_part.get("_no_save") is True
        else:
            assert getattr(img_part, "_no_save", False) is True
            if hasattr(img_part, "model_dump_for_context"):
                assert img_part.model_dump_for_context().get("_no_save") is True

        if isinstance(txt_part, dict):
            assert txt_part.get("_no_save") is True
        else:
            assert getattr(txt_part, "_no_save", False) is True

        # Legacy ImageURLPart lacking mark_as_temp() still gets _no_save=True (or dict fallback)
        class _LegacyImageURL:
            def __init__(self, url: str, id: Any = None) -> None:
                self.url = url
                self.id = id

        class _LegacyImageURLPart:
            ImageURL = _LegacyImageURL

            def __init__(self, image_url: Any) -> None:
                self.image_url = image_url

        class _FrozenNoSaveRejected:
            __slots__ = ("image_url",)
            ImageURL = _LegacyImageURL

            def __init__(self, image_url: Any) -> None:
                self.image_url = image_url

        fake_mod = types.ModuleType("astrbot.core.agent.message")
        fake_mod.ImageURLPart = _LegacyImageURLPart  # type: ignore[attr-defined]
        fake_mod.TextPart = lambda text: SimpleNamespace(text=text)  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "astrbot.core.agent.message", fake_mod)

        legacy_part = _make_image_url_part("data:image/jpeg;base64,BBBB")
        assert getattr(legacy_part, "_no_save", False) is True

        # Frozen object that cannot accept _no_save falls back safely to dict with _no_save=True
        fake_mod.ImageURLPart = _FrozenNoSaveRejected  # type: ignore[attr-defined]
        frozen_fallback = _make_image_url_part("data:image/jpeg;base64,CCCC")
        assert isinstance(frozen_fallback, dict)
        assert frozen_fallback["_no_save"] is True

        assert _ensure_part_no_save({"type": "image_url"}, {})["_no_save"] is True

    @pytest.mark.asyncio
    async def test_inject_into_request_marks_keyframes_no_save_and_stripped_from_history(
        self, tmp_path: Path
    ) -> None:
        thumb1 = tmp_path / "kf_1.jpg"
        thumb2 = tmp_path / "kf_2.jpg"
        thumb1.write_bytes(b"\xff\xd8\xff\xe0thumb1")
        thumb2.write_bytes(b"\xff\xd8\xff\xe0thumb2")

        store = WatchStore(tmp_path / "vw.sqlite3")
        await store.initialize()
        try:
            service = VideoWatchService(
                context=SimpleNamespace(),
                store=store,
                watch_config=WatchConfig(),
                reactive_config=ReactiveConfig(
                    inject_keyframes_to_chat=True,
                    max_chat_keyframes=2,
                ),
                http_transport=SimpleNamespace(),
                browser_transport=None,
                understand_engine=SimpleNamespace(),
                thumb_cache_dir=tmp_path / "thumbs",
            )
            req = SimpleNamespace(extra_user_content_parts=[], image_urls=[])
            event = SimpleNamespace(unified_msg_origin="onebot:FriendMessage:1001")
            service._inject_into_request(
                event,
                req,
                [WatchResult(digest=_make_digest(), thumb_paths=[thumb1, thumb2])],
            )
            assert req.image_urls == []
            assert len(req.extra_user_content_parts) == 3  # 1 text + 2 keyframes
            for part in req.extra_user_content_parts:
                if isinstance(part, dict):
                    assert part.get("_no_save") is True
                else:
                    assert getattr(part, "_no_save", False) is True

            # Verify AstrBot dump_messages(include_temporary=False) strips all injected keyframes
            try:
                from astrbot.core.agent.message import Message, TextPart, dump_messages

                user_msg = Message(
                    role="user",
                    content=[TextPart(text="看看这个视频"), *req.extra_user_content_parts],
                )
                persisted = dump_messages([user_msg], include_temporary=False)
                assert len(persisted) == 1
                assert len(persisted[0]["content"]) == 1
                assert persisted[0]["content"][0]["type"] == "text"
                assert persisted[0]["content"][0]["text"] == "看看这个视频"
            except ImportError:
                pass
        finally:
            await store.close()
