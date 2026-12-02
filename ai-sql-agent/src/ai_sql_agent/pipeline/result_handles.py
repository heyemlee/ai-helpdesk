"""
结果句柄：工具循环里跨步的数据走引用，不经过模型（设计稿 §4.7）。

每次成功的 run_sql 登记成一个句柄 rK，保存完整结果，模型只看摘要。后面的 SQL 写 `{{rK.列名}}`
引用这一列的取值，由这里展开成字面量：数据不经过模型，不会抄错、抄漏。句柄只活在一次查询里。

展开的规矩（§4.5 第 2 条）：

- 引用只能单独写在 `IN ( )` 或 `NOT IN ( )` 的括号里。一个引用展开成一串取值，只有在这里意思
  不变；写在 `=`、SELECT、字符串里，或者和别的取值挤在一对括号里，都拒绝。位置按语法树认。
- 字面量由 sqlglot 按目标库的方言生成，不手拼。`_as_sql_literals` 那种只把单引号翻倍的写法，
  在 MySQL 上会让取值结尾的反斜杠吃掉收尾的引号，字面量就跑出去了。方言必须给、必须认得出，
  否则抛 `ValueError`：sqlglot 的通用方言也只翻倍单引号，退回去就是同一个坑。
- 取值去重（保持首次出现的顺序）、去掉 NULL。数字写成数字，字符串、日期时间（ISO 格式）、UUID
  写成字符串，布尔值写成 TRUE / FALSE（SQLite 3.23 起就是 1 / 0，Postgres 对得上 boolean 列）。
- 不全就拒，从不静默截断：句柄被截断、是空的、取值超过上限、有写不成字面量的取值，都抛
  `HandleError`。流水线的回填当年截成前 50 个，下一步照抄，其余的取值就静默丢了。

`HandleError` 的说明是写给模型的，PR4 原样交还模型（is_error）。这个模块还没有调用点；
流水线的回填也不用它（§11 第 7 条）。
"""
from __future__ import annotations

import datetime
import math
import re
import uuid
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

import sqlglot
from sqlglot import exp
from sqlglot.errors import ErrorLevel

from ai_sql_agent.auth.sql_analysis import _KNOWN_DIALECTS, _sqlglot_dialect
from ai_sql_agent.execution.objects import MCPExecutionResult

HANDLE_MAX_VALUES = 1000
"""一个引用最多展开成多少个取值：`LoopBudget.handle_max_values` 的默认值，流水线回填上限的 20 倍。"""

_REFERENCE = re.compile(r"\{\{\s*([rR]\d+)\s*\.\s*([^{}\s][^{}\n]*?)\s*\}\}")
"""`{{r2.po_no}}`：句柄号、列名。花括号里可以有空白，列名可以带引号（见 `_column_name`）。"""

_ATTEMPT = re.compile(r"\{\{\s*[rR]\d+")
"""看上去要写引用的地方；不是一个完整的 `_REFERENCE`（`{{r1}}`、`{{r1.po_no}`）就算写错了。"""

_EMPTY_HINT = "用 IN 的话，这个条件一行也筛不出来，答案就是没有；用 NOT IN 的话，这个条件等于不筛选。"


class HandleError(Exception):
    """
    句柄用得不对，或者数据撑不起这种用法。

    `str(error)` 是写给模型的中文说明，原样交还；`code` 是给轨迹和测试看的类别。
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, eq=False)
class ResultHandle:
    """一次成功的 run_sql（§4.1）。按身份比较：同一条 SQL 只登记一次，句柄可以放进集合。"""

    id: str
    """r1、r2……按登记顺序编号。"""
    database: str
    sql: str
    """展开句柄之后、实际执行的 SQL。"""
    purpose: str
    """模型写的一句话：这条查什么。"""
    result: MCPExecutionResult
    """完整结果（最多 max_rows 行），不是给模型看的那 20 行。"""
    depends_on: tuple[str, ...] = ()
    """这条 SQL 引用了哪些句柄，按首次出现的顺序。"""
    turn: int = 0


@dataclass(frozen=True)
class Expansion:
    """`HandleTable.expand` 的结果。"""

    sql: str
    """展开后的 SQL；没有引用时就是原文。"""
    depends_on: tuple[str, ...] = ()
    """引用了哪些句柄，按首次出现的顺序。"""
    counts: Mapping[str, int] = field(default_factory=dict)
    """每个引用展开成了几个取值，如 `{"r1.po_no": 137}`（轨迹里的 `expanded`，附录 A）。"""


class HandleTable:
    """一次查询的句柄表：登记、按 SQL 去重、按 id 取、展开引用、算交付的依赖闭包。"""

    def __init__(self) -> None:
        self._handles: dict[str, ResultHandle] = {}
        self._by_sql: dict[tuple[str, str], ResultHandle] = {}

    def __len__(self) -> int:
        return len(self._handles)

    def __iter__(self) -> Iterator[ResultHandle]:
        return iter(list(self._handles.values()))

    def get(self, handle_id: str) -> ResultHandle:
        handle = self._handles.get(str(handle_id).strip().lower())
        if handle is None:
            existing = "、".join(self._handles) or "还没有，先用 run_sql 查出结果"
            raise HandleError("unknown_handle", f"没有 {handle_id} 这个句柄。现有的句柄：{existing}。")
        return handle

    def find(self, database: str, sql: str, *, dialect: str) -> ResultHandle | None:
        """
        去重：这个库里跑过同一条 SQL（`normalize_sql` 后相同），返回原来的句柄，否则 None。

        传展开后的 SQL；`dialect` 是这个库的方言，和登记时一样，认不出就抛 `ValueError`。
        命中算不算 run_sql 的次数，由循环决定。
        """
        return self._by_sql.get((database, normalize_sql(sql, dialect=dialect)))

    def register(
        self,
        result: MCPExecutionResult,
        *,
        dialect: str,
        purpose: str = "",
        depends_on: Sequence[str] = (),
        turn: int = 0,
    ) -> ResultHandle:
        """
        把一次成功的执行登记成下一个 rK；库和 SQL 取自执行结果，`dialect` 是这个库的方言。

        同一条 SQL 登记过就返回原来的句柄，不另起编号。`depends_on` 取 `Expansion.depends_on`，
        只能指向已经登记的句柄，所以依赖不会成环。方言认不出、结果失败都抛 `ValueError`。
        """
        if not result.success:
            raise ValueError("只能登记成功的执行结果")
        key = (result.database, normalize_sql(result.sql, dialect=dialect))
        if key in self._by_sql:
            return self._by_sql[key]
        unknown = [handle_id for handle_id in depends_on if handle_id not in self._handles]
        if unknown:
            raise ValueError(f"depends_on 引用了没登记的句柄：{unknown}")
        handle = ResultHandle(
            id=f"r{len(self._handles) + 1}",
            database=result.database,
            sql=result.sql,
            purpose=purpose,
            result=result,
            depends_on=tuple(dict.fromkeys(depends_on)),
            turn=turn,
        )
        self._handles[handle.id] = handle
        self._by_sql[key] = handle
        return handle

    def expand(self, sql: str, *, dialect: str, max_values: int = HANDLE_MAX_VALUES) -> Expansion:
        """
        把 SQL 里的 `{{rK.列名}}` 展开成字面量。`dialect` 是这条 SQL 要在哪个库上跑的方言。

        有一处不对就抛 `HandleError`，整条都不展开。方言认不出抛 `ValueError`（调用方或配置的错，
        不交还模型），没有引用的 SQL 也一样查。
        """
        read = _known_dialect(dialect)
        references = list(_REFERENCE.finditer(sql))
        well_formed = {match.start() for match in references}
        for attempt in _ATTEMPT.finditer(sql):
            if attempt.start() not in well_formed:
                raise HandleError(
                    "bad_reference",
                    f"句柄引用写错了：{_snippet(sql, attempt.start())}。"
                    "要写成 {{rK.列名}}，例如 {{r1.po_no}}。",
                )
        if not references:
            return Expansion(sql)
        _check_positions(sql, references, read)

        pieces: list[str] = []
        depends_on: dict[str, None] = {}
        rendered: dict[str, list[str]] = {}
        end = 0
        for match in references:
            reference = match.group(0)
            handle = self.get(match.group(1))
            _check_complete(handle, reference)
            column = _resolve_column(handle, _column_name(match.group(2)), reference)
            key = f"{handle.id}.{column}"
            if key not in rendered:
                rendered[key] = _literals(handle, column, reference, read, max_values)
            pieces += [sql[end : match.start()], ", ".join(rendered[key])]
            end = match.end()
            depends_on.setdefault(handle.id, None)
        pieces.append(sql[end:])
        counts = {key: len(literals) for key, literals in rendered.items()}
        return Expansion("".join(pieces), tuple(depends_on), counts)

    def closure(self, handle_ids: Sequence[str]) -> list[ResultHandle]:
        """
        submit 列出的句柄（最后一个是答案）加上它们递归引用的句柄，就是要交付的步骤。

        依赖排在引用它的句柄前面；模型列出的顺序尽量保留，没列出的依赖按执行的先后；答案在最后。
        答案被另一个要交付的句柄引用时拒绝：那样它只是中间步骤。
        """
        if not handle_ids:
            raise HandleError(
                "empty_submit", 'submit 没有列出句柄。把要交付的句柄列出来，答案放在最后，例如 ["r2"]。'
            )
        listed = [self.get(handle_id) for handle_id in handle_ids]
        answer = listed[-1]
        delivered: dict[str, ResultHandle] = {}

        def visit(handle: ResultHandle) -> None:
            if handle.id in delivered:
                return
            for dependency in sorted(handle.depends_on, key=lambda handle_id: int(handle_id[1:])):
                visit(self._handles[dependency])
            delivered[handle.id] = handle

        for handle in listed[:-1]:
            if handle.id != answer.id:
                visit(handle)
        if answer.id in delivered:
            users = "、".join(handle.id for handle in delivered.values() if answer.id in handle.depends_on)
            raise HandleError(
                "answer_is_dependency",
                f"{answer.id} 排在最后，会被当成答案，但要交付的 {users} 引用了它，它就成了中间步骤。"
                f"如果 {users} 才是答案，把它放到最后；如果答案是 {answer.id}，就别交付 {users}。",
            )
        visit(answer)
        return list(delivered.values())


def normalize_sql(sql: str, *, dialect: str) -> str:
    """
    去重用的规范文本：只会把同一条 SQL 认成一样，拿不准就当成两条（顶多多跑一次）。

    - 没有注释的：sqlglot 按同一方言解析再生成，空白和关键字大小写不算差别。标识符和字符串原样保留，
      生成时碰到不支持的写法就报错、走退路，不会把两条不同的 SQL 生成成同一段文本。
    - 带注释的：原样比较（只去掉首尾空白），注释算差别。MySQL 会执行 `/*! … */` 里的内容，而 sqlglot
      重新生成时会挪动注释、把 `--` 改写成 `/* */`，函数参数和 IN 列表里的注释还会直接丢掉
      （`COUNT(/*! DISTINCT */ po_no)` 生成成 `COUNT(po_no)`），哪样都可能把两条不同的查询当成一条。
    - 解析不了的：退回到压缩空白（这种 SQL 过不了执行器的授权关卡，跑不出句柄）。

    方言认不出抛 `ValueError`。
    """
    read = _known_dialect(dialect)
    text = sql.strip()
    try:
        if any(token.comments for token in sqlglot.tokenize(text, read=read)):
            return text
        normalized = ";\n".join(
            # 走到这里的没有注释（带注释的上面已经原样返回）；comments=True 防的是以后改了上面，这一步又把注释删掉
            statement.sql(dialect=read, comments=True, unsupported_level=ErrorLevel.RAISE)
            for statement in sqlglot.parse(text, read=read)
            if statement is not None
        )
    except Exception:  # noqa: BLE001 - 解析器不认识的写法五花八门，一律走退路
        normalized = ""
    return normalized or " ".join(text.split())


def _known_dialect(dialect: str) -> str:
    """目标库方言 → sqlglot 的方言名；认不出就抛 `ValueError`，不退回 sqlglot 的通用方言。"""
    read = _sqlglot_dialect(dialect)
    if read is None:
        known = "、".join(sorted(_KNOWN_DIALECTS))
        raise ValueError(f"认不出数据库方言 {dialect!r}：结果句柄要按目标库的方言生成字面量，只认 {known}")
    return read


def _check_positions(sql: str, references: list[re.Match[str]], read: str) -> None:
    """
    每个引用都要单独占着一个 `IN ( )` 的括号（NOT IN 也一样）。

    把引用换成一个 SQL 里没有的标识符再解析：它得是 In 节点括号里唯一的那一项，不带表名、不带引号。
    写在字符串或注释里的换完还在字符串或注释里，成不了列，所以骗不过去。
    """
    marker = "__handle_ref_"
    while marker in sql:
        marker += "_"
    probe: list[str] = []
    end = 0
    for index, match in enumerate(references):
        probe += [sql[end : match.start()], f"{marker}{index}"]
        end = match.end()
    probe.append(sql[end:])
    try:
        statements = sqlglot.parse("".join(probe), read=read)
    except Exception as exc:  # noqa: BLE001 - 解析器不认识的写法：没法确认位置，就拒绝
        errors = getattr(exc, "errors", None)
        detail = errors[0].get("description") if errors else str(exc).splitlines()[0] if str(exc) else ""
        raise HandleError(
            "unparsable_sql", f"这条 SQL 解析不了，没法确认句柄引用的位置：{detail or type(exc).__name__}"
        ) from None

    placed: set[int] = set()
    for statement in statements:
        for column in statement.find_all(exp.Column) if statement is not None else ():
            name = column.this
            if column.table or not isinstance(name, exp.Identifier) or name.quoted:
                continue
            suffix = name.name[len(marker) :] if name.name.startswith(marker) else ""
            in_list = column.parent.expressions if isinstance(column.parent, exp.In) else []
            if suffix.isdigit() and len(in_list) == 1 and in_list[0] is column:
                placed.add(int(suffix))
    for index, match in enumerate(references):
        if index not in placed:
            reference = match.group(0)
            raise HandleError(
                "bad_position",
                f"{reference} 只能单独写在 IN ( ) 或 NOT IN ( ) 的括号里，例如 WHERE "
                f"{_column_name(match.group(2))} IN ({reference})。不能写在 =、SELECT 或字符串里，"
                "同一对括号里也不能再放别的取值。",
            )


def _check_complete(handle: ResultHandle, reference: str) -> None:
    """结果不全、或者是空的，都不能展开。"""
    result = handle.result
    fetched = len(result.rows)
    if result.truncated or result.row_count > fetched:
        why = (
            f"执行时被截断，只取回了 {fetched} 行"
            if result.truncated
            else f"只取回了 {fetched} 行（共 {result.row_count} 行）"
        )
        raise HandleError(
            "truncated_handle",
            f"{reference} 不能展开：{handle.id} 的结果不全（{why}），展开后其余的取值会被漏掉。"
            f"先缩小 {handle.id}：加过滤条件，或者只查要引用的那一列并去重（SELECT DISTINCT），再引用。",
        )
    if not fetched:
        raise HandleError("empty_handle", f"{reference} 不能展开：{handle.id} 是空的（0 行）。{_EMPTY_HINT}")


def _column_name(raw: str) -> str:
    """引用里写的列名；两边的 `"…"`、`` `…` ``、`[…]` 引号去掉。"""
    name = raw.strip()
    if len(name) >= 2 and (name[0], name[-1]) in {('"', '"'), ("`", "`"), ("[", "]")}:
        return name[1:-1]
    return name


def _resolve_column(handle: ResultHandle, name: str, reference: str) -> str:
    """先精确匹配，再不区分大小写匹配；两步都要求唯一，同名的列分不清就拒绝。"""
    columns = list(handle.result.columns)
    folded = name.casefold()
    for candidates in ([c for c in columns if c == name], [c for c in columns if c.casefold() == folded]):
        if len(candidates) == 1:
            return candidates[0]
        if candidates:
            raise HandleError(
                "ambiguous_column",
                f"{reference} 分不清是哪一列：{handle.id} 里有 {len(candidates)} 列都叫这个名字"
                f"（{'、'.join(candidates)}）。在 {handle.id} 那一步的 SQL 里给它们起不同的别名再引用。",
            )
    raise HandleError(
        "unknown_column", f"{handle.id} 里没有 {name} 这一列。{handle.id} 的列：{'、'.join(columns) or '（没有）'}。"
    )


def _literals(handle: ResultHandle, column: str, reference: str, read: str, max_values: int) -> list[str]:
    """这一列去掉 NULL、去重（保持首次出现的顺序）之后的字面量。"""
    keys: dict[tuple[str, Any], None] = {}
    for row in handle.result.rows:
        value = row.get(column)
        if value is not None:
            keys.setdefault(_value_key(value, reference, handle.id), None)
    if not keys:
        raise HandleError("empty_handle", f"{reference} 不能展开：这一列的取值全是 NULL。{_EMPTY_HINT}")
    if len(keys) > max_values:
        raise HandleError(
            "too_many_values",
            f"{reference} 去重后有 {len(keys)} 个取值，超过上限 {max_values}，不能展开。"
            f"先缩小 {handle.id} 的结果（加过滤条件），或者换一个取值更少的列。",
        )
    return [_render(kind, value, read) for kind, value in keys]


def _value_key(value: Any, reference: str, handle_id: str) -> tuple[str, Any]:
    """
    取值 → 去重用的键 `(种类, 值)`，种类决定写成哪种字面量。

    数字按数值去重（1 和 1.0 算一个，同 SQL 的比较）；其余按要写出的文本去重。
    """
    if isinstance(value, bool):
        return ("bool", value)
    if isinstance(value, int):
        return ("num", value)
    if isinstance(value, float) and math.isfinite(value) or isinstance(value, Decimal) and value.is_finite():
        return ("num", value)
    if isinstance(value, datetime.datetime):
        text = value.isoformat(sep=" ")
    elif isinstance(value, (datetime.date, datetime.time)):
        text = value.isoformat()
    elif isinstance(value, uuid.UUID):
        text = str(value)
    elif isinstance(value, str):
        text = value
    else:
        what = f"取值 {value}" if isinstance(value, (float, Decimal)) else f"{type(value).__name__} 类型的取值"
        raise HandleError(
            "unsupported_value",
            f"{reference} 里有 {what}，写不成 SQL 字面量。换一列引用，或者在 {handle_id} 那一步的 SQL 里"
            "先把它转成文本或数字。",
        )
    if "\x00" in text:
        raise HandleError("unsupported_value", f"{reference} 里有带 NUL 字符（\\x00）的取值，写不成 SQL 字面量。")
    return ("str", text)


def _render(kind: str, value: Any, read: str) -> str:
    if kind == "bool":
        node: exp.Expression = exp.Boolean(this=value)
    elif kind == "num":
        node = exp.Literal.number(value)
    else:
        node = exp.Literal.string(value)
    return node.sql(dialect=read)


def _snippet(sql: str, start: int) -> str:
    line = sql[start:].split("\n", 1)[0]
    close = line.find("}}")
    return line[: close + 2] if close >= 0 else line[:40]
