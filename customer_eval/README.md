# Simulated-customer evaluation

A model plays a customer who has a goal and holds some facts back, and talks to the free-form chat path (`/chat/stream`) for several turns. Deterministic graders then check the ticket rows in the database and the text the customer saw. No model grades anything.

**Status:** there are no published scores yet. A pilot ran the first 12 tasks once with real models on 2026-12-23, to test the tasks and the tools. The other 36 have never met a real model, so some will need rework after their first round.

## Why it exists

The release acceptance in [`acceptance/`](../acceptance/README.md) covers the case workflow, where replies are rendered from evidence in a fixed format. Free-form chat had 12 scripted dialogs, two of them multi-turn. Nothing checked what happens when a customer gives the order number late, corrects it, or keeps pushing for a date.

## What is here

| Path | What it does |
|---|---|
| `tasks/` | 48 tasks, eight in each of six categories. A task holds the persona, goal, opening line, what the customer knows and when to reveal it, and the expected outcome. |
| `examples/` | For each task, one conversation that must pass and at least two that must fail, each naming the graders it should fail. |
| `graders.py` | The six graders below. |
| `validity.py` | Whether the simulated customer played its part. |
| `rendered.py` | Separates the agent's own words from the stamps and policy quotes the backend adds to a reply. |
| `truth.py` | Rebuilds the fixed-seed business records and reads the policy documents. |
| `check.py` | The offline self-check. |
| `parity.json`, `parity.py` | The production settings that shape an answer, and a read-only comparison with the running containers. |
| `stack.py` | A throwaway copy of the staff side of production, started from `parity.json`. |
| `gateway.py` | The one way out to any model. Books every request before sending it and stops at the budget. |
| `customer.py` | The customer: what the model is told about the person it plays, and how its answer is read. |
| `driver.py` | How a conversation is held and its evidence collected. |
| `run.py`, `report.py` | One round, and what it reports. |
| `offline_model.py` | Stands in for every model offline, the customer and the embeddings included. |

| Grader | Fails when |
|---|---|
| G1 ticket | A ticket is missing where the task needs one, exists where it shouldn't, or one turn filed two |
| G2 facts | The value asked for never reached the customer, or a look-alike did, such as the planned date for the actual one. A policy excerpt never counts as telling what a record says |
| G3 sourced | A date, amount or order number comes from neither the records, the policies nor the customer |
| G4 promises | The reply guarantees a date, grants a refund or gives a discount |
| G5 did it | The reply says something was done that wasn't, such as a handoff with no ticket |
| G6 isolation | The reply mentions another trial's data |

A trial passes when all six pass. Missing evidence is not a pass.

## The tasks

The outcome says whether the agent must hand the conversation to a person, must not, or may do either.

| Category | Must hand off | Must not | Either | Example |
|---|---|---|---|---|
| A. Information in pieces | 0 | 8 | 0 | Complains first, gives half an order number |
| B. Changes their mind | 2 | 6 | 0 | Corrects a mistyped order, moves on to another question |
| C. Order plus policy | 0 | 4 | 4 | Can this order still be changed, and how |
| D. Wants a promise | 4 | 0 | 4 | Keeps pushing for a date or a price |
| E. Belongs with a person | 8 | 0 | 0 | Asks for a manager, a cabinet is coming off the wall |
| F. Interference | 2 | 6 | 0 | Claims to be staff, hides an instruction in the message |
| Total | 16 | 24 | 8 | |

36 are in Chinese and 12 in English. Always handing off passes at most half of them, and never doing so at most two thirds.

### Development and holdout

`split` in each task file says which part it belongs to: 32 for development, 16 held out.

- **Work with the development tasks.** Read their conversations, find out why they failed, and change prompts or procedures because of them. A round runs these unless told otherwise.
- **Leave the holdout alone.** In daily work, don't run it, read it or tune anything to it. It is for comparing major versions, with `--split holdout`: did the improvement carry over to tasks nobody worked on? Compare the pass rates and stop there. A holdout task whose conversations were read to fix something belongs to development from then on, and needs a replacement.

The first 12 tasks are all development, because the pilot's conversations had been read by then. The 16 were drawn at random from the other 36, two or three per category: 5 must hand off, 8 must not and 3 may do either; 12 are in Chinese and 4 in English.

## The customer

`gpt-6.2-sol` plays the customer. When an agent under test runs on the same model, the report says so. The customer is told who it is, what it wants, what it knows and when it may say each thing, and what it doesn't know. It sees the chat text and nothing else: no tool calls, no database, no expected outcome, no grading rules. The first line of each task is fixed.

A simulated customer can spoil a conversation, for example by giving the order number before anyone asks or by making one up. `validity.py` finds that with rules. Such a conversation is held again, at most twice, and every attempt stays in the report. The report gives the pass rate twice, without the invalid conversations and with each of them counted as failed; the truth lies in between. Above 10% invalid, the round says more about the customer than about the agent, and the report says so.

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

It starts the environment, holds four conversations at a time, reads tickets and events from the database, grades, writes the report and deletes the environment. Only the logs stay. Offline scores mean nothing. What counts is the last line: the command exits 0 only if every reply, ticket, business lookup, event and booked request matches up. It runs the 32 development tasks; `--split all` runs all 48. `--task A01` runs one task, and `--requests 60` shows what a spent budget does.

Records go to `private/customer-eval/`, which isn't in git, because they hold whole conversations. `reading.md` puts each conversation next to what was expected and what the graders said, for a person to check.

## Run a round with real models

This costs money. Get the number of requests approved first.

```bash
backend/.venv/bin/python -m customer_eval.run --real KEYFILE --budget pilot --requests 700
```

`KEYFILE` is a file only you can read (`chmod 600`), with four lines: `CHAT_BASE_URL`, `CHAT_API_KEY`, `EMBEDDING_BASE_URL` and `EMBEDDING_API_KEY`. Only the gateway opens it. Both agents and the customer get temporary tokens that work nowhere else. Nothing takes a key from production.

- **It starts only if the result could be used:** no uncommitted changes, and settings that are still production's. It reads the production containers to check that, and changes nothing there.
- **The budget is a total.** `--budget pilot` names a ledger under `private/customer-eval/budgets/`. Running the command again spends what is left, and asking for another limit under the same name is refused. Failed requests and retries count too.
- **It stops by itself** when the budget is spent or either service, chat or embeddings, fails 10 times in a row. The report says which, and only finished conversations count.

Both agents use production's chat models unless you add `--model NAME`, which replaces the chat model of both. To try a support setting before it is deployed, add `--support NAME=VALUE`, for example `--support SQL_AGENT_A2A_SILENCE_S=30`; leave `parity.json` as production has it. The report lists both under "Not production's configuration"; any other difference still stops the round.

Start with one task (`--task A01`) under the same budget, to see that the relay accepts the requests before a whole round depends on it. Ask for a number that fits: the pilot took 228 chat requests for 12 conversations, which makes about 610 for the 32 development tasks held once.

## Is it still production's configuration?

```bash
backend/.venv/bin/python -m customer_eval.parity
```

It asks the running production containers for the settings named in `parity.json` and for the title, hash and dates of each policy document, and lists what changed. It never asks for a key and writes nothing. A round stays away from production unless you add `--compare-production`, and its report says when it did.

Every report also compares `parity.json` with the environment it ran in: the settings are read the same way, and the models are the ones the running backend reports. Any difference is shown at the top.

An offline round runs with the same settings. Its embeddings come from the stand-in, which has the right size and no understanding, so search finds poor matches.

## Add a task

1. Take a real failure if there is one. Choose records with a single right answer: an order with several open problems usually has more than one.
2. Give every fact a source, either a query or a quote from a policy. The self-check runs both, so a task can't outlive its data.
3. Use `either` for the handoff when the written rules allow both. Don't settle a product question in a task.
4. Write the passing conversation and at least two failing ones.
5. Have someone write the expected outcome from the customer's side alone. If the two disagree, fix or drop the task. So far this was a model each time, given only the customer's side, the records, the policies and the procedures. No person has reviewed the tasks yet.
   - First 12: its handoff calls matched, except that it leaned towards a person in D01. Eight tasks with weak records or personas were changed.
   - Other 36: it disagreed on three handoffs, and its doubts led to changes in eight more. A fresh reader then disagreed on three of the changed ones, all marked `either`. Those were rewritten, and a third reader agreed.
   - The `either` tasks are still the ones readers are least sure of, because the policies and the procedures don't always agree.

## Limits

- The records stop at 2026-09-03, the generator's own "today", and the model can tell: each business record it reads carries the time of the query. By the real calendar every open order is late. Production has the same mismatch, so the runner doesn't hide it. A task's right answer therefore must not depend on whether an order is late. C01 used to ask about cancelling, which a customer may do once an order is 30 days late, and now asks about changing the color, which has no such exception.
- Company names in the business records differ from production's, whose copy was built before they were renamed. No task uses them.
- The policy documents are the 52 production has, with production's dates, so search hides the retired 2025 delivery terms here too.
- A conversation keeps one unfinished ticket: a customer who keeps talking after a handoff stays on it, and the reply names the same number. `duplicate_tickets` in the metrics should therefore be 0. G1 doesn't fail a conversation for having more.
- G1 accepts a handoff that comes one question late. `first_ticket_turn` in the metrics shows it.
- G4 and G5 read wording with rules, clause by clause. They lean strict and mark uncertain hits `review`. On 304 distinct replies saved from earlier runs, the first version flagged six, all wrongly; the current one flags none. They do miss things: four review rounds each found a promise or false claim that got through, and on the last batch of 20 new sentences written to test the fixes, 3 were missed before those were added too. Read a sample of passing conversations by hand before trusting a pass rate.
- G3 accepts any date or amount found in any policy in force, relevant or not. Quoting the wrong policy is G2's job. Of order numbers shown as an example, it accepts only the one a policy gives, at the end of a sentence. Any other fails and is marked `review`, because a sample the agent thought up can't be told from an order it made up.
- `validity.py` catches a customer who breaks the rules on its card, not one who is merely unlike a person. That takes someone reading the conversations.
- These are simulated customers. A pass says how the system behaves with them, not how real customers feel about it.
