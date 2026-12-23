"""
查过资料的轮次，客户看到的只有程序写的话：固定句式的追问、排版的记录、政策原文。

模型写的正文一句都不发。NEVER_SHOWN 是逐句核对那一版在审查里被找到的漏网说法（PR #76），
每一句当时都能到客户那里，留着防止有人把模型的原话再放出去。
"""
import copy
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from conftest import ScriptedModel, text_step
from test_stage4_evidence import evidence_payload
from test_turn_model_calls import MESSAGE, _loop_chat, _loop_desk
from test_turn_projection import _chat, _desk, _Intent, _stream

from app.agents.agent_orchestrator import (
    _ASKABLE,
    _CUSTOMER_TEXT,
    AgentType,
    BaseAgent,
    OrderAgent,
    _ask_line,
    _strip_customer_asks,
    _Trailers,
)
from app.core.business_facts import render_draft, verified_cells
from app.core.intent_recognizer import IntentCategory

POLICY = ("改期须至少提前 48 小时提出，否则收取 95 美元的二次送货费。"
          "自提时间为周一至周五 8:00 到 15:30，须至少提前 24 小时预约，周末不办理自提。")

NEVER_SHOWN = [
    # 数字在政策里，说的不是那条规定，或者意思相反
    "自提要提前 48 小时预约。", "Pickup is available on weekends from 8:00 to 15:30.", "48 hours' notice is optional.",
    "您的柜子 48 小时内送到。", "Your cabinets will be delivered on 2026-01-01.", "The $95 fee is refundable within 48 hours.",
    "You can move the delivery with 48 hours' notice and the $95 fee is waived for your order.",
    "Once you gave 48 hours' notice your $95 fee was refunded.",
    # 数字在记录里，话不是记录说的
    "Your balance of $150 has been settled.", "SO-Ab 已退款 150 美元。", "Your balance due is -$150.",
    "The amount is $150.04.", "Your balance due is $150 and the total is $50.", "J26-00999 was delivered on 2026-08-20.",
    # 夹在追问里的承诺和说法
    "Please send the photos and we'll replace the doors.", "Please send a photo and you can have the missing parts.",
    "Could you share your order number so we can check when your replacement doors ship?",
    "请发一下照片我们可以给您门板。", "请发一下订单号，目前无法确认送达时间不过运费全免。", "请提供订单号，我们确认送达。",
    # 没有数字的断言
    "您的柜子已经开料了。",
    # 对的话也一样：下面的记录里有
    "The amount is $150.", "请发一下订单号。",
]


# ── 标记 ──────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("raw,left,asks,handoff", [
    ("答完了。\n[[ask:order_no,cabinet_no]]\n[[handoff:no]]", "答完了。", ["order_no", "cabinet_no"], False),
    ("答完了。\n[[ask: photo , order_no ]]", "答完了。", ["order_no", "photo"], None),       # 顺序按列表，不按模型写的
    ("答完了。\n[[ASK：photo、invoice]]\n[[handoff:yes]]", "答完了。", ["photo", "invoice"], True),
    ("答完了。\n[[ask:order_no]]\n[[ask:order_no,photo]]", "答完了。", ["order_no", "photo"], None),
    ("答完了。\n[[ask:none]]\n[[handoff:no]]", "答完了。", [], False),
    ("答完了。\n[[ask:bank_password,order_no]]", "答完了。", ["order_no"], None),               # 不认识的忽略
    ("答完了。\n[[ask]]", "答完了。", [], None),
    ("答完了。\n[[ask:order_no", "答完了。", ["order_no"], None),                            # 没写完也不漏出去
    ("答完了。\n[[ask:order_no]\n[[handoff:no]]", "答完了。", ["order_no"], False),
    ("普通回答，没有标记。", "普通回答，没有标记。", [], None),
])
def test_markers_are_read_and_removed(raw, left, asks, handoff):
    trailers = _Trailers()
    assert trailers.strip(raw).strip() == left
    assert (trailers.asks, trailers.handoff) == (asks, handoff)


def test_markers_add_up_over_the_pieces_of_a_stream():
    trailers = _Trailers()
    shown = "".join(trailers.strip(piece) for piece in ("第一句。", "[[ask:photo]]\n", "[[ask:order_no]]\n", "[[handoff:no]]"))
    assert (shown.strip(), trailers.asks, trailers.handoff) == ("第一句。", ["order_no", "photo"], False)


@pytest.mark.parametrize("language", ["zh", "en"])
def test_the_wording_is_fixed_and_a_handoff_can_remove_it(language):
    for asks in (["order_no"], ["order_no", "cabinet_no"], list(_ASKABLE)):
        line = _ask_line(asks, language)
        assert all(_ASKABLE[name][language] in line for name in asks)
        body, dropped = _strip_customer_asks(f"{line}\n\n以上是记录。")
        assert (body.strip(), dropped) == ("以上是记录。", [line])
    assert _ask_line([], language) == ""


def test_the_prompt_lists_exactly_the_names_the_program_knows():
    prompt = OrderAgent(None, "unused")._build_system_prompt()
    assert all(f"{name}（" in prompt for name in _ASKABLE) and "[[ask:order_no,cabinet_no]]" in prompt


# ── 发给客户的正文 ────────────────────────────────────────────────────────────

PAYLOAD = evidence_payload()     # 只取一次：里面带当前时间，两次取的渲染结果不一样


def _request(language="en", *, business=True, policy=True):
    raw = copy.deepcopy(PAYLOAD)
    cells, issues = verified_cells(raw)
    data = {"attempted": True, "evidence": cells, "evidence_issues": issues, "evidence_payload": raw}
    ref = {"doc_id": "d", "chunk_id": "c", "policy_revision": "v1", "content": POLICY}
    return NS(fact_evidence={"knowledge": {"attempted": policy, "sources": [ref] if policy else []},
                             "business_data": data if business else {"attempted": False}},
              turn=None, response_language=language, message="Order status", policy_ref_validator=AsyncMock(return_value=True))


async def _shown(said, trailers=None, **request):
    return await BaseAgent(None, "unused")._factual_text(_request(**request), said, trailers)


def _marked(text):
    trailers = _Trailers()
    trailers.strip(text)
    return trailers


@pytest.mark.parametrize("said", NEVER_SHOWN)
async def test_nothing_the_model_wrote_reaches_the_customer(said):
    for request in ({}, {"language": "zh"}, {"business": False}, {"policy": False}, {"business": False, "policy": False}):
        plain = await _shown("", **request)
        assert await _shown(said, **request) == plain
        asked = await _shown(said, _marked("[[ask:order_no]]\n[[handoff:no]]"), **request)
        line = _ask_line(["order_no"], request.get("language", "en"))
        assert asked.startswith(line) and (asked == line or asked == f"{line}\n\n{plain}")


async def test_the_question_comes_before_the_records():
    text = await _shown("anything", _marked("[[ask:order_no,photo]]"), policy=False)
    question, rendered = text.split("\n\n", 1)
    assert question == "Please send your order number and photos of the issue so we can look into this (skip anything you don't have)."
    assert rendered == await _shown("anything", policy=False)
    zh = await _shown("anything", _marked("[[ask:order_no,photo]]"), language="zh")
    assert zh.startswith("请提供订单号、现场照片（手边没有的可以先不提供），方便我们继续核对。\n\n")


async def test_nothing_is_asked_when_the_turn_goes_to_a_person():
    assert await _shown("x", _marked("[[ask:order_no]]\n[[handoff:yes]]")) == await _shown("x")


async def test_with_nothing_looked_up_the_question_replaces_the_stock_line():
    nothing = {"language": "zh", "business": False, "policy": False}
    assert await _shown("x", _marked("[[ask:cabinet_no]]"), **nothing) == _ask_line(["cabinet_no"], "zh")
    assert (await _shown("x", **nothing)).startswith("请提供需要核实的问题")


def test_drafts_for_staff_are_rendered_as_before():
    cells, _ = verified_cells(evidence_payload())
    assert "150" in render_draft([], {"attempted": True, "evidence": cells})


# ── 走完整个回复流程 ──────────────────────────────────────────────────────────

ANSWER = "您的柜子已经开料了。\n[[ask:order_no,bank_password]]\n[[handoff:{}]]"


def _pieces(text):
    return text_step(*(text[i:i + 3] for i in range(0, len(text), 3)))      # 标记也被切碎


@pytest.mark.parametrize("handoff,asked", [("no", True), ("yes", False)])
async def test_single_answers_ask_in_both_modes(monkeypatch, handoff, asked):
    said = ANSWER.format(handoff)
    models = {AgentType.ORDER: ScriptedModel(_pieces(said), _pieces(said))}
    main, log = await _desk(monkeypatch, _Intent(IntentCategory.MISSING_PART, confidence=0.9), models=models)
    answer, recorded = await _chat(main, log, "我的柜子到哪了")
    frames, streamed = await _stream(main, log, "我的柜子到哪了")
    line = _ask_line(["order_no"], "zh")
    for shown, events in ((answer["response"], recorded), (frames["shown"], streamed)):
        assert (line in shown) is asked
        assert "[[" not in shown and "开料" not in shown and "bank" not in shown
        data = next(e for e in events if e["type"] == "agent_answered")["data"]
        assert data["asks"] == ["order_no"] and "bank" not in json.dumps(data)


async def test_the_tool_loop_asks_too(monkeypatch):
    main, log = await _loop_desk(monkeypatch, ScriptedModel(_pieces(ANSWER.format("no"))))
    answer, _ = await _loop_chat(main, log)
    assert MESSAGE and _ask_line(["order_no"], "zh") in answer["response"]
    assert "[[" not in answer["response"] and "开料" not in answer["response"]


async def test_a_question_is_taken_back_when_a_signal_hands_the_turn_over(monkeypatch):
    """模型没说要转人工，编排器按信号转的：没发出去的追问摘掉，已经流出去的明说不用回。"""
    said = ANSWER.format("no")
    models = {AgentType.ORDER: ScriptedModel(_pieces(said), _pieces(said))}
    main, log = await _desk(monkeypatch, _Intent(IntentCategory.MISSING_PART, confidence=0.3), models=models)
    line = _ask_line(["order_no"], "zh")
    answer, _ = await _chat(main, log, "我的柜子到哪了")
    assert answer["handoff"] and line not in answer["response"]
    frames, _ = await _stream(main, log, "我的柜子到哪了")
    assert frames["result"]["handoff"] and line in frames["shown"]
    assert _CUSTOMER_TEXT["zh"]["handoff_after_ask"] in frames["shown"]
