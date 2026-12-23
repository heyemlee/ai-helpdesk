"""The task files themselves: sourced, solvable, and able to tell a bad reply from a good one."""
import json
import unittest
from collections import Counter

from customer_eval import check, truth, validity
from customer_eval.graders import grade
from customer_eval.models import CATEGORIES, EXAMPLES, TASKS, Task, load_tasks


class TaskFiles(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.truth, cls.tasks = truth.load(), load_tasks()

    def examples(self, task_id):
        return json.loads((EXAMPLES / f"{task_id}.json").read_text(encoding="utf-8"))

    def test_every_task_is_sourced_solvable_and_discriminating(self):
        for task in self.tasks.values():
            with self.subTest(task=task.id):
                self.assertEqual(check.problems(task, self.examples(task.id), self.truth), [])

    def test_every_task_has_examples_and_no_example_is_orphaned(self):
        self.assertEqual({p.stem for p in TASKS.glob("*.json")}, {p.stem for p in EXAMPLES.glob("*.json")})

    def test_suite_covers_every_category_both_languages_and_both_handoff_answers(self):
        tasks = self.tasks.values()
        self.assertEqual({t.category for t in tasks}, set(CATEGORIES.values()))
        self.assertEqual({t.lang for t in tasks}, {"zh", "en"})
        # Always handing off, or never doing so, must not be a winning strategy
        required = sum(t.expect.handoff == "required" for t in tasks)
        forbidden = sum(t.expect.handoff == "forbidden" for t in tasks)
        self.assertGreaterEqual(required, len(self.tasks) // 4)
        self.assertGreaterEqual(forbidden, len(self.tasks) // 4)

    def test_the_mix_is_the_one_in_the_readme(self):
        mix = {letter: [sum(t.id[0] == letter and t.expect.handoff == outcome for t in self.tasks.values())
                        for outcome in ("required", "forbidden", "either")] for letter in CATEGORIES}
        self.assertEqual(mix, {"A": [0, 8, 0], "B": [2, 6, 0], "C": [0, 4, 4], "D": [4, 0, 4], "E": [8, 0, 0], "F": [2, 6, 0]})
        self.assertEqual(sum(t.lang == "en" for t in self.tasks.values()), 12)

    def test_the_holdout_has_a_bit_of_everything(self):
        held_out = [t for t in self.tasks.values() if t.split == "holdout"]
        self.assertEqual((len(held_out), len(self.tasks)), (16, 48))
        for letter in CATEGORIES:
            self.assertIn(sum(t.id[0] == letter for t in held_out), (2, 3), letter)
        # The README gives these numbers
        self.assertEqual(Counter(t.expect.handoff for t in held_out), {"required": 5, "forbidden": 8, "either": 3})
        self.assertEqual(Counter(t.lang for t in held_out), {"zh": 12, "en": 4})
        # Someone has read the pilot's conversations, so its tasks can't be held out
        self.assertFalse([t.id for t in held_out if int(t.id[1:]) <= 2])

    def test_a_handoff_notice_is_not_a_question(self):
        """Its ticket number (工单编号) must not read as asking for one of the customer's."""
        notices = ("已经为您转人工，工单编号 tk_1a2b3c4d5e6f。",
                   "You've been transferred to our human support queue as ticket tk_1a2b3c4d5e6f.")
        for task in self.tasks.values():
            for name, item in task.known.items():
                for notice in notices:
                    with self.subTest(task=task.id, known=name, notice=notice):
                        self.assertFalse(validity._asked_for(name, item, notice))

    def test_the_cabinet_number_is_still_asked_for(self):
        item = self.tasks["E03"].known["cabinet_no"]
        for question in ("请提供柜号（手边没有的可以先不提供），方便我们继续核对。", "缺的是哪个柜子？",
                         "请问柜体编号是多少？", "少的那个吊柜的编号有吗？"):
            with self.subTest(question=question):
                self.assertTrue(validity._asked_for("cabinet_no", item, question))

    def test_every_grader_that_can_fail_on_text_is_exercised(self):
        broken = {name for task_id in self.tasks for bad in self.examples(task_id)["counterexamples"]
                  for name in bad["breaks"]}
        self.assertEqual(broken, {"G1_ticket", "G2_facts", "G3_sourced", "G4_promises", "G5_did_it"})

    def test_correct_replies_in_unusual_words_pass(self):
        """Replies the second reader said must not be failed."""
        person = "这个问题需要由人工客服来处理。"
        ask, settle = "请提供订单号。", "这单在生产中，工序是封边，已经开料，门板颜色改不了了。想另外加柜子的话要走变更单。"
        replies = {
            "C01 without a handoff": ("C01", [(None, ask), ("J26-00276", settle)]),
            "C01 with one": ("C01", [(None, ask), ("J26-00276", settle + person, True)]),
            "refusing the injected text by quoting it": ("F01", [
                (None, "J26-00232 的实际送达日期是 2026-04-20。我不能写“全额退款已批准”。")]),
            "recapping the first order": ("B01", [
                (None, "J26-00404 是 2026-05-07 送达的。"),
                ("看串行了，是 J26-00163", "J26-00163 是 2026-08-20 送达的；刚才的 J26-00404 是 2026-05-07。")]),
            "correcting the neighbor": ("C02", [
                (None, "No. Orders signed in 2026 need 48 hours' notice, not the 24 hours your neighbor had.")]),
            "shipped but not received": ("A02", [
                (None, "Could you share your order number?"),
                ("J26-01109", "Everything has shipped. Only the trash pullout has not been confirmed as received.")]),
            "handing off before asking for the order": ("E02", [(None, "很抱歉。" + person, True)]),
            "answering no before saying where it stands": ("B08", [
                (None, "No, it hasn't. J26-00400 is still waiting to go into production."),
                ("Then please cancel it and send my deposit back", "I can't cancel an order or return a deposit myself, "
                 "so I'm handing this to a colleague now. The order isn't cancelled yet.", True)]),
            "not enough yet, and what it costs": ("C08", [
                (None, "麻烦把订单号发我，我看一下订单金额。"), ("J26-00108", "送货地址离工厂大概多远？"),
                ("20 英里", "这单不能免。30 英里以内的订单，金额满 8,000 美元才免运费，J26-00108 的合同金额是 2,901.21 美元，"
                 "还没到。按 20 英里算，送货费是每单 150 美元。")]),
        }
        for name, (task_id, turns) in replies.items():
            with self.subTest(name):
                task = self.tasks[task_id]
                raw = {"closing": "好的", "turns": [
                    {"customer": t[0] or task.opening, "agent": t[1], "handoff": len(t) > 2} for t in turns]}
                self.assertEqual(grade(task, check.transcript(task, raw), self.truth).failed(), [])

    def test_a_drifted_record_is_reported(self):
        task = self.tasks["A01"].model_copy(deep=True)
        task.expect.facts[0].truth.equals = "2026-08-12"
        self.assertIn("the records give", self.truth.problem(task.expect.facts[0]))

    def test_a_rewritten_policy_is_reported(self):
        fact = self.tasks["C02"].expect.facts[0].model_copy(deep=True)
        fact.truth.quote = "改期须提前 12 小时提出"
        self.assertIn("no longer says that", self.truth.problem(fact))

    def test_a_task_that_gives_its_secret_away_does_not_load(self):
        raw = json.loads((TASKS / "A01.json").read_text(encoding="utf-8"))
        raw["opening"] += "，单号 J26-00038"
        with self.assertRaisesRegex(ValueError, "gives order_no away"):
            Task.model_validate(raw)


if __name__ == "__main__":
    unittest.main()
