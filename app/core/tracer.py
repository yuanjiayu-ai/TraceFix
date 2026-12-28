"""Observability tracer for recording TTFT, latency, token usage, and status."""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from app.core.database import AgentTask, DatabaseManager, TaskTrace


@dataclass(slots=True)
class TraceRecord:
    """In-memory representation of a span record."""

    id: str
    task_id: str
    span_name: str
    model_name: str | None
    ttft_ms: int | None
    latency_ms: int
    prompt_tokens: int
    completion_tokens: int
    status: str
    error_msg: str | None
    created_at: str


class TraceRecorder:
    """Stores spans into PostgreSQL when available, or into an in-memory buffer in dev mode."""

    def __init__(self, db_manager: DatabaseManager | None = None):
        self.db_manager = db_manager
        self._memory_tasks: dict[str, dict[str, Any]] = {}
        self._memory_traces: dict[str, list[TraceRecord]] = {}

    async def create_task(
        self,
        user_id: str,
        repo_url: str,
        traceback_text: str,
        commit_sha: str | None = None,
    ) -> uuid.UUID:
        task_id = uuid.uuid4()
        if self.db_manager is None:
            self._memory_tasks[str(task_id)] = {
                "id": str(task_id),
                "user_id": user_id,
                "repo_url": repo_url,
                "commit_sha": commit_sha,
                "traceback_text": traceback_text,
                "status": "RUNNING",
            }
            self._memory_traces.setdefault(str(task_id), [])
            return task_id

        async with self.db_manager.session_factory() as session:
            task = AgentTask(
                id=task_id,
                user_id=user_id,
                repo_url=repo_url,
                commit_sha=commit_sha,
                traceback_text=traceback_text,
                status="RUNNING",
            )
            session.add(task)
            await session.commit()
        return task_id

    async def update_task_status(
        self,
        task_id: uuid.UUID,
        status: str,
        error_msg: str | None = None,
    ) -> None:
        if self.db_manager is None:
            if str(task_id) in self._memory_tasks:
                self._memory_tasks[str(task_id)]["status"] = status
                self._memory_tasks[str(task_id)]["error_msg"] = error_msg
            return

        async with self.db_manager.session_factory() as session:
            task = await session.get(AgentTask, task_id)
            if task is not None:
                task.status = status
                task.error_msg = error_msg
                await session.commit()

    async def get_task_owner(self, task_id: uuid.UUID) -> str | None:
        """Return the user_id owning this task, or None if not found."""
        if self.db_manager is None:
            task_info = self._memory_tasks.get(str(task_id))
            return task_info.get("user_id") if task_info else None

        async with self.db_manager.session_factory() as session:
            task = await session.get(AgentTask, task_id)
            return task.user_id if task is not None else None

    async def record_span(
        self,
        task_id: uuid.UUID,
        span_name: str,
        latency_ms: int,
        model_name: str | None = None,
        ttft_ms: int | None = None,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        status: str = "OK",
        error_msg: str | None = None,
    ) -> TraceRecord:
        record = TraceRecord(
            id=str(uuid.uuid4()),
            task_id=str(task_id),
            span_name=span_name,
            model_name=model_name,
            ttft_ms=ttft_ms,
            latency_ms=latency_ms,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            status=status,
            error_msg=error_msg,
            created_at=datetime.now(timezone.utc).isoformat(),
        )
        if self.db_manager is None:
            self._memory_traces.setdefault(str(task_id), []).append(record)
            return record

        async with self.db_manager.session_factory() as session:
            db_trace = TaskTrace(
                id=uuid.UUID(record.id),
                task_id=task_id,
                span_name=span_name,
                model_name=model_name,
                ttft_ms=ttft_ms,
                latency_ms=latency_ms,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                status=status,
                error_msg=error_msg,
            )
            session.add(db_trace)
            await session.commit()
        return record

    async def get_task_traces(self, task_id: uuid.UUID) -> list[TraceRecord]:
        if self.db_manager is None:
            return list(self._memory_traces.get(str(task_id), []))

        from sqlalchemy import select

        async with self.db_manager.session_factory() as session:
            stmt = (
                select(TaskTrace)
                .where(TaskTrace.task_id == task_id)
                .order_by(TaskTrace.created_at.asc())
            )
            rows = (await session.scalars(stmt)).all()
            return [
                TraceRecord(
                    id=str(r.id),
                    task_id=str(r.task_id),
                    span_name=r.span_name,
                    model_name=r.model_name,
                    ttft_ms=r.ttft_ms,
                    latency_ms=r.latency_ms,
                    prompt_tokens=r.prompt_tokens,
                    completion_tokens=r.completion_tokens,
                    status=r.status,
                    error_msg=r.error_msg,
                    created_at=r.created_at.isoformat(),
                )
                for r in rows
            ]


@dataclass
class SpanTimer:
    """Lightweight timer helper for measuring TTFT and total span latency."""

    start_ns: int = field(default_factory=time.perf_counter_ns)
    first_token_ns: int | None = None

    def mark_first_token(self) -> None:
        if self.first_token_ns is None:
            self.first_token_ns = time.perf_counter_ns()

    @property
    def ttft_ms(self) -> int | None:
        if self.first_token_ns is None:
            return None
        return int((self.first_token_ns - self.start_ns) / 1_000_000)

    @property
    def elapsed_ms(self) -> int:
        return int((time.perf_counter_ns() - self.start_ns) / 1_000_000)
