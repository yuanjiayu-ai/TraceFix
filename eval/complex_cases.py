"""Realistic multi-file, non-trivial Python bug cases with Git history for deep evaluation.

为什么需要这套 Complex Suite？
基础 8 题是单文件小函数 Bug，容易跑出 100% Pass@1；
真实企业仓库往往存在跨文件调用、浅拷贝污染、流式分包截断、状态机边界转换等难题。
这套用例专门用来测试 TraceFix 在真实复杂场景下的 Pass@1 与 Badcase 归因分析。
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True, slots=True)
class ComplexBugCase:
    case_id: str
    category: str
    files: dict[str, str]
    test_files: dict[str, str]
    git_commits: list[tuple[str, dict[str, str]]] = field(default_factory=list)
    traceback_text: str = ""


COMPLEX_BUG_CASES: list[ComplexBugCase] = [
    ComplexBugCase(
        case_id="cx_01_cross_file_auth_refactor",
        category="CrossFileRefactor",
        files={
            "pkg/__init__.py": "",
            "pkg/config.py": "TOKEN_PREFIX = 'Bearer '\n",
            "pkg/auth.py": (
                "def extract_bearer_token(headers: dict[str, str]) -> str | None:\n"
                "    raw = headers['Authorization']\n"
                "    return raw.split('Bearer ')[1].strip()\n"
            ),
            "pkg/client.py": (
                "from pkg.auth import extract_bearer_token\n\n"
                "def build_auth_context(headers: dict[str, str]) -> dict[str, str]:\n"
                "    token = extract_bearer_token(headers)\n"
                "    if token is None:\n"
                "        return {'authenticated': 'false'}\n"
                "    return {'authenticated': 'true', 'prefix': token[:4]}\n"
            ),
        },
        test_files={
            "tests/__init__.py": "",
            "tests/test_client.py": (
                "from pkg.client import build_auth_context\n\n"
                "def test_lowercase_header():\n"
                "    assert build_auth_context({'authorization': 'Bearer abcd1234'}) == {'authenticated': 'true', 'prefix': 'abcd'}\n\n"
                "def test_missing_header():\n"
                "    assert build_auth_context({}) == {'authenticated': 'false'}\n\n"
                "def test_non_bearer():\n"
                "    assert build_auth_context({'Authorization': 'Basic xyz'}) == {'authenticated': 'false'}\n"
            ),
        },
        traceback_text=(
            "Traceback (most recent call last):\n"
            '  File "tests/test_client.py", line 4, in test_lowercase_header\n'
            "    assert build_auth_context({'authorization': 'Bearer abcd1234'}) ...\n"
            '  File "pkg/client.py", line 4, in build_auth_context\n'
            "    token = extract_bearer_token(headers)\n"
            '  File "pkg/auth.py", line 2, in extract_bearer_token\n'
            "    raw = headers['Authorization']\n"
            "KeyError: 'Authorization'"
        ),
    ),
    ComplexBugCase(
        case_id="cx_02_sse_chunk_boundary_split",
        category="StreamingProtocol",
        files={
            "sse_pkg/__init__.py": "",
            "sse_pkg/parser.py": (
                "def parse_sse_chunks(raw_chunks: list[str]) -> list[str]:\n"
                "    events = []\n"
                "    for chunk in raw_chunks:\n"
                "        for line in chunk.splitlines():\n"
                "            if line.startswith('data: '):\n"
                "                events.append(line[6:].strip())\n"
                "    return events\n"
            ),
        },
        test_files={
            "tests/__init__.py": "",
            "tests/test_sse_parser.py": (
                "from sse_pkg.parser import parse_sse_chunks\n\n"
                "def test_split_across_tcp_packets():\n"
                "    # 模拟 TCP 分包把一行 'data: hello world' 从中间劈开\n"
                "    chunks = ['data: hel', 'lo world\\n\\ndata: second\\n\\n']\n"
                "    assert parse_sse_chunks(chunks) == ['hello world', 'second']\n"
            ),
        },
        traceback_text=(
            "Traceback (most recent call last):\n"
            '  File "tests/test_sse_parser.py", line 6, in test_split_across_tcp_packets\n'
            "    assert parse_sse_chunks(chunks) == ['hello world', 'second']\n"
            "AssertionError: assert ['hel', 'second'] == ['hello world', 'second']"
        ),
    ),
    ComplexBugCase(
        case_id="cx_03_deep_merge_mutation_leak",
        category="ShallowCopyMutation",
        files={
            "cfg_pkg/__init__.py": "",
            "cfg_pkg/merger.py": (
                "def merge_configs(base: dict, override: dict) -> dict:\n"
                "    result = base.copy()\n"
                "    for k, v in override.items():\n"
                "        if isinstance(v, dict) and isinstance(result.get(k), dict):\n"
                "            result[k].update(v)\n"
                "        else:\n"
                "            result[k] = v\n"
                "    return result\n"
            ),
        },
        test_files={
            "tests/__init__.py": "",
            "tests/test_merger.py": (
                "from cfg_pkg.merger import merge_configs\n\n"
                "def test_nested_merge_does_not_mutate_base():\n"
                "    base = {'db': {'host': 'localhost', 'port': 5432}}\n"
                "    override = {'db': {'port': 5433}}\n"
                "    merged = merge_configs(base, override)\n"
                "    assert merged['db']['port'] == 5433\n"
                "    assert base['db']['port'] == 5432  # 原字典绝不能被污染\n\n"
                "def test_deep_three_level_merge():\n"
                "    base = {'a': {'b': {'x': 1, 'y': 2}}}\n"
                "    override = {'a': {'b': {'y': 99}}}\n"
                "    merged = merge_configs(base, override)\n"
                "    assert merged == {'a': {'b': {'x': 1, 'y': 99}}}\n"
                "    assert base['a']['b']['y'] == 2\n"
            ),
        },
        traceback_text=(
            "Traceback (most recent call last):\n"
            '  File "tests/test_merger.py", line 8, in test_nested_merge_does_not_mutate_base\n'
            "    assert base['db']['port'] == 5432\n"
            "AssertionError: assert 5433 == 5432"
        ),
    ),
    ComplexBugCase(
        case_id="cx_04_circuit_breaker_half_open",
        category="StateMachine",
        files={
            "cb_pkg/__init__.py": "",
            "cb_pkg/breaker.py": (
                "class CircuitBreaker:\n"
                "    def __init__(self, failure_threshold: int = 2):\n"
                "        self.failure_threshold = failure_threshold\n"
                "        self.failures = 0\n"
                "        self.state = 'CLOSED'\n\n"
                "    def allow_request(self) -> bool:\n"
                "        return self.state == 'CLOSED'\n\n"
                "    def record_failure(self) -> None:\n"
                "        self.failures += 1\n"
                "        if self.failures >= self.failure_threshold:\n"
                "            self.state = 'OPEN'\n\n"
                "    def trip_half_open(self) -> None:\n"
                "        if self.state == 'OPEN':\n"
                "            self.state = 'HALF_OPEN'\n\n"
                "    def record_success(self) -> None:\n"
                "        self.failures = 0\n"
                "        self.state = 'CLOSED'\n"
            ),
        },
        test_files={
            "tests/__init__.py": "",
            "tests/test_breaker.py": (
                "from cb_pkg.breaker import CircuitBreaker\n\n"
                "def test_half_open_allows_probe_and_recovers():\n"
                "    cb = CircuitBreaker(failure_threshold=2)\n"
                "    cb.record_failure()\n"
                "    cb.record_failure()\n"
                "    assert cb.allow_request() is False\n"
                "    cb.trip_half_open()\n"
                "    assert cb.allow_request() is True\n"
                "    cb.record_success()\n"
                "    assert cb.state == 'CLOSED'\n"
            ),
        },
        traceback_text=(
            "Traceback (most recent call last):\n"
            '  File "tests/test_breaker.py", line 9, in test_half_open_allows_probe_and_recovers\n'
            "    assert cb.allow_request() is True\n"
            "AssertionError: assert False is True"
        ),
    ),
]
