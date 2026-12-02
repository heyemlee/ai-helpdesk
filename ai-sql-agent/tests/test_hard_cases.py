"""
难例集（`benchmark/hard_cases.json` 和 `benchmark/hard_cases_bizdb.json`）自身的质量守卫。

难例集按失败类型写（设计稿 sql-agent-loop.md §7.1）：跨库大中间结果、取值写法陷阱、JOIN 扇出、
三个库的链、先看数据再定写法。它不进门禁阈值，但 A/B 的「多答对至少 5 条」按它算，所以题本身
必须站得住：

- 两份题集各对着自己的库：`hard_cases.json` 对内置演示库（门禁用的那套），
  `hard_cases_bizdb.json` 对精简业务库（`benchmark.customer` 按固定种子现建的那套）。标准答案
  在各自的库上离线跑得通，非空、不重复；设计成空结果的题必须显式标 `expect_empty`（现在一道
  都没有）；
- 精简业务库是确定性生成的：另建一份，每条标准答案查出来的结果一样，否则金标会漂；
- 跨库大中间结果的题，第一步（`first_step_sql`，只读一个库）要带出 100 个以上的取值，超过
  流水线回填的 50 个上限，标准答案要跨库；
- 写了 `trap_sql` 的题，按那个失败类型写出来的 SQL 必须和标准答案对不上（同一个
  `result_matches`）——否则这道题测不出它要测的那种失败；
- gold_columns 都在各自的语义层里；题号两份之间、和别的题集之间都不撞。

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
from benchmark.customer import build_simple_erp  # noqa: E402
from benchmark.hard import CombinedRunner, hard_runner, merge_reports  # noqa: E402
from benchmark.runner import (  # noqa: E402
    HARD_CASES,
    HARD_CASES_BIZDB,
    HARD_CATEGORIES,
    HARD_GROUP,
    BenchmarkItemResult,
    BenchmarkReport,
    result_matches,
)

BENCHMARK = REPO / "benchmark"
DEMO_REF = re.compile(r"\b(erp|pm|mes|wms)\.([a-z_]+)\b")
DEMO = {"erp": "erp_db", "pm": "pm_db", "mes": "mes_db", "wms": "wms_db"}
BIZDB_REF = re.compile(r"\b(erp|prod|svc|wms)\.([a-z_]+)\b")
BIZDB = {"erp": "erp_db", "prod": "prod_db", "svc": "svc_db", "wms": "wms_db"}
LARGE_INTERMEDIATE = "hard_large_intermediate"
BACKFILL_LIMIT = 50
"""流水线跨库回填只带前 50 个取值：跨库大中间结果这一类测的就是超过它。"""

DEMO_FILE = "benchmark/hard_cases.json"
BIZDB_FILE = "benchmark/hard_cases_bizdb.json"

# 和 tests/test_dataset_quality.py 同一条规则：「<筛选>的<实体>的<聚合量>」要写明输出形状
AGGREGATE = re.compile(r"\b(SUM|COUNT|AVG)\s*\(", re.I)
GROUP_BY = re.compile(r"\bGROUP\s+BY\b", re.I)
AMBIGUOUS_SHAPE = re.compile(r"的.+的.*(总金额|总量|总数|数量|平均)")
PER_ENTITY_MARKERS = ("各", "每个", "每家", "每张", "分别", "按")
TOTAL_MARKERS = ("合计", "总共", "一共")


def _effectively_empty(rows):
    """没有行，或者只有全是 NULL 的行（对空集求 SUM 回来的那种）。"""
    return not rows or all(all(value is None for value in row.values()) for row in rows)


def _build_bizdb(root: Path):
    """按固定种子现建一份精简业务库，返回（语义层，ATTACH 好四个库的连接）。"""
    from ai_sql_agent.semantic import load_semantic_dir

    layer = load_semantic_dir(build_simple_erp(root))
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    for alias in BIZDB:
        conn.execute(f"ATTACH DATABASE '{root / 'simple' / (alias + '.db')}' AS {alias}")
    return layer, conn


def _rows(conn, sql):
    return [dict(row) for row in conn.execute(sql)]


class HardCasesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from ai_sql_agent.semantic.loader import demo_semantic_layer

        cls.demo_items = json.loads(HARD_CASES.read_text(encoding="utf-8"))
        cls.bizdb_items = json.loads(HARD_CASES_BIZDB.read_text(encoding="utf-8"))
        cls.items = cls.demo_items + cls.bizdb_items
        cls.tmpdir = tempfile.TemporaryDirectory()
        root = Path(cls.tmpdir.name)
        cls.demo_layer = demo_semantic_layer()
        cls.demo_conn = sqlite3.connect(":memory:")
        cls.demo_conn.row_factory = sqlite3.Row
        builders = {
            "erp": create_erp_demo_database, "pm": create_pm_demo_database,
            "mes": create_mes_demo_database, "wms": create_wms_demo_database,
        }
        for alias, build in builders.items():
            path = build(root / f"{alias}_demo.db")
            cls.demo_conn.execute(f"ATTACH DATABASE '{path}' AS {alias}")
        cls.bizdb_layer, cls.bizdb_conn = _build_bizdb(root / "bizdb")

    @classmethod
    def tearDownClass(cls):
        cls.demo_conn.close()
        cls.bizdb_conn.close()
        cls.tmpdir.cleanup()

    def cases(self):
        """每道题，连同它那份题集的库连接、语义层、表引用写法和别名 → 库名。"""
        for item in self.demo_items:
            yield item, self.demo_conn, self.demo_layer, DEMO_REF, DEMO
        for item in self.bizdb_items:
            yield item, self.bizdb_conn, self.bizdb_layer, BIZDB_REF, BIZDB

    def test_categories_and_sizes(self):
        counts = Counter(item["category"] for item in self.items)
        self.assertEqual(set(counts), set(HARD_CATEGORIES), "五类失败类型都要有题")
        self.assertGreaterEqual(len(self.items), 16)
        self.assertLessEqual(len(self.items), 25, "约 20–25 条：A/B 的「多答对 5 条」按这个规模定的")
        for category, count in counts.items():
            self.assertGreaterEqual(count, 4, f"{category} 至少 4 条")

    def test_large_intermediate_cases_live_on_the_business_databases(self):
        # 演示库每张表最多 12 行，跨库带不出 50 个以上的取值：这一类只能写在精简业务库上
        self.assertEqual([i["id"] for i in self.demo_items if i["category"] == LARGE_INTERMEDIATE], [])
        self.assertEqual({item["category"] for item in self.bizdb_items}, {LARGE_INTERMEDIATE})

    def test_ids_are_unique_and_do_not_clash_with_other_case_sets(self):
        ids = [item["id"] for item in self.items]
        self.assertEqual(len(ids), len(set(ids)), "两份难例集之间题号也不能撞")
        for item_id in ids:
            self.assertRegex(item_id, r"^hard\d{2}$")
        others = set()
        for name in ("dataset.json", "customer_cases.json", "holdout.json", "bilingual_cases.json"):
            others.update(entry["id"] for entry in json.loads((BENCHMARK / name).read_text(encoding="utf-8")))
        self.assertFalse(set(ids) & others)

    def test_gold_sql_runs_offline_and_returns_distinct_rows(self):
        for item, conn, *_rest in self.cases():
            with self.subTest(item=item["id"]):
                rows = _rows(conn, item["gold_sql"])
                if item.get("expect_empty"):
                    self.assertTrue(_effectively_empty(rows), "标了 expect_empty 的题，标准答案就该是空的")
                    continue
                self.assertFalse(_effectively_empty(rows), "空结果的题要显式标 expect_empty")
                values = [tuple(row.values()) for row in rows]
                self.assertEqual(len(values), len(set(values)), "标准答案有重复行：该去重就写 DISTINCT")

    def test_each_trap_really_misses(self):
        traps = [(item, conn) for item, conn, *_rest in self.cases() if item.get("trap_sql")]
        self.assertGreaterEqual(len(traps), 15)
        for item, conn in traps:
            with self.subTest(item=item["id"]):
                gold, trap = _rows(conn, item["gold_sql"]), _rows(conn, item["trap_sql"])
                self.assertFalse(result_matches(gold, trap), "陷阱写法和标准答案对得上，这道题测不出那种失败")

    def test_large_intermediate_first_step_exceeds_the_backfill_limit(self):
        for item in self.bizdb_items:
            with self.subTest(item=item["id"]):
                first = item["first_step_sql"]
                self.assertEqual(len({alias for alias, _t in BIZDB_REF.findall(first)}), 1, "第一步只读一个库")
                values = {tuple(row.values()) for row in _rows(self.bizdb_conn, first)}
                self.assertGreaterEqual(len(values), 100, "第一步要带出 100 个以上的取值")
                self.assertGreaterEqual(len({alias for alias, _t in BIZDB_REF.findall(item["gold_sql"])}), 2)
                # 陷阱就是「第一步只带前 50 个取值」的写法
                self.assertIn(f"LIMIT {BACKFILL_LIMIT}", item["trap_sql"])

    def test_business_database_build_is_deterministic(self):
        # 金标对着现建的库：另建一份，查出来的必须一模一样，否则金标会漂
        with tempfile.TemporaryDirectory() as tmp:
            _layer, conn = _build_bizdb(Path(tmp))
            try:
                for item in self.bizdb_items:
                    for key in ("gold_sql", "first_step_sql", "trap_sql"):
                        with self.subTest(item=item["id"], sql=key):
                            self.assertEqual(_rows(conn, item[key]), _rows(self.bizdb_conn, item[key]))
            finally:
                conn.close()

    def test_every_case_explains_its_failure_type(self):
        for item in self.items:
            self.assertTrue(item.get("note"), item["id"])

    def test_gold_columns_and_tables_exist_in_the_semantic_layer(self):
        for item, _conn, layer, table_ref, databases in self.cases():
            with self.subTest(item=item["id"]):
                self.assertTrue(item["gold_columns"])
                for qualified in item["gold_columns"]:
                    database, table, column = qualified.split(".")
                    self.assertIn(column, layer.databases[database].tables[table]["columns"], qualified)
                for alias, table in table_ref.findall(item["gold_sql"]):
                    self.assertIn(table, layer.databases[databases[alias]].tables)

    def test_three_db_chains_touch_three_databases(self):
        for item in self.items:
            if item["category"] != "hard_three_db_chain":
                continue
            used = {alias for alias, _table in DEMO_REF.findall(item["gold_sql"])}
            self.assertGreaterEqual(len(used), 3, item["id"])

    def test_aggregate_questions_state_their_output_shape(self):
        for item in self.items:
            gold, query = item["gold_sql"], item["query"]
            if not AGGREGATE.search(gold) or not AMBIGUOUS_SHAPE.search(query):
                continue
            markers = PER_ENTITY_MARKERS if GROUP_BY.search(gold) else TOTAL_MARKERS
            self.assertTrue(any(marker in query for marker in markers), item["id"])


def _item(item_id, *, correct=True, category="hard_join_fanout"):
    return BenchmarkItemResult(item_id=item_id, category=category, query="q", correct=correct)


def _report(ids, *, columns=86, correct=True):
    report = BenchmarkReport(total=len(ids), correct=0, total_columns=columns, planned_total=len(ids))
    for item_id in ids:
        item = _item(item_id, correct=correct)
        report.items.append(item)
        report.category_totals[item.category] = report.category_totals.get(item.category, 0) + 1
        if correct:
            report.correct += 1
            report.category_correct[item.category] = report.category_correct.get(item.category, 0) + 1
    return report


class _FakeRunner:
    """只会挑题和出报告的替身：测合并跑的先后、limit 和中途停下，不建库、不跑流水线。"""

    def __init__(self, name, ids, *, stop_after=None):
        self.dataset_path = BENCHMARK / name
        self.dataset = [{"id": item_id, "category": "hard_join_fanout"} for item_id in ids]
        self.mode = "pipeline"
        self.stop_after = stop_after
        self.calls = []

    def select(self, categories=None, ids=None, limit=None):
        items = [item for item in self.dataset if not categories or item["category"] in categories]
        return items[:limit] if limit else items

    def run(self, categories=None, ids=None, limit=None):
        self.calls.append(limit)
        chosen = [item["id"] for item in self.select(categories, ids, limit)]
        if self.stop_after is None:
            return _report(chosen)
        report = _report(chosen[: self.stop_after])
        report.planned_total = len(chosen)
        report.incomplete = True
        report.abort_reason = "model_unavailable"
        report.abort_detail = [{"scope": "item"}]
        return report


class CombinedRunnerTest(unittest.TestCase):
    def test_counts_add_up_and_column_totals_only_survive_when_equal(self):
        merged = merge_reports([_report(["a", "b"]), _report(["c"], correct=False)])
        self.assertEqual((merged.total, merged.correct, merged.planned_total), (3, 2, 3))
        self.assertEqual(merged.category_totals, {"hard_join_fanout": 3})
        self.assertEqual(merged.total_columns, 86)
        mixed = merge_reports([_report(["a"]), _report(["b"], columns=60)])
        self.assertEqual(mixed.total_columns, 0, "两套库字段数不同，算不出一个占比")
        self.assertEqual(mixed.avg_column_ratio, 0.0)

    def test_limit_counts_across_case_files_and_tags_each_item(self):
        first, second = _FakeRunner("a.json", ["a1", "a2", "a3"]), _FakeRunner("b.json", ["b1", "b2", "b3"])
        report = CombinedRunner([first, second]).run(limit=4)
        self.assertEqual([item.item_id for item in report.items], ["a1", "a2", "a3", "b1"])
        self.assertEqual((first.calls, second.calls), ([4], [1]))
        self.assertEqual(
            Counter(item.case_file for item in report.items), {"benchmark/a.json": 3, "benchmark/b.json": 1}
        )
        self.assertEqual(report.planned_total, 4)
        # limit 用完了，后面的题集不跑
        third = _FakeRunner("c.json", ["c1"])
        CombinedRunner([first, third]).run(limit=2)
        self.assertEqual(third.calls, [])

    def test_a_file_filtered_to_nothing_is_not_run(self):
        first, second = _FakeRunner("a.json", ["a1"]), _FakeRunner("b.json", ["b1"])
        second.dataset[0]["category"] = "hard_large_intermediate"
        report = CombinedRunner([first, second]).run(categories=["hard_large_intermediate"])
        self.assertEqual((first.calls, [item.item_id for item in report.items]), ([], ["b1"]))

    def test_stops_when_one_part_does_not_finish(self):
        first = _FakeRunner("a.json", ["a1", "a2", "a3"], stop_after=1)
        second = _FakeRunner("b.json", ["b1", "b2"])
        report = CombinedRunner([first, second]).run()
        self.assertTrue(report.incomplete)
        self.assertEqual(report.abort_reason, "model_unavailable")
        self.assertEqual(second.calls, [], "前一份没跑完，后面的不再跑")
        self.assertEqual((report.total, report.planned_total), (1, 5))


class HardCasesRunTest(unittest.TestCase):
    """入口：两份题集各在自己的库上跑，合成一份报告，汇总里自成一组。离线（Mock 模型），只验证跑得通。"""

    def setUp(self):
        from ai_sql_agent.core import get_settings, reload_settings

        self._tmp = tempfile.TemporaryDirectory()
        self._cwd = os.getcwd()
        os.chdir(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(reload_settings)
        self.addCleanup(os.chdir, self._cwd)
        # unittest discover 不加载 conftest.py：换到临时目录（读不到 .env 和 runtime_data/ 里存的
        # 模型设置）后按当前环境重读一遍配置；还配着模型凭证（比如 shell 里导出了 Key）就跳过——
        # 这组只验离线入口，不该发真实请求、花钱
        reload_settings()
        if get_settings().has_model_credentials:
            self.skipTest("配着模型凭证：这组只验离线入口，不该发真实请求")

    def test_runs_both_case_files_into_one_report(self):
        with hard_runner() as runner:
            report = runner.run(categories=[LARGE_INTERMEDIATE, "hard_value_spelling"])
            demo_only = runner.run(categories=["hard_join_fanout"], limit=2)
        self.assertFalse(report.incomplete)
        self.assertEqual(Counter(item.case_file for item in report.items), {DEMO_FILE: 5, BIZDB_FILE: 5})
        self.assertEqual((report.total, report.planned_total), (10, 10))
        self.assertEqual(list(report.grouped_accuracy()), [HARD_GROUP])
        self.assertEqual(report.total_columns, 0, "两套库字段数不同，不算进图字段占比")
        payload = report.to_dict()["items"]
        self.assertEqual({entry["case_file"] for entry in payload}, {DEMO_FILE, BIZDB_FILE})
        for item in report.items:
            self.assertIn("duration_s", item.cost)
        # 按类别筛掉了业务库那一份：不跑它，字段数也就只有一套
        self.assertEqual({item.case_file for item in demo_only.items}, {DEMO_FILE})
        self.assertNotEqual(demo_only.total_columns, 0)


if __name__ == "__main__":
    unittest.main()
