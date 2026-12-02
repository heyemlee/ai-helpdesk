"""
结果句柄（工具循环 PR3）：登记、按 SQL 去重、展开 `{{rK.列名}}`、交付的依赖闭包。

字面量用 sqlglot 解析回来核对，执行只用 SQLite 内存库，全部离线。
"""
import datetime
import itertools
import sqlite3
import unittest
import uuid
from decimal import Decimal

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

from ai_sql_agent.execution.objects import MCPExecutionResult
from ai_sql_agent.pipeline.result_handles import (
    HANDLE_MAX_VALUES,
    HandleError,
    HandleTable,
    normalize_sql,
)

DIALECTS = ("sqlite", "postgres", "mysql")

TRICKY = [
    "O'Brien",
    "back\\slash",
    "ends with backslash\\",
    "\\",
    "\\'",
    "x'); DROP TABLE t; --",
    "semi;colon",
    "line\nbreak",
    "中文取值",
    "",
]
"""单引号、反斜杠（含结尾的）、分号、换行、中文。MySQL 把反斜杠当转义符，结尾的反斜杠最要命。"""

_sql_ids = itertools.count(1)


def naive(*args):
    """不带时区的时间：Postgres 的 timestamp without time zone 取回来就是这样。"""
    return datetime.datetime(*args)  # noqa: DTZ001


def result(rows, columns=None, *, database="erp_db", sql=None, truncated=False, row_count=None):
    rows = [dict(row) for row in rows]
    if columns is None:
        columns = list(rows[0]) if rows else []
    return MCPExecutionResult(
        database=database,
        sql=sql or f"SELECT * FROM t WHERE id = {next(_sql_ids)}",
        success=True,
        columns=list(columns),
        rows=rows,
        row_count=len(rows) if row_count is None else row_count,
        truncated=truncated,
    )


def column_of(values, name="v", **kwargs):
    return result([{name: value} for value in values], [name], **kwargs)


def table_with(*results):
    table = HandleTable()
    for item in results:
        table.register(item)
    return table


def in_list(sql, dialect):
    """展开后的 SQL 解析回来：只有一条语句、一个 IN，返回 IN 里的取值（Python 值）和语法树。"""
    statements = sqlglot.parse(sql, read=dialect)
    assert len(statements) == 1, statements
    (node,) = list(statements[0].find_all(exp.In))
    return [item.to_py() for item in node.expressions], statements[0]


def round_trips(sql, dialect, expected):
    try:
        values, _ = in_list(sql, dialect)
    except (SqlglotError, AssertionError, ValueError):  # 解析不了、语句或 IN 不止一个：都算没对上
        return False
    return values == expected


class RefusalMixin:
    def refusal(self, call, *args, **kwargs) -> HandleError:
        with self.assertRaises(HandleError) as caught:
            call(*args, **kwargs)
        return caught.exception


class LiteralTest(unittest.TestCase):
    def test_tricky_strings_parse_back_unchanged_in_each_dialect(self):
        table = table_with(column_of(TRICKY + [None, "O'Brien"]))
        for dialect, operator in itertools.product(DIALECTS, ("IN", "NOT IN")):
            with self.subTest(dialect=dialect, operator=operator):
                sql = f"SELECT id FROM t WHERE v {operator} ({{{{r1.v}}}}) AND tail = 'end'"
                expanded = table.expand(sql, dialect=dialect).sql
                values, tree = in_list(expanded, dialect)
                self.assertEqual(values, TRICKY)
                # 字面量没有跑出去：IN 后面的条件原样还在，整条只有这两个条件
                where = tree.args["where"].this
                self.assertIsInstance(where, exp.And)
                self.assertEqual(where.expression.sql(dialect=dialect), "tail = 'end'")
                self.assertEqual(len(list(tree.find_all(exp.EQ))), 1)

    def test_naive_quoting_runs_away_on_mysql(self):
        """对照：只把单引号翻倍（`_as_sql_literals` 的写法），MySQL 里结尾的反斜杠会吃掉收尾的引号。"""
        value = "ends with backslash\\"
        doubled = "'" + value.replace("'", "''") + "'"
        sql = f"SELECT id FROM t WHERE v IN ({doubled}) AND tail = 'end'"
        self.assertTrue(round_trips(sql, "sqlite", [value]))
        self.assertFalse(round_trips(sql, "mysql", [value]))
        expanded = table_with(column_of([value])).expand(
            "SELECT id FROM t WHERE v IN ({{r1.v}}) AND tail = 'end'", dialect="mysql"
        )
        self.assertTrue(round_trips(expanded.sql, "mysql", [value]))

    def test_numbers_are_number_literals(self):
        values = [1, -5, 0, 2.5, -0.125, 1e-07, Decimal(1001), Decimal("12.50"), Decimal("-3.5"), Decimal("1E+3"),
                  2**70]
        expected = [1, -5, 0, Decimal("2.5"), Decimal("-0.125"), Decimal("1e-07"), 1001, Decimal("12.5"),
                    Decimal("-3.5"), 1000, 2**70]
        table = table_with(column_of(values))
        for dialect in DIALECTS:
            with self.subTest(dialect=dialect):
                expanded = table.expand("SELECT 1 FROM t WHERE v IN ({{r1.v}})", dialect=dialect).sql
                parsed, tree = in_list(expanded, dialect)
                self.assertEqual(parsed, expected)
                items = tree.find(exp.In).expressions
                self.assertFalse([node for node in items if isinstance(node, exp.Literal) and node.is_string])
        # Postgres 的 numeric 取回来是 Decimal：写成数字，不是带引号的 '1001'
        self.assertEqual(
            table_with(column_of([Decimal(1001), Decimal(1002)])).expand("SELECT 1 WHERE v IN ({{r1.v}})").sql,
            "SELECT 1 WHERE v IN (1001, 1002)",
        )

    def test_nulls_dropped_and_duplicates_kept_once_in_first_seen_order(self):
        table = table_with(column_of([3, None, 1, 3, 2, 1.0, Decimal("2.00"), None]))
        expansion = table.expand("SELECT * FROM t WHERE a IN ({{r1.v}})", dialect="sqlite")
        self.assertEqual(expansion.sql, "SELECT * FROM t WHERE a IN (3, 1, 2)")
        self.assertEqual(expansion.counts, {"r1.v": 3})
        self.assertEqual(expansion.depends_on, ("r1",))

    def test_dates_uuids_and_booleans(self):
        uid = uuid.UUID("12345678-1234-5678-1234-567812345678")
        table = table_with(
            column_of([
                datetime.date(2024, 1, 5),
                naive(2024, 1, 5, 10, 30),
                naive(2024, 1, 5, 10, 30, 0, 123000),
                datetime.time(8, 0),
                uid,
                "2024-01-05",
            ]),
            column_of([True, False, True]),
        )
        self.assertEqual(
            table.expand("SELECT * FROM t WHERE d IN ({{r1.v}})", dialect="postgres").sql,
            "SELECT * FROM t WHERE d IN ('2024-01-05', '2024-01-05 10:30:00', '2024-01-05 10:30:00.123000', "
            "'08:00:00', '12345678-1234-5678-1234-567812345678')",
        )
        for dialect in DIALECTS:
            with self.subTest(dialect=dialect):
                self.assertEqual(
                    table.expand("SELECT * FROM t WHERE b IN ({{r2.v}})", dialect=dialect).sql,
                    "SELECT * FROM t WHERE b IN (TRUE, FALSE)",
                )

    def test_sql_without_references_is_unchanged(self):
        table = table_with(column_of([1]))
        for sql in (
            "SELECT * FROM t WHERE a IN (1, 2)",
            "SELECT * FROM t WHERE doc @> '{\"a\": {\"b\": 1}}'",
            "SELECT '{{1,2},{3,4}}'::int[] FROM t",
            "SELECT * FROM t WHERE tpl = '{{name}}'",
        ):
            with self.subTest(sql=sql):
                expansion = table.expand(sql, dialect="postgres")
                self.assertEqual((expansion.sql, expansion.depends_on, dict(expansion.counts)), (sql, (), {}))

    def test_several_references(self):
        table = table_with(column_of(["a", "b"], name="x"), column_of([7, 8, 7], name="Y"))
        expansion = table.expand(
            "SELECT * FROM t WHERE a IN ({{r2.y}}) AND b NOT IN ({{ r1 . x }}) AND c in ({{R2.Y}})", dialect="sqlite"
        )
        self.assertEqual(expansion.sql, "SELECT * FROM t WHERE a IN (7, 8) AND b NOT IN ('a', 'b') AND c in (7, 8)")
        self.assertEqual(expansion.depends_on, ("r2", "r1"))
        self.assertEqual(dict(expansion.counts), {"r2.Y": 2, "r1.x": 2})

    def test_allowed_positions(self):
        table = table_with(column_of([1, 2]))
        for sql in (
            "WITH x AS (SELECT * FROM t WHERE a IN ({{r1.v}})) SELECT * FROM x",
            "SELECT * FROM t WHERE b IN (SELECT b FROM u WHERE a NOT IN ({{r1.v}}))",
            "SELECT a, COUNT(*) FROM t GROUP BY a HAVING a IN ({{r1.v}})",
            "SELECT CASE WHEN a IN ({{r1.v}}) THEN 1 ELSE 0 END FROM t",
            "SELECT * FROM t JOIN u ON u.id = t.id AND u.k IN ({{r1.v}})",
            "SELECT a IN ({{r1.v}}) AS listed FROM t",
            "SELECT * FROM t WHERE a IN ( /* 上一步的单号 */ {{r1.v}} )",
            'SELECT * FROM t WHERE a IN ({{r1."v"}})',
        ):
            with self.subTest(sql=sql):
                self.assertIn("1, 2", table.expand(sql, dialect="sqlite").sql)


class SqliteExecutionTest(unittest.TestCase):
    """展开后的 SQL 在 SQLite 内存库里真跑一次。"""

    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.execute(
            "CREATE TABLE inbound (po_no TEXT, qty INTEGER, line_no INTEGER, weight REAL, "
            "received TEXT, received_at TEXT, urgent INTEGER)"
        )
        rows = [(po, qty, n, n * 0.5, "2024-01-05", "2024-01-05 10:30:00", n % 2)
                for n, (po, qty) in enumerate([(value, 10) for value in TRICKY] + [("PO-OTHER", 99)], start=1)]
        self.db.executemany("INSERT INTO inbound VALUES (?, ?, ?, ?, ?, ?, ?)", rows)

    def run_sql(self, sql):
        return self.db.execute(sql).fetchall()

    def test_in_and_not_in_with_tricky_strings_and_nulls(self):
        # 上一步（ERP）的单号：带 NULL、重复，还有一个入库表里没有的
        table = table_with(column_of(TRICKY + [None, "O'Brien", "PO-MISSING"], name="po_no"))
        listed = table.expand(
            "SELECT po_no, SUM(qty) FROM inbound WHERE po_no IN ({{r1.po_no}}) GROUP BY po_no ORDER BY po_no",
            dialect="sqlite",
        )
        self.assertEqual(self.run_sql(listed.sql), sorted((value, 10) for value in TRICKY))
        # NULL 去掉了，NOT IN 才不会一行都不剩
        others = table.expand("SELECT po_no FROM inbound WHERE po_no NOT IN ({{r1.po_no}})", dialect="sqlite")
        self.assertEqual(self.run_sql(others.sql), [("PO-OTHER",)])
        self.assertEqual(self.run_sql("SELECT COUNT(*) FROM inbound")[0][0], len(TRICKY) + 1)

    def test_numbers_dates_and_booleans_compare_right(self):
        table = table_with(
            column_of([Decimal(2), Decimal("3.0"), 4], name="line_no"),
            column_of([1.0, 1.5], name="weight"),
            column_of([datetime.date(2024, 1, 5)], name="received"),
            column_of([naive(2024, 1, 5, 10, 30)], name="received_at"),
            column_of([True], name="urgent"),
        )

        def count(where):
            return self.run_sql(table.expand(f"SELECT COUNT(*) FROM inbound WHERE {where}", dialect="sqlite").sql)[0][0]

        self.assertEqual(count("line_no IN ({{r1.line_no}})"), 3)
        self.assertEqual(count("weight IN ({{r2.weight}})"), 2)
        self.assertEqual(count("received IN ({{r3.received}})"), len(TRICKY) + 1)
        self.assertEqual(count("received_at IN ({{r4.received_at}})"), len(TRICKY) + 1)
        urgent = self.run_sql("SELECT SUM(urgent = 1), SUM(urgent = 0) FROM inbound")[0]
        self.assertEqual((count("urgent IN ({{r5.urgent}})"), count("urgent NOT IN ({{r5.urgent}})")), urgent)


class RefusalTest(RefusalMixin, unittest.TestCase):
    def test_unknown_handle(self):
        table = table_with(column_of([1]), column_of([2]))
        error = self.refusal(table.expand, "SELECT * FROM t WHERE a IN ({{r9.v}})")
        self.assertEqual(error.code, "unknown_handle")
        self.assertIn("r1、r2", str(error))
        self.assertIn("还没有", str(self.refusal(HandleTable().expand, "SELECT * FROM t WHERE a IN ({{r1.v}})")))

    def test_unknown_column_lists_the_columns(self):
        table = table_with(result([{"po_no": "P1", "qty": 1}]))
        error = self.refusal(table.expand, "SELECT * FROM t WHERE a IN ({{r1.order_no}})")
        self.assertEqual(error.code, "unknown_column")
        self.assertIn("po_no、qty", str(error))

    def test_column_matching(self):
        # 精确匹配优先；不区分大小写时要唯一
        table = table_with(result([{"id": 1, "ID": 2, "PO_No": "P1"}]))
        self.assertIn("IN (1)", table.expand("SELECT 1 WHERE a IN ({{r1.id}})").sql)
        self.assertIn("IN (2)", table.expand("SELECT 1 WHERE a IN ({{r1.ID}})").sql)
        self.assertEqual(dict(table.expand("SELECT 1 WHERE a IN ({{r1.po_no}})").counts), {"r1.PO_No": 1})
        error = self.refusal(table.expand, "SELECT 1 WHERE a IN ({{r1.Id}})")
        self.assertEqual(error.code, "ambiguous_column")
        self.assertIn("id、ID", str(error))
        # 结果里两列同名（`SELECT a.id, b.id`），行里只剩一个值：分不清
        duplicated = table_with(result([{"id": 1}], ["id", "id"]))
        self.assertEqual(self.refusal(duplicated.expand, "SELECT 1 WHERE a IN ({{r1.id}})").code, "ambiguous_column")

    def test_truncated_handle(self):
        cut = table_with(column_of([1, 2], truncated=True))
        error = self.refusal(cut.expand, "SELECT * FROM t WHERE a IN ({{r1.v}})")
        self.assertEqual(error.code, "truncated_handle")
        self.assertIn("截断", str(error))
        partial = table_with(column_of([1, 2], row_count=300))
        error = self.refusal(partial.expand, "SELECT * FROM t WHERE a IN ({{r1.v}})")
        self.assertEqual(error.code, "truncated_handle")
        self.assertIn("共 300 行", str(error))

    def test_empty_handle_explains_in_and_not_in(self):
        for table in (table_with(result([], [])), table_with(column_of([None, None]))):
            for operator in ("IN", "NOT IN"):
                with self.subTest(rows=len(next(iter(table)).result.rows), operator=operator):
                    error = self.refusal(table.expand, f"SELECT * FROM t WHERE a {operator} ({{{{r1.v}}}})")
                    self.assertEqual(error.code, "empty_handle")
                    self.assertIn("用 IN 的话", str(error))
                    self.assertIn("答案就是没有", str(error))
                    self.assertIn("用 NOT IN 的话", str(error))
                    self.assertIn("不筛选", str(error))

    def test_too_many_values(self):
        table = table_with(
            column_of([1, 2, 3, 3, 2]), column_of(range(HANDLE_MAX_VALUES)), column_of(range(HANDLE_MAX_VALUES + 1))
        )
        self.assertEqual(table.expand("SELECT 1 WHERE a IN ({{r1.v}})", max_values=3).counts, {"r1.v": 3})
        error = self.refusal(table.expand, "SELECT 1 WHERE a IN ({{r1.v}})", max_values=2)
        self.assertEqual(error.code, "too_many_values")
        self.assertIn("3 个取值，超过上限 2", str(error))
        self.assertEqual(HANDLE_MAX_VALUES, 1000)
        self.assertEqual(table.expand("SELECT 1 WHERE a IN ({{r2.v}})").counts, {"r2.v": 1000})
        self.assertEqual(self.refusal(table.expand, "SELECT 1 WHERE a IN ({{r3.v}})").code, "too_many_values")

    def test_unsupported_values(self):
        for value in (b"\x00\x01", bytearray(b"x"), memoryview(b"x"), {"a": 1}, [1, 2], datetime.timedelta(days=1),
                      float("nan"), float("inf"), Decimal("NaN"), Decimal("Infinity"), "nul\x00byte"):
            with self.subTest(value=value):
                table = table_with(column_of(["ok", value]))
                error = self.refusal(table.expand, "SELECT 1 WHERE a IN ({{r1.v}})")
                self.assertEqual(error.code, "unsupported_value")

    def test_reference_outside_an_in_list(self):
        table = table_with(column_of([1, 2]))
        for sql in (
            "SELECT * FROM t WHERE a = {{r1.v}}",
            "SELECT {{r1.v}} FROM t",
            "SELECT * FROM {{r1.v}}",
            "SELECT * FROM t WHERE note = 'see {{r1.v}}'",
            "SELECT * FROM t WHERE a IN (\"{{r1.v}}\")",
            "SELECT * FROM t WHERE a IN ({{r1.v}}, 5)",
            "SELECT * FROM t WHERE a IN (({{r1.v}}))",
            "SELECT * FROM t WHERE {{r1.v}} IN (1, 2)",
            "SELECT * FROM t WHERE a IN (t.{{r1.v}})",
            "SELECT * FROM t WHERE a IN (SELECT {{r1.v}})",
            "SELECT * FROM t -- {{r1.v}}\nWHERE a IN (1)",
            # 一处对、一处不对：整条都不展开
            "SELECT * FROM t WHERE a IN ({{r1.v}}) AND b = {{r1.v}}",
        ):
            with self.subTest(sql=sql):
                error = self.refusal(table.expand, sql, dialect="sqlite")
                self.assertEqual(error.code, "bad_position")
                self.assertIn("IN ( ) 或 NOT IN ( )", str(error))
                self.assertIn("IN ({{r1.v}})", str(error))

    def test_malformed_reference(self):
        table = table_with(column_of([1]))
        for sql in (
            "SELECT * FROM t WHERE a IN ({{r1}})",
            "SELECT * FROM t WHERE a IN ({{r1.}})",
            "SELECT * FROM t WHERE a IN ({{r1. }})",
            "SELECT * FROM t WHERE a IN ({{r1.v})",
            "SELECT * FROM t WHERE a IN ({{r1 v}})",
        ):
            with self.subTest(sql=sql):
                error = self.refusal(table.expand, sql)
                self.assertEqual(error.code, "bad_reference")
                self.assertIn("{{rK.列名}}", str(error))

    def test_unparsable_sql(self):
        table = table_with(column_of([1]))
        error = self.refusal(table.expand, "SELECT * FROM t WHERE a IN ({{r1.v}}) AND", dialect="sqlite")
        self.assertEqual(error.code, "unparsable_sql")
        self.assertNotIn("\x1b", str(error))


class DedupTest(RefusalMixin, unittest.TestCase):
    def test_same_sql_returns_the_original_handle(self):
        table = HandleTable()
        rows = [{"po_no": "P1"}]
        first = table.register(
            result(rows, sql="SELECT po_no FROM po WHERE status = 'open'"), purpose="未结的单", turn=1, dialect="sqlite"
        )
        same = "select  po_no\nfrom po -- 只要未结的\nwhere status = 'open'"
        self.assertIs(table.find("erp_db", same, dialect="sqlite"), first)
        again = table.register(result(rows, sql=same), purpose="再查一次", turn=3, dialect="sqlite")
        self.assertIs(again, first)
        self.assertEqual((len(table), again.purpose, again.turn), (1, "未结的单", 1))
        # 换了库、字符串大小写不同，都不算同一条
        self.assertIsNone(table.find("wms_db", same, dialect="sqlite"))
        self.assertIsNone(table.find("erp_db", "SELECT po_no FROM po WHERE status = 'OPEN'", dialect="sqlite"))
        second = table.register(result(rows, sql="SELECT po_no FROM po WHERE status = 'OPEN'"), dialect="sqlite")
        self.assertEqual([handle.id for handle in table], ["r1", "r2"])
        self.assertIs(table.get(" R2 "), second)

    def test_normalize_falls_back_to_collapsed_whitespace(self):
        self.assertEqual(normalize_sql("SELECT  *\n  FROM t WHERE (a = 1", "sqlite"), "SELECT * FROM t WHERE (a = 1")
        first, second = (normalize_sql(sql, "postgres") for sql in ("select a  from t", "SELECT a FROM t /* x */"))
        self.assertEqual(first, second)

    def test_register_rejects_failures_and_unknown_dependencies(self):
        table = HandleTable()
        failed = MCPExecutionResult(database="erp_db", sql="SELECT 1", success=False, error="no such table")
        with self.assertRaises(ValueError):
            table.register(failed)
        with self.assertRaises(ValueError):
            table.register(result([{"a": 1}]), depends_on=["r1"])
        self.assertEqual(len(table), 0)


class ClosureTest(RefusalMixin, unittest.TestCase):
    def ids(self, handles):
        return [handle.id for handle in handles]

    def test_cross_database_chain(self):
        table = HandleTable()
        first = result([{"po_no": "P1"}, {"po_no": "P2"}], sql="SELECT po_no FROM po")
        table.register(first, purpose="未结采购单", turn=1)
        step2 = table.expand("SELECT job_no FROM job WHERE po_no IN ({{r1.po_no}})", dialect="sqlite")
        r2 = table.register(result([{"job_no": "J1"}], database="mes_db", sql=step2.sql),
                            purpose="对应的工单", depends_on=step2.depends_on, turn=2)
        step3 = table.expand("SELECT job_no, SUM(qty) FROM inbound WHERE job_no IN ({{r2.job_no}}) GROUP BY job_no")
        r3 = table.register(result([{"job_no": "J1", "qty": 5}], database="wms_db", sql=step3.sql),
                            purpose="入库数量", depends_on=step3.depends_on, turn=3)
        self.assertEqual((r2.sql, r2.depends_on, r2.database, r2.turn),
                         ("SELECT job_no FROM job WHERE po_no IN ('P1', 'P2')", ("r1",), "mes_db", 2))
        self.assertEqual(r3.depends_on, ("r2",))
        self.assertEqual(self.ids(table.closure(["r3"])), ["r1", "r2", "r3"])
        self.assertEqual(self.ids(table.closure(["r1", "r3"])), ["r1", "r2", "r3"])

    def test_order_with_several_handles(self):
        table = HandleTable()
        for _ in range(2):
            table.register(column_of([1]))                       # r1、r2 互不依赖
        table.register(column_of([2]), depends_on=["r2", "r1"])   # r3：SQL 里先引用了 r2
        table.register(column_of([3]), depends_on=["r1"])         # r4
        table.register(column_of([4]), depends_on=["r2"])         # r5
        # 没列出的依赖按执行的先后，模型列出的顺序保留，答案在最后
        self.assertEqual(self.ids(table.closure(["r3"])), ["r1", "r2", "r3"])
        self.assertEqual(self.ids(table.closure(["r2", "r1", "r3"])), ["r2", "r1", "r3"])
        self.assertEqual(self.ids(table.closure(["r4", "r5"])), ["r1", "r4", "r2", "r5"])
        self.assertEqual(self.ids(table.closure(["r5", "r4"])), ["r2", "r5", "r1", "r4"])
        self.assertEqual(self.ids(table.closure(["r4", "r1", "r4"])), ["r1", "r4"])
        self.assertEqual(self.ids(table.closure(["r2"])), ["r2"])

    def test_errors(self):
        table = HandleTable()
        table.register(column_of([1]))
        table.register(column_of([2]), depends_on=["r1"])
        table.register(column_of([3]), depends_on=["r2"])
        self.assertEqual(self.refusal(table.closure, []).code, "empty_submit")
        self.assertEqual(self.refusal(table.closure, ["r1", "r9"]).code, "unknown_handle")
        error = self.refusal(table.closure, ["r2", "r1"])
        self.assertEqual(error.code, "answer_is_dependency")
        self.assertIn("r2 引用了它", str(error))
        # 间接引用也算：r3 → r2 → r1
        error = self.refusal(table.closure, ["r3", "r1"])
        self.assertEqual(error.code, "answer_is_dependency")
        self.assertIn("r2 引用了它", str(error))


if __name__ == "__main__":
    unittest.main()
