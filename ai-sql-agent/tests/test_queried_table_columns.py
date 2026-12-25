"""语义自检知道表里有哪些字段：表里没有的编号，不能因为没返回就判不一致。"""
import unittest

from ai_sql_agent.pipeline.provenance import queried_table_columns
from ai_sql_agent.semantic import DatabaseSemantics, SemanticLayer
from ai_sql_agent.validation import ResultValidator, SemanticSelfChecker
from test_result_validation import _StubClient

PARTS = ["order_no（订单号）", "part_name（补件名称）", "part_status"]
SQL = "SELECT order_no, part_name FROM replacement_part"


class QueriedTableColumnsTest(unittest.TestCase):
    def setUp(self):
        self.layer = SemanticLayer(databases={"svc_db": DatabaseSemantics(name="svc_db", tables={
            "replacement_part": {"columns": {"order_no": {"label_zh": "订单号"},
                                             "part_name": {"label_zh": "补件名称"}, "part_status": {}}},
            "ticket": {"columns": {"ticket_no": {"label_zh": "工单号"}}},
        })})

    def columns(self, sql, dialect="sqlite"):
        return queried_table_columns(self.layer, database="svc_db", sql=sql, dialect=dialect)

    def test_every_table_read_is_listed_even_through_a_cte(self):
        """试跑里被丢掉的两条都是带 CTE 的 SQL，记录键事实对它们是空的。"""
        for sql in (SQL, f"WITH p AS ({SQL}) SELECT * FROM p",
                    "SELECT part_name FROM (SELECT * FROM replacement_part) AS x"):
            with self.subTest(sql=sql):
                self.assertEqual(self.columns(sql), {"replacement_part": PARTS})
        joined = self.columns("SELECT 1 FROM replacement_part r JOIN ticket t ON 1=1", "postgres")
        self.assertEqual(joined, {"replacement_part": PARTS, "ticket": ["ticket_no（工单号）"]})

    def test_a_column_without_a_name_is_explained_by_its_description(self):
        """只看字段名，自检把 `job_no` 当成了工单号，返回 `work_order_id` 反被判成不一致（门禁 q139）。"""
        layer = SemanticLayer(databases={"mes_db": DatabaseSemantics(name="mes_db", tables={
            "work_order": {"columns": {
                "work_order_id": {"description": "生产工单号。"},
                "job_no": {"label_zh": "工程号", "description": "标明工单归属哪个工程。"},
                "remark": {"description": "长" * 201}, "qty": None}}})})
        self.assertEqual(
            queried_table_columns(layer, database="mes_db", sql="SELECT work_order_id FROM work_order", dialect="sqlite"),
            {"work_order": ["work_order_id（生产工单号）", "job_no（工程号）", "remark", "qty"]})

    def test_nothing_is_claimed_when_a_table_is_unknown(self):
        for sql in ("SELECT 1 FROM replacement_part, elsewhere", "SELECT 1 FROM other.replacement_part",
                    "SELECT 1", "not sql ((("):
            with self.subTest(sql=sql):
                self.assertEqual(self.columns(sql), {})

    def _prompt(self, table_columns, preceding):
        client = _StubClient("输出订单号和补件名称", "结论：一致\n理由：齐全")
        ResultValidator(SemanticSelfChecker(client)).validate(
            query="哪些补件还没处理完", sql=SQL, row_count=1, preceding_summary=preceding, table_columns=table_columns)
        return client.prompts

    def test_the_reviewer_sees_the_columns_and_the_rule_still_holds_otherwise(self):
        for preceding in ("", "第 1 步查到了订单"):
            paraphrase, compare = self._prompt(self.columns(SQL), preceding)
            self.assertIn("- replacement_part：" + "、".join(PARTS), compare)
            self.assertNotIn("replacement_part：", paraphrase)
            # 只有状态、认不出是哪一条的，仍然不放过
            self.assertIn("认不出是哪一条的，仍算不一致", compare)
            self.assertIn("就要返回每一条自己的标识", compare)
            self.assertNotIn("一共只有这些字段", self._prompt({}, preceding)[1])


if __name__ == "__main__":
    unittest.main()
