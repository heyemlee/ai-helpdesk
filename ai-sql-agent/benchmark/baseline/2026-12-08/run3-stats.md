**跑完没有、比不比得上**

- 批：跑完 4/4；没跑完的批 无；对不上报告的题 0；循环组收尾事件不是恰好一条的题 0；降级的题 0；退出码 0
- 提交：236e94b（跟踪的文件有改动：False），两组同一进程、同一提交
- 题集和第一轮相同：{'dataset.json': True, 'holdout.json': True, 'thresholds.json': True}；门禁题是 dataset.json 全部 150 题：True（150 题）
- 模型：{'provider': 'openai', 'api_mode': 'chat', 'chat_model': 'gpt-6.2-sol', 'coder_model': 'gpt-6.2-sol'}；每个评测器实际用的向量：[('remote', 'Qwen/Qwen3-Embedding-0.6B', 1024, '')]
- 留出集沿用第一轮：{'pipeline': None, 'loop': None}
- 时间（UTC）：2026-12-07T22:51:26Z – 2026-12-08T01:21:21Z

**判据（开跑前定好）**

| 判据 | 结果 | 数 |
| --- | --- | --- |
| a. 完整门禁按 §7.4 条件 1：循环组八条线全过；准确率比流水线低不超过 1 个百分点；pass^2 不低于流水线。 | 不过 | `{"loop_8_lines_pass": true, "failed_lines_loop": [], "failed_lines_pipeline": [], "accuracy_pipeline": 0.9866666666666667, "accuracy_loop": 0.97, "accuracy_diff_pp": -1.667, "pass_k": {"pipeline": [148, 150], "loop": [145, 150]}, "pass_k_ok": false}` |
| b. 循环的静默错误率不高于流水线。 | 不过 | `{"silent_rate_pipeline": 0.006666666666666667, "silent_rate_loop": 0.02, "silent_runs": {"pipeline": [2, 300], "loop": [6, 300]}}` |
| c. 那 75 道不在第一轮 `gate_ids` 里的单库题上，循环的准确率比流水线低不超过 1 个百分点。 | 过 | `{"items": 75, "accuracy_pipeline": 0.9866666666666667, "accuracy_loop": 0.98, "correct": {"pipeline": [148, 150], "loop": [147, 150]}, "accuracy_diff_pp": -0.667}` |

结论：有判据没过：a、b。

§7.4 条件 5（成本，一并报告）：过。每题对话调用中位数 流水线 5.0、循环 4.0；耗时 p95 流水线 25.6 秒、循环 15.2 秒（线 40 秒）；循环收尾和没答出 0.00%（线 5%）

**门禁八条线（完整门禁两轮均值；留出集沿用第一轮那一批）**

| 线 | 阈值 | 流水线 | 循环 |
| --- | --- | --- | --- |
| 字段召回率（评测集） | ≥ 95.00% | 100.00% ✅（100.00%、100.00%） | 100.00% ✅（100.00%、100.00%） |
| 字段召回率（留出集） | ≥ 85.00% | 100.00% ✅ | 100.00% ✅ |
| 平均进图字段占比（召回率护栏，生产路径口径） | ≤ 40.00% | 39.62% ✅（39.51%、39.72%） | 39.67% ✅（39.78%、39.57%） |
| 单库执行准确率 | ≥ 85.00% | 99.20% ✅（99.20%、99.20%） | 98.00% ✅（98.40%、97.60%） |
| 跨库执行准确率 | ≥ 90.00% | 96.00% ✅（96.00%、96.00%） | 92.00% ✅（92.00%、92.00%） |
| 静默错误率 | ≤ 3.00% | 0.67% ✅（0.67%、0.67%） | 2.00% ✅（1.33%、2.67%） |
| 风险提示误报率（静默错误率护栏） | ≤ 20.00% | 8.45% ✅（9.46%、7.43%） | 10.65% ✅（10.96%、10.34%） |
| 检索召回与进Prompt召回的落差（预算护栏） | ≤ 3.00% | 0.00% ✅（0.00%、0.00%） | 0.00% ✅（0.00%、0.00%） |

**准确率（分组；两轮合计）**

| 范围 | 组 | 逐轮答对 | 平均准确率 | pass^k | 静默错误 | 带标记（其中答对） |
| --- | --- | --- | --- | --- | --- | --- |
| 全部 150 题 | 流水线 | 148/150、148/150 | 98.67% | 148/150（k=2） | 2/300 | 25（25） |
| 全部 150 题 | 循环 | 146/150、145/150 | 97.00% | 145/150（k=2） | 6/300 | 34（31） |
| 单库 125 题 | 流水线 | 124/125、124/125 | 99.20% | 124/125（k=2） | 0/250 | 10（10） |
| 单库 125 题 | 循环 | 123/125、122/125 | 98.00% | 122/125（k=2） | 5/250 | 11（11） |
| 跨库 25 题 | 流水线 | 24/25、24/25 | 96.00% | 24/25（k=2） | 2/50 | 15（15） |
| 跨库 25 题 | 循环 | 23/25、23/25 | 92.00% | 23/25（k=2） | 1/50 | 23（20） |
| 没在第一轮子集里的单库 75 题（判据 c） | 流水线 | 74/75、74/75 | 98.67% | 74/75（k=2） | 0/150 | 5（5） |
| 没在第一轮子集里的单库 75 题（判据 c） | 循环 | 74/75、73/75 | 98.00% | 73/75（k=2） | 3/150 | 7（7） |
| 第一轮子集里的 75 题 | 流水线 | 74/75、74/75 | 98.67% | 74/75（k=2） | 2/150 | 20（20） |
| 第一轮子集里的 75 题 | 循环 | 72/75、72/75 | 96.00% | 72/75（k=2） | 3/150 | 27（24） |

**分类（两轮合计 答对/题次，流水线 → 循环）**：aggregation 48/50 → 49/50；cross_db 48/50 → 46/50；having 50/50 → 50/50；multi_join 50/50 → 46/50；single_table 50/50 → 50/50；time_range 50/50 → 50/50

**答错的题（轮次, 题号）**

- 流水线：r1 q074, r1 q117, r2 q074, r2 q117
- 循环：r1 q049, r1 q050, r1 q108, r1 q117, r2 q049, r2 q050, r2 q073, r2 q108, r2 q117

**配对（同一轮次比；循环变好 / 变差 / 都对 / 都错）**

- 全部 150 题：变好 2、变差 7、都对 289、都错 2；变差 r1 q049, r1 q050, r1 q108, r2 q049, r2 q050, r2 q073, r2 q108；变好 r1 q074, r2 q074
- 单库 125 题：变好 2、变差 5、都对 243、都错 0；变差 r1 q049, r1 q050, r2 q049, r2 q050, r2 q073；变好 r1 q074, r2 q074
- 跨库 25 题：变好 0、变差 2、都对 46、都错 2；变差 r1 q108, r2 q108；变好 无
- 没在第一轮子集里的单库 75 题（判据 c）：变好 2、变差 3、都对 145、都错 0；变差 r1 q050, r2 q050, r2 q073；变好 r1 q074, r2 q074
- 第一轮子集里的 75 题：变好 0、变差 4、都对 144、都错 2；变差 r1 q049, r1 q108, r2 q049, r2 q108；变好 无
- compare.py：300 对，每轮净多答对 -2.5（成本差的区间见 compare/gate.txt）

**判据 c 那 75 题上循环输给流水线的题次（附两组的 SQL）**

- r1 q050：循环 静默=True 标记=False 不符=wrong_values
  - 循环：`wms_db: SELECT s.material_code, s.on_hand_qty FROM stock_snapshot AS s JOIN material AS m ON m.material_code = s.material_code WHERE m.category = '门板' ORDER BY s.material_code`
  - 流水线：`wms_db: SELECT m.material_name, s.on_hand_qty FROM material AS m JOIN stock_snapshot AS s ON m.material_code = s.material_code WHERE m.category = '门板';`
- r2 q050：循环 静默=True 标记=False 不符=wrong_values
  - 循环：`wms_db: SELECT s.material_code, s.on_hand_qty FROM stock_snapshot AS s JOIN material AS m ON m.material_code = s.material_code WHERE m.category = '门板' ORDER BY s.material_code`
  - 流水线：`wms_db: SELECT m.material_code, m.material_name, s.on_hand_qty FROM material AS m JOIN stock_snapshot AS s ON s.material_code = m.material_code WHERE m.category = '门板';`
- r2 q073：循环 静默=True 标记=False 不符=wrong_values
  - 循环：`wms_db: SELECT m.material_name, SUM(b.in_qty) AS total_in_qty FROM batch AS b JOIN material AS m ON m.material_code = b.material_code GROUP BY b.material_code, m.material_name ORDER BY b.material_code`
  - 流水线：`wms_db: SELECT material_code, SUM(in_qty) AS total_in_qty FROM batch GROUP BY material_code;`
- 循环赢了流水线的：r1 q074, r2 q074
- 两组都错的：无

**q049、q108、q117**

| 题 | 组 | 轮 | 答对 | 静默 | 标记 | SQL |
| --- | --- | --- | --- | --- | --- | --- |
| q049 | 流水线 | 1 | True | False | True | `wms_db: SELECT m.material_name, s.on_hand_qty FROM material AS m JOIN stock_snapshot AS s ON m.material_code = s.material_code WHERE m.category = '板材';` |
| q049 | 流水线 | 2 | True | False | False | `wms_db: SELECT m.material_name, s.on_hand_qty FROM material AS m JOIN stock_snapshot AS s ON s.material_code = m.material_code WHERE m.category = '板材';` |
| q049 | 循环 | 1 | False | True | False | `wms_db: SELECT s.material_code, s.on_hand_qty FROM stock_snapshot AS s JOIN material AS m ON m.material_code = s.material_code WHERE m.category = '板材' ORDER BY s.material_code` |
| q049 | 循环 | 2 | False | True | False | `wms_db: SELECT m.material_code, s.on_hand_qty FROM stock_snapshot AS s JOIN material AS m ON m.material_code = s.material_code WHERE m.category = '板材' ORDER BY m.material_code` |
| q108 | 流水线 | 1 | True | False | False | `pm_db: SELECT "project_code" FROM "project" WHERE "actual_cost" > "budget_amt"; ‖ mes_db: SELECT job_no, work_order_id, current_process FROM work_order WHERE job_no IN ('J24001', 'J24003', 'J24006');` |
| q108 | 流水线 | 2 | True | False | False | `pm_db: SELECT "project_code" FROM "project" WHERE "actual_cost" > "budget_amt"; ‖ mes_db: SELECT DISTINCT job_no, current_process FROM work_order WHERE job_no IN ('J24001', 'J24003', 'J24006');` |
| q108 | 循环 | 1 | False | False | True | `pm_db: SELECT project_code FROM project WHERE actual_cost > budget_amt ‖ mes_db: SELECT DISTINCT current_process FROM work_order WHERE job_no IN ('J24001', 'J24003', 'J24006') ORDER BY current_process` |
| q108 | 循环 | 2 | False | False | True | `pm_db: SELECT project_code FROM project WHERE actual_cost > budget_amt ‖ mes_db: SELECT DISTINCT current_process FROM work_order WHERE job_no IN ('J24001', 'J24003', 'J24006') ORDER BY current_process` |
| q117 | 流水线 | 1 | False | True | False | `mes_db: SELECT DISTINCT job_no FROM work_order WHERE work_status = 'finished'; ‖ pm_db: SELECT project_code, contract_amt FROM project WHERE project_code IN ('J24002', 'J24005', 'J24008');` |
| q117 | 流水线 | 2 | False | True | False | `mes_db: SELECT DISTINCT job_no FROM work_order WHERE work_status = 'finished'; ‖ pm_db: SELECT project_code, contract_amt FROM project WHERE project_code IN ('J24002', 'J24005', 'J24008');` |
| q117 | 循环 | 1 | False | False | True | `mes_db: SELECT DISTINCT job_no FROM work_order WHERE work_status = 'finished' ‖ pm_db: SELECT project_code, contract_amt FROM project WHERE project_code IN ('J24002', 'J24005', 'J24008') ORDER BY project_code` |
| q117 | 循环 | 2 | False | True | False | `mes_db: SELECT DISTINCT job_no FROM work_order WHERE work_status = 'finished' ‖ pm_db: SELECT project_code, contract_amt FROM project WHERE project_code IN ('J24002', 'J24005', 'J24008') ORDER BY project_code` |

**成本（每题；对话调用不含 Embedding；耗时只量 pipeline.run）**

| 组 | 题次 | 对话调用 中位 / p95 / 均值 | 耗时 p50 / p95 / 均值（秒） | 进度最大间隔 p95（秒） | 输入 / 输出 / 缓存命中 token（均值） | 失败 / 重试 |
| --- | --- | --- | --- | --- | --- | --- |
| 流水线 | 300 | 5.0 / 9 / 5.60 | 11.6 / 25.6 / 13.8 | 11.3 | 10,890 / 334 / 1,036 | 3 / 3 |
| 循环 | 300 | 4.0 / 7 / 4.51 | 8.6 / 15.2 / 9.6 | 5.1 | 8,834 / 211 / 1,923 | 0 / 0 |

- token 合计（流水线）：{'prompt_tokens': 3267073, 'completion_tokens': 100187, 'cache_read_tokens': 310912, 'reasoning_tokens': 0, 'total_tokens': 3367260}
- token 合计（循环）：{'prompt_tokens': 2650220, 'completion_tokens': 63380, 'cache_read_tokens': 576768, 'reasoning_tokens': 11, 'total_tokens': 2713600}

**循环组**：300 题次；收尾方式 {'submitted': 300}；收尾+没答出 0（0.00%）；轮数 {'n': 300, 'median': 1.0, 'p95': 2, 'mean': 1.18, 'min': 1, 'max': 3}；SQL 次数 {'n': 300, 'median': 1.0, 'p95': 2, 'mean': 1.167, 'min': 1, 'max': 2}；探查 1 次；检查退回 {'aggregation_unrequested': {'item_runs': 4, 'correct_after': 4, 'times': 4}}

**每批（中转站速度看对话调用耗时中位数）**

| 批 | 组 | 轮 | 答对 | 用时（分） | 对话请求 | Embedding | 对话调用耗时中位数（ms） |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 0 | 流水线 | 1 | 148/150 | 32.8 | 838 | 145 | 1814.4 |
| 1 | 循环 | 1 | 146/150 | 23.7 | 677 | 130 | 1875.3 |
| 2 | 循环 | 2 | 145/150 | 24.4 | 677 | 133 | 1926.5 |
| 3 | 流水线 | 2 | 148/150 | 69.0 | 841 | 133 | 1946.0 |

**调用量**：对话请求 3033（上限 4000，成功 3030，HTTP 错误 0，无响应 3）；Embedding 541（上限 900，成功 541）；其他 0；模型调用失败 3、重试 3
