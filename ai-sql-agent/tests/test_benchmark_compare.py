"""
两份评测报告逐题配对比较（`benchmark/compare.py`）。

A/B 的结论按「阈值 + 方向」下（设计稿 §7.4），所以配对和方向必须对：按（用例 id，轮次）配，
只在一边出现的不配；变好 / 变差分开数；bootstrap 区间按题整题重抽、种子固定、可复现。
"""
import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO = str(Path(__file__).resolve().parent.parent)
if REPO not in sys.path:
    sys.path.insert(0, REPO)

from benchmark.compare import (  # noqa: E402
    ReportError,
    bootstrap_mean_ci,
    compare_runs,
    describe,
    load_run,
    main,
    pair_runs,
)
from benchmark.report import REPORT_KIND  # noqa: E402


def _item(item_id, correct, *, category="single_table", calls=None, duration=None, silent=False):
    item = {"id": item_id, "category": category, "correct": correct, "silent_error": silent}
    if calls is not None:
        item["cost"] = {"model_calls": calls, "prompt_tokens": calls * 100, "completion_tokens": calls * 10,
                        "total_tokens": calls * 110, "cache_read_tokens": 0, "duration_s": duration or float(calls),
                        "max_progress_gap_s": 1.0}
    return item


def _run_report(rounds, *, mode="pipeline", suite="gate", model=None, commit="abc"):
    return {
        "kind": REPORT_KIND,
        "version": 1,
        "suite": suite,
        "mode": mode,
        "smoke": False,
        "dataset": "benchmark/dataset.json",
        "revision": {"commit": commit, "dirty": False},
        "model": model or {"credentials": True, "provider": "openai", "api_mode": "chat",
                           "chat_model": "m", "coder_model": "m"},
        "rounds": [{"round": number, "incomplete": False, "items": items}
                   for number, items in enumerate(rounds, 1)],
    }


class CompareTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.directory = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def write(self, name, payload):
        path = self.directory / name
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return path

    def test_pairs_by_case_and_round_and_counts_each_direction(self):
        base = load_run(self.write("base.json", _run_report([
            [_item("q1", True), _item("q2", False), _item("q3", True, category="cross_db"), _item("q4", True)],
            [_item("q1", True), _item("q2", True), _item("q3", True, category="cross_db"), _item("q4", True)],
        ], mode="pipeline")))
        candidate = load_run(self.write("candidate.json", _run_report([
            [_item("q1", True), _item("q2", True), _item("q3", False, category="cross_db"), _item("q5", True)],
            [_item("q1", False), _item("q2", True), _item("q3", True, category="cross_db"), _item("q5", True)],
        ], mode="loop")))

        pairing = pair_runs(base, candidate)
        self.assertEqual(len(pairing.pairs), 6, "q1–q3 × 2 轮")
        self.assertEqual(pairing.unpaired["items_only_in_base"], ["q4"])
        self.assertEqual(pairing.unpaired["items_only_in_candidate"], ["q5"])

        result = compare_runs(base, candidate)
        discordant = result["discordant"]
        self.assertEqual(discordant["improved_pairs"], ["q2#1"])
        self.assertEqual(discordant["regressed_pairs"], ["q3#1", "q1#2"])
        self.assertEqual((discordant["improved"], discordant["regressed"], discordant["net"]), (1, 2, -1))
        self.assertEqual((discordant["both_correct"], discordant["both_wrong"]), (3, 0))
        self.assertEqual(discordant["net_per_round"], -0.5)
        self.assertEqual(discordant["by_group"]["cross_db"]["regressed"], 1)
        self.assertEqual(discordant["by_group"]["single_db"]["improved"], 1)

        sides = result["sides"]
        self.assertEqual(sides["base"]["accuracy"], round(5 / 6, 4))
        self.assertEqual(sides["candidate"]["accuracy"], round(4 / 6, 4))
        self.assertEqual(sides["base"]["pass_k"], {"k": 2, "items": 3, "all_correct": 2, "value": round(2 / 3, 4)})
        self.assertEqual(sides["candidate"]["pass_k"]["all_correct"], 1)
        self.assertEqual(result["cost_diff"]["pairs"], 0, "没有成本记录就不比成本")
        lines = describe(result)
        self.assertTrue(any("变好 1 对，变差 2 对" in line for line in lines), lines)

    def test_cost_differences_with_a_reproducible_bootstrap(self):
        base_rounds = [[_item(f"q{n}", True, calls=4 + n % 3) for n in range(12)] for _ in range(3)]
        candidate_rounds = [[_item(f"q{n}", True, calls=6 + n % 3 + (n % 2)) for n in range(12)] for _ in range(3)]
        base = load_run(self.write("b.json", _run_report(base_rounds)))
        candidate = load_run(self.write("c.json", _run_report(candidate_rounds)))

        first = compare_runs(base, candidate, resamples=500, seed=7)
        again = compare_runs(base, candidate, resamples=500, seed=7)
        calls = first["cost_diff"]["metrics"]["model_calls"]
        self.assertEqual(first["cost_diff"], again["cost_diff"], "同样的种子，同样的区间")
        self.assertEqual(first["cost_diff"]["pairs"], 36)
        self.assertEqual(calls["mean_diff"], 2.5)
        self.assertLessEqual(calls["ci_low"], calls["mean_diff"])
        self.assertGreaterEqual(calls["ci_high"], calls["mean_diff"])
        self.assertGreater(calls["ci_low"], 0, "调用数一题不落地多")
        self.assertEqual(first["cost_diff"]["metrics"]["total_tokens"]["mean_diff"], 275.0)
        self.assertEqual(first["sides"]["base"]["cost"]["model_calls"]["median"], 5)
        self.assertEqual(first["sides"]["candidate"]["cost"]["model_calls"]["median"], 7.5)

    def test_bootstrap_of_a_constant_difference_is_that_constant(self):
        clusters = [[2.0, 2.0, 2.0] for _ in range(10)]
        self.assertEqual(bootstrap_mean_ci(clusters, resamples=200, seed=1), (2.0, 2.0))

    def test_bootstrap_resamples_whole_cases(self):
        # 一题的几轮一起抽：只有一题时每次抽到的都是它，区间退化成它自己的均值
        self.assertEqual(bootstrap_mean_ci([[1.0, 3.0]], resamples=50, seed=3), (2.0, 2.0))
        # 种子不同，区间可以不同；种子相同，一定相同
        clusters = [[float(n)] for n in range(20)]
        self.assertEqual(bootstrap_mean_ci(clusters, resamples=300, seed=11),
                         bootstrap_mean_ci(clusters, resamples=300, seed=11))

    def test_reads_legacy_reports_and_round_directories(self):
        legacy = {"total": 2, "correct": 1, "items": [_item("q1", True), _item("q2", False)]}
        single = load_run(self.write("legacy.json", legacy))
        self.assertEqual(sorted(single.rounds), [1])
        self.assertTrue(single.meta["legacy"])

        folder = self.directory / "baseline"
        folder.mkdir()
        for number in (1, 2, 10):
            (folder / f"round{number}.json").write_text(json.dumps(legacy), encoding="utf-8")
        rounds = load_run(folder)
        self.assertEqual(sorted(rounds.rounds), [1, 2, 3], "按 round 后面的数字排，10 排在最后")

        result = compare_runs(single, rounds)
        self.assertEqual(result["pairs"], 2)
        self.assertEqual(result["unpaired"]["rounds_only_in_candidate"], [2, 3])
        self.assertTrue(any("旧格式" in warning for warning in result["warnings"]))

    def test_refuses_incomplete_reports(self):
        cut = {"incomplete": True, "abort_reason": "model_unavailable", "partial_round": {"items": []}}
        with self.assertRaises(ReportError):
            load_run(self.write("cut.json", cut))
        half = _run_report([[_item("q1", True)]])
        half["rounds"][0]["incomplete"] = True
        with self.assertRaises(ReportError):
            load_run(self.write("half.json", half))
        with self.assertRaises(ReportError):
            load_run(self.write("other.json", {"hello": 1}))

    def test_warns_when_the_two_sides_were_not_set_up_alike(self):
        base = load_run(self.write("b.json", _run_report([[_item("q1", True)]], commit="aaa")))
        candidate = load_run(self.write("c.json", _run_report(
            [[_item("q1", True)]], commit="bbb",
            model={"credentials": True, "provider": "openai", "api_mode": "chat",
                   "chat_model": "m", "coder_model": "other"})))
        warnings = compare_runs(base, candidate)["warnings"]
        self.assertTrue(any("coder_model" in warning for warning in warnings), warnings)
        self.assertTrue(any("提交不一样" in warning for warning in warnings), warnings)

    def test_command_line(self):
        base = self.write("b.json", _run_report([[_item("q1", True, calls=3), _item("q2", False, calls=3)]]))
        candidate = self.write("c.json", _run_report([[_item("q1", True, calls=5), _item("q2", True, calls=5)]]))
        output = self.directory / "out" / "compare.json"
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = main([str(base), str(candidate), "--resamples", "100", "--output", str(output)])
        self.assertEqual(code, 0)
        self.assertIn("变好 1 对", stdout.getvalue())
        self.assertIn("种子 20261202", stdout.getvalue())
        saved = json.loads(output.read_text(encoding="utf-8"))
        self.assertEqual(saved["cost_diff"]["metrics"]["model_calls"]["mean_diff"], 2.0)

        stderr = io.StringIO()
        cut = self.write("cut.json", {"incomplete": True})
        with contextlib.redirect_stderr(stderr), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main([str(base), str(cut)]), 2)
        self.assertIn("incomplete", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
