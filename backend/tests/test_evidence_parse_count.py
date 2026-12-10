"""One answer's evidence checks parse each step SQL a fixed number of times.

The checks resolve column sources once per cell, and handle backfill can put
1,000 values into one IN list. These tests count parses rather than time them,
so they don't depend on machine speed.
"""
import collections
import hashlib
import json
import uuid

import pytest
from evidence_fixtures import with_evidence
from sqlglot.dialects.dialect import Dialect
from test_request_plan import diagnosed, payload

from app.core.business_facts import verified_cells
from app.core.metadata_sources import metadata_columns
from app.core.request_plan import make_request_plan


@pytest.fixture
def parses(monkeypatch):
    """Every sqlglot.parse / parse_one call, counted by SQL text."""
    counts = collections.Counter()
    original = Dialect.parse

    def counting(self, sql, **opts):
        counts[sql] += 1
        return original(self, sql, **opts)

    monkeypatch.setattr(Dialect, "parse", counting)
    return counts


def _answer(rows, *, union):
    # Fresh values give each answer its own SQL text, so nothing earlier warmed a cache.
    refs = [f"SO-{uuid.uuid4().hex[:8]}" for _ in range(rows)]
    select = ("SELECT order_no AS order_ref, model, status FROM order_item WHERE order_no IN ("
              + ", ".join(f"'{ref}'" for ref in refs) + ")")
    sql = f"{select} UNION ALL {select}" if union else select
    metadata = {}
    for field, column in {"order_ref": "order_no", "model": "model", "status": "status"}.items():
        source = {"database": "wms_db", "table": "order_item", "column": column, "description": f"Configured {field}."}
        metadata[field] = {**source, "output_field": field, "query_hash": hashlib.sha256(sql.encode()).hexdigest(),
                           "schema_revision": hashlib.sha256(json.dumps(source, sort_keys=True).encode()).hexdigest()}
    return with_evidence({
        "queried_database": True, "execution_status": "success", "has_risk": False, "degraded": False,
        "selected_databases": ["wms_db"], "trace_id": "parse-count",
        "steps": [{"database": "wms_db", "success": True, "final_sql": sql, "column_metadata": metadata,
                   "rows": [{"order_ref": ref, "model": f"M-{i}", "status": "scheduled"} for i, ref in enumerate(refs)]}],
    })


@pytest.mark.parametrize("union", [False, True], ids=["select", "union_all"])
def test_verifying_an_answer_parses_its_sql_a_fixed_number_of_times(parses, union):
    """A /chat turn verifies the same answer six times, and each pass checks every cell."""
    seen = []
    for rows in (2, 30):
        data = _answer(rows, union=union)
        for _ in range(6):
            cells, issues = verified_cells(data)
            assert not issues and len(cells) == rows * 3
            assert all(cell["column_metadata"] for cell in cells)
        seen.append(parses[data["steps"][0]["final_sql"]])
    assert 0 < seen[0] == seen[1]


def test_request_coverage_parses_its_sql_a_fixed_number_of_times(parses):
    """Coverage checks the target once per matched cell, on top of the cell checks."""
    seen = []
    for size in (2, 30):
        order = f"ORDER-{uuid.uuid4().hex[:8]}"
        plan = make_request_plan(f"请提供订单 {order} 补发配件的件数及进度。")
        rows = [{"id": i, "order_no": order, "part_name": f"Part {i}", "quantity": 1, "part_status": "处理中"}
                for i in range(size)]
        sql = f"SELECT id,order_no,part_name,quantity,part_status FROM replacement_part WHERE order_no='{order}'"
        checked = diagnosed(plan, payload("svc_db", "replacement_part", rows, sql=sql))
        assert checked["complete"] and len(checked["roles"]["part_quantity"]["witnesses"]) == size
        seen.append(parses[sql])
    assert 0 < seen[0] == seen[1]


def test_sql_that_is_not_text_skips_the_cache_and_resolves_nothing():
    assert metadata_columns(None) == ()
    assert metadata_columns(["SELECT model FROM order_item"]) == ()
