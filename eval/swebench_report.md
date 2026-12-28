# TraceFix SWE-bench Lite 真实开源仓库评测报告

- **数据集**：SWE-bench_Lite (Pure-Python Subset)
- **评测模式**：`real_api`
- **总用例数 / 独立盲测通过数**：25 / 3（其中 2 题实际执行并通过回归，1 题官方 `PASS_TO_PASS` 为空未执行回归）
- **首轮生成并直接通过（含回归）**：**4.0%**（1/25：`django__django-14382`）
- **独立盲测通过 held-out `FAIL_TO_PASS` 总占比**：**12.0%**（3/25；另列 7/25 环境依赖失败）
- **中位耗时（P50）**：`30008 ms`

| Instance ID | 开源仓库 | 状态 | 轮次 | 归因 | 耗时(ms) |
|-------------|----------|------|------|------|----------|
| django__django-13447 | django/django | VERIFICATION_FAILED | 1 | HeldOutTestFailed | 36145 |
| django__django-13710 | django/django | VERIFICATION_FAILED | 1 | HeldOutTestFailed | 34758 |
| django__django-13925 | django/django | ENV_DEPENDENCY_GAP | 0 | SandboxEnvDependencyGap | 4704 |
| django__django-13933 | django/django | ENV_DEPENDENCY_GAP | 0 | SandboxEnvDependencyGap | 5870 |
| django__django-13964 | django/django | ENV_DEPENDENCY_GAP | 0 | SandboxEnvDependencyGap | 5021 |
| django__django-14016 | django/django | ENV_DEPENDENCY_GAP | 0 | SandboxEnvDependencyGap | 4942 |
| django__django-14017 | django/django | ENV_DEPENDENCY_GAP | 0 | SandboxEnvDependencyGap | 4987 |
| django__django-14155 | django/django | ENV_DEPENDENCY_GAP | 0 | SandboxEnvDependencyGap | 4974 |
| django__django-14238 | django/django | ENV_DEPENDENCY_GAP | 0 | SandboxEnvDependencyGap | 4881 |
| django__django-14382 | django/django | SUCCESS | 1 | Pass@1 | 35998 |
| django__django-14411 | django/django | VERIFICATION_FAILED | 1 | HeldOutTestFailed | 30881 |
| django__django-14534 | django/django | VERIFICATION_FAILED | 1 | HeldOutTestFailed | 29124 |
| django__django-14580 | django/django | VERIFICATION_FAILED | 1 | HeldOutTestFailed | 29354 |
| django__django-14608 | django/django | VERIFICATION_FAILED | 1 | HeldOutTestFailed | 34363 |
| django__django-14667 | django/django | VERIFICATION_FAILED | 3 | HeldOutTestFailed | 50199 |
| django__django-14672 | django/django | SUCCESS | 2 | VerifiedPriorCandidate(DuplicatePatchCircuitBreak,no_p2p) | 37559 |
| django__django-14730 | django/django | VERIFICATION_FAILED | 1 | HeldOutTestFailed | 20942 |
| django__django-14752 | django/django | VERIFICATION_FAILED | 1 | HeldOutTestFailed | 30008 |
| django__django-14787 | django/django | VERIFICATION_FAILED | 1 | HeldOutTestFailed | 32674 |
| django__django-14855 | django/django | SUCCESS | 2 | VerifiedPriorCandidate(DuplicatePatchCircuitBreak,p2p_ok) | 36361 |
| django__django-14915 | django/django | VERIFICATION_FAILED | 1 | HeldOutTestFailed | 30473 |
| django__django-14997 | django/django | VERIFICATION_FAILED | 1 | HeldOutTestFailed | 30431 |
| django__django-14999 | django/django | VERIFICATION_FAILED | 1 | HeldOutTestFailed | 33334 |
| django__django-15061 | django/django | VERIFICATION_FAILED | 1 | HeldOutTestFailed | 29929 |
| django__django-15202 | django/django | VERIFICATION_FAILED | 1 | HeldOutTestFailed | 29190 |
