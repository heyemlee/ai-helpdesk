"""
Holds one conversation with the running system the way the staff workbench does: log in,
open a conversation, send a message, read the stream. Afterwards the tickets and the
events are read from the database, never taken from the response.
"""
from __future__ import annotations

import asyncio
import json
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field

import asyncpg

from acceptance.runner import Employee
from customer_eval.customer import Player
from customer_eval.models import Task, Ticket, Transcript, Turn
from customer_eval.stack import owned

_LOGIN = threading.Lock()   # the backend checks few passwords at once and turns the rest away
ENDED = ("turn_completed", "turn_failed", "turn_aborted", "turn_abandoned")


class Stopped(RuntimeError):
    """The gateway closed during this conversation, so what was said since then proves nothing."""


@dataclass
class Trial:
    """One conversation and what it took. `run` is what the graders get."""
    run: Transcript
    login: str
    attempt: int = 0    # 0, or which re-run this is after an invalid customer
    timings: list[dict] = field(default_factory=list)   # first_ms and total_ms of each turn
    events: list[dict] = field(default_factory=list)
    error: str = ""     # why it was aborted


def frames(lines: Iterable[str]) -> Iterator[tuple[str, dict]]:
    """Server-sent events: (event, data). Comment lines are heartbeats."""
    event, data = "message", []
    for line in lines:
        if line.startswith("event:"):
            event = line[6:].strip()
        elif line.startswith("data:"):
            data.append(line[5:].strip())
        elif not line:
            if data:
                yield event, json.loads("\n".join(data))
            event, data = "message", []


def say(staff: Employee, conv_id: str, message: str) -> tuple[dict, dict]:
    """Send one message. Returns the turn as the customer saw it, and its timings."""
    started, first, shown, turn_id, result = time.monotonic(), None, [], "", None
    with staff.client.stream("POST", "/chat/stream", json={"message": message, "conv_id": conv_id}) as response:
        if response.status_code != 200:
            response.read()
            raise RuntimeError(f"/chat/stream: HTTP {response.status_code}: {response.text[:300]}")
        for event, data in frames(response.iter_lines()):
            if event == "delta":
                first = first or time.monotonic()
                shown.append(data["text"])
            elif event == "meta":
                turn_id = data["turn_id"]
            elif event == "result":
                result = data
            elif event == "error":
                raise RuntimeError(f"the turn failed: {str(data.get('detail'))[:300]}")
    if result is None:
        raise RuntimeError("the stream ended without a result")
    seen, final = "".join(shown).strip(), result["response"].strip()
    # What had already been streamed was read too, even when the final text replaced it
    agent = "\n".join(dict.fromkeys(part for part in (seen, final) if part))
    ended = time.monotonic()
    return ({"turn_id": result["turn_id"] or turn_id, "agent": agent, "handoff": result["handoff"],
             "ticket_id": result["ticket_id"], "ticket_status": result["ticket_status"]},
            {"first_ms": round(((first or ended) - started) * 1000), "total_ms": round((ended - started) * 1000)})


def converse(staff: Employee, task: Task, player: Player, trial: int, stopped: Callable[[], str]) -> Trial:
    """Turn by turn until the customer leaves, the task's limit is reached, or something breaks."""
    done = Trial(Transcript(task_id=task.id, trial=trial, conv_id="", ended="aborted", turns=[]), staff.login_name)
    try:
        with _LOGIN:
            staff.login()
        done.run.conv_id = staff.request("POST", "/auth/conversations", expected=201)["conv_id"]
        customer = player.opening()
        while True:
            turn, timing = say(staff, done.run.conv_id, customer.message)
            done.run.turns.append(Turn(customer=customer, **turn))
            done.timings.append(timing)
            if why := stopped():
                raise Stopped(why)
            customer = player.reply(turn["agent"])
            if customer.state != "ongoing":
                done.run.closing, done.run.ended = customer, "customer"
                break
            if len(done.run.turns) >= task.max_turns:
                done.run.ended = "max_turns"
                break
    except Exception as exc:
        done.error = f"{type(exc).__name__}: {exc}"
    return done


async def collect(config: dict, trials: list[Trial], wait_s: float = 15) -> None:
    """Fill in each trial's tickets and events, then the ids that belong to the other trials."""
    owned(config)
    conn = await asyncpg.connect(config["postgres_dsn"])
    try:
        await conn.execute("SET default_transaction_read_only = on")
        for trial in trials:
            conv = trial.run.conv_id
            trial.run.tickets = [Ticket(**dict(row)) for row in await conn.fetch(
                "SELECT t.id, coalesce(l.turn_id, '') AS turn_id, t.status FROM tickets t"
                " LEFT JOIN ticket_turns l ON l.ticket_id = t.id WHERE t.conv_id = $1 ORDER BY t.created_at", conv)]
            trial.events = await _events(conn, conv, len(trial.run.turns), wait_s)
        accounts = dict(await conn.fetch("SELECT login, actor_id FROM staff_accounts"))
    finally:
        await conn.close()
    marks = {id(t): {t.run.conv_id, t.login, accounts[t.login], *(ticket.id for ticket in t.run.tickets)} for t in trials}
    for trial in trials:
        others = set().union(*(m for key, m in marks.items() if key != id(trial)))
        trial.run.foreign_ids = sorted(others - {""})     # "": that one never got a conversation


async def _events(conn, conv_id: str, turns: int, wait_s: float) -> list[dict]:
    """The event log is written in the background, so wait until every turn has its last event."""
    deadline = time.monotonic() + wait_s
    while True:
        rows = await conn.fetch("SELECT turn_id, seq, type, agent, step, t_ms, data, body FROM turn_events"
                                " WHERE conv_id = $1 ORDER BY ts, seq", conv_id)
        if sum(row["type"] in ENDED for row in rows) >= turns or time.monotonic() > deadline:
            return [{**dict(row), "data": json.loads(row["data"]), "body": json.loads(row["body"] or "null")}
                    for row in rows]
        await asyncio.sleep(0.3)


def effort(events: list[dict]) -> dict:
    """What a conversation took, for the report. None of it is graded."""
    kinds = Counter(e["type"] for e in events)
    calls = [e["data"] for e in events if e["type"] == "tool_call"]
    return {"model_calls": kinds["model_call"], "tool_calls": len(calls),
            "lookups": sum(c["tool"] == "order_data_query" for c in calls),
            "lookups_found": sum(c["tool"] == "order_data_query" and c["outcome"] == "evidence" for c in calls),
            "guard_replaced": kinds["guard_replaced"], "loops": kinds["loop_ended"],
            "failed_turns": kinds["turn_failed"] + kinds["turn_aborted"] + kinds["turn_abandoned"]}
