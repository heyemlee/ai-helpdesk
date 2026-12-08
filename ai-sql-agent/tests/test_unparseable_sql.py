"""
生成的 SQL 解析不了：不执行，但不是越权。

复现的是流水线评测 A/B 第三轮的 q074「统计所有物料的在库数量合计」（两轮都这样）：coder 用 SQLite 的
空值安全等于 `a IS b` 做联接，SQLite 认得，sqlglot 认不出。以前预判把「解析不了」包成
「没有访问权限……请联系管理员申请该表的查询权限」：不进修复回路，记成越权（`ACCESS_DENIED`、
`status=denied`），报错的碎片还被当成表名进了审计的 `denied_tables`，报错里带着终端下划线码。

现在：照样不执行（解析不了就拒），报错说清是 SQL 无法解析、不用申请权限，不记越权；流水线带着
这句报错进修复回路让 coder 重写，改写出来的照样过执行器的关卡。工具循环那边在 test_agent_loop.py。
"""
from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ai_sql_agent.api.result_summary import parse_denied_tables
from ai_sql_agent.auth import DataPolicy, authorization_scope, check_sql_access
from ai_sql_agent.catalog.service import DataCatalog
from ai_sql_agent.core import get_settings, reload_settings
from ai_sql_agent.core.metrics import ACCESS_DENIED, SQL_EXECUTIONS
from ai_sql_agent.execution import MCPExecutionRequest, SQLiteMCPExecutor
from ai_sql_agent.generation.objects import SqlGenerationResult
from ai_sql_agent.generation.sql_generator import SqlGenerator
from ai_sql_agent.pipeline import Text2SQLPipeline
from ai_sql_agent.pipeline.demo_data import create_wms_demo_database
from ai_sql_agent.planning.objects import CotPlanningResult, CotPlanningStep

QUERY = "统计所有物料的在库数量合计"

# q074 那条 SQL 的样子（换成演示库 wms_db 的表）。`IS` 是 SQLite 的空值安全等于
IS_JOIN_SQL = """WITH latest_snapshots AS (
    SELECT material_code, MAX(snapshot_date) AS latest_snapshot_date
    FROM stock_snapshot
    GROUP BY material_code
)
SELECT SUM(s.on_hand_qty) AS total_on_hand_qty
FROM stock_snapshot AS s
JOIN latest_snapshots AS l
    ON s.material_code IS l.material_code
   AND s.snapshot_date = l.latest_snapshot_date"""
FIXED_SQL = IS_JOIN_SQL.replace("s.material_code IS l.material_code", "s.material_code = l.material_code")
# 修复时改出来的、仍然解析不了的两种写法（SQLite 照样认得）
STILL_IS_SQL = IS_JOIN_SQL.replace("s.material_code IS l.material_code", "l.material_code IS s.material_code")
IS_NOT_SQL = IS_JOIN_SQL.replace(
    "s.material_code IS l.material_code", "NOT (s.material_code IS NOT l.material_code)"
)


def _count(counter, **labels) -> float:
    return counter._values.get(tuple(sorted(labels.items())), 0.0)


def _assert_parse_message(case: unittest.TestCase, message: str) -> None:
    """说清是 SQL 无法解析、没有执行、不用申请权限；不像越权，也不带终端控制码。"""
    case.assertIn("生成的 SQL 无法解析，没有执行", message)
    case.assertIn("不用申请权限", message)
    case.assertNotIn("没有访问权限", message)
    case.assertNotIn("申请该表", message)
    case.assertNotIn("\x1b", message)
    case.assertNotIn("\n", message)


class DecisionTest(unittest.TestCase):
    def test_is_join_is_unparseable_not_denied(self):
        decision = check_sql_access(
            DataPolicy.full_access(), database="wms_db", sql=IS_JOIN_SQL, dialect="sqlite"
        )
        self.assertFalse(decision.allowed, "解析不了照样拒")
        self.assertEqual(
            (decision.denied_tables, decision.denied_columns, decision.denied_internal,
             decision.denied_functions, decision.unverifiable),
            ((), (), (), (), ()),
        )
        # 说得出哪里认不出：第几行第几列、哪个词
        self.assertIn("第 9 行", decision.unparseable)
        self.assertIn("「IS」", decision.unparseable)
        _assert_parse_message(self, decision.audit_error)
        self.assertIn("「IS」", decision.audit_error)

    def test_other_unparseable_shapes_use_the_same_wording(self):
        for sql in ("SELECT ((( FROM", "SELECT 1; SELECT 2", "SELECT a FROM t WHERE b < 0.8`"):
            with self.subTest(sql=sql):
                decision = check_sql_access(DataPolicy.full_access(), database="db", sql=sql, dialect="sqlite")
                self.assertFalse(decision.allowed)
                self.assertTrue(decision.unparseable)
                _assert_parse_message(self, decision.audit_error)

    def test_a_real_denial_keeps_its_wording(self):
        decision = check_sql_access(
            DataPolicy(allow_tables=("wms_db.material",)), database="wms_db", sql=FIXED_SQL, dialect="sqlite"
        )
        self.assertEqual(decision.unparseable, "")
        self.assertEqual(decision.denied_tables, ("stock_snapshot",))
        self.assertIn("没有访问权限：stock_snapshot", decision.audit_error)

    def test_summary_and_catalog_do_not_read_it_as_a_denial(self):
        message = check_sql_access(
            DataPolicy.full_access(), database="wms_db", sql=IS_JOIN_SQL, dialect="sqlite"
        ).audit_error
        # 审计的 denied_tables 从报错里按「没有访问权限：」取表名
        self.assertEqual(parse_denied_tables(message), [])
        # 数据目录的预览按「没有访问权限 / 授权上下文」判成 403。`_execution_error` 只看报错文字
        error = DataCatalog._execution_error(None, "wms_db", "stock_snapshot", message)
        self.assertEqual((error.code, error.status), ("failed", 502))


class GateTest(unittest.TestCase):
    """执行器入口的关卡：照样不执行，但不打越权的指标。"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = create_wms_demo_database(Path(tmp.name) / "wms.db")
        self.executor = SQLiteMCPExecutor(database="wms_db", db_path=self.db_path)

    def execute(self, sql: str, policy=None):
        with authorization_scope(policy or DataPolicy.full_access(), caller="test"):
            return self.executor.execute(MCPExecutionRequest(database="wms_db", sql=sql))

    def test_sqlite_itself_accepts_the_is_join(self):
        """拒它纯粹是因为关卡看不懂：SQLite 自己跑得出来，结果和改成 `=` 的一样。"""
        with sqlite3.connect(self.db_path) as connection:
            (is_join,) = connection.execute(IS_JOIN_SQL).fetchone()
            (fixed,) = connection.execute(FIXED_SQL).fetchone()
        self.assertEqual(is_join, fixed)
        self.assertGreater(fixed, 0)

    def test_gate_refuses_without_counting_a_denial(self):
        denied_before = _count(ACCESS_DENIED, database="wms_db")
        result = self.execute(IS_JOIN_SQL)
        self.assertFalse(result.success)
        self.assertEqual((result.rows, result.row_count), ([], 0))
        _assert_parse_message(self, result.error)
        self.assertEqual(_count(ACCESS_DENIED, database="wms_db"), denied_before)

        # 对照：真的越权照旧记
        denied = self.execute(FIXED_SQL, DataPolicy(allow_tables=("wms_db.material",)))
        self.assertIn("没有访问权限", denied.error)
        self.assertEqual(_count(ACCESS_DENIED, database="wms_db"), denied_before + 1)


class _ScriptedCoder:
    """修复用的 coder：按脚本回 SQL，记下每次收到的提示词。"""

    def __init__(self, replies: list[str]):
        self.replies = list(replies)
        self.prompts: list[str] = []

    def model_available(self) -> bool:
        return True

    def generate_sql(self, prompt: str) -> str:
        self.prompts.append(prompt)
        return self.replies.pop(0)

    @staticmethod
    def clean_sql(raw: str) -> str:
        return raw.strip()


class PipelineRepairTest(unittest.TestCase):
    """流水线：解析不了的那一步进修复回路，coder 带着报错重写。"""

    pipeline: Text2SQLPipeline

    @classmethod
    def setUpClass(cls):
        reload_settings()
        if get_settings().has_model_credentials:
            raise unittest.SkipTest("配着模型凭证：抽词和语义自检会发真实请求，这组只在离线环境跑")
        cls.pipeline = Text2SQLPipeline()
        cls.addClassCleanup(cls.pipeline.close)
        (database,) = [item for item in cls.pipeline.databases if item.name == "wms_db"]
        with sqlite3.connect(database.db_path) as connection:
            (cls.expected_total,) = connection.execute(FIXED_SQL).fetchone()

    def run_query(self, repair_replies: list[str]):
        """规划成 wms_db 的一步，生成 q074 那条 `IS` 联接；修复按 `repair_replies` 回。"""
        pipeline = self.pipeline

        def fixed_plan(pipeline_self, prepared):
            return CotPlanningResult(user_query=QUERY, prompt="", raw_output="", steps=[
                CotPlanningStep(step_no=1, database="wms_db", processing_objects="stock_snapshot",
                                operation_instruction="按物料取最新快照，合计在库数量",
                                output_target="在库数量合计"),
            ])

        def generate(generator_self, cot_step, **kwargs):
            return SqlGenerationResult(database=cot_step.database, prompt="", raw_output=IS_JOIN_SQL,
                                       sql=IS_JOIN_SQL)

        executed = []
        execute = pipeline.mcp_router.execute

        def spy(request):
            result = execute(request)
            executed.append((request["sql"] if isinstance(request, dict) else request.sql, result))
            return result

        coder = _ScriptedCoder(repair_replies)
        before = {
            "denied": _count(ACCESS_DENIED, database="wms_db"),
            "status_denied": _count(SQL_EXECUTIONS, database="wms_db", status="denied"),
            "status_unparseable": _count(SQL_EXECUTIONS, database="wms_db", status="unparseable"),
        }
        with mock.patch.object(Text2SQLPipeline, "_plan", fixed_plan), \
                mock.patch.object(SqlGenerator, "generate", generate), \
                mock.patch.object(pipeline.sql_repair, "coder_client", coder), \
                mock.patch.object(pipeline.mcp_router, "execute", spy):
            result = pipeline.run(QUERY)

        # 越权的指标一次都没记；预判那一次记成 unparseable
        self.assertEqual(_count(ACCESS_DENIED, database="wms_db"), before["denied"])
        self.assertEqual(_count(SQL_EXECUTIONS, database="wms_db", status="denied"), before["status_denied"])
        self.assertEqual(
            _count(SQL_EXECUTIONS, database="wms_db", status="unparseable"), before["status_unparseable"] + 1
        )
        self.assertEqual(coder.replies, [], "给定的每条改写都该用上")
        # 原来那条 IS 联接在预判就停下了，没交给执行器
        self.assertNotIn(IS_JOIN_SQL, [sql for sql, _ in executed])
        return result, coder, executed

    def test_repair_rewrites_the_join_and_answers(self):
        result, coder, executed = self.run_query([FIXED_SQL])

        (log,) = result.step_logs
        self.assertTrue(log.execution_result["success"], log.execution_result["error"])
        self.assertEqual(log.execution_result["rows"], [{"total_on_hand_qty": self.expected_total}])
        self.assertEqual((log.sql, log.final_sql), (IS_JOIN_SQL, FIXED_SQL))
        self.assertEqual(log.denied_tables, [])
        (attempt,) = log.repair_attempts
        self.assertTrue(attempt["success"])
        self.assertEqual((attempt["original_sql"], attempt["repaired_sql"]), (IS_JOIN_SQL, FIXED_SQL))

        # coder 是带着这句报错重写的
        (prompt,) = coder.prompts
        self.assertIn(IS_JOIN_SQL, prompt)
        self.assertIn("生成的 SQL 无法解析，没有执行（第 9 行第 25 列附近的「IS」", prompt)
        self.assertEqual([sql for sql, item in executed if item.success], [FIXED_SQL])

        summary = _summary_of(result)
        self.assertEqual(summary.denied_tables, [])
        self.assertEqual((summary.repaired_steps, summary.execution_status), (1, "success"))
        self.assertEqual(summary.audit_sqls, [{"database": "wms_db", "sql": FIXED_SQL}])

    def test_still_unparseable_after_repair_fails_honestly(self):
        result, coder, executed = self.run_query([STILL_IS_SQL, IS_NOT_SQL])

        (log,) = result.step_logs
        self.assertFalse(log.execution_result["success"])
        self.assertEqual(log.execution_result["rows"], [])
        _assert_parse_message(self, log.execution_result["error"])
        self.assertEqual(log.denied_tables, [])

        # 两次改写都还是解析不了：执行器的关卡照样不执行，报错同样说清
        self.assertEqual([attempt["repaired_sql"] for attempt in log.repair_attempts], [STILL_IS_SQL, IS_NOT_SQL])
        for attempt in log.repair_attempts:
            self.assertFalse(attempt["success"])
            _assert_parse_message(self, attempt["error_after_repair"])
        self.assertEqual([sql for sql, _ in executed], [STILL_IS_SQL, IS_NOT_SQL])
        for _, item in executed:
            self.assertFalse(item.success)
            self.assertEqual((item.rows, item.row_count), ([], 0))
        # 第二次是带着第一次改写的报错重写的
        self.assertIn(STILL_IS_SQL, coder.prompts[1])

        summary = _summary_of(result)
        self.assertEqual(summary.denied_tables, [])
        self.assertEqual(summary.execution_status, "failed")


def _summary_of(result):
    """和 /query、A2A 同一套汇总（审计的 denied_tables 从这里出）。"""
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


if __name__ == "__main__":
    unittest.main()
