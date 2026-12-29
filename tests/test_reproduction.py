import hashlib
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.agent.context_manager import ContextManager
from app.agent.graph import DebugAgentGraph
from app.agent.reproduction import FILE, build_test, prepare, run_probe, verdict
from app.agent.state import AgentState, NodeName

SRC = build_test("x = 1\nself.assertEqual(x, 2)", True)
RED = """FAIL: test_issue (tracefix_repro.Repro.test_issue)
  File "/workspace/tracefix_repro.py", line 5, in test_issue
AssertionError: 1 != 2
Ran 1 test in 0.01s
FAILED (failures=1)
"""
GREEN = "Ran 1 test in 0.01s\nOK\n"


def result(log, code):
    return SimpleNamespace(timed_out=False, exit_code=code, stdout="", stderr=log)


@pytest.mark.parametrize(
    "log,code,expected",
    [
        (RED, 1, "red"),
        (GREEN, 0, "green"),
        (RED.replace("line 5", "line 4"), 1, "invalid"),
        (RED.replace("AssertionError", "ImportError"), 1, "invalid"),
        (GREEN.replace("OK", "OK (skipped=1)"), 0, "invalid"),
        ("Ran 0 tests in 0s\nOK", 0, "invalid"),
        (RED.replace("test_issue", "test_other"), 1, "invalid"),
        (GREEN, 1, "invalid"),
    ],
)
def test_verdict(log, code, expected):
    assert verdict(result(log, code), SRC) == expected


@pytest.mark.parametrize(
    "body", ["NONE", "self.assertEqual(1, 2)", "self.fail()", "x = 2"]
)
def test_missing_or_constant_assertion(body):
    with pytest.raises(ValueError):
        build_test(body, False)


def fixture_graph():
    graph = object.__new__(DebugAgentGraph)
    graph.context_manager = ContextManager()
    graph.sandbox_pool = SimpleNamespace(
        acquire=AsyncMock(return_value=SimpleNamespace(container=True)),
        release=AsyncMock(),
    )
    graph.sandbox_runner = SimpleNamespace(
        inject_code=AsyncMock(),
        apply_patch=AsyncMock(),
        run_command=AsyncMock(return_value=result(RED, 1)),
        run_pytest=AsyncMock(),
    )
    return graph


async def test_isolation_checkpoint_and_red_gate(tmp_path):
    graph = fixture_graph()
    state = AgentState("abc", "repo", "issue", reproduce=True, test_path="hidden_label")

    async def stream(messages):
        assert "hidden_label" not in str(messages)
        yield SimpleNamespace(done=False, content="x = 1\nself.assertEqual(x, 2)")
        yield SimpleNamespace(
            done=True, prompt_tokens=10, completion_tokens=3, model="test"
        )

    graph.llm_client = SimpleNamespace(stream_chat=stream)
    await prepare(graph, state, str(tmp_path), AsyncMock())
    assert state.reproduction["status"] == "red" and state.total_prompt_tokens == 10
    state = AgentState.from_checkpoint_payload(state.to_checkpoint_payload(), "issue")
    assert state.reproduce and state.reproduction["status"] == "red"
    state.current_patch = {"a.py": "x=2"}
    node = await graph._node_sandbox_test(state, str(tmp_path), set(), AsyncMock())
    assert node == NodeName.REFLECT and not state.test_passed
    graph.sandbox_runner.run_pytest.assert_not_awaited()
    calls = graph.sandbox_runner.apply_patch.await_args_list
    assert (
        calls[0].args[1:] == calls[-1].args[1:] == (state.reproduction["source"], FILE)
    )
    assert FILE not in state.current_patch and not (tmp_path / FILE).exists()
    graph.sandbox_runner.run_command.return_value = result(GREEN, 0)
    graph.sandbox_runner.run_pytest.return_value = SimpleNamespace(
        exit_code=0,
        all_passed=True,
        timed_out=False,
        truncated_output="",
        passed=1,
        failed=0,
        duration_ms=2,
    )
    assert (
        await graph._node_sandbox_test(state, str(tmp_path), set(), AsyncMock())
        == NodeName.COMPLETED
    )
    graph.sandbox_runner.run_pytest.assert_awaited_once()
    state.reproduction["source"] += "\n"
    with pytest.raises(ValueError, match="changed"):
        await run_probe(graph, state, str(tmp_path), True)


async def test_timeout_discards_container(tmp_path):
    graph = fixture_graph()
    state = AgentState("t", "repo", "issue", reproduce=True)
    state.reproduction = {
        "django": True,
        "source": SRC,
        "digest": hashlib.sha256(SRC.encode()).hexdigest(),
    }
    graph.sandbox_runner.run_command.return_value = SimpleNamespace(
        timed_out=True, stdout="", stderr=""
    )
    assert (await run_probe(graph, state, str(tmp_path), False))[0] == "timeout"
    assert graph.sandbox_pool.release.await_args.kwargs["tainted"]


def test_probe_cannot_be_patched(tmp_path):
    state = AgentState("t", "repo", "issue", reproduce=True)
    with pytest.raises(ValueError, match="reproduction"):
        DebugAgentGraph._extract_patch_blocks(
            f"```patch\nFILE: {FILE}\nx=1\n```", state, str(tmp_path)
        )
