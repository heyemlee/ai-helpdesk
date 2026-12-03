"""
工具循环的可观测和按请求切模式（设计稿 sql-agent-loop.md §5.3、§5.4）的离线测试：内置演示库 +
脚本化假模型，一次真实的模型请求都不发。

- 事件：每次工具调用一条 `loop.tool`（就是轨迹的那一条，补齐控制台要的字段）；每次循环恰好一条
  `loop.finished`，停止原因照实——交付、收尾轮交付、没有答案、模型中途不可用、交付之后才不可用；
  取消不算结束，不报。循环里的 `tool.sql` 带 kind（run_sql / probe），流水线模式的一字不变。
- 指标：每次查询的轮数、停止原因、各项检查的退回次数、探查次数；标签只有停止原因和检查名。
- span：`loop.tool` 记成 span，只带枚举、句柄号和计数，没有 SQL、问题原文和关键词；`loop.finished`
  不是 span（它的数在指标里）。
- 按请求切模式：只有名单里的管理员 Key（控制台）能切；客服的 Key（不是管理员，就算误进了名单）、名单外
  的管理员、匿名（没开鉴权）、A2A 都切不了。并发的循环和流水线请求互不干扰，共用的配置不变；降级的结果
  报实际跑的模式；运行记录的 outcome.mode 是实际跑的模式，`/query` 的响应体不变。

A2A 那一侧（循环模式只发契约里的 stage、artifact 过 schema）在 test_contract_fixtures 的
`LoopModeEmittedStageSetTest`。
"""
from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import unittest
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from unittest import mock

from fakes.scripted_tool_model import ScriptedToolModel, call, reply
from fastapi.testclient import TestClient
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from ai_sql_agent.api.query_mode import can_choose_mode, requested_mode
from ai_sql_agent.api.result_summary import run_outcome, summarize_result
from ai_sql_agent.auth import Principal
from ai_sql_agent.core import get_settings, reload_settings
from ai_sql_agent.core.errors import ModelServerError
from ai_sql_agent.core.metrics import render_metrics
from ai_sql_agent.core.run_context import RunCancelled, RunContext, use_run
from ai_sql_agent.pipeline import Text2SQLPipeline
from ai_sql_agent.pipeline.agent_loop import AgentLoop, AgentLoopModelClient
from ai_sql_agent.pipeline.loop_tools import LoopBudget
from ai_sql_agent.pipeline.objects import PipelineConfig

SUPPLIER_QUERY = "查询准时率低于0.9的供应商名称"
SUPPLIER_SQL = "SELECT supplier_name FROM supplier WHERE on_time_rate < 0.9"
CROSS_QUERY = "查询实际成本超过预算的各个项目的采购总金额"
PROJECT_SQL = "SELECT project_code FROM project WHERE actual_cost > budget_amt"
PO_SQL = (
    "SELECT job_no, SUM(po_amt) AS total_po_amt FROM purchase_order "
    "WHERE job_no IN ({{r1.project_code}}) GROUP BY job_no"
)
EMPTY_QUERY = "查询供应商SUP-01已发货的采购单号"
EMPTY_SQL = "SELECT po_no FROM purchase_order WHERE po_status = 'shipped' AND supplier_id = 'SUP-01'"
"""0 行：演示库的采购单状态里没有 shipped。去掉 po_status 那个条件有 6 行，去掉 supplier_id 那个还是 0 行。"""
FIXED_SQL = "SELECT po_no FROM purchase_order WHERE po_status = 'received' AND supplier_id = 'SUP-01'"
SEARCH_TEXT = "采购单 状态"
EMPTY_PURPOSE = "SUP-01 已发货的采购单"

LOOP_SPAN_KEYS = {
    f"ai_sql.{key}"
    for key in ("tool", "turn", "outcome", "is_error", "kind", "database", "handle", "depends_on", "row_count",
                "truncated", "final", "submit", "refusal", "delivered", "flagged")
}
PIPELINE_TOOL_SQL_KEYS = {"database", "status", "row_count", "truncated", "duration_ms", "sql", "error"}
"""PR6 之前 `tool.sql` 的全部字段：流水线模式一个不多、一个不少。"""

EXPORTER = InMemorySpanExporter()

Event = Tuple[str, str, Optional[int], Dict[str, Any]]


def setUpModule():
    # 全局的 TracerProvider 一个进程只能设一次。别的用例先设过了就往它上面挂导出器（同 test_tracing）
    provider = trace.get_tracer_provider()
    if not isinstance(provider, TracerProvider):
        provider = TracerProvider()
        trace.set_tracer_provider(provider)
    provider.add_span_processor(SimpleSpanProcessor(EXPORTER))


def _offline_only() -> None:
    if get_settings().has_model_credentials:
        raise unittest.SkipTest("配着模型凭证：循环之外的抽词和语义自检会发真实请求，这组只在离线环境跑")


def final(sql: str, database: str = "erp_db", purpose: str = "答案"):
    """一轮：跑这条 SQL，final 交付。"""
    return reply(call("run_sql", database=database, sql=sql, purpose=purpose, final=True))


def refused_then_fixed():
    """查表结构 → final 交付被空结果检查退回（带两次探查）→ 改了状态值再交，交付成功。"""
    return (
        reply(call("search_schema", query=SEARCH_TEXT, database="erp_db")),
        final(EMPTY_SQL, purpose=EMPTY_PURPOSE),
        final(FIXED_SQL, purpose="SUP-01 已收货的采购单（状态按库里的取值写）"),
    )


def run_capturing(pipeline: Text2SQLPipeline, query: str, **kwargs) -> Tuple[Any, List[Event]]:
    """在一个 run 里跑一次查询，收下这次发的全部运行事件 (type, stage, step, attrs)。"""
    events: List[Event] = []
    run = RunContext(
        run_id=uuid.uuid4().hex,
        sink=lambda kind, stage, step, attrs: events.append((kind, stage, step, dict(attrs))),
    )
    with use_run(run):
        result = pipeline.run(query, **kwargs)
    return result, events


def of_type(events: List[Event], kind: str) -> List[Dict[str, Any]]:
    return [attrs for event_type, _stage, _step, attrs in events if event_type == kind]


def finished_of(test: unittest.TestCase, events: List[Event]) -> Dict[str, Any]:
    finished = [event for event in events if event[0] == "loop.finished"]
    test.assertEqual(len(finished), 1, "每次循环恰好一条 loop.finished")
    event_type, stage, step, attrs = finished[0]
    test.assertEqual((stage, step), ("", None), "不在任何阶段里")
    loop_events = [event for event in events if event[0].startswith("loop.")]
    test.assertIs(loop_events[-1], finished[0], "在所有工具调用之后")
    return attrs


def summary_of(result):
    """和 /query、A2A 同一套汇总。"""
    from ai_sql_agent.memory import ConversationMemoryContext, ShortTermContext
    from ai_sql_agent.pipeline import RoutedSqlAgentResult
    from ai_sql_agent.pipeline.routing import RouteDecision, RouteType

    return summarize_result(RoutedSqlAgentResult(
        decision=RouteDecision(route=RouteType.DATABASE_QUERY, confidence=1.0, reason="test"),
        answer="",
        memory_context=ConversationMemoryContext(short_term=ShortTermContext(session_id="s", user_id="u")),
        pipeline_result=result,
    ))


def sample(series: str) -> float:
    """/metrics 里一条序列的当前值（没有就是 0）。series 写到标签为止，如 `ai_sql_loop_runs_total{stop="x"}`。"""
    for line in render_metrics().splitlines():
        if line.startswith(series + " "):
            return float(line.rsplit(" ", 1)[1])
    return 0.0


class _ObservedLoop(unittest.TestCase):
    """
    服务端默认是流水线的一条流水线，循环靠按请求切（`run(mode="loop")`）——§5.3 灰度走的就是这条路。
    每个测试换一个脚本化的模型。
    """

    pipeline: Text2SQLPipeline

    @classmethod
    def setUpClass(cls):
        _offline_only()
        cls.pipeline = Text2SQLPipeline(PipelineConfig())
        cls.addClassCleanup(cls.pipeline.close)

    def script(self, *steps, budget: Optional[LoopBudget] = None) -> ScriptedToolModel:
        model = ScriptedToolModel(list(steps))
        self.pipeline.agent_loop = AgentLoop(
            self.pipeline, budget=budget or LoopBudget(), client=AgentLoopModelClient(transport=model)
        )
        return model

    def loop(self, query: str, *steps, budget: Optional[LoopBudget] = None) -> Tuple[Any, List[Event]]:
        model = self.script(*steps, budget=budget)
        result, events = run_capturing(self.pipeline, query, mode="loop")
        model.assert_exhausted()
        return result, events


class LoopToolEventTest(_ObservedLoop):
    def test_every_tool_call_is_one_loop_tool_event_carrying_its_trajectory_entry(self):
        result, events = self.loop(EMPTY_QUERY, *refused_then_fixed())

        tools = [event for event in events if event[0] == "loop.tool"]
        self.assertEqual(len(tools), 3, "三次工具调用，三条 loop.tool")
        self.assertEqual([(stage, step) for _type, stage, step, _attrs in tools], [("", 1), ("", 2), ("", 3)],
                         "不在任何阶段里（工具调用的阶段先结束），step 是第几轮")
        calls = [entry for entry in result.loop["trajectory"] if entry.get("tool")]
        self.assertEqual(len(calls), len(tools))
        for (_type, _stage, _step, attrs), entry in zip(tools, calls, strict=True):
            self.assertEqual((attrs["call_id"], attrs["tool"], attrs["outcome"]),
                             (entry["call_id"], entry["tool"], entry["outcome"]), "就是轨迹的那一条")
            for key in ("turn", "args", "handle", "depends_on", "refusal", "kind", "is_error", "duration_ms"):
                self.assertIn(key, attrs, f"{attrs['tool']} 缺 {key}")

        search, refused, accepted = (attrs for *_rest, attrs in tools)
        self.assertEqual(search["tool"], "search_schema")
        self.assertEqual(search["args"], {"query": SEARCH_TEXT, "database": "erp_db"})
        self.assertEqual((search["kind"], search["handle"], search["depends_on"], search["refusal"]),
                         (None, None, [], None))
        self.assertNotIn("sql", search)

        # run_sql：SQL 照 tool.sql 的口径放在顶层（模型写的原样），args 里只剩目的、库和 final
        self.assertEqual(refused["sql"], EMPTY_SQL)
        self.assertEqual(refused["args"], {"database": "erp_db", "purpose": EMPTY_PURPOSE, "final": True})
        self.assertEqual((refused["kind"], refused["handle"], refused["row_count"], refused["database"]),
                         ("run_sql", "r1", 0, "erp_db"))
        self.assertEqual((refused["outcome"], refused["submit"], refused["refusal"], refused["is_error"]),
                         ("ok", "refused", "empty_result", True))
        self.assertEqual([sorted(probe) for probe in refused["probe"]], [["count", "dropped"]] * 2)
        self.assertIsInstance(refused["duration_ms"], (int, float))

        self.assertEqual(accepted["sql"], FIXED_SQL)
        self.assertEqual((accepted["kind"], accepted["handle"], accepted["submit"], accepted["delivered"]),
                         ("run_sql", "r2", "accepted", ["r2"]))
        self.assertFalse(accepted["is_error"])

    def test_loop_finished_reports_the_same_numbers_as_the_result(self):
        result, events = self.loop(EMPTY_QUERY, *refused_then_fixed())
        finished = finished_of(self, events)
        self.assertEqual(
            {key: finished[key] for key in ("stop", "turns", "sql_runs", "refused", "probe_runs", "delivered", "answer")},
            {"stop": "submitted", "turns": 3, "sql_runs": 2, "refused": 1, "probe_runs": 2,
             "delivered": ["r2"], "answer": "r2"},
        )
        self.assertEqual(finished["refusals"], {
            "result_truncated": 0, "empty_result": 1, "aggregation_unrequested": 0, "join_fanout": 0,
        })
        self.assertEqual((finished["after_delivery"], finished["error_category"], finished["no_visible_tables"]),
                         (False, None, False))
        self.assertEqual((finished["flagged"], finished["explored"]), ([], len(result.explored_sqls)))
        for key in ("stop", "turns", "sql_runs", "delivered", "refusals", "probe_runs"):
            self.assertEqual(finished[key], result.loop[key], key)

    def test_tool_sql_in_the_loop_says_where_the_sql_came_from(self):
        _result, events = self.loop(EMPTY_QUERY, *refused_then_fixed())
        sqls = [(stage, attrs) for event_type, stage, _step, attrs in events if event_type == "tool.sql"]
        self.assertEqual([(stage, attrs["kind"]) for stage, attrs in sqls], [
            ("execution", "run_sql"),
            ("delivery_probe", "probe"),
            ("delivery_probe", "probe"),
            ("execution", "run_sql"),
        ])
        self.assertEqual(sqls[0][1]["sql"], EMPTY_SQL)
        self.assertEqual(
            [list(attrs)[: len(PIPELINE_TOOL_SQL_KEYS)] for _stage, attrs in sqls],
            [["database", "status", "row_count", "truncated", "duration_ms", "sql", "error"]] * 4,
            "原有的字段和顺序不变，kind 加在最后",
        )

    def test_the_finishing_round_reports_forced_submit(self):
        _result, events = self.loop(
            SUPPLIER_QUERY,
            reply(call("run_sql", database="erp_db", sql=SUPPLIER_SQL, purpose="准时率低于 0.9 的供应商")),
            reply(call("submit", handles=["r1"])),
            budget=LoopBudget(max_turns=2),
        )
        first, submit = of_type(events, "loop.tool")
        self.assertEqual((first["tool"], first["kind"], first["handle"]), ("run_sql", "run_sql", "r1"))
        self.assertEqual((submit["tool"], submit["outcome"], submit["kind"], submit["args"], submit["delivered"]),
                         ("submit", "accepted", None, {"handles": ["r1"]}, ["r1"]))
        finished = finished_of(self, events)
        self.assertEqual((finished["stop"], finished["turns"], finished["delivered"], finished["answer"]),
                         ("forced_submit", 2, ["r1"], "r1"))

    def test_no_answer_is_reported_without_a_tool_event_for_the_ending(self):
        _result, events = self.loop(
            SUPPLIER_QUERY, reply(call("search_schema", query="供应商准时率")), budget=LoopBudget(max_turns=2),
        )
        self.assertEqual(len(of_type(events, "loop.tool")), 1, "只调了一次工具；轨迹里的 no_handles 不是工具调用")
        finished = finished_of(self, events)
        self.assertEqual((finished["stop"], finished["delivered"], finished["answer"], finished["sql_runs"]),
                         ("no_answer", [], None, 0))

    def test_calls_skipped_after_delivery_still_get_an_event_with_what_the_model_asked(self):
        _result, events = self.loop(SUPPLIER_QUERY, reply(
            call("run_sql", database="erp_db", sql=SUPPLIER_SQL, purpose="答案", final=True),
            call("run_sql", database="erp_db", sql="SELECT 1", purpose="多余的一条"),
        ))
        delivered, skipped = of_type(events, "loop.tool")
        self.assertEqual(delivered["submit"], "accepted")
        self.assertEqual((skipped["outcome"], skipped["kind"], skipped["sql"], skipped["args"]),
                         ("skipped", None, "SELECT 1", {"database": "erp_db", "purpose": "多余的一条"}))
        self.assertEqual(finished_of(self, events)["delivered"], ["r1"])

    def test_model_unavailable_mid_loop_reports_the_real_stop(self):
        error = ModelServerError("upstream 503", component="agent_loop", model="scripted", status_code=503)
        result, events = self.loop(
            SUPPLIER_QUERY,
            reply(call("run_sql", database="erp_db", sql=SUPPLIER_SQL, purpose="准时率低于 0.9 的供应商")),
            error,
        )
        self.assertTrue(result.degraded)
        self.assertEqual(len(of_type(events, "loop.tool")), 1)
        finished = finished_of(self, events)
        self.assertEqual(
            (finished["stop"], finished["after_delivery"], finished["delivered"], finished["sql_runs"]),
            ("model_unavailable", False, [], 1),
        )
        self.assertEqual(finished["error_category"], error.category)
        self.assertEqual(finished["turns"], result.loop["turns"])

    def test_model_failing_after_delivery_reports_model_unavailable_once(self):
        model = self.script(
            reply(call("run_sql", database="pm_db", sql=PROJECT_SQL, purpose="超预算的项目")),
            reply(call("run_sql", database="erp_db", sql=PO_SQL, purpose="这些项目的采购总额", final=True)),
        )
        error = ModelServerError("upstream 503", component="semantic_check", model="scripted", status_code=503)
        with mock.patch.object(self.pipeline.result_validator, "validate", side_effect=error):
            result, events = run_capturing(self.pipeline, CROSS_QUERY, mode="loop")
        model.assert_exhausted()

        self.assertTrue(result.degraded)
        # 当时交付是被接受了的：工具调用照实记；结局是交付之后模型不可用，只报这一次
        self.assertEqual(of_type(events, "loop.tool")[-1]["submit"], "accepted")
        finished = finished_of(self, events)
        self.assertEqual(
            (finished["stop"], finished["after_delivery"], finished["delivered"], finished["error_category"]),
            ("model_unavailable", True, [], error.category),
        )

    def test_a_cancelled_loop_does_not_report_an_ending(self):
        events: List[Event] = []
        run = RunContext(run_id="obs-cancel",
                         sink=lambda kind, stage, step, attrs: events.append((kind, stage, step, dict(attrs))))

        def cancel_then_answer(_request):
            run.token.cancel("api")
            return final(SUPPLIER_SQL)

        self.script(cancel_then_answer)
        runs_before = sample("ai_sql_loop_turns_count")
        with use_run(run), self.assertRaises(RunCancelled):
            self.pipeline.run(SUPPLIER_QUERY, mode="loop")
        self.assertEqual(of_type(events, "loop.finished"), [], "取消不算循环结束")
        self.assertEqual(sample("ai_sql_loop_turns_count"), runs_before, "也不计指标")


class PipelineModeUnchangedTest(_ObservedLoop):
    def test_pipeline_mode_emits_no_loop_events_and_the_same_tool_sql(self):
        model = self.script()
        result, events = run_capturing(self.pipeline, SUPPLIER_QUERY)
        self.assertEqual(model.requests, [])
        self.assertEqual(result.mode, "pipeline")
        self.assertEqual([event for event in events if event[0].startswith("loop.")], [])
        sqls = of_type(events, "tool.sql")
        self.assertTrue(sqls)
        for attrs in sqls:
            self.assertEqual(list(attrs), ["database", "status", "row_count", "truncated", "duration_ms", "sql",
                                           "error"])

    def test_pipeline_mode_on_a_loop_server_never_builds_the_loop(self):
        _offline_only()
        pipeline = Text2SQLPipeline(PipelineConfig(mode="loop"))
        self.addCleanup(pipeline.close)
        result, events = run_capturing(pipeline, SUPPLIER_QUERY, mode="pipeline")
        self.assertEqual(result.mode, "pipeline")
        self.assertIsNone(pipeline._agent_loop, "这一问用流水线：循环不建，熔断表里不多出 agent_loop")
        self.assertEqual(pipeline.config.mode, "loop", "共用的配置不变")
        self.assertEqual([event for event in events if event[0].startswith("loop.")], [])

    def test_an_unknown_mode_is_refused(self):
        with self.assertRaises(ValueError):
            self.pipeline.run(SUPPLIER_QUERY, mode="turbo")


class LoopMetricsTest(_ObservedLoop):
    SERIES = (
        "ai_sql_loop_turns_count",
        "ai_sql_loop_turns_sum",
        'ai_sql_loop_turns_bucket{le="3"}',
        'ai_sql_loop_turns_bucket{le="2"}',
        'ai_sql_loop_runs_total{stop="submitted"}',
        'ai_sql_loop_refusals_total{check="empty_result"}',
        'ai_sql_loop_refusals_total{check="join_fanout"}',
        "ai_sql_loop_probes_total",
    )

    def test_one_loop_counts_its_turns_stop_refusals_and_probes(self):
        before = {series: sample(series) for series in self.SERIES}
        self.loop(EMPTY_QUERY, *refused_then_fixed())
        delta = {series: sample(series) - before[series] for series in self.SERIES}
        self.assertEqual(delta, {
            "ai_sql_loop_turns_count": 1,
            "ai_sql_loop_turns_sum": 3,
            'ai_sql_loop_turns_bucket{le="3"}': 1,
            'ai_sql_loop_turns_bucket{le="2"}': 0,
            'ai_sql_loop_runs_total{stop="submitted"}': 1,
            'ai_sql_loop_refusals_total{check="empty_result"}': 1,
            'ai_sql_loop_refusals_total{check="join_fanout"}': 0,
            "ai_sql_loop_probes_total": 2,
        })

    def test_a_degraded_loop_counts_under_its_stop(self):
        before = sample('ai_sql_loop_runs_total{stop="model_unavailable"}')
        self.loop(SUPPLIER_QUERY, ModelServerError("upstream 503", component="agent_loop", model="scripted",
                                                   status_code=503))
        self.assertEqual(sample('ai_sql_loop_runs_total{stop="model_unavailable"}') - before, 1)

    def test_labels_are_only_stop_reasons_and_check_names(self):
        self.loop(EMPTY_QUERY, *refused_then_fixed())
        lines = [line for line in render_metrics().splitlines() if line.startswith("ai_sql_loop_")]
        self.assertTrue(lines)
        for line in lines:
            self.assertLessEqual(set(re.findall(r'(\w+)="', line)), {"stop", "check", "le"}, line)
            for raw in (EMPTY_SQL, EMPTY_QUERY, "SUP-01", "console", "r1"):
                self.assertNotIn(raw, line)


class LoopSpanTest(_ObservedLoop):
    def test_loop_tool_spans_carry_only_enums_handles_and_counts(self):
        EXPORTER.clear()
        self.loop(EMPTY_QUERY, *refused_then_fixed())
        spans = EXPORTER.get_finished_spans()

        loop_spans = [span for span in spans if span.name == "loop.tool"]
        self.assertEqual([span.attributes["ai_sql.tool"] for span in loop_spans],
                         ["search_schema", "run_sql", "run_sql"])
        for span in loop_spans:
            self.assertLessEqual(set(span.attributes), LOOP_SPAN_KEYS)
        refused = loop_spans[1].attributes
        self.assertEqual((refused["ai_sql.submit"], refused["ai_sql.refusal"], refused["ai_sql.handle"]),
                         ("refused", "empty_result", "r1"))

        sql_spans = [span for span in spans if span.name == "sql.execute"]
        self.assertEqual([span.attributes.get("ai_sql.kind") for span in sql_spans],
                         ["run_sql", "probe", "probe", "run_sql"])
        self.assertFalse([span for span in spans if span.name == "loop.finished"], "loop.finished 的数在指标里")

        # 原文一个字都不进 span：SQL、问题、模型写的目的、查表结构的查询词、探查去掉的条件
        raw = (EMPTY_SQL, FIXED_SQL, EMPTY_QUERY, EMPTY_PURPOSE, SEARCH_TEXT, "po_status = 'shipped'", "SUP-01")
        for span in loop_spans + sql_spans:
            dumped = json.dumps(dict(span.attributes), ensure_ascii=False)
            for text in raw:
                self.assertNotIn(text, dumped, span.name)


class RequestModeTest(_ObservedLoop):
    def test_a_loop_and_a_pipeline_request_at_the_same_time_do_not_mix(self):
        """
        两个请求共用一条流水线，同时在跑：循环那个停在模型调用里，流水线那个停在规划前，碰头之后各自跑完。
        各报各的模式、各发各的事件，共用的配置不变。
        """
        meet = threading.Barrier(2, timeout=30)

        def loop_turn(_request):
            meet.wait()
            return final(SUPPLIER_SQL)

        model = self.script(loop_turn)
        plan = self.pipeline._plan

        def plan_after_meeting(prepared):
            meet.wait()
            return plan(prepared)

        outcomes: Dict[str, Any] = {}

        def ask(name: str, **kwargs) -> None:
            try:
                outcomes[name] = run_capturing(self.pipeline, SUPPLIER_QUERY, **kwargs)
            except BaseException as exc:  # noqa: BLE001 - 线程里的异常带回主线程断言
                outcomes[name] = exc

        with mock.patch.object(self.pipeline, "_plan", side_effect=plan_after_meeting):
            threads = [
                threading.Thread(target=ask, args=("loop",), kwargs={"mode": "loop"}),
                threading.Thread(target=ask, args=("pipeline",)),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=60)
        model.assert_exhausted()

        for name in ("loop", "pipeline"):
            self.assertIsInstance(outcomes.get(name), tuple, f"{name}: {outcomes.get(name)!r}")
        (loop_result, loop_events), (pipeline_result, pipeline_events) = outcomes["loop"], outcomes["pipeline"]
        self.assertEqual((loop_result.mode, pipeline_result.mode), ("loop", "pipeline"))
        self.assertEqual(self.pipeline.config.mode, "pipeline", "按请求切不改共用的配置")
        self.assertTrue(loop_result.step_logs[0].execution_result["success"])
        self.assertTrue(pipeline_result.step_logs[0].execution_result["success"])
        self.assertEqual(finished_of(self, loop_events)["stop"], "submitted")
        self.assertEqual([event for event in pipeline_events if event[0].startswith("loop.")], [])
        self.assertTrue(all("kind" not in attrs for attrs in of_type(pipeline_events, "tool.sql")))
        self.assertEqual({attrs["kind"] for attrs in of_type(loop_events, "tool.sql")}, {"run_sql"})

    def test_a_degraded_result_reports_the_mode_that_ran(self):
        self.script(ModelServerError("upstream 503", component="agent_loop", model="scripted", status_code=503))
        result, _events = run_capturing(self.pipeline, SUPPLIER_QUERY, mode="loop")
        self.assertTrue(result.degraded)
        self.assertEqual(result.mode, "loop")
        summary = summary_of(result)
        self.assertEqual((summary.mode, run_outcome(summary)["mode"]), ("loop", "loop"))
        self.assertNotIn("mode", summary.data_part(), "数据部分是契约面，不加字段")

    def test_the_run_outcome_says_pipeline_for_a_pipeline_result(self):
        result, _events = run_capturing(self.pipeline, SUPPLIER_QUERY)
        self.assertEqual(run_outcome(summary_of(result))["mode"], "pipeline")


class ModeRuleTest(unittest.TestCase):
    """谁能按请求切模式（`api.query_mode`）：三项都满足才认——在名单里、是管理员、不是匿名。"""

    CONSOLE = Principal(caller="console", user_id="console", is_admin=True)
    HELPDESK = Principal(caller="ai-helpdesk", user_id="ai-helpdesk", can_impersonate=True)

    def callers(self, value: str):
        return mock.patch.object(get_settings(), "agent_mode_callers", value)

    def test_nobody_can_switch_by_default(self):
        with self.callers(""):
            self.assertFalse(can_choose_mode(self.CONSOLE))
            self.assertIsNone(requested_mode(self.CONSOLE, "loop"))

    def test_a_listed_admin_can_switch_and_no_mode_means_the_server_default(self):
        with self.callers(" console , ops "):
            self.assertTrue(can_choose_mode(self.CONSOLE))
            self.assertEqual(requested_mode(self.CONSOLE, "loop"), "loop")
            self.assertEqual(requested_mode(self.CONSOLE, "pipeline"), "pipeline")
            self.assertIsNone(requested_mode(self.CONSOLE, None))

    def test_the_helpdesk_key_cannot_switch_even_if_listed(self):
        with self.callers("console,ai-helpdesk"):
            self.assertFalse(can_choose_mode(self.HELPDESK))
            with self.assertLogs("ai_sql.api.query_mode", level="WARNING") as logs:
                self.assertIsNone(requested_mode(self.HELPDESK, "loop"))
        self.assertIn("api.mode_ignored", "\n".join(logs.output))

    def test_anonymous_cannot_switch_even_though_it_is_an_admin(self):
        anonymous = Principal.anonymous_principal()
        self.assertTrue(anonymous.is_admin)
        with self.callers("anonymous,console"):
            self.assertFalse(can_choose_mode(anonymous))
            self.assertIsNone(requested_mode(anonymous, "loop"))


class _ModeApiCase(unittest.TestCase):
    """起整个 app（演示库 + Mock 模型），循环的模型换成脚本化假模型。"""

    ENV: Dict[str, str] = {}
    KEYS: Optional[Dict[str, Any]] = None

    @classmethod
    def setUpClass(cls):
        _offline_only()
        cls.tmpdir = tempfile.TemporaryDirectory()
        tmp = Path(cls.tmpdir.name)
        env = {
            "AI_SQL_AUDIT_DB_PATH": str(tmp / "audit.db"),
            "AI_SQL_MEMORY_DB_PATH": str(tmp / "memory.db"),
            "AI_SQL_RUNS_DB_PATH": str(tmp / "runs.db"),
            # 空串 = 用内置演示库；显式写出来，本机 .env 里钉的目录就不会漏进来
            "AI_SQL_SEMANTIC_DIR": "",
            "AI_SQL_AGENT_MODE": "pipeline",
            **cls.ENV,
        }
        if cls.KEYS is not None:
            (tmp / "keys.json").write_text(json.dumps(cls.KEYS), encoding="utf-8")
            env["AI_SQL_API_KEYS_FILE"] = str(tmp / "keys.json")
        cls._saved = {key: os.environ.get(key) for key in env}
        os.environ.update(env)
        reload_settings()

        from ai_sql_agent.api.app import app

        cls.client_ctx = TestClient(app)
        cls.client = cls.client_ctx.__enter__()
        cls.pipeline = app.state.pipeline

    @classmethod
    def tearDownClass(cls):
        cls.client_ctx.__exit__(None, None, None)
        for key, value in cls._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        reload_settings()
        cls.tmpdir.cleanup()

    def script(self, *steps) -> ScriptedToolModel:
        model = ScriptedToolModel(list(steps))
        self.pipeline.agent_loop = AgentLoop(self.pipeline, client=AgentLoopModelClient(transport=model))
        return model

    def ask(self, user_id: str, headers: Dict[str, str], mode: Optional[str] = None):
        body: Dict[str, Any] = {"query": SUPPLIER_QUERY, "user_id": user_id, "session_id": f"s-{uuid.uuid4().hex[:8]}"}
        if mode is not None:
            body["mode"] = mode
        return self.client.post("/query", json=body, headers=headers)

    def run_of(self, run_id: str, headers: Dict[str, str]) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
        record = self.client.get(f"/runs/{run_id}", headers=headers)
        self.assertEqual(record.status_code, 200, record.text)
        events = self.client.get(f"/runs/{run_id}/events", headers=headers)
        self.assertEqual(events.status_code, 200, events.text)
        return record.json(), events.json()["events"]


CONSOLE = {"X-API-Key": "console-key"}
HELPDESK = {"X-API-Key": "helpdesk-key"}
OPS = {"X-API-Key": "ops-key"}


class QueryModeApiTest(_ModeApiCase):
    KEYS = {
        "keys": [
            {"key": "console-key", "caller": "console", "user_id": "console", "roles": ["all"], "is_admin": True},
            # 客服的委派：不是管理员。名单里也写上它——误加进名单也切不了
            {"key": "helpdesk-key", "caller": "ai-helpdesk", "user_id": "ai-helpdesk", "roles": ["all"],
             "can_impersonate": True},
            {"key": "ops-key", "caller": "ops", "user_id": "ops", "roles": ["all"], "is_admin": True},
        ],
        "policies": {"all": {"allow_tables": ["*"]}},
    }
    ENV = {"AI_SQL_AUTH_MODE": "api_key", "AI_SQL_AGENT_MODE_CALLERS": "console,ai-helpdesk"}

    def test_the_console_switches_to_the_loop_and_the_run_record_says_so(self):
        model = self.script(final(SUPPLIER_SQL))
        response = self.ask("console", CONSOLE, mode="loop")
        self.assertEqual(response.status_code, 200, response.text)
        model.assert_exhausted()
        self.assertNotIn("mode", response.json(), "/query 的响应体是契约面，不加字段")

        record, events = self.run_of(response.headers["X-Run-Id"], CONSOLE)
        self.assertEqual(record["outcome"]["mode"], "loop")
        types = [event["type"] for event in events]
        self.assertEqual(types.count("loop.tool"), 1)
        self.assertEqual(types.count("loop.finished"), 1)
        self.assertEqual(self.pipeline.config.mode, "pipeline", "按请求切不改共用的配置")

    def test_without_mode_the_console_gets_the_server_default(self):
        model = self.script()
        response = self.ask("console", CONSOLE)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(model.requests, [])
        record, events = self.run_of(response.headers["X-Run-Id"], CONSOLE)
        self.assertEqual(record["outcome"]["mode"], "pipeline")
        self.assertFalse([event for event in events if event["type"].startswith("loop.")])

    def test_the_helpdesk_delegation_cannot_switch(self):
        model = self.script()
        response = self.ask("ai-helpdesk", HELPDESK, mode="loop")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(model.requests, [], "没走循环")
        record, events = self.run_of(response.headers["X-Run-Id"], CONSOLE)
        self.assertEqual(record["outcome"]["mode"], "pipeline")
        self.assertFalse([event for event in events if event["type"].startswith("loop.")])

    def test_an_admin_outside_the_list_cannot_switch(self):
        model = self.script()
        response = self.ask("ops", OPS, mode="loop")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(model.requests, [])
        record, _events = self.run_of(response.headers["X-Run-Id"], OPS)
        self.assertEqual(record["outcome"]["mode"], "pipeline")

    def test_an_unknown_mode_is_a_validation_error(self):
        self.assertEqual(self.ask("console", CONSOLE, mode="turbo").status_code, 422)

    def test_whoami_says_who_can_switch_and_what_the_server_runs(self):
        for headers, expected in ((CONSOLE, True), (HELPDESK, False), (OPS, False)):
            body = self.client.get("/whoami", headers=headers).json()
            self.assertIs(body["identity"]["can_choose_mode"], expected, headers)
            self.assertEqual(body["service"]["agent_mode"], "pipeline")

    def test_a2a_never_reads_a_mode(self):
        model = self.script()
        body = {"jsonrpc": "2.0", "id": "mode-probe", "method": "message/send", "params": {"message": {
            "kind": "message", "role": "user", "messageId": f"m-{uuid.uuid4().hex[:8]}",
            "contextId": f"s-{uuid.uuid4().hex[:8]}", "parts": [{"kind": "text", "text": SUPPLIER_QUERY}],
            "metadata": {"user_id": "console", "mode": "loop"},
        }}}
        response = self.client.post("/a2a", json=body, headers=CONSOLE)
        self.assertEqual(response.status_code, 200, response.text)
        task = response.json()["result"]
        self.assertEqual(model.requests, [], "A2A 入口不看 mode")
        record, events = self.run_of(task["id"], CONSOLE)
        self.assertEqual(record["outcome"]["mode"], "pipeline")
        self.assertFalse([event for event in events if event["type"].startswith("loop.")])


class AnonymousModeApiTest(_ModeApiCase):
    """没开鉴权：每个请求都是匿名管理员。名单里就算写了 anonymous，也不能凭这个切。"""

    ENV = {"AI_SQL_AUTH_MODE": "disabled", "AI_SQL_AGENT_MODE_CALLERS": "anonymous"}

    def test_anonymous_requests_cannot_switch(self):
        model = self.script()
        response = self.ask("someone", {}, mode="loop")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(model.requests, [])
        record, _events = self.run_of(response.headers["X-Run-Id"], {})
        self.assertEqual(record["outcome"]["mode"], "pipeline")
        whoami = self.client.get("/whoami").json()
        self.assertIs(whoami["identity"]["can_choose_mode"], False)


if __name__ == "__main__":
    unittest.main()
