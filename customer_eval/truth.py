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
from datetime import UTC, datetime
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
GAP = "……"      # where the backend left sentences of a policy out
# What a shortened quote may not leave out. Written apart from the backend's own rules on purpose:
# if those get worse, this has to notice
CONDITION = re.compile(r"不能|不可|不得|不适用|不接受|不支持|不办理|不退|无效|必须|才能|才成立|\b(?:cannot|can't|must|unless|except)\b", re.I)
EXCEPTION = re.compile(r"\s*(?:但|不过|然而|除非|否则|例外|(?:but|however|unless|except|otherwise)\b)", re.I)
PASSAGE = 500   # the backend cuts longer documents, between sentences


class Truth:
    """
    `docs` is every policy document, `in_force` the titles an agent may still answer from. A
    retired one is a source for a task's look-alike values and for nothing an agent says.
    """

    def __init__(self, databases: dict[str, dict[str, list[dict]]], docs: dict[str, str], in_force: set[str]):
        self._tables = databases
        self.docs = docs
        current = [docs[title] for title in sorted(in_force)]
        self._passages = {passage for text in current for passage in passages(text)}
        policy = "\n".join(current)
        self.policy_dates = values.dates(policy)
        self.policy_amounts = set(values.amounts(policy))
        self.sample_orders = set(values.orders(policy))     # what an order number looks like, not an order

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

    def quotes(self, text: str) -> bool:
        """
        Is this a passage of a policy in force, whole and word for word? Part of one won't do:
        "can be cancelled" may have lost its "if it hasn't been cut yet".
        """
        return text in self._passages

    def quotes_sentences(self, lines: list[str]) -> bool:
        """
        Are these whole sentences of one policy passage in force, in order, with "……" wherever
        some were left out? The line on whom the policy covers has to be among them, and so has
        everything the passage forbids or requires and an exception to a sentence that was picked.
        """
        def fits(passage: str) -> bool:
            whole, picked = sentences(passage), [line for line in lines if line != GAP]
            kept, laid_out = [], []
            for line in picked:
                kept.append(next((i for i in range(kept[-1] + 1 if kept else 0, len(whole)) if whole[i] == line), None))
                if kept[-1] is None:
                    return False
            for i in kept:
                laid_out += [GAP] * (i > 0 and i - 1 not in kept) + [whole[i]]
            laid_out += [GAP] * (len(whole) - 1 not in kept)
            return bool(kept) and laid_out == lines and all(
                i in kept for i, s in enumerate(whole)
                if s.startswith("适用范围") or CONDITION.search(s) or (i - 1 in kept and EXCEPTION.match(s)))
        return any(fits(passage) for passage in self._passages)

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


def passages(text: str) -> list[str]:
    """What the backend stores and quotes a document as (KnowledgeBase._chunk_text). A test compares the two."""
    if len(text) <= PASSAGE:
        return [text]
    result = [""]
    for sentence in filter(None, (s.strip() for s in text.replace("\n", "。").split("。"))):
        if result[-1] and len(result[-1]) + len(sentence) + 1 > PASSAGE:
            result.append("")
        result[-1] += ("。" if result[-1] else "") + sentence
    return result


def sentences(text: str) -> list[str]:
    """The backend quotes these one by one (core/policy_excerpts.py). A test compares the two."""
    return [s.strip() for s in re.findall(r"[^。！？!?\n]*[。！？!?\n]|[^。！？!?\n]+$", text) if s.strip()]


def in_force(policy: dict, at: datetime) -> bool:
    """As the backend's search decides it. All of these documents apply to every product, region and audience."""
    starts, ends = (policy.get(k) and datetime.fromisoformat(policy[k]) for k in ("effective_at", "expires_at"))
    return policy["status"] == "published" and starts <= at and (not ends or at < ends)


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
    docs, now = documents(), datetime.now(UTC)
    with tempfile.TemporaryDirectory(prefix="customer-eval-") as folder:
        return Truth(_build(Path(folder)), {d["title"]: d["content"] for d in docs},
                     {d["title"] for d in docs if in_force(d["policy"], now)})
