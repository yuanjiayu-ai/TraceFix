# TraceFix SWE-bench Lite 真实开源仓库评测报告

- **数据集**：SWE-bench_Lite (Pure-Python Subset)
- **评测模式**：`real_api`
- **非空 diff 题数**：11
- **总用例数 / 成功修复数**：25 / 5
- **单轮通过率**：**12%**
- **独立验收通过率**：**20%**
- **中位耗时（P50）**：`48793 ms`

| Instance ID | 开源仓库 | 状态 | 轮次 | 归因 | 耗时(ms) |
|-------------|----------|------|------|------|----------|
| django__django-13447 | django/django | VERIFICATION_FAILED | 1 | HeldOutTestFailed | 567266 |
| django__django-13710 | django/django | SUCCESS | 2 | RecoveredAfterReflect(iter=2) | 590733 |
| django__django-13925 | django/django | VERIFICATION_FAILED | 3 | HeldOutTestFailed | 587970 |
| django__django-13933 | django/django | CIRCUIT_BROKEN | 3 | PatchApplyError | 36095 |
| django__django-13964 | django/django | CIRCUIT_BROKEN | 3 | PatchApplyError | 46641 |
| django__django-14016 | django/django | SUCCESS | 1 | Pass@1 | 45503 |
| django__django-14017 | django/django | SUCCESS | 1 | Pass@1 | 36007 |
| django__django-14155 | django/django | VERIFICATION_FAILED | 2 | HeldOutTestFailed | 32414 |
| django__django-14238 | django/django | CIRCUIT_BROKEN | 3 | PatchApplyError | 49832 |
| django__django-14382 | django/django | SUCCESS | 2 | RecoveredAfterReflect(iter=2) | 73525 |
| django__django-14411 | django/django | CIRCUIT_BROKEN | 3 | PatchApplyError | 59698 |
| django__django-14534 | django/django | CIRCUIT_BROKEN | 3 | PatchApplyError | 44182 |
| django__django-14580 | django/django | CIRCUIT_BROKEN | 3 | PatchApplyError | 40655 |
| django__django-14608 | django/django | CIRCUIT_BROKEN | 3 | PatchApplyError | 55117 |
| django__django-14667 | django/django | CIRCUIT_BROKEN | 3 | PatchApplyError | 40361 |
| django__django-14672 | django/django | VERIFICATION_FAILED | 2 | HeldOutTestFailed | 51033 |
| django__django-14730 | django/django | VERIFICATION_FAILED | 3 | HeldOutTestFailed | 54307 |
| django__django-14752 | django/django | CIRCUIT_BROKEN | 3 | PatchApplyError | 48793 |
| django__django-14787 | django/django | CIRCUIT_BROKEN | 3 | PatchApplyError | 44557 |
| django__django-14855 | django/django | CIRCUIT_BROKEN | 3 | PatchApplyError | 52065 |
| django__django-14915 | django/django | SUCCESS | 1 | Pass@1 | 54732 |
| django__django-14997 | django/django | LLM_API_ERROR | 未知 | OutputTruncated | 70358 |
| django__django-14999 | django/django | CIRCUIT_BROKEN | 3 | PatchApplyError | 36279 |
| django__django-15061 | django/django | VERIFICATION_FAILED | 1 | HeldOutTestFailed | 34556 |
| django__django-15202 | django/django | CIRCUIT_BROKEN | 3 | PatchApplyError | 24323 |


本轮使用原配置 deepseek-chat，备用 deepseek-reasoner，Docker 镜像 tracefix-sandbox:django-p0。每题最多尝试 3 轮。仅在模型调用前检出失败时补跑，题号为 django__django-14155。14997 原始记录误标为 PREPARE_ERROR，实际为模型输出达长度上限，按未通过计入，未将诊断重试计入结果。该题原始轮数与 Token 统计缺失。耗时取有效运行。PatchApplyError 的具体拒绝原因见 JSON 的 patch_events。

14997 的单独诊断重试同样输出截断。原始分类保留在 raw_status 与 raw_attribution。
