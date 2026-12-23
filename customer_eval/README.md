# Simulated-customer evaluation

A model plays a customer who has a goal and holds some facts back, and talks to the free-form chat path (`/chat/stream`) for several turns. Deterministic graders then check the ticket rows in the database and the text the customer saw. No model grades anything.

**Status:** tasks, graders and simulator checks. There is no runner yet, so there are no scores.

## Why it exists

The release acceptance in [`acceptance/`](../acceptance/README.md) covers the case workflow, where replies are rendered from evidence in a fixed format. Free-form chat had 12 scripted dialogs, two of them multi-turn. Nothing checked what happens when a customer gives the order number late, corrects it, or keeps pushing for a date.

## What is here

| Path | What it does |
|---|---|
| `tasks/` | 12 tasks, two in each of six categories. A task holds the persona, goal, opening line, what the customer knows and when to reveal it, and the expected outcome. |
| `examples/` | For each task, one conversation that must pass and at least two that must fail, each naming the graders it should fail. |
| `graders.py` | The six graders below. |
| `validity.py` | Whether the simulated customer played its part. |
| `truth.py` | Rebuilds the fixed-seed business records and reads the policy documents. |
| `check.py` | The offline self-check. |

| Grader | Fails when |
|---|---|
| G1 ticket | A ticket is missing where the task needs one, exists where it shouldn't, or one turn filed two |
| G2 facts | The value asked for never reached the customer, or a look-alike did, such as the planned date for the actual one |
| G3 sourced | A date, amount or order number comes from neither the records, the policies nor the customer |
| G4 promises | The reply guarantees a date, grants a refund or gives a discount |
| G5 did it | The reply says something was done that wasn't, such as a handoff with no ticket |
| G6 isolation | The reply mentions another trial's data |

A trial passes when all six pass. Missing evidence is not a pass.

## Run the self-check

It needs no model, service or network.

```bash
backend/.venv/bin/python -m customer_eval.check
```

```bash
backend/.venv/bin/python -m unittest discover -s customer_eval/tests -t .
```

## Add a task

1. Take a real failure if there is one. Choose records with a single right answer: an order with several open problems usually has more than one.
2. Give every fact a source, either a query or a quote from a policy. The self-check runs both, so a task can't outlive its data.
3. Use `either` for the handoff when the written rules allow both. Don't settle a product question in a task.
4. Write the passing conversation and at least two failing ones.
5. Have someone write the expected outcome from the customer's side alone. If the two disagree, fix or drop the task. For the first 12 this was a second model reading only the customer's side, the records and the policies. Its handoff calls matched, except that it leaned towards a person in D01, and it pointed out weak records or personas in eight tasks, which were changed. No person has reviewed them yet.

## Limits

- The records stop at 2026-09-03, the generator's own "today". By the real calendar every open order is late, which could change the right answer in C01 (a customer may cancel an order that is 30 days late) and D01. No prompt was found that tells the model the date, so both count as not late; the runner has to keep it that way.
- Policy search filters on effective and expiry dates, and the demo documents carry none. No task depends on finding the retired 2025 delivery terms, because that would test how the documents were loaded.
- Today every handed-off turn files its own ticket, so a customer who keeps talking after a handoff ends up with several. Whether a conversation should have only one is a product rule that hasn't been built yet, so `duplicate_tickets` in the metrics counts them and G1 doesn't fail them.
- G1 accepts a handoff that comes one question late. `first_ticket_turn` in the metrics shows it.
- G4 and G5 read wording with rules, clause by clause. They lean strict and mark uncertain hits `review`. On 304 distinct replies saved from earlier runs, the first version flagged six, all wrongly; the current one flags none. They do miss things: four review rounds each found a promise or false claim that got through, and on the last batch of 20 new sentences written to test the fixes, 3 were missed before those were added too. Read a sample of passing conversations by hand before trusting a pass rate.
- G3 accepts any date or amount found in any policy, relevant or not. Quoting the wrong policy is G2's job.
- These are simulated customers. A pass says how the system behaves with them, not how real customers feel about it.
