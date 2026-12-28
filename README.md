# TraceFix — Python 排障与补丁验证工具

TraceFix 是一个面向 Python 异常堆栈（Traceback）与 Issue 排障场景的**单机 Agent 运行时与补丁验证工具原型**，覆盖「异常解析 → 代码检索 → 局部补丁生成 → 隔离 Docker 沙箱验证 → 反思/熔断 → 断点快照恢复」完整闭环。

---

## 核心架构

```text
Client (HTTP / SSE)
  └─▶ FastAPI 异步网关 (uvicorn + asyncio)
        ├─ 接入与安全：Bearer Token 鉴权 / 仓库根目录白名单 / Git HEAD 与干净工作区校验 / Redis Lua 滑动窗口限流 (429)
        ├─ 流式与止损：独立 Producer 协程 + asyncio.Queue + 200ms 客户端断连 cancel() 止损 / 上游截断 (finish_reason=length) 拦截
        ├─ 可观测性：/api/v1/health/ready 依赖探针 (PG + Redis + Docker) / Prometheus /metrics / JSON 结构化日志
        ├─ 5 节点确定性状态机 (Parse → Search → Patch → Sandbox Test → Reflect / Circuit Break)
        │    ├─ 代码检索：按任务独立建索引（Python AST 函数/类级切块 + BM25 + 向量 RRF）+ Git 变更感知 + 失败反思触发二次检索
        │    ├─ 状态与记忆：PostgreSQL JSONB Checkpoint 断点续跑（绑定原版本快照 + 任务级互斥锁）+ 按用户/仓库隔离的 Episodic Memory
        │    └─ 防注入护栏：入库与入模前密钥脱敏 + <untrusted_code> / <untrusted_traceback> XML 隔离
        └─ 隔离沙箱层：Docker 容器预热池 (asyncio.Queue 背压 + 10s 超时 503 + 禁网 / 非 root / cap_drop=ALL / 脏容器销毁重建)
```

---

## 可独立复验的端到端示例（`django__django-14855`）

通过真实接口 `POST /api/v1/agent/run` 在固定基线提交（纯净 `base_commit`，不含官方验收测试）上生成可审阅 `unified diff`，并在独立验收工作区执行「基线红 → 应用补丁目标绿 → 回归全绿」验证（完整记录见 [`eval/demo_14855_record.md`](eval/demo_14855_record.md)）：

- **固定提交**：`django/django @ 475cffd1d64c690cdad16ede4d5e81985738ceb4`
- **基线验证（未打补丁）**：`admin_views.tests.ReadonlyTest.test_readonly_foreignkey_links_custom_admin_site` 失败（`exit_code=1`）
- **API 返回纯净 Diff**：为 `django/contrib/admin/helpers.py` 中的 `reverse(...)` 补全 `current_app=self.model_admin.admin_site.name`
- **独立工作区验收**：`git apply` 成功，目标用例通过（`Ran 1 test in 0.072s — OK`），`159` 项 `PASS_TO_PASS` 回归全部通过

---

## 评测与覆盖边界

### 1. SWE-bench Lite 固定 25 题独立盲测（[`eval/swebench_report.md`](eval/swebench_report.md)）
- **盲测隔离**：拆分为 `agent_workdir`（纯净 `base_commit`，不接触 `test_patch`）与 `eval_workdir`（独立验收工作区）；严格校验 `Ran >= 1`（禁止 0 用例或 mock 计入通过）。
- **固定 25 题总分母结果**（`django/django` 子集，`real_api`）：
  - 通过 held-out `FAIL_TO_PASS`：**3 / 25（12.0%）**
    - `django__django-14382`（iter=1 生成并直接通过，回归已执行并通过）
    - `django__django-14855`（iter=2 重复补丁熔断后复用上轮候选通过，回归已执行并通过）
    - `django__django-14672`（iter=2 重复补丁熔断后复用上轮候选通过，官方 `PASS_TO_PASS` 为空未执行回归）
  - 环境依赖差异（基线阶段直接拦截、`iter=0`）：**7 / 25**（`ENV_DEPENDENCY_GAP`）
  - 未通过 held-out 验收：**15 / 25**（`VERIFICATION_FAILED`）

### 2. 自建 12 题混合故障集（[`eval/report.md`](eval/report.md)）
- 首轮 **Pass@1 = 7 / 12（58.33%）**；三轮内累计 **10 / 12（83.33%）**。

---

## 目录结构

```text
TraceFix/
├── app/
│   ├── main.py                 # FastAPI 入口、lifespan、非开发模式启动校验、/metrics
│   ├── api/routes.py           # /diagnose/stream, /agent/run, /resume, /checkpoints, /health/ready
│   ├── core/                   # 配置、PostgreSQL/Redis 客户端、Tracer、JSON 日志与 Prometheus 指标
│   ├── gateway/                # LLM 流式网关（截断/重试保护）、SSE 200ms 断连守卫
│   ├── sandbox/                # Docker 预热池（脏容器销毁重建）与沙箱执行器（严格测试结果解析）
│   ├── mcp_servers/            # Git 变更工具与按任务隔离的 AST+BM25+向量代码检索
│   └── agent/                  # 5 节点状态机、JSONB Checkpoint、ToolRouter、Guardrail、Episodic Memory
├── eval/                       # SWE-bench 盲测运行器、14855 真接口验收脚本、自建基准与消融脚本
├── sandbox/Dockerfile.python   # 非 root 隔离沙箱镜像
├── loadtest/                   # Locust 并发压测脚本
└── tests/                      # 单元与回归测试套件
```

---

## 快速开始

### 1. 环境初始化（Python 3.12 + `uv`）

```bash
git clone <your-repo-url>
cd TraceFix
cp .env.example .env
uv sync --extra dev
```

### 2. 模式 A：零依赖内存模式（本地快速体验与跑测试）

默认 `DEV_IN_MEMORY_MODE=true`，无需 Docker / PostgreSQL / Redis 即可启动：

```bash
uv run uvicorn app.main:app --reload --port 8000
```

运行自动化测试套件：

```bash
LLM_API_KEY="" DEV_IN_MEMORY_MODE=true uv run pytest -q
```

### 3. 模式 B：完整基础设施模式（Docker + PostgreSQL + Redis）

1. 构建隔离沙箱镜像并启动 PostgreSQL 与 Redis：
   ```bash
   docker build -t tracefix-sandbox:latest -f sandbox/Dockerfile.python .
   docker compose up -d
   ```
2. 在 `.env` 中配置真实 `LLM_API_KEY`、`DEV_IN_MEMORY_MODE=false`，并设置必填安全边界：
   ```env
   DEV_IN_MEMORY_MODE=false
   API_AUTH_TOKENS=dev_token_01:alice
   ALLOWED_REPO_ROOTS=/path/to/authorized/repos
   ```
3. 启动服务并检查就绪探针与指标：
   ```bash
   uv run uvicorn app.main:app --host 0.0.0.0 --port 8000
   curl -i http://localhost:8000/api/v1/health/ready
   curl http://localhost:8000/metrics
   ```

---

## 已知边界（单机原型定位）

- 当前为单机运行时原型，进程内 `SandboxPool`、本地指标计数与任务互斥锁未外部化到分布式 Worker / K8s 集群；
- MCP 工具当前实际注册 5 个核心排障工具（3 个 Git 工具 + 2 个代码检索工具），`ToolRouter` 压缩实验仅用于合成 Schema 规模验证；
- 缺少数据库 Schema 版本迁移（如 Alembic）与企业 SSO 接入，暂不直接用于多租户生产环境。
