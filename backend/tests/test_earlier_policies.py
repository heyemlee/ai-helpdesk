"""
前几轮给客户看过的政策，现在仍有效，后面几轮继续算依据。

用例取自模拟客户评测 C02：客户第一轮看到了 48 小时政策，第二轮报单号时检索没再搜到它，
模型答对了 48 小时，却被答案守卫当成无依据承诺，转了人工。
"""
import dataclasses
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from test_turn_prep import _deps, _memory, _Tools

from app.agents.agent_orchestrator import BaseAgent, Request
from app.agents.turn_prep import prepare_turn
from app.api import main
from app.core.answer_policy import AnswerPolicy
from app.core.policy_scope import PolicyScope, bind_policy_scope, earlier_policies
from app.memory.conversation_memory import Message, MsgRole

ANSWER = "For your order, you need to request a change at least 48 hours before your scheduled delivery."
SCOPE = PolicyScope().model_dump(mode="json")
POLICY = {
    "doc_id": "doc_delivery", "chunk_id": "c1", "title": "送货区域与运费标准（2026 版）",
    "content": "客户改期需至少提前 48 小时提出，不足 48 小时的收取二次送货费。",
    "policy": {"status": "published", "version": "2026", "effective_at": "2026-01-01T00:00:00Z"},
    "policy_revision": "rev-1", "policy_scope": SCOPE, "policy_as_of": "2026-12-24T00:00:00+00:00",
}
OTHER = {**POLICY, "doc_id": "doc_other", "chunk_id": "c9", "title": "自提", "content": "自提请先预约。"}


def _said(*refs, role=MsgRole.ASSISTANT):
    return Message(role=role, content="政策摘录", metadata={"policy_sources": list(refs)})


async def test_only_policies_still_valid_for_the_same_scope_are_carried():
    valid = AsyncMock(side_effect=lambda refs: refs[0]["policy_revision"] == "rev-1")
    old = {**POLICY, "chunk_id": "c2", "policy_revision": "rev-0"}
    elsewhere = {**POLICY, "chunk_id": "c3", "policy_scope": {**SCOPE, "region": "NV"}}
    messages = [_said(OTHER), Message(role=MsgRole.USER, content="J26-00310"), _said(POLICY, old, elsewhere, POLICY)]
    assert await earlier_policies(messages, valid) == [POLICY, OTHER]
    with bind_policy_scope(PolicyScope(region="NV")):
        assert [p["chunk_id"] for p in await earlier_policies(messages, valid)] == ["c3"]


async def test_nothing_is_carried_when_validity_cannot_be_checked():
    assert await earlier_policies([_said(POLICY)], None) == []
    assert await earlier_policies([_said(POLICY)], AsyncMock(side_effect=ConnectionError)) == []
    many = [_said(*({**POLICY, "chunk_id": f"c{i}"} for i in range(9)))]
    assert len(await earlier_policies(many, AsyncMock(return_value=True))) == 4


async def _turn(validate, refs=(POLICY,)):
    memory = _memory(0)
    memory.recent_messages = [Message(role=MsgRole.USER, content="改期要提前多久"), _said(*refs)]

    async def load_memory(user_id, conv_id, query=""):
        return memory

    return await prepare_turn("SO-2024-006 要提前多久", user_id="u", conv_id="c", request_id="r",
                              deps=dataclasses.replace(_deps(_Tools()), load_memory=load_memory,
                                                       validate_policy_refs=validate))


async def test_an_earlier_policy_backs_the_answer_but_is_not_a_new_finding():
    request = (await _turn(AsyncMock(return_value=True))).request
    assert request.earlier_policies == [POLICY]
    # 不能只找「48」：出处里带着执行时间，碰巧会有这两个数字
    assert not any("48 小时" in s for s in request.grounding_sources)
    check = AnswerPolicy()
    assert check.enforce(ANSWER, request.grounding_sources).blocked
    assert not check.enforce(ANSWER, request.answer_sources).blocked
    # 撤回了就不算
    withdrawn = (await _turn(AsyncMock(return_value=False))).request
    assert withdrawn.earlier_policies == [] and check.enforce(ANSWER, withdrawn.answer_sources).blocked


@pytest.mark.parametrize("answer, still_valid, shown", [
    (ANSWER, True, True),
    ("Your order is in production.", True, False),   # 用不上的不重复给客户看
    (ANSWER, False, False),                          # 作答期间被撤回
])
async def test_the_policy_the_answer_rests_on_is_shown_again(answer, still_valid, shown):
    async def validate(refs):
        return still_valid or refs == [OTHER]

    evidence = {"knowledge": {"attempted": True, "sources": [OTHER]}, "business_data": {"attempted": False}}
    request = Request(message="How much notice?", user_id="u", conv_id="c", earlier_policies=[POLICY],
                      fact_evidence=evidence, policy_ref_validator=validate, response_language="en")
    text = await BaseAgent(None, "unused")._factual_text(request, answer)
    assert ("48 小时" in text) is shown and "自提请先预约" in text
    assert (POLICY in request.fact_evidence["knowledge"]["sources"]) is shown


async def test_the_reply_remembers_which_policies_it_showed(monkeypatch):
    memory = NS(add_message=AsyncMock())
    monkeypatch.setattr(main, "_memory", memory)
    monkeypatch.setattr(main, "_check_staff_work", AsyncMock())
    shown = {**POLICY, "score": 0.5, "excerpt": "……"}
    await main._remember_turn("u", "c", "问", "答", {"knowledge": {"sources": [shown, {"title": "没有版本号"}]}})
    asked, answered = memory.add_message.await_args_list
    assert asked.kwargs == {} and answered.kwargs == {"metadata": {"policy_sources": [POLICY]}}
    await main._remember_turn("u", "c", "问", "答")
    assert memory.add_message.await_args.kwargs == {}
