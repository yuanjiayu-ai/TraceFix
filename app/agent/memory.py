"""Cross-task Episodic Memory: store and recall past successful bug-fix patterns.

面试核心考点（三层记忆体系设计）：
1. 短期工作记忆（Working Memory）：ContextManager 管理的单轮上下文窗口（System + 代码 + 报错）。
2. 任务状态记忆（State Memory）：CheckpointStore 持久化到 PostgreSQL JSONB 的单任务断点快照。
3. 跨任务长期记忆（Episodic Memory）：本模块实现。每次沙箱验证修复成功后，
   沉淀 (error_type, keywords, root_cause, patch_summary)；
   后续新任务遇到相似报错时，自动召回 Top-K 历史成功经验作为 Few-shot 注入 Prompt，
   实现 "越用越聪明" 的闭环演进。
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class EpisodicMemoryItem:
    """One distilled bug-fix experience from a past successful task."""

    task_id: str
    error_type: str
    error_message: str
    file_hint: str
    patch_summary: str
    user_id: str = ""
    repo_url: str = ""
    created_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )


class EpisodicMemoryStore:
    """Lightweight persistent store for cross-task debugging experiences."""

    def __init__(self, persist_path: str | Path | None = None):
        self.persist_path = Path(persist_path) if persist_path else None
        self._items: list[EpisodicMemoryItem] = []
        if self.persist_path and self.persist_path.exists():
            self._load()

    def record_success(
        self,
        task_id: str,
        error_type: str,
        error_message: str,
        file_hint: str,
        patched_files: dict[str, str],
        user_id: str = "",
        repo_url: str = "",
    ) -> EpisodicMemoryItem:
        """Distill and store a successful fix scoped by user_id and repo_url."""
        summary_parts: list[str] = []
        for path, content in patched_files.items():
            preview = "\n".join(content.splitlines()[:12])
            summary_parts.append(f"File `{path}`:\n{preview}")
        patch_summary = "\n---\n".join(summary_parts)[:800]

        item = EpisodicMemoryItem(
            task_id=task_id,
            error_type=error_type,
            error_message=error_message[:200],
            file_hint=file_hint,
            patch_summary=patch_summary,
            user_id=user_id,
            repo_url=repo_url,
        )
        self._items.append(item)
        if self.persist_path:
            self._save()
        logger.info("Stored episodic memory for task %s (%s)", task_id, error_type)
        return item

    def recall(
        self,
        error_type: str,
        error_message: str,
        file_hint: str = "",
        top_k: int = 2,
        user_id: str = "",
        repo_url: str = "",
    ) -> list[EpisodicMemoryItem]:
        """Retrieve top-k similar past fix experiences scoped by user_id/repo_url."""
        if not self._items:
            return []

        query_tokens = self._tokenize(f"{error_type} {error_message} {file_hint}")
        scored: list[tuple[float, EpisodicMemoryItem]] = []

        for item in self._items:
            # 租户与仓库隔离：若调用方提供 user_id 或 repo_url，则严格隔离不同用户/仓库记忆
            if user_id and item.user_id and item.user_id != user_id:
                continue
            if repo_url and item.repo_url and item.repo_url != repo_url:
                continue
            if (user_id and not item.user_id) or (repo_url and not item.repo_url):
                continue

            score = 0.0
            if error_type and item.error_type.lower() == error_type.lower():
                score += 3.0
            if file_hint and item.file_hint and Path(file_hint).name == Path(item.file_hint).name:
                score += 1.5

            item_tokens = self._tokenize(
                f"{item.error_type} {item.error_message} {item.file_hint}"
            )
            overlap = len(query_tokens & item_tokens)
            score += overlap * 0.5

            if score > 0:
                scored.append((score, item))

        scored.sort(key=lambda x: x[0], reverse=True)
        return [item for _score, item in scored[:top_k]]

    @property
    def count(self) -> int:
        return len(self._items)

    def _save(self) -> None:
        assert self.persist_path is not None
        self.persist_path.parent.mkdir(parents=True, exist_ok=True)
        data = [asdict(item) for item in self._items[-200:]]  # 保留最近 200 条
        self.persist_path.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def _load(self) -> None:
        assert self.persist_path is not None
        try:
            raw = json.loads(self.persist_path.read_text(encoding="utf-8"))
            self._items = [EpisodicMemoryItem(**row) for row in raw]
        except Exception as exc:
            logger.warning("Failed to load episodic memory from %s: %s", self.persist_path, exc)
            self._items = []

    @staticmethod
    def _tokenize(text: str) -> set[str]:
        return {t for t in re.findall(r"[a-z0-9]+", text.lower()) if len(t) > 1}
