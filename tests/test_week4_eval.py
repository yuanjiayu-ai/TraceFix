"""Week 4 tests covering benchmark runner, ablation metrics, and Mock OpenAI server."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from eval.ablation_sandbox import run_sandbox_ablation
from eval.benchmark_runner import (
    format_markdown_report,
    run_ablation_benchmarks,
    run_benchmark,
)
from eval.complex_cases import COMPLEX_BUG_CASES
from eval.mock_llm import app as mock_llm_app
from eval.sample_cases import SAMPLE_BUG_CASES
from eval.swebench_runner import extract_test_files_from_patch, format_swebench_markdown


def test_sample_bug_cases_are_well_formed() -> None:
    assert len(SAMPLE_BUG_CASES) >= 8
    seen_ids = set()
    for case in SAMPLE_BUG_CASES:
        assert case.case_id not in seen_ids
        seen_ids.add(case.case_id)
        assert case.file_name.endswith(".py")
        assert case.test_file_name.startswith("test_")
        assert len(case.traceback_text) > 10


def test_ablation_benchmarks_show_meaningful_compression() -> None:
    ablation = run_ablation_benchmarks()

    tool_rag = ablation["tool_rag"]
    assert tool_rag["total_tools"] == 30
    assert tool_rag["selected_top_k"] == 3
    assert tool_rag["routed_tools_tokens"] < tool_rag["all_tools_tokens"]
    assert tool_rag["token_reduction_pct"] > 70.0

    key_frames = ablation["context_key_frames"]
    assert key_frames["compressed_lines"] < key_frames["raw_lines"]
    assert key_frames["token_reduction_pct"] > 70.0


@pytest.mark.asyncio
async def test_run_benchmark_subset_and_markdown_report() -> None:
    report = await run_benchmark(
        cases=SAMPLE_BUG_CASES[:3],
        concurrency=2,
        max_iterations=2,
        include_ablation=True,
    )
    summary = report["summary"]
    assert summary["total_cases"] == 3
    assert 0.0 <= summary["pass_at_1_pct"] <= 100.0
    assert len(report["cases"]) == 3
    assert "ablation" in report

    md = format_markdown_report(report)
    assert "# TraceFix 自动化评测报告" in md
    assert "Tool RAG 动态工具路由" in md


def test_mock_openai_server_streams_sse_and_usage() -> None:
    with TestClient(mock_llm_app) as client:
        health = client.get("/health")
        assert health.status_code == 200

        with client.stream(
            "POST",
            "/v1/chat/completions",
            json={
                "model": "mock-gpt",
                "messages": [{"role": "user", "content": "fix bug"}],
                "stream": True,
            },
        ) as resp:
            assert resp.status_code == 200
            body = "".join(resp.iter_text())

        assert "data: [DONE]" in body
        assert '"usage"' in body
        assert "FILE: session.py" in body


def test_complex_bug_cases_are_well_formed() -> None:
    assert len(COMPLEX_BUG_CASES) >= 4
    for case in COMPLEX_BUG_CASES:
        assert len(case.files) >= 2
        assert len(case.test_files) >= 1
        assert len(case.traceback_text) > 10


@pytest.mark.asyncio
async def test_sandbox_cold_vs_warm_ablation() -> None:
    res = await run_sandbox_ablation(runs=2, concurrency=1)
    assert res["cold_start"]["runs"] == 2
    assert res["warm_pool"]["runs"] == 2
    assert "acquire_speedup_x" in res


def test_swebench_patch_extractor_and_report_format() -> None:
    sample_patch = (
        "diff --git a/tests/test_api.py b/tests/test_api.py\n"
        "--- a/tests/test_api.py\n"
        "+++ b/tests/test_api.py\n"
        "@@ -1,2 +1,4 @@\n"
        "+def test_new(): assert True\n"
    )
    files = extract_test_files_from_patch(sample_patch)
    assert files == ["tests/test_api.py"]

    md = format_swebench_markdown(
        {
            "summary": {
                "dataset": "SWE-bench_Lite",
                "llm_mode": "real_api",
                "total_cases": 1,
                "passed_cases": 1,
                "first_pass_pct": 100.0,
                "resolved_pct": 100.0,
                "latency_p50_ms": 1200,
            },
            "cases": [
                {
                    "instance_id": "psf__requests-1234",
                    "repo": "psf/requests",
                    "status": "SUCCESS",
                    "iterations": 1,
                    "attribution": "Pass@1",
                    "latency_ms": 1200,
                }
            ],
        }
    )
    assert "SWE-bench Lite" in md
    assert "psf__requests-1234" in md
