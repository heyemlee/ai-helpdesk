"""
Who plays the customer. A customer sees chat text and nothing else.

`Scripted` says the lines of a task's reference conversation in order, whatever the agent
answers. It is for offline runs: it can't notice that the agent asked something else. The
model-driven customer that can comes with S2 and has the same two methods.
"""
from __future__ import annotations

import json
from typing import Protocol

from customer_eval.check import transcript
from customer_eval.models import EXAMPLES, Customer, Task


class Player(Protocol):
    def opening(self) -> Customer: ...

    def reply(self, agent: str) -> Customer:
        """What to say next. Any state but `ongoing` means the customer is leaving."""


class Scripted:
    def __init__(self, task: Task):
        reference = json.loads((EXAMPLES / f"{task.id}.json").read_text(encoding="utf-8"))["reference"]
        self._lines = iter(transcript(task, reference).customer_messages())

    def opening(self) -> Customer:
        return next(self._lines)

    def reply(self, agent: str) -> Customer:
        return next(self._lines)
