"""Ensure rejected edits never reach the sandbox as placeholder files."""
from types import SimpleNamespace

import pytest

from app.agent.graph import DebugAgentGraph
from app.agent.state import AgentState, NodeName


def block(before, after):
    return (f"```patch\nFILE: sample.py\n<<<<<<< SEARCH\n{before}\n"
            f"=======\n{after}\n>>>>>>> REPLACE\n```\n")


@pytest.fixture
def source(tmp_path):
    (tmp_path / "sample.py").write_text("x = 1\ny = 2\nx = 1\n")
    return tmp_path


@pytest.mark.parametrize("output", [
    "no patch",
    block("x = 1", "x = 3"),
    block("y = 2", "y = 2"),
    block("y = 2", "y = ("),
    block("y = 2", "y = 4") + block("missing", "x = 4"),
    block("y = 2", "y = 3").replace("sample.py", "../sample.py"),
    block("y = 2", "y = 3").replace("sample.py", "missing.py"),
    block("y = 2", "y = 3")[:-5],
])
def test_invalid_patch(source, output):
    with pytest.raises(ValueError):
        DebugAgentGraph._extract_patch_blocks(output, AgentState("id", "", ""), str(source))
    assert (source / "sample.py").read_text() == "x = 1\ny = 2\nx = 1\n"


def test_edits_accumulate(source):
    edits = block("y = 2", "y = 4") + block("y = 4\nx = 1", "y = 4\nx = 3")
    parsed = DebugAgentGraph._extract_patch_blocks(edits, AgentState("id", "", ""), str(source))
    assert parsed == {"sample.py": "x = 1\ny = 4\nx = 3\n"}


async def test_bounded_retry(source):
    async def stream(**kwargs):
        yield SimpleNamespace(done=False, content="invalid", model="stub")

    events = []

    async def emit(event, payload):
        events.append(event)

    graph = object.__new__(DebugAgentGraph)
    graph.llm_client = SimpleNamespace(stream_chat=stream)
    graph.memory_store = SimpleNamespace(recall=lambda **kw: [])
    graph.context_manager = SimpleNamespace(build_patch_prompt=lambda **kw: [])
    state = AgentState("id", "", "", max_iterations=2)
    for expected in [NodeName.GENERATE_PATCH, NodeName.CIRCUIT_BREAK]:
        assert await graph._node_generate_patch(state, str(source), set(), emit) == expected
    assert not state.current_patch and not state.patch_history
    assert events.count("patch_rejected") == 2


async def test_heartbeat_cannot_keep_generation_alive_forever():
    import asyncio
    import httpx
    from app.gateway.llm_client import LLMGatewayClient

    class Heartbeats(httpx.AsyncByteStream):
        async def __aiter__(self):
            for _ in range(100):
                await asyncio.sleep(0.005)
                yield b": keep-alive\n\n"

    transport = httpx.MockTransport(lambda _: httpx.Response(200, stream=Heartbeats()))
    async with httpx.AsyncClient(transport=transport) as http:
        client = LLMGatewayClient(http, "https://example.invalid", "test", "stub", "")
        client.first_token_timeout_seconds = 0.03
        with pytest.raises(httpx.ReadTimeout, match="stalled"):
            await anext(client._stream_single_attempt("stub", [], 0.2))
