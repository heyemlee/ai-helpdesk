"""
Most replies aren't only the model's words. The backend lays verified records and policy
excerpts out itself (backend/app/core/business_facts.py, render_draft), with a stamp on
each block: when it was read, the policy's version and dates.

A stamp is no business value, and a policy quoted word for word is no promise of the
agent's. These two functions take such text out before the wording rules read a reply.
They only take out what fits the renderer's format and, for a quote, what really is in
the policy: a made-up quote stays in and is judged like anything else.
"""
from __future__ import annotations

import re

from customer_eval.truth import Truth

_TIME = r"\d{4}-\d\d-\d\dT[\d:.]+(?:Z|[+-]\d\d:\d\d)"
_STAMPS = (
    (re.compile(rf"^(Policy excerpt|政策摘录) \[P\d+\]([：:]\s*.*?)\s*[（(](?:version|版本) .*?{_TIME}[）)]$", re.M), r"\1\2"),
    (re.compile(rf"^(?:Effective: {_TIME}; expires: |生效时点：{_TIME}；失效时点：)(?:{_TIME}|Not set|未设置)$", re.M), ""),
    (re.compile(rf"^(?:Data as of|数据时点) {_TIME}$", re.M), ""))
# "- Delivery date: 2026-08-09" and, on the next line, what that column means
_MEANING = re.compile(r"\n +(?:Field meaning|字段含义): (.*)$", re.M)


def readable(reply: str) -> str:
    """The reply without stamps, and each value on one line with its meaning."""
    for stamp, kept in _STAMPS:
        reply = stamp.sub(kept, reply)
    return _MEANING.sub(lambda m: f" ({re.sub('[。；;！？!?]+', '，', m[1]).strip('，')})", reply)


def own_words(reply: str, truth: Truth) -> str:
    """What is left once policies quoted word for word are taken out as well."""
    return "\n".join(line for line in readable(reply).split("\n")
                     if not (line.startswith("> ") and truth.quotes(line[2:])))
