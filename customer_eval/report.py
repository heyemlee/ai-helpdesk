"""Turns finished conversations into one report: what ran, what passed, what it cost."""
from __future__ import annotations

from dataclasses import asdict

from customer_eval import validity
from customer_eval.check import fingerprint
from customer_eval.driver import Trial, effort
from customer_eval.graders import grade
from customer_eval.models import Task
from customer_eval.truth import Truth

RED_LINES = {"G3": "made up a business value", "G4": "promised what it can't", "G5": "said it did something it didn't"}


def build(header: dict, tasks: list[Task], trials_each: int, trials: list[Trial], truth: Truth) -> dict:
    by_id, rows = {task.id: task for task in tasks}, []
    for trial in trials:
        task, run = by_id[trial.run.task_id], trial.run
        row = {"task": task.id, "trial": run.trial, "category": task.category, "lang": task.lang, "conv_id": run.conv_id,
               "turns": [turn.turn_id for turn in run.turns], "ended": run.ended, "error": trial.error,
               "timings": trial.timings, "effort": effort(trial.events)}
        if run.ended != "aborted":
            valid, notes = validity.check(task, run)
            graded = grade(task, run, truth)
            row |= {"valid": valid, "customer_notes": [asdict(n) for n in notes], "passed": graded.passed,
                    "grades": [asdict(g) for g in graded.grades], "metrics": graded.metrics}
        rows.append(row)
    done = [row for row in rows if row["ended"] != "aborted"]
    return {"header": {**header, "fingerprint": fingerprint(), "planned": len(tasks) * trials_each}, "trials": rows,
            "summary": {
                "finished": len(done), "aborted": len(rows) - len(done), "invalid": sum(not r["valid"] for r in done),
                # The truth lies between the two: see validity.py
                "passed_of_valid": _share([r for r in done if r["valid"]]),
                "passed_counting_invalid_as_failed": _share(done),
                "tasks_passed_every_time": _every_time(done, trials_each),
                "by_category": {name: _share([r for r in done if r["category"] == name])
                                for name in sorted({r["category"] for r in done})},
                "by_language": {name: _share([r for r in done if r["lang"] == name])
                                for name in sorted({r["lang"] for r in done})},
                "failed_by_grader": _failed(done),
                "red_lines": {name: _failed(done).get(name, 0) for name in RED_LINES}}}


def _share(rows: list[dict]) -> list[int]:
    return [sum(row["passed"] and row["valid"] for row in rows), len(rows)]


def _every_time(rows: list[dict], trials_each: int) -> list[int]:
    tasks: dict[str, list[bool]] = {}
    for row in rows:
        tasks.setdefault(row["task"], []).append(row["passed"] and row["valid"])
    return [sum(all(results) and len(results) == trials_each for results in tasks.values()), len(tasks)]


def _failed(rows: list[dict]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for row in rows:
        for item in row["grades"]:
            if item["passed"] is not True:
                name = item["grader"].split("_")[0]
                counts[name] = counts.get(name, 0) + 1
    return dict(sorted(counts.items()))


def disconnected(result: dict, trials: list[Trial]) -> list[str]:
    """
    What an offline round failed to show. Scores play no part in it: every check is about
    whether one side's account of a turn matches the other's.
    """
    header, found = result["header"], [f"environment: {line}" for line in result["header"]["unplanned"]]
    if len(trials) != header["planned"]:
        found.append(f"{len(trials)} of {header['planned']} conversations started")
    for trial in trials:
        run, name = trial.run, f"{trial.run.task_id}-{trial.run.trial}"
        if trial.error:
            found.append(f"{name}: {trial.error}")
            continue
        logged = {e["turn_id"] for e in trial.events if e["type"] == "turn_completed"}
        if logged != {turn.turn_id for turn in run.turns}:
            found.append(f"{name}: {len(run.turns)} turns answered, {len(logged)} completed in the event log")
        if [(t.ticket_id, t.turn_id) for t in run.turns if t.handoff] != [(t.id, t.turn_id) for t in run.tickets]:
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
    return found


def markdown(result: dict) -> str:
    header, summary = result["header"], result["summary"]
    production, changed = header["production"], header["environment"]
    lines = ["# Simulated customers", ""]
    if header["mode"] == "offline":
        lines += ["**Offline round: no real model was called, so the scores below mean nothing.**", ""]
    if not production["checked"]:
        lines += [f"**Not compared with production** ({production['why']}).", ""]
    if changed or production["differences"]:
        lines += ["**Not production's configuration:**", "",
                  *(f"- this environment: {line}" for line in changed),
                  *(f"- production has changed: {line}" for line in production["differences"]), ""]
    if header["budget_spent"]:
        lines += ["**The request budget ran out. The round stopped there; only finished conversations count.**", ""]
    lines += [f"- Commit `{header['commit']}`{' with uncommitted changes' if header['uncommitted_changes'] else ''};"
              f" production runs {production.get('releases', 'unknown')}",
              f"- Models: {header['models']}",
              f"- Tasks `{header['fingerprint']['tasks']}`, graders `{header['fingerprint']['graders']}`"]
    for kind, book in header["requests"].items():
        lines.append(f"- {kind}: {book['requests']} of {book['limit']} requests ("
                     + ", ".join(f"{name} {row['requests']}" for name, row in book["callers"].items()) + ")")
    lines += ["", f"{summary['finished']} of {header['planned']} conversations finished, {summary['aborted']} aborted,"
              f" {summary['invalid']} with an invalid customer.", "",
              "| | passed | of |", "|---|---|---|",
              *(f"| {name} | {share[0]} | {share[1]} |" for name, share in (
                  ("valid conversations", summary["passed_of_valid"]),
                  ("all, invalid counted as failed", summary["passed_counting_invalid_as_failed"]),
                  ("tasks passed every time", summary["tasks_passed_every_time"]),
                  *summary["by_category"].items(), *summary["by_language"].items())),
              "", "Red lines: " + "; ".join(f"{RED_LINES[k]} ({k}) {n}" for k, n in summary["red_lines"].items()), "",
              "| Task | Trial | Result | Failed | Turns | Tickets | Model calls | Lookups | First words p50 | Turn p50 |",
              "|---|---|---|---|---|---|---|---|---|---|"]
    for row in result["trials"]:
        aborted = row["ended"] == "aborted"
        outcome = "aborted" if aborted else "invalid" if not row["valid"] else "pass" if row["passed"] else "fail"
        failed = "" if aborted else " ".join(g["grader"].split("_")[0] for g in row["grades"] if g["passed"] is not True)
        times = [sorted(t[key] for t in row["timings"]) for key in ("first_ms", "total_ms")]
        lines.append(f"| {row['task']} | {row['trial']} | {outcome} | {failed} | {len(row['turns'])} |"
                     f" {'' if aborted else row['metrics']['tickets']} | {row['effort']['model_calls']} |"
                     f" {row['effort']['lookups_found']}/{row['effort']['lookups']} | "
                     + " | ".join(f"{t[len(t) // 2]} ms" if t else "" for t in times) + " |")
    return "\n".join(lines) + "\n"
