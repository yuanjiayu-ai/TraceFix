# TraceFix｜P1 与 P1.3 失败归因

## 自测绿了，为什么还不能交卷？（轻量 A · 逐题失败归因）

* **先看一个例子（14534）**：模型找到了正确的 `BoundWidget.id_for_label`，也知道要从组件属性取 ID。但没有 ID 怎么办？原先拼出了一个多余的 ID，补丁直接按键取值又抛出 `KeyError`。内部回归两种写法都能过，独立测试要求返回 `None`。**找对函数、已有测试不报错，都不能证明满足了 Issue 的边界条件。**
* **怎么核实**：取 P1.1 + P1.2 的 9 道自测通过、独立验收失败题，核对工作区 diff 与历史报告一致，在真实 Docker 分别跑原始版本目标测试、带补丁的内部回归、带补丁的独立目标测试。**9/9 都复现了失败 → 通过 → 失败**。共 27 次执行，27 次容器重置成功。14608 的内部回归有 2 条跳过，按原评测器记通过。
* **怎么归因**：对照候选改动、失败用例和离线参考修复，按主要问题人工归类，**5 题改错落点、2 题漏分支、2 题忽略默认值或继承行为**。无法从旧补丁反推当时模型读过哪些行，也不能把这 9 题都算成检索失败。

| Django 题号 | 主要原因 | 首个报错用例 | 候选补丁与验收预期的差距 |
|---|---|---|---|
| 13447 | 修改落点 | `test_available_apps` | 改了构造应用列表的方法名，返回的字典仍缺少 model 键，访问时报 KeyError。 |
| 14155 | 修改落点 | `test_repr` | 在构造时拆开 partial，验收检查的却是 repr 展示，函数及绑定参数的表示仍不符合预期。 |
| 14411 | 修改落点 | `test_label` | 改了 admin 渲染，密码组件自身的 id_for_label 仍返回 id，期望为 None。 |
| 14580 | 修改落点 | `test_serialize_type_model` | 在迁移文件输出时补导入，序列化器直接返回的导入集合仍为空。 |
| 14787 | 修改落点 | `test_wrapper_assignments` | 只改外层装饰器名称，传给装饰器的绑定方法仍丢失元数据，得到 None，期望 method。 |
| 14017 | 分支遗漏 | `test_boolean_expression_combined` | 补了反向运算，正向 Q 与 Exists 组合仍在 _combine 抛 TypeError。 |
| 14608 | 分支遗漏 | `test_non_form_errors_is_errorlist` | 初始化时加了 nonform，捕获校验异常后重建错误列表时又丢失该类名。 |
| 14534 | 默认行为 | `test_iterable_boundfield_select` | 直接读取 attrs[“id”]，缺少 id 时从返回错误值变成 KeyError，仍未返回 None。 |
| 15061 | 继承行为 | `test_form_as_table` | 删掉 id_for_label 覆写后继承父类返回值，标签仍带有不应出现的 for 属性。 |

## P1.3 的 17 道生成失败，能定位到哪一步？

* **历史证据**：旧报告只留了 `invalid_generation`，17 题的具体拒绝原因均未知。固定选取模型、表单、查询表达式、表单字段、SQLite、URL 六类问题各 1 题，按原始提交、原提示词和原模型配置重新生成一次。6 题实际均使用 `deepseek-chat`，不生成修复补丁，不向模型提供验收测试或参考答案。
* **5 题在执行前被拒绝**（13925、13933、14017、14534、15202）：程序已经提供 `def test_issue(self)`，只需要方法体，模型又返回了完整方法。套入模板后末条语句是嵌套函数定义，无法通过末尾断言检查，记为 `unexpected_wrapper`。即使去掉 Markdown 围栏，问题仍然存在。
* **1 题通过格式检查，执行报错**（14997）：在 Django `TestCase` 事务中调用 SQLite schema editor，外键检查无法在事务中关闭，抛出 `NotSupportedError`。程序没跑到目标断言，不能算成功复现 Bug。这一题的新旧状态不同，恰好说明不能把新输出当成旧证据。
* **另 11 题未复跑**（13964、14016、14382、14411、14667、14672、14730、14752、14855、14915、15061）。这是定向抽样，不能用 5/6 推算原来 17 题中有多少题多写了函数头。即便放宽格式检查，断言是否有效仍需独立验证。

## 下次失败，怎么从日志查起？

* **先看结论**：评测 CLI 每完成一题即写入 `<输出文件主名>.cases/<instance_id>.json`。先看 `patch_events` 末尾的 `case_end`，用 `self_green_heldout_failed` 找出最后一次自测通过、独立目标测试失败的题，再核对 `sandbox_result` 和 `test_result` 的测试名、异常、耗时及退出码。
* **再看过程**：对照 `context_gathered`（召回候选）、`prompt_context`（提示中可见的源码窗口标题）、`source_read`（主动读取）和 `patch_rejected`（补丁被拒原因）。复现测试看 `reproduction.status / reason`，区分主动放弃、空输出、语法、方法嵌套、断言不合规和执行异常。失败输出只截取脱敏片段，独立验收证据不回传给 Agent。
* **收尾决定**：默认保留 P1.1 + P1.2，P1.3 继续作为可选实验。没有重跑整组 25 题，历史成绩仍为 **8/25 与 7/25**。详细证据见 `eval/failure_samples.json`。

## 复核方式

* 历史报告为 `eval/swebench_p1.json` 和 `eval/swebench_p13.json`。按题号关联 `failure_samples.json` 中的 `p1_replay` 与 `p13_history`。后者的 `replay` 为空表示未重新生成。两组选题有重合，分母分别计算。
* 单独使用 14534 的历史改动模拟模型输出，真实 Docker 走通评测入口。实际落盘记录包含 5 个源码窗口、内部回归通过、独立目标失败和最终标记。此检查不计入 27 次回放。
* 以下命令需要本地 Django Git 仓库、Docker 镜像和原 API 配置，会产生 6 次生成请求，网关重试可能增加请求数。输出另存，模型结果可能变化。

```bash
SANDBOX_IMAGE=tracefix-sandbox:django-p0 .venv/bin/python -m eval.sample_repro_failures --repo /path/to/django --output /tmp/tracefix-replay.json
```
