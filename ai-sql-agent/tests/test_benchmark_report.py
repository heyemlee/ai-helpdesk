"""
评测运行报告（`benchmark/report.py`）、pass^k 和 `--mode`。

- 每次跑完都写一份报告：逐题 × 逐轮，带成本；门禁另带阈值判定和留出集逐题结果；
- pass^k 只报告，不进门禁，判定和退出码不变；
- `--mode loop` 在工具循环接上之前一律拒绝（不能跑出一份标着 loop、实际是流水线的报告）。

入口都离线跑（Mock 模型、内置演示库），在临时目录里，不碰仓库里的 runtime_data/。
"""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = str(Path(__file__).resolve().parent.parent)
if REPO not in sys.path:
    sys.path.insert(0, REPO)

from benchmark.report import REPORT_KIND, describe_pass_k, pass_hat_k  # noqa: E402
from benchmark.runner import (  # noqa: E402
    HARD_CATEGORIES,
    BenchmarkItemResult,
    BenchmarkReport,
    check_mode,
)


def _report(results, *, category="single_table"):
    """results：{题号: 对错}，或 {题号: (对错, 类别)}。"""
    report = BenchmarkReport(total=len(results), correct=0)
    for item_id, value in results.items():
        correct, kind = value if isinstance(value, tuple) else (value, category)
        report.items.append(BenchmarkItemResult(item_id=item_id, category=kind, query="q", correct=correct))
        report.category_totals[kind] = report.category_totals.get(kind, 0) + 1
        if correct:
            report.correct += 1
            report.category_correct[kind] = report.category_correct.get(kind, 0) + 1
    return report


class PassHatKTest(unittest.TestCase):
    def test_counts_items_right_in_every_round(self):
        rounds = [
            _report({"a": True, "b": True, "c": False}),
            _report({"a": True, "b": False, "c": False}),
            _report({"a": True, "b": True, "c": False}),
        ]
        result = pass_hat_k(rounds)
        self.assertEqual((result["k"], result["items"], result["all_correct"]), (3, 3, 1))
        self.assertEqual(result["value"], round(1 / 3, 4))
        self.assertEqual(result["unstable"], ["b"], "有的轮对、有的轮错")
        # 均值是 6/9，pass^3 只有 1/3：答对的题里有一道不稳
        self.assertEqual(describe_pass_k(result), "pass^3（3 轮都答对）: 33.33%（1/3，不稳的题 1 道）")

    def test_one_round_equals_accuracy(self):
        report = _report({"a": True, "b": False, "c": True, "d": True})
        self.assertEqual(pass_hat_k([report])["value"], report.accuracy)

    def test_split_by_group(self):
        rounds = [
            _report({"q1": (True, "single_table"), "q2": (True, "cross_db"), "x": (True, "hard_join_fanout")}),
            _report({"q1": (True, "single_table"), "q2": (False, "cross_db"), "x": (True, "hard_join_fanout")}),
        ]
        by_group = pass_hat_k(rounds)["by_group"]
        self.assertEqual(list(by_group), ["single_db", "cross_db", "hard"])
        self.assertEqual(by_group["cross_db"], {"items": 1, "all_correct": 0, "value": 0.0})
        self.assertEqual(by_group["hard"]["value"], 1.0)

    def test_no_rounds(self):
        self.assertIsNone(pass_hat_k([])["value"])
        self.assertEqual(describe_pass_k(pass_hat_k([])), "pass^k：没有可算的题")


class GroupedAccuracyTest(unittest.TestCase):
    def test_gate_categories_group_as_before(self):
        report = _report({
            "q1": (True, "single_table"), "q2": (False, "multi_join"), "q3": (True, "aggregation"),
            "q4": (True, "cross_db"), "q5": (False, "cross_db"),
        })
        self.assertEqual(report.grouped_accuracy(), {"single_db": 2 / 3, "cross_db": 0.5})

    def test_hard_cases_never_leak_into_the_gate_groups(self):
        report = _report({"q1": (True, "single_table"), **{
            f"x{number}": (False, category) for number, category in enumerate(HARD_CATEGORIES)
        }})
        grouped = report.grouped_accuracy()
        self.assertEqual(grouped["single_db"], 1.0, "难例答错不拉低单库那条门禁线")
        self.assertEqual(grouped["hard"], 0.0)
        self.assertNotIn("cross_db", grouped)


class ModeTest(unittest.TestCase):
    def test_only_pipeline_runs_for_now(self):
        self.assertEqual(check_mode("pipeline"), "pipeline")
        with self.assertRaisesRegex(ValueError, "PR4"):
            check_mode("loop")
        with self.assertRaisesRegex(ValueError, "不认识"):
            check_mode("agent")

    def test_runner_refuses_loop_before_building_anything(self):
        from benchmark.runner import BenchmarkRunner

        with mock.patch("ai_sql_agent.pipeline.Text2SQLPipeline", side_effect=AssertionError("不该建流水线")):
            with self.assertRaisesRegex(ValueError, "PR4"):
                BenchmarkRunner(mode="loop")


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
        # unittest discover 不加载 conftest.py：换到临时目录（读不到 .env 和 runtime_data/ 里存的
        # 模型设置）后按当前环境重读一遍配置；还配着模型凭证（比如 shell 里导出了 Key）就跳过——
        # 这组只验离线入口，不该发真实请求、花钱
        reload_settings()
        if get_settings().has_model_credentials:
            self.skipTest("配着模型凭证：这组只验离线入口，不该发真实请求")

    def run_cli(self, main, argv):
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "argv", argv), \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            try:
                code = main()
            except SystemExit as exc:
                code = exc.code
        return code, stdout.getvalue(), stderr.getvalue()

    def test_loop_mode_is_a_usage_error_on_both_entry_points(self):
        import benchmark.gate as gate
        import benchmark.run_benchmark as cli

        for main, name in ((cli.main, "run_benchmark"), (gate.main, "gate")):
            with self.subTest(entry=name), \
                    mock.patch.object(sys.modules[main.__module__], "BenchmarkRunner",
                                      side_effect=AssertionError("还没开跑就该停")):
                code, stdout, stderr = self.run_cli(main, [name, "--smoke", "--mode", "loop"])
                self.assertEqual(code, 2)
                self.assertIn("PR4", stderr)
                self.assertFalse((self.directory / "runtime_data").exists(), "没跑就不写报告")

    def test_unknown_mode_is_rejected_by_the_parser(self):
        import benchmark.run_benchmark as cli

        code, _stdout, stderr = self.run_cli(cli.main, ["run_benchmark", "--smoke", "--mode", "agent"])
        self.assertEqual(code, 2)
        self.assertIn("--mode", stderr)

    def test_hard_does_not_mix_with_other_case_sets(self):
        import benchmark.run_benchmark as cli

        for extra in (["--customer"], ["--smoke"], ["--dataset", "benchmark/dataset.json"]):
            with self.subTest(extra=extra):
                code, _stdout, stderr = self.run_cli(cli.main, ["run_benchmark", "--hard", *extra])
                self.assertEqual(code, 2)
                self.assertIn("--hard", stderr)

    def test_hard_writes_one_report_covering_both_case_files(self):
        import benchmark.run_benchmark as cli

        argv = ["run_benchmark", "--hard", "--category", "hard_large_intermediate",
                "--category", "hard_value_spelling"]
        code, stdout, _stderr = self.run_cli(cli.main, argv)
        self.assertEqual(code, 0)
        (path,) = (self.directory / "runtime_data" / "benchmark").glob("*-hard-pipeline.json")
        payload = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(payload["suite"], "hard")
        self.assertEqual(payload["dataset"], "benchmark/hard_cases.json + benchmark/hard_cases_bizdb.json")
        files = sorted({item["case_file"] for item in payload["rounds"][0]["items"]})
        self.assertEqual(files, ["benchmark/hard_cases.json", "benchmark/hard_cases_bizdb.json"])
        self.assertIn("题集 benchmark/hard_cases_bizdb.json（精简业务库）：", stdout)
        self.assertIn("几套库字段数不同，不算占比", stdout)

    def test_run_benchmark_writes_a_report_every_run(self):
        import benchmark.run_benchmark as cli

        code, stdout, _stderr = self.run_cli(cli.main, ["run_benchmark", "--smoke", "--repeat", "2"])
        self.assertEqual(code, 0)
        (path,) = list((self.directory / "runtime_data" / "benchmark").glob("*.json"))
        self.assertTrue(path.name.endswith("-benchmark-smoke-pipeline.json"), path.name)
        self.assertIn(path.name, stdout)
        self.assertIn("pass^2（2 轮都答对）", stdout)
        self.assertIn("成本", stdout)

        report = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual((report["kind"], report["suite"], report["mode"]), (REPORT_KIND, "benchmark", "pipeline"))
        self.assertTrue(report["smoke"])
        self.assertEqual(report["dataset"], "benchmark/dataset.json")
        self.assertEqual((report["rounds_planned"], report["rounds_completed"]), (2, 2))
        self.assertEqual([entry["round"] for entry in report["rounds"]], [1, 2])
        self.assertEqual(report["summary"]["pass_k"]["k"], 2)
        self.assertEqual(report["summary"]["accuracy"]["rounds"], [1.0, 1.0])
        self.assertEqual(report["summary"]["cost"]["items"], 8)
        self.assertNotIn("api_key", json.dumps(report["model"]).lower())
        for entry in report["rounds"]:
            self.assertEqual(entry["mode"], "pipeline")
            for item in entry["items"]:
                self.assertLessEqual(
                    {"model_calls", "prompt_tokens", "completion_tokens", "cache_read_tokens",
                     "duration_s", "max_progress_gap_s", "progress"},
                    set(item["cost"]),
                    item["id"],
                )
                self.assertIsNone(item["loop_trace"])
                self.assertIn("steps", item)

    def test_output_path_is_respected(self):
        import benchmark.run_benchmark as cli

        target = self.directory / "out" / "smoke.json"
        code, _stdout, _stderr = self.run_cli(cli.main, ["run_benchmark", "--smoke", "--output", str(target)])
        self.assertEqual(code, 0)
        report = json.loads(target.read_text(encoding="utf-8"))
        self.assertEqual((report["rounds_planned"], len(report["rounds"])), (1, 1))
        self.assertFalse((self.directory / "runtime_data" / "benchmark").exists())

    def test_customer_cases_go_through_the_same_report(self):
        import benchmark.run_benchmark as cli

        seen = {}

        class FakeRunner:
            def run(self, **kwargs):
                report = _report({"c01": True, "c02": False}, category="customer")
                report.planned_total = 2
                return report

        @contextlib.contextmanager
        def fake_customer_runner(**kwargs):
            seen.update(kwargs)
            yield FakeRunner()

        with mock.patch("benchmark.customer.customer_runner", fake_customer_runner):
            code, stdout, _stderr = self.run_cli(cli.main, ["run_benchmark", "--customer"])
        self.assertEqual(code, 0)
        self.assertEqual(seen["mode"], "pipeline")
        (path,) = list((self.directory / "runtime_data" / "benchmark").glob("*-customer-pipeline.json"))
        report = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual((report["suite"], report["dataset"]), ("customer", "benchmark/customer_cases.json"))
        self.assertEqual(report["summary"]["grouped_accuracy"]["customer"]["mean"], 0.5)

    def test_gate_writes_a_report_and_keeps_its_verdict(self):
        import benchmark.gate as gate

        target = self.directory / "gate.json"
        code, stdout, stderr = self.run_cli(
            gate.main, ["gate", "--smoke", "--repeat", "2", "--output", str(target)])
        self.assertEqual(code, 0, stderr)
        self.assertIn("[gate] 通过发布门禁", stdout)
        self.assertIn("只报告，不进门禁", stdout)

        report = json.loads(target.read_text(encoding="utf-8"))
        self.assertEqual((report["suite"], report["mode"], report["smoke"]), ("gate", "pipeline", True))
        self.assertEqual(len(report["rounds"]), 2)
        verdict = report["gate"]
        self.assertEqual((verdict["profile"], verdict["passed"], verdict["exit_code"]), ("smoke", True, 0))
        thresholds = json.loads((Path(REPO) / "benchmark" / "thresholds.json").read_text(encoding="utf-8"))
        self.assertEqual([check["metric"] for check in verdict["checks"]], list(thresholds["smoke"]))
        self.assertTrue(all(check["status"] == "pass" for check in verdict["checks"]))
        self.assertNotIn("pass_k", thresholds["smoke"], "pass^k 只报告，不进阈值")
        # 每轮留出集的逐题结果
        self.assertEqual([entry["round"] for entry in report["holdout"]], [1, 2])
        holdout_items = json.loads((Path(REPO) / "benchmark" / "holdout.json").read_text(encoding="utf-8"))
        self.assertEqual(len(report["holdout"][0]["items"]), len(holdout_items))
        self.assertIn("cost", report["holdout"][0]["items"][0])
        self.assertEqual(report["holdout"][0]["recall"], verdict["series"]["holdout_recall"][0])

    def test_gate_writes_the_report_when_it_blocks_too(self):
        import benchmark.gate as gate

        strict = self.directory / "strict.json"
        thresholds = json.loads((Path(REPO) / "benchmark" / "thresholds.json").read_text(encoding="utf-8"))
        thresholds["smoke"]["single_db"] = {"min": 1.01, "label": "单库执行准确率"}
        strict.write_text(json.dumps(thresholds, ensure_ascii=False), encoding="utf-8")
        target = self.directory / "blocked.json"
        code, _stdout, stderr = self.run_cli(
            gate.main, ["gate", "--smoke", "--thresholds", str(strict), "--output", str(target)])
        self.assertEqual(code, 1)
        self.assertIn("阻断发布", stderr)
        verdict = json.loads(target.read_text(encoding="utf-8"))["gate"]
        self.assertEqual((verdict["passed"], verdict["exit_code"]), (False, 1))
        failed = [check["metric"] for check in verdict["checks"] if check["status"] == "fail"]
        self.assertEqual(failed, ["single_db"])


if __name__ == "__main__":
    unittest.main()
