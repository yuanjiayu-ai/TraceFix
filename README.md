# TraceFix — Python 排障与补丁验证工具

开发者拿到 Python 线上报错或 Issue 后，最耗时且最容易改坏原有功能的环节，是**定位代码、写出可审阅的补丁，并在隔离环境里确认故障已修且没有引入回归**。

TraceFix 是一个聚焦该链路的**单机排障与补丁验证工具原型**：给定固定代码版本和异常描述，系统完成代码检索、局部补丁生成、隔离 Docker 沙箱测试与失败反思，最终输出可直接 `git apply` 的纯净 diff，并支持第三方在独立工作区复验。

---

## 核心工程边界

- **什么才算修好**：必须满足「未打补丁前目标用例失败（基线红）→ 盲测区产出纯净 diff → 独立验收区目标用例实际执行且通过（`Ran >= 1`，禁止 0 用例与 mock 计分）→ 既有回归全绿」，并单独记录回归是否实际执行。
- **什么时候必须停**：客户端断连 200ms 内 `cancel()` 关底层连接；上游流式断流或 `finish_reason=length` 截断直接报错不进入验收；补丁哈希重复或达最大轮次强制熔断；沙箱排队超 10s 快失败返 `503`，超时或清理失败直接销毁并重建容器。
- **恢复如何锁定版本**：每步状态落盘 PostgreSQL `JSONB`；恢复接口禁止切换目录，实时校验 `git rev-parse HEAD` 与 `git status --porcelain`（提交漂移或存在未提交改动均返 `409`），并加任务级互斥锁防并发重复恢复。

---

## 可独立复验的正反案例

### 1. 成功正例：`django__django-14855`（真实 `/api/v1/agent/run` 端到端验证）
完整可审计记录见 [`eval/demo_14855_record.md`](eval/demo_14855_record.md)：
- **固定基线提交**：`django/django @ 475cffd1d64c690cdad16ede4d5e81985738ceb4`（纯净工作区，不含官方验收测试）
- **基线验证（未打补丁）**：`admin_views.tests.ReadonlyTest.test_readonly_foreignkey_links_custom_admin_site` 失败（`exit_code=1`）
- **API 返回补丁**：产出 541 字节纯净 unified diff，为 `django/contrib/admin/helpers.py` 中的 `reverse(...)` 补全 `current_app=self.model_admin.admin_site.name`
- **独立工作区验收**：`git apply` 成功，目标用例通过（`Ran 1 test in 0.072s — OK`），`159` 项 `PASS_TO_PASS` 回归全部通过

### 2. 失败反例：`django__django-14730`（抓出假阳性并如实报告失败）
- **误报排查**：早期评测脚本取 `test_patch` 首个修改文件作为测试目标，导致该题误跑无关模块并被 `exit_code == 0` 误判通过；
- **纠偏后结果**：修正为按官方 `FAIL_TO_PASS` 精确选测、禁止 0 用例通过，并拆分为纯净盲测工作区与独立验收工作区后，该题因报错仅来自测试断言、缺少源码堆栈帧，未能定位到目标模型校验方法，最终触发熔断如实报告失败（不伪造成功）。

---

## 评测与覆盖边界

- **SWE-bench Lite 固定 25 题独立盲测**（`django/django` 子集，`real_api`，详见 [`eval/swebench_report.md`](eval/swebench_report.md)）：
  - **独立盲测通过 held-out `FAIL_TO_PASS`**：**3 / 25（12.0%）**
    - `django__django-14382`：首轮生成并直接通过，回归已执行并通过
    - `django__django-14855`：第 2 轮重复补丁熔断后复用上轮候选通过，回归已执行并通过
    - `django__django-14672`：第 2 轮重复补丁熔断后复用上轮候选通过，官方 `PASS_TO_PASS` 为空未执行回归
  - **另列分类（保留 25 题总分母）**：环境依赖差异 **7 / 25**（基线阶段拦截、`iter=0`）；未通过 held-out 验收 **15 / 25**。
- **自建 12 题混合故障集**（[`eval/report.md`](eval/report.md)）：首轮 Pass@1 **7 / 12（58.33%）**，三轮累计 **10 / 12（83.33%）**。

---

## 系统架构与目录

```text
客户端 (HTTP / SSE)
  └─▶ FastAPI 异步网关（鉴权 / 白名单 / Git 快照校验 / Redis Lua 限流 / 200ms 断连止损 / 探针与指标）
        └─▶ 5 节点确定性状态机（解析 → 检索 → 补丁 → 沙箱测试 → 反思或熔断）
              ├─ 检索与记忆：按任务隔离的 AST + BM25 + 向量检索、Git 变更感知、按用户与仓库隔离的历史经验记忆
              ├─ 安全与恢复：入库/入模前密钥脱敏、XML 标签隔离、PostgreSQL JSONB 断点快照与任务互斥锁
              └─ 隔离执行层：Docker 预热沙箱池（禁网 / 非 root / cap_drop=ALL / 10s 超时 503 / 脏容器销毁重建）
```

| 目录 | 说明 |
|------|------|
| `app/main.py`、`app/api/routes.py` | 服务入口、非开发模式启动硬校验、流式/恢复接口、`/api/v1/health/ready` 与 `/metrics` |
| `app/gateway/` | LLM 流式网关（截断与半截重试拦截）、SSE 200ms 断连守卫 |
| `app/agent/` | 5 节点状态机、JSONB Checkpoint、防注入脱敏护栏、动态工具路由、隔离记忆 |
| `app/sandbox/` | Docker 预热容器池（脏容器销毁重建）与沙箱执行器（严格测试计数解析） |
| `app/mcp_servers/` | Git 变更查询工具与按任务独立建索引的 AST + BM25 + 向量代码检索 |
| `eval/` | SWE-bench 盲测双工作区脚本、`14855` 真接口验收脚本、自建评测与消融脚本 |
| `tests/` | 53 项单元与专项回归测试 |

---

## 快速开始与复验

### 1. 环境初始化（Python 3.12 + `uv`）

```bash
git clone https://github.com/yuanjiayu-ai/TraceFix.git
cd TraceFix
cp .env.example .env
uv sync --extra dev
```

### 2. 本地零依赖启动与全量回归测试

默认 `DEV_IN_MEMORY_MODE=true`，无需 Docker / PostgreSQL / Redis 即可体验和跑测试：

```bash
uv run uvicorn app.main:app --reload --port 8000
LLM_API_KEY="" DEV_IN_MEMORY_MODE=true uv run pytest -q
```

### 3. 完整基础设施启动（Docker + PostgreSQL + Redis）

```bash
# 构建非 root 沙箱镜像并启动数据库与缓存
docker build -t tracefix-sandbox:latest -f sandbox/Dockerfile.python .
docker compose up -d
```

在 `.env` 中配置真实 `LLM_API_KEY`、`DEV_IN_MEMORY_MODE=false`，并配置非开发模式必填安全项：

```env
DEV_IN_MEMORY_MODE=false
API_AUTH_TOKENS=dev_token_01:alice
ALLOWED_REPO_ROOTS=/path/to/authorized/repos
```

启动服务并验证就绪探针与指标：

```bash
uv run uvicorn app.main:app --host 0.0.0.0 --port 8000
curl -i http://localhost:8000/api/v1/health/ready
curl http://localhost:8000/metrics
```

### 4. 一键复验 `django__django-14855` 真接口闭环

```bash
uv run python -m eval.verify_14855_api
```

---

## 已知边界（单机原型）

- 当前为单机运行时原型，进程内沙箱池、本地指标计数与任务互斥锁尚未外部化到分布式 Worker / K8s 集群；
- MCP 工具当前实际注册 5 个核心排障工具（3 个 Git 工具 + 2 个代码检索工具），30 工具路由压缩仅用于合成 Schema 规模验证；
- 尚未接入数据库迁移工具（如 Alembic）与企业 SSO 身份中心，暂不直接用于多租户生产试点。
