"""Regression checks for the Plus integration with upstream 1.0.15/16."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from astrbot_plugin_link_resolver_plus.core.common.base_mixin import BaseUtilsMixin
from astrbot_plugin_link_resolver_plus.core.douyin import DouyinExtractor
from astrbot_plugin_link_resolver_plus.core.generic import GenericExtractor
from astrbot_plugin_link_resolver_plus.main import LinkResolverPlugin, _guard_link


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [b'{"aweme_details":null}', b"not json"])
async def test_bad_slides_fall_back_to_iteminfo(monkeypatch, payload):
    extractor = DouyinExtractor()
    url = "https://www.iesdouyin.com/share/slides/1234567890/"
    response = httpx.Response(200, content=payload, request=httpx.Request("GET", url))
    monkeypatch.setattr(httpx.AsyncClient, "get", AsyncMock(return_value=response))
    extractor.parse_iteminfo = AsyncMock(return_value=object())
    assert await extractor.parse(url) is extractor.parse_iteminfo.return_value
    extractor.parse_iteminfo.assert_awaited_once_with("1234567890", url)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [403, 408, 429])
async def test_download_retry_policy(tmp_path, monkeypatch, status):
    calls = []

    def respond(request):
        calls.append(request.url)
        return httpx.Response(status if len(calls) == 1 else 200, content=b"ok")

    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: client(transport=httpx.MockTransport(respond)),
    )
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    path = tmp_path / "download.mp4"
    download = BaseUtilsMixin()._download_stream("https://cdn.example/video", path)
    if status == 403:
        with pytest.raises(httpx.HTTPStatusError):
            await download
        assert len(calls) == 1 and not path.exists()
    else:
        await download
        assert len(calls) == 2 and path.read_bytes() == b"ok"


@pytest.mark.asyncio
async def test_generic_card_respects_plus_platform_ownership():
    plugin = LinkResolverPlugin.__new__(LinkResolverPlugin)
    plugin.generic_extractor = GenericExtractor()
    plugin.config = {"enable_platforms": ["通用解析"]}
    plugin._register_parse_task = lambda *args: None
    plugin._process_generic = AsyncMock()
    plugin._is_bot_muted = AsyncMock(return_value=False)
    event = SimpleNamespace(
        get_group_id=lambda: "1",
        get_self_id=lambda: "2",
        get_sender_id=lambda: "3",
        should_call_llm=lambda flag: None,
    )
    for url in ("https://vm.tiktok.com/ZMabc/", "https://vimeo.com/12345678"):
        event.message_obj = SimpleNamespace(
            message=[{"type": "json", "data": {"url": url}}]
        )
        await plugin.handle_json_card(event)
    plugin._process_generic.assert_awaited_once_with(
        event, "https://vimeo.com/12345678", is_from_card=True
    )


@pytest.mark.asyncio
async def test_guard_handles_send_failure_but_propagates_cancellation():
    @_guard_link
    async def deliver(plugin, event):
        await event.send()

    await deliver(None, SimpleNamespace(send=AsyncMock(side_effect=TimeoutError())))
    with pytest.raises(asyncio.CancelledError):
        await deliver(
            None, SimpleNamespace(send=AsyncMock(side_effect=asyncio.CancelledError()))
        )
