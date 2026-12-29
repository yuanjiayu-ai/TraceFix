"""Offline audit only: after scoring, run frozen assertions against reference fixes.

Never pass reference patches, audit results or this workspace to the repair agent.
"""

import argparse
import asyncio
import json
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace

from app.agent.reproduction import run_probe
from app.sandbox.pool import SandboxPool
from app.sandbox.runner import SandboxRunner


async def audit(report, rows, work, image):
    pool = SandboxPool(
        image=image,
        pool_size=1,
        cpu_limit=1.0,
        mem_limit="512m",
        network_disabled=True,
        allow_mock_fallback=False,
    )
    await pool.start()
    graph = SimpleNamespace(sandbox_pool=pool, sandbox_runner=SandboxRunner())
    results = {}
    try:
        for case in report["cases"]:
            info = case["reproduction"]
            if info.get("status") != "red":
                continue
            key = case["instance_id"]
            row = rows[key]
            repo = work / (key + "__agent")
            # Local checkout into a new temp directory. Ignore the candidate in the working tree.
            with tempfile.TemporaryDirectory() as folder:
                await asyncio.to_thread(
                    subprocess.run,
                    [
                        "git",
                        "clone",
                        "--quiet",
                        "--local",
                        "--no-checkout",
                        str(repo),
                        folder,
                    ],
                    check=True,
                )
                await asyncio.to_thread(
                    subprocess.run,
                    [
                        "git",
                        "-C",
                        folder,
                        "checkout",
                        "--quiet",
                        "--detach",
                        row["base_commit"],
                    ],
                    check=True,
                )
                state = SimpleNamespace(reproduction=info)
                baseline, _ = await run_probe(graph, state, folder, False)
                await asyncio.to_thread(
                    subprocess.run,
                    ["git", "-C", folder, "apply", "-"],
                    input=row["patch"],
                    text=True,
                    check=True,
                )
                reference, _ = await run_probe(graph, state, folder, False)
                results[key] = {
                    "baseline": baseline,
                    "reference": reference,
                    "digest": info["digest"],
                }
                print(key, baseline, reference, flush=True)
    finally:
        await pool.shutdown()
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("report", "jsonl", "work", "output"):
        parser.add_argument("--" + key, type=Path, required=True)
    args = parser.parse_args()
    data = json.loads(args.report.read_text())
    rows = {
        r["instance_id"]: r
        for r in map(json.loads, args.jsonl.read_text().splitlines())
    }
    result = asyncio.run(audit(data, rows, args.work, data["summary"]["sandbox_image"]))
    args.output.write_text(json.dumps(result, indent=2) + "\n")
