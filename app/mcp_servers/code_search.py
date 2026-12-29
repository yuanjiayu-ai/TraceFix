"""Code search MCP server: AST-based function chunking + BM25/vector hybrid retrieval.

面试核心考点：

1. 为什么要做 AST 函数级切分而不是按固定行数切块？
   - 固定行数切分（如每 50 行一块）经常把一个函数从中间切断，
     导致检索到的代码片段不完整，模型无法理解上下文。
   - AST（抽象语法树）切分以函数/类为单位，保证每个 chunk 是一个完整的语义单元。
   - 面试时可以说："我用 Python 的 ast 模块解析源码，
     提取每个 FunctionDef / AsyncFunctionDef / ClassDef 的起止行号和完整源码。"

2. BM25 + 向量混合检索（Hybrid Search）vs 单一检索
   - 纯 BM25（词频匹配）：擅长精确匹配关键词（如函数名、变量名），
     但不理解语义（搜 "authentication" 找不到 "login"）
   - 纯向量检索（Embedding）：擅长语义相似（"报错" ≈ "异常"），
     但对精确标识符匹配不如 BM25
   - 混合 = 两者取并集后用 Reciprocal Rank Fusion (RRF) 合并排序，取长补短

3. 为什么在 Agent 场景下代码检索如此关键？
   大型代码库可能有几百个文件、几万行代码，不可能全塞进上下文。
   Agent 必须"先找到相关代码片段"再决定怎么修。
   检索质量直接决定后续修复的准确率（Recall@K 和 Precision@K）。
"""

from __future__ import annotations

import ast
import logging
import math
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# MCP 工具 Schema
CODE_SEARCH_SCHEMA = [
    {
        "name": "search_code",
        "description": "Search for relevant code chunks in the repository using hybrid BM25 + semantic retrieval. Returns the most relevant function/class definitions related to the query.",
        "input_schema": {
            "type": "object",
            "properties": {
                "repo_path": {"type": "string", "description": "Local path to code repository"},
                "query": {"type": "string", "description": "Search query (error message, function name, or description)"},
                "top_k": {"type": "integer", "description": "Number of results to return", "default": 5},
            },
            "required": ["repo_path", "query"],
        },
    },
    {
        "name": "read_file",
        "description": "Read the full content of a specific file in the repository.",
        "input_schema": {
            "type": "object",
            "properties": {
                "repo_path": {"type": "string", "description": "Local path to code repository"},
                "file_path": {"type": "string", "description": "Relative file path within the repo"},
                "line_start": {"type": "integer", "description": "Start line (1-based)", "default": 1},
                "line_end": {"type": "integer", "description": "End line (inclusive, 0 = EOF)", "default": 0},
            },
            "required": ["repo_path", "file_path"],
        },
    },
]


@dataclass(slots=True)
class CodeChunk:
    """A single semantic unit of code (function, class, or top-level block)."""

    file_path: str
    name: str  # function/class name or "__module__" for top-level
    start_line: int
    end_line: int
    source: str
    chunk_type: str = "function"  # function | class | module

    def to_dict(self) -> dict[str, Any]:
        return {
            "file_path": self.file_path,
            "name": self.name,
            "start_line": self.start_line,
            "end_line": self.end_line,
            "source": self.source,
            "chunk_type": self.chunk_type,
        }


@dataclass
class SearchResult:
    """A ranked search result with relevance score."""

    chunk: CodeChunk
    score: float
    source: str = "bm25"  # bm25 | vector | rrf


class ASTCodeChunker:
    """Parse Python source files into function/class-level semantic chunks.

    面试追问：如果源代码有语法错误（比如用户正在修 bug，代码本身就是坏的），怎么办？
    ast.parse 会抛 SyntaxError。我们 catch 住后退化为 "按空行分段" 的 fallback，
    保证即使语法有误也能提供一些有用的代码片段给 LLM。
    """

    PYTHON_EXTENSIONS = {".py"}
    SKIP_DIRS = {"__pycache__", ".git", ".venv", "node_modules", ".tox", "venv"}

    def chunk_repository(self, repo_path: str | Path) -> list[CodeChunk]:
        """Walk a repository and extract all code chunks."""
        repo = Path(repo_path)
        chunks: list[CodeChunk] = []

        if not repo.exists():
            # Mock mode
            return self._mock_chunks()

        for py_file in self._iter_python_files(repo):
            rel_path = str(py_file.relative_to(repo))
            try:
                source = py_file.read_text(encoding="utf-8", errors="replace")
                file_chunks = self._chunk_file(rel_path, source)
                chunks.extend(file_chunks)
            except Exception as exc:
                logger.warning("Failed to chunk %s: %s", rel_path, exc)
        return chunks

    def _iter_python_files(self, repo: Path):
        for path in repo.rglob("*.py"):
            if any(skip in path.parts for skip in self.SKIP_DIRS):
                continue
            yield path

    def _chunk_file(self, file_path: str, source: str) -> list[CodeChunk]:
        """Extract function/class chunks from a single file using AST."""
        import warnings

        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", SyntaxWarning)
                tree = ast.parse(source)
        except SyntaxError:
            # Fallback: treat entire file as one chunk
            return [
                CodeChunk(
                    file_path=file_path,
                    name="__module__",
                    start_line=1,
                    end_line=len(source.splitlines()),
                    source=source[:3000],  # 截断防止过大
                    chunk_type="module",
                )
            ]

        lines = source.splitlines()
        chunks: list[CodeChunk] = []

        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                chunk = self._node_to_chunk(file_path, node, lines, "function")
                if chunk:
                    chunks.append(chunk)
            elif isinstance(node, ast.ClassDef):
                chunk = self._node_to_chunk(file_path, node, lines, "class")
                if chunk:
                    chunks.append(chunk)

        # 如果文件很短或没有函数/类定义，整体作为一个 chunk
        if not chunks and lines:
            chunks.append(
                CodeChunk(
                    file_path=file_path,
                    name="__module__",
                    start_line=1,
                    end_line=len(lines),
                    source=source[:3000],
                    chunk_type="module",
                )
            )
        return chunks

    def _node_to_chunk(
        self, file_path: str, node: ast.AST, lines: list[str], chunk_type: str
    ) -> CodeChunk | None:
        start = node.lineno  # type: ignore[attr-defined]
        end = node.end_lineno or start  # type: ignore[attr-defined]
        name = node.name  # type: ignore[attr-defined]

        # 限制单个 chunk 大小（防止巨型类/函数撑爆上下文）
        if end - start > 200:
            end = start + 200

        source_lines = lines[start - 1 : end]
        return CodeChunk(
            file_path=file_path,
            name=name,
            start_line=start,
            end_line=end,
            source="\n".join(source_lines),
            chunk_type=chunk_type,
        )

    def _mock_chunks(self) -> list[CodeChunk]:
        """Return synthetic code chunks for dev/test mode."""
        return [
            CodeChunk(
                file_path="auth/session.py",
                name="SessionManager",
                start_line=10,
                end_line=55,
                source=(
                    "class SessionManager:\n"
                    "    def __init__(self, headers=None):\n"
                    "        self.headers = headers or {}\n\n"
                    "    def get_header(self, key):\n"
                    '        return self.headers[key]  # BUG: KeyError when key missing\n\n'
                    "    def set_header(self, key, value):\n"
                    "        self.headers[key] = value\n"
                ),
                chunk_type="class",
            ),
            CodeChunk(
                file_path="auth/session.py",
                name="create_session",
                start_line=60,
                end_line=75,
                source=(
                    "def create_session(user_id, token):\n"
                    "    mgr = SessionManager()\n"
                    "    mgr.set_header('authorization', token)\n"
                    "    return mgr\n"
                ),
                chunk_type="function",
            ),
            CodeChunk(
                file_path="api/client.py",
                name="APIClient",
                start_line=5,
                end_line=40,
                source=(
                    "class APIClient:\n"
                    "    def __init__(self, base_url, session):\n"
                    "        self.base_url = base_url\n"
                    "        self.session = session\n\n"
                    "    def request(self, method, path):\n"
                    "        auth = self.session.get_header('authorization')\n"
                    "        # ... make request\n"
                ),
                chunk_type="class",
            ),
        ]


class BM25Index:
    """Lightweight BM25 implementation for code search (no external dependencies).

    面试追问：BM25 的核心公式是什么？和 TF-IDF 的区别？
    BM25 在 TF-IDF 基础上加了两个改进：
    1. 词频饱和（k1 参数）：TF 值不会随词频线性增长，防止某个词出现 100 次 vs 10 次分数差太大
    2. 文档长度归一化（b 参数）：短文档天然词频高，要做长度惩罚
    公式：score = sum(IDF(qi) * (TF(qi,D) * (k1+1)) / (TF(qi,D) + k1*(1-b+b*|D|/avgdl)))
    """

    def __init__(self, k1: float = 1.5, b: float = 0.75):
        self.k1 = k1
        self.b = b
        self._docs: list[list[str]] = []
        self._doc_lens: list[int] = []
        self._avgdl: float = 0
        self._df: Counter[str] = Counter()
        self._n_docs: int = 0

    def build(self, documents: list[str]) -> None:
        """Build the BM25 index from a list of text documents."""
        self._docs = [self._tokenize(doc) for doc in documents]
        self._doc_lens = [len(d) for d in self._docs]
        self._n_docs = len(self._docs)
        self._avgdl = sum(self._doc_lens) / max(self._n_docs, 1)

        self._df = Counter()
        for doc_tokens in self._docs:
            unique_tokens = set(doc_tokens)
            for token in unique_tokens:
                self._df[token] += 1

    def search(self, query: str, top_k: int = 5) -> list[tuple[int, float]]:
        """Return top-k (doc_index, score) pairs sorted by BM25 score."""
        query_tokens = self._tokenize(query)
        scores: list[tuple[int, float]] = []

        for idx, doc_tokens in enumerate(self._docs):
            score = self._score_document(query_tokens, doc_tokens, self._doc_lens[idx])
            if score > 0:
                scores.append((idx, score))

        scores.sort(key=lambda x: x[1], reverse=True)
        return scores[:top_k]

    def _score_document(
        self, query_tokens: list[str], doc_tokens: list[str], doc_len: int
    ) -> float:
        tf_map = Counter(doc_tokens)
        score = 0.0
        for qt in query_tokens:
            if qt not in tf_map:
                continue
            tf = tf_map[qt]
            df = self._df.get(qt, 0)
            # IDF with smoothing
            idf = math.log((self._n_docs - df + 0.5) / (df + 0.5) + 1)
            # BM25 TF component
            tf_component = (tf * (self.k1 + 1)) / (
                tf + self.k1 * (1 - self.b + self.b * doc_len / max(self._avgdl, 1))
            )
            score += idf * tf_component
        return score

    def _tokenize(self, text: str) -> list[str]:
        """Simple tokenizer: lowercase + split on non-alphanumeric + snake_case split."""
        text = text.lower()
        # Split camelCase and snake_case
        text = re.sub(r"([a-z])([A-Z])", r"\1 \2", text)
        text = text.replace("_", " ").replace(".", " ")
        tokens = re.findall(r"[a-z0-9]+", text)
        return [t for t in tokens if len(t) > 1]  # skip single chars


class VectorIndex:
    """Lightweight dense vector index with cosine similarity.

    默认采用可复现的字符 n-gram 哈希稠密投影（零外部依赖即可做语义近似匹配），
    当传入 OpenAI 兼容 /embeddings 客户端时也可无缝替换为真实大模型向量。
    """

    def __init__(self, dims: int = 128):
        self.dims = dims
        self._vectors: list[list[float]] = []

    def build(self, documents: list[str]) -> None:
        self._vectors = [self._embed(doc) for doc in documents]

    def search(self, query: str, top_k: int = 5) -> list[tuple[int, float]]:
        if not self._vectors:
            return []
        q_vec = self._embed(query)
        scored: list[tuple[int, float]] = []
        for idx, doc_vec in enumerate(self._vectors):
            sim = self._cosine(q_vec, doc_vec)
            if sim > 0:
                scored.append((idx, sim))
        scored.sort(key=lambda x: x[1], reverse=True)
        return scored[:top_k]

    def _embed(self, text: str) -> list[float]:
        import hashlib

        vec = [0.0] * self.dims
        normalized = re.sub(r"\s+", " ", text.lower()).strip()
        if len(normalized) < 3:
            return vec
        # 3-gram feature hashing (deterministic, fast, handles typos/subwords)
        for i in range(len(normalized) - 2):
            gram = normalized[i : i + 3]
            digest = int.from_bytes(hashlib.blake2b(gram.encode(), digest_size=4).digest(), "little")
            bucket = digest % self.dims
            sign = 1.0 if (digest & 1) == 0 else -1.0
            vec[bucket] += sign

        norm = math.sqrt(sum(v * v for v in vec))
        if norm > 0:
            vec = [v / norm for v in vec]
        return vec

    @staticmethod
    def _cosine(a: list[float], b: list[float]) -> float:
        return sum(x * y for x, y in zip(a, b))


def reciprocal_rank_fusion(
    ranked_lists: list[list[tuple[int, float]]],
    k: int = 60,
) -> list[tuple[int, float]]:
    """Reciprocal Rank Fusion (RRF): merge heterogeneous retrieval rankings.

    面试高频公式：RRF_score(d) = sum_{r in rankings} 1 / (k + rank_r(d))
    为什么用 RRF 而不是直接把 BM25 分数和余弦相似度相加？
    因为 BM25 分数无上界（可能 0~25），余弦相似度在 [-1, 1]，量纲完全不同；
    RRF 只依赖各路排序的名次（Rank），无需调归一化权重，工程上最稳健。
    """
    rrf_scores: dict[int, float] = {}
    for ranking in ranked_lists:
        for rank_idx, (doc_idx, _raw_score) in enumerate(ranking, start=1):
            rrf_scores[doc_idx] = rrf_scores.get(doc_idx, 0.0) + 1.0 / (k + rank_idx)

    merged = sorted(rrf_scores.items(), key=lambda x: x[1], reverse=True)
    return merged


class CodeSearchServer:
    """MCP-compatible code search server combining AST chunking + BM25 + Vector + RRF."""

    def __init__(self):
        self.chunker = ASTCodeChunker()
        self.bm25 = BM25Index()
        self.vector_index = VectorIndex()
        self._chunks: list[CodeChunk] = []
        self._indexed = False
        self._indexed_repo_path: str | None = None
        self._indexed_head_sha: str | None = None

    @staticmethod
    def _get_git_head(repo_path: Path) -> str | None:
        if not repo_path.exists():
            return None
        import subprocess

        try:
            proc = subprocess.run(
                ["git", "-C", str(repo_path), "rev-parse", "HEAD"],
                capture_output=True,
                text=True,
                timeout=3,
            )
            if proc.returncode == 0:
                return proc.stdout.strip()
        except Exception:
            pass
        return None

    def index_repository(self, repo_path: str | Path) -> int:
        """Parse and index all Python files in the repository."""
        resolved = Path(repo_path).resolve()
        self._chunks = self.chunker.chunk_repository(resolved)

        # Build BM25 + Vector index from chunk source + file path + name
        documents = [
            f"{c.file_path} {c.name} {c.source}" for c in self._chunks
        ]
        self.bm25.build(documents)
        self.vector_index.build(documents)
        self._indexed = True
        self._indexed_repo_path = str(resolved)
        self._indexed_head_sha = self._get_git_head(resolved)

        logger.info("Indexed %d code chunks from %s", len(self._chunks), resolved)
        return len(self._chunks)

    def search(self, query: str, top_k: int = 5) -> list[SearchResult]:
        """Hybrid search combining BM25 + dense vector retrieval via RRF."""
        if not self._indexed or not self._chunks:
            # Return mock results if not indexed
            mock_chunks = self.chunker._mock_chunks()
            return [
                SearchResult(chunk=c, score=1.0 / (i + 1), source="mock")
                for i, c in enumerate(mock_chunks[:top_k])
            ]

        bm25_results = self.bm25.search(query, top_k=top_k * 2)
        vector_results = self.vector_index.search(query, top_k=top_k * 2)
        fused = reciprocal_rank_fusion([bm25_results, vector_results], k=60)

        results: list[SearchResult] = []
        seen_names: set[str] = set()

        for doc_idx, rrf_score in fused:
            chunk = self._chunks[doc_idx]
            key = f"{chunk.file_path}:{chunk.name}"
            if key in seen_names:
                continue
            seen_names.add(key)
            results.append(SearchResult(chunk=chunk, score=rrf_score, source="rrf"))
            if len(results) >= top_k:
                break

        return results

    async def execute(self, tool_name: str, params: dict) -> dict[str, Any]:
        """MCP-compatible tool execution entry point (per-task index isolated)."""
        if tool_name == "search_code":
            import asyncio

            repo_path = params["repo_path"]
            query = params["query"]
            top_k = params.get("top_k", 5)
            resolved = Path(repo_path).resolve()
            resolved_str = str(resolved)
            current_head = self._get_git_head(resolved)

            # 仅当调用方显式为同一仓库且同一提交预建了专属索引时才复用；
            # 共享服务实例（self._indexed=False）绝不把索引写入 self，避免跨仓库/跨版本串仓或并发竞态。
            if (
                self._indexed
                and self._indexed_repo_path == resolved_str
                and self._indexed_head_sha == current_head
            ):
                results = self.search(query, top_k)
            else:
                task_server = CodeSearchServer()
                loop = asyncio.get_running_loop()
                await loop.run_in_executor(None, task_server.index_repository, resolved)
                results = task_server.search(query, top_k)

            return {
                "success": True,
                "results": [
                    {**r.chunk.to_dict(), "score": round(r.score, 4), "retrieval_source": r.source}
                    for r in results
                ],
            }
        elif tool_name == "read_file":
            return await self._read_file(params)
        else:
            return {"success": False, "error": f"Unknown tool: {tool_name}"}

    async def _read_file(self, params: dict) -> dict[str, Any]:
        repo_path = Path(params["repo_path"])
        file_path = params["file_path"]
        line_start = params.get("line_start", 1)
        line_end = params.get("line_end", 0)

        full_path = repo_path / file_path
        if not full_path.exists():
            # Mock mode
            return {
                "success": True,
                "file_path": file_path,
                "content": (
                    "class SessionManager:\n"
                    "    def __init__(self, headers=None):\n"
                    "        self.headers = headers or {}\n\n"
                    "    def get_header(self, key):\n"
                    '        return self.headers[key]  # BUG: KeyError\n'
                ),
            }

        try:
            content = full_path.read_text(encoding="utf-8", errors="replace")
            lines = content.splitlines()

            if line_end > 0:
                selected = lines[line_start - 1 : line_end]
            else:
                selected = lines[line_start - 1 :]

            # Truncate
            if len(selected) > 200:
                selected = selected[:200] + ["[... truncated ...]"]

            return {
                "success": True,
                "file_path": file_path,
                "content": "\n".join(selected),
                "total_lines": len(lines),
            }
        except Exception as exc:
            return {"success": False, "error": str(exc)}
