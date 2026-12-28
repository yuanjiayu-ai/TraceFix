"""MCP-style Git tool server: log, diff, blame operations.

面试考点：
1. MCP（Model Context Protocol）的核心思想
   - 把外部工具（git/数据库/搜索引擎）封装成标准化的 Server，
     每个工具有统一的 Schema 描述（name、description、input_schema、output_schema）。
   - Agent 通过 Tool Calling 请求工具，Runtime 负责路由到对应 Server 执行。
   - 这种解耦使得同一套 Agent 状态机可以接入不同的工具集，不用硬编码调用逻辑。

2. 为什么 Git 操作要用 asyncio.create_subprocess_exec 而不是 subprocess.run？
   subprocess.run 是同步阻塞调用，在 asyncio 事件循环中会卡住整个线程。
   asyncio.create_subprocess_exec 是非阻塞的，不影响其他并发任务。

3. 为什么 git log/diff 输出要截断？
   大型仓库的 git log 可能有几万条 commit，git diff 可能有几万行变更。
   全量塞进 LLM 上下文既超 Token 限制又浪费钱，而且大量无关信息会分散注意力。
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

# 工具 Schema 定义（MCP 标准格式，供 Tool Router 动态筛选）
GIT_TOOLS_SCHEMA = [
    {
        "name": "git_log",
        "description": "Show recent git commit history with file changes. Useful for identifying which commits recently modified the error file.",
        "input_schema": {
            "type": "object",
            "properties": {
                "repo_path": {"type": "string", "description": "Local path to git repository"},
                "max_commits": {"type": "integer", "description": "Max commits to show", "default": 10},
                "file_path": {"type": "string", "description": "Filter to commits touching this file", "default": ""},
            },
            "required": ["repo_path"],
        },
    },
    {
        "name": "git_diff",
        "description": "Show file changes between two commits or working tree vs HEAD. Useful for seeing what changed recently that might have caused the bug.",
        "input_schema": {
            "type": "object",
            "properties": {
                "repo_path": {"type": "string", "description": "Local path to git repository"},
                "ref_from": {"type": "string", "description": "Base ref (commit/branch)", "default": "HEAD~3"},
                "ref_to": {"type": "string", "description": "Target ref", "default": "HEAD"},
                "file_path": {"type": "string", "description": "Filter diff to this file", "default": ""},
            },
            "required": ["repo_path"],
        },
    },
    {
        "name": "git_blame",
        "description": "Show line-by-line authorship for a file. Useful for finding who last modified the error line and in which commit.",
        "input_schema": {
            "type": "object",
            "properties": {
                "repo_path": {"type": "string", "description": "Local path to git repository"},
                "file_path": {"type": "string", "description": "File to blame"},
                "line_start": {"type": "integer", "description": "Start line number", "default": 1},
                "line_end": {"type": "integer", "description": "End line number", "default": 50},
            },
            "required": ["repo_path", "file_path"],
        },
    },
]


@dataclass(slots=True)
class GitToolResult:
    """Result from a git tool execution."""

    tool_name: str
    success: bool
    output: str
    error: str = ""


class GitToolServer:
    """MCP-compatible Git tool server with async subprocess execution."""

    def __init__(self, max_output_lines: int = 100):
        self.max_output_lines = max_output_lines

    async def execute(self, tool_name: str, params: dict) -> GitToolResult:
        """Route tool call to the appropriate handler."""
        handlers = {
            "git_log": self._git_log,
            "git_diff": self._git_diff,
            "git_blame": self._git_blame,
        }
        handler = handlers.get(tool_name)
        if handler is None:
            return GitToolResult(
                tool_name=tool_name,
                success=False,
                output="",
                error=f"Unknown tool: {tool_name}",
            )
        return await handler(params)

    async def _git_log(self, params: dict) -> GitToolResult:
        repo_path = params["repo_path"]
        max_commits = params.get("max_commits", 10)
        file_path = params.get("file_path", "")

        cmd = [
            "git", "-C", repo_path, "log",
            f"--max-count={max_commits}",
            "--pretty=format:%h|%an|%ar|%s",
            "--name-only",
        ]
        if file_path:
            cmd.extend(["--", file_path])

        return await self._run_git_command("git_log", cmd, repo_path)

    async def _git_diff(self, params: dict) -> GitToolResult:
        repo_path = params["repo_path"]
        ref_from = params.get("ref_from", "HEAD~3")
        ref_to = params.get("ref_to", "HEAD")
        file_path = params.get("file_path", "")

        cmd = [
            "git", "-C", repo_path, "diff",
            "--stat", "--unified=3",
            ref_from, ref_to,
        ]
        if file_path:
            cmd.extend(["--", file_path])

        return await self._run_git_command("git_diff", cmd, repo_path)

    async def _git_blame(self, params: dict) -> GitToolResult:
        repo_path = params["repo_path"]
        file_path = params["file_path"]
        line_start = params.get("line_start", 1)
        line_end = params.get("line_end", 50)

        cmd = [
            "git", "-C", repo_path, "blame",
            f"-L{line_start},{line_end}",
            "--porcelain", file_path,
        ]
        return await self._run_git_command("git_blame", cmd, repo_path)

    async def _run_git_command(
        self, tool_name: str, cmd: list[str], repo_path: str
    ) -> GitToolResult:
        """Execute a git command asynchronously with output truncation."""
        repo = Path(repo_path)
        if not repo.exists():
            # Mock mode: return synthetic data for testing without real repos
            return self._mock_result(tool_name, repo_path)

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=15)

            stdout_str = stdout.decode("utf-8", errors="replace")
            stderr_str = stderr.decode("utf-8", errors="replace")

            # 截断过长输出
            lines = stdout_str.splitlines()
            if len(lines) > self.max_output_lines:
                truncated = "\n".join(
                    lines[: self.max_output_lines]
                    + [f"\n[... {len(lines) - self.max_output_lines} lines truncated ...]"]
                )
            else:
                truncated = stdout_str

            return GitToolResult(
                tool_name=tool_name,
                success=proc.returncode == 0,
                output=truncated,
                error=stderr_str if proc.returncode != 0 else "",
            )
        except asyncio.TimeoutError:
            return GitToolResult(
                tool_name=tool_name,
                success=False,
                output="",
                error=f"Git command timed out after 15s: {' '.join(cmd[:5])}",
            )
        except Exception as exc:
            return GitToolResult(
                tool_name=tool_name, success=False, output="", error=str(exc)
            )

    def _mock_result(self, tool_name: str, repo_path: str) -> GitToolResult:
        """Return synthetic git data for development/testing."""
        mock_outputs = {
            "git_log": (
                "a1b2c3d|Developer|2 hours ago|fix: handle None in auth module\n"
                "auth/session.py\n\n"
                "e4f5g6h|Developer|5 hours ago|feat: add retry logic to API client\n"
                "api/client.py\napi/retry.py\n\n"
                "i7j8k9l|Developer|1 day ago|refactor: extract validation utils\n"
                "utils/validation.py\nmodels/user.py"
            ),
            "git_diff": (
                " auth/session.py | 15 +++++++++------\n"
                " api/client.py   |  8 +++++---\n"
                " 2 files changed, 14 insertions(+), 9 deletions(-)\n\n"
                "diff --git a/auth/session.py b/auth/session.py\n"
                "--- a/auth/session.py\n+++ b/auth/session.py\n"
                "@@ -42,7 +42,8 @@ class SessionManager:\n"
                "     def get_header(self, key):\n"
                "-        return self.headers[key]\n"
                "+        return self.headers.get(key)  # fix KeyError\n"
            ),
            "git_blame": (
                "a1b2c3d4 42) def get_header(self, key):\n"
                "a1b2c3d4 43)     return self.headers[key]  # <-- BUG: KeyError\n"
                "e4f5g6h8 44) \n"
                "i7j8k9l0 45) def set_header(self, key, value):\n"
            ),
        }
        return GitToolResult(
            tool_name=tool_name,
            success=True,
            output=mock_outputs.get(tool_name, f"[Mock] {tool_name} on {repo_path}"),
        )
