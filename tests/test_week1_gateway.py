"""Week 1 tests covering rate limiting, LLM fallback, SSE streaming, and disconnect Abort."""

from __future__ import annotations

import asyncio
from typing import AsyncIterator

import httpx
import pytest
from fastapi.testclient import TestClient

from app.core.redis_client import InMemorySlidingWindowLimiter
from app.gateway.llm_client import LLMGatewayClient, StreamChunk
from app.gateway.sse import SSEEvent, stream_with_disconnect_guard
from app.main import app


@pytest.mark.asyncio
async def test_in_memory_sliding_window_rate_limit() -> None:
    limiter = InMemorySlidingWindowLimiter(limit=2, window_seconds=60)

    r1 = await limiter.allow("user-1")
    r2 = await limiter.allow("user-1")
    r3 = await limiter.allow("user-1")
    r_other = await limiter.allow("user-2")

    assert r1.allowed and r1.remaining == 1
    assert r2.allowed and r2.remaining == 0
    assert not r3.allowed and r3.retry_after_ms > 0
    assert r_other.allowed


@pytest.mark.asyncio
async def test_llm_gateway_falls_back_on_primary_failure() -> None:
    class FlakyGateway(LLMGatewayClient):
        async def _stream_single_attempt(
            self, model: str, messages: list[dict[str, str]], temperature: float
        ) -> AsyncIterator[StreamChunk]:
            if model == self.primary_model:
                raise httpx.ConnectError("primary down")
            yield StreamChunk(content="fallback ok", model=model, ttft_ms=10)
            yield StreamChunk(
                content="",
                model=model,
                ttft_ms=10,
                prompt_tokens=5,
                completion_tokens=2,
                done=True,
            )

    async with httpx.AsyncClient() as http_client:
        gw = FlakyGateway(
            http_client=http_client,
            base_url="http://mock",
            api_key="dummy",
            primary_model="primary-m",
            fallback_model="fallback-m",
            max_retries=0,
        )
        chunks = [c async for c in gw.stream_chat([{"role": "user", "content": "hi"}])]

    assert chunks[0].model == "fallback-m"
    assert chunks[0].content == "fallback ok"
    assert chunks[-1].done is True


@pytest.mark.asyncio
async def test_sse_disconnect_guard_aborts_producer() -> None:
    class DisconnectingRequest:
        def __init__(self) -> None:
            self.checks = 0

        async def is_disconnected(self) -> bool:
            self.checks += 1
            return self.checks >= 2

    producer_cancelled = asyncio.Event()
    abort_called = asyncio.Event()

    async def slow_producer(queue: asyncio.Queue[SSEEvent | None]) -> None:
        try:
            await queue.put(SSEEvent(event="chunk", data={"content": "first"}))
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            producer_cancelled.set()
            raise

    async def on_abort() -> None:
        abort_called.set()

    emitted: list[str] = []
    async for raw in stream_with_disconnect_guard(
        request=DisconnectingRequest(),  # type: ignore[arg-type]
        producer_fn=slow_producer,
        on_abort=on_abort,
        poll_interval=0.05,
    ):
        emitted.append(raw)

    assert len(emitted) == 1
    assert producer_cancelled.is_set()
    assert abort_called.is_set()


def test_diagnose_stream_and_traces_end_to_end() -> None:
    with TestClient(app) as client:
        resp = client.get("/api/v1/health")
        assert resp.status_code == 200
        assert resp.json()["status"] == "ok"

        with client.stream(
            "POST",
            "/api/v1/diagnose/stream",
            headers={"X-User-Id": "test-user"},
            json={
                "repo_url": "https://github.com/psf/requests",
                "traceback_text": "KeyError: 'authorization' in auth.py line 42",
            },
        ) as stream_resp:
            assert stream_resp.status_code == 200
            task_id = stream_resp.headers["x-task-id"]
            body = "".join(stream_resp.iter_text())

        assert "event: meta" in body
        assert "event: chunk" in body
        assert "event: done" in body

        trace_resp = client.get(
            f"/api/v1/traces/{task_id}", headers={"X-User-Id": "test-user"}
        )
        assert trace_resp.status_code == 200
        trace_data = trace_resp.json()
        assert trace_data["count"] == 1
        assert trace_data["traces"][0]["status"] == "OK"


def test_health_ready_ok_and_degraded(monkeypatch: pytest.MonkeyPatch) -> None:
    with TestClient(app) as client:
        ready_resp = client.get("/api/v1/health/ready")
        assert ready_resp.status_code == 200
        ready_data = ready_resp.json()
        assert ready_data["status"] == "ready"
        assert ready_data["checks"]["sandbox_pool"] == "ok"

        monkeypatch.setattr(app.state.sandbox_pool, "is_healthy", lambda: False)
        degraded_resp = client.get("/api/v1/health/ready")
        assert degraded_resp.status_code == 503
        degraded_data = degraded_resp.json()
        assert degraded_data["status"] == "not_ready"
        assert degraded_data["checks"]["sandbox_pool"] == "error"


def test_prometheus_metrics_endpoint() -> None:
    with TestClient(app) as client:
        client.get("/api/v1/health")
        metrics_resp = client.get("/metrics")
        assert metrics_resp.status_code == 200
        assert "text/plain" in metrics_resp.headers["content-type"]
        assert "tracefix_http_requests_total" in metrics_resp.text
        assert "tracefix_sandbox_idle_containers" in metrics_resp.text


@pytest.mark.asyncio
async def test_sandbox_pool_fail_fast_when_mock_fallback_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.sandbox import pool as pool_module

    monkeypatch.setattr(pool_module, "DOCKER_AVAILABLE", False)
    pool = pool_module.SandboxPool(pool_size=1, allow_mock_fallback=False)
    with pytest.raises(RuntimeError):
        await pool.start()


def test_error_detail_sanitized_in_non_dev_mode() -> None:
    from types import SimpleNamespace

    from app.api.routes import _safe_error_detail

    exc = RuntimeError("postgres://user:secret@db:5432/tracefix connection refused")
    prod_req = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(settings=SimpleNamespace(dev_in_memory_mode=False)))
    )
    dev_req = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(settings=SimpleNamespace(dev_in_memory_mode=True)))
    )

    prod_msg = _safe_error_detail(prod_req, exc, "task-xyz")  # type: ignore[arg-type]
    assert "secret" not in prod_msg
    assert "task-xyz" in prod_msg

    dev_msg = _safe_error_detail(dev_req, exc, "task-xyz")  # type: ignore[arg-type]
    assert "secret" in dev_msg
