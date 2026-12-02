"""
多步查询的回填被截断时如实说，取值丢了时用到它的步骤记风险。

跨库时上一步的结果经回填（`Text2SQLPipeline._serialize_step_result`）写进下一步的 SQL 生成
提示词。以前它只取前 50 行、每列最多 50 个字面量，行数却写截断后的「共 50 行」：第一步查出
300 个单号，第二步只用了其中 50 个，结果照样「成功」，没有任何标记。

现在：行数写真实的、写明只列了前 50 行；某列取值超过 50 个就不给这一列的 IN 列表；上一步
结果在执行时被截断也写明。后两种是取值真的丢了：依赖前面结果的步骤拿到这样的回填，校验
结论里多一条 `backfill_incomplete`，A2A 结果的 has_risk 跟着为真。只是 JSON 没列全、IN 列表
都给全了的不记——客服看到 has_risk 就整份不用这个结果。没有截断时提示词一字不差。
"""
import datetime
import json
import os
import tempfile
import unittest
from unittest import mock

from ai_sql_agent.core import reload_settings
from ai_sql_agent.execution.objects import MCPExecutionResult
from ai_sql_agent.generation.coder_client import CoderModelClient
from ai_sql_agent.pipeline import PipelineConfig, Text2SQLPipeline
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
        # 字面量本身不再静默截到 50 个：给不给由回填决定
        self.assertEqual(len(_as_sql_literals(row["order_no"] for row in rows)), 80)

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
    """

    FIRST = ("erp_db", "sales_order.job_no，sales_order.order_no，payment.payment_id",
             "列出订单和付款记录的组合，输出job_no", "sales_order.job_no")
    USES_IT = ("mes_db", "work_order.job_no，work_order.workshop",
               "先读取上一步结果中的job_no列表；再筛选这些job_no的工单；最后输出workshop",
               "work_order.workshop")
    INDEPENDENT = ("mes_db", "work_order.job_no，work_order.workshop",
                   "在work_order表中筛选work_status为finished的工单，输出workshop", "work_order.workshop")

    # 8 张订单 × 10 条付款 = 80 行；按工程号排，前 50 行里只有 J24001–J24005
    EIGHTY_ROWS = (
        "SELECT o.job_no, o.order_no || '/' || p.payment_id AS ref "
        "FROM sales_order o, payment p ORDER BY o.job_no, p.payment_id;"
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

        with mock.patch.object(Text2SQLPipeline, "_plan", fixed_plan), \
             mock.patch.object(CoderModelClient, "generate_sql", generate_sql):
            result = Text2SQLPipeline(config).run("这些订单的工单都在哪个车间")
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

    def test_dependent_step_on_a_cut_backfill_is_flagged(self):
        prompts, result = self._run([self.FIRST, self.USES_IT], [self.EIGHTY_ROWS, self.SECOND])
        first, second = result.step_logs
        self.assertEqual(first.execution_result["row_count"], 80)
        self.assertTrue(second.execution_result["success"])

        # 第 2 步拿到的回填：真实行数、只列了前 50 行、ref 不给 IN 列表、工程号按全部 80 行给全
        backfill = prompts[1]
        self.assertIn("共 80 行，字段：job_no, ref\n下面只列出了前 50 行。", backfill)
        self.assertNotIn("ref IN (", backfill)
        self.assertIn("  ref：去重后 80 个取值", backfill)
        self.assertIn(
            "job_no IN ('J24001', 'J24002', 'J24003', 'J24004', 'J24005', 'J24006', 'J24007', 'J24008')",
            backfill,
        )

        # 风险记在用到它的第 2 步上，和其它发现走同一条路
        self.assertEqual(self._anomalies(first), [])
        self.assertEqual(self._anomalies(second), [AnomalyType.BACKFILL_INCOMPLETE.value])
        (finding,) = second.validation["findings"]
        # 字面值跨 A2A 边界，控制台的文案键（sq.ask.anomaly.backfill_incomplete）按它查
        self.assertEqual(finding["anomaly"], "backfill_incomplete")
        self.assertEqual(finding["severity"], "warn")
        self.assertEqual(
            finding["detail"],
            "这一步要用第 1 步的结果，但交给它的不完整：ref 取值超过 50 个，没有给字面量。"
            "这一步的结果可能不全或不准，不能当成完整的答案。",
        )
        summary = self._summary(result)
        self.assertTrue(summary.has_risk)
        self.assertEqual(summary.step_logs[1].risk_findings, [finding])
        self.assertEqual(summary.execution_status, "success")
        self.assertTrue(summary.data_part()["has_risk"])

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

    def test_previous_step_cut_at_max_rows_is_flagged(self):
        """上一步结果本身在 max_rows 处被截断：取回的行都列了，取回的却不是全部。"""
        prompts, result = self._run(
            [self.FIRST, self.USES_IT], [self.EIGHT_ROWS, self.SECOND], PipelineConfig(max_rows=5)
        )
        first, second = result.step_logs
        self.assertTrue(first.execution_result["truncated"])
        self.assertIn("至少 5 行（查询结果在执行时被截断，只取回了这些），字段：job_no", prompts[1])
        self.assertEqual(self._anomalies(second), [AnomalyType.BACKFILL_INCOMPLETE.value])
        self.assertIn("查询结果在执行时被截断，只取回了 5 行", second.validation["findings"][0]["detail"])
        self.assertTrue(self._summary(result).has_risk)

    def test_flag_is_kept_with_validation_switched_off(self):
        """
        关掉软异常校验（消融用）也照记：这一条不是对结果的推测，是流水线自己知道的事——
        交给这一步的取值不全。跟着校验一起关掉，就又回到了静默。
        """
        _, result = self._run(
            [self.FIRST, self.USES_IT], [self.EIGHTY_ROWS, self.SECOND],
            PipelineConfig(enable_validation=False),
        )
        first, second = result.step_logs
        self.assertEqual(first.validation, {})
        self.assertEqual(self._anomalies(second), [AnomalyType.BACKFILL_INCOMPLETE.value])
        self.assertTrue(self._summary(result).has_risk)


if __name__ == "__main__":
    unittest.main()
