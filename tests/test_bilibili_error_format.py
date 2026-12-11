"""Unit tests for BilibiliHttpClient exception formatting on empty-message errors."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from video_watch.models import WatchConfig
from video_watch.providers.base import BilibiliTransportError, MediaDownloadError
from video_watch.providers.bilibili.auth import BilibiliAuthManager
from video_watch.providers.bilibili.http_client import (
    BilibiliHttpClient,
    _format_error_detail,
)


def test_format_error_detail_handles_empty_whitespace_message_and_none() -> None:
    assert _format_error_detail(httpx.ReadTimeout("")) == "ReadTimeout"
    assert _format_error_detail(TimeoutError()) == "TimeoutError"
    assert _format_error_detail(ValueError("   \t ")) == "ValueError"
    assert (
        _format_error_detail(httpx.ConnectError("peer reset"))
        == "ConnectError: peer reset"
    )
    assert _format_error_detail(None) == "unknown error"


def _make_ready_auth(tmp_path: Path, client: httpx.AsyncClient) -> BilibiliAuthManager:
    auth = BilibiliAuthManager(tmp_path, http_client=client)
    auth.buvid3 = "MOCK_B3"
    auth.buvid4 = "MOCK_B4"
    auth.buvid_fetched_at = 9_999_999_999.0
    return auth


@pytest.mark.asyncio
async def test_stream_cdn_file_empty_read_timeout_includes_exception_type(
    tmp_path: Path,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        auth = _make_ready_auth(tmp_path, client)
        bili = BilibiliHttpClient(auth, WatchConfig(), http_client=client)
        with pytest.raises(MediaDownloadError) as exc_info:
            await bili._stream_cdn_file(
                [
                    "https://upos-sz-mirrorcos.bilivideo.com/upgcxcode/demo_a.mp4",
                    "https://upos-sz-mirrorhw.bilivideo.com/upgcxcode/demo_b.mp4",
                ],
                tmp_path / "video.mp4",
                max_bytes=10_000_000,
            )

    msg = str(exc_info.value)
    assert msg == "All Bilibili CDN download URLs failed: ReadTimeout"
    assert not msg.endswith(": ")
    assert isinstance(exc_info.value.__cause__, httpx.ReadTimeout)


@pytest.mark.asyncio
async def test_stream_cdn_file_nonempty_error_and_empty_url_list(
    tmp_path: Path,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection reset by peer", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        auth = _make_ready_auth(tmp_path, client)
        bili = BilibiliHttpClient(auth, WatchConfig(), http_client=client)

        with pytest.raises(MediaDownloadError) as exc_info:
            await bili._stream_cdn_file(
                ["https://upos-sz-mirrorcos.bilivideo.com/upgcxcode/demo.mp4"],
                tmp_path / "video.mp4",
                max_bytes=10_000_000,
            )
        assert (
            str(exc_info.value)
            == "All Bilibili CDN download URLs failed: ConnectError: connection reset by peer"
        )

        with pytest.raises(MediaDownloadError) as empty_exc:
            await bili._stream_cdn_file([], tmp_path / "empty.mp4", max_bytes=10_000_000)
        assert (
            str(empty_exc.value)
            == "All Bilibili CDN download URLs failed: unknown error"
        )


@pytest.mark.asyncio
async def test_api_get_post_shortlink_and_health_check_empty_errors(
    tmp_path: Path,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        auth = _make_ready_auth(tmp_path, client)
        bili = BilibiliHttpClient(auth, WatchConfig(), http_client=client)

        with pytest.raises(BilibiliTransportError) as get_exc:
            await bili._api_get("https://api.bilibili.com/x/web-interface/popular")
        assert str(get_exc.value).endswith(": ReadTimeout")

        with pytest.raises(BilibiliTransportError) as post_exc:
            await bili._api_post("https://api.bilibili.com/x/click-interface/web/heartbeat")
        assert str(post_exc.value).endswith(": ReadTimeout")

        with pytest.raises(BilibiliTransportError) as short_exc:
            await bili.resolve_ref("https://b23.tv/abc1234")
        assert str(short_exc.value).endswith(": ReadTimeout")

        async def _boom_buvid(*_args: object, **_kwargs: object) -> tuple[str, str]:
            raise TimeoutError()

        auth.ensure_buvid = _boom_buvid  # type: ignore[method-assign]
        status = await bili.health_check()
        assert status.ok is False
        assert status.message == "TimeoutError"
