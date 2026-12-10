# SQL agent: result handles for large intermediate results

[SQL agent](../../ai-sql-agent/README.md#features) · Raw results, in Chinese: [2026-12-09](../../ai-sql-agent/benchmark/baseline/2026-12-09/README.md) · [Pipeline vs. tool loop](sql-loop-ab.md)

In a cross-database plan, the pipeline hands a dependent step the previous step's result as backfill: up to 50 values a column, as a literal `IN` list. Past 50 it withholds the list, and if the step needed it, the answer is flagged `backfill_incomplete`. With `AI_SQL_BACKFILL_HANDLES` on (off by default when this ran), a column with 51–1,000 values gets a result handle instead. The coder writes `order_no IN ({{r1.order_no}})`, and the pipeline expands it into every value before any check runs. One paired run compares the switch off (P0) and on (P1) on the five hard cases with large intermediate results, against criteria fixed before it started.

## Result

All criteria were met. The frozen stats script exited 0 with its fixed conclusion: PR-H2 switches the default on, and deployment is decided separately.

|                                              | Switch off (P0) | Switch on (P1) | Required                  | Met |
| -------------------------------------------- | --------------- | -------------- | ------------------------- | --- |
| All six batches complete                     | —               | —              | exit 0, every batch done  | yes |
| Dependent P1 steps the pipeline recorded     | —               | 15 of 15       | 100%                      | yes |
| a. Correct                                   | 0 of 15         | 15 of 15       | 12 of 15 or more for P1   | yes |
| b. Silent errors                             | 0               | 0              | none for P1               | yes |
| c. Chat calls a question, median             | 10              | 9              | P1 no more than P0        | yes |
| c. Latency, 95th percentile                  | 38.1 s          | 31.4 s         | 40 s or less for P1       | yes |

With the switch on, every second step wrote the handle line at the first attempt. Expansion put in as many values as the first step returned (108, 130, 490, 136 and 241), with no handle errors and no repairs. With the switch off, all 15 runs were flagged `backfill_incomplete`, so none was a silent error. That matches the pipeline in [run 1 of the loop A/B](sql-loop-ab.md#run-1-the-loop-as-merged): 0 of 15 right, 15 of 15 flagged. P1 made one chat call fewer a question, because every P0 second step needed one repair, and used about 8% more input tokens.

## Criteria

Written to the session's shared notes at 19:10:04 UTC, before the run started at 19:27:19 UTC, and hard-coded in [benchmark/backfill_ab_stats.py](../../ai-sql-agent/benchmark/backfill_ab_stats.py). The raw results quote them verbatim, in Chinese.

- **Prerequisites:**
  - The design's three offline legs pass: code, data and pipeline. They were checked by the main session before the run. With the switch on, five assertions on the prompt's wording in `tests/test_backfill_truncation.py` and one on the default fail, as expected.
  - All six batches complete: wrapper exit 0, each batch exactly hard21–25, no degraded answers, chat calls recorded for every question.
  - Every dependent P1 step carries the pipeline's own backfill record.
- **a.** P1 answers 12 of 15 or more right.
- **b.** P1 has no silent errors: no wrong answer without a flag.
- **c.** P1's median chat calls a question is no higher than P0's, and its 95th-percentile latency is 40 s or less.
- **Counting:** chat calls a question are the chat requests counted for it, minus routing calls (none for the hard cases). Latency is the time in `pipeline.run()` (`cost.duration_s`). The 95th percentile is by nearest rank, and every bound includes equality.
- **Use:** the conclusion is the script's exit code: 0 all met, 1 not all met, 3 no conclusion.
  - All met: PR-H2 switches the default on; deployment is decided separately.
  - Any failed: the switch stays off. The five cases are not used to tune prompts for a rerun, because they are the only test set for this tier.

Neither the stats script nor the run wrapper changed after the criteria were written; both hashes are in the raw results.

## Conditions

- **Code:** `def4496`, the merge of PR #56, which added handles behind a switch, off by default. Tracked files were unchanged. Both arms ran in one process on one commit and differed only in `--backfill`, which sets the switch for the run whatever the environment says.
- **Model:** `gpt-6.2-sol` for chat and coder, provider `openai`, through an OpenAI-compatible relay. The masked model status is byte-identical to the loop A/B's.
- **Retrieval:** remote `Qwen/Qwen3-Embedding-0.6B` embeddings at 1,024 dimensions in every batch, with no fallback to local vectors. The built-in demo metadata served as the semantic layer, with no pgvector.
- **Model calls:** a 60 s timeout, `reasoning_effort` `low` (the default), and five retries with a 2–30 s backoff.
- **Cases:** hard21–25 from `benchmark/hard_cases_bizdb.json`, the whole large-intermediate category, three rounds per arm, 30 runs in all. They run on a simplified business database, built from a fixed seed for each batch.
- **Order:** six batches: P0 round 1, P1 round 1, P1 round 2, P0 round 2, P0 round 3, P1 round 3. Every batch builds a fresh evaluator and drops the query vectors cached by the batch before, keeping the 73 index vectors.
- **Caps:** every HTTP request is counted before it is sent. The run stops at 400 chat requests, 80 embedding requests, and none to any other address.
- **Not run:** the gate, the customer phrasings, the other hard cases and the held-out set.
  - The switch changes only steps that get more than 50 values a column from the step before.
  - Across every committed batch of the loop A/B, `benchmark/backfill_audit.py` finds such steps in hard21–25 only.
  - That is an offline argument; no real-model run checked it.
- **Time:** 2026-12-09, 19:27–19:42 UTC.

## Reproduce

From `ai-sql-agent/`, the stats can be recomputed from the committed files, offline:

```bash
PYTHONPATH=src:. .venv/bin/python -m benchmark.backfill_ab_stats benchmark/baseline/2026-12-09 \
  --out "$TMPDIR/backfill-check"
```

The run spent 279 chat requests, 0.55M tokens and 15 minutes. With a model and remote embeddings configured:

```bash
AI_SQL_SEMANTIC_DIR= AI_SQL_PGVECTOR_DSN= AI_SQL_HTTP_MAX_RETRIES=5 \
AI_SQL_HTTP_BACKOFF_BASE_SECONDS=2 AI_SQL_HTTP_BACKOFF_MAX_SECONDS=30 \
PYTHONPATH=src:. .venv/bin/python benchmark/baseline/2026-12-09/ab_run.py out/ --chat-cap 400 --embed-cap 80
PYTHONPATH=src:. .venv/bin/python -m benchmark.backfill_ab_stats out/
```

`--offline --chat-cap 0 --embed-cap 0` replaces the planner and SQL generation with the golden replay in `benchmark/golden_pipeline.py`, to check the harness without a model.

## Per case

| Case   | Question, translated                                         | Databases        | First-step values | Switch off, 3 rounds | Switch on, 3 rounds        |
| ------ | ------------------------------------------------------------ | ---------------- | ----------------: | -------------------- | -------------------------- |
| hard21 | Total contract amount of the orders produced as rush jobs    | prod_db → erp_db | 108               | 3 wrong, all flagged | 3 right, round 1 flagged   |
| hard22 | Orders with a missing-parts report, by order status          | svc_db → erp_db  | 130               | 3 wrong, all flagged | 3 right                    |
| hard23 | Of the orders signed in 2026, how many are still in production | erp_db → prod_db | 490             | 3 wrong, all flagged | 3 right, all flagged       |
| hard24 | Of the orders worth 100,000 or more, how many were delivered | erp_db → svc_db  | 136               | 3 wrong, all flagged | 3 right, round 1 flagged   |
| hard25 | Orders shipped by carrier, by current production step        | svc_db → prod_db | 241               | 3 wrong, all flagged | 3 right                    |

All 15 pairs went P1's way. A run took 23.4–38.1 s with the switch off and 21.0–31.4 s with it on.

## Second steps

Reported only, not judged.

|                                                   | Switch off | Switch on     |
| ------------------------------------------------- | ---------- | ------------- |
| Path                                              | flagged 15 | handle 15     |
| Handle line in the first SQL, before any repair   | 0 of 15    | 15 of 15      |
| Handle errors                                     | none       | none          |
| Steps repaired / repairs                          | 15 / 15    | 0 / 0         |
| Executed SQL, median / largest                    | 161 / 344 bytes | 1,894 / 6,490 bytes |
| Runs with a risk flag                             | 15         | 5, all right  |

With the switch off:
- In all 15 runs, the coder's first SQL bound the order numbers to a named parameter, such as `json_each(:step1_order_nos_json)`.
  - With nothing to bind, SQLite raised "Incorrect number of bindings supplied", and one repair followed each time.
  - This comes from the run log, which is not committed.
- After the repair, 14 runs filtered on an empty list, `order_no IN (SELECT value FROM json_each('[]'))`. In round 2, hard23 dropped the filter and counted every order in production.
- In run 1 of the loop A/B, the pipeline wrote the same empty list in 12 of these 15 runs, and `WHERE 0`, a commented `NULL` or no filter in the other three.
- All 15 carried `backfill_incomplete`. Other reasons: `semantic_mismatch` 5 times, `aggregation_unrequested` 3 times, `empty_result` once.

With the switch on:
- All 15 wrote `order_no IN ({{r1.order_no}})`, which was expanded before every check. No executed SQL kept a `{{`.
- The executed SQL grows with the values: hard23's 490 order numbers came to 6,474–6,490 bytes.
- In round 1, hard21 summed over a `SELECT DISTINCT order_no, contract_amount` subquery, with the same result.
- All five risk flags were false alarms on right answers:
  - hard23 carried `aggregation_unrequested` in every round, and `semantic_mismatch` too in rounds 1 and 2. It asks "how many", and the loop's right answers to it carried the same flag in the loop A/B.
  - hard21 and hard24 carried `cardinality_deviation` in round 1.

## Cost

|                                               | Switch off                  | Switch on                   |
| --------------------------------------------- | --------------------------- | --------------------------- |
| Chat calls a question, median / p95           | 10 / 10                     | 9 / 9                       |
| Calls a question, by component                | keywords 1, thinking 5–6, coder 3 | keywords 1, thinking 5–6, coder 2 |
| Latency, median / p95                         | 32.8 / 38.1 s               | 28.0 / 31.4 s               |
| Input tokens a question, mean                 | 16,877                      | 18,278                      |
| Tokens, input / output / cached               | 253,152 / 11,781 / 58,752   | 274,175 / 10,664 / 64,384   |

- The coder call the switch saves is the repair.
- By component, input plus output: thinking rose from 187,899 to 213,599 tokens, and coder fell from 54,184 to 48,379.
- **Calls:**
  - 279 chat requests (cap 400): 147 for P0, 132 for P1.
  - 40 embedding requests (cap 80): 25 for P0, 15 for P1. Ten of P0's indexed the schema in the first batch.
  - All succeeded at the first attempt, with no retries.
- The median chat call per batch took 2.05–2.30 s, against 1.81–1.95 s in run 3 of the loop A/B.

## Decision

By the rule fixed with the criteria, PR-H2 switches the default on, and deployment is decided separately. This record changes nothing: the default, the deployment and the console stay as they were. PR-H2 also has to update the six test assertions noted under Criteria, which assume the switch is off.

[#61](https://github.com/heyemlee/ai-helpdesk/pull/61) (PR-H2) switched the default on. Deployment is still decided separately.

## Read before citing

- **One model, one relay, one evening.** `gpt-6.2-sol`, through the relay of the loop A/B. The result does not carry over to another model.
- **Five cases in three rounds, and they are the only test set for this tier.** The criteria are thresholds and directions fixed in advance, with no significance test. Tuning prompts on these five would use them up as a test.
- **Narrow coverage.** Every case has two steps joined on `order_no`, with 108–490 values from the first. Not covered:
  - chains of three steps;
  - more than 1,000 values: no handle even with the switch on, so still flagged;
  - a first step whose own result was truncated;
  - execution on PostgreSQL.
- **Not a deployed database.** A simplified SQLite business database built from a fixed seed, with the built-in demo metadata as the semantic layer.
- **The gate and the customer phrasings were not rerun.** That the switch cannot reach them rests on the trigger audit, not on a measurement.
- **False alarms.** 5 of P1's 15 right answers carried a risk flag. With the switch on, such questions will more often come back right but flagged.
- **Cost on five cases only.** One call fewer a question, about 8% more input tokens.
