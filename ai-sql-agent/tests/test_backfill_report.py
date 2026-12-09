"""
报告里的回填路径（`benchmark/backfill.py`）和 `run_benchmark --backfill`（设计稿 pipeline-large-intermediate §7.1、§7.5）。

- 每步记 `backfill_source`、`backfill_path`、`path_from`、`expanded`、`handle_error`、`sql_bytes`、`repairs`、
  `placeholder_before_repair`；每题记最重的路径 `backfill`（flagged > handle > literal，没有依赖步骤是 none）。
- 流水线给步骤日志记了回填（PR-H1 起，开关开、关都记）就照记录填（`path_from` 是 pipeline）；没有记录的
  （PR-H0 时的流水线、旧报告）literal 下按步骤日志推（`path_from` 是 derived），别的做法下是 null，统计脚本
  按「没覆盖」算。
- 工具循环不走这套回填：路径相关的几项都是 null。
"""
import contextlib
import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO = str(Path(__file__).resolve().parent.parent)
if REPO not in sys.path:
    sys.path.insert(0, REPO)

from ai_sql_agent.generation.objects import CotStep  # noqa: E402
from ai_sql_agent.pipeline.objects import DatabaseConfig, StepExecutionLog  # noqa: E402
from benchmark.backfill import (  # noqa: E402
    STEP_FIELDS,
    check_backfill,
    path_counts,
    question_path,
    received_sources,
    step_backfill,
)
from benchmark.runner import BenchmarkRunner  # noqa: E402

FIRST = CotStep("erp_db", "orders.order_no", "在orders表中筛选2026年签单的订单；输出order_no", "orders.order_no")
SECOND = CotStep(
    "prod_db", "work_order.order_no", "先读取上一步结果中的order_no列表；在work_order表中按这些单号计数", "order_count"
)
UNRELATED = CotStep("prod_db", "work_order.current_stage", "按current_stage分组计数", "current_stage，order_count")


def _log(cot_step=FIRST, *, rows=(), success=True, sql="SELECT 1", executed=True, held="",
         findings=(), repairs=(), final_sql=""):
    result = {"success": success, "rows": list(rows), "row_count": len(rows)}
    if held:
        result = {"success": False, "rows": [], "row_count": 0, "held_reason": held}
    return StepExecutionLog(
        database=getattr(cot_step, "database", "erp_db"), cot_step=cot_step, local_schema="", sql=sql,
        execution_request={"database": "erp_db", "sql": sql} if executed else {},
        execution_result=result if executed or held else {},
        repair_attempts=list(repairs), final_sql=final_sql,
        validation={"findings": [{"anomaly": name} for name in findings]},
    )


ROWS = [{"order_no": "J26-00001"}, {"order_no": "J26-00002"}]


class ReceivedSourcesTest(unittest.TestCase):
    def test_a_step_with_rows_feeds_the_next(self):
        self.assertEqual(received_sources([_log(rows=ROWS), _log(SECOND)]), [0, 1])

    def test_an_empty_or_failed_step_clears_the_backfill(self):
        self.assertEqual(received_sources([_log(rows=[]), _log(SECOND)]), [0, 0])
        self.assertEqual(received_sources([_log(rows=ROWS, success=False), _log(SECOND)]), [0, 0])

    def test_a_held_step_clears_the_backfill(self):
        logs = [_log(rows=ROWS), _log(SECOND, held="依赖的步骤没交出取值", executed=False), _log(SECOND)]
        self.assertEqual(received_sources(logs), [0, 1, 0])

    def test_a_step_that_never_ran_keeps_the_backfill(self):
        # Schema 不足、原始列检查没过：没生成也没执行，下一步拿到的还是再前一步的回填
        logs = [_log(rows=ROWS), _log(UNRELATED, executed=False, sql=""), _log(SECOND)]
        self.assertEqual(received_sources(logs), [0, 1, 1])


class StepBackfillTest(unittest.TestCase):
    def test_fields_and_order(self):
        (first, second) = step_backfill([_log(rows=ROWS), _log(SECOND)], setting="literal", mode="pipeline")
        self.assertEqual(tuple(first), STEP_FIELDS)
        self.assertEqual(tuple(second), STEP_FIELDS)

    def test_first_step_has_no_backfill(self):
        (first, _second) = step_backfill([_log(rows=ROWS), _log(SECOND)], setting="literal", mode="pipeline")
        self.assertIsNone(first["backfill_source"])
        self.assertEqual((first["backfill_path"], first["path_from"]), ("none", "derived"))

    def test_dependent_step_takes_the_literal_path(self):
        (_first, second) = step_backfill([_log(rows=ROWS), _log(SECOND)], setting="literal", mode="pipeline")
        self.assertEqual(second["backfill_source"], 1)
        self.assertEqual((second["backfill_path"], second["path_from"]), ("literal", "derived"))
        self.assertEqual((second["expanded"], second["handle_error"]), ({}, None))

    def test_dependent_step_with_incomplete_backfill_is_flagged(self):
        logs = [_log(rows=ROWS), _log(SECOND, findings=("aggregation_unrequested", "backfill_incomplete"))]
        (_first, second) = step_backfill(logs, setting="literal", mode="pipeline")
        self.assertEqual((second["backfill_source"], second["backfill_path"]), (1, "flagged"))

    def test_step_that_does_not_use_the_previous_result_is_none(self):
        (_first, second) = step_backfill([_log(rows=ROWS), _log(UNRELATED)], setting="literal", mode="pipeline")
        self.assertIsNone(second["backfill_source"])
        self.assertEqual(second["backfill_path"], "none")

    def test_dependent_step_without_a_backfill_is_none(self):
        # 上一步 0 行：没有回填可用，这一步不算走了哪条回填路径
        (_first, second) = step_backfill([_log(rows=[]), _log(SECOND)], setting="literal", mode="pipeline")
        self.assertIsNone(second["backfill_source"])

    def test_sql_bytes_repairs_and_placeholder(self):
        repaired = _log(
            SECOND, sql="SELECT COUNT(*) FROM work_order WHERE order_no IN ({{r1.order_no}})",
            final_sql="SELECT COUNT(*) FROM work_order WHERE order_no IN ('J26-00001')",
            repairs=[{"original_sql": "SELECT COUNT(*) FROM work_order WHERE order_no IN ({{r1.order_no}})"}],
        )
        (_first, second) = step_backfill([_log(rows=ROWS, sql="SELECT '单号'"), repaired],
                                         setting="literal", mode="pipeline")
        self.assertEqual(second["sql_bytes"], len(repaired.final_sql.encode("utf-8")))
        self.assertEqual(second["repairs"], 1)
        self.assertIs(second["placeholder_before_repair"], True)
        (first, _second) = step_backfill([_log(rows=ROWS, sql="SELECT '单号'"), repaired],
                                         setting="literal", mode="pipeline")
        self.assertEqual(first["sql_bytes"], len("SELECT '单号'".encode("utf-8")), "按 UTF-8 字节数算")
        self.assertIs(first["placeholder_before_repair"], False)

    def test_pipeline_record_wins_and_is_marked(self):
        # PR-H1 的接缝：流水线给步骤记了回填，就照记录填
        second = _log(SECOND, sql="SELECT COUNT(*) FROM work_order WHERE order_no IN ({{r1.order_no}})")
        second.backfill = {
            "source_step": 1, "path": "handle", "expanded": {"r1.order_no": 490},
            "handle_error": None, "placeholder_before_repair": True,
        }
        (_first, fields) = step_backfill([_log(rows=ROWS), second], setting="literal", mode="pipeline")
        self.assertEqual(
            (fields["backfill_source"], fields["backfill_path"], fields["path_from"]), (1, "handle", "pipeline")
        )
        self.assertEqual(fields["expanded"], {"r1.order_no": 490})
        self.assertIs(fields["placeholder_before_repair"], True)

    def test_other_settings_need_the_pipeline_record(self):
        # literal 之外，路径不能按日志推：没有记录就是不知道，统计脚本按没覆盖算
        (_first, second) = step_backfill([_log(rows=ROWS), _log(SECOND)], setting="handle", mode="pipeline")
        self.assertEqual(second["backfill_source"], 1)
        self.assertIsNone(second["backfill_path"])
        self.assertIsNone(second["path_from"])

    def test_loop_mode_leaves_paths_null(self):
        steps = step_backfill([_log(rows=ROWS), _log(SECOND, repairs=[{}])], setting=None, mode="loop")
        for fields in steps:
            for name in ("backfill_source", "backfill_path", "path_from", "expanded", "handle_error",
                         "placeholder_before_repair"):
                self.assertIsNone(fields[name], name)
            self.assertEqual(fields["sql_bytes"], len(b"SELECT 1"))
        self.assertEqual([fields["repairs"] for fields in steps], [0, 1])


class QuestionPathTest(unittest.TestCase):
    def step(self, path, source=1):
        return {"backfill_source": source, "backfill_path": path}

    def test_no_dependent_step_is_none(self):
        self.assertEqual(question_path([]), "none")
        self.assertEqual(question_path([self.step("none", source=None)]), "none")

    def test_heaviest_path_wins(self):
        self.assertEqual(question_path([self.step("literal"), self.step("handle")]), "handle")
        self.assertEqual(question_path([self.step("handle"), self.step("flagged")]), "flagged")
        self.assertEqual(question_path([self.step("none", source=None), self.step("literal")]), "literal")

    def test_unknown_path_makes_the_question_unknown(self):
        self.assertIsNone(question_path([self.step("literal"), self.step(None)]))
        self.assertIsNone(question_path([self.step("teleport")]))

    def test_path_counts_in_a_fixed_order(self):
        self.assertEqual(
            path_counts(["flagged", "none", "literal", None, "flagged"]),
            [("none", 1), ("literal", 1), ("flagged", 2), ("unknown", 1)],
        )


class CheckBackfillTest(unittest.TestCase):
    def test_pipeline_defaults_to_literal(self):
        self.assertEqual(check_backfill(None), "literal")
        self.assertEqual(check_backfill("literal", mode="pipeline"), "literal")

    def test_handle_is_available_for_the_pipeline(self):
        self.assertEqual(check_backfill("handle"), "handle")
        self.assertEqual(check_backfill("handle", mode="pipeline"), "handle")
        with self.assertRaises(ValueError):
            check_backfill("handle", mode="loop")

    def test_loop_takes_no_backfill(self):
        self.assertIsNone(check_backfill(None, mode="loop"))
        with self.assertRaises(ValueError):
            check_backfill("literal", mode="loop")


class FakePipeline:
    def __init__(self, db_path, logs):
        self.databases = [DatabaseConfig(name="erp_db", db_path=db_path)]
        self.business_metas = {}
        self._logs = logs

    def run(self, query):
        return SimpleNamespace(step_logs=self._logs, degraded=False, retrieved_columns=[], prompt_columns=[])


class ReportFieldsTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.db = root / "erp.db"
        with sqlite3.connect(self.db) as conn:
            conn.execute("CREATE TABLE orders (order_no TEXT)")
            conn.executemany("INSERT INTO orders VALUES (?)", [(row["order_no"],) for row in ROWS])
        self.dataset = root / "cases.json"
        self.dataset.write_text(json.dumps([
            {"id": "x1", "category": "cross_db", "query": "2026 年签单的有几张在生产？",
             "gold_sql": "SELECT COUNT(*) AS order_count FROM erp.orders"}
        ]), encoding="utf-8")

    def run_one(self, logs, *, mode="pipeline", backfill=None):
        runner = BenchmarkRunner(
            pipeline=FakePipeline(self.db, logs), dataset_path=self.dataset,
            access_check=lambda: [], mode=mode, backfill=backfill,
        )
        try:
            return runner.run()
        finally:
            runner.gold_executor.close()

    def test_pipeline_report_records_paths(self):
        logs = [_log(rows=ROWS), _log(SECOND, rows=[{"order_count": 2}], findings=("backfill_incomplete",))]
        report = self.run_one(logs)
        self.assertEqual(report.backfill_setting, "literal", "流水线不给 --backfill 就是今天的 literal")
        payload = report.to_dict()
        self.assertEqual(payload["backfill_setting"], "literal")
        (item,) = payload["items"]
        self.assertEqual(item["backfill"], "flagged")
        self.assertEqual([step["backfill_path"] for step in item["steps"]], ["none", "flagged"])
        for step in item["steps"]:
            self.assertLessEqual(set(STEP_FIELDS), set(step), "每一步都带回填字段")
            self.assertEqual(list(step)[:4], ["database", "sql", "success", "row_count"], "原有字段不动")

    def test_loop_report_has_no_backfill(self):
        logs = [_log(rows=ROWS), _log(SECOND, rows=[{"order_count": 2}])]
        report = self.run_one(logs, mode="loop")
        payload = report.to_dict()
        self.assertIsNone(payload["backfill_setting"])
        (item,) = payload["items"]
        self.assertIsNone(item["backfill"], "循环不走流水线的回填")
        self.assertIsNone(item["steps"][1]["backfill_path"])
        self.assertEqual(item["steps"][1]["sql_bytes"], len(b"SELECT 1"))


class CliTest(unittest.TestCase):
    def setUp(self):
        from ai_sql_agent.core import get_settings, reload_settings

        self._tmp = tempfile.TemporaryDirectory()
        self.directory = Path(self._tmp.name).resolve()
        self._cwd = os.getcwd()
        os.chdir(self.directory)
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(reload_settings)
        self.addCleanup(os.chdir, self._cwd)
        # 同 test_benchmark_report.CliTest：读不到 .env 和本机存的模型设置；配着凭证就跳过，不发真实请求
        reload_settings()
        if get_settings().has_model_credentials:
            self.skipTest("配着模型凭证：这组只验离线入口，不该发真实请求")

    def run_cli(self, argv):
        import benchmark.run_benchmark as cli

        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "argv", argv), \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            try:
                code = cli.main()
            except SystemExit as exc:
                code = exc.code
        return code, stdout.getvalue(), stderr.getvalue()

    def test_backfill_choices_and_loop(self):
        for argv, message in (
            (["run_benchmark", "--smoke", "--backfill", "key_projection"], "invalid choice"),
            (["run_benchmark", "--smoke", "--mode", "loop", "--backfill", "literal"], "--backfill 只对流水线有用"),
        ):
            with self.subTest(argv=argv), \
                    mock.patch("benchmark.run_benchmark.BenchmarkRunner", side_effect=AssertionError("还没开跑就该停")):
                code, _stdout, stderr = self.run_cli(argv)
                self.assertEqual(code, 2)
                self.assertIn(message, stderr)
                self.assertFalse((self.directory / "runtime_data").exists(), "没跑就不写报告")

    def test_handle_is_accepted_and_reaches_the_runner(self):
        with mock.patch("benchmark.run_benchmark.BenchmarkRunner") as runner, \
                mock.patch("benchmark.run_benchmark._run", return_value=0) as run:
            code, _stdout, stderr = self.run_cli(["run_benchmark", "--smoke", "--backfill", "handle"])
        self.assertEqual(code, 0, stderr)
        self.assertEqual(runner.call_args.kwargs["backfill"], "handle")
        self.assertTrue(run.called)

    def test_smoke_report_carries_the_backfill_fields(self):
        code, stdout, stderr = self.run_cli(["run_benchmark", "--smoke", "--backfill", "literal"])
        self.assertEqual(code, 0, stderr)
        self.assertIn("--backfill literal", stdout)
        self.assertIn("回填路径：", stdout)
        (path,) = list((self.directory / "runtime_data" / "benchmark").glob("*.json"))
        report = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(report["options"]["backfill"], "literal")
        (round_,) = report["rounds"]
        self.assertEqual(round_["backfill_setting"], "literal")
        for item in round_["items"]:
            self.assertIn(item["backfill"], ("none", "literal"), item["id"])
            for step in item["steps"]:
                self.assertLessEqual(set(STEP_FIELDS), set(step))


if __name__ == "__main__":
    unittest.main()
