"""FastAPI application entry point with lifespan resource management."""

from __future__ import annotations

import logging
import time
from contextlib import asynccontextmanager
from typing import AsyncIterator

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import PlainTextResponse
from redis.asyncio import Redis

from app.agent.context_manager import ContextManager
from app.agent.graph import DebugAgentGraph
from app.agent.memory import EpisodicMemoryStore
from app.agent.state import CheckpointStore
from app.agent.tool_router import ToolRouter
from app.api.routes import router
from app.core.config import get_settings
from app.core.database import DatabaseManager
from app.core.observability import MetricsRegistry, configure_logging
from app.core.redis_client import (
    InMemorySlidingWindowLimiter,
    RedisSlidingWindowLimiter,
)
from app.core.tracer import TraceRecorder
from app.gateway.llm_client import LLMGatewayClient
from app.mcp_servers.code_search import CODE_SEARCH_SCHEMA, CodeSearchServer
from app.mcp_servers.git_tools import GIT_TOOLS_SCHEMA, GitToolServer
from app.sandbox.pool import SandboxPool
from app.sandbox.runner import SandboxRunner

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Initialize shared async connection pools once on startup and close on shutdown."""
    settings = get_settings()
    configure_logging(json_format=not settings.dev_in_memory_mode)
    app.state.settings = settings
    app.state.metrics = MetricsRegistry()

    http_client = httpx.AsyncClient(
        limits=httpx.Limits(max_connections=200, max_keepalive_connections=50)
    )
    app.state.http_client = http_client

    db_manager: DatabaseManager | None = None
    redis_client: Redis | None = None

    if settings.dev_in_memory_mode:
        logger.warning(
            "Running in DEV_IN_MEMORY_MODE=true (using in-memory limiter & trace store)"
        )
        app.state.rate_limiter = InMemorySlidingWindowLimiter(
            limit=settings.rate_limit_requests,
            window_seconds=settings.rate_limit_window_seconds,
        )
        app.state.tracer = TraceRecorder(db_manager=None)
    else:
        raw_tokens = (settings.api_auth_tokens or "").strip()
        parsed_tokens = [
            p.strip()
            for p in raw_tokens.split(",")
            if ":" in p and p.split(":", 1)[0].strip() and p.split(":", 1)[1].strip()
        ]
        if not parsed_tokens:
            raise RuntimeError(
                "API_AUTH_TOKENS must contain at least one valid 'token:user_id' entry when DEV_IN_MEMORY_MODE=false."
            )
        from pathlib import Path

        raw_roots = (settings.allowed_repo_roots or "").strip()
        valid_roots = [
            Path(r.strip())
            for r in raw_roots.split(",")
            if r.strip() and Path(r.strip()).is_dir()
        ]
        if not valid_roots:
            raise RuntimeError(
                "ALLOWED_REPO_ROOTS must contain at least one existing directory when DEV_IN_MEMORY_MODE=false."
            )
        db_manager = DatabaseManager(
            database_url=settings.database_url,
            pool_size=settings.db_pool_size,
            max_overflow=settings.db_max_overflow,
        )
        await db_manager.init_tables()

        redis_client = Redis.from_url(settings.redis_url, decode_responses=False)
        await redis_client.ping()

        app.state.rate_limiter = RedisSlidingWindowLimiter(
            redis_client=redis_client,
            limit=settings.rate_limit_requests,
            window_seconds=settings.rate_limit_window_seconds,
        )
        app.state.tracer = TraceRecorder(db_manager=db_manager)

    app.state.llm_client = LLMGatewayClient(
        http_client=http_client,
        base_url=settings.llm_base_url,
        api_key=settings.llm_api_key,
        primary_model=settings.llm_primary_model,
        fallback_model=settings.llm_fallback_model,
        timeout_seconds=settings.llm_timeout_seconds,
        max_retries=settings.llm_max_retries,
    )

    # 非开发模式禁止静默降级为 Mock 沙箱：Docker 不可用时立即 Fail-Fast
    sandbox_pool = SandboxPool(
        image=settings.sandbox_image,
        pool_size=settings.sandbox_pool_size,
        cpu_limit=settings.sandbox_cpu_limit,
        mem_limit=settings.sandbox_mem_limit,
        network_disabled=settings.sandbox_network_disabled,
        cold_start_mode=settings.sandbox_cold_start_mode,
        allow_mock_fallback=settings.dev_in_memory_mode,
    )
    await sandbox_pool.start()
    app.state.db_manager = db_manager
    app.state.redis_client = redis_client
    app.state.sandbox_pool = sandbox_pool
    app.state.sandbox_runner = SandboxRunner(
        exec_timeout=settings.sandbox_exec_timeout,
    )

    # Week 3: 初始化 MCP 工具、Tool Router、Checkpoint 持久化与 Agent 状态机
    git_server = GitToolServer()
    code_search_server = CodeSearchServer()
    tool_router = ToolRouter()
    tool_router.register_tools(GIT_TOOLS_SCHEMA)
    tool_router.register_tools(CODE_SEARCH_SCHEMA)
    checkpoint_store = CheckpointStore(db_manager=db_manager)
    context_manager = ContextManager()
    memory_store = EpisodicMemoryStore(persist_path="data/episodic_memory.json")

    app.state.tool_router = tool_router
    app.state.checkpoint_store = checkpoint_store
    app.state.memory_store = memory_store
    app.state.agent_graph = DebugAgentGraph(
        llm_client=app.state.llm_client,
        sandbox_pool=sandbox_pool,
        sandbox_runner=app.state.sandbox_runner,
        git_server=git_server,
        code_search_server=code_search_server,
        tool_router=tool_router,
        context_manager=context_manager,
        checkpoint_store=checkpoint_store,
        tracer=app.state.tracer,
        memory_store=memory_store,
    )

    try:
        yield
    finally:
        await sandbox_pool.shutdown()
        await http_client.aclose()
        if redis_client is not None:
            await redis_client.aclose()
        if db_manager is not None:
            await db_manager.close()


app = FastAPI(title="TraceFix Agent Runtime", version="0.1.0", lifespan=lifespan)


@app.middleware("http")
async def metrics_middleware(request: Request, call_next):
    start_ns = time.perf_counter_ns()
    response = await call_next(request)
    elapsed_ms = (time.perf_counter_ns() - start_ns) / 1_000_000
    metrics = getattr(request.app.state, "metrics", None)
    if metrics is not None and request.url.path != "/metrics":
        metrics.record_http_request(
            method=request.method,
            path=request.url.path,
            status_code=response.status_code,
            latency_ms=elapsed_ms,
        )
    return response


@app.get("/metrics", include_in_schema=False)
async def prometheus_metrics(request: Request) -> PlainTextResponse:
    """Expose Prometheus-compatible runtime and sandbox pool metrics."""
    metrics = request.app.state.metrics
    stats = getattr(getattr(request.app.state, "sandbox_pool", None), "stats", None)
    return PlainTextResponse(
        content=metrics.render_prometheus(sandbox_stats=stats),
        media_type="text/plain; version=0.0.4; charset=utf-8",
    )


app.include_router(router)
