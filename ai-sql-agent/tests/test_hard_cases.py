"""
难例集（`benchmark/hard_cases.json`）自身的质量守卫。

难例集按失败类型写（设计稿 sql-agent-loop.md §7.1）：跨库大中间结果、取值写法陷阱、JOIN 扇出、
三个库的链、先看数据再定写法。它不进门禁阈值，但 A/B 的「多答对至少 5 条」按它算，所以题本身
必须站得住：

- 标准答案在内置演示库（门禁用的那套）上离线跑得通，非空、不重复；设计成空结果的题必须显式
  标 `expect_empty`（现在一道都没有）；
- 写了 `trap_sql` 的题，按那个失败类型写出来的 SQL 必须和标准答案对不上（同一个
  `result_matches`）——否则这道题测不出它要测的那种失败；
- gold_columns 都在演示语义层里；题号不和别的题集撞。

**不替代**模型回归——答得对不对，要配真实模型跑 `python -m benchmark.run_benchmark --hard`。
"""
import json
import os
import re
import sqlite3
import sys
import tempfile
import unittest
from collections import Counter
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from ai_sql_agent.pipeline.demo_data import (  # noqa: E402
    create_erp_demo_database,
    create_mes_demo_database,
    create_pm_demo_database,
    create_wms_demo_database,
)
from benchmark.runner import (  # noqa: E402
    HARD_CASES,
    HARD_CATEGORIES,
    HARD_GROUP,
    BenchmarkRunner,
    result_matches,
)

BENCHMARK = REPO / "benchmark"
TABLE_REF = re.compile(r"\b(erp|pm|mes|wms)\.([a-z_]+)\b")
DEMO = {"erp": "erp_db", "pm": "pm_db", "mes": "mes_db", "wms": "wms_db"}

# 和 tests/test_dataset_quality.py 同一条规则：「<筛选>的<实体>的<聚合量>」要写明输出形状
AGGREGATE = re.compile(r"\b(SUM|COUNT|AVG)\s*\(", re.I)
GROUP_BY = re.compile(r"\bGROUP\s+BY\b", re.I)
AMBIGUOUS_SHAPE = re.compile(r"的.+的.*(总金额|总量|总数|数量|平均)")
PER_ENTITY_MARKERS = ("各", "每个", "每家", "每张", "分别", "按")
TOTAL_MARKERS = ("合计", "总共", "一共")


def _effectively_empty(rows):
    """没有行，或者只有全是 NULL 的行（对空集求 SUM 回来的那种）。"""
    return not rows or all(all(value is None for value in row.values()) for row in rows)


class HardCasesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from ai_sql_agent.semantic.loader import demo_semantic_layer

        cls.items = json.loads(HARD_CASES.read_text(encoding="utf-8"))
        cls.layer = demo_semantic_layer()
        cls.tmpdir = tempfile.TemporaryDirectory()
        root = Path(cls.tmpdir.name)
        cls.conn = sqlite3.connect(":memory:")
        cls.conn.row_factory = sqlite3.Row
        builders = {
            "erp": create_erp_demo_database, "pm": create_pm_demo_database,
            "mes": create_mes_demo_database, "wms": create_wms_demo_database,
        }
        for alias, build in builders.items():
            path = build(root / f"{alias}_demo.db")
            cls.conn.execute(f"ATTACH DATABASE '{path}' AS {alias}")

    @classmethod
    def tearDownClass(cls):
        cls.conn.close()
        cls.tmpdir.cleanup()

    def rows(self, sql):
        return [dict(row) for row in self.conn.execute(sql)]

    def test_categories_and_sizes(self):
        counts = Counter(item["category"] for item in self.items)
        self.assertLessEqual(set(counts), set(HARD_CATEGORIES), "只用这五类失败类型")
        self.assertGreaterEqual(len(self.items), 16)
        self.assertLessEqual(len(self.items), 25, "约 20 条：A/B 的「多答对 5 条」按这个规模定的")
        for category, count in counts.items():
            self.assertGreaterEqual(count, 4, f"{category} 写了就至少 4 条")

    def test_ids_are_unique_and_do_not_clash_with_other_case_sets(self):
        ids = [item["id"] for item in self.items]
        self.assertEqual(len(ids), len(set(ids)))
        for item_id in ids:
            self.assertRegex(item_id, r"^hard\d{2}$")
        others = set()
        for name in ("dataset.json", "customer_cases.json", "holdout.json", "bilingual_cases.json"):
            others.update(entry["id"] for entry in json.loads((BENCHMARK / name).read_text(encoding="utf-8")))
        self.assertFalse(set(ids) & others)

    def test_gold_sql_runs_offline_and_returns_distinct_rows(self):
        for item in self.items:
            with self.subTest(item=item["id"]):
                rows = self.rows(item["gold_sql"])
                if item.get("expect_empty"):
                    self.assertTrue(_effectively_empty(rows), "标了 expect_empty 的题，标准答案就该是空的")
                    continue
                self.assertFalse(_effectively_empty(rows), "空结果的题要显式标 expect_empty")
                values = [tuple(row.values()) for row in rows]
                self.assertEqual(len(values), len(set(values)), "标准答案有重复行：该去重就写 DISTINCT")

    def test_each_trap_really_misses(self):
        traps = [item for item in self.items if item.get("trap_sql")]
        self.assertGreaterEqual(len(traps), 10)
        for item in traps:
            with self.subTest(item=item["id"]):
                gold, trap = self.rows(item["gold_sql"]), self.rows(item["trap_sql"])
                self.assertFalse(result_matches(gold, trap), "陷阱写法和标准答案对得上，这道题测不出那种失败")

    def test_every_case_explains_its_failure_type(self):
        for item in self.items:
            self.assertTrue(item.get("note"), item["id"])

    def test_gold_columns_and_tables_exist_in_the_demo_semantic_layer(self):
        for item in self.items:
            with self.subTest(item=item["id"]):
                self.assertTrue(item["gold_columns"])
                for qualified in item["gold_columns"]:
                    database, table, column = qualified.split(".")
                    self.assertIn(column, self.layer.databases[database].tables[table]["columns"], qualified)
                for alias, table in TABLE_REF.findall(item["gold_sql"]):
                    self.assertIn(table, self.layer.databases[DEMO[alias]].tables)

    def test_three_db_chains_touch_three_databases(self):
        for item in self.items:
            if item["category"] != "hard_three_db_chain":
                continue
            used = {alias for alias, _table in TABLE_REF.findall(item["gold_sql"])}
            self.assertGreaterEqual(len(used), 3, item["id"])

    def test_aggregate_questions_state_their_output_shape(self):
        for item in self.items:
            gold, query = item["gold_sql"], item["query"]
            if not AGGREGATE.search(gold) or not AMBIGUOUS_SHAPE.search(query):
                continue
            markers = PER_ENTITY_MARKERS if GROUP_BY.search(gold) else TOTAL_MARKERS
            self.assertTrue(any(marker in query for marker in markers), item["id"])


class HardCasesRunTest(unittest.TestCase):
    """入口：难例集用门禁同一套演示库跑，汇总里自成一组。离线（Mock 模型），只验证跑得通。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._cwd = os.getcwd()
        os.chdir(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(os.chdir, self._cwd)

    def test_runs_on_the_demo_databases_as_its_own_group(self):
        runner = BenchmarkRunner(dataset_path=HARD_CASES)
        self.addCleanup(runner.gold_executor.close)
        report = runner.run(limit=2)
        self.assertFalse(report.incomplete)
        self.assertEqual(report.total, 2)
        self.assertEqual(list(report.grouped_accuracy()), [HARD_GROUP])
        for item in report.items:
            self.assertIn("duration_s", item.cost)


if __name__ == "__main__":
    unittest.main()
