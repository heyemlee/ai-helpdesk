import contextlib
import os
import tempfile
import unittest
from unittest import mock

from ai_sql_agent.audit import AuditRecord, SQLiteAuditStore
from ai_sql_agent.audit.objects import is_answer_sql
from ai_sql_agent.audit.store import _parse_steps
from ai_sql_agent.auth import DataPolicy
from ai_sql_agent.core import get_settings, reload_settings
from ai_sql_agent.core.errors import ModelServerError, ModelTimeoutError
from ai_sql_agent.feedback.store import _to_certified
from ai_sql_agent.generation.objects import SqlGenerationResult
from ai_sql_agent.generation.sql_generator import SqlGenerator
from ai_sql_agent.pipeline import Text2SQLPipeline
from ai_sql_agent.planning.objects import CotPlanningResult, CotPlanningStep

QUERY = "查询准时率低于0.9的供应商名称"
CACHED_SQL = (
    "SELECT supplier_name FROM supplier WHERE on_time_rate < 0.9"
)


def break_planner(pipeline, error=None):
    """
    让规划阶段的模型调用失败。

    同时关闭短路径：短路径直接按检索结果构造单步计划、不调规划模型，
    留着它会让「规划阶段失败」这个前提不成立（简单查询根本不经过规划）。
    真实场景下模型不可用时，短路径会在 SQL 生成阶段触发降级。
    """
    error = error or ModelServerError("模型服务错误：502", component="thinking")

    def failing(**kwargs):
        raise error

    pipeline.cot_planner.plan = failing
    pipeline.config.enable_short_path = False


class DegradationTest(unittest.TestCase):
    def test_replays_last_successful_sql_with_fresh_data(self):
        pipeline = Text2SQLPipeline(
            sql_history_lookup=lambda user_id, query: [("erp_db", CACHED_SQL)]
        )
        break_planner(pipeline)

        result = pipeline.run(QUERY, user_id="li")

        self.assertTrue(result.degraded)
        self.assertEqual(result.degrade_reason, "model_unavailable_replayed_sql")
        self.assertEqual(len(result.step_logs), 1)
        # 数据是重新查出来的，不是缓存的结果集
        self.assertTrue(result.step_logs[0].execution_result["success"])
        self.assertGreater(result.step_logs[0].execution_result["row_count"], 0)

    def test_without_history_returns_degraded_not_exception(self):
        pipeline = Text2SQLPipeline()
        break_planner(pipeline, ModelTimeoutError("超时", component="thinking"))

        result = pipeline.run(QUERY, user_id="li")

        self.assertTrue(result.degraded)
        self.assertEqual(result.degrade_reason, "model_unavailable")
        self.assertEqual(result.step_logs, [])

    def test_replay_is_rechecked_against_current_permissions(self):
        """权限可能在上次查询之后收紧，重放不能绕过它。"""
        pipeline = Text2SQLPipeline(
            sql_history_lookup=lambda user_id, query: [("erp_db", CACHED_SQL)]
        )
        break_planner(pipeline)

        result = pipeline.run(
            QUERY,
            user_id="li",
            access=DataPolicy(allow_tables=("erp_db.sales_order",)),
        )

        self.assertTrue(result.degraded)
        self.assertEqual(result.degrade_reason, "model_unavailable")
        self.assertEqual(result.step_logs, [])

    def test_replay_gives_up_when_cached_sql_no_longer_runs(self):
        pipeline = Text2SQLPipeline(
            sql_history_lookup=lambda user_id, query: [
                ("erp_db", "SELECT * FROM table_dropped_yesterday")
            ]
        )
        break_planner(pipeline)

        result = pipeline.run(QUERY, user_id="li")

        self.assertEqual(result.degrade_reason, "model_unavailable")
        self.assertEqual(result.step_logs, [])

    def test_history_lookup_failure_does_not_break_degradation(self):
        def broken_lookup(user_id, query):
            raise RuntimeError("审计库连不上")

        pipeline = Text2SQLPipeline(sql_history_lookup=broken_lookup)
        break_planner(pipeline)

        result = pipeline.run(QUERY, user_id="li")
        self.assertTrue(result.degraded)

    def test_anonymous_user_has_no_replay_history(self):
        pipeline = Text2SQLPipeline(
            sql_history_lookup=lambda user_id, query: [("erp_db", CACHED_SQL)]
        )
        break_planner(pipeline)

        result = pipeline.run(QUERY)  # 不传 user_id
        self.assertEqual(result.step_logs, [])


def summary_of(result):
    """和 /query、A2A 同一套汇总：审计的 sqls、denied_tables 都从这里出。"""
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


class ExecutedBeforeDegradeTest(unittest.TestCase):
    """
    模型在查询中途不可用：在那之前已经执行过的步骤读过业务数据（或者被权限拒掉），降级记录的
    审计要覆盖它们；但它们不是答案，记成 explore，下次降级重放和认证范例都不用。回答、查询结果
    和 A2A 不变，没降级的记录一字不变。

    规划和每一步的 SQL 由测试给定（第几步用第几条，是异常就在生成时抛），执行走真的演示库。
    """

    CROSS_QUERY = "查询实际成本超过预算的各个项目的采购总金额"
    PROJECT_SQL = "SELECT project_code FROM project WHERE actual_cost > budget_amt"
    PO_SQL = (
        "SELECT job_no, SUM(po_amt) AS total_po_amt FROM purchase_order "
        "WHERE job_no IN ('J24001', 'J24002') GROUP BY job_no"
    )
    # 列名写错：执行失败、进修复
    BROKEN_PO_SQL = "SELECT job_no, SUM(po_amount) AS total_po_amt FROM purchase_order GROUP BY job_no"
    # 第 2 步依赖第 1 步：第 1 步查到行才轮到它生成
    CROSS_PLAN = (
        ("pm_db", "project.project_code，project.actual_cost，project.budget_amt",
         "筛选实际成本超过预算的项目，输出project_code", "project.project_code"),
        ("erp_db", "purchase_order.job_no，purchase_order.po_amt",
         "先读取上一步结果中的project_code列表；再筛选这些job_no的采购单；最后按job_no汇总po_amt",
         "purchase_order.job_no，total_po_amt"),
    )

    SUPPLIER_SQL = "SELECT supplier_name FROM supplier WHERE on_time_rate < 0.9"
    COUNT_SQL = "SELECT COUNT(*) AS project_count FROM project"
    DENY_RATE = DataPolicy(deny_columns=("erp_db.supplier.on_time_rate",))
    # 两步互不依赖：第 1 步被拒，第 2 步照样生成
    INDEPENDENT_PLAN = (
        ("erp_db", "supplier.supplier_name，supplier.on_time_rate",
         "筛选准时率低于0.9的供应商，输出supplier_name", "supplier.supplier_name"),
        ("pm_db", "project.project_code", "统计项目总数，输出project_count", "project_count"),
    )

    @classmethod
    def setUpClass(cls):
        if get_settings().has_model_credentials:
            raise unittest.SkipTest("配着模型凭证：抽词和语义自检会发真实请求，这组只在离线环境跑")
        # 不连 pgvector（同 test_backfill_truncation 的 _OfflinePipeline）：流水线的向量索引每个命名空间一条
        # 连接（演示配置 4 个库的字段级，加库级、表级，共 6 条），挂在类上会一直占到整轮跑完；CI 的 Postgres
        # 只有 100 个连接，后面真要连 Postgres 的用例会拿不到。这组不测向量检索，内存索引就够。
        offline = mock.patch.dict(os.environ, {"AI_SQL_PGVECTOR_DSN": ""})
        offline.start()
        cls.addClassCleanup(reload_settings)
        cls.addClassCleanup(offline.stop)
        reload_settings()
        cls.pipeline = Text2SQLPipeline()

    @staticmethod
    def unavailable(component="sql_coder"):
        return ModelServerError("upstream 503", component=component, status_code=503)

    def run_plan(self, plan, sqls, *, query=CROSS_QUERY, access=None, user_id="", history=None, repair_error=None):
        """按 `plan` 规划，第 n 步生成 `sqls[n-1]`；返回 (结果, 调 `_degrade` 时的参数)。"""
        replies = iter(sqls)

        def fixed_plan(pipeline_self, prepared):
            return CotPlanningResult(user_query=query, prompt="", raw_output="", steps=[
                CotPlanningStep(step_no=index, database=database, processing_objects=objects,
                                operation_instruction=instruction, output_target=target)
                for index, (database, objects, instruction, target) in enumerate(plan, start=1)
            ])

        def generate(generator_self, cot_step, **kwargs):
            reply = next(replies)
            if isinstance(reply, Exception):
                raise reply
            return SqlGenerationResult(database=cot_step.database, prompt="", raw_output=reply, sql=reply)

        pipeline = self.pipeline
        repair = (
            mock.patch.object(pipeline.sql_repair, "repair", side_effect=repair_error)
            if repair_error is not None
            else contextlib.nullcontext()
        )
        with mock.patch.object(Text2SQLPipeline, "_plan", fixed_plan), \
                mock.patch.object(SqlGenerator, "generate", generate), \
                mock.patch.object(pipeline, "sql_history_lookup", history), \
                mock.patch.object(pipeline, "_degrade", wraps=pipeline._degrade) as degrade, repair:
            result = pipeline.run(query, access=access, user_id=user_id)
        self.assertEqual(list(replies), [], "每条给定的 SQL 都该用上")
        return result, (degrade.call_args.kwargs if degrade.called else None)

    def run_failing_at_planning(self):
        """规划时模型就不可用：一步都没执行。"""
        pipeline = self.pipeline
        with mock.patch.object(pipeline.config, "enable_short_path", False), \
                mock.patch.object(pipeline.cot_planner, "plan", side_effect=self.unavailable("thinking")):
            return pipeline.run(self.CROSS_QUERY)

    def test_first_step_reaches_the_audit_when_the_second_fails_to_generate(self):
        attributes = set(vars(self.pipeline))
        result, degrade = self.run_plan(self.CROSS_PLAN, [self.PROJECT_SQL, self.unavailable()])

        self.assertEqual(degrade["failed_stage"], "sql_generation")
        self.assertEqual((result.degraded, result.degrade_reason, result.step_logs), (True, "model_unavailable", []))
        self.assertEqual(result.explored_sqls, [{"database": "pm_db", "sql": self.PROJECT_SQL}])
        self.assertEqual(result.denied_tables, [])
        self.assertEqual(set(vars(self.pipeline)), attributes, "部分状态跟着异常走，不留在共用的流水线对象上")

        summary = summary_of(result)
        self.assertEqual(summary.audit_sqls, [{"database": "pm_db", "sql": self.PROJECT_SQL, "kind": "explore"}])
        self.assertFalse(any(is_answer_sql(item) for item in summary.audit_sqls))
        self.assertEqual(_parse_steps([], summary.audit_sqls), [], "下次降级不会把半截的计划当答案重放")
        certified = _to_certified([
            {"query": self.CROSS_QUERY, "sqls": summary.audit_sqls, "tables": [], "user_id": "u", "created_at": ""}
        ])
        self.assertEqual(certified, [], "也不当认证范例")

        # 回答和 A2A 不变：和规划时就不可用的那种降级一模一样，第 1 步没进 steps
        self.assertEqual((summary.sqls, summary.step_logs, summary.execution_status), ([], [], "failed"))
        self.assertEqual(summary.data_part(), summary_of(self.run_failing_at_planning()).data_part())

    def test_plan_failing_before_any_step_runs_adds_nothing_to_the_audit(self):
        result = self.run_failing_at_planning()
        summary = summary_of(result)
        self.assertEqual((result.degraded, result.degrade_reason), (True, "model_unavailable"))
        self.assertEqual((result.explored_sqls, result.denied_tables), ([], []))
        self.assertEqual((summary.audit_sqls, summary.denied_tables), ([], []))

    def test_step_being_repaired_when_the_model_fails_is_audited_after_the_earlier_one(self):
        result, degrade = self.run_plan(
            self.CROSS_PLAN, [self.PROJECT_SQL, self.BROKEN_PO_SQL], repair_error=self.unavailable()
        )

        self.assertEqual(degrade["failed_stage"], "repair")
        self.assertEqual(result.step_logs, [])
        self.assertEqual(result.explored_sqls, [
            {"database": "pm_db", "sql": self.PROJECT_SQL},
            {"database": "erp_db", "sql": self.BROKEN_PO_SQL},
        ], "按步骤顺序；修复时出错的那一步记原来那条（没修好，和没降级时一样）")
        self.assertEqual([item["kind"] for item in summary_of(result).audit_sqls], ["explore", "explore"])

    def test_denied_step_before_the_failure_reaches_denied_tables(self):
        result, degrade = self.run_plan(
            self.INDEPENDENT_PLAN, [self.SUPPLIER_SQL, self.unavailable()], access=self.DENY_RATE
        )

        self.assertEqual(degrade["failed_stage"], "sql_generation")
        self.assertEqual(result.explored_sqls, [{"database": "erp_db", "sql": self.SUPPLIER_SQL}])
        (denied,) = result.denied_tables
        self.assertIn("on_time_rate", denied)

        summary = summary_of(result)
        self.assertEqual(summary.audit_sqls, [{"database": "erp_db", "sql": self.SUPPLIER_SQL, "kind": "explore"}])
        self.assertEqual(summary.denied_tables, [denied])

    def test_replayed_steps_stay_answers_next_to_the_executed_step(self):
        history = mock.Mock(return_value=[("erp_db", self.SUPPLIER_SQL)])
        result, _ = self.run_plan(
            self.CROSS_PLAN, [self.PROJECT_SQL, self.unavailable()], user_id="li", history=history
        )

        history.assert_called_once_with("li", self.CROSS_QUERY)
        self.assertEqual(result.degrade_reason, "model_unavailable_replayed_sql")
        self.assertEqual([log.final_sql for log in result.step_logs], [self.SUPPLIER_SQL])
        summary = summary_of(result)
        self.assertEqual(summary.audit_sqls, [
            {"database": "erp_db", "sql": self.SUPPLIER_SQL},
            {"database": "pm_db", "sql": self.PROJECT_SQL, "kind": "explore"},
        ], "重放出来的步骤和以前一样不带 kind（就是答案）")
        self.assertEqual(_parse_steps([], summary.audit_sqls), [("erp_db", self.SUPPLIER_SQL)])
        certified = _to_certified([
            {"query": self.CROSS_QUERY, "sqls": summary.audit_sqls, "tables": [], "user_id": "li", "created_at": ""}
        ])
        self.assertEqual([(item.database, item.sql) for item in certified], [("erp_db", self.SUPPLIER_SQL)])

        # 落库后 kind 还在；降级记录本来就不是重放的候选
        from ai_sql_agent.api.result_summary import apply_summary_to_audit

        store = SQLiteAuditStore(tempfile.mktemp(suffix=".db"))
        record = AuditRecord(trace_id="t-mid", caller="li", user_id="li", session_id="s", query=self.CROSS_QUERY)
        apply_summary_to_audit(summary, record)
        store.record(record)
        self.assertEqual(store.get_by_trace("t-mid")["sqls"], summary.audit_sqls)
        self.assertEqual(store.last_successful_sqls("li", self.CROSS_QUERY), [])

    def test_records_without_a_degrade_are_unchanged(self):
        result, degrade = self.run_plan(self.CROSS_PLAN, [self.PROJECT_SQL, self.PO_SQL])
        self.assertIsNone(degrade)
        self.assertEqual((result.explored_sqls, result.denied_tables), ([], []))
        self.assertEqual(summary_of(result).audit_sqls, [
            {"database": "pm_db", "sql": self.PROJECT_SQL},
            {"database": "erp_db", "sql": self.PO_SQL},
        ])

        # 被拒的那一步照旧留在 steps 里，名字照旧从报错里取
        result, degrade = self.run_plan(
            self.INDEPENDENT_PLAN, [self.SUPPLIER_SQL, self.COUNT_SQL], access=self.DENY_RATE
        )
        self.assertIsNone(degrade)
        self.assertEqual((result.explored_sqls, result.denied_tables), ([], []))
        summary = summary_of(result)
        self.assertEqual(summary.audit_sqls, [
            {"database": "erp_db", "sql": self.SUPPLIER_SQL},
            {"database": "pm_db", "sql": self.COUNT_SQL},
        ])
        self.assertEqual(summary.denied_tables, result.step_logs[0].denied_tables)
        self.assertEqual(summary.execution_status, "partial_success")


class AuditReplayLookupTest(unittest.TestCase):
    def setUp(self):
        self.store = SQLiteAuditStore(tempfile.mktemp(suffix=".db"))

    def _record(self, **overrides):
        payload = dict(
            trace_id="t",
            caller="li",
            user_id="li",
            session_id="s",
            query=QUERY,
            databases=["erp_db"],
            sqls=[{"database": "erp_db", "sql": CACHED_SQL}],
        )
        payload.update(overrides)
        self.store.record(AuditRecord(**payload))

    def test_returns_latest_successful_run(self):
        self._record(sqls=[{"database": "erp_db", "sql": "SELECT 1"}])
        self._record(sqls=[{"database": "erp_db", "sql": "SELECT 2"}])
        self.assertEqual(
            self.store.last_successful_sqls("li", QUERY), [("erp_db", "SELECT 2")]
        )

    def test_scoped_to_the_same_user(self):
        self._record()
        self.assertEqual(self.store.last_successful_sqls("someone", QUERY), [])

    def test_failed_and_degraded_runs_are_not_candidates(self):
        self._record(success=False)
        self._record(degraded=True, sqls=[{"database": "erp_db", "sql": "SELECT 9"}])
        self.assertEqual(self.store.last_successful_sqls("li", QUERY), [])

    def test_multi_step_cross_database_pairs_are_preserved(self):
        # 检索命中的库（databases）和每步实际执行的库可能不同，
        # 重放必须按步骤自带的库名，否则会把 SQL 打到错误的库上
        self._record(
            query="跨库问题",
            databases=["erp_db"],
            sqls=[
                {"database": "pm_db", "sql": "SELECT a"},
                {"database": "erp_db", "sql": "SELECT b"},
            ],
        )
        self.assertEqual(
            self.store.last_successful_sqls("li", "跨库问题"),
            [("pm_db", "SELECT a"), ("erp_db", "SELECT b")],
        )

    def test_legacy_rows_are_handled(self):
        """升级前写入的老记录：单库单步还能重放，跨库无法还原就放弃。"""
        import json
        import sqlite3

        conn = sqlite3.connect(self.store.db_path)
        conn.execute(
            "INSERT INTO ai_sql_audit_log "
            "(trace_id, created_at, caller, user_id, session_id, query, "
            " databases, sqls, success) VALUES (?,?,?,?,?,?,?,?,1)",
            (
                "legacy-1",
                "2026-08-18T00:00:00+00:00",
                "li",
                "li",
                "s",
                "老单库",
                json.dumps(["erp_db"]),
                json.dumps(["SELECT 1"]),
            ),
        )
        conn.execute(
            "INSERT INTO ai_sql_audit_log "
            "(trace_id, created_at, caller, user_id, session_id, query, "
            " databases, sqls, success) VALUES (?,?,?,?,?,?,?,?,1)",
            (
                "legacy-2",
                "2026-08-18T00:00:00+00:00",
                "li",
                "li",
                "s",
                "老跨库",
                json.dumps(["erp_db"]),
                json.dumps(["SELECT 1", "SELECT 2"]),
            ),
        )
        conn.commit()
        conn.close()

        self.assertEqual(
            self.store.last_successful_sqls("li", "老单库"), [("erp_db", "SELECT 1")]
        )
        self.assertEqual(self.store.last_successful_sqls("li", "老跨库"), [])


class DataQaDegradationTest(unittest.TestCase):
    def test_falls_back_to_rule_based_answer(self):
        import tempfile as tf
        from pathlib import Path

        from ai_sql_agent.memory import ConversationMemoryService, MemoryServiceConfig
        from ai_sql_agent.pipeline import DynamicSqlAgentService

        class BrokenQaClient:
            def answer(self, query, context):
                raise ModelServerError("模型服务错误：503", component="thinking")

        with tf.TemporaryDirectory() as temp_dir:
            memory = ConversationMemoryService(
                MemoryServiceConfig(
                    db_path=Path(temp_dir) / "memory.db",
                    embedding_dimensions=128,
                    vector_backend="none",
                    use_model_summarizer_when_available=False,
                    use_reranker_when_available=False,
                )
            )
            try:
                service = DynamicSqlAgentService(
                    Text2SQLPipeline(),
                    memory,
                    data_qa_client=BrokenQaClient(),
                    use_model_when_available=False,
                )
                result = service.run(
                    user_id="li", session_id="s1", query="什么是供应商名称？"
                )
                # 没有抛异常，而是给出了规则版答复
                self.assertTrue(result.answer)
                self.assertFalse(result.queried_database)
            finally:
                memory.close()


if __name__ == "__main__":
    unittest.main()
