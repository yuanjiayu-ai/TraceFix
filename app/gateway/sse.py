"""SSE streaming transport with client-disconnect Abort guard."""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import suppress
from dataclasses import dataclass
from typing import Any, AsyncIterator, Awaitable, Callable

from fastapi import Request

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class SSEEvent:
    event: str
    data: dict[str, Any]

    def format(self) -> str:
        return f"event: {self.event}\ndata: {json.dumps(self.data, ensure_ascii=False)}\n\n"


async def stream_with_disconnect_guard(
    request: Request,
    producer_fn: Callable[[asyncio.Queue[SSEEvent | None]], Awaitable[None]],
    on_abort: Callable[[], Awaitable[None]] | None = None,
    poll_interval: float = 0.2,
) -> AsyncIterator[str]:
    """Run a background producer pushing SSE events while watching client disconnects.

    面试必问原理：为什么不直接在 StreamingResponse 的生成器里写 LLM 循环？
    因为很多情况下，客户端在等待模型吐出下一个慢 Token（比如卡了 3 秒）时就关掉了页面，
    如果生成器卡在 `async for chunk in llm_stream:` 上，它要等到下一次 yield 之后才发现连接已断开。
    通过「独立生产者 Task + Queue + 定时轮询 request.is_disconnected()」，
    可以在最多 0.2s 内感知客户端断开并立即 `producer_task.cancel()`，真正中断下游推理止损！
    """
    queue: asyncio.Queue[SSEEvent | None] = asyncio.Queue(maxsize=128)
    producer_task = asyncio.create_task(producer_fn(queue))
    completed_normally = False

    try:
        while True:
            if await request.is_disconnected():
                logger.warning("Client disconnected detected, cancelling producer task")
                break

            try:
                item = await asyncio.wait_for(queue.get(), timeout=poll_interval)
            except asyncio.TimeoutError:
                if producer_task.done():
                    # 若生产者已异常退出但未发送 sentinel(None)，主动检查异常
                    if not producer_task.cancelled() and producer_task.exception():
                        raise producer_task.exception()  # type: ignore[misc]
                    completed_normally = True
                    break
                continue

            if item is None:
                completed_normally = True
                break

            yield item.format()

    finally:
        if not completed_normally:
            if not producer_task.done():
                producer_task.cancel()
            with suppress(asyncio.CancelledError):
                await producer_task
            if on_abort is not None:
                await on_abort()
        else:
            with suppress(asyncio.CancelledError):
                await producer_task
