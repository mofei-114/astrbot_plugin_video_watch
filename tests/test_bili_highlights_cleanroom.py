"""Clean-room tests for Bilibili highlights PR:
1. Comment-section real @-mention owner (`at_name_to_mid` + `plat=1`, zero-retry POST)
   and two-checkpoint dual-view shadowban verification (`CommentVisibilityVerifier`).
2. Bilibili favorites folder feed pool (`parse_bili_fav_folder_id`, `fetch_fav_folder_videos`,
   `is_valid_ai_subtitle_url`, proactive `fav` source priority & skipped-UP immunity).
3. Editable persona-driven interest profile (`InterestProfile`, non-destructive draft merge,
   soft candidate ranking, LLM drafting, SQLite persistence, and Web API endpoints).
4. Visual cover card wall, multi-dimensional `GET /history` filtering, one-click `POST /history/retry`,
   and 6-theme CSS token hygiene + DOM/JS contract checks.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import re
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest

from video_watch.companion.interest_profile import (
    InterestProfile,
    draft_interest_profile_from_persona,
    parse_interest_draft_json,
)
from video_watch.companion.proactive import (
    ProactiveBrowseOrchestrator,
    ProactiveConfig,
)
from video_watch.models import VideoDigest, VideoMedia, WatchConfig
from video_watch.providers.bilibili.auth import BilibiliAuthManager
from video_watch.providers.bilibili.comment_client import (
    BILI_REPLY_ADD_URL,
    BILI_REPLY_MAIN_URL,
    BilibiliCommentClient,
    build_at_mention_payload,
)
from video_watch.providers.bilibili.comment_verify import (
    CommentVisibilityVerifier,
    classify_dual_view_visibility,
)
from video_watch.providers.bilibili.http_client import (
    BilibiliHttpClient,
    is_valid_ai_subtitle_url,
    parse_bili_fav_folder_id,
)
from video_watch.store import WatchStore
from video_watch.web.api import VideoWatchWebAPI

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
DASHBOARD_DIR = PLUGIN_ROOT / "views" / "dashboard"


def _make_logged_in_auth(tmp_path: Path) -> BilibiliAuthManager:
    auth = BilibiliAuthManager(tmp_path)
    auth.buvid3 = "demo_buvid3"
    auth.buvid4 = "demo_buvid4"
    auth.buvid_fetched_at = 9_999_999_999.0
    auth._sessdata = "demo_sessdata_token"
    auth._bili_jct = "demo_csrf_jct"
    auth._dede_user_id = "900001"
    auth._mid = 900001
    auth._uname = "演示小号"
    return auth


class _FakeReq:
    def __init__(
        self,
        *,
        username: str = "admin",
        query: dict[str, str] | None = None,
        body: dict[str, Any] | None = None,
    ) -> None:
        self.username = username
        self.query = dict(query or {})
        self._body = dict(body or {})

    async def json(self, default: Any = None) -> Any:
        return dict(self._body) if self._body is not None else default


# =====================================================================
# 1. Comment-section real @-mention owner & two-checkpoint verifier
# =====================================================================


def test_build_at_mention_payload_strict_binding_and_truncation() -> None:
    msg, mapping = build_at_mention_payload(
        "这条猫咖视频超级治愈，快来看！",
        owner_mid="12345678",
        owner_name="星海旅人",
    )
    assert msg.startswith("@星海旅人 ")
    assert mapping == {"星海旅人": 12345678}

    # If @owner_name is already present, do not duplicate it
    msg2, mapping2 = build_at_mention_payload(
        "快来看 @星海旅人 这个转场太丝滑了",
        owner_mid=12345678,
        owner_name="@星海旅人",
    )
    assert msg2.count("@星海旅人") == 1
    assert mapping2 == {"星海旅人": 12345678}

    # Long messages preserve @mention when truncated
    long_msg, _ = build_at_mention_payload("甲" * 400, owner_mid="12345678", owner_name="星海旅人", max_chars=40)
    assert len(long_msg) <= 40
    assert "@星海旅人" in long_msg

    # Invalid mid or empty nickname rejected
    with pytest.raises(ValueError):
        build_at_mention_payload("hi", owner_mid="not_a_num", owner_name="星海旅人")
    with pytest.raises(ValueError):
        build_at_mention_payload("hi", owner_mid="123456", owner_name="   ")


@pytest.mark.asyncio
async def test_post_video_comment_real_at_mention_and_zero_retry_on_timeout(tmp_path: Path) -> None:
    auth = _make_logged_in_auth(tmp_path)
    captured_forms: list[dict[str, list[str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == BILI_REPLY_ADD_URL
        form = parse_qs(request.content.decode("utf-8"))
        captured_forms.append(form)
        return httpx.Response(
            200,
            json={
                "code": 0,
                "message": "0",
                "data": {
                    "rpid": 888999001,
                    "reply": {
                        "rpid": 888999001,
                        "content": {
                            "message": form["message"][0],
                            "members": [{"mid": "12345678", "uname": "星海旅人"}],
                        },
                    },
                },
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as mock_http:
        client = BilibiliCommentClient(auth, WatchConfig(), http_client=mock_http)
        msg, mapping = build_at_mention_payload("超赞的手冲教程", owner_mid="12345678", owner_name="星海旅人")
        res = await client.post_video_comment(
            oid=456789,
            message=msg,
            uri="https://www.bilibili.com/video/BV1test00001",
            at_name_to_mid=mapping,
        )

    assert res["ok"] is True
    assert res["rpid"] == 888999001
    assert res["at_verified_in_response"] is True
    assert len(captured_forms) == 1
    form = captured_forms[0]
    assert form["plat"] == ["1"]
    assert form["oid"] == ["456789"]
    assert form["type"] == ["1"]
    assert form["csrf"] == ["demo_csrf_jct"]
    assert json.loads(form["at_name_to_mid"][0]) == {"星海旅人": 12345678}

    # Timeout MUST NEVER be retried (prevents duplicate comments / 12051)
    timeout_calls = 0

    def timeout_handler(_request: httpx.Request) -> httpx.Response:
        nonlocal timeout_calls
        timeout_calls += 1
        raise httpx.ReadTimeout("simulated network timeout")

    async with httpx.AsyncClient(transport=httpx.MockTransport(timeout_handler)) as mock_http2:
        client2 = BilibiliCommentClient(auth, WatchConfig(), http_client=mock_http2)
        res2 = await client2.post_video_comment(
            oid=456789,
            message="@星海旅人 测试超时",
            at_name_to_mid={"星海旅人": 12345678},
        )
    assert res2["ok"] is False
    assert res2["status"] == "timeout"
    assert timeout_calls == 1


@pytest.mark.asyncio
async def test_check_comment_visibility_guest_has_no_cookie_and_auth_has_cookie(tmp_path: Path) -> None:
    auth = _make_logged_in_auth(tmp_path)
    seen_requests: list[tuple[bool, str, dict[str, str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url).startswith(BILI_REPLY_MAIN_URL)
        has_cookie = "cookie" in {k.lower() for k in request.headers.keys()}
        seen_requests.append((has_cookie, request.headers.get("Cookie", ""), dict(request.url.params)))
        if not has_cookie:
            # Guest view cannot see shadowbanned comment
            return httpx.Response(200, json={"code": 0, "data": {"replies": []}})
        # Logged-in view CAN see the comment
        return httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "replies": [
                        {"rpid": 777666, "invisible": False, "folder": {"is_folded": False}},
                    ]
                },
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as mock_http:
        client = BilibiliCommentClient(auth, WatchConfig(), http_client=mock_http)
        anon = await client.check_comment_visibility(oid=1001, rpid=777666, authenticated=False)
        logged = await client.check_comment_visibility(oid=1001, rpid=777666, authenticated=True)

    assert len(seen_requests) == 2
    assert seen_requests[0][0] is False
    assert seen_requests[0][2]["seek_rpid"] == "777666"
    assert seen_requests[1][0] is True
    assert "SESSDATA=demo_sessdata_token" in seen_requests[1][1]
    assert anon["checked"] is True and anon["found"] is False
    assert logged["checked"] is True and logged["found"] is True
    assert classify_dual_view_visibility(anon, logged) == "shadow_hidden"


@pytest.mark.asyncio
async def test_comment_visibility_verifier_two_checkpoints_and_clean_close(tmp_path: Path) -> None:
    store = WatchStore(tmp_path / "verify.db")
    await store.initialize()

    # Case 1: Early-exit visible at Checkpoint 1
    class _VisibleClient:
        def __init__(self) -> None:
            self.calls: list[bool] = []

        async def check_comment_visibility(
            self,
            *,
            oid: int,
            rpid: int,
            reply_type: int = 1,
            authenticated: bool = False,
            uri: str = "",
        ) -> dict[str, Any]:
            self.calls.append(authenticated)
            return {"checked": True, "found": True, "folded": False, "invisible": False, "code": 0}

    sleeps: list[float] = []

    async def fake_sleep(sec: float) -> None:
        sleeps.append(sec)

    v1 = CommentVisibilityVerifier(
        _VisibleClient(),
        store=store,
        checkpoint1_delay_s=35.0,
        checkpoint2_delay_s=600.0,
        sleep_fn=fake_sleep,
    )
    t1 = v1.schedule_verification(rpid=101, oid=5001, bvid="BV1vis00001", owner_mid="12345", at_verified=True)
    assert t1 is not None
    await t1
    rec1 = v1.get_recent_records(limit=5)[0]
    assert rec1["status"] == "visible"
    assert rec1["checkpoint1_status"] == "visible"
    assert rec1["checkpoint2_status"] == ""
    assert sleeps == [35.0]  # Exited early after CP1 without sleeping to CP2

    # Case 2: Missing from anon at CP1 and CP2, present in auth -> shadow_hidden
    class _ShadowClient:
        async def check_comment_visibility(
            self,
            *,
            oid: int,
            rpid: int,
            reply_type: int = 1,
            authenticated: bool = False,
            uri: str = "",
        ) -> dict[str, Any]:
            return {"checked": True, "found": bool(authenticated), "folded": False, "invisible": False, "code": 0}

    sleeps2: list[float] = []

    async def fake_sleep2(sec: float) -> None:
        sleeps2.append(sec)

    v2 = CommentVisibilityVerifier(
        _ShadowClient(),
        store=store,
        checkpoint1_delay_s=35.0,
        checkpoint2_delay_s=600.0,
        sleep_fn=fake_sleep2,
    )
    t2 = v2.schedule_verification(rpid=202, oid=5002, bvid="BV1shd00002", owner_mid="12345", at_verified=True)
    assert t2 is not None
    await t2
    rec2 = v2.get_recent_records(limit=5)[0]
    assert rec2["status"] == "shadow_hidden"
    assert rec2["checkpoint1_status"] == "shadow_hidden"
    assert rec2["checkpoint2_status"] == "shadow_hidden"
    assert sleeps2 == [35.0, 565.0]

    # Persisted in SQLite audit table
    persisted = await store.list_comment_verifications(limit=10)
    by_rpid = {int(r["rpid"]): r for r in persisted}
    assert by_rpid[101]["status"] == "visible"
    assert by_rpid[202]["status"] == "shadow_hidden"

    # Case 3: Background task strong-ref + clean close() cancels in-flight tasks
    started = asyncio.Event()

    async def blocking_sleep(_sec: float) -> None:
        started.set()
        await asyncio.sleep(60.0)

    v3 = CommentVisibilityVerifier(_ShadowClient(), store=store, sleep_fn=blocking_sleep)
    v3.schedule_verification(rpid=303, oid=5003, bvid="BV1can00003")
    await asyncio.wait_for(started.wait(), timeout=2.0)
    assert v3.inflight_count == 1
    await v3.close()
    assert v3.inflight_count == 0
    await store.close()


@pytest.mark.asyncio
async def test_proactive_share_via_bili_comment_at_respects_score_and_daily_cap(tmp_path: Path) -> None:
    store = WatchStore(tmp_path / "pro_at.db")
    await store.initialize()

    posted: list[dict[str, Any]] = []
    scheduled: list[dict[str, Any]] = []

    class _FakeCommentClient:
        auth = SimpleNamespace(is_logged_in=lambda: True)

        async def post_video_comment(self, **kwargs: Any) -> dict[str, Any]:
            posted.append(kwargs)
            return {
                "ok": True,
                "rpid": 999111,
                "at_verified_in_response": True,
                "code": 0,
                "status": "posted",
            }

    class _FakeVerifier:
        def schedule_verification(self, **kwargs: Any) -> None:
            scheduled.append(kwargs)

    cfg = ProactiveConfig(
        enable_bili_comment_at_share=True,
        bili_comment_at_owner_mid="123456",
        bili_comment_at_owner_name="星海旅人",
        bili_comment_at_min_score=8.5,
        bili_comment_at_daily_limit=1,
        bili_comment_verify_enabled=True,
    )
    orch = ProactiveBrowseOrchestrator(
        http_transport=SimpleNamespace(),  # type: ignore[arg-type]
        browser_transport=None,
        watch_service=SimpleNamespace(),  # type: ignore[arg-type]
        bridge=SimpleNamespace(),  # type: ignore[arg-type]
        store=store,
        watch_config=WatchConfig(),
        proactive_config=cfg,
        bili_http_client=SimpleNamespace(),  # type: ignore[arg-type]
        bili_comment_client=_FakeCommentClient(),
        comment_verifier=_FakeVerifier(),  # type: ignore[arg-type]
    )

    low_digest = VideoDigest(
        platform="bilibili",
        media_id="BV1low00001",
        title_or_desc="一般般的视频",
        summary="还行",
        self_score=7.5,
    )
    low_media = VideoMedia(platform="bilibili", media_id="BV1low00001", aid=10001)
    res_low = await orch.share_via_bili_comment_at(low_digest, media=low_media, reason="看看这个")
    assert res_low.accepted is False
    assert res_low.reason == "below_comment_at_min_score"
    assert len(posted) == 0

    high_digest = VideoDigest(
        platform="bilibili",
        media_id="BV1top00002",
        title_or_desc="超棒的动画短片",
        summary="美术太绝了",
        taste_reason="美术风格超级惊艳，强烈推荐！",
        self_score=9.1,
        share_url="https://www.bilibili.com/video/BV1top00002",
    )
    high_media = VideoMedia(platform="bilibili", media_id="BV1top00002", aid=20002)
    res_ok = await orch.share_via_bili_comment_at(high_digest, media=high_media)
    assert res_ok.accepted is True
    assert len(posted) == 1
    assert posted[0]["at_name_to_mid"] == {"星海旅人": 123456}
    assert len(scheduled) == 1
    assert scheduled[0]["rpid"] == 999111

    # Record verification row -> daily usage = 1 hits daily_cap = 1
    await store.upsert_comment_verification(
        {"rpid": 999111, "oid": 20002, "bvid": "BV1top00002", "owner_mid": "123456", "status": "pending"}
    )
    res_cap = await orch.share_via_bili_comment_at(high_digest, media=high_media)
    assert res_cap.accepted is False
    assert res_cap.reason.startswith("daily_cap_reached")
    await store.close()


# =====================================================================
# 2. Bilibili favorites folder feed pool & AI subtitle URL validation
# =====================================================================


def test_parse_bili_fav_folder_id_and_ai_subtitle_url_guard() -> None:
    assert parse_bili_fav_folder_id("1234567890") == "1234567890"
    assert parse_bili_fav_folder_id("ml987654321") == "987654321"
    assert parse_bili_fav_folder_id("https://space.bilibili.com/100/favlist?fid=55667788&ftype=create") == "55667788"
    assert parse_bili_fav_folder_id("https://api.bilibili.com/x/v3/fav/resource/list?media_id=44556677") == "44556677"
    assert parse_bili_fav_folder_id("not-a-folder") == ""

    assert is_valid_ai_subtitle_url("https://aisubtitle.hdslb.com/bfs/ai_subtitle/prod/12345678909876543210abcd.json", 1234567890, 9876543210) is True
    assert is_valid_ai_subtitle_url("https://aisubtitle.hdslb.com/bfs/ai_subtitle/prod/99999999998888888888abcd.json", 1234567890, 9876543210) is False
    assert is_valid_ai_subtitle_url("", 1234567890, 9876543210) is False


@pytest.mark.asyncio
async def test_fetch_fav_folder_videos_skips_invalid_entries_and_sets_source_and_cover(tmp_path: Path) -> None:
    auth = _make_logged_in_auth(tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        assert "x/v3/fav/resource/list" in str(request.url)
        assert request.url.params["media_id"] == "33445566"
        return httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "info": {"title": "周末安利池"},
                    "medias": [
                        {
                            "bvid": "BV1good00001",
                            "id": 111,
                            "attr": 0,
                            "type": 2,
                            "title": "冬日手作热红酒教程",
                            "intro": "适合圣诞夜",
                            "cover": "http://i0.hdslb.com/bfs/archive/good1.jpg",
                            "duration": 240,
                            "upper": {"mid": 555, "name": "治愈厨房"},
                            "cnt_info": {"play": 12345, "collect": 888},
                        },
                        {
                            "bvid": "BV1dead00002",
                            "id": 222,
                            "attr": 9,
                            "type": 2,
                            "title": "已失效视频",
                            "cover": "",
                            "duration": 0,
                            "upper": {"mid": 666, "name": "未知"},
                        },
                        {
                            "bvid": "BV1dead00003",
                            "id": 333,
                            "attr": 0,
                            "type": 2,
                            "title": "已失效视频",
                            "cover": "",
                            "duration": 0,
                            "upper": {"mid": 777, "name": "未知"},
                        },
                    ],
                },
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as mock_http:
        client = BilibiliHttpClient(auth, WatchConfig(), http_client=mock_http)
        items = await client.fetch_fav_folder_videos(
            "https://space.bilibili.com/99/favlist?fid=33445566",
            limit=10,
        )

    assert len(items) == 1
    item = items[0]
    assert item.media_id == "BV1good00001"
    assert item.source_channel == "bili_fav"
    assert item.cover_url == "https://i0.hdslb.com/bfs/archive/good1.jpg"
    assert item.tags == ["周末安利池"]


# =====================================================================
# 3. Editable persona-driven interest profile & soft ranking
# =====================================================================


@pytest.mark.asyncio
async def test_interest_profile_merge_soft_rank_draft_and_store(tmp_path: Path) -> None:
    profile = InterestProfile.from_dict(
        {
            "interests": [{"topic": "独立音乐", "source": "manual", "evidence": "手写保留"}],
            "dislikes": [{"topic": "硬广带货", "source": "manual", "evidence": "手写避雷"}],
            "explore_seeds": [],
        }
    )

    # Non-destructive merge appends new entries while never overwriting manual entries
    merged = profile.merge_draft_entries(
        interests=[
            {"topic": "独立音乐", "evidence": "试图覆盖的草案"},
            {"topic": "治愈猫咖", "evidence": "来自人设"},
        ],
        dislikes=[{"topic": "引战吐槽", "evidence": "来自人设"}],
        explore_seeds=[{"topic": "胶片摄影", "evidence": "相邻美学"}],
        persona_name="晴日",
    )
    assert len(merged.interests) == 2
    assert merged.interests[0].source == "manual"
    assert merged.interests[0].evidence == "手写保留"
    assert merged.interests[1].topic == "治愈猫咖"
    assert merged.interests[1].source == "persona_draft"

    # Soft ranking boosts liked/explore and softens disliked without hard exclusion
    boost_delta, boost_note = merged.soft_rank_adjustment("雨夜治愈猫咖与独立音乐日常")
    assert boost_delta > 0
    assert "profile_interest" in boost_note

    pen_delta, pen_note = merged.soft_rank_adjustment("全程硬广带货抽奖")
    assert pen_delta < 0
    assert "profile_dislike" in pen_note

    prompt_txt = merged.to_prompt_summary()
    assert "独立音乐" in prompt_txt and "硬广带货" in prompt_txt and "胶片摄影" in prompt_txt

    # JSON parser strips <think> and fences cleanly
    parsed = parse_interest_draft_json(
        "<think>reasoning</think>\n```json\n"
        '{"interests":[{"topic":"手冲咖啡","evidence":"喜欢慢节奏饮品"}],'
        '"dislikes":[{"topic":"标题党","evidence":"讨厌浮夸"}],'
        '"explore_seeds":[{"topic":"自然纪录片","evidence":"安静治愈"}]}\n```'
    )
    assert parsed["interests"][0]["topic"] == "手冲咖啡"
    assert parsed["dislikes"][0]["topic"] == "标题党"
    assert parsed["explore_seeds"][0]["topic"] == "自然纪录片"

    # LLM drafting invokes provider cleanly
    class _FakeCtx:
        async def llm_generate(self, **_kwargs: Any) -> Any:
            return SimpleNamespace(
                completion_text='{"interests":[{"topic":"手作烘焙","evidence":"设定提到爱烤点心"}],"dislikes":[],"explore_seeds":[{"topic":"陶艺Vlog","evidence":"手作延展"}]}'
            )

    drafted = await draft_interest_profile_from_persona(
        "性格温和，喜欢在雨天听轻音乐、做手作烘焙。",
        persona_name="晴日",
        context=_FakeCtx(),
        provider_id="demo_llm",
    )
    assert drafted["interests"][0]["topic"] == "手作烘焙"
    assert drafted["explore_seeds"][0]["topic"] == "陶艺Vlog"

    # SQLite round-trip
    store = WatchStore(tmp_path / "profile.db")
    await store.initialize()
    await store.save_interest_profile(merged.to_dict())
    loaded_raw = await store.get_interest_profile()
    loaded = InterestProfile.from_dict(loaded_raw)
    assert loaded.all_interest_topics() == ["独立音乐", "治愈猫咖"]
    assert loaded.all_dislike_topics() == ["硬广带货", "引战吐槽"]
    assert loaded.all_explore_topics() == ["胶片摄影"]
    await store.close()


# =====================================================================
# 4. Cover card wall, multi-filter GET /history, POST /history/retry & Web API
# =====================================================================


@pytest.mark.asyncio
async def test_web_api_history_filters_retry_and_interest_profile_routes(tmp_path: Path) -> None:
    store = WatchStore(tmp_path / "web_highlights.db")
    await store.initialize()

    # Seed 3 diverse rows: a watched fav-folder love video with cover, a failed video, and a low-score video
    fav_digest = VideoDigest(
        platform="bilibili",
        media_id="BV1fav00001",
        title_or_desc="收藏夹安利的治愈动画",
        author_name="动画工坊",
        duration_s=185,
        summary="画面光影非常温柔",
        impression="看完心情很好",
        self_score=9.2,
        persona_affinity="love",
        taste_reason="色调温暖治愈",
        tname="动画",
        cover_url="https://i0.hdslb.com/bfs/archive/fav1.jpg",
        share_url="https://www.bilibili.com/video/BV1fav00001",
    )
    await store.record_discovered(
        "bilibili:BV1fav00001",
        platform="bilibili",
        title=fav_digest.title_or_desc,
        cover_url=fav_digest.cover_url,
        share_url=fav_digest.share_url,
        source_channel="bili_fav",
    )
    await store.mark_watched("bilibili:BV1fav00001", fav_digest, source_channel="bili_fav")

    await store.record_discovered(
        "bilibili:BV1err00002",
        platform="bilibili",
        title="网络波动失败的视频",
        cover_url="https://i0.hdslb.com/bfs/archive/err2.jpg",
        share_url="https://www.bilibili.com/video/BV1err00002",
        source_channel="bili_rcmd",
    )
    await store.mark_failed("bilibili:BV1err00002", platform="bilibili", error="timeout during download")

    low_digest = VideoDigest(
        platform="douyin",
        media_id="739000000009",
        title_or_desc="平平无奇的测评",
        author_name="测试号",
        summary="节奏一般",
        self_score=4.5,
        persona_affinity="dislike",
        cover_url="https://p3.douyinpic.com/cover9.jpg",
        share_url="https://www.douyin.com/video/739000000009",
    )
    await store.mark_watched("douyin:739000000009", low_digest, source_channel="reactive")

    # Fake plugin exposing store, reactive, bridge, context
    retried_refs: list[str] = []

    class _FakeReactive:
        async def watch_ref(self, ref: str, **_kwargs: Any) -> Any:
            retried_refs.append(ref)
            d = VideoDigest(
                platform="bilibili",
                media_id="BV1err00002",
                title_or_desc="重试后看懂的视频",
                author_name="修复UP",
                summary="二次重试成功解析了画面与字幕",
                self_score=8.3,
                persona_affinity="like",
                cover_url="https://i0.hdslb.com/bfs/archive/err2.jpg",
                share_url="https://www.bilibili.com/video/BV1err00002",
            )
            await store.mark_watched("bilibili:BV1err00002", d, source_channel="webui_retry")
            return SimpleNamespace(digest=d)

    class _FakeBridge:
        async def build_persona_taste_profile_async(self) -> dict[str, str]:
            return {
                "persona_name": "晴日",
                "profile_text": "热爱手冲咖啡和治愈小猫，讨厌大喊大叫的标题党。",
                "source": "companion",
            }

    class _FakeCtx:
        async def llm_generate(self, **_kwargs: Any) -> Any:
            return SimpleNamespace(
                completion_text='{"interests":[{"topic":"手冲咖啡","evidence":"人设明确喜爱"}],"dislikes":[{"topic":"吵闹标题党","evidence":"人设反感"}],"explore_seeds":[]}'
            )

        def get_all_providers(self) -> list[Any]:
            return [
                SimpleNamespace(
                    meta=lambda: SimpleNamespace(id="demo_llm", model="demo-model", type="openai_chat_completion"),
                    modalities=["text"],
                )
            ]

    class _FakePlugin:
        def __init__(self) -> None:
            self.store = store
            self.reactive = _FakeReactive()
            self.bridge = _FakeBridge()
            self.context = _FakeCtx()
            self.config: dict[str, Any] = {"proactive": {}, "understanding": {}}

    req_holder: dict[str, _FakeReq] = {"req": _FakeReq(username="admin")}
    api = VideoWatchWebAPI(_FakePlugin(), request_getter=lambda: req_holder["req"])

    # 1. Multi-filter GET /history: source=fav + affinity=love + min_score=8
    req_holder["req"] = _FakeReq(
        query={"platform": "bilibili", "source": "fav", "affinity": "love", "min_score": "8"}
    )
    r_fav = await api.api_history()
    assert r_fav["status"] == "ok"
    assert len(r_fav["data"]["items"]) == 1
    card = r_fav["data"]["items"][0]
    assert card["media_key"] == "bilibili:BV1fav00001"
    assert card["cover_url"] == "https://i0.hdslb.com/bfs/archive/fav1.jpg"
    assert card["source_channel"] == "bili_fav"
    assert card["persona_affinity"] == "love"
    assert card["duration_s"] == 185

    # Filter state=failed returns only the failed card
    req_holder["req"] = _FakeReq(query={"state": "failed"})
    r_fail = await api.api_history()
    assert [it["media_key"] for it in r_fail["data"]["items"]] == ["bilibili:BV1err00002"]

    # 2. One-click POST /history/retry requires auth and recovers failed video with elapsed_s
    req_holder["req"] = _FakeReq(username="", body={"media_key": "bilibili:BV1err00002"})
    with pytest.raises(PermissionError):
        await api.api_history_retry()

    req_holder["req"] = _FakeReq(username="admin", body={"media_key": "bilibili:BV1err00002"})
    r_retry = await api.api_history_retry()
    assert r_retry["status"] == "ok"
    assert r_retry["data"]["media_key"] == "bilibili:BV1err00002"
    assert r_retry["data"]["elapsed_s"] > 0
    assert r_retry["data"]["item"]["state"] == "watched"
    assert retried_refs == ["https://www.bilibili.com/video/BV1err00002"]

    # 3. GET/POST /taste/profile & POST /taste/profile/draft
    req_holder["req"] = _FakeReq(
        body={
            "mode": "replace",
            "interests": [{"topic": "手作料理", "source": "manual", "evidence": "手写"}],
            "dislikes": [],
            "explore_seeds": [],
        }
    )
    r_save = await api.api_save_interest_profile()
    assert r_save["status"] == "ok"
    assert len(r_save["data"]["profile"]["interests"]) == 1

    req_holder["req"] = _FakeReq(body={})
    r_draft = await api.api_draft_interest_profile()
    assert r_draft["status"] == "ok"
    assert r_draft["data"]["count"] == 2

    # Merge draft without overwriting manual entry
    req_holder["req"] = _FakeReq(
        body={
            "mode": "merge",
            "interests": r_draft["data"]["draft"]["interests"],
            "dislikes": r_draft["data"]["draft"]["dislikes"],
            "explore_seeds": [],
        }
    )
    r_merge = await api.api_save_interest_profile()
    assert r_merge["status"] == "ok"
    topics = [e["topic"] for e in r_merge["data"]["profile"]["interests"]]
    assert topics == ["手作料理", "手冲咖啡"]

    req_holder["req"] = _FakeReq()
    r_get = await api.api_get_interest_profile()
    assert r_get["status"] == "ok"
    assert "手冲咖啡" in r_get["data"]["prompt_preview"]
    await store.close()


def test_dashboard_6_theme_token_hygiene_and_zero_inline_handlers() -> None:
    html = (DASHBOARD_DIR / "index.html").read_text(encoding="utf-8")
    css = (DASHBOARD_DIR / "styles.css").read_text(encoding="utf-8")
    js = (DASHBOARD_DIR / "app.js").read_text(encoding="utf-8")

    # All new card wall, detail modal, interest profile, and verification containers exist
    for dom_id in (
        "card-interest-profile",
        "interest-draft-panel",
        "interest-list-interests",
        "interest-list-dislikes",
        "interest-list-explore_seeds",
        "ci-verify-wrap",
        "ci-verify-list",
        "history-filter-state",
        "history-filter-affinity",
        "history-filter-source",
        "history-filter-score",
        "history-detail-modal",
    ):
        assert f'id="{dom_id}"' in html, f"Missing DOM ID in index.html: {dom_id}"

    # Zero inline event handlers in HTML or JS template literals (e.g. onerror=)
    assert not re.search(r"\sonerror\s*=", html, re.IGNORECASE)
    assert not re.search(r"\sonerror\s*=", js, re.IGNORECASE)

    # New CSS section uses CSS custom properties (var(--...)) — zero raw hex colors
    marker = "/* ==========================================================================\n   Editable Persona-Driven Interest Profile (6-theme token aligned)"
    idx = css.find(marker)
    assert idx != -1, "Expected new theme-aligned CSS section marker in styles.css"
    new_css = css[idx:]
    raw_hex = re.findall(r"#[0-9a-fA-F]{3,8}\b", new_css)
    assert raw_hex == [], f"Found hardcoded hex colors in new CSS rules (must use theme tokens): {raw_hex}"


# =============================================================================
# 7. Cover Wall URL Normalization, SSRF-Safe Cover Proxy & Lazy Legacy Backfill
# =============================================================================


def test_cover_url_normalization_and_allowlist_ssrf_guard() -> None:
    from video_watch.web.cover_helper import (
        extract_bvid_from_item,
        normalize_cover_url,
        sniff_raster_image_mime,
        validate_cover_proxy_url,
    )

    assert normalize_cover_url("//i0.hdslb.com/bfs/archive/a.jpg") == "https://i0.hdslb.com/bfs/archive/a.jpg"
    assert normalize_cover_url("http://i1.hdslb.com/bfs/archive/b.jpg") == "https://i1.hdslb.com/bfs/archive/b.jpg"
    assert normalize_cover_url("http://p3.douyinpic.com/img/c.webp") == "https://p3.douyinpic.com/img/c.webp"
    assert normalize_cover_url("javascript:alert(1)") == ""
    assert normalize_cover_url("file:///etc/passwd") == ""

    url_b, plat_b = validate_cover_proxy_url("http://i0.hdslb.com/bfs/archive/demo.jpg")
    assert url_b == "https://i0.hdslb.com/bfs/archive/demo.jpg"
    assert plat_b == "bilibili"

    url_d, plat_d = validate_cover_proxy_url("https://p3.douyinpic.com/img/demo.jpeg")
    assert url_d == "https://p3.douyinpic.com/img/demo.jpeg"
    assert plat_d == "douyin"

    for bad_url in (
        "https://evil.example.com/a.jpg",
        "https://hdslb.com.evil.com/a.jpg",
        "http://127.0.0.1/secret.jpg",
        "http://169.254.169.254/latest/meta-data/",
        "https://user:pass@i0.hdslb.com/a.jpg",
        "https://i0.hdslb.com:8443/a.jpg",
        "ftp://i0.hdslb.com/a.jpg",
    ):
        with pytest.raises(ValueError):
            validate_cover_proxy_url(bad_url)

    assert sniff_raster_image_mime(b"\xff\xd8\xff\xe0demo", "application/octet-stream") == "image/jpeg"
    assert sniff_raster_image_mime(b"<svg onload=alert(1)></svg>", "image/svg+xml") == ""
    assert sniff_raster_image_mime(b"<html>not image</html>", "text/html") == ""

    assert extract_bvid_from_item({"platform": "bilibili", "media_id": "BV1xx411c7mD"}) == "BV1xx411c7mD"
    assert extract_bvid_from_item(
        {"platform": "bilibili", "media_id": "", "share_url": "https://www.bilibili.com/video/BV1A4CuzZEiB"}
    ) == "BV1A4CuzZEiB"
    assert extract_bvid_from_item({"platform": "douyin", "media_id": "739000000001"}) == ""


@pytest.mark.asyncio
async def test_bili_http_client_fetch_cover_url_handles_code_zero(tmp_path: Path) -> None:
    from video_watch.models import WatchConfig
    from video_watch.providers.bilibili.auth import BilibiliAuthManager
    from video_watch.providers.bilibili.http_client import BilibiliHttpClient

    cfg = WatchConfig()
    auth = BilibiliAuthManager(tmp_path, config=cfg)
    client = BilibiliHttpClient(auth, cfg)

    async def _fake_api_get(url: str, *, params: Any = None, **_kwargs: Any) -> dict[str, Any]:
        if (params or {}).get("bvid") == "BV1A4CuzZEiB":
            return {"code": 0, "data": {"pic": "http://i0.hdslb.com/bfs/archive/real0.jpg"}}
        return {"code": -404, "message": "not found"}

    client._api_get = _fake_api_get  # type: ignore[method-assign]
    try:
        assert await client.fetch_cover_url("BV1A4CuzZEiB") == "https://i0.hdslb.com/bfs/archive/real0.jpg"
        assert await client.fetch_cover_url("BV1FKCLzqER1") == ""
        assert await client.fetch_cover_url("invalid") == ""
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_cover_proxy_fetcher_referer_cache_ssrf_and_svg_rejection(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx
    from video_watch.web.cover_helper import CoverProxyFetcher, verify_host_public_dns

    # 1. DNS guard blocks private/loopback IPs
    def _fake_private_dns(*_args: Any, **_kwargs: Any) -> list[Any]:
        return [(2, 1, 6, "", ("127.0.0.1", 443))]

    monkeypatch.setattr("video_watch.web.cover_helper.socket.getaddrinfo", _fake_private_dns)
    with pytest.raises(ValueError, match="内网|保留"):
        await verify_host_public_dns("i0.hdslb.com")

    # 2. Valid JPEG proxy uses Bilibili Referer and caches subsequent calls
    calls: list[tuple[str, str]] = []
    jpeg_bytes = b"\xff\xd8\xff\xe0" + b"\x00" * 64

    def _handler(request: httpx.Request) -> httpx.Response:
        calls.append((str(request.url), str(request.headers.get("referer") or "")))
        if "svg" in str(request.url):
            return httpx.Response(200, headers={"content-type": "image/svg+xml"}, content=b"<svg/>")
        if "redir_evil" in str(request.url):
            return httpx.Response(302, headers={"location": "https://evil.example.com/steal.jpg"})
        return httpx.Response(200, headers={"content-type": "image/jpeg"}, content=jpeg_bytes)

    transport = httpx.MockTransport(_handler)
    fetcher = CoverProxyFetcher()

    res1 = await fetcher.fetch_data_uri(
        "http://i0.hdslb.com/bfs/archive/valid.jpg",
        transport=transport,
    )
    assert res1["cached"] is False
    assert res1["content_type"] == "image/jpeg"
    assert res1["data_uri"].startswith("data:image/jpeg;base64,")
    assert len(calls) == 1
    assert calls[0][1] == "https://www.bilibili.com/"

    # Second hit comes straight from LRU cache
    res2 = await fetcher.fetch_data_uri(
        "https://i0.hdslb.com/bfs/archive/valid.jpg",
        transport=transport,
    )
    assert res2["cached"] is True
    assert len(calls) == 1

    # SVG and disallowed redirects are strictly rejected
    with pytest.raises(ValueError):
        await fetcher.fetch_data_uri("https://i0.hdslb.com/bfs/archive/bad.svg", transport=transport)
    with pytest.raises(ValueError):
        await fetcher.fetch_data_uri("https://i0.hdslb.com/bfs/archive/redir_evil.jpg", transport=transport)


@pytest.mark.asyncio
async def test_legacy_history_cover_backfill_persists_once_and_search_returns_covers(tmp_path: Path) -> None:
    store = WatchStore(tmp_path / "legacy_covers.db")
    await store.initialize()
    try:
        # Seed legacy Bilibili records with empty cover_url (simulating pre-cover-wall DB upgrade)
        d1 = VideoDigest(
            platform="bilibili",
            media_id="BV1A4CuzZEiB",
            title_or_desc="手冲咖啡入门教学",
            author_name="咖啡实验室",
            summary="讲解手冲水温与研磨度",
            self_score=8.7,
            persona_affinity="like",
            duration_s=240,
            share_url="https://www.bilibili.com/video/BV1A4CuzZEiB",
            cover_url="",
        )
        await store.mark_watched("bilibili:BV1A4CuzZEiB", d1, source_channel="bili_rcmd", cover_url="")
        row_before = await store.get_video("bilibili:BV1A4CuzZEiB")
        assert row_before is not None
        orig_updated_at = float(row_before["updated_at"])

        # Also seed a second legacy video whose upstream returns empty (deleted video -> negative cache)
        d2 = VideoDigest(
            platform="bilibili",
            media_id="BV1FKCLzqER1",
            title_or_desc="已失效的历史视频",
            author_name="测试UP",
            summary="旧摘要",
            share_url="https://www.bilibili.com/video/BV1FKCLzqER1",
            cover_url="",
        )
        await store.mark_watched("bilibili:BV1FKCLzqER1", d2, source_channel="bili_rcmd", cover_url="")

        fetched_bvids: list[str] = []

        class _FakeBiliHttp:
            async def fetch_cover_url(self, bvid: str) -> str:
                fetched_bvids.append(bvid)
                if bvid == "BV1A4CuzZEiB":
                    return "http://i0.hdslb.com/bfs/archive/coffee_cover.jpg"
                return ""

        class _FakePlugin:
            def __init__(self) -> None:
                self.store = store
                self.bili_http_client = _FakeBiliHttp()
                self.config: dict[str, Any] = {"memory": {}}

        req_holder: dict[str, _FakeReq] = {"req": _FakeReq(username="admin", query={"limit": "10"})}
        api = VideoWatchWebAPI(_FakePlugin(), request_getter=lambda: req_holder["req"])

        # 1. First GET /history backfills legacy Bilibili covers and normalizes http -> https
        r1 = await api.api_history()
        assert r1["status"] == "ok"
        by_key = {it["media_key"]: it for it in r1["data"]["items"]}
        assert by_key["bilibili:BV1A4CuzZEiB"]["cover_url"] == "https://i0.hdslb.com/bfs/archive/coffee_cover.jpg"
        assert by_key["bilibili:BV1FKCLzqER1"]["cover_url"] == ""
        assert set(fetched_bvids) == {"BV1A4CuzZEiB", "BV1FKCLzqER1"}

        # Persisted in SQLite WITHOUT bumping updated_at (historical timestamps stay intact!)
        row_after = await store.get_video("bilibili:BV1A4CuzZEiB")
        assert row_after is not None
        assert row_after["cover_url"] == "https://i0.hdslb.com/bfs/archive/coffee_cover.jpg"
        assert float(row_after["updated_at"]) == orig_updated_at

        # 2. Second GET /history makes ZERO upstream API calls (persisted + negative cached)
        fetched_bvids.clear()
        r2 = await api.api_history()
        assert r2["status"] == "ok"
        assert fetched_bvids == []

        # 3. GET /history/search includes cover_url & cover card metadata
        req_holder["req"] = _FakeReq(username="admin", query={"q": "手冲咖啡"})
        r_search = await api.api_history_search()
        assert r_search["status"] == "ok"
        assert len(r_search["data"]["items"]) >= 1
        hit = r_search["data"]["items"][0]
        assert hit["media_key"] == "bilibili:BV1A4CuzZEiB"
        assert hit["cover_url"] == "https://i0.hdslb.com/bfs/archive/coffee_cover.jpg"
        assert hit["persona_affinity"] == "like"
        assert hit["duration_s"] == 240

        # 4. Cover proxy route enforces operator auth and rejects disallowed hosts
        req_holder["req"] = _FakeReq(username="", query={"url": "https://i0.hdslb.com/bfs/archive/a.jpg"})
        with pytest.raises(PermissionError):
            await api.api_history_cover_proxy()

        req_holder["req"] = _FakeReq(username="admin", query={"url": "https://evil.example.com/a.jpg"})
        r_bad = await api.api_history_cover_proxy()
        assert r_bad["status"] == "error"
        assert r_bad["data"]["code"] == "invalid_cover_url"

        # 5. save_refreshed_digest & mark_skipped persist cover_url cleanly
        refreshed = VideoDigest(
            platform="bilibili",
            media_id="BV1FKCLzqER1",
            title_or_desc="重刷后的视频",
            author_name="测试UP",
            summary="重刷摘要",
            cover_url="//i2.hdslb.com/bfs/archive/refreshed.jpg",
        )
        await store.save_refreshed_digest("bilibili:BV1FKCLzqER1", refreshed)
        row_ref = await store.get_video("bilibili:BV1FKCLzqER1")
        assert row_ref is not None
        assert row_ref["cover_url"] == "https://i2.hdslb.com/bfs/archive/refreshed.jpg"

        await store.mark_skipped(
            "bilibili:BV1skip00001",
            platform="bilibili",
            reason="too_long",
            cover_url="http://i0.hdslb.com/bfs/archive/skip1.jpg",
        )
        row_skip = await store.get_video("bilibili:BV1skip00001")
        assert row_skip is not None
        assert row_skip["cover_url"] == "https://i0.hdslb.com/bfs/archive/skip1.jpg"
    finally:
        await store.close()
