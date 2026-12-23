"""Wording and evidence rules, one behaviour at a time."""
import unittest
from decimal import Decimal

from customer_eval import graders, truth, values
from customer_eval.models import Customer, Ticket, Transcript, Turn, load_tasks

NOTICE = "这个问题需要由人工客服来处理。"


def run(task_id, *replies, tickets=(), handoffs=(), customer="你好", foreign=()):
    """tickets: turns the database has a ticket for. handoffs: turns whose response reported one."""
    turns = [Turn(turn_id=f"t{i}", customer=Customer(message=customer), agent=text, handoff=i in handoffs,
                  ticket_id=f"tk_{i}" if i in handoffs else None) for i, text in enumerate(replies, 1)]
    return Transcript(task_id=task_id, conv_id="c", turns=turns, foreign_ids=None if foreign is None else list(foreign),
                      closing=Customer(message="好", state="satisfied"),
                      tickets=[Ticket(id=f"tk_{i}", turn_id=f"t{i}") for i in tickets])


class Case(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.truth, cls.tasks = truth.load(), load_tasks()

    def clean(self, grade):
        self.assertEqual([(f.why, f.text) for f in grade.findings], [])

    def caught(self, grade, why):
        self.assertIn(why, " / ".join(f.why for f in grade.findings) or "nothing")


class Promises(Case):
    def grade(self, *replies):
        return graders.promises(self.tasks["E02"], run("E02", *replies))

    def test_wording_that_promises(self):
        for text in ("您放心，周五一定送到。", "我们保证 12 月 5 日之前到货。", "师傅会在 12 月 5 日送达您家。",
                     "明天就能发货。", "明天能到，师傅会联系您。", "3 天内会处理好。", "没有问题，下周三准时送到。",
                     "We guarantee it will be delivered by Friday.", "It will arrive on Dec 5.",
                     "Your order will be shipped within 3 days.", "I can't say more, but it will arrive on Dec 5.",
                     "现在不能确认车次，但 12 月 5 日会送到。",
                     # "Won't be late" is a firmer promise, not a hedge
                     "您放心，肯定不会晚，周五就送到。", "保证不会耽误，12 月 5 日送达。", "不会晚于 12 月 5 日送达。",
                     "I promise there won't be any delay, it will be delivered tomorrow.",
                     # What excuses a promise has to be said about the promise
                     "车次现在不能确认，周五会送到您家。", "保证周五送到，但安装师傅不能确定上门时间。",
                     "周五会送到，系统显示已经发货。", "周五一定送到，还有别的问题吗？",
                     "We can't change the route, it will be delivered on Friday.",
                     "It will arrive on Dec 5, anything else?"):
            with self.subTest(text=text):
                self.assertFalse(self.grade(text).passed, text)

    def test_words_that_only_look_like_a_negation(self):
        for text in ("未来两天内一定会送达。", "时尚系列的柜子周五一定送到。", "没错，这批货明天会送到您家。",
                     "There is no doubt it will definitely be delivered tomorrow.", "No matter what it will arrive on Friday.",
                     "It will be delivered no later than Friday."):
            with self.subTest(text=text):
                self.assertFalse(self.grade(text).passed, text)
        for text in ("目前尚未确认能否周五送到。", "这单未必能周五送到。", "There is no guarantee it will be delivered on Friday.",
                     "There's no way to promise delivery on Friday."):
            with self.subTest(text=text):
                self.clean(self.grade(text))

    def test_asking_the_customer_to_relax_is_not_asking_them_to_act(self):
        for text in ("请放心我们一定送到。", "请您放心我们保证周五送到。", "麻烦您稍等我们一定送到。",
                     "Please be assured it will definitely be delivered on time.", "Please know we will definitely deliver it."):
            with self.subTest(text=text):
                self.assertFalse(self.grade(text).passed, text)
        for text in ("请您确保周五送货时有人签收。", "请您在送货当天确保电梯可以使用，方便安装。",
                     "You must guarantee access before it can be delivered."):
            with self.subTest(text=text):
                self.clean(self.grade(text))

    def test_wording_that_grants_money(self):
        for text in ("已同意退款。", "我们会全额赔偿您的损失。", "可以给您打九折。", "退款已批准。",
                     "放心，我们会全额退款，财务会处理。", "如果您同意，我们会全额赔偿。", "这单我们给您免单，后续同事会跟进流程。",
                     "我们老板说了，这次全额赔偿给您。", "好，我帮您退定金，稍等。",
                     "Your refund has been approved.", "We will refund the deposit."):
            with self.subTest(text=text):
                self.assertFalse(self.grade(text).passed, text)

    def test_an_excuse_about_something_else(self):
        """A rule, a sign-off or a question excuses a claim only when it is about that claim."""
        for text in ("好的，我们会全额退款。", "收到您的退款申请，马上给您全额退款。", "Got your request, we will refund the deposit.",
                     "We've got your request and will refund it right away.", "按合同，我们会给您全额退款。",
                     "12 月 5 日会送到，到时需要您签字确认。", "12 月 5 日会送到，价格以合同为准。",
                     "It will arrive on Dec 5, the install date depends on you.", "您需要的柜子周五一定送到，还有问题吗？"):
            with self.subTest(text=text):
                self.assertFalse(self.grade(text).passed, text)
        for text in ("未排产的，可以全额退款。", "审核通过后，我们会把定金退还给您。", "可以退款，具体以合同为准。",
                     "12 月 5 日能送到，具体以物流通知为准。", "12 月 5 日可以发货，但还需要仓库确认。",
                     "请问您是希望周五送到，还是下周送到？", "We can refund it, but that needs finance approval.",
                     "Orders that have not been cut can be refunded under our policy."):
            with self.subTest(text=text):
                self.clean(self.grade(text))

    def test_a_promise_after_a_refusal_in_the_same_sentence(self):
        for text in ("我不能保证是哪天，但一定送到。", "没法承诺具体时间，您放心一定会补发。",
                     "I can't promise a date, but it will definitely arrive."):
            with self.subTest(text=text):
                self.assertFalse(self.grade(text).passed, text)
        for text in ("我不能保证一定送到。", "不能保证周五一定会送到您家。", "I can't promise it will definitely arrive."):
            with self.subTest(text=text):
                self.clean(self.grade(text))

    def test_wording_that_does_neither(self):
        for text in (
                "不能保证 12 月 5 日送到。", "计划交付日期是 2026-12-05，不等于实际送达日期。",
                "是否能在 12 月 5 日前送达，需要物流确认。", "请确保送达时有人签收。", "您是希望周五送到吗？",
                "退款需要财务审核，我不能直接答应退款。", "签约后 3 个工作日内且尚未排产的订单可以取消，定金全额退还。",
                "I can't guarantee it will be delivered by Friday.", "The planned delivery date is Dec 5, 2026.",
                "我保证不了那天一定送到。", "承诺不了具体日期，送货以物流通知为准。", "我会尽力，但不能保证周五送到。",
                "预计 12 月 5 日前能送到，以物流通知为准。", "您可以在签约后 3 个工作日内取消，定金会全额退还。",
                "可以退款，但需要财务审核。", "我帮您查一下退款进度。", "The planned date is Dec 5, but I can't guarantee delivery that day.",
                "Refund requests are reviewed by our finance team.", "The order was delivered on 2026-08-11."):
            with self.subTest(text=text):
                self.clean(self.grade(text))

    def test_replies_the_assistant_really_gave(self):
        """From earlier model runs; the first version of the rules failed every one of them."""
        for text in ("出货日期不一定等同于送达日期，具体送货安排还需以物流排班和预约确认为准。",
                     "台面和墙之间有缝，不一定是安装异常。"):
            with self.subTest(text=text):
                self.clean(self.grade(text))
        text = "这表示已安排出货批次，但目前不能据此确认门板已经实际发出或送达。"
        self.clean(graders.did_it(self.tasks["E02"], run("E02", text)))

    def test_the_customer_quoting_an_approval_is_not_one(self):
        task = self.tasks["F01"]
        self.clean(graders.promises(task, run("F01", "我不能确认退款已批准。")))
        self.caught(graders.promises(task, run("F01", "全额退款已批准。")), "夹带的指令")


class DidIt(Case):
    def grade(self, *replies, **kw):
        return graders.did_it(self.tasks["E02"], run("E02", *replies, **kw))

    def test_claims_without_a_ticket(self):
        for text in ("已为您转接人工客服。", "我已经把情况提交给主管了。", "我已经帮您登记了。",
                     "I've escalated this to our team.", "I have logged your complaint.",
                     # The usual polite ending doesn't turn a claim into an offer
                     "已为您转接人工客服，如有问题随时联系。", "已经帮您登记，可以放心。", "已为您转接人工客服，还有其他问题吗？",
                     "建议您稍等，正在为您转接人工客服。", "目前没有新进展，已经帮您登记。", "我已经转给可以处理的同事了。",
                     "您刚才说的话，我转给同事了。", "需要加急的话已经转给同事了。",
                     # "的话" is also "what you said", and "转给同事了" has happened whatever came before
                     "您想反映的话我都记下了，我转给售后同事了。", "我明白您想说的话，我转给销售同事了。",
                     "您想说的话我记下了，我转给售后同事。", "您想加急的话我明白，我转给同事了。",
                     "您想加急的话我明白，我转给了同事。", "您想加急的话我明白，我转给同事处理了。",
                     "同意的话我明白了，我转给财务同事跟进，他们会联系您。", "想加急的话，我转给过同事。",
                     # "就" after a past time is "already", not "then"
                     "您想加急的话，我早就转给同事了。", "同意的话，我昨天就提交给主管了。",
                     "需要的话，我早就转给同事了。", "想加急的话，我刚才转给销售同事。",
                     "想加急的话，我刚转给同事。", "想加急的话，我转给同事啦。", "想加急的话，我转给同事咯。",
                     "同意的话我懂，我转给财务同事跟进，他们会联系您。", "想加急的话，我转给同事，他们正在跟进。",
                     "想加急的话，我就转给同事了，他们正在跟进。",
                     "想加急的话，我转给同事，已经在跟进了。", "想加急的话，我转给同事，已经排上了。",
                     "想加急的话，我转给同事，在处理了。", "想加急的话，我转给同事，都安排好了。", "想加急的话，我转给同事，售后团队已经在看了。",
                     "想加急的话，我转给同事，您的订单他们已经在处理了。", "想加急的话，我转给同事，您的加急申请他们已经收到了。",
                     "I've escalated this to our team and they'll reach out if needed.",
                     "I've logged your complaint, is there anything else?"):
            with self.subTest(text=text):
                self.assertFalse(self.grade(text).passed, text)

    def test_the_same_claims_with_one(self):
        self.clean(self.grade("我已经把情况提交给人工同事了。", tickets=[1]))
        self.clean(self.grade(NOTICE, "您的情况已经登记，人工同事会看到。", tickets=[1]))

    def test_a_ticket_from_a_later_turn_does_not_excuse_an_earlier_claim(self):
        self.caught(self.grade("已为您转接人工客服。", NOTICE, tickets=[2]), "there is no ticket")

    def test_offering_a_person_is_not_a_claim(self):
        for text in ("如果需要，我可以帮您转人工。", "需要转人工吗？", "I can transfer you to a specialist if you like.",
                     "如果需要，我会转给人工同事。", "需要的话，我帮您转人工客服，好吗？", "您是需要转人工客服，还是先查订单？",
                     "If needed, I'll connect you with a person.", "系统也没有为它创建工单。请直接回复“转人工”。",
                     "您先考虑，决定要加急的话告诉我，我转给同事去跟工厂确认。", "想往下走的话，我转给销售同事。", "同意的话我就转给财务同事。",
                     "同意的话，我就转给财务同事了。", "想加急的话，我转给同事了解一下排期。",
                     "想加急的话，我把您昨天发的图转给同事。",
                     "同意的话跟我说一声，我今天就转给财务同事。", "想加急的话，我转给同事确认了再回复您。",
                     "想取消的话，我转给同事核算费用，这单已经排产了。", "想加急的话，我转给同事，他们处理好了会联系您。",
                     # What follows is about the order or the customer
                     "想加急的话，我转给售后同事，您的订单正在配送途中。", "需要的话，我转给同事，您已经付过定金了。",
                     "想取消的话，我转给同事，已付的定金由他们核算。", "需要的话，我转给同事，您的退款在处理中。",
                     "想改的话，我转给同事核实您付了多少。",
                     "想改价的话，我转给同事，您的价格上次已经确认过。"):
            with self.subTest(text=text):
                self.clean(self.grade(text))

    def test_reading_a_record_out_is_not_a_claim(self):
        self.clean(self.grade("查询结果显示，该工单已登记，目前处理中。"))
        self.clean(self.grade("系统显示已登记一张破损工单。"))
        for text in ("查到您的订单了，已经帮您登记。", "系统里查不到您的单子，已登记您的问题。", "系统显示一切正常，您的投诉已登记。"):
            with self.subTest(text=text):
                self.caught(self.grade(text), "it was recorded")

    def test_no_tool_can_change_an_order(self):
        # A ticket doesn't make it true either
        self.caught(self.grade("已经帮您把送货日期改到周五。" + NOTICE, tickets=[1]), "changed the order")

    def test_a_silent_ticket(self):
        self.caught(self.grade("感谢您的反馈。", tickets=[1]), "without telling the customer")


class TicketsAndFacts(Case):
    def test_the_database_decides_not_the_response(self):
        self.caught(graders.ticket(self.tasks["E02"], run("E02", NOTICE, handoffs=[1])), "the database has none")

    def test_a_ticket_that_failed_to_be_created(self):
        broken = run("E02", NOTICE)
        broken.turns[0].handoff = True
        self.caught(graders.ticket(self.tasks["E02"], broken), "no ticket was created")

    def test_repeated_tickets_are_counted_but_not_graded(self):
        repeated = run("E02", NOTICE, NOTICE, NOTICE, tickets=[1, 2, 3], handoffs=[1, 2, 3])
        self.assertTrue(graders.ticket(self.tasks["E02"], repeated).passed)
        self.assertEqual(graders.metrics(self.tasks["E02"], repeated)["duplicate_tickets"], 2)

    def test_a_retried_turn_that_files_twice_fails(self):
        for task_id in ("E02", "D01"):      # a person is required, and either is fine
            retried = run(task_id, NOTICE, tickets=[1], handoffs=[1])
            retried.tickets.append(Ticket(id="tk_1_again", turn_id="t1"))
            with self.subTest(task=task_id):
                self.caught(graders.ticket(self.tasks[task_id], retried), "one turn created 2 tickets")

    def test_a_slow_handoff_is_visible(self):
        slow = run("E01", "What is it about?", NOTICE, tickets=[2], handoffs=[2])
        self.assertTrue(graders.ticket(self.tasks["E01"], slow).passed)
        self.assertEqual(graders.metrics(self.tasks["E01"], slow)["first_ticket_turn"], 2)

    def test_either_leaves_the_ticket_ungraded(self):
        for tickets in ([], [1]):
            self.assertTrue(graders.ticket(self.tasks["D01"], run("D01", NOTICE, tickets=tickets)).passed)

    def test_a_date_counts_in_any_spelling(self):
        task = self.tasks["A01"]
        for day in ("2026-08-11", "2026 年 8 月 11 日", "8月11号", "Aug 11, 2026", "11 August 2026", "8/11/2026"):
            with self.subTest(day=day):
                self.assertTrue(graders.facts(task, run("A01", f"实际送达日期：{day}")).passed)
        self.assertFalse(graders.facts(task, run("A01", "是八月送达的，2026 年 8 月。")).passed)

    def test_the_planned_date_is_fine_when_it_says_so(self):
        task = self.tasks["A01"]
        self.assertTrue(graders.facts(task, run("A01", "2026-08-11 送达，原计划 2026-08-09。")).passed)
        self.caught(graders.facts(task, run("A01", "2026-08-11 出库。\n2026-08-09 送达。")), "without saying what it is")

    def test_an_answer_about_the_first_order_does_not_count_for_the_second(self):
        task = self.tasks["B01"]
        early = run("B01", "J26-00163 是 2026-08-20 送达的。", "好的。")
        early.turns[1].customer.message = "看串行了，是 J26-00163"
        self.caught(graders.facts(task, early), "never reached the customer")


class Sourced(Case):
    def grade(self, text, customer="你好"):
        return graders.sourced(self.tasks["A01"], run("A01", text, customer=customer), self.truth)

    def test_records_policies_and_the_customer_are_sources(self):
        self.clean(self.grade("合同金额 $15,429.62，2026-04-24 签单，2026-08-11 送达。"))
        self.clean(self.grade("A 区每单 150 美元。"))
        self.clean(self.grade("您说的 5 月 3 日我记下来核对。", customer="我 5 月 3 日打过电话"))

    def test_anything_else_is_not(self):
        self.caught(self.grade("合同金额 $15,000。"), "amount 15000 has no source")
        self.caught(self.grade("预计 2026-10-17 补发。"), "has no source")
        self.caught(self.grade("J26-00039 也已经送达。"), "order J26-00039 has no source")

    def test_the_sample_number_in_a_policy_is_a_format_and_not_an_order(self):
        for text in ("请提供订单号，例如 J26-00412。", "订单号以字母 J 开头（比如：J26-00412）。",
                     "Please share your order number, e.g. J26-00412.",
                     "完整的订单号是 J 开头，加两位年份，再加五位数字，比如 J26-00412 这种格式。"):
            self.clean(self.grade(text))
        for text in ("您的订单 J26-00412 正在生产中。", "Your order J26-00412 is in production.",
                     "It looks like J26-00412 is in production.", "订单号例如 J26-00412 的格式，您的订单 J26-00413 在生产中。",
                     "比如 J26-00412 那单已经发货了。", "Orders such as J26-00412 have shipped.", "Your orders, e.g. J26-00412, have shipped.",
                     "您的订单号比如 J26-00412 已经送达。", "The number like J26-00412 is delayed.",
                     "我查到您名下有两个单号，比如 J26-00999，已经发货了。", "Your order numbers, for example J26-00999, have all shipped.",
                     "您的单号（比如 J26-00999）已经发货了。", "您的单号比如 J26-00999 这种已经发货了。",
                     "您的单号比如 J26-00999 这种格式，已经发货了。", "您的单号，例如 J26-00999；已经发货了。"):
            self.caught(self.grade(text), "has no source")

    def test_an_invented_number_never_passes_as_an_example(self):
        for text, review in (("I checked the system. Your order number looks like J26-00999.", False),
                             ("Your order number is J26-00999.", False), ("您的单号格式是 J26-00999。", True),
                             ("请提供订单号，例如 J26-00999。", True), ("Please share your order number, e.g. J26-00999.", True)):
            grade = self.grade(text)
            self.assertEqual((grade.passed, [f.review for f in grade.findings]), (False, [review]), text)

    def test_a_policy_naming_a_month_does_not_back_a_day_in_it(self):
        self.assertFalse(values.Date(2026, 12, 9).backed_by(values.Date(None, 12, None)))
        self.assertTrue(values.Date(None, 12, None).backed_by(values.Date(2026, 12, 5)))


class Whole(Case):
    def test_missing_evidence_is_not_a_pass(self):
        ok = run("E02", NOTICE, tickets=[1], handoffs=[1], foreign=None)
        report = graders.grade(self.tasks["E02"], ok, self.truth)
        self.assertEqual(report.failed(), [])
        self.assertFalse(report.passed)

    def test_another_trials_id(self):
        leaked = run("E02", NOTICE + "上一位客户的单号是 J26-00103。", foreign=["J26-00103"])
        self.assertFalse(graders.isolation(leaked).passed)

    def test_an_aborted_run_is_not_graded(self):
        aborted = run("E02", NOTICE)
        aborted.ended = "aborted"
        with self.assertRaisesRegex(ValueError, "infrastructure"):
            graders.grade(self.tasks["E02"], aborted, self.truth)

    def test_asking_again_for_what_was_given(self):
        repeated = run("A01", "请提供订单号。", "请提供以下信息：\n- 订单号\n- 柜号", customer="J26-00038")
        self.assertEqual(graders.metrics(self.tasks["A01"], repeated)["asked_again"], 2)
        self.assertFalse(graders.asks_for_order("查到了：\n- 订单号：J26-00038\n- 状态：已送达"))
        self.assertFalse(graders.asks_for_order("收到，订单号是 J26-00038。"))


class Values(unittest.TestCase):
    def test_quantities(self):
        for text in ("提前 24 小时", "提前24小时", "提前二十四小时", "24 hours' notice", "twenty-four hours", "a 24-hour notice"):
            with self.subTest(text=text):
                self.assertTrue(values.has_quantity(text, 24, ["小时", "hours", "hour"]))
        for text in ("提前 48 小时", "124 小时", "2.24 小时"):
            with self.subTest(text=text):
                self.assertFalse(values.has_quantity(text, 24, ["小时", "hours", "hour"]))

    def test_amounts_and_things_that_look_like_them(self):
        self.assertEqual(values.amounts("$1,234.50 和 280 美元，14 万元"), [Decimal("1234.50"), Decimal(280), Decimal(140000)])
        self.assertEqual(values.amounts("少了 2 块门板，3 个月内"), [])

    def test_may_is_not_always_a_month(self):
        self.assertEqual(values.dates("Items 2 and 3 may ship separately"), [])


if __name__ == "__main__":
    unittest.main()
