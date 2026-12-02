"""
多步查询里，这一步用没用到上一步回填里丢掉的那部分（见 `Text2SQLPipeline._incomplete_backfill`）。

回填给下一步的取值有上限：某列取值超过 50 个就不给 IN 列表，上一步结果在执行时也可能被截断
（`Text2SQLPipeline._serialize_step_result`）。丢了取值不等于这一步答错了——跨库最常见的是上一步
顺带带出一堆金额、日期、备注，下一步只按工程号筛选，而工程号的 IN 列表是全的。所以记风险之前，
先看这一步的最终 SQL 和规划到底碰没碰回填里的哪几列：

- **按取值认**：SQL 里 IN 列表（含 NOT IN）和等值比较（`=`）中的字面量，和上一步某一列的取值
  相同，就算用到了这一列。`LIMIT 10`、`qty > 5`、`BETWEEN 1 AND 9` 里的数字不看：它们碰巧和
  某个取值相同是常事，不是从回填里抄来的；
- **按列名认**：规划文字或 SQL 里提到了这一列的列名。

这里只管认出用到了哪几列，记不记、记什么由调用方按丢的是哪一种决定。
"""
from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from typing import AbstractSet, Collection, FrozenSet, Iterable, List, Mapping, Optional, Tuple

LiteralKey = Tuple[str, str]
"""比对用的字面量：`("s", 字符串内容)` 或 `("n", 规范写法的数字)`。字符串和数字分开比，'5' 不等于 5。"""


def literal_key(rendered: str) -> Optional[LiteralKey]:
    """
    `_as_sql_literals` 写出来的一个字面量（`'J24001'`、`'O''Brien'`、`1000.5`、`1`）→ 比对用的键。

    回填里每列的取值就是这样从去重后的字面量换来的，和 SQL 里解析出来的字面量（`_node_key`）
    用同一种键比。
    """
    if len(rendered) >= 2 and rendered.startswith("'") and rendered.endswith("'"):
        return ("s", rendered[1:-1].replace("''", "'"))
    number = _canonical_number(rendered)
    return None if number is None else ("n", number)


def analyze_sql(sql: str, dialect: str = "") -> Optional[Tuple[FrozenSet[LiteralKey], FrozenSet[str]]]:
    """
    最终 SQL 里 IN 列表和等值比较用到的字面量，以及 SQL 提到的列名（小写）；解析不了返回 None。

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
    columns = frozenset(column.name.lower() for column in tree.find_all(exp.Column) if column.name)
    return frozenset(literals), columns


def mentioned_in(column: str, text: str) -> bool:
    """`text` 里有没有提到这个列名：按词认、不分大小写，`order_no` 不会因为 `order` 算提到。"""
    if not column or not text:
        return False
    pattern = r"(?<![A-Za-z0-9_])" + re.escape(column) + r"(?![A-Za-z0-9_])"
    return re.search(pattern, text, re.I) is not None


def columns_used(
    *,
    columns: Iterable[str],
    values: Mapping[str, AbstractSet[LiteralKey]],
    listed: Collection[str],
    plan_text: str,
    sql: str,
    dialect: str = "",
) -> List[str]:
    """
    这一步用到了回填里的哪几列，按回填的列序。

    `values` 是回填里每列去重后的取值（`literal_key` 的键），`listed` 是给了 IN 列表的列。
    没给 IN 列表的列按取值认时，先去掉给了列表的列也有的取值：上一步的 `job_no` 和
    `parent_job_no` 取值有重叠，下一步按 `job_no IN (...)` 筛选，用的是给全了的那一份，
    不算用到了没给列表的 `parent_job_no`。

    SQL 解析不了时按全部用到了算：认不出来，不能当没用到。
    """
    columns = list(columns)
    parsed = analyze_sql(sql, dialect)
    if parsed is None:
        return columns
    literals, sql_columns = parsed

    explained = set()
    for column in listed:
        explained |= values.get(column, frozenset())

    used: List[str] = []
    for column in columns:
        hits = set(values.get(column, frozenset())) & literals
        if column not in listed:
            hits -= explained
        if hits or column.lower() in sql_columns or mentioned_in(column, plan_text):
            used.append(column)
    return used


def _node_key(node) -> Optional[LiteralKey]:
    """SQL 语法树里的一个字面量 → 比对用的键；不是字面量（列、表达式、子查询）返回 None。"""
    from sqlglot import exp

    while isinstance(node, exp.Paren):
        node = node.this
    if isinstance(node, exp.Literal):
        if node.is_string:
            return ("s", node.this)
        number = _canonical_number(node.this)
    elif isinstance(node, exp.Neg) and isinstance(node.this, exp.Literal) and not node.this.is_string:
        number = _canonical_number("-" + node.this.this)
    elif isinstance(node, exp.Boolean):
        # 回填把布尔值写成 1 / 0（`_as_sql_literals`）
        number = "1" if node.this else "0"
    else:
        return None
    return None if number is None else ("n", number)


def _canonical_number(text: str) -> Optional[str]:
    """数字的规范写法：`1000.0`、`1000`、`1E3` 都是 "1000"；不是有限的数字返回 None。"""
    try:
        number = Decimal(str(text).strip())
    except (InvalidOperation, ValueError):
        return None
    if not number.is_finite():
        return None
    normalized = format(number.normalize(), "f")
    return "0" if normalized == "-0" else normalized
