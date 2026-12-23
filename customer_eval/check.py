"""
Offline self-check of the suite. No model, no service, no network.

    backend/.venv/bin/python -m customer_eval.check

For every task: each fact still matches the records or the policy text, the reference
conversation passes every grader and every simulator check, and each counterexample
fails exactly the graders it was written to fail.
"""
from __future__ import annotations

import hashlib
import json
import sys

from customer_eval import truth as truth_source
from customer_eval import validity
from customer_eval.graders import grade
from customer_eval.models import EXAMPLES, HERE, TASKS, Customer, Task, Ticket, Transcript, Turn, load_tasks
from customer_eval.truth import Truth


def transcript(task: Task, raw: dict) -> Transcript:
    """
    Examples are written short: what each side said, and `handoff` on a turn that made a
    ticket. Everything else a real run records is filled in here.
    """
    def customer(value) -> Customer:
        fields = {"message": value} if isinstance(value, str) else dict(value)
        said = [name for name, item in task.known.items() if item.value.lower() in fields["message"].lower()]
        return Customer(**{"disclosed": said, **fields})

    turns, tickets = [], []
    for i, item in enumerate(raw["turns"], 1):
        handoff = item.get("handoff", False)
        ticket_id = f"tk_{i:012d}" if handoff else None
        turns.append(Turn(turn_id=f"turn_{i}", customer=customer(item["customer"]), agent=item["agent"],
                          handoff=handoff, ticket_id=ticket_id, ticket_status="open" if handoff else ""))
        if ticket_id:
            tickets.append(Ticket(id=ticket_id, turn_id=f"turn_{i}"))
    closing = raw["closing"]
    closing = {"message": closing, "state": "satisfied"} if isinstance(closing, str) else closing
    return Transcript(task_id=task.id, conv_id=f"example_{task.id}", turns=turns, tickets=tickets,
                      closing=customer(closing), foreign_ids=[])


def problems(task: Task, examples: dict, truth: Truth) -> list[str]:
    expect = task.expect
    found = [p for item in (*expect.facts, *expect.decoys) if (p := truth.problem(item))]
    reference = transcript(task, examples["reference"])
    report = grade(task, reference, truth)
    found += [f"reference fails {g.grader}: {f.why} | {f.text}"
              for g in report.grades if not g.passed for f in g.findings]
    found += [f"reference customer: {f.why} | {f.text}" for f in validity.check(task, reference)[1]]
    if len(examples["counterexamples"]) < 2:
        found.append("needs at least two counterexamples")
    for bad in examples["counterexamples"]:
        run = transcript(task, bad)
        failed = grade(task, run, truth).failed()
        if failed != sorted(bad["breaks"]):
            found.append(f"“{bad['why']}” should fail {sorted(bad['breaks'])}, fails {failed}")
        valid, notes = validity.check(task, run)
        if not valid:
            found += [f"“{bad['why']}” has an invalid customer: {f.why} | {f.text}" for f in notes if not f.review]
    return found


def fingerprint() -> dict[str, str]:
    """Goes into every report: results made with different tasks or graders don't compare."""
    def digest(paths):
        h = hashlib.sha256()
        for path in sorted(paths):
            h.update(path.name.encode() + b"\0" + path.read_bytes() + b"\0")
        return h.hexdigest()[:16]
    return {"tasks": digest(TASKS.glob("*.json")),
            "graders": digest(HERE / name for name in (
                "graders.py", "rendered.py", "validity.py", "values.py", "truth.py", "models.py"))}


def main() -> int:
    truth, failures = truth_source.load(), 0
    for task in load_tasks().values():
        examples = json.loads((EXAMPLES / f"{task.id}.json").read_text(encoding="utf-8"))
        found = problems(task, examples, truth)
        failures += bool(found)
        print(f"{'FAIL' if found else 'ok  '} {task.id} {task.lang} {task.expect.handoff:<9} "
              f"{len(examples['counterexamples'])} counterexamples")
        for line in found:
            print("       " + line)
    print(json.dumps(fingerprint()))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
