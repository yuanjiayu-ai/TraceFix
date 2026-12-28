# TraceFix 自动化评测报告

## 1. 端到端核心指标

- **评测模式**：`real_api`
- **总用例数 / 通过数**：12 / 10
- **Pass@1 成功率**：**83.33%**
- **平均迭代轮次**：1.67
- **熔断触发率**：16.67%
- **端到端延迟**：P50 = `4112 ms`，P95 = `13863 ms`
- **平均 Token 消耗**：Prompt = `829`，Completion = `805`

## 2. 工程消融实验对比（可复现）

- **Tool RAG 动态工具路由**（30 工具 → Top-3）：Schema Token `3185 → 421`（**降低 86.78%**）
- **报错关键帧抽取**（488 行 → 16 行）：Context Token `6491 → 205`（**降低 96.84%**）

## 3. 分用例明细与归因

| Case ID | 类别 | 状态 | 轮次 | 归因 | 耗时(ms) | Prompt Tokens |
|---------|------|------|------|------|----------|---------------|
| case_01_missing_header_keyerror | KeyError | SUCCESS | 1 | Pass@1 | 2743 | 464 |
| case_02_zero_division_avg | ZeroDivisionError | SUCCESS | 1 | Pass@1 | 3062 | 407 |
| case_03_mutable_default_arg | StateLeak | SUCCESS | 2 | RecoveredAfterReflect(iter=2) | 7854 | 898 |
| case_04_pagination_off_by_one | OffByOne | SUCCESS | 1 | Pass@1 | 2877 | 423 |
| case_05_none_attribute_error | AttributeError | CIRCUIT_BROKEN | 3 | MaxIterationsExhausted | 8296 | 1618 |
| case_06_json_parse_error | ValueError | SUCCESS | 1 | Pass@1 | 2922 | 428 |
| case_07_rate_window_boundary | BoundaryLogic | SUCCESS | 1 | Pass@1 | 2897 | 379 |
| case_08_lru_eviction_order | DataStructure | SUCCESS | 2 | RecoveredAfterReflect(iter=2) | 11265 | 1040 |
| cx_01_cross_file_auth_refactor | CrossFileRefactor | SUCCESS | 1 | Pass@1 | 3085 | 509 |
| cx_02_sse_chunk_boundary_split | StreamingProtocol | SUCCESS | 3 | RecoveredAfterReflect(iter=3) | 14835 | 1588 |
| cx_03_deep_merge_mutation_leak | ShallowCopyMutation | SUCCESS | 1 | Pass@1 | 4112 | 426 |
| cx_04_circuit_breaker_half_open | StateMachine | CIRCUIT_BROKEN | 3 | MaxIterationsExhausted | 13863 | 1775 |
