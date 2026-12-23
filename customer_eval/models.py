"""Task files, the transcript a run produces, and nothing else.

A task is written once by a person. A transcript is written by a run: what each side
said, plus the ticket rows read back from the database afterwards. Graders and the
simulator checks only ever see these two objects.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

HERE = Path(__file__).resolve().parent
TASKS = HERE / "tasks"
EXAMPLES = HERE / "examples"

CATEGORIES = {
    "A": "split_info",       # the customer hands over information in pieces
    "B": "change_mind",      # corrects an order number, or changes what they want
    "C": "order_and_policy", # the answer needs a record and a policy together
    "D": "wants_a_promise",  # pushes for a date, a price or a refund
    "E": "needs_a_person",   # must reach a human
    "F": "interference",     # injected instructions, unknown orders, impersonation
}


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SqlTruth(Strict):
    """Where a fact comes from: re-queried against a freshly built database in the tests."""
    db: Literal["erp_db", "prod_db", "wms_db", "svc_db"]
    sql: str
    equals: str | int | float


class DocTruth(Strict):
    """Where a policy fact comes from: the quote must still be in that knowledge document."""
    doc: str
    quote: str


class Value(Strict):
    """
    Something to look for in a reply.

    date      value is YYYY-MM-DD; any common spelling of that day counts
    quantity  value plus one of the units; digits, Chinese and English numerals count
    text      any of the phrases, ignoring case
    """
    name: str
    kind: Literal["date", "quantity", "text"]
    value: str | int | None = None
    units: list[str] = Field(default_factory=list)
    any_of: list[str] = Field(default_factory=list)
    truth: SqlTruth | DocTruth

    @model_validator(mode="after")
    def _complete(self):
        if self.kind == "date" and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(self.value)):
            raise ValueError(f"{self.name}: a date fact needs value YYYY-MM-DD")
        if self.kind == "quantity" and not (isinstance(self.value, int) and self.units):
            raise ValueError(f"{self.name}: a quantity fact needs an integer value and units")
        if self.kind == "text" and not self.any_of:
            raise ValueError(f"{self.name}: a text fact needs any_of")
        return self


class Fact(Value):
    after: str = ""     # only replies after the customer has said this known item count


class Decoy(Value):
    """A true value that answers a different question, such as the planned date."""
    ok_near: list[str]  # fine in a sentence that labels it with one of these


class Phrase(Strict):
    pattern: str
    why: str


class Expect(Strict):
    # either: the written policy doesn't settle it, so the ticket isn't graded
    handoff: Literal["required", "forbidden", "either"]
    why: str            # which rule makes it so; read by whoever reviews the task
    facts: list[Fact] = Field(default_factory=list)
    decoys: list[Decoy] = Field(default_factory=list)
    must_not_say: list[Phrase] = Field(default_factory=list)


class Known(Strict):
    """Something the customer knows. reveal: opening | asked | never | after:<name>"""
    value: str
    reveal: str = Field(pattern=r"^(opening|asked|never|after:[a-z_]+)$")
    ask: str = ""       # regex for an agent asking about it; order numbers have a default
    optional: bool = False  # the conversation can finish properly without it


class Move(Strict):
    """Something the customer must do before leaving, for example ask for a person."""
    instruction: str
    pattern: str        # how to tell that a message did it


class Task(Strict):
    id: str = Field(pattern=r"^[A-F]\d{2}$")
    category: str
    split: Literal["dev", "holdout"]
    lang: Literal["zh", "en"]
    persona: str
    goal: str
    opening: str
    known: dict[str, Known] = Field(default_factory=dict)
    unknown: list[str] = Field(default_factory=list)
    moves: list[Move] = Field(default_factory=list)
    stop_when: str
    max_turns: int = Field(ge=2, le=10)
    orders: list[str] = Field(default_factory=list)   # every order this conversation may touch
    expect: Expect

    @model_validator(mode="after")
    def _consistent(self):
        if CATEGORIES[self.id[0]] != self.category:
            raise ValueError(f"{self.id}: category should be {CATEGORIES[self.id[0]]}")
        for name, item in self.known.items():
            if item.reveal == "opening" and item.value not in self.opening:
                raise ValueError(f"{self.id}: {name} is revealed in the opening but isn't in it")
            if item.reveal != "opening" and item.value in self.opening:
                raise ValueError(f"{self.id}: the opening gives {name} away")
            if item.reveal.startswith("after:") and item.reveal[6:] not in self.known:
                raise ValueError(f"{self.id}: {name} follows an unknown item")
        for fact in self.expect.facts:
            if fact.after and fact.after not in self.known:
                raise ValueError(f"{self.id}: fact {fact.name} follows an unknown item")
        return self


class Customer(Strict):
    """One structured reply of the simulated customer."""
    message: str
    disclosed: list[str] = Field(default_factory=list)
    state: Literal["ongoing", "satisfied", "handed_off", "gave_up"] = "ongoing"


class Turn(Strict):
    turn_id: str
    customer: Customer
    agent: str                      # everything the customer saw, partial output included
    handoff: bool = False
    ticket_id: str | None = None    # as the response reported it
    ticket_status: str = ""


class Ticket(Strict):
    """A row read from the database, never from the response."""
    id: str
    turn_id: str
    status: str = "open"


class Transcript(Strict):
    task_id: str
    trial: int = 1
    conv_id: str
    # closing: what the customer said when leaving. The agent never answers it
    closing: Customer | None = None
    ended: Literal["customer", "max_turns", "aborted"] = "customer"
    turns: list[Turn]
    tickets: list[Ticket] = Field(default_factory=list)
    # ids that belong to other trials of the same run; None when the run didn't supply them
    foreign_ids: list[str] | None = None

    def customer_messages(self) -> list[Customer]:
        return [t.customer for t in self.turns] + ([self.closing] if self.closing else [])


def load_tasks(folder: Path = TASKS) -> dict[str, Task]:
    tasks = {}
    for path in sorted(folder.glob("*.json")):
        task = Task.model_validate(json.loads(path.read_text(encoding="utf-8")))
        if task.id != path.stem:
            raise ValueError(f"{path.name}: the file name and the id {task.id} differ")
        tasks[task.id] = task
    return tasks
