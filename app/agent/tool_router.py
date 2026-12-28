"""Dynamic Tool Router: select relevant MCP tools based on query context (Tool RAG).

面试核心考点：

1. 什么是 Tool RAG（动态工具筛选）？为什么需要它？
   当 Agent 挂载了几十个 MCP 工具时，全部 Schema 塞进 System Prompt 会：
   a) 消耗大量 Token（每个工具 Schema 约 100-300 tokens，50 个工具就是 5K-15K tokens）
   b) 工具选择准确率下降——模型面对太多选项容易"选择困难"
   
   Tool RAG 的做法：用 BM25（或向量检索）把用户当前 query 和工具的 description 做匹配，
   只注入 Top-K 个最相关的工具。实测可以把工具选对率从 ~70% 提升到 ~90%+，
   同时 Token 消耗降低 60-80%。

2. 为什么简单的关键词匹配就能在工具筛选场景下工作得很好？
   工具的 description 通常是人工撰写的简洁描述（如 "Show recent git commit history"），
   而 Agent 的 query 也是围绕特定关键词（如 "git", "commit", "blame"），
   BM25 在短文本精确匹配上本身就很强。
"""

from __future__ import annotations

import logging
import math
import re
from collections import Counter
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class ToolMatch:
    """A tool matched by the router with a relevance score."""

    name: str
    description: str
    schema: dict[str, Any]
    score: float


class ToolRouter:
    """Dynamically selects the most relevant tools for a given task context.

    Usage:
        router = ToolRouter()
        router.register_tools(GIT_TOOLS_SCHEMA)
        router.register_tools(CODE_SEARCH_SCHEMA)
        
        matched = router.route("find the function that caused KeyError in auth/session.py", top_k=3)
        # Returns: [ToolMatch(name="search_code", ...), ToolMatch(name="git_blame", ...), ...]
    """

    def __init__(self):
        self._tools: list[dict[str, Any]] = []
        self._descriptions: list[str] = []

    def register_tools(self, tool_schemas: list[dict[str, Any]]) -> None:
        """Register a batch of MCP tool schemas."""
        for schema in tool_schemas:
            self._tools.append(schema)
            # 拼接 name + description 作为检索文档
            self._descriptions.append(
                f"{schema['name']} {schema.get('description', '')}"
            )
        logger.info(
            "Tool router: registered %d tools (total: %d)",
            len(tool_schemas),
            len(self._tools),
        )

    def route(self, query: str, top_k: int = 3) -> list[ToolMatch]:
        """Select the top-k most relevant tools for the given query context."""
        if not self._tools:
            return []

        # BM25-lite scoring against tool descriptions
        query_tokens = self._tokenize(query)
        doc_token_lists = [self._tokenize(desc) for desc in self._descriptions]
        n_docs = len(doc_token_lists)
        avgdl = sum(len(d) for d in doc_token_lists) / max(n_docs, 1)

        # Document frequency
        df: Counter[str] = Counter()
        for doc_tokens in doc_token_lists:
            for t in set(doc_tokens):
                df[t] += 1

        scored: list[tuple[int, float]] = []
        for idx, doc_tokens in enumerate(doc_token_lists):
            tf_map = Counter(doc_tokens)
            doc_len = len(doc_tokens)
            score = 0.0
            for qt in query_tokens:
                if qt not in tf_map:
                    continue
                tf = tf_map[qt]
                idf = math.log((n_docs - df[qt] + 0.5) / (df[qt] + 0.5) + 1)
                k1, b = 1.5, 0.75
                tf_comp = (tf * (k1 + 1)) / (
                    tf + k1 * (1 - b + b * doc_len / max(avgdl, 1))
                )
                score += idf * tf_comp
            if score > 0:
                scored.append((idx, score))

        scored.sort(key=lambda x: x[1], reverse=True)

        results: list[ToolMatch] = []
        for idx, score in scored[:top_k]:
            tool = self._tools[idx]
            results.append(
                ToolMatch(
                    name=tool["name"],
                    description=tool.get("description", ""),
                    schema=tool,
                    score=score,
                )
            )

        # 如果 BM25 没匹配到足够结果，补充默认工具
        if len(results) < min(top_k, len(self._tools)):
            seen_names = {r.name for r in results}
            for tool in self._tools:
                if tool["name"] not in seen_names and len(results) < top_k:
                    results.append(
                        ToolMatch(
                            name=tool["name"],
                            description=tool.get("description", ""),
                            schema=tool,
                            score=0.0,
                        )
                    )
        return results

    def get_all_schemas(self) -> list[dict[str, Any]]:
        """Return all registered tool schemas (for comparison with Tool RAG)."""
        return list(self._tools)

    @staticmethod
    def _tokenize(text: str) -> list[str]:
        text = text.lower()
        text = re.sub(r"([a-z])([A-Z])", r"\1 \2", text)
        text = text.replace("_", " ").replace(".", " ").replace("/", " ")
        return [t for t in re.findall(r"[a-z0-9]+", text) if len(t) > 1]
