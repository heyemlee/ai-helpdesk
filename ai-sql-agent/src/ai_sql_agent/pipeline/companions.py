"""查一条具体记录时，要连着一起读的字段（语义层里字段的 `read_with`）。"""
from __future__ import annotations

from typing import Any

from ai_sql_agent.core.record_numbers import RECORD_NO

from .provenance import _output_column_sources


def _record_filters(tree: Any, exp: Any) -> list:
    """
    DISTINCT 的查询里，筛选条件写明了单据编号的那几列（`order_no = 'J26-00310'`、`order_no IN (…)`）。
    `OR`、`NOT` 里的不算。

    有 LIMIT、OFFSET 的返回空：多带一列，原来并成一行的可能分成几行，会把别的行挤掉。
    `DISTINCT ON` 每组只取一行，也不动。
    """
    where = tree.args.get("where")
    if where is None or tree.args["distinct"].args.get("on") or any(
            tree.args.get(part) for part in ("limit", "offset", "fetch")):
        return []
    found = []
    for part in where.this.flatten() if isinstance(where.this, exp.And) else [where.this]:
        if isinstance(part, exp.EQ):
            sides = [(part.this, [part.expression]), (part.expression, [part.this])]
        elif isinstance(part, exp.In):
            sides = [(part.this, part.expressions)]
        else:
            continue
        found += [column for column, values in sides if isinstance(column, exp.Column) and values and all(
            isinstance(value, exp.Literal) and value.is_string and RECORD_NO.fullmatch(value.name) for value in values)]
    return found


def with_companions(sql: str, *, database: str, dialect: str, semantic: Any, access: Any) -> str:
    """
    SQL 直接返回了某个字段、又没返回它登记的 `read_with` 时，把那几列补在后面；用不上就原样返回。

    「哪天能送到」只查出计划日期、不带订单状态时，日期过了也看不出货到底送到没有（2026-12-25 生产实测）。
    口径里写了要带状态，模型照样会漏，所以由程序补。

    只补不会改变含义、不会少掉记录的：单个 SELECT，没有分组、聚合、窗口和子查询。没有权限的列不补，
    不能因为多带一列把本来查得到的结果变成越权。看不准来源的（`*`、重名、没写表名的联表）也不补。

    问「送到了吗」，模型几乎每次都写 `SELECT DISTINCT order_no, delivered_date`，查出来只有一个空日期，答不了
    送没送到，所以 DISTINCT 也补，但只在补列的那张表按自己的单据编号筛选时：分出来的都是这一单的记录。
    否则查的是这一列有哪些取值，多带一列就列重了。按型号筛选也算这种，型号长得像单据编号，所以要看是哪一列。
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
            or len(list(tree.find_all(exp.Select))) != 1 or tree.find(exp.AggFunc, exp.Window)):
        return sql
    distinct = bool(tree.args.get("distinct"))
    filters = _record_filters(tree, exp) if distinct else []
    joined = len(list(tree.find_all(exp.Table))) != 1
    outputs = {projection.alias_or_name.lower() for projection in tree.selects}
    added = []
    for projection in tree.selects:
        source = projection.this if isinstance(projection, exp.Alias) else projection
        origin = sources.get(projection.alias_or_name)
        if not isinstance(source, exp.Column) or not origin:
            continue
        if distinct and not any(
                (not joined or (column.table and column.table.lower() == source.table.lower()))
                and semantic.is_record_number(database, origin[0], column.name) for column in filters):
            continue
        for name in wanted[origin]:
            if ((origin[0], name) in sources.values() or name.lower() in outputs
                    or not access.allows_column(database, origin[0], name)):
                continue
            outputs.add(name.lower())
            qualifier = source.args.get("table")
            added.append(exp.Column(this=exp.to_identifier(name), table=qualifier.copy() if qualifier else None))
    return tree.select(*added, copy=False).sql(dialect=dialect) if added else sql
