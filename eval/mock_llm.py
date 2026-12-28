"""Standalone OpenAI-compatible Mock LLM Server for zero-cost Locust load testing.

为什么专门写一个独立进程 Mock LLM 服务？
在用 Locust 压测网关并发 QPS、Redis 限流、连接池上限和 SSE 断连 Abort 时，
如果直接打真实商业大模型 API：
1. 会被上游 API 限流（429），测不出你自己网关的真实吞吐上限；
2. 几千次压测请求会白白烧掉大量 Token 费用。

使用方式：
    # 终端 1：启动可控延迟 Mock LLM 服务（模拟首字 80ms，每 token 20ms）
    MOCK_TTFT_MS=80 MOCK_TOKEN_DELAY_MS=20 uv run uvicorn eval.mock_llm:app --port 8001

    # 终端 2：将 TraceFix 的 .env 指向 http://localhost:8001/v1 并设置任意 LLM_API_KEY=mock
    uv run uvicorn app.main:app --port 8000

    # 终端 3：运行 Locust 压测
    uv run locust -f loadtest/locustfile.py --host http://localhost:8000
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from typing import Any, AsyncIterator

from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse

app = FastAPI(title="TraceFix Mock OpenAI Server", version="0.1.0")

MOCK_TTFT_MS = int(os.getenv("MOCK_TTFT_MS", "60"))
MOCK_TOKEN_DELAY_MS = int(os.getenv("MOCK_TOKEN_DELAY_MS", "15"))


async def _stream_openai_chunks(model: str, request: Request) -> AsyncIterator[str]:
    tokens = [
        "Root cause: missing key handling.\n",
        "```patch\n",
        "FILE: session.py\n",
        "class SessionManager:\n",
        "    def __init__(self, headers=None):\n",
        "        self.headers = headers or {}\n\n",
        "    def get_auth_token(self):\n",
        "        return self.headers.get('authorization')\n",
        "```\n",
    ]
    created = int(time.time())

    await asyncio.sleep(MOCK_TTFT_MS / 1000.0)
    for tok in tokens:
        if await request.is_disconnected():
            return
        payload = {
            "id": f"chatcmpl-mock-{created}",
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": [{"index": 0, "delta": {"content": tok}, "finish_reason": None}],
        }
        yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
        await asyncio.sleep(MOCK_TOKEN_DELAY_MS / 1000.0)

    final_payload = {
        "id": f"chatcmpl-mock-{created}",
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 120, "completion_tokens": 48, "total_tokens": 168},
    }
    yield f"data: {json.dumps(final_payload, ensure_ascii=False)}\n\n"
    yield "data: [DONE]\n\n"


@app.post("/v1/chat/completions")
async def chat_completions(request: Request) -> StreamingResponse:
    body: dict[str, Any] = await request.json()
    model = str(body.get("model", "mock-gpt"))
    return StreamingResponse(
        _stream_openai_chunks(model=model, request=request),
        media_type="text/event-stream",
    )


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}
