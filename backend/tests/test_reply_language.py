"""
这一轮用什么语言回客户：只判一次，脚手架、程序渲染的正文、转人工文案都用这一个结果。

起因：中文对话里客户答"请提供订单号"时只发了一个 J26-00038。语言只看这一句，里面没有汉字，
判成英文，于是订单记录和收尾的话突然变成英文。

端到端的几条从 /chat/stream 走，记忆用真的 MemoryManager（Redis 是假的）：前一句怎么写进
记忆、这一句怎么读出来，和线上是同一段代码。模型是脚本化的假模型，不发网络请求。
"""
import pytest
from conftest import FakeRedis, ScriptedModel, make_request, text_step
from test_turn_projection import _chat, _desk, _Intent, _stream

from app.agents.agent_orchestrator import _CUSTOMER_TEXT, _SCAFFOLD, AgentType, _customer_text
from app.core.intent_recognizer import IntentCategory
from app.core.text_lang import detect_language
from app.events.replay import rebuild_request
from app.memory.conversation_memory import MemoryManager

ORDER_NO = "J26-00038"
ZH_ASK, EN_ASK = "我的柜子到哪了", "Where are my cabinets?"
# 程序渲染的正文里跟着语言走的两处：订单记录的标签和收尾的说明
RENDERED = {"zh": ("- 交期: ", "以上为可核对的资料"), "en": ("- Lead time: ", "These are source records for review")}


def _memory() -> MemoryManager:
    memory = MemoryManager.__new__(MemoryManager)
    memory._redis, memory._cross_session = FakeRedis(), False
    memory._store = memory._embedder = memory._client = None
    memory._model = "test-model"
    return memory


async def _conversation(monkeypatch, *messages, confidence=0.9, intent=IntentCategory.MISSING_PART):
    """按顺序说完这几句，返回最后一轮的 (流式各帧, 事件, 模型收到的消息)。"""
    model = ScriptedModel(*[text_step("已经查到。\n[[handoff:no]]")] * len(messages))
    main, log = await _desk(monkeypatch, _Intent(intent, confidence=confidence),
                            models={AgentType.ORDER: model})
    monkeypatch.setattr(main, "_memory", _memory())
    for message in messages:
        frames, recorded = await _stream(main, log, message)
    return frames, recorded, model.requests[-1]["messages"] if model.requests else []


def _assert_all_in(language: str, frames: dict, sent: list[dict]):
    other = "en" if language == "zh" else "zh"
    spoken = [m["content"] for m in sent if m["role"] == "assistant"]
    assert spoken == [_SCAFFOLD[language]["context_ack"], _SCAFFOLD[language]["entities_ack"]]
    assert all(text in frames["shown"] for text in RENDERED[language])
    assert not any(text in frames["shown"] for text in RENDERED[other])


@pytest.mark.parametrize("messages,language", [
    ((ZH_ASK, ORDER_NO), "zh"),
    ((EN_ASK, ORDER_NO), "en"),
    # 第一句就是编号：和原来一样回英文
    ((ORDER_NO,), "en"),
    # 这句话自己看得出语言，听它的
    ((ZH_ASK, EN_ASK), "en"),
    ((EN_ASK, f"{ORDER_NO} 到哪了"), "zh"),
    # 沿用的是最近一句，不是第一句；中间隔着别的编号也一样
    ((ZH_ASK, EN_ASK, ORDER_NO), "en"),
    ((ZH_ASK, "J26-00039", ORDER_NO), "zh"),
])
@pytest.mark.parametrize("handoff", [False, True])
async def test_every_text_of_a_turn_is_in_one_language(monkeypatch, messages, language, handoff):
    """handoff=True 走"答完再按信号转人工"：草稿和转人工文案拼在同一条回复里，最容易对不上。"""
    frames, _, sent = await _conversation(monkeypatch, *messages, confidence=0.3 if handoff else 0.9)
    _assert_all_in(language, frames, sent)
    other = "en" if language == "zh" else "zh"
    assert frames["result"]["handoff"] is handoff
    response = frames["result"]["response"]
    assert (_CUSTOMER_TEXT[language]["handoff_notice"] in response) is handoff
    assert _CUSTOMER_TEXT[other]["handoff_notice"] not in response


@pytest.mark.parametrize("earlier,language", [(ZH_ASK, "zh"), (EN_ASK, "en")])
async def test_a_direct_handoff_keeps_the_language_too(monkeypatch, earlier, language):
    """直接转人工没有草稿，整条回复就是那段固定文案。"""
    frames, _, _ = await _conversation(monkeypatch, earlier, ORDER_NO, intent=IntentCategory.HUMAN_HANDOFF)
    assert frames["result"]["response"] == _CUSTOMER_TEXT[language]["handoff_notice"]


async def test_the_non_streaming_endpoint_agrees(monkeypatch):
    main, log = await _desk(monkeypatch, _Intent(IntentCategory.MISSING_PART, confidence=0.3))
    monkeypatch.setattr(main, "_memory", _memory())
    await _chat(main, log, ZH_ASK)
    answer, _ = await _chat(main, log, ORDER_NO)
    assert all(text in answer["response"] for text in RENDERED["zh"])
    assert _CUSTOMER_TEXT["zh"]["handoff_notice"] in answer["response"]


async def test_a_replayed_turn_uses_the_language_it_was_answered_in(monkeypatch):
    """
    语言可能来自事件里没留的更早的话（事件只记最近 5 条），所以定下来的结果要记，重放直接用。
    不记的话重建出来的脚手架是英文，和当时的哈希对不上。
    """
    _, recorded, _ = await _conversation(
        monkeypatch, ZH_ASK, "J26-00035", "J26-00036", "J26-00037", ORDER_NO)
    loaded = next(e for e in recorded if e["type"] == "memory_loaded")
    assert loaded["data"]["response_language"] == "zh"
    assert not any(ZH_ASK in m["content"] for m in loaded["body"]["recent"])
    rebuilt = rebuild_request(recorded)
    assert rebuilt.request.response_language == "zh" and rebuilt.verified is True


@pytest.mark.parametrize("messages", [(ZH_ASK, ORDER_NO), ("curbside delivery 包含卸货吗",)])
async def test_a_turn_recorded_before_the_language_was_still_proves_itself(monkeypatch, messages):
    """
    旧事件没有 response_language，当时的脚手架是拿原话按 detect_language 判的。这两种话新旧规则
    判得不一样：拿新规则重建，哈希就对不上，本来能复现的轮次会被报成"不是复现"。
    """
    with monkeypatch.context() as before:
        before.setattr("app.agents.agent_orchestrator._response_language", lambda req: detect_language(req.message))
        _, recorded, sent = await _conversation(before, *messages)
    assert _SCAFFOLD["en"]["context_ack"] in [m["content"] for m in sent]
    old = [{**e, "data": {k: v for k, v in e["data"].items() if k != "response_language"}} for e in recorded]
    rebuilt = rebuild_request(old)
    assert rebuilt.verified is True and rebuilt.notes == []


def test_a_request_built_without_the_preparation_step_follows_the_same_rule():
    """评测和命令行自己拼请求，没有定好的语言：从请求带的历史里判，助手说的话不算。"""
    history = [{"role": "user", "content": ZH_ASK}, {"role": "assistant", "content": "Please share the order number."}]
    req = make_request(ORDER_NO, IntentCategory.ORDER_STATUS, history=history)
    assert _customer_text(req, "handoff_notice") == _CUSTOMER_TEXT["zh"]["handoff_notice"]
    assert _customer_text(make_request(ORDER_NO, IntentCategory.ORDER_STATUS),
                          "handoff_notice") == _CUSTOMER_TEXT["en"]["handoff_notice"]
