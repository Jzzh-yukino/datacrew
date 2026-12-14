"""Redis job delivery, event replay and cancellation for Ask Runs."""
from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

from redis.exceptions import ResponseError

from app.core.config import get_settings
from app.infra.cache import get_redis

ASK_JOBS_STREAM = "datacrew:ask:jobs"
ASK_JOBS_GROUP = "ask-workers"
ASK_EVENTS_PREFIX = "datacrew:ask:events:"
ASK_CANCEL_CHANNEL = "datacrew:ask:cancel"


def events_stream_key(run_id: str) -> str:
    return f"{ASK_EVENTS_PREFIX}{run_id}"


async def ensure_job_group() -> None:
    try:
        await get_redis().xgroup_create(ASK_JOBS_STREAM, ASK_JOBS_GROUP, id="0", mkstream=True)
    except ResponseError as exc:
        if not str(exc).startswith("BUSYGROUP"):
            raise


async def enqueue_job(run_id: str) -> str:
    return await get_redis().xadd(ASK_JOBS_STREAM, {"run_id": run_id})


async def publish_event(run_id: str, event: dict[str, Any], *, terminal: bool = False) -> str:
    settings = get_settings()
    key = events_stream_key(run_id)
    async with get_redis().pipeline() as pipe:
        pipe.xadd(
            key,
            {
                "event": event["event"],
                "payload": json.dumps(event, ensure_ascii=False),
                "terminal": "1" if terminal else "0",
            },
            maxlen=settings.ask_event_stream_maxlen,
            approximate=True,
        )
        pipe.expire(key, settings.ask_event_stream_ttl_s)
        stream_id, _ = await pipe.execute()
    return stream_id


async def read_events(
    run_id: str, last_id: str = "0-0", *, block_ms: int = 10000, count: int = 50,
) -> list[tuple[str, dict[str, Any], bool]]:
    streams = await get_redis().xread(
        {events_stream_key(run_id): last_id}, count=count, block=block_ms or None,
    )
    return [
        (stream_id, json.loads(fields["payload"]), fields["terminal"] == "1")
        for _, entries in streams
        for stream_id, fields in entries
    ]


async def is_terminal_cursor(run_id: str, cursor: str) -> bool:
    """终态后重复订阅时区分已读到尾帧和整个 Stream 已过期。"""
    entries = await get_redis().xrange(events_stream_key(run_id), min=cursor, max=cursor)
    return bool(entries and entries[0][1]["terminal"] == "1")


async def read_jobs(
    consumer: str, *, count: int = 4, block_ms: int = 2000,
) -> list[tuple[str, str]]:
    streams = await get_redis().xreadgroup(
        ASK_JOBS_GROUP, consumer, {ASK_JOBS_STREAM: ">"}, count=count, block=block_ms or None,
    )
    return [
        (message_id, fields["run_id"])
        for _, entries in streams
        for message_id, fields in entries
    ]


async def autoclaim_stale_jobs(
    consumer: str, *, min_idle_ms: int, count: int = 10,
) -> list[tuple[str, str]]:
    cursor = "0-0"
    while True:
        reply = await get_redis().xautoclaim(
            ASK_JOBS_STREAM, ASK_JOBS_GROUP, consumer, min_idle_ms, cursor, count=count,
        )
        cursor, entries = reply[:2]
        if entries or cursor == "0-0":
            return [(message_id, fields["run_id"]) for message_id, fields in entries]


async def ack_job(message_id: str) -> None:
    # This stream has a single consumer group. Reclaim and delete only settled jobs.
    async with get_redis().pipeline() as pipe:
        await pipe.xack(ASK_JOBS_STREAM, ASK_JOBS_GROUP, message_id).xdel(
            ASK_JOBS_STREAM, message_id,
        ).execute()


async def publish_cancel(run_id: str) -> None:
    await get_redis().publish(ASK_CANCEL_CHANNEL, run_id)


async def cancel_messages() -> AsyncIterator[str]:
    async with get_redis().pubsub(ignore_subscribe_messages=True) as subscriber:
        await subscriber.subscribe(ASK_CANCEL_CHANNEL)
        async for message in subscriber.listen():
            if message["type"] == "message":
                yield message["data"]
