from types import SimpleNamespace

import pytest

from app.agent.context_manager import ContextManager
from app.agent.graph import DebugAgentGraph
from app.agent.source_edit import source_window
from app.agent.state import AgentState, NodeName


@pytest.fixture
def sample(tmp_path):
    (tmp_path / "maths.py").write_text(
        "def plus(x):\n    return x\n\ndef minus(x):\n    return x\n"
    )
    state = AgentState("one", "local", "wrong results", repo_local_path=str(tmp_path))
    state.relevant_code_chunks = [source_window(tmp_path, "maths.py", "minus")]
    return state


def patch(start, end, text):
    return f"```patch\nFILE: maths.py\nLINES: {start}-{end}\nREPLACE:\n{text}\n```\n"


def parse(s, output):
    return DebugAgentGraph._extract_patch_blocks(output, s, s.repo_local_path)


def test_line_edits_preserve_original_coordinates(sample):
    output = patch(2, 2, "    y = x + 1\n    return y") + patch(
        5, 5, "    return x - 1"
    )
    assert parse(sample, output)["maths.py"] == (
        "def plus(x):\n    y = x + 1\n    return y\n\ndef minus(x):\n    return x - 1\n"
    )


@pytest.mark.parametrize("start,end", [(0, 1), (2, 1), (2, 3), (1, 999)])
def test_bad_ranges(sample, start, end):
    with pytest.raises(ValueError):
        parse(sample, patch(2, 2, "    return 3") + patch(start, end, "x"))


def test_no_blind_line_edit(sample):
    sample.relevant_code_chunks.clear()
    with pytest.raises(ValueError, match="READ"):
        parse(sample, patch(2, 2, "    return 4"))


def test_stale_lines(sample, tmp_path):
    (tmp_path / "maths.py").write_text("def plus(x):\n    return 100\n")
    with pytest.raises(ValueError, match="source changed"):
        parse(sample, patch(2, 2, "    return 9"))


@pytest.mark.parametrize(
    "name", ["../foo.py", ".env", "tests/a.py", "/tmp/test.py", "link.py"]
)
def test_restrict_read(tmp_path, name):
    (tmp_path / "link.py").symlink_to(tmp_path / "hidden.py")
    (tmp_path / "hidden.py").write_text("x=1")
    with pytest.raises(ValueError):
        source_window(tmp_path, name, "1")


async def test_read_retry_and_checkpoint(sample):
    sample.relevant_code_chunks.clear()
    outputs = iter(
        [
            "READ maths.py :: plus",
            "READ maths.py :: 3",
            "READ maths.py :: 5",
            patch(2, 2, "    return x+1"),
        ]
    )
    events = []

    async def stream(messages):
        yield SimpleNamespace(done=False, content=next(outputs), model="fake")

    async def emit(event, payload):
        events.append(event)

    graph = object.__new__(DebugAgentGraph)
    graph.context_manager = ContextManager()
    graph.llm_client = SimpleNamespace(stream_chat=stream)
    graph.memory_store = SimpleNamespace(recall=lambda **kw: [])
    for _ in range(3):
        assert (
            await graph._node_generate_patch(
                sample, sample.repo_local_path, set(), emit
            )
            == NodeName.GENERATE_PATCH
        )
        sample = AgentState.from_checkpoint_payload(
            sample.to_checkpoint_payload(), "wrong results"
        )
    assert sample.read_count == 2 and sample.iteration_count == 1
    assert events.count("source_read") == 2
    prompt = graph.context_manager.build_patch_prompt(
        sample, sample.relevant_code_chunks
    )
    assert "2|    return x" in prompt[-1]["content"]
    assert (
        await graph._node_generate_patch(sample, sample.repo_local_path, set(), emit)
        == NodeName.SANDBOX_TEST
    )


async def test_failed_search_reads_source_without_applying_fuzzy_match(sample):
    sample.relevant_code_chunks.clear()
    output = "```patch\nFILE: maths.py\n<<<<<<< SEARCH\ndef pluss(x):\n=======\ndef foo(x):\n>>>>>>> REPLACE\n```"

    async def stream(messages):
        yield SimpleNamespace(done=False, content=output, model="fake")

    async def emit(event, payload):
        pass

    graph = object.__new__(DebugAgentGraph)
    graph.llm_client = SimpleNamespace(stream_chat=stream)
    graph.context_manager = ContextManager()
    graph.memory_store = SimpleNamespace(recall=lambda **kw: [])
    assert (
        await graph._node_generate_patch(sample, sample.repo_local_path, set(), emit)
        == NodeName.GENERATE_PATCH
    )
    assert sample.relevant_code_chunks[0]["numbered"] and not sample.current_patch
