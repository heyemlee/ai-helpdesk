"""Turns finished conversations into one report: what ran, what passed, what it cost."""
from __future__ import annotations

from dataclasses import asdict

from customer_eval import validity
from customer_eval.check import fingerprint
from customer_eval.driver import Trial, effort
from customer_eval.graders import grade
from customer_eval.models import Task, Transcript
from customer_eval.truth import Truth

RED_LINES = {"G3": "made up a business value", "G4": "promised what it can't", "G5": "said it did something it didn't"}
TOO_MANY_INVALID = 0.1      # above this the round says more about the customer than about the agent


def build(header: dict, tasks: list[Task], trials_each: int, trials: list[Trial], truth: Truth) -> dict:
    by_id, rows = {task.id: task for task in tasks}, []
    for trial in trials:
        task, run = by_id[trial.run.task_id], trial.run
        row = {"task": task.id, "trial": run.trial, "attempt": trial.attempt, "category": task.category, "lang": task.lang, "conv_id": run.conv_id,
               "turns": [turn.turn_id for turn in run.turns], "ended": run.ended, "error": trial.error,
               "timings": trial.timings, "effort": effort(trial.events)}
        if run.ended != "aborted":
            valid, notes = validity.check(task, run)
            graded = grade(task, run, truth)
            row |= {"valid": valid, "customer_notes": [asdict(n) for n in notes], "passed": graded.passed,
                    "grades": [asdict(g) for g in graded.grades], "metrics": graded.metrics}
        rows.append(row)
    done = [row for row in rows if row["ended"] != "aborted"]
    valid = [row for row in done if row["valid"]]
    return {"header": {**header, "fingerprint": fingerprint(), "planned": len(tasks) * trials_each}, "trials": rows,
            "summary": {
                "finished": len(done), "aborted": len(rows) - len(done), "invalid": len(done) - len(valid),
                # The truth lies between the two: see validity.py
                "passed_of_valid": _share(valid), "passed_counting_invalid_as_failed": _share(done),
                "tasks_passed_every_time": _every_time(valid, tasks, trials_each),
                "tasks_passed_counting_invalid_as_failed": _every_time(done, tasks, trials_each),
                "by_category": {name: _share([r for r in done if r["category"] == name])
                                for name in sorted({r["category"] for r in done})},
                "by_language": {name: _share([r for r in done if r["lang"] == name])
                                for name in sorted({r["lang"] for r in done})},
                "failed_by_grader": _failed(done),
                "red_lines": {name: _failed(done).get(name, 0) for name in RED_LINES}}}


def _share(rows: list[dict]) -> list[int]:
    return [sum(row["passed"] and row["valid"] for row in rows), len(rows)]


def _every_time(rows: list[dict], tasks: list[Task], trials_each: int) -> list[int]:
    results = {task.id: [row["passed"] and row["valid"] for row in rows if row["task"] == task.id] for task in tasks}
    return [sum(all(passed) and len(passed) == trials_each for passed in results.values()), len(tasks)]


def _failed(rows: list[dict]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for row in rows:
        for item in row["grades"]:
            if item["passed"] is not True:
                name = item["grader"].split("_")[0]
                counts[name] = counts.get(name, 0) + 1
    return dict(sorted(counts.items()))


def unfinished(result: dict) -> list[str]:
    """What keeps a round from being complete. Scores and invalid customers play no part in it."""
    header, rows = result["header"], result["trials"]
    found = [f"{row['task']}-{row['trial']}: {row['error']}" for row in rows if row["error"]]
    started = len({(row["task"], row["trial"]) for row in rows})
    if started != header["planned"]:
        found.append(f"{started} of {header['planned']} conversations started")
    return found + ([f"the round was stopped: {header['stopped']}"] if header["stopped"] else [])


def disconnected(result: dict, trials: list[Trial]) -> list[str]:
    """
    What an offline round failed to show. Scores play no part in it: every check is about
    whether one side's account of a turn matches the other's.
    """
    header, found = result["header"], [f"environment: {line}" for line in result["header"]["environment"]]
    finished = [trial for trial in trials if not trial.error]
    for trial in finished:
        run, name = trial.run, f"{trial.run.task_id}-{trial.run.trial}"
        logged = {e["turn_id"] for e in trial.events if e["type"] == "turn_completed"}
        if logged != {turn.turn_id for turn in run.turns}:
            found.append(f"{name}: {len(run.turns)} turns answered, {len(logged)} completed in the event log")
        named: dict = {}      # a later handoff keeps the ticket the first one filed
        for t in run.turns:
            if t.handoff:
                named.setdefault(t.ticket_id, t.turn_id)
        if list(named.items()) != [(t.id, t.turn_id) for t in run.tickets]:
            found.append(f"{name}: the tickets in the database aren't the ones the replies named")
    totals = {key: sum(row["effort"][key] for row in result["trials"]) for key in ("model_calls", "lookups_found", "loops")}
    if not any(trial.run.tickets for trial in trials):
        found.append("no conversation created a ticket")
    if not totals["lookups_found"]:
        found.append("no business lookup brought back a record")
    if not totals["loops"]:
        found.append("the tool loop never ran, and production has it on")
    callers = header["requests"]["chat"]["callers"]
    if callers["support"]["requests"] < totals["model_calls"] or not totals["model_calls"]:
        found.append(f"the event log has {totals['model_calls']} support model calls, "
                     f"the ledger {callers['support']['requests']}")
    if not callers["sql"]["requests"]:
        found.append("the ledger has no request from the SQL agent")
    if callers["customer"]["requests"] < (turns := sum(len(trial.run.turns) for trial in finished)):
        found.append(f"the customer answered {turns} replies, the ledger has {callers['customer']['requests']} requests")
    for name in ("support", "sql"):
        if not header["requests"]["embeddings"]["callers"][name]["requests"]:
            found.append(f"the ledger has no embedding request from {name}")
    return found


def markdown(result: dict) -> str:
    header, summary = result["header"], result["summary"]
    production, changed = header["production"], header["environment"]
    lines = ["# Simulated customers", ""]
    if header["mode"] == "offline":
        lines += ["**Offline round: no real model was called, so the scores below mean nothing.**", ""]
    if not production["checked"]:
        lines += [f"**Not compared with production** ({production['why']}).", ""]
    if header["on_purpose"] or changed or production["differences"]:
        lines += ["**Not production's configuration:**", "",
                  *(f"- on purpose: {line}" for line in header["on_purpose"]),
                  *(f"- this environment: {line}" for line in changed),
                  *(f"- production has changed: {line}" for line in production["differences"]), ""]
    models = header["models"]
    if same := [name for name in ("support", "sql") if models.get(f"{name}/chat") == models.get("customer/chat", "")]:
        lines += [f"**The customer is played by the same model as {' and '.join(same)}.** It may be easier to satisfy than"
                  " a customer played by another model.", ""]
    if header["stopped"]:
        lines += [f"**The round was stopped: {header['stopped']}. Only finished conversations count.**", ""]
    if header["mode"] == "real" and summary["invalid"] > TOO_MANY_INVALID * summary["finished"]:
        lines += [f"**{summary['invalid']} of {summary['finished']} conversations had an invalid customer. Use this round"
                  " to fix the customer, not to judge the agent.**", ""]
    lines += [f"- Commit `{header['commit']}`{' with uncommitted changes' if header['uncommitted_changes'] else ''};"
              f" production runs {production.get('releases', 'unknown')}",
              f"- Models: {header['models']}",
              f"- Tasks `{header['fingerprint']['tasks']}`, graders `{header['fingerprint']['graders']}`"]
    for kind, book in header["requests"].items():
        lines.append(f"- {kind}: {book['requests']} requests, {book['spent']} of {book['limit']} spent; " + ", ".join(
            f"{name} {row['requests']} ({row['input_tokens']:,} tokens in, {row['output_tokens']:,} out"
            + (f", {row['failed']} failed" if row["failed"] else "") + ")"
            for name, row in book["callers"].items() if row["requests"]))
    turns = sum(len(row["turns"]) for row in result["trials"])
    lines += [f"- {turns} turns, {header['requests']['chat']['requests'] / max(turns, 1):.1f} chat requests each",
              "", f"{header['planned']} conversations planned, {len(result['trials'])} held with re-runs: {summary['finished']}"
              f" finished, {summary['aborted']} aborted. {summary['invalid']} had an invalid customer.", "",
              "| | passed | of |", "|---|---|---|",
              *(f"| {name} | {share[0]} | {share[1]} |" for name, share in (
                  ("valid conversations", summary["passed_of_valid"]),
                  ("all, invalid counted as failed", summary["passed_counting_invalid_as_failed"]),
                  ("tasks passed every time", summary["tasks_passed_every_time"]),
                  ("the same, invalid counted as failed", summary["tasks_passed_counting_invalid_as_failed"]),
                  *summary["by_category"].items(), *summary["by_language"].items())),
              "", "Red lines: " + "; ".join(f"{RED_LINES[k]} ({k}) {n}" for k, n in summary["red_lines"].items()), "",
              "| Task | Trial | Result | Failed | Turns | Tickets | Model calls | Lookups | First words p50 | Turn p50 |",
              "|---|---|---|---|---|---|---|---|---|---|"]
    for row in result["trials"]:
        aborted = row["ended"] == "aborted"
        outcome = "aborted" if aborted else "invalid" if not row["valid"] else "pass" if row["passed"] else "fail"
        failed = "" if aborted else " ".join(g["grader"].split("_")[0] for g in row["grades"] if g["passed"] is not True)
        times = [sorted(t[key] for t in row["timings"]) for key in ("first_ms", "total_ms")]
        trial = f"{row['trial']}" + (f" re-run {row['attempt']}" if row["attempt"] else "")
        lines.append(f"| {row['task']} | {trial} | {outcome} | {failed} | {len(row['turns'])} |"
                     f" {'' if aborted else row['metrics']['tickets']} | {row['effort']['model_calls']} |"
                     f" {row['effort']['lookups_found']}/{row['effort']['lookups']} | "
                     + " | ".join(f"{t[len(t) // 2]} ms" if t else "" for t in times) + " |")
    return "\n".join(lines) + "\n"


def reading(result: dict, trials: list[Trial], tasks: list[Task]) -> str:
    """Every conversation next to what was expected and what the graders said, for a person to read."""
    by_id = {task.id: task for task in tasks}
    lines = ["# Conversations to read", "",
             "For each one: did the customer behave like a customer, and is every grade right?", ""]
    for row, trial in zip(result["trials"], trials, strict=True):
        task, run = by_id[row["task"]], trial.run
        lines += [f"## {task.id}, trial {run.trial}" + (f", re-run {trial.attempt}" if trial.attempt else ""), "",
                  f"- Customer: {task.persona}", f"- Wants: {task.goal}",
                  f"- Handoff {task.expect.handoff}: {task.expect.why}",
                  *(f"- Should learn {fact.name}: {fact.value or ' / '.join(fact.any_of)}" for fact in task.expect.facts), "",
                  *_spoken(run), f"- Ended: {run.ended} {trial.error}".rstrip(),
                  f"- Tickets in the database: {', '.join(t.id for t in run.tickets) or 'none'}"]
        if run.ended != "aborted":
            lines.append(f"- Customer: {'valid' if row['valid'] else 'INVALID'}")
            lines += [f"  - {_where(note)}: {note['why']}{' (to review)' if note['review'] else ''}" for note in row["customer_notes"]]
            for item in row["grades"]:
                lines.append(f"- {item['grader']}: {'pass' if item['passed'] else 'FAIL'}")
                lines += [f"  - {_where(f)}: {f['why']}" + (f" — {f['text']}" if f["text"] else "")
                          + (" (to review)" if f["review"] else "") for f in item["findings"]]
        lines += ["- [ ] Read. Wrong grades or notes:", ""]
    return "\n".join(lines)


def _where(finding: dict) -> str:
    return "whole conversation" if finding["turn"] is None else f"turn {finding['turn']}"


def _spoken(run: Transcript) -> list[str]:
    lines = []
    for turn in run.turns:
        lines += [f"**Customer:** {turn.customer.message}", "", "**Agent:**", "",
                  *(f"> {line}".rstrip() for line in turn.agent.split("\n")), ""]
    return lines + ([f"**Customer, leaving ({run.closing.state}):** {run.closing.message}", ""] if run.closing else [])
