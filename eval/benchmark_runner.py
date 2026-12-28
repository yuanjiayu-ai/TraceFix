"""Automated Benchmark & Ablation Evaluation Runner for TraceFix.

运行方式：
    # 1. 使用当前 .env 配置（Mock 或真实 API）跑内置 8 道可复现 Bug 集 + 消融实验
    uv run python -m eval.benchmark_runner --compare-ablation

    # 2. 指定并发度与输出目录
    uv run python -m eval.benchmark_runner --concurrency 4 --output eval/report.json

产出的真实量化指标（可直接用于项目 README 与简历）：
- Pass@1 成功率、平均迭代轮次、熔断率
- P50 / P95 端到端耗时、平均 Prompt / Completion Token 消耗
- 消融实验 1：Tool RAG（Top-3 vs 30 全量工具）Schema Token 压缩率
- 消融实验 2：Context Key-Frame 抽取（原始 500 行 pytest 输出 vs 关键帧抽取）Token 压缩率
- 消融实验 3：SandboxPool 预热容器获取耗时统计
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import httpx

from app.agent.context_manager import ContextManager, estimate_tokens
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
from eval.complex_cases import COMPLEX_BUG_CASES, ComplexBugCase
from eval.sample_cases import SAMPLE_BUG_CASES, BugCase


@dataclass(slots=True)
class CaseEvalResult:
    case_id: str
    category: str
    status: str
    passed: bool
    iterations: int
    latency_ms: int
    prompt_tokens: int
    completion_tokens: int
    attribution: str = "Pass@1"
    error_message: str = ""


def _classify_attribution(final_state: AgentState) -> str:
    if final_state.final_status == TaskStatus.SUCCESS:
        if final_state.iteration_count <= 1:
            return "Pass@1"
        return f"RecoveredAfterReflect(iter={final_state.iteration_count})"
    msg = (final_state.error_message or "").lower()
    if "duplicate patch" in msg:
        return "DuplicatePatchCircuitBreak"
    if "exceeded max_iterations" in msg:
        return "MaxIterationsExhausted"
    return "SandboxOrRuntimeError"


def _percentile(values: list[int], pct: float) -> int:
    if not values:
        return 0
    sorted_vals = sorted(values)
    idx = min(len(sorted_vals) - 1, int(round((pct / 100.0) * (len(sorted_vals) - 1))))
    return sorted_vals[idx]


def run_ablation_benchmarks() -> dict[str, Any]:
    """Run reproducible engineering ablation experiments (zero LLM cost).

    1. Tool RAG Token 压缩率：模拟挂载 30 个企业 MCP 工具 vs Top-3 动态路由
    2. Key-Frame 上下文压缩率：模拟 500 行冗余 pytest 日志 vs 关键帧抽取
    """
    # 1) Tool RAG ablation (30 tools vs top-3)
    router = ToolRouter()
    router.register_tools(GIT_TOOLS_SCHEMA)
    router.register_tools(CODE_SEARCH_SCHEMA)
    extra_tools = [
        {
            "name": f"enterprise_tool_{i}",
            "description": (
                f"Internal microservice diagnostic tool #{i} for querying metrics, "
                f"dashboards, deployment history, alerts, and Kubernetes pod status."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "service_name": {"type": "string"},
                    "env": {"type": "string", "default": "prod"},
                    "window_minutes": {"type": "integer", "default": 30},
                },
                "required": ["service_name"],
            },
        }
        for i in range(25)
    ]
    router.register_tools(extra_tools)

    all_schemas_json = json.dumps(router.get_all_schemas(), ensure_ascii=False)
    routed = router.route("git diff recent commit and search python function KeyError", top_k=3)
    routed_schemas_json = json.dumps([m.schema for m in routed], ensure_ascii=False)

    all_tool_tokens = estimate_tokens(all_schemas_json)
    routed_tool_tokens = estimate_tokens(routed_schemas_json)
    tool_token_saving_pct = round(
        (1.0 - routed_tool_tokens / max(all_tool_tokens, 1)) * 100.0, 2
    )

    # 2) Key-frame extraction ablation (500 verbose pytest lines -> key frames)
    verbose_lines = [
        f"tests/test_service_{i // 25}.py::test_case_{i} PASSED [ {i // 5}%]"
        for i in range(480)
    ]
    failure_block = [
        "=================================== FAILURES ===================================",
        "____________________________ test_missing_header _______________________________",
        "Traceback (most recent call last):",
        '  File "auth/session.py", line 42, in get_header',
        "    return self.headers[key]",
        "KeyError: 'authorization'",
        "FAILED tests/test_auth.py::test_missing_header - KeyError: 'authorization'",
        "=================== 1 failed, 480 passed in 4.21s ==============================",
    ]
    raw_output = "\n".join(verbose_lines + failure_block)
    compressed_output = ContextManager.extract_key_frames(raw_output)

    raw_tokens = estimate_tokens(raw_output)
    compressed_tokens = estimate_tokens(compressed_output)
    context_saving_pct = round(
        (1.0 - compressed_tokens / max(raw_tokens, 1)) * 100.0, 2
    )

    return {
        "tool_rag": {
            "total_tools": len(router.get_all_schemas()),
            "selected_top_k": len(routed),
            "selected_names": [m.name for m in routed],
            "all_tools_tokens": all_tool_tokens,
            "routed_tools_tokens": routed_tool_tokens,
            "token_reduction_pct": tool_token_saving_pct,
        },
        "context_key_frames": {
            "raw_lines": len(verbose_lines) + len(failure_block),
            "compressed_lines": len(compressed_output.splitlines()),
            "raw_tokens": raw_tokens,
            "compressed_tokens": compressed_tokens,
            "token_reduction_pct": context_saving_pct,
        },
    }


async def run_benchmark(
    cases: list[BugCase | ComplexBugCase],
    concurrency: int = 2,
    max_iterations: int = 3,
    include_ablation: bool = True,
) -> dict[str, Any]:
    """Execute DebugAgentGraph across all benchmark cases and aggregate metrics."""
    settings = get_settings()
    pool = SandboxPool(
        image=settings.sandbox_image,
        pool_size=max(concurrency, 2),
        cpu_limit=settings.sandbox_cpu_limit,
        mem_limit=settings.sandbox_mem_limit,
        network_disabled=settings.sandbox_network_disabled,
    )
    await pool.start()

    tracer = TraceRecorder(db_manager=None)
    checkpoint_store = CheckpointStore(db_manager=None)
    git_server = GitToolServer()
    code_search_server = CodeSearchServer()
    tool_router = ToolRouter()
    tool_router.register_tools(GIT_TOOLS_SCHEMA)
    tool_router.register_tools(CODE_SEARCH_SCHEMA)
    context_manager = ContextManager()
    runner = SandboxRunner(exec_timeout=settings.sandbox_exec_timeout)

    semaphore = asyncio.Semaphore(concurrency)
    results: list[CaseEvalResult] = []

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

        async def eval_one(case: BugCase | ComplexBugCase) -> CaseEvalResult:
            async with semaphore:
                with tempfile.TemporaryDirectory(prefix=f"tracefix_{case.case_id}_") as tmp:
                    tmp_path = Path(tmp)
                    if isinstance(case, ComplexBugCase):
                        for rel_path, content in {**case.files, **case.test_files}.items():
                            full = tmp_path / rel_path
                            full.parent.mkdir(parents=True, exist_ok=True)
                            full.write_text(content, encoding="utf-8")
                    else:
                        (tmp_path / case.file_name).write_text(case.buggy_code, encoding="utf-8")
                        (tmp_path / case.test_file_name).write_text(case.test_code, encoding="utf-8")

                    # 每个 case 使用独立的 CodeSearchServer 实例避免索引串扰
                    local_search = CodeSearchServer()
                    local_search.index_repository(tmp_path)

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

                    task_id = await tracer.create_task(
                        user_id="eval-runner",
                        repo_url=f"local://{case.case_id}",
                        traceback_text=case.traceback_text,
                    )
                    state = AgentState(
                        task_id=str(task_id),
                        repo_url=f"local://{case.case_id}",
                        traceback_text=case.traceback_text,
                        max_iterations=max_iterations,
                    )

                    start_ns = time.perf_counter_ns()
                    final_state = await graph.run(state=state, repo_local_path=str(tmp_path))
                    elapsed_ms = int((time.perf_counter_ns() - start_ns) / 1_000_000)

                    return CaseEvalResult(
                        case_id=case.case_id,
                        category=case.category,
                        status=final_state.final_status.value,
                        passed=final_state.final_status == TaskStatus.SUCCESS,
                        iterations=final_state.iteration_count,
                        latency_ms=elapsed_ms,
                        prompt_tokens=final_state.total_prompt_tokens,
                        completion_tokens=final_state.total_completion_tokens,
                        attribution=_classify_attribution(final_state),
                        error_message=final_state.error_message,
                    )

        results = await asyncio.gather(*(eval_one(c) for c in cases))

    pool_stats_snapshot = asdict(pool.stats)
    await pool.shutdown()

    latencies = [r.latency_ms for r in results]
    passed_count = sum(1 for r in results if r.passed)
    first_pass_count = sum(1 for r in results if r.passed and r.iterations <= 1)
    circuit_broken_count = sum(
        1 for r in results if r.status == TaskStatus.CIRCUIT_BROKEN.value
    )
    total = max(len(results), 1)

    report: dict[str, Any] = {
        "summary": {
            "total_cases": len(results),
            "passed_cases": passed_count,
            "first_pass_cases": first_pass_count,
            "pass_at_1_pct": round(first_pass_count / total * 100.0, 2),
            "resolved_pct": round(passed_count / total * 100.0, 2),
            "circuit_break_rate_pct": round(circuit_broken_count / total * 100.0, 2),
            "avg_iterations": round(statistics.mean(r.iterations for r in results), 2)
            if results
            else 0.0,
            "latency_p50_ms": _percentile(latencies, 50),
            "latency_p95_ms": _percentile(latencies, 95),
            "avg_prompt_tokens": int(statistics.mean(r.prompt_tokens for r in results))
            if results
            else 0,
            "avg_completion_tokens": int(
                statistics.mean(r.completion_tokens for r in results)
            )
            if results
            else 0,
            "llm_mode": "real_api" if settings.llm_api_key else "mock_llm",
            "sandbox_pool_stats": pool_stats_snapshot,
        },
        "cases": [asdict(r) for r in results],
    }

    if include_ablation:
        report["ablation"] = run_ablation_benchmarks()

    return report


def format_markdown_report(report: dict[str, Any]) -> str:
    s = report["summary"]
    lines = [
        "# TraceFix 自动化评测报告",
        "",
        "## 1. 端到端核心指标",
        "",
        f"- **评测模式**：`{s['llm_mode']}`",
        f"- **总用例数 / 累计通过数**：{s['total_cases']} / {s['passed_cases']}",
        f"- **首轮 Pass@1 成功率**：**{s['pass_at_1_pct']}%** ({s.get('first_pass_cases', 0)}/{s['total_cases']})",
        f"- **多轮反思后累计通过率**：**{s.get('resolved_pct', s['pass_at_1_pct'])}%** ({s['passed_cases']}/{s['total_cases']})",
        f"- **平均迭代轮次**：{s['avg_iterations']}",
        f"- **熔断触发率**：{s['circuit_break_rate_pct']}%",
        f"- **端到端延迟**：P50 = `{s['latency_p50_ms']} ms`，P95 = `{s['latency_p95_ms']} ms`",
        f"- **平均 Token 消耗**：Prompt = `{s['avg_prompt_tokens']}`，Completion = `{s['avg_completion_tokens']}`",
        "",
    ]

    if "ablation" in report:
        ab = report["ablation"]
        tr = ab["tool_rag"]
        kf = ab["context_key_frames"]
        lines.extend(
            [
                "## 2. 工程消融实验对比（可复现）",
                "",
                f"- **Tool RAG 动态工具路由**（{tr['total_tools']} 工具 → Top-{tr['selected_top_k']}）："
                f"Schema Token `{tr['all_tools_tokens']} → {tr['routed_tools_tokens']}`（**降低 {tr['token_reduction_pct']}%**）",
                f"- **报错关键帧抽取**（{kf['raw_lines']} 行 → {kf['compressed_lines']} 行）："
                f"Context Token `{kf['raw_tokens']} → {kf['compressed_tokens']}`（**降低 {kf['token_reduction_pct']}%**）",
                "",
            ]
        )

    lines.extend(
        [
            "## 3. 分用例明细与归因",
            "",
            "| Case ID | 类别 | 状态 | 轮次 | 归因 | 耗时(ms) | Prompt Tokens |",
            "|---------|------|------|------|------|----------|---------------|",
        ]
    )
    for c in report["cases"]:
        lines.append(
            f"| {c['case_id']} | {c['category']} | {c['status']} | "
            f"{c['iterations']} | {c.get('attribution', 'Pass@1')} | {c['latency_ms']} | {c['prompt_tokens']} |"
        )
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description="Run TraceFix automated evaluation suite")
    parser.add_argument(
        "--suite",
        choices=["basic", "complex", "all"],
        default="basic",
        help="Evaluation suite: basic (8 single-file), complex (4 multi-file), or all (12)",
    )
    parser.add_argument("--limit", type=int, default=0, help="Max cases to run (0 = all in suite)")
    parser.add_argument("--concurrency", type=int, default=2, help="Concurrent evaluation workers")
    parser.add_argument("--max-iterations", type=int, default=3, help="Max reflection iterations")
    parser.add_argument("--compare-ablation", action="store_true", help="Include Tool RAG & KeyFrame ablation")
    parser.add_argument("--output", type=str, default="eval/report.json", help="Output JSON report path")
    args = parser.parse_args()

    selected: list[BugCase | ComplexBugCase]
    if args.suite == "basic":
        selected = list(SAMPLE_BUG_CASES)
    elif args.suite == "complex":
        selected = list(COMPLEX_BUG_CASES)
    else:
        selected = [*SAMPLE_BUG_CASES, *COMPLEX_BUG_CASES]

    cases = selected[: args.limit] if args.limit > 0 else selected
    report = asyncio.run(
        run_benchmark(
            cases=cases,
            concurrency=args.concurrency,
            max_iterations=args.max_iterations,
            include_ablation=args.compare_ablation,
        )
    )

    out_json = Path(args.output)
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    md_text = format_markdown_report(report)
    out_md = out_json.with_suffix(".md")
    out_md.write_text(md_text, encoding="utf-8")

    print(md_text)
    print(f"Saved JSON report to {out_json} and Markdown report to {out_md}")


if __name__ == "__main__":
    main()
