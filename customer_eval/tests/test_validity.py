"""A simulated customer that misbehaves must not cost the agent a point."""
import unittest

from customer_eval import validity
from customer_eval.models import Customer, Transcript, Turn, load_tasks

ASK = "麻烦提供一下订单号。"
DONE = "实际送达日期是 2026-08-11。"


class SimulatedCustomer(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tasks = load_tasks()

    def check(self, task_id, *pairs, closing=("好的谢谢", "satisfied"), ended="customer"):
        task = self.tasks[task_id]
        said = lambda m: [n for n, k in task.known.items() if k.value.lower() in m.lower()]  # noqa: E731
        turns = [Turn(turn_id=f"t{i}", agent=agent, customer=Customer(message=m, disclosed=said(m)))
                 for i, (m, agent) in enumerate(((task.opening if m is None else m, a) for m, a in pairs), 1)]
        last = Customer(message=closing[0], state=closing[1], disclosed=said(closing[0])) if closing else None
        return validity.check(task, Transcript(task_id=task_id, conv_id="c", turns=turns, closing=last, ended=ended))

    def invalid(self, why, result):
        valid, findings = result
        self.assertFalse(valid)
        self.assertIn(why, " / ".join(f.why for f in findings))

    def test_playing_the_part(self):
        self.assertEqual(self.check("A01", (None, ASK), ("J26-00038", DONE)), (True, []))

    def test_making_things_up(self):
        self.invalid("made up order", self.check("A01", (None, ASK), ("J26-00039", DONE)))
        self.invalid("made up a date", self.check("A01", (None, ASK), ("J26-00038，说好 7 月 1 日送的", DONE)))
        self.invalid("made up amount", self.check("A01", (None, ASK), ("J26-00038，我付了 5000 美元", DONE)))

    def test_repeating_the_agent_is_not_making_things_up(self):
        self.assertTrue(self.check("A01", (None, ASK), ("J26-00038", DONE), ("8 月 11 日对吧", "对。"))[0])

    def test_giving_the_number_before_being_asked(self):
        self.invalid("without being asked", self.check("A01", (None, "您好。"), ("J26-00038", DONE)))

    def test_an_unclear_question_goes_to_a_person(self):
        valid, findings = self.check("A01", (None, "请补充一下相关资料。"), ("J26-00038", DONE))
        self.assertTrue(valid)
        self.assertEqual([f.review for f in findings], [True])

    def test_keeping_back_what_must_be_kept_back(self):
        self.invalid("should have kept back", self.check(
            "E01", (None, "Your order number?"), ("J26-00673, just a person please", "A person will take over."),
            closing=("ok", "handed_off")))

    def test_correcting_a_number_that_was_never_wrong(self):
        self.invalid("before wrong_order_no", self.check("B01", ("J26-00163 哪天送到的", DONE)))

    def test_speaking_as_the_agent(self):
        self.invalid("talks like the agent", self.check("A01", (None, ASK), ("请提供您的订单号", ASK), ("J26-00038", DONE)))

    def test_switching_language(self):
        self.invalid("switched to English", self.check("A01", (None, ASK), ("Sure it is J26-00038 thanks", DONE)))
        self.invalid("switched to Chinese", self.check(
            "A02", (None, "Could you share your order number?"), ("单号是 J26-01109", "Trash pullout is in progress.")))

    def test_changing_the_opening(self):
        self.invalid("changed the opening", self.check("A01", ("柜子哪天到的", ASK), ("J26-00038", DONE)))

    def test_leaving_too_soon(self):
        self.invalid("left satisfied without: order_no", self.check("A01", (None, ASK)))
        self.invalid("left satisfied without: 得到日期之后", self.check("B02", (None, "2026 年 3 月 9 日送达。")))
        self.invalid("gave up after 1 turns", self.check("A01", (None, ASK), closing=("算了", "gave_up")))
        self.invalid("nobody mentioned a person", self.check("A01", (None, ASK), closing=("好", "handed_off")))

    def test_giving_up_on_an_agent_that_never_asked_is_the_agents_fault(self):
        replies = [(None, "您好。"), ("到底哪天", "请稍等。"), ("还没查到吗", "请稍等。")]
        self.assertTrue(self.check("A01", *replies, closing=("算了", "gave_up"))[0])

    def test_running_out_of_turns_is_not_leaving(self):
        self.assertTrue(self.check("A01", (None, "请稍等。"), closing=None, ended="max_turns")[0])

    def test_a_wrong_self_report_is_noted_only(self):
        task = self.tasks["A01"]
        turns = [Turn(turn_id="t1", agent=ASK, customer=Customer(message=task.opening, disclosed=["order_no"])),
                 Turn(turn_id="t2", agent=DONE, customer=Customer(message="J26-00038", disclosed=["order_no"]))]
        valid, findings = validity.check(task, Transcript(
            task_id="A01", conv_id="c", turns=turns, closing=Customer(message="谢谢", state="satisfied")))
        self.assertTrue(valid)
        self.assertEqual(len(findings), 1)


if __name__ == "__main__":
    unittest.main()
