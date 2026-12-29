"""Async warm pool. Only verified clean containers may return to the idle queue.

Time acquisition, reset and creation separately. A failed reset is a replacement,
not a successful reuse. Tainted containers bypass reset entirely.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

# Docker SDK 是可选依赖：有 Docker 环境时用真实容器，没有时自动降级到进程模拟
try:
    import docker
    from docker.models.containers import Container

    DOCKER_AVAILABLE = True
except ImportError:
    DOCKER_AVAILABLE = False
    Container = Any  # type: ignore[assignment,misc]


@dataclass(slots=True)
class SandboxContainer:
    """Wrapper tracking one pooled container's identity and busy state."""

    id: str
    container_name: str
    container: Container | None  # None in mock mode
    busy: bool = False
    owner: tuple[int, int] | None = None


@dataclass
class PoolStats:
    """Snapshot of pool health metrics for observability."""

    total_created: int = 0
    total_acquired: int = 0
    total_released: int = 0
    total_destroyed: int = 0
    reset_ok: int = 0
    reset_failed: int = 0
    tainted_replacements: int = 0
    current_idle: int = 0
    current_busy: int = 0


# Never run workspace Python, user site hooks or shell startup files during cleanup.
# This script runs as the workspace owner, with the original capabilities dropped.
_RESET = r"""
import os
import stat

def check_processes():
    others = [p for p in os.listdir("/proc") if p.isdecimal() and int(p) not in (1, os.getpid())]
    if others:
        raise RuntimeError("residual container processes")

def empty(path):
    with os.scandir(path) as entries:
        for entry in entries:
            if entry.is_dir(follow_symlinks=False):
                os.chmod(entry.path, 0o700, follow_symlinks=False)
                empty(entry.path)
                os.rmdir(entry.path)
            else:
                os.unlink(entry.path)

check_processes()
uid, gid = os.getuid(), os.getgid()
workspace = os.lstat("/workspace")
if uid == 0 or workspace.st_uid != uid or not stat.S_ISDIR(workspace.st_mode):
    raise RuntimeError("unexpected workspace owner or type")
os.chmod("/workspace", 0o700)
roots = ["/workspace", "/tmp", "/var/tmp", "/dev/shm"]
for extra in ("/dev/mqueue", "/run/lock"):
    if os.path.isdir(extra):
        roots.append(extra)
for root in roots:
    empty(root)
check_processes()
if any(os.listdir(root) for root in roots):
    raise RuntimeError("residual sandbox files")
print(uid, gid)
"""


class SandboxPool:
    """Async warm-pool of Docker containers with acquire/release/recycle lifecycle.

    Usage:
        pool = SandboxPool(image="tracefix-sandbox:latest", pool_size=4)
        await pool.start()          # 预热 pool_size 个容器
        sb = await pool.acquire()   # 借出一个空闲容器（池空时阻塞等待）
        ...                         # 通过 SandboxRunner 在容器内执行任务
        await pool.release(sb)      # 归还并重置容器
        await pool.shutdown()       # 优雅关闭，销毁所有容器
    """

    def __init__(
        self,
        image: str = "tracefix-sandbox:latest",
        pool_size: int = 4,
        cpu_limit: float = 1.0,
        mem_limit: str = "512m",
        network_disabled: bool = True,
        cold_start_mode: bool = False,
        allow_mock_fallback: bool = True,
    ):
        self.image = image
        self.pool_size = pool_size
        self.cpu_limit = cpu_limit
        self.mem_limit = mem_limit
        self.network_disabled = network_disabled
        self.cold_start_mode = cold_start_mode
        self.allow_mock_fallback = allow_mock_fallback

        self._queue: asyncio.Queue[SandboxContainer] = asyncio.Queue(
            maxsize=max(pool_size, 1)
        )
        self._cold_semaphore = asyncio.Semaphore(max(pool_size, 1))
        self._all_containers: dict[str, SandboxContainer] = {}
        self._stats = PoolStats()
        self._docker_client: Any | None = None
        self._use_mock = not DOCKER_AVAILABLE

    async def start(self) -> None:
        """Pre-warm the pool (skipped when cold_start_mode=True for ablation)."""
        if self._use_mock and not self.allow_mock_fallback:
            raise RuntimeError(
                "Docker SDK is unavailable and allow_mock_fallback=False; refusing silent mock mode."
            )

        if not self._use_mock:
            try:
                self._docker_client = docker.from_env()
                self._docker_client.ping()
                logger.info("Docker daemon connected, using real containers")
            except Exception as exc:
                if not self.allow_mock_fallback:
                    raise RuntimeError(
                        f"Docker daemon unreachable and mock fallback is disabled: {exc}"
                    ) from exc
                logger.warning(
                    "Docker unavailable (%s), falling back to mock sandbox mode", exc
                )
                self._use_mock = True

        if self.cold_start_mode:
            logger.info(
                "SandboxPool started in COLD_START_MODE=True (no pre-warming, max_concurrency=%d)",
                self.pool_size,
            )
            return

        warmup_tasks = [self._create_container() for _ in range(self.pool_size)]
        containers = await asyncio.gather(*warmup_tasks)

        for sb in containers:
            await self._queue.put(sb)
            self._stats.current_idle += 1

        logger.info(
            "Sandbox pool warmed up: %d containers ready (mock=%s)",
            self.pool_size,
            self._use_mock,
        )

    async def acquire(self, timeout: float = 30.0) -> SandboxContainer:
        """Borrow an idle container (or cold-create one if cold_start_mode=True)."""
        if self.cold_start_mode:
            try:
                await asyncio.wait_for(self._cold_semaphore.acquire(), timeout=timeout)
            except TimeoutError:
                raise RuntimeError(
                    f"Sandbox cold-start concurrency limit reached within {timeout}s"
                ) from None
            try:
                sb = await self._create_container()
            except Exception:
                self._cold_semaphore.release()
                raise
            sb.busy = True
            self._stats.total_acquired += 1
            self._stats.current_busy += 1
            return sb

        try:
            sb = await asyncio.wait_for(self._queue.get(), timeout=timeout)
        except TimeoutError:
            raise RuntimeError(
                f"Sandbox pool exhausted: no container available within {timeout}s "
                f"(pool_size={self.pool_size}, busy={self._stats.current_busy})"
            ) from None

        sb.busy = True
        self._stats.total_acquired += 1
        self._stats.current_idle -= 1
        self._stats.current_busy += 1
        logger.debug("Acquired sandbox %s", sb.container_name)
        return sb

    async def release(self, sb: SandboxContainer, tainted: bool = False) -> None:
        """Return a container to the pool (destroying & replacing if tainted or reset fails)."""
        if self.cold_start_mode:
            try:
                await self._destroy_container(sb)
            finally:
                sb.busy = False
                self._stats.total_released += 1
                self._stats.current_busy -= 1
                self._cold_semaphore.release()
            return

        if tainted:
            self._stats.tainted_replacements += 1
            logger.info(
                "Discarding non-reusable container %s",
                sb.container_name,
            )
            await self._destroy_container(sb)
            sb = await self._create_container()
        else:
            try:
                await self._reset_container(sb)
                if not self._use_mock:
                    self._stats.reset_ok += 1
            except Exception as exc:
                self._stats.reset_failed += 1
                logger.warning(
                    "Reset failed for %s; replacing: %.500s",
                    sb.container_name,
                    exc,
                )
                await self._destroy_container(sb)
                sb = await self._create_container()

        sb.busy = False
        self._stats.total_released += 1
        self._stats.current_busy -= 1
        self._stats.current_idle += 1
        await self._queue.put(sb)
        logger.debug("Released sandbox %s back to pool", sb.container_name)

    async def shutdown(self) -> None:
        """Gracefully destroy all containers in the pool."""
        logger.info(
            "Shutting down sandbox pool, destroying %d containers",
            len(self._all_containers),
        )
        tasks = [
            self._destroy_container(sb) for sb in list(self._all_containers.values())
        ]
        await asyncio.gather(*tasks, return_exceptions=True)
        self._all_containers.clear()
        if self._docker_client and not self._use_mock:
            self._docker_client.close()

    @property
    def stats(self) -> PoolStats:
        return self._stats

    def is_healthy(self) -> bool:
        """Check whether the sandbox backend (Docker daemon or allowed mock) is healthy."""
        if self._use_mock:
            return self.allow_mock_fallback
        if self._docker_client is None:
            return False
        try:
            self._docker_client.ping()
            return True
        except Exception:
            return False

    # ── Internal lifecycle methods ──

    async def _create_container(self) -> SandboxContainer:
        """Create and start a single sandbox container (or mock placeholder)."""
        name = f"tracefix-sandbox-{uuid.uuid4().hex[:8]}"

        if self._use_mock:
            sb = SandboxContainer(id=name, container_name=name, container=None)
        else:
            # 在线程池中执行同步 Docker SDK 调用，不阻塞事件循环
            loop = asyncio.get_running_loop()
            container, owner = await loop.run_in_executor(
                None,
                self._docker_create_and_start,
                name,
            )
            sb = SandboxContainer(
                id=container.id, container_name=name, container=container, owner=owner
            )

        self._all_containers[sb.id] = sb
        self._stats.total_created += 1
        logger.debug("Created sandbox container %s (mock=%s)", name, self._use_mock)
        return sb

    def _docker_create_and_start(self, name: str) -> tuple[Container, tuple[int, int]]:
        """Synchronous Docker container creation (runs in executor thread).

        面试考点：每个安全参数的含义
        - nano_cpus: CPU 核心限制，1e9 = 1 核。防止 Agent 生成的死循环代码吃满宿主 CPU。
        - mem_limit: 内存上限。超出后 OOM Killer 杀掉容器进程，不影响宿主机。
        - network_disabled: 禁用容器网络。防止恶意代码外连 C2 服务器或扫描内网。
        - user="sandbox" + cap_drop=["ALL"]: 以非 root 普通用户运行并剥夺所有系统特权，
          无法修改 /etc、/usr 等系统目录，同时允许向 /workspace 注入代码。
        """
        container = self._docker_client.containers.create(
            image=self.image,
            name=name,
            nano_cpus=int(self.cpu_limit * 1e9),
            mem_limit=self.mem_limit,
            memswap_limit=self.mem_limit,  # 禁用 swap，OOM 时直接杀
            network_disabled=self.network_disabled,
            tmpfs={"/tmp": "size=64M"},
            volumes={},
            working_dir="/workspace",
            user="sandbox",
            # 安全加固：移除几乎所有 Linux capabilities
            cap_drop=["ALL"],
            # pids_limit 防止 fork bomb
            pids_limit=64,
            detach=True,
        )
        try:
            container.start()
            return container, self._clean_workspace(container)
        except BaseException:
            container.remove(force=True)
            raise

    @staticmethod
    def _clean_workspace(container: Container) -> tuple[int, int]:
        exit_code, output = container.exec_run(
            ["python", "-I", "-S", "-B", "-c", _RESET],
            user="sandbox",
            workdir="/",
        )
        if exit_code != 0:
            raise RuntimeError(f"cleanup exit={exit_code}: {output[-350:]!r}")
        uid, gid = map(int, output.split())
        return uid, gid

    async def _reset_container(self, sb: SandboxContainer) -> None:
        if self._use_mock:
            return
        async with asyncio.timeout(15):
            owner = await asyncio.to_thread(self._clean_workspace, sb.container)
        if owner != sb.owner:
            raise RuntimeError("sandbox identity changed during lease")

    async def _destroy_container(self, sb: SandboxContainer) -> None:
        """Force-remove a container."""
        if self._use_mock:
            self._all_containers.pop(sb.id, None)
            self._stats.total_destroyed += 1
            return

        loop = asyncio.get_running_loop()
        try:
            await loop.run_in_executor(
                None,
                lambda: sb.container.remove(force=True),  # type: ignore[union-attr]
            )
        except Exception as exc:
            logger.warning("Error removing container %s: %s", sb.container_name, exc)
        self._all_containers.pop(sb.id, None)
        self._stats.total_destroyed += 1
