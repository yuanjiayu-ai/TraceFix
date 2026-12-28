#!/usr/bin/env bash
set -euo pipefail

PORT="${PORT:-8000}"
BASE_URL="http://localhost:${PORT}/api/v1"
DEMO_REPO="/tmp/tracefix_demo_repo"

setup_demo_repo() {
  rm -rf "${DEMO_REPO}"
  mkdir -p "${DEMO_REPO}/app_svc" "${DEMO_REPO}/tests"
  cd "${DEMO_REPO}"
  git init -q
  git config user.name "TraceFix Demo"
  git config user.email "demo@tracefix.local"

  cat > app_svc/__init__.py <<'EOF'
"""Sample multi-module microservice for TraceFix live demo."""
EOF

  cat > app_svc/config.py <<'EOF'
DEFAULT_TIMEOUT_SEC = 10.0
MAX_RETRIES = 3
SERVICE_NAME = "gateway-auth-svc"
EOF

  cat > app_svc/rate_limiter.py <<'EOF'
class TokenBucket:
    def __init__(self, capacity: int):
        self.capacity = capacity
        self.tokens = capacity

    def consume(self, count: int = 1) -> bool:
        if self.tokens >= count:
            self.tokens -= count
            return True
        return False
EOF

  cat > app_svc/auth.py <<'EOF'
def extract_bearer_token(headers: dict[str, str]) -> str | None:
    raw = headers.get("Authorization") or headers.get("authorization")
    if not raw:
        return None
    parts = raw.split(" ", 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1].strip()
    return None
EOF

  cat > app_svc/client.py <<'EOF'
from app_svc.auth import extract_bearer_token
from app_svc.config import DEFAULT_TIMEOUT_SEC

class APIClient:
    def __init__(self, base_url: str):
        self.base_url = base_url.rstrip("/")
        self.timeout = DEFAULT_TIMEOUT_SEC

    def build_auth_context(self, headers: dict[str, str]) -> dict[str, str]:
        token = extract_bearer_token(headers)
        if token is None:
            return {"authenticated": "false", "token_prefix": ""}
        return {"authenticated": "true", "token_prefix": token[:6]}
EOF

  cat > tests/test_rate_limiter.py <<'EOF'
from app_svc.rate_limiter import TokenBucket

def test_token_bucket_consume():
    bucket = TokenBucket(capacity=2)
    assert bucket.consume() is True
    assert bucket.consume() is True
    assert bucket.consume() is False
EOF

  cat > tests/test_client.py <<'EOF'
from app_svc.client import APIClient

def test_build_auth_context_valid_bearer():
    client = APIClient("https://api.example.com")
    ctx = client.build_auth_context({"authorization": "Bearer abcdef123456"})
    assert ctx["authenticated"] == "true"
    assert ctx["token_prefix"] == "abcdef"

def test_build_auth_context_missing_header():
    client = APIClient("https://api.example.com")
    ctx = client.build_auth_context({})
    assert ctx["authenticated"] == "false"

def test_build_auth_context_malformed_header():
    client = APIClient("https://api.example.com")
    ctx = client.build_auth_context({"Authorization": "Basic xyz"})
    assert ctx["authenticated"] == "false"
EOF

  git add .
  git commit -q -m "feat: initial multi-module auth, rate_limiter and api client"

  # Commit 2: add helper method
  cat >> app_svc/rate_limiter.py <<'EOF'

    def refill(self) -> None:
        self.tokens = self.capacity
EOF
  git add app_svc/rate_limiter.py
  git commit -q -m "feat: add refill method to TokenBucket"

  # Commit 3: 模拟同事昨晚重构引入跨文件 Bug（去掉空值判断并硬切 split，导致缺 Header 或非 Bearer 时崩掉）
  cat > app_svc/auth.py <<'EOF'
def extract_bearer_token(headers: dict[str, str]) -> str | None:
    # Bug introduced in refactor: assumes Authorization always exists and has Bearer prefix
    raw = headers["Authorization"]
    return raw.split("Bearer ")[1].strip()
EOF
  git add app_svc/auth.py
  git commit -q -m "refactor: simplify extract_bearer_token in auth.py"
}

case "${1:-}" in
  run)
    setup_demo_repo
    echo ">>> Multi-module repo prepared at ${DEMO_REPO} (3 commits, cross-file bug in app_svc/auth.py)"
    echo ">>> Calling POST ${BASE_URL}/agent/run (SSE streaming)..."
    curl -i -N -X POST "${BASE_URL}/agent/run" \
      -H "Content-Type: application/json" \
      -H "X-User-Id: interview-demo" \
      -d "{
        \"repo_url\": \"https://github.com/example/gateway-auth-svc\",
        \"repo_local_path\": \"${DEMO_REPO}\",
        \"traceback_text\": \"Traceback (most recent call last):\\n  File \\\"tests/test_client.py\\\", line 6, in test_build_auth_context_valid_bearer\\n    ctx = client.build_auth_context({\\\"authorization\\\": \\\"Bearer abcdef123456\\\"})\\n  File \\\"app_svc/client.py\\\", line 10, in build_auth_context\\n    token = extract_bearer_token(headers)\\n  File \\\"app_svc/auth.py\\\", line 3, in extract_bearer_token\\n    raw = headers[\\\"Authorization\\\"]\\nKeyError: 'Authorization'\",
        \"max_iterations\": 3
      }"
    ;;
  abort)
    echo ">>> Streaming from ${BASE_URL}/diagnose/stream"
    echo ">>> Tip: Press Ctrl+C after 1-2 chunks to demo instant Disconnect Abort!"
    curl -i -N -X POST "${BASE_URL}/diagnose/stream" \
      -H "Content-Type: application/json" \
      -H "X-User-Id: interview-demo" \
      -d '{
        "repo_url": "https://github.com/psf/requests",
        "traceback_text": "Traceback (most recent call last):\n  File \"app_svc/client.py\", line 10, in build_auth_context\nKeyError: \"Authorization\""
      }'
    ;;
  check)
    TASK_ID="${2:-}"
    if [[ -z "${TASK_ID}" ]]; then
      echo "Usage: ./demo.sh check <task_id>"
      exit 1
    fi
    echo "=== Checkpoints ==="
    curl -s "${BASE_URL}/agent/tasks/${TASK_ID}/checkpoints" | python3 -m json.tool
    echo ""
    echo "=== Traces ==="
    curl -s "${BASE_URL}/traces/${TASK_ID}" | python3 -m json.tool
    ;;
  *)
    echo "TraceFix Interview Demo Script"
    echo "Usage:"
    echo "  ./demo.sh run              # 演示多模块跨文件排障 + 3段Git变更感知 + Docker沙箱跑全套pytest"
    echo "  ./demo.sh abort            # 演示 SSE 流式输出，中途按 Ctrl+C 展示秒级断连止损"
    echo "  ./demo.sh check <task_id>  # 查询 PostgreSQL 落库的 Checkpoint 与 Trace"
    exit 1
    ;;
esac
