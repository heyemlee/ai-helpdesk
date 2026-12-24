"""A keyword that names a column adds the one unselected database holding it."""
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from ai_sql_agent.auth.objects import DataPolicy
from ai_sql_agent.retrieval.access import ALLOW_ALL
from ai_sql_agent.retrieval.graph_builder import build_schema_graph
from ai_sql_agent.retrieval.hierarchical_service import (
    DatabaseSource, ThreeTierRetrievalConfig, ThreeTierSchemaRetrievalService, TierHit,
)
from ai_sql_agent.retrieval.objects import ColumnSchema, SchemaHit, TableSchema

SPEC = {
    "sales": {"contracts": [("signed_on", "签约日期。", ["Signed date"]), ("address", "地址", [])]},
    "stock": {"vendors": [("address", "地址", []), ("vendor", "供应商名称", [])]},
    "delivery": {"trips": [("method", "配送方式", [])]},
    "archive": {"boxes": [("box_no", "箱号", [])]},
}


def column_service(database, tables):
    columns = [ColumnSchema(database, table, name, "TEXT", description=label, aliases=aliases)
               for table, specs in tables.items() for name, label, aliases in specs]
    schemas = {table: TableSchema(database, table) for table in tables}

    def retrieve(query, keywords, allowed_tables=None, table_order=()):
        hits = [SchemaHit(c.full_name, 1, c) for c in columns
                if allowed_tables is None or c.table_name in allowed_tables]
        return SimpleNamespace(schema_graph=build_schema_graph(hits, schemas, columns, []))

    return SimpleNamespace(tables=schemas, columns=columns, relations=[], retrieve=Mock(side_effect=retrieve),
                           config=SimpleNamespace(min_columns_per_table=1, include_join_columns=True))


class ColumnNamedDatabaseTest(unittest.TestCase):
    def service(self, chosen=("delivery",), **config):
        tier = ThreeTierSchemaRetrievalService.__new__(ThreeTierSchemaRetrievalService)
        tier.config = ThreeTierRetrievalConfig(database_keyword_guard=False, max_databases=len(chosen), **config)
        tier.sources = {name: DatabaseSource(name) for name in SPEC}
        tier.column_services = {name: column_service(name, tables) for name, tables in SPEC.items()}
        tier.cross_database_links, tier.metric_disambiguation = [], []
        tier._prefetch_vectors = Mock()
        tier._select_databases = Mock(return_value=[TierHit(name, 1) for name in chosen])
        tier._select_tables = Mock(side_effect=lambda keywords, databases: [
            TierHit(f"{name}.{table}", 1) for name in databases for table in SPEC[name]])
        return tier

    def selected(self, keywords, access=ALLOW_ALL, **kwargs):
        return self.service(**kwargs).retrieve("q", keywords=keywords, access=access).selected_databases

    def test_exact_column_name_adds_its_database_beyond_the_limit(self):
        for keyword in ("签约日期", "signed  DATE", "signed_on"):
            with self.subTest(keyword):
                self.assertEqual(self.selected([keyword]), ["delivery", "sales"])

    def test_partial_match_adds_nothing(self):
        self.assertEqual(self.selected(["合同签约日期", "签约"]), ["delivery"])

    def test_name_shared_by_several_databases_adds_nothing(self):
        self.assertEqual(self.selected(["地址"]), ["delivery"])

    def test_column_already_available_adds_nothing(self):
        self.assertEqual(self.selected(["地址"], chosen=("stock",)), ["stock"])
        self.assertEqual(self.selected(["配送方式"]), ["delivery"])

    def test_limit_and_off_switch(self):
        self.assertEqual(self.selected(["箱号", "签约日期"]), ["delivery", "archive"])
        self.assertEqual(self.selected(["签约日期"], max_label_databases=0), ["delivery"])

    def test_named_table_survives_the_table_limit(self):
        result = self.service(max_tables=1).retrieve("q", keywords=["签约日期"])
        self.assertEqual(result.selected_tables, {"delivery": ["trips"], "sales": ["contracts"]})
        self.assertIn("signed_on", result.to_prompt_context())

    def test_unreadable_column_neither_adds_nor_counts(self):
        for denied in ({"deny_tables": ("sales.contracts",)}, {"deny_columns": ("sales.contracts.signed_on",)}):
            with self.subTest(denied):
                policy = DataPolicy(allow_tables=("*",), **denied)
                self.assertEqual(self.selected(["签约日期"], access=policy), ["delivery"])
        # With the other owner hidden, the address has one database the caller can see.
        policy = DataPolicy(allow_tables=("*",), deny_tables=("sales.*",))
        self.assertEqual(self.selected(["地址"], access=policy), ["delivery", "stock"])


if __name__ == "__main__":
    unittest.main()
