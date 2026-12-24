"""
转人工之后，客户要知道已经转了、工单号是多少；接着追问时不再建第二张，也不再让他准备资料。

试跑里客户连问三遍「到底转了没有」，每次都只收到同一段「需要由人工客服处理」，工单多了三张。
"""
import json

import pytest
from conftest import ScriptedModel, text_step
from test_turn_projection import CANARY, _chat, _desk, _Intent, _stream

from app.agents.agent_orchestrator import _CUSTOMER_TEXT, AgentType
from app.core.intent_recognizer import IntentCategory
from app.tickets.notifier import TicketNotifier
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
    # 不再让他准备一遍资料，报的还是同一个号
    assert shown == f"{_CUSTOMER_TEXT[language]['handoff_again']}\n\n{_filed(language, ticket.id)}"
    assert result["ticket_id"] == ticket.id
    assert [h["message"] for h in (await main.get_ticket(ticket.id))["handoffs"]] == [ASK[language]]
    [listed] = (await main.list_tickets())["tickets"]
    assert (listed["later_handoffs"]["count"], listed["later_handoffs"]["last_message"]) == (1, ASK[language])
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


async def test_only_the_ticket_that_was_really_filed_is_named(monkeypatch, tickets):
    """准备时还开着的工单，落库前被坐席关了：建新的一张，回复里只有新的号。"""
    main, log = await _person_desk(monkeypatch, tickets)
    first, _ = await _chat(main, log, ASK["zh"])
    create = tickets.create

    async def closed_just_before(**kwargs):
        await tickets.update_status(first["ticket_id"], "resolved")
        return await create(**kwargs)

    monkeypatch.setattr(tickets, "create", closed_just_before)
    again, _ = await _chat(main, log, ASK["zh"])
    assert again["ticket_id"] != first["ticket_id"]
    assert first["ticket_id"] not in again["response"] and again["response"].count("tk_") == 1


async def test_a_later_handoff_is_notified_with_its_own_reason(monkeypatch, tickets):
    """沿用工单不能悄无声息：值班的人要再收到一次，带这一次的原话。"""
    notifier, sent = TicketNotifier(tickets, "https://test.invalid/handoff"), []

    async def deliver(delivery):
        sent.append((delivery.id, json.loads(delivery.payload)))
        await tickets.notify_mark(delivery.id, "delivered", attempts=1)

    monkeypatch.setattr(notifier, "_attempt", deliver)
    first = await tickets.create(conv_id="c1", user_id="u", reason="要人工", reuse_open=True)
    await notifier.enqueue(first)
    again = await tickets.create(conv_id="c1", user_id="u", reason="漏水", last_message="现在漏水了", reuse_open=True)
    await notifier.enqueue(again)
    await notifier.enqueue(again)       # 同一次重复调用不重发
    assert [event["type"] for _, event in sent] == ["ticket.created", "ticket.handoff_again"]
    assert sent[1][1]["handoff"]["message"] == "现在漏水了" and sent[1][1]["ticket"]["id"] == first.id
    assert sent[0][0] != sent[1][0]     # 接收方按它去重，两次不能一样


async def test_a_later_handoff_never_replaces_an_undelivered_notification(monkeypatch, tickets):
    """接收端挂着时又转一次：前一条照旧等重试或标着失败，旧的那次重跑也不动新的那条。"""
    main, _ = await _person_desk(monkeypatch, tickets)
    notifier = TicketNotifier(tickets, "https://test.invalid/handoff")

    async def down(_):
        """没送出去，记录停在 pending。"""

    monkeypatch.setattr(notifier, "_attempt", down)
    first = await tickets.create(conv_id="c9", user_id="u", reason="要人工", reuse_open=True)
    await notifier.enqueue(first)
    [created] = (await tickets.notify_for([first.id])).values()
    await tickets.notify_mark(created.id, "failed", attempts=5, last_error="HTTP 500")
    for run in ("tk_run2", "tk_run3", "tk_run2"):
        await notifier.enqueue(await tickets.create(
            conv_id="c9", user_id="u", reason=run, ticket_id=run, reuse_open=True))
    assert await tickets.notify_stats() == {"pending": 2, "delivered": 0, "failed": 1}
    detail = await main.get_ticket(first.id)
    assert detail["notification"]["status"] == "failed" and detail["notification"]["last_error"] == "HTTP 500"
    assert [(h["reason"], h["notification"]["status"]) for h in detail["handoffs"]] == [
        ("tk_run2", "pending"), ("tk_run3", "pending")]


async def test_every_notification_names_the_ticket_in_its_header(monkeypatch, tickets):
    import httpx

    seen = []
    client = httpx.AsyncClient

    def answer(request):
        seen.append(request.headers["X-Ticket-Id"])
        return httpx.Response(200)

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(answer), **kw))
    notifier = TicketNotifier(tickets, "https://test.invalid/handoff")
    first = await tickets.create(conv_id="c1", user_id="u", reason="r", reuse_open=True)
    await notifier.enqueue(first)
    await notifier.enqueue(await tickets.create(conv_id="c1", user_id="u", reason="r", reuse_open=True))
    assert seen == [first.id, first.id]
