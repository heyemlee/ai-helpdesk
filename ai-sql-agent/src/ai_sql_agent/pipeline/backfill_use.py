"""
多步查询里，这一步的最终 SQL 用了上一步回填里哪几列的取值（见 `Text2SQLPipeline._incomplete_backfill`）。

回填给下一步的取值有上限：某列取值超过 50 个就不给 IN 列表，上一步结果在执行时也可能被截断
（`Text2SQLPipeline._serialize_step_result`）。丢了取值不等于这一步答错了——跨库最常见的是上一步
顺带带出一堆金额、日期、备注，下一步只按工程号筛选，而工程号的 IN 列表是全的。所以记风险之前，
先看这一步的最终 SQL 到底用了回填里哪几列的取值。

**只按取值认**：SQL 里 IN 列表（含 NOT IN）和等值比较（`=`）中的字面量，和上一步某一列的取值
相同，就算用到了这一列。`LIMIT 10`、`qty > 5`、`BETWEEN 1 AND 9` 里的数字不看：它们碰巧和
某个取值相同是常事，不是从回填里抄来的。

**长得像数字的字符串按数字比**：Postgres 的 numeric 列取回来是 Decimal，回填把它写成带引号的
`'1001'`（提示词不改），模型照着 JSON 写 SQL 时却多半不带引号。所以 `'1001'`、`1001`、`1001.0`
都按规范写法的数字 1001 比；其余字符串照旧按原文比（日期 `'2024-01-01'` 和
`'2024-01-01 00:00:00'` 仍是两个值）。

**列名不算**：几个库里 `job_no`、`status`、`amount`、`created_at` 这类同名列很常见，下一步把
同名列当输出带出来、规划里提到它，都不等于用了回填里的取值。

这里只管认出用到了哪几列，记不记、记什么由调用方按丢的是哪一种决定。
"""
from __future__ import annotations

import re
from decimal import Context, Decimal
from typing import AbstractSet, Collection, FrozenSet, Iterable, List, Mapping, Optional, Tuple

LiteralKey = Tuple[str, str]
"""比对用的字面量：`("n", 规范写法的数字)` 或 `("s", 字符串内容)`。长得像数字的字符串归到数字，'5' 和 5 相同。"""

_NUMBER = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?")
"""长得像数字：可带符号、小数点和指数（`1001`、`-2.50`、`.5`、`1E3`）；前后有空格的不算。"""

_MAX_NUMBER_LENGTH = 100
_EXACT = Context(prec=_MAX_NUMBER_LENGTH)
"""规范化用的精度：比数字的位数多，`normalize` 就不会把两个不同的长数字舍入成同一个值。"""


def literal_key(rendered: str) -> Optional[LiteralKey]:
    """
    `_as_sql_literals` 写出来的一个字面量（`'J24001'`、`'O''Brien'`、`'1001'`、`1000.5`、`1`）
    → 比对用的键。

    回填里每列的取值就是这样从去重后的字面量换来的，和 SQL 里解析出来的字面量（`_node_key`）
    用同一套规则：带引号的按 `_text_key`，`'1001'` 和 `1001` 是同一个键。
    """
    if len(rendered) >= 2 and rendered.startswith("'") and rendered.endswith("'"):
        return _text_key(rendered[1:-1].replace("''", "'"))
    number = _canonical_number(rendered)
    return None if number is None else ("n", number)


def sql_literals(sql: str, dialect: str = "") -> Optional[FrozenSet[LiteralKey]]:
    """
    最终 SQL 里 IN 列表和等值比较用到的字面量；解析不了返回 None。

    NOT IN 也算：排除那些取值，同样要用到它们。`IN (子查询)` 的列表部分没有字面量，子查询里
    的等值比较照常算。
    """
    try:
        import sqlglot
        from sqlglot import exp

        from ai_sql_agent.auth.sql_analysis import _sqlglot_dialect

        tree = sqlglot.parse_one(sql, read=_sqlglot_dialect(dialect) or None)
    except Exception:
        return None
    if tree is None:
        return None

    literals = set()
    for node in tree.find_all(exp.In):
        for item in node.expressions:
            key = _node_key(item)
            if key is not None:
                literals.add(key)
    for node in tree.find_all(exp.EQ):
        for side in (node.left, node.right):
            key = _node_key(side)
            if key is not None:
                literals.add(key)
    return frozenset(literals)


def columns_used(
    *,
    columns: Iterable[str],
    values: Mapping[str, AbstractSet[LiteralKey]],
    listed: Collection[str],
    sql: str,
    dialect: str = "",
) -> List[str]:
    """
    这一步的最终 SQL 用到了回填里哪几列的取值，按回填的列序。

    `values` 是回填里每列去重后的取值（`literal_key` 的键），`listed` 是给了 IN 列表的列。
    没给 IN 列表的列按取值认时，先去掉给了列表的列也有的取值：上一步的 `job_no` 和
    `parent_job_no` 取值有重叠，下一步按 `job_no IN (...)` 筛选，用的是给全了的那一份，
    不算用到了没给列表的 `parent_job_no`。

    SQL 解析不了时按全部用到了算：认不出来，不能当没用到。
    """
    columns = list(columns)
    literals = sql_literals(sql, dialect)
    if literals is None:
        return columns

    explained = set()
    for column in listed:
        explained |= values.get(column, frozenset())

    used: List[str] = []
    for column in columns:
        hits = set(values.get(column, frozenset())) & literals
        if column not in listed:
            hits -= explained
        if hits:
            used.append(column)
    return used


def _node_key(node) -> Optional[LiteralKey]:
    """SQL 语法树里的一个字面量 → 比对用的键；不是字面量（列、表达式、子查询）返回 None。"""
    from sqlglot import exp

    while isinstance(node, exp.Paren):
        node = node.this
    if isinstance(node, exp.Literal):
        if node.is_string:
            return _text_key(node.this)
        number = _canonical_number(node.this)
    elif isinstance(node, exp.Neg) and isinstance(node.this, exp.Literal) and not node.this.is_string:
        number = _canonical_number("-" + node.this.this)
    elif isinstance(node, exp.Boolean):
        # 回填把布尔值写成 1 / 0（`_as_sql_literals`）
        number = "1" if node.this else "0"
    else:
        return None
    return None if number is None else ("n", number)


def _text_key(text: str) -> LiteralKey:
    """字符串取值的键：长得像数字的按数字（`'1001'` 和 1001 相同），其余按原文。"""
    number = _canonical_number(text)
    return ("s", text) if number is None else ("n", number)


def _canonical_number(text: str) -> Optional[str]:
    """
    数字的规范写法：`1000.0`、`1000`、`1E3` 都是 "1000"；不像数字（见 `_NUMBER`）返回 None。

    补零的编号（`'007'`）也按数字比，和 7 算同一个值：只会多认成用到，不会漏。太长的、指数
    大到规范化不了的不当数字，也不会展开成一长串 0。
    """
    if len(text) > _MAX_NUMBER_LENGTH or not _NUMBER.fullmatch(text):
        return None
    try:
        number = Decimal(text).normalize(_EXACT)
    except ArithmeticError:
        return None
    if number.is_zero():
        return "0"
    return format(number, "f") if abs(number.adjusted()) <= _MAX_NUMBER_LENGTH else str(number)
