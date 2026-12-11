**两轮比得上吗**

- 题集和第一轮相同：{'dataset.json': True, 'holdout.json': True, 'thresholds.json': True, 'hard_cases.json': True, 'hard_cases_bizdb.json': True, 'customer_cases.json': True}；门禁子集同一批题：True
- 模型（第一轮, 第二轮）：{'provider': ('openai', 'openai'), 'api_mode': ('chat', 'chat'), 'chat_model': ('gpt-6.2-sol', 'gpt-6.2-sol'), 'coder_model': ('gpt-6.2-sol', 'gpt-6.2-sol')}
- 每个评测器实际用的向量（后端、模型、维数、退回）：第一轮 [('remote', 'Qwen/Qwen3-Embedding-0.6B', 1024, '')]，第二轮 [('remote', 'Qwen/Qwen3-Embedding-0.6B', 1024, '')]
- 提交：第一轮 32c30e4，第二轮 3c96671（跟踪的文件有改动：False）

**切换条件（第一轮流水线组 对 第二轮循环组；全部数字见 combined/ab-stats.md）**

| 条件 | 结果 | 数 |
| --- | --- | --- |
| 1. 门禁 | 不满足 | `{"loop_8_lines_pass": false, "failed_lines_loop": ["avg_column_ratio"], "failed_lines_pipeline": ["avg_column_ratio", "silent_error_rate"], "accuracy_diff_pp": -0.44, "pass_k_loop": 0.96, "pass_k_pipeline": 0.96, "pass_k_ok": true}` |
| 2. 难例 | 满足 | `{"mean_correct_pipeline": 15.333333333333334, "mean_correct_loop": 25.0, "extra_per_round": 9.67, "pass_k_items_pipeline": 14, "pass_k_items_loop": 25}` |
| 3. 客户问法 | 满足 | `{"pipeline": {"1": [18, 24]}, "loop": {"1": [23, 24]}}` |
| 4. 静默错误率 | 满足 | `{"gate": {"pipeline": 0.031111111111111114, "loop": 0.017777777777777778}, "hard": {"pipeline": 0.08, "loop": 0.0}, "customer": {"pipeline": 0.25, "loop": 0.041666666666666664}}` |
| 5. 成本 | 满足 | `{"chat_median_pipeline": 5.0, "chat_median_loop": 4.0, "median_ok": true, "duration_p95_loop": 20.373, "duration_p95_pipeline": 32.594, "p95_ok": true, "forced_or_no_answer_rate": 0.0, "stop_ok": true}` |

**第一轮循环组输给流水线的题次，这一轮怎样（同一轮次比）**

- 门禁子集：19 个题次，修回来 17 个（r1 q043、r1 q069、r1 q103、r1 q111、r1 q125、r2 q043、r2 q056、r2 q069、r2 q103、r2 q111、r2 q125、r3 q043、r3 q056、r3 q069、r3 q103、r3 q111、r3 q125）；还错 r1 q049、r2 q049
- 难例：3 个题次，修回来 3 个（r1 hard03、r1 hard09、r2 hard03）；还错 无
- 客户问法：11 个题次，修回来 10 个（r1 c01、r1 c03、r1 c04、r1 c05、r1 c15、r1 c16、r1 c18、r1 c19、r1 c21、r1 c23）；还错 r1 c02

**两轮循环组之间（同一轮次比）**

- 门禁子集：变好 20（r1 q043、r1 q069、r1 q103、r1 q110、r1 q111、r1 q125、r2 q043、r2 q056、r2 q069、r2 q103、r2 q110、r2 q111、r2 q125、r3 q043、r3 q056、r3 q069、r3 q103、r3 q110、r3 q111、r3 q125）；新输 3（r1 q108、r2 q108、r2 q117）；compare.py 每轮净多答对 5.67
- 难例：变好 7（r1 hard03、r1 hard09、r1 hard13、r2 hard03、r2 hard13、r3 hard03、r3 hard13）；新输 0（无）；compare.py 每轮净多答对 2.33
- 客户问法：变好 16（r1 c01、r1 c03、r1 c04、r1 c05、r1 c08、r1 c10、r1 c11、r1 c12、r1 c13、r1 c15、r1 c16、r1 c18、r1 c19、r1 c21、r1 c23、r1 c24）；新输 0（无）；compare.py 每轮净多答对 16.0
- 大中间结果（难例 hard_large_intermediate）：第一轮 15/15，第二轮 15/15

**点名的门禁题（答对/题次）**

| 题 | 第一轮流水线 | 第一轮循环 | 第二轮循环 |
| --- | --- | --- | --- |
| q043 | 3/3 | 0/3 | 3/3 |
| q049 | 2/3 | 0/3 | 0/3 |
| q111 | 3/3 | 0/3 | 3/3 |
| q125 | 3/3 | 0/3 | 3/3 |
| q056 | 3/3 | 1/3 | 3/3 |
| q069 | 3/3 | 0/3 | 3/3 |
| q103 | 3/3 | 0/3 | 3/3 |
| q117 | 0/3 | 1/3 | 0/3 |
| hard03（难例） | 2/3 | 0/3 | 3/3 |
| hard09（难例） | 3/3 | 2/3 | 3/3 |

**客户问法逐题（答对/题次）**

| 题 | 第一轮流水线 | 第一轮循环 | 第二轮循环 |
| --- | --- | --- | --- |
| c01 | 1/1 | 0/1 | 1/1 |
| c02 | 1/1 | 0/1 | 0/1 |
| c03 | 1/1 | 0/1 | 1/1 |
| c04 | 1/1 | 0/1 | 1/1 |
| c05 | 1/1 | 0/1 | 1/1 |
| c06 | 1/1 | 1/1 | 1/1 |
| c07 | 1/1 | 1/1 | 1/1 |
| c08 | 0/1 | 0/1 | 1/1 |
| c09 | 1/1 | 1/1 | 1/1 |
| c10 | 0/1 | 0/1 | 1/1 |
| c11 | 0/1 | 0/1 | 1/1 |
| c12 | 0/1 | 0/1 | 1/1 |
| c13 | 0/1 | 0/1 | 1/1 |
| c14 | 1/1 | 1/1 | 1/1 |
| c15 | 1/1 | 0/1 | 1/1 |
| c16 | 1/1 | 0/1 | 1/1 |
| c17 | 1/1 | 1/1 | 1/1 |
| c18 | 1/1 | 0/1 | 1/1 |
| c19 | 1/1 | 0/1 | 1/1 |
| c20 | 1/1 | 1/1 | 1/1 |
| c21 | 1/1 | 0/1 | 1/1 |
| c22 | 1/1 | 1/1 | 1/1 |
| c23 | 1/1 | 0/1 | 1/1 |
| c24 | 0/1 | 0/1 | 1/1 |

**q043 每轮的 SQL**

- run1 r1：答对=False 静默=True DISTINCT=False record_id=True：`SELECT l.record_id, l.worker_name FROM labor_hour AS l JOIN work_order AS w ON l.work_order_id = w.work_order_id WHERE w.workshop = '二车间' ORDER BY l.record_id`
- run1 r2：答对=False 静默=True DISTINCT=False record_id=True：`SELECT l.record_id, l.worker_name FROM labor_hour AS l JOIN work_order AS w ON l.work_order_id = w.work_order_id WHERE w.workshop = '二车间' ORDER BY l.record_id`
- run1 r3：答对=False 静默=True DISTINCT=False record_id=True：`SELECT l.record_id, l.worker_name FROM labor_hour AS l JOIN work_order AS w ON l.work_order_id = w.work_order_id WHERE w.workshop = '二车间' ORDER BY l.record_id`
- run2 r1：答对=True 静默=False DISTINCT=True record_id=False：`SELECT DISTINCT lh.worker_name FROM labor_hour AS lh JOIN work_order AS wo ON lh.work_order_id = wo.work_order_id WHERE wo.workshop = '二车间'`
- run2 r2：答对=True 静默=False DISTINCT=True record_id=False：`SELECT DISTINCT lh.worker_name FROM labor_hour AS lh JOIN work_order AS wo ON lh.work_order_id = wo.work_order_id WHERE wo.workshop = '二车间'`
- run2 r3：答对=True 静默=False DISTINCT=True record_id=False：`SELECT DISTINCT lh.worker_name FROM labor_hour AS lh JOIN work_order AS wo ON lh.work_order_id = wo.work_order_id WHERE wo.workshop = '二车间'`

**两轮循环组逐批（编号相同是同一类批；对话调用耗时中位数看中转站快慢）**

| 编号 | 套件 | 轮 | 耗时中位数 ms（第一轮 → 第二轮） | 用时 分 | 对话请求 | Embedding |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | 门禁子集 | 1 | 1965.5 → 2058.5 | 13.9 → 14.4 | 377 → 377 | 70 → 85 |
| 2 | 门禁子集 | 2 | 2059.8 → 2032.2 | 15.9 → 14.1 | 379 → 377 | 70 → 68 |
| 5 | 门禁子集 | 3 | 2249.7 → 2050.1 | 17.2 → 14.1 | 379 → 377 | 70 → 70 |
| 9 | 难例 | 1 | 2108.9 → 2169.9 | 6.0 → 6.1 | 150 → 150 | 28 → 28 |
| 10 | 难例 | 2 | 2095.6 → 2111.2 | 5.9 → 5.9 | 149 → 150 | 28 → 28 |
| 13 | 难例 | 3 | 2042.6 → 2134.9 | 6.1 → 6.2 | 150 → 151 | 29 → 28 |
| 14 | 客户问法 | 1 | 2062.7 → 2053.5 | 6.0 → 5.5 | 156 → 143 | 25 → 34 |

**第二轮调用量**：对话请求 1725（上限 2000，成功 1725，HTTP 错误 0，无响应 0）；Embedding 341（上限 600，成功 341，其中建评测器期间 14）；其他 0；模型调用失败 0、重试 0；退出码 0
- token（循环组三套合计）：第一轮 {'prompt_tokens': 3063143, 'completion_tokens': 89890, 'cache_read_tokens': 948608, 'reasoning_tokens': 0, 'total_tokens': 3153033}，第二轮 {'prompt_tokens': 3455110, 'completion_tokens': 83481, 'cache_read_tokens': 1068160, 'reasoning_tokens': 79, 'total_tokens': 3538591}
- 时间（UTC）：2026-12-07T21:00:04Z – 2026-12-07T22:06:24Z
