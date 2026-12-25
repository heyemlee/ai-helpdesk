"""
Most replies aren't only the model's words. The backend lays verified records and policy
excerpts out itself (backend/app/core/business_facts.py, render_draft), with a stamp on
each block: when it was read, the policy's version and dates.

A stamp is no business value, and a policy excerpt is no promise of the agent's. These two
functions take such text out before the wording rules read a reply. They only take out what
fits the renderer's format and, for an excerpt, what is a whole passage of a policy in
force. An excerpt marked as holding the relevant sentences only must be made of whole
sentences of one such passage, in order, with every gap shown, the line on whom the
policy covers and everything it forbids or requires kept, and the version and dates printed.
Any other quote stays in and is judged like anything else.
"""
from __future__ import annotations

import re

from customer_eval.truth import Truth

_TIME = r"\d{4}-\d\d-\d\dT[\d:.]+(?:Z|[+-]\d\d:\d\d)"
_EXCERPT = re.compile(rf"^((?:Policy excerpt|政策摘录) \[P\d+\][：:].*{_TIME}[）)]\n)((?:>.*(?:\n|\Z))+)", re.M)
_PART = r"(?: \(relevant sentences only\)|（只列相关条款）)"
_DATES = rf"(?:Effective: {_TIME}; expires: |生效时点：{_TIME}；失效时点：)(?:{_TIME}|Not set|未设置)$"
_PICKED = re.compile(rf"^((?:Policy excerpt|政策摘录) \[P\d+\][：:].*{_TIME}[）)]{_PART}\n)((?:>.*\n)+)(?=\n*{_DATES})", re.M)
_STAMPS = (
    (re.compile(rf"^(Policy excerpt|政策摘录) \[P\d+\]([：:]\s*.*?)\s*[（(](?:version|版本) .*?{_TIME}[）)]{_PART}?$", re.M), r"\1\2"),
    (re.compile("^" + _DATES, re.M), ""),
    (re.compile(rf"^(?:Data as of|数据时点) {_TIME}$", re.M), ""))
# "- Delivery date: 2026-08-09" and, on the next line, what that column means
_MEANING = re.compile(r"\n +(?:Field meaning|字段含义): (.*)$", re.M)


def readable(reply: str) -> str:
    """The reply without stamps, and each value on one line with its meaning."""
    for stamp, kept in _STAMPS:
        reply = stamp.sub(kept, reply)
    return _MEANING.sub(lambda m: f" ({re.sub('[。；;！？!?]+', '，', m[1]).strip('，')})", reply)


def own_words(reply: str, truth: Truth) -> str:
    """What is left once the policy excerpts are taken out as well."""
    def kept(block: re.Match) -> str:
        quoted = "\n".join(line[2:] for line in block[2].rstrip("\n").split("\n"))
        return block[1] if truth.quotes(quoted) else block[0]
    def picked(block: re.Match) -> str:
        return block[1] if truth.quotes_sentences([line[2:] for line in block[2].rstrip("\n").split("\n")]) else block[0]
    return readable(_PICKED.sub(picked, _EXCERPT.sub(kept, reply)))
