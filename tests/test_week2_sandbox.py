"""Week 2 tests covering sandbox pool lifecycle, runner, and API integration."""

from __future__ import annotations

import asyncio

import pytest

from app.sandbox.pool import SandboxPool
from app.sandbox.runner import SandboxRunner, ExecutionResult, PytestResult


# ── Pool lifecycle tests ──


@pytest.mark.asyncio
async def test_pool_warmup_creates_containers() -> None:
    """Pool should pre-create pool_size containers on start."""
    pool = SandboxPool(pool_size=3)
    await pool.start()

    assert pool.stats.total_created == 3
    assert pool.stats.current_idle == 3
    assert pool.stats.current_busy == 0

    await pool.shutdown()
    assert pool.stats.total_destroyed == 3


@pytest.mark.asyncio
async def test_pool_acquire_and_release() -> None:
    """Acquire should decrement idle, release should restore it."""
    pool = SandboxPool(pool_size=2)
    await pool.start()

    sb1 = await pool.acquire()
    assert pool.stats.current_idle == 1
    assert pool.stats.current_busy == 1
    assert sb1.busy is True

    sb2 = await pool.acquire()
    assert pool.stats.current_idle == 0
    assert pool.stats.current_busy == 2

    await pool.release(sb1)
    assert pool.stats.current_idle == 1
    assert pool.stats.current_busy == 1

    await pool.release(sb2)
    assert pool.stats.current_idle == 2
    assert pool.stats.current_busy == 0

    await pool.shutdown()


@pytest.mark.asyncio
async def test_pool_acquire_timeout_when_exhausted() -> None:
    """Acquiring from an empty pool should raise after timeout."""
    pool = SandboxPool(pool_size=1)
    await pool.start()

    sb = await pool.acquire()
    assert pool.stats.current_idle == 0

    with pytest.raises(RuntimeError, match="pool exhausted"):
        await pool.acquire(timeout=0.1)

    await pool.release(sb)
    await pool.shutdown()


@pytest.mark.asyncio
async def test_pool_concurrent_acquire_blocks_then_unblocks() -> None:
    """When pool is exhausted, a waiting acquire should unblock after release."""
    pool = SandboxPool(pool_size=1)
    await pool.start()

    sb1 = await pool.acquire()
    acquired = asyncio.Event()

    async def delayed_acquire():
        sb2 = await pool.acquire(timeout=5.0)
        acquired.set()
        await pool.release(sb2)

    task = asyncio.create_task(delayed_acquire())
    await asyncio.sleep(0.05)
    assert not acquired.is_set()

    await pool.release(sb1)
    await asyncio.wait_for(acquired.wait(), timeout=2.0)
    assert acquired.is_set()

    await task
    await pool.shutdown()


# ── Runner tests (mock mode) ──


@pytest.mark.asyncio
async def test_runner_mock_pytest() -> None:
    """In mock mode, run_pytest should return a simulated success."""
    pool = SandboxPool(pool_size=1)
    pool._use_mock = True
    await pool.start()
    runner = SandboxRunner()

    sb = await pool.acquire()
    result = await runner.run_pytest(sb)

    assert isinstance(result, PytestResult)
    assert result.exit_code == 0
    assert result.passed == 2
    assert result.all_passed is True

    await pool.release(sb)
    await pool.shutdown()


@pytest.mark.asyncio
async def test_runner_mock_command() -> None:
    """In mock mode, run_command should return mock output."""
    pool = SandboxPool(pool_size=1)
    pool._use_mock = True
    await pool.start()
    runner = SandboxRunner()

    sb = await pool.acquire()
    result = await runner.run_command(sb, ["python", "solution.py"])

    assert isinstance(result, ExecutionResult)
    assert result.exit_code == 0
    assert "[Mock]" in result.stdout

    await pool.release(sb)
    await pool.shutdown()


@pytest.mark.asyncio
async def test_runner_apply_patch_mock() -> None:
    """In mock mode, apply_patch should succeed without error."""
    pool = SandboxPool(pool_size=1)
    await pool.start()
    runner = SandboxRunner()

    sb = await pool.acquire()
    result = await runner.apply_patch(sb, "print('hello')", "solution.py")
    assert result.exit_code == 0

    await pool.release(sb)
    await pool.shutdown()


def test_runner_truncate_output() -> None:
    """Output longer than head+tail should be truncated with marker."""
    runner = SandboxRunner(output_head_lines=3, output_tail_lines=3)
    long_output = "\n".join(f"line-{i}" for i in range(100))
    truncated = runner._truncate_output(long_output)

    assert "line-0" in truncated
    assert "line-2" in truncated
    assert "line-99" in truncated
    assert "[... 94 lines truncated ...]" in truncated
    assert "line-50" not in truncated


def test_runner_parse_pytest_summary() -> None:
    """Should extract pass/fail/error counts from pytest output."""
    runner = SandboxRunner()
    stdout = """
test_a.py::test_foo PASSED
test_a.py::test_bar FAILED
test_b.py::test_baz ERROR

====== 1 passed, 1 failed, 1 error in 0.42s ======
"""
    passed, failed, errors = runner._parse_pytest_summary(stdout)
    assert passed == 1
    assert failed == 1
    assert errors == 1


# ── API integration test ──


def test_sandbox_execute_api_mock_mode() -> None:
    """End-to-end sandbox execute via API in mock (no Docker) mode."""
    from fastapi.testclient import TestClient
    from app.main import app

    with TestClient(app) as client:
        resp = client.post(
            "/api/v1/sandbox/execute",
            headers={"X-User-Id": "test-sandbox"},
            json={
                "code_snippet": "print('hello from sandbox')",
                "test_code": "",
                "timeout": 10,
            },
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["exit_code"] == 0
        assert "stdout" in data
        assert data["pool_stats"]["total_acquired"] >= 1

        # pool stats endpoint
        stats_resp = client.get("/api/v1/sandbox/stats")
        assert stats_resp.status_code == 200
        assert stats_resp.json()["total_created"] >= 1


def test_sandbox_execute_with_pytest_mock_mode() -> None:
    """Execute with test_code should return pytest-structured result."""
    from fastapi.testclient import TestClient
    from app.main import app

    with TestClient(app) as client:
        resp = client.post(
            "/api/v1/sandbox/execute",
            headers={"X-User-Id": "test-pytest"},
            json={
                "code_snippet": "def add(a, b): return a + b",
                "test_code": "from solution import add\ndef test_add(): assert add(1,2)==3",
                "timeout": 10,
            },
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["exit_code"] == 0
        assert data["all_passed"] is True
        assert data["passed"] >= 1  # 1 in real Docker, 2 in mock mode
