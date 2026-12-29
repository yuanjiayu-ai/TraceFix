# TraceFix · Django 25 题复测

* **同题复测**：SWE-bench Lite 的 25 道 Django 题，固定原模型配置（主 `deepseek-chat`，备 `deepseek-reasoner`），P0 与 P1 都用 `tracefix-sandbox:django-p0`、并发 3、最多 3 轮补丁。采用自建双工作区验收脚本，成绩仅代表这批题的一次运行。

| 版本 | 独立通过 | 非空 diff | P50 耗时 | 改动与证据 |
| :--- | :--- | :--- | :--- | :--- |
| 历史基线 | 3/25（12%） | 5/25 | 30.0 s | `eval/swebench_report.json`，7 题缺 distutils |
| P0 | 5/25（20%） | 11/25 | 48.8 s | `eval/swebench_p0.json`，修复源码传递、环境和空补丁 |
| P1.1 + P1.2 | **8/25（32%）** | **19/25** | 58.1 s | `eval/swebench_p1.json`，主动读原文、按行编辑 |

* **和 P0 逐题比**：新增通过 `13933、14238、14672、14752、14855、14999`；保持通过 `14016、14382`；本轮回退 `13710、14017、14915`。本轮分布为验收失败 11 题、模型接口异常 5 题、通过 8 题、补丁被拒 1 题。
* **为什么自测通过还会失败？** 9 道题沙箱自测通过但独立验收失败（`13447、14017、14155、14411、14534、14580、14608、14787、15061`）。自测只检查已有行为，缺少直接复现原 Issue 的失败断言。本轮通过的题中，7 道执行了独立回归，其余仅通过目标测试。
* **工具实际用量**：主动读成功 17 次，SEARCH 未命中或不唯一后自动补读成功 9 次，读取失败 0 次。3 道题生成过行号补丁（13933、14382、14855），均最终通过。补丁拒绝事件从 43 次变为 22 次。同一题可产生多次事件，也可能换编辑方式，不能把这些通过直接归功于行号编辑。
* **异常与耗时**：3 题输出长度超限（13710、13964、14730），2 题已开始输出后流式响应停滞（14915、15202）。上游出现 500/503，日志记录到备用模型重试。65 次容器重置失败均触发销毁重建。上述 5 题保留在总分母，异常流的 Token 可能少计。
* **成本与边界**：每题记录的输入加输出 Token 中位数从 5211 变为 7982（P0 的 14997 输出截断，计数缺失按原报告 0 处理）。实际调用次数随读取和反思而变，未做等 Token 消融。P50 还包含排队、建索引、容器重建等开销。
* **纠正历史案例**：旧版 `14730` 的 JSON 是 `iterations=1`、空 diff、独立验收失败。不能从这条记录认定三轮熔断或确定检索漏了哪个方法。旧版 `14855` 的 API 单题复验和批测单独记录，不能把 159 项回归外推到其他题。

* **正例复盘（`django-13933`，P0 未应用 → P1 通过）**：`ModelChoiceField` 抛出 `invalid_choice` 时缺少原始输入值。前两轮 `SEARCH` 零匹配，自动补读都返回 `django/forms/models.py:1166–1255`，仍没覆盖真正的异常分支。模型主动读取 `1253–1342`，第三轮按行编辑，在 `ValidationError` 里补上 `params={'value': value}`。沙箱自测 19 项通过，独立目标测试 1 项通过，验收区回归通过。**选对文件不等于看到了待改代码**，重复窗口是后续可以消除的浪费。
* **反例复盘（`django-13710`，P0 通过 → P1 未通过）**：首轮 `SEARCH` 没命中，补读 `options.py:2018–2107` 后模型输出被截断（`finish_reason=length`）。网关拒绝使用半截补丁，按未通过计入 25 题。缺失的输出 Token 不作精确成本估算。
* **停机与判分分离（`django-14855`，P1）**：首轮未命中后补读 `helpers.py:187–276`，第 2 轮按行编辑，自测日志摘要为 `passed=158, exit_code=1`。第 3 轮重复补丁熔断，独立验收器取第 2 轮留存候选，目标与回归均通过。不要把历史 API 案例的 159 项直接当成本轮实测数量。
* **下一步验证**：优先选取自测通过但验收失败的题，根据 Issue 和纯净仓生成复现断言，要求修复前失败、修复后通过并冻结断言。对照组保持模型、任务、预算与检索策略一致，比较这类误判数、最终通过数和每题 Token。官方验收代码及错误日志继续隔离。


| Instance ID | 开源仓库 | 状态 | 轮次 | 归因 | 耗时(ms) |
|-------------|----------|------|------|------|----------|
| django__django-13447 | django/django | VERIFICATION_FAILED | 2 | HeldOutTestFailed | 43601 |
| django__django-13710 | django/django | LLM_API_ERROR | 2 | OutputTruncated | 69500 |
| django__django-13925 | django/django | VERIFICATION_FAILED | 3 | HeldOutTestFailed | 145919 |
| django__django-13933 | django/django | SUCCESS | 3 | RecoveredAfterReflect(iter=3) | 35860 |
| django__django-13964 | django/django | LLM_API_ERROR | 3 | OutputTruncated | 117486 |
| django__django-14016 | django/django | SUCCESS | 1 | Pass@1 | 71730 |
| django__django-14017 | django/django | VERIFICATION_FAILED | 2 | HeldOutTestFailed | 37863 |
| django__django-14155 | django/django | VERIFICATION_FAILED | 1 | HeldOutTestFailed | 66985 |
| django__django-14238 | django/django | SUCCESS | 1 | Pass@1 | 39409 |
| django__django-14382 | django/django | SUCCESS | 2 | RecoveredAfterReflect(iter=2) | 127703 |
| django__django-14411 | django/django | VERIFICATION_FAILED | 2 | HeldOutTestFailed | 38792 |
| django__django-14534 | django/django | VERIFICATION_FAILED | 2 | HeldOutTestFailed | 82190 |
| django__django-14580 | django/django | VERIFICATION_FAILED | 3 | HeldOutTestFailed | 58236 |
| django__django-14608 | django/django | VERIFICATION_FAILED | 3 | HeldOutTestFailed | 49405 |
| django__django-14667 | django/django | VERIFICATION_FAILED | 3 | HeldOutTestFailed | 657623 |
| django__django-14672 | django/django | SUCCESS | 2 | VerifiedNoP2P(DuplicatePatchCircuitBreak,iter=2) | 58102 |
| django__django-14730 | django/django | LLM_API_ERROR | 1 | OutputTruncated | 49684 |
| django__django-14752 | django/django | SUCCESS | 1 | Pass@1 | 27088 |
| django__django-14787 | django/django | VERIFICATION_FAILED | 1 | HeldOutTestFailed | 32519 |
| django__django-14855 | django/django | SUCCESS | 3 | VerifiedPriorCandidate(DuplicatePatchCircuitBreak,iter=3) | 63631 |
| django__django-14915 | django/django | LLM_API_ERROR | 1 | LLMApiError | 62802 |
| django__django-14997 | django/django | CIRCUIT_BROKEN | 3 | PatchApplyError | 26982 |
| django__django-14999 | django/django | SUCCESS | 2 | RecoveredAfterReflect(iter=2) | 32259 |
| django__django-15061 | django/django | VERIFICATION_FAILED | 2 | HeldOutTestFailed | 656828 |
| django__django-15202 | django/django | LLM_API_ERROR | 2 | LLMApiError | 48587 |
