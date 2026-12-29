"""Sandbox runner: inject code, apply patches, execute pytest, parse results.

面试核心考点：
1. 为什么用 docker cp + exec 而不是 volume mount？
   - Volume mount 需要在 create 时绑定宿主机目录，预热池中的容器无法动态切换挂载点。
   - docker cp 是运行时操作，可以把任意 tar 包注入到已 running 的容器里。
   - 更重要的是安全：volume mount 会暴露宿主机文件系统路径给容器，
     而 docker cp 是单向注入，容器内的恶意代码无法反向读取宿主机其他文件。

2. 为什么要对 pytest 输出做截断？
   大型项目跑 pytest 可能输出数千行，全部塞进 LLM 上下文会：
   a) 爆掉 Token 上限导致 API 报错
   b) 长文本里关键报错被稀释，模型注意力被分散反而降低修复准确率
   所以只保留前 N 行 + 最后 M 行 + 中间标注 "[...truncated...]"。

3. 超时强杀的必要性
   Agent 生成的代码可能包含死循环或极慢的 I/O 操作（如意外全表扫描），
   必须用 exec_run(timeout=...) 控制执行上限，超时后强杀进程而非无限等待。
"""

from __future__ import annotations

import asyncio
import logging
import os
import tarfile
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

from app.sandbox.pool import SandboxContainer

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class ExecutionResult:
    """Result of a command executed inside the sandbox."""

    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool = False
    duration_ms: int = 0


@dataclass(slots=True)
class PytestResult:
    """Parsed pytest execution result with structured pass/fail info."""

    exit_code: int
    passed: int = 0
    failed: int = 0
    errors: int = 0
    total: int = 0
    summary_line: str = ""
    truncated_output: str = ""
    timed_out: bool = False
    duration_ms: int = 0
    is_mock: bool = False

    @property
    def all_passed(self) -> bool:
        return (
            self.exit_code == 0
            and self.passed > 0
            and self.total > 0
            and self.failed == 0
            and self.errors == 0
            and not self.timed_out
        )


class SandboxRunner:
    """Execute code and tests inside a sandboxed container.

    工程设计思路：
    - 本类不持有容器所有权（由 SandboxPool 管理生命周期）
    - 所有 Docker SDK 同步调用都通过 run_in_executor 包装，不阻塞事件循环
    - Mock 模式下模拟执行结果，方便无 Docker 环境的开发与测试
    """

    def __init__(
        self,
        exec_timeout: int = 60,
        output_head_lines: int = 30,
        output_tail_lines: int = 50,
    ):
        self.exec_timeout = exec_timeout
        self.output_head_lines = output_head_lines
        self.output_tail_lines = output_tail_lines

    async def inject_code(
        self,
        sb: SandboxContainer,
        code_dir: Path | str,
    ) -> None:
        """Copy a local directory's contents into the container's /workspace.

        实现方式：将目录打成内存 tar 包 → docker cp 注入 /workspace。
        面试追问：为什么不直接用 subprocess 调 docker cp CLI？
        因为 docker cp CLI 底层也是走 Docker Engine API put_archive，
        直接用 SDK 的 put_archive 少一次进程创建开销，且错误处理更可控。
        """
        if sb.container is None:
            logger.debug("[Mock] Injecting code from %s into %s", code_dir, sb.container_name)
            return

        code_path = Path(code_dir)
        tar_buffer = BytesIO()

        loop = asyncio.get_running_loop()
        if sb.owner is None:
            raise RuntimeError("Missing sandbox UID/GID")
        await loop.run_in_executor(None, self._build_tar, code_path, tar_buffer, sb.owner)

        tar_buffer.seek(0)
        await loop.run_in_executor(
            None,
            lambda: sb.container.put_archive("/workspace", tar_buffer),  # type: ignore[union-attr]
        )
        logger.debug("Injected %s into container %s:/workspace", code_dir, sb.container_name)

    async def apply_patch(
        self,
        sb: SandboxContainer,
        patch_content: str,
        target_file: str,
    ) -> ExecutionResult:
        """Write a file with the patched content inside the container.

        简化实现：直接用 tee 覆写目标文件，而不是 diff/patch（更简洁也更不容易出错）。
        面试时如果被问 "为什么不用 git apply"，可以回答：
        git apply 要求容器内安装 git 且目标目录是合法 git 仓库，
        而直接覆写更轻量，且我们已经在 inject_code 时把完整文件注入了。
        """
        if sb.container is None:
            logger.debug("[Mock] Applying patch to %s in %s", target_file, sb.container_name)
            return ExecutionResult(exit_code=0, stdout="[Mock] Patch applied", stderr="")

        if sb.owner is None:
            raise RuntimeError("Missing sandbox UID/GID")
        path = Path(target_file)
        if not path.parts or path.is_absolute() or ".." in path.parts:
            raise ValueError("Expected a relative patch path inside the workspace")
        # 用 tar 注入补丁文件（避免 shell 转义问题和特殊字符截断）
        tar_buffer = BytesIO()
        patch_bytes = patch_content.encode("utf-8")
        with tarfile.open(fileobj=tar_buffer, mode="w") as tar:
            for parent in reversed(path.parents):
                if parent != Path("."):
                    directory = tarfile.TarInfo(parent.as_posix())
                    directory.type = tarfile.DIRTYPE
                    tar.addfile(self._owned(directory, sb.owner))
            info = tarfile.TarInfo(name=path.as_posix())
            info.size = len(patch_bytes)
            tar.addfile(self._owned(info, sb.owner), BytesIO(patch_bytes))

        tar_buffer.seek(0)
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(
            None,
            lambda: sb.container.put_archive("/workspace", tar_buffer),  # type: ignore[union-attr]
        )
        return ExecutionResult(exit_code=0, stdout=f"Patched {target_file}", stderr="")

    async def run_command(
        self,
        sb: SandboxContainer,
        command: list[str],
        timeout: int | None = None,
    ) -> ExecutionResult:
        """Execute an arbitrary command inside the sandbox container."""
        timeout = timeout or self.exec_timeout

        if sb.container is None:
            return self._mock_command(command)

        import time

        loop = asyncio.get_running_loop()
        start_ns = time.perf_counter_ns()
        timed_out = False

        try:
            exit_code, output = await asyncio.wait_for(
                loop.run_in_executor(
                    None,
                    lambda: sb.container.exec_run(  # type: ignore[union-attr]
                        command,
                        workdir="/workspace",
                        environment={"PYTHONPATH": "/workspace:/workspace/src"},
                        demux=True,
                    ),
                ),
                timeout=timeout,
            )
        except TimeoutError:
            timed_out = True
            duration_ms = int((time.perf_counter_ns() - start_ns) / 1_000_000)
            logger.warning(
                "Command %s timed out after %gs in %s",
                command,
                timeout,
                sb.container_name,
            )
            return ExecutionResult(
                exit_code=-1,
                stdout="",
                stderr=f"Command timed out after {timeout}s",
                timed_out=True,
                duration_ms=duration_ms,
            )

        duration_ms = int((time.perf_counter_ns() - start_ns) / 1_000_000)
        stdout_str = (output[0] or b"").decode("utf-8", errors="replace")
        stderr_str = (output[1] or b"").decode("utf-8", errors="replace")

        return ExecutionResult(
            exit_code=exit_code,
            stdout=stdout_str,
            stderr=stderr_str,
            timed_out=timed_out,
            duration_ms=duration_ms,
        )

    async def run_pytest(
        self,
        sb: SandboxContainer,
        test_path: str = "",
        timeout: int | None = None,
    ) -> PytestResult:
        """Run pytest inside the sandbox and parse structured results.

        面试高频追问：pytest 的退出码含义
        - 0: 全部通过
        - 1: 有测试失败
        - 2: 被用户中断
        - 3: 内部错误（如 conftest 语法错误）
        - 4: 命令行参数错误
        - 5: 没有收集到任何测试用例
        """
        if test_path.startswith("django:"):
            target_labels = [lbl for lbl in test_path[len("django:") :].split() if lbl]
            if not target_labels:
                return PytestResult(
                    exit_code=5,
                    passed=0,
                    failed=0,
                    errors=0,
                    total=0,
                    summary_line="No Django test labels specified",
                    truncated_output="",
                    timed_out=False,
                    duration_ms=0,
                    is_mock=sb.container is None,
                )
            cmd = ["python", "tests/runtests.py", "--parallel", "1", *target_labels]
            result = await self.run_command(sb, cmd, timeout=timeout)
            combined = result.stdout + "\n" + result.stderr
            truncated = self._truncate_output(combined)
            ran, failed, errors = self._parse_django_unittest_summary(combined)
            exit_code = result.exit_code
            if ran == 0:
                # 零用例或未真正执行测试，绝不允许因 exit_code==0 误判通过
                passed = 0
                if exit_code == 0:
                    exit_code = 5
                summary_line = "Django test FAILED (0 tests executed)"
            elif exit_code == 0 and failed == 0 and errors == 0:
                passed = ran
                summary_line = f"Django test OK ({ran} ran)"
            else:
                passed = max(0, ran - failed - errors)
                if failed == 0 and errors == 0:
                    failed = max(1, ran - passed)
                summary_line = f"Django test FAILED ({ran} ran, {failed} failed, {errors} errors)"
            return PytestResult(
                exit_code=exit_code,
                passed=passed,
                failed=failed,
                errors=errors,
                total=ran,
                summary_line=summary_line,
                truncated_output=truncated,
                timed_out=result.timed_out,
                duration_ms=result.duration_ms,
                is_mock=sb.container is None,
            )

        cmd = ["python", "-m", "pytest", "-v", "--tb=short", "--no-header", "-q"]
        if test_path:
            cmd.extend([part for part in test_path.split() if part])

        result = await self.run_command(sb, cmd, timeout=timeout)

        truncated = self._truncate_output(result.stdout + "\n" + result.stderr)
        passed, failed, errors = self._parse_pytest_summary(result.stdout)
        exit_code = result.exit_code
        summary_line = self._extract_summary_line(result.stdout)
        if exit_code == 0 and passed == 0:
            exit_code = 5
            summary_line = summary_line or "No pytest tests executed (0 passed)"

        return PytestResult(
            exit_code=exit_code,
            passed=passed,
            failed=failed,
            errors=errors,
            total=passed + failed + errors,
            summary_line=summary_line,
            truncated_output=truncated,
            timed_out=result.timed_out,
            duration_ms=result.duration_ms,
            is_mock=sb.container is None,
        )

    # ── Private helpers ──

    @staticmethod
    def _owned(info: tarfile.TarInfo, owner: tuple[int, int]) -> tarfile.TarInfo:
        # Map host metadata to the runtime identity; do not import setuid/setgid bits.
        info.uid, info.gid = owner
        info.uname = info.gname = ""
        info.mode = 0o700 if info.isdir() or info.mode & 0o111 else 0o600
        return info

    def _build_tar(self, source_dir: Path, buffer: BytesIO, owner: tuple[int, int]) -> None:
        """Emit directories before their children so Docker never invents root-owned parents."""
        skip_dirs = {".git", "__pycache__", ".venv", "node_modules", ".pytest_cache"}
        with tarfile.open(fileobj=buffer, mode="w") as tar:
            for root, dirs, files in os.walk(source_dir):
                dirs[:] = [d for d in dirs if d not in skip_dirs]
                for name in dirs + files:
                    path = Path(root) / name
                    tar.add(path, arcname=path.relative_to(source_dir).as_posix(),
                            recursive=False, filter=lambda entry: self._owned(entry, owner))

    def _truncate_output(self, output: str) -> str:
        """Keep head + tail lines, truncate middle to save LLM context budget.

        面试考点：为什么保留头部和尾部？
        - 头部通常包含收集了多少测试、哪些文件参与
        - 尾部包含汇总行（N passed, M failed）和最后一个失败的完整 Traceback
        - 中间的大量 PASSED 行对排障没有价值
        """
        lines = output.splitlines()
        total = len(lines)
        max_lines = self.output_head_lines + self.output_tail_lines

        if total <= max_lines:
            return output

        head = lines[: self.output_head_lines]
        tail = lines[-self.output_tail_lines :]
        skipped = total - max_lines
        return "\n".join(
            head + [f"\n[... {skipped} lines truncated ...]\n"] + tail
        )

    def _parse_django_unittest_summary(self, output: str) -> tuple[int, int, int]:
        """Extract (ran, failed, errors) counts from Django/unittest output."""
        import re

        ran = failed = errors = 0
        for line in output.splitlines():
            m_ran = re.search(r"Ran\s+(\d+)\s+tests?\s+in", line)
            if m_ran:
                ran = int(m_ran.group(1))
            if "FAILED (" in line:
                m_fail = re.search(r"failures=(\d+)", line)
                m_err = re.search(r"errors=(\d+)", line)
                if m_fail:
                    failed = int(m_fail.group(1))
                if m_err:
                    errors = int(m_err.group(1))
        return ran, failed, errors

    def _parse_pytest_summary(self, stdout: str) -> tuple[int, int, int]:
        """Extract pass/fail/error counts from pytest output."""
        import re

        passed = failed = errors = 0
        for line in stdout.splitlines():
            # Match patterns like "5 passed", "2 failed", "1 error"
            m_passed = re.search(r"(\d+)\s+passed", line)
            m_failed = re.search(r"(\d+)\s+failed", line)
            m_errors = re.search(r"(\d+)\s+error", line)
            if m_passed:
                passed = int(m_passed.group(1))
            if m_failed:
                failed = int(m_failed.group(1))
            if m_errors:
                errors = int(m_errors.group(1))
        return passed, failed, errors

    def _extract_summary_line(self, stdout: str) -> str:
        """Extract the final pytest summary line (e.g., '5 passed in 0.3s')."""
        for line in reversed(stdout.splitlines()):
            stripped = line.strip()
            if stripped and ("passed" in stripped or "failed" in stripped or "error" in stripped):
                # Remove ANSI color codes
                import re

                return re.sub(r"\x1b\[[0-9;]*m", "", stripped)
        return ""

    def _mock_command(self, command: list[str]) -> ExecutionResult:
        """Return a simulated success result for mock mode."""
        cmd_str = " ".join(command)
        if "pytest" in cmd_str:
            return ExecutionResult(
                exit_code=0,
                stdout=(
                    "test_example.py::test_basic PASSED\n"
                    "test_example.py::test_edge_case PASSED\n"
                    "\n2 passed in 0.15s\n"
                ),
                stderr="",
                duration_ms=150,
            )
        return ExecutionResult(
            exit_code=0,
            stdout=f"[Mock] Executed: {cmd_str}",
            stderr="",
            duration_ms=50,
        )
