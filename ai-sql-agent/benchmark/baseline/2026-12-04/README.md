# 正式 A/B：流水线对工具循环（2026-12-04）

测的是 `7a2d3ef`（合入 `b7e126d` `feat(sql-agent): loop observability and per-request mode in the console` 的合并提交），
即工具循环（`0116785`）、交付前检查（`870109f`）和循环的可观测都合进来之后的 main。
两组跑的是同一份代码，只差查询模式：`pipeline`（默认）和 `loop`（工具循环）。
结论、条件和分析写在 [docs/evaluation/sql-loop-ab.md](../../../../docs/evaluation/sql-loop-ab.md)。
这里放的是逐题结果、运行脚本和复算方法。

## 结论：不切换，流水线仍是默认

| 切换条件 | 流水线 | 循环 | 要求 | 满足 |
| --- | ---: | ---: | --- | --- |
| 1. 门禁：循环组八条线 | 6/8 过 | 5/8 过 | 全过 | 否 |
| 1. 门禁：总体准确率 | 96.89% | 88.89% | 低不超过 1 个百分点 | 否 |
| 1. 门禁：pass^3 | 72/75 | 66/75 | 不低于流水线 | 否 |
| 2. 难例：每轮平均答对 | 15.33 | 22.67 | 多 5 道以上 | 是 |
| 3. 客户问法：答对 | 18/24 | 7/24 | 不低于流水线 | 否 |
| 4. 静默错误率：门禁 / 难例 / 客户问法 | 3.11% / 8.00% / 25.0% | 7.56% / 2.67% / 54.2% | 三套都不高于流水线 | 否 |
| 5. 成本：每题对话调用中位数 | 5 | 4 | 不超过流水线加 1 | 是 |
| 5. 成本：循环耗时 p95 | — | 23.3 秒 | ≤ 40 秒 | 是 |
| 5. 成本：收尾和没答出合计 | — | 0 | ≤ 5% | 是 |

- 循环多错的题，几乎都错在最后一步「输出什么、怎么输出」：
  - 多带列或换了列：门禁 11 个题次，客户问法 9 道。
  - 改写了取值（`ROUND`、乘 100、`CASE` 翻成中文、按今天算天数）：门禁 8 个题次，客户问法 2 道。
- 难例上循环明显更好：大中间结果那一类，流水线 0/15，循环 15/15。
- 全部数字见 `ab-stats.md`。

## 对照条件

| 项 | 值 |
| --- | --- |
| 代码 | `7a2d3ef`，worktree 干净；两组同一进程、同一提交 |
| model | `gpt-6.2-sol`，chat 与 coder 同一个，provider `openai`，chat 接口（OpenAI 兼容的第三方中转）。<br>循环用 coder 模型，组件名 `agent_loop`。 |
| Embedding | 远端 `Qwen/Qwen3-Embedding-0.6B`，1024 维；16 批都没有退回本地向量（见 `ab-calls.json` 的 `runners`） |
| Rerank | 没有配远端 rerank，用内置的本地重排 |
| 语义层 | 内置演示元数据，`AI_SQL_SEMANTIC_DIR` 置空；不用 pgvector（`AI_SQL_PGVECTOR_DSN` 置空） |
| 模型调用 | 超时 60 秒、reasoning_effort `low`（代码默认）。<br>重试 `AI_SQL_HTTP_MAX_RETRIES=5`、`AI_SQL_HTTP_BACKOFF_BASE_SECONDS=2`、`AI_SQL_HTTP_BACKOFF_MAX_SECONDS=30`，和 `2026-10-16` 一样 |
| 循环预算 | 每题 6 次模型调用、8 条 SQL、60 秒（`AI_SQL_LOOP_MAX_TURNS`、`AI_SQL_LOOP_MAX_SQL_RUNS`、`AI_SQL_LOOP_WALL_CLOCK_S` 的默认值） |
| 题集（sha256 前八位） | `dataset.json` `52b8041f`、`holdout.json` `4623583f`、`thresholds.json` `05198cb9`（三份与 `2026-10-16` 相同）。<br>`hard_cases.json` `5f6c6ab8`、`hard_cases_bizdb.json` `eab24332`、`customer_cases.json` `2b518109`。 |
| 时间（UTC） | 2026-12-04 18:30:58–21:37:57 |

`model-status.json` 是服务自己打过码的模型状态和设置要点，没有地址，也没有 Key。

## 题和顺序

- **门禁子集**：
  - 5 个单库类别各抽 10 题：类别按名字排好，用同一个种子 `20261202` 依次抽。
  - 跨库 25 题全跑。
  - 共 75 题，跑 3 轮。题号见 `ab-calls.json` 的 `gate_ids`。
  - 跨库全跑的原因：按种子抽的 10 道跨库题里正好有 q110、q111，只跑这 10 道，跨库这条线会偏低。
    同一模型的发布门禁里，流水线在这 10 道上是 85%，25 道全算是 90%（那次门禁没有入库）。
- **留出集**：40 条，1 轮。只看字段召回，两组用的是同一套检索。
- **难例**：25 题，3 轮。
  - `hard_cases.json` 的 20 题在演示库上跑。
  - `hard_cases_bizdb.json` 的 5 题（大中间结果）在精简业务库上跑。
- **客户问法**：24 题，1 轮，每一步都比。
- **顺序**：8 对、16 批。
  - 每对里两组一前一后，谁先跑逐对轮换：第 1、3、5、7 对流水线先，第 2、4、6、8 对循环先。
  - 顺序是门禁第 1–3 轮、留出集、难例第 1–3 轮、客户问法，每批的先后见 `ab-stats.md` 末尾的表。
  - 每批都新建评测器，建之前清掉查询时算的向量（建索引的向量留着），后跑的一组不会命中先跑那组留下的缓存。
- **上限**：每个 HTTP 请求发出之前计数，到上限就停。对话 5,300，Embedding 1,300，其他地址 0。

## 调用量

| | 对话请求 | Embedding 请求 |
| --- | ---: | ---: |
| 合计（上限） | 4,220（5,300） | 732（1,300） |
| 成功 | 4,219 | 732 |
| HTTP 错误 / 无响应 | 0 / 1 | 0 / 0 |

- **那一次无响应**：第 5 批（门禁、流水线、第 3 轮）`q123` 的一次规划调用 60 秒超时，重试一次成功，那题答对。
- **token**：按每题 cost 加起来，流水线输入 4.30M、输出 0.15M，循环输入 3.40M、输出 0.10M。
- **中转站速度**：每批对话调用耗时的中位数在 1.89–2.36 秒之间，没有明显变慢。

## 引用前先读

1. **门禁子集不是完整门禁。**
   - 子集里跨库占 1/3（单库 50、跨库 25），完整门禁里只占 1/6，所以混在一起算的几条线会偏向跨库。
   - `ab-stats.md` 里另有按完整门禁组成（单库 125、跨库 25）加权的对照：
     - 静默错误率：流水线 1.89%，循环 6.44%。
     - 误报率：流水线 6.67%，循环 11.40%。
   - 平均进图字段占比没有逐题数据，加不了权。两组都是 40.3–40.5%，略超 40% 的线，两组同样不过。
2. **只有一个模型、一个中转站、一个晚上。**
   - 两组按批交替，时段差会平均落到两组上。
   - 但这份结果不能直接搬到 `gpt-6.1-sol` 或别的模型上。
3. **比的是现在这版循环。**
   - 循环的系统提示词没有流水线那套输出形状的规则，门禁和客户问法上的差距主要来自这一点。
   - 改完提示词要再跑一次，才知道差距还剩多少。
4. **客户问法只有 24 题、1 轮，而且评分很严。**
   - 多输出一列就算错。按 `benchmark/customer.py` 的说法，「多输出了列」的取值是对的。
   - 只把取值或行数不对算作有害的话：流水线有害 1 道，循环 4 道。
5. **仍是演示夹具口径**（同 `2026-10-16`）：内置演示元数据，不是部署用的语义层。

## 目录内容

| 文件 | 是什么 |
| --- | --- |
| `batches/NN-<套件>-<组>-r<轮>.json` | 16 批各自的评测报告，格式同 `run_benchmark`。<br>逐题去掉了 `loop_trace`（工具调用的参数和返回）和 `cost.progress`（进度事件），对错、SQL、步骤、成本都在。<br>门禁批多一份 `gate_values`（这一轮照 `benchmark/gate.py` 算的各项值）。 |
| `ab-calls.json` | 运行脚本的计数：<br>- 题号、批次计划和每批的墙钟、请求数、对话调用耗时中位数；<br>- 逐题的请求数、对错；<br>- `call_counts`：模型调用数，按组件分，含失败和重试；<br>- 循环的收尾事件（`loop_finished`）。<br>原始文件里逐题的 `calls`（每次调用一条）已经压成 `call_counts`，条数不变。 |
| `model-status.json` | 打过码的模型状态和设置要点 |
| `ab-stats.md` | 汇总：五条条件、八条线（含加权对照）、准确率、配对、成本、循环的收尾和退回、每批 |
| `compare/<套件>.txt` | `benchmark.compare` 的配对结果：不一致的配对，以及成本差的 bootstrap 95% 区间 |
| `ab_run.py`、`pilot_instrument.py` | 运行脚本：按批交替跑两组，在 HTTP 层计数和设上限，逐题记下调用和循环收尾 |
| `ab_stats.py` | 汇总脚本：读上面的文件，写出 `ab-stats.md` 和 `compare/` |

没放进来的：
- 2.8 MB 的运行日志。
- 逐次调用的明细。
- 合并后的报告（`merged/`）和 `compare/*.json`：`ab_stats.py` 会重新生成。

## 复算

在 `ai-sql-agent/` 下（不联网、不调模型）：

```bash
PYTHONPATH=src:. .venv/bin/python benchmark/baseline/2026-12-04/ab_stats.py \
  benchmark/baseline/2026-12-04 "$TMPDIR/ab-check"
diff benchmark/baseline/2026-12-04/ab-stats.md "$TMPDIR/ab-check/ab-stats.md"
```

用入库的文件算出来的 `ab-stats.md`，和跑完当时用原始文件算出来的一字不差。三份 `compare/*.txt` 也一样。

## 复现

要调用真实模型，约 4,300 次对话请求、8M token、3 小时，跑之前先安排。
配好模型和远端 Embedding 之后（见 [docs/deployment.zh-CN.md](../../../docs/deployment.zh-CN.md)），在 `ai-sql-agent/` 下：

```bash
AI_SQL_SEMANTIC_DIR= AI_SQL_PGVECTOR_DSN= AI_SQL_HTTP_MAX_RETRIES=5 \
AI_SQL_HTTP_BACKOFF_BASE_SECONDS=2 AI_SQL_HTTP_BACKOFF_MAX_SECONDS=30 \
PYTHONPATH=src:. .venv/bin/python benchmark/baseline/2026-12-04/ab_run.py out/ \
  --chat-cap 5300 --embed-cap 1300 --per-category 10 --rounds 3 --seed 20261202 --full-categories cross_db
PYTHONPATH=src:. .venv/bin/python benchmark/baseline/2026-12-04/ab_stats.py out/
```

- **退出码**：0 跑完，3 模型服务中断，4 没在用远端向量（在调用对话模型之前就停），5 到了上限，6 别的异常。
- **不调模型先验管道**：`--offline --chat-cap 0 --embed-cap 0`。门禁换成冒烟的 4 题，循环组用金标轨迹回放，分数不代表任何东西。
