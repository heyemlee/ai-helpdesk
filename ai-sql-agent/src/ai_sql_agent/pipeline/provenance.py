"""
把结果列接回语义层：单位（契约 §4.6.5）与来源记录（§4.6.6）。

两件事共用同一个前提——**知道每一列是从哪张表的哪个字段来的**。SQL 的 AST 里
有这个信息，`ai_sql_agent.auth.sql_analysis` 已经为了授权把它解出来了，这里复用同一
份解析。

为什么要做：服务端不下发币种时，调用方只能在自己那边配一个全局
`SQL_AGENT_CURRENCY` 顶上。它的注释自己写着「接美国厂的库时，报给 builder 的
金额就带了错误的币种」——这是本批缺口里唯一一条已经出过业务事故的。全局常量
在「一个 agent 接多个库」或「一个库里同时有 USD 与 CNY 列」时**必然**错，
而且静默：报出去的金额看起来完全正常。

判不出来就不给，绝不猜。契约 §4.6.5 明确：缺失表示「单位未知」，调用方不得
擅自补币种符号，也不得回退到自己的全局常量。猜一个填进去比留空危险得多。
"""
from __future__ import annotations

import hashlib
import json
from collections import Counter
from typing import Any, Dict, List, Optional, Sequence

# 保留单位的包装：对一列金额求和、取均值、取极值，结果还是那个币种。
# **COUNT 不在里面**——计数的单位是「条」，不是美元，它另有单位 COUNT_UNIT。
# 除法、CAST、四则运算同理都会改变单位，所以一概不认。
_UNIT_PRESERVING = {"sum", "avg", "min", "max", "round", "coalesce", "abs"}

# 计数的单位标识（契约 §4.6.5，v1.16）：数到的行数或不同取值的个数。
# 它和被计数的那一列无关——COUNT(contract_amount) 是几条，不是多少美元。
COUNT_UNIT = "count"

# 有没有的单位标识（契约 §4.6.5，v1.17）：最外层的 `EXISTS(...)` 查到没查到。
# SQLite 返回 0 / 1，不标的话调用方看到的是一个没有单位的数字。
EXISTS_UNIT = "exists"


def dictionary_units(units: Dict[str, str]) -> Dict[str, str]:
    """只留来自语义层（数据字典）的单位，交给语义自检。

    自检提示词把单位当作「来自数据字典、SQL 里看不到」的事实；计数和有没有是从 SQL
    本身读出来的，审阅者看 SQL 复述就知道，混进去既说错了来源，也让 v1.16 之前
    同一条计数查询的自检提示词变了样。
    """
    return {column: unit for column, unit in units.items() if unit not in (COUNT_UNIT, EXISTS_UNIT)}


MAX_SOURCE_KEYS = 50
"""单张表最多回传多少条主键。溯源要的是「能查回去」，不是把结果集抄一遍。"""


def record_key_facts(semantic: Any, *, database: str, sql: str, dialect: str, columns: Sequence[str]) -> dict:
    """Schema facts for semantic review, never a key/projection requirement.

    Only direct physical sources are described. Derived/qualified sources stay
    unknown; aggregate and DISTINCT grain must never be changed to attach a PK.
    This does not validate SQL safety, entity scope or business correctness.
    """
    lookup = getattr(semantic, "record_key_metadata", None)
    if not callable(lookup):
        return {}
    import sqlglot
    from sqlglot import exp
    from sqlglot.optimizer.scope import build_scope

    try:
        tree = sqlglot.parse_one(sql, read=dialect or None)
        scope = build_scope(tree)
    except Exception:
        return {}
    if (not isinstance(tree, exp.Select) or not scope or dialect not in {"sqlite", "postgres", "postgresql"}
            or tree.args.get("with") or len(scope.sources) > 20
            or len(list(tree.find_all(exp.Select))) != 1
            or any(not isinstance(t, exp.Table) or t.db or t.catalog for t in scope.sources.values())):
        return {}
    grain = ("grouped" if tree.args.get("group") else "distinct" if tree.args.get("distinct")
             else "aggregate" if any(tree.find_all(exp.AggFunc)) else "rows")
    mapping = _output_column_sources(sql, dialect, direct_only=True, strict=True)
    from ai_sql_agent.auth.identifiers import referenced_name
    facts = []
    for source in scope.sources.values():
        if not isinstance(source.this, exp.Identifier):
            return {}
        table = referenced_name(source.name, quoted=bool(source.this.args.get("quoted")), dialect=dialect)
        key = lookup(database, table)
        facts.append({"table": table, "key_status": key["status"], "key_columns": key["columns"],
                      "projected_keys": {origin: output for output, (tbl, origin) in mapping.items()
                                         if tbl == table and origin in key["columns"]
                                         and (not columns or columns.count(output) == 1)}})
    return {"database": database, "query_hash": hashlib.sha256(sql.encode()).hexdigest(),
            "result_grain": grain, "tables": facts}


def queried_table_columns(semantic: Any, *, database: str, sql: str, dialect: str) -> Dict[str, List[str]]:
    """
    SQL 读到的每张表都登记了哪些字段，交给语义自检。

    审阅者只看得到 SQL 的复述。问「有哪些补件」时它会要求返回每条补件的编号，而这张表
    根本没有编号，查对的结果就被判成不一致。把字段列给它，它才分得清「漏了」和「没有」。

    有一张表的字段不知道就整个不给：缺了那张表，「没有编号」就不能成立。
    """
    lookup = getattr(semantic, "table_column_labels", None)
    if not callable(lookup):
        return {}
    import sqlglot
    from sqlglot import exp
    from ai_sql_agent.auth.identifiers import referenced_name

    try:
        tree = sqlglot.parse_one(sql, read=dialect or None)
    except Exception:
        return {}
    if tree is None:
        return {}
    ctes = {cte.alias_or_name.lower() for cte in tree.find_all(exp.CTE)}
    found: Dict[str, List[str]] = {}
    for source in tree.find_all(exp.Table):
        if not isinstance(source.this, exp.Identifier) or source.db or source.catalog:
            return {}
        if source.name.lower() in ctes:
            continue
        table = referenced_name(source.name, quoted=bool(source.this.args.get("quoted")), dialect=dialect)
        columns = lookup(database, table)
        if not columns:
            return {}
        found[table] = [f"{name}（{label}）" if label else name for name, label in columns.items()]
    return found


def _reported_output_name(projection, dialect: str, exp) -> str:
    """
    输出列在执行结果里的名字。PostgreSQL 把没加引号的名字折成小写（`AS N` 返回 `n`），
    加了引号的原样；SQLite 原样返回写下的名字。
    """
    name = projection.alias_or_name
    if dialect in {"postgres", "postgresql"}:
        output_id = projection.args.get("alias") if isinstance(projection, exp.Alias) else projection.args.get("this")
        if isinstance(output_id, exp.Identifier):
            from ai_sql_agent.auth.identifiers import referenced_name

            name = referenced_name(output_id.name, quoted=bool(output_id.args.get("quoted")), dialect=dialect)
    return name


def _output_column_sources(sql: str, dialect: str, *, direct_only=False, strict=False) -> Dict[str, "tuple"]:
    """
    输出列名 → (表名, 原始列名)。

    只认「一路包下来底下只有一个列引用」的表达式：`amount`、`SUM(amount)`、
    `ROUND(AVG(unit_price), 2) AS avg_price` 都算；`COUNT(*)`、`a - b`、
    `amount / qty` 都不算——它们的单位不等于底下那一列的单位。
    """
    try:
        import sqlglot
        from sqlglot import exp
        from sqlglot.optimizer.scope import build_scope
    except ImportError:  # pragma: no cover
        return {}

    try:
        tree = sqlglot.parse_one(sql, read=dialect or None)
        root = build_scope(tree)
    except Exception:
        return {}
    if root is None:
        return {}
    if strict and any(t.db or t.catalog for t in tree.find_all(exp.Table)):
        # A configured database need not mean the schema/catalog in a qualified
        # SQL name. Without an explicit mapping the meaning stays unknown.
        return {}

    projections = root.expression.selects if hasattr(root.expression, "selects") else []
    if strict and (dialect not in {"sqlite", "postgres", "postgresql"}
                   or any(not isinstance(source, exp.Table) or not isinstance(source.this, exp.Identifier)
                          or (source.args.get("alias") and source.args["alias"].args.get("columns"))
                          for source in root.sources.values())
                   or any(isinstance(p, exp.Star) or (isinstance(p, exp.Column) and p.name == "*") for p in projections)):
        # No schema expansion is available here. A star can shadow a direct
        # output, and a derived source can shadow a physical table's name.
        return {}

    from ai_sql_agent.auth.identifiers import referenced_name

    def canonical(identifier):
        return referenced_name(identifier.name, quoted=bool(identifier.args.get("quoted")), dialect=dialect)

    # 别名 -> 真实表名，取最外层作用域即可：输出列是它选出来的
    sources: Dict[str, str] = {}
    for alias, source in root.sources.items():
        if isinstance(source, exp.Table) and source.name:
            if strict:
                alias_node = source.args.get("alias")
                name = canonical(alias_node.this if alias_node else source.this)
                if name in sources:
                    return {}
                sources[name] = canonical(source.this)
            else:
                sources[(alias or source.name).lower()] = source.name.lower()
                sources.setdefault(source.name.lower(), source.name.lower())

    single_table = sources and len(set(sources.values())) == 1 and (not strict or len(root.sources) == 1)
    only_table = next(iter(sources.values())) if single_table else ""

    mapping: Dict[str, tuple] = {}
    seen = set()
    for projection in projections:
        output_name = _reported_output_name(projection, dialect, exp) if strict else projection.alias_or_name
        if not output_name or output_name == "*":
            continue
        if strict and output_name in seen:
            mapping.pop(output_name, None)
            continue
        seen.add(output_name)
        direct = projection.this if isinstance(projection, exp.Alias) else projection
        if direct_only and not isinstance(direct, exp.Column):
            continue
        column = _unwrap_single_column(projection, exp)
        if column is None:
            continue
        qualifier = canonical(column.args["table"]) if strict and column.table else (column.table or "").lower()
        table = sources.get(qualifier) if qualifier else only_table
        if not table:
            continue
        mapping[output_name] = (table, canonical(column.this) if strict else column.name)
    return mapping


def column_metadata(semantic: Any, *, database: str, sql: str, dialect: str, columns: Sequence[str]) -> dict:
    """Bind current configured meaning to a direct result column and exact SQL.

    Expressions, stars, CTEs, duplicate aliases and ambiguous joins have no
    description. A content revision identifies the description used in this run.
    """
    lookup = getattr(semantic, "column_description", None)
    if not callable(lookup):
        return {}
    mapping = _metadata_column_sources(sql, dialect)
    result = {}
    for field in columns:
        if field not in mapping or columns.count(field) != 1:
            continue
        table, column = mapping[field]
        meaning = lookup(database, table, column)
        if not meaning:
            continue
        source = {"database": database, "table": table, "column": column, **meaning}
        revision = hashlib.sha256(json.dumps(source, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        result[field] = {**source, "output_field": field, "schema_revision": revision,
                         "query_hash": hashlib.sha256(sql.encode()).hexdigest()}
    return result


def _metadata_column_sources(sql, dialect, *, unit_wrappers=False):
    """Describe UNION positions without extending record/source identity."""
    from ai_sql_agent.pipeline.metadata_sources import union_column_sources

    compound = union_column_sources(sql, dialect)
    if compound is not None:
        return compound
    return _output_column_sources(sql, dialect, direct_only=not unit_wrappers, strict=not unit_wrappers)


def _unwrap_single_column(node, exp):
    """剥掉别名与保留单位的包装，看底下是不是**恰好一个**列引用。"""
    current = node
    while True:
        if isinstance(current, exp.Alias):
            current = current.this
            continue
        if isinstance(current, exp.Column):
            return current if not isinstance(current.this, exp.Star) else None
        name = getattr(current, "key", "")
        if name in _UNIT_PRESERVING:
            inner = list(current.find_all(exp.Column))
            if len(inner) != 1:
                return None
            candidate = inner[0]
            return candidate if not isinstance(candidate.this, exp.Star) else None
        return None


def _looks_for_records(query: Any, tree: Any, exp: Any) -> bool:
    """
    `EXISTS(…)` 里的查询是不是「有符合条件的记录才返回行」。

    没有 GROUP BY 的聚合（`SELECT COUNT(*) FROM orders WHERE …`）总会返回一行，
    没有 FROM 的查询找的不是表里的记录，两种的 1 都不说明有记录。所以只认：直接从表里查
    （不经子查询、CTE、表函数），并且要么输出的只有列、`*` 和常量，要么按列分组。
    """
    if not isinstance(query, exp.Select):
        return False
    source = query.args.get("from") or query.args.get("from_")
    sources = [source, *(query.args.get("joins") or [])]
    ctes = {cte.alias_or_name.lower() for cte in tree.find_all(exp.CTE)}
    for item in sources:
        table = item.this if item is not None else None
        if not isinstance(table, exp.Table) or not isinstance(table.this, exp.Identifier):
            return False
        if table.name.lower() in ctes:
            return False
    plain = (exp.Column, exp.Star, exp.Literal, exp.Null, exp.Boolean)
    group = query.args.get("group")
    if group is not None:
        # ROLLUP、CUBE、GROUPING SETS 和 GROUP BY () 带总计行，没有记录时也返回一行
        return (all(isinstance(e, (exp.Column, exp.Literal)) for e in group.expressions)
                and bool(group.expressions)
                and not any(value for key, value in group.args.items() if key != "expressions"))
    return (query.args.get("having") is None and query.args.get("order") is None
            and all(isinstance(e.unalias(), plain) for e in query.expressions))


def _sql_units(sql: str, dialect: str) -> Dict[str, str]:
    """
    单位由 SQL 写法本身决定的输出列：最外层直接就是计数（`COUNT(*) AS n`、`COUNT(col) AS n`、
    `COUNT(DISTINCT col) AS n`）标 `COUNT_UNIT`，直接就是 `EXISTS(SELECT …) AS e` 标 `EXISTS_UNIT`。

    必须写了别名：没写别名时结果列叫什么随数据库而变（SQLite 是 `COUNT(*)`，
    PostgreSQL 是 `count`），而 sqlglot 给它的名字是被计数那一列（`COUNT(order_no)`
    叫 `order_no`），对不上的名字不能拿来标单位。

    其余一概不认，和别的单位一样判不准就不给：窗口里的 `COUNT(*) OVER (...)`、
    带 `FILTER` 的计数、对计数再运算（`COUNT(*) * 100 / n`、`COALESCE(COUNT(*), 0)`）、
    `SUM(CASE WHEN ... THEN 1 ELSE 0 END)`、从 CTE 或子查询里转出来的列、UNION，
    以及重名的输出列。`NOT EXISTS` 也不认：它的 1 是「没有」，标成一样的单位意思就反了。
    `EXISTS` 里面还要真的在找记录，见 `_looks_for_records`。

    名字按执行结果里的写法给（见 `_reported_output_name`），重名也按它判：PostgreSQL 上
    `COUNT(*) AS n, SUM(x) AS N` 返回两列 `n`，这一列就不知道是哪个了。
    """
    try:
        import sqlglot
        from sqlglot import exp
    except ImportError:  # pragma: no cover
        return {}

    try:
        tree = sqlglot.parse_one(sql, read=dialect or None)
    except Exception:
        return {}
    if not isinstance(tree, exp.Select):
        return {}

    units: Dict[str, str] = {}
    seen: set = set()
    for projection in tree.selects:
        name = _reported_output_name(projection, dialect, exp)
        if not name or name in seen:
            units.pop(name, None)
            continue
        seen.add(name)
        if not isinstance(projection, exp.Alias):
            continue
        if isinstance(projection.this, exp.Count):
            units[name] = COUNT_UNIT
        elif isinstance(projection.this, exp.Exists) and _looks_for_records(projection.this.this, tree, exp):
            units[name] = EXISTS_UNIT
    return units


def column_units(
    semantic: Any, *, database: str, sql: str, dialect: str, columns: Sequence[str]
) -> Dict[str, str]:
    """
    结果列 → 单位标识。判不出来的列不出现在返回值里。

    计数列和有没有列（见 `_sql_units`）不看语义层：这两个单位由 SQL 本身决定。其余列只从语义层声明过单位的来源列继承。

    执行结果里重名的列一个单位也不给：执行器按列名拼行，同名的值后一个盖掉前一个，
    剩下的那个值是哪一列算出来的已经说不清（和 `column_metadata` 同一条规则）。
    """
    if not columns:
        return {}
    unique = {column for column, times in Counter(columns).items() if times == 1}
    units = {column: unit for column, unit in _sql_units(sql, dialect).items() if column in unique}
    lookup = getattr(semantic, "column_unit", None) if semantic is not None else None
    if not callable(lookup):
        return units

    mapping = _metadata_column_sources(sql, dialect, unit_wrappers=True)
    for column in columns:
        source = mapping.get(column)
        if column in units or column not in unique or source is None:
            continue
        table, origin = source
        unit = lookup(database, table, origin)
        if unit:
            units[column] = unit
    return units


def dominant_currency(units_per_step: Sequence[Dict[str, str]]) -> Optional[str]:
    """
    本轮的币种（契约 §4.6.5 的顶层 `currency`）。

    只有当所有识别出来的币种**完全一致**时才给一个值；出现两种就返回 None，
    让调用方逐列去读 `column_units`。多币种时给一个「主要币种」正是那个全局
    常量犯的错，不能在服务端重犯一次。
    """
    found = {
        unit
        for units in units_per_step
        for unit in units.values()
        if len(unit) == 3 and unit.isupper() and unit.isalpha()
    }
    if len(found) == 1:
        return next(iter(found))
    return None


def source_records(
    semantic: Any,
    *,
    database: str,
    sql: str,
    dialect: str,
    columns: Sequence[str],
    rows: Sequence[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """
    这批数字是从哪几条业务记录来的（契约 §4.6.6）。

    只在结果集里**真的带着主键列**时才给得出来——不带主键的聚合结果追不到记录，
    那种情况下溯源手段仍然是 `trace_id` + `final_sql`。给不出来就不给，
    不编一个近似的出来。
    """
    if semantic is None or not rows:
        return []
    key_lookup = getattr(semantic, "primary_key_columns", None)
    if not callable(key_lookup):
        return []

    mapping = _output_column_sources(sql, dialect, direct_only=True)
    # 输出列名 → 原始列名，按表分组
    per_table: Dict[str, Dict[str, str]] = {}
    for output_name, (table, origin) in mapping.items():
        if output_name in columns:
            per_table.setdefault(table, {})[origin] = output_name

    records: List[Dict[str, Any]] = []
    for table, origin_to_output in sorted(per_table.items()):
        key_columns = key_lookup(database, table)
        if not key_columns:
            continue
        if not all(key in origin_to_output for key in key_columns):
            # 主键没全带出来，拼不出能查回去的标识
            continue
        keys: List[Any] = []
        seen = set()
        for row in rows:
            value = tuple(row.get(origin_to_output[key]) for key in key_columns)
            if value in seen:
                continue
            seen.add(value)
            keys.append(value[0] if len(value) == 1 else list(value))
            if len(keys) >= MAX_SOURCE_KEYS:
                break
        if keys:
            records.append({
                "database": database,
                "table": table,
                "key_columns": list(key_columns),
                "keys": keys,
                "truncated": len(seen) >= MAX_SOURCE_KEYS,
            })
    return records
