"""Re-run generation only on six fixed P1.3 failures, without feeding back gold tests."""

import argparse
import asyncio
import json
import subprocess
import tempfile
from pathlib import Path

import httpx

from app.agent.context_manager import ContextManager
from app.agent.graph import DebugAgentGraph
from app.agent.state import AgentState, CheckpointStore
from app.agent.tool_router import ToolRouter
from app.core.config import get_settings
from app.core.tracer import TraceRecorder
from app.gateway.llm_client import LLMGatewayClient
from app.mcp_servers.code_search import CODE_SEARCH_SCHEMA, CodeSearchServer
from app.mcp_servers.git_tools import GIT_TOOLS_SCHEMA, GitToolServer
from app.sandbox.pool import SandboxPool
from app.sandbox.runner import SandboxRunner

SAMPLE = ("13925", "13933", "14017", "14534", "14997", "15202")


async def main(args):
    rows = {
        r["instance_id"]: r for r in map(json.loads, args.data.read_text().splitlines())
    }
    history = {
        r["instance_id"]: r["reproduction"]["status"]
        for r in json.loads(args.history.read_text())["cases"]
    }
    cfg = get_settings()
    if not cfg.llm_api_key:
        raise RuntimeError("Real API required")
    pool = SandboxPool(
        image=cfg.sandbox_image,
        pool_size=2,
        allow_mock_fallback=False,
        network_disabled=True,
    )
    await pool.start()
    try:
        async with httpx.AsyncClient() as http:
            client = LLMGatewayClient(
                http,
                cfg.llm_base_url,
                cfg.llm_api_key,
                cfg.llm_primary_model,
                cfg.llm_fallback_model,
                cfg.llm_timeout_seconds,
                cfg.llm_max_retries,
            )
            router = ToolRouter()
            router.register_tools(GIT_TOOLS_SCHEMA)
            router.register_tools(CODE_SEARCH_SCHEMA)
            gate = asyncio.Semaphore(2)

            async def one(number):
                key = "django__django-" + number
                row = rows[key]
                assert history[key] == "invalid_generation"
                events = []

                async def record(event, payload):
                    if event in ("context_gathered", "repro_baseline"):
                        events.append({"event": event, **payload})

                async with gate:
                    with tempfile.TemporaryDirectory() as work:
                        await asyncio.to_thread(
                            subprocess.run,
                            [
                                "git",
                                "clone",
                                "--quiet",
                                "--local",
                                "--no-checkout",
                                str(args.repo),
                                work,
                            ],
                            check=True,
                        )
                        await asyncio.to_thread(
                            subprocess.run,
                            [
                                "git",
                                "-C",
                                work,
                                "checkout",
                                "--quiet",
                                "--detach",
                                row["base_commit"],
                            ],
                            check=True,
                        )
                        search = CodeSearchServer()
                        await asyncio.to_thread(search.index_repository, work)
                        graph = DebugAgentGraph(
                            client,
                            pool,
                            SandboxRunner(),
                            GitToolServer(),
                            search,
                            router,
                            ContextManager(),
                            CheckpointStore(db_manager=None),
                            TraceRecorder(db_manager=None),
                        )
                        state = AgentState(
                            key,
                            "https://github.com/django/django",
                            row["problem_statement"][:4000],
                            repo_local_path=work,
                            commit_sha=row["base_commit"],
                            reproduce=True,
                        )
                        await graph._node_parse_traceback(state, work, set(), record)
                        await graph._node_search_code(state, work, set(), record)
                        info = {
                            k: v for k, v in state.reproduction.items() if k != "source"
                        }
                        result = {
                            "instance_id": key,
                            "base_commit": row["base_commit"],
                            "historical_status": history[key],
                            "replay": info,
                            "events": events,
                        }
                        print(key, info["status"], info.get("reason"), flush=True)
                        return result

            results = await asyncio.gather(*(one(n) for n in SAMPLE))
            args.output.write_text(
                json.dumps(
                    {
                        "scope": "reproduction_only",
                        "primary": cfg.llm_primary_model,
                        "fallback": cfg.llm_fallback_model,
                        "image": cfg.sandbox_image,
                        "cases": results,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
                + "\n"
            )
    finally:
        await pool.shutdown()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--repo",
        type=Path,
        required=True,
        help="Local Django git clone containing dataset commits",
    )
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--data", type=Path, default=Path("eval/data/swebench_lite_20.jsonl")
    )
    parser.add_argument("--history", type=Path, default=Path("eval/swebench_p13.json"))
    asyncio.run(main(parser.parse_args()))
