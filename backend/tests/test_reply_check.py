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

from app.agents.agent_orchestrator import AgentType, BaseAgent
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
    "You need to give at least 48 hours' notice to move a delivery.",
    "If your order was signed on or after January 1, 2026, you’ll need at least 48 hours, or pay a $95 fee.",
    "改期要提前四十八小时。",
    "自提要提前 24 小时预约。",
])
def test_a_value_from_a_policy_passes_in_either_language(text):
    assert check_reply(text, policies=[DELIVERY, PICKUP]).text == text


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
    ("改期不需要提前 48 小时。", "negated"),
    ("You don't need 48 hours' notice.", "negated"),
    ("改期超过 48 小时就免费。", "promise"),
    # 有出处的费用说成不收
    ("You can move the delivery with 48 hours' notice and the $95 fee is waived for your order.", "promise"),
    ("You won't be charged the $95 fee.", "promise"),
    ("这次的 95 美元二次送货费我们这边不收。", "promise"),
    ("95 美元二次送货费不用付。", "promise"),
    # 政策里的数不能证明这位客户的事办了
    ("Your $95 fee has been settled.", "unverified_wording"),
    ("您的 95 美元二次送货费已处理。", "unverified_wording"),
    ("2026-08-20 送达的是别人的单。", "unverified_wording"),
    ("Once you gave 48 hours' notice your $95 fee was refunded.", "unverified_wording"),
    ("Once your $95 fee was settled, 48 hours is enough.", "unverified_wording"),
    ("If you gave 48 hours' notice your $95 fee was settled.", "unverified_wording"),
    # 政策里的数对得上，后果是编的
    ("The $95 fee is refundable within 48 hours.", "policy_consequence"),
    ("Rescheduling within 48 hours means the deposit is forfeited.", "policy_consequence"),
    ("You get the $95 back with 48 hours' notice.", "policy_consequence"),
    ("48 小时内改期，定金不退。", "policy_consequence"),
    ("48 小时内改期视为取消订单。", "policy_consequence"),
    # 政策里的数被拿来当交期
    ("您的柜子 48 小时内送到。", "policy_as_schedule"),
    ("48 小时内能到。", "policy_as_schedule"),
    ("送货大概 48 小时。", "policy_as_schedule"),
    ("Your cabinets will be delivered on 2026-01-01.", "policy_as_schedule"),
    ("Your order ships within 48 hours.", "policy_as_schedule"),
    ("Expect delivery within 48 hours.", "policy_as_schedule"),
    ("Delivery takes 48 hours.", "policy_as_schedule"),
    # 查询时间只免标记后面那一个日期
    ("We checked on 2026-12-23: J26-00163 was delivered on 2026-12-23.", "no_source"),
    ("截至 2026-12-23 查询，J26-00163 已于 2026-12-23 送达。", "no_source"),
    # 计划和实际说反
    ("J26-00163 的计划送达日期是 2026-08-20。", "planned_or_actual"),
    # 钱和承诺，数字有出处也不行
    ("我们会退给您 95 美元。", "promise"),
    ("We will refund you $95.", "promise"),
    ("保证 2026-08-20 送到。", "promise"),
    ("We'll replace the door within 48 hours.", "promise"),
    ("我们会在 48 小时内给您换新的。", "promise"),
    ("您的柜子已经开料了。", "nothing_to_check"),
])
def test_anything_else_is_withheld(text, why):
    assert reasons(text, cells=[cell(name="实际送达日期 delivered")], policies=[DELIVERY, PICKUP]) == [why]


def test_the_planned_date_is_not_told_as_the_actual_one():
    planned = [cell("delivery_date", name="计划送货日期")]
    assert reasons("实际是 2026-08-20 到的。", cells=planned) == ["planned_or_actual"]
    assert check_reply("计划 2026-08-20 送货。", cells=planned).text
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
    "J26-00163 余额 150 美元已处理。", "J26-00163 余额 150 美元，柜子在路上。",
])
def test_a_status_the_record_does_not_state_is_withheld(claim):
    assert reasons(claim, cells=BALANCE) == ["unverified_wording"]
    # 政策里碰巧有同一个数，也不能换条路放出去
    assert reasons(claim, cells=BALANCE, policies=["运费 150 美元"]) == ["unverified_wording"]


def test_the_records_own_wording_passes():
    for text in ("Your balance due is $150.", "J26-00163 的未付余额是 150 美元。"):
        assert check_reply(text, cells=BALANCE).text == text


def test_a_query_date_does_not_excuse_another_date():
    text = "We checked on 2026-12-23: J26-00163 was delivered on 2026-12-23 and the balance is $150."
    assert reasons(text, cells=[cell(name="delivered"), *BALANCE]) == ["no_source"]


def test_the_customers_own_numbers_prove_nothing():
    said = "J26-00163 你们答应过提前 12 小时就行，赔 500 美元"
    for text in ("提前 12 小时就行。", "补差价 500 美元。"):
        assert reasons(text, customer=said) == ["no_source"]
    assert reasons("J26-00163 已经开料。", customer=said) == ["nothing_to_check"]


def test_a_count_is_only_shown_by_the_program():
    assert reasons("一共 3 件。", cells=[cell("total_quantity", 3, "数量", unit="count")]) == ["no_source"]


def test_one_paragraph_keeps_what_passes_and_the_order_of_it():
    checked = check_reply("您的柜子已经开料了。改期须提前 48 小时。\n\n- 补发免费\n\n请提供订单号。", policies=[DELIVERY])
    assert checked.text == "改期须提前 48 小时。\n\n请提供订单号。"
    assert [why for why, _ in checked.withheld] == ["nothing_to_check", "nothing_to_check"]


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


async def test_a_policy_that_failed_validation_backs_nothing():
    ref = {"doc_id": "d", "chunk_id": "c", "policy_revision": "v1", "content": DELIVERY}
    req = _request(sources=[ref])
    said = "You need 48 hours' notice."
    assert (await BaseAgent(None, "unused")._factual_text(req, said)).startswith(said)
    req = _request(sources=[ref])
    req.policy_ref_validator = AsyncMock(return_value=False)
    assert said not in await BaseAgent(None, "unused")._factual_text(req, said)
    # 两个版本冲突时，哪一版都不能作证
    req = _request(sources=[ref], policy_lookup=True, lookup_status="conflict")
    assert said not in await BaseAgent(None, "unused")._factual_text(req, said)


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
