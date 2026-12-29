import tarfile
from io import BytesIO
from unittest.mock import AsyncMock, Mock

import pytest

from app.sandbox.pool import SandboxContainer, SandboxPool
from app.sandbox.runner import SandboxRunner


def test_tar_maps_owners_and_parents(tmp_path):
    (tmp_path / "src/lib").mkdir(parents=True)
    (tmp_path / "src/lib/data").write_text("data")
    (tmp_path / "src/lib/run").touch(mode=0o755)
    (tmp_path / "empty").mkdir()
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git/config").touch()
    buf = BytesIO()
    SandboxRunner()._build_tar(tmp_path, buf, (741, 742))
    buf.seek(0)
    with tarfile.open(fileobj=buf) as tar:
        items = tar.getmembers()
        names = tar.getnames()
        assert all((m.uid, m.gid) == (741, 742) for m in items)
        assert names.index("src") < names.index("src/lib") < names.index("src/lib/data")
        assert tar.getmember("empty").isdir()
        assert not any(n.startswith(".git") for n in names)
        assert tar.getmember("src/lib/data").mode == 0o600
        assert tar.getmember("src/lib/run").mode == 0o700


async def test_nested_patch_uses_runtime_owner():
    container = Mock()
    sb = SandboxContainer("one", "one", container, owner=(471, 472))
    await SandboxRunner().apply_patch(sb, "value", "a/b/c.py")
    dest, buf = container.put_archive.call_args.args
    assert dest == "/workspace"
    with tarfile.open(fileobj=buf) as tar:
        assert tar.getnames() == ["a", "a/b", "a/b/c.py"]
        assert all((m.uid, m.gid) == sb.owner for m in tar.getmembers())


def test_cleanup_uses_isolated_nonroot_interpreter():
    container = Mock()
    container.exec_run.return_value = (0, b"111 112\n")
    assert SandboxPool._clean_workspace(container) == (111, 112)
    args = container.exec_run.call_args
    assert args.kwargs == {"workdir": "/", "user": "sandbox"}
    assert args.args[0][:4] == ["python", "-I", "-S", "-B"]
    container.exec_run.return_value = (1, b"permission denied")
    with pytest.raises(RuntimeError, match="permission denied"):
        SandboxPool._clean_workspace(container)


async def test_reset_failure_replaces_but_taint_skips_reset():
    pool = SandboxPool(pool_size=1)
    pool._use_mock = True
    await pool.start()
    try:
        pool._reset_container = AsyncMock(side_effect=RuntimeError("dirty"))
        first = await pool.acquire()
        await pool.release(first)
        second = await pool.acquire()
        assert first.id != second.id
        await pool.release(second, tainted=True)
        assert pool.stats.reset_failed == 1 and pool.stats.tainted_replacements == 1
        assert pool.stats.current_idle == 1 and pool.stats.current_busy == 0
        pool._reset_container.assert_awaited_once()
    finally:
        await pool.shutdown()
