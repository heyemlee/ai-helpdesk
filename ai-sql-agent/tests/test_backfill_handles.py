"""
流水线的跨步回填接上结果句柄（设计稿 pipeline-large-intermediate.md §5–§7，PR-H1）。

开关 `AI_SQL_BACKFILL_HANDLES`（PR-H1 默认关，PR-H2 起默认开）开着时，上一步某列取值 51–1000 个，回填不再写「取值太多」，
改给一行句柄引用 `列 IN ({{rk.列}})`；下一步写的引用执行前展开，展开后的 SQL 再过单库守卫、权限预判、
自比较和执行器。展开失败当成一次执行失败进修复，修复看模板、每个候选重新展开。

全部离线：句柄和回填文本直接调；整条流水线用演示库，规划和 SQL 生成打桩（同 test_backfill_truncation）。
"""
import datetime
import json
import os
import random
import sqlite3
import tempfile
import unittest
import uuid
from decimal import Decimal
from pathlib import Path
from typing import List
from unittest import mock

import sqlglot
from sqlglot import exp

from ai_sql_agent.api.result_summary import run_outcome, summarize_result
from ai_sql_agent.core import get_settings, reload_settings
from ai_sql_agent.core.metrics import render_metrics
from ai_sql_agent.core.run_context import RunContext, use_run
from ai_sql_agent.execution.objects import MCPExecutionResult
from ai_sql_agent.feedback.store import _to_certified
from ai_sql_agent.generation.coder_client import CoderModelClient
from ai_sql_agent.pipeline import PipelineConfig, Text2SQLPipeline
from ai_sql_agent.pipeline.loop_tools import LoopBudget
from ai_sql_agent.pipeline.result_handles import HANDLE_MAX_BYTES, HandleError, HandleTable
from ai_sql_agent.pipeline.text2sql_pipeline import _StepExpansion, question_backfill_path
from ai_sql_agent.planning.objects import CotPlanningResult, CotPlanningStep
from ai_sql_agent.repair.repairer import PLACEHOLDER_RULE, SqlRepairService
from ai_sql_agent.validation import AnomalyType

serialize = Text2SQLPipeline._serialize_step_result

MALICIOUS = [
    "'",
    "''",
    "\\",
    "--",
    "/*",
    "*/",
    ";",
    "$$",
    "\n",
    "中文取值",
    "😀",
    "x'); DROP TABLE t; --",
    "$$; DROP TABLE t; $$",
    "a /* b */ c",
    "line\nbreak -- tail",
]
"""§6.1 的恶意取值：引号、反斜杠、注释、分号、美元引号、换行、中文、emoji，和几种拼起来的。"""

FILLER = [f"SO-{number:04d}" for number in range(1, 51)]
"""凑够 51 个取值，进引用档。"""


def result_of(rows, columns=None, *, database="erp_db", sql="SELECT 1", **overrides):
    rows = [dict(row) for row in rows]
    arguments = dict(
        database=database, sql=sql, success=True,
        columns=list(columns if columns is not None else (rows[0] if rows else [])),
        rows=rows, row_count=len(rows),
    )
    arguments.update(overrides)
    return MCPExecutionResult(**arguments)


def column(values, name="order_no", **overrides):
    return result_of([{name: value} for value in values], [name], **overrides)


def offer(result, *, step=1, dialect="sqlite", max_bytes=HANDLE_MAX_BYTES):
    """开关开着时的回填：句柄表里按步骤号登记这一步，再序列化。"""
    table = HandleTable()
    table.register(result, handle_id=f"r{step}")
    return serialize(result, step=step, handles=table, dialect=dialect, max_bytes=max_bytes)


def parsed_in_list(sql, dialect):
    """展开后的 SQL 解析回来：只有一条语句、一个 IN 节点；返回 IN 里的节点和整棵树。"""
    statements = sqlglot.parse(sql, read=dialect)
    assert len(statements) == 1, statements
    (node,) = list(statements[0].find_all(exp.In))
    return node.expressions, statements[0]


def sql_texts(value):
    """A2A 数据里所有 SQL 字段（sql、final_sql、original_sql、repaired_sql）的取值。"""
    if isinstance(value, dict):
        for key, item in value.items():
            if key in {"sql", "final_sql", "original_sql", "repaired_sql"} and isinstance(item, str):
                yield item
            else:
                yield from sql_texts(item)
    elif isinstance(value, list):
        for item in value:
            yield from sql_texts(item)


def shape(tree):
    """语法树的形状（节点类型的先序序列）：多出任何节点，形状就变了。"""
    return [type(node).__name__ for node in tree.walk()]


# ---------------------------------------------------------------------------
# 句柄模块：按步骤号登记、体积上限
# ---------------------------------------------------------------------------


class HandleTableForPipelineTest(unittest.TestCase):
    def test_explicit_ids_skip_dedup_and_reject_bad_or_taken_ids(self):
        table = HandleTable()
        first = table.register(column(["A"], sql="SELECT order_no FROM orders"), handle_id="r1")
        again = table.register(column(["A"], sql="SELECT order_no FROM orders"), handle_id="R3")
        self.assertEqual((first.id, again.id), ("r1", "r3"), "同一条 SQL 也是两步，各有各的编号")
        # 自动编号（工具循环）跳过已占的编号
        self.assertEqual(table.register(column(["B"], sql="SELECT 2"), dialect="sqlite").id, "r4")
        self.assertEqual(table.register(column(["C"], sql="SELECT 3"), dialect="sqlite").id, "r5")
        for bad in ("r1", "x1", "r0", "r", "1"):
            with self.subTest(handle_id=bad), self.assertRaises(ValueError):
                table.register(column(["D"]), handle_id=bad)

    def test_expansion_over_the_byte_cap_is_too_large(self):
        values = [f"{'长' * 40}{number}" for number in range(60)]
        table = HandleTable()
        table.register(column(values), handle_id="r1")
        sql = "SELECT id FROM t WHERE order_no IN ({{r1.order_no}})"
        size = len(table.expand(sql, dialect="sqlite").sql.encode("utf-8"))
        self.assertEqual(table.expand(sql, dialect="sqlite", max_bytes=size).sql.count("'长"), 60)
        with self.assertRaises(HandleError) as caught:
            table.expand(sql, dialect="sqlite", max_bytes=size - 1)
        self.assertEqual(caught.exception.code, "too_large")
        self.assertIn(str(size), str(caught.exception))
        # 没有引用的 SQL 不看体积，原样放行
        plain = "SELECT id FROM t WHERE note = '" + "x" * 5000 + "'"
        self.assertEqual(table.expand(plain, dialect="sqlite", max_bytes=1024).sql, plain)

    def test_reference_checks_the_column_before_offering_it(self):
        table = HandleTable()
        table.register(column([f"J{number}" for number in range(1001)]), handle_id="r1")
        table.register(column(["J1", "J2"], name="Order_No"), handle_id="r2")
        table.register(column([f"J{n}" for n in range(60)], truncated=True), handle_id="r3")
        with self.assertRaises(HandleError) as caught:
            table.reference("r1", "order_no", dialect="sqlite")
        self.assertEqual(caught.exception.code, "too_many_values")
        self.assertEqual(table.reference("r2", "Order_No", dialect="postgres"), ("{{r2.Order_No}}", 2))
        with self.assertRaises(HandleError) as caught:
            table.reference("r3", "order_no", dialect="sqlite")
        self.assertEqual(caught.exception.code, "truncated_handle")
        with self.assertRaises(ValueError):
            table.reference("r2", "Order_No", dialect="oracle")

    def test_loop_budget_reads_the_byte_cap(self):
        with mock.patch.dict(os.environ, {"AI_SQL_HANDLE_MAX_BYTES": "2048"}):
            reload_settings()
            try:
                self.assertEqual(LoopBudget.from_settings(get_settings()).handle_max_bytes, 2048)
            finally:
                reload_settings()
        self.assertEqual(LoopBudget().handle_max_bytes, HANDLE_MAX_BYTES)


# ---------------------------------------------------------------------------
# 回填分档（§3、§5.2）
# ---------------------------------------------------------------------------


class BackfillTierTest(unittest.TestCase):
    def test_the_design_example_text(self):
        """§5.2 的例子：108 个单号，原来那行「取值太多」换成引用行和说明，其余一字不差。"""
        values = [f"J{number:05d}" for number in range(1, 109)]
        backfill = offer(column(values))
        head, _, payload = backfill.text.partition("部分结果（JSON）：\n")
        self.assertEqual(head, "\n".join([
            "共 108 行，字段：order_no",
            "下面只列出了前 50 行。",
            "以下字段取值超过 50 个，系统已经登记了完整列表（order_no：108 个）。"
            "写 SQL 时把下面这一行原样放进 WHERE，执行前系统会把占位符换成全部取值：",
            "  order_no IN ({{r1.order_no}})",
            "占位符只能单独放在 IN ( ) 或 NOT IN ( ) 里。不要从下面的 JSON 里抄取值，JSON 只列了一部分。",
            "",
        ]))
        self.assertEqual(json.loads(payload)["row_count"], 108)
        self.assertEqual(len(json.loads(payload)["rows"]), 50)
        self.assertEqual((backfill.offered, backfill.dropped, backfill.refused), ((("order_no", 108),), (), ()))
        self.assertEqual(serialize(column(values), step=1).text.split("\n")[2],
                         "以下字段取值太多（超过 50 个），不能用字面量回填：", "关着时照旧")

    def test_tier_edges(self):
        for count, offered, refused in (
            (50, (), ()),
            (51, (("order_no", 51),), ()),
            (1000, (("order_no", 1000),), ()),
            (1001, (), (("order_no", "too_many_values"),)),
        ):
            with self.subTest(count=count):
                result = column([f"J{number:05d}" for number in range(count)])
                backfill = offer(result)
                self.assertEqual((backfill.offered, backfill.refused), (offered, refused))
                if offered:
                    self.assertIn("  order_no IN ({{r1.order_no}})", backfill.text)
                    self.assertEqual(backfill.dropped, ())
                    self.assertIs(backfill.handles is not None, True)
                else:
                    self.assertEqual(backfill.text, serialize(result, step=1).text, "没给引用就一字不差")
                    self.assertIsNone(backfill.handles)

    def test_refused_columns_keep_todays_text_with_the_reason(self):
        sixty = [f"J{number:03d}" for number in range(60)]
        cases = {
            "truncated_source": (column(sixty, row_count=80), {}),
            "truncated_source ": (column(sixty, truncated=True), {}),
            "unsupported_value": (column(sixty + [float("nan")]), {}),
            "unsupported_value ": (column(sixty + ["NUL\x00"]), {}),
            "too_large": (column([f"{'长' * 100}{n}" for n in range(60)]), {"max_bytes": 1024}),
            "unsupported_dialect": (column(sixty), {"dialect": "oracle"}),
            "unsupported_dialect ": (column(sixty), {"dialect": ""}),
        }
        for reason, (result, options) in cases.items():
            with self.subTest(reason=reason):
                backfill = offer(result, **options)
                self.assertEqual(backfill.offered, ())
                self.assertEqual(backfill.refused, (("order_no", reason.strip()),))
                self.assertEqual(backfill.text, serialize(result, step=1).text)
                self.assertEqual([name for name, _ in backfill.dropped], ["order_no"])

    def test_mixed_result_lists_each_tier_in_order(self):
        rows = [
            {"job_no": f"J{number % 8}", "order_no": f"SO-{number % 108:04d}", "note": f"n{number}",
             "a": f"A{number % 60}"}
            for number in range(1001)
        ]
        backfill = offer(result_of(rows, ["job_no", "order_no", "note", "a"]), step=2)
        lines = backfill.text.split("\n")
        self.assertEqual(lines[:4], [
            "共 1001 行，字段：job_no, order_no, note, a",
            "下面只列出了前 50 行。",
            "可直接用作本步骤的字面量筛选条件：",
            "  job_no IN ('J0', 'J1', 'J2', 'J3', 'J4', 'J5', 'J6', 'J7')",
        ])
        self.assertEqual(lines[4], "以下字段取值超过 50 个，系统已经登记了完整列表（order_no：108 个，a：60 个）。"
                                   "写 SQL 时把要用的那一行原样放进 WHERE，执行前系统会把占位符换成全部取值：")
        self.assertEqual(lines[5:7], ["  order_no IN ({{r2.order_no}})", "  a IN ({{r2.a}})"])
        self.assertTrue(lines[7].startswith("占位符只能单独放在 IN ( ) 或 NOT IN ( ) 里。"))
        self.assertEqual(lines[8:10], ["以下字段取值太多（超过 50 个），不能用字面量回填：", "  note：去重后 1001 个取值"])
        self.assertEqual(lines[10], "部分结果（JSON）：")
        self.assertEqual(backfill.refused, (("note", "too_many_values"),))
        self.assertEqual(backfill.listed, ("job_no",))


class LiteralTierUnchangedPropertyTest(unittest.TestCase):
    """§8.1 第 3 条 a：每列不超过 50 个取值时，开关开和关的回填文本逐字节相同，也不看句柄表。"""

    POOL = [
        0, 1, -7, 2 ** 40, 3.5, -0.25, True, False, None, Decimal("12.50"),
        "O'Brien", "back\\slash", "line\nbreak", "中文", "😀", "--", ";", "$$", "",
        datetime.date(2024, 1, 2), datetime.datetime(2024, 1, 2, 3, 4, 5),  # noqa: DTZ001
    ]

    def test_random_results_serialize_the_same_with_handles_on(self):
        rng = random.Random(20261209)
        for case in range(300):
            columns = [f"c{index}" for index in range(rng.randint(1, 4))]
            candidates = self.POOL + [f"v{number}" for number in range(60)]
            # 每列先定好至多 50 个不同的取值（50 个的边界也要常碰到），行里只从这些里取
            pools = {name: rng.sample(candidates, rng.choice([1, 2, 10, 49, 50, rng.randint(1, 50)]))
                     for name in columns}
            rows = [{name: rng.choice(pools[name]) for name in columns} for _ in range(rng.randint(1, 140))]
            overrides = {}
            if rng.random() < 0.2:
                overrides["row_count"] = len(rows) + rng.randint(1, 50)
            if rng.random() < 0.1:
                overrides["truncated"] = True
            result = result_of(rows, columns, **overrides)
            with self.subTest(case=case):
                table = HandleTable()
                table.register(result, handle_id="r1")
                with mock.patch.object(HandleTable, "reference", side_effect=AssertionError("不该给引用")):
                    on = serialize(result, step=1, handles=table, dialect="postgres")
                off = serialize(result, step=1)
                self.assertEqual(on.text, off.text)
                self.assertEqual((on.offered, on.refused, on.handles), ((), (), None))
                self.assertEqual((on.listed, on.dropped), (off.listed, off.dropped))


# ---------------------------------------------------------------------------
# §6.1 恶意取值：展开后恰好一个 IN 列表、N 个字面量
# ---------------------------------------------------------------------------


class MaliciousValueTest(unittest.TestCase):
    TEMPLATE = "SELECT id FROM t WHERE k {operator} ({{{{r1.k}}}}) AND tail = 'end'"

    def expanded(self, values, dialect, operator="IN"):
        backfill = offer(column(values, name="k"), dialect=dialect)
        self.assertEqual(backfill.offered, (("k", len(values)),))
        expansion = _StepExpansion(backfill, dialect)
        sql, error = expansion.expand(self.TEMPLATE.format(operator=operator))
        self.assertIsNone(error)
        return sql

    def test_each_value_stays_one_literal(self):
        benign = {dialect: parsed_in_list(self.expanded(FILLER + ["SO-0051"], dialect), dialect)[1]
                  for dialect in ("sqlite", "postgres")}
        for dialect in ("sqlite", "postgres"):
            for operator in ("IN", "NOT IN"):
                for value in MALICIOUS:
                    with self.subTest(dialect=dialect, operator=operator, value=value):
                        values = FILLER + [value]
                        nodes, tree = parsed_in_list(self.expanded(values, dialect, operator), dialect)
                        self.assertEqual(len(nodes), 51)
                        self.assertTrue(all(isinstance(node, exp.Literal) and node.is_string for node in nodes))
                        self.assertEqual([node.to_py() for node in nodes], values)
                        where = tree.args["where"].this
                        self.assertIsInstance(where, exp.And, "IN 后面的条件原样还在")
                        self.assertEqual(where.expression.sql(dialect=dialect), "tail = 'end'")
                        if operator == "IN":
                            self.assertEqual(shape(tree), shape(benign[dialect]), "没有多出任何节点")

    def test_all_malicious_values_together(self):
        values = FILLER + MALICIOUS
        for dialect in ("sqlite", "postgres"):
            with self.subTest(dialect=dialect):
                nodes, tree = parsed_in_list(self.expanded(values, dialect), dialect)
                self.assertEqual([node.to_py() for node in nodes], values)
                self.assertEqual(len(list(tree.find_all(exp.EQ))), 1)

    def test_expanded_values_run_as_data_on_sqlite(self):
        values = FILLER + MALICIOUS
        db = sqlite3.connect(":memory:")
        db.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, k TEXT, tail TEXT)")
        db.executemany("INSERT INTO t (k, tail) VALUES (?, 'end')", [(value,) for value in values + ["other"]])
        sql = self.expanded(values, "sqlite")
        self.assertEqual(db.execute(sql).fetchall(), [(number,) for number in range(1, len(values) + 1)])
        self.assertEqual(db.execute("SELECT count(*) FROM t").fetchone(), (len(values) + 1,), "表还在")

    def test_nul_nan_and_infinity_are_refused(self):
        for value in ("NUL\x00inside", float("nan"), float("inf"), float("-inf")):
            with self.subTest(value=repr(value)):
                backfill = offer(column(FILLER + [f"SO-{n}" for n in range(60, 70)] + [value]))
                self.assertEqual(backfill.refused, (("order_no", "unsupported_value"),))


class StepExpansionTest(unittest.TestCase):
    def test_inactive_without_an_offer_never_calls_expand(self):
        result = column([f"J{number}" for number in range(80)])
        cases = {
            "开关关": serialize(result, step=1),
            "没有超过 50 个的列": offer(column(["J1", "J2"])),
            "没有回填": None,
        }
        for name, backfill in cases.items():
            with self.subTest(case=name), \
                    mock.patch.object(HandleTable, "expand", side_effect=AssertionError("不该展开")):
                expansion = _StepExpansion(backfill, "sqlite")
                template = "SELECT 1 FROM t WHERE x IN ({{r1.order_no}})"
                self.assertFalse(expansion.active)
                self.assertEqual(expansion.expand(template), (template, None))
                self.assertEqual(expansion.executed(template), template)
                self.assertEqual(expansion.counts(template), {})

    def test_errors_are_recorded_per_attempt_and_scrubbed_from_repairs(self):
        backfill = offer(column([f"J{number}" for number in range(60)]))
        expansion = _StepExpansion(backfill, "sqlite")
        misplaced = "SELECT 1 FROM t WHERE order_no = {{r1.order_no}}"
        fixed = "SELECT 1 FROM t WHERE order_no IN ({{r1.order_no}})"
        self.assertEqual(expansion.expand(misplaced, attempt=False)[0], "")
        self.assertEqual(expansion.attempt_errors, [], "单库守卫看一眼不算一次执行")
        sql, error = expansion.expand(misplaced)
        self.assertEqual((sql, error.code), ("", "bad_position"))
        executed, _ = expansion.expand(fixed)
        self.assertEqual(executed.count("'J"), 60)
        self.assertEqual(expansion.attempt_errors, ["bad_position"])
        self.assertTrue(expansion.failed(misplaced))
        self.assertEqual(expansion.counts(fixed), {"r1.order_no": 60})
        attempt = expansion.scrub_attempt({"original_sql": misplaced, "repaired_sql": fixed, "attempt_no": 1})
        self.assertEqual(attempt, {"original_sql": "", "repaired_sql": executed, "attempt_no": 1})


class RepairPromptTest(unittest.TestCase):
    class Coder:
        def __init__(self, answer):
            self.answer, self.prompts = answer, []

        def model_available(self):
            return True

        def generate_sql(self, prompt):
            self.prompts.append(prompt)
            return self.answer

        def clean_sql(self, text):
            return text

    def repair_prompt(self, sql):
        coder = self.Coder("SELECT 2")
        service = SqlRepairService(coder_client=coder)
        service.repair(
            database="erp_db", sql=sql, error_message="near \"=\": syntax error",
            local_schema="", execute=lambda database, candidate: MCPExecutionResult(
                database=database, sql=candidate, success=True, columns=[], rows=[], row_count=0),
        )
        (prompt,) = coder.prompts
        return prompt

    def test_placeholder_rule_only_when_the_sql_has_one(self):
        with_placeholder = self.repair_prompt("SELECT 1 FROM t WHERE x = {{r1.x}}")
        self.assertIn("5. 修复后的SQL需要符合下方「方言约束」。\n" + PLACEHOLDER_RULE + "\n\n# 方言约束", with_placeholder)
        self.assertIn("{{rK.列名}}", with_placeholder)
        plain = self.repair_prompt("SELECT 1 FROM t WHERE x = 1")
        self.assertNotIn("占位符", plain)
        self.assertIn("5. 修复后的SQL需要符合下方「方言约束」。\n\n# 方言约束", plain)


# ---------------------------------------------------------------------------
# 整条流水线（演示库）
# ---------------------------------------------------------------------------


class _OfflinePipeline:
    """演示库 + 打桩的规划和 SQL 生成；不碰 pgvector，在临时目录里跑（同 test_backfill_truncation）。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._cwd = os.getcwd()
        self._env = mock.patch.dict(os.environ, {"AI_SQL_PGVECTOR_DSN": ""})
        self._env.start()
        os.chdir(self._tmp.name)
        self.addCleanup(self._restore)
        reload_settings()

    def _restore(self):
        os.chdir(self._cwd)
        self._env.stop()
        reload_settings()
        self._tmp.cleanup()


class DenyLaborHour:
    """数据权限：mes_db.labor_hour 不让看，其余都行。"""

    def allows_table(self, database, table):
        return not (database == "mes_db" and table == "labor_hour")

    def allows_column(self, database, table, column):
        return self.allows_table(database, table)

    def restricts_columns(self, database, table):
        return False

    def is_unrestricted(self):
        return False


class HandlePipelineTest(_OfflinePipeline, unittest.TestCase):
    """
    第 1 步在 erp_db 带出工程号 job_no（8 个，字面量档）和 job_key（80 个：8 个真的工程号，加上 72 个查不到
    的变体），第 2 步到 mes_db 按它们找工单。开关开着时，第 2 步拿到的是 `job_key IN ({{r1.job_key}})` 那一行。
    """

    FIRST = ("erp_db", "sales_order.job_no，payment.payment_id",
             "列出订单和付款记录的组合，输出job_no", "sales_order.job_no")
    USES_IT = ("mes_db", "work_order.job_no，work_order.workshop",
               "先读取上一步结果中的job_no列表；再筛选这些job_no的工单；最后输出workshop",
               "work_order.workshop")
    USES_NOTHING = ("mes_db", "work_order.workshop，work_order.work_status",
                    "参考上一步的结果，统计已完成工单所在的车间", "work_order.workshop")
    EIGHTY_KEYS = (
        "SELECT o.job_no, CASE WHEN p.rowid = 1 THEN o.job_no ELSE o.job_no || '-' || p.rowid END AS job_key "
        "FROM sales_order o, payment p ORDER BY o.job_no, p.rowid;"
    )
    EIGHT_KEYS = "SELECT job_no FROM sales_order ORDER BY job_no;"
    REAL_JOBS = tuple(f"J2400{number}" for number in range(1, 9))
    TEMPLATE = "SELECT job_no, workshop FROM work_order WHERE job_no IN ({{r1.job_key}}) ORDER BY job_no;"
    MISPLACED = "SELECT job_no, workshop FROM work_order WHERE job_no = {{r1.job_key}} ORDER BY job_no;"
    COPIES_TWO = "SELECT job_no, workshop FROM work_order WHERE job_no IN ('J24001', 'J24001-2') ORDER BY job_no;"
    NO_VALUE = "SELECT workshop FROM work_order WHERE work_status = 'finished' GROUP BY workshop;"
    LITERAL_ONLY = "SELECT job_no, workshop FROM work_order WHERE job_no IN ('J24001', 'J24002');"
    QUERY = "这些订单的工单都在哪个车间"

    def run_pipeline(self, plan, replies, *, handles=True, access=None, model_repair=False, **config):
        prompts: List[str] = []
        events: List[tuple] = []
        replies = iter(replies)

        def generate_sql(client_self, prompt):
            prompts.append(prompt)
            return next(replies)

        def fixed_plan(pipeline_self, prepared):
            steps = [
                CotPlanningStep(step_no=index, database=database, processing_objects=objects,
                                operation_instruction=instruction, output_target=target,
                                expected_cardinality="")
                for index, (database, objects, instruction, target) in enumerate(plan, start=1)
            ]
            return CotPlanningResult(user_query="q", prompt="", raw_output="", steps=steps)

        patches = [
            mock.patch.object(Text2SQLPipeline, "_plan", fixed_plan),
            mock.patch.object(CoderModelClient, "generate_sql", generate_sql),
        ]
        if model_repair:
            patches.append(mock.patch.object(CoderModelClient, "model_available", lambda self: True, create=True))
        run = RunContext(run_id=uuid.uuid4().hex,
                         sink=lambda kind, stage, step, attrs: events.append((kind, step, dict(attrs))))
        pipeline_config = PipelineConfig(backfill_handles=handles, **config)
        kwargs = {"access": access} if access is not None else {}
        started = []
        try:
            for patch in patches:
                patch.start()
                started.append(patch)
            with use_run(run):
                result = Text2SQLPipeline(pipeline_config).run(self.QUERY, **kwargs)
        finally:
            for patch in reversed(started):
                patch.stop()
        return prompts, result, events

    def rows_for_real_jobs(self):
        """把 8 个真工程号直接写成字面量查一遍，当作展开后应得的结果。"""
        listed = ", ".join(f"'{job}'" for job in self.REAL_JOBS)
        sql = f"SELECT job_no, workshop FROM work_order WHERE job_no IN ({listed}) ORDER BY job_no;"
        _, result, _ = self.run_pipeline([self.USES_IT], [sql])
        rows = result.step_logs[0].execution_result["rows"]
        self.assertTrue(rows)
        return rows

    @staticmethod
    def summary(result):
        from ai_sql_agent.memory import ConversationMemoryContext, ShortTermContext
        from ai_sql_agent.pipeline import RoutedSqlAgentResult
        from ai_sql_agent.pipeline.routing import RouteDecision, RouteType

        return summarize_result(RoutedSqlAgentResult(
            decision=RouteDecision(route=RouteType.DATABASE_QUERY, confidence=1.0, reason="test"),
            answer="",
            memory_context=ConversationMemoryContext(short_term=ShortTermContext(session_id="s", user_id="u")),
            pipeline_result=result,
        ))

    @staticmethod
    def findings(step_log):
        return [finding["anomaly"] for finding in (step_log.validation or {}).get("findings") or []]

    @staticmethod
    def backfill_events(events):
        return [(step, attrs) for kind, step, attrs in events if kind == "pipeline.backfill"]

    def test_handle_is_expanded_before_every_check_and_only_expanded_sql_leaves(self):
        seen = []
        original = Text2SQLPipeline._execute_with_access_check

        def spy(pipeline_self, **kwargs):
            seen.append(kwargs["sql"])
            return original(pipeline_self, **kwargs)

        with mock.patch.object(Text2SQLPipeline, "_execute_with_access_check", spy):
            prompts, result, events = self.run_pipeline([self.FIRST, self.USES_IT], [self.EIGHTY_KEYS, self.TEMPLATE])
        self.assertIn("  job_key IN ({{r1.job_key}})", prompts[1])
        self.assertIn("（job_key：80 个）", prompts[1])
        self.assertIn("可直接用作本步骤的字面量筛选条件：\n  job_no IN ('J24001'", prompts[1])
        first, second = result.step_logs
        self.assertEqual(first.execution_result["row_count"], 80)
        self.assertTrue(second.execution_result["success"])
        self.assertEqual(second.execution_result["rows"], self.rows_for_real_jobs(),
                         "和直接写 8 个真工程号查到的一样：72 个变体一个也没匹配上")
        # 权限预判（和后面的执行器）拿到的是展开后的 SQL
        self.assertEqual(len(seen), 2)
        self.assertNotIn("{{", seen[1])
        self.assertEqual(seen[1].count("'J240"), 80)
        for text in (second.sql, second.final_sql, second.execution_request["sql"],
                     second.execution_result["sql"]):
            self.assertEqual(text, seen[1])
        self.assertEqual(self.findings(second), [])
        self.assertEqual(second.backfill["path"], "handle")
        self.assertEqual(second.backfill["expanded"], {"r1.job_key": 80})
        self.assertEqual(second.backfill["offered"], {"job_key": 80})
        self.assertEqual(second.backfill["template"], self.TEMPLATE)
        self.assertTrue(second.backfill["placeholder_before_repair"])
        self.assertEqual(second.backfill["sql_bytes"], len(seen[1].encode("utf-8")))
        self.assertIsNone(first.backfill, "第 1 步没拿到回填")

        summary = self.summary(result)
        data = summary.data_part()
        self.assertNotIn("{{", json.dumps(data, ensure_ascii=False), "A2A 只带能执行的 SQL")
        self.assertNotIn("{{", json.dumps(result.to_dict(), ensure_ascii=False))
        self.assertEqual(summary.audit_sqls[1]["via"], "handle")
        self.assertEqual(summary.audit_sqls[1]["template"], self.TEMPLATE)
        self.assertEqual(summary.audit_sqls[1]["expanded"], {"r1.job_key": 80})
        self.assertEqual(summary.audit_sqls[1]["sql"], seen[1])
        self.assertNotIn("via", summary.audit_sqls[0])
        self.assertEqual(run_outcome(summary)["backfill"], "handle")
        ((step, attrs),) = self.backfill_events(events)
        self.assertEqual(step, 2)
        self.assertEqual(attrs, second.backfill)

    def test_copying_the_json_under_a_handle_is_flagged(self):
        _, result, _ = self.run_pipeline([self.FIRST, self.USES_IT], [self.EIGHTY_KEYS, self.COPIES_TWO])
        second = result.step_logs[1]
        self.assertTrue(second.execution_result["success"])
        self.assertEqual(self.findings(second), [AnomalyType.BACKFILL_INCOMPLETE.value])
        self.assertEqual(
            second.validation["findings"][0]["detail"],
            "这一步要用第 1 步的结果，但没有用上给它的完整取值：第 1 步的 job_key 有 80 个取值，给了占位符，"
            "这一步没有用它。这一步的结果可能不全或不准，不能当成完整的答案。",
        )
        self.assertEqual((second.backfill["path"], second.backfill["reason"]), ("flagged", "not_used"))
        self.assertEqual(second.backfill["expanded"], {})
        self.assertFalse(second.backfill["placeholder_before_repair"])
        summary = self.summary(result)
        self.assertTrue(summary.has_risk)
        self.assertNotIn("via", summary.audit_sqls[1])
        self.assertEqual(run_outcome(summary)["backfill"], "flagged")

    def test_writing_no_backfilled_value_under_a_handle_is_flagged(self):
        _, result, _ = self.run_pipeline([self.FIRST, self.USES_NOTHING], [self.EIGHTY_KEYS, self.NO_VALUE])
        second = result.step_logs[1]
        (finding,) = second.validation["findings"]
        self.assertEqual(
            finding["detail"],
            "这一步要用第 1 步的结果，但没有用上给它的完整取值：第 1 步的 job_key 有 80 个取值，给了占位符，"
            "这一步没有用它；这一步的 SQL 里没有回填的任何取值，可能没按它筛选。"
            "这一步的结果可能不全或不准，不能当成完整的答案。",
        )
        self.assertEqual((second.backfill["path"], second.backfill["reason"]), ("flagged", "not_used"))

    def test_using_only_the_literal_column_is_not_flagged(self):
        """下一步只按字面量档的 job_no 筛（job_key 给了引用、没用）：不记，走 literal。"""
        prompts, result, _ = self.run_pipeline([self.FIRST, self.USES_IT], [self.EIGHTY_KEYS, self.LITERAL_ONLY])
        self.assertIn("  job_key IN ({{r1.job_key}})", prompts[1])
        second = result.step_logs[1]
        self.assertEqual(self.findings(second), [])
        self.assertEqual((second.backfill["path"], second.backfill["offered"]), ("literal", {"job_key": 80}))

    def test_misplaced_placeholder_is_an_execution_failure_that_repair_fixes(self):
        prompts, result, _ = self.run_pipeline(
            [self.FIRST, self.USES_IT], [self.EIGHTY_KEYS, self.MISPLACED, self.TEMPLATE], model_repair=True)
        self.assertEqual(len(prompts), 3)
        self.assertIn(PLACEHOLDER_RULE, prompts[2])
        self.assertIn(self.MISPLACED, prompts[2], "修复看的是模板")
        self.assertIn("{{r1.job_key}} 只能单独写在 IN ( ) 或 NOT IN ( ) 的括号里", prompts[2], "展开的报错交给修复")
        second = result.step_logs[1]
        self.assertTrue(second.execution_result["success"])
        self.assertEqual(second.execution_result["rows"], self.rows_for_real_jobs())
        self.assertEqual(second.sql, "", "第一次的模板没展开、没执行")
        self.assertEqual(second.final_sql.count("'J240"), 80)
        (attempt,) = second.repair_attempts
        self.assertEqual((attempt["original_sql"], attempt["repaired_sql"]), ("", second.final_sql))
        self.assertTrue(attempt["success"])
        self.assertEqual(second.backfill["handle_error"], "bad_position")
        self.assertEqual((second.backfill["path"], second.backfill["expanded"]), ("handle", {"r1.job_key": 80}))
        self.assertTrue(second.backfill["placeholder_before_repair"])
        summary = self.summary(result)
        self.assertNotIn("{{", json.dumps(summary.data_part(), ensure_ascii=False))
        self.assertEqual(summary.repaired_steps, 1)

    def test_repair_that_drops_the_placeholder_falls_back_to_flagged(self):
        _, result, _ = self.run_pipeline(
            [self.FIRST, self.USES_IT], [self.EIGHTY_KEYS, self.MISPLACED, self.COPIES_TWO], model_repair=True)
        second = result.step_logs[1]
        self.assertTrue(second.execution_result["success"])
        self.assertEqual(self.findings(second), [AnomalyType.BACKFILL_INCOMPLETE.value])
        self.assertEqual((second.backfill["path"], second.backfill["reason"]), ("flagged", "not_used"))
        self.assertEqual(second.backfill["handle_error"], "bad_position")
        self.assertEqual(second.backfill["template"], "")

    def test_expansion_that_never_succeeds_fails_the_step_without_leaking_the_template(self):
        _, result, _ = self.run_pipeline([self.FIRST, self.USES_IT], [self.EIGHTY_KEYS, self.MISPLACED])
        second = result.step_logs[1]
        self.assertFalse(second.execution_result["success"])
        self.assertIn("只能单独写在 IN ( ) 或 NOT IN ( ) 的括号里", second.execution_result["error"])
        self.assertEqual((second.sql, second.final_sql, second.execution_result["sql"]), ("", "", ""))
        self.assertEqual((second.backfill["path"], second.backfill["reason"]), ("flagged", "expand_failed"))
        self.assertEqual(second.backfill["template"], self.MISPLACED)
        summary = self.summary(result)
        data = summary.data_part()
        texts = list(sql_texts(data))
        self.assertTrue(texts)
        self.assertEqual([text for text in texts if "{{" in text], [], "A2A 里的 SQL 都是展开后的，没展开成的是空串")
        (failed,) = [step for step in data["steps"] if step["database"] == "mes_db"]
        self.assertTrue(failed["error"].startswith("{{r1.job_key}} 只能单独写在"), "报错照原样带上，说清是哪个引用")
        self.assertEqual(summary.failed_steps, 1)
        self.assertEqual(len(summary.audit_sqls), 1, "没执行的模板不进审计")

    def test_expanded_sql_still_meets_the_access_precheck(self):
        denied = ("SELECT w.job_no, w.workshop FROM work_order w JOIN labor_hour l "
                  "ON l.work_order_id = w.work_order_id WHERE w.job_no IN ({{r1.job_key}});")
        _, result, _ = self.run_pipeline(
            [self.FIRST, self.USES_IT], [self.EIGHTY_KEYS, denied], access=DenyLaborHour())
        second = result.step_logs[1]
        self.assertFalse(second.execution_result["success"])
        self.assertEqual(second.denied_tables, ["labor_hour"])
        self.assertEqual(second.repair_attempts, [], "越权不修复")
        self.assertEqual(second.sql.count("'J240"), 80)
        self.assertNotIn("{{", second.sql)

    def test_write_statements_never_reach_the_executor(self):
        """
        带占位符的写语句在生成那一步就被原始列检查拦下，只展开来记日志、不执行；捎带在 SELECT 后面的写语句
        在只取第一条语句时就截掉了。执行器只见过展开后的 SELECT，表里一行没少。
        """
        executed = []
        original = Text2SQLPipeline._execute_with_access_check

        def spy(pipeline_self, **kwargs):
            executed.append(kwargs["sql"])
            return original(pipeline_self, **kwargs)

        listing = "SELECT job_no, workshop FROM work_order;"
        _, before, _ = self.run_pipeline([self.USES_IT], [listing])
        delete = "DELETE FROM work_order WHERE job_no IN ({{r1.job_key}});"
        with mock.patch.object(Text2SQLPipeline, "_execute_with_access_check", spy):
            _, refused, _ = self.run_pipeline(
                [self.FIRST, self.USES_IT], [self.EIGHTY_KEYS, delete, delete], enable_repair=False)
            _, trailing, _ = self.run_pipeline(
                [self.FIRST, self.USES_IT], [self.EIGHTY_KEYS, self.TEMPLATE + " DELETE FROM work_order;"],
                enable_repair=False)
        second = refused.step_logs[1]
        self.assertFalse(second.execution_result["success"])
        self.assertIn("字段查询必须返回 SELECT 结果", second.execution_result["error"])
        self.assertNotIn("{{", second.sql)
        self.assertTrue(trailing.step_logs[1].execution_result["success"])
        self.assertEqual(len(executed), 3, "两次第 1 步，加上截掉写语句后的那条 SELECT")
        self.assertEqual([sql for sql in executed if "DELETE" in sql.upper() or "{{" in sql], [])
        _, after, _ = self.run_pipeline([self.USES_IT], [listing])
        self.assertEqual(after.step_logs[0].execution_result["row_count"],
                         before.step_logs[0].execution_result["row_count"], "一行都没删")

    def test_cross_database_guard_checks_the_expansion_and_names_the_placeholder(self):
        foreign = ("SELECT job_no, workshop FROM work_order WHERE job_no IN ({{r1.job_key}}) "
                   "AND job_no IN (SELECT job_no FROM sales_order);")
        prompts, result, _ = self.run_pipeline(
            [self.FIRST, self.USES_IT], [self.EIGHTY_KEYS, foreign, self.TEMPLATE])
        self.assertEqual(len(prompts), 3)
        self.assertIn("请使用「上一步结果」中已给出的字面量或占位符作为条件（占位符那一行原样写进 WHERE）", prompts[2])
        second = result.step_logs[1]
        self.assertTrue(second.execution_result["success"])
        self.assertEqual(second.backfill["path"], "handle")
        self.assertEqual(second.backfill["template"], self.TEMPLATE)

    def test_switch_off_is_todays_pipeline_and_still_records_the_path(self):
        with mock.patch.object(HandleTable, "expand", side_effect=AssertionError("开关关着不展开")), \
                mock.patch.object(HandleTable, "reference", side_effect=AssertionError("开关关着不给引用")):
            prompts, result, events = self.run_pipeline(
                [self.FIRST, self.USES_IT], [self.EIGHTY_KEYS, self.COPIES_TWO], handles=False)
        self.assertIn("  job_key：去重后 80 个取值", prompts[1])
        self.assertNotIn("{{", prompts[1])
        second = result.step_logs[1]
        self.assertEqual(second.validation["findings"][0]["detail"],
                         "这一步要用第 1 步的结果，但交给它的不完整：用到的 job_key 取值超过 50 个，没有给字面量。"
                         "这一步的结果可能不全或不准，不能当成完整的答案。")
        self.assertEqual(second.backfill, {
            "source_step": 1, "path": "flagged", "reason": "too_many_values", "offered": {},
            "expanded": {}, "refused": {"job_key": "too_many_values"}, "dropped": {"job_key": 80},
            "handle_error": None,
            "placeholder_before_repair": False, "template": "",
            "sql_bytes": len(second.final_sql.encode("utf-8")),
        })
        self.assertEqual([step for step, _ in self.backfill_events(events)], [2], "开关关着也发事件")
        self.assertEqual(run_outcome(self.summary(result))["backfill"], "flagged")

    def test_no_reference_offered_means_no_expansion_and_the_same_prompt(self):
        prompts_by_switch = {}
        for handles in (False, True):
            with mock.patch.object(HandleTable, "expand", side_effect=AssertionError("没给引用不展开")):
                prompts, result, _ = self.run_pipeline(
                    [self.FIRST, self.USES_IT], [self.EIGHT_KEYS, self.LITERAL_ONLY], handles=handles)
            prompts_by_switch[handles] = prompts
            self.assertEqual(result.step_logs[1].backfill["path"], "literal")
        self.assertEqual(prompts_by_switch[False], prompts_by_switch[True])

    def test_held_step_record_never_claims_a_handle_or_a_flag(self):
        """
        PR-H1 审查记下、PR-H2 核实的那处：被扣住的步骤（依赖的步骤没交出取值，不生成、不执行）也记一份回填
        记录，算的是紧挨着的上一步的回填。第 3 步依赖第 1 步（0 行，被扣住），又因为「这些」按宽口径也依赖
        第 2 步：记录写成来自第 2 步、路径 literal，其实它什么也没用上。

        控制台运行页只给 handle 和 flagged 写回填说明，literal、none 不写，所以这一步在页面上不会显示错；
        run.finished 和指标照旧把它算成 literal（审查时已知）。这里钉住控制台靠的那一条：被扣住的步骤不展开、
        不判标记，记录只会是 literal 或 none。
        """
        nothing = ("erp_db", "sales_order.job_no", "列出订单的job_no", "sales_order.job_no")
        held = ("mes_db", "work_order.job_no，work_order.workshop",
                "按步骤1输出的job_no筛选这些工单，输出workshop", "work_order.workshop")
        _, result, events = self.run_pipeline(
            [nothing, self.FIRST, held], ["SELECT job_no FROM sales_order WHERE 1 = 0;", self.EIGHTY_KEYS])
        first, second, third = result.step_logs
        self.assertEqual(first.execution_result["row_count"], 0)
        self.assertEqual(second.execution_result["row_count"], 80)
        self.assertTrue(third.execution_result["held_reason"].startswith("第 1 步查到 0 行"))
        self.assertEqual(third.sql, "")
        record = third.backfill
        self.assertEqual((record["source_step"], record["path"], record["reason"]), (2, "literal", ""))
        self.assertEqual((record["offered"], record["expanded"], record["sql_bytes"]), ({"job_key": 80}, {}, 0))
        held_events = [attrs for step, attrs in self.backfill_events(events) if step == 3]
        self.assertEqual(held_events, [record])
        self.assertNotIn(record["path"], ("handle", "flagged"))

    def test_metrics_count_dependent_steps_by_path_and_expanded_values(self):
        series = (
            'ai_sql_backfill_steps_total{path="handle",reason=""}',
            'ai_sql_backfill_steps_total{path="flagged",reason="not_used"}',
            "ai_sql_backfill_expanded_values_count",
            'ai_sql_backfill_expanded_values_bucket{le="50"}',
            'ai_sql_backfill_expanded_values_bucket{le="100"}',
        )
        before = {name: sample(name) for name in series}
        self.run_pipeline([self.FIRST, self.USES_IT], [self.EIGHTY_KEYS, self.TEMPLATE])
        self.run_pipeline([self.FIRST, self.USES_IT], [self.EIGHTY_KEYS, self.COPIES_TWO])
        delta = {name: sample(name) - before[name] for name in series}
        self.assertEqual(delta, {
            'ai_sql_backfill_steps_total{path="handle",reason=""}': 1,
            'ai_sql_backfill_steps_total{path="flagged",reason="not_used"}': 1,
            "ai_sql_backfill_expanded_values_count": 1,
            'ai_sql_backfill_expanded_values_bucket{le="50"}': 0,
            'ai_sql_backfill_expanded_values_bucket{le="100"}': 1,
        })

    def test_config_none_follows_the_environment_switch(self):
        for value, expected in (("true", "handle"), ("false", "flagged")):
            with self.subTest(env=value), mock.patch.dict(os.environ, {"AI_SQL_BACKFILL_HANDLES": value}):
                reload_settings()
                _, result, _ = self.run_pipeline(
                    [self.FIRST, self.USES_IT],
                    [self.EIGHTY_KEYS, self.TEMPLATE if expected == "handle" else self.COPIES_TWO],
                    handles=None,
                )
                self.assertEqual(result.step_logs[1].backfill["path"], expected)
        reload_settings()


def sample(series: str) -> float:
    for line in render_metrics().splitlines():
        if line.startswith(series + " "):
            return float(line.rsplit(" ", 1)[1])
    return 0.0


# ---------------------------------------------------------------------------
# 汇总、审计、认证范例、设置
# ---------------------------------------------------------------------------


class QuestionPathTest(unittest.TestCase):
    def test_heaviest_path_wins(self):
        cases = [
            ([], "none"),
            ([None, {"path": "none"}], "none"),
            ([{"path": "literal"}, None], "literal"),
            ([{"path": "literal"}, {"path": "handle"}], "handle"),
            ([{"path": "handle"}, {"path": "flagged"}, {"path": "literal"}], "flagged"),
            ([{"path": "bogus"}], "none"),
        ]
        for records, expected in cases:
            with self.subTest(records=records):
                self.assertEqual(question_backfill_path(records), expected)


class CertifiedExamplesTest(unittest.TestCase):
    def test_handle_steps_are_never_certified(self):
        rows = [{
            "query": "q", "tables": ["orders"],
            "sqls": [
                {"database": "prod_db", "sql": "SELECT order_no FROM work_order WHERE is_rush = 1"},
                {"database": "erp_db", "sql": "SELECT SUM(x) FROM orders WHERE order_no IN ('J1', 'J2')",
                 "via": "handle", "template": "SELECT SUM(x) FROM orders WHERE order_no IN ({{r1.order_no}})",
                 "expanded": {"r1.order_no": 2}},
            ],
        }]
        self.assertEqual([item.database for item in _to_certified(rows)], ["prod_db"])


class SettingsTest(unittest.TestCase):
    def test_defaults_and_environment(self):
        """默认开（PR-H2）；`AI_SQL_BACKFILL_HANDLES=false` 关掉；明写的配置压过环境变量，两个方向都是。"""
        reload_settings()
        settings = get_settings()
        self.assertIs(settings.backfill_handles, True)
        self.assertEqual(settings.handle_max_bytes, 65536)
        self.assertIsNone(PipelineConfig().backfill_handles)
        pipeline = Text2SQLPipeline.__new__(Text2SQLPipeline)
        pipeline.config = PipelineConfig()
        self.assertTrue(pipeline._backfill_handles_enabled(), "没明写就照设置：默认开")
        with mock.patch.dict(os.environ, {"AI_SQL_BACKFILL_HANDLES": "false", "AI_SQL_HANDLE_MAX_BYTES": "4096"}):
            reload_settings()
            try:
                self.assertIs(get_settings().backfill_handles, False)
                self.assertEqual(get_settings().handle_max_bytes, 4096)
                pipeline.config = PipelineConfig(backfill_handles=True)
                self.assertTrue(pipeline._backfill_handles_enabled(), "明写的配置压过环境变量")
                pipeline.config = PipelineConfig()
                self.assertFalse(pipeline._backfill_handles_enabled())
            finally:
                reload_settings()
        with mock.patch.dict(os.environ, {"AI_SQL_BACKFILL_HANDLES": "true"}):
            reload_settings()
            try:
                pipeline.config = PipelineConfig(backfill_handles=False)
                self.assertFalse(pipeline._backfill_handles_enabled(), "明写的配置压过环境变量")
            finally:
                reload_settings()
        with mock.patch.dict(os.environ, {"AI_SQL_HANDLE_MAX_BYTES": "100"}), self.assertRaises(Exception):
            reload_settings()
        reload_settings()


class BenchmarkBackfillSettingTest(_OfflinePipeline, unittest.TestCase):
    def test_apply_backfill_sets_the_switch_for_this_run_only(self):
        from benchmark.backfill import BACKFILL_SETTINGS, apply_backfill, check_backfill

        self.assertEqual(BACKFILL_SETTINGS, ("literal", "handle"))
        self.assertEqual(check_backfill("handle"), "handle")
        with self.assertRaises(ValueError):
            check_backfill("handle", mode="loop")
        for setting, expected in (("handle", True), ("literal", False)):
            config = PipelineConfig()
            apply_backfill(config, setting)
            self.assertIs(config.backfill_handles, expected)
            apply_backfill(config, setting)  # 再设一次不报错
        with self.assertRaises(ValueError):
            apply_backfill(PipelineConfig(backfill_handles=True), "literal")
        loop_config = PipelineConfig(mode="loop")
        apply_backfill(loop_config, None)
        self.assertIsNone(loop_config.backfill_handles)

    def test_runner_sets_the_switch_on_the_pipeline_it_is_given(self):
        from benchmark.runner import BenchmarkRunner

        given = BenchmarkRunner(pipeline=Text2SQLPipeline(PipelineConfig()), backfill="handle")
        self.addCleanup(given.gold_executor.close)
        self.assertIs(given.pipeline.config.backfill_handles, True)
        built = BenchmarkRunner(backfill="literal")
        self.addCleanup(built.gold_executor.close)
        self.assertIs(built.pipeline.config.backfill_handles, False)
        with self.assertRaises(ValueError):
            BenchmarkRunner(pipeline=Text2SQLPipeline(PipelineConfig(backfill_handles=True)), backfill="literal")


class HistoryProjectionTest(unittest.TestCase):
    """`/history` 的 sqls 是 `Dict[str, str]`：句柄步骤另带的 `expanded`（字典）不能把它弄成 500。"""

    @classmethod
    def setUpClass(cls):
        from fastapi.testclient import TestClient

        cls.tmpdir = tempfile.TemporaryDirectory()
        key_file = Path(cls.tmpdir.name) / "keys.json"
        key_file.write_text(json.dumps({"keys": [{"key": "k-li", "caller": "li", "user_id": "li"}]}),
                            encoding="utf-8")
        cls.env = mock.patch.dict(os.environ, {
            "AI_SQL_AUTH_MODE": "api_key",
            "AI_SQL_API_KEYS_FILE": str(key_file),
            "AI_SQL_AUDIT_DB_PATH": str(Path(cls.tmpdir.name) / "audit.db"),
            "AI_SQL_PGVECTOR_DSN": "",
        })
        cls.env.start()
        reload_settings()
        from ai_sql_agent.api.app import app

        cls.client_ctx = TestClient(app)
        cls.client = cls.client_ctx.__enter__()
        cls.app = app

    @classmethod
    def tearDownClass(cls):
        cls.client_ctx.__exit__(None, None, None)
        cls.env.stop()
        reload_settings()
        cls.tmpdir.cleanup()

    def test_handle_step_fields_are_left_out(self):
        from ai_sql_agent.audit import AuditRecord

        record = AuditRecord(trace_id=uuid.uuid4().hex, user_id="li", session_id="s", caller="li", query="这些单的合同额")
        record.sqls = [
            {"database": "prod_db", "sql": "SELECT order_no FROM work_order"},
            {"database": "erp_db", "sql": "SELECT 1 FROM orders WHERE order_no IN ('J1')", "via": "handle",
             "template": "SELECT 1 FROM orders WHERE order_no IN ({{r1.order_no}})", "expanded": {"r1.order_no": 1}},
        ]
        self.app.state.audit.record(record)
        response = self.client.get("/history?user_id=li", headers={"X-API-Key": "k-li"})
        self.assertEqual(response.status_code, 200, response.text)
        (item,) = [entry for entry in response.json()["items"] if entry["query"] == "这些单的合同额"]
        self.assertEqual(item["sqls"][1], {
            "database": "erp_db", "sql": "SELECT 1 FROM orders WHERE order_no IN ('J1')", "via": "handle",
            "template": "SELECT 1 FROM orders WHERE order_no IN ({{r1.order_no}})",
        })


if __name__ == "__main__":
    unittest.main()
