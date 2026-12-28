"""Locust high-concurrency load testing suite for TraceFix.

压测目标：
1. 测量 FastAPI + asyncio 网关在高并发下的 QPS 与 P50/P95/P99 延迟；
2. 验证 Redis Lua 滑动窗口限流在高并发下准确返回 429（无超卖）；
3. 验证 SandboxPool 预热池在并发借还下的背压表现（池满时优雅降级 503 而非服务崩溃）；
4. 模拟部分客户端中途断开 SSE，验证服务端连接与协程无泄漏。

运行命令（Web UI 模式）：
    uv run locust -f loadtest/locustfile.py --host http://localhost:8000

无头模式（直接输出 60 秒 50 并发压测报告）：
    uv run locust -f loadtest/locustfile.py --host http://localhost:8000 \
      --headless -u 50 -r 10 -t 60s --csv loadtest/results
"""

from __future__ import annotations

import random
import uuid

from locust import HttpUser, between, task


class TraceFixUser(HttpUser):
    """Simulated developer/CI client hitting TraceFix endpoints."""

    wait_time = between(0.2, 1.0)

    def on_start(self) -> None:
        # 每个虚拟用户分配独立 X-User-Id，避免全员挤爆同一个限流桶；
        # 若想专门压测单用户限流 429，可将此处改为固定字符串 "shared-user"。
        self.user_id = f"loadtest-{uuid.uuid4().hex[:8]}"

    @task(4)
    def route_tools(self) -> None:
        """Lightweight Tool RAG endpoint to measure baseline async gateway QPS."""
        self.client.post(
            "/api/v1/tools/route",
            json={
                "query": random.choice(
                    [
                        "git diff recent commit history",
                        "search python function KeyError",
                        "git blame line 42 auth session",
                    ]
                ),
                "top_k": 3,
            },
            name="POST /api/v1/tools/route",
        )

    @task(3)
    def sandbox_execute(self) -> None:
        """Stress SandboxPool acquire/release and pytest execution."""
        with self.client.post(
            "/api/v1/sandbox/execute",
            headers={"X-User-Id": self.user_id},
            json={
                "code_snippet": "def add(a, b): return a + b",
                "test_code": "from solution import add\ndef test_add(): assert add(1, 2) == 3",
                "timeout": 10,
            },
            name="POST /api/v1/sandbox/execute",
            catch_response=True,
        ) as resp:
            # 429 (限流) 和 503 (沙箱池背压) 属于预期的保护性响应
            if resp.status_code in (200, 429, 503):
                resp.success()
            else:
                resp.failure(f"Unexpected status {resp.status_code}")

    @task(2)
    def diagnose_stream(self) -> None:
        """Stress SSE streaming gateway (including 20% simulated client early disconnects)."""
        early_abort = random.random() < 0.2
        with self.client.post(
            "/api/v1/diagnose/stream",
            headers={"X-User-Id": self.user_id},
            json={
                "repo_url": "https://github.com/psf/requests",
                "traceback_text": "KeyError: 'authorization' in auth/session.py line 42",
            },
            stream=True,
            name="POST /api/v1/diagnose/stream",
            catch_response=True,
        ) as resp:
            if resp.status_code == 429:
                resp.success()
                return
            if resp.status_code != 200:
                resp.failure(f"Unexpected status {resp.status_code}")
                return

            chunks_read = 0
            for _line in resp.iter_lines():
                chunks_read += 1
                if early_abort and chunks_read >= 3:
                    # 主动关闭流，模拟用户中途关闭网页触发服务端 Abort
                    break
            resp.success()

    @task(1)
    def check_sandbox_stats(self) -> None:
        self.client.get("/api/v1/sandbox/stats", name="GET /api/v1/sandbox/stats")
