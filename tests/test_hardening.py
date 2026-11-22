"""Production hardening: Redis must not fill up with greeting audio, and System health
says how full it is before live calls fail. No Redis is used; it is stood in for."""

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.platform.health import redis_memory_item
from app.voice.opening import NAME_KEEP_SECONDS, opening
from app.voice.phrases import TTL_SECONDS, PhraseCache


def redis_with(info: dict[str, Any] | Exception) -> Any:
    client = MagicMock()
    client.info = (
        AsyncMock(side_effect=info) if isinstance(info, Exception) else AsyncMock(return_value=info)
    )
    return MagicMock(client=client)


@pytest.mark.asyncio
async def test_redis_memory_warns_before_it_is_full() -> None:
    cases = [
        ({"used_memory": 100_000_000, "maxmemory": 512_000_000}, "ok"),
        ({"used_memory": 380_000_000, "maxmemory": 512_000_000}, "warning"),
        ({"used_memory": 480_000_000, "maxmemory": 512_000_000}, "problem"),
        ({"used_memory": 100_000_000, "maxmemory": 0}, "ok"),
    ]
    for info, status in cases:
        item = await redis_memory_item(redis_with(info))
        assert item is not None and item.status == status, info
    down = await redis_memory_item(redis_with(ConnectionError("down")))
    assert down is not None and down.status == "problem"
    assert await redis_memory_item(None) is None


def test_a_callers_name_line_is_kept_a_day_and_the_greeting_a_week() -> None:
    lines = opening("Thank you for calling.", hello="Hi Nimit!", closed=None)
    assert lines[0].text == "Hi Nimit!" and lines[0].keep_seconds == NAME_KEEP_SECONDS
    assert all(line.keep_seconds is None for line in lines[1:])


@pytest.mark.asyncio
async def test_the_cache_keeps_each_phrase_as_long_as_asked() -> None:
    client = MagicMock()
    client.set = AsyncMock()
    cache = PhraseCache(client, "tenant")
    await cache.put("voice", "en", "Hi Nimit!", b"\x7f" * 160, keep_seconds=NAME_KEEP_SECONDS)
    await cache.put("voice", "en", "Thank you for calling.", b"\x7f" * 160)
    assert [call.kwargs["ex"] for call in client.set.await_args_list] == [
        NAME_KEEP_SECONDS,
        TTL_SECONDS,
    ]
