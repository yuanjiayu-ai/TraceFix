"""Regression tests for all 5 P0/P1 Mentor review findings."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.agent.context_manager import ContextManager
from app.agent.graph import DebugAgentGraph
from app.agent.state import AgentState, NodeName
from app.main import app
from app.mcp_servers.code_search import CodeSearchServer
from app.sandbox.pool import SandboxContainer, SandboxPool
from app.sandbox.runner import ExecutionResult, SandboxRunner
from eval.swebench_runner import resolve_swebench_test_targets


def test_swebench_resolves_exact_django_fail_to_pass_targets() -> None:
    """P0-1: Django target selection must use FAIL_TO_PASS, not test_patch's first file."""
    row_14730 = {
        "repo": "django/django",
        "test_patch": (
            "diff --git a/tests/field_deconstruction/tests.py b/tests/field_deconstruction/tests.py\n"
            "+++ b/tests/field_deconstruction/tests.py\n"
            "diff --git a/tests/invalid_models_tests/test_relative_fields.py b/tests/invalid_models_tests/test_relative_fields.py\n"
            "+++ b/tests/invalid_models_tests/test_relative_fields.py\n"
        ),
        "FAIL_TO_PASS": '["test_many_to_many_with_related_name_and_symmetrical (invalid_models_tests.test_relative_fields.RelativeFieldTests)"]',
        "PASS_TO_PASS": '["test_valid_m2m (invalid_models_tests.test_relative_fields.RelativeFieldTests)"]',
    }
    f2p_ids, p2p_ids, f2p_path, p2p_path = resolve_swebench_test_targets(row_14730)
    assert f2p_ids == [
        "invalid_models_tests.test_relative_fields.RelativeFieldTests.test_many_to_many_with_related_name_and_symmetrical"
    ]
    assert "field_deconstruction" not in f2p_path
    assert f2p_path.startswith("django:invalid_models_tests.test_relative_fields.")
    assert p2p_ids == [
        "invalid_models_tests.test_relative_fields.RelativeFieldTests.test_valid_m2m"
    ]
    assert p2p_path.startswith("django:invalid_models_tests.test_relative_fields.")

    # Docstring-style Django PASS_TO_PASS entries must map to valid dotted class labels (no spaces)
    row_docstring_p2p = {
        "repo": "django/django",
        "test_patch": "",
        "FAIL_TO_PASS": '["test_ok (admin_views.tests.ReadonlyTest)"]',
        "PASS_TO_PASS": (
            '["A custom template \'admin/change_list.html\' can be used (admin_views.tests.ReadonlyTest)", '
            '"test_other (admin_views.tests.ReadonlyTest)"]'
        ),
    }
    _, p2p_doc_ids, _, p2p_doc_path = resolve_swebench_test_targets(row_docstring_p2p)
    assert p2p_doc_ids == ["admin_views.tests.ReadonlyTest"]
    assert p2p_doc_path == "django:admin_views.tests.ReadonlyTest"


@pytest.mark.asyncio
async def test_runner_rejects_zero_tests_executed_even_on_exit_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P0-1: exit_code=0 with 0 executed tests must never count as passed."""
    runner = SandboxRunner()
    fake_sb = SandboxContainer(id="c1", container_name="c1", container=object())  # type: ignore[arg-type]

    async def fake_django_zero(_sb, _cmd, timeout=None):
        return ExecutionResult(
            exit_code=0,
            stdout="",
            stderr="----------------------------------------------------------------------\nRan 0 tests in 0.000s\n\nOK\n",
        )

    monkeypatch.setattr(runner, "run_command", fake_django_zero)
    res_django = await runner.run_pytest(fake_sb, test_path="django:admin_views.admin")
    assert res_django.all_passed is False
    assert res_django.passed == 0
    assert res_django.exit_code == 5

    async def fake_pytest_zero(_sb, _cmd, timeout=None):
        return ExecutionResult(exit_code=0, stdout="no tests ran in 0.01s\n", stderr="")

    monkeypatch.setattr(runner, "run_command", fake_pytest_zero)
    res_pytest = await runner.run_pytest(fake_sb, test_path="tests/empty.py")
    assert res_pytest.all_passed is False
    assert res_pytest.passed == 0
    assert res_pytest.exit_code == 5


@pytest.mark.asyncio
async def test_code_search_server_isolates_repos_sequentially_and_concurrently(
    tmp_path: Path,
) -> None:
    """P0-2: Shared CodeSearchServer must not cross-contaminate indexes across repos."""
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    repo_a.mkdir()
    repo_b.mkdir()
    (repo_a / "alpha.py").write_text(
        "def alpha_unique_handler(x):\n    return x + 1\n", encoding="utf-8"
    )
    (repo_b / "beta.py").write_text(
        "def beta_unique_handler(y):\n    return y * 2\n", encoding="utf-8"
    )

    shared_server = CodeSearchServer()

    # Sequential isolation
    res_a = await shared_server.execute(
        "search_code", {"repo_path": str(repo_a), "query": "alpha_unique_handler", "top_k": 3}
    )
    res_b = await shared_server.execute(
        "search_code", {"repo_path": str(repo_b), "query": "beta_unique_handler", "top_k": 3}
    )
    assert any(r["name"] == "alpha_unique_handler" for r in res_a["results"])
    assert all(r["name"] != "alpha_unique_handler" for r in res_b["results"])
    assert any(r["name"] == "beta_unique_handler" for r in res_b["results"])

    # Concurrent isolation
    c_a, c_b = await asyncio.gather(
        shared_server.execute(
            "search_code", {"repo_path": str(repo_a), "query": "alpha_unique_handler", "top_k": 3}
        ),
        shared_server.execute(
            "search_code", {"repo_path": str(repo_b), "query": "beta_unique_handler", "top_k": 3}
        ),
    )
    assert any(r["name"] == "alpha_unique_handler" for r in c_a["results"])
    assert any(r["name"] == "beta_unique_handler" for r in c_b["results"])
    assert shared_server._indexed is False


def test_checkpoint_preserves_patch_test_path_and_max_iterations() -> None:
    """P1-3: Checkpoint round-trip at SANDBOX_TEST must retain patch, test_path, and budget."""
    original = AgentState(
        task_id="00000000-0000-0000-0000-000000000001",
        repo_url="https://github.com/example/repo",
        traceback_text="KeyError: 'auth'",
        commit_sha="abc1234",
        current_node=NodeName.SANDBOX_TEST,
        step_index=3,
        parsed_error_type="KeyError",
        parsed_error_message="'auth'",
        parsed_error_file="auth.py",
        parsed_error_line=42,
        current_patch={"auth.py": "def get_auth(h):\n    return h.get('auth')\n"},
        patch_history=[{"auth.py": "def get_auth(h):\n    return h.get('auth')\n"}],
        test_path="tests/test_auth.py::test_missing_header",
        iteration_count=1,
        max_iterations=1,
    )
    payload = original.to_checkpoint_payload()
    restored = AgentState.from_checkpoint_payload(payload, full_traceback=original.traceback_text)

    assert restored.current_node == NodeName.SANDBOX_TEST
    assert restored.current_patch == original.current_patch
    assert restored.patch_history == original.patch_history
    assert restored.test_path == original.test_path
    assert restored.max_iterations == 1
    assert restored.parsed_error_message == "'auth'"
    assert restored.commit_sha == "abc1234"


@pytest.mark.asyncio
async def test_sandbox_pool_destroys_and_replaces_tainted_container_pool_size_1() -> None:
    """P1-4: Tainted container (timeout/cancel) must be destroyed and replaced before next borrow."""
    pool = SandboxPool(pool_size=1, allow_mock_fallback=True)
    pool._use_mock = True
    await pool.start()

    sb1 = await pool.acquire(timeout=2.0)
    await pool.release(sb1, tainted=True)

    assert pool.stats.total_destroyed == 1
    assert pool.stats.total_created == 2

    sb2 = await pool.acquire(timeout=2.0)
    assert sb2.id != sb1.id
    await pool.release(sb2, tainted=False)
    await pool.shutdown()


def test_input_redaction_and_task_ownership_enforcement() -> None:
    """P1-5: Secrets redacted before persistence/LLM, and cross-user task access returns 403."""
    secret_key = "sk-mentorverificationsecret987654321"
    cm = ContextManager()
    state = AgentState(
        task_id="t1",
        repo_url="https://github.com/example/repo",
        traceback_text=f"ValueError: invalid key {secret_key}",
        parsed_error_type="ValueError",
        parsed_error_message=f"invalid key {secret_key}",
        parsed_error_file="client.py",
        parsed_error_line=10,
    )
    patch_msgs = cm.build_patch_prompt(state, code_chunks=[])
    assert secret_key not in patch_msgs[1]["content"]

    with TestClient(app) as client:
        with client.stream(
            "POST",
            "/api/v1/diagnose/stream",
            headers={"X-User-Id": "alice"},
            json={
                "repo_url": "https://github.com/example/repo",
                "traceback_text": f"AuthError: leaked token {secret_key}",
            },
        ) as resp:
            assert resp.status_code == 200
            task_id = resp.headers["x-task-id"]
            _ = "".join(resp.iter_text())

        # Stored task traceback must be redacted
        stored_task = app.state.tracer._memory_tasks[task_id]
        assert secret_key not in stored_task["traceback_text"]

        # Owner can read traces; other user gets 403
        assert (
            client.get(f"/api/v1/traces/{task_id}", headers={"X-User-Id": "alice"}).status_code
            == 200
        )
        assert (
            client.get(f"/api/v1/traces/{task_id}", headers={"X-User-Id": "bob"}).status_code
            == 403
        )
        assert (
            client.get(
                f"/api/v1/agent/tasks/{task_id}/checkpoints",
                headers={"X-User-Id": "bob"},
            ).status_code
            == 403
        )
        assert (
            client.post(
                f"/api/v1/agent/tasks/{task_id}/resume",
                headers={"X-User-Id": "bob"},
                json={},
            ).status_code
            == 403
        )


def test_unified_diff_generated_for_final_patch(tmp_path: Path) -> None:
    """Deliverable: Agent produces an applicable unified diff for developers."""
    (tmp_path / "calc.py").write_text("def avg(xs):\n    return sum(xs) / len(xs)\n", encoding="utf-8")
    diff_text = DebugAgentGraph._build_unified_diff(
        str(tmp_path),
        {"calc.py": "def avg(xs):\n    return sum(xs) / len(xs) if xs else 0.0\n"},
    )
    assert "--- a/calc.py" in diff_text
    assert "+++ b/calc.py" in diff_text
    assert "+    return sum(xs) / len(xs) if xs else 0.0" in diff_text


@pytest.mark.asyncio
async def test_llm_client_rejects_truncated_stream_without_done_marker() -> None:
    """Round-2 #4: Truncated upstream SSE without [DONE]/finish_reason must fail, not emit done=True."""
    import httpx

    from app.gateway.llm_client import LLMGatewayClient, LLMGatewayError

    attempts = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        # Partial SSE chunk without [DONE] or finish_reason
        body = 'data: {"choices":[{"delta":{"content":"partial patch"}}]}\n\n'
        return httpx.Response(200, content=body.encode("utf-8"), headers={"content-type": "text/event-stream"})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http_client:
        gw = LLMGatewayClient(
            http_client=http_client,
            base_url="http://mock-llm",
            api_key="dummy-key",
            primary_model="primary-m",
            fallback_model="fallback-m",
            max_retries=2,
        )
        received_done = False
        with pytest.raises(LLMGatewayError):
            async for chunk in gw.stream_chat([{"role": "user", "content": "fix"}]):
                if chunk.done:
                    received_done = True

    assert received_done is False
    # Must NOT retry or fallback after partial output was already emitted
    assert attempts == 1


def test_episodic_memory_isolated_by_user_and_repo() -> None:
    """Round-2 #3: EpisodicMemoryStore must isolate memories across users and repositories."""
    from app.agent.memory import EpisodicMemoryStore

    store = EpisodicMemoryStore(persist_path=None)
    store.record_success(
        task_id="t1",
        error_type="KeyError",
        error_message="'auth'",
        file_hint="auth.py",
        patched_files={"auth.py": "return h.get('auth')"},
        user_id="alice",
        repo_url="https://github.com/org/repo-a",
    )

    assert (
        len(
            store.recall(
                "KeyError", "'auth'", "auth.py", user_id="alice", repo_url="https://github.com/org/repo-a"
            )
        )
        == 1
    )
    assert (
        store.recall(
            "KeyError", "'auth'", "auth.py", user_id="bob", repo_url="https://github.com/org/repo-a"
        )
        == []
    )
    assert (
        store.recall(
            "KeyError", "'auth'", "auth.py", user_id="alice", repo_url="https://github.com/org/repo-b"
        )
        == []
    )


def test_resume_locks_original_workspace_and_rejects_concurrent_resume(tmp_path: Path) -> None:
    """Round-2 #4: /resume must reject switching repo_local_path and reject concurrent resume (409)."""
    import uuid

    from app.api.routes import _get_task_lock

    orig_repo = tmp_path / "repo_orig"
    other_repo = tmp_path / "repo_other"
    orig_repo.mkdir()
    other_repo.mkdir()

    with TestClient(app) as client:
        task_id = str(uuid.uuid4())
        app.state.tracer._memory_tasks[task_id] = {
            "id": task_id,
            "user_id": "alice",
            "repo_url": "https://github.com/org/repo",
            "traceback_text": "KeyError: 'x'",
            "status": "RUNNING",
        }
        state = AgentState(
            task_id=task_id,
            repo_url="https://github.com/org/repo",
            traceback_text="KeyError: 'x'",
            user_id="alice",
            repo_local_path=str(orig_repo),
            current_node=NodeName.SANDBOX_TEST,
        )
        app.state.checkpoint_store._memory_store[task_id] = [
            {
                "id": "cp-1",
                "task_id": task_id,
                "step_index": 1,
                "node_name": "generate_patch",
                "state_payload": state.to_checkpoint_payload(),
            }
        ]

        # 1) Switching repo_local_path on resume must be rejected with 400
        resp_switch = client.post(
            f"/api/v1/agent/tasks/{task_id}/resume",
            headers={"X-User-Id": "alice"},
            json={"repo_local_path": str(other_repo)},
        )
        assert resp_switch.status_code == 400

        # 2) Concurrent resume while task lock is held must be rejected with 409
        lock = _get_task_lock(task_id)
        loop = asyncio.new_event_loop()
        loop.run_until_complete(lock.acquire())
        try:
            resp_dup = client.post(
                f"/api/v1/agent/tasks/{task_id}/resume",
                headers={"X-User-Id": "alice"},
                json={},
            )
            assert resp_dup.status_code == 409
        finally:
            lock.release()
            loop.close()


def test_trusted_auth_token_and_allowed_repo_roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round-2 #3: API_AUTH_TOKENS enforces Bearer auth; ALLOWED_REPO_ROOTS blocks outside paths."""
    allowed_dir = tmp_path / "allowed"
    outside_dir = tmp_path / "outside"
    allowed_dir.mkdir()
    outside_dir.mkdir()

    with TestClient(app) as client:
        monkeypatch.setattr(app.state.settings, "api_auth_tokens", "secret_tok_alice:alice")
        monkeypatch.setattr(app.state.settings, "allowed_repo_roots", str(allowed_dir))

        # Missing Bearer token -> 401
        r_no_auth = client.post(
            "/api/v1/agent/run",
            headers={"X-User-Id": "alice"},
            json={"traceback_text": "KeyError: 'x' in a.py"},
        )
        assert r_no_auth.status_code == 401

        # Valid Bearer token but repo_local_path outside allowed_dir -> 403
        r_outside = client.post(
            "/api/v1/agent/run",
            headers={"Authorization": "Bearer secret_tok_alice"},
            json={
                "traceback_text": "KeyError: 'x' in a.py",
                "repo_local_path": str(outside_dir),
            },
        )
        assert r_outside.status_code == 403


@pytest.mark.asyncio
async def test_llm_client_rejects_finish_reason_length_truncation() -> None:
    """Final-3: finish_reason='length' indicates truncated output and must fail, not emit done=True."""
    import httpx

    from app.gateway.llm_client import LLMGatewayClient, LLMGatewayError

    def handler(_request: httpx.Request) -> httpx.Response:
        body = (
            'data: {"choices":[{"delta":{"content":"def fix(): pass"}}]}\n\n'
            'data: {"choices":[{"delta":{},"finish_reason":"length"}]}\n\n'
            "data: [DONE]\n\n"
        )
        return httpx.Response(200, content=body.encode("utf-8"), headers={"content-type": "text/event-stream"})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http_client:
        gw = LLMGatewayClient(
            http_client=http_client,
            base_url="http://mock-llm",
            api_key="dummy-key",
            primary_model="primary-m",
            fallback_model="",
            max_retries=0,
        )
        received_done = False
        with pytest.raises(LLMGatewayError, match="finish_reason=length"):
            async for chunk in gw.stream_chat([{"role": "user", "content": "fix"}]):
                if chunk.done:
                    received_done = True

    assert received_done is False


def test_resume_rejects_git_head_drift_in_same_directory(tmp_path: Path) -> None:
    """Final-2: Same directory with a mutated Git HEAD must be rejected with 409 on /resume."""
    import subprocess
    import uuid

    repo_dir = tmp_path / "git_repo"
    repo_dir.mkdir()
    subprocess.run(["git", "-C", str(repo_dir), "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.name", "Test"], check=True)
    (repo_dir / "a.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo_dir), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo_dir), "commit", "-m", "c1"], check=True, capture_output=True)
    c1 = subprocess.run(
        ["git", "-C", str(repo_dir), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    # Advance HEAD to c2 in the exact same directory
    (repo_dir / "a.py").write_text("x = 2\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo_dir), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo_dir), "commit", "-m", "c2"], check=True, capture_output=True)

    with TestClient(app) as client:
        task_id = str(uuid.uuid4())
        app.state.tracer._memory_tasks[task_id] = {
            "id": task_id,
            "user_id": "alice",
            "repo_url": "https://github.com/org/repo",
            "traceback_text": "KeyError: 'x'",
            "status": "RUNNING",
        }
        state = AgentState(
            task_id=task_id,
            repo_url="https://github.com/org/repo",
            traceback_text="KeyError: 'x'",
            commit_sha=c1,
            user_id="alice",
            repo_local_path=str(repo_dir),
            current_node=NodeName.SANDBOX_TEST,
        )
        app.state.checkpoint_store._memory_store[task_id] = [
            {
                "id": "cp-1",
                "task_id": task_id,
                "step_index": 1,
                "node_name": "generate_patch",
                "state_payload": state.to_checkpoint_payload(),
            }
        ]

        resp = client.post(
            f"/api/v1/agent/tasks/{task_id}/resume",
            headers={"X-User-Id": "alice"},
            json={},
        )
        assert resp.status_code == 409
        assert "HEAD mismatch" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_non_dev_startup_requires_auth_tokens_and_repo_roots(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Final-4: Non-dev mode must fail-fast on startup if auth tokens or repo roots are unset."""
    from types import SimpleNamespace

    from app import main as main_module

    fake_settings = SimpleNamespace(
        dev_in_memory_mode=False,
        api_auth_tokens="malformed_no_colon",
        allowed_repo_roots="/nonexistent/path/xyz",
    )
    monkeypatch.setattr(main_module, "get_settings", lambda: fake_settings)

    with pytest.raises(RuntimeError, match="API_AUTH_TOKENS"):
        async with main_module.lifespan(app):
            pass

    fake_settings_bad_root = SimpleNamespace(
        dev_in_memory_mode=False,
        api_auth_tokens="tok_a:alice",
        allowed_repo_roots="/nonexistent/path/xyz",
    )
    monkeypatch.setattr(main_module, "get_settings", lambda: fake_settings_bad_root)
    with pytest.raises(RuntimeError, match="ALLOWED_REPO_ROOTS"):
        async with main_module.lifespan(app):
            pass


def test_dirty_git_workspace_rejected_with_409(tmp_path: Path) -> None:
    """Final closure: Uncommitted modifications in a Git snapshot must be rejected with 409."""
    import subprocess

    repo_dir = tmp_path / "dirty_repo"
    repo_dir.mkdir()
    subprocess.run(["git", "-C", str(repo_dir), "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.name", "Test"], check=True)
    (repo_dir / "a.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo_dir), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo_dir), "commit", "-m", "c1"], check=True, capture_output=True)
    c1 = subprocess.run(
        ["git", "-C", str(repo_dir), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    # Dirty the working tree without changing HEAD
    (repo_dir / "a.py").write_text("x = 999\n", encoding="utf-8")

    with TestClient(app) as client:
        resp = client.post(
            "/api/v1/agent/run",
            headers={"X-User-Id": "alice"},
            json={
                "repo_url": "https://github.com/org/repo",
                "commit_sha": c1,
                "repo_local_path": str(repo_dir),
                "traceback_text": "KeyError: 'x' in a.py",
            },
        )
        assert resp.status_code == 409
        assert "uncommitted" in resp.json()["detail"]


