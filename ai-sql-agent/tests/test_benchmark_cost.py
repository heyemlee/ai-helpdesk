"""
评测逐题记的成本和进度（`benchmark/cost.py`）：调用数、token、耗时、进度最大间隔。

这几个数是要不要换成工具循环的依据之一（设计稿 sql-agent-loop.md §7.2、§7.4 第 5 条），
算错了 A/B 就比错了。这里用假时钟和直接登记的用量钉住口径，不调模型。
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path

from ai_sql_agent.core.trace import record_usage, stage, usage_scope, usage_summary

REPO = str(Path(__file__).resolve().parent.parent)
if REPO not in sys.path:
    sys.path.insert(0, REPO)

from benchmark.cost import (  # noqa: E402
    RunMeter,
    a2a_stage_map,
    longest_silence,
    percentile,
    summarize_costs,
    usage_delta,
)


class FakeClock:
    """每读一次往前走一段：`steps` 依次是每次读数之间的间隔。"""

    def __init__(self, *steps):
        self.now = 100.0
        self.steps = list(steps)
        self.reads = 0

    def __call__(self):
        if self.reads:
            self.now += self.steps[self.reads - 1]
        self.reads += 1
        return self.now


class LongestSilenceTest(unittest.TestCase):
    def test_gap_from_start_to_first_progress_counts(self):
        self.assertEqual(longest_silence(0.0, [("routing", 9.0), ("planning", 10.0)], 12.0), (9.0, "start"))

    def test_gap_from_last_progress_to_end_counts(self):
        self.assertEqual(longest_silence(0.0, [("routing", 1.0), ("execution", 2.0)], 30.0), (28.0, "execution"))

    def test_gap_in_the_middle(self):
        gap, after = longest_silence(0.0, [("routing", 1.0), ("planning", 2.0), ("generation", 14.5)], 15.0)
        self.assertEqual((gap, after), (12.5, "planning"))

    def test_no_progress_at_all_is_one_long_silence(self):
        self.assertEqual(longest_silence(5.0, [], 47.0), (42.0, "start"))

    def test_equal_gaps_report_the_earliest(self):
        self.assertEqual(longest_silence(0.0, [("routing", 4.0), ("planning", 8.0)], 12.0), (4.0, "start"))


class RunMeterTest(unittest.TestCase):
    def test_records_entry_times_of_stages_sent_to_a2a_only(self):
        stage_map = a2a_stage_map()
        self.assertEqual(stage_map["sql_generation"], "generation", "照 A2A 服务的映射，不另抄一份")
        self.assertNotIn("memory_context", stage_map)

        # 读数：开始、routing、sql_generation、结束（memory_context 不在映射里，不读时钟）
        clock = FakeClock(3.0, 20.0, 1.5)
        with RunMeter(clock=clock) as meter:
            with stage("memory_context"):
                pass
            with stage("routing"):
                pass
            with stage("sql_generation"):
                pass
        record = meter.record()

        self.assertEqual([mark["stage"] for mark in record["progress"]], ["routing", "generation"])
        self.assertEqual([mark["at_s"] for mark in record["progress"]], [3.0, 23.0])
        self.assertEqual(record["duration_s"], 24.5)
        self.assertEqual((record["max_progress_gap_s"], record["max_progress_gap_after"]), (20.0, "routing"))

    def test_counts_model_calls_and_tokens_of_the_run(self):
        with RunMeter() as meter:
            # pipeline.run() 自己也包一层 usage_scope()：已有累加器就复用，记到这里
            with usage_scope():
                record_usage("planner", "m", prompt_tokens=100, completion_tokens=20, cache_read_tokens=60)
                record_usage("sql_generator", "m", prompt_tokens=50, completion_tokens=10, reasoning_tokens=4)
        record = meter.record()
        self.assertEqual(record["model_calls"], 2)
        self.assertEqual(
            (record["prompt_tokens"], record["completion_tokens"], record["total_tokens"]), (150, 30, 180)
        )
        self.assertEqual((record["cache_read_tokens"], record["reasoning_tokens"]), (60, 4))
        self.assertEqual(record["tokens_by_component"], {"planner": 120, "sql_generator": 60})

    def test_inside_an_outer_scope_only_the_run_itself_is_counted(self):
        with usage_scope():
            record_usage("earlier", "m", prompt_tokens=999, completion_tokens=1)
            with RunMeter() as meter:
                record_usage("planner", "m", prompt_tokens=10, completion_tokens=5)
            outer = usage_summary()
        record = meter.record()
        self.assertEqual((record["model_calls"], record["total_tokens"]), (1, 15))
        self.assertEqual(record["tokens_by_component"], {"planner": 15})
        self.assertEqual(outer["calls"], 2, "外层的累加器没被换掉，也没被清空")

    def test_no_model_calls_means_zero_not_missing(self):
        with RunMeter() as meter:
            pass
        record = meter.record()
        self.assertEqual(record["model_calls"], 0)
        self.assertEqual(record["cache_read_tokens"], 0)
        self.assertEqual(record["progress"], [])

    def test_record_before_the_run_finishes_is_refused(self):
        meter = RunMeter()
        with self.assertRaises(RuntimeError):
            meter.record()

    def test_failures_inside_the_run_propagate(self):
        with self.assertRaises(ValueError):
            with RunMeter():
                raise ValueError("boom")

    def test_usage_delta_handles_missing_optional_fields(self):
        before = {"calls": 1, "prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6,
                  "by_component": {"planner": 6}}
        after = {"calls": 3, "prompt_tokens": 25, "completion_tokens": 4, "total_tokens": 29,
                 "cache_read_tokens": 8, "by_component": {"planner": 6, "sql_generator": 23}}
        delta = usage_delta(before, after)
        self.assertEqual((delta["model_calls"], delta["total_tokens"], delta["cache_read_tokens"]), (2, 23, 8))
        self.assertEqual(delta["reasoning_tokens"], 0)
        self.assertEqual(delta["tokens_by_component"], {"sql_generator": 23})


class CostSummaryTest(unittest.TestCase):
    def test_percentile_is_nearest_rank_without_interpolation(self):
        values = list(range(1, 11))
        self.assertEqual(percentile(values, 0.95), 10)
        self.assertEqual(percentile(values, 0.5), 5)
        self.assertEqual(percentile([7.5], 0.95), 7.5)
        self.assertIsNone(percentile([], 0.95))

    def test_summary_skips_items_without_records(self):
        rows = [
            {"model_calls": 4, "prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110,
             "cache_read_tokens": 50, "duration_s": 2.0, "max_progress_gap_s": 1.0},
            {"model_calls": 6, "prompt_tokens": 300, "completion_tokens": 30, "total_tokens": 330,
             "duration_s": 6.0, "max_progress_gap_s": 5.0},
            {},
            None,
        ]
        summary = summarize_costs(rows)
        self.assertEqual(summary["items"], 2)
        self.assertEqual(summary["model_calls"]["median"], 5)
        self.assertEqual(summary["model_calls"]["p95"], 6)
        self.assertEqual(summary["duration_s"]["max"], 6.0)
        self.assertEqual(summary["tokens"]["total_tokens"], {"mean": 220.0, "sum": 440})
        self.assertEqual(summary["tokens"]["cache_read_tokens"], {"mean": 25.0, "sum": 50})
        self.assertEqual(summarize_costs([None, {}]), {"items": 0})


class RunnerRecordsCostTest(unittest.TestCase):
    """评测器逐题记成本：冒烟子集离线跑（Mock 模型），进度点都是 A2A 会发的 stage。"""

    def setUp(self):
        from ai_sql_agent.core import get_settings, reload_settings

        self._tmp = tempfile.TemporaryDirectory()
        self._cwd = os.getcwd()
        os.chdir(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(reload_settings)
        self.addCleanup(os.chdir, self._cwd)
        # unittest discover 不加载 conftest.py：换到临时目录（读不到 .env 和 runtime_data/ 里存的
        # 模型设置）后按当前环境重读一遍配置；还配着模型凭证（比如 shell 里导出了 Key）就跳过——
        # 这组只验离线入口，不该发真实请求、花钱
        reload_settings()
        if get_settings().has_model_credentials:
            self.skipTest("配着模型凭证：这组只验离线入口，不该发真实请求")

    def test_every_item_carries_cost_and_progress(self):
        from benchmark.run_benchmark import SMOKE_IDS
        from benchmark.runner import BenchmarkRunner

        runner = BenchmarkRunner()
        real_run = runner.pipeline.run

        def run(query, *args, **kwargs):
            # 假装 pipeline 里调了一次模型：记在这一题的成本里
            record_usage("planner", "fake", prompt_tokens=40, completion_tokens=8)
            return real_run(query, *args, **kwargs)

        runner.pipeline.run = run
        report = runner.run(ids=SMOKE_IDS)
        a2a_stages = set(a2a_stage_map().values())

        self.assertEqual(len(report.items), len(SMOKE_IDS))
        for item in report.items:
            with self.subTest(item=item.item_id):
                self.assertEqual(item.cost["model_calls"], 1)
                self.assertEqual(item.cost["total_tokens"], 48)
                self.assertTrue(item.cost["progress"], "流水线一定会经过几个 A2A 会发的 stage")
                self.assertLessEqual({mark["stage"] for mark in item.cost["progress"]}, a2a_stages)
                self.assertLessEqual(item.cost["max_progress_gap_s"], item.cost["duration_s"])
                self.assertIsNone(item.route_cost, "没给 router 就不记路由成本")
                self.assertIsNone(item.loop_trace, "流水线模式没有循环轨迹")

        payload = report.to_dict()
        self.assertEqual(payload["mode"], "pipeline")
        self.assertEqual(payload["cost"]["items"], len(SMOKE_IDS))
        self.assertEqual(payload["items"][0]["cost"]["model_calls"], 1)
        self.assertIn("loop_trace", payload["items"][0])


if __name__ == "__main__":
    unittest.main()
