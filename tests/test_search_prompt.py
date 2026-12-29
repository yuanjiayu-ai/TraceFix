from app.agent.context_manager import ContextManager
from app.agent.state import AgentState
from app.mcp_servers.code_search import CodeSearchServer


async def test_search_preserves_source_in_patch_prompt(tmp_path):
    source = "def compute_total(items):\n    return sum(items) + 17\n"
    (tmp_path / "billing.py").write_text(source, encoding="utf-8")
    result = await CodeSearchServer().execute(
        "search_code", {"repo_path": str(tmp_path), "query": "compute_total", "top_k": 1}
    )
    chunks = result["results"]
    messages = ContextManager().build_patch_prompt(
        AgentState(task_id="test", repo_url="local", traceback_text="wrong total"), chunks
    )
    assert "return sum(items) + 17" in messages[-1]["content"]
    assert chunks[0]["source"].strip() == source.strip()
    assert chunks[0]["retrieval_source"] == "rrf"
