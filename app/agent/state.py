"""Agent state definitions and checkpoint persistence for fault recovery.

面试核心考点：

1. 为什么需要把每一步的状态持久化到数据库？
   Agent 多轮迭代（解析→检索→改代码→跑测试→反思→再改→再测）经常持续数十秒甚至数分钟。
   如果中间任何一步网络超时、模型 API 报错、或者用户手动取消再恢复：
   - 没有 Checkpoint：只能从头重跑，浪费所有已消耗的 Token 和沙箱算力
   - 有 Checkpoint：从最近成功的 Node 恢复，只重跑失败的那一步

2. 为什么用 JSONB 存状态而不是 pickle/二进制？
   - JSONB 可以直接在 SQL 中做条件查询（如筛选所有 status=FAILED 的 Checkpoint）
   - 可读性强，debug 时直接在 pgAdmin 里看到每步的候选文件、已尝试的 diff、报错摘要
   - pickle 有安全风险（反序列化任意代码），且跨 Python 版本不兼容

3. 状态机 vs 纯 Chain 的区别？
   纯 Chain（如 LangChain SequentialChain）是线性执行，一条路走到底。
   状态机有分支（pytest 通过→结束；失败→反思→再改→重新跑）和熔断（超过最大重试次数→强制退出），
   更贴近真实生产 Agent 的控制流需求。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class NodeName(str, Enum):
    """State machine node identifiers."""

    PARSE_TRACEBACK = "parse_traceback"
    SEARCH_CODE = "search_code"
    GENERATE_PATCH = "generate_patch"
    SANDBOX_TEST = "sandbox_test"
    REFLECT = "reflect"
    COMPLETED = "completed"
    CIRCUIT_BREAK = "circuit_break"


class TaskStatus(str, Enum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"
    ABORTED = "ABORTED"
    CIRCUIT_BROKEN = "CIRCUIT_BROKEN"


@dataclass
class AgentState:
    """Mutable state carried through the Agent state machine.

    面试追问：为什么把所有中间数据放在一个 dataclass 里传递？
    而不是用函数参数一路传下去？
    - 状态机的节点之间需要共享和累积信息（如已尝试过的 patch 列表）
    - Checkpoint 需要序列化整个上下文做快照，单一 dataclass 比散落的局部变量容易序列化
    - 添加新字段时只改一处，不用修改所有节点的函数签名
    """

    task_id: str
    repo_url: str
    traceback_text: str
    commit_sha: str | None = None
    user_id: str = ""
    repo_local_path: str = ""

    # 当前节点
    current_node: NodeName = NodeName.PARSE_TRACEBACK
    step_index: int = 0

    # 解析阶段输出
    parsed_error_type: str = ""
    parsed_error_message: str = ""
    parsed_error_file: str = ""
    parsed_error_line: int = 0
    parsed_stack_frames: list[dict[str, Any]] = field(default_factory=list)

    # 代码检索阶段输出
    relevant_code_chunks: list[dict[str, Any]] = field(default_factory=list)
    git_recent_changes: list[dict[str, Any]] = field(default_factory=list)
    search_query_override: str = ""
    research_count: int = 0

    # 补丁生成阶段
    current_patch: dict[str, str] = field(default_factory=dict)  # {filepath: new_content}
    patch_history: list[dict[str, str]] = field(default_factory=list)

    # 沙箱测试阶段
    test_path: str = ""
    test_exit_code: int = -1
    test_output: str = ""
    test_passed: bool = False

    # 反思与熔断
    iteration_count: int = 0
    read_count: int = 0
    reproduce: bool = False
    reproduction: dict[str, Any] = field(default_factory=dict)
    max_iterations: int = 3
    reflection_notes: list[str] = field(default_factory=list)

    # LLM 累积 Token 统计
    total_prompt_tokens: int = 0
    total_completion_tokens: int = 0

    # 最终结果
    final_status: TaskStatus = TaskStatus.RUNNING
    final_patch: dict[str, str] = field(default_factory=dict)
    error_message: str = ""

    def to_checkpoint_payload(self) -> dict[str, Any]:
        """Serialize state to JSON-compatible dict for PostgreSQL JSONB storage."""
        return {
            "task_id": self.task_id,
            "user_id": self.user_id,
            "repo_url": self.repo_url,
            "repo_local_path": self.repo_local_path,
            "traceback_text": self.traceback_text[:500],  # 截断防止 JSONB 过大
            "commit_sha": self.commit_sha,
            "current_node": self.current_node.value,
            "step_index": self.step_index,
            "parsed_error_type": self.parsed_error_type,
            "parsed_error_message": self.parsed_error_message,
            "parsed_error_file": self.parsed_error_file,
            "parsed_error_line": self.parsed_error_line,
            "search_query_override": self.search_query_override,
            "research_count": self.research_count,
            "relevant_chunks_count": len(self.relevant_code_chunks),
            "relevant_code_chunks": self.relevant_code_chunks[:10],
            "current_patch": dict(self.current_patch),
            "current_patch_files": list(self.current_patch.keys()),
            "patch_history": [dict(p) for p in self.patch_history[-5:]],
            "test_path": self.test_path,
            "test_exit_code": self.test_exit_code,
            "test_passed": self.test_passed,
            "test_output": self.test_output[:2000],
            "reproduce": self.reproduce,
            "reproduction": dict(self.reproduction),
            "read_count": self.read_count,
            "iteration_count": self.iteration_count,
            "max_iterations": self.max_iterations,
            "total_prompt_tokens": self.total_prompt_tokens,
            "total_completion_tokens": self.total_completion_tokens,
            "reflection_notes": self.reflection_notes[-3:],  # 只保留最近 3 条
        }

    @classmethod
    def from_checkpoint_payload(
        cls, payload: dict[str, Any], full_traceback: str
    ) -> "AgentState":
        """Reconstruct state from a checkpoint for resumption."""
        state = cls(
            task_id=payload["task_id"],
            repo_url=payload["repo_url"],
            traceback_text=full_traceback,
            commit_sha=payload.get("commit_sha"),
            user_id=payload.get("user_id", ""),
            repo_local_path=payload.get("repo_local_path", ""),
            max_iterations=payload.get("max_iterations", 3),
        )
        state.current_node = NodeName(payload["current_node"])
        state.step_index = payload.get("step_index", 0)
        state.parsed_error_type = payload.get("parsed_error_type", "")
        state.parsed_error_message = payload.get("parsed_error_message", "")
        state.parsed_error_file = payload.get("parsed_error_file", "")
        state.parsed_error_line = payload.get("parsed_error_line", 0)
        state.search_query_override = payload.get("search_query_override", "")
        state.research_count = payload.get("research_count", 0)
        state.relevant_code_chunks = list(payload.get("relevant_code_chunks", []))
        state.current_patch = dict(payload.get("current_patch", {}))
        state.patch_history = [dict(p) for p in payload.get("patch_history", [])]
        state.test_path = payload.get("test_path", "")
        state.test_exit_code = payload.get("test_exit_code", -1)
        state.test_passed = payload.get("test_passed", False)
        state.test_output = payload.get("test_output", "")
        state.reproduce = payload.get("reproduce", False)
        state.reproduction = dict(payload.get("reproduction", {}))
        state.read_count = payload.get("read_count", 0)
        state.iteration_count = payload.get("iteration_count", 0)
        state.total_prompt_tokens = payload.get("total_prompt_tokens", 0)
        state.total_completion_tokens = payload.get("total_completion_tokens", 0)
        state.reflection_notes = list(payload.get("reflection_notes", []))
        return state


class CheckpointStore:
    """Persist and retrieve Agent state checkpoints.

    In-memory mode for dev, PostgreSQL JSONB (task_checkpoints table) for production.
    """

    def __init__(self, db_manager: Any | None = None) -> None:
        self.db_manager = db_manager
        self._memory_store: dict[str, list[dict[str, Any]]] = {}

    async def save(
        self, task_id: str, step_index: int, node_name: str, payload: dict[str, Any]
    ) -> None:
        if self.db_manager is None:
            checkpoints = self._memory_store.setdefault(task_id, [])
            checkpoints.append(
                {
                    "id": str(uuid.uuid4()),
                    "task_id": task_id,
                    "step_index": step_index,
                    "node_name": node_name,
                    "state_payload": payload,
                }
            )
            return

        from app.core.database import TaskCheckpoint

        async with self.db_manager.session_factory() as session:
            cp = TaskCheckpoint(
                task_id=uuid.UUID(task_id),
                step_index=step_index,
                node_name=node_name,
                state_payload=payload,
            )
            session.add(cp)
            await session.commit()

    async def get_latest(self, task_id: str) -> dict[str, Any] | None:
        if self.db_manager is None:
            checkpoints = self._memory_store.get(task_id, [])
            return checkpoints[-1] if checkpoints else None

        from sqlalchemy import select
        from app.core.database import TaskCheckpoint

        async with self.db_manager.session_factory() as session:
            stmt = (
                select(TaskCheckpoint)
                .where(TaskCheckpoint.task_id == uuid.UUID(task_id))
                .order_by(TaskCheckpoint.step_index.desc())
                .limit(1)
            )
            row = (await session.scalars(stmt)).first()
            if row is None:
                return None
            return {
                "id": str(row.id),
                "task_id": str(row.task_id),
                "step_index": row.step_index,
                "node_name": row.node_name,
                "state_payload": row.state_payload,
            }

    async def get_all(self, task_id: str) -> list[dict[str, Any]]:
        if self.db_manager is None:
            return list(self._memory_store.get(task_id, []))

        from sqlalchemy import select
        from app.core.database import TaskCheckpoint

        async with self.db_manager.session_factory() as session:
            stmt = (
                select(TaskCheckpoint)
                .where(TaskCheckpoint.task_id == uuid.UUID(task_id))
                .order_by(TaskCheckpoint.step_index.asc())
            )
            rows = (await session.scalars(stmt)).all()
            return [
                {
                    "id": str(r.id),
                    "task_id": str(r.task_id),
                    "step_index": r.step_index,
                    "node_name": r.node_name,
                    "state_payload": r.state_payload,
                }
                for r in rows
            ]
