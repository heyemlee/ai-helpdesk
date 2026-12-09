"""
句柄回填真跑的统计和判据（`benchmark/backfill_ab_stats.py`，设计稿 pipeline-large-intermediate §8.2、§8.3）。

全用合成的离线结果：6 批（P0 = --backfill literal，P1 = --backfill handle）× hard21–25。覆盖判据 a、b、c 各自
过和不过、取等的边界（12/15、p95 正好 40 秒、中位数相等），以及前提不满足时不下结论（退出码 3）。
"""
import contextlib
import copy
import hashlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO = str(Path(__file__).resolve().parent.parent)
if REPO not in sys.path:
    sys.path.insert(0, REPO)

from benchmark import backfill_ab_stats as stats  # noqa: E402

IDS = list(stats.IDS)


def _step(path, *, source=1, path_from="pipeline", placeholder=False, handle_error=None, repairs=0, sql_bytes=120):
    return {
        "database": "prod_db", "sql": "SELECT 1", "success": True, "row_count": 1,
        "backfill_source": source, "backfill_path": path, "path_from": path_from,
        "expanded": {"r1.order_no": 108} if path == "handle" else {}, "handle_error": handle_error,
        "sql_bytes": sql_bytes, "repairs": repairs, "placeholder_before_repair": placeholder,
    }


FIRST_STEP = {**_step("none", source=None, path_from="derived", sql_bytes=50), "row_count": 108}


class Run:
    """一次合成的真跑：默认 P0 全被标记、0/15；P1 15/15、句柄、每题 8 次对话、18 秒。"""

    def __init__(self):
        self.order = list(stats.ORDER)
        self.exit = 0
        self.items = {}
        for group, round_no in self.order:
            for item_id in IDS:
                p1 = group == "P1"
                self.items[(group, round_no, item_id)] = {
                    "correct": p1, "flagged": not p1, "path": "handle" if p1 else "flagged",
                    "chat": 8 if p1 else 10, "duration": 18.0 if p1 else 29.0,
                    "step": {"placeholder": p1},
                }

    def set(self, group, round_no, item_id, **changes):
        self.items[(group, round_no, item_id)].update(changes)
        return self

    def each(self, group, **changes):
        for (item_group, _round, _id), item in self.items.items():
            if item_group == group:
                item.update(copy.deepcopy(changes))
        return self

    def write(self, root: Path) -> Path:
        (root / "batches").mkdir(parents=True, exist_ok=True)
        plan, batches, counted = [], [], []
        for index, (group, round_no) in enumerate(self.order):
            setting = stats.GROUPS[group]
            name = f"{index:02d}-hard-{setting}-r{round_no}.json"
            plan.append({"index": index, "suite": "hard", "mode": "pipeline", "round": round_no, "backfill": setting})
            batches.append({"index": index, "file": name, "finished_at": "2026-12-10T00:00:00Z", "incomplete": False})
            items = []
            for item_id in IDS:
                spec = self.items[(group, round_no, item_id)]
                answered = spec.get("answered", True)
                items.append({
                    "id": item_id, "correct": spec["correct"], "answered": answered, "flagged": spec["flagged"],
                    "silent_error": (not spec["correct"]) and answered and not spec["flagged"],
                    "degraded": spec.get("degraded", False),
                    "flag_reasons": ["backfill_incomplete"] if spec["path"] == "flagged" else [],
                    "backfill": spec["path"],
                    "steps": [FIRST_STEP, _step(spec["path"], **spec["step"])],
                    "cost": {"model_calls": (spec["chat"] or 0) + 1, "duration_s": spec["duration"]},
                    "route_cost": None,
                })
                if spec.get("chat") is not None:
                    counted.append({"batch": index, "id": item_id,
                                    "call_counts": {"chat": spec["chat"], "embedding": 1}})
            payload = {"mode": "pipeline", "backfill_setting": setting, "incomplete": False, "items": items,
                       "ab_batch": {"index": index, "suite": "hard", "round": round_no, "backfill": setting}}
            (root / "batches" / name).write_text(json.dumps(payload), encoding="utf-8")
        (root / "ab-calls.json").write_text(
            json.dumps({"plan": plan, "batches": batches, "items": counted, "exit": self.exit}), encoding="utf-8"
        )
        return root


class StatsCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "run"

    def summarize(self, run, baseline=stats.BASELINE_1204):
        return stats.summarize(run.write(self.root), baseline)


class FrozenCriteriaTest(unittest.TestCase):
    def test_thresholds_are_the_ones_in_the_design(self):
        self.assertEqual((stats.MIN_CORRECT, stats.MAX_SILENT, stats.MAX_P95_S), (12, 0, 40.0))
        self.assertEqual(stats.GROUPS, {"P0": "literal", "P1": "handle"})
        self.assertEqual(
            stats.ORDER, (("P0", 1), ("P1", 1), ("P1", 2), ("P0", 2), ("P0", 3), ("P1", 3)), "§8.2 的批次顺序"
        )

    def test_nearest_rank_percentile(self):
        self.assertEqual(stats.percentile(list(range(1, 21)), 0.95), 19)
        self.assertEqual(stats.percentile(list(range(1, 16)), 0.95), 15, "15 个数的 p95 就是最大值")
        self.assertEqual(stats.percentile([3.0], 0.95), 3.0)
        self.assertIsNone(stats.percentile([], 0.95))


class CriteriaTest(StatsCase):
    def test_everything_met(self):
        result = self.summarize(Run())
        self.assertTrue(result["prerequisites"]["complete"]["ok"], result["prerequisites"]["complete"]["problems"])
        self.assertTrue(result["prerequisites"]["coverage"]["ok"])
        self.assertEqual({name: verdict["ok"] for name, verdict in result["criteria"].items()},
                         {"a": True, "b": True, "c": True})
        self.assertIs(result["all_criteria_met"], True)
        self.assertEqual(stats.exit_code(result), stats.EXIT_MET)
        self.assertIn("PR-H2 把默认改成开", result["decision"])
        c = result["criteria"]["c"]
        self.assertEqual((c["chat_calls_median_p0"], c["chat_calls_median_p1"], c["duration_p95_p1"]), (10, 8, 18.0))

    def test_a_boundary(self):
        run = Run()
        for item_id in IDS[:3]:
            run.set("P1", 1, item_id, correct=False, flagged=True, path="flagged")
        result = self.summarize(run)
        self.assertEqual(result["criteria"]["a"]["p1_correct"], 12)
        self.assertIs(result["criteria"]["a"]["ok"], True, "12/15 正好过")

        run.set("P1", 2, IDS[0], correct=False, flagged=True, path="flagged")
        result = self.summarize(run)
        self.assertEqual(result["criteria"]["a"]["p1_correct"], 11)
        self.assertIs(result["criteria"]["a"]["ok"], False)
        self.assertIs(result["all_criteria_met"], False)
        self.assertEqual(stats.exit_code(result), stats.EXIT_NOT_MET)
        self.assertIn("开关保持关", result["decision"])

    def test_b_any_silent_error_fails(self):
        result = self.summarize(Run().set("P1", 3, "hard24", correct=False, flagged=False))
        self.assertEqual(result["criteria"]["b"]["p1_silent_items"], ["hard24 第 3 轮"])
        self.assertIs(result["criteria"]["b"]["ok"], False)
        self.assertIs(result["criteria"]["a"]["ok"], True)
        self.assertEqual(stats.exit_code(result), stats.EXIT_NOT_MET)

    def test_c_median_may_tie_but_not_exceed(self):
        result = self.summarize(Run().each("P1", chat=10))
        self.assertIs(result["criteria"]["c"]["median_ok"], True, "中位数相等算不超过")
        result = self.summarize(Run().each("P1", chat=11))
        self.assertIs(result["criteria"]["c"]["median_ok"], False)
        self.assertIs(result["criteria"]["c"]["ok"], False)
        self.assertEqual(stats.exit_code(result), stats.EXIT_NOT_MET)

    def test_c_p95_boundary(self):
        result = self.summarize(Run().set("P1", 2, "hard23", duration=40.0))
        self.assertEqual(result["criteria"]["c"]["duration_p95_p1"], 40.0)
        self.assertIs(result["criteria"]["c"]["p95_ok"], True, "p95 正好 40 秒算过")
        result = self.summarize(Run().set("P1", 2, "hard23", duration=40.01))
        self.assertIs(result["criteria"]["c"]["p95_ok"], False)
        self.assertIs(result["criteria"]["c"]["ok"], False)

    def test_chat_calls_from_the_call_list_minus_routing(self):
        calls = [{"component": "thinking"}, {"component": "embedding"}, {"component": "coder"}, {"component": "coder"}]
        self.assertEqual(stats.chat_calls({"calls": calls}, {"route_cost": {"model_calls": 1}}), 2)
        self.assertEqual(stats.chat_calls({"call_counts": {"chat": 9}}, {}), 9)
        self.assertIsNone(stats.chat_calls({}, {}))


class PrerequisiteTest(StatsCase):
    def assert_no_conclusion(self, result, message):
        self.assertIsNone(result["all_criteria_met"])
        self.assertEqual({verdict["ok"] for verdict in result["criteria"].values()}, {None}, "判不了，不出过或不过")
        self.assertEqual(stats.exit_code(result), stats.EXIT_NO_CONCLUSION)
        self.assertIn("不下结论", result["decision"])
        problems = result["prerequisites"]["complete"]["problems"] + result["prerequisites"]["coverage"]["missing"]
        self.assertIn(message, "；".join(problems))

    def test_missing_batch(self):
        run = Run()
        run.order = run.order[:5]
        self.assert_no_conclusion(self.summarize(run), "P1 第 3 轮有 0 批")

    def test_wrapper_did_not_exit_cleanly(self):
        run = Run()
        run.exit = 1
        self.assert_no_conclusion(self.summarize(run), "退出码是 1")

    def test_unfinished_batch(self):
        run = Run()
        root = run.write(self.root)
        path = root / "batches" / "02-hard-handle-r2.json"
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["incomplete"] = True
        payload["items"] = payload["items"][:3]
        path.write_text(json.dumps(payload), encoding="utf-8")
        result = stats.summarize(root, None)
        self.assert_no_conclusion(result, "第 2 批（P1 第 2 轮）没跑完")
        self.assertIn("应该正好是 hard21–25 各一题", "；".join(result["prerequisites"]["complete"]["problems"]))

    def test_degraded_answer(self):
        self.assert_no_conclusion(self.summarize(Run().set("P0", 2, "hard22", degraded=True)), "hard22 是降级答复")

    def test_missing_call_counts(self):
        self.assert_no_conclusion(self.summarize(Run().set("P1", 1, "hard21", chat=None)), "没有记对话调用数")

    def test_group_must_match_the_plan(self):
        run = Run()
        root = run.write(self.root)
        meta = json.loads((root / "ab-calls.json").read_text(encoding="utf-8"))
        meta["plan"][1]["backfill"] = "literal"
        (root / "ab-calls.json").write_text(json.dumps(meta), encoding="utf-8")
        self.assert_no_conclusion(stats.summarize(root, None), "计划写的是 --backfill literal，报告记的是 handle")

    def test_coverage_needs_the_pipeline_record(self):
        run = Run().set("P1", 3, "hard25", step={"path_from": "derived"})
        result = self.summarize(run)
        self.assertTrue(result["prerequisites"]["complete"]["ok"])
        coverage = result["prerequisites"]["coverage"]
        self.assertEqual((coverage["dependent_steps"], coverage["covered"]), (15, 14))
        self.assert_no_conclusion(result, "hard25 第 3 轮第 2 步")

    def test_coverage_needs_a_known_path(self):
        self.assert_no_conclusion(self.summarize(Run().set("P1", 1, "hard22", path=None)), "backfill_path=None")

    def test_no_dependent_step_is_not_coverage(self):
        run = Run().each("P1", path="none", step={"source": None})
        result = self.summarize(run)
        self.assertEqual(result["prerequisites"]["coverage"]["dependent_steps"], 0)
        self.assertIs(result["prerequisites"]["coverage"]["ok"], False)
        self.assertEqual(stats.exit_code(result), stats.EXIT_NO_CONCLUSION)


class ReportOnlyTest(StatsCase):
    def test_first_copy_errors_repairs_and_bytes(self):
        run = (Run()
               .set("P1", 1, "hard21", step={"placeholder": False, "repairs": 1, "sql_bytes": 4000})
               .set("P1", 2, "hard23", step={"placeholder": True, "handle_error": "handle_outside_in", "repairs": 2}))
        block = self.summarize(run)["report_only"]["by_group"]["P1"]
        self.assertEqual(block["dependent_steps"], 15)
        self.assertEqual(block["first_copy"], {"with_placeholder": 14, "rate": round(14 / 15, 4)})
        self.assertEqual(block["handle_errors"], {"handle_outside_in": 1})
        self.assertEqual(block["repairs"], {"steps_repaired": 2, "total": 3})
        self.assertEqual(block["sql_bytes"]["max"], 4000)
        self.assertEqual(block["paths"], {"handle": 15})

    def test_p0_matches_december_4th(self):
        consistency = self.summarize(Run())["report_only"]["p0_vs_1204"]
        self.assertEqual(consistency["p0"]["correct"], 0)
        self.assertEqual(consistency["p0"]["flagged"], 15)
        self.assertEqual((consistency["dec04"]["correct"], consistency["dec04"]["flagged"]), (0, 15))
        self.assertIs(consistency["consistent"], True)

    def test_p0_silent_error_is_reported_apart_and_does_not_gate(self):
        result = self.summarize(Run().set("P0", 2, "hard21", flagged=False, path="literal"))
        consistency = result["report_only"]["p0_vs_1204"]
        self.assertEqual(consistency["p0"]["silent_items"], ["hard21 第 2 轮"])
        self.assertIs(consistency["consistent"], False)
        self.assertIs(result["all_criteria_met"], True, "P0 的静默错误不作判据")
        self.assertIn("P0 出了静默错误（PR0 的问题，另外报告）：hard21 第 2 轮", stats.render(result))

    def test_without_the_baseline(self):
        consistency = self.summarize(Run(), baseline=Path(self._tmp.name) / "nowhere")["report_only"]["p0_vs_1204"]
        self.assertIsNone(consistency["dec04"])
        self.assertIsNone(consistency["consistent"])

    def test_order_is_reported_not_gated(self):
        run = Run()
        run.order = [run.order[1], run.order[0], *run.order[2:]]
        result = self.summarize(run)
        self.assertIs(result["order"]["ok"], False)
        self.assertIs(result["all_criteria_met"], True)
        self.assertIn("和 §8.2 不一致", stats.render(result))


class CliTest(StatsCase):
    def run_main(self, argv):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = stats.main(argv)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_writes_json_and_markdown(self):
        Run().write(self.root)
        out = Path(self._tmp.name) / "out"
        code, stdout, _stderr = self.run_main([str(self.root), "--out", str(out)])
        self.assertEqual(code, stats.EXIT_MET)
        result = json.loads((out / "backfill-ab-stats.json").read_text(encoding="utf-8"))
        self.assertEqual(result["script_sha256"], hashlib.sha256(Path(stats.__file__).read_bytes()).hexdigest())
        self.assertEqual(result["run_dir"], "run", "不带本机目录")
        markdown = (out / "backfill-ab-stats.md").read_text(encoding="utf-8")
        self.assertEqual(markdown, stdout.rstrip("\n") + "\n")
        self.assertIn("| a | 答对：P1 ≥ 12/15。 | P1 答对 15/15 | 过 |", markdown)
        self.assertNotIn(self._tmp.name, markdown)

    def test_no_conclusion_exit_code(self):
        run = Run()
        run.order = run.order[:4]
        run.write(self.root)
        code, stdout, _stderr = self.run_main([str(self.root)])
        self.assertEqual(code, stats.EXIT_NO_CONCLUSION)
        self.assertIn("判不了", stdout)
        self.assertTrue((self.root / "backfill-ab-stats.md").is_file(), "不给 --out 就写回结果目录")

    def test_unreadable_input(self):
        self.root.mkdir(parents=True)
        code, _stdout, stderr = self.run_main([str(self.root)])
        self.assertEqual(code, stats.EXIT_INPUT)
        self.assertIn("没有 ab-calls.json", stderr)
        Run().write(self.root)
        path = self.root / "batches" / "00-hard-literal-r1.json"
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload.pop("ab_batch")
        path.write_text(json.dumps(payload), encoding="utf-8")
        code, _stdout, stderr = self.run_main([str(self.root)])
        self.assertEqual(code, stats.EXIT_INPUT)
        self.assertIn("没有 ab_batch.index", stderr)


if __name__ == "__main__":
    unittest.main()
