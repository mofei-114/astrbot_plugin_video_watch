"""Unit tests for v1.3.0 main.py tools/wiring, brand rename, and AstrBot Marketplace compliance."""

from __future__ import annotations

import importlib.util
import json
import re
import sys
import types
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from video_watch.models import VideoDigest

PLUGIN_ROOT = Path(__file__).resolve().parent.parent


def _load_main_with_stubs(monkeypatch: pytest.MonkeyPatch, data_dir: Path) -> Any:
    """Load `main.py` cleanly with lightweight AstrBot stubs so tests need no live AstrBot runtime."""
    astrbot_mod = types.ModuleType("astrbot")
    api_mod = types.ModuleType("astrbot.api")
    event_mod = types.ModuleType("astrbot.api.event")
    msg_mod = types.ModuleType("astrbot.api.message_components")
    prov_mod = types.ModuleType("astrbot.api.provider")
    star_mod = types.ModuleType("astrbot.api.star")
    core_mod = types.ModuleType("astrbot.core")
    core_msg_mod = types.ModuleType("astrbot.core.message")
    core_res_mod = types.ModuleType("astrbot.core.message.message_event_result")

    class _DummyLogger:
        def info(self, *_a: Any, **_kw: Any) -> None:
            pass

        def warning(self, *_a: Any, **_kw: Any) -> None:
            pass

        def error(self, *_a: Any, **_kw: Any) -> None:
            pass

        def debug(self, *_a: Any, **_kw: Any) -> None:
            pass

        def exception(self, *_a: Any, **_kw: Any) -> None:
            pass

    api_mod.AstrBotConfig = dict  # type: ignore[attr-defined]
    api_mod.logger = _DummyLogger()  # type: ignore[attr-defined]

    class _PermissionType:
        ADMIN = "admin"

    class _Filter:
        PermissionType = _PermissionType

        @staticmethod
        def on_llm_request(**_kw: Any):
            return lambda fn: fn

        @staticmethod
        def llm_tool(**_kw: Any):
            return lambda fn: fn

        @staticmethod
        def permission_type(*_a: Any, **_kw: Any):
            return lambda fn: fn

        @staticmethod
        def command_group(_name: str):
            def _dec(fn: Any) -> Any:
                def _cmd(*_a: Any, **_kw: Any):
                    return lambda sub: sub

                fn.command = _cmd
                return fn

            return _dec

    event_mod.AstrMessageEvent = object  # type: ignore[attr-defined]
    event_mod.filter = _Filter  # type: ignore[attr-defined]

    class _MsgPart:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.args = args
            self.kwargs = kwargs

        @classmethod
        def fromFileSystem(cls, p: str) -> Any:
            return cls(path=p)

    msg_mod.Image = _MsgPart  # type: ignore[attr-defined]
    msg_mod.Plain = _MsgPart  # type: ignore[attr-defined]
    prov_mod.ProviderRequest = object  # type: ignore[attr-defined]

    class _Star:
        def __init__(self, context: Any) -> None:
            self.context = context

    class _StarTools:
        @staticmethod
        def get_data_dir(_name: str) -> Path:
            data_dir.mkdir(parents=True, exist_ok=True)
            return data_dir

    star_mod.Context = object  # type: ignore[attr-defined]
    star_mod.Star = _Star  # type: ignore[attr-defined]
    star_mod.StarTools = _StarTools  # type: ignore[attr-defined]
    core_res_mod.MessageChain = list  # type: ignore[attr-defined]

    for mod_name, mod in (
        ("astrbot", astrbot_mod),
        ("astrbot.api", api_mod),
        ("astrbot.api.event", event_mod),
        ("astrbot.api.message_components", msg_mod),
        ("astrbot.api.provider", prov_mod),
        ("astrbot.api.star", star_mod),
        ("astrbot.core", core_mod),
        ("astrbot.core.message", core_msg_mod),
        ("astrbot.core.message.message_event_result", core_res_mod),
    ):
        monkeypatch.setitem(sys.modules, mod_name, mod)

    spec = importlib.util.spec_from_file_location(
        "_video_watch_main_v1_3_0_test",
        PLUGIN_ROOT / "main.py",
    )
    assert spec is not None and spec.loader is not None
    plugin_main_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(plugin_main_mod)
    return plugin_main_mod


class _DummyEvent:
    def __init__(self, sender: str = "阿明") -> None:
        self._sender = sender

    def get_sender_name(self) -> str:
        return self._sender


class _DummyContext:
    def __init__(self, embedding_providers: list[Any] | None = None) -> None:
        self._embedding_providers = list(embedding_providers or [])
        self.registered_web_apis: list[tuple[str, Any, list[str], str]] = []

    def get_all_providers(self) -> list[Any]:
        return []

    def get_all_stars(self) -> list[Any]:
        return []

    def get_all_embedding_providers(self) -> list[Any]:
        return list(self._embedding_providers)

    def register_web_api(self, route: str, handler: Any, methods: list[str], desc: str) -> None:
        self.registered_web_apis.append((route, handler, methods, desc))


def test_build_watch_config_v1_3_0_all_14_fields_and_defaults(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data_dir = tmp_path / "cfg_data"
    main_mod = _load_main_with_stubs(monkeypatch, data_dir)

    assert main_mod.PLUGIN_VERSION == "1.4.0"

    default_cfg = main_mod.build_watch_config({}, data_dir=data_dir)
    assert default_cfg.taste_provider_id == ""
    assert default_cfg.topic_digest_provider_id == ""
    assert default_cfg.embedding_provider_id == ""
    assert default_cfg.pick_provider_id == ""
    assert default_cfg.share_copy_provider_id == ""
    assert default_cfg.keep_rejected_digests is False
    assert default_cfg.enable_embedding_search is False
    assert default_cfg.enable_digest_refresh is False
    assert default_cfg.digest_refresh_ttl_hours == 168
    assert default_cfg.refresh_candidate_min_age_days == 7
    assert default_cfg.enable_topic_digest is False
    assert default_cfg.topic_digest_every_n == 20
    assert default_cfg.enable_video_archive is False
    assert default_cfg.archive_after_days == 90
    assert default_cfg.archive_max_importance == pytest.approx(0.35)
    assert default_cfg.promote_score_soft_mode is False
    assert default_cfg.watchlist_ttl_hours == 72
    assert default_cfg.watchlist_nudge_lead_hours == 24
    assert default_cfg.watchlist_soft_demote_expired is False

    custom_raw = {
        "understanding": {
            "taste_provider_id": "__chat__",
            # Legacy v1.3.2 streaming keys must be silently ignored on upgrade
            "stream_native_video": True,
            "stream_chunk_idle_timeout_s": 15,
        },
        "memory": {
            "keep_rejected_digests": True,
            "enable_embedding_search": True,
            "embedding_provider_id": "emb/custom-vec",
            "enable_digest_refresh": True,
            "digest_refresh_ttl_hours": 48,
            "refresh_candidate_min_age_days": 0,
            "enable_topic_digest": True,
            "topic_digest_every_n": 12,
            "topic_digest_provider_id": "custom/topic-llm",
            "enable_video_archive": True,
            "archive_after_days": 120,
            "archive_max_importance": 0.45,
        },
        "role_gate": {
            "promote_score_soft_mode": True,
        },
        "proactive": {
            "watchlist_ttl_hours": 0,
            "watchlist_nudge_lead_hours": 0,
            "watchlist_soft_demote_expired": True,
            "pick_provider_id": "custom/pick-llm",
            "share_copy_provider_id": "__chat__",
        },
    }
    custom_cfg = main_mod.build_watch_config(custom_raw, data_dir=data_dir)
    assert not hasattr(custom_cfg, "stream_native_video")
    assert not hasattr(custom_cfg, "stream_chunk_idle_timeout_s")
    assert custom_cfg.taste_provider_id == "__chat__"
    assert custom_cfg.topic_digest_provider_id == "custom/topic-llm"
    assert custom_cfg.embedding_provider_id == "emb/custom-vec"
    assert custom_cfg.pick_provider_id == "custom/pick-llm"
    assert custom_cfg.share_copy_provider_id == "__chat__"
    assert custom_cfg.keep_rejected_digests is True
    assert custom_cfg.enable_embedding_search is True
    assert custom_cfg.enable_digest_refresh is True
    assert custom_cfg.digest_refresh_ttl_hours == 48
    assert custom_cfg.refresh_candidate_min_age_days == 0
    assert custom_cfg.enable_topic_digest is True
    assert custom_cfg.topic_digest_every_n == 12
    assert custom_cfg.enable_video_archive is True
    assert custom_cfg.archive_after_days == 120
    assert custom_cfg.archive_max_importance == pytest.approx(0.45)
    assert custom_cfg.promote_score_soft_mode is True
    assert custom_cfg.watchlist_ttl_hours == 0
    assert custom_cfg.watchlist_nudge_lead_hours == 0
    assert custom_cfg.watchlist_soft_demote_expired is True


@pytest.mark.asyncio
async def test_search_watched_tool_fts5_topic_digest_and_embedding_fail_open(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data_dir = tmp_path / "search_data"
    main_mod = _load_main_with_stubs(monkeypatch, data_dir)

    raw_cfg: dict[str, Any] = {
        "memory": {
            "enable_embedding_search": False,
        },
        "proactive": {"auto_browse_enabled": False},
    }
    ctx = _DummyContext()
    plugin = main_mod.VideoWatchPlugin(ctx, raw_cfg)
    await plugin.initialize()
    try:
        assert plugin.store is not None

        bili_digest = VideoDigest(
            platform="bilibili",
            media_id="BV1sunmao0001",
            media_key="bilibili:BV1sunmao0001",
            author_name="木工阿匠",
            title_or_desc="手工榫卯木工家具制作全流程",
            share_url="https://www.bilibili.com/video/BV1sunmao0001",
            summary="演示了传统燕尾榫的划线、锯切与微调拼装过程，不用一颗钉子非常牢固。",
            impression="木屑飞舞和严丝合缝敲进去的那一下特别解压。",
            tags=["手工", "木工", "榫卯"],
            tname="手工",
            self_score=8.7,
            taste_reason="细节工艺非常解压，讲解也不拖沓",
            mode_used="native_video",
            confidence="high",
        )
        dy_digest = VideoDigest(
            platform="douyin",
            media_id="7312345678901234567",
            media_key="douyin:7312345678901234567",
            author_name="深夜吃货小陆",
            title_or_desc="巷子口深夜豚骨拉面探店",
            share_url="https://www.douyin.com/video/7312345678901234567",
            summary="记录凌晨两点老店慢熬豚骨汤底和炙烤叉烧的实拍过程。",
            tags=["美食", "探店", "拉面"],
            self_score=7.9,
            mode_used="keyframes_audio",
            confidence="medium",
        )
        sem_digest = VideoDigest(
            platform="bilibili",
            media_id="BV1cosmos0002",
            media_key="bilibili:BV1cosmos0002",
            author_name="天文漫游",
            title_or_desc="深空星云光学成像记录",
            share_url="https://www.bilibili.com/video/BV1cosmos0002",
            summary="展示赤道仪长时间曝光拍摄猎户座大星云的后期叠加技巧。",
            tags=["天文", "摄影"],
            self_score=8.2,
            mode_used="native_video",
            confidence="high",
        )
        await plugin.store.mark_watched(bili_digest.media_key, bili_digest, source_channel="reactive")
        await plugin.store.mark_watched(dy_digest.media_key, dy_digest, source_channel="reactive")
        await plugin.store.mark_watched(sem_digest.media_key, sem_digest, source_channel="reactive")
        await plugin.store.save_video_embedding(sem_digest.media_key, [1.0, 0.0, 0.0, 0.0])

        await plugin.store.upsert_topic_digest(
            "手工榫卯",
            media_keys=[bili_digest.media_key, "bilibili:BV1sunmao0002"],
            summary="多条木工视频都强调传统榫卯依赖精准划线与干湿度控制。",
            bullets=[
                "[视频1] 燕尾榫手工微调拼装可做到完全免钉",
                "[视频2] 硬木含水率过高会导致日后开裂松动",
            ],
        )

        ev = _DummyEvent()

        # Empty query guard
        empty_res = await plugin.search_watched(ev, "   ")
        assert "请提供要检索的关键词" in empty_res

        # Chinese FTS5 match + matching topic_digest enrichment
        res_wood = await plugin.search_watched(ev, "手工榫卯", platform="all", top_k=5)
        assert "手工榫卯木工家具制作全流程" in res_wood
        assert "木工阿匠" in res_wood
        assert "细节工艺非常解压" in res_wood
        assert "bilibili:BV1sunmao0001" in res_wood
        assert "相关跨视频主题整理" in res_wood
        assert "燕尾榫手工微调拼装" in res_wood

        # Platform filter (douyin only)
        res_dy = await plugin.search_watched(ev, "拉面", platform="douyin", top_k=5)
        assert "巷子口深夜豚骨拉面探店" in res_dy
        assert "BV1sunmao0001" not in res_dy

        # No-hit friendly reply
        res_none = await plugin.search_watched(ev, "不存在的深海巨兽词条")
        assert "暂未找到" in res_none

        # Embedding search fail-open: broken embedding provider must NOT break FTS5 results
        class _BrokenEmbeddingProvider:
            async def get_embedding(self, _text: str) -> list[float]:
                raise RuntimeError("upstream embedding offline")

        ctx._embedding_providers = [_BrokenEmbeddingProvider()]
        raw_cfg["memory"]["enable_embedding_search"] = True
        await plugin.apply_config_update()
        assert plugin.watch_config is not None
        assert plugin.watch_config.enable_embedding_search is True

        res_fail_open = await plugin.search_watched(ev, "手工榫卯", platform="all", top_k=5)
        assert "手工榫卯木工家具制作全流程" in res_fail_open

        # Working embedding provider recalls semantic-only vector video cleanly
        class _WorkingEmbeddingProvider:
            async def get_embedding(self, _text: str) -> list[float]:
                return [1.0, 0.0, 0.0, 0.0]

        ctx._embedding_providers = [_WorkingEmbeddingProvider()]
        res_sem = await plugin.search_watched(ev, "完全不同字面的语义召回", platform="all", top_k=5)
        assert "深空星云光学成像记录" in res_sem
        assert "bilibili:BV1cosmos0002" in res_sem

        # Configured memory.embedding_provider_id is forwarded to embed_text_fail_open(..., provider_id=...)
        captured_emb_pids: list[str] = []

        async def _spy_embed(
            _ctx: Any, _text: str, *, provider_id: str = "", **_kw: Any
        ) -> list[float]:
            captured_emb_pids.append(provider_id)
            return [1.0, 0.0, 0.0, 0.0]

        raw_cfg["memory"]["embedding_provider_id"] = "emb/custom-vec"
        await plugin.apply_config_update()
        assert plugin.watch_config.embedding_provider_id == "emb/custom-vec"
        monkeypatch.setattr(main_mod, "embed_text_fail_open", _spy_embed)
        res_sem_pid = await plugin.search_watched(ev, "定向向量模型语义测试", platform="all", top_k=5)
        assert captured_emb_pids == ["emb/custom-vec"]
        assert "深空星云光学成像记录" in res_sem_pid
    finally:
        await plugin.terminate()


@pytest.mark.asyncio
async def test_save_to_watchlist_configurable_ttl_zero_and_custom_hours(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data_dir = tmp_path / "wl_data"
    main_mod = _load_main_with_stubs(monkeypatch, data_dir)

    raw_cfg: dict[str, Any] = {
        "proactive": {
            "auto_browse_enabled": False,
            "watchlist_ttl_hours": 0,
        },
    }
    plugin = main_mod.VideoWatchPlugin(_DummyContext(), raw_cfg)
    await plugin.initialize()
    try:
        assert plugin.store is not None
        ev = _DummyEvent("小叶")

        # ttl_hours=0 -> never expires (expires_at == 0.0)
        msg_forever = await plugin.save_to_watchlist(
            ev, "https://www.bilibili.com/video/BV1xx411c7mD", "留着周末看"
        )
        assert "永不过期" in msg_forever
        assert "3 天内有效" not in msg_forever
        items = await plugin.store.list_watchlist(state="pending")
        assert len(items) == 1
        assert items[0].expires_at == 0.0
        assert items[0].note == "留着周末看"

        # Hot-reload to 48 hours (exact 2 days)
        raw_cfg["proactive"]["watchlist_ttl_hours"] = 48
        await plugin.apply_config_update()
        msg_48h = await plugin.save_to_watchlist(
            ev, "https://www.bilibili.com/video/BV1ab411c7mE", "两日内看"
        )
        assert "2 天内有效" in msg_48h

        # Hot-reload to 36 hours (non-multiple of 24)
        raw_cfg["proactive"]["watchlist_ttl_hours"] = 36
        await plugin.apply_config_update()
        msg_36h = await plugin.save_to_watchlist(
            ev, "https://www.bilibili.com/video/BV1cd411c7mF", "明晚看"
        )
        assert "36 小时内有效" in msg_36h

        items_after = await plugin.store.list_watchlist(state="pending")
        assert len(items_after) == 3
        by_key = {it.media_key: it for it in items_after}
        assert by_key["bilibili:BV1xx411c7mD"].expires_at == 0.0
        assert by_key["bilibili:BV1ab411c7mE"].expires_at > by_key["bilibili:BV1ab411c7mE"].created_at
        assert by_key["bilibili:BV1cd411c7mF"].expires_at > by_key["bilibili:BV1cd411c7mF"].created_at
    finally:
        await plugin.terminate()


@pytest.mark.asyncio
async def test_topic_synthesizer_hot_reload_and_refresh_digest_delegation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data_dir = tmp_path / "topic_data"
    main_mod = _load_main_with_stubs(monkeypatch, data_dir)

    raw_cfg: dict[str, Any] = {
        "memory": {
            "enable_topic_digest": False,
            "topic_digest_every_n": 20,
        },
        "proactive": {"auto_browse_enabled": False},
    }
    plugin = main_mod.VideoWatchPlugin(_DummyContext(), raw_cfg)
    await plugin.initialize()
    try:
        assert plugin.topic_synthesizer is not None
        assert plugin.topic_synthesizer.config.enable_topic_digest is False
        assert plugin.topic_synthesizer.config.topic_digest_every_n == 20
        assert getattr(plugin.reactive, "bridge", None) is plugin.bridge
        assert getattr(plugin.reactive, "topic_synthesizer", None) is plugin.topic_synthesizer
        assert getattr(plugin.proactive, "topic_synthesizer", None) is plugin.topic_synthesizer

        # Hot-reload topic digest settings
        raw_cfg["memory"]["enable_topic_digest"] = True
        raw_cfg["memory"]["topic_digest_every_n"] = 10
        raw_cfg["memory"]["topic_digest_provider_id"] = "custom/topic-llm"
        await plugin.apply_config_update()
        assert plugin.topic_synthesizer.config.enable_topic_digest is True
        assert plugin.topic_synthesizer.config.topic_digest_every_n == 10
        assert plugin.topic_synthesizer.config.provider_id == "custom/topic-llm"
        assert getattr(plugin.reactive, "bridge", None) is plugin.bridge
        assert getattr(plugin.reactive, "topic_synthesizer", None) is plugin.topic_synthesizer
        assert getattr(plugin.proactive, "topic_synthesizer", None) is plugin.topic_synthesizer

        # Empty media_key guard on plugin.refresh_digest
        res_empty = await plugin.refresh_digest("   ")
        assert res_empty["ok"] is False
        assert res_empty["reason"] == "empty_media_key"

        # Delegation to reactive.refresh_digest when available
        captured: list[dict[str, Any]] = []

        async def _fake_refresh(media_key: str, *, reason: str = "manual", force: bool = False) -> dict[str, Any]:
            captured.append({"media_key": media_key, "reason": reason, "force": force})
            return {"ok": True, "updated": True, "media_key": media_key, "digest_version": 2}

        assert plugin.reactive is not None
        monkeypatch.setattr(plugin.reactive, "refresh_digest", _fake_refresh, raising=False)
        res_ok = await plugin.refresh_digest("bilibili:BV1refresh001", reason="dashboard", force=True)
        assert res_ok == {"ok": True, "updated": True, "media_key": "bilibili:BV1refresh001", "digest_version": 2}
        assert captured == [{"media_key": "bilibili:BV1refresh001", "reason": "dashboard", "force": True}]

        # Graceful fallback when reactive.refresh_digest is unavailable
        monkeypatch.setattr(plugin.reactive, "refresh_digest", None, raising=False)
        res_unavail = await plugin.refresh_digest("bilibili:BV1refresh001")
        assert res_unavail["ok"] is False
        assert res_unavail["updated"] is False
        assert res_unavail["reason"] == "refresh_unavailable"
    finally:
        await plugin.terminate()


def test_v1_3_0_marketplace_metadata_i18n_logo_and_readme_compliance() -> None:
    meta_path = PLUGIN_ROOT / "metadata.yaml"
    zh_path = PLUGIN_ROOT / ".astrbot-plugin" / "i18n" / "zh-CN.json"
    en_path = PLUGIN_ROOT / ".astrbot-plugin" / "i18n" / "en-US.json"
    readme_path = PLUGIN_ROOT / "README.md"
    logo_path = PLUGIN_ROOT / "logo.png"

    # Strict UTF-8 without BOM
    for p in (meta_path, zh_path, en_path, readme_path):
        raw = p.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"{p.name} must not have UTF-8 BOM"

    meta_text = meta_path.read_text(encoding="utf-8")
    assert re.search(r"^name:\s*astrbot_plugin_video_watch\s*$", meta_text, re.MULTILINE)
    assert re.search(r"^display_name:\s*我会陪你刷视频\s*$", meta_text, re.MULTILINE)
    assert re.search(r"^author:\s*mofei-114\s*$", meta_text, re.MULTILINE)
    assert re.search(r"^version:\s*1\.4\.0\s*$", meta_text, re.MULTILINE)
    assert re.search(
        r"^repo:\s*https://github\.com/mofei-114/astrbot_plugin_video_watch\s*$",
        meta_text,
        re.MULTILINE,
    )
    assert re.search(r'^astrbot_version:\s*">=4\.27\.2"\s*$', meta_text, re.MULTILINE)
    assert re.search(r"^category:\s*media\s*$", meta_text, re.MULTILINE)
    assert re.search(r"^social_link:\s*https://github\.com/mofei-114\s*$", meta_text, re.MULTILINE)
    assert "issues: https://github.com/mofei-114/astrbot_plugin_video_watch/issues" in meta_text
    assert "support_platforms:" not in meta_text
    assert "search_watched" in meta_text
    assert "private_companion" in meta_text

    # Optional PyYAML structural check if installed
    try:
        import yaml  # type: ignore[import-untyped]

        parsed_meta = yaml.safe_load(meta_text)
        assert parsed_meta["name"] == "astrbot_plugin_video_watch"
        assert parsed_meta["display_name"] == "我会陪你刷视频"
        assert parsed_meta["version"] == "1.4.0"
        assert parsed_meta["category"] == "media"
        assert parsed_meta["social_link"] == "https://github.com/mofei-114"
        assert parsed_meta["links"]["issues"] == "https://github.com/mofei-114/astrbot_plugin_video_watch/issues"
        assert "support_platforms" not in parsed_meta
        assert "private_companion" in parsed_meta["short_desc"]
        assert "private_companion" in parsed_meta["desc"]
    except ImportError:
        pass

    # i18n checks
    zh_obj = json.loads(zh_path.read_text(encoding="utf-8"))
    en_obj = json.loads(en_path.read_text(encoding="utf-8"))
    assert zh_obj["metadata"]["display_name"] == "我会陪你刷视频"
    assert zh_obj["views"]["dashboard"]["title"] == "我会陪你刷视频"
    assert zh_obj["pages"]["dashboard"]["title"] == "我会陪你刷视频"
    assert en_obj["metadata"]["display_name"] == "Watch With You (我会陪你刷视频)"
    assert en_obj["views"]["dashboard"]["title"] == "Watch With You"
    assert en_obj["pages"]["dashboard"]["title"] == "Watch With You"

    # Root logo.png Marketplace check (256x256 PNG, <= 16 MiB)
    assert logo_path.is_file(), "Root logo.png must exist for AstrBot Marketplace"
    assert logo_path.stat().st_size <= 16 * 1024 * 1024
    with Image.open(logo_path) as img:
        assert img.format == "PNG"
        assert img.size == (256, 256)

    # README.md compliance check (including #233/#235 private_companion hero logo & 6 aligned themes)
    readme_text = readme_path.read_text(encoding="utf-8")
    assert "我会陪你刷视频" in readme_text
    assert '<div align="center">' in readme_text[:120]
    assert '<img src="./logo.png" alt="我会陪你刷视频" width="180">' in readme_text[:200]
    assert "search_watched" in readme_text
    assert "https://github.com/menglimi/astrbot_plugin_private_companion" in readme_text
    assert "private_companion" in readme_text[:800]
    assert "RoleBrowseGate" in readme_text
    assert "W1" in readme_text and "W2" in readme_text and "W3" in readme_text
    for theme_label in ("庭院", "晨雾", "暮色", "夜读", "深林", "高对比"):
        assert theme_label in readme_text, f"README.md must mention aligned theme {theme_label}"
    assert '@register_platform_adapter("bilibili")' not in readme_text
    assert "bilibili_share_mode" not in readme_text
    for forbidden in ("SESSDATA", "bili_jct", "DedeUserID", "gemini-3.8-flash"):
        assert forbidden not in meta_text, f"{forbidden} must NOT appear in metadata.yaml"
        assert forbidden not in readme_text, f"{forbidden} must NOT appear in README.md"
