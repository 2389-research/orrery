# ABOUTME: Bounded concurrency for independent LLM calls: the target's CONCURRENCY, else LLM_CONCURRENCY (1).
# ABOUTME: Order-preserving gather + a prefetching relay so DB writes stay sequential and identical.
"""Bounded concurrency for independent LLM calls.

A local model server only batches requests that are in flight at the same time, and the
worker historically awaited every call one by one, so a GPU server never saw more than one
request. This module lets a call site issue up to LLM_CONCURRENCY calls at once while
keeping results in input order.

How many calls run at once depends on where they go. A relay built for a named model target
(MODEL_TARGET_<N>_CONCURRENCY, e.g. aibox2's vLLM at 16) uses that target's value; any other
relay (local, remote) uses LLM_CONCURRENCY. Both default to 1, which is exactly the old
sequential behavior, so callers can adopt this unconditionally and a noosphere pointed at a
GPU server never changes how hard another noosphere's work hits the local Ollama.

`PrefetchRelay` is for code that interleaves LLM calls with DB writes (extraction):
fire all the completions concurrently up front, then run the unchanged sequential code
against a relay that answers from the prefetched responses. The DB work therefore runs in
the same order with the same inputs as a serial run.
"""
import asyncio
import json
import os

from .model_targets import relay_concurrency


def llm_concurrency(relay=None) -> int:
    """Calls to have in flight at once for this relay: its target's CONCURRENCY if it has one,
    else LLM_CONCURRENCY, else 1."""
    if isinstance(relay, PrefetchRelay):
        relay = relay._relay
    if relay is not None and relay_concurrency(relay) > 0:
        return relay_concurrency(relay)
    try:
        return max(1, int(os.environ.get("LLM_CONCURRENCY") or 1))
    except ValueError:
        return 1


async def bounded_gather(factories, limit: int | None = None) -> list:
    """Run zero-arg coroutine factories with at most `limit` in flight; results in input order.

    limit=1 awaits them strictly one after another (no overlap), like a plain for loop.
    The first exception propagates, and the calls still in flight are cancelled: serially a
    failure stopped the loop, so a failed job mustn't leave calls running on the GPU.
    """
    limit = limit or llm_concurrency()
    if limit <= 1:
        return [await f() for f in factories]
    sem = asyncio.Semaphore(limit)

    async def run(f):
        async with sem:
            return await f()

    tasks = [asyncio.ensure_future(run(f)) for f in factories]
    try:
        return await asyncio.gather(*tasks)
    except BaseException:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


def _key(kwargs: dict) -> str:
    return json.dumps({"model": kwargs.get("model"), "messages": kwargs.get("messages"),
                       "max_tokens": kwargs.get("max_tokens"), "system": kwargs.get("system")},
                      sort_keys=True, default=str)


class PrefetchRelay:
    """Wraps a relay. `prefetch(calls)` issues the calls concurrently and caches the
    responses; `complete(**kw)` then answers from the cache (each cached response is used
    once), falling back to the real relay on a miss. Exceptions during prefetch are not
    cached, so the sequential pass retries that call itself and fails exactly as it would
    have serially."""

    def __init__(self, relay):
        self._relay = relay
        self._cache: dict[str, list] = {}

    async def prefetch(self, calls: list[dict], limit: int | None = None) -> None:
        async def one(kw):
            try:
                return kw, await self._relay.complete(**kw)
            except Exception:  # noqa: BLE001 — retried (and raised) by the sequential pass
                return kw, None

        for kw, resp in await bounded_gather([lambda kw=kw: one(kw) for kw in calls], limit):
            if resp is not None:
                self._cache.setdefault(_key(kw), []).append(resp)

    async def complete(self, **kwargs):
        hits = self._cache.get(_key(kwargs))
        if hits:
            return hits.pop(0)
        return await self._relay.complete(**kwargs)

    def __getattr__(self, name):
        return getattr(self._relay, name)
