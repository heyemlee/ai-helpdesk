"""
多步查询的回填被截断时如实说；下一步真用到了丢掉的取值时，给它记风险。

跨库时上一步的结果经回填（`Text2SQLPipeline._serialize_step_result`）写进下一步的 SQL 生成
提示词。以前它只取前 50 行、每列最多 50 个字面量，行数却写截断后的「共 50 行」：第一步查出
300 个单号，第二步只用了其中 50 个，结果照样「成功」，没有任何标记。

现在：行数写真实的、写明只列了前 50 行；某列取值超过 50 个就不给这一列的 IN 列表；上一步
结果在执行时被截断也写明。没有截断时提示词一字不差。

后两种是取值真的丢了。这一步依赖的正是回填来自的那一步时，只有能确认它是用给全了的列筛的
（最终 SQL 里只有给全了列表的那几列的取值），才不记；否则校验结论里多一条 `backfill_incomplete`，
A2A 结果的 has_risk 跟着为真。只按取值认，列名不算。只是 JSON 没列全、IN 列表都给全了的也不记
——客服看到 has_risk 就整份不用这个结果。

PR-H2 起开关 `AI_SQL_BACKFILL_HANDLES` 默认开：51–1000 个取值的列不再写「取值太多」，改给句柄引用
（test_backfill_handles）。整条流水线的这组场景跑两遍：`IncompleteBackfillRiskTest` 按默认（开），
`IncompleteBackfillRiskSwitchedOffTest` 明写把开关关掉——以前的做法（≤50 个取值写字面量、超过就不给、
用到了就标记）照样有人测。回填文本的单测（`BackfillTextTest`）不给句柄表，测的就是关着时的文本。
"""
import datetime
import json
import os
import tempfile
import unittest
from decimal import Decimal
from typing import Optional
from unittest import mock

from ai_sql_agent.core import reload_settings
from ai_sql_agent.execution.objects import MCPExecutionResult
from ai_sql_agent.generation.coder_client import CoderModelClient
from ai_sql_agent.pipeline import PipelineConfig, Text2SQLPipeline
from ai_sql_agent.pipeline.backfill_use import columns_used, literal_key, sql_literals
from ai_sql_agent.pipeline.text2sql_pipeline import _as_sql_literals
from ai_sql_agent.planning.objects import CotPlanningResult, CotPlanningStep
from ai_sql_agent.validation import AnomalyType


def _literals_before(values):
    """改之前的 `_as_sql_literals`（main @ 84df7d8）：取满 50 个就停。"""
    literals, seen = [], set()
    for value in values:
        if value is None or value in seen:
            continue
        seen.add(value)
        if isinstance(value, bool):
            literals.append("1" if value else "0")
        elif isinstance(value, (int, float)):
            literals.append(str(value))
        else:
            literals.append("'" + str(value).replace("'", "''") + "'")
        if len(literals) >= 50:
            break
    return literals


def _serialized_before(execution_result) -> str:
    """改之前的 `_serialize_step_result`（main @ 84df7d8），逐字留作「没截断时不变」的对照。"""
    if not execution_result.success or not execution_result.rows:
        return ""
    rows = execution_result.rows[:50]
    columns = list(execution_result.columns or [])
    literal_lines = []
    for column in columns:
        literals = _literals_before(row.get(column) for row in rows)
        if literals:
            literal_lines.append(f"  {column} IN ({', '.join(literals)})")
    sections = [f"共 {len(rows)} 行，字段：{', '.join(columns) or '(无)'}"]
    if literal_lines:
        sections.append("可直接用作本步骤的字面量筛选条件：")
        sections.extend(literal_lines)
    sections.append("完整结果（JSON）：")
    sections.append(
        json.dumps(
            {"columns": columns, "rows": rows, "row_count": len(rows)},
            ensure_ascii=False,
            default=str,
        )
    )
    return "\n".join(sections)


def _result(columns, rows, **overrides):
    """执行器给的样子：row_count 就是取回的行数。"""
    arguments = dict(
        database="erp_db", sql="SELECT 1", success=True,
        columns=columns, rows=rows, row_count=len(rows),
    )
    arguments.update(overrides)
    return MCPExecutionResult(**arguments)


class BackfillTextTest(unittest.TestCase):
    serialize = staticmethod(Text2SQLPipeline._serialize_step_result)

    def test_text_is_unchanged_when_nothing_is_cut(self):
        thirty = [
            {
                "order_no": f"SO-{index:03d}" if index != 7 else "O'Brien",
                "job_no": f"J{index % 4}",
                "order_amt": 1000.5 + index,
                "plan_qty": index,
                "is_open": index % 2 == 0,
                "note": None if index % 3 else "加急",
                "sign_date": datetime.date(2024, 1, 1) + datetime.timedelta(days=index),
            }
            for index in range(30)
        ]
        fifty_distinct = [{"order_no": f"SO-{index:03d}"} for index in range(50)]
        cases = {
            "30 行": _result(list(thirty[0]), thirty),
            "正好 50 行、50 个取值": _result(["order_no"], fifty_distinct),
            "全是 NULL 的列": _result(["note"], [{"note": None}] * 3),
            "没有列": _result([], [{}]),
        }
        for name, result in cases.items():
            with self.subTest(name):
                backfill = self.serialize(result, step=1)
                self.assertEqual(backfill.text, _serialized_before(result))
                self.assertEqual(backfill.lost, ())

    def test_empty_or_failed_result_gives_no_backfill(self):
        for result in (_result(["order_no"], []), _result(["order_no"], [{"order_no": "a"}], success=False)):
            backfill = self.serialize(result, step=1)
            self.assertEqual((backfill.text, backfill.lost), ("", ()))

    def test_long_result_states_the_real_row_count_and_how_many_are_listed(self):
        """
        只是 JSON 没列全：文本照实写，但 IN 列表按全部 120 行给全了，取值一个没丢，
        `lost` 为空，用到它的步骤不记风险。
        """
        rows = [{"job_no": f"J{index % 5}"} for index in range(120)]
        backfill = self.serialize(_result(["job_no"], rows), step=1)

        lines = backfill.text.split("\n")
        self.assertEqual(lines[0], "共 120 行，字段：job_no")
        self.assertEqual(lines[1], "下面只列出了前 50 行。")
        self.assertEqual(lines[2], "可直接用作本步骤的字面量筛选条件：")
        self.assertEqual(lines[3], "  job_no IN ('J0', 'J1', 'J2', 'J3', 'J4')")
        self.assertNotIn("共 50 行", backfill.text)
        payload = json.loads(lines[-1])
        self.assertEqual(payload["row_count"], 120)
        self.assertEqual(len(payload["rows"]), 50)
        self.assertEqual(lines[-2], "部分结果（JSON）：")
        self.assertEqual(backfill.lost, ())
        self.assertEqual((backfill.dropped, backfill.partial_source), ((), False))
        self.assertEqual(backfill.step, 1)

    def test_fewer_rows_fetched_than_counted_loses_values(self):
        """执行器报的行数比取回的多（没标 truncated）：没取回的行里的取值丢了。"""
        rows = [{"job_no": f"J{index}"} for index in range(10)]
        backfill = self.serialize(_result(["job_no"], rows, row_count=20), step=1)

        lines = backfill.text.split("\n")
        self.assertEqual(lines[0], "共 20 行，字段：job_no")
        self.assertEqual(lines[1], "下面只列出了前 10 行。")
        self.assertEqual(lines[2], "可直接用作本步骤的字面量筛选条件（取值只来自取回的 10 行，可能不全）：")
        self.assertEqual(lines[-2], "部分结果（JSON）：")
        self.assertEqual(backfill.lost, ("只取回了 10 行（共 20 行）",))

    def test_column_with_too_many_values_gets_no_literal_line(self):
        """
        80 个单号给不全，就一个都不给；IN 列表按全部 80 行算，第 50 行以后才出现的
        工程号（J4）也在里面。
        """
        rows = [
            {"order_no": f"SO-{index:03d}", "job_no": "J4" if index >= 50 else f"J{index % 4}"}
            for index in range(80)
        ]
        backfill = self.serialize(_result(["order_no", "job_no"], rows), step=1)

        self.assertNotIn("order_no IN (", backfill.text)
        self.assertIn("以下字段取值太多（超过 50 个），不能用字面量回填：\n  order_no：去重后 80 个取值", backfill.text)
        self.assertIn("  job_no IN ('J0', 'J1', 'J2', 'J3', 'J4')", backfill.text)
        # 只记丢了取值的那一列；JSON 只列了前 50 行不算
        self.assertEqual(backfill.lost, ("order_no 取值超过 50 个，没有给字面量",))
        self.assertEqual((backfill.dropped, backfill.listed), ((("order_no", 80),), ("job_no",)))
        # 字面量本身不再静默截到 50 个：给不给由回填决定
        self.assertEqual(len(_as_sql_literals(row["order_no"] for row in rows)), 80)

        # 判断用的取值集合按全部 80 行去重，但不进提示词：第 80 行的单号只在集合里
        self.assertEqual(len(backfill.values["order_no"]), 80)
        self.assertIn(("s", "SO-079"), backfill.values["order_no"])
        self.assertNotIn("SO-079", backfill.text)

    def test_result_cut_at_execution_is_said_even_when_short(self):
        """执行器在行数上限处截断：取回的 5 行全列出来了，但实际不止 5 行，IN 列表也可能缺值。"""
        rows = [{"job_no": f"J{index}"} for index in range(5)]
        backfill = self.serialize(_result(["job_no"], rows, truncated=True, row_limit=5), step=2)

        lines = backfill.text.split("\n")
        self.assertEqual(lines[0], "至少 5 行（查询结果在执行时被截断，只取回了这些），字段：job_no")
        self.assertEqual(lines[1], "可直接用作本步骤的字面量筛选条件（取值只来自取回的 5 行，可能不全）：")
        payload = json.loads(lines[-1])
        self.assertEqual((payload["row_count"], payload["truncated"]), (5, True))
        self.assertEqual(backfill.lost, ("查询结果在执行时被截断，只取回了 5 行",))
        self.assertTrue(backfill.partial_source)


class BackfillUseTest(unittest.TestCase):
    """认这一步的最终 SQL 用到了回填里哪几列的取值（`backfill_use`）。"""

    def test_literals_come_from_in_lists_and_equalities_only(self):
        """IN（含 NOT IN）和 `=` 两边的字面量算；LIMIT、范围比较、BETWEEN 里的数字不算。"""
        literals = sql_literals(
            "SELECT job_no FROM work_order w WHERE w.job_no IN ('J1', 'O''Brien') AND 3 = plan_qty "
            "AND seq NOT IN (-1, 2.50) AND flag = TRUE AND plan_qty > 5 AND seq BETWEEN 7 AND 9 "
            "AND k IN (SELECT a FROM t WHERE b = 'inner') LIMIT 10",
            "sqlite",
        )
        self.assertEqual(
            literals,
            {("s", "J1"), ("s", "O'Brien"), ("n", "3"), ("n", "-1"), ("n", "2.5"), ("n", "1"), ("s", "inner")},
        )

    def test_backfill_and_sql_literals_compare_by_value(self):
        """
        回填写出来的字面量和 SQL 里的按值比：1000.0 和 1000 相同。长得像数字的字符串也按数字比，
        '1001' 和 1001 相同（Postgres 的 numeric 取回来是 Decimal，回填写成带引号的字符串）；
        其余字符串按原文比。
        """
        self.assertEqual(literal_key("'O''Brien'"), ("s", "O'Brien"))
        self.assertEqual(literal_key("1000.0"), ("n", "1000"))
        self.assertIn(literal_key("1000.0"), sql_literals("SELECT 1 FROM t WHERE a = 1000"))
        for rendered in ("'1001'", "1001", "1001.0", "'1001.00'"):
            self.assertEqual(literal_key(rendered), ("n", "1001"), rendered)
        # 提示词不改：Decimal 照旧写成带引号的字符串
        self.assertEqual(_as_sql_literals([Decimal("1001")]), ["'1001'"])
        self.assertEqual(
            sql_literals("SELECT 1 FROM t WHERE a IN ('1001', 1002.0, '2024-01-01', 'J24001')"),
            {("n", "1001"), ("n", "1002"), ("s", "2024-01-01"), ("s", "J24001")},
        )
        # 指数大到规范化不了的不当数字，也不抛异常
        self.assertIsNone(literal_key("1e9999999"))
        self.assertEqual(sql_literals("SELECT 1 FROM t WHERE a = 1e9999999"), frozenset())
        self.assertIsNone(sql_literals("SELEC broken FROM"))

    def test_column_names_alone_do_not_count(self):
        """
        审查举的形状：上一步 job_no 8 个取值、created_at 80 个（没给 IN 列表）。下一步把同名的
        created_at 当输出带出来，按全部 8 个工程号筛选：只用到了 job_no 的取值。
        """
        job_nos = [f"J2400{index}" for index in range(1, 9)]
        values = {
            "job_no": {("s", job_no) for job_no in job_nos},
            "created_at": {("s", f"2024-{1 + index // 28:02d}-{1 + index % 28:02d}") for index in range(80)},
        }
        sql = (
            "SELECT job_no, created_at, workshop FROM work_order WHERE job_no IN ("
            + ", ".join(f"'{job_no}'" for job_no in job_nos) + ")"
        )
        self.assertEqual(
            columns_used(columns=["job_no", "created_at"], values=values, listed=["job_no"], sql=sql),
            ["job_no"],
        )

    def test_values_shared_with_a_listed_column_count_for_that_column(self):
        """
        `job_no` 给了 IN 列表，`parent_job_no` 取值太多没给、两列取值有重叠。下一步按
        `job_no IN (...)` 筛选，用的是给全了的那一份，不算用到了 `parent_job_no`。
        """
        values = {
            "job_no": {("s", "J1"), ("s", "J2")},
            "parent_job_no": {("s", f"J{index}") for index in range(60)},
        }
        used = columns_used(
            columns=["job_no", "parent_job_no"], values=values, listed=["job_no"],
            sql="SELECT workshop FROM work_order WHERE job_no IN ('J1', 'J2')",
        )
        self.assertEqual(used, ["job_no"])
        # 抄的是只在 parent_job_no 里的取值，就算用到了它（写在哪一列上不管）
        used = columns_used(
            columns=["job_no", "parent_job_no"], values=values, listed=["job_no"],
            sql="SELECT workshop FROM work_order WHERE job_no = 'J42'",
        )
        self.assertEqual(used, ["parent_job_no"])

    def test_unparseable_sql_counts_every_column_as_used(self):
        """认不出来不能当没用到。"""
        used = columns_used(columns=["job_no", "ref"], values={}, listed=["job_no"], sql="SELEC broken FROM")
        self.assertEqual(used, ["job_no", "ref"])


class _OfflinePipeline:
    """演示库 + Mock 模型；不碰 pgvector，在临时目录里跑（同 test_self_comparison）。"""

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


class IncompleteBackfillRiskTest(_OfflinePipeline, unittest.TestCase):
    """
    第 1 步在 erp_db 查出一批工程号，第 2 步在 mes_db 按这些工程号找工单。规划和 SQL 由测试
    给定，执行走真的演示库。预期量级留空，让别的校验不出发现：has_risk 只看这一条。

    按部署默认跑（`HANDLES` 是 None：照 `AI_SQL_BACKFILL_HANDLES`，PR-H2 起默认开）：80 个取值的列
    给句柄引用。和开关有关的只有几处——超过 50 个取值的那一列在回填里怎么写（`assert_overflow_line`）、
    标记的说明（`REF_DETAIL`、`NO_VALUE_DETAIL`）和原因码（`COPY_REASON`）；子类把开关关掉，换成
    关着时的预期，其余断言两边一样。
    """

    HANDLES: Optional[bool] = None
    """这一组跑的流水线开不开句柄回填；None 照设置。"""

    # 照着 JSON 抄了 ref 的取值：给了句柄引用、这一步没用它
    REF_DETAIL = (
        "这一步要用第 1 步的结果，但没有用上给它的完整取值：第 1 步的 ref 有 80 个取值，给了占位符，"
        "这一步没有用它。这一步的结果可能不全或不准，不能当成完整的答案。"
    )
    NO_VALUE_DETAIL = (
        "这一步要用第 1 步的结果，但没有用上给它的完整取值：第 1 步的 ref 有 80 个取值，给了占位符，"
        "这一步没有用它；这一步的 SQL 里没有回填的任何取值，可能没按它筛选。"
        "这一步的结果可能不全或不准，不能当成完整的答案。"
    )
    COPY_REASON = "not_used"

    def assert_overflow_line(self, prompt: str, column: str, count: int) -> None:
        """超过 50 个取值的那一列：给一行句柄引用和取值个数，不写「取值太多」。"""
        self.assertIn(f"  {column} IN ({{{{r1.{column}}}}})", prompt)
        self.assertIn(f"（{column}：{count} 个）", prompt)
        self.assertNotIn(f"  {column}：去重后 {count} 个取值", prompt)

    FIRST = ("erp_db", "sales_order.job_no，sales_order.order_no，payment.payment_id",
             "列出订单和付款记录的组合，输出job_no", "sales_order.job_no")
    ORDERS = ("erp_db", "sales_order.job_no", "列出全部订单的job_no", "sales_order.job_no")
    USES_IT = ("mes_db", "work_order.job_no，work_order.workshop",
               "先读取上一步结果中的job_no列表；再筛选这些job_no的工单；最后输出workshop",
               "work_order.workshop")
    NAMES_REF = ("mes_db", "work_order.job_no，work_order.workshop",
                 "先读取上一步结果中的ref列表；再筛选这些ref对应的工单；最后输出workshop",
                 "work_order.workshop")
    # 和 USES_IT 一样按工程号筛选，同时把同名的 schedule_date 当输出带出来
    CARRIES_SAME_NAME = ("mes_db", "work_order.job_no，work_order.schedule_date，work_order.workshop",
                         "先读取上一步结果中的job_no列表；再筛选这些job_no的工单；最后输出schedule_date和workshop",
                         "work_order.schedule_date，work_order.workshop")
    USES_NOTHING = ("mes_db", "work_order.workshop，work_order.work_status",
                    "参考上一步的结果，统计已完成工单所在的车间", "work_order.workshop")
    USES_STEP_1 = ("mes_db", "work_order.job_no，work_order.workshop",
                   "按步骤1输出的job_no筛选工单，输出workshop", "work_order.workshop")
    INDEPENDENT = ("mes_db", "work_order.job_no，work_order.workshop",
                   "在work_order表中筛选work_status为finished的工单，输出workshop", "work_order.workshop")

    # 8 张订单 × 10 条付款 = 80 行；按工程号排，前 50 行里只有 J24001–J24005
    EIGHTY_ROWS = (
        "SELECT o.job_no, o.order_no || '/' || p.payment_id AS ref "
        "FROM sales_order o, payment p ORDER BY o.job_no, p.payment_id;"
    )
    # 同样 80 行，第二列换成 1–80 的序号：取值太多、没给 IN 列表，又都是小整数
    NUMBERED_ROWS = (
        "SELECT o.job_no, (o.rowid - 1) * 10 + p.rowid AS seq "
        "FROM sales_order o, payment p ORDER BY o.job_no, p.payment_id;"
    )
    # 同样 80 行，第二列是 80 个不同的日期，列名和 work_order.schedule_date 相同
    DATED_ROWS = (
        "SELECT o.job_no, date('2024-01-01', '+' || ((o.rowid - 1) * 10 + p.rowid) || ' days') "
        "AS schedule_date FROM sales_order o, payment p ORDER BY o.job_no, p.payment_id;"
    )
    EIGHT_ROWS = "SELECT job_no FROM sales_order ORDER BY job_no;"
    # 12 张采购单 × 10 条付款 = 120 行；工程号 7 个、付款状态 2 个，前 50 行里只有 J24001、J24002
    PO_PAYMENTS = ("erp_db", "purchase_order.job_no，payment.pay_status",
                   "列出采购单和付款记录的组合，输出job_no", "purchase_order.job_no")
    HUNDRED_TWENTY_ROWS = (
        "SELECT po.job_no, p.pay_status "
        "FROM purchase_order po, payment p ORDER BY po.job_no, p.payment_id;"
    )
    SECOND = "SELECT job_no, workshop FROM work_order WHERE job_no IN ('J24001', 'J24002');"
    ALL_EIGHT = (
        "SELECT job_no, schedule_date, workshop FROM work_order WHERE job_no IN "
        "('J24001', 'J24002', 'J24003', 'J24004', 'J24005', 'J24006', 'J24007', 'J24008');"
    )
    # 照着 JSON 抄了两个 ref 的取值（抄到了不相干的列上，但用到的是被丢掉的那一列）
    COPIES_REF = (
        "SELECT job_no, workshop FROM work_order WHERE job_no IN ('J24001', 'J24002') "
        "OR work_order_id IN ('SO-2024-001/PAY-0001', 'SO-2024-001/PAY-0002');"
    )
    def _run(self, plan, replies, config=None):
        prompts = []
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

        config = config if config is not None else PipelineConfig()
        if self.HANDLES is not None:
            config.backfill_handles = self.HANDLES
        with mock.patch.object(Text2SQLPipeline, "_plan", fixed_plan), \
             mock.patch.object(CoderModelClient, "generate_sql", generate_sql):
            result = Text2SQLPipeline(config).run("这些订单的工单都在哪个车间")
        self.assertIs(result_handles_enabled(config), self.HANDLES is not False)
        return prompts, result

    @staticmethod
    def _summary(result):
        """和 /query、A2A 同一套汇总：has_risk、risk_findings 都从这里出。"""
        from ai_sql_agent.api.result_summary import summarize_result
        from ai_sql_agent.memory import ConversationMemoryContext, ShortTermContext
        from ai_sql_agent.pipeline import RoutedSqlAgentResult
        from ai_sql_agent.pipeline.routing import RouteDecision, RouteType

        routed = RoutedSqlAgentResult(
            decision=RouteDecision(route=RouteType.DATABASE_QUERY, confidence=1.0, reason="test"),
            answer="",
            memory_context=ConversationMemoryContext(
                short_term=ShortTermContext(session_id="s", user_id="u")
            ),
            pipeline_result=result,
        )
        return summarize_result(routed)

    @staticmethod
    def _anomalies(step_log):
        return [finding["anomaly"] for finding in (step_log.validation or {}).get("findings") or []]

    def test_dropped_column_the_next_step_does_not_use_is_not_flagged(self):
        """
        审查举的形状：上一步带出 job_no（8 个取值）和 ref（80 个，没给 IN 列表）。下一步只按
        job_no 筛选，job_no 的列表是全的，答案是对的：不记。记了，客服就整份不用这个结果。
        """
        prompts, result = self._run([self.FIRST, self.USES_IT], [self.EIGHTY_ROWS, self.SECOND])
        first, second = result.step_logs
        self.assertEqual(first.execution_result["row_count"], 80)
        self.assertTrue(second.execution_result["success"])

        # 回填照实写：真实行数、只列了前 50 行、ref 不给字面量 IN 列表、工程号按全部 80 行给全
        backfill = prompts[1]
        self.assertIn("共 80 行，字段：job_no, ref\n下面只列出了前 50 行。", backfill)
        self.assert_overflow_line(backfill, "ref", 80)
        self.assertIn(
            "job_no IN ('J24001', 'J24002', 'J24003', 'J24004', 'J24005', 'J24006', 'J24007', 'J24008')",
            backfill,
        )

        self.assertEqual([self._anomalies(log) for log in result.step_logs], [[], []])
        summary = self._summary(result)
        self.assertFalse(summary.has_risk)
        self.assertFalse(summary.data_part()["has_risk"])

    def test_next_step_copying_dropped_values_is_flagged(self):
        """同一个上一步，下一步照着 JSON 抄了几个 ref 的取值：用到了被丢掉的那一列，要记。"""
        _, result = self._run([self.FIRST, self.USES_IT], [self.EIGHTY_ROWS, self.COPIES_REF])
        first, second = result.step_logs
        self.assertTrue(second.execution_result["success"])

        # 风险记在用到它的第 2 步上，和其它发现走同一条路
        self.assertEqual(self._anomalies(first), [])
        self.assertEqual(self._anomalies(second), [AnomalyType.BACKFILL_INCOMPLETE.value])
        (finding,) = second.validation["findings"]
        # 字面值跨 A2A 边界，控制台的文案键（sq.ask.anomaly.backfill_incomplete）按它查
        self.assertEqual(finding["anomaly"], "backfill_incomplete")
        self.assertEqual(finding["severity"], "warn")
        self.assertEqual(finding["detail"], self.REF_DETAIL)
        self.assertEqual((second.backfill["path"], second.backfill["reason"]), ("flagged", self.COPY_REASON))
        summary = self._summary(result)
        self.assertTrue(summary.has_risk)
        self.assertEqual(summary.step_logs[1].risk_findings, [finding])
        self.assertEqual(summary.execution_status, "success")
        self.assertTrue(summary.data_part()["has_risk"])

    def test_same_named_column_carried_as_output_is_not_flagged(self):
        """
        审查举的形状：上一步带出 job_no（8 个取值）和一个 80 个取值、没给 IN 列表的日期列。下一步
        按全部 8 个工程号筛选，把同名的日期列当输出带了出来，规划里也提到了它。用到的只是给全了的
        job_no：不记。审查用的是 created_at，演示库没有这一列，换成 work_order 也有的 schedule_date。
        """
        prompts, result = self._run([self.FIRST, self.CARRIES_SAME_NAME], [self.DATED_ROWS, self.ALL_EIGHT])
        first, second = result.step_logs
        self.assertEqual(first.execution_result["row_count"], 80)
        self.assert_overflow_line(prompts[1], "schedule_date", 80)
        self.assertTrue(second.execution_result["success"])

        self.assertEqual([self._anomalies(log) for log in result.step_logs], [[], []])
        summary = self._summary(result)
        self.assertFalse(summary.has_risk)
        self.assertFalse(summary.data_part()["has_risk"])

    def test_plan_naming_the_dropped_column_is_not_flagged(self):
        """
        规划提到了被丢掉的 ref，SQL 却只按给全了的 job_no 筛选：列名不算，只用了给全了的列，不记。
        本该按 ref 筛、却改用 job_no 的，正是 `_incomplete_backfill` 文档串里剩下的盲区。
        """
        _, result = self._run([self.FIRST, self.NAMES_REF], [self.EIGHTY_ROWS, self.SECOND])
        self.assertTrue(result.step_logs[1].execution_result["success"])
        self.assertEqual([self._anomalies(log) for log in result.step_logs], [[], []])
        self.assertFalse(self._summary(result).has_risk)

    def test_next_step_writing_no_backfilled_value_is_flagged(self):
        """
        审查举的形状：上一步 job_no 8 个取值、ref 80 个没给 IN 列表（审查用的是 order_no）。下一步
        依赖它，SQL 里却一个回填的取值都没写：最可能是没拿到列表、把筛选丢了，结果偏宽。确认不了
        它是用给全了的列筛的，就记。
        """
        _, result = self._run([self.FIRST, self.USES_IT], [self.EIGHTY_ROWS, "SELECT workshop FROM work_order;"])
        second = result.step_logs[1]
        self.assertTrue(second.execution_result["success"])
        self.assertEqual(self._anomalies(second), [AnomalyType.BACKFILL_INCOMPLETE.value])
        self.assertEqual(second.validation["findings"][0]["detail"], self.NO_VALUE_DETAIL)
        summary = self._summary(result)
        self.assertTrue(summary.has_risk)
        self.assertTrue(summary.data_part()["has_risk"])

    def test_decimal_values_match_numbers_with_or_without_quotes(self):
        """
        Postgres 的 numeric 列取回来是 Decimal，回填把它写成带引号的 '1001'（提示词不改）。上一步
        job_no 8 个取值、po_amt 80 个 Decimal 取值（没给 IN 列表）。下一步按两个工程号、再抄了金额：
        `IN (1001, 1002)` 不带引号、`IN ('1001')` 带引号，都算用到了被丢的 po_amt，要记。
        """
        rows = [{"job_no": f"J2400{1 + index % 8}", "po_amt": Decimal(1001 + index)} for index in range(80)]
        backfill = Text2SQLPipeline._serialize_step_result(_result(["job_no", "po_amt"], rows), step=1)
        self.assertIn("  po_amt：去重后 80 个取值", backfill.text)
        self.assertIn('"po_amt": "1001"', backfill.text)

        step = CotPlanningStep(
            step_no=2, database="erp_db", processing_objects="purchase_order.job_no，purchase_order.po_amt",
            operation_instruction="先读取上一步结果中的job_no和po_amt；再筛选这些采购单；最后输出po_no",
            output_target="purchase_order.po_no", expected_cardinality="",
        )
        pipeline = Text2SQLPipeline(None)
        for amounts in ("1001, 1002", "'1001'"):
            sql = f"SELECT po_no FROM purchase_order WHERE job_no IN ('J24001', 'J24002') AND po_amt IN ({amounts})"
            with self.subTest(amounts):
                self.assertEqual(
                    pipeline._incomplete_backfill(step, step_index=2, backfill=backfill, sql=sql, dialect="postgres"),
                    "这一步要用第 1 步的结果，但交给它的不完整：用到的 po_amt 取值超过 50 个，没有给字面量。"
                    "这一步的结果可能不全或不准，不能当成完整的答案。",
                )

    def test_rows_not_all_listed_but_no_value_lost_adds_no_finding(self):
        """
        上一步 120 行、每列取值都不超过 50 个：JSON 只列了前 50 行，回填照实写，但 IN 列表按
        全部 120 行给全了，下一步要用的取值一个没丢，不记风险。跨库最常见的就是这种——上一步
        行很多、要传的键只有几十个；记了风险，客服就整份不用这个答对了的结果。
        """
        prompts, result = self._run([self.PO_PAYMENTS, self.USES_IT], [self.HUNDRED_TWENTY_ROWS, self.SECOND])
        first, second = result.step_logs
        self.assertEqual(first.execution_result["row_count"], 120)
        self.assertTrue(second.execution_result["success"])

        backfill = prompts[1]
        self.assertIn("共 120 行，字段：job_no, pay_status\n下面只列出了前 50 行。", backfill)
        # 列出来的 50 行里只有 J24001、J24002，IN 列表里 7 个工程号都在
        self.assertIn(
            "  job_no IN ('J24001', 'J24002', 'J24003', 'J24004', 'J24005', 'J24006', 'J24008')",
            backfill,
        )
        self.assertIn("  pay_status IN ('paid', 'partial')", backfill)
        self.assertIn("部分结果（JSON）：", backfill)
        self.assertNotIn("不能用字面量回填", backfill)

        self.assertEqual([self._anomalies(log) for log in result.step_logs], [[], []])
        summary = self._summary(result)
        self.assertFalse(summary.has_risk)
        self.assertFalse(summary.data_part()["has_risk"])

    def test_complete_backfill_adds_no_finding(self):
        """对照：同一个计划，第 1 步 8 行，没有截断，也就没有风险。"""
        prompts, result = self._run([self.FIRST, self.USES_IT], [self.EIGHT_ROWS, self.SECOND])
        self.assertIn("共 8 行，字段：job_no\n可直接用作本步骤的字面量筛选条件：", prompts[1])
        self.assertIn("完整结果（JSON）：", prompts[1])
        self.assertEqual([self._anomalies(log) for log in result.step_logs], [[], []])
        self.assertFalse(self._summary(result).has_risk)

    def test_independent_step_is_not_flagged(self):
        """规划里看不出要用前面结果的步骤，回填不全也不记：它不该用那份回填。"""
        _, result = self._run(
            [self.FIRST, self.INDEPENDENT],
            [self.EIGHTY_ROWS, "SELECT job_no, workshop FROM work_order WHERE work_status = 'finished';"],
        )
        self.assertTrue(result.step_logs[1].execution_result["success"])
        self.assertEqual([self._anomalies(log) for log in result.step_logs], [[], []])
        self.assertFalse(self._summary(result).has_risk)

    def test_source_step_must_be_the_one_depended_on(self):
        """
        第 3 步依赖第 1 步，回填却来自第 2 步（回填只带紧挨着的上一次执行）。第 2 步在
        max_rows 处被截断、第 3 步的 SQL 也碰到了第 2 步结果里的 job_no，但第 2 步丢了
        什么和第 3 步无关：不记。
        """
        prompts, result = self._run(
            [self.ORDERS, self.FIRST, self.USES_STEP_1],
            [self.EIGHT_ROWS, self.EIGHTY_ROWS, self.SECOND],
            PipelineConfig(max_rows=10),
        )
        first, second, third = result.step_logs
        self.assertFalse(first.execution_result["truncated"])
        self.assertTrue(second.execution_result["truncated"])
        self.assertIn("至少 10 行（查询结果在执行时被截断，只取回了这些）", prompts[2])
        self.assertTrue(third.execution_result["success"])
        self.assertEqual([self._anomalies(log) for log in result.step_logs], [[], [], []])
        self.assertFalse(self._summary(result).has_risk)

    def test_previous_step_cut_at_max_rows_is_flagged(self):
        """上一步结果在 max_rows 处被截断，下一步用了回填里的取值：IN 列表本身可能缺值，要记。"""
        prompts, result = self._run(
            [self.FIRST, self.USES_IT], [self.EIGHT_ROWS, self.SECOND], PipelineConfig(max_rows=5)
        )
        first, second = result.step_logs
        self.assertTrue(first.execution_result["truncated"])
        self.assertIn("至少 5 行（查询结果在执行时被截断，只取回了这些），字段：job_no", prompts[1])
        self.assertEqual(self._anomalies(second), [AnomalyType.BACKFILL_INCOMPLETE.value])
        self.assertEqual(
            second.validation["findings"][0]["detail"],
            "这一步要用第 1 步的结果，但交给它的不完整：查询结果在执行时被截断，只取回了 5 行，"
            "用到的 job_no 可能缺值。这一步的结果可能不全或不准，不能当成完整的答案。",
        )
        self.assertTrue(self._summary(result).has_risk)

    def test_previous_step_cut_flags_a_step_without_backfilled_values(self):
        """上一步被截断时没有哪一列算给全了：下一步依赖它，SQL 里一个回填的取值都没用，也记。"""
        prompts, result = self._run(
            [self.FIRST, self.USES_NOTHING],
            [self.EIGHT_ROWS, "SELECT workshop FROM work_order WHERE work_status = 'finished';"],
            PipelineConfig(max_rows=5),
        )
        first, second = result.step_logs
        self.assertTrue(first.execution_result["truncated"])
        self.assertIn("至少 5 行（查询结果在执行时被截断，只取回了这些）", prompts[1])
        self.assertTrue(second.execution_result["success"])
        self.assertEqual(self._anomalies(second), [AnomalyType.BACKFILL_INCOMPLETE.value])
        self.assertEqual(
            second.validation["findings"][0]["detail"],
            "这一步要用第 1 步的结果，但交给它的不完整：查询结果在执行时被截断，只取回了 5 行；"
            "这一步的 SQL 里没有回填的任何取值，可能没按它筛选。这一步的结果可能不全或不准，不能当成完整的答案。",
        )
        self.assertTrue(self._summary(result).has_risk)

    def test_numbers_in_limit_and_ranges_do_not_count(self):
        """
        上一步的 seq 是 1–80 的序号，取值太多、没给 IN 列表。下一步 `plan_qty > 5` 和
        `LIMIT 10` 里的数字碰巧都是 seq 的取值，但不是从回填里抄的：不记。
        """
        prompts, result = self._run(
            [self.FIRST, self.USES_IT],
            [
                self.NUMBERED_ROWS,
                "SELECT job_no, workshop FROM work_order "
                "WHERE job_no IN ('J24001', 'J24002') AND plan_qty > 5 LIMIT 10;",
            ],
        )
        self.assert_overflow_line(prompts[1], "seq", 80)
        # 5 和 10 真在回填里：列出来的 JSON 里就有，碰巧相同是实打实的
        self.assertIn('{"job_no": "J24001", "seq": 5}', prompts[1])
        self.assertIn('{"job_no": "J24001", "seq": 10}', prompts[1])
        self.assertTrue(result.step_logs[1].execution_result["success"])
        self.assertEqual([self._anomalies(log) for log in result.step_logs], [[], []])
        self.assertFalse(self._summary(result).has_risk)

    def test_flag_is_kept_with_validation_switched_off(self):
        """
        关掉软异常校验（消融用）也照记：这一条不是对结果的推测，是流水线自己知道的事——
        交给这一步的取值不全，这一步又用到了。跟着校验一起关掉，就又回到了静默。
        """
        _, result = self._run(
            [self.FIRST, self.USES_IT], [self.EIGHT_ROWS, self.SECOND],
            PipelineConfig(max_rows=5, enable_validation=False),
        )
        first, second = result.step_logs
        self.assertEqual(first.validation, {})
        self.assertEqual(self._anomalies(second), [AnomalyType.BACKFILL_INCOMPLETE.value])
        self.assertTrue(self._summary(result).has_risk)


class IncompleteBackfillRiskSwitchedOffTest(IncompleteBackfillRiskTest):
    """
    同一组场景，开关明写关掉（`AI_SQL_BACKFILL_HANDLES=false`，PR-H2 之前的默认）：超过 50 个取值的列
    不给句柄引用，照旧写「取值太多」，下一步用到了就标记 `backfill_incomplete`（PR0 的做法）。默认改成开
    以后，这条路只有设成 false 才走得到，这里专门盯着它。
    """

    HANDLES = False
    REF_DETAIL = (
        "这一步要用第 1 步的结果，但交给它的不完整：用到的 ref 取值超过 50 个，没有给字面量。"
        "这一步的结果可能不全或不准，不能当成完整的答案。"
    )
    NO_VALUE_DETAIL = (
        "这一步要用第 1 步的结果，但交给它的不完整：ref 取值超过 50 个，没有给字面量；"
        "这一步的 SQL 里没有回填的任何取值，可能没按它筛选。这一步的结果可能不全或不准，不能当成完整的答案。"
    )
    COPY_REASON = "too_many_values"

    def assert_overflow_line(self, prompt: str, column: str, count: int) -> None:
        """超过 50 个取值的那一列：不给 IN 列表，也不给引用，只写去重后的个数。"""
        self.assertNotIn(f"{column} IN (", prompt)
        self.assertNotIn("{{", prompt)
        self.assertIn(f"  {column}：去重后 {count} 个取值", prompt)


def result_handles_enabled(config: PipelineConfig) -> bool:
    """这份配置下流水线开不开句柄回填（明写的压过设置）。"""
    pipeline = Text2SQLPipeline.__new__(Text2SQLPipeline)
    pipeline.config = config
    return pipeline._backfill_handles_enabled()


if __name__ == "__main__":
    unittest.main()
