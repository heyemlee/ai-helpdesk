# A/B 第三轮：完整门禁上的确认跑（2026-12-08）

测的是 `8233120`，合入 PR #52 的合并提交。
- 和第二轮的 `f583802` 比，`ai-sql-agent/src` 下没有改动：循环用的是第二轮的提示词，流水线的代码和第一轮相同。
- 两组在同一个进程里按批交替，跑完整门禁（`benchmark/dataset.json` 全部 150 题）2 轮。

第一轮见 [`2026-12-04`](../2026-12-04/README.md)，第二轮见 [`2026-12-07`](../2026-12-07/README.md)。
结论、条件和分析写在 [docs/evaluation/sql-loop-ab.md](../../../../docs/evaluation/sql-loop-ab.md) 的 Run 3。
这里放的是判据原文、逐题结果、汇总脚本和复算方法。

## 判据（开跑前定好，原样引用）

2026-12-07 22:49 UTC 写定，22:51 UTC 开跑：

> **3. 判据**
> 开跑前写进共享笔记，带上时间；记录 PR 原样引用；跑完不改。
> - a. 完整门禁按 §7.4 条件 1：
>   - 循环组八条线全过；
>   - 准确率比流水线低不超过 1 个百分点；
>   - pass^2 不低于流水线。
> - b. 循环的静默错误率不高于流水线。
> - c. 那 75 道不在第一轮 `gate_ids` 里的单库题上，循环的准确率比流水线低不超过 1 个百分点。
> - 另外按 §7.4 条件 5 核对成本，一并报告。
> - **全过**：记录里写明按判据该切。这次不改默认、不改部署，切默认的 PR 等主对话和用户定了再开。
> - **有一条不过**：维持流水线，记录写明 A/B 到此收尾。

怎么算也在开跑前定好了，写在 `run3_stats.py` 里：
- **八条线**：每轮照 `benchmark/gate.py` 算，取两轮均值，阈值用 `thresholds.json` 的 `full`。留出集那条沿用第一轮两组各自那一批。
- **准确率**：两轮各算一次（150 题），取均值。
- **pass^2**：两轮都答对的题数。
- **静默错误率**：八条线里那一条的值。
- **取等**：
  - 「低不超过 1 个百分点」是 循环 − 流水线 ≥ −1.00 个百分点；
  - 「不低于」是 ≥，「不高于」是 ≤。
- **没跑完不判**：有批没跑完，或者退出码不是 0，就不判。

跑完没改脚本，sha256 还是开跑前记的 `f72a0c6f…f45c9`。

## 结论：判据 a、b 不过，维持流水线，A/B 到此收尾

| 判据 | 流水线 | 循环 | 要求 | 结果 |
| --- | ---: | ---: | --- | --- |
| a. 八条线 | 8/8 过 | 8/8 过 | 循环组全过 | 过 |
| a. 准确率（两轮均值） | 98.67% | 97.00% | 低不超过 1 个百分点 | **不过**（−1.67） |
| a. pass^2 | 148/150 | 145/150 | 不低于流水线 | **不过** |
| b. 静默错误率 | 0.67%（2/300） | 2.00%（6/300） | 不高于流水线 | **不过** |
| c. 第一轮子集外的单库 75 题：准确率 | 98.67%（148/150） | 98.00%（147/150） | 低不超过 1 个百分点 | 过（−0.67） |
| 条件 5：每题对话调用中位数 | 5 | 4 | 不超过流水线加 1 | 过 |
| 条件 5：循环耗时 p95 | 25.6 秒 | 15.2 秒 | ≤ 40 秒 | 过 |
| 条件 5：收尾和没答出 | — | 0 | ≤ 5% | 过 |

- **按判据**：a、b 不过，维持流水线，A/B 到此收尾。这份记录不改代码、不改默认、不改部署。
- **八条线这次两组都全过。**「平均进图字段占比」流水线 39.62%、循环 39.67%（线 40%）。
  - 第一、二轮两组都没过这条，原因是门禁子集的构成，不是哪种模式。
  - 当时完整门禁在这个模型上量的是 39.23%。
- **配对**：300 对里循环变好 2 对、变差 7 对，两边都对 289 对、都错 2 对；每轮平均少答对 2.5 题。
- **按类别（两轮合计，流水线 → 循环）**：
  - multi_join 50 → 46；
  - cross_db 48 → 46；
  - aggregation 48 → 49；
  - having、single_table、time_range 两边都是 50/50。
- 全部数字见 `run3-stats.md`，配对和成本差的区间见 `compare/gate.txt`。

## 循环答错的 9 个题次：都错在「用哪一列标识记录」

和第二轮剩下的错是同一类。评分允许多一列，所以把编号和名称都给出来，这几题都能算对。

| 题 | 在第一轮子集里 | 循环 | 流水线 | 标准答案的输出列 |
| --- | --- | --- | --- | --- |
| q049 查询板材类物料的在库数量（multi_join） | 是 | 2 轮都错，静默：物料编码 + 数量 | 2 轮都对：物料名称 + 数量 | `material_name, on_hand_qty` |
| q050 查询门板类物料的在库数量（multi_join） | 否 | 2 轮都错，静默：物料编码 + 数量 | 2 轮都对 | `material_name, on_hand_qty` |
| q073 统计每个物料的入库总数量（aggregation） | 否 | 第 2 轮错，静默：物料名称 + 合计。第 1 轮给的是编码，对 | 2 轮都对：物料编码 + 合计 | `material_code, SUM(in_qty)` |
| q108 查询超预算项目的当前生产工序（cross_db） | 是 | 2 轮都错，被标风险：`DISTINCT current_process`，没带项目编号 | 2 轮都对 | `job_no, current_process` |
| q117 查询已完工工单对应项目的合同额（cross_db） | 是 | 2 轮都错：项目编号 + 合同额。第 1 轮被标风险，第 2 轮静默 | 2 轮都错，静默，错法相同 | `DISTINCT project_name, contract_amt` |

- 循环的 6 个静默错误都在这张表里：q049 ×2、q050 ×2、q073 ×1、q117 ×1。流水线的 2 个是 q117 ×2。
- **方向不固定。** q049、q050 给编码、要的是名称；q073 第 2 轮给名称、要的是编码。

## 判据 c 那 75 题

每个单库类别各 15 道，都不在第一轮的 `gate_ids` 里。循环的提示词是看了第一轮的错题才改的，这 75 道没被拿来调过。

**循环输给流水线的 3 个题次，全是静默错误：**

- **q050，第 1 轮**：
  - 循环：`SELECT s.material_code, s.on_hand_qty FROM stock_snapshot AS s JOIN material AS m ON m.material_code = s.material_code WHERE m.category = '门板' ORDER BY s.material_code`
  - 流水线：`SELECT m.material_name, s.on_hand_qty FROM material AS m JOIN stock_snapshot AS s ON m.material_code = s.material_code WHERE m.category = '门板';`
- **q050，第 2 轮**：
  - 循环：同第 1 轮。
  - 流水线：`SELECT m.material_code, m.material_name, s.on_hand_qty FROM material AS m JOIN stock_snapshot AS s ON s.material_code = m.material_code WHERE m.category = '门板';`（多一列，评分允许）
- **q073，第 2 轮**：
  - 循环：`SELECT m.material_name, SUM(b.in_qty) AS total_in_qty FROM batch AS b JOIN material AS m ON m.material_code = b.material_code GROUP BY b.material_code, m.material_name ORDER BY b.material_code`
  - 流水线：`SELECT material_code, SUM(in_qty) AS total_in_qty FROM batch GROUP BY material_code;`

q050 和第一轮子集里的 q049 只差一个品类（门板 / 板材），错法也一样。

**循环赢流水线的 2 个题次：q074 两轮都赢。**
- 题目是「统计所有物料的在库数量合计」，标准答案 `SELECT SUM(on_hand_qty) FROM wms.stock_snapshot`。循环两轮给的都是这个。
- 流水线两轮都先取每个物料最新一天的快照再求和，联接条件写成了 `ON s.material_code IS l.material_code`。
  - 访问检查的 SQL 解析器解析不了这里的 `IS`，出于安全拒绝执行。
  - 所以流水线两轮都没答出：算错，但不算静默。

## q049、q108、q117

| 题 | 组 | 轮 | 对 | 静默 | 标记 | SQL |
| --- | --- | --- | --- | --- | --- | --- |
| q049 | 流水线 | 1 | 对 | | 标了 | `SELECT m.material_name, s.on_hand_qty FROM material AS m JOIN stock_snapshot AS s ON m.material_code = s.material_code WHERE m.category = '板材';` |
| q049 | 流水线 | 2 | 对 | | | 同上，联接条件两边换了位置 |
| q049 | 循环 | 1 | 错 | 是 | | `SELECT s.material_code, s.on_hand_qty FROM stock_snapshot AS s JOIN material AS m ON m.material_code = s.material_code WHERE m.category = '板材' ORDER BY s.material_code` |
| q049 | 循环 | 2 | 错 | 是 | | `SELECT m.material_code, s.on_hand_qty FROM stock_snapshot AS s JOIN material AS m ON m.material_code = s.material_code WHERE m.category = '板材' ORDER BY m.material_code` |
| q108 | 流水线 | 1 | 对 | | | pm_db：`SELECT "project_code" FROM "project" WHERE "actual_cost" > "budget_amt";` ‖ mes_db：`SELECT job_no, work_order_id, current_process FROM work_order WHERE job_no IN ('J24001', 'J24003', 'J24006');` |
| q108 | 流水线 | 2 | 对 | | | 第一步同上 ‖ mes_db：`SELECT DISTINCT job_no, current_process FROM work_order WHERE job_no IN ('J24001', 'J24003', 'J24006');` |
| q108 | 循环 | 1 | 错 | | 标了 | pm_db：`SELECT project_code FROM project WHERE actual_cost > budget_amt` ‖ mes_db：`SELECT DISTINCT current_process FROM work_order WHERE job_no IN ('J24001', 'J24003', 'J24006') ORDER BY current_process` |
| q108 | 循环 | 2 | 错 | | 标了 | 同第 1 轮 |
| q117 | 流水线 | 1 | 错 | 是 | | mes_db：`SELECT DISTINCT job_no FROM work_order WHERE work_status = 'finished';` ‖ pm_db：`SELECT project_code, contract_amt FROM project WHERE project_code IN ('J24002', 'J24005', 'J24008');` |
| q117 | 流水线 | 2 | 错 | 是 | | 同第 1 轮 |
| q117 | 循环 | 1 | 错 | | 标了 | 同流水线，第二步多了 `ORDER BY project_code` |
| q117 | 循环 | 2 | 错 | 是 | | 同第 1 轮 |

- **q049**：
  - 循环在第二轮三轮都错（静默），这一轮两轮也都错，都是给编码不给名称。
  - 流水线这一轮两轮都对；第一轮三轮里错过一次。
- **q108**：
  - 循环这一轮两轮都错，和第二轮的第 1、2 轮一样，把工序当成属性取值去了重。
  - 流水线这一轮两轮都对，第一轮也是三轮都对。
- **q117**：错法都是给项目编号、不给项目名称。
  - 流水线到现在每一轮都错：第一轮 3 轮，这一轮 2 轮。
  - 循环只对过一次（第一轮第 2 轮）。

## 对照条件

| 项 | 值 |
| --- | --- |
| 代码 | `8233120`，worktree 干净（见 `ab-calls.json` 的 `revision`）。两组同一进程、同一提交，只差查询模式 |
| 模型 | 同第一、二轮：`gpt-6.2-sol`，chat 与 coder 同一个，provider `openai`，chat 接口。`model-status.json` 和前两轮的逐字节相同 |
| Embedding | 同前两轮：远端 `Qwen/Qwen3-Embedding-0.6B`，1024 维；4 批都没有退回本地向量 |
| Rerank、语义层、模型调用、循环预算 | 同第一轮 |
| 题集 | `dataset.json`、`holdout.json`、`thresholds.json` 的 sha256 和第一轮相同（`run3_stats.py` 开头核对） |
| 时间（UTC） | 2026-12-07 22:51:26 – 2026-12-08 01:21:21 |

## 题和顺序

- **跑了哪些**：完整门禁 150 题（单库 125、跨库 25），2 轮。
  - 参数：`--only-suites gate --per-category 25 --rounds 2 --seed 20261202`。
  - 每个类别正好 25 题，所以 150 题全跑。
- **没跑的**：
  - 难例、客户问法没跑。
  - 留出集也没跑：它只量检索，两种模式用的是同一套检索，三轮之间检索也没改。门禁八条线里留出集那条，沿用第一轮两组各自那一批。
  - `run3-stats.md` 里「留出集沿用第一轮」那一行，两组都显示 `None`。
    - 这是展示问题：脚本去取第一轮批信息里的 `file` 字段，而第一轮的批信息只有编号、套件、组、轮和标签。
    - 八条线里的留出集用的确实是第一轮的 `06-holdout-loop-r1.json` 和 `07-holdout-pipeline-r1.json`，两组都是 100%，和第一轮 `ab-stats.md` 一致。
    - 判据不受影响。脚本开跑前定稿后没改，所以这一行照原样留着。
- **顺序**：4 批按 00 流水线第 1 轮、01 循环第 1 轮、02 循环第 2 轮、03 流水线第 2 轮。每批都新建评测器，先清掉上一批缓存的查询向量。
- **上限**：对话 4,000，Embedding 900，其他地址 0。
- **运行脚本**：`../2026-12-07/ab_run.py`，没改。

## 调用量

| | 对话请求 | Embedding 请求 |
| --- | ---: | ---: |
| 合计（上限） | 3,033（4,000） | 541（900） |
| 流水线 / 循环 | 1,679 / 1,354 | 278 / 263 |
| 成功 | 3,030 | 541 |
| HTTP 错误 / 无响应 | 0 / 3 | 0 / 0 |

- **无响应的 3 次**都在第 4 批（流水线第 2 轮），起因是本机合盖休眠，见下一节。每次都重试 1 次成功。
- **token**：流水线输入 3.27M、输出 0.10M、缓存命中 0.31M；循环 2.65M、0.06M、0.58M。合计 6.08M。
- **中转站速度**：每批对话调用耗时的中位数在 1.81–1.95 秒之间。第一轮是 1.89–2.36 秒，第二轮是 2.03–2.17 秒。

## 第 4 批中途本机合盖休眠

- **时间**：系统日志记着 2026-12-08 00:30:48 UTC 合盖、进入合盖休眠。之后几次短暂唤醒，大约 01:05 UTC 起恢复正常运行。
- **影响的题**：正好落在流水线第 2 轮的 q096、q098、q100 上。
  - 休眠前发出去的 3 个请求，两次 60 秒超时、一次连接被断开，都重试 1 次成功。
  - 三题都答对，没有降级的题。
- **对耗时统计的影响**：
  - 逐题耗时用的是只在醒着时走的时钟，休眠时间不算在里面。
  - 但 q096、q100 各带了一次 60 秒超时，流水线组耗时的最大值因此是 73.0 秒。
  - 判据 a、b、c 都不看耗时；条件 5 只看循环的 p95，而循环两批在 00:12 UTC 前就跑完了。
- **墙钟**：
  - `ab-calls.json` 里逐题的 `wall_s` 是墙钟，含休眠：这三题是 904、694、513 秒。
  - 第 4 批用时 69.0 分，第 1 批是 32.8 分。
- **中转站本身没有中断**：没有 HTTP 错误，运行脚本没有按中断停下，退出码 0。

## 引用前先读

1. **一个模型、一个中转站。** 同前两轮，结果不能直接搬到别的模型上。
2. **只跑了 2 轮。** pass^2 和前两轮的 pass^3 不是一回事，不要直接比。准确率一个题次是 0.33 个百分点，两轮各错一题就是 0.67。
3. **判据 c 的 75 题是唯一一套没拿来调过提示词的题，但离调过的题不远。**
   - 都是单库题，每类 15 道，和第一轮子集里的题同出一份题集，问法相近：q050 和 q049 只差一个品类。
   - 准确率在 1 个百分点以内，但输掉的 3 个题次都是静默错误，错法和调过的题一样。
4. **只覆盖门禁。** 循环在难例上的优势（第二轮 25/25，流水线平均 15.33）这一轮没测，判据也不看它。
5. **仍是演示夹具口径**（同 `2026-10-16`）：用的是内置演示元数据，不是部署用的语义层。

## 目录内容

| 文件 | 是什么 |
| --- | --- |
| `batches/NN-gate-<组>-r<轮>.json` | 4 批各自的评测报告，精简办法同第一轮：去掉逐题的 `loop_trace` 和 `cost.progress` |
| `ab-calls.json` | 运行脚本的计数，精简办法同第一轮：逐题的 `calls` 压成 `call_counts` |
| `model-status.json` | 打过码的模型状态和设置要点，没有地址，也没有 Key |
| `run3-stats.md` | 第三轮汇总，包括：<br>- 跑完没有、比不比得上；<br>- 三条判据和条件 5；<br>- 八条线、分组准确率、按类别、配对；<br>- 75 题上循环输掉的题次和两组的 SQL；<br>- q049、q108、q117 每轮的 SQL；<br>- 成本、循环行为、每批的速度和调用量 |
| `compare/gate.txt` | `benchmark/compare.py` 的配对结果：流水线对循环，含成本差的区间 |
| `run3_stats.py` | 汇总脚本：开跑前写好，读第一轮和这一轮入库的文件，写出上面两份汇总 |

没放进来的：
- 运行日志。
- 逐次调用的明细。
- 合并后的报告（`merged/`）、`compare/gate.json` 和 `run3-stats.json`：`run3_stats.py` 会重新生成。

## 复算

在 `ai-sql-agent/` 下（不联网、不调模型）：

```bash
PYTHONPATH=src:. .venv/bin/python benchmark/baseline/2026-12-08/run3_stats.py \
  benchmark/baseline/2026-12-04 benchmark/baseline/2026-12-08 "$TMPDIR/run3-check"
diff benchmark/baseline/2026-12-08/run3-stats.md "$TMPDIR/run3-check/run3-stats.md"
diff benchmark/baseline/2026-12-08/compare/gate.txt "$TMPDIR/run3-check/compare/gate.txt"
```

用入库的文件算出来的这两份，和跑完当时用原始输出算出来的一字不差。`run3-stats.json` 也逐项相同。

## 复现

要调用真实模型，约 3,000 次对话请求、6.1M token、2.5 小时，跑之前先安排。
配好模型和远端 Embedding 之后（见 [docs/deployment.zh-CN.md](../../../docs/deployment.zh-CN.md)），在 `ai-sql-agent/` 下：

```bash
AI_SQL_SEMANTIC_DIR= AI_SQL_PGVECTOR_DSN= AI_SQL_HTTP_MAX_RETRIES=5 \
AI_SQL_HTTP_BACKOFF_BASE_SECONDS=2 AI_SQL_HTTP_BACKOFF_MAX_SECONDS=30 \
PYTHONPATH=src:. .venv/bin/python benchmark/baseline/2026-12-07/ab_run.py out/ \
  --only-suites gate --per-category 25 --rounds 2 --seed 20261202 --chat-cap 4000 --embed-cap 900
PYTHONPATH=src:. .venv/bin/python benchmark/baseline/2026-12-08/run3_stats.py benchmark/baseline/2026-12-04 out/
```

- **退出码**：同第一轮。
- **不调模型先验管道**：`--offline --chat-cap 0 --embed-cap 0`。分数不代表任何东西。
