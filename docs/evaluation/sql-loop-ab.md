# SQL agent: pipeline vs. tool loop

[SQL agent](../../ai-sql-agent/README.md#features) · [Raw results, in Chinese](../../ai-sql-agent/benchmark/baseline/2026-12-04/README.md) · [Tool-loop A/B in the support agent](tool-loop-ab.md)

After retrieval, the SQL agent can answer in two ways. The pipeline (`AI_SQL_AGENT_MODE=pipeline`, the default) plans one step per data source, has the coder model write each step's SQL, checks it and runs it. The tool loop (`loop`) gives the coder model three tools, `search_schema`, `run_sql` and `submit`, and lets it pick the next step from what each one returns, within a fixed budget; a step on another database takes the earlier result as a `{{rK.column}}` reference inside `IN ( )`. Before an answer is accepted, pre-delivery checks can send it back to the model, once per check and statement. This run compares the two modes on the same questions, pair by pair, and checks the five conditions the loop has to meet to become the default.

## Result

The pipeline stays the default. The loop meets two of the five conditions, hard cases and cost, and misses the other three.

| Condition                                       | Pipeline              | Loop                  | Required                         | Met |
| ----------------------------------------------- | --------------------- | --------------------- | -------------------------------- | --- |
| 1. Gate: the eight release-gate lines           | 6 of 8 pass           | 5 of 8 pass           | all eight pass for the loop      | no  |
| 1. Gate: overall accuracy                       | 96.89%                | 88.89%                | at most 1 point below            | no  |
| 1. Gate: pass^3                                 | 72 of 75              | 66 of 75              | no lower                         | no  |
| 2. Hard cases: correct per round                | 15.33                 | 22.67                 | 5 more or better                 | yes |
| 3. Customer phrasings: correct                  | 18 of 24              | 7 of 24               | no lower                         | no  |
| 4. Silent error rate: gate / hard / customer    | 3.11% / 8.00% / 25.0% | 7.56% / 2.67% / 54.2% | no higher in any of the three    | no  |
| 5. Cost: median model calls a question          | 5                     | 4                     | at most one more                 | yes |
| 5. Cost: loop latency, 95th percentile          | —                     | 23.3 s                | 40 s or less                     | yes |
| 5. Cost: loop runs that hit the budget or gave no answer | —            | 0                     | 5% or less                       | yes |

The loop lost at the last step: where it was wrong and the pipeline right, the error was in what it output, not in its filters or joins. It added or swapped columns (11 gate runs, 9 customer questions) or rewrote the values it returned (8 gate runs, 2 customer questions). Where the pipeline is weak, the loop was clearly better: on large intermediate results it went from 0 of 15 to 15 of 15.

## Conditions

- **Code:** `7a2d3ef`, the main branch after the tool loop (`0116785`), its pre-delivery checks (`870109f`) and its observability (`b7e126d`) were merged. A clean worktree; both arms in one process, differing only in the query mode.
- **Model:** `gpt-6.2-sol` for chat and coder, provider `openai`, through an OpenAI-compatible relay. The loop uses the coder model.
  - `gpt-6.2-sol` had just become available on the relay and was chosen for this run. Before this run, an interface probe and a small pilot on it behaved as they had on `gpt-6.1-sol`, with no item changing its result, and the pipeline passed the full release gate on this model in two rounds on the same commit, cross-database accuracy exactly on the 90% line. That gate run is not in the repository.
  - A same-code control on `gpt-6.1-sol` was started and stopped; it is not part of this record.
  - The run compares modes, not models, so both arms use the same one. Production stayed on `gpt-6.1-sol`; only a copy of the settings was changed for the run.
- **Retrieval:** remote `Qwen/Qwen3-Embedding-0.6B` embeddings at 1,024 dimensions in every batch, with no fallback to local vectors; the built-in local rerank; the built-in demo metadata as the semantic layer (`AI_SQL_SEMANTIC_DIR` empty) and no pgvector.
- **Model calls:** a 60 s timeout, `reasoning_effort` `low` (the default), and five retries with a 2–30 s backoff, as in the [2026-10-16 gate](../../ai-sql-agent/benchmark/baseline/2026-10-16/README.md).
- **Loop budget:** the defaults, six model calls, eight SQL statements and 60 s a question.
- **Cases** (file hashes in the raw results):
  - Gate subset: 10 tasks from each single-database category, drawn with seed `20261202`, plus all 25 cross-database tasks; 75 tasks, three rounds. All cross-database tasks run because the seeded ten happened to include q110 and q111: on the gate run above, the pipeline scored 85% on those ten and 90% on all 25.
  - Held-out phrasings: 40, one round. They measure column recall only, and both arms share the same retrieval.
  - Hard cases: 25, three rounds. Twenty run on the demo databases, and five with large intermediate results on a slimmed business database.
  - Customer phrasings: 24, one round, with every step compared against the gold.
  - 364 item runs per arm, 728 in all.
- **Order:** 16 batches in eight pairs. Within a pair one arm runs after the other, and which goes first alternates: the pipeline in pairs 1, 3, 5 and 7, the loop in the others. Every batch builds a fresh evaluator and first drops the query vectors cached by the batch before, keeping the index vectors, so the second arm never reuses the first arm's query embeddings.
- **Caps:** every HTTP request is counted before it is sent, and the run stops at a cap: 5,300 chat requests, 1,300 embedding requests, and none to any other address.

## Reproduce

From `ai-sql-agent/`, every number below can be recomputed from the committed files, offline:

```bash
PYTHONPATH=src:. .venv/bin/python benchmark/baseline/2026-12-04/ab_stats.py \
  benchmark/baseline/2026-12-04 "$TMPDIR/ab-check"
```

A new run spends about 4,300 chat requests, 8M tokens and three hours. With a model and remote embeddings configured:

```bash
AI_SQL_SEMANTIC_DIR= AI_SQL_PGVECTOR_DSN= AI_SQL_HTTP_MAX_RETRIES=5 \
AI_SQL_HTTP_BACKOFF_BASE_SECONDS=2 AI_SQL_HTTP_BACKOFF_MAX_SECONDS=30 \
PYTHONPATH=src:. .venv/bin/python benchmark/baseline/2026-12-04/ab_run.py out/ \
  --chat-cap 5300 --embed-cap 1300 --per-category 10 --rounds 3 --seed 20261202 --full-categories cross_db
PYTHONPATH=src:. .venv/bin/python benchmark/baseline/2026-12-04/ab_stats.py out/
```

## Run 1: the loop as merged

Commit `7a2d3ef`, 2026-12-04, 18:31–21:38 UTC. All 16 batches completed. 4,220 chat requests: one timed out after 60 s and succeeded on retry, the rest succeeded at once. 732 embedding requests, all successful.

### Gate subset

| Line                                    | Threshold   | Pipeline | Loop                   |
| --------------------------------------- | ----------- | -------- | ---------------------- |
| Column recall, evaluation set           | 95% or more | 100%     | 100%                   |
| Column recall, held-out set             | 85% or more | 100%     | 100%                   |
| Share of columns sent to the model      | 40% or less | 40.32% ✗ | 40.45% ✗               |
| Single-database accuracy                | 85% or more | 99.33%   | 92.67%                 |
| Cross-database accuracy                 | 90% or more | 92.00%   | 81.33% ✗ (80, 84, 80)  |
| Silent error rate                       | 3% or less  | 3.11% ✗  | 7.56% ✗                |
| Correct answers flagged as risky        | 20% or less | 10.09%   | 16.52%                 |
| Gap between retrieval and prompt recall | 3 points or less | 0   | 0                      |

The column-share line fails for both arms, most likely because of the subset's mix; the full gate on this model measured 39.23%. Cross-database tasks are a third of the subset and a sixth of the full gate, so the pooled lines lean toward them. Reweighted to the full gate's mix of 125 single-database and 25 cross-database tasks: accuracy 98.11% against 90.78%, silent errors 1.89% against 6.44%, false alarms 6.67% against 11.40%.

By category, correct out of three rounds: aggregation 30 → 25 of 30, multi_join 29 → 24 of 30, cross_db 69 → 61 of 75; having, single_table and time_range 30 of 30 in both.

Of 225 pairs, the loop did better in 1 (q117, round 2) and worse in 19; both were right in 199 and both wrong in 6, which comes to 6.0 fewer correct a round. The six both got wrong: q110 in every round (both add `job_no`, as in the 2026-10-16 baseline), q117 in rounds 1 and 3 (both return the project code instead of its name), and q049 in round 3.

### Where the loop lost

All 19 runs the loop lost on the gate went wrong in the final output:

| Kind                      | Runs | Tasks |
| ------------------------- | ---: | ----- |
| Extra or swapped columns  | 11   | q043 ×3 adds `record_id`, an internal record number, and drops `DISTINCT`; q049 ×2 adds `material_code` and `unit`; q111 ×3 and q125 ×3 return `DISTINCT job_no, workshop` for "which workshops" |
| Rewritten values          | 8    | q056 ×2 turns status codes into Chinese with `CASE`; q069 ×3 multiplies the yield by 100 and rounds it; q103 ×3 wraps the sum in `ROUND(COALESCE(…, 0), 2)` after the same first step as the pipeline |

For the column errors, the pipeline's prompts have rules that the loop's prompt lacks. Planning rule 11 in [planning/prompt_builder.py](../../ai-sql-agent/src/ai_sql_agent/planning/prompt_builder.py) says to output only the attribute asked for plus at most one identifier, to leave out internal record numbers, to deduplicate a list of values without adding IDs, not to add statuses, notes or dates nobody asked for, and not to compute time left from today's date. Generation rules 14 and 16 in [generation/prompt_builder.py](../../ai-sql-agent/src/ai_sql_agent/generation/prompt_builder.py) rule out `LEFT JOIN` and `COALESCE` to fill rows unless the question asks for zeros, and localized yes/no text. At `7a2d3ef`, the loop's `SYSTEM_PROMPT` in [pipeline/agent_loop.py](../../ai-sql-agent/src/ai_sql_agent/pipeline/agent_loop.py) has one line on output, rule 3: return only the fields asked for, and include the business number when a specific record is asked about. Its second half matches the extra and swapped IDs in q049, q111, q125 and q117. Neither prompt says to return values as stored, without rounding, scaling or translating them; the pipeline got those tasks right without such a rule.

### Hard cases

| Category              | Pipeline | Loop     |
| --------------------- | -------- | -------- |
| Large intermediate    | 0 of 15  | 15 of 15 |
| Value spelling        | 8 of 15  | 12 of 15 |
| Three-database chain  | 8 of 15  | 12 of 15 |
| Join fan-out          | 15 of 15 | 14 of 15 |
| Look first            | 15 of 15 | 15 of 15 |
| Correct per round     | 15.33    | 22.67    |
| pass^3                | 14 of 25 | 22 of 25 |
| Silent errors         | 6 of 75  | 2 of 75  |

On large intermediate results (108–490 rows), the pipeline flagged all 15 runs as `backfill_incomplete`: it passes at most 50 values a column to the next step, and none of the 15 was a silent error. The loop's `{{rK.column}}` references expand to as many as 1,000 values, so it passed the whole result on. Of 75 pairs, the loop did better in 25 and worse in 3 (hard03 in rounds 1 and 2, hard09 in round 1): extra columns and a `ROUND(100 × AVG)`, the same kinds of error as on the gate.

### Customer phrasings

The loop answered 7 of 24 and the pipeline 18; the loop did worse on 11 questions and better on none. Nine of the eleven added context the customer did not ask for: asked where an order is, it returned the status with the delivery date, notes or a second lookup in the delivery table. The other two rewrote values: c03 counted days left from `date('now')` and was flagged, and c19 turned `is_rush` into a Chinese yes or no with `CASE`, silently.

The scoring is strict: an extra column counts as wrong, and [benchmark/customer.py](../../ai-sql-agent/benchmark/customer.py) notes that the values in such answers are right. Counting only wrong values or rows as harmful, the pipeline had 1 harmful answer (c24) and the loop 4 (c03, c10, c19, c24), three of them silent. Counting answers that are right or only carry extra columns, the pipeline had 23 of 24 and the loop 20.

### Cost

Over the three scored suites, 324 runs per arm. Model calls leave out routing and embeddings; latency measures `pipeline.run` only.

|                                               | Pipeline               | Loop                  |
| --------------------------------------------- | ---------------------- | --------------------- |
| Model calls a question, median / p95 / mean   | 5 / 10 / 6.37          | 4 / 9 / 5.30          |
| Latency, median / p95 / mean                  | 13.1 / 32.6 / 17.8 s   | 10.7 / 23.3 / 13.0 s  |
| Longest wait between progress events, p95     | 12.9 s                 | 5.9 s                 |
| Tokens a question, input / output / cached    | 12,044 / 431 / 2,121   | 9,454 / 277 / 2,928   |

Paired differences, loop minus pipeline, with bootstrap 95% intervals: on the gate, −1.18 model calls [−1.29, −1.07], −4.68 s [−6.11, −3.41] and −3,340 input tokens [−3,732, −2,912]; on the hard cases, −1.01 calls [−1.43, −0.53] and −6.73 s [−8.89, −4.82]. On the customer phrasings there is no clear difference: +0.29 calls [−0.46, +1.13] and +0.40 s [−1.50, +2.51]. Across all runs, the pipeline used 4.30M input and 0.15M output tokens, the loop 3.40M and 0.10M.

### Loop behaviour

All 364 loop runs ended with `submit`; none hit the budget. A run took a median of one model call in the loop (95th percentile 3, at most 4), since `run_sql` with `final` set runs and delivers in the same call, and a median of one SQL statement (at most 4). The pre-delivery checks sent an answer back 14 times: for an aggregation the question did not ask for 11 times, and 9 of those runs ended right; for an empty result 3 times, and none of those did; they ran 10 probe queries of their own.

## Decision

The loop does not become the default. `AI_SQL_AGENT_MODE` stays `pipeline` and production is unchanged; callers listed in `AI_SQL_AGENT_MODE_CALLERS` (none by default) can still ask for the loop per request.

## Next

Most of the gap traces to the loop's system prompt. The next change ports the pipeline's output-shape rules into it and adds one rule neither prompt has: return values as stored, with no rounding, scaling, `CASE` translation or filling unless the question asks for it. The pipeline's prompt stays as it is; changing it needs its own gate run.

How much that recovers is known only after another run, which will be added here as run 2. It spends real model calls, so it runs only once approved: about 1,740 chat requests and 1.2 hours for the loop arm alone against the pipeline numbers above, or about 3,830 requests and 2.8 hours for both arms on one commit. Neither needs the held-out set again, since it measures retrieval only.

## Limits

- One model, one relay, one evening. Alternating batches spread the relay's changes in speed over both arms (the median chat call per batch stayed between 1.89 and 2.36 s), but the result does not carry over to `gpt-6.1-sol` or another model.
- The gate subset is not the full gate; see the reweighted numbers above. The column-share line has no per-item data and cannot be reweighted.
- 24 customer phrasings in one round and 25 hard cases in three: one question moves the customer accuracy by about four points.
- The demo databases with built-in metadata, not a deployed semantic layer: these numbers say nothing about accuracy on a real business database.
- The loop is compared as merged. Its prompt is the main known gap, and the pipeline has rules the loop lacked; porting them may not be enough, since the pipeline still gets q110 and q117 wrong with them.
