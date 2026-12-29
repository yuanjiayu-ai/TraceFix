"""Async streaming LLM gateway client with retry, fallback, and cancellation safety."""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from typing import Any, AsyncIterator

import httpx

from app.core.tracer import SpanTimer

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class StreamChunk:
    """Normalized chunk emitted by the LLM gateway."""

    content: str
    model: str
    ttft_ms: int | None = None
    prompt_tokens: int = 0
    completion_tokens: int = 0
    done: bool = False


class LLMGatewayError(RuntimeError):
    """Raised when both primary and fallback models fail."""


class LLMGatewayClient:
    """OpenAI-compatible streaming client with exponential backoff and model fallback.

    工程设计要点：
    1. 连接池复用：在 lifespan 中注入全局 httpx.AsyncClient，避免每次推理重复做 TLS 握手。
    2. 退避重试与降级：主模型遭遇 429/5xx/Timeout 时指数退避重试，仍失败则切换备用模型。
    3. 取消传播（极重要）：决不吞掉 asyncio.CancelledError。当外部因客户端断开而取消任务时，
       async with client.stream(...) 会立即关闭底层 TCP Socket，终止上游继续生成与计费。
    """

    RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}

    def __init__(
        self,
        http_client: httpx.AsyncClient,
        base_url: str,
        api_key: str,
        primary_model: str,
        fallback_model: str,
        timeout_seconds: float = 30.0,
        max_retries: int = 2,
    ):
        self.http_client = http_client
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.primary_model = primary_model
        self.fallback_model = fallback_model
        self.timeout_seconds = timeout_seconds
        self.first_token_timeout_seconds = 1200.0  # allow upstream queueing with SSE keep-alives
        self.max_retries = max_retries

    async def stream_chat(
        self,
        messages: list[dict[str, str]],
        temperature: float = 0.2,
    ) -> AsyncIterator[StreamChunk]:
        """Stream tokens from primary model, falling back to fallback_model on failure."""
        models_to_try = [self.primary_model]
        if self.fallback_model and self.fallback_model != self.primary_model:
            models_to_try.append(self.fallback_model)

        last_error: Exception | None = None

        for model_name in models_to_try:
            for attempt in range(self.max_retries + 1):
                emitted_any = False
                try:
                    async for chunk in self._stream_single_attempt(
                        model=model_name,
                        messages=messages,
                        temperature=temperature,
                    ):
                        if chunk.content:
                            emitted_any = True
                        yield chunk
                    return
                except asyncio.CancelledError:
                    # 必须直接向上抛出，保证任务能被及时 Abort
                    logger.info("LLM stream cancelled mid-flight (model=%s)", model_name)
                    raise
                except Exception as exc:
                    last_error = exc
                    if emitted_any:
                        # 已经向下游吐出部分内容时禁止重试/降级拼接，避免两次尝试输出混成一个损坏补丁
                        raise LLMGatewayError(
                            f"Upstream stream interrupted after partial output on model={model_name}: {exc}"
                        ) from exc
                    if not self._is_retryable(exc):
                        logger.warning(
                            "Non-retryable LLM error on model=%s: %s", model_name, exc
                        )
                        break

                    if attempt < self.max_retries:
                        backoff = 0.5 * (2**attempt)
                        logger.warning(
                            "Retryable LLM error on model=%s (attempt=%d/%d), "
                            "retrying in %.1fs: %s",
                            model_name,
                            attempt + 1,
                            self.max_retries + 1,
                            backoff,
                            exc,
                        )
                        await asyncio.sleep(backoff)

            logger.warning("Model %s exhausted retries, trying fallback if any", model_name)

        raise LLMGatewayError(f"All models failed: {last_error}")

    async def _stream_single_attempt(
        self,
        model: str,
        messages: list[dict[str, str]],
        temperature: float,
    ) -> AsyncIterator[StreamChunk]:
        if not self.api_key:
            async for chunk in self._mock_stream(model=model, messages=messages):
                yield chunk
            return

        url = f"{self.base_url}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "stream": True,
            "stream_options": {"include_usage": True},
        }

        timer = SpanTimer()
        prompt_tokens = 0
        completion_tokens = 0
        saw_done = False
        finish_reason: str | None = None

        async with self.http_client.stream(
            "POST",
            url,
            headers=headers,
            json=payload,
            timeout=self.timeout_seconds,
        ) as response:
            if response.status_code >= 400:
                body = (await response.aread()).decode("utf-8", errors="ignore")
                raise _HTTPStatusError(response.status_code, body[:300])

            # Heartbeats reset httpx's socket timeout without delivering any tokens.
            lines = response.aiter_lines()
            loop = asyncio.get_running_loop()
            deadline = loop.time() + self.first_token_timeout_seconds
            while True:
                try:
                    async with asyncio.timeout_at(deadline):
                        line = await anext(lines)
                except StopAsyncIteration:
                    break
                except TimeoutError as exc:
                    raise httpx.ReadTimeout("LLM stream stalled without content") from exc
                if not line or not line.startswith("data:"):
                    continue
                data_str = line[5:].strip()
                if data_str == "[DONE]":
                    saw_done = True
                    break

                data = json.loads(data_str)
                usage = data.get("usage")
                if isinstance(usage, dict):
                    prompt_tokens = int(usage.get("prompt_tokens") or prompt_tokens)
                    completion_tokens = int(
                        usage.get("completion_tokens") or completion_tokens
                    )

                choices = data.get("choices") or []
                if not choices:
                    continue
                if choices[0].get("finish_reason"):
                    finish_reason = str(choices[0]["finish_reason"])
                delta = choices[0].get("delta") or {}
                token = delta.get("content") or ""
                if token or delta.get("reasoning_content"):
                    deadline = loop.time() + self.timeout_seconds
                if token:
                    timer.mark_first_token()
                    yield StreamChunk(
                        content=token,
                        model=model,
                        ttft_ms=timer.ttft_ms,
                    )

        if finish_reason == "length":
            raise LLMGatewayError(
                f"Upstream stream truncated by max token length (finish_reason=length, model={model})"
            )

        if not saw_done and not finish_reason:
            raise LLMGatewayError(
                f"Upstream stream ended prematurely without [DONE] or finish_reason (model={model})"
            )

        yield StreamChunk(
            content="",
            model=model,
            ttft_ms=timer.ttft_ms,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            done=True,
        )

    async def _mock_stream(
        self,
        model: str,
        messages: list[dict[str, str]],
    ) -> AsyncIterator[StreamChunk]:
        """Local zero-cost mock stream for testing SSE abort, TTFT, and rate limiting."""
        timer = SpanTimer()
        user_query = messages[-1]["content"][:80] if messages else ""
        demo_tokens = [
            "[Mock Mode] ",
            "已收到故障堆栈，正在分析根因：",
            f"目标上下文片段='{user_query}'。",
            "Step 1: 解析 Traceback 异常帧与最近 Git Commit 变更；",
            "Step 2: 通过 MCP 检索关联函数实现；",
            "Step 3: 准备分配预热 Docker 沙箱复现单测；",
            "Step 4: 模拟补丁。\n```patch\nFILE: auth/session.py\ndef get_header(headers, key):\n    return headers.get(key)\n```\n",
        ]
        # 首字延迟模拟
        await asyncio.sleep(0.15)
        for idx, token in enumerate(demo_tokens, start=1):
            timer.mark_first_token()
            yield StreamChunk(content=token, model=model, ttft_ms=timer.ttft_ms)
            # 模拟慢速流式生成，方便你在终端用 curl 按 Ctrl+C 观察 Abort 效果
            await asyncio.sleep(0.4 if idx < len(demo_tokens) else 0.1)

        yield StreamChunk(
            content="",
            model=model,
            ttft_ms=timer.ttft_ms,
            prompt_tokens=64,
            completion_tokens=len(demo_tokens) * 12,
            done=True,
        )

    def _is_retryable(self, exc: Exception) -> bool:
        if isinstance(exc, (httpx.TimeoutException, httpx.ConnectError)):
            return True
        if isinstance(exc, _HTTPStatusError):
            return exc.status_code in self.RETRYABLE_STATUS_CODES
        return False


class _HTTPStatusError(RuntimeError):
    def __init__(self, status_code: int, body: str):
        super().__init__(f"HTTP {status_code}: {body}")
        self.status_code = status_code
