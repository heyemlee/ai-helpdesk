"""业务单据编号：问题里怎么认，表里哪一列放的是它。"""
from __future__ import annotations

import re
from contextlib import contextmanager
from contextvars import ContextVar

RECORD_NO = re.compile(r"(?<![A-Za-z0-9-])[A-Za-z]{1,6}-?\d{2,}(?:-\d+)+(?![A-Za-z0-9-])")
"""J26-00310、SO-2024-006。和客服后端认单号的写法一致（turn_prep 的 _RECORD_NO）。"""


def is_business_identifier(column) -> bool:
    """这一列放的是不是业务编号（按字段说明认）；内部编号、流水号不算。"""
    return describes_business_identifier(column.description)


def describes_business_identifier(description: str) -> bool:
    return bool(re.search(r"编号|单号|订单号|业务.*(?:编码|号码)|(?:business|order|invoice|account|reference).*(?:number|code|reference|identifier)", description, re.I)
                and not re.search(r"内部|流水|快照|surrogate|internal", description, re.I))


_delegated: ContextVar[bool] = ContextVar("ai_sql_delegated", default=False)


@contextmanager
def delegated_question(delegated: bool = True):
    """这一段里跑的问题是不是别的 Agent 委派来的（只有 A2A 入口是）。"""
    token = _delegated.set(delegated)
    try:
        yield
    finally:
        _delegated.reset(token)


def asks_about_a_record(query: str) -> bool:
    """
    问的是不是某一条具体记录：带了单据编号，或者是客服委派来的（客户常说「我的订单」）。

    规划和写 SQL 的提示词里，怎么查一条具体记录的那几条规则只在这时候加。对着普通的统计、
    筛选问题也反复讲「按业务编号查」，模型会给去重的结果多带编号（2026-12-25 的门禁 q110、q125）。
    """
    return _delegated.get() or bool(RECORD_NO.search(query or ""))
