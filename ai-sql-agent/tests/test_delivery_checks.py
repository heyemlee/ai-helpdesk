"""
交付前检查（设计稿 sql-agent-loop.md §4.6，`pipeline.delivery_checks`）的离线测试：内置演示库 + 脚本化假模型。

四项检查各退回一次，原样再交照收（发现记进答案步骤，门禁算「已标记」），改了 SQL 可以再退回；几项一起
退回；空结果和扇出的探查；探查次数用完、时间不够、探查出错、SQL 解析不了时当成没探；收尾轮不退回；
探查进审计（kind=probe）、不算 run_sql 次数、不登记句柄，降级路径上也一样。A2A 那一侧（探查不发契约外的
stage、带新 anomaly 的 artifact 过 schema）在 test_contract_fixtures 的 `LoopModeEmittedStageSetTest`。

演示库 erp_db：supplier 5 行（主键 supplier_id），purchase_order 12 行（主键 po_no），采购单状态只有
ordered / partial / received，SUP-01 有 6 张采购单，五金类（SUP-02）有 3 张。
"""
from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path
from typing import Any, ClassVar, Dict, List, Optional
from unittest import mock

import sqlglot
from fakes.scripted_tool_model import ScriptedToolModel, call, reply
from sqlglot import exp

from ai_sql_agent.a2a.server import _STAGE_MAP
from ai_sql_agent.audit.objects import SQL_KIND_PROBE
from ai_sql_agent.audit.store import _parse_steps
from ai_sql_agent.core import get_settings
from ai_sql_agent.core.errors import ModelServerError
from ai_sql_agent.core.run_context import RunContext, use_run
from ai_sql_agent.core.trace import use_stage_sink
from ai_sql_agent.pipeline import Text2SQLPipeline
from ai_sql_agent.pipeline.agent_loop import AgentLoop, AgentLoopModelClient
from ai_sql_agent.pipeline.delivery_checks import (
    CHECK_AGGREGATION,
    CHECK_EMPTY,
    CHECK_FANOUT,
    CHECK_NAMES,
    CHECK_TRUNCATED,
    MAX_PROBED_CONDITIONS,
    PROBE_STAGE,
    _counting,
    _render,
    _Statement,
)
from ai_sql_agent.pipeline.loop_tools import LoopBudget
from ai_sql_agent.pipeline.objects import PipelineConfig

REPO = str(Path(__file__).resolve().parent.parent)
if REPO not in sys.path:
    sys.path.insert(0, REPO)

from benchmark.runner import BenchmarkRunner  # noqa: E402

TRUNCATED_QUERY = "查询所有供应商的名称"
TRUNCATED_SQL = "SELECT supplier_name FROM supplier"
"""5 行；行数上限 2 的流水线上被截断。"""

EMPTY_QUERY = "查询供应商SUP-01已发货的采购单号"
EMPTY_SQL = "SELECT po_no FROM purchase_order WHERE po_status = 'shipped' AND supplier_id = 'SUP-01'"
"""0 行：去掉 po_status 那个条件有 6 行，去掉 supplier_id 那个还是 0 行。"""

AGGREGATION_QUERY = "查询供应商SUP-01的采购金额"
AGGREGATION_SQL = "SELECT SUM(po_amt) AS total FROM purchase_order WHERE supplier_id = 'SUP-01'"
"""问题没要汇总，SQL 把明细折成了一个数；没有 JOIN，不探扇出。"""

FANOUT_QUERY = "查询有采购单的供应商的平均准时率"
FANOUT_SQL = (
    "SELECT AVG(s.on_time_rate) AS avg_rate FROM supplier s "
    "JOIN purchase_order p ON s.supplier_id = p.supplier_id"
)
"""12 张采购单、5 家供应商：supplier 的行被 JOIN 重复成 12 行，约 2.4 倍。问题要的就是平均，不算没要求的聚合。"""

BOTH_QUERY = "查询供应商SUP-01的准时率"
BOTH_SQL = (
    "SELECT SUM(s.on_time_rate) AS rate FROM supplier s "
    "JOIN purchase_order p ON s.supplier_id = p.supplier_id WHERE s.supplier_id = 'SUP-01'"
)
"""没要求的聚合，又对被 JOIN 重复了 6 倍的 supplier 求和：两项一起退回。"""


def final(sql: str, database: str = "erp_db"):
    """一轮：跑这条 SQL，final 交付。"""
    return reply(call("run_sql", database=database, sql=sql, purpose="答案", final=True))


def resubmit(handle: str = "r1"):
    """一轮：原样再交这个句柄。"""
    return reply(call("submit", handles=[handle]))


def summary_of(result):
    """和 /query、A2A 同一套汇总（审计的 sqls 从这里出）。"""
    from ai_sql_agent.api.result_summary import summarize_result
    from ai_sql_agent.memory import ConversationMemoryContext, ShortTermContext
    from ai_sql_agent.pipeline import RoutedSqlAgentResult
    from ai_sql_agent.pipeline.routing import RouteDecision, RouteType

    return summarize_result(RoutedSqlAgentResult(
        decision=RouteDecision(route=RouteType.DATABASE_QUERY, confidence=1.0, reason="test"),
        answer="",
        memory_context=ConversationMemoryContext(short_term=ShortTermContext(session_id="s", user_id="u")),
        pipeline_result=result,
    ))


def answer_findings(result) -> List[Dict[str, Any]]:
    """答案步骤（最后一步）的 `validation.findings`。"""
    return list((result.step_logs[-1].validation or {}).get("findings") or [])


def _offline_only() -> None:
    if get_settings().has_model_credentials:
        raise unittest.SkipTest("配着模型凭证：循环之外的抽词和语义自检会发真实请求，这组只在离线环境跑")


class _ChecksCase(unittest.TestCase):
    """共用一条循环模式的流水线（和一条行数上限 2 的，测截断用）；每个测试换一个脚本化的模型。"""

    pipeline: ClassVar[Text2SQLPipeline]
    truncating: ClassVar[Text2SQLPipeline]

    @classmethod
    def setUpClass(cls):
        _offline_only()
        cls.pipeline = Text2SQLPipeline(PipelineConfig(mode="loop"))
        cls.truncating = Text2SQLPipeline(PipelineConfig(mode="loop", max_rows=2))

    def script(self, *steps, budget: Optional[LoopBudget] = None, pipeline=None) -> ScriptedToolModel:
        pipeline = pipeline or self.pipeline
        model = ScriptedToolModel(list(steps))
        pipeline.agent_loop = AgentLoop(
            pipeline, budget=budget or LoopBudget(), client=AgentLoopModelClient(transport=model)
        )
        return model

    @staticmethod
    def entries(result, tool: str) -> List[Dict[str, Any]]:
        return [entry for entry in result.loop["trajectory"] if entry.get("tool") == tool]

    @staticmethod
    def probe_sqls(result) -> List[str]:
        return [item["sql"] for item in summary_of(result).audit_sqls if item.get("kind") == SQL_KIND_PROBE]

    def assert_flagged(self, result, anomaly: str) -> Dict[str, Any]:
        """答案步骤里这一种发现正好一条，门禁按它把这一题算成「已标记」。返回这条发现。"""
        findings = answer_findings(result)
        matching = [finding for finding in findings if finding["anomaly"] == anomaly]
        self.assertEqual(len(matching), 1, findings)
        self.assertEqual(matching[0]["severity"], "warn")
        answered, flagged, degraded, reasons = BenchmarkRunner._risk_signals(result)
        self.assertEqual((answered, flagged, degraded), (True, True, False))
        self.assertIn(anomaly, reasons)
        return matching[0]


class RefuseOnceTest(_ChecksCase):
    """每一项：第一次交付退回；原样再交照收，发现记进答案步骤，门禁算「已标记」。"""

    def refuse_then_accept(self, query: str, sql: str, *, check: str, anomaly: str, pipeline=None):
        pipeline = pipeline or self.pipeline
        model = self.script(final(sql), resubmit(), pipeline=pipeline)
        result = pipeline.run(query)
        model.assert_exhausted()

        (refused,) = model.requests[1].tool_results()
        self.assertTrue(refused["is_error"])
        self.assertIn("交付前检查没通过，这次没有交付（答案是 r1）", refused["content"])
        refusal = refused["content"].split("交付前检查没通过", 1)[1]
        self.assertIn(f"\n1. {check}：", refusal)
        self.assertNotIn("\n2. ", refusal, "只有这一项")
        (ran,) = self.entries(result, "run_sql")
        self.assertEqual((ran["outcome"], ran["submit"], ran["refusal"]), ("ok", "refused", check))
        (accepted,) = self.entries(result, "submit")
        self.assertEqual(
            (accepted["outcome"], accepted["delivered"], accepted["flagged"]), ("accepted", ["r1"], [check])
        )
        self.assertEqual((result.loop["stop"], result.loop["delivered"]), ("submitted", ["r1"]))
        self.assertEqual(result.loop["refusals"], {name: int(name == check) for name in CHECK_NAMES})
        self.assertEqual([log.final_sql for log in result.step_logs], [sql])
        return result, self.assert_flagged(result, anomaly)

    def test_a_truncated_answer(self):
        result, finding = self.refuse_then_accept(
            TRUNCATED_QUERY, TRUNCATED_SQL, check=CHECK_TRUNCATED, anomaly="result_truncated",
            pipeline=self.truncating,
        )
        self.assertIn("在 2 行处被截断", finding["detail"])
        self.assertTrue(result.step_logs[-1].execution_result["truncated"])
        self.assertTrue(summary_of(result).result_truncated, "有这条发现时 A2A 顶层的 result_truncated 一定为真")
        self.assertEqual(result.loop["probe_runs"], 0, "截断不用探查")

    def test_an_empty_answer(self):
        _, finding = self.refuse_then_accept(EMPTY_QUERY, EMPTY_SQL, check=CHECK_EMPTY, anomaly="empty_result")
        self.assertIn("交付前探查：去掉 po_status = 'shipped' 有 6 行，是这个条件把结果筛空的", finding["detail"])

    def test_an_unrequested_aggregation(self):
        result, finding = self.refuse_then_accept(
            AGGREGATION_QUERY, AGGREGATION_SQL, check=CHECK_AGGREGATION, anomaly="aggregation_unrequested"
        )
        self.assertIn("明细被折叠成了一个数", finding["detail"])
        self.assertEqual(result.loop["probe_runs"], 0, "没有 JOIN，不探扇出")

    def test_a_join_fanout(self):
        _, finding = self.refuse_then_accept(
            FANOUT_QUERY, FANOUT_SQL, check=CHECK_FANOUT, anomaly="cardinality_deviation"
        )
        self.assertIn("supplier 的行重复了约 2.4 倍（12 行里只有 5 个不同的 supplier_id）", finding["detail"])
        self.assertIn("求平均会偏向重复得多的行", finding["detail"])

    def test_findings_are_kept_with_validation_switched_off(self):
        # 消融时关掉软异常校验，模型坚持交付的发现照样记：同流水线的回填发现，不跟着校验一起回到静默
        pipeline = Text2SQLPipeline(PipelineConfig(mode="loop", enable_validation=False))
        model = self.script(final(FANOUT_SQL), resubmit(), pipeline=pipeline)
        result = pipeline.run(FANOUT_QUERY)
        model.assert_exhausted()

        validation = result.step_logs[-1].validation
        self.assertEqual((validation["passed"], validation["self_check"]), (True, "not_applicable"))
        self.assertIn("重复了约 2.4 倍", self.assert_flagged(result, "cardinality_deviation")["detail"])

    def test_a_changed_sql_can_be_refused_again(self):
        cases = {
            CHECK_TRUNCATED: (TRUNCATED_QUERY, TRUNCATED_SQL, "SELECT supplier_name, category FROM supplier"),
            CHECK_EMPTY: (EMPTY_QUERY, EMPTY_SQL, EMPTY_SQL.replace("'shipped'", "'Shipped'")),
            CHECK_AGGREGATION: (
                AGGREGATION_QUERY, AGGREGATION_SQL, AGGREGATION_SQL.replace("AS total", "AS total_amt")
            ),
            CHECK_FANOUT: (
                FANOUT_QUERY, FANOUT_SQL,
                FANOUT_SQL.replace("s.supplier_id = p.supplier_id", "p.supplier_id = s.supplier_id"),
            ),
        }
        for check, (query, first, changed) in cases.items():
            with self.subTest(check=check):
                pipeline = self.truncating if check == CHECK_TRUNCATED else self.pipeline
                model = self.script(final(first), final(changed), resubmit("r2"), pipeline=pipeline)
                result = pipeline.run(query)
                model.assert_exhausted()

                runs = self.entries(result, "run_sql")
                self.assertEqual(
                    [(entry["handle"], entry["submit"], entry["refusal"]) for entry in runs],
                    [("r1", "refused", check), ("r2", "refused", check)],
                    "改过的 SQL 是新的一条，照样退回；探查不登记句柄，所以它是 r2",
                )
                self.assertEqual(result.loop["refusals"][check], 2)
                self.assertEqual(result.loop["sql_runs"], 2, "探查不算 run_sql 次数")
                (accepted,) = self.entries(result, "submit")
                self.assertEqual((accepted["outcome"], accepted["delivered"]), ("accepted", ["r2"]))
                self.assertEqual([log.final_sql for log in result.step_logs], [changed])


class SeveralChecksTest(_ChecksCase):
    def test_checks_that_fire_together_are_refused_together(self):
        model = self.script(final(BOTH_SQL), resubmit())
        result = self.pipeline.run(BOTH_QUERY)
        model.assert_exhausted()

        (refused,) = model.requests[1].tool_results()
        content = refused["content"]
        self.assertIn("1. aggregation_unrequested：", content)
        self.assertIn("2. join_fanout：", content)
        self.assertIn("supplier 的行重复了约 6 倍（6 行里只有 1 个不同的 supplier_id）", content)
        self.assertIn("求和会被放大", content)
        self.assertEqual(content.count("建议："), 2, "每项都有建议")
        (ran,) = self.entries(result, "run_sql")
        self.assertEqual(ran["refusal"], "aggregation_unrequested,join_fanout")
        self.assertEqual(
            result.loop["refusals"],
            {CHECK_TRUNCATED: 0, CHECK_EMPTY: 0, CHECK_AGGREGATION: 1, CHECK_FANOUT: 1},
        )

        (accepted,) = self.entries(result, "submit")
        self.assertEqual(accepted["flagged"], [CHECK_AGGREGATION, CHECK_FANOUT])
        self.assert_flagged(result, "aggregation_unrequested")  # 校验器自己也出这一条：只留一条
        self.assert_flagged(result, "cardinality_deviation")


class EmptyProbeTest(_ChecksCase):
    def test_the_probe_names_the_condition_that_empties_the_result(self):
        model = self.script(final(EMPTY_SQL), resubmit())
        result = self.pipeline.run(EMPTY_QUERY)
        model.assert_exhausted()

        (refused,) = model.requests[1].tool_results()
        self.assertIn("r1 是 0 行。去掉 po_status = 'shipped' 有 6 行，是这个条件把结果筛空的", refused["content"])
        self.assertIn("库里 po_status 的取值范围：ordered / partial / received", refused["content"])
        (ran,) = self.entries(result, "run_sql")
        self.assertEqual(ran["probe"], [
            {"dropped": "po_status = 'shipped'", "count": 6},
            {"dropped": "supplier_id = 'SUP-01'", "count": 0},
        ])
        self.assertEqual(self.probe_sqls(result), [
            "SELECT COUNT(*) AS probe_count FROM purchase_order WHERE supplier_id = 'SUP-01'",
            "SELECT COUNT(*) AS probe_count FROM purchase_order WHERE po_status = 'shipped'",
        ])

    def test_only_the_first_four_conditions_are_probed(self):
        sql = (
            "SELECT po_no FROM purchase_order WHERE po_amt > 0 AND job_no LIKE 'J%' "
            "AND po_date >= '2024-01-01' AND supplier_id = 'SUP-01' AND po_status = 'shipped'"
        )
        model = self.script(final(sql), resubmit())
        result = self.pipeline.run(EMPTY_QUERY)
        model.assert_exhausted()

        (ran,) = self.entries(result, "run_sql")
        self.assertEqual(
            [(probe["dropped"], probe["count"]) for probe in ran["probe"]],
            [("po_amt > 0", 0), ("job_no LIKE 'J%'", 0), ("po_date >= '2024-01-01'", 0), ("supplier_id = 'SUP-01'", 0)],
        )
        self.assertEqual(result.loop["probe_runs"], MAX_PROBED_CONDITIONS)
        (refused,) = model.requests[1].tool_results()
        self.assertIn("去掉探过的 4 个条件里的任何一个都还是 0 行", refused["content"])
        self.assertIn("WHERE 里有 5 个条件，没有都探到（最多探前 4 个）", refused["content"])

    def test_no_single_condition_to_blame(self):
        sql = "SELECT po_no FROM purchase_order WHERE po_status = 'shipped' AND supplier_id = 'SUP-99'"
        model = self.script(final(sql), resubmit())
        result = self.pipeline.run(EMPTY_QUERY)
        model.assert_exhausted()

        (refused,) = model.requests[1].tool_results()
        self.assertIn("去掉任何一个条件都还是 0 行：不是哪一个条件单独筛空的", refused["content"])
        self.assertIn("去掉任何一个条件都还是 0 行", self.assert_flagged(result, "empty_result")["detail"])

    def test_or_groups_keep_their_parentheses(self):
        sql = (
            "SELECT po_no FROM purchase_order "
            "WHERE (po_status = 'shipped' OR po_status = 'lost') AND supplier_id = 'SUP-01' AND po_amt > 0"
        )
        model = self.script(final(sql), resubmit())
        result = self.pipeline.run(EMPTY_QUERY)
        model.assert_exhausted()

        self.assertEqual(self.probe_sqls(result), [
            "SELECT COUNT(*) AS probe_count FROM purchase_order WHERE supplier_id = 'SUP-01' AND po_amt > 0",
            (
                "SELECT COUNT(*) AS probe_count FROM purchase_order "
                "WHERE (po_status = 'shipped' OR po_status = 'lost') AND po_amt > 0"
            ),
            (
                "SELECT COUNT(*) AS probe_count FROM purchase_order "
                "WHERE (po_status = 'shipped' OR po_status = 'lost') AND supplier_id = 'SUP-01'"
            ),
        ])
        (ran,) = self.entries(result, "run_sql")
        self.assertEqual([probe["count"] for probe in ran["probe"]], [6, 0, 0])
        self.assertEqual(ran["probe"][0]["dropped"], "(po_status = 'shipped' OR po_status = 'lost')")


class FanoutProbeTest(_ChecksCase):
    def test_the_probe_compares_rows_with_distinct_keys(self):
        model = self.script(final(FANOUT_SQL), resubmit())
        result = self.pipeline.run(FANOUT_QUERY)
        model.assert_exhausted()

        (ran,) = self.entries(result, "run_sql")
        self.assertEqual(
            ran["probe"], [{"fanout": [{"table": "supplier", "key": "supplier_id", "rows": 12, "distinct": 5}]}]
        )
        self.assertEqual(self.probe_sqls(result), [(
            "SELECT COUNT(s.supplier_id) AS probe_rows_1, COUNT(DISTINCT s.supplier_id) AS probe_keys_1 "
            "FROM supplier AS s JOIN purchase_order AS p ON s.supplier_id = p.supplier_id"
        )])

    def test_a_sum_over_rows_that_are_not_repeated_is_delivered(self):
        sql = (
            "SELECT SUM(p.po_amt) AS total FROM purchase_order p "
            "JOIN supplier s ON p.supplier_id = s.supplier_id WHERE s.category = '五金'"
        )
        model = self.script(final(sql))
        result = self.pipeline.run("查询五金类供应商的采购总金额")
        model.assert_exhausted()

        (ran,) = self.entries(result, "run_sql")
        self.assertEqual((ran["submit"], ran.get("refusal")), ("accepted", None))
        self.assertEqual(
            ran["probe"], [{"fanout": [{"table": "purchase_order", "key": "po_no", "rows": 3, "distinct": 3}]}]
        )
        self.assertNotIn("cardinality_deviation", [finding["anomaly"] for finding in answer_findings(result)])

    def test_nothing_to_probe(self):
        cases = {
            "没有 JOIN": ("查询供应商的平均准时率", "SELECT AVG(on_time_rate) AS avg_rate FROM supplier"),
            "不是 SUM / AVG": (
                "查询每个供应商的采购单数量",
                (
                    "SELECT s.supplier_name, COUNT(p.po_no) AS po_count FROM supplier s "
                    "JOIN purchase_order p ON s.supplier_id = p.supplier_id GROUP BY s.supplier_name"
                ),
            ),
            "按这张表的主键分组求平均": (
                "查询每个有采购单的供应商的平均准时率",
                (
                    "SELECT s.supplier_id, AVG(s.on_time_rate) AS avg_rate FROM supplier s "
                    "JOIN purchase_order p ON s.supplier_id = p.supplier_id GROUP BY s.supplier_id"
                ),
            ),
        }
        for label, (query, sql) in cases.items():
            with self.subTest(label):
                model = self.script(final(sql))
                result = self.pipeline.run(query)
                model.assert_exhausted()
                (ran,) = self.entries(result, "run_sql")
                self.assertEqual(ran["submit"], "accepted")
                self.assertNotIn("probe", ran)
                self.assertEqual((result.loop["probe_runs"], self.probe_sqls(result)), (0, []))

    def test_without_a_known_primary_key_nothing_is_probed(self):
        model = self.script(final(FANOUT_SQL))
        loop = self.pipeline.agent_loop
        run = loop.run

        def without_keys(query, prepared, **kwargs):
            graph = prepared.retrieval_result.schema_graphs["erp_db"]
            (supplier,) = [table for name, table in graph.tables.items() if name.lower() == "supplier"]
            with mock.patch.object(supplier, "primary_keys", []):
                return run(query, prepared, **kwargs)

        with mock.patch.object(loop, "run", side_effect=without_keys):
            result = self.pipeline.run(FANOUT_QUERY)
        model.assert_exhausted()

        (ran,) = self.entries(result, "run_sql")
        self.assertEqual(ran["submit"], "accepted")
        self.assertNotIn("probe", ran)
        self.assertEqual(result.loop["probe_runs"], 0)


class ProbeDegradationTest(_ChecksCase):
    """探查次数用完、时间不够、探查出错、SQL 解析不了：当成没探。空结果照样退回，只是不带探查结果；扇出不判。"""

    def test_an_empty_answer_is_refused_even_when_the_probes_run_out(self):
        model = self.script(final(EMPTY_SQL), resubmit(), budget=LoopBudget(max_probe_runs=1))
        result = self.pipeline.run(EMPTY_QUERY)
        model.assert_exhausted()

        (ran,) = self.entries(result, "run_sql")
        self.assertEqual(ran["probe"], [
            {"dropped": "po_status = 'shipped'", "count": 6},
            {"dropped": "supplier_id = 'SUP-01'", "skipped": "budget"},
        ])
        self.assertEqual((ran["refusal"], result.loop["probe_runs"]), (CHECK_EMPTY, 1))
        (refused,) = model.requests[1].tool_results()
        self.assertIn("WHERE 里有 2 个条件，没有都探到（探查次数用完了）", refused["content"])
        self.assertEqual(len(self.probe_sqls(result)), 1, "没跑的探查不进审计")

    def test_the_probe_budget_is_for_the_whole_query(self):
        changed = EMPTY_SQL.replace("'shipped'", "'Shipped'")
        model = self.script(
            final(EMPTY_SQL), final(changed), resubmit("r2"), budget=LoopBudget(max_probe_runs=2)
        )
        result = self.pipeline.run(EMPTY_QUERY)
        model.assert_exhausted()

        first, second = self.entries(result, "run_sql")
        self.assertEqual([probe.get("count") for probe in first["probe"]], [6, 0])
        self.assertEqual(second["probe"], [{"dropped": "po_status = 'Shipped'", "skipped": "budget"}])
        self.assertEqual(second["refusal"], CHECK_EMPTY, "没探成照样退回")
        (refused,) = model.requests[2].tool_results()
        self.assertIn("没有都探到（探查次数用完了）", refused["content"])
        self.assertNotIn("是这个条件把结果筛空的", refused["content"])
        self.assertEqual(result.loop["probe_runs"], 2)

    def test_fanout_is_not_judged_without_a_probe(self):
        model = self.script(final(FANOUT_SQL), budget=LoopBudget(max_probe_runs=0))
        result = self.pipeline.run(FANOUT_QUERY)
        model.assert_exhausted()

        (ran,) = self.entries(result, "run_sql")
        self.assertEqual(ran["submit"], "accepted")
        self.assertEqual(ran["probe"], [{"fanout": [{"table": "supplier", "key": "supplier_id"}], "skipped": "budget"}])
        self.assertEqual(answer_findings(result), [])

    def test_no_probes_when_time_is_short(self):
        run = RunContext(run_id="probe-time")
        budget = LoopBudget()

        def running_late(_request):
            # 剩余时间掉到 reserve_s 的一半以下：这次交付不探查；下一轮剩余时间不到 reserve_s，是收尾轮
            run.deadline = time.monotonic() + budget.reserve_s * 0.4
            return final(EMPTY_SQL)

        model = self.script(running_late, resubmit(), budget=budget)
        with use_run(run):
            result = self.pipeline.run(EMPTY_QUERY)
        model.assert_exhausted()

        (ran,) = self.entries(result, "run_sql")
        self.assertEqual(ran["probe"], [{"dropped": "po_status = 'shipped'", "skipped": "time"}])
        self.assertEqual((ran["refusal"], result.loop["probe_runs"]), (CHECK_EMPTY, 0))
        self.assertIn("没有都探到（剩余时间不够）", model.requests[1].tool_results()[0]["content"])
        self.assertEqual(result.loop["stop"], "forced_submit")
        self.assert_flagged(result, "empty_result")

    def test_a_failing_probe_counts_as_not_probed(self):
        execute = self.pipeline._execute_with_access_check

        def failing_probes(*args, **kwargs):
            if "probe_" in str(kwargs.get("sql", "")):
                raise RuntimeError("探查的连接断了")
            return execute(*args, **kwargs)

        for label, query, sql in (("空结果", EMPTY_QUERY, EMPTY_SQL), ("扇出", FANOUT_QUERY, FANOUT_SQL)):
            with self.subTest(label):
                steps = [final(sql), resubmit()] if sql == EMPTY_SQL else [final(sql)]
                model = self.script(*steps)
                with mock.patch.object(self.pipeline, "_execute_with_access_check", side_effect=failing_probes):
                    result = self.pipeline.run(query)
                model.assert_exhausted()

                (ran,) = self.entries(result, "run_sql")
                errors = [probe.get("error") for probe in ran["probe"]]
                self.assertTrue(errors and all(error == "RuntimeError: 探查的连接断了" for error in errors), ran)
                self.assertEqual(len(self.probe_sqls(result)), len(errors), "执行到一半出错的探查也进审计")
                if sql == EMPTY_SQL:
                    self.assertEqual(ran["refusal"], CHECK_EMPTY)
                    self.assertIn("2 次探查出错", model.requests[1].tool_results()[0]["content"])
                    self.assertNotIn("交付前探查", self.assert_flagged(result, "empty_result")["detail"])
                else:
                    self.assertEqual(ran["submit"], "accepted", "扇出没探成就不判，不据此退回")

    def test_sql_the_parser_cannot_read_is_not_probed(self):
        parser = mock.Mock()
        parser.parse.side_effect = sqlglot.errors.ParseError("看不懂")
        for label, query, sql in (("空结果", EMPTY_QUERY, EMPTY_SQL), ("扇出", FANOUT_QUERY, FANOUT_SQL)):
            with self.subTest(label):
                steps = [final(sql), resubmit()] if sql == EMPTY_SQL else [final(sql)]
                model = self.script(*steps)
                with mock.patch("ai_sql_agent.pipeline.delivery_checks.sqlglot", parser):
                    result = self.pipeline.run(query)
                model.assert_exhausted()

                (ran,) = self.entries(result, "run_sql")
                self.assertNotIn("probe", ran)
                self.assertEqual(result.loop["probe_runs"], 0)
                if sql == EMPTY_SQL:
                    self.assertEqual(ran["refusal"], CHECK_EMPTY)
                    self.assertIn("这条 SQL 的结构探查不了", model.requests[1].tool_results()[0]["content"])
                else:
                    self.assertEqual(ran["submit"], "accepted")

    def test_structures_the_probe_cannot_rewrite(self):
        cases = {
            "WITH": "WITH o AS (SELECT po_no, po_status FROM purchase_order) SELECT po_no FROM o "
                    "WHERE po_status = 'shipped'",
            "UNION": "SELECT po_no FROM purchase_order WHERE po_status = 'shipped' "
                     "UNION SELECT po_no FROM purchase_order WHERE po_status = 'lost'",
            "FROM 里的子查询": "SELECT po_no FROM (SELECT po_no, po_status FROM purchase_order) o "
                          "WHERE po_status = 'shipped'",
        }
        for label, sql in cases.items():
            with self.subTest(label):
                model = self.script(final(sql), resubmit())
                result = self.pipeline.run(EMPTY_QUERY)
                model.assert_exhausted()
                (ran,) = self.entries(result, "run_sql")
                self.assertEqual(ran["refusal"], CHECK_EMPTY)
                self.assertNotIn("probe", ran)
                self.assertIn("这条 SQL 的结构探查不了", model.requests[1].tool_results()[0]["content"])
                self.assert_flagged(result, "empty_result")


class FinishingRoundTest(_ChecksCase):
    def test_the_finishing_round_never_refuses(self):
        model = self.script(
            reply(call("run_sql", database="erp_db", sql=EMPTY_SQL, purpose="答案")),
            resubmit(),
            budget=LoopBudget(max_turns=2),
        )
        result = self.pipeline.run(EMPTY_QUERY)
        model.assert_exhausted()

        self.assertEqual(model.requests[1].forced_tool, "submit", "第二轮是收尾轮")
        (accepted,) = self.entries(result, "submit")
        self.assertEqual((accepted["outcome"], accepted["flagged"]), ("accepted", [CHECK_EMPTY]))
        self.assertEqual([probe["count"] for probe in accepted["probe"]], [6, 0], "检查照跑")
        self.assertEqual(result.loop["stop"], "forced_submit")
        self.assertEqual(result.loop["refusals"], dict.fromkeys(CHECK_NAMES, 0))
        finding = self.assert_flagged(result, "empty_result")
        self.assertIn("交付前探查：去掉 po_status = 'shipped' 有 6 行", finding["detail"])


class ProbeBookkeepingTest(_ChecksCase):
    def test_probes_are_audited_but_are_neither_handles_nor_sql_runs(self):
        model = self.script(final(EMPTY_SQL), resubmit())
        result = self.pipeline.run(EMPTY_QUERY)
        model.assert_exhausted()

        self.assertEqual((result.loop["sql_runs"], result.loop["probe_runs"]), (1, 2))
        self.assertEqual([item.get("kind") for item in result.explored_sqls], [SQL_KIND_PROBE] * 2)
        audit = summary_of(result).audit_sqls
        self.assertEqual([item["kind"] for item in audit], ["answer", "probe", "probe"])
        self.assertEqual(_parse_steps([], audit), [("erp_db", EMPTY_SQL)], "重放只用答案步骤，探查不算")

    def test_probes_never_count_against_the_sql_budget(self):
        changed = EMPTY_SQL.replace("'shipped'", "'Shipped'")
        model = self.script(final(EMPTY_SQL), final(changed), resubmit("r2"), budget=LoopBudget(max_sql_runs=3))
        result = self.pipeline.run(EMPTY_QUERY)
        model.assert_exhausted()

        self.assertEqual((result.loop["sql_runs"], result.loop["probe_runs"]), (2, 4))
        self.assertEqual(result.loop["stop"], "submitted", "4 次探查没把 3 次的 run_sql 用完，第三轮不是收尾轮")
        self.assertEqual(model.requests[2].forced_tool, "")

    def test_each_probe_is_an_internal_stage(self):
        seen = []
        self.script(final(EMPTY_SQL), resubmit())
        with use_stage_sink(lambda name, fields: seen.append((name, fields.get("step"), fields.get("check")))):
            self.pipeline.run(EMPTY_QUERY)
        self.assertEqual([entry for entry in seen if entry[0] == PROBE_STAGE], [(PROBE_STAGE, 1, CHECK_EMPTY)] * 2)
        self.assertNotIn(PROBE_STAGE, _STAGE_MAP, "内部 stage，A2A 上不发（同 schema_search）")

    def test_probes_stay_probes_when_the_model_fails_mid_loop(self):
        model = self.script(
            final(EMPTY_SQL),
            ModelServerError("upstream 503", component="agent_loop", model="scripted", status_code=503),
        )
        with mock.patch.object(self.pipeline, "_degrade", wraps=self.pipeline._degrade) as degrade:
            result = self.pipeline.run(EMPTY_QUERY)
        model.assert_exhausted()

        self.assertEqual(degrade.call_args.kwargs["failed_stage"], "agent_loop")
        self.assertEqual((result.degraded, result.loop["stop"]), (True, "model_unavailable"))
        self.assertEqual([item.get("kind") for item in result.explored_sqls], [None, SQL_KIND_PROBE, SQL_KIND_PROBE])
        self.assertEqual([item["kind"] for item in summary_of(result).audit_sqls], ["explore", "probe", "probe"])
        self.assertEqual((result.loop["refusals"][CHECK_EMPTY], result.loop["probe_runs"]), (1, 2))

    def test_probes_stay_probes_when_the_model_fails_after_delivery(self):
        model = self.script(final(EMPTY_SQL), resubmit())
        error = ModelServerError("upstream 503", component="semantic_check", model="scripted", status_code=503)
        with mock.patch.object(self.pipeline.result_validator, "validate", side_effect=error):
            result = self.pipeline.run(EMPTY_QUERY)
        model.assert_exhausted()

        self.assertEqual((result.degraded, result.step_logs), (True, []))
        self.assertEqual(result.loop["stop"], "model_unavailable")
        self.assertEqual([item["kind"] for item in summary_of(result).audit_sqls], ["explore", "probe", "probe"])
        self.assertEqual(result.loop["probe_runs"], 2)


class ProbeRewriteTest(unittest.TestCase):
    """探查按方言改写：演示库都是 SQLite，这里守住 Postgres 和 MySQL 的写法（引号原样，去掉的子句都去掉）。"""

    @staticmethod
    def counting(sql: str, dialect: str) -> Optional[str]:
        statement = _Statement.parse(sql, dialect)
        if statement.select is None:
            return None
        return _render(_counting(statement.select, [exp.alias_(exp.Count(this=exp.Star()), "n")]), statement.read)

    def test_postgres(self):
        sql = 'SELECT DISTINCT "PoNo" FROM "PurchaseOrder" WHERE "Status" = \'x\' ORDER BY 1 LIMIT 5 OFFSET 2'
        expected = 'SELECT COUNT(*) AS n FROM "PurchaseOrder" WHERE "Status" = \'x\''
        self.assertEqual(self.counting(sql, "postgres"), expected)

    def test_mysql(self):
        sql = "SELECT `po_no` FROM `purchase_order` WHERE `status` = 'x' GROUP BY `po_no` HAVING COUNT(*) > 1 LIMIT 5"
        self.assertEqual(self.counting(sql, "mysql"), "SELECT COUNT(*) AS n FROM `purchase_order` WHERE `status` = 'x'")

    def test_what_is_not_rewritten(self):
        cases = {
            "MySQL 会执行的注释（改写时去掉了注释，探查就和原 SQL 不是一回事）": (
                "mysql", "SELECT /*!40000 SQL_NO_CACHE */ po_no FROM purchase_order WHERE status = 'x'"
            ),
            "不止一条语句": ("postgres", "SELECT a FROM t WHERE x = 1; SELECT 2"),
        }
        for label, (dialect, sql) in cases.items():
            with self.subTest(label):
                self.assertIsNone(self.counting(sql, dialect))


if __name__ == "__main__":
    unittest.main()
