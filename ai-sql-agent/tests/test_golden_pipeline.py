"""
流水线的金标轨迹（`benchmark/golden_pipeline.py`，设计稿 pipeline-large-intermediate §8.1 第 2 条）。

规划和 SQL 生成按脚本回放 hard21–25，其余照真的走。`--backfill literal`（今天的流水线）预期 0/5 答对、
5/5 回填路径 flagged、0 条静默错误；`--backfill handle`（开着句柄回填）预期 5/5 答对、5/5 走 handle、0 条静默
错误。两条反例只在 handle 下回放：占位符写在 IN 外面 → 展开报 bad_position → 按脚本修复后答对；给了引用却
照抄 JSON → 被标记。报告标 `golden_replay`，`benchmark.compare` 不收。

脚本本身也要对：第一步的 SQL 就是题目的 `first_step_sql`，第二步的模板就是金标 SQL 把跨库子查询换成
`{{r1.order_no}}`；模板换上第一步的全部单号，跑出来就是标准答案——PR-H1 的句柄分支靠的就是这一点。
"""
import contextlib
import io
import json
import os
import re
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

import benchmark.golden_pipeline as golden  # noqa: E402
from benchmark.runner import BenchmarkItemResult, BenchmarkReport, GoldExecutor, result_matches  # noqa: E402

DATASET = {item["id"]: item for item in json.loads(golden.DATASET.read_text(encoding="utf-8"))}
ALIAS = re.compile(r"\b(?:erp|prod|svc|wms)\.")
SUBQUERY = re.compile(r"IN \(SELECT [^()]*\)")


class ScriptTest(unittest.TestCase):
    def test_every_golden_item_has_a_script(self):
        self.assertEqual(tuple(golden.GOLDEN_CASES), golden.GOLDEN_IDS)
        self.assertEqual(golden.SCENARIOS["golden"].ids, golden.GOLDEN_IDS)

    def test_first_step_is_the_case_first_step_sql(self):
        for item_id, case in golden.GOLDEN_CASES.items():
            with self.subTest(item_id=item_id):
                self.assertEqual(case.first.sql, ALIAS.sub("", DATASET[item_id]["first_step_sql"]))

    def test_second_step_template_is_the_gold_sql_with_a_placeholder(self):
        for item_id, case in golden.GOLDEN_CASES.items():
            with self.subTest(item_id=item_id):
                gold = DATASET[item_id]["gold_sql"]
                self.assertEqual(len(SUBQUERY.findall(gold)), 1, "金标 SQL 只有一处跨库子查询")
                self.assertEqual(case.second.sql, ALIAS.sub("", SUBQUERY.sub("IN ({{r1.order_no}})", gold)))
                self.assertIn("上一步", case.second.instruction, "第二步要让流水线认出依赖上一步")

    def test_plan_names_the_right_databases(self):
        for item_id, case in golden.GOLDEN_CASES.items():
            with self.subTest(item_id=item_id):
                databases = re.findall(r"数据库: (\w+)", case.plan_text())
                first_alias = ALIAS.search(DATASET[item_id]["first_step_sql"]).group(0)[:-1]
                self.assertEqual(databases[0], f"{first_alias}_db")
                self.assertEqual(len(databases), 2)
                self.assertNotEqual(databases[0], databases[1], "两步跨库")

    def test_template_with_every_value_gives_the_gold_answer(self):
        from ai_sql_agent.semantic import load_semantic_dir
        from benchmark.customer import build_simple_erp

        with tempfile.TemporaryDirectory() as tmp:
            layer = load_semantic_dir(build_simple_erp(Path(tmp)))
            paths = {name: database.db_path for name, database in layer.databases.items()}
            gold_executor = GoldExecutor(paths)
            try:
                for item_id, case in golden.GOLDEN_CASES.items():
                    with self.subTest(item_id=item_id):
                        with sqlite3.connect(paths[case.first.database]) as conn:
                            values = [row[0] for row in conn.execute(case.first.sql)]
                        self.assertGreater(len(values), 50, "这五道题第一步都超过 50 行")
                        literal = ", ".join(golden._sql_literal(value) for value in dict.fromkeys(values))
                        with sqlite3.connect(paths[case.second.database]) as conn:
                            conn.row_factory = sqlite3.Row
                            rows = [dict(row) for row in conn.execute(case.second.sql.replace(case.placeholder, literal))]
                        gold = gold_executor.execute(DATASET[item_id]["gold_sql"])
                        self.assertTrue(result_matches(gold, rows), (gold, rows))
                        self.assertCountEqual(rows, gold, "列名、取值、行数都和标准答案一样")
            finally:
                gold_executor.close()


class CopyListedValuesTest(unittest.TestCase):
    case = golden.GOLDEN_CASES["hard23"]

    def prompt(self, rows):
        return f"上一步的部分结果（JSON）：\n{json.dumps({'columns': ['order_no'], 'rows': rows}, ensure_ascii=False)}\n"

    def test_copies_the_listed_values_as_literals(self):
        sql = golden.copy_listed_values(
            self.case, self.prompt([{"order_no": "J'1"}, {"order_no": "J2"}, {"order_no": "J2"}, {"order_no": None}])
        )
        self.assertIn("order_no IN ('J''1', 'J2')", sql, "去重、转义单引号、跳过空值")
        self.assertNotIn("{{", sql)

    def test_numbers_stay_numbers(self):
        self.assertEqual(golden._sql_literal(7), "7")
        self.assertEqual(golden._sql_literal(True), "'True'")

    def test_no_backfill_in_the_prompt_is_a_replay_error(self):
        with self.assertRaisesRegex(golden.GoldenReplayError, "没有上一步结果的 JSON"):
            golden.copy_listed_values(self.case, "第二步的提示词，没有回填")
        with self.assertRaisesRegex(golden.GoldenReplayError, "没有 order_no 的取值"):
            golden.copy_listed_values(self.case, self.prompt([{"other": 1}]))


class ScriptedClientsTest(unittest.TestCase):
    def test_planner_gives_one_plan_and_fakes_the_self_check(self):
        planner = golden.ScriptedPlanner()
        planner.load("hard21", ["计划"])
        self.assertTrue(planner.answers_from_mock(), "语义自检按不适用处理，不调它")
        with self.assertRaisesRegex(golden.GoldenReplayError, "没用上"):
            planner.check_finished()
        self.assertEqual(planner.generate("p"), "计划")
        planner.check_finished()
        with self.assertRaisesRegex(golden.GoldenReplayError, "第 2 次规划"):
            planner.generate("p")

    def test_coder_follows_the_script(self):
        from ai_sql_agent.generation.coder_client import CoderModelClient, CoderModelConfig

        case = golden.GOLDEN_CASES["hard21"]
        coder = golden.ScriptedCoder(
            case, [golden.first_step_sql], CoderModelClient(CoderModelConfig(use_mock_when_no_api_key=True))
        )
        self.assertTrue(coder.model_available(), "修复走模型那条路，来要脚本里的回答")
        self.assertEqual(coder.clean_sql(f"```sql\n{coder.generate_sql('p1')}\n```").rstrip(";"), case.first.sql)
        coder.check_finished()
        with self.assertRaisesRegex(golden.GoldenReplayError, "第 2 次"):
            coder.generate_sql("p2")

    def test_coder_left_with_answers_means_the_pipeline_stopped_early(self):
        coder = golden.ScriptedCoder(golden.GOLDEN_CASES["hard21"], [golden.first_step_sql], cleaner=None)
        with self.assertRaisesRegex(golden.GoldenReplayError, "提前停了"):
            coder.check_finished()

    def test_missing_item_in_the_dataset(self):
        dataset = [item for item in DATASET.values() if item["id"] != "hard25"]
        with self.assertRaisesRegex(golden.GoldenReplayError, "hard25"):
            golden.scripts_by_query(dataset, golden.SCENARIOS["golden"])


class OfflineGuardTest(unittest.TestCase):
    def settings(self, *, credentials=False, embedding="local", rerank=""):
        return SimpleNamespace(
            has_model_credentials=credentials, embedding_backend=embedding, resolved_rerank_api_key=lambda: rerank
        )

    def test_only_offline_settings_pass(self):
        self.assertEqual(golden.online_components(self.settings()), [])
        self.assertEqual(len(golden.online_components(self.settings(credentials=True))), 1)
        self.assertEqual(len(golden.online_components(self.settings(embedding="remote"))), 1)
        self.assertEqual(len(golden.online_components(self.settings(rerank="k"))), 1)
        self.assertEqual(len(golden.online_components(self.settings(credentials=True, embedding="remote", rerank="k"))), 3)

    def test_message_names_no_key_or_address(self):
        listed = "".join(golden.online_components(self.settings(credentials=True, embedding="remote", rerank="secret-k")))
        self.assertNotIn("secret-k", listed)


def _item(item_id, *, correct=False, backfill="flagged", silent=False, error=None, handle_error=None, repairs=0):
    # 静默错误 = 答错、给了答案、没被标记（`BenchmarkItemResult.silent_error`）
    steps = [{"row_count": 108, "success": True}, {"handle_error": handle_error, "repairs": repairs, "success": True}]
    return BenchmarkItemResult(item_id=item_id, category="hard", query="q", correct=correct, backfill=backfill,
                               answered=True, flagged=not silent, error=error, steps=steps)


class VerdictTest(unittest.TestCase):
    scenario = golden.SCENARIOS["golden"]

    def verdict(self, items):
        report = BenchmarkReport(total=len(items), correct=sum(1 for item in items if item.correct))
        report.items.extend(items)
        return golden.verdict(report, scenario=self.scenario, backfill="literal")

    def test_expected_result_passes(self):
        self.assertEqual(self.verdict([_item(item_id) for item_id in golden.GOLDEN_IDS]), [])

    def test_each_deviation_is_reported(self):
        ids = golden.GOLDEN_IDS
        cases = {
            "答对 1/5": [_item(ids[0], correct=True), *(_item(i) for i in ids[1:])],
            "hard22=literal": [_item(ids[0]), _item(ids[1], backfill="literal"), *(_item(i) for i in ids[2:])],
            "静默错误 1 条": [_item(ids[0], silent=True), *(_item(i) for i in ids[1:])],
            "应该正好是": [_item(i) for i in ids[:4]],
            "没有照脚本走": [_item(ids[0], error="pipeline异常: GoldenReplayError"), *(_item(i) for i in ids[1:])],
        }
        for expected, items in cases.items():
            with self.subTest(expected=expected):
                self.assertIn(expected, "；".join(self.verdict(items)))

    def test_counterexample_checks_the_handle_error_and_repairs(self):
        scenario = golden.SCENARIOS["misplaced_placeholder"]

        def verdict(items):
            report = BenchmarkReport(total=len(items), correct=sum(1 for item in items if item.correct))
            report.items.extend(items)
            return golden.verdict(report, scenario=scenario, backfill="handle")

        ids = golden.GOLDEN_IDS
        right = dict(correct=True, backfill="handle", handle_error="bad_position", repairs=1)
        self.assertEqual(verdict([_item(item_id, **right) for item_id in ids]), [])
        cases = {
            "hard21=None": [_item(ids[0], **{**right, "handle_error": None}), *(_item(i, **right) for i in ids[1:])],
            "hard22=0": [_item(ids[0], **right), _item(ids[1], **{**right, "repairs": 0}),
                         *(_item(i, **right) for i in ids[2:])],
        }
        for expected, items in cases.items():
            with self.subTest(expected=expected):
                self.assertIn(expected, "；".join(verdict(items)))


class ReplayTest(unittest.TestCase):
    """整条回放：在临时目录里跑入口，读不到 .env 和本机存的模型设置；不在离线环境就跳过。"""

    def setUp(self):
        from ai_sql_agent.core import reload_settings

        self._tmp = tempfile.TemporaryDirectory()
        self.directory = Path(self._tmp.name).resolve()
        self._cwd = os.getcwd()
        os.chdir(self.directory)
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(reload_settings)
        self.addCleanup(os.chdir, self._cwd)
        reload_settings()
        if golden.online_components():
            self.skipTest("配着模型凭证、远端 Embedding 或 Rerank 的 Key：金标回放会拒绝，这里不发真实请求")

    def run_main(self, argv):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            try:
                code = golden.main(argv)
            except SystemExit as exc:
                code = exc.code
        return code, stdout.getvalue(), stderr.getvalue()

    def report(self):
        (path,) = list((self.directory / "runtime_data" / "benchmark").glob("*.json"))
        return path, json.loads(path.read_text(encoding="utf-8"))

    def test_literal_replay_is_flagged_everywhere(self):
        code, stdout, stderr = self.run_main([])
        self.assertEqual(code, 0, stdout + stderr)
        self.assertIn("金标轨迹符合预期：答对 0/5，回填路径全是 flagged，静默错误 0 条", stdout)
        path, report = self.report()
        self.assertTrue(path.name.endswith("-hard-golden-pipeline.json"), path.name)
        self.assertIs(report["golden_replay"], True)
        self.assertEqual((report["suite"], report["mode"]), ("hard", "pipeline"))
        self.assertEqual(report["options"]["backfill"], "literal")
        (round_,) = report["rounds"]
        self.assertEqual(round_["backfill_setting"], "literal")
        items = {item["id"]: item for item in round_["items"]}
        self.assertEqual(sorted(items), sorted(golden.GOLDEN_IDS))
        first_rows = {"hard21": 108, "hard22": 130, "hard23": 490, "hard24": 136, "hard25": 241}
        for item_id, item in items.items():
            with self.subTest(item_id=item_id):
                self.assertFalse(item["correct"])
                self.assertFalse(item["silent_error"])
                self.assertIn("backfill_incomplete", item["flag_reasons"])
                self.assertEqual(item["backfill"], "flagged")
                first, second = item["steps"]
                self.assertEqual(first["row_count"], first_rows[item_id])
                self.assertEqual((first["backfill_source"], first["backfill_path"]), (None, "none"))
                self.assertEqual((second["backfill_source"], second["backfill_path"]), (1, "flagged"))
                self.assertEqual(second["path_from"], "pipeline", "开关关着，流水线也记回填路径")
                self.assertEqual((second["repairs"], second["placeholder_before_repair"]), (0, False))
                self.assertEqual(second["sql"].count("'J"), 50, "只抄到了列出来的 50 个单号")
                self.assertEqual(item["cost"]["model_calls"], 0, "回放不算模型调用")

    def test_handle_replay_is_right_everywhere(self):
        code, stdout, stderr = self.run_main(["--backfill", "handle"])
        self.assertEqual(code, 0, stdout + stderr)
        self.assertIn("金标轨迹符合预期：答对 5/5，回填路径全是 handle，静默错误 0 条", stdout)
        _path, report = self.report()
        self.assertEqual(report["options"]["backfill"], "handle")
        (round_,) = report["rounds"]
        self.assertEqual(round_["backfill_setting"], "handle")
        first_rows = {"hard21": 108, "hard22": 130, "hard23": 490, "hard24": 136, "hard25": 241}
        for item in round_["items"]:
            item_id = item["id"]
            with self.subTest(item_id=item_id):
                self.assertTrue(item["correct"])
                self.assertFalse(item["silent_error"])
                self.assertNotIn("backfill_incomplete", item["flag_reasons"])
                self.assertEqual(item["backfill"], "handle")
                first, second = item["steps"]
                self.assertEqual((first["backfill_path"], first["path_from"]), ("none", "derived"))
                self.assertEqual(
                    (second["backfill_source"], second["backfill_path"], second["path_from"]), (1, "handle", "pipeline")
                )
                self.assertEqual(second["expanded"], {"r1.order_no": first_rows[item_id]})
                self.assertEqual((second["handle_error"], second["repairs"]), (None, 0))
                self.assertIs(second["placeholder_before_repair"], True)
                self.assertNotIn("{{", second["sql"], "报告里是展开后实际执行的 SQL")
                self.assertEqual(second["sql_bytes"], len(second["sql"].encode("utf-8")))
                self.assertEqual(item["cost"]["model_calls"], 0, "回放不算模型调用")

    def test_handle_replay_shows_the_reference_line_and_still_fifty_json_rows(self):
        scenario = golden.SCENARIOS["golden"]
        with golden.golden_pipeline_runner(backfill="handle") as runner:
            report = runner.run(ids=list(scenario.ids))
            coders = runner.pipeline.coders
        self.assertEqual(golden.verdict(report, scenario=scenario, backfill="handle"), [])
        for item_id in golden.GOLDEN_IDS:
            with self.subTest(item_id=item_id):
                prompt = coders[item_id].prompts[1]
                self.assertIn("  order_no IN ({{r1.order_no}})", prompt)
                self.assertNotIn("取值太多", prompt)
                self.assertEqual(len(golden.listed_backfill(prompt)["rows"]), 50, "JSON 照旧只列 50 行")

    def test_misplaced_placeholder_is_repaired_once(self):
        code, stdout, stderr = self.run_main(["--backfill", "handle", "--scenario", "misplaced_placeholder"])
        self.assertEqual(code, 0, stdout + stderr)
        self.assertIn("句柄报错 bad_position · 修复 1 次", stdout)
        _path, report = self.report()
        self.assertEqual(report["options"]["scenario"], "misplaced_placeholder")
        for item in report["rounds"][0]["items"]:
            with self.subTest(item_id=item["id"]):
                second = item["steps"][1]
                self.assertTrue(item["correct"])
                self.assertEqual((second["backfill_path"], second["handle_error"], second["repairs"]),
                                 ("handle", "bad_position", 1))
                self.assertIs(second["placeholder_before_repair"], True)

    def test_copying_the_json_under_a_handle_is_flagged(self):
        code, stdout, stderr = self.run_main(["--backfill", "handle", "--scenario", "copied_under_handle"])
        self.assertEqual(code, 0, stdout + stderr)
        self.assertIn("金标轨迹符合预期：答对 0/5，回填路径全是 flagged，静默错误 0 条", stdout)
        _path, report = self.report()
        for item in report["rounds"][0]["items"]:
            with self.subTest(item_id=item["id"]):
                self.assertIn("backfill_incomplete", item["flag_reasons"])
                self.assertEqual(item["steps"][1]["expanded"], {})

    def test_counterexamples_only_replay_with_handles(self):
        for scenario in ("misplaced_placeholder", "copied_under_handle"):
            with self.subTest(scenario=scenario):
                code, _stdout, stderr = self.run_main(["--scenario", scenario])
                self.assertEqual(code, 2)
                self.assertIn(f"回放脚本 {scenario} 没有写 --backfill literal 下的预期", stderr)

    def test_second_step_sees_at_most_fifty_listed_values(self):
        scenario = golden.SCENARIOS["golden"]
        with golden.golden_pipeline_runner() as runner:
            report = runner.run(ids=list(scenario.ids))
            coders = runner.pipeline.coders
        self.assertEqual(golden.verdict(report, scenario=scenario, backfill="literal"), [])
        for item_id in golden.GOLDEN_IDS:
            with self.subTest(item_id=item_id):
                coder = coders[item_id]
                self.assertEqual(len(coder.prompts), 2, "两步各生成一次，没有修复")
                listed = golden.listed_backfill(coder.prompts[1])
                self.assertEqual(len(listed["rows"]), 50)

    def test_a_script_that_strays_fails_the_replay(self):
        def misspelled(case, prompt):
            return golden.copy_listed_values(case, prompt).replace(" FROM ", " FROM missing_", 1)

        strayed = golden.Scenario(
            name="golden", description="第二步把表名写错：会触发修复，脚本里没有修复的回答",
            second_step=misspelled, expected=golden.SCENARIOS["golden"].expected,
        )
        with mock.patch.dict(golden.SCENARIOS, {"golden": strayed}):
            code, stdout, stderr = self.run_main([])
        self.assertEqual(code, golden.EXIT_GOLDEN_FAILED, stdout + stderr)
        self.assertIn("没有照脚本走", stderr)
        self.assertIn("流水线要了第 3 次", stdout, "逐题那一行带上流水线在哪儿走偏了")
        _path, report = self.report()
        self.assertIs(report["golden_replay"], True, "失败也写报告")

    def test_compare_refuses_the_golden_report(self):
        import benchmark.compare as compare

        code, _stdout, stderr = self.run_main(["--output", "golden.json"])
        self.assertEqual(code, 0, stderr)
        plain = json.loads((self.directory / "golden.json").read_text(encoding="utf-8"))
        plain.pop("golden_replay")
        (self.directory / "plain.json").write_text(json.dumps(plain, ensure_ascii=False), encoding="utf-8")
        for pair in (("golden.json", "plain.json"), ("plain.json", "golden.json")):
            with self.subTest(pair=pair):
                stdout, stderr = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                    code = compare.main([str(self.directory / name) for name in pair])
                self.assertEqual(code, 2)
                self.assertIn("金标轨迹", stderr.getvalue())
                self.assertIn("benchmark.golden_pipeline", stderr.getvalue())

    def test_online_settings_refuse_to_replay(self):
        with mock.patch.object(golden, "online_components", return_value=["模型凭证（抽词会真调模型）"]), \
                mock.patch("benchmark.customer.simple_erp_runner", side_effect=AssertionError("库都不该建")):
            code, _stdout, stderr = self.run_main([])
        self.assertEqual(code, golden.EXIT_USAGE)
        self.assertIn("只在离线环境回放", stderr)
        self.assertFalse((self.directory / "runtime_data").exists(), "没跑就不写报告")


if __name__ == "__main__":
    unittest.main()
