"""
One round: start the environment, hold every conversation, grade them, write the report.

    backend/.venv/bin/python -m customer_eval.run --offline

Offline, a stand-in model answers for the agent and the customer. No real model is called
and the scores mean nothing; what the round shows is that login, streaming, tickets,
business lookups, the event log and the ledger all work together. It exits 0 only if they do.

    backend/.venv/bin/python -m customer_eval.run --real KEYFILE --budget pilot --requests 700

This one costs money, so somebody has to have approved the budget. It only starts from
committed code, with settings that are still production's. The budget's ledger is kept:
running the same command again spends what is left of it, not a new one.

Needs Docker, for a Postgres and a Redis of its own. Records go to private/customer-eval/,
which isn't in git: they hold whole conversations.
"""
from __future__ import annotations

import argparse
import asyncio
import re
import subprocess
import sys
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

from acceptance.common import ROOT, write
from acceptance.runner import Employee
from customer_eval import gateway, parity, report, validity
from customer_eval import truth as truth_source
from customer_eval.customer import Player, connect
from customer_eval.driver import Trial, collect, converse
from customer_eval.models import Task, load_tasks
from customer_eval.stack import ADMIN, Stack

OUTPUT = ROOT / "private/customer-eval"
PARALLEL = 4
RERUNS = 2      # for a customer who didn't play its part
LIMITS = {"chat": 700, "embeddings": 2000}


def hold(config: dict, tasks: list[Task], trials: int, player: Callable[[Task], Player],
         stopped: Callable[[], str], keep: Callable[[Trial], None]) -> list[Trial]:
    """
    Every task `trials` times, four conversations at once, each with an account of its own.
    One with an invalid customer is held again, at most twice. Once the gateway has closed no
    new conversation starts; the finished ones keep counting.
    """
    def login(task: Task, trial: int, attempt: int) -> str:
        return f"sim-{task.id.lower()}-{trial}-{attempt}"

    def attempts(task: Task, trial: int) -> list[Trial]:
        done = []
        for attempt in range(1 + RERUNS):
            if stopped():
                break
            staff = Employee(config, login(task, trial, attempt))
            try:
                held = converse(staff, task, player(task), trial, stopped)
            finally:
                staff.close()
            held.attempt = attempt
            keep(held)
            done.append(held)
            if held.run.ended == "aborted" or validity.check(task, held.run)[0]:
                break
        return done

    plan = [(task, trial) for trial in range(1, trials + 1) for task in tasks]
    admin = Employee(config, ADMIN).login()
    try:
        # All of them up front: whatever goes wrong here goes wrong before anything is spent
        for task, trial in plan:
            for attempt in range(1 + RERUNS):
                admin.request("POST", "/admin/employees", expected=201, json={
                    "login": login(task, trial, attempt), "password": config["password"], "role": "employee"})
    finally:
        admin.close()
    with ThreadPoolExecutor(PARALLEL) as pool:
        return [held for done in pool.map(lambda item: attempts(*item), plan) for held in done]


def revision() -> dict:
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=ROOT, text=True).strip()
    return {"commit": git("rev-parse", "--short", "HEAD"), "uncommitted_changes": bool(git("status", "--porcelain"))}


def not_ready(header: dict, keys: Path) -> list[str]:
    """Why a round that costs money shouldn't start: its result couldn't be used."""
    reasons, production = [], header["production"]
    if header["uncommitted_changes"]:
        reasons.append("there are uncommitted changes, so no commit describes what ran")
    if not production["checked"]:
        reasons.append(f"production's settings could not be read ({production['why']})")
    reasons += [f"production has changed: {line}" for line in production["differences"]]
    if not keys.is_file():
        reasons.append("there is no key file at that path")
    return reasons


def arguments(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--offline", action="store_true", help="a stand-in answers for every model")
    mode.add_argument("--real", type=Path, metavar="KEYFILE", help="call real models with these keys; see the README")
    parser.add_argument("--budget", help="name of the approved budget; needed with --real")
    parser.add_argument("--requests", type=int, help=f"chat requests the budget allows; {LIMITS['chat']} offline")
    parser.add_argument("--model", help="chat model of both agents, instead of production's; the report says so")
    parser.add_argument("--support", action="append", default=[], metavar="NAME=VALUE",
                        help="a support setting from parity.json to change on purpose, such as one that is about to be"
                             " deployed; can be repeated, and the report says so")
    parser.add_argument("--task", action="append", help="only this task, whatever its split; can be repeated")
    parser.add_argument("--split", choices=("dev", "holdout", "all"), default="dev",
                        help="which tasks to run; holdout is only for comparing major versions, see the README")
    parser.add_argument("--trials", type=int, default=1)
    parser.add_argument("--compare-production", action="store_true",
                        help="also read the settings of the production containers on this machine (read-only);"
                             " --real always does")
    args = parser.parse_args(argv)
    if args.real and not (args.requests and re.fullmatch(r"[a-z0-9-]+", args.budget or "")):
        parser.error("--real needs the approved budget: --budget NAME --requests N")
    if args.offline and args.budget:
        parser.error("--budget is for --real")
    args.support = dict(pair.partition("=")[::2] for pair in args.support)
    if wrong := [name for name, value in args.support.items()
                 if not value or name == "OPENAI_MODEL" or name not in parity.expected()["support"]]:
        parser.error(f"--support takes NAME=VALUE for a setting in parity.json (the model has --model): {', '.join(wrong)}")
    if unknown := set(args.task or []) - set(load_tasks()):
        parser.error(f"no such task: {', '.join(sorted(unknown))}")
    return args


def chosen(args: argparse.Namespace) -> list[Task]:
    return [task for name, task in load_tasks().items()
            if (name in args.task if args.task else args.split in (task.split, "all"))]


def main(argv: list[str] | None = None) -> int:
    args = arguments(argv)
    tasks = chosen(args)
    header = {"started": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "mode": "offline" if args.offline else "real",
              **revision(), "budget": args.budget,
              "production": parity.compare_with_production() if args.real or args.compare_production else
              {"checked": False, "why": "not asked to, see --compare-production", "differences": []}}
    if args.real and (reasons := not_ready(header, args.real)):
        print("Not started:\n" + "\n".join(f"- {reason}" for reason in reasons))
        return 2
    folder = OUTPUT / time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())

    def record(kind: str, trial: Trial, value) -> None:
        name = f"{trial.run.task_id}-{trial.run.trial}" + (f"-rerun{trial.attempt}" if trial.attempt else "")
        write(folder / kind / f"{name}.json", value, private=True)

    stack = Stack({**LIMITS, "chat": args.requests or LIMITS["chat"]}, args.real and args.real.resolve(),
                  args.real and OUTPUT / "budgets" / args.budget, args.model, args.support)
    try:
        stack.start()
        header |= {"on_purpose": parity.differences(parity.expected(), stack.settings),
                   "environment": parity.differences(stack.settings, stack.measured()),
                   "models": stack.gateway_config["models"]}
        if args.real and header["environment"]:
            raise RuntimeError("This environment isn't the one asked for: " + "; ".join(header["environment"]))
        with (httpx.Client(trust_env=False, timeout=5) as client,
              connect(stack.gateway, stack.gateway_config["tokens"]["customer"]) as model):
            def stopped() -> str:
                return client.get(stack.gateway + "/health").raise_for_status().json()["closed"]
            # Saved as soon as they end: they are paid for, whatever happens to the rest
            trials = hold(stack.cfg, tasks, args.trials, lambda task: Player(task, model), stopped,
                          lambda trial: record("conversations", trial, trial.run.model_dump(mode="json")))
            header["stopped"] = stopped()
        asyncio.run(collect(stack.cfg, trials))
        header["requests"] = gateway.usage(stack.gateway_config)
    finally:
        stack.close(folder / "logs")

    result = report.build(header, tasks, args.trials, trials, truth_source.load())
    for trial in trials:
        record("conversations", trial, trial.run.model_dump(mode="json"))
        record("events", trial, trial.events)
    write(folder / "report.json", result, private=True)
    for name, text in (("report.md", report.markdown(result)), ("reading.md", report.reading(result, trials, tasks))):
        (folder / name).write_text(text, encoding="utf-8")
        (folder / name).chmod(0o600)
    print(report.markdown(result))
    print("records:", folder.relative_to(ROOT))
    broken = report.unfinished(result) + (report.disconnected(result, trials) if args.offline else [])
    print("\n".join(f"BROKEN {line}" for line in broken) or
          ("every pipe connects" if args.offline else "every conversation finished"))
    return 1 if broken else 0


if __name__ == "__main__":
    sys.exit(main())
