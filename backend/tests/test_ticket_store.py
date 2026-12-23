"""转人工工单存储的行为测试。用 tmp_path 里的 SQLite，无外部依赖。"""
import asyncio

import pytest

from app.tickets.ticket_store import TicketStore


@pytest.fixture
def store(tmp_path):
    return TicketStore(db_path=str(tmp_path / "tickets.db"))


async def test_create_and_get_roundtrip(store):
    ticket = await store.create(
        conv_id="c1",
        user_id="alice",
        reason="意图置信度 0.30 低于 0.45",
        request_id="req-1",
        intent="other",
        answer_confidence=0.3,
        last_message="帮我看看那个东西",
    )
    assert ticket.id.startswith("tk_")
    assert ticket.status == "open"

    loaded = await store.get(ticket.id)
    assert loaded is not None
    assert loaded.conv_id == "c1"
    assert loaded.user_id == "alice"
    assert loaded.request_id == "req-1"
    assert loaded.reason.startswith("意图置信度")


async def test_get_missing_returns_none(store):
    assert await store.get("tk_missing") is None


async def test_status_machine_allows_valid_transitions(store):
    t = await store.create(conv_id="c1", user_id="u", reason="r")
    t = await store.update_status(t.id, "assigned")
    assert t.status == "assigned"
    t = await store.update_status(t.id, "resolved")
    assert t.status == "resolved"


async def test_status_machine_rejects_reopening_resolved(store):
    """resolved 是终态：不允许流转回 open/assigned。"""
    t = await store.create(conv_id="c1", user_id="u", reason="r")
    await store.update_status(t.id, "resolved")
    with pytest.raises(ValueError):
        await store.update_status(t.id, "open")


async def test_status_machine_rejects_unknown_status(store):
    t = await store.create(conv_id="c1", user_id="u", reason="r")
    with pytest.raises(ValueError):
        await store.update_status(t.id, "in_review")


async def test_update_missing_ticket_raises_keyerror(store):
    with pytest.raises(KeyError):
        await store.update_status("tk_missing", "assigned")


async def test_list_filters_by_status_and_orders_desc(store):
    a = await store.create(conv_id="c1", user_id="u", reason="first")
    b = await store.create(conv_id="c2", user_id="u", reason="second")
    await store.update_status(a.id, "resolved")

    open_tickets = await store.list(status="open")
    assert [t.id for t in open_tickets] == [b.id]

    all_tickets = await store.list()
    assert len(all_tickets) == 2


async def test_stats_counts_by_status(store):
    a = await store.create(conv_id="c1", user_id="u", reason="r")
    await store.create(conv_id="c2", user_id="u", reason="r")
    await store.update_status(a.id, "resolved")

    stats = await store.stats()
    assert stats["open"] == 1
    assert stats["resolved"] == 1
    assert stats["total"] == 2


async def test_persistence_across_instances(tmp_path):
    """同一个 db 文件换一个 Store 实例仍能读到——handoff 不再随进程消失。"""
    path = str(tmp_path / "tickets.db")
    t = await TicketStore(db_path=path).create(conv_id="c1", user_id="u", reason="r")
    reloaded = await TicketStore(db_path=path).get(t.id)
    assert reloaded is not None
    assert reloaded.id == t.id


async def test_long_last_message_is_truncated(store):
    t = await store.create(conv_id="c1", user_id="u", reason="r", last_message="x" * 2000)
    assert len(t.last_message) == 500


async def test_a_conversation_keeps_one_ticket_until_it_is_closed(store):
    first = await store.create(conv_id="c1", user_id="u", reason="要人工", turn_id="t1", reuse_open=True)
    assert first.reused is False

    again = await store.create(conv_id="c1", user_id="u", reason="还在等", turn_id="t2", reuse_open=True)
    assert (again.id, again.reused, again.reason, again.turn_id) == (first.id, True, "要人工", "t1")
    await store.update_status(first.id, "assigned")
    assert (await store.create(conv_id="c1", user_id="u", reason="r", reuse_open=True)).id == first.id

    await store.update_status(first.id, "resolved")
    assert await store.unfinished("c1", "u") is None
    assert (await store.create(conv_id="c1", user_id="u", reason="新问题", reuse_open=True)).id != first.id
    assert (await store.stats())["total"] == 2


async def test_another_customers_ticket_is_never_reused(store):
    """会话号可能由客户端给：猜中别人的会话号，也拿不到别人的工单号。"""
    first = await store.create(conv_id="c1", user_id="u", reason="r", reuse_open=True)
    other = await store.create(conv_id="c1", user_id="v", reason="r", reuse_open=True)
    assert other.id != first.id and other.reused is False
    assert (await store.unfinished("c1", "v")).id == other.id


async def test_handoffs_at_the_same_moment_share_one_ticket(store):
    made = await asyncio.gather(*(store.create(conv_id="c1", user_id="u", reason="r", reuse_open=True) for _ in range(8)))
    assert len({t.id for t in made}) == 1 and sum(not t.reused for t in made) == 1


async def test_a_rerun_gets_its_own_ticket_back(store):
    """排队模式：同一个 run 重跑按工单号找回自己那张，不算沿用。"""
    first = await store.create(conv_id="c1", user_id="u", reason="r", ticket_id="tk_run", reuse_open=True)
    again = await store.create(conv_id="c1", user_id="u", reason="重跑", ticket_id="tk_run", reuse_open=True)
    assert (again.id, again.reused, again.reason) == (first.id, False, "r")
