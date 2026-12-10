"""
句柄回填展开成的 1000 个取值的 IN 列表，在 PostgreSQL 上跑（设计稿 pipeline-large-intermediate.md
§10 风险 7：本机只量过 SQLite）。

未配置 AI_SQL_PGVECTOR_DSN 时整体跳过；CI 的「SQL Agent (tests + gate smoke)」job 带着 pg16 服务和 DSN，
在那里跑。

- 在这个库里建一张临时表（2 万行，`order_no` 是主键、`job_key` 同样的取值但没有索引），跑完就删；
- SQL 和流水线里的一样来：第 1 步的结果登记成句柄 r1，取引用 `{{r1.order_no}}`，按 postgres 方言展开成
  1000 个字面量（700 个查得到、300 个查不到）；
- 展开后的 SQL 走 SQL Agent 真实的 PostgreSQL 执行路径（`PostgresMCPExecutor`：只读校验、只读事务、
  语句超时、服务端游标），核对查回来的正是那 700 行；
- 计时：另开一条连接，在只读事务里 `EXPLAIN (ANALYZE)` 每种跑 7 次，取规划时间和执行时间的中位数，
  每种打一行 `PG_IN_LIST_TIMING ...`（CI 日志里按这个前缀找）。50 个取值（字面量档）的一并量，做对照。

不对时间做断言：CI 机器的快慢说明不了什么。量的连接设了 30 秒的语句超时，执行器有自己的超时，
都只是防卡死。
"""
from __future__ import annotations

import json
import os
import statistics
import unittest
import uuid

DSN = os.getenv("AI_SQL_PGVECTOR_DSN", "")
requires_postgres = unittest.skipUnless(DSN, "未配置 AI_SQL_PGVECTOR_DSN，跳过 PostgreSQL 上的 IN 列表实测")

TABLE_ROWS = 20_000
RUNS = 7
PREFIX = "PG_IN_LIST_TIMING"


def _order(number: int) -> str:
    return f"SO-{number:05d}"


def _plan_times(plan) -> tuple[float, float, str]:
    """`EXPLAIN (ANALYZE, FORMAT JSON)` 的一行 → (规划毫秒, 执行毫秒, 最先碰到的扫描节点)。"""
    if isinstance(plan, str):
        plan = json.loads(plan)
    top = plan[0]
    scan, nodes = "", [top["Plan"]]
    while nodes and not scan:
        node = nodes.pop(0)
        if "Scan" in node.get("Node Type", ""):
            scan = node["Node Type"].replace(" ", "_")
        nodes.extend(node.get("Plans", []))
    return float(top["Planning Time"]), float(top["Execution Time"]), scan


@requires_postgres
class HandleInListOnPostgresTest(unittest.TestCase):
    DATABASE = "pg_in_list"

    @classmethod
    def setUpClass(cls):
        import psycopg

        cls.table = f"unittest_in_list_{uuid.uuid4().hex[:10]}"
        cls.setup_conn = psycopg.connect(DSN, autocommit=True)
        cls.addClassCleanup(cls.setup_conn.close)
        cls.addClassCleanup(cls.setup_conn.execute, f"DROP TABLE IF EXISTS {cls.table}")
        cls.setup_conn.execute(
            f"CREATE TABLE {cls.table} (order_no TEXT PRIMARY KEY, job_key TEXT NOT NULL, workshop TEXT NOT NULL)"
        )
        cls.setup_conn.execute(
            f"INSERT INTO {cls.table} "
            "SELECT 'SO-' || lpad(g::text, 5, '0'), 'SO-' || lpad(g::text, 5, '0'), 'W' || (g % 7) "
            f"FROM generate_series(1, {TABLE_ROWS}) AS g"
        )
        cls.setup_conn.execute(f"ANALYZE {cls.table}")
        info = cls.setup_conn.info.server_version
        cls.server = f"{info // 10000}.{info % 10000}"

    def setUp(self):
        from ai_sql_agent.execution import PostgresMCPExecutor

        self.executor = PostgresMCPExecutor(
            database=self.DATABASE, dsn=DSN, max_rows=1000, max_execution_seconds=30.0
        )
        self.addCleanup(self.executor.close)

    def handle_sql(self, column: str, found: int, missing: int) -> tuple[str, set[str], int]:
        """
        流水线那样得到的 SQL：上一步的结果登记成 r1，取 `column` 的引用，按 postgres 方言展开。
        返回 (展开后的 SQL, 应当查回来的 order_no, 展开成了几个取值)。
        """
        from ai_sql_agent.execution.objects import MCPExecutionResult
        from ai_sql_agent.pipeline.result_handles import HANDLE_MAX_BYTES, HandleTable

        hits = [_order(number) for number in range(1, TABLE_ROWS + 1, 28)][:found]
        self.assertEqual(len(hits), found)
        values = hits + [f"SO-X{number:04d}" for number in range(missing)]
        previous = MCPExecutionResult(
            database="erp_db", sql="SELECT order_no, job_key FROM sales_order", success=True,
            columns=["order_no", "job_key"], rows=[{"order_no": value, "job_key": value} for value in values],
            row_count=len(values),
        )
        handles = HandleTable()
        handles.register(previous, handle_id="r1")
        reference, offered = handles.reference("r1", column, dialect="postgres", max_bytes=HANDLE_MAX_BYTES)
        self.assertEqual(offered, len(values))
        template = f"SELECT order_no, workshop FROM {self.table} WHERE {column} IN ({reference}) ORDER BY order_no"
        expansion = handles.expand(template, dialect="postgres", max_bytes=HANDLE_MAX_BYTES)
        self.assertEqual(dict(expansion.counts), {f"r1.{column}": len(values)})
        self.assertNotIn("{{", expansion.sql)
        return expansion.sql, set(hits), len(values)

    def execute(self, sql: str):
        from ai_sql_agent.auth import authorization_scope
        from ai_sql_agent.execution import MCPExecutionRequest
        from ai_sql_agent.retrieval.access import ALLOW_ALL

        # 执行器入口有强制授权关卡，不绑作用域一律拒绝；这里验的是执行，权限用全放开策略排除掉
        with authorization_scope(ALLOW_ALL):
            return self.executor.execute(MCPExecutionRequest(database=self.DATABASE, sql=sql))

    def explain(self, sql: str) -> tuple[float, float, str]:
        """只读事务里 EXPLAIN (ANALYZE) 跑 RUNS 次：规划、执行时间的中位数（毫秒）和扫描方式。"""
        import psycopg

        conn = psycopg.connect(DSN, autocommit=False)
        try:
            conn.execute("SET TRANSACTION READ ONLY")
            conn.execute("SET LOCAL statement_timeout = '30s'")
            runs = [_plan_times(conn.execute(f"EXPLAIN (ANALYZE, FORMAT JSON) {sql}").fetchone()[0])
                    for _ in range(RUNS)]
        finally:
            conn.rollback()
            conn.close()
        return (
            statistics.median(run[0] for run in runs),
            statistics.median(run[1] for run in runs),
            runs[-1][2],
        )

    def test_thousand_value_in_list_runs_read_only_and_returns_exactly_the_matches(self):
        cases = [
            ("order_no", "indexed", 700, 300),
            ("job_key", "no_index", 700, 300),
            ("order_no", "indexed", 35, 15),
            ("job_key", "no_index", 35, 15),
        ]
        for column, index, found, missing in cases:
            with self.subTest(column=column, values=found + missing):
                sql, expected, values = self.handle_sql(column, found, missing)
                result = self.execute(sql)
                self.assertTrue(result.success, result.error)
                self.assertFalse(result.truncated)
                self.assertEqual(result.row_count, found)
                self.assertEqual({row["order_no"] for row in result.rows}, expected)

                planning, execution, scan = self.explain(sql)
                print(
                    f"{PREFIX} values={values} column={column} index={index} matched={found} "
                    f"planning_ms={planning:.3f} execution_ms={execution:.3f} scan={scan} runs={RUNS} "
                    f"table_rows={TABLE_ROWS} sql_bytes={len(sql.encode('utf-8'))} server={self.server}",
                    flush=True,
                )


if __name__ == "__main__":
    unittest.main()
