"""
工具循环（设计稿 sql-agent-loop.md §4、§5、§7.3）的离线测试：内置演示库 + 脚本化假模型。

循环的模型换成 `ScriptedToolModel`，一次真实请求都不发。循环之外的环节（抽词、语义自检）没有
模型凭证时走 Mock；配着凭证时它们会发真实请求，所以这几组在那种环境里整组跳过。

交付前检查（§4.6：截断、空结果探查、没要求的聚合、扇出探查、退回一次）在 test_delivery_checks.py。
"""
from __future__ import annotations

import json
import os
import re
import time
import unittest
from pathlib import Path
from typing import Any, ClassVar, Dict, List, Optional
from unittest import mock

from fakes.scripted_tool_model import ScriptedToolModel, broken_call, call, reply
from pydantic import ValidationError

from ai_sql_agent.audit.objects import is_answer_sql
from ai_sql_agent.audit.store import _parse_steps
from ai_sql_agent.auth import DataPolicy
from ai_sql_agent.core import get_settings
from ai_sql_agent.core.errors import ModelServerError
from ai_sql_agent.core.run_context import RunCancelled, RunContext, use_run
from ai_sql_agent.core.settings import SqlAgentSettings
from ai_sql_agent.core.trace import use_stage_sink
from ai_sql_agent.feedback.store import _to_certified
from ai_sql_agent.pipeline import Text2SQLPipeline
from ai_sql_agent.pipeline.agent_loop import (
    LENGTH_PROMPT,
    REMINDER,
    AgentLoop,
    AgentLoopModelClient,
)
from ai_sql_agent.pipeline.loop_tools import (
    SEARCH_MAX_COLUMNS,
    SEARCH_MAX_TABLES,
    LoopBudget,
    scoped_access,
)
from ai_sql_agent.pipeline.objects import PipelineConfig
from ai_sql_agent.retrieval.access import ALLOW_ALL

SUPPLIER_QUERY = "查询准时率低于0.9的供应商名称"
SUPPLIER_SQL = "SELECT supplier_name FROM supplier WHERE on_time_rate < 0.9"
CROSS_QUERY = "查询实际成本超过预算的各个项目的采购总金额"
PROJECT_SQL = "SELECT project_code FROM project WHERE actual_cost > budget_amt"
PO_SQL = (
    "SELECT job_no, SUM(po_amt) AS total_po_amt FROM purchase_order "
    "WHERE job_no IN ({{r1.project_code}}) GROUP BY job_no"
)
STOCK_QUERY = "统计所有物料的在库数量合计"
# 评测 q074 的写法：SQLite 的空值安全等于 `a IS b` 做联接，SQLite 认得、sqlglot 认不出（test_unparseable_sql.py）
STOCK_IS_JOIN_SQL = (
    "SELECT SUM(s.on_hand_qty) AS total_on_hand_qty FROM stock_snapshot AS s "
    "JOIN (SELECT material_code, MAX(snapshot_date) AS latest_date FROM stock_snapshot GROUP BY material_code) AS l "
    "ON s.material_code IS l.material_code AND s.snapshot_date = l.latest_date"
)
STOCK_SQL = STOCK_IS_JOIN_SQL.replace("s.material_code IS l.material_code", "s.material_code = l.material_code")


def answer(sql: str = SUPPLIER_SQL, database: str = "erp_db"):
    """一轮：跑这条 SQL，final 交付。"""
    return reply(call("run_sql", database=database, sql=sql, purpose="答案", final=True))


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


def _offline_only() -> None:
    if get_settings().has_model_credentials:
        raise unittest.SkipTest("配着模型凭证：循环之外的抽词和语义自检会发真实请求，这组只在离线环境跑")


class _LoopCase(unittest.TestCase):
    """共用一条循环模式的流水线；每个测试换一个脚本化的模型。"""

    pipeline: Text2SQLPipeline

    @classmethod
    def setUpClass(cls):
        _offline_only()
        cls.pipeline = Text2SQLPipeline(PipelineConfig(mode="loop"))
        cls.addClassCleanup(cls.pipeline.close)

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


class LoopFlowTest(_LoopCase):
    def test_final_run_sql_delivers_in_one_turn(self):
        model = self.script(answer())
        result = self.pipeline.run(SUPPLIER_QUERY)
        model.assert_exhausted()

        self.assertEqual(result.mode, "loop")
        self.assertEqual(
            (result.loop["stop"], result.loop["turns"], result.loop["sql_runs"], result.loop["delivered"]),
            ("submitted", 1, 1, ["r1"]),
        )
        (log,) = result.step_logs
        self.assertTrue(log.execution_result["success"])
        self.assertGreater(log.execution_result["row_count"], 0)
        self.assertEqual((log.database, log.final_sql), ("erp_db", SUPPLIER_SQL))
        self.assertIn("supplier", log.local_schema)
        self.assertTrue(result.cot_output.startswith("[agent_loop/submitted]"), result.cot_output)

        first = model.requests[0]
        self.assertEqual(first.tool_names, ["search_schema", "run_sql", "submit"])
        self.assertEqual(first.tool_choice, "auto")
        databases = list(self.pipeline.dialects)
        self.assertEqual(first.tools[1].parameters["properties"]["database"]["enum"], databases)
        system, user = first.messages[0]["content"], first.messages[1]["content"]
        for database in databases:
            self.assertIn(f"- {database}", system, "system 里列全部库，不按用户裁剪")
        self.assertIn("用户问题：", user)
        self.assertIn("表名：supplier", user, "预取的结构第一轮就给模型看")

    def test_system_prompt_is_fixed_and_carries_the_output_rules(self):
        """system 不随问题、用户和轮次变（§4.8 的缓存前缀）；输出形状和取值原样输出的规则都在里面。"""
        first = self.script(answer())
        self.pipeline.run(SUPPLIER_QUERY, user_id="u1")
        second = self.script(
            reply(call("run_sql", database="pm_db", sql=PROJECT_SQL, purpose="超预算的项目")),
            reply(call("run_sql", database="erp_db", sql=PO_SQL, purpose="这些项目的采购总额", final=True)),
        )
        self.pipeline.run(CROSS_QUERY, user_id="u2")
        second.assert_exhausted()

        system = first.requests[0].messages[0]["content"]
        self.assertEqual([request.messages[0]["content"] for request in second.requests], [system, system])
        self.assertNotIn("<<", system)
        self.assertNotIn("带上业务编号", system, "这句会让模型多带编号")
        # 12-06 第二轮试跑：这句比流水线严，列表只剩金额，丢了每条记录的单号
        self.assertNotIn("问到哪个字段就只给哪个字段", system)
        for rule in (
            "最多再带一个识别这条记录的编号或名称",
            "只输出这个属性并去重，不加编号",
            "取值原样输出",
            "不要用 CASE 把编码、状态或 1/0 翻成文字",
            "不要用 LEFT JOIN 和 COALESCE",
            "快照编号、流水号这类只在系统内部用的编号，也不拿它们标识记录",
            "问题没问的状态、备注、日期、单位，不把它们当成补充信息带上",
            # 规划规则 12：按明细表分组
            "按明细表里的 X 分组即可，不要以 X 的主表为准",
        ):
            self.assertIn(rule, system)
        # 规划规则 9、11 区分逐条明细和属性取值，看的是输出列，不是问题里有没有「记录」两个字：
        # 有度量的逐条明细带着各自的编号、不去重；只有取值的才去重
        for rule in (
            "「逐条」只是不汇总，不等于不去重，要看输出列",
            "是逐条明细：每条记录各占一行，带上这条记录自己的业务编号，不去重",
            "是属性取值：同一个取值重复出现没有意义，加 DISTINCT 去重",
            "逐条明细输出问到的字段和每条记录自己的业务编号",
        ):
            self.assertIn(rule, system)
        # 规划规则 11：上级记录下的各条明细靠类型、名称区分，这些是明细行的标识，不是取值。
        # 没有度量也不能去重：两条同名的明细是两件东西，合并了就少报一件（PR #51 审查）。
        # 上级用编号或名称点名都算（规则 11 不要求编号）；按条件筛出的一批上级不算，
        # 免得「工时记录中的工人姓名」这类取值题也不去重（q043）
        self.assertIn("问题点名了一条具体的上级记录（给了它的编号或名称，按条件筛出的多条不算）、问它下面的各条明细时",
                      system)
        self.assertIn("也是逐条明细，每条明细各占一行，不去重，名称相同也不合并", system,
                      "两条同名的明细是两件东西，合并了就少报一件")
        # 点名了上级、问的却是它下面有哪些取值时仍是属性取值，要去重（PR #51 第三次审查）；
        # 限定「没有度量」，免得「订了哪些东西、每样几件」这类带数量的明细也被去重
        self.assertIn("问的是它下面有哪些取值（比如有哪些城市）、输出里没有度量时，"
                      "仍是属性取值，加 DISTINCT 去重", system)
        # 规划规则 9 的一对多那句对有度量的输出也成立，单独成一条，不挂在「没有度量时」下面（PR #51 审查）：
        # 输出列全来自「一」那一侧时，关联出来的重复行要去掉
        self.assertIn('\n   - 不管有没有度量，沿一对多关联、输出列只来自"一"那一侧时，'
                      '同一条记录会重复出现，也要加 DISTINCT 去重', system)

    def test_cross_database_answer_expands_the_handle_and_keeps_its_dependency(self):
        model = self.script(
            reply(call("run_sql", database="pm_db", sql=PROJECT_SQL, purpose="超预算的项目")),
            reply(call("run_sql", database="erp_db", sql=PO_SQL, purpose="这些项目的采购总额", final=True)),
        )
        result = self.pipeline.run(CROSS_QUERY)
        model.assert_exhausted()

        self.assertEqual(result.loop["delivered"], ["r1", "r2"])
        self.assertEqual([log.database for log in result.step_logs], ["pm_db", "erp_db"])
        expanded = result.step_logs[1].final_sql
        self.assertNotIn("{{", expanded)
        self.assertRegex(expanded, r"IN \('J\d+'(, 'J\d+')*\)")
        self.assertIn("r1（pm_db）", model.requests[1].tool_results()[0]["content"])
        runs = self.entries(result, "run_sql")
        self.assertEqual([entry["kind"] for entry in runs], ["answer", "answer"])
        self.assertEqual(runs[1]["depends_on"], ["r1"])
        self.assertEqual(result.explored_sqls, [])

    def test_exploration_is_kept_apart_from_the_answer(self):
        count_sql = "SELECT COUNT(*) AS n FROM supplier"
        model = self.script(
            reply(call("run_sql", database="erp_db", sql=count_sql, purpose="先看看有多少供应商")),
            reply(call("run_sql", database="erp_db", sql=SUPPLIER_SQL, purpose="准时率低于 0.9 的供应商")),
            reply(call("submit", handles=["r2"], note="只交付筛选结果")),
        )
        result = self.pipeline.run(SUPPLIER_QUERY)
        model.assert_exhausted()

        self.assertEqual(result.loop["delivered"], ["r2"])
        self.assertEqual([log.final_sql for log in result.step_logs], [SUPPLIER_SQL])
        self.assertEqual(result.explored_sqls, [{"database": "erp_db", "sql": count_sql}])
        self.assertEqual([entry["kind"] for entry in self.entries(result, "run_sql")], ["explore", "answer"])
        (submitted,) = self.entries(result, "submit")
        self.assertEqual(
            (submitted["outcome"], submitted["delivered"], submitted["note"]),
            ("accepted", ["r2"], "只交付筛选结果"),
        )

    def test_calls_after_delivery_are_not_run(self):
        self.script(reply(
            call("run_sql", database="erp_db", sql=SUPPLIER_SQL, purpose="答案", final=True),
            call("run_sql", database="erp_db", sql="SELECT COUNT(*) FROM supplier", purpose="多余的"),
        ))
        result = self.pipeline.run(SUPPLIER_QUERY)
        self.assertEqual(result.loop["sql_runs"], 1)
        self.assertEqual([entry["outcome"] for entry in self.entries(result, "run_sql")], ["ok", "skipped"])

    def test_one_turn_runs_at_most_the_configured_number_of_calls(self):
        model = self.script(
            reply(
                call("run_sql", database="erp_db", sql=SUPPLIER_SQL, purpose="答案"),
                call("run_sql", database="erp_db", sql="SELECT COUNT(*) FROM supplier", purpose="多的一个"),
            ),
            reply(call("submit", handles=["r1"])),
            budget=LoopBudget(max_calls_per_turn=1),
        )
        result = self.pipeline.run(SUPPLIER_QUERY)
        model.assert_exhausted()
        ran, extra = model.requests[1].tool_results()
        self.assertFalse(ran["is_error"])
        self.assertTrue(extra["is_error"])
        self.assertIn("一轮最多 1 个工具调用", extra["content"])
        self.assertEqual(result.loop["sql_runs"], 1)

    def test_malformed_and_unknown_calls_come_back_as_errors(self):
        model = self.script(
            reply(broken_call("run_sql", '{"database": "erp_db", "sql": '), call("drop_everything")),
            answer(),
        )
        result = self.pipeline.run(SUPPLIER_QUERY)
        model.assert_exhausted()
        broken, unknown = model.requests[1].tool_results()
        self.assertTrue(broken["is_error"] and unknown["is_error"])
        self.assertIn("参数解析不了", broken["content"])
        self.assertIn("没有 drop_everything 这个工具", unknown["content"])
        self.assertEqual(
            [entry["outcome"] for entry in result.loop["trajectory"][:2]], ["bad_arguments", "unknown_tool"]
        )
        self.assertEqual(result.loop["stop"], "submitted")


class StopConditionTest(_LoopCase):
    def test_the_last_turn_only_offers_submit_and_forces_it(self):
        model = self.script(
            reply(call("run_sql", database="erp_db", sql=SUPPLIER_SQL, purpose="准时率低于 0.9 的供应商")),
            reply(call("submit", handles=["r1"])),
            budget=LoopBudget(max_turns=2),
        )
        result = self.pipeline.run(SUPPLIER_QUERY)
        model.assert_exhausted()
        finishing = model.requests[1]
        self.assertEqual(finishing.tool_names, ["submit"])
        self.assertEqual(finishing.forced_tool, "submit")
        self.assertIn("收尾", finishing.last_user_text)
        self.assertIn("r1（erp_db", finishing.last_user_text, "收尾提示列出已有的句柄")
        self.assertEqual((result.loop["stop"], result.loop["delivered"]), ("forced_submit", ["r1"]))

    def test_nothing_to_deliver_ends_without_another_model_call(self):
        model = self.script(
            reply(call("search_schema", query="供应商准时率")),
            budget=LoopBudget(max_turns=2),
        )
        result = self.pipeline.run(SUPPLIER_QUERY)
        model.assert_exhausted()
        self.assertEqual(len(model.requests), 1)
        self.assertEqual(result.loop["stop"], "no_answer")
        self.assertEqual(result.loop["trajectory"][-1]["outcome"], "no_handles")
        self.assertFalse(result.degraded)
        (log,) = result.step_logs
        self.assertFalse(log.execution_result["success"])
        self.assertIn("没有查到可以交付的结果", log.execution_result["error"])
        self.assertIn(log.database, self.pipeline.dialects, "artifact 要求库名合法")

    def test_finishing_without_submit_does_not_pick_a_handle_for_the_model(self):
        model = self.script(
            reply(call("run_sql", database="erp_db", sql=SUPPLIER_SQL, purpose="准时率低于 0.9 的供应商")),
            reply(text="答案就是上面这些供应商。", forced_tool_dropped=True),
            budget=LoopBudget(max_turns=2),
        )
        result = self.pipeline.run(SUPPLIER_QUERY)
        model.assert_exhausted()
        self.assertEqual((result.loop["stop"], result.loop["delivered"]), ("no_answer", []))
        last = result.loop["trajectory"][-1]
        self.assertEqual((last["outcome"], last["forced_tool_dropped"]), ("no_submit", True))
        self.assertEqual(result.explored_sqls, [{"database": "erp_db", "sql": SUPPLIER_SQL}])
        self.assertFalse(result.step_logs[0].execution_result["success"])

    def test_a_turn_without_tool_calls_gets_one_reminder(self):
        model = self.script(reply(text="我先想想。"), reply(text="还是不调工具。"))
        result = self.pipeline.run(SUPPLIER_QUERY)
        model.assert_exhausted()
        self.assertIn(REMINDER, model.requests[1].last_user_text)
        self.assertEqual(result.loop["stop"], "no_answer")
        self.assertEqual([entry["outcome"] for entry in result.loop["trajectory"]], ["no_tool_call", "no_tool_call"])

    def test_output_cut_off_without_tool_calls_asks_for_tools_only(self):
        model = self.script(reply(text="很长的分析……", stop_reason="length"), answer())
        result = self.pipeline.run(SUPPLIER_QUERY)
        model.assert_exhausted()
        self.assertIn(LENGTH_PROMPT, model.requests[1].last_user_text)
        self.assertEqual(result.loop["trajectory"][0]["outcome"], "length")
        self.assertEqual(result.loop["stop"], "submitted")

    def test_used_up_sql_runs_move_to_the_finishing_round(self):
        model = self.script(
            reply(call("run_sql", database="erp_db", sql=SUPPLIER_SQL, purpose="准时率低于 0.9 的供应商")),
            reply(call("submit", handles=["r1"])),
            budget=LoopBudget(max_sql_runs=1),
        )
        result = self.pipeline.run(SUPPLIER_QUERY)
        model.assert_exhausted()
        self.assertEqual(model.requests[1].tool_names, ["submit"])
        self.assertIn("run_sql 的 1 次已经用完", model.requests[1].last_user_text)
        self.assertEqual(result.loop["stop"], "forced_submit")

    def test_a_close_run_deadline_finishes_before_calling_the_model(self):
        model = self.script()
        with use_run(RunContext(run_id="loop-deadline", deadline=time.monotonic() + 8)):
            result = self.pipeline.run(SUPPLIER_QUERY)
        self.assertEqual(model.requests, [], "剩余时间不到收尾预留，一条句柄都没有，不调模型")
        self.assertEqual(result.loop["stop"], "no_answer")
        self.assertIn("时间快到了", result.loop["reason"])


class RunSqlCheckTest(_LoopCase):
    def test_the_same_query_twice_reuses_the_handle(self):
        model = self.script(
            reply(call("run_sql", database="erp_db", sql=SUPPLIER_SQL, purpose="第一次")),
            reply(call(
                "run_sql", database="erp_db",
                sql="select supplier_name from supplier where on_time_rate < 0.9", purpose="又写了一遍",
            )),
            reply(call("submit", handles=["r1"])),
        )
        result = self.pipeline.run(SUPPLIER_QUERY)
        model.assert_exhausted()
        (dedup,) = model.requests[2].tool_results()
        self.assertFalse(dedup["is_error"])
        self.assertIn("这条和 r1 是同一条查询", dedup["content"])
        self.assertEqual(result.loop["sql_runs"], 1, "去重命中不算次数")
        self.assertEqual([entry["outcome"] for entry in self.entries(result, "run_sql")], ["ok", "dedup"])

    def test_one_query_one_database(self):
        model = self.script(
            reply(call(
                "run_sql", database="erp_db",
                sql="SELECT o.job_no FROM purchase_order o JOIN project p ON o.job_no = p.project_code",
                purpose="跨库 JOIN",
            )),
            answer(),
        )
        result = self.pipeline.run(SUPPLIER_QUERY)
        model.assert_exhausted()
        (refused,) = model.requests[1].tool_results()
        self.assertTrue(refused["is_error"])
        self.assertIn("每条 SQL 只能查一个库：project 在 pm_db", refused["content"])
        self.assertEqual(self.entries(result, "run_sql")[0]["outcome"], "table_check")
        self.assertEqual(result.loop["sql_runs"], 1, "检查没过的不执行、不算次数")

    def test_a_table_not_shown_yet_must_be_searched_first(self):
        sql = "SELECT work_order_id, workshop FROM work_order"
        model = self.script(
            reply(call("run_sql", database="mes_db", sql=sql, purpose="看看工单")),
            reply(call("search_schema", query="工单 车间", database="mes_db")),
            answer(sql, database="mes_db"),
        )
        result = self.pipeline.run(SUPPLIER_QUERY)
        model.assert_exhausted()
        (refused,) = model.requests[1].tool_results()
        self.assertIn("work_order 的结构还没看过", refused["content"])
        self.assertIn("database 填 mes_db", refused["content"])
        (search,) = self.entries(result, "search_schema")
        self.assertIn("mes_db.work_order", search["new_tables"])
        self.assertEqual(result.loop["stop"], "submitted")
        self.assertIn("work_order", result.step_logs[0].local_schema)
        self.assertIn(
            "mes_db.work_order.work_order_id", result.prompt_columns, "search_schema 给模型看过的列算进进图字段"
        )

    def test_unknown_table_names_get_close_candidates(self):
        model = self.script(
            reply(call("run_sql", database="erp_db", sql="SELECT supplier_name FROM suppliers", purpose="拼错表名")),
            answer(),
        )
        self.pipeline.run(SUPPLIER_QUERY)
        (refused,) = model.requests[1].tool_results()
        self.assertIn("erp_db 里没有 suppliers 这张表", refused["content"])
        self.assertIn("可能是：supplier", refused["content"])

    def test_a_misspelt_column_gets_candidates_after_the_failed_run(self):
        model = self.script(
            reply(call(
                "run_sql", database="erp_db",
                sql="SELECT supplier_nam FROM supplier WHERE on_time_rate < 0.9", purpose="拼错字段",
            )),
            answer(),
        )
        result = self.pipeline.run(SUPPLIER_QUERY)
        (failed,) = model.requests[1].tool_results()
        self.assertTrue(failed["is_error"])
        self.assertIn("执行出错（no_such_column）", failed["content"])
        self.assertIn("相近的字段：supplier_name", failed["content"])
        self.assertEqual(result.loop["sql_runs"], 2, "执行器真跑了，失败的也算一次")
        self.assertEqual(self.entries(result, "run_sql")[0]["kind"], "explore")

    def test_self_comparison_is_refused_without_running(self):
        model = self.script(
            reply(call(
                "run_sql", database="erp_db",
                sql="SELECT supplier_name FROM supplier WHERE supplier_id IN (supplier_id)", purpose="自比较",
            )),
            answer(),
        )
        result = self.pipeline.run(SUPPLIER_QUERY)
        (refused,) = model.requests[1].tool_results()
        self.assertIn("筛选条件把字段和它自己比较", refused["content"])
        self.assertEqual(self.entries(result, "run_sql")[0]["outcome"], "self_comparison")
        self.assertEqual(result.loop["sql_runs"], 1)

    def test_handle_errors_go_back_to_the_model_verbatim(self):
        model = self.script(
            reply(call(
                "run_sql", database="erp_db",
                sql="SELECT supplier_id FROM supplier WHERE on_time_rate > 2", purpose="一个空结果",
            )),
            reply(
                call("run_sql", database="erp_db",
                     sql="SELECT po_no FROM purchase_order WHERE supplier_id IN ({{r1.supplier_id}})",
                     purpose="引用空句柄"),
                call("run_sql", database="erp_db",
                     sql="SELECT po_no FROM purchase_order WHERE supplier_id IN ({{r9.supplier_id}})",
                     purpose="不存在的句柄"),
            ),
            answer(),
        )
        result = self.pipeline.run(SUPPLIER_QUERY)
        model.assert_exhausted()
        empty, unknown = model.requests[2].tool_results()
        self.assertTrue(empty["is_error"] and unknown["is_error"])
        self.assertIn("r1 是空的（0 行）", empty["content"])
        self.assertIn("没有 r9 这个句柄", unknown["content"])
        codes = [entry.get("code") for entry in self.entries(result, "run_sql")]
        self.assertEqual(codes, [None, "empty_handle", "unknown_handle", None])
        self.assertEqual(result.loop["sql_runs"], 2, "展开失败的不执行")

    def test_too_many_values_are_not_expanded(self):
        model = self.script(
            reply(call("run_sql", database="pm_db", sql=PROJECT_SQL, purpose="超预算的项目")),
            reply(call("run_sql", database="erp_db", sql=PO_SQL, purpose="这些项目的采购总额")),
            reply(call("submit", handles=["r1"])),
            budget=LoopBudget(handle_max_values=2),
        )
        result = self.pipeline.run(CROSS_QUERY)
        model.assert_exhausted()
        (refused,) = model.requests[2].tool_results()
        self.assertIn("超过上限 2", refused["content"])
        self.assertEqual(self.entries(result, "run_sql")[1]["code"], "too_many_values")

    def test_a_truncated_result_is_not_expanded(self):
        pipeline = Text2SQLPipeline(PipelineConfig(mode="loop", max_rows=2))
        model = self.script(
            reply(call("run_sql", database="pm_db", sql="SELECT project_code FROM project", purpose="全部项目")),
            reply(call("run_sql", database="erp_db", sql=PO_SQL, purpose="引用不全的句柄")),
            # r1 本身被截断：第一次交付被交付前检查退回（见 test_delivery_checks），原样再交才收
            reply(call("submit", handles=["r1"])),
            reply(call("submit", handles=["r1"])),
            pipeline=pipeline,
        )
        result = pipeline.run(CROSS_QUERY)
        model.assert_exhausted()
        self.assertEqual(
            [entry["outcome"] for entry in self.entries(result, "submit")], ["refused", "accepted"]
        )
        observation = model.requests[1].tool_results()[0]["content"]
        self.assertIn("被截断，不是全部", observation)
        (refused,) = model.requests[2].tool_results()
        self.assertIn("r1 的结果不全", refused["content"])
        self.assertEqual(self.entries(result, "run_sql")[1]["code"], "truncated_handle")


class SchemaSearchTest(_LoopCase):
    def test_scoped_access_is_an_intersection(self):
        erp_only = DataPolicy(allow_tables=("erp_db.*",))
        self.assertFalse(scoped_access(erp_only, "pm_db").allows_table("pm_db", "project"))
        self.assertTrue(scoped_access(erp_only, "erp_db").allows_table("erp_db", "supplier"))
        everything = scoped_access(ALLOW_ALL, "pm_db")
        self.assertTrue(everything.allows_table("pm_db", "project"))
        self.assertFalse(everything.allows_table("erp_db", "supplier"), "指定了库就只在这个库里找")

    def test_naming_a_database_never_widens_access(self):
        erp_only = DataPolicy(allow_tables=("erp_db.*",))
        model = self.script(
            reply(call("search_schema", query="项目 预算 实际成本", database="pm_db")),
            reply(call("search_schema", query="项目 预算 实际成本")),
            answer(),
        )
        result = self.pipeline.run(SUPPLIER_QUERY, access=erp_only)
        model.assert_exhausted()
        (scoped,) = model.requests[1].tool_results()
        self.assertIn("没检索到相关的表", scoped["content"])
        self.assertNotIn("pm_db", scoped["content"])
        scoped_entry, open_entry = self.entries(result, "search_schema")
        self.assertEqual((scoped_entry["new_tables"], scoped_entry["repeated_tables"]), ([], []))
        for table in open_entry["new_tables"] + open_entry["repeated_tables"]:
            self.assertTrue(table.startswith("erp_db."), table)

    def test_keywords_are_passed_explicitly(self):
        service = self.pipeline.schema_retrieval_service
        self.script(
            reply(call("search_schema", query="供应商的准时交付率，按品类", database="erp_db")),
            answer(),
        )
        with mock.patch.object(service, "retrieve", wraps=service.retrieve) as retrieve:
            self.pipeline.run(SUPPLIER_QUERY)
        (searched,) = [
            entry for entry in retrieve.call_args_list
            if entry.kwargs.get("query") == "供应商的准时交付率，按品类"
        ]
        keywords = searched.kwargs["keywords"]
        self.assertTrue(keywords, "不传关键词时三层检索会去调抽词模型")
        self.assertLessEqual(len(keywords), 8)
        self.assertIn("按品类", keywords)

    def test_search_budget_and_repeated_tables(self):
        model = self.script(
            reply(call("search_schema", query="供应商 准时率", database="erp_db")),
            reply(call("search_schema", query="采购单 金额", database="erp_db")),
            answer(),
            budget=LoopBudget(max_schema_searches=1),
        )
        result = self.pipeline.run(SUPPLIER_QUERY)
        model.assert_exhausted()
        (first,) = model.requests[1].tool_results()
        self.assertIn("已经给过的表", first["content"], "预取给过的表只列名")
        self.assertIn("erp_db.supplier", self.entries(result, "search_schema")[0]["repeated_tables"])
        (second,) = model.requests[2].tool_results()
        self.assertTrue(second["is_error"])
        self.assertIn("search_schema 最多用 1 次", second["content"])

    def test_one_search_shows_at_most_six_new_tables(self):
        broad = "工单 车间 工时 产能 质检 物料 批次 库存 里程碑 变更 验收 付款"
        model = self.script(reply(call("search_schema", query=broad)), answer())
        result = self.pipeline.run(SUPPLIER_QUERY)
        model.assert_exhausted()
        (search,) = self.entries(result, "search_schema")
        self.assertLessEqual(len(search["new_tables"]), SEARCH_MAX_TABLES)
        content = model.requests[1].tool_results()[0]["content"]
        self.assertLessEqual(content.count("- 字段名："), SEARCH_MAX_TABLES * SEARCH_MAX_COLUMNS)


class AccessTest(_LoopCase):
    def test_denied_columns_come_back_as_errors_and_are_audited(self):
        policy = DataPolicy(deny_columns=("erp_db.supplier.on_time_rate",))
        allowed_sql = "SELECT supplier_name, category FROM supplier"
        model = self.script(
            reply(call(
                "run_sql", database="erp_db",
                sql="SELECT supplier_name FROM supplier WHERE supplier_id IN (supplier_id)",
                purpose="自比较排在权限前面",
            )),
            reply(call("run_sql", database="erp_db", sql=SUPPLIER_SQL, purpose="用了没权限的列")),
            answer(allowed_sql),
        )
        result = self.pipeline.run(SUPPLIER_QUERY, access=policy)
        model.assert_exhausted()

        outcomes = [entry["outcome"] for entry in self.entries(result, "run_sql")]
        self.assertEqual(outcomes, ["self_comparison", "denied", "ok"])
        (denied,) = model.requests[2].tool_results()
        self.assertTrue(denied["is_error"])
        self.assertIn("没有访问权限", denied["content"])
        self.assertIn("改写 SQL 也拿不到权限", denied["content"])
        self.assertEqual(result.loop["sql_runs"], 1, "被拒的不算 run_sql 次数")
        self.assertEqual(result.explored_sqls, [{"database": "erp_db", "sql": SUPPLIER_SQL}])
        self.assertTrue(result.denied_tables)

        summary = summary_of(result)
        self.assertEqual(
            [(item["sql"], item["kind"]) for item in summary.audit_sqls],
            [(allowed_sql, "answer"), (SUPPLIER_SQL, "explore")],
        )
        self.assertTrue(set(result.denied_tables) <= set(summary.denied_tables))

    def test_unparseable_sql_is_an_ordinary_error_the_model_can_rewrite(self):
        """
        SQL 解析不了：照样不执行，但不是越权。模型拿到的是「无法解析、不用申请权限、换一种写法」，
        不是「没有访问权限……改写 SQL 也拿不到权限」，换一条能解析的照常交付。
        """
        model = self.script(
            reply(call("run_sql", database="wms_db", sql=STOCK_IS_JOIN_SQL, purpose="最新快照的在库数量合计")),
            answer(STOCK_SQL, database="wms_db"),
        )
        result = self.pipeline.run(STOCK_QUERY)
        model.assert_exhausted()

        self.assertEqual([entry["outcome"] for entry in self.entries(result, "run_sql")], ["error", "ok"])
        (refused,) = model.requests[1].tool_results()
        self.assertTrue(refused["is_error"])
        self.assertIn("生成的 SQL 无法解析，没有执行", refused["content"])
        self.assertIn("「IS」", refused["content"])
        self.assertIn("不用申请权限", refused["content"])
        for wrong in ("没有访问权限", "改写 SQL 也拿不到权限", "\x1b"):
            self.assertNotIn(wrong, refused["content"])

        (log,) = result.step_logs
        self.assertTrue(log.execution_result["success"], log.execution_result["error"])
        self.assertEqual((log.database, log.final_sql), ("wms_db", STOCK_SQL))
        self.assertEqual(result.denied_tables, [])
        self.assertEqual(summary_of(result).denied_tables, [])

    def test_no_visible_tables_answers_like_the_pipeline_without_a_model_call(self):
        model = self.script()
        result = self.pipeline.run(SUPPLIER_QUERY, access=DataPolicy(allow_tables=("nowhere_db.*",)))
        self.assertEqual(model.requests, [])
        self.assertEqual(result.loop["stop"], "no_answer")
        (log,) = result.step_logs
        expected = self.pipeline._schema_insufficient_step(log.cot_step, 1)
        self.assertEqual(log.execution_result["error"], expected.execution_result["error"])


class FailureTest(_LoopCase):
    def test_model_unavailable_degrades_like_the_pipeline(self):
        self.script(ModelServerError("upstream 503", component="agent_loop", model="scripted", status_code=503))
        with mock.patch.object(self.pipeline, "_degrade", wraps=self.pipeline._degrade) as degrade:
            result = self.pipeline.run(SUPPLIER_QUERY)
        self.assertEqual(degrade.call_args.kwargs["failed_stage"], "agent_loop")
        self.assertTrue(result.degraded)
        self.assertEqual(result.mode, "loop")

    def test_sql_run_before_the_model_fails_still_reaches_the_audit(self):
        policy = DataPolicy(deny_columns=("erp_db.supplier.on_time_rate",))
        allowed_sql = "SELECT supplier_name, category FROM supplier"
        model = self.script(
            reply(
                call("run_sql", database="erp_db", sql=allowed_sql, purpose="先看看有哪些供应商"),
                call("run_sql", database="erp_db", sql=SUPPLIER_SQL, purpose="用了没权限的列"),
            ),
            ModelServerError("upstream 503", component="agent_loop", model="scripted", status_code=503),
        )
        with mock.patch.object(self.pipeline, "_degrade", wraps=self.pipeline._degrade) as degrade:
            result = self.pipeline.run(SUPPLIER_QUERY, access=policy)
        model.assert_exhausted()

        self.assertEqual(degrade.call_args.kwargs["failed_stage"], "agent_loop")
        self.assertEqual((result.degraded, result.degrade_reason, result.step_logs), (True, "model_unavailable", []))
        self.assertEqual(result.explored_sqls, [
            {"database": "erp_db", "sql": allowed_sql},
            {"database": "erp_db", "sql": SUPPLIER_SQL},
        ])
        (denied,) = result.denied_tables
        self.assertIn("on_time_rate", denied)
        self.assertEqual((result.loop["stop"], result.loop["delivered"]), ("model_unavailable", []))
        self.assertEqual(
            [(entry["outcome"], entry["kind"]) for entry in self.entries(result, "run_sql")],
            [("ok", "explore"), ("denied", "explore")],
        )
        self.assertEqual(result.loop["trajectory"][-1]["outcome"], "model_unavailable")
        self.assertEqual(set(vars(self.pipeline.agent_loop)), {"pipeline", "budget", "client"},
                         "部分状态跟着异常走，不留在共用的循环对象上")

        summary = summary_of(result)
        self.assertTrue(summary.degraded)
        self.assertEqual(
            [(item["sql"], item["kind"]) for item in summary.audit_sqls],
            [(allowed_sql, "explore"), (SUPPLIER_SQL, "explore")],
        )
        self.assertEqual(summary.denied_tables, [denied])

    def test_replayed_steps_stay_answers_next_to_the_explored_sql(self):
        explored_sql = "SELECT supplier_name, category FROM supplier"
        model = self.script(
            reply(call("run_sql", database="erp_db", sql=explored_sql, purpose="先看看有哪些供应商")),
            ModelServerError("upstream 503", component="agent_loop", model="scripted", status_code=503),
        )
        history = mock.Mock(return_value=[("erp_db", SUPPLIER_SQL)])
        with mock.patch.object(self.pipeline, "sql_history_lookup", history):
            result = self.pipeline.run(SUPPLIER_QUERY, user_id="u1")
        model.assert_exhausted()

        history.assert_called_once_with("u1", SUPPLIER_QUERY)
        self.assertEqual(result.degrade_reason, "model_unavailable_replayed_sql")
        self.assertEqual([log.final_sql for log in result.step_logs], [SUPPLIER_SQL])
        self.assertEqual(result.explored_sqls, [{"database": "erp_db", "sql": explored_sql}])
        summary = summary_of(result)
        self.assertEqual(
            [(item["sql"], item["kind"]) for item in summary.audit_sqls],
            [(SUPPLIER_SQL, "answer"), (explored_sql, "explore")],
        )
        self.assertEqual(_parse_steps([], summary.audit_sqls), [("erp_db", SUPPLIER_SQL)],
                         "下次重放只用重放出来的步骤，探索的那条不算")

    def test_model_failing_after_delivery_keeps_the_delivered_sql_as_explore(self):
        model = self.script(
            reply(call("run_sql", database="pm_db", sql=PROJECT_SQL, purpose="超预算的项目")),
            reply(call("run_sql", database="erp_db", sql=PO_SQL, purpose="这些项目的采购总额", final=True)),
        )
        error = ModelServerError("upstream 503", component="semantic_check", model="scripted", status_code=503)
        with mock.patch.object(self.pipeline.result_validator, "validate", side_effect=error), \
                mock.patch.object(self.pipeline, "_degrade", wraps=self.pipeline._degrade) as degrade:
            result = self.pipeline.run(CROSS_QUERY)
        model.assert_exhausted()

        self.assertEqual(degrade.call_args.kwargs["failed_stage"], "agent_loop")
        self.assertTrue(result.degraded)
        self.assertEqual(result.step_logs, [])
        self.assertEqual([item["database"] for item in result.explored_sqls], ["pm_db", "erp_db"], "按执行顺序")
        project, purchase = (item["sql"] for item in result.explored_sqls)
        self.assertEqual(project, PROJECT_SQL)
        self.assertRegex(purchase, r"IN \('J\d+'")
        self.assertEqual((result.loop["stop"], result.loop["delivered"]), ("model_unavailable", []))
        self.assertEqual([entry["kind"] for entry in self.entries(result, "run_sql")], ["explore", "explore"])
        self.assertTrue(result.loop["trajectory"][-1]["after_delivery"])
        summary = summary_of(result)
        self.assertEqual([item["kind"] for item in summary.audit_sqls], ["explore", "explore"])

    def test_cancelling_mid_loop_stops_at_the_next_stage(self):
        run = RunContext(run_id="loop-cancel")

        def cancel_then_answer(_request):
            run.token.cancel("api")
            return answer()

        self.script(cancel_then_answer)
        with (
            mock.patch.object(
                self.pipeline, "_execute_with_access_check", wraps=self.pipeline._execute_with_access_check
            ) as execute,
            use_run(run),
            self.assertRaises(RunCancelled),
        ):
            self.pipeline.run(SUPPLIER_QUERY)
        execute.assert_not_called()

    def test_every_turn_and_every_sql_run_is_its_own_stage(self):
        seen = []
        self.script(reply(call("search_schema", query="供应商 准时率", database="erp_db")), answer())
        with use_stage_sink(lambda name, fields: seen.append((name, fields.get("step"), fields.get("database")))):
            self.pipeline.run(SUPPLIER_QUERY)
        loop_stages = [
            entry for entry in seen if entry[0] in ("sql_generation", "schema_search", "execution", "validation")
        ]
        self.assertEqual(loop_stages, [
            ("sql_generation", 1, None),
            ("schema_search", 1, "erp_db"),
            ("sql_generation", 2, None),
            ("execution", 2, "erp_db"),
            ("validation", 1, "erp_db"),
        ])

    def test_delivered_steps_are_validated_with_the_pipeline_parameters(self):
        validator = self.pipeline.result_validator
        self.script(
            reply(call("run_sql", database="pm_db", sql=PROJECT_SQL, purpose="超预算的项目")),
            reply(call("run_sql", database="erp_db", sql=PO_SQL, purpose="这些项目的采购总额", final=True)),
        )
        with mock.patch.object(validator, "validate", wraps=validator.validate) as validate:
            result = self.pipeline.run(CROSS_QUERY)
        first, second = (entry.kwargs for entry in validate.call_args_list)
        self.assertEqual((first["expected_cardinality"], first["is_final_step"]), ("", False))
        self.assertEqual((second["expected_cardinality"], second["is_final_step"]), ("", True))
        self.assertEqual(second["sql"], result.step_logs[1].final_sql)
        self.assertEqual(first["step_objective"], "超预算的项目（输出：project_code）")
        self.assertTrue(second["preceding_summary"])
        self.assertTrue(all(log.validation for log in result.step_logs))


class SystemPromptExamplesTest(unittest.TestCase):
    """
    循环的规则和规划提示词一样，举的例子不能是评测题（test_gpt_compatibility 对规划提示词有同样的断言）：
    照着评测题写的规则，评测分数会涨，却说明不了没见过的问题答得怎样。
    """

    def test_rule_examples_are_not_benchmark_questions(self):
        from ai_sql_agent.pipeline.agent_loop import SYSTEM_PROMPT

        questions = {}
        for path in sorted((Path(__file__).resolve().parents[1] / "benchmark").glob("*.json")):
            cases = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(cases, list):
                questions.update(
                    (f"{path.name}:{case.get('id')}", case["query"])
                    for case in cases if isinstance(case, dict) and isinstance(case.get("query"), str)
                )
        self.assertGreater(len(questions), 200, "评测题没读到")
        # 和任何一道评测题有连续 4 个汉字相同，就算照抄了题目
        shared = sorted(
            (name, run[i:i + 4])
            for name, question in questions.items()
            for run in re.findall(r"[一-鿿]{4,}", question)
            for i in range(len(run) - 3)
            if run[i:i + 4] in SYSTEM_PROMPT
        )
        self.assertEqual(shared, [], "规则里的例子不能是评测题")
        # 两个字的也查几处：循环输掉的 q111、q125 问的是车间，客户问法 c05 问的是工序
        for term in ("车间", "工序", "补件", "订单", "还要多久"):
            self.assertNotIn(term, SYSTEM_PROMPT, "规则里的例子不能是评测题")


class WiringTest(unittest.TestCase):
    def test_pipeline_mode_never_builds_the_loop_and_keeps_its_audit(self):
        _offline_only()
        pipeline = Text2SQLPipeline(PipelineConfig())
        result = pipeline.run(SUPPLIER_QUERY)
        self.assertIsNone(pipeline._agent_loop, "流水线模式不该在熔断表里多出 agent_loop")
        self.assertEqual((result.mode, result.loop, result.explored_sqls), ("pipeline", {}, []))
        audit = summary_of(result).audit_sqls
        self.assertTrue(audit)
        self.assertTrue(all("kind" not in item for item in audit), "流水线的审计记录一字不变")

    def test_unknown_mode_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "不认识的查询模式"):
            Text2SQLPipeline(PipelineConfig(mode="agent"))

    def test_the_loop_is_built_once_with_the_configured_budget(self):
        budget = LoopBudget(max_turns=3)
        pipeline = Text2SQLPipeline(PipelineConfig(mode="loop", loop_budget=budget))
        self.assertIsNone(pipeline._agent_loop)
        self.assertIs(pipeline.agent_loop.budget, budget)
        self.assertIs(pipeline.agent_loop, pipeline.agent_loop)

    def test_switches_come_from_settings(self):
        values = {
            "AI_SQL_AGENT_MODE": "loop",
            "AI_SQL_LOOP_MAX_TURNS": "4",
            "AI_SQL_LOOP_MAX_SQL_RUNS": "5",
            "AI_SQL_LOOP_WALL_CLOCK_S": "30",
        }
        with mock.patch.dict(os.environ, values):
            settings = SqlAgentSettings(_env_file=None)
        self.assertEqual(settings.agent_mode, "loop")
        budget = LoopBudget.from_settings(settings)
        self.assertEqual((budget.max_turns, budget.max_sql_runs, budget.wall_clock_s), (4, 5, 30.0))

        with mock.patch.dict(os.environ):
            for name in values:
                os.environ.pop(name, None)
            self.assertEqual(SqlAgentSettings(_env_file=None).agent_mode, "pipeline")
            for name, value in (
                ("AI_SQL_AGENT_MODE", "agent"),
                ("AI_SQL_LOOP_MAX_TURNS", "1"),
                ("AI_SQL_LOOP_WALL_CLOCK_S", "10"),
            ):
                with self.subTest(name=name), mock.patch.dict(os.environ, {name: value}), \
                        self.assertRaises(ValidationError):
                    SqlAgentSettings(_env_file=None)


class AuditKindTest(unittest.TestCase):
    SQLS: ClassVar[List[Dict[str, str]]] = [
        {"database": "pm_db", "sql": "SELECT 1", "kind": "answer"},
        {"database": "erp_db", "sql": "SELECT 2", "kind": "explore"},
        {"database": "erp_db", "sql": "SELECT 3", "kind": "probe"},
        {"database": "erp_db", "sql": "SELECT 4"},
    ]

    def test_entries_without_kind_are_answer_steps(self):
        self.assertEqual([is_answer_sql(item) for item in self.SQLS], [True, False, False, True])
        self.assertFalse(is_answer_sql("SELECT 1"), "老格式的纯字符串不经过这里")

    def test_replay_and_certified_examples_only_use_answer_steps(self):
        expected = [("pm_db", "SELECT 1"), ("erp_db", "SELECT 4")]
        self.assertEqual(_parse_steps([], self.SQLS), expected)
        certified = _to_certified([
            {"query": "q", "sqls": self.SQLS, "tables": [], "user_id": "u", "created_at": ""}
        ])
        self.assertEqual([(item.database, item.sql) for item in certified], expected)


if __name__ == "__main__":
    unittest.main()
