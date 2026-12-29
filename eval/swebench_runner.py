"""SWE-bench Lite real open-source repository evaluation runner for TraceFix.

运行方式：
    # 1. 自动从 HuggingFace Datasets Server 拉取 20 道纯 Python 开源仓库真实 Issue 并评测
    uv run python -m eval.swebench_runner --limit 20 --concurrency 2

    # 2. 或指定本地已下载的 SWE-bench JSONL 文件
    uv run python -m eval.swebench_runner --jsonl eval/data/swebench_lite_20.jsonl --limit 20

说明：
- 零额外依赖：直接通过 httpx 请求 HuggingFace Datasets Server API 拉取公开数据集；
- 本地仓库缓存：自动将 GitHub 仓库浅克隆缓存到 /tmp/swebench_repos，避免重复下载；
- 真实回归验证：检出 base_commit 后自动打上官方 test_patch，在 Docker 沙箱里跑真实 pytest！
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import shutil
import statistics
import subprocess
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import httpx

from app.agent.context_manager import ContextManager
from app.agent.diagnostics import excerpt
from app.agent.graph import DebugAgentGraph
from app.agent.state import AgentState, CheckpointStore, TaskStatus
from app.agent.tool_router import ToolRouter
from app.core.config import get_settings
from app.core.tracer import TraceRecorder
from app.gateway.llm_client import LLMGatewayClient
from app.mcp_servers.code_search import CODE_SEARCH_SCHEMA, CodeSearchServer
from app.mcp_servers.git_tools import GIT_TOOLS_SCHEMA, GitToolServer
from app.sandbox.pool import SandboxPool
from app.sandbox.runner import SandboxRunner
from eval.case_trace import CaseTrace

HF_DATASET_API = (
    "https://datasets-server.huggingface.co/rows"
    "?dataset=princeton-nlp%2FSWE-bench_Lite&config=default&split=test"
)

# 优先筛选兼容 Python 3.12 且无老旧第三方依赖冲突的纯 Python 开源仓库
PURE_PYTHON_REPOS = {
    "django/django",
    "marshmallow-code/marshmallow",
    "sympy/sympy",
}

_REPO_LOCKS: dict[str, threading.Lock] = {}
_REPO_LOCKS_GUARD = threading.Lock()


def _get_repo_lock(repo: str) -> threading.Lock:
    with _REPO_LOCKS_GUARD:
        if repo not in _REPO_LOCKS:
            _REPO_LOCKS[repo] = threading.Lock()
        return _REPO_LOCKS[repo]

DEFAULT_CACHE_JSONL = Path("eval/data/swebench_lite_20.jsonl")
REPO_CACHE_DIR = Path(os.getenv("TRACEFIX_REPO_CACHE", "/tmp/swebench_repos"))
WORK_DIR = Path(os.getenv("TRACEFIX_WORK_DIR", "/tmp/swebench_work"))


@dataclass(slots=True)
class SWEBenchResult:
    instance_id: str
    repo: str
    status: str
    passed: bool
    iterations: int
    latency_ms: int
    prompt_tokens: int
    completion_tokens: int
    attribution: str
    error_message: str = ""
    executed_tests: list[str] = field(default_factory=list)
    baseline_exit_code: int = -1
    regression_executed: bool = False
    agent_stop_reason: str = ""
    patch_diff: str = ""
    test_log_excerpt: str = ""
    reproduction: dict = field(default_factory=dict)
    patch_events: list[dict] = field(default_factory=list)


def _parse_json_test_list(raw_val: Any) -> list[str]:
    if isinstance(raw_val, list):
        return [str(x).strip() for x in raw_val if str(x).strip()]
    if isinstance(raw_val, str) and raw_val.strip():
        try:
            parsed = json.loads(raw_val)
            if isinstance(parsed, list):
                return [str(x).strip() for x in parsed if str(x).strip()]
        except Exception:
            pass
    return []


def _django_test_id_to_label(test_id: str) -> str:
    """Convert SWE-bench Django test ID to a valid Django runtests.py label.

    Handles both standard method IDs:
      'test_foo (app.tests.MyTest)' -> 'app.tests.MyTest.test_foo'
    and docstring-described tests:
      'Some description with spaces (app.tests.MyTest)' -> 'app.tests.MyTest'
    """
    raw = test_id.strip()
    m_method = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)\s+\(([A-Za-z0-9_.]+)\)$", raw)
    if m_method:
        return f"{m_method.group(2)}.{m_method.group(1)}"
    m_doc = re.search(r"\(([A-Za-z_][A-Za-z0-9_.]*)\)\s*$", raw)
    if m_doc:
        return m_doc.group(1)
    if re.match(r"^[A-Za-z_][A-Za-z0-9_.]*$", raw):
        return raw
    return ""


def resolve_swebench_test_targets(row: dict[str, Any]) -> tuple[list[str], list[str], str, str]:
    """Resolve exact FAIL_TO_PASS and PASS_TO_PASS test targets from a SWE-bench row.

    Returns:
        (f2p_ids, p2p_ids, f2p_test_path, p2p_test_path)
    """
    repo = row.get("repo", "")
    test_patch = row.get("test_patch", "")
    f2p_raw = _parse_json_test_list(row.get("FAIL_TO_PASS"))
    p2p_raw = _parse_json_test_list(row.get("PASS_TO_PASS"))
    test_files = extract_test_files_from_patch(test_patch)

    if repo == "django/django":
        f2p_labels = list(dict.fromkeys(lbl for t in f2p_raw if (lbl := _django_test_id_to_label(t))))
        p2p_labels = list(dict.fromkeys(lbl for t in p2p_raw if (lbl := _django_test_id_to_label(t))))
        # 若 p2p 某测试类已整类包含（docstring 用例），去掉同一类下冗余的单个方法名，避免重复跑
        p2p_classes = {lbl for lbl in p2p_labels if lbl.count(".") >= 1 and not lbl.split(".")[-1].startswith("test_")}
        p2p_labels = [
            lbl for lbl in p2p_labels
            if lbl in p2p_classes or lbl.rsplit(".", 1)[0] not in p2p_classes
        ]
        if not f2p_labels and test_files:
            preferred = [
                f for f in test_files
                if f.startswith("tests/") and f.endswith(".py") and "test" in Path(f).name
            ] or [f for f in test_files if f.startswith("tests/") and f.endswith(".py")]
            if preferred:
                f2p_labels = [preferred[0][len("tests/") : -3].replace("/", ".")]
        f2p_path = f"django:{' '.join(f2p_labels)}" if f2p_labels else ""
        p2p_path = f"django:{' '.join(p2p_labels)}" if p2p_labels else ""
        return f2p_labels, p2p_labels, f2p_path, p2p_path

    # pytest / sympy repos
    primary_file = next((f for f in test_files if "test" in Path(f).name), test_files[0] if test_files else "")
    f2p_targets: list[str] = []
    for item in f2p_raw:
        if "::" in item or "/" in item:
            f2p_targets.append(item)
        elif primary_file:
            f2p_targets.append(f"{primary_file}::{item}")
    if not f2p_targets and primary_file:
        f2p_targets = [primary_file]

    p2p_targets: list[str] = []
    for item in p2p_raw:
        if "::" in item or "/" in item:
            p2p_targets.append(item)
        elif primary_file:
            p2p_targets.append(f"{primary_file}::{item}")

    return f2p_targets, p2p_targets, " ".join(f2p_targets), " ".join(p2p_targets)


def extract_test_files_from_patch(test_patch: str) -> list[str]:
    """Extract modified test file paths from a unified git diff patch."""
    files: list[str] = []
    for match in re.finditer(r"^\+\+\+\s+b/(.+)$", test_patch, re.MULTILINE):
        path = match.group(1).strip()
        if path != "/dev/null" and path not in files:
            files.append(path)
    return files


def _is_py312_compatible(row: dict[str, Any]) -> bool:
    repo = row.get("repo", "")
    if repo not in PURE_PYTHON_REPOS:
        return False
    if repo == "sympy/sympy":
        try:
            ver_parts = tuple(int(p) for p in str(row.get("version", "0")).split(".")[:2])
            return ver_parts >= (1, 10)
        except ValueError:
            return False
    if repo == "django/django":
        try:
            ver_parts = tuple(int(p) for p in str(row.get("version", "0")).split(".")[:2])
            return ver_parts >= (4, 0)
        except ValueError:
            return False
    return True


def fetch_swebench_subset(limit: int = 20, out_path: Path = DEFAULT_CACHE_JSONL) -> list[dict[str, Any]]:
    """Fetch SWE-bench Lite rows via HuggingFace Datasets Server HTTP API."""
    collected: list[dict[str, Any]] = []
    offset = 0
    page_size = 100

    with httpx.Client(timeout=30.0) as client:
        while len(collected) < limit and offset < 300:
            url = f"{HF_DATASET_API}&offset={offset}&length={page_size}"
            resp = client.get(url)
            resp.raise_for_status()
            rows = resp.json().get("rows", [])
            if not rows:
                break
            for item in rows:
                row = item.get("row", {})
                if _is_py312_compatible(row):
                    collected.append(row)
                    if len(collected) >= limit:
                        break
            offset += page_size

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8") as f:
        for row in collected:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    return collected


def load_swebench_jsonl(jsonl_path: Path, limit: int = 20) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    with jsonl_path.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            rows.append(json.loads(line))
            if len(rows) >= limit:
                break
    return rows


def prepare_swebench_workspaces(row: dict[str, Any]) -> tuple[Path, Path]:
    """Create two strictly isolated workspaces for blind SWE-bench evaluation.

    - agent_workdir: pure base_commit ONLY (NEVER contains held-out test_patch).
    - eval_workdir:  base_commit + held-out test_patch (used ONLY for baseline & post-fix verification).
    """
    repo = row["repo"]
    instance_id = row["instance_id"]
    base_commit = row["base_commit"]
    test_patch = row.get("test_patch", "")

    REPO_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    WORK_DIR.mkdir(parents=True, exist_ok=True)

    repo_slug = repo.replace("/", "__")
    cached_repo = REPO_CACHE_DIR / repo_slug
    agent_workdir = WORK_DIR / f"{instance_id}__agent"
    eval_workdir = WORK_DIR / f"{instance_id}__eval"
    for d in (agent_workdir, eval_workdir):
        if d.exists():
            shutil.rmtree(d)

    with _get_repo_lock(repo):
        if cached_repo.exists():
            chk = subprocess.run(
                ["git", "-C", str(cached_repo), "rev-parse", "--is-inside-work-tree"],
                capture_output=True,
                text=True,
            )
            if chk.returncode != 0:
                shutil.rmtree(cached_repo)

        if not cached_repo.exists():
            subprocess.run(
                [
                    "git",
                    "clone",
                    "--filter=blob:none",
                    f"https://github.com/{repo}.git",
                    str(cached_repo),
                ],
                check=True,
                capture_output=True,
                text=True,
            )

        subprocess.run(
            ["git", "-C", str(cached_repo), "clean", "-fdx"],
            check=True,
            capture_output=True,
            text=True,
        )
        # Filtered clones may fetch missing blobs during checkout. Retry only
        # repository preparation, never a scored model attempt.
        for attempt in range(3):
            try:
                subprocess.run(
                    ["git", "-C", str(cached_repo), "checkout", "-f", base_commit],
                    check=True, capture_output=True, text=True, timeout=120,
                )
                break
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
                if attempt == 2:
                    raise
                time.sleep(2 ** attempt)
        shutil.copytree(cached_repo, agent_workdir, symlinks=True)
        shutil.copytree(cached_repo, eval_workdir, symlinks=True)

    # 仅在独立验收工作区打上 held-out test_patch，Agent 工作区保持纯净 base_commit
    if test_patch:
        subprocess.run(
            ["git", "-C", str(eval_workdir), "apply", "--whitespace=nowarn", "-"],
            input=test_patch,
            check=True,
            capture_output=True,
            text=True,
        )

    return agent_workdir, eval_workdir


def prepare_swebench_workdir(row: dict[str, Any]) -> tuple[Path, str]:
    """Backwards-compatible helper returning (eval_workdir, target_test)."""
    _, eval_workdir = prepare_swebench_workspaces(row)
    _, _, target_test, _ = resolve_swebench_test_targets(row)
    return eval_workdir, target_test


def _classify_swebench_attribution(final_state: AgentState) -> str:
    if final_state.final_status == TaskStatus.SUCCESS:
        if final_state.iteration_count <= 1:
            return "Pass@1"
        return f"RecoveredAfterReflect(iter={final_state.iteration_count})"
    out_lower = (final_state.test_output or "").lower()
    if "modulenotfounderror" in out_lower or "importerror" in out_lower:
        return "SandboxEnvDependencyGap"
    if "duplicate patch" in (final_state.error_message or "").lower():
        return "DuplicatePatchCircuitBreak"
    if "exceeded max_iterations" in (final_state.error_message or "").lower():
        return "LogicOrContextMiss"
    if (final_state.error_message or "").startswith("PatchApplyError"):
        return "PatchApplyError"
    return "RuntimeError"


async def run_swebench_eval(
    rows: list[dict[str, Any]],
    concurrency: int = 2,
    max_iterations: int = 3,
    progress_dir: Path | None = None,
    reproduce: bool = False,
) -> dict[str, Any]:
    settings = get_settings()
    pool = SandboxPool(
        image=settings.sandbox_image,
        pool_size=max(concurrency, 2),
        cpu_limit=settings.sandbox_cpu_limit,
        mem_limit=settings.sandbox_mem_limit,
        network_disabled=settings.sandbox_network_disabled,
        allow_mock_fallback=False,
    )
    await pool.start()

    tracer = TraceRecorder(db_manager=None)
    checkpoint_store = CheckpointStore(db_manager=None)
    git_server = GitToolServer()
    tool_router = ToolRouter()
    tool_router.register_tools(GIT_TOOLS_SCHEMA)
    tool_router.register_tools(CODE_SEARCH_SCHEMA)
    context_manager = ContextManager()
    runner = SandboxRunner(exec_timeout=90)

    semaphore = asyncio.Semaphore(concurrency)
    total_rows = len(rows)
    completed_count = 0
    print(
        f"[SWE-bench] Sandbox pool ready ({pool.pool_size} containers). Running {total_rows} cases (concurrency={concurrency})...",
        flush=True,
    )

    async with httpx.AsyncClient(
        limits=httpx.Limits(max_connections=100, max_keepalive_connections=20)
    ) as http_client:
        llm_client = LLMGatewayClient(
            http_client=http_client,
            base_url=settings.llm_base_url,
            api_key=settings.llm_api_key,
            primary_model=settings.llm_primary_model,
            fallback_model=settings.llm_fallback_model,
            timeout_seconds=settings.llm_timeout_seconds,
            max_retries=settings.llm_max_retries,
        )

        async def eval_one(row: dict[str, Any]) -> SWEBenchResult:
            nonlocal completed_count
            instance_id = row["instance_id"]
            repo = row["repo"]
            async with semaphore:
                print(f"[SWE-bench] -> Starting {instance_id} ...", flush=True)
                start_ns = time.perf_counter_ns()
                trace = CaseTrace(row.get("base_commit"))
                res = trace.finish(await _eval_one_inner(row, instance_id, repo, start_ns, trace))
                if progress_dir is not None:
                    from dataclasses import asdict
                    progress_dir.mkdir(parents=True, exist_ok=True)
                    target = progress_dir / (Path(instance_id).name + ".json")
                    tmp = target.with_suffix(".tmp")
                    tmp.write_text(json.dumps(asdict(res), ensure_ascii=False), encoding="utf-8")
                    tmp.replace(target)
                completed_count += 1
                print(
                    f"[SWE-bench] [{completed_count}/{total_rows}] {instance_id} -> "
                    f"{res.status} ({res.attribution}, iter={res.iterations}, {res.latency_ms}ms)",
                    flush=True,
                )
                return res

        async def _eval_one_inner(
            row: dict[str, Any], instance_id: str, repo: str, start_ns: int, trace: CaseTrace
        ) -> SWEBenchResult:
            try:
                state = None
                patch_events = trace.events
                baseline_res = None
                loop = asyncio.get_running_loop()
                agent_workdir, eval_workdir = await loop.run_in_executor(
                    None, prepare_swebench_workspaces, row
                )
                print(f"[SWE-bench]   {instance_id}: isolated workspaces ready -> running baseline check...", flush=True)
                f2p_ids, p2p_ids, f2p_path, p2p_path = resolve_swebench_test_targets(row)
                if not f2p_path:
                    elapsed_ms = int((time.perf_counter_ns() - start_ns) / 1_000_000)
                    return SWEBenchResult(
                        instance_id=instance_id,
                        repo=repo,
                        status="NO_TARGET_TESTS",
                        passed=False,
                        iterations=0,
                        latency_ms=elapsed_ms,
                        prompt_tokens=0,
                        completion_tokens=0,
                        attribution="NoTargetTestsResolved",
                        error_message="Could not resolve FAIL_TO_PASS test targets",
                    )

                # Step 1: 在独立验收工作区（base_commit + test_patch）做基线红验证
                trace.stage = "baseline"
                baseline_sb = await pool.acquire(timeout=30.0)
                baseline_tainted = False
                try:
                    await runner.inject_code(baseline_sb, eval_workdir)
                    baseline_res = await runner.run_pytest(baseline_sb, test_path=f2p_path)
                    baseline_tainted = baseline_res.timed_out
                    trace.test("baseline", baseline_res)
                finally:
                    await pool.release(baseline_sb, tainted=baseline_tainted)

                if baseline_res.is_mock:
                    elapsed_ms = int((time.perf_counter_ns() - start_ns) / 1_000_000)
                    return SWEBenchResult(
                        instance_id=instance_id,
                        repo=repo,
                        status="MOCK_REJECTED",
                        passed=False,
                        iterations=0,
                        latency_ms=elapsed_ms,
                        prompt_tokens=0,
                        completion_tokens=0,
                        attribution="MockSandboxNotAllowed",
                        error_message="Mock sandbox execution cannot be counted as real verification",
                        executed_tests=f2p_ids,
                        baseline_exit_code=baseline_res.exit_code,
                    )

                baseline_out_lower = (baseline_res.truncated_output or "").lower()
                if "modulenotfounderror" in baseline_out_lower or "importerror" in baseline_out_lower:
                    elapsed_ms = int((time.perf_counter_ns() - start_ns) / 1_000_000)
                    return SWEBenchResult(
                        instance_id=instance_id,
                        repo=repo,
                        status="ENV_DEPENDENCY_GAP",
                        passed=False,
                        iterations=0,
                        latency_ms=elapsed_ms,
                        prompt_tokens=0,
                        completion_tokens=0,
                        attribution="SandboxEnvDependencyGap",
                        error_message="Baseline failed with missing dependency/import error",
                        executed_tests=f2p_ids,
                        baseline_exit_code=baseline_res.exit_code,
                        test_log_excerpt=baseline_res.truncated_output[:2000],
                    )

                if baseline_res.all_passed:
                    elapsed_ms = int((time.perf_counter_ns() - start_ns) / 1_000_000)
                    return SWEBenchResult(
                        instance_id=instance_id,
                        repo=repo,
                        status="BASELINE_NOT_FAILING",
                        passed=False,
                        iterations=0,
                        latency_ms=elapsed_ms,
                        prompt_tokens=0,
                        completion_tokens=0,
                        attribution="BaselineNotReproduced",
                        error_message="Target FAIL_TO_PASS tests already passed on unpatched baseline",
                        executed_tests=f2p_ids,
                        baseline_exit_code=baseline_res.exit_code,
                        test_log_excerpt=baseline_res.truncated_output[:2000],
                    )

                # Step 2: 在纯净 Agent 工作区（仅 base_commit，不含 held-out test_patch）建索引并运行 Agent
                print(
                    f"[SWE-bench]   {instance_id}: baseline failed (exit={baseline_res.exit_code}) -> running Agent (blind workspace)...",
                    flush=True,
                )
                trace.stage = "index"
                local_search = CodeSearchServer()
                await asyncio.to_thread(local_search.index_repository, agent_workdir)

                graph = DebugAgentGraph(
                    llm_client=llm_client,
                    sandbox_pool=pool,
                    sandbox_runner=runner,
                    git_server=git_server,
                    code_search_server=local_search,
                    tool_router=tool_router,
                    context_manager=context_manager,
                    checkpoint_store=checkpoint_store,
                    tracer=tracer,
                )

                problem_text = row.get("problem_statement", "")
                task_id = await tracer.create_task(
                    user_id="swebench-eval",
                    repo_url=f"https://github.com/{repo}",
                    traceback_text=problem_text[:2000],
                    commit_sha=row.get("base_commit"),
                )
                # 盲测约束：Agent 内部仅可使用 base_commit 原本已有的回归测试（p2p_path）做自测，
                # 绝不接触 held-out test_patch 与 FAIL_TO_PASS 验收用例。
                state = AgentState(
                    task_id=str(task_id),
                    repo_url=f"https://github.com/{repo}",
                    traceback_text=problem_text[:4000],
                    commit_sha=row.get("base_commit"),
                    user_id="swebench-eval",
                    repo_local_path=str(agent_workdir),
                    test_path=p2p_path,
                    reproduce=reproduce,
                    max_iterations=max_iterations,
                )
                final_state = await graph.run(state=state, repo_local_path=str(agent_workdir), on_event=trace.record)

                # Step 3: 在独立验收工作区（eval_workdir）应用候选补丁，验证 FAIL_TO_PASS 绿 + PASS_TO_PASS 回归绿
                candidate_patch = final_state.final_patch or final_state.current_patch
                patch_diff = ""
                verified_passed = False
                regression_executed = False
                agent_stop_reason = _classify_swebench_attribution(final_state)
                attribution = agent_stop_reason
                final_status_str = final_state.final_status.value
                log_excerpt = (final_state.test_output or "")[:2000]

                if candidate_patch:
                    trace.stage = "heldout"
                    verify_sb = await pool.acquire(timeout=30.0)
                    verify_tainted = False
                    try:
                        await runner.inject_code(verify_sb, eval_workdir)
                        for fpath, fcontent in candidate_patch.items():
                            await runner.apply_patch(verify_sb, fcontent, fpath)
                        f2p_res = await runner.run_pytest(verify_sb, test_path=f2p_path)
                        verify_tainted = f2p_res.timed_out
                        trace.test("heldout", f2p_res)
                        log_excerpt = (f2p_res.truncated_output or "")[:2000]
                        if f2p_res.all_passed and not f2p_res.is_mock:
                            if p2p_path:
                                trace.stage = "regression"
                                regression_executed = True
                                p2p_res = await runner.run_pytest(verify_sb, test_path=p2p_path)
                                verify_tainted = verify_tainted or p2p_res.timed_out
                                trace.test("regression", p2p_res)
                                if p2p_res.all_passed and not p2p_res.is_mock:
                                    verified_passed = True
                                    final_status_str = TaskStatus.SUCCESS.value
                                    if final_state.final_status == TaskStatus.SUCCESS:
                                        attribution = (
                                            "Pass@1"
                                            if final_state.iteration_count <= 1
                                            else f"RecoveredAfterReflect(iter={final_state.iteration_count})"
                                        )
                                    else:
                                        attribution = (
                                            f"VerifiedPriorCandidate({agent_stop_reason},iter={final_state.iteration_count})"
                                        )
                                else:
                                    verified_passed = False
                                    final_status_str = "REGRESSION_FAILED"
                                    attribution = "RegressionFailed"
                                    log_excerpt = (p2p_res.truncated_output or "")[:2000]
                            else:
                                verified_passed = True
                                final_status_str = TaskStatus.SUCCESS.value
                                attribution = (
                                    "Pass@1(no_p2p_in_dataset)"
                                    if final_state.iteration_count <= 1
                                    else f"VerifiedNoP2P({agent_stop_reason},iter={final_state.iteration_count})"
                                )
                        else:
                            verified_passed = False
                            final_status_str = "VERIFICATION_FAILED"
                            attribution = "HeldOutTestFailed"
                    finally:
                        await pool.release(verify_sb, tainted=verify_tainted)

                    # 在纯净 base_commit 上生成干净的可应用 unified diff（不含 test_patch 改动）
                    for fpath, fcontent in candidate_patch.items():
                        target_f = agent_workdir / fpath
                        if target_f.exists():
                            target_f.write_text(fcontent, encoding="utf-8")
                    diff_proc = subprocess.run(
                        ["git", "-C", str(agent_workdir), "diff"],
                        capture_output=True,
                        text=True,
                    )
                    patch_diff = diff_proc.stdout[:8000]

                elapsed_ms = int((time.perf_counter_ns() - start_ns) / 1_000_000)

                return SWEBenchResult(
                    instance_id=instance_id,
                    repo=repo,
                    status=final_status_str,
                    passed=verified_passed,
                    iterations=final_state.iteration_count,
                    latency_ms=elapsed_ms,
                    prompt_tokens=final_state.total_prompt_tokens,
                    completion_tokens=final_state.total_completion_tokens,
                    attribution=attribution,
                    error_message=final_state.error_message,
                    executed_tests=f2p_ids,
                    baseline_exit_code=baseline_res.exit_code,
                    regression_executed=regression_executed,
                    agent_stop_reason=agent_stop_reason,
                    patch_diff=patch_diff,
                    test_log_excerpt=log_excerpt,
                    reproduction=final_state.reproduction,
                    patch_events=patch_events,
                )
            except Exception as exc:
                elapsed_ms = int((time.perf_counter_ns() - start_ns) / 1_000_000)
                trace.error(exc)
                err_str = excerpt(f"{type(exc).__name__}: {exc}")
                truncated = "finish_reason=length" in err_str
                is_llm_err = truncated or any(
                    tok in err_str.lower()
                    for tok in ("http 402", "insufficient_balance", "llm", "api", "rate limit", "429")
                )
                return SWEBenchResult(
                    instance_id=instance_id,
                    repo=repo,
                    status="LLM_API_ERROR" if is_llm_err else ("PREPARE_ERROR" if trace.stage=="prepare" else "EXECUTION_ERROR"),
                    passed=False,
                    iterations=state.iteration_count if state else 0,
                    latency_ms=elapsed_ms,
                    prompt_tokens=state.total_prompt_tokens if state else 0,
                    completion_tokens=state.total_completion_tokens if state else 0,
                    reproduction=state.reproduction if state else {},
                    patch_events=patch_events,
                    baseline_exit_code=baseline_res.exit_code if baseline_res else -1,
                    attribution="OutputTruncated" if truncated else ("LLMApiError" if is_llm_err else ("RepoPrepareError" if trace.stage=="prepare" else "ExecutionError")),
                    error_message=err_str[:200],
                )

        results = await asyncio.gather(*(eval_one(r) for r in rows))

    await pool.shutdown()

    total = max(len(results), 1)
    passed_count = sum(1 for r in results if r.passed)
    first_pass_count = sum(1 for r in results if r.attribution == "Pass@1")
    latencies = [r.latency_ms for r in results] or [0]

    return {
        "summary": {
            "dataset": "SWE-bench_Lite (Pure-Python Subset)",
            "total_cases": len(results),
            "passed_cases": passed_count,
            "reproduce": reproduce,
            "red_baselines": sum(r.reproduction.get("status") == "red" for r in results),
            "red_to_green": sum(any(e["event"] == "repro_candidate" and e["status"] == "green"
                                   for e in r.patch_events) for r in results),
            "nonempty_diff_cases": sum(bool(r.patch_diff.strip()) for r in results),
            "patch_rejections": sum(
                e["event"] == "patch_rejected" for r in results for e in r.patch_events
            ),
            "environment_failures": sum(r.status == "ENV_DEPENDENCY_GAP" for r in results),
            "first_pass_pct": round(first_pass_count / total * 100.0, 2),
            "resolved_pct": round(passed_count / total * 100.0, 2),
            "latency_p50_ms": int(statistics.median(latencies)),
            "model": settings.llm_primary_model,
            "sandbox_image": settings.sandbox_image,
            "llm_mode": "real_api" if settings.llm_api_key else "mock_llm",
        },
        "cases": [asdict(r) for r in results],
    }


def format_swebench_markdown(report: dict[str, Any]) -> str:
    s = report["summary"]
    lines = [
        "# TraceFix SWE-bench Lite 真实开源仓库评测报告",
        "",
        f"- **数据集**：{s['dataset']}",
        f"- **评测模式**：`{s['llm_mode']}`",
        f"- **非空 diff 题数**：{sum(bool(c.get('patch_diff')) for c in report['cases'])}",
        f"- **总用例数 / 成功修复数**：{s['total_cases']} / {s['passed_cases']}",
        f"- **首轮 Pass@1**：**{s['first_pass_pct']}%**",
        f"- **多轮反思后总修复率**：**{s['resolved_pct']}%**",
        f"- **中位耗时（P50）**：`{s['latency_p50_ms']} ms`",
        "",
        "| Instance ID | 开源仓库 | 状态 | 轮次 | 归因 | 耗时(ms) |",
        "|-------------|----------|------|------|------|----------|",
    ]
    for c in report["cases"]:
        lines.append(
            f"| {c['instance_id']} | {c['repo']} | {c['status']} | "
            f"{c['iterations']} | {c['attribution']} | {c['latency_ms']} |"
        )
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description="Run TraceFix on SWE-bench Lite subset")
    parser.add_argument("--reproduce", action="store_true", help="Generate one frozen issue test per task")
    parser.add_argument("--jsonl", type=str, default="", help="Optional local JSONL path")
    parser.add_argument("--limit", type=int, default=10, help="Number of SWE-bench cases")
    parser.add_argument("--concurrency", type=int, default=2, help="Concurrent workers")
    parser.add_argument("--max-iterations", type=int, default=3)
    parser.add_argument("--output", type=str, default="eval/swebench_report.json")
    args = parser.parse_args()

    if args.jsonl:
        rows = load_swebench_jsonl(Path(args.jsonl), limit=args.limit)
    elif DEFAULT_CACHE_JSONL.exists():
        rows = load_swebench_jsonl(DEFAULT_CACHE_JSONL, limit=args.limit)
        if len(rows) < args.limit:
            rows = fetch_swebench_subset(limit=args.limit, out_path=DEFAULT_CACHE_JSONL)
    else:
        print(f"Fetching {args.limit} pure-Python SWE-bench Lite cases from HuggingFace...")
        rows = fetch_swebench_subset(limit=args.limit, out_path=DEFAULT_CACHE_JSONL)

    report = asyncio.run(
        run_swebench_eval(
            rows=rows,
            concurrency=args.concurrency,
            max_iterations=args.max_iterations,
            reproduce=args.reproduce,
            progress_dir=Path(args.output).with_suffix(".cases"),
        )
    )
    out_json = Path(args.output)
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    md = format_swebench_markdown(report)
    out_md = out_json.with_suffix(".md")
    out_md.write_text(md, encoding="utf-8")
    print(md)
    print(f"Saved SWE-bench report to {out_md}")


if __name__ == "__main__":
    main()
