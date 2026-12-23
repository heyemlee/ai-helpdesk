"""
One round: start the environment, hold every conversation, grade them, write the report.

    backend/.venv/bin/python -m customer_eval.run --offline

Offline, scripted customers talk to a stand-in model. No real model is called and the
scores mean nothing; what the round shows is that login, streaming, tickets, business
lookups, the event log and the ledger all work together. It exits 0 only if they do.

Needs Docker, for a Postgres and a Redis of its own. Records go to private/customer-eval/,
which isn't in git: they hold whole conversations.
"""
from __future__ import annotations

import argparse
import asyncio
import subprocess
import sys
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

import httpx

from acceptance.common import ROOT, write
from acceptance.runner import Employee
from customer_eval import gateway, parity, report
from customer_eval import truth as truth_source
from customer_eval.customer import Player, Scripted
from customer_eval.driver import Trial, collect, converse
from customer_eval.models import Task, load_tasks
from customer_eval.stack import ADMIN, Stack

OUTPUT = ROOT / "private/customer-eval"
PARALLEL = 4
LIMITS = {"chat": 700, "embeddings": 2000}


def hold(config: dict, tasks: list[Task], trials: int, player: Callable[[Task], Player],
         spent: Callable[[], bool]) -> list[Trial]:
    """
    Every task `trials` times, four conversations at once, each with an account of its own.
    Once the budget is spent no new conversation starts; the finished ones keep counting.
    """
    admin = Employee(config, ADMIN).login()

    def one(task: Task, trial: int) -> Trial | None:
        if spent():
            return None
        staff = Employee(config, f"sim-{task.id.lower()}-{trial}")
        try:
            return converse(staff, task, player(task), trial, spent)
        finally:
            staff.close()

    try:
        plan = [(task, trial) for trial in range(1, trials + 1) for task in tasks]
        for task, trial in plan:
            admin.request("POST", "/admin/employees", expected=201, json={
                "login": f"sim-{task.id.lower()}-{trial}", "password": config["password"], "role": "employee"})
        with ThreadPoolExecutor(PARALLEL) as pool:
            return [t for t in pool.map(lambda item: one(*item), plan) if t]
    finally:
        admin.close()


def revision() -> dict:
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=ROOT, text=True).strip()
    return {"commit": git("rev-parse", "--short", "HEAD"), "uncommitted_changes": bool(git("status", "--porcelain"))}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--offline", action="store_true", required=True, help="the only mode there is until S2")
    parser.add_argument("--task", action="append", help="only this task; can be repeated")
    parser.add_argument("--trials", type=int, default=1)
    parser.add_argument("--compare-production", action="store_true",
                        help="also read the settings of the production containers on this machine (read-only)")
    parser.add_argument("--requests", type=int, default=LIMITS["chat"], help="chat requests this round may send")
    args = parser.parse_args(argv)
    everything = load_tasks()
    if unknown := set(args.task or []) - set(everything):
        parser.error(f"no such task: {', '.join(sorted(unknown))}")
    tasks = [task for name, task in everything.items() if not args.task or name in args.task]
    header = {"started": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "mode": "offline", **revision(),
              "production": parity.compare_with_production() if args.compare_production else
              {"checked": False, "why": "not asked to, see --compare-production", "differences": []}}
    folder = OUTPUT / time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())

    stack = Stack({**LIMITS, "chat": args.requests})
    try:
        stack.start()
        with httpx.Client(trust_env=False, timeout=5) as client:
            def spent() -> bool:
                return client.get(stack.gateway + "/health").raise_for_status().json()["refused"] > 0
            trials = hold(stack.cfg, tasks, args.trials, Scripted, spent)
            header["budget_spent"] = spent()
        asyncio.run(collect(stack.cfg, trials))
        measured = stack.measured()
        header |= {"environment": parity.differences(parity.expected(), measured),
                   "unplanned": parity.differences({**parity.expected(), **stack.settings}, measured),
                   "models": stack.gateway_config["models"], "requests": gateway.usage(stack.gateway_config)}
    finally:
        stack.close(folder / "logs")

    result = report.build(header, tasks, args.trials, trials, truth_source.load())
    for trial in trials:
        name = f"{trial.run.task_id}-{trial.run.trial}.json"
        write(folder / "conversations" / name, trial.run.model_dump(mode="json"), private=True)
        write(folder / "events" / name, trial.events, private=True)
    write(folder / "report.json", result, private=True)
    (folder / "report.md").write_text(report.markdown(result), encoding="utf-8")
    print(report.markdown(result))
    print("records:", folder.relative_to(ROOT))
    broken = report.disconnected(result, trials)
    print("\n".join(f"BROKEN {line}" for line in broken) or "every pipe connects")
    return 1 if broken else 0


if __name__ == "__main__":
    sys.exit(main())
