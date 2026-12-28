"""Controlled ablation benchmark: Cold-Start Docker vs Warm-Pool Docker.

运行方式：
    uv run python -m eval.ablation_sandbox --runs 8 --concurrency 2

输出真实对比数据（可直接用于面试“技术选型权衡”与简历量化对比）：
- 无预热模式（cold_start_mode=True）：每次请求现建容器 → 跑测试 → 销毁容器
- 预热池模式（cold_start_mode=False）：从队列借出容器 → 跑测试 → 清空复用
"""

from __future__ import annotations

import argparse
import asyncio
import statistics
import time
from typing import Any

from app.core.config import get_settings
from app.sandbox.pool import SandboxPool
from app.sandbox.runner import SandboxRunner


def _p95(values: list[float]) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    idx = min(len(s) - 1, int(round(0.95 * (len(s) - 1))))
    return s[idx]


async def _measure_mode(
    cold_start_mode: bool,
    runs: int,
    concurrency: int,
) -> dict[str, Any]:
    settings = get_settings()
    pool = SandboxPool(
        image=settings.sandbox_image,
        pool_size=max(concurrency, 2),
        cpu_limit=settings.sandbox_cpu_limit,
        mem_limit=settings.sandbox_mem_limit,
        network_disabled=settings.sandbox_network_disabled,
        cold_start_mode=cold_start_mode,
    )
    await pool.start()
    runner = SandboxRunner(exec_timeout=30)

    acquire_times_ms: list[float] = []
    total_times_ms: list[float] = []
    sem = asyncio.Semaphore(concurrency)

    async def one_cycle() -> None:
        async with sem:
            t0 = time.perf_counter_ns()
            sb = await pool.acquire(timeout=30.0)
            t_acq = time.perf_counter_ns()
            try:
                await runner.apply_patch(sb, "def add(a, b): return a + b\n", "solution.py")
                await runner.apply_patch(
                    sb,
                    "from solution import add\ndef test_add(): assert add(1, 2) == 3\n",
                    "test_solution.py",
                )
                await runner.run_pytest(sb, "test_solution.py", timeout=20)
            finally:
                await pool.release(sb)
            t_end = time.perf_counter_ns()

            acquire_times_ms.append((t_acq - t0) / 1_000_000)
            total_times_ms.append((t_end - t0) / 1_000_000)

    wall_start = time.perf_counter_ns()
    await asyncio.gather(*(one_cycle() for _ in range(runs)))
    wall_ms = (time.perf_counter_ns() - wall_start) / 1_000_000
    is_mock = pool._use_mock
    await pool.shutdown()

    return {
        "mode": "cold_start" if cold_start_mode else "warm_pool",
        "mock": is_mock,
        "runs": runs,
        "acquire_avg_ms": round(statistics.mean(acquire_times_ms), 2),
        "acquire_p95_ms": round(_p95(acquire_times_ms), 2),
        "total_avg_ms": round(statistics.mean(total_times_ms), 2),
        "total_p95_ms": round(_p95(total_times_ms), 2),
        "wall_time_ms": round(wall_ms, 2),
    }


async def run_sandbox_ablation(runs: int = 8, concurrency: int = 2) -> dict[str, Any]:
    cold = await _measure_mode(cold_start_mode=True, runs=runs, concurrency=concurrency)
    warm = await _measure_mode(cold_start_mode=False, runs=runs, concurrency=concurrency)

    acq_speedup = round(cold["acquire_avg_ms"] / max(warm["acquire_avg_ms"], 0.01), 1)
    total_reduction_pct = round(
        (1.0 - warm["total_avg_ms"] / max(cold["total_avg_ms"], 0.01)) * 100.0, 1
    )
    return {
        "cold_start": cold,
        "warm_pool": warm,
        "acquire_speedup_x": acq_speedup,
        "total_latency_reduction_pct": total_reduction_pct,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Cold-Start vs Warm-Pool Sandbox Ablation")
    parser.add_argument("--runs", type=int, default=8)
    parser.add_argument("--concurrency", type=int, default=2)
    args = parser.parse_args()

    res = asyncio.run(run_sandbox_ablation(runs=args.runs, concurrency=args.concurrency))
    c = res["cold_start"]
    w = res["warm_pool"]
    print("\n=== Docker 沙箱预热池消融对比报告 ===")
    print(f"测试环境: runs={c['runs']}, concurrency={args.concurrency}, mock={c['mock']}")
    print(
        f"[无预热 Cold-Start] 获取容器 Avg={c['acquire_avg_ms']}ms (P95={c['acquire_p95_ms']}ms) | "
        f"单次全流程 Avg={c['total_avg_ms']}ms (P95={c['total_p95_ms']}ms)"
    )
    print(
        f"[预热池 Warm-Pool ] 获取容器 Avg={w['acquire_avg_ms']}ms (P95={w['acquire_p95_ms']}ms) | "
        f"单次全流程 Avg={w['total_avg_ms']}ms (P95={w['total_p95_ms']}ms)"
    )
    print(
        f"结论: 容器获取提速 {res['acquire_speedup_x']}x，"
        f"端到端沙箱周期平均耗时降低 {res['total_latency_reduction_pct']}%\n"
    )


if __name__ == "__main__":
    main()
