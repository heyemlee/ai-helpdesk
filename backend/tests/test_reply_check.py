"""
模型写的哪些句子能发给客户（core/reply_check）。

正例多半取自 2026-12-23 模拟客户试跑里模型真写过、但客户没看到的话。反例是守住的那一侧：
编的数、对不上的单号、没有出处的状态、承诺，一句都不能因为「看起来像追问」或「有个数字对得上」
就放出去。
"""
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from conftest import ScriptedModel, text_step
from test_stage4_evidence import evidence_payload
from test_turn_projection import _chat, _desk, _Intent, _stream

from app.agents.agent_orchestrator import AgentType, BaseAgent, _strip_customer_asks
from app.core.business_facts import verified_cells
from app.core.intent_recognizer import IntentCategory
from app.core.reply_check import check_reply, values_in

DELIVERY = "适用范围：2026-01-01 及以后签约的加州境内送货订单。改期须至少提前 48 小时提出，否则收取 95 美元的二次送货费。"
PICKUP = "自提时间为周一至周五 8:00 到 15:30，须至少提前 24 小时预约，周末不办理自提。"


def cell(field="delivered_date", value="2026-08-20", name="实际送达日期", unit=None):
    return {"field": field, "value": value, "unit": unit, "entity_keys": {"order_no": "J26-00163"},
            "as_of": "2026-12-23T15:42:19.834Z", "column_metadata": {"label": name}}


def reasons(text, **evidence):
    checked = check_reply(text, **evidence)
    assert checked.text == ""
    return [why for why, _ in checked.withheld]


@pytest.mark.parametrize("text", [
    "请发一下订单号或柜号，目前还无法确认柜子是哪天送到的。",
    "可以，请发一下这单的订单号；如果手边没有订单号，发柜号也行。",
    "麻烦提供一下柜号和现场照片。",
    "请给我们订单号。",
    "请提供订单号，以便我们确认送达日期。",
    "请提供订单号，我们再核实送货记录。",
    "请提供订单号，我帮您查一下。",
    "方便给一下订单号吗？",
    "Can you send me the order number if you have it?",
    "Please share the order number or a photo of the label.",
    "Could you share your order number so I can check whether that policy applies to your order?",
    "Could you send your order number and the cabinet numbers for the missing parts, if you have them?",
])
def test_a_request_for_details_reaches_the_customer(text):
    assert check_reply(text).text == text
    assert reasons(text, asks=False) == ["ask_before_handoff"]


@pytest.mark.parametrize("text", [
    "请提供订单号，您的订单已经取消。",
    "请提供订单号，我们会给您退款。",
    "请提供订单号，保证明天送到。",
    "请提供订单号，柜子都在仓库里。",
    "请提供订单号，运费我们出。",
    "请提供订单号，没有质量问题。",
    "请提供订单号，如果今天给就免费送货。",
    "请提供订单号，如果超期都是工厂的责任。",
    "请提供订单号，我可以查到您的柜子在仓库。",
    "请提供订单号因为柜子在仓库里。",
    "工厂发错了型号。",
    "客服给了工厂订单号。",
    "Please send the photos and we'll replace the doors.",
    "Please send your order number and I'll pass this to our manager.",
    "Please confirm we will replace the doors in the photo.",
    "Please send your order number so I can check and we'll remake it.",
    "请发一下照片，我们核实后换新门板。",
    "请发一下照片我们安排补发。",
    "请发一下订单号，目前无法确认但会给您换。",
    "请发一下订单号，我帮您查过在路上。",
    "Could you share your order number so we can check when your replacement doors ship?",
    "Please send a photo so we can verify your free replacement.",
    "请发一下订单号，目前无法确认送达时间不过运费全免。",
    "请发一下订单号，我们核实补发时间。",
    "请发一下订单号，付款日期运费全免。",
    "请发一下订单号，没有补发的门板照片。",
    "Please send a photo and you can have the missing parts.",
    "Please send your order number and you can have the doors.",
    "Can you send a photo and we can give you the doors?",
    "请发一下照片我们可以给您门板。",
    "请发一下照片给您门板。",
    "请您发一下照片您可以先把柜子提走。",
    "请提供订单号，我们确认送达。",
    "请发一下照片，我们确认实际到货。",
    "请提供订单号，我们可以确认送达。",
    "请提供订单号，我们核实签收。",
    "请发一下订单号，这笔费用不收。", "请发一下订单号，一定给您处理好。",
    "Please send your order number, there is no charge.", "Please send your order number, delivery is guaranteed.",
    "Please send a photo, once you do your refund goes out.",
    "Please share your order number because your cabinets are late.",
    "Please send your order number, your cabinets are in the warehouse.",
    "Please send your order number and we will refund you.",
    "Please send your order number, it has been approved.",
])
def test_a_request_carries_nothing_else_along(text):
    assert reasons(text) == ["nothing_to_check"]


@pytest.mark.parametrize("text", [
    "订单 **J26-00163** 的实际送达日期是 **2026 年 8 月 20 日**。",
    "J26-00163 已于 8 月 20 日送达。",
    "你好，订单 J26-00163 的实际送达日期是 2026 年 8 月 20 日，这是截至 2026 年 12 月 23 日的系统送货记录。",
    "Order J26-00163 was delivered on August 20, 2026.",
    "截至 2026 年 12 月 23 日查询，J26-00163 的实际送达日期是 2026-08-20。",
])
def test_a_value_from_the_record_passes(text):
    records = [cell(name="实际送达日期 delivered")]
    assert check_reply(text, cells=records).text == text


@pytest.mark.parametrize("text", [
    "改期要提前 48 小时。",                                   # 说对了也不发，客户看政策原文
    "自提要提前 48 小时预约。",                               # 48 小时是改期的规定，自提是 24 小时
    "Pickup is available on weekends from 8:00 to 15:30.",      # 政策写的是周末不办理
    "48 hours' notice is optional.",
    "Rescheduling with 48 hours' notice costs $95.",
    "You need to give at least 48 hours' notice to move a delivery.",
])
async def test_a_policy_is_only_quoted_never_retold(text):
    ref = {"doc_id": "d", "chunk_id": "c", "policy_revision": "v1", "content": DELIVERY + PICKUP}
    shown = await BaseAgent(None, "unused")._factual_text(_request(sources=[ref]), text)
    assert text not in shown and "48 小时" in shown


@pytest.mark.parametrize("text,why", [
    ("J26-00163 的实际送达日期是 2026-08-21。", "no_source"),
    ("J26-00163 的实际送达日期是 2025-08-20。", "no_source"),
    ("J26-00999 的实际送达日期是 2026-08-20。", "unknown_code"),
    # 查询时间不是业务日期
    ("J26-00163 在 2026-12-23 送达。", "no_source"),
    ("截至 2026-12-23 查询，这单还在生产。", "nothing_to_check"),
    # 数对了，单位不对；数在别的政策里
    ("改期要提前 48 天。", "no_source"),
    ("提前 24 小时预约自提，迟了收 95 美元。", "no_source"),
    ("大概两周能到。", "no_source"),
    ("三五天就到。", "nothing_to_check"),
    # 日期对，借它夹带一件没有记录的事
    ("J26-00163 已于 2026-08-20 送达，订单已取消。", "unverified_wording"),
    ("It was delivered on 2026-08-20 and has been refunded.", "unverified_wording"),
    ("J26-00163 于 2026-08-20 开料。", "unverified_wording"),
    ("The cabinets left the warehouse on 2026-08-20.", "unverified_wording"),
    # 数字对，意思相反
    ("改期不需要提前 48 小时。", "no_source"),
    ("You don't need 48 hours' notice.", "no_source"),
    ("改期超过 48 小时就免费。", "no_source"),
    # 有出处的费用说成不收
    ("You can move the delivery with 48 hours' notice and the $95 fee is waived for your order.", "no_source"),
    ("You won't be charged the $95 fee.", "no_source"),
    ("这次的 95 美元二次送货费我们这边不收。", "no_source"),
    ("95 美元二次送货费不用付。", "no_source"),
    # 政策里的数不能证明这位客户的事办了
    ("Your $95 fee has been settled.", "no_source"),
    ("您的 95 美元二次送货费已处理。", "no_source"),
    ("2026-08-20 送达的是别人的单。", "unverified_wording"),
    ("Once you gave 48 hours' notice your $95 fee was refunded.", "no_source"),
    ("Once your $95 fee was settled, 48 hours is enough.", "no_source"),
    ("If you gave 48 hours' notice your $95 fee was settled.", "no_source"),
    # 查询时间只免标记后面那一个日期
    ("We checked on 2026-12-23: J26-00163 was delivered on 2026-12-23.", "no_source"),
    ("截至 2026-12-23 查询，J26-00163 已于 2026-12-23 送达。", "no_source"),
    # 计划和实际说反
    ("J26-00163 的计划送达日期是 2026-08-20。", "planned_or_actual"),
    # 钱和承诺，数字有出处也不行
    ("我们会退给您 95 美元。", "no_source"),
    ("We will refund you $95.", "no_source"),
    ("保证 2026-08-20 送到。", "unverified_wording"),
    ("We'll replace the door within 48 hours.", "no_source"),
    ("我们会在 48 小时内给您换新的。", "no_source"),
    ("您的柜子已经开料了。", "nothing_to_check"),
])
def test_anything_else_is_withheld(text, why):
    assert reasons(text, cells=[cell(name="实际送达日期 delivered")]) == [why]


def test_the_planned_date_is_not_told_as_the_actual_one():
    planned = [cell("delivery_date", name="计划送货日期")]
    assert reasons("实际是 2026-08-20 到的。", cells=planned) == ["planned_or_actual"]
    assert check_reply("计划送货日期是 2026-08-20。", cells=planned).text
    both = [*planned, cell()]
    assert check_reply("实际送达日期是 2026-08-20。", cells=both).text


def row(order, index, *cells):
    return [{**c, "row_index": index, "step_index": 0, "database": "erp_db", "entity_keys": {"order_no": order}} for c in cells]


def test_an_order_is_only_backed_by_its_own_record():
    asked = "J26-00999 和 J26-00163 都到了吗"
    one = row("J26-00163", 0, cell(name="delivered"))
    assert reasons("J26-00999 was delivered on 2026-08-20.", cells=one, customer=asked) == ["other_record"]
    assert check_reply("J26-00163 was delivered on 2026-08-20.", cells=one, customer=asked).text
    two = [*one, *row("J26-00999", 1, cell(value="2026-09-01", name="delivered"))]
    assert reasons("J26-00999 was delivered on 2026-08-20.", cells=two) == ["unverified_wording"]
    assert check_reply("J26-00999 was delivered on 2026-09-01.", cells=two).text
    # 没说是哪一张
    assert reasons("It was delivered on 2026-08-20.", cells=two) == ["which_record"]
    # 同一张单分两次送，一个日期说不全
    split = [*one, *row("J26-00163", 1, cell(value="2026-09-01", name="delivered"))]
    assert reasons("J26-00163 was delivered on 2026-08-20.", cells=split) == ["which_record"]


def test_values_are_not_swapped_between_fields():
    cells = row("J26-00163", 0, cell("total_amount", 150, "总金额", unit="USD"), cell("balance_due", 50, "未付余额", unit="USD"))
    assert reasons("Your balance due is $150 and the total amount is $50.", cells=cells) == ["unverified_wording"]
    assert reasons("Your balance due is $150.", cells=cells) == ["unverified_wording"]
    assert reasons("J26-00163 的未付余额是 150 美元。", cells=cells) == ["unverified_wording"]
    assert check_reply("Your balance due is $50.", cells=cells).text
    dates = row("J26-00163", 0, cell(), cell("order_date", "2026-05-01", "下单日期"))
    assert reasons("J26-00163 的下单日期是 2026-08-20。", cells=dates) == ["unverified_wording"]


BALANCE = [cell("balance_due", 150, "未付余额", unit="USD"), cell("payment_status", "未付款 not paid", "付款状态")]


@pytest.mark.parametrize("claim", [
    "Your balance of $150 has been settled.", "Your balance of $150 is cleared.", "Your balance of $150 was paid.",
    "Your $150 order is on its way.", "J26-00163 余额 150 美元已结清。", "J26-00163 的 150 美元已付款。",
    "J26-00163 余额 150 美元已处理。",
    "We will refund you $150.", "The $150 balance due is waived.", "You don't need to pay the $150 balance due.",
    "J26-00163 的未付余额 150 美元我们不收。", "J26-00163 的未付余额 150 美元不用付。", "保证 J26-00163 的未付余额是 150 美元。", "J26-00163 余额 150 美元，柜子在路上。",
])
def test_a_status_the_record_does_not_state_is_withheld(claim):
    assert reasons(claim, cells=BALANCE) == ["unverified_wording"]


def test_the_records_own_wording_passes():
    for text in ("Your balance due is $150.", "J26-00163 的未付余额是 150 美元。"):
        assert check_reply(text, cells=BALANCE).text == text


@pytest.mark.parametrize("label,claims", [
    ("Amount not fully paid", ["Your balance due of $150 is paid.", "The amount paid is $150."]),
    ("Quantity not yet delivered", ["The $150 order was delivered."]),
    ("未及时付款金额", ["J26-00163 的付款金额是 150 美元。", "J26-00163 已付款 150 美元。"]),
])
def test_a_negated_label_is_not_read_as_its_opposite(label, claims):
    for claim in claims:
        assert reasons(claim, cells=[cell("balance_due", 150, label, unit="USD")]) == ["unverified_wording"]
    assert check_reply("J26-00163 的未及时付款金额是 150 美元。", cells=[cell("x", 150, "未及时付款金额", unit="USD")]).text


@pytest.mark.parametrize("field,label,value,unit,claims,fine", [
    ("refund_amount", "退款金额", 150, "USD",
     ["J26-00163 已退款 150 美元。", "J26-00163 退款 150 美元。", "J26-00163 的退款金额已是 150 美元。", "Your refund is $150."],
     "J26-00163 的退款金额是 150 美元。"),
    ("payment_amount", "付款金额", 150, "USD", ["J26-00163 已付款 150 美元。"], "J26-00163 的付款金额是 150 美元。"),
    ("refund_request_date", "退款申请日期", "2026-08-20", None,
     ["J26-00163 于 2026-08-20 退款。", "Your refund was on 2026-08-20."], "J26-00163 的退款申请日期是 2026-08-20。"),
])
def test_a_field_that_names_an_action_does_not_say_it_happened(field, label, value, unit, claims, fine):
    cells = row("J26-00163", 0, cell(field, value, label, unit=unit))
    for claim in claims:
        assert reasons(claim, cells=cells) == ["unverified_wording"]
    assert check_reply(fine, cells=cells).text == fine


def test_a_field_that_records_the_event_may_say_so():
    cells = row("J26-00163", 0, cell("paid_amount", 150, "已付款金额", unit="USD"))
    assert check_reply("J26-00163 已付款 150 美元。", cells=cells).text


def test_a_query_date_does_not_excuse_another_date():
    text = "We checked on 2026-12-23: J26-00163 was delivered on 2026-12-23 and the balance is $150."
    assert reasons(text, cells=[cell(name="delivered"), *BALANCE]) == ["no_source"]


def test_a_date_whose_description_says_planned_must_be_told_as_planned():
    """真实字段：orders.delivery_date 的名字只写「交付日期」，delivery.delivered_date 才是实际的。"""
    def real(field, zh, en, about):
        c = cell(field)
        return row("J26-00163", 0, {**c, "column_metadata": {"label_zh": zh, "label_en": en, "description": about}})

    plan = real("delivery_date", "交付日期", "Delivery date", "计划送货日期。实际送达日期在 svc_db.delivery.delivered_date。")
    for text in ("J26-00163 的交付日期是 2026-08-20。", "Your delivery date is August 20, 2026.", "J26-00163 已于 2026-08-20 交付。"):
        assert reasons(text, cells=plan) == ["planned_or_actual"]
    for text in ("J26-00163 的计划交付日期是 2026-08-20。", "Your planned delivery date is August 20, 2026."):
        assert check_reply(text, cells=plan).text == text
    done = real("delivered_date", "实际送达日期", "Actual delivery date", "实际送达日期。尚未送达时为空。")
    for text in ("J26-00163 已于 2026-08-20 送达。", "J26-00163 was delivered on 2026-08-20.", "Your actual delivery date is August 20, 2026."):
        assert check_reply(text, cells=done).text == text


def test_the_customers_own_numbers_prove_nothing():
    said = "J26-00163 你们答应过提前 12 小时就行，赔 500 美元"
    for text in ("提前 12 小时就行。", "补差价 500 美元。"):
        assert reasons(text, customer=said) == ["no_source"]
    assert reasons("J26-00163 已经开料。", customer=said) == ["nothing_to_check"]


def test_a_count_is_only_shown_by_the_program():
    assert reasons("一共 3 件。", cells=[cell("total_quantity", 3, "数量", unit="count")]) == ["no_source"]


def test_one_paragraph_keeps_what_passes_and_the_order_of_it():
    checked = check_reply("您的柜子已经开料了。实际送达日期是 2026-08-20。\n\n- 补发免费\n\n请提供订单号。", cells=[cell()])
    assert checked.text == "实际送达日期是 2026-08-20。\n\n请提供订单号。"
    assert [why for why, _ in checked.withheld] == ["nothing_to_check", "nothing_to_check"]


@pytest.mark.parametrize("amount", ["-$150", "−$150", "- $150", "$-150", "+$150", ">$150", "≥ $150", "~$150", "±$150", "$150+", "$150-$150", "<$150"])
def test_a_symbol_that_changes_the_number_is_not_ignored(amount):
    assert reasons(f"Your balance due is {amount}.", cells=BALANCE)      # reasons 里断言了一句都没发
    assert check_reply("- Your balance due is $150.", cells=BALANCE).text


def test_amounts_are_compared_to_the_last_digit():
    def total(value, unit="USD"):
        return [cell("total_amount", value, "总金额", unit=unit)]

    for said in ("$12,345.67", "$12345.670", "12,345.67 USD"):
        assert check_reply(f"The total amount is {said}.", cells=total(12345.67)).text
    assert reasons("The total amount is $12,345.74.", cells=total(12345.67)) == ["no_source"]
    assert reasons("The total amount is $1,234,571.", cells=total(1234567)) == ["no_source"]
    assert check_reply("The total amount is $1,000,000.", cells=total("1000000.00")).text
    # 退款记成负数，不能说成一笔正的
    assert reasons("The total amount is $150.", cells=total(-150)) == ["no_source"]


def test_values_are_read_the_same_in_both_languages():
    assert values_in("提前 2 个工作日").numbers == values_in("two business days ahead").numbers == {("2", "workday")}
    assert values_in("2026 年 8 月 5 日").dates == values_in("Aug 5th, 2026").dates == {(2026, 8, 5)}
    assert values_in("$1,200.50").numbers == values_in("1200.5 美元").numbers


# ── 接进回复流程 ──────────────────────────────────────────────────────────────

def _request(business=None, sources=(), **knowledge):
    return NS(fact_evidence={"knowledge": {"attempted": True, "sources": list(sources), **knowledge},
                             "business_data": business or {"attempted": False}},
              turn=None, response_language="en", message="Order status", history=None,
              policy_ref_validator=AsyncMock(return_value=True))


def _business(**change):
    raw = evidence_payload()
    cells, issues = verified_cells(raw)
    return {"attempted": True, "evidence": cells, "evidence_issues": issues, "evidence_payload": raw, **change}


async def test_checked_sentences_come_before_the_records():
    text = await BaseAgent(None, "unused")._factual_text(
        _request(_business()), "The amount is $150. You will also get $5000.")
    assert text.startswith("The amount is $150.\n\nOrder SO-Ab")
    assert "5000" not in text and "source records for review" in text


@pytest.mark.parametrize("ask", [
    "请发一下订单号。", "请给一下订单号。", "劳烦告诉我柜号。", "请把订单号发给我们。", "Please tell me your order number.",
    "Please give me the cabinet number.",
])
async def test_a_request_goes_away_when_a_signal_hands_the_turn_over(monkeypatch, ask):
    """模型没声明转人工，是编排器按信号转的：没发出去的追问摘掉，已经流出去的明说不用回。"""
    assert check_reply(ask).text == ask
    model = {AgentType.ORDER: ScriptedModel(text_step(ask), text_step(ask))}
    main, log = await _desk(monkeypatch, _Intent(IntentCategory.MISSING_PART, confidence=0.3), models=model)
    answer, _ = await _chat(main, log)
    assert answer["handoff"] and ask not in answer["response"]
    frames, _ = await _stream(main, log)
    assert frames["result"]["handoff"] and ask in frames["shown"]
    from app.agents.agent_orchestrator import _CUSTOMER_TEXT
    assert any(text["handoff_after_ask"] in frames["shown"] for text in _CUSTOMER_TEXT.values())


def test_the_handoff_step_finds_a_request_behind_another_english_sentence():
    record, ask = "Order J26-00163 was delivered on 2026-08-20.", "Please tell me the cabinet number of the missing part."
    line = f"{record} {ask}"
    assert check_reply(line, cells=row("J26-00163", 0, cell(name="delivered"))).text == line
    body, asks = _strip_customer_asks(line)
    assert (body.strip(), asks) == (record, [ask])


@pytest.mark.parametrize("trailer,shown", [("no", True), ("yes", False)])
async def test_the_request_streams_unless_the_turn_goes_to_a_person(monkeypatch, trailer, shown):
    ask = "请发一下订单号。"
    model = ScriptedModel(text_step(f"{ask}您的柜子已经开料了。\n[[handoff:{trailer}]]"))
    main, log = await _desk(monkeypatch, _Intent(IntentCategory.MISSING_PART, confidence=0.9), models={AgentType.ORDER: model})
    frames, recorded = await _stream(main, log, "我的柜子到哪了")
    assert (ask in frames["shown"]) is shown
    assert "已经开料了" not in frames["shown"]
    checked = next(e for e in recorded if e["type"] == "reply_checked")
    assert checked["data"]["kept"] == int(shown) and "nothing_to_check" in checked["data"]["reasons"]
