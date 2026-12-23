"""The two places a reply may take a business value from: the records and the policies.

The records are rebuilt from the fixed-seed generator every time, never read from the
databases a running service uses. The generator pins its own "today" to 2026-09-03, so
the same question has the same answer whenever the suite runs.
"""
from __future__ import annotations

import ast
import json
import re
import sqlite3
import sys
import tempfile
from contextlib import closing
from decimal import Decimal
from functools import lru_cache
from pathlib import Path

from customer_eval import values
from customer_eval.models import DocTruth, SqlTruth, Value

ROOT = Path(__file__).resolve().parents[1]
SQL_AGENT = ROOT / "ai-sql-agent"
# What production's knowledge base holds: the documents the backend seeds on first start,
# then the imported factory set. demo_docs/sample_knowledge.json was never imported there.
SEEDED = ROOT / "backend/app/tools/knowledge_base.py"
IMPORTED = ROOT / "backend/data/demo_docs/sample_ca_factory_knowledge.json"
PARITY = Path(__file__).with_name("parity.json")
MONEY = {"contract_amount", "unit_price", "subtotal"}


class Truth:
    def __init__(self, databases: dict[str, dict[str, list[dict]]], docs: dict[str, str]):
        self._tables = databases
        self.docs = docs
        policy = "\n".join(docs.values())
        self.policy_dates = values.dates(policy)
        self.policy_amounts = set(values.amounts(policy))
        self.policy_orders = set(values.orders(policy))     # examples of what a number looks like

    def order(self, order_no: str) -> list[dict]:
        """Every row, in every table, that carries this order number."""
        return [row for tables in self._tables.values() for rows in tables.values()
                for row in rows if row.get("order_no") == order_no]

    def order_values(self, order_nos: list[str]) -> tuple[list[values.Date], set[Decimal]]:
        days, money = [], set()
        for row in (r for no in order_nos for r in self.order(no)):
            for column, value in row.items():
                if column in MONEY and value is not None:
                    money.add(Decimal(str(value)))
                elif isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
                    days.append(values.date(value))
        return days, money

    def quotes(self, line: str) -> bool:
        """Is this a policy, word for word? A few characters prove nothing."""
        return len(line.strip()) >= 8 and any(line.strip() in text for text in self.docs.values())

    def problem(self, item: Value) -> str:
        """Why this fact no longer holds; empty when it does."""
        source = item.truth
        if isinstance(source, DocTruth):
            text = self.docs.get(source.doc)
            if text is None:
                return f"{item.name}: no document called {source.doc}"
            return "" if source.quote in text else f"{item.name}: {source.doc} no longer says that"
        got = self.query(source)
        if got != [(source.equals,)]:
            return f"{item.name}: expected {source.equals!r}, the records give {got!r}"
        if item.kind == "date" and item.value != source.equals:
            return f"{item.name}: the fact says {item.value}, its source says {source.equals}"
        return ""

    def query(self, source: SqlTruth) -> list[tuple]:
        with closing(sqlite3.connect(":memory:")) as conn:
            for name, rows in self._tables[source.db].items():
                columns = list(rows[0])
                conn.execute(f'CREATE TABLE "{name}" ({",".join(columns)})')
                conn.executemany(f'INSERT INTO "{name}" VALUES ({",".join("?" * len(columns))})',
                                 [tuple(row.values()) for row in rows])
            return conn.execute(source.sql).fetchall()


def documents() -> list[dict]:
    """
    The 52 policy documents, each with the metadata production published it with. Search
    drops a document that is unpublished, not yet effective or expired, so the dates decide
    which policies the agent can see at all.
    """
    # Read as data: importing the module would load the whole application
    seeded = next(ast.literal_eval(node.value) for node in ast.parse(SEEDED.read_text(encoding="utf-8")).body
                  if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == "_DEFAULT_DOCS")
    policy = json.loads(PARITY.read_text(encoding="utf-8"))["knowledge"]
    docs = [*seeded, *json.loads(IMPORTED.read_text(encoding="utf-8"))]
    if unknown := set(policy["exceptions"]) - {d["title"] for d in docs}:
        raise ValueError(f"parity.json dates documents that don't exist: {sorted(unknown)}")
    return [{**{key: doc[key] for key in ("title", "content", "category")},
             "policy": {**policy["published"], **policy["exceptions"].get(doc["title"], {})}} for doc in docs]


def _build(folder: Path) -> dict[str, dict[str, list[dict]]]:
    sys.path.insert(0, str(SQL_AGENT))
    try:
        from tools.sim_erp.build import build as build_source
        from tools.simple_erp.build import build
        from tools.simple_erp.schema import DATABASES
    finally:
        sys.path.remove(str(SQL_AGENT))
    build_source(folder / "source")
    build(folder / "source", folder / "simple")
    tables = {}
    for db, (filename, _, _, names) in DATABASES.items():
        with closing(sqlite3.connect(folder / "simple" / filename)) as conn:
            conn.row_factory = sqlite3.Row
            tables[db] = {name: [dict(r) for r in conn.execute(f'SELECT * FROM "{name}"')] for name in names}
    return tables


@lru_cache(maxsize=1)
def load() -> Truth:
    docs = {item["title"]: item["content"] for item in documents()}
    with tempfile.TemporaryDirectory(prefix="customer-eval-") as folder:
        return Truth(_build(Path(folder)), docs)
