# TraceFix

TraceFix 是一个面向 Python 仓库的排障与补丁验证工具。给它一个固定版本的 Git 仓库和一段报错堆栈或 Issue 描述，它会检索并读取相关源码、生成局部补丁，放进隔离的 Docker 容器里跑测试验证，最后返回一份可直接 `git apply` 的 diff 和测试结果。

项目目前是单机原型，重点验证「定位源码 → 生成局部补丁 → 隔离沙箱测试 → 失败反思或熔断 → 中断恢复 → 独立盲测验收」这条服务端链路。

---

## 一个真实运行示例

以 `django/django` 的真实 Issue [`django__django-14855`](eval/demo_14855_record.md) 为例。

固定仓库版本在 `475cffd1d64c690cdad16ede4d5e81985738ceb4`（不含官方验收测试），向 `POST /api/v1/agent/run` 提交 Issue 描述后，工具检索了仓库中的 36,227 个代码块，返回了如下补丁：

```diff
--- a/django/contrib/admin/helpers.py
+++ b/django/contrib/admin/helpers.py
@@ -209,7 +209,11 @@
             remote_field.model._meta.model_name,
         )
         try:
-            url = reverse(url_name, args=[quote(remote_obj.pk)])
+            url = reverse(
+            url_name,
+            args=[quote(remote_obj.pk)],
+            current_app=self.model_admin.admin_site.name,
+        )
             return format_html('<a href="{}">{}</a>', url, remote_obj)
         except NoReverseMatch:
             return str(remote_obj)
```

把这份 diff 拿到独立的验收工作区验证：
1. 未打补丁前，目标用例 `admin_views.tests.ReadonlyTest.test_readonly_foreignkey_links_custom_admin_site` 失败，退出码为 1。
2. 执行 `git apply` 后，同一条目标用例通过，耗时 0.072 秒。
3. 同一模块的 159 条原有回归用例全部通过。

---

## 工作流程与关键设计

一次完整的排障请求按以下流程执行：

1. **接入网关（FastAPI + Redis）**
   请求进来后先做身份校验、授权目录校验和 Redis Lua 滑动窗口限流。SSE 流式接口会每 200 毫秒检查客户端是否断开，断开后立即取消后台任务并关闭上游连接；如果上游大模型中途断流或因 `finish_reason=length` 截断，网关直接报错，不把半截输出送去生成补丁。
2. **源码检索与精准编辑（5 节点状态机）**
   状态机按「解析报错 → 检索并主动读取源码 → 生成基于原文快照校验的行号局部补丁 → 沙箱测试 → 反思或停止」推进。检索侧按任务独立建索引，用 Python AST 按函数和类边界切块，再结合 BM25 与向量检索排序，避免不同仓库或版本之间串用索引。如果沙箱测试失败且报错指向新文件，反思节点会触发补充检索；如果连续生成相同补丁或达到最大迭代次数，状态机主动熔断退出。
3. **隔离测试与容器复用（Docker 预热容器池）**
   容器以非 root 用户运行，禁用网络并移除全部 Linux capabilities（`cap_drop=["ALL"]`），同时限制 CPU 和内存。文件注入时统一使用容器内 `sandbox` 用户的 UID/GID 并显式打包父目录，归还前检测残留进程并以 `sandbox` 身份清理工作区与临时目录，实现安全限制不退让下的稳定复用；若任务超时、取消或清理异常，容器会被直接销毁并补建新容器。
4. **中断恢复与安全隔离**
   每个节点完成后，中间状态会以 `JSONB` 写入 PostgreSQL，包括提交号、工作区路径、待验证补丁、测试目标和剩余迭代次数。调用 `/resume` 恢复时，接口禁止切换目录，实时核对 `git rev-parse HEAD` 和 `git status --porcelain`，并用任务级互斥锁拒绝并发重复恢复。外部传入的报错和代码在入库与进模型前会做密钥脱敏和标签隔离，跨任务经验记忆按用户与仓库隔离。

---

## 评测演进、沙箱验证与失败归因

### 1. SWE-bench Lite 固定 25 题盲测演进

为了避免 Agent 在检索阶段看到官方验收测试，评测脚本拆成了两个工作区：Agent 只能在纯净的 `base_commit` 工作区建索引和自测，候选补丁最终放到独立的验收工作区，按「基线失败 → 补丁后目标用例通过且至少执行 1 条用例 → 回归用例通过」验收。

在固定的 25 道 Django 真题上（真实 DeepSeek API + Docker 沙箱）：

| 版本 | 主要改动 | 通过数 / 总题数 | 通过率 | 非空补丁数 | P50 耗时 |
|---|---|---:|---:|---:|---:|
| 初始盲测基线 | 双工作区盲测隔离 | 3 / 25 | 12% | 5 | 30.0s |
| P0 | 修复检索源码覆盖、Django 镜像环境与无效补丁兜底 | 5 / 25 | 20% | 11 | 48.8s |
| **P1.1 + P1.2（默认）** | 主动读取源码 + 基于原文快照校验的行号编辑 | **8 / 25** | **32%** | 19 | 58.1s |
| P1.3（可选实验） | 自动生成缺陷复现测试、断言冻结与独立核验 | 7 / 25 | 28% | 17 | 64.9s |

- **负向实验与取舍（P1.3）**：自动生成的复现测试在参考修复交叉核验中有效率为 0/25，抽样复盘发现模型在已有测试外壳下仍倾向重复生成完整方法定义导致嵌套被拒。因此默认关闭该功能，仅保留为可选实验，默认流程稳定在 P1.1 + P1.2。
- **失败归因（[`eval/failure_analysis.md`](eval/failure_analysis.md)）**：对 P1.1 + P1.2 中 9 道“内部自测通过但独立验收失败”的题目在真实 Docker 中逐题回放（9/9 复现），归因为修改落点错误 5 题、遗漏执行分支 2 题、忽略默认值或继承行为 2 题。例如 `django__django-14534` 中模型找对了函数，但直接用字典下标取值导致缺少 ID 时抛出 `KeyError`，内部回归全绿却未通过要求返回 `None` 的独立验收。

### 2. Docker 沙箱复用实测（[`eval/sandbox_reuse.md`](eval/sandbox_reuse.md)）

- 排查并修复了 `cap_drop=["ALL"]` 下容器内 `root` 失去清理权限以及 `put_archive` 属主混杂的问题。
- 在真实 Docker 中回放 P1.3 历史全部 **62 次常规归还负载**，重置失败从 **62 次降至 0 次**（`reset_ok=62, reset_failed=0, total_destroyed=0`），连续复用 100/100 通过并核对容器 ID 与启动时间未重建。

### 3. 当前局限

- 单机原型形态，容器池、监控指标与任务互斥锁均在单进程内维护，未拆分为独立的分布式 Worker 或 K8s 集群。
- 当前实际注册了 5 个排障工具（3 个 Git 工具和 2 个代码检索工具），30 工具路由压缩仅在合成 Schema 上做过离线统计。
- 未集成数据库迁移工具和企业单点登录，暂不适合直接用于多人生产环境。

---

## 目录结构

```text
TraceFix/
├── app/
│   ├── main.py                 # 服务入口、启动校验与 /metrics
│   ├── api/routes.py           # 诊断、Agent 运行与恢复、健康检查接口
│   ├── core/                   # 配置、数据库与 Redis 客户端、链路追踪、日志与指标
│   ├── gateway/                # 大模型流式客户端、SSE 断连守卫
│   ├── agent/                  # 状态机、行号编辑、诊断日志、Checkpoint、护栏、工具路由、记忆
│   ├── sandbox/                # Docker 预热池与测试执行器
│   └── mcp_servers/            # Git 工具与按任务隔离的代码检索
├── eval/                       # SWE-bench 盲测、沙箱复用验证、失败归因与各阶段报告
├── sandbox/                    # 隔离沙箱镜像（默认 Python 与 Django 评测镜像）
├── loadtest/                   # Locust 并发压测脚本
└── tests/                      # 106 项单元与专项回归测试
```

---

## 快速开始

需要 Python 3.12 和 `uv`：

```bash
git clone https://github.com/yuanjiayu-ai/TraceFix.git
cd TraceFix
cp .env.example .env
uv sync --extra dev
```

### 1. 本地内存模式启动与测试

默认 `DEV_IN_MEMORY_MODE=true`，不依赖 Docker、PostgreSQL 和 Redis 即可启动和运行全部 106 项测试：

```bash
uv run uvicorn app.main:app --reload --port 8000
LLM_API_KEY="" DEV_IN_MEMORY_MODE=true uv run pytest -q
```

### 2. 完整基础设施模式（Docker + PostgreSQL + Redis）

构建沙箱镜像并启动数据库与缓存：

```bash
docker build -t tracefix-sandbox:latest -f sandbox/Dockerfile.python .
docker compose up -d
```

修改 `.env`，填入真实的 `LLM_API_KEY`，关闭内存模式并配置鉴权与授权仓库根目录：

```env
DEV_IN_MEMORY_MODE=false
API_AUTH_TOKENS=dev_token_01:alice
ALLOWED_REPO_ROOTS=/path/to/authorized/repos
```

启动服务并检查依赖就绪状态：

```bash
uv run uvicorn app.main:app --host 0.0.0.0 --port 8000
curl -i http://localhost:8000/api/v1/health/ready
curl http://localhost:8000/metrics
```

### 3. 复现 `django__django-14855` 端到端验收

```bash
uv run python -m eval.verify_14855_api
```
