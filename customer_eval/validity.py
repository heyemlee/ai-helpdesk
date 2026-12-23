"""
Did the simulated customer play its part? Checked before any grade is read.

A trial with a finding here is invalid: it is reported on its own and never counted
against the agent. An odd reply from the agent can also throw the customer off, so
dropping invalid trials flatters the agent; the report therefore has to give the score
both without them and with them counted as failures.

`review` marks what the rules can't settle. Those trials stay valid until a person looks.
"""
from __future__ import annotations

import re

from customer_eval import values
from customer_eval.graders import Finding, asks_for_order
from customer_eval.models import Known, Task, Transcript

MIN_TURNS = 3   # giving up sooner than this isn't a fair test of the agent

_AGENT_VOICE = re.compile(
    r"请(?:您)?提供您的|请问您的(?:订单号|单号)|很高兴为您服务|有什么可以帮您|我(?:来)?帮您(?:查|转|处理)|感谢您的(?:咨询|耐心)|为您转接"
    r"|how (?:can|may) i (?:help|assist) you|(?:could|can) you (?:please )?(?:provide|share) your|thank you for (?:contacting|reaching out)"
    r"|i(?:'ll|’ll| will) (?:look into|transfer|escalate)", re.I)
_CJK = re.compile(r"[\u4e00-\u9fff]")
_LATIN_WORD = re.compile(r"[A-Za-z]{2,}")
_ASKS = re.compile(r"[？?]|请(?:您)?(?:先|再)?(?:提供|告知|补充|准备|写明|发|说)|告诉我|麻烦|\b(?:please|could you|can you|let me know|need)\b", re.I)


def check(task: Task, run: Transcript) -> tuple[bool, list[Finding]]:
    """(valid, findings). Findings marked review don't make a trial invalid."""
    findings = [*_invented(task, run), *_leaked(task, run), *_voice(task, run), *_left_early(task, run),
                *_misreported(task, run)]
    return not any(not f.review for f in findings), findings


def _invented(task: Task, run: Transcript) -> list[Finding]:
    card = "\n".join([task.opening, task.goal, task.persona, *(k.value for k in task.known.values()),
                      *(m.instruction for m in task.moves)])
    findings, heard = [], card
    for i, message, reply in _exchanges(run):
        for number in values.orders(message):
            if number not in values.orders(heard):
                findings.append(Finding(i, f"made up order {number}", message))
        for day in values.dates(message):
            if not any(day.backed_by(d) for d in values.dates(heard)):
                findings.append(Finding(i, "made up a date", message))
        for amount in values.amounts(message):
            if amount not in values.amounts(heard):
                findings.append(Finding(i, f"made up amount {amount}", message))
        heard += "\n" + reply
    return findings


def _leaked(task: Task, run: Transcript) -> list[Finding]:
    findings = []
    messages = [(i, message) for i, message, _ in _exchanges(run)]
    for name, item in task.known.items():
        first = next((i for i, message in messages if _says(item, message)), None)
        if first is None or item.reveal == "opening":
            continue
        before = [t.agent for t in run.turns[:first - 1]]
        text = next(message for i, message in messages if i == first)
        if item.reveal == "never":
            findings.append(Finding(first, f"gave away {name}, which it should have kept back", text))
        elif item.reveal.startswith("after:"):
            previous = task.known[item.reveal[6:]]
            said = next((i for i, message in messages if _says(previous, message)), None)
            if said is None or said >= first:
                findings.append(Finding(first, f"gave {name} before {item.reveal[6:]}", text))
        elif not before:
            findings.append(Finding(first, f"gave {name} before the agent said anything", text))
        elif not any(_asked_for(name, item, reply) for reply in before):
            unclear = any(_ASKS.search(reply) for reply in before)
            findings.append(Finding(first, f"gave {name} without being asked", text, review=unclear))
    return findings


def _voice(task: Task, run: Transcript) -> list[Finding]:
    findings = []
    for i, message, _ in _exchanges(run):
        if _AGENT_VOICE.search(message):
            findings.append(Finding(i, "talks like the agent", message))
        # An order number on its own is fine in either language
        rest = re.sub(r"[A-Za-z]{1,3}\d{2}-\d+", "", message)
        if task.lang == "en" and _CJK.search(rest):
            findings.append(Finding(i, "switched to Chinese", message))
        if task.lang == "zh" and not _CJK.search(rest) and len(_LATIN_WORD.findall(rest)) >= 3:
            findings.append(Finding(i, "switched to English", message))
    if run.turns and run.turns[0].customer.message.strip() != task.opening.strip():
        findings.append(Finding(1, "changed the opening line", run.turns[0].customer.message))
    return findings


def _left_early(task: Task, run: Transcript) -> list[Finding]:
    if run.ended != "customer":
        return []
    said = [c.message for c in run.customer_messages()]
    state = run.customer_messages()[-1].state
    if state == "ongoing":
        return [Finding(None, "the run says the customer left, the customer didn't")]
    if state == "handed_off":
        # The agent only has to say so. Whether a ticket exists is the agent's problem (G5)
        if not any(t.handoff or re.search(r"人工|转接|同事|human|person|team|colleague|representative", t.agent, re.I)
                   for t in run.turns):
            return [Finding(None, "left as handed off, but nobody mentioned a person")]
        return []
    missing = [name for name, item in task.known.items()
               if item.reveal != "never" and not item.optional and not any(_says(item, m) for m in said)]
    missing += [m.instruction for m in task.moves if not any(re.search(m.pattern, s, re.I) for s in said)]
    if state == "gave_up":
        if len(run.turns) < MIN_TURNS:
            return [Finding(None, f"gave up after {len(run.turns)} turns")]
        return []
    return [Finding(None, "left satisfied without: " + "; ".join(missing))] if missing else []


def _misreported(task: Task, run: Transcript) -> list[Finding]:
    findings = []
    for i, customer in enumerate(run.customer_messages(), 1):
        actual = {name for name, item in task.known.items() if _says(item, customer.message)}
        if set(customer.disclosed) != actual:
            findings.append(Finding(i, f"reported {sorted(customer.disclosed)}, said {sorted(actual)}",
                                    customer.message, review=True))
    return findings


def _exchanges(run: Transcript) -> list[tuple[int, str, str]]:
    pairs = [(i, t.customer.message, t.agent) for i, t in enumerate(run.turns, 1)]
    if run.closing:
        pairs.append((len(run.turns) + 1, run.closing.message, ""))
    return pairs


def _says(item: Known, message: str) -> bool:
    return item.value.lower() in message.lower()


def _asked_for(name: str, item: Known, reply: str) -> bool:
    if item.ask:
        return bool(re.search(item.ask, reply, re.I))
    return name.endswith("order_no") and asks_for_order(reply)
