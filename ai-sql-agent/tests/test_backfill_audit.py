"""
回填的触发审计（`benchmark/backfill_audit.py`，设计稿 pipeline-large-intermediate §8.1 第 3 条 b）。

只有不是最后一步、又超过 50 行的步骤，下一步才可能拿到句柄引用。三轮 A/B 入库的批次里，这样的步骤只出在
hard21–25 上：开关开不开，其余题次的回填一字不差。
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

from benchmark import backfill_audit as audit  # noqa: E402

HARD = ["hard21", "hard22", "hard23", "hard24", "hard25"]


def _step(rows, database="erp_db"):
    return {"database": database, "sql": "SELECT 1", "success": True, "row_count": rows}


def _batch(root, round_name, name, items, mode="pipeline"):
    directory = Path(root) / round_name / "batches"
    directory.mkdir(parents=True, exist_ok=True)
    payload = {"mode": mode, "items": items, "ab_batch": {"mode": mode}}
    (directory / f"{name}.json").write_text(json.dumps(payload), encoding="utf-8")


def run_main(argv):
    stdout, stderr = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        code = audit.main(argv)
    return code, stdout.getvalue(), stderr.getvalue()


class BaselineAuditTest(unittest.TestCase):
    """入库的三轮 A/B：触发的正好是 hard21–25。"""

    @classmethod
    def setUpClass(cls):
        cls.result = audit.scan()

    def test_only_the_five_large_intermediate_cases_trigger(self):
        self.assertEqual(self.result["triggered_ids"], HARD)

    def test_scans_every_batch_of_the_three_rounds(self):
        self.assertEqual([entry["round"] for entry in self.result["rounds"]], list(audit.AB_ROUNDS))
        self.assertEqual([entry["batches"] for entry in self.result["rounds"]], [16, 7, 4])
        self.assertEqual((self.result["items"], self.result["steps"]), (1652, 2048))

    def test_each_case_triggers_in_every_batch_that_ran_it(self):
        summary = audit.by_item(self.result["triggers"])
        for item_id in HARD:
            with self.subTest(item_id=item_id):
                entry = summary[item_id]
                self.assertEqual(entry["count"], 9, "三轮 × (流水线 1 批 + 循环 2 批)")
                self.assertEqual(dict(entry["modes"]), {"pipeline": 3, "loop": 6})
                self.assertEqual(entry["steps"], {1}, "都是第一步")

    def test_rendered_table(self):
        text = audit.render(self.result)
        self.assertIn("共 27 批、1,652 个题次、2,048 个步骤", text)
        self.assertIn("| hard23 | 9 | 3 / 6 | 1 | 490 | erp_db |", text)
        self.assertIn("触发的题：hard21、hard22、hard23、hard24、hard25（5 道题、45 个步骤）", text)


class SyntheticAuditTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = self._tmp.name
        _batch(self.root, "r1", "00-hard-pipeline-r1", [
            {"id": "big", "steps": [_step(51, "prod_db"), _step(1)]},
            {"id": "edge", "steps": [_step(50), _step(1)]},
            {"id": "last", "steps": [_step(3), _step(900)]},
            {"id": "single", "steps": [_step(2000)]},
            {"id": "none", "steps": []},
        ])
        _batch(self.root, "r2", "00-hard-loop-r1", [
            {"id": "big", "steps": [_step(5), _step(120, "svc_db"), _step(1)]},
        ], mode="loop")

    def test_only_non_last_steps_over_the_limit(self):
        result = audit.scan(Path(self.root), ["r1", "r2"])
        self.assertEqual(result["triggered_ids"], ["big"], "等于 50 行、最后一步、只有一步的都不算")
        self.assertEqual(
            [(t["round"], t["mode"], t["step"], t["row_count"], t["database"]) for t in result["triggers"]],
            [("r1", "pipeline", 1, 51, "prod_db"), ("r2", "loop", 2, 120, "svc_db")],
        )
        self.assertEqual((result["batches"], result["items"], result["steps"]), (2, 6, 10))

    def test_limit_is_a_parameter(self):
        self.assertEqual(audit.scan(Path(self.root), ["r1"], limit=49)["triggered_ids"], ["big", "edge"])

    def test_no_trigger_is_said_plainly(self):
        result = audit.scan(Path(self.root), ["r1"], limit=1000)
        self.assertEqual(result["triggers"], [])
        self.assertIn("没有一个非最后一步超过 1000 行", audit.render(result))

    def test_cli_json_and_errors(self):
        code, stdout, _stderr = run_main(["--root", self.root, "--round", "r1", "--round", "r2", "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(stdout)["triggered_ids"], ["big"])
        code, _stdout, stderr = run_main(["--root", self.root, "--round", "missing"])
        self.assertEqual(code, 2)
        self.assertIn("没有批次文件", stderr)


if __name__ == "__main__":
    unittest.main()
