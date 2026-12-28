"""Built-in reproducible Python bug benchmark cases for automated Agent evaluation.

设计思路（面试可直接讲）：
为什么不用纯主观打分，而是构建可执行的单元测试 Benchmark？
因为代码修复任务具有天然的客观真值（Ground Truth）：补丁打完后在沙箱里跑 pytest，
exit_code == 0 即 Pass，非 0 即 Fail（Pass@1）。
同时 benchmark_runner 也支持通过 --jsonl 加载外部 SWE-bench Lite 子集扩展到 30~50+ 题。
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class BugCase:
    """One reproducible debugging case with buggy code, tests, and traceback."""

    case_id: str
    category: str
    file_name: str
    test_file_name: str
    buggy_code: str
    test_code: str
    traceback_text: str


SAMPLE_BUG_CASES: list[BugCase] = [
    BugCase(
        case_id="case_01_missing_header_keyerror",
        category="KeyError",
        file_name="session.py",
        test_file_name="test_session.py",
        buggy_code=(
            "class SessionManager:\n"
            "    def __init__(self, headers=None):\n"
            "        self.headers = headers or {}\n\n"
            "    def get_auth_token(self):\n"
            "        return self.headers['authorization']\n"
        ),
        test_code=(
            "from session import SessionManager\n\n"
            "def test_get_auth_token_present():\n"
            "    mgr = SessionManager({'authorization': 'Bearer abc'})\n"
            "    assert mgr.get_auth_token() == 'Bearer abc'\n\n"
            "def test_get_auth_token_missing():\n"
            "    mgr = SessionManager({})\n"
            "    assert mgr.get_auth_token() is None\n"
        ),
        traceback_text=(
            "Traceback (most recent call last):\n"
            '  File "test_session.py", line 9, in test_get_auth_token_missing\n'
            "    assert mgr.get_auth_token() is None\n"
            '  File "session.py", line 6, in get_auth_token\n'
            "    return self.headers['authorization']\n"
            "KeyError: 'authorization'"
        ),
    ),
    BugCase(
        case_id="case_02_zero_division_avg",
        category="ZeroDivisionError",
        file_name="metrics.py",
        test_file_name="test_metrics.py",
        buggy_code=(
            "def average_latency(latencies: list[float]) -> float:\n"
            "    return sum(latencies) / len(latencies)\n"
        ),
        test_code=(
            "from metrics import average_latency\n\n"
            "def test_non_empty():\n"
            "    assert average_latency([10.0, 20.0]) == 15.0\n\n"
            "def test_empty():\n"
            "    assert average_latency([]) == 0.0\n"
        ),
        traceback_text=(
            "Traceback (most recent call last):\n"
            '  File "test_metrics.py", line 7, in test_empty\n'
            "    assert average_latency([]) == 0.0\n"
            '  File "metrics.py", line 2, in average_latency\n'
            "    return sum(latencies) / len(latencies)\n"
            "ZeroDivisionError: division by zero"
        ),
    ),
    BugCase(
        case_id="case_03_mutable_default_arg",
        category="StateLeak",
        file_name="collector.py",
        test_file_name="test_collector.py",
        buggy_code=(
            "def append_event(event: str, bucket: list[str] = []) -> list[str]:\n"
            "    bucket.append(event)\n"
            "    return bucket\n"
        ),
        test_code=(
            "from collector import append_event\n\n"
            "def test_isolated_default_buckets():\n"
            "    first = append_event('login')\n"
            "    second = append_event('logout')\n"
            "    assert first == ['login']\n"
            "    assert second == ['logout']\n"
        ),
        traceback_text=(
            "Traceback (most recent call last):\n"
            '  File "test_collector.py", line 7, in test_isolated_default_buckets\n'
            "    assert second == ['logout']\n"
            "AssertionError: assert ['login', 'logout'] == ['logout']"
        ),
    ),
    BugCase(
        case_id="case_04_pagination_off_by_one",
        category="OffByOne",
        file_name="pagination.py",
        test_file_name="test_pagination.py",
        buggy_code=(
            "def paginate(items: list, page: int, page_size: int) -> list:\n"
            "    if page < 1 or page_size < 1:\n"
            "        return []\n"
            "    start = page * page_size\n"
            "    return items[start : start + page_size]\n"
        ),
        test_code=(
            "from pagination import paginate\n\n"
            "def test_first_page():\n"
            "    assert paginate([1, 2, 3, 4, 5], page=1, page_size=2) == [1, 2]\n\n"
            "def test_second_page():\n"
            "    assert paginate([1, 2, 3, 4, 5], page=2, page_size=2) == [3, 4]\n"
        ),
        traceback_text=(
            "Traceback (most recent call last):\n"
            '  File "test_pagination.py", line 4, in test_first_page\n'
            "    assert paginate([1, 2, 3, 4, 5], page=1, page_size=2) == [1, 2]\n"
            "AssertionError: assert [3, 4] == [1, 2]"
        ),
    ),
    BugCase(
        case_id="case_05_none_attribute_error",
        category="AttributeError",
        file_name="user_profile.py",
        test_file_name="test_user_profile.py",
        buggy_code=(
            "def normalize_email(user: dict) -> str:\n"
            "    return user.get('email').strip().lower()\n"
        ),
        test_code=(
            "from user_profile import normalize_email\n\n"
            "def test_valid_email():\n"
            "    assert normalize_email({'email': '  Alice@SEU.edu.cn '}) == 'alice@seu.edu.cn'\n\n"
            "def test_missing_email():\n"
            "    assert normalize_email({}) == ''\n"
        ),
        traceback_text=(
            "Traceback (most recent call last):\n"
            '  File "test_user_profile.py", line 7, in test_missing_email\n'
            "    assert normalize_email({}) == ''\n"
            '  File "user_profile.py", line 2, in normalize_email\n'
            "    return user.get('email').strip().lower()\n"
            "AttributeError: 'NoneType' object has no attribute 'strip'"
        ),
    ),
    BugCase(
        case_id="case_06_json_parse_error",
        category="ValueError",
        file_name="payload.py",
        test_file_name="test_payload.py",
        buggy_code=(
            "import json\n\n"
            "def safe_parse_json(raw: str) -> dict:\n"
            "    data = json.loads(raw)\n"
            "    return data\n"
        ),
        test_code=(
            "from payload import safe_parse_json\n\n"
            "def test_valid_json():\n"
            "    assert safe_parse_json('{\"ok\": true}') == {'ok': True}\n\n"
            "def test_invalid_json_returns_empty_dict():\n"
            "    assert safe_parse_json('{broken json') == {}\n"
        ),
        traceback_text=(
            "Traceback (most recent call last):\n"
            '  File "test_payload.py", line 7, in test_invalid_json_returns_empty_dict\n'
            "    assert safe_parse_json('{broken json') == {}\n"
            '  File "payload.py", line 4, in safe_parse_json\n'
            "    data = json.loads(raw)\n"
            "json.decoder.JSONDecodeError: Expecting property name enclosed in double quotes"
        ),
    ),
    BugCase(
        case_id="case_07_rate_window_boundary",
        category="BoundaryLogic",
        file_name="window.py",
        test_file_name="test_window.py",
        buggy_code=(
            "def count_active(timestamps: list[int], now_ms: int, window_ms: int) -> int:\n"
            "    cutoff = now_ms - window_ms\n"
            "    return sum(1 for ts in timestamps if ts >= cutoff)\n"
        ),
        test_code=(
            "from window import count_active\n\n"
            "def test_exact_boundary_excluded():\n"
            "    # 窗口 (now - window, now]，刚好等于 cutoff 的旧请求应已过期\n"
            "    assert count_active([1000, 1500, 2000], now_ms=2000, window_ms=1000) == 2\n"
        ),
        traceback_text=(
            "Traceback (most recent call last):\n"
            '  File "test_window.py", line 5, in test_exact_boundary_excluded\n'
            "    assert count_active([1000, 1500, 2000], now_ms=2000, window_ms=1000) == 2\n"
            "AssertionError: assert 3 == 2"
        ),
    ),
    BugCase(
        case_id="case_08_lru_eviction_order",
        category="DataStructure",
        file_name="cache.py",
        test_file_name="test_cache.py",
        buggy_code=(
            "from collections import OrderedDict\n\n"
            "class SimpleLRU:\n"
            "    def __init__(self, capacity: int):\n"
            "        self.capacity = capacity\n"
            "        self.data = OrderedDict()\n\n"
            "    def get(self, key: str):\n"
            "        return self.data.get(key)\n\n"
            "    def put(self, key: str, value: str) -> None:\n"
            "        self.data[key] = value\n"
            "        if len(self.data) > self.capacity:\n"
            "            self.data.popitem(last=False)\n"
        ),
        test_code=(
            "from cache import SimpleLRU\n\n"
            "def test_lru_get_refreshes_recency():\n"
            "    c = SimpleLRU(capacity=2)\n"
            "    c.put('a', '1')\n"
            "    c.put('b', '2')\n"
            "    assert c.get('a') == '1'  # 'a' becomes most recently used\n"
            "    c.put('c', '3')           # should evict 'b', not 'a'\n"
            "    assert c.get('a') == '1'\n"
            "    assert c.get('b') is None\n"
        ),
        traceback_text=(
            "Traceback (most recent call last):\n"
            '  File "test_cache.py", line 9, in test_lru_get_refreshes_recency\n'
            "    assert c.get('a') == '1'\n"
            "AssertionError: assert None == '1'"
        ),
    ),
]
