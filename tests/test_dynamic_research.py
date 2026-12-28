from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.agent.graph import DebugAgentGraph
from app.agent.state import AgentState, NodeName


def make_state():
    return AgentState(task_id="task", repo_url="repo", traceback_text="trace")


@pytest.mark.asyncio
async def test_reflect_research_and_merge():
    graph = DebugAgentGraph.__new__(DebugAgentGraph)
    graph.context_manager = SimpleNamespace(extract_key_frames=lambda output: output)
    graph.tool_router = SimpleNamespace(route=Mock(return_value=[]), get_all_schemas=Mock(return_value=[]))
    graph.git_server = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(success=False, output="")))
    new = {"file_path": "new.py", "name": "run", "start_line": 1}
    graph.code_search_server = SimpleNamespace(execute=AsyncMock(return_value={"success": True, "results": [new]}))
    state = make_state()
    old = {"file_path": "old.py", "name": "old", "start_line": 1}
    state.relevant_code_chunks = [old]
    state.test_output = 'File "new.py", line 4, in run\nValueError: bad value'
    emit = AsyncMock()
    assert await graph._node_reflect(state, "", set(), emit) == NodeName.SEARCH_CODE
    assert state.research_count == 1
    assert "new.py" in state.search_query_override
    assert emit.await_args.args[1]["trigger_research"] is True
    assert await graph._node_search_code(state, "", set(), emit) == NodeName.GENERATE_PATCH
    assert state.relevant_code_chunks == [new, old]
    assert state.search_query_override == ""


@pytest.mark.asyncio
async def test_reflect_known_file():
    graph = DebugAgentGraph.__new__(DebugAgentGraph)
    graph.context_manager = SimpleNamespace(extract_key_frames=lambda output: output)
    state = make_state()
    state.relevant_code_chunks = [{"file": "known.py"}]
    state.test_output = 'File "known.py", line 1\nValueError: bad'
    emit = AsyncMock()
    assert await graph._node_reflect(state, "", set(), emit) == NodeName.GENERATE_PATCH
    assert emit.await_args.args[1]["trigger_research"] is False


def test_checkpoint_research_fields_and_legacy():
    state = make_state()
    state.search_query_override = "new query"
    state.research_count = 2
    payload = state.to_checkpoint_payload()
    restored = AgentState.from_checkpoint_payload(payload, "trace")
    assert (restored.search_query_override, restored.research_count) == ("new query", 2)
    del payload["search_query_override"]
    del payload["research_count"]
    restored = AgentState.from_checkpoint_payload(payload, "trace")
    assert (restored.search_query_override, restored.research_count) == ("", 0)
