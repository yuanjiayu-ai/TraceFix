# TraceFix · P1.3 缺陷复现测试

* **本轮同题复测**：开启 `--reproduce`，其余沿用 P1 的 25 个 Django 提交、原模型配置（主 `deepseek-chat`、备 `deepseek-reasoner`）、Docker 镜像、并发 3、最多 3 轮补丁与 2 次主动读取。复现增加一次生成机会，未做等 Token 消融。成绩来自自建脚本单次运行。
* **独立验收**：**7/25（28%）**，17 道有非空 diff。相对 P1 新增通过 `13447、13710、14017`，保持通过 `14238、14382、14752、14855`，回退 `13933、14016、14672、14999`。
* **复现覆盖**：执行异常或无法确认断言失败 5 题，未生成符合格式的断言 17 题，符合冻结条件 2 题，原始代码已通过 1 题。两条冻结断言均未转绿，所在题目也均未通过独立验收。未冻结断言的题按 P1 流程继续，不能将这些题的通过归因于复现测试。
* **原先的 9 道误判题**：本轮 2 题成功建立失败断言，0 题曾转绿，2 题通过独立验收（`13447、14017`）。全部 25 题中，自测通过但独立验收失败从 9 题变为 6 题（`13933、14411、14534、14997、15061、15202`）。模型异常、没产出补丁的题也不会进入该分桶，故只看数量会误判。
* **成本与异常**：每题记录的 Token 中位数 7,982 → 10,993，P50 耗时 58.1 s → 64.9 s。1 道模型输出截断计入总分母；中途断流的 Token 可能少计。另有 62 次沙箱重置失败触发重建。
* **事后核验（关键结论）**：全部交卷后，另起临时目录分别检出原始提交、应用数据集参考代码补丁，运行完全相同的冻结断言。两题都是 **红 → 红**，满足“原始失败且参考修复通过”的有 **0/25**。核验结果见 `eval/swebench_p13_audit.json`。这一步只诊断断言质量，不参与生成、重试或主成绩。
  * **14155（约束过多）**：Issue 要求 `ResolverMatch.__repr__` 展示偏函数信息。测试却比较整个字符串，传入名称 `test`，又期望 `url_name=None`。模型候选与参考修复都未通过。更合适的检查是只断言底层函数及已绑定参数可见。
  * **14608（测试改变了待测行为）**：自定义 `ErrorList` 强制把 CSS 类设为 `custom`，又要求输出完全匹配 `errorlist nonform`，还直接改写内部错误列表。参考修复也无法满足；Agent 本轮另因输出截断，没能对候选执行复测。
* **覆盖缺口**：17 题统一归为 `invalid_generation`，本轮未保留这些模型原文，不能再区分主动返回 NONE、语法错误或末尾断言格式不符。另 5 题执行异常，包括缺少导入、模型未注册等，1 题在原始版本就通过。7 道最终通过的题全部走了原有回归路径。仅凭单次 8 → 7，无法推断复现机制导致回退。
* **下一步优先级**：保留功能开关，先提高断言质量。记录拒绝原因，给 Django 用例提供受控的导入与模型注册模板，要求每条断言对应 Issue 中明确的一项预期，针对语法和装配错误只允许一次修正。先单独评估生成测试在原始提交与参考修复之间能否红转绿，再决定是否扩大到全量修复。参考补丁只供离线评分，不能反馈给生成端。


## 逐题验收

| Instance ID | 开源仓库 | 状态 | 轮次 | 归因 | 耗时(ms) |
|-------------|----------|------|------|------|----------|
| django__django-13447 | django/django | SUCCESS | 2 | RecoveredAfterReflect(iter=2) | 74363 |
| django__django-13710 | django/django | SUCCESS | 1 | Pass@1 | 70726 |
| django__django-13925 | django/django | CIRCUIT_BROKEN | 3 | PatchApplyError | 36246 |
| django__django-13933 | django/django | VERIFICATION_FAILED | 2 | HeldOutTestFailed | 43977 |
| django__django-13964 | django/django | CIRCUIT_BROKEN | 3 | PatchApplyError | 47377 |
| django__django-14016 | django/django | CIRCUIT_BROKEN | 3 | PatchApplyError | 53944 |
| django__django-14017 | django/django | SUCCESS | 1 | Pass@1 | 60579 |
| django__django-14155 | django/django | VERIFICATION_FAILED | 2 | HeldOutTestFailed | 64885 |
| django__django-14238 | django/django | SUCCESS | 1 | Pass@1 | 61318 |
| django__django-14382 | django/django | SUCCESS | 2 | RecoveredAfterReflect(iter=2) | 78017 |
| django__django-14411 | django/django | VERIFICATION_FAILED | 1 | HeldOutTestFailed | 55082 |
| django__django-14534 | django/django | VERIFICATION_FAILED | 3 | HeldOutTestFailed | 71158 |
| django__django-14580 | django/django | VERIFICATION_FAILED | 3 | HeldOutTestFailed | 125261 |
| django__django-14608 | django/django | LLM_API_ERROR | 3 | OutputTruncated | 76152 |
| django__django-14667 | django/django | VERIFICATION_FAILED | 3 | HeldOutTestFailed | 91718 |
| django__django-14672 | django/django | CIRCUIT_BROKEN | 3 | PatchApplyError | 25374 |
| django__django-14730 | django/django | VERIFICATION_FAILED | 3 | HeldOutTestFailed | 71304 |
| django__django-14752 | django/django | SUCCESS | 1 | Pass@1 | 74082 |
| django__django-14787 | django/django | CIRCUIT_BROKEN | 3 | PatchApplyError | 92098 |
| django__django-14855 | django/django | SUCCESS | 3 | VerifiedPriorCandidate(DuplicatePatchCircuitBreak,iter=3) | 60608 |
| django__django-14915 | django/django | CIRCUIT_BROKEN | 3 | PatchApplyError | 88733 |
| django__django-14997 | django/django | VERIFICATION_FAILED | 2 | HeldOutTestFailed | 86392 |
| django__django-14999 | django/django | CIRCUIT_BROKEN | 3 | PatchApplyError | 42167 |
| django__django-15061 | django/django | VERIFICATION_FAILED | 1 | HeldOutTestFailed | 36729 |
| django__django-15202 | django/django | VERIFICATION_FAILED | 2 | HeldOutTestFailed | 38051 |
