"""Connections to the AI services kept open between replies.

Opening a secure connection costs a round trip or two before the first byte of a
request: on a call, a tenth to a third of a second the caller hears as silence. A
client's idle connections were dropped after httpx's default five seconds, shorter than
the time between two turns of a call, so nearly every reply opened a new one. One pool
per process (per event loop), shared by every conversation, keeps them for longer.
"""

import asyncio
import weakref

import httpx

# Longer than the time between two turns of a call; the service may close it sooner,
# which only costs the new connection the pool would have opened anyway.
KEEP_ALIVE_SECONDS = 90.0
LIMITS = httpx.Limits(
    max_connections=200, max_keepalive_connections=50, keepalive_expiry=KEEP_ALIVE_SECONDS
)

_pools: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, httpx.AsyncClient]" = (
    weakref.WeakKeyDictionary()
)


def shared_client(timeout_seconds: float) -> httpx.AsyncClient | None:
    """This event loop's pool, made on first use; None outside a running loop (the
    caller then makes a client of its own). Never closed by a conversation."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None
    client = _pools.get(loop)
    if client is None or client.is_closed:
        client = httpx.AsyncClient(timeout=timeout_seconds, limits=LIMITS)
        _pools[loop] = client
    return client


def own_client(timeout_seconds: float) -> httpx.AsyncClient:
    """A client for one conversation that still keeps its connections between turns."""
    return httpx.AsyncClient(timeout=timeout_seconds, limits=LIMITS)
