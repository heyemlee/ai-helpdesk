"""查一条具体记录时，要连着一起读的字段（语义层里字段的 `read_with`）。"""
from __future__ import annotations

from typing import Any

from ai_sql_agent.core.record_numbers import RECORD_NO

from .provenance import _output_column_sources


def _names_a_record(where: Any, exp: Any) -> bool:
    """筛选条件里有没有写明单据编号（`order_no = 'J26-00310'`、`order_no IN (…)`）；`OR`、`NOT` 里的不算。"""
    if where is None:
        return False
    condition = where.this
    for part in condition.flatten() if isinstance(condition, exp.And) else [condition]:
        if isinstance(part, exp.EQ):
            values = [part.this, part.expression]
        elif isinstance(part, exp.In):
            values = part.expressions
        else:
            continue
        if any(isinstance(value, exp.Literal) and value.is_string and RECORD_NO.fullmatch(value.name) for value in values):
            return True
    return False


def _splits_only_one_record(tree: Any, exp: Any) -> bool:
    """
    带 DISTINCT 时能不能多带一列：多一列，原来并成一行的可能分成几行。

    写明了单据编号的可以：分出来的是这一单的几条记录，本来就该都看到。没写明的是在列有哪些取值，
    多带一列就列重了。有 LIMIT 的不行，分出来的行会把别的行挤掉；`DISTINCT ON` 每组只取一行，也不动。
    """
    return not (tree.args["distinct"].args.get("on") or tree.args.get("limit") or tree.args.get("offset")
                or tree.args.get("fetch")) and _names_a_record(tree.args.get("where"), exp)


def with_companions(sql: str, *, database: str, dialect: str, semantic: Any, access: Any) -> str:
    """
    SQL 直接返回了某个字段、又没返回它登记的 `read_with` 时，把那几列补在后面；用不上就原样返回。

    「哪天能送到」只查出计划日期、不带订单状态时，日期过了也看不出货到底送到没有（2026-12-25 生产实测）。
    口径里写了要带状态，模型照样会漏，所以由程序补。

    只补不会改变含义、不会少掉记录的：单个 SELECT，没有分组、聚合、窗口和子查询。DISTINCT 只在写明了单据编号时补
    （见 `_splits_only_one_record`）：问「送到了吗」，模型几乎每次都写 `SELECT DISTINCT order_no, delivered_date`，
    查出来只有一个空日期，答不了送没送到。没有权限的列不补，不能因为多带一列把本来查得到的结果变成越权。
    看不准来源的（`*`、重名、没写表名的联表）也不补。
    """
    lookup = getattr(semantic, "companion_columns", None)
    if not callable(lookup):
        return sql
    import sqlglot
    from sqlglot import exp

    sources = _output_column_sources(sql, dialect, direct_only=True, strict=True)
    wanted = {origin: lookup(database, *origin) for origin in sources.values()}
    if not any(wanted.values()):
        return sql
    try:
        tree = sqlglot.parse_one(sql, read=dialect)
    except sqlglot.errors.SqlglotError:
        return sql
    if (not isinstance(tree, exp.Select) or tree.args.get("with") or tree.args.get("group")
            or len(list(tree.find_all(exp.Select))) != 1 or tree.find(exp.AggFunc, exp.Window)
            or (tree.args.get("distinct") and not _splits_only_one_record(tree, exp))):
        return sql
    outputs = {projection.alias_or_name.lower() for projection in tree.selects}
    added = []
    for projection in tree.selects:
        source = projection.this if isinstance(projection, exp.Alias) else projection
        origin = sources.get(projection.alias_or_name)
        if not isinstance(source, exp.Column) or not origin:
            continue
        for name in wanted[origin]:
            if ((origin[0], name) in sources.values() or name.lower() in outputs
                    or not access.allows_column(database, origin[0], name)):
                continue
            outputs.add(name.lower())
            qualifier = source.args.get("table")
            added.append(exp.Column(this=exp.to_identifier(name), table=qualifier.copy() if qualifier else None))
    return tree.select(*added, copy=False).sql(dialect=dialect) if added else sql
