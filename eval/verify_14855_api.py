"""End-to-end acceptance demo for django__django-14855 through the real /api/v1/agent/run API.

Demonstrates:
1. Fixed base_commit workspace (clean Git snapshot, NO held-out test_patch);
2. Real POST /api/v1/agent/run SSE execution returning applicable unified patch_diff;
3. Independent eval workspace verification:
   - Baseline FAIL_TO_PASS fails (red);
   - Applying API-returned patch_diff makes FAIL_TO_PASS pass (green);
   - Existing PASS_TO_PASS regression tests pass (green);
4. Saves auditable evidence record to eval/demo_14855_record.md.

Usage:
    .venv/bin/python -m eval.verify_14855_api
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
from pathlib import Path

from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.main import app
from app.sandbox.pool import SandboxPool
from app.sandbox.runner import SandboxRunner
from eval.swebench_runner import (
    DEFAULT_CACHE_JSONL,
    load_swebench_jsonl,
    prepare_swebench_workspaces,
    resolve_swebench_test_targets,
)


def _extract_done_payload(sse_body: str) -> dict:
    """Parse the final `event: done` JSON payload from an SSE response stream."""
    blocks = sse_body.split("\n\n")
    for block in reversed(blocks):
        lines = [line.strip() for line in block.splitlines() if line.strip()]
        if any(line == "event: done" for line in lines):
            for line in lines:
                if line.startswith("data:"):
                    return json.loads(line[5:].strip())
    return {}


async def _run_isolated_verification(
    eval_workdir: Path,
    f2p_path: str,
    p2p_path: str,
    patch_diff: str,
) -> dict:
    settings = get_settings()
    pool = SandboxPool(
        image=settings.sandbox_image,
        pool_size=1,
        cpu_limit=settings.sandbox_cpu_limit,
        mem_limit=settings.sandbox_mem_limit,
        network_disabled=settings.sandbox_network_disabled,
        allow_mock_fallback=False,
    )
    runner = SandboxRunner(exec_timeout=90)
    await pool.start()
    try:
        # 1) Baseline red check (unpatched eval_workdir)
        sb = await pool.acquire(timeout=30.0)
        try:
            await runner.inject_code(sb, eval_workdir)
            baseline_res = await runner.run_pytest(sb, test_path=f2p_path)
        finally:
            await pool.release(sb, tainted=baseline_res.timed_out)

        # 2) Apply API-returned unified diff onto clean eval_workdir
        apply_proc = subprocess.run(
            ["git", "-C", str(eval_workdir), "apply", "--whitespace=nowarn", "-"],
            input=patch_diff,
            capture_output=True,
            text=True,
        )
        if apply_proc.returncode != 0:
            return {
                "baseline_exit_code": baseline_res.exit_code,
                "git_apply_ok": False,
                "git_apply_err": apply_proc.stderr,
                "f2p_passed": False,
                "p2p_passed": False,
            }

        # 3) Post-patch FAIL_TO_PASS + PASS_TO_PASS verification
        sb2 = await pool.acquire(timeout=30.0)
        try:
            await runner.inject_code(sb2, eval_workdir)
            f2p_res = await runner.run_pytest(sb2, test_path=f2p_path)
            p2p_res = await runner.run_pytest(sb2, test_path=p2p_path) if p2p_path else None
        finally:
            tainted = f2p_res.timed_out or (p2p_res.timed_out if p2p_res else False)
            await pool.release(sb2, tainted=tainted)

        return {
            "baseline_exit_code": baseline_res.exit_code,
            "baseline_summary": baseline_res.summary_line,
            "git_apply_ok": True,
            "f2p_exit_code": f2p_res.exit_code,
            "f2p_passed": f2p_res.all_passed,
            "f2p_summary": f2p_res.summary_line,
            "f2p_log": f2p_res.truncated_output[:1200],
            "p2p_executed": p2p_res is not None,
            "p2p_exit_code": p2p_res.exit_code if p2p_res else -1,
            "p2p_passed": p2p_res.all_passed if p2p_res else False,
            "p2p_summary": p2p_res.summary_line if p2p_res else "",
        }
    finally:
        await pool.shutdown()


def main() -> None:
    rows = load_swebench_jsonl(DEFAULT_CACHE_JSONL, limit=25)
    row = next(r for r in rows if r["instance_id"] == "django__django-14855")
    base_commit = row["base_commit"]
    f2p_ids, p2p_ids, f2p_path, p2p_path = resolve_swebench_test_targets(row)

    print(f"[1/3] Preparing isolated workspaces for django__django-14855 @ {base_commit} ...")
    agent_workdir, eval_workdir = prepare_swebench_workspaces(row)

    # 在 FastAPI lifespan 启动前配置可信鉴权与仓库根目录白名单（满足非开发模式启动硬条件）
    os.environ["API_AUTH_TOKENS"] = "demo_tok_mentor:mentor-verifier"
    os.environ["ALLOWED_REPO_ROOTS"] = str(agent_workdir.parent)
    get_settings.cache_clear()

    print("[2/3] Calling real POST /api/v1/agent/run against clean base_commit workspace ...")
    with TestClient(app) as client:
        with client.stream(
            "POST",
            "/api/v1/agent/run",
            headers={"Authorization": "Bearer demo_tok_mentor"},
            json={
                "repo_url": "https://github.com/django/django",
                "commit_sha": base_commit,
                "repo_local_path": str(agent_workdir),
                "test_path": p2p_path,
                "traceback_text": row["problem_statement"][:4000],
                "max_iterations": 2,
            },
        ) as resp:
            assert resp.status_code == 200, f"Unexpected HTTP {resp.status_code}: {resp.read()}"
            task_id = resp.headers["x-task-id"]
            sse_body = "".join(resp.iter_text())

    done_payload = _extract_done_payload(sse_body)
    patch_diff = done_payload.get("patch_diff", "")
    print(f"      API task_id={task_id}, status={done_payload.get('status')}, diff_bytes={len(patch_diff)}")

    print("[3/3] Running independent verification on eval_workdir (baseline red -> patch green -> regression green) ...")
    verify = asyncio.run(
        _run_isolated_verification(eval_workdir, f2p_path, p2p_path, patch_diff)
    )

    out_path = Path("eval/demo_14855_record.md")
    md = "\n".join(
        [
            "# TraceFix 真实 `/api/v1/agent/run` 端到端验收记录（`django__django-14855`）",
            "",
            f"- **Instance ID**：`django__django-14855`",
            f"- **固定基线提交（`base_commit`）**：`{base_commit}`",
            f"- **API `task_id`**：`{task_id}`",
            f"- **Agent 返回状态**：`{done_payload.get('status')}`（iterations={done_payload.get('iterations')}）",
            f"- **目标验收用例（`FAIL_TO_PASS`）**：`{f2p_ids}`",
            f"- **基线验证（未打补丁）**：`exit_code={verify.get('baseline_exit_code')}`（{verify.get('baseline_summary', '')}）",
            f"- **独立工作区 `git apply`**：`{verify.get('git_apply_ok')}`",
            f"- **补丁后目标用例结果**：`passed={verify.get('f2p_passed')}`（{verify.get('f2p_summary', '')}）",
            f"- **回归测试（`PASS_TO_PASS`，{len(p2p_ids)} 项）**：`executed={verify.get('p2p_executed')}`，`passed={verify.get('p2p_passed')}`（{verify.get('p2p_summary', '')}）",
            "",
            "## API 返回的可应用 Unified Diff",
            "",
            "```diff",
            patch_diff.strip(),
            "```",
            "",
            "## 独立工作区目标测试输出",
            "",
            "```text",
            (verify.get("f2p_log") or "").strip(),
            "```",
            "",
        ]
    )
    out_path.write_text(md, encoding="utf-8")
    print(md)
    print(f"Saved acceptance record to {out_path}")


if __name__ == "__main__":
    main()
