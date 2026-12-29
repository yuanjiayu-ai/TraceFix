"""Real Docker acceptance check. No model, network, host mounts or mock fallback."""

import argparse
import asyncio
import json
import statistics
import tempfile
import time
from dataclasses import asdict
from pathlib import Path

from app.sandbox.pool import SandboxPool
from app.sandbox.runner import SandboxRunner

CHECK = """import os
from pathlib import Path
for directory in ['/workspace','/tmp','/dev/shm','/var/tmp','/run/lock']:
    assert not os.listdir(directory), directory
assert os.getuid() != 0
assert int(next(x.split()[1] for x in open('/proc/self/status') if x.startswith('CapEff:')),16)==0
"""
WORK = """import os
from pathlib import Path
assert Path('pkg/data').read_text() == 'original'
assert Path('pkg/sub/x.py').read_text() == 'patched'
assert Path('.hidden').exists() and Path('pkg/run').stat().st_mode & 0o100
assert Path('pkg/sub').stat().st_uid == os.getuid()
for directory in ['/tmp','/dev/shm','/var/tmp','/run/lock']:
    (Path(directory)/'.tracefix').touch()
os.symlink('/tmp','link')
os.makedirs('.cache/locked')
Path('.cache/locked/item').touch()
os.chmod('.cache/locked', 0)
os.chmod('.cache', 0o500)
"""


async def main(image, rounds, cold):
    pool = SandboxPool(image=image, pool_size=1, allow_mock_fallback=False)
    runner = SandboxRunner()
    await pool.start()
    borrows, resets, cold_ms = [], [], []
    try:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "pkg").mkdir()
            (root / "pkg/data").write_text("original")
            (root / "pkg/run").touch(mode=0o755)
            (root / ".hidden").touch()
            for i in range(rounds):
                start = time.perf_counter()
                sb = await pool.acquire()
                borrows.append(1000 * (time.perf_counter() - start))
                if not i:
                    identity = sb.id
                    sb.container.reload()
                    started = sb.container.attrs["State"]["StartedAt"]
                    host = sb.container.attrs["HostConfig"]
                    assert host["CapDrop"] == ["ALL"]
                    assert sb.container.attrs["Config"]["NetworkDisabled"]
                    assert not any(
                        m["Type"] == "bind" for m in sb.container.attrs["Mounts"]
                    )
                assert sb.id == identity
                clean = await runner.run_command(
                    sb, ["python", "-I", "-B", "-c", CHECK]
                )
                assert clean.exit_code == 0, clean.stderr
                await runner.inject_code(sb, root)
                await runner.apply_patch(sb, "patched", "pkg/sub/x.py")
                result = await runner.run_command(
                    sb, ["python", "-I", "-B", "-c", WORK]
                )
                assert result.exit_code == 0, result.stderr
                start = time.perf_counter()
                await pool.release(sb)
                resets.append(1000 * (time.perf_counter() - start))
        normal = asdict(pool.stats)
        sb = await pool.acquire()
        sb.container.reload()
        assert sb.id == identity and sb.container.attrs["State"]["StartedAt"] == started
        assert (
            await runner.run_command(sb, ["python", "-I", "-B", "-c", CHECK])
        ).exit_code == 0
        assert normal["reset_ok"] == rounds and normal["total_created"] == 1
        result = await runner.run_command(sb, ["sleep", "30"], timeout=0.2)
        assert result.timed_out
        await pool.release(sb, tainted=True)
        fresh = await pool.acquire()
        assert fresh.id != identity and pool.stats.tainted_replacements == 1
        # Simulate a completed task leaving a process behind. Do not reuse the container.
        fresh.container.exec_run(["sleep", "30"], detach=True)
        await asyncio.sleep(0.15)
        await pool.release(fresh)
        last = await pool.acquire()
        assert last.id != fresh.id and pool.stats.reset_failed == 1
        assert (
            await runner.run_command(last, ["python", "-I", "-B", "-c", CHECK])
        ).exit_code == 0
        await pool.release(last)
        assert pool.stats.current_busy == 0 and pool.stats.current_idle == 1
    finally:
        await pool.shutdown()
    cp = SandboxPool(
        image=image, pool_size=1, cold_start_mode=True, allow_mock_fallback=False
    )
    await cp.start()
    try:
        for _ in range(cold):
            start = time.perf_counter()
            sb = await cp.acquire()
            cold_ms.append(1000 * (time.perf_counter() - start))
            await cp.release(sb)
    finally:
        await cp.shutdown()
    return {
        "image": image,
        "container_id": identity,
        "started_at": started,
        "normal_returns": normal,
        "verified_same_process": True,
        "timeout_replaced": True,
        "residual_process_replaced": True,
        "cold_samples": cold,
        "cold_acquire_p50_ms": statistics.median(cold_ms),
        "warm_acquire_p50_ms": statistics.median(borrows),
        "reset_p50_ms": statistics.median(resets),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", default="tracefix-sandbox:django-p0")
    parser.add_argument("--rounds", type=int, default=100)
    parser.add_argument("--cold", type=int, default=10)
    args = parser.parse_args()
    if min(args.rounds, args.cold) < 1:
        parser.error("sample sizes must be positive")
    print(json.dumps(asyncio.run(main(args.image, args.rounds, args.cold)), indent=2))
