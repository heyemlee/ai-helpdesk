"""
转人工之后，客户要知道已经转了、工单号是多少；接着追问时不再建第二张，也不再让他准备资料。

试跑里客户连问三遍「到底转了没有」，每次都只收到同一段「需要由人工客服处理」，工单多了三张。
"""
import pytest
from conftest import ScriptedModel, text_step
from test_turn_projection import CANARY, _chat, _desk, _Intent, _stream

from app.agents.agent_orchestrator import _CUSTOMER_TEXT, AgentType
from app.core.intent_recognizer import IntentCategory
from app.tickets.ticket_store import TicketStore

ASK = {"zh": "帮我转人工", "en": "Can I talk to a real person please"}


@pytest.fixture
def tickets(tmp_path):
    return TicketStore(db_path=str(tmp_path / "t.db"))


def _filed(language, ticket_id):
    return _CUSTOMER_TEXT[language]["handoff_filed"].format(ticket=ticket_id)


async def _person_desk(monkeypatch, tickets):
    return await _desk(monkeypatch, _Intent(IntentCategory.HUMAN_HANDOFF), tickets=tickets)


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("streaming", [False, True])
async def test_the_customer_is_told_once_and_later_asks_keep_the_ticket(monkeypatch, tickets, language, streaming):
    main, log = await _person_desk(monkeypatch, tickets)

    async def say(message):
        if not streaming:
            answer, events = await _chat(main, log, message)
            return answer, answer["response"], events
        frames, events = await _stream(main, log, message)
        assert frames["shown"] == frames["result"]["response"]      # 流出去的和最后定下来的是同一段
        return frames["result"], frames["shown"], events

    result, shown, events = await say(ASK[language])
    [ticket] = await tickets.list()
    assert shown == f"{_CUSTOMER_TEXT[language]['handoff_notice']}\n\n{_filed(language, ticket.id)}"
    assert result["ticket_id"] == ticket.id and result["ticket_status"] == "open"
    assert "reused" not in next(e for e in events if e["type"] == "ticket_created")["data"]

    result, shown, events = await say(ASK[language])
    assert shown == _filed(language, ticket.id) and result["ticket_id"] == ticket.id
    assert [t.id for t in await tickets.list()] == [ticket.id]
    assert next(e for e in events if e["type"] == "ticket_created")["data"]["reused"] is True

    await tickets.update_status(ticket.id, "resolved")
    result, shown, _ = await say(ASK[language])
    assert result["ticket_id"] != ticket.id and shown.startswith(_CUSTOMER_TEXT[language]["handoff_notice"])
    assert len(await tickets.list()) == 2


async def test_nothing_is_claimed_when_the_ticket_could_not_be_filed(monkeypatch, tickets):
    async def broken(**_):
        raise RuntimeError("disk full")

    monkeypatch.setattr(tickets, "create", broken)
    main, log = await _person_desk(monkeypatch, tickets)
    answer, _ = await _chat(main, log, ASK["zh"])
    assert answer["ticket_status"] == "not_created" and answer["response"] == _CUSTOMER_TEXT["zh"]["handoff_notice"]


async def test_a_handoff_survives_a_failed_lookup_of_the_open_ticket(monkeypatch, tickets):
    async def broken(*_):
        raise RuntimeError("no connection")

    monkeypatch.setattr(tickets, "unfinished", broken)
    main, log = await _person_desk(monkeypatch, tickets)
    first, _ = await _chat(main, log, ASK["zh"])
    again, _ = await _chat(main, log, ASK["zh"])
    assert first["ticket_id"] == again["ticket_id"] and _filed("zh", first["ticket_id"]) in again["response"]


async def test_an_answered_question_does_not_mention_the_ticket(monkeypatch, tickets):
    """工单还开着，客户问了别的、答得上来：照常答，不提工单。"""
    main, log = await _desk(monkeypatch, _Intent(IntentCategory.MISSING_PART, confidence=0.9), tickets=tickets,
                            models={AgentType.ORDER: ScriptedModel(text_step("查到了。\n[[handoff:no]]"))})
    await tickets.create(conv_id="c1", user_id=CANARY["user"], reason="r")
    answer, _ = await _chat(main, log, "我的柜子到哪了")
    assert not answer["handoff"] and "tk_" not in answer["response"]
