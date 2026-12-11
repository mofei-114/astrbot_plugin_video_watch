"""Tests for Issue #21 (comment watch write-back) and Issue #22 (Douyin comment client & interactor)."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from video_watch.companion.comment_interact import (
    BilibiliCommentInteractor,
    CommentInteractConfig,
    DOUYIN_COMMENT_RISK_CIRCUIT,
    DOUYIN_COMMENT_RISK_COOLDOWN_S,
    DouyinCommentInteractor,
    douyin_identity_matches,
    normalize_douyin_identifier,
    parse_douyin_whitelist_bindings,
)
from video_watch.models import MediaPlatform, VideoDigest
from video_watch.providers.bilibili.comment_client import CommentInboxItem
from video_watch.providers.douyin import (
    DouyinCommentClient,
    DouyinCommentInboxItem,
    build_reply_publish_params,
    detect_payload_risk,
    parse_notice_list_payload,
)
from video_watch.providers.base import CaptchaError
from video_watch.store import WatchStore


# =====================================================================
# Helpers & Fakes (all synthetic test IDs, zero real UIDs/secrets)
# =====================================================================


def _shanghai_day(ts: float) -> str:
    return datetime.fromtimestamp(float(ts), tz=timezone(timedelta(hours=8))).strftime("%Y-%m-%d")


def _make_digest(
    *,
    platform: MediaPlatform = "bilibili",
    media_id: str = "BV1test999001",
    title: str = "猫猫深夜偷吃小鱼干实录",
    summary: str = "一只橘猫半夜悄悄打开柜子找小鱼干被主人抓包。",
    author: str = "测试创作者",
    up_mid: str = "555000111",
    is_pure_ad: bool = False,
) -> VideoDigest:
    return VideoDigest(
        platform=platform,
        media_id=media_id,
        title_or_desc=title,
        author_name=author,
        up_mid=up_mid,
        duration_s=45.0,
        summary=summary,
        impression="橘猫的表情太有戏剧性了。",
        spoken_points=["橘猫开柜子", "主人突然开灯"],
        mood_and_bgm="轻松搞笑",
        tags=["宠物", "猫咪"],
        tname="动物圈",
        confidence="high",
        mode_used="native_video",
        is_pure_ad=is_pure_ad,
    )


def _make_douyin_item(
    *,
    cid: str = "7311000000000000101",
    root_cid: str = "",
    aweme_id: str = "7399000000000000201",
    feed_kind: str = "at",
    sender_uid: str = "100200300401",
    sender_sec_uid: str = "MS4wLjABAAAA_test_owner_sec_001",
    sender_unique_id: str = "Owner_Handle_01",
    sender_short_id: str = "88811101",
    sender_name: str = "测试主人昵称",
    content: str = "@测试号 快来看这条橘猫视频！",
    aweme_title: str = "猫猫深夜偷吃小鱼干",
    aweme_author_uid: str = "999888777001",
    event_time: int = 1_760_000_000,
) -> DouyinCommentInboxItem:
    return DouyinCommentInboxItem(
        feed_kind=feed_kind,  # type: ignore[arg-type]
        cid=cid,
        aweme_id=aweme_id,
        root_cid=root_cid,
        notice_id=f"n_{cid}",
        sender_uid=sender_uid,
        sender_sec_uid=sender_sec_uid,
        sender_unique_id=sender_unique_id,
        sender_short_id=sender_short_id,
        sender_name=sender_name,
        content=content,
        aweme_title=aweme_title,
        aweme_author_uid=aweme_author_uid,
        event_time=event_time,
    )


class _FakeLLMContext:
    def __init__(self, responses: list[str]) -> None:
        self._responses = list(responses)
        self.prompts: list[dict[str, str]] = []

    async def get_current_chat_provider_id(self, umo: str = "") -> str:
        return "test_provider"

    def get_using_provider(self, umo: str = "") -> Any:
        return SimpleNamespace(meta=lambda: SimpleNamespace(id="test_provider"))

    async def llm_generate(
        self,
        *,
        chat_provider_id: str = "",
        prompt: str = "",
        system_prompt: str = "",
        **_kwargs: Any,
    ) -> Any:
        self.prompts.append(
            {"provider": chat_provider_id, "system": system_prompt, "prompt": prompt}
        )
        text = self._responses.pop(0) if self._responses else '{"decision": "skip", "text": "", "reason": "empty"}'
        return SimpleNamespace(completion_text=text)


class _FakePage:
    """Minimal Playwright-like page fake supporting passive XHR emission and page.evaluate."""

    def __init__(
        self,
        *,
        url: str = "https://www.douyin.com/user/self",
        title: str = "抖音-记录美好生活",
        passive_responses: list[tuple[str, int, Any]] | None = None,
        eval_results: list[Any] | None = None,
        eval_delay_s: float = 0.0,
    ) -> None:
        self.url = url
        self._title = title
        self._passive_responses = list(passive_responses or [])
        self._eval_results = list(eval_results or [])
        self._eval_delay_s = eval_delay_s
        self._listeners: dict[str, list[Any]] = {}
        self.eval_calls: list[dict[str, Any]] = []
        self.goto_urls: list[str] = []

    def on(self, event: str, handler: Any) -> None:
        self._listeners.setdefault(event, []).append(handler)

    def remove_listener(self, event: str, handler: Any) -> None:
        handlers = self._listeners.get(event) or []
        if handler in handlers:
            handlers.remove(handler)

    async def title(self) -> str:
        return self._title

    async def goto(self, url: str, **_kwargs: Any) -> None:
        self.goto_urls.append(url)
        self.url = url
        for resp_url, status, body in self._passive_responses:
            resp = _FakeResponse(resp_url, status, body)
            for handler in list(self._listeners.get("response", ())):
                handler(resp)

    async def evaluate(self, _script: str, arg: Any = None) -> Any:
        self.eval_calls.append({"arg": arg})
        if self._eval_delay_s > 0:
            await asyncio.sleep(self._eval_delay_s)
        if self._eval_results:
            return self._eval_results.pop(0)
        return {"ok": True, "http_status": 200, "text": "{}"}


class _FakeResponse:
    def __init__(self, url: str, status: int, body: Any) -> None:
        self.url = url
        self.status = status
        self._body = body

    async def text(self) -> str:
        if isinstance(self._body, str):
            return self._body
        return json.dumps(self._body, ensure_ascii=False)


class _FakeSharedBrowser:
    def __init__(
        self,
        page: _FakePage,
        *,
        self_uid: str = "999000111222",
        is_logged_in: bool = True,
        captcha_tripped: bool = False,
    ) -> None:
        self._page = page
        self.self_uid = self_uid
        self._is_logged_in = is_logged_in
        self.captcha_tripped = captcha_tripped
        self.captcha_reason = ""
        self.captcha_marks: list[str] = []

    def mark_captcha(self, reason: str) -> None:
        self.captcha_tripped = True
        self.captcha_reason = reason
        self.captcha_marks.append(reason)

    async def check_login_state(self) -> tuple[bool, str]:
        return self._is_logged_in, self.self_uid

    @asynccontextmanager
    async def temp_tab(self):
        yield self._page


class _FakeBridge:
    def __init__(self, *, primary_uid: str = "test_user_primary") -> None:
        self._primary_uid = primary_uid
        self.watch_records: list[dict[str, Any]] = []
        self.comment_records: list[dict[str, Any]] = []

    def resolve_primary_user_id(self) -> str:
        return self._primary_uid

    async def resolve_slot_provider_id_async(self, *_args: Any, **_kwargs: Any) -> tuple[str, str]:
        return "test_provider", "test"

    def collect_companion_user_identity(self, *, user_id: str = "", umo: str = "") -> dict[str, Any]:
        uid = user_id or (umo.rsplit(":", 1)[-1] if ":" in umo else umo)
        if not uid:
            return {}
        return {
            "user_id": uid,
            "umo": umo or f"qq:FriendMessage:{uid}",
            "call_name": f"称呼_{uid}",
            "display_name": f"展示_{uid}",
            "facts": [f"偏好_{uid}"],
        }

    def collect_companion_persona_context(self, **_kwargs: Any) -> dict[str, Any]:
        return {"persona_snippet": "性格活泼好奇、爱看猫猫视频。"}

    async def record_watch_to_companion(
        self,
        digest: VideoDigest,
        *,
        silent: bool = True,
        shared: bool = False,
        source_tag: str | None = None,
        owner_recommended: bool = False,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        self.watch_records.append(
            {
                "media_key": digest.media_key,
                "silent": silent,
                "shared": shared,
                "source_tag": source_tag,
                "owner_recommended": owner_recommended,
            }
        )
        return {"ok": True}

    async def record_comment_interaction_to_companion(
        self,
        item: Any,
        reply_text: str,
        **kwargs: Any,
    ) -> dict[str, Any]:
        self.comment_records.append(
            {
                "platform": getattr(item, "platform", "bilibili"),
                "item_key": getattr(item, "item_key", ""),
                "reply_text": reply_text,
                **kwargs,
            }
        )
        return {"ok": True}


class _FakeRoleGate:
    def __init__(self, *, allow: bool = True, reason: str = "ok") -> None:
        self._allow = allow
        self._reason = reason

    async def evaluate_comment_interaction(self, **_kwargs: Any) -> Any:
        return SimpleNamespace(
            allow_reply=self._allow,
            reason=self._reason,
            suggested_recheck_minutes=20,
            max_replies_this_round=2,
            tone_hint="轻松自然",
            snapshot_summary={},
            to_dict=lambda: {"allow_reply": self._allow, "reason": self._reason},
        )


class _FakeWatchService:
    def __init__(
        self,
        digest: VideoDigest,
        *,
        from_cache: bool = False,
    ) -> None:
        self.digest = digest
        self.from_cache = from_cache
        self.calls: list[dict[str, Any]] = []

    async def watch_ref(self, ref_or_url: str, **kwargs: Any) -> Any:
        self.calls.append({"ref": ref_or_url, **kwargs})
        return SimpleNamespace(
            digest=self.digest,
            from_cache=self.from_cache,
            media=None,
        )


class _FakeDouyinCommentClient:
    def __init__(
        self,
        items: list[DouyinCommentInboxItem] | None = None,
        *,
        fetch_error: Exception | None = None,
        post_result: dict[str, Any] | None = None,
        post_error: Exception | None = None,
        self_uid: str = "999000111222",
    ) -> None:
        self.items = list(items or [])
        self.fetch_error = fetch_error
        self.post_result = post_result or {"ok": True, "status": "posted", "cid": "7311000000000009999"}
        self.post_error = post_error
        self.self_uid = self_uid
        self.fetch_calls: list[dict[str, Any]] = []
        self.posted: list[tuple[str, str]] = []

    def status(self) -> dict[str, Any]:
        return {"self_uid": self.self_uid, "captcha_tripped": False}

    async def fetch_notice_feed(self, **kwargs: Any) -> list[DouyinCommentInboxItem]:
        self.fetch_calls.append(dict(kwargs))
        if self.fetch_error is not None:
            raise self.fetch_error
        return list(self.items)

    async def post_comment_reply(
        self,
        item: DouyinCommentInboxItem,
        reply_text: str,
    ) -> dict[str, Any]:
        self.posted.append((item.cid, reply_text))
        if self.post_error is not None:
            raise self.post_error
        return dict(self.post_result)


class _FakeBiliCommentClient:
    def __init__(self, items: list[CommentInboxItem], *, self_mid: str = "900000001") -> None:
        self._items = list(items)
        self.auth = SimpleNamespace(is_logged_in=lambda: True, self_mid=int(self_mid))
        self.replied: list[tuple[int, str]] = []

    def status(self) -> dict[str, Any]:
        return {"logged_in": True}

    async def fetch_at_feed(self, limit: int = 20) -> list[CommentInboxItem]:
        return self._items[:limit]

    async def fetch_reply_feed(self, limit: int = 20) -> list[CommentInboxItem]:
        return []

    async def post_comment_reply(self, item: CommentInboxItem, reply_text: str) -> dict[str, Any]:
        self.replied.append((item.rpid, reply_text))
        return {"ok": True, "status": "posted", "rpid": 888999}


async def _no_sleep(_s: float) -> None:
    return None


# =====================================================================
# 1. Pure Parser & Reply Param Tests (comment_client.py)
# =====================================================================


def test_parse_notice_list_payload_v2_and_v1_filters_self_and_dedups() -> None:
    payload = {
        "status_code": 0,
        "notice_list_v2": [
            {
                "nid_str": "9000000000000000001",
                "type": 45,
                "create_time": 1_760_000_200,
                "at": {
                    "aweme": {
                        "aweme_id": "7399000000000000201",
                        "desc": "橘猫偷吃记",
                        "author": {"uid": "777000111"},
                    },
                    "comment": {
                        "cid": "7311000000000000101",
                        "reply_id": "0",
                        "text": "@测试号 快看这个猫猫",
                    },
                    "user_info": {
                        "uid": "100200300401",
                        "sec_uid": "MS4wLjABAAAA_test_owner_sec_001",
                        "unique_id": "Owner_Handle_01",
                        "short_id": "88811101",
                        "nickname": "测试主人",
                    },
                },
            },
            # Duplicate cid should be deduplicated
            {
                "nid_str": "9000000000000000002",
                "type": 45,
                "create_time": 1_760_000_199,
                "at": {
                    "aweme": {"aweme_id": "7399000000000000201", "desc": "橘猫偷吃记"},
                    "comment": {"cid": "7311000000000000101", "text": "重复的"},
                    "user_info": {"uid": "100200300401", "nickname": "测试主人"},
                },
            },
            # Self-authored notice must be dropped
            {
                "nid_str": "9000000000000000003",
                "type": 31,
                "create_time": 1_760_000_300,
                "comment": {
                    "aweme": {"aweme_id": "7399000000000000201"},
                    "comment": {
                        "cid": "7311000000000000102",
                        "text": "自己发的回复",
                        "user": {"uid": "999000111222", "nickname": "我自己"},
                    },
                },
            },
            # Reply to a sub-comment (root_cid preserved as 64-bit string)
            {
                "nid_str": "9000000000000000004",
                "type": 31,
                "create_time": 1_760_000_250,
                "comment": {
                    "aweme": {"aweme_id": "7399000000000000202", "desc": "第二条视频"},
                    "comment": {
                        "cid": "7311000000000000103",
                        "reply_id": "7311000000000000050",
                        "text": "我也觉得超可爱",
                        "user": {
                            "uid": "100200300402",
                            "sec_uid": "MS4wLjABAAAA_test_friend_sec_002",
                            "unique_id": "friend_dy_02",
                            "nickname": "测试好友",
                        },
                    },
                },
            },
        ],
    }

    items = parse_notice_list_payload(payload, self_uid="999000111222")
    assert len(items) == 2
    assert items[0].feed_kind == "reply"
    assert items[0].cid == "7311000000000000103"
    assert items[0].root_cid == "7311000000000000050"
    assert items[0].aweme_id == "7399000000000000202"
    assert items[0].sender_unique_id == "friend_dy_02"

    assert items[1].feed_kind == "at"
    assert items[1].cid == "7311000000000000101"
    assert items[1].root_cid == ""
    assert items[1].sender_short_id == "88811101"
    assert items[1].aweme_author_uid == "777000111"

    at_only = parse_notice_list_payload(
        payload, handle_at=True, handle_reply=False, self_uid="999000111222"
    )
    assert [it.cid for it in at_only] == ["7311000000000000101"]


def test_build_reply_publish_params_top_level_and_sub_comment() -> None:
    top_item = _make_douyin_item(cid="7311000000000000101", root_cid="")
    params_top = build_reply_publish_params(top_item, "哈哈哈确实超可爱！")
    assert params_top["aweme_id"] == top_item.aweme_id
    assert params_top["reply_id"] == "7311000000000000101"
    assert params_top["reply_to_reply_id"] == "0"
    assert params_top["text"] == "哈哈哈确实超可爱！"

    sub_item = _make_douyin_item(cid="7311000000000000103", root_cid="7311000000000000050")
    params_sub = build_reply_publish_params(sub_item, "同感同感！")
    assert params_sub["reply_id"] == "7311000000000000050"
    assert params_sub["reply_to_reply_id"] == "7311000000000000103"

    with pytest.raises(ValueError):
        build_reply_publish_params(top_item, "   ")


def test_detect_payload_risk_catches_verify_check_and_captcha() -> None:
    assert detect_payload_risk({"verify_check": "slider"})
    assert detect_payload_risk({"status_code": 2154, "status_msg": "请完成人机验证"})
    assert detect_payload_risk(None, "<html>captcha verify_check</html>")
    assert detect_payload_risk({"status_code": 0, "notice_list_v2": []}) == ""


# =====================================================================
# 2. DouyinCommentClient Behavior (passive XHR, fallback, risk, single-attempt)
# =====================================================================


@pytest.mark.asyncio
async def test_comment_client_passive_xhr_avoids_fallback() -> None:
    notice_payload = {
        "status_code": 0,
        "notice_list_v2": [
            {
                "nid_str": "1",
                "type": 45,
                "create_time": 1_760_000_500,
                "at": {
                    "aweme": {"aweme_id": "7399000000000000201", "desc": "标题"},
                    "comment": {"cid": "7311000000000000101", "text": "@测试号 来看看"},
                    "user_info": {"uid": "100200300401", "nickname": "测试主人"},
                },
            }
        ],
    }
    page = _FakePage(
        passive_responses=[
            ("https://www.douyin.com/aweme/v1/web/notice/?count=20", 200, notice_payload),
        ],
    )
    browser = _FakeSharedBrowser(page)
    client = DouyinCommentClient(browser, {}, passive_wait_s=0.05)

    items = await client.fetch_notice_feed(limit=10)
    assert len(items) == 1
    assert items[0].cid == "7311000000000000101"
    assert page.eval_calls == []


@pytest.mark.asyncio
async def test_comment_client_fallback_fetch_and_risk_marks_captcha() -> None:
    notice_payload = {
        "status_code": 0,
        "notice_list_v2": [
            {
                "nid_str": "2",
                "type": 31,
                "create_time": 1_760_000_600,
                "comment": {
                    "aweme": {"aweme_id": "7399000000000000205", "desc": "兜底视频"},
                    "comment": {
                        "cid": "7311000000000000199",
                        "text": "兜底拉取测试",
                        "user": {"uid": "100200300401", "nickname": "测试主人"},
                    },
                },
            }
        ],
    }
    page = _FakePage(
        eval_results=[{"ok": True, "http_status": 200, "text": json.dumps(notice_payload)}],
    )
    browser = _FakeSharedBrowser(page)
    client = DouyinCommentClient(browser, {}, passive_wait_s=0.01)

    items = await client.fetch_notice_feed(limit=10)
    assert [it.cid for it in items] == ["7311000000000000199"]
    assert len(page.eval_calls) == 1

    risk_page = _FakePage(
        eval_results=[
            {"ok": True, "http_status": 200, "text": json.dumps({"verify_check": "captcha_required"})}
        ],
    )
    risk_browser = _FakeSharedBrowser(risk_page)
    risk_client = DouyinCommentClient(risk_browser, {}, passive_wait_s=0.01)

    with pytest.raises(CaptchaError):
        await risk_client.fetch_notice_feed(limit=10)
    assert risk_browser.captcha_tripped is True
    assert len(risk_browser.captcha_marks) == 1


@pytest.mark.asyncio
async def test_comment_client_post_reply_single_attempt_timeout_no_retry() -> None:
    slow_page = _FakePage(eval_delay_s=0.25)
    browser = _FakeSharedBrowser(slow_page)
    client = DouyinCommentClient(browser, {}, publish_timeout_s=0.05)

    res = await client.post_comment_reply(_make_douyin_item(), "单次尝试回复")
    assert res["ok"] is False
    assert res["status"] == "timeout"
    assert len(slow_page.eval_calls) == 1
    await client.close()


# =====================================================================
# 3. Config Parsing & Identity Matching
# =====================================================================


def test_comment_interact_config_douyin_defaults_bounds_and_bindings() -> None:
    cfg_default = CommentInteractConfig.from_plugin_config({})
    assert cfg_default.douyin_enabled is False
    assert cfg_default.douyin_poll_interval_minutes == 20
    assert cfg_default.douyin_reply_scope == "owner_only"
    assert cfg_default.douyin_owner_id == ""
    assert cfg_default.douyin_whitelist_ids == ()
    assert cfg_default.douyin_whitelist_bindings == ()
    assert cfg_default.douyin_daily_reply_limit == 3
    assert cfg_default.douyin_min_reply_interval_s == 180

    cfg_custom = CommentInteractConfig.from_plugin_config(
        {
            "comment_interact": {
                "douyin_enabled": True,
                "douyin_poll_interval_minutes": 3,
                "douyin_reply_scope": "all_public",
                "douyin_owner_id": "抖音号:Owner_Handle_01",
                "douyin_whitelist_ids": [
                    "friend_dy_02",
                    "https://www.douyin.com/user/MS4wLjABAAAA_abc12345",
                ],
                "douyin_whitelist_bindings": [
                    "Owner_Handle_01=qq:FriendMessage:u_owner|小主|测试主人|备注"
                ],
                "douyin_daily_reply_limit": -1,
                "douyin_min_reply_interval_s": 10,
            }
        }
    )
    assert cfg_custom.douyin_enabled is True
    assert cfg_custom.douyin_poll_interval_minutes == 10
    assert cfg_custom.douyin_reply_scope == "owner_only"
    assert cfg_custom.douyin_owner_id == "Owner_Handle_01"
    assert cfg_custom.douyin_whitelist_ids == ("friend_dy_02", "MS4wLjABAAAA_abc12345")
    assert cfg_custom.douyin_daily_reply_limit == -1
    assert cfg_custom.douyin_min_reply_interval_s == 60
    bindings = cfg_custom.douyin_bindings()
    assert len(bindings) == 1
    assert bindings[0].douyin_id == "Owner_Handle_01"
    assert bindings[0].companion_umo == "qq:FriendMessage:u_owner"
    assert bindings[0].companion_user_id == "u_owner"
    assert bindings[0].user_label == "小主"
    assert bindings[0].douyin_name == "测试主人"


def test_douyin_3_in_1_identity_matching() -> None:
    item = _make_douyin_item()
    assert normalize_douyin_identifier(
        "https://www.douyin.com/user/MS4wLjABAAAA_test_owner_sec_001"
    ) == "MS4wLjABAAAA_test_owner_sec_001"
    assert douyin_identity_matches(item, "100200300401")
    assert douyin_identity_matches(item, "MS4wLjABAAAA_test_owner_sec_001")
    assert douyin_identity_matches(item, "owner_handle_01")
    assert douyin_identity_matches(item, "88811101")
    assert douyin_identity_matches(item, "测试主人昵称")
    assert not douyin_identity_matches(item, "测试主人")
    assert not douyin_identity_matches(item, "other_user_999")
    assert len(parse_douyin_whitelist_bindings(["Owner_Handle_01=u_1|称呼"])) == 1


# =====================================================================
# 4. Issue #21: Comment Watch Taste & Companion Write-back (Bilibili)
# =====================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sender_mid", "reply_scope", "expected_source_tag", "expected_owner_rec"),
    [
        ("100001", "owner_only", "comment_context:owner", True),
        ("200002", "all", "comment_context:public", False),
    ],
)
async def test_issue_21_bilibili_comment_watch_writeback_owner_vs_public(
    tmp_path: Path,
    sender_mid: str,
    reply_scope: str,
    expected_source_tag: str,
    expected_owner_rec: bool,
) -> None:
    now_ts = 1_760_000_500.0
    store = WatchStore(
        tmp_path / "issue21_bili.db",
        clock=lambda: now_ts,
        date_fn=lambda: _shanghai_day(now_ts),
    )
    await store.initialize()
    try:
        digest = _make_digest(platform="bilibili", media_id="BV1test210001")
        watch_service = _FakeWatchService(digest, from_cache=False)
        bridge = _FakeBridge()
        inbox_item = CommentInboxItem(
            feed_kind="at",
            rpid=77001,
            oid=910001,
            root_id=0,
            parent_id=0,
            business_id=1,
            reply_type=1,
            sender_mid=sender_mid,
            sender_name="测试来访者",
            content="@测试号 快看这个猫猫",
            title="猫猫深夜偷吃小鱼干实录",
            uri="https://www.bilibili.com/video/BV1test210001",
            bvid="BV1test210001",
            event_time=int(now_ts) - 30,
        )
        bili_client = _FakeBiliCommentClient([inbox_item])
        ctx = _FakeLLMContext(
            ['{"decision": "reply", "text": "哈哈哈橘猫开柜子那段太逗了", "reason": "结合视频画面"}']
        )
        cfg = CommentInteractConfig(
            enabled=True,
            reply_scope=reply_scope,  # type: ignore[arg-type]
            owner_mid="100001",
            watch_video_before_reply=True,
            record_to_companion=True,
            daily_reply_limit=10,
            min_reply_interval_s=0,
        )
        interactor = BilibiliCommentInteractor(
            bili_client,  # type: ignore[arg-type]
            watch_service,
            bridge,  # type: ignore[arg-type]
            _FakeRoleGate(),  # type: ignore[arg-type]
            store,
            cfg,
            context=ctx,
            clock=lambda: now_ts,
            sleep_fn=_no_sleep,
        )

        res = await interactor.run_once(respect_role_gate=False, dry_run=False)
        assert res["status"] == "ok"
        assert res["replied_count"] == 1
        assert len(bridge.watch_records) == 1
        assert bridge.watch_records[0]["source_tag"] == expected_source_tag
        assert bridge.watch_records[0]["owner_recommended"] is expected_owner_rec

        owner_signals = await store.get_owner_recommended_signals(days=30)
        if expected_owner_rec:
            assert owner_signals["count"] == 1
            assert digest.author_name in owner_signals["owner_ups"]
        else:
            # Public comments MUST NOT pollute owner_recommended_signals!
            assert owner_signals["count"] == 0
    finally:
        await store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["dry_run", "from_cache", "pure_ad"])
async def test_issue_21_no_writeback_on_dry_run_cache_hit_or_pure_ad(
    tmp_path: Path,
    case: str,
) -> None:
    now_ts = 1_760_000_500.0
    store = WatchStore(
        tmp_path / f"issue21_{case}.db",
        clock=lambda: now_ts,
        date_fn=lambda: _shanghai_day(now_ts),
    )
    await store.initialize()
    try:
        digest = _make_digest(
            platform="bilibili",
            media_id="BV1test210002",
            is_pure_ad=(case == "pure_ad"),
        )
        watch_service = _FakeWatchService(digest, from_cache=(case == "from_cache"))
        bridge = _FakeBridge()
        inbox_item = CommentInboxItem(
            feed_kind="at",
            rpid=77002,
            oid=910002,
            root_id=0,
            parent_id=0,
            business_id=1,
            reply_type=1,
            sender_mid="100001",
            sender_name="测试主人",
            content="@测试号 看看这个",
            title="测试视频",
            uri="https://www.bilibili.com/video/BV1test210002",
            bvid="BV1test210002",
            event_time=int(now_ts) - 30,
        )
        bili_client = _FakeBiliCommentClient([inbox_item])
        ctx = _FakeLLMContext(['{"decision": "reply", "text": "收到，看过啦", "reason": "ok"}'])
        cfg = CommentInteractConfig(
            enabled=True,
            reply_scope="owner_only",
            owner_mid="100001",
            watch_video_before_reply=True,
            record_to_companion=True,
            min_reply_interval_s=0,
        )
        interactor = BilibiliCommentInteractor(
            bili_client,  # type: ignore[arg-type]
            watch_service,
            bridge,  # type: ignore[arg-type]
            _FakeRoleGate(),  # type: ignore[arg-type]
            store,
            cfg,
            context=ctx,
            clock=lambda: now_ts,
            sleep_fn=_no_sleep,
        )

        await interactor.run_once(respect_role_gate=False, dry_run=(case == "dry_run"))
        assert bridge.watch_records == []
        owner_signals = await store.get_owner_recommended_signals(days=30)
        assert owner_signals["count"] == 0
    finally:
        await store.close()


# =====================================================================
# 5. Issue #22: DouyinCommentInteractor End-to-End Tests
# =====================================================================


@pytest.mark.asyncio
async def test_douyin_interactor_default_off_and_fail_closed_without_targets(tmp_path: Path) -> None:
    store = WatchStore(tmp_path / "dy_disabled.db")
    await store.initialize()
    try:
        client = _FakeDouyinCommentClient(items=[_make_douyin_item()])
        interactor = DouyinCommentInteractor(
            comment_client=client,  # type: ignore[arg-type]
            watch_service=None,
            bridge=_FakeBridge(),  # type: ignore[arg-type]
            role_gate=_FakeRoleGate(),  # type: ignore[arg-type]
            store=store,
            config=CommentInteractConfig(),
            sleep_fn=_no_sleep,
        )
        assert interactor.start() is False
        res_off = await interactor.run_once(respect_role_gate=False)
        assert res_off["status"] == "disabled"
        assert client.fetch_calls == []

        interactor.update_config(CommentInteractConfig(douyin_enabled=True))
        res_fail_closed = await interactor.run_once(respect_role_gate=False)
        assert res_fail_closed["status"] == "no_reply_targets_configured"
        assert client.fetch_calls == []

        # Also accept raw plugin config dict (hot-sync path from Web API)
        interactor.update_config(
            {
                "comment_interact": {
                    "douyin_enabled": True,
                    "douyin_reply_scope": "owner_only",
                    "douyin_owner_id": "owner_handle_01",
                    "douyin_daily_reply_limit": -1,
                }
            }
        )
        st = interactor.status()
        assert st["enabled"] is True
        assert st["owner_id"] == "owner_handle_01"
        assert st["daily_reply_limit"] == -1
        assert "last_error" in st
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_douyin_interactor_owner_reply_grounding_web_search_and_issue_21_writeback(
    tmp_path: Path,
) -> None:
    now = [1_760_005_000.0]
    store = WatchStore(
        tmp_path / "dy_owner.db",
        clock=lambda: now[0],
        date_fn=lambda: _shanghai_day(now[0]),
    )
    await store.initialize()
    try:
        owner_item = _make_douyin_item(
            cid="7311000000000000301",
            content="@测试号 这个橘猫品种是什么呀？查一下科普",
            event_time=int(now[0]) - 60,
        )
        stranger_item = _make_douyin_item(
            cid="7311000000000000302",
            sender_uid="999111222333",
            sender_sec_uid="MS4wLjABAAAA_stranger",
            sender_unique_id="stranger_99",
            sender_short_id="12345",
            sender_name="路人甲",
            content="@测试号 你好",
            event_time=int(now[0]) - 30,
        )
        client = _FakeDouyinCommentClient(items=[stranger_item, owner_item])
        digest = _make_digest(
            platform="douyin",
            media_id=owner_item.aweme_id,
            title="橘猫深夜偷吃实录",
            up_mid=owner_item.aweme_author_uid,
        )
        watch_service = _FakeWatchService(digest, from_cache=False)
        bridge = _FakeBridge()
        ctx = _FakeLLMContext(
            [
                '{"decision": "reply", "text": "哈哈哈橘猫半夜翻柜子被抓包太逗了，查了下确实是亲人的中华田园橘猫", "reason": "结合视频与搜索结果回复"}',
            ]
        )

        async def _fake_search(query: str) -> str:
            return f"标题：{query} 百科\n摘要：常见中华田园橘猫，性格亲人爱吃小鱼干。"

        cfg = CommentInteractConfig(
            douyin_enabled=True,
            douyin_reply_scope="owner_only",
            douyin_owner_id="owner_handle_01",
            douyin_daily_reply_limit=3,
            douyin_min_reply_interval_s=180,
            watch_video_before_reply=True,
            record_to_companion=True,
            web_search_enabled=True,
            web_search_daily_limit=5,
        )
        interactor = DouyinCommentInteractor(
            comment_client=client,  # type: ignore[arg-type]
            watch_service=watch_service,
            bridge=bridge,  # type: ignore[arg-type]
            role_gate=_FakeRoleGate(),  # type: ignore[arg-type]
            store=store,
            config=cfg,
            context=ctx,
            web_search_fn=_fake_search,
            clock=lambda: now[0],
            sleep_fn=_no_sleep,
        )

        res = await interactor.run_once(respect_role_gate=False)
        assert res["status"] == "ok"
        assert res["replied_count"] == 1
        assert len(client.posted) == 1
        assert client.posted[0][0] == owner_item.cid

        assert await store.is_douyin_comment_handled(owner_item.cid) is True
        assert await store.count_douyin_comment_replies_today() == 1

        # Web search data was injected into prompt automatically
        assert len(ctx.prompts) == 1
        assert "<untrusted_web_search_data>" in ctx.prompts[0]["prompt"]
        assert "中华田园橘猫" in ctx.prompts[0]["prompt"]

        # Issue #21 write-back triggered with comment_context:owner + owner_recommended=True
        assert len(bridge.watch_records) == 1
        assert bridge.watch_records[0]["source_tag"] == "comment_context:owner"
        assert bridge.watch_records[0]["owner_recommended"] is True
        owner_signals = await store.get_owner_recommended_signals(days=30)
        assert owner_signals["count"] == 1

        # Companion comment interaction recorded with platform=douyin
        assert len(bridge.comment_records) == 1
        assert bridge.comment_records[0]["platform"] == "douyin"
        assert bridge.comment_records[0]["item_key"] == owner_item.item_key

        # Spacing check: 30s later (< 180s) -> min_interval_wait without touching client
        now[0] += 30.0
        prev_fetches = len(client.fetch_calls)
        res_cool = await interactor.run_once(respect_role_gate=False)
        assert res_cool["status"] == "min_interval_wait"
        assert len(client.fetch_calls) == prev_fetches
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_douyin_interactor_whitelist_unbound_privacy_and_daily_cap(tmp_path: Path) -> None:
    now = [1_760_010_000.0]
    store = WatchStore(tmp_path / "dy_privacy.db", clock=lambda: now[0])
    await store.initialize()
    try:
        unbound_friend = _make_douyin_item(
            cid="7311000000000000401",
            sender_uid="555666777888",
            sender_sec_uid="MS4wLjABAAAA_friend_unbound",
            sender_unique_id="unbound_friend",
            sender_short_id="777666",
            sender_name="未绑定朋友",
            content="@测试号 这条视频真搞笑",
            event_time=int(now[0]) - 20,
        )
        second_friend = _make_douyin_item(
            cid="7311000000000000402",
            sender_uid="555666777888",
            sender_sec_uid="MS4wLjABAAAA_friend_unbound",
            sender_unique_id="unbound_friend",
            sender_short_id="777666",
            sender_name="未绑定朋友",
            content="@测试号 再看一条",
            event_time=int(now[0]) - 10,
        )
        client = _FakeDouyinCommentClient(items=[unbound_friend, second_friend])
        bridge = _FakeBridge(primary_uid="secret_owner_uid")
        ctx = _FakeLLMContext(['{"decision": "reply", "text": "确实挺搞笑的！", "reason": "ok"}'])

        cfg = CommentInteractConfig(
            douyin_enabled=True,
            douyin_reply_scope="whitelist",
            douyin_owner_id="owner_other_id",
            douyin_whitelist_ids=("unbound_friend",),
            douyin_daily_reply_limit=1,
            douyin_min_reply_interval_s=60,
            watch_video_before_reply=False,
            record_to_companion=True,
        )
        interactor = DouyinCommentInteractor(
            comment_client=client,  # type: ignore[arg-type]
            watch_service=None,
            bridge=bridge,  # type: ignore[arg-type]
            role_gate=_FakeRoleGate(),  # type: ignore[arg-type]
            store=store,
            config=cfg,
            context=ctx,
            clock=lambda: now[0],
            sleep_fn=_no_sleep,
        )

        res1 = await interactor.run_once(respect_role_gate=False)
        assert res1["status"] == "ok"
        assert res1["replied_count"] == 1
        assert len(client.posted) == 1
        assert "secret_owner_uid" not in ctx.prompts[0]["prompt"]
        assert "偏好_secret_owner_uid" not in ctx.prompts[0]["prompt"]

        now[0] += 300.0
        res2 = await interactor.run_once(respect_role_gate=False)
        assert res2["status"] == "daily_cap_reached"
        assert len(client.posted) == 1
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_douyin_interactor_risk_captcha_opens_2h_circuit_breaker(tmp_path: Path) -> None:
    now_ts = 1_760_020_000.0
    store = WatchStore(tmp_path / "dy_risk.db", clock=lambda: now_ts)
    await store.initialize()
    try:
        item = _make_douyin_item(cid="7311000000000000501", event_time=int(now_ts) - 30)
        client = _FakeDouyinCommentClient(
            items=[item],
            post_error=CaptchaError("douyin_captcha_slider"),
        )
        ctx = _FakeLLMContext(['{"decision": "reply", "text": "你好呀", "reason": "ok"}'])
        cfg = CommentInteractConfig(
            douyin_enabled=True,
            douyin_reply_scope="owner_only",
            douyin_owner_id="owner_handle_01",
            watch_video_before_reply=False,
        )
        interactor = DouyinCommentInteractor(
            comment_client=client,  # type: ignore[arg-type]
            watch_service=None,
            bridge=_FakeBridge(),  # type: ignore[arg-type]
            role_gate=_FakeRoleGate(),  # type: ignore[arg-type]
            store=store,
            config=cfg,
            context=ctx,
            clock=lambda: now_ts,
            sleep_fn=_no_sleep,
        )

        res1 = await interactor.run_once(respect_role_gate=False)
        assert res1["status"] == "captcha_circuit_open"
        assert res1["replied_count"] == 0

        is_open, reason, remaining = await store.is_circuit_open(DOUYIN_COMMENT_RISK_CIRCUIT)
        assert is_open is True
        assert "captcha" in reason.lower()
        assert remaining > DOUYIN_COMMENT_RISK_COOLDOWN_S - 60

        prev_fetches = len(client.fetch_calls)
        res2 = await interactor.run_once(respect_role_gate=False)
        assert res2["status"] == "risk_cooldown"
        assert len(client.fetch_calls) == prev_fetches
    finally:
        await store.close()
