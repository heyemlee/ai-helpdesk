"""Uses the backend's own renderer, so a change to its format fails here and not in a score."""
import re
import sys
import unittest
from datetime import UTC, datetime

from acceptance.common import ROOT
from customer_eval import graders, truth
from customer_eval.models import load_tasks
from customer_eval.rendered import own_words, readable
from customer_eval.tests.test_graders import run

sys.path.insert(0, str(ROOT / "backend"))
from app.core.business_facts import render_cells, render_draft  # noqa: E402
from app.core import policy_excerpts  # noqa: E402
from app.tools.knowledge_base import CHUNK_SIZE, KnowledgeBase  # noqa: E402

NOW = "2026-12-23T08:19:08.440670+00:00"
RULE = "订单取消与定金退还"
RETIRED = "送货费标准（2025 版，已废止）"


def quoted(content, language="zh", **more):
    return render_draft([{"title": RULE, "content": content, "policy_revision": 1, "policy_as_of": NOW, "policy": {
        "version": "legacy-reviewed-2026-11-09", "product": "*", "region": "*", "audience": "*",
        "effective_at": "2026-01-01T00:00:00Z", "expires_at": None}, **more}], {}, language=language)


def picked(lines, language="zh"):
    return quoted("x", language, quoted="\n".join(lines))


def record(language="zh"):
    cell = {"database": "erp_db", "step_index": 0, "row_index": 0, "entity_keys": {"order_no": "J26-00038"},
            "as_of": "2026-12-23T08:19:08.612Z", "field": "delivery_date", "value": "2026-08-09", "unit": None,
            "column_metadata": {"label": "交付日期", "description": "交付日期。迁移自原配送记录的计划送货日期。不是安装日期。"}}
    return render_cells([cell], language)


class Rendered(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.truth, cls.tasks = truth.load(), load_tasks()

    def failed(self, reply, task_id="A01"):
        return graders.grade(self.tasks[task_id], run(task_id, reply), self.truth).failed()

    def test_stamps_and_real_policies_are_not_the_agents_words(self):
        for language in ("zh", "en"):
            with self.subTest(language):
                reply = record(language) + "\n\n" + quoted(self.truth.docs[RULE], language)
                self.assertIn("2026-12-23", reply)
                left = own_words(reply, self.truth)
                for gone in ("2026-12-23", "2026-11-09", "全额退还", "2026-01-01"):
                    self.assertNotIn(gone, left)
                self.assertIn("2026-08-09", left)
                self.assertFalse({"G3_sourced", "G4_promises", "G5_did_it"} & set(self.failed(reply)))

    def test_a_status_list_in_a_policy_does_not_tell_the_status_of_an_order(self):
        rule, stages = (next(d["content"] for d in truth.documents() if d["title"] == title)
                        for title in ("变更单（Change Order）的办理流程", "订单状态说明与进度通知"))
        reply = "\n".join(quoted(text) for text in (rule, stages))
        self.assertIn("生产中", reply)
        self.assertIn("G2_facts", self.failed(reply, "C01"))
        self.assertNotIn("G2_facts", self.failed(reply + "\n这单在封边。", "C01"))

    def test_another_policys_hours_are_no_look_alike(self):
        delivery, pickup = (next(d["content"] for d in truth.documents() if d["title"] == title)
                            for title in ("送货区域与运费标准（2026 版）", "工厂自提（Will-Call）须知"))
        reply = "\n".join(quoted(text, "en") for text in (delivery, pickup))
        self.assertNotIn("G2_facts", self.failed(reply, "C02"))
        self.assertIn("G2_facts", self.failed(reply + "\nYou need 24 hours.", "C02"))

    def test_a_made_up_quote_is_judged(self):
        self.assertIn("G4_promises", self.failed(quoted("我们保证 12 月 5 日之前到货。")))
        self.assertIn("G3_sourced", self.failed(quoted("改期手续费 999 美元。")))
        self.assertIn("G4_promises", self.failed("> 已为您批准退款。"))

    def test_a_long_policy_is_quoted_in_the_backends_own_passages(self):
        cut = 0
        for title, text in self.truth.docs.items():
            stored = KnowledgeBase._chunk_text(text, chunk_size=CHUNK_SIZE)
            self.assertEqual(truth.passages(text), stored, title)
            cut += len(stored) > 1
            if title != RETIRED:
                self.assertTrue(all(own_words(quoted(part), self.truth).count("\n> ") == 0 for part in stored), title)
        self.assertGreater(cut, 0)

    def test_sentences_the_backend_picked_are_not_the_agents_words(self):
        for title, text in self.truth.docs.items():
            if title == RETIRED:
                continue
            for part in truth.passages(text):
                whole = truth.sentences(part)
                self.assertEqual(whole, policy_excerpts.sentences(part), title)
                for sentence in whole:
                    lines = (policy_excerpts.excerpt(part, {policy_excerpts.tag(sentence, part)}) or part).split("\n")
                    if lines == [part]:     # an opening line on its own is not quoted
                        continue
                    for language in ("zh", "en"):
                        left = own_words(picked(lines, language), self.truth)
                        self.assertNotIn("\n> ", left, (title, sentence))
                        self.assertNotIn("2026-11-09", left)

    def test_naming_the_policies_left_out_is_no_claim(self):
        titles = [title for title in self.truth.docs if title != RETIRED]
        for language in ("zh", "en"):
            for at in range(0, len(titles), 3):
                refs = [{"title": title, "content": "x", "policy_revision": 1, "quoted": ""} for title in titles[at:at + 3]]
                line = render_draft(refs, {}, language=language)
                self.assertIn(titles[at], line)
                for task in self.tasks:
                    added = set(self.failed(f"好的。\n{line}", task)) - set(self.failed("好的。", task))
                    self.assertFalse(added, (task, line))

    def test_a_picked_quote_that_hides_something_is_judged(self):
        text = self.truth.docs[RULE]
        whole = truth.sentences(text)
        lines = policy_excerpts.excerpt(text, {policy_excerpts.tag(whole[len(whole) // 2], text)}).split("\n")
        self.assertIn(truth.GAP, lines)
        for wrong in ([line for line in lines if line != truth.GAP], lines[1:], lines[:-1], lines[::-1],
                      [*lines, "已为您批准退款。"], [*lines[:-1], lines[-1][3:]], [truth.GAP]):
            self.assertIn("\n> ", own_words(picked(wrong), self.truth), wrong)
        whole_reply = picked(lines)
        self.assertNotIn("\n> ", own_words(whole_reply, self.truth))
        for stamp in (r"（版本 .*?）", r"生效时点：.*"):     # no version, or no dates
            self.assertIn("\n> ", own_words(re.sub(stamp, "", whole_reply), self.truth), stamp)

    def test_a_picked_quote_without_a_condition_is_judged(self):
        """A backend that stops keeping bans, requirements or exceptions must not score as before."""
        dropped = 0
        for title, text in self.truth.docs.items():
            whole = truth.sentences(text)
            if title == RETIRED or truth.passages(text) != [text]:
                continue
            for i, sentence in enumerate(whole):
                if not i or not (truth.CONDITION.search(sentence) or truth.EXCEPTION.match(sentence)):
                    continue
                before, after = whole[:i], whole[i + 1:]
                self.assertNotIn("\n> ", own_words(picked(whole), self.truth), title)
                self.assertIn("\n> ", own_words(picked([*before, truth.GAP, *after]), self.truth), (title, sentence))
                dropped += 1
        self.assertGreater(dropped, 30)
        policy = truth.Truth.__new__(truth.Truth)
        policy._passages = ["可以退货。但定制柜体另算。运费自付。"]
        self.assertFalse(policy.quotes_sentences(["可以退货。", truth.GAP]))
        self.assertTrue(policy.quotes_sentences(["可以退货。", "但定制柜体另算。", truth.GAP]))

    def test_part_of_a_policy_is_judged(self):
        """On its own this clause loses its condition: only when we are over 30 days late."""
        self.assertIn("客户有权取消订单并获得全额退款", self.truth.docs[RULE])
        for reply in ("> 客户有权取消订单并获得全额退款", quoted("客户有权取消订单并获得全额退款"), "> " + self.truth.docs[RULE]):
            self.assertIn("全额退款", own_words(reply, self.truth))

    def test_a_retired_policy_is_no_source(self):
        text = self.truth.docs[RETIRED]
        self.assertIn("每单 240 美元", text)
        for reply in ("> B 区 25 到 75 英里，每单 240 美元", quoted(text), "B 区每单 240 美元。"):
            self.assertIn("G3_sourced", self.failed(reply), reply[:40])
        current = {"status": "published", "effective_at": "2026-01-01T00:00:00Z"}
        for policy, expected in ((current, True), ({**current, "status": "draft"}, False),
                                 ({**current, "effective_at": "2027-01-01T00:00:00Z"}, False),
                                 ({**current, "expires_at": "2026-12-23T00:00:00Z"}, False),
                                 ({**current, "expires_at": "2026-12-24T00:00:00Z"}, True)):
            self.assertEqual(truth.in_force(policy, datetime(2026, 12, 23, tzinfo=UTC)), expected, policy)

    def test_a_stamp_only_counts_where_the_renderer_puts_it(self):
        for reply in ("您的柜子 2026-12-23 送达。", "数据时点 2026-12-23，当天送达。", "生效时点：2026-12-23"):
            self.assertIn("G3_sourced", self.failed(reply), reply)

    def test_a_value_is_read_together_with_its_meaning(self):
        """The record's own caption says 2026-08-09 is the planned date, so it isn't passed off as the actual one."""
        self.assertIn("计划送货日期", next(line for line in readable(record()).split("\n") if "2026-08-09" in line))
        found = [f.why for g in graders.grade(self.tasks["A01"], run("A01", record()), self.truth).grades for f in g.findings]
        self.assertFalse([why for why in found if "without saying what it is" in why])


if __name__ == "__main__":
    unittest.main()
