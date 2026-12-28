"""查一条具体记录时，语义层登记的 `read_with` 字段由程序补上，不靠模型记得。"""
import unittest
from unittest import mock

from ai_sql_agent.core.record_numbers import delegated_question
from ai_sql_agent.generation.coder_client import CoderModelClient
from ai_sql_agent.pipeline import Text2SQLPipeline
from ai_sql_agent.pipeline.companions import with_companions
from ai_sql_agent.semantic import validate_semantic_layer
from ai_sql_agent.semantic.objects import DatabaseSemantics, SemanticLayer

LAYER = SemanticLayer(databases={"erp_db": DatabaseSemantics(name="erp_db", tables={
    "orders": {"columns": {"order_no": {"description": "订单号。"}, "delivery_date": {"read_with": ["order_status"]},
                           "order_status": {}, "model": {"description": "型号。"}}},
    "order_item": {"columns": {"order_no": {"description": "订单号。"}, "model": {"description": "型号。"}}},
})})


class Access:
    def __init__(self, *denied):
        self.denied = denied

    def allows_column(self, database, table, column):
        return column not in self.denied


def rewrite(sql, *, denied=(), dialect="sqlite"):
    return with_companions(sql, database="erp_db", dialect=dialect, semantic=LAYER, access=Access(*denied))


ADDED = [
    ("SELECT order_no, delivery_date\nFROM orders\nWHERE order_no = 'J26-00810';",
     "SELECT order_no, delivery_date, order_status FROM orders WHERE order_no = 'J26-00810'"),
    ("SELECT delivery_date AS planned FROM orders WHERE order_no = 'J26-1' ORDER BY planned LIMIT 5",
     "SELECT delivery_date AS planned, order_status FROM orders WHERE order_no = 'J26-1' ORDER BY planned LIMIT 5"),
    ("SELECT o.delivery_date, i.model FROM orders AS o JOIN order_item AS i ON i.order_no = o.order_no",
     "SELECT o.delivery_date, i.model, o.order_status FROM orders AS o JOIN order_item AS i ON i.order_no = o.order_no"),
    ("SELECT DISTINCT order_no, delivery_date\nFROM orders\nWHERE order_no = 'J26-00310';",
     "SELECT DISTINCT order_no, delivery_date, order_status FROM orders WHERE order_no = 'J26-00310'"),
    ("SELECT DISTINCT delivery_date FROM orders WHERE order_no IN ('J26-00310', 'J26-00810') AND order_no > ''",
     "SELECT DISTINCT delivery_date, order_status FROM orders WHERE order_no IN ('J26-00310', 'J26-00810') AND order_no > ''"),
    ("SELECT DISTINCT o.delivery_date FROM orders AS o JOIN order_item AS i ON i.order_no = o.order_no "
     "WHERE i.model = 'BX-11039-24' AND o.order_no = 'J26-00310'",
     "SELECT DISTINCT o.delivery_date, o.order_status FROM orders AS o JOIN order_item AS i ON i.order_no = o.order_no "
     "WHERE i.model = 'BX-11039-24' AND o.order_no = 'J26-00310'"),
]

LEFT_ALONE = [
    "SELECT order_no FROM orders WHERE order_no = 'J26-1'",
    "SELECT delivery_date, order_status AS state FROM orders",
    "SELECT * FROM orders",
    "SELECT DISTINCT delivery_date FROM orders",
    "SELECT DISTINCT delivery_date FROM orders WHERE order_status = '生产中'",
    "SELECT DISTINCT delivery_date FROM orders WHERE order_no <> 'J26-00310'",
    "SELECT DISTINCT delivery_date FROM orders WHERE order_no = 'J26-00310' OR order_status = '生产中'",
    "SELECT DISTINCT delivery_date FROM orders WHERE NOT order_no IN ('J26-00310')",
    "SELECT DISTINCT delivery_date FROM orders WHERE order_no = 'J26-00310' LIMIT 1",
    # 型号长得像单据编号，查的是很多订单的日期
    "SELECT DISTINCT delivery_date FROM orders WHERE model = 'BX-11039-24'",
    ("SELECT DISTINCT o.delivery_date FROM orders o JOIN order_item i ON i.order_no = o.order_no "
     "WHERE i.model = 'BX-11039-24'"),
    # 编号写在别的表上，这张表的行不一定是这一单的
    ("SELECT DISTINCT o.delivery_date FROM orders o JOIN orders p ON p.model = o.model "
     "WHERE p.order_no = 'J26-00310'"),
    "SELECT delivery_date, COUNT(*) FROM orders GROUP BY delivery_date",
    "SELECT MAX(delivery_date) FROM orders",
    "SELECT delivery_date, ROW_NUMBER() OVER (ORDER BY delivery_date) FROM orders",
    "SELECT delivery_date FROM orders UNION SELECT delivery_date FROM orders",
    "SELECT delivery_date FROM orders WHERE order_no IN (SELECT order_no FROM order_item)",
    "SELECT delivery_date, 1 AS order_status FROM orders",
    "SELECT delivery_date FROM orders JOIN order_item ON orders.order_no = order_item.order_no",
    "SELECT delivery_date FROM",
]


class CompanionColumnsTest(unittest.TestCase):
    def test_the_status_is_read_with_the_planned_date(self):
        for sql, expected in ADDED:
            with self.subTest(sql):
                self.assertEqual(rewrite(sql), expected)
                self.assertEqual(rewrite(expected), expected)

    def test_a_query_whose_rows_or_meaning_could_change_is_left_alone(self):
        for sql in LEFT_ALONE:
            with self.subTest(sql):
                self.assertEqual(rewrite(sql), sql)

    def test_distinct_on_keeps_the_row_it_picked(self):
        sql = "SELECT DISTINCT ON (order_no) order_no, delivery_date FROM orders WHERE order_no = 'J26-00310'"
        self.assertEqual(rewrite(sql, dialect="postgres"), sql)

    def test_a_column_the_caller_may_not_read_is_not_added(self):
        sql = "SELECT delivery_date FROM orders WHERE order_no = 'J26-1'"
        self.assertEqual(rewrite(sql, denied=["order_status"]), sql)

    def test_a_misspelt_companion_is_reported_and_never_queried(self):
        tables = {"t": {"columns": {"a": {"read_with": ["b"]}}}}
        layer = SemanticLayer(databases={"d": DatabaseSemantics(name="d", tables=tables)})
        self.assertEqual(layer.companion_columns("d", "t", "a"), [])
        self.assertTrue(any("read_with" in i.message for i in validate_semantic_layer(layer, live=False).errors))

    def test_only_a_question_about_a_record_gets_the_companion(self):
        """统计、筛选类问题的输出列照模型写的来；委派来的可能只说「我的订单」，算查一条记录。"""
        pipeline = Text2SQLPipeline()
        self.addCleanup(pipeline.close)
        columns = pipeline.semantic.databases["erp_db"].tables["sales_order"]["columns"]
        sql = "SELECT order_no, sign_date FROM sales_order;"

        def executed(query):
            with (mock.patch.dict(columns["sign_date"], {"read_with": ["order_status"]}),
                  mock.patch.object(CoderModelClient, "generate_sql", return_value=sql)):
                [step] = pipeline.run(query).step_logs
            self.assertTrue(step.execution_result["success"])
            self.assertEqual(step.sql, step.final_sql)
            return step.final_sql, step.execution_result["columns"]

        with_status = ("SELECT order_no, sign_date, order_status FROM sales_order", ["order_no", "sign_date", "order_status"])
        self.assertEqual(executed("查询 J26-00310 的订单状态"), with_status)
        self.assertEqual(executed("查询订单的订单状态"), (sql, ["order_no", "sign_date"]))
        with delegated_question():
            self.assertEqual(executed("查询订单的订单状态"), with_status)


if __name__ == "__main__":
    unittest.main()
