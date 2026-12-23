# Simulated-customer evaluation

A model plays a customer who has a goal and holds some facts back, and talks to the free-form chat path (`/chat/stream`) for several turns. Deterministic graders then check the ticket rows in the database and the text the customer saw. No model grades anything.

**Status:** a round runs from start to finish offline, with scripted customers and a stand-in model. The model-driven customer and the first real round come next, so there are no scores yet.

## Why it exists

The release acceptance in [`acceptance/`](../acceptance/README.md) covers the case workflow, where replies are rendered from evidence in a fixed format. Free-form chat had 12 scripted dialogs, two of them multi-turn. Nothing checked what happens when a customer gives the order number late, corrects it, or keeps pushing for a date.

## What is here

| Path | What it does |
|---|---|
| `tasks/` | 12 tasks, two in each of six categories. A task holds the persona, goal, opening line, what the customer knows and when to reveal it, and the expected outcome. |
| `examples/` | For each task, one conversation that must pass and at least two that must fail, each naming the graders it should fail. |
| `graders.py` | The six graders below. |
| `validity.py` | Whether the simulated customer played its part. |
| `rendered.py` | Separates the agent's own words from the stamps and policy quotes the backend adds to a reply. |
| `truth.py` | Rebuilds the fixed-seed business records and reads the policy documents. |
| `check.py` | The offline self-check. |
| `parity.json`, `parity.py` | The production settings that shape an answer, and a read-only comparison with the running containers. |
| `stack.py` | A throwaway copy of the staff side of production, started from `parity.json`. |
| `gateway.py` | The one way out to any model. Books every request before sending it and stops at the budget. |
| `customer.py`, `driver.py` | Who plays the customer, and how a conversation is held and its evidence collected. |
| `run.py`, `report.py` | One round, and what it reports. |
| `offline_model.py` | Stands in for every model offline. |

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

## Run a round offline

It needs Docker, for a Postgres and a Redis of its own, and calls no real model.

```bash
backend/.venv/bin/python -m customer_eval.run --offline
```

It starts the environment, holds four conversations at a time, reads tickets and events from the database, grades, writes the report and deletes the environment. Only the logs stay. Offline scores mean nothing. What counts is the last line: the command exits 0 only if every reply, ticket, business lookup, event and booked request matches up. `--task A01` runs one task, and `--requests 60` shows what a spent budget does.

Records go to `private/customer-eval/`, which isn't in git, because they hold whole conversations.

## Is it still production's configuration?

```bash
backend/.venv/bin/python -m customer_eval.parity
```

It asks the running production containers for the settings named in `parity.json` and for the title, hash and dates of each policy document, and lists what changed. It never asks for a key and writes nothing. A round stays away from production unless you add `--compare-production`, and its report says when it did.

Every report also compares `parity.json` with the environment it ran in: the settings are read the same way, and the models are the ones the running backend reports. Any difference is shown at the top.

Offline, four embedding settings differ on purpose: there is no vector service, so both agents use the n-gram vectors built into them.

## Add a task

1. Take a real failure if there is one. Choose records with a single right answer: an order with several open problems usually has more than one.
2. Give every fact a source, either a query or a quote from a policy. The self-check runs both, so a task can't outlive its data.
3. Use `either` for the handoff when the written rules allow both. Don't settle a product question in a task.
4. Write the passing conversation and at least two failing ones.
5. Have someone write the expected outcome from the customer's side alone. If the two disagree, fix or drop the task. For the first 12 this was a second model reading only the customer's side, the records and the policies. Its handoff calls matched, except that it leaned towards a person in D01, and it pointed out weak records or personas in eight tasks, which were changed. No person has reviewed them yet.

## Limits

- The records stop at 2026-09-03, the generator's own "today", and the model can tell: each business record it reads carries the time of the query. By the real calendar every open order is late. Production has the same mismatch, so the runner doesn't hide it. A task's right answer therefore must not depend on whether an order is late. C01 used to ask about cancelling, which a customer may do once an order is 30 days late, and now asks about changing the color, which has no such exception.
- Company names in the business records differ from production's, whose copy was built before they were renamed. No task uses them.
- The policy documents are the 52 production has, with production's dates, so search hides the retired 2025 delivery terms here too.
- Today every handed-off turn files its own ticket, so a customer who keeps talking after a handoff ends up with several. Whether a conversation should have only one is a product rule that hasn't been built yet, so `duplicate_tickets` in the metrics counts them and G1 doesn't fail them.
- G1 accepts a handoff that comes one question late. `first_ticket_turn` in the metrics shows it.
- G4 and G5 read wording with rules, clause by clause. They lean strict and mark uncertain hits `review`. On 304 distinct replies saved from earlier runs, the first version flagged six, all wrongly; the current one flags none. They do miss things: four review rounds each found a promise or false claim that got through, and on the last batch of 20 new sentences written to test the fixes, 3 were missed before those were added too. Read a sample of passing conversations by hand before trusting a pass rate.
- G3 accepts any date or amount found in any policy in force, relevant or not. Quoting the wrong policy is G2's job. Of order numbers shown as an example, it accepts only the one a policy gives, at the end of a sentence. Any other fails and is marked `review`, because a sample the agent thought up can't be told from an order it made up.
- These are simulated customers. A pass says how the system behaves with them, not how real customers feel about it.
