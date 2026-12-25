"""Comprehensive unit tests for astrbot_plugin_video_watch v1.1.0:
- Bilibili H.264 codec preference & QQ MP4 feasibility pre-check
- NapCatQQ official Bilibili QQ Mini-App Ark pre-signing & double-envelope unwrapping
- Source-platform-aware QQ-first routing (retiring Bilibili DM adapter from main.py & schema)
- Smart Hybrid 3-Tier Bilibili -> QQ Share Chain (MP4 -> Mini-App Ark -> Clean Link)
- Zero-orphan delivery ordering (pre-stage -> pure companion msg -> delivery receipt -> attachment)
- Role-State Browse Gate integration, silent browsing, W2/W3 write-back, and organic multi-video pacing
"""

from __future__ import annotations

import json
import random
import types
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.test_companion_bridge import (
    FakeAudienceRef,
    FakeCompanionAPI,
    FakeOutcome,
    FakeRunResult,
    FakeScopeKind,
    FakeScopeRef,
    FakeTargetContext,
    FakeTaskRecord,
    _install_fake_companion_modules,
    _sample_bili_media,
    _sample_digest,
    _sample_douyin_media,
)
from video_watch.companion.bridge import CompanionBridge, DeliveryWaitResult
from video_watch.companion.proactive import (
    ProactiveBrowseOrchestrator,
    ProactiveConfig,
    choose_organic_session_share_count,
    score_browse_candidate,
)
from video_watch.companion.reactive import ReactiveConfig, VideoWatchService
from video_watch.companion.role_gate import RoleBrowseDecision
from video_watch.models import BrowseCandidate, VideoDigest, VideoMedia, WatchConfig
from video_watch.providers.base import MediaDownloadError
from video_watch.providers.bilibili.auth import BilibiliAuthManager
from video_watch.providers.bilibili.http_client import (
    BilibiliHttpClient,
    _pick_compact_dash_tracks_with_meta,
    estimate_qq_video_feasibility,
    is_h264_codec,
)
from video_watch.providers.qq_miniapp import (
    build_bili_miniapp_request_params,
    extract_sendable_ark_payload,
    pre_sign_bili_miniapp_ark,
    send_qq_miniapp_ark,
    validate_bili_miniapp_ark,
)
from video_watch.store import WatchStore

PLUGIN_ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# Helpers / Test Doubles (100% synthetic data)
# ---------------------------------------------------------------------------


class _FakeOneBotClient:
    def __init__(
        self,
        *,
        ark_response: Any = None,
        sign_error: Exception | None = None,
        send_error: Exception | None = None,
    ) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.ark_response = (
            ark_response
            if ark_response is not None
            else {
                "data": {
                    "app": "com.tencent.miniapp_01",
                    "ver": "0.0.0.1",
                    "view": "view_8C8E89B49BE609866298ADDFF2DBABA4",
                    "meta": {
                        "detail_1": {
                            "appid": "1109937557",
                            "url": "m.q.qq.com/a/s/synthetic_valid_token",
                            "scene": 0,
                            "qqdocurl": "https://www.bilibili.com/video/BV1GJ411x7h7",
                        }
                    },
                }
            }
        )
        self.sign_error = sign_error
        self.send_error = send_error

    async def call_action(self, action: str, **kwargs: Any) -> Any:
        self.calls.append((action, dict(kwargs)))
        if action == "get_mini_app_ark":
            if self.sign_error is not None:
                raise self.sign_error
            return self.ark_response
        if action == "send_private_msg":
            if self.send_error is not None:
                raise self.send_error
            return {"message_id": 90001}
        return {}


class _FakeQQContext:
    def __init__(
        self,
        *,
        onebot_client: _FakeOneBotClient | None = None,
        send_message_ok: bool = True,
    ) -> None:
        self.onebot_client = onebot_client
        self.send_message_ok = send_message_ok
        self.sent_messages: list[tuple[str, Any]] = []

    def get_platform_inst(self, platform_id: str) -> Any:
        if platform_id == "default":
            return types.SimpleNamespace(
                meta=lambda: types.SimpleNamespace(name="aiocqhttp", id="default"),
                get_client=lambda: self.onebot_client,
            )
        if platform_id == "douyin_main":
            return types.SimpleNamespace(
                meta=lambda: types.SimpleNamespace(name="douyin", id="douyin_main"),
            )
        return None

    async def send_message(self, umo: str, chain: Any) -> bool:
        self.sent_messages.append((umo, chain))
        return self.send_message_ok


class _DualTargetCompanionAPI(FakeCompanionAPI):
    def __init__(self, *, contact_ref: str = "ct-101") -> None:
        super().__init__(
            targets=("10001", "88801"),
            contact_outcome=FakeOutcome(
                is_success=True,
                value=FakeRunResult(task=FakeTaskRecord(result_ref=contact_ref)),
            ),
        )

    def mobile_target_context(self, user_id: str) -> tuple[Any, Any, FakeTargetContext] | None:
        table = {
            "10001": ("default", "onebot-user:10001"),
            "88801": ("douyin_main", "douyin-user:88801"),
        }
        if user_id not in table:
            return None
        plat, subj = table[user_id]
        scope = FakeScopeRef("inst-1", plat, FakeScopeKind.PRIVATE, user_id)
        ctx = FakeTargetContext(
            key=f"private:{plat}:{user_id}",
            scope=scope,
            audience=FakeAudienceRef(scope=scope, recipients=(subj,)),
            role_binding={"role": "companion_test", "revision": 1},
        )
        return self.controller.session, self.application, ctx


class _FakeBiliProvider:
    def __init__(
        self,
        medias: list[VideoMedia],
        *,
        download_error: Exception | None = None,
    ) -> None:
        self.medias = list(medias)
        self.download_error = download_error
        self.downloaded_paths: list[Path] = []
        self.search_queries: list[str] = []
        self.popular_calls: int = 0

    async def fetch_media(self, ref_or_id: Any, **_kwargs: Any) -> VideoMedia:
        key = str(ref_or_id)
        for m in self.medias:
            if m.media_id in key or m.bvid in key:
                return m
        return self.medias[0]

    async def download_video(
        self,
        media: VideoMedia,
        dst: Path,
        *,
        max_bytes: int | None = None,
        prefer_lowbr: bool = True,
        require_h264: bool = False,
    ) -> Path:
        if require_h264 and media.video_codec and not is_h264_codec(media.video_codec):
            raise MediaDownloadError(f"non-h264:{media.video_codec}")
        if self.download_error is not None:
            raise self.download_error
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(b"\x00" * 4096)
        self.downloaded_paths.append(dst)
        return dst

    async def fetch_popular(self, *, limit: int = 10) -> list[BrowseCandidate]:
        self.popular_calls += 1
        return [BrowseCandidate.from_media(m, source_channel="popular") for m in self.medias[:limit]]

    async def search_videos(self, keyword: str, *, limit: int = 10) -> list[BrowseCandidate]:
        self.search_queries.append(keyword)
        return [
            BrowseCandidate.from_media(m, source_channel="search", keyword=keyword)
            for m in self.medias[:limit]
        ]

    async def fetch_hot_search(self, limit: int = 10) -> list[Any]:
        return []


class _FakeDouyinDm:
    def __init__(self) -> None:
        self.card_calls: list[tuple[str, str]] = []

    async def share_video_card(self, aweme_id: str, friend_name: str) -> Any:
        self.card_calls.append((aweme_id, friend_name))
        return types.SimpleNamespace(ok=True, fallback_recommended=False, error="")


class _StubRoleGate:
    def __init__(self, decision: RoleBrowseDecision) -> None:
        self.decision = decision
        self.config = types.SimpleNamespace(gate_mode="auto")
        self.eval_calls: int = 0

    async def evaluate(self, **_kwargs: Any) -> RoleBrowseDecision:
        self.eval_calls += 1
        return self.decision


# ---------------------------------------------------------------------------
# 1. Bilibili H.264 Codec Preference & Feasibility Pre-Check
# ---------------------------------------------------------------------------


def test_bili_dash_strictly_prefers_h264_avc_over_hevc_and_av1() -> None:
    dash = {
        "duration": 60,
        "video": [
            {
                "id": 32,  # 480p HEVC
                "codecs": "hev1.1.6.L120.90",
                "codecid": 12,
                "bandwidth": 350_000,
                "baseUrl": "https://cdn.example.invalid/hevc_480.m4s",
            },
            {
                "id": 32,  # 480p AV1
                "codecs": "av01.0.04M.08",
                "codecid": 13,
                "bandwidth": 300_000,
                "baseUrl": "https://cdn.example.invalid/av1_480.m4s",
            },
            {
                "id": 64,  # 720p H.264 AVC (must win despite higher qn!)
                "codecs": "avc1.64001F",
                "codecid": 7,
                "bandwidth": 900_000,
                "baseUrl": "https://cdn.example.invalid/avc_720.m4s",
            },
        ],
        "audio": [
            {"bandwidth": 64_000, "baseUrl": "https://cdn.example.invalid/audio.m4s"},
        ],
    }
    v_urls, a_urls, est_bytes, codec = _pick_compact_dash_tracks_with_meta(dash)
    assert codec == "avc"
    assert v_urls == ["https://cdn.example.invalid/avc_720.m4s"]
    assert a_urls == ["https://cdn.example.invalid/audio.m4s"]
    # (900k + 64k) * 60 / 8 * 1.05 ~= 7.59MB
    assert 7_000_000 <= est_bytes <= 8_500_000


def test_estimate_qq_video_feasibility_checks_duration_size_and_codec() -> None:
    short_avc = _sample_bili_media()
    short_avc.duration_ms = 90_000
    short_avc.estimated_video_bytes = 8_000_000
    short_avc.video_codec = "avc"
    ok, reason = estimate_qq_video_feasibility(short_avc, max_bytes=40_000_000, max_duration_s=180.0)
    assert ok is True and reason == "feasible"

    # Too long (> 180s)
    long_vid = _sample_bili_media()
    long_vid.duration_ms = 320_000
    long_vid.video_codec = "avc"
    ok2, reason2 = estimate_qq_video_feasibility(long_vid, max_bytes=40_000_000, max_duration_s=180.0)
    assert ok2 is False and "duration_exceeded" in reason2

    # Non-H.264 codec (HEVC black screen guard)
    hevc_vid = _sample_bili_media()
    hevc_vid.duration_ms = 45_000
    hevc_vid.video_codec = "hevc"
    ok3, reason3 = estimate_qq_video_feasibility(hevc_vid, max_bytes=40_000_000, max_duration_s=180.0)
    assert ok3 is False and "non_h264_codec" in reason3

    # Estimated size exceeds cap
    huge_vid = _sample_bili_media()
    huge_vid.duration_ms = 120_000
    huge_vid.estimated_video_bytes = 55_000_000
    huge_vid.video_codec = "avc"
    ok4, reason4 = estimate_qq_video_feasibility(huge_vid, max_bytes=40_000_000, max_duration_s=180.0)
    assert ok4 is False and "estimated_size_exceeded" in reason4


@pytest.mark.asyncio
async def test_bili_download_video_rejects_hevc_and_reuses_existing_path(tmp_path: Path) -> None:
    cdn_hits = [0]

    def handler(_req: httpx.Request) -> httpx.Response:
        cdn_hits[0] += 1
        return httpx.Response(200, content=b"\x00" * 2048)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        auth = BilibiliAuthManager(tmp_path, http_client=client)
        bili = BilibiliHttpClient(auth, WatchConfig(), http_client=client)

        hevc = _sample_bili_media()
        hevc.video_codec = "hevc"
        with pytest.raises(MediaDownloadError, match="H.264"):
            await bili.download_video(hevc, tmp_path / "out.mp4", require_h264=True)
        assert cdn_hits[0] == 0

        existing = tmp_path / "cached.mp4"
        existing.write_bytes(b"\x00" * 2048)
        avc = _sample_bili_media()
        avc.video_codec = "avc"
        reused = await bili.download_video(
            avc, tmp_path / "out2.mp4", existing_path=existing, require_h264=False
        )
        assert reused == existing
        assert cdn_hits[0] == 0


# ---------------------------------------------------------------------------
# 2. NapCatQQ Official Bilibili Mini-App Ark Helper
# ---------------------------------------------------------------------------


def test_qq_miniapp_params_and_double_envelope_unwrap() -> None:
    params = build_bili_miniapp_request_params(
        bvid="BV1GJ411x7h7",
        title="示例科普视频",
        desc="",
        author_name="示例UP主",
        pic_url="//i0.hdslb.com/bfs/archive/cover.jpg",
    )
    assert params is not None
    assert params["type"] == "bili"
    assert params["jumpUrl"] == "pages/video/video?bvid=BV1GJ411x7h7"
    assert params["webUrl"] == "https://www.bilibili.com/video/BV1GJ411x7h7"
    assert params["picUrl"] == "https://i0.hdslb.com/bfs/archive/cover.jpg"
    assert params["desc"] == "示例UP主"
    assert "rawArkData" not in params

    # Double data.data envelope (stringified inner JSON) unwraps cleanly to dict containing "app"
    inner_ark = {"app": "com.tencent.miniapp_01", "ver": "0.0.0.1", "meta": {"detail_1": {}}}
    wrapped = {"data": {"data": json.dumps(inner_ark)}}
    unwrapped = extract_sendable_ark_payload(wrapped)
    assert unwrapped is not None
    assert unwrapped["app"] == "com.tencent.miniapp_01"

    # Outer wrapper missing "app" must be rejected (prevents NapCat hang!)
    assert extract_sendable_ark_payload({"data": {"foo": "bar"}}) is None


@pytest.mark.asyncio
async def test_pre_sign_and_send_bili_miniapp_ark() -> None:
    bot = _FakeOneBotClient()
    ctx = _FakeQQContext(onebot_client=bot)

    ark, reason = await pre_sign_bili_miniapp_ark(
        ctx,
        target_umo="default:FriendMessage:10001",
        bvid="BV1GJ411x7h7",
        title="好玩的B站长视频",
        desc="简介内容",
        author_name="测试UP",
        pic_url="http://i0.hdslb.com/bfs/archive/test.jpg",
    )
    assert reason == "ok" and ark is not None and ark["app"] == "com.tencent.miniapp_01"
    # Pre-signing MUST NOT send any QQ private message!
    assert [a for a, _ in bot.calls] == ["get_mini_app_ark"]
    assert "rawArkData" not in bot.calls[0][1]
    assert bot.calls[0][1]["jumpUrl"] == "pages/video/video?bvid=BV1GJ411x7h7"
    assert bot.calls[0][1]["picUrl"] == "https://i0.hdslb.com/bfs/archive/test.jpg"

    ok, send_reason = await send_qq_miniapp_ark(
        ctx,
        target_umo="default:FriendMessage:10001",
        ark_payload=ark,
    )
    assert ok is True and send_reason == "miniapp_card_sent"
    assert bot.calls[1][0] == "send_private_msg"
    assert bot.calls[1][1]["user_id"] == 10001
    seg = bot.calls[1][1]["message"][0]
    assert seg["type"] == "json"
    parsed_sent = json.loads(seg["data"]["data"])
    assert parsed_sent["app"] == "com.tencent.miniapp_01"
    assert "data" not in parsed_sent  # never double-wrapped!


def test_validate_bili_miniapp_ark_accepts_healthy_and_rejects_broken_cards() -> None:
    # Healthy signed card with scene=0 (Tencent AdaptShareInfo returns scene=0 on valid verType=3 cards!)
    healthy_scene_zero = {
        "app": "com.tencent.miniapp_01",
        "ver": "1.0.0.19",
        "meta": {
            "detail_1": {
                "appid": "1109937557",
                "title": "哔哩哔哩",
                "desc": "示例视频",
                "url": "m.q.qq.com/a/s/synthetic_valid_001",
                "scene": 0,
                "qqdocurl": "https://www.bilibili.com/video/BV1GJ411x7h7",
            }
        },
        "miniappShareOrigin": 3,
    }
    assert validate_bili_miniapp_ark(healthy_scene_zero) == (True, "ok")

    # Healthy card with non-zero scene or omitted scene and valid qqdocurl/appid/url -> pass-through
    healthy_napcat = {
        "app": "com.tencent.miniapp_01",
        "ver": "0.0.0.1",
        "meta": {
            "detail_1": {
                "appid": "1109937557",
                "title": "哔哩哔哩",
                "desc": "示例视频",
                "url": "m.q.qq.com/a/s/synthetic_valid_002",
                "scene": 1036,
                "qqdocurl": "https://www.bilibili.com/video/BV1GJ411x7h7",
            }
        },
    }
    assert validate_bili_miniapp_ark(healthy_napcat) == (True, "ok")

    healthy_minimal = {
        "app": "com.tencent.miniapp_01",
        "meta": {
            "detail_1": {
                "appid": "1109937557",
                "url": "m.q.qq.com/a/s/synthetic_valid_003",
                "qqdocurl": "http://b23.tv/abc",
            }
        },
    }
    assert validate_bili_miniapp_ark(healthy_minimal) == (True, "ok")

    # Broken card missing qqdocurl (unpatched adapter dropping webUrl/verType=3)
    broken_missing_qqdocurl = {
        "app": "com.tencent.miniapp_01",
        "meta": {
            "detail_1": {
                "appid": "1109937557",
                "title": "哔哩哔哩",
                "url": "m.q.qq.com/a/s/synthetic",
                "scene": 0,
            }
        },
    }
    ok1, reason1 = validate_bili_miniapp_ark(broken_missing_qqdocurl)
    assert ok1 is False and reason1 == "miniapp_missing_qqdocurl"

    # Broken card with blank qqdocurl
    broken_blank_qqdocurl = {
        "app": "com.tencent.miniapp_01",
        "meta": {
            "detail_1": {
                "appid": "1109937557",
                "url": "m.q.qq.com/a/s/synthetic",
                "scene": 1036,
                "qqdocurl": "   ",
            }
        },
    }
    assert validate_bili_miniapp_ark(broken_blank_qqdocurl) == (False, "miniapp_missing_qqdocurl")

    # Broken card with non-http(s) qqdocurl
    for bad_doc_url in ("javascript:alert(1)", "m.q.qq.com/a/s/no-scheme", "https://", "ftp://example.invalid/v"):
        broken_invalid_qqdocurl = {
            "app": "com.tencent.miniapp_01",
            "meta": {
                "detail_1": {
                    "appid": "1109937557",
                    "url": "m.q.qq.com/a/s/synthetic",
                    "qqdocurl": bad_doc_url,
                }
            },
        }
        assert validate_bili_miniapp_ark(broken_invalid_qqdocurl) == (False, "miniapp_invalid_qqdocurl")

    # Broken card missing appid
    broken_missing_appid = {
        "app": "com.tencent.miniapp_01",
        "meta": {
            "detail_1": {
                "url": "m.q.qq.com/a/s/synthetic",
                "qqdocurl": "https://www.bilibili.com/video/BV1GJ411x7h7",
            }
        },
    }
    assert validate_bili_miniapp_ark(broken_missing_appid) == (False, "miniapp_missing_appid")

    # Broken card missing url
    broken_missing_url = {
        "app": "com.tencent.miniapp_01",
        "meta": {
            "detail_1": {
                "appid": "1109937557",
                "qqdocurl": "https://www.bilibili.com/video/BV1GJ411x7h7",
            }
        },
    }
    assert validate_bili_miniapp_ark(broken_missing_url) == (False, "miniapp_missing_url")

    # Missing detail_1 block
    assert validate_bili_miniapp_ark({"app": "com.tencent.miniapp_01", "meta": {}}) == (
        False,
        "miniapp_missing_detail",
    )


@pytest.mark.asyncio
async def test_pre_sign_and_proactive_seamlessly_degrade_broken_miniapp_ark(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    broken_ark_response = {
        "data": {
            "app": "com.tencent.miniapp_01",
            "ver": "0.0.0.1",
            "meta": {
                "detail_1": {
                    "appid": "1109937557",
                    "title": "哔哩哔哩",
                    "desc": "示例视频",
                    "url": "m.q.qq.com/a/s/synthetic_broken",
                    "scene": 0,
                }
            },
        }
    }
    bot = _FakeOneBotClient(ark_response=broken_ark_response)
    ctx = _FakeQQContext(onebot_client=bot)

    ark, reason = await pre_sign_bili_miniapp_ark(
        ctx,
        target_umo="default:FriendMessage:10001",
        bvid="BV1GJ411x7h7",
        title="示例视频",
        pic_url="https://i0.hdslb.com/bfs/archive/test.jpg",
    )
    assert ark is None and reason == "miniapp_missing_qqdocurl"
    assert [a for a, _ in bot.calls] == ["get_mini_app_ark"]

    # End-to-end 1: smart_miniapp_video_link on short H.264 video degrades to compact MP4!
    short_bili = _sample_bili_media()
    short_bili.duration_ms = 60_000
    short_bili.video_codec = "avc"
    short_bili.cover_url = "https://i0.hdslb.com/bfs/archive/short.jpg"
    bot_mp4 = _FakeOneBotClient(ark_response=broken_ark_response)
    orch1, api1, ctx1, bh1, _dy1, _br1, store1 = await _build_orchestrator(
        monkeypatch,
        tmp_path / "broken_to_mp4",
        bili_medias=[short_bili],
        pcfg=ProactiveConfig(bilibili_qq_share_mode="smart_miniapp_video_link"),
        onebot_client=bot_mp4,
    )
    try:
        out1 = await orch1.deliver_cross_channel_share(_sample_digest("bilibili"), media=short_bili)
        assert out1.accepted is True and out1.channel == "qq"
        assert [c[0] for c in bot_mp4.calls] == ["get_mini_app_ark"]  # ZERO broken json cards sent!
        assert len(ctx1.sent_messages) == 1  # degraded seamlessly to Tier 1 compact MP4!
        assert len(bh1.downloaded_paths) == 1
    finally:
        await store1.close()

    # End-to-end 2: smart_video_miniapp_link on long video degrades cleanly to plain URL!
    long_bili = _sample_bili_media()
    long_bili.duration_ms = 600_000
    long_bili.cover_url = "https://i0.hdslb.com/bfs/archive/long.jpg"
    bot_link = _FakeOneBotClient(ark_response=broken_ark_response)
    orch2, api2, ctx2, bh2, _dy2, _br2, store2 = await _build_orchestrator(
        monkeypatch,
        tmp_path / "broken_to_link",
        bili_medias=[long_bili],
        pcfg=ProactiveConfig(bilibili_qq_share_mode="smart_video_miniapp_link"),
        onebot_client=bot_link,
    )
    try:
        digest_long = _sample_digest("bilibili")
        digest_long.duration_s = 600.0
        out2 = await orch2.deliver_cross_channel_share(digest_long, media=long_bili)
        assert out2.accepted is True and out2.channel == "qq"
        assert [c[0] for c in bot_link.calls] == ["get_mini_app_ark"]  # ZERO broken json cards sent!
        assert ctx2.sent_messages == []
        summary2 = api2.proactive.contact_calls[0]["intents"][0].thought.summary
        assert "https://www.bilibili.com/video/BV1GJ411x7h7" in summary2
    finally:
        await store2.close()


# ---------------------------------------------------------------------------
# 3. Smart Hybrid 3-Tier Bilibili -> QQ Share Chain & Zero-Orphan Ordering
# ---------------------------------------------------------------------------


async def _build_orchestrator(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    bili_medias: list[VideoMedia],
    pcfg: ProactiveConfig | None = None,
    onebot_client: _FakeOneBotClient | None = None,
    send_message_ok: bool = True,
    contact_ref: str = "ct-101",
    role_gate: Any = None,
    download_error: Exception | None = None,
    rng_seed: int = 42,
):
    api = _DualTargetCompanionAPI(contact_ref=contact_ref)
    _install_fake_companion_modules(monkeypatch, api)
    ctx = _FakeQQContext(onebot_client=onebot_client, send_message_ok=send_message_ok)
    bili_http = _FakeBiliProvider(bili_medias, download_error=download_error)
    dy_http = _FakeBiliProvider([_sample_douyin_media()])
    dy_dm = _FakeDouyinDm()
    store = WatchStore(tmp_path / "redesign.sqlite3")
    await store.initialize()

    wcfg = WatchConfig(temp_dir=str(tmp_path / "work"))
    reactive = VideoWatchService(
        context=ctx,
        http_transport=dy_http,  # type: ignore[arg-type]
        browser_transport=None,
        bili_http_client=bili_http,  # type: ignore[arg-type]
        understand_engine=types.SimpleNamespace(
            understand=lambda m, **_kw: _async_val(
                _sample_digest(m.platform, m.media_id)
            )
        ),  # type: ignore[arg-type]
        store=store,
        watch_config=wcfg,
        reactive_config=ReactiveConfig(inject_keyframes_to_chat=False),
        thumb_cache_dir=tmp_path / "thumbs",
    )
    bridge = CompanionBridge(ctx, {"companion": {"prefer_private_companion": True}})
    orch = ProactiveBrowseOrchestrator(
        http_transport=dy_http,  # type: ignore[arg-type]
        browser_transport=None,
        bili_http_client=bili_http,  # type: ignore[arg-type]
        watch_service=reactive,
        bridge=bridge,
        store=store,
        watch_config=wcfg,
        proactive_config=pcfg or ProactiveConfig(),
        dm_client=dy_dm,  # type: ignore[arg-type]
        bili_dm_client=None,
        role_gate=role_gate,
        rng=random.Random(rng_seed),
    )
    return orch, api, ctx, bili_http, dy_dm, bridge, store


async def _async_val(v: Any) -> Any:
    return v


@pytest.mark.asyncio
async def test_bili_qq_smart_chain_tier1_tier2_tier3_and_platform_isolation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # ---- Tier 1: Compact H.264 Bilibili video (<= 180s) -> pure msg (no URL) + MP4 ----
    short_bili = _sample_bili_media()
    short_bili.duration_ms = 60_000
    short_bili.video_codec = "avc"
    short_bili.estimated_video_bytes = 5_000_000

    bot1 = _FakeOneBotClient()
    pcfg_default = ProactiveConfig(
        qq_share_mode="off",  # Douyin won't go to QQ
        douyin_share_mode="card_and_message",  # Douyin goes to Douyin DM
        douyin_target_friend_name="小明",
        bilibili_qq_share_mode="smart_video_miniapp_link",  # Bilibili defaults to QQ!
        bilibili_share_mode="off",
    )
    orch1, api1, ctx1, bh1, dy_dm1, _br1, store1 = await _build_orchestrator(
        monkeypatch, tmp_path / "t1", bili_medias=[short_bili], pcfg=pcfg_default, onebot_client=bot1
    )
    try:
        out1 = await orch1.deliver_cross_channel_share(_sample_digest("bilibili"), media=short_bili)
        assert out1.accepted is True
        assert out1.channel == "qq"
        # Bilibili video NEVER touched Douyin DM!
        assert dy_dm1.card_calls == []
        # Companion text sent FIRST with include_url=False (no raw Bilibili URL in thought summary!)
        assert len(api1.proactive.contact_calls) == 1
        summary1 = api1.proactive.contact_calls[0]["intents"][0].thought.summary
        assert "https://www.bilibili.com/video/" not in summary1
        assert "不需要在文案里重复贴链接" in summary1
        # MP4 sent via context.send_message AND temp file cleaned up!
        assert len(ctx1.sent_messages) == 1
        assert len(bh1.downloaded_paths) == 1
        assert not bh1.downloaded_paths[0].exists()
        # Mini-app was NOT called since Tier 1 succeeded
        assert bot1.calls == []
    finally:
        await store1.close()

    # ---- Tier 2: Long video (600s > 180s) -> skips MP4 -> NapCat Bilibili Mini-App Card + pure msg ----
    long_bili = _sample_bili_media()
    long_bili.duration_ms = 600_000
    long_bili.cover_url = "https://i0.hdslb.com/bfs/archive/long_cover.jpg"
    bot2 = _FakeOneBotClient()
    orch2, api2, ctx2, bh2, _dy2, _br2, store2 = await _build_orchestrator(
        monkeypatch, tmp_path / "t2", bili_medias=[long_bili], onebot_client=bot2
    )
    try:
        digest_long = _sample_digest("bilibili")
        digest_long.duration_s = 600.0
        out2 = await orch2.deliver_cross_channel_share(digest_long, media=long_bili)
        assert out2.accepted is True
        assert out2.channel == "qq"
        # Skipped MP4 download completely!
        assert bh2.downloaded_paths == []
        assert ctx2.sent_messages == []
        # Pre-signed via get_mini_app_ark, sent companion text WITHOUT URL, then sent JSON card!
        assert [c[0] for c in bot2.calls] == ["get_mini_app_ark", "send_private_msg"]
        summary2 = api2.proactive.contact_calls[0]["intents"][0].thought.summary
        assert "https://www.bilibili.com/video/" not in summary2
        assert "视频卡片" in summary2
    finally:
        await store2.close()

    # ---- Tier 3: Long video + NapCat signing fails -> clean link inside pure msg, ZERO disclaimer ----
    bot3 = _FakeOneBotClient(sign_error=RuntimeError("packetStatus false"))
    orch3, api3, ctx3, bh3, _dy3, _br3, store3 = await _build_orchestrator(
        monkeypatch, tmp_path / "t3", bili_medias=[long_bili], onebot_client=bot3
    )
    try:
        out3 = await orch3.deliver_cross_channel_share(digest_long, media=long_bili)
        assert out3.accepted is True
        assert out3.channel == "qq"
        assert bh3.downloaded_paths == []
        assert ctx3.sent_messages == []
        # Only pre-sign attempted; send_private_msg NEVER called!
        assert [c[0] for c in bot3.calls] == ["get_mini_app_ark"]
        summary3 = api3.proactive.contact_calls[0]["intents"][0].thought.summary
        assert "https://www.bilibili.com/video/BV1GJ411x7h7" in summary3
        assert "限制" not in summary3 and "降级" not in summary3
    finally:
        await store3.close()


@pytest.mark.asyncio
async def test_zero_orphan_on_sync_skip_async_judge_reject_and_late_media_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    short_bili = _sample_bili_media()
    short_bili.duration_ms = 45_000
    short_bili.video_codec = "avc"

    # 1. Synchronous companion skip (`pre-compose-skip:busy`) -> ZERO QQ video sent!
    orch1, _api1, ctx1, bh1, _dy1, _br1, store1 = await _build_orchestrator(
        monkeypatch,
        tmp_path / "sync_skip",
        bili_medias=[short_bili],
        contact_ref="pre-compose-skip:foreground_busy",
    )
    try:
        out1 = await orch1.deliver_cross_channel_share(_sample_digest("bilibili"), media=short_bili)
        assert out1.accepted is False
        assert ctx1.sent_messages == []
        # Even though staged MP4 was downloaded, temp dir cleaned it up on exit!
        assert len(bh1.downloaded_paths) == 1
        assert not bh1.downloaded_paths[0].exists()
    finally:
        await store1.close()

    # 2. Asynchronous PersonaJudge rejection (`wait_for_companion_delivery` -> skipped) -> ZERO QQ video!
    orch2, _api2, ctx2, _bh2, _dy2, bridge2, store2 = await _build_orchestrator(
        monkeypatch,
        tmp_path / "async_reject",
        bili_medias=[short_bili],
        contact_ref="ct-async-reject",
    )

    async def _fake_wait_reject(_uid: Any, cid: str, **_kw: Any) -> DeliveryWaitResult:
        return DeliveryWaitResult(
            status="skipped",
            delivered=False,
            contact_id=cid,
            reason="persona_judge_dropped",
            delivery_state="skipped",
            judge_decision="drop",
        )

    monkeypatch.setattr(bridge2, "wait_for_companion_delivery", _fake_wait_reject)
    try:
        out2 = await orch2.deliver_cross_channel_share(_sample_digest("bilibili"), media=short_bili)
        assert out2.accepted is False
        assert "persona_judge_dropped" in out2.reason
        assert ctx2.sent_messages == []
    finally:
        await store2.close()

    # 3. Late post-delivery attachment failure (text delivered, then Mini-App send throws) -> silent clean URL fallback!
    long_bili = _sample_bili_media()
    long_bili.duration_ms = 400_000
    bot3 = _FakeOneBotClient(send_error=RuntimeError("socket_reset"))
    orch3, _api3, ctx3, _bh3, _dy3, bridge3, store3 = await _build_orchestrator(
        monkeypatch,
        tmp_path / "late_fb",
        bili_medias=[long_bili],
        onebot_client=bot3,
    )

    async def _fake_wait_ok(_uid: Any, cid: str, **_kw: Any) -> DeliveryWaitResult:
        return DeliveryWaitResult(
            status="delivered", delivered=True, contact_id=cid, reason="delivered"
        )

    monkeypatch.setattr(bridge3, "wait_for_companion_delivery", _fake_wait_ok)
    try:
        out3 = await orch3.deliver_cross_channel_share(_sample_digest("bilibili"), media=long_bili)
        assert out3.accepted is True
        # Silent clean URL fallback was sent via ctx.send_message!
        assert len(ctx3.sent_messages) == 1
        sent_chain = ctx3.sent_messages[0][1]
        sent_blob = str(sent_chain)
        assert "https://www.bilibili.com/video/BV1GJ411x7h7" in sent_blob
        assert "限制" not in sent_blob
    finally:
        await store3.close()


# ---------------------------------------------------------------------------
# 4. Role-State Gate, Silent Browse (20-min Bili), W2/W3 Write-Back & Dynamic Pacing
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_role_gate_block_and_silent_browse_with_20min_bilibili_and_writeback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # 15-minute Bilibili video (900s <= 1200s watch cap, even though > 180s QQ MP4 cap!)
    bili_15min = _sample_bili_media()
    bili_15min.media_id = "BV1LONG000015"
    bili_15min.bvid = "BV1LONG000015"
    bili_15min.duration_ms = 900_000
    bili_15min.title = "深度科普：猫咪为什么喜欢踩奶"

    # Case A: Role Gate blocks browsing -> ZERO network discovery / VLM calls!
    blocked_gate = _StubRoleGate(
        RoleBrowseDecision(
            allow_browse=False,
            allow_share=False,
            share_count_hint=0,
            reason="角色正在睡觉",
            suggested_recheck_minutes=120,
            tier="tier0",
        )
    )
    orch_blk, api_blk, _ctx_blk, bh_blk, _dy_blk, _br_blk, store_blk = await _build_orchestrator(
        monkeypatch, tmp_path / "blk", bili_medias=[bili_15min], role_gate=blocked_gate
    )
    try:
        res_blk = await orch_blk.run_once(
            respect_min_gap=False,
            bypass_role_gate=False,
            is_background=True,
        )
        assert res_blk.status == "role_gate_blocked"
        assert bh_blk.popular_calls == 0
        assert api_blk.proactive.contact_calls == []
        assert orch_blk._next_recheck_minutes == 120
    finally:
        await store_blk.close()

    # Case B: Role Gate allows silent browse (`allow_browse=True, allow_share=False`)
    silent_gate = _StubRoleGate(
        RoleBrowseDecision(
            allow_browse=True,
            allow_share=False,
            share_count_hint=0,
            reason="用户正在开会，自己悄悄刷片",
            suggested_recheck_minutes=60,
            mood_keywords=["猫咪"],
            platform_preference="bilibili",
            tier="tier1_llm",
        )
    )
    orch_sil, api_sil, _ctx_sil, bh_sil, _dy_sil, br_sil, store_sil = await _build_orchestrator(
        monkeypatch, tmp_path / "sil", bili_medias=[bili_15min], role_gate=silent_gate
    )
    recorded_calls: list[dict[str, Any]] = []

    async def _mock_record(digest: Any, *, silent: bool = True, daily_activity_cap: int = 2, **_kw: Any) -> dict[str, Any]:
        recorded_calls.append({"media_id": digest.media_id, "silent": silent, "cap": daily_activity_cap})
        return {"ok": True, "w2_pushed": True, "w3_recorded": True}

    monkeypatch.setattr(br_sil, "record_watch_to_companion", _mock_record)
    try:
        res_sil = await orch_sil.run_once(respect_min_gap=False, bypass_role_gate=False)
        assert res_sil.status == "watched_silent"
        assert res_sil.watched_count == 1
        assert res_sil.shared_count == 0
        assert "猫咪" in bh_sil.search_queries
        # ZERO proactive contacts sent!
        assert api_sil.proactive.contact_calls == []
        # W2 + W3 write-back called with silent=True!
        assert recorded_calls == [{"media_id": "BV1LONG000015", "silent": True, "cap": 2}]
    finally:
        await store_sil.close()


@pytest.mark.asyncio
async def test_organic_multi_video_pacing_and_abort_on_user_reply_or_skip(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Deterministic organic share count helper
    assert choose_organic_session_share_count(0, max_shares_per_session=3, remaining_daily_cap=5, available_candidates=3) == 0
    assert choose_organic_session_share_count(1, max_shares_per_session=3, remaining_daily_cap=5, available_candidates=3) == 1
    samples = {
        choose_organic_session_share_count(
            3, max_shares_per_session=3, remaining_daily_cap=5, available_candidates=3, rng=random.Random(s)
        )
        for s in range(30)
    }
    assert samples.issubset({1, 2, 3}) and 3 in samples

    medias: list[VideoMedia] = []
    for idx in range(1, 4):
        m = _sample_bili_media()
        m.media_id = f"BV1MULTI00000{idx}"
        m.bvid = f"BV1MULTI00000{idx}"
        m.title = f"有趣视频第 {idx} 条"
        m.duration_ms = 45_000
        m.video_codec = "avc"
        medias.append(m)

    # 1. User sends a new QQ message after video #1 -> MUST immediately abort videos #2 and #3!
    eager_gate = _StubRoleGate(
        RoleBrowseDecision(
            allow_browse=True,
            allow_share=True,
            share_count_hint=3,
            reason="心情很好很空闲",
            suggested_recheck_minutes=90,
            tier="tier1_llm",
        )
    )
    pcfg_fast = ProactiveConfig(
        browse_platforms=["bilibili"],
        browse_sources=["popular"],
        daily_share_limit=5,
        max_shares_per_session=3,
        multi_share_gap_min_s=0,
        multi_share_gap_max_s=0,
        bilibili_qq_share_mode="link_only",
    )
    orch, api, _ctx, _bh, _dy, bridge, store = await _build_orchestrator(
        monkeypatch,
        tmp_path / "abort_reply",
        bili_medias=medias,
        pcfg=pcfg_fast,
        role_gate=eager_gate,
        rng_seed=1,  # produces >= 2 target count
    )
    # Force session count to 3 so we deterministically verify abort after item #1
    monkeypatch.setattr(
        "video_watch.companion.proactive.choose_organic_session_share_count",
        lambda *_a, **_kw: 3,
    )
    user_ts_calls = [0]

    async def _user_replies_after_first(*_a: Any, **_kw: Any) -> str:
        user_ts_calls[0] += 1
        return "2026-12-08T10:00:00Z" if user_ts_calls[0] == 1 else "2026-12-08T10:02:30Z"

    monkeypatch.setattr(bridge, "get_latest_user_input_at", _user_replies_after_first)
    try:
        res = await orch.run_once(respect_min_gap=False, bypass_role_gate=False)
        assert res.status == "shared"
        assert res.shared_count == 1  # aborted remaining 2 items!
        assert len(api.proactive.contact_calls) == 1
        assert any("新消息" in n for n in res.notes)
    finally:
        await store.close()

    # 2. Companion skips item #1 -> MUST immediately abort items #2 and #3!
    orch2, api2, _ctx2, _bh2, _dy2, _br2, store2 = await _build_orchestrator(
        monkeypatch,
        tmp_path / "abort_skip",
        bili_medias=medias,
        pcfg=pcfg_fast,
        role_gate=eager_gate,
        contact_ref="contact-skipped:quiet_hours",
    )
    try:
        res2 = await orch2.run_once(respect_min_gap=False, bypass_role_gate=False)
        assert res2.shared_count == 0
        assert res2.watched_count == 1
        assert len(api2.proactive.contact_calls) == 1  # NEVER tried item #2 or #3!
        assert any("立即中止" in n for n in res2.notes)
    finally:
        await store2.close()


# ---------------------------------------------------------------------------
# 5. Scoring Preference & Retired Bilibili DM Adapter Static Guard
# ---------------------------------------------------------------------------


def test_score_candidate_applies_mood_and_platform_preference() -> None:
    c_bili = BrowseCandidate.from_media(_sample_bili_media())
    c_dy = BrowseCandidate.from_media(_sample_douyin_media())
    ok1, s1, r1 = score_browse_candidate(
        c_bili,
        interests=[],
        max_duration_s=1200.0,
        mood_keywords=["B站"],
        preferred_platform="bilibili",
    )
    ok2, s2, _r2 = score_browse_candidate(
        c_dy,
        interests=[],
        max_duration_s=300.0,
        mood_keywords=["B站"],
        preferred_platform="bilibili",
    )
    assert ok1 and ok2 and s1 > s2
    assert "pref=bilibili" in r1


def test_main_py_retires_bilibili_dm_adapter_and_wires_role_gate() -> None:
    main_src = (PLUGIN_ROOT / "main.py").read_text(encoding="utf-8")
    assert 'PLUGIN_VERSION = "1.5.6"' in main_src
    assert "RoleBrowseGate" in main_src
    assert "RoleGateConfig" in main_src
    assert "self.role_gate" in main_src
    assert "BilibiliAuthManager" in main_src
    assert "BilibiliHttpClient" in main_src
    # Bilibili DM platform adapter MUST NOT be imported or bound in main.py!
    assert "bilibili.dm_adapter" not in main_src
    assert "bind_bilibili_runtime" not in main_src
    assert "BilibiliDmClient" not in main_src


@pytest.mark.asyncio
async def test_video_watch_plugin_initialize_apply_config_and_terminate_lifecycle(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Exercise actual VideoWatchPlugin.initialize() -> apply_config_update() -> terminate()."""
    import importlib.util
    import sys

    # Provide lightweight AstrBot API stubs only if AstrBot is not installed in unit-test venv
    stub_names: list[str] = []
    if "astrbot" not in sys.modules:
        class _DummyFilter:
            class PermissionType:
                ADMIN = "admin"

            @staticmethod
            def on_llm_request(**_kw: Any):
                return lambda fn: fn

            @staticmethod
            def llm_tool(**_kw: Any):
                return lambda fn: fn

            @staticmethod
            def command_group(_name: str):
                def _dec(fn: Any) -> Any:
                    def _command(*_a: Any, **_kw: Any):
                        return lambda sub: sub
                    fn.command = _command
                    return fn
                return _dec

            @staticmethod
            def permission_type(*_a: Any, **_kw: Any):
                return lambda fn: fn

        class _DummyStar:
            def __init__(self, context: Any) -> None:
                self.context = context

        class _DummyStarTools:
            @staticmethod
            def get_data_dir(_name: str) -> Path:
                d = tmp_path / "plugin_data"
                d.mkdir(parents=True, exist_ok=True)
                return d

        class _DummyComp:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                self.args = args
                self.kwargs = kwargs

            @classmethod
            def fromFileSystem(cls, p: str) -> Any:
                return cls(path=p)

        astrbot_mod = types.ModuleType("astrbot")
        api_mod = types.ModuleType("astrbot.api")
        api_mod.AstrBotConfig = dict  # type: ignore[attr-defined]
        api_mod.logger = types.SimpleNamespace(
            info=lambda *a, **k: None,
            warning=lambda *a, **k: None,
            error=lambda *a, **k: None,
            debug=lambda *a, **k: None,
            exception=lambda *a, **k: None,
        )  # type: ignore[attr-defined]
        event_mod = types.ModuleType("astrbot.api.event")
        event_mod.AstrMessageEvent = object  # type: ignore[attr-defined]
        event_mod.filter = _DummyFilter  # type: ignore[attr-defined]
        mc_mod = types.ModuleType("astrbot.api.message_components")
        mc_mod.Image = _DummyComp  # type: ignore[attr-defined]
        mc_mod.Plain = _DummyComp  # type: ignore[attr-defined]
        prov_mod = types.ModuleType("astrbot.api.provider")
        prov_mod.ProviderRequest = object  # type: ignore[attr-defined]
        star_mod = types.ModuleType("astrbot.api.star")
        star_mod.Context = object  # type: ignore[attr-defined]
        star_mod.Star = _DummyStar  # type: ignore[attr-defined]
        star_mod.StarTools = _DummyStarTools  # type: ignore[attr-defined]
        core_mod = types.ModuleType("astrbot.core")
        core_msg_mod = types.ModuleType("astrbot.core.message")
        core_mer_mod = types.ModuleType("astrbot.core.message.message_event_result")
        core_mer_mod.MessageChain = _DummyComp  # type: ignore[attr-defined]

        for name, mod in (
            ("astrbot", astrbot_mod),
            ("astrbot.api", api_mod),
            ("astrbot.api.event", event_mod),
            ("astrbot.api.message_components", mc_mod),
            ("astrbot.api.provider", prov_mod),
            ("astrbot.api.star", star_mod),
            ("astrbot.core", core_mod),
            ("astrbot.core.message", core_msg_mod),
            ("astrbot.core.message.message_event_result", core_mer_mod),
        ):
            monkeypatch.setitem(sys.modules, name, mod)
            stub_names.append(name)

    spec = importlib.util.spec_from_file_location(
        "_video_watch_main_lifecycle_test",
        PLUGIN_ROOT / "main.py",
    )
    assert spec is not None and spec.loader is not None
    main_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(main_mod)

    class _MinimalContext:
        def __init__(self) -> None:
            self.registered_web_apis: list[tuple[str, Any, list[str], str]] = []
            self.platform_manager = types.SimpleNamespace(get_insts=lambda: [])

        def register_web_api(self, route: str, handler: Any, methods: list[str], desc: str) -> None:
            self.registered_web_apis.append((route, handler, methods, desc))

        def get_config(self) -> dict[str, Any]:
            return {"platform": []}

    ctx = _MinimalContext()
    cfg: dict[str, Any] = {
        "proactive": {
            "auto_browse_enabled": False,
            "bilibili_qq_share_mode": "smart_video_miniapp_link",
        },
        "role_gate": {
            "gate_mode": "auto",
            "allow_silent_browse": True,
        },
    }
    plugin = main_mod.VideoWatchPlugin(ctx, cfg)
    monkeypatch.setattr(plugin, "_resolve_data_dir", lambda: tmp_path / "vw_data")

    await plugin.initialize()
    try:
        assert plugin.PLUGIN_VERSION == "1.5.6"
        assert plugin.role_gate is not None
        assert plugin.proactive is not None
        assert plugin.proactive.role_gate is plugin.role_gate
        assert plugin.bili_auth is not None
        assert plugin.bili_http_client is not None
        assert plugin.bili_dm_client is None
        assert len(ctx.registered_web_apis) >= 19

        # Hot-reload config via apply_config_update()
        cfg["role_gate"]["gate_mode"] = "off"
        cfg["proactive"]["bilibili_qq_share_mode"] = "link_only"
        await plugin.apply_config_update()
        assert plugin.role_gate.config.gate_mode == "off"
        assert plugin.proactive.proactive_config.bilibili_qq_share_mode == "link_only"
    finally:
        await plugin.terminate()
        assert ctx.registered_web_apis == []

