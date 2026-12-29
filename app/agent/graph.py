"""Async Agent state machine orchestrating debugging end-to-end.

状态流转图：
    PARSE_TRACEBACK
          │
          ▼
     SEARCH_CODE (Tool RAG + Git变更感知 + AST/BM25混合检索)
          │
          ▼
    GENERATE_PATCH ◄──────────────────────┐
          │                               │
          ▼                               │ (重试：带反思摘要 + 截断报错)
     SANDBOX_TEST (预热Docker沙箱跑pytest) │
          │                               │
      ┌───┴────┐                          │
      │通过    │失败                       │
      ▼        ▼                          │
  COMPLETED  REFLECT ──(已有上下文)────────┘
               ├──(发现新文件或缺少上下文)──► SEARCH_CODE
               │
               │ (达到 max_iterations 或检测到重复相同补丁)
               ▼
         CIRCUIT_BREAK (强制熔断止损)

面试核心考点：
1. 为什么不用 while True 写死循环，而是显式状态机 + Checkpoint？
   - 每个节点执行完立即落盘 Checkpoint，进程重启或网络抖动后可从当前节点继续跑，不重复烧 Token。
   - 显式熔断条件（max_iterations + 重复补丁检测）防止 Agent 陷入无限修改同一行代码的死循环。
2. 如何在长链路 Agent 执行中保证客户端断开时秒级止损？
   - 所有节点内部均为 async 协程，且不吞掉 asyncio.CancelledError；
   - SANDBOX_TEST 节点把 pool.release(sb) 放在 try...finally 中，即使被 cancel 也不会泄漏容器！
"""

from __future__ import annotations

import asyncio
import difflib
import hashlib
import json
import logging
import re
import uuid
from typing import Any, Awaitable, Callable

from app.agent import reproduction
from app.agent.context_manager import ContextManager
from app.agent.diagnostics import excerpt
from app.agent.memory import EpisodicMemoryStore
from app.agent.source_edit import (
    RANGE,
    READ_LIMIT,
    REQUEST,
    checked_edits,
    source_window,
)
from app.agent.state import AgentState, CheckpointStore, NodeName, TaskStatus
from app.agent.tool_router import ToolRouter
from app.core.tracer import SpanTimer, TraceRecorder
from app.gateway.llm_client import LLMGatewayClient
from app.mcp_servers.code_search import CodeSearchServer
from app.mcp_servers.git_tools import GitToolServer
from app.sandbox.pool import SandboxPool
from app.sandbox.runner import SandboxRunner

logger = logging.getLogger(__name__)

EventCallback = Callable[[str, dict[str, Any]], Awaitable[None]]


class DebugAgentGraph:
    """Production-style async state machine for automated bug diagnosis & repair."""

    def __init__(
        self,
        llm_client: LLMGatewayClient,
        sandbox_pool: SandboxPool,
        sandbox_runner: SandboxRunner,
        git_server: GitToolServer,
        code_search_server: CodeSearchServer,
        tool_router: ToolRouter,
        context_manager: ContextManager,
        checkpoint_store: CheckpointStore,
        tracer: TraceRecorder,
        memory_store: EpisodicMemoryStore | None = None,
    ):
        self.llm_client = llm_client
        self.sandbox_pool = sandbox_pool
        self.sandbox_runner = sandbox_runner
        self.git_server = git_server
        self.code_search_server = code_search_server
        self.tool_router = tool_router
        self.context_manager = context_manager
        self.checkpoint_store = checkpoint_store
        self.tracer = tracer
        self.memory_store = memory_store or EpisodicMemoryStore()

    async def run(
        self,
        state: AgentState,
        repo_local_path: str = "",
        on_event: EventCallback | None = None,
    ) -> AgentState:
        """Execute the state machine from state.current_node until terminal state."""
        seen_patch_hashes: set[str] = set()

        async def emit(event_name: str, payload: dict[str, Any]) -> None:
            if on_event is not None:
                await on_event(event_name, payload)

        node_handlers = {
            NodeName.PARSE_TRACEBACK: self._node_parse_traceback,
            NodeName.SEARCH_CODE: self._node_search_code,
            NodeName.GENERATE_PATCH: self._node_generate_patch,
            NodeName.SANDBOX_TEST: self._node_sandbox_test,
            NodeName.REFLECT: self._node_reflect,
        }

        if repo_local_path and not state.repo_local_path:
            state.repo_local_path = repo_local_path
        effective_repo_path = repo_local_path or state.repo_local_path

        while state.current_node not in (NodeName.COMPLETED, NodeName.CIRCUIT_BREAK):
            node = state.current_node
            state.step_index += 1
            await emit(
                "node_start",
                {
                    "task_id": state.task_id,
                    "step": state.step_index,
                    "node": node.value,
                    "iteration": state.iteration_count,
                },
            )

            handler = node_handlers[node]
            timer = SpanTimer()
            try:
                next_node = await handler(
                    state=state,
                    repo_local_path=effective_repo_path,
                    seen_patch_hashes=seen_patch_hashes,
                    emit=emit,
                )
            except asyncio.CancelledError:
                await self.tracer.record_span(
                    task_id=uuid.UUID(state.task_id),
                    span_name=f"agent_{node.value}",
                    latency_ms=timer.elapsed_ms,
                    status="ABORTED",
                    error_msg="Agent cancelled due to client disconnect",
                )
                raise

            await self.tracer.record_span(
                task_id=uuid.UUID(state.task_id),
                span_name=f"agent_{node.value}",
                latency_ms=timer.elapsed_ms,
                status="OK",
            )

            # 持久化当前节点执行完成后的状态快照
            state.current_node = next_node
            await self.checkpoint_store.save(
                task_id=state.task_id,
                step_index=state.step_index,
                node_name=node.value,
                payload=state.to_checkpoint_payload(),
            )
            await emit(
                "node_done",
                {
                    "task_id": state.task_id,
                    "step": state.step_index,
                    "node": node.value,
                    "next_node": next_node.value,
                    "latency_ms": timer.elapsed_ms,
                },
            )

        if state.current_node == NodeName.COMPLETED:
            state.final_status = TaskStatus.SUCCESS
            state.final_patch = dict(state.current_patch)
            repo_scope = state.repo_local_path or state.repo_url
            self.memory_store.record_success(
                task_id=state.task_id,
                error_type=state.parsed_error_type,
                error_message=state.parsed_error_message,
                file_hint=state.parsed_error_file,
                patched_files=state.final_patch,
                user_id=state.user_id,
                repo_url=repo_scope,
            )
        else:
            state.final_status = TaskStatus.CIRCUIT_BROKEN
            if not state.error_message:
                state.error_message = (
                    f"Circuit breaker triggered after {state.iteration_count} iterations"
                )

        await self.tracer.update_task_status(
            task_id=uuid.UUID(state.task_id),
            status=state.final_status.value,
            error_msg=state.error_message or None,
        )
        candidate_files = state.final_patch or state.current_patch
        patch_diff = self._build_unified_diff(effective_repo_path, candidate_files)
        await emit(
            "done",
            {
                "task_id": state.task_id,
                "status": state.final_status.value,
                "iterations": state.iteration_count,
                "patched_files": list(candidate_files.keys()),
                "patch_diff": patch_diff,
                "test_exit_code": state.test_exit_code,
                "test_passed": state.test_passed,
                "error_message": state.error_message,
            },
        )
        return state

    @staticmethod
    def _build_unified_diff(repo_local_path: str, patched_files: dict[str, str]) -> str:
        """Build a unified diff string that developers can directly apply with `git apply`."""
        if not patched_files:
            return ""
        from pathlib import Path

        diffs: list[str] = []
        base_dir = Path(repo_local_path) if repo_local_path else None
        for rel_path, new_content in patched_files.items():
            old_lines: list[str] = []
            if base_dir is not None:
                orig_file = base_dir / rel_path
                if orig_file.exists():
                    old_lines = orig_file.read_text(
                        encoding="utf-8", errors="replace"
                    ).splitlines(keepends=True)
            new_lines = new_content.splitlines(keepends=True)
            diff_iter = difflib.unified_diff(
                old_lines,
                new_lines,
                fromfile=f"a/{rel_path}",
                tofile=f"b/{rel_path}",
            )
            diff_text = "".join(diff_iter)
            if diff_text:
                diffs.append(diff_text)
        return "\n".join(diffs)

    # ── Node 1: Parse Traceback ──

    async def _node_parse_traceback(
        self,
        state: AgentState,
        repo_local_path: str,
        seen_patch_hashes: set[str],
        emit: EventCallback,
    ) -> NodeName:
        """Extract error type, message, file, and line number using regex fast-path."""
        text = state.traceback_text

        # 正则快速路径：无需消耗 LLM Token 即可精准提取标准 Python Traceback 帧
        file_matches = re.findall(
            r'File "([^"]+)", line (\d+)(?:, in ([^\n]+))?', text
        )
        if file_matches:
            last_file, last_line, last_fn = file_matches[-1]
            state.parsed_error_file = self._normalize_repo_path(last_file, repo_local_path)
            state.parsed_error_line = int(last_line)
            state.parsed_stack_frames = [
                {
                    "file": self._normalize_repo_path(f, repo_local_path),
                    "line": int(ln),
                    "function": fn.strip(),
                }
                for f, ln, fn in reversed(file_matches)
            ]

        err_match = re.search(
            r"([A-Za-z_][A-Za-z0-9_]*(?:Error|Exception)):\s*(.+)", text
        )
        if err_match:
            state.parsed_error_type = err_match.group(1)
            state.parsed_error_message = err_match.group(2).strip()
        else:
            state.parsed_error_type = "RuntimeError"
            state.parsed_error_message = text.strip().splitlines()[-1][:200]

        await emit(
            "parsed",
            {
                "error_type": state.parsed_error_type,
                "error_file": state.parsed_error_file,
                "error_line": state.parsed_error_line,
                "error_message": state.parsed_error_message,
            },
        )
        return NodeName.SEARCH_CODE

    # ── Node 2: Tool RAG + Git Awareness + Code Search ──

    async def _node_search_code(
        self,
        state: AgentState,
        repo_local_path: str,
        seen_patch_hashes: set[str],
        emit: EventCallback,
    ) -> NodeName:
        """Use Tool Router to select relevant MCP tools, then fetch Git & code context."""
        override = state.search_query_override
        state.search_query_override = ""
        query = override or (
            f"{state.parsed_error_type} {state.parsed_error_message} "
            f"{state.parsed_error_file}"
        ).strip()

        # 1) Tool RAG 动态筛选最相关工具
        matched_tools = self.tool_router.route(query=f"git log diff search code {query}", top_k=3)
        await emit(
            "tool_routed",
            {
                "selected_tools": [t.name for t in matched_tools],
                "total_registered": len(self.tool_router.get_all_schemas()),
            },
        )

        # 2) 并发调用 Git MCP（变更感知）与 CodeSearch MCP（AST+BM25+Vector检索）
        target_repo = repo_local_path or "/nonexistent-mock-repo"

        # 若带有已知失败测试文件（如 pytest 的单个 test_path），从中提取 import 的目标模块名增强检索 query
        enriched_query = query
        if (
            repo_local_path
            and state.test_path
            and not state.test_path.startswith("django:")
            and " " not in state.test_path
        ):
            from pathlib import Path

            test_file = Path(repo_local_path) / state.test_path.split("::")[0]
            if test_file.exists():
                test_src = test_file.read_text(encoding="utf-8", errors="replace")
                imported = re.findall(r"(?:from|import)\s+([a-zA-Z0-9_.]+)", test_src)
                module_hints = " ".join(
                    m.replace(".", " ") for m in imported if not m.startswith(("pytest", "unittest"))
                )
                enriched_query = f"{query} {module_hints}".strip()

        git_log_task = self.git_server.execute(
            "git_log",
            {
                "repo_path": target_repo,
                "max_commits": 5,
                "file_path": state.parsed_error_file,
            },
        )
        git_diff_task = self.git_server.execute(
            "git_diff",
            {
                "repo_path": target_repo,
                "file_path": state.parsed_error_file,
            },
        )
        search_task = self.code_search_server.execute(
            "search_code",
            {
                "repo_path": target_repo,
                "query": enriched_query,
                "top_k": 5,
            },
        )

        git_log_res, git_diff_res, search_res = await asyncio.gather(
            git_log_task, git_diff_task, search_task
        )

        state.git_recent_changes = []
        if git_log_res.success and git_log_res.output:
            state.git_recent_changes.append({"type": "log", "output": git_log_res.output})
        if git_diff_res.success and git_diff_res.output:
            state.git_recent_changes.append({"type": "diff", "output": git_diff_res.output})

        if search_res.get("success"):
            if override:
                merged = []
                seen = set()
                for chunk in search_res.get("results", []) + state.relevant_code_chunks:
                    key = (chunk.get("file_path") or chunk.get("file"), chunk.get("name"), chunk.get("start_line"))
                    if key not in seen:
                        seen.add(key)
                        merged.append(chunk)
                    if len(merged) == 10:
                        break
                state.relevant_code_chunks = merged
            else:
                state.relevant_code_chunks = search_res.get("results", [])

        await emit(
            "context_gathered",
            {
                **({
                    "query": excerpt(enriched_query, 300),
                    "hits": [
                        {"file": c.get("file_path"), "name": c.get("name"),
                         "start": c.get("start_line"), "end": c.get("end_line")}
                        for c in state.relevant_code_chunks
                    ],
                } if state.user_id == "swebench-eval" else {}),
                "chunks_found": len(state.relevant_code_chunks),
                "git_items": len(state.git_recent_changes),
            },
        )
        if state.reproduce and repo_local_path and not state.reproduction:
            await reproduction.prepare(self, state, repo_local_path, emit)
        return NodeName.GENERATE_PATCH

    # ── Node 3: Generate Minimal Patch ──

    async def _node_generate_patch(
        self,
        state: AgentState,
        repo_local_path: str,
        seen_patch_hashes: set[str],
        emit: EventCallback,
    ) -> NodeName:
        """Assemble partitioned context and stream patch generation from LLM gateway."""
        state.iteration_count += 1
        git_summary = "\n\n".join(item["output"] for item in state.git_recent_changes)
        repo_scope = state.repo_local_path or state.repo_url
        recalled_memories = self.memory_store.recall(
            error_type=state.parsed_error_type,
            error_message=state.parsed_error_message,
            file_hint=state.parsed_error_file,
            top_k=2,
            user_id=state.user_id,
            repo_url=repo_scope,
        )
        messages = self.context_manager.build_patch_prompt(
            state=state,
            code_chunks=state.relevant_code_chunks,
            git_changes=git_summary,
            recalled_memories=recalled_memories,
        )

        if state.user_id == "swebench-eval":
            included = re.findall(r"^### (.+?) \(L(\d+)-(\d+)\)$", messages[-1]["content"], re.MULTILINE)
            await emit("prompt_context", {"iteration":state.iteration_count,
                                          "windows":[[excerpt(f),int(a),int(b)] for f,a,b in included]})
        chunks_text: list[str] = []
        async for chunk in self.llm_client.stream_chat(messages=messages):
            if chunk.done:
                state.total_prompt_tokens += chunk.prompt_tokens
                state.total_completion_tokens += chunk.completion_tokens
                if state.user_id == "swebench-eval":
                    await emit("model_usage", {
                        "model": chunk.model, "input_tokens": chunk.prompt_tokens,
                        "output_tokens": chunk.completion_tokens,
                    })
                continue
            chunks_text.append(chunk.content)
            await emit("llm_chunk", {"content": chunk.content, "model": chunk.model})

        full_output = "".join(chunks_text)

        async def read_source(name, anchor, trigger):
            try:
                window = await asyncio.to_thread(source_window, repo_local_path, name, anchor)
            except (OSError, RuntimeError, ValueError) as exc:
                state.reflection_notes.append(f"Read failed: {exc}" if isinstance(exc, ValueError)
                                              else "Could not read source")
                await emit("source_read_failed", {"trigger": trigger})
                return
            state.relevant_code_chunks = [window, *state.relevant_code_chunks[:9]]
            await emit("source_read", {"trigger": trigger, "file": window["file_path"],
                                       "start": window["start_line"], "end": window["end_line"]})

        request = REQUEST.fullmatch(full_output.strip())
        if request and repo_local_path and state.read_count < READ_LIMIT:
            state.read_count += 1
            state.iteration_count -= 1
            await read_source(*request.groups(), "model")
            return NodeName.GENERATE_PATCH
        try:
            parsed_patch = self._extract_patch_blocks(full_output, state, repo_local_path)
        except ValueError as exc:
            reason = f"PatchApplyError: {exc}"
            state.reflection_notes.append(reason)
            await emit("patch_rejected", {"iteration": state.iteration_count, "reason": reason})
            if state.iteration_count >= state.max_iterations:
                state.error_message = reason
                return NodeName.CIRCUIT_BREAK
            if "SEARCH matched" in reason:
                for raw, search in re.findall(r"^FILE: ([^\n]+)\n<<<<<<< SEARCH\n(.*?)^=======", full_output, re.MULTILINE | re.DOTALL):
                    if reason.startswith(f"PatchApplyError: {raw.strip()}:"):
                        anchor = max(search.splitlines(), key=len, default="").strip()
                        await read_source(raw.strip(), anchor[:200], "miss")
                        break
            return NodeName.GENERATE_PATCH

        # 死循环检测：如果模型生成了和之前完全一模一样的补丁，直接熔断
        patch_hash = hashlib.sha256(
            json.dumps(parsed_patch, sort_keys=True).encode("utf-8")
        ).hexdigest()
        if patch_hash in seen_patch_hashes:
            state.error_message = "Duplicate patch detected; circuit breaker triggered"
            return NodeName.CIRCUIT_BREAK

        seen_patch_hashes.add(patch_hash)
        state.current_patch = parsed_patch
        state.patch_history.append(dict(parsed_patch))

        await emit(
            "patch_generated",
            {
                "iteration": state.iteration_count,
                "files": list(parsed_patch.keys()),
                "mode": "lines" if "\nLINES:" in full_output else "search" if "<<<<<<< SEARCH" in full_output else "full",
            },
        )
        return NodeName.SANDBOX_TEST

    # ── Node 4: Sandbox Verification ──

    async def _node_sandbox_test(
        self,
        state: AgentState,
        repo_local_path: str,
        seen_patch_hashes: set[str],
        emit: EventCallback,
    ) -> NodeName:
        """Borrow a pre-warmed Docker sandbox, apply patch, run pytest, release safely."""
        if state.reproduction.get("status") == "red":
            status, log = await reproduction.run_probe(self, state, repo_local_path, True)
            await emit("repro_candidate", {"iteration": state.iteration_count, "status": status,
                                           "digest": state.reproduction["digest"]})
            if status != "green":
                state.test_passed = False
                state.test_exit_code = 1
                state.test_output = "Frozen issue test: " + status + "\n" + self.context_manager.guardrail.sanitize_untrusted_text(log).sanitized_text
                return NodeName.REFLECT
        sb = await self.sandbox_pool.acquire(timeout=15.0)
        tainted = False
        try:
            if repo_local_path:
                await self.sandbox_runner.inject_code(sb, repo_local_path)

            for file_path, content in state.current_patch.items():
                await self.sandbox_runner.apply_patch(sb, content, file_path)

            pytest_res = await self.sandbox_runner.run_pytest(
                sb, test_path=state.test_path
            )
            tainted = pytest_res.timed_out
            state.test_exit_code = pytest_res.exit_code
            state.test_output = pytest_res.truncated_output
            state.test_passed = pytest_res.all_passed

            await emit(
                "sandbox_result",
                {
                    "iteration": state.iteration_count,
                    "exit_code": pytest_res.exit_code,
                    "timed_out": pytest_res.timed_out,
                    "evidence": excerpt(pytest_res.truncated_output) if state.user_id=="swebench-eval" else "",
                    "passed": pytest_res.passed,
                    "failed": pytest_res.failed,
                    "all_passed": pytest_res.all_passed,
                    "duration_ms": pytest_res.duration_ms,
                },
            )
        except BaseException:
            # 超时、客户端断连取消或未知异常均标记容器污染，销毁并补建新容器
            tainted = True
            raise
        finally:
            await self.sandbox_pool.release(sb, tainted=tainted)

        if state.test_passed:
            return NodeName.COMPLETED
        return NodeName.REFLECT

    # ── Node 5: Reflect or Circuit Break ──

    async def _node_reflect(
        self,
        state: AgentState,
        repo_local_path: str,
        seen_patch_hashes: set[str],
        emit: EventCallback,
    ) -> NodeName:
        """Evaluate failure; either retry with compressed error frames or circuit break."""
        if state.iteration_count >= state.max_iterations:
            state.error_message = (
                f"Exceeded max_iterations ({state.max_iterations}) without passing tests"
            )
            return NodeName.CIRCUIT_BREAK

        key_frames = self.context_manager.extract_key_frames(state.test_output)
        note = (
            f"Iteration {state.iteration_count} failed (exit_code={state.test_exit_code}): "
            f"{key_frames[:300]}"
        )
        state.reflection_notes.append(note)

        from pathlib import Path

        known = {
            self._normalize_repo_path(path, repo_local_path)
            for path in [state.parsed_error_file, *(c.get("file_path") or c.get("file", "") for c in state.relevant_code_chunks)]
            if path
        }
        unseen = []
        functions = []
        for raw, _line, function in re.findall(r'File "([^"]+)", line (\d+)(?:, in ([^\n]+))?', state.test_output):
            if not raw or raw.startswith("<") or any(part in raw.lower().split("/") for part in ("site-packages", "dist-packages", "pytest", "_pytest", "unittest")):
                continue
            path = Path(raw)
            if ".." in path.parts or any(part.startswith("python3.") for part in path.parts):
                continue
            if path.is_absolute():
                if not repo_local_path:
                    continue
                try:
                    raw = str(path.relative_to(Path(repo_local_path)))
                except ValueError:
                    continue
            normalized = self._normalize_repo_path(raw, repo_local_path)
            if not normalized or normalized.startswith("../") or normalized in known:
                continue
            unseen.append(normalized)
            if function and function.strip() != "<module>":
                functions.append(function.strip())
        trigger_research = bool(unseen or not state.relevant_code_chunks) and state.research_count < state.max_iterations
        if trigger_research:
            errors = re.findall(r"(?:^|\n)\s*(?:E\s+)?([A-Za-z_][A-Za-z0-9_]*(?:Error|Exception))(?::\s*([^\n]*))?", state.test_output)
            error_type, message = errors[-1] if errors else (state.parsed_error_type, state.parsed_error_message)
            state.search_query_override = " ".join([error_type, message[:200], *dict.fromkeys(unseen), *dict.fromkeys(functions)]).strip() or "code"
            state.research_count += 1

        await emit(
            "reflection",
            {
                "iteration": state.iteration_count,
                "note": note,
                "will_retry": True,
                "trigger_research": trigger_research,
            },
        )
        return NodeName.SEARCH_CODE if trigger_research else NodeName.GENERATE_PATCH

    # ── Helpers ──

    @staticmethod
    def _normalize_repo_path(raw_path: str, repo_local_path: str = "") -> str:
        """Normalize external absolute paths (e.g. .../site-packages/pkg/a.py) to repo-relative paths."""
        from pathlib import Path

        cleaned = raw_path.strip().lstrip("./")
        for marker in ("site-packages/", "dist-packages/"):
            if marker in cleaned:
                cleaned = cleaned.split(marker, 1)[1]
                break

        if repo_local_path and cleaned.startswith("/"):
            root = Path(repo_local_path)
            parts = Path(cleaned).parts
            for i in range(1, len(parts)):
                candidate = Path(*parts[i:])
                if (root / candidate).exists():
                    return str(candidate)
        return cleaned.lstrip("/")

    @staticmethod
    def _extract_patch_blocks(
        llm_output: str, state: AgentState, repo_local_path: str = ""
    ) -> dict[str, str]:
        """Parse ```patch blocks (supports both SEARCH/REPLACE and full-file overwrite)."""
        import ast
        from pathlib import Path

        text = llm_output.replace("\r\n", "\n")
        blocks = re.findall(r"^```patch[ \t]*\nFILE:[ \t]*([^\n]+)\n(.*?)^```[ \t]*$", text, re.MULTILINE | re.DOTALL)
        if not blocks or len(blocks) != len(re.findall(r"^```patch\b", text, re.MULTILINE)):
            raise ValueError("Expected complete fenced patch blocks with FILE: paths.")
        root = Path(repo_local_path).resolve() if repo_local_path else None
        originals, patches = {}, {}
        edit = re.compile(r"^<<<<<<< SEARCH[ \t]*\n(.*?)^=======[ \t]*\n(.*?)^>>>>>>> REPLACE[ \t]*$", re.MULTILINE | re.DOTALL)
        line_edits = {}
        for raw, body in blocks:
            path = Path(raw.strip())
            if not path.parts or path.is_absolute() or ".." in path.parts or ".git" in path.parts:
                raise ValueError("Expected a repository-relative source path.")
            name = path.as_posix()
            if state.reproduce and (path.name == reproduction.FILE or "tests" in path.parts or path.name.startswith("test_")):
                raise ValueError("Do not edit reproduction or test files")
            if state.user_id == "swebench-eval" and ("tests" in path.parts or path.suffix != ".py"):
                raise ValueError("Benchmark patches must edit Python source outside tests")
            if root and name not in originals:
                target = root / path
                if target.resolve() != target or not target.is_file():
                    raise ValueError(f"{name}: select an existing regular source file.")
                originals[name] = target.read_text(encoding="utf-8")
            if body.startswith("LINES:"):
                match = RANGE.fullmatch(body)
                if not match or not root:
                    raise ValueError("Expected LINES: start-end followed by REPLACE:")
                line_edits.setdefault(name, []).append((int(match[1]), int(match[2]), match[3]))
                continue
            old = patches.get(name, originals.get(name, ""))
            if "<<<<<<<" in body or ">>>>>>> REPLACE" in body:
                matches = list(edit.finditer(body))
                if not matches or edit.sub("", body).strip():
                    raise ValueError(f"{name}: malformed SEARCH/REPLACE block.")
                for m in matches:
                    lines = old.splitlines()
                    needle = [line.rstrip() for line in m[1].splitlines()]
                    if not needle or not any(needle):
                        raise ValueError(f"{name}: empty SEARCH.")
                    clean = [line.rstrip() for line in lines]
                    hits = [i for i, line in enumerate(clean)
                            if line == needle[0] and clean[i:i+len(needle)] == needle]
                    if len(hits) != 1:
                        raise ValueError(f"{name}: SEARCH matched {len(hits)} locations. Use numbered source if available.")
                    start = hits[0]
                    lines[start:start+len(needle)] = m[2].splitlines()
                    old = "\n".join(lines) + ("\n" if old.endswith("\n") else "")
                patches[name] = old
            elif name in patches:
                raise ValueError(f"{name}: conflicting full-file replacement.")
            else:
                patches[name] = body

        if line_edits and patches:
            raise ValueError("Do not mix line edits with other formats")
        for name, edits in line_edits.items():
            patches[name] = checked_edits(name, originals[name], edits, state.relevant_code_chunks)
        for name, content in patches.items():
            if not content.strip() or content == originals.get(name):
                raise ValueError(f"{name}: empty or unchanged file.")
            if name.endswith(".py"):
                try:
                    tree = ast.parse(content)
                    if not tree.body or (name in originals and ast.dump(tree) == ast.dump(ast.parse(originals[name]))):
                        raise ValueError(f"{name}: no executable change.")
                except SyntaxError as exc:
                    raise ValueError(f"{name}:{exc.lineno}: {exc.msg}") from exc
        return patches
