"""
工具循环的三个工具：search_schema、run_sql、submit（设计稿 §4.4、§4.5）。

一次查询一个 `LoopTools`：句柄表、看过的表和列、执行过的 SQL 都记在它身上，随这次查询结束。
流水线对象（`Text2SQLPipeline`）在多次查询之间共用，这里只读它的配置和检查函数，不往上面写状态。

run_sql 的执行前检查按 §4.5 的顺序：预算 → 句柄展开 → 去重 → 单库和表 → 看过的表 → 自比较 →
权限 → 执行 → 失败时压短报错。单库、自比较、权限和执行调的是流水线里拆出来的同一组函数
（`_foreign_tables`、`_self_comparison_error`、`_execute_with_access_check`），执行器里的授权
关卡和只读校验照旧兜底。检查不过的不执行、不算 run_sql 次数，报错原样交还模型（is_error）。

submit 算完依赖闭包，先过交付前检查（§4.6：截断、空结果探查、没要求的聚合、扇出探查，见
`delivery_checks`）才接受：每项检查对同一条 SQL 只退回一次，模型原样再交就接受、发现记下；收尾轮不退回。
"""
from __future__ import annotations

import copy
import difflib
import json
import math
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

import sqlglot
from sqlglot import exp

from ai_sql_agent.auth import extract_referenced_tables
from ai_sql_agent.auth.identifiers import bind_dialect
from ai_sql_agent.auth.objects import IntersectionPolicy
from ai_sql_agent.auth.sql_analysis import _sqlglot_dialect
from ai_sql_agent.core import get_logger, get_settings, stage
from ai_sql_agent.core.run_context import sql_kind
from ai_sql_agent.core.tool_calls import ToolCall, ToolSpec
from ai_sql_agent.repair.log_parser import ExecutionLogParser
from ai_sql_agent.retrieval.objects import SchemaGraph

from .delivery_checks import DeliveryChecks, DeliveryFinding
from .result_handles import HANDLE_MAX_BYTES, HANDLE_MAX_VALUES, HandleError, HandleTable, ResultHandle
from .token_budget import columns_in_prompt

_logger = get_logger("pipeline.loop")

SEARCH_SCHEMA = "search_schema"
RUN_SQL = "run_sql"
SUBMIT = "submit"
TOOL_NAMES = (SEARCH_SCHEMA, RUN_SQL, SUBMIT)

SEARCH_MAX_TABLES = 6
"""search_schema 一次最多给几张新表（§4.4）。"""
SEARCH_MAX_COLUMNS = 25
"""每张表最多给几个字段。"""
SEARCH_MAX_CHARS = 6000
"""一次 search_schema 的结构文本上限，约 6000 字。"""
SEARCH_MAX_KEYWORDS = 8
"""search_schema 交给三层检索的关键词上限：每个关键词在三层各跑一遍 BM25 和向量召回。"""

_CELL_CHARS = 200
"""观察里单个取值最多给几个字：宽文本列不能一格就占满一条观察。"""
_ERROR_CHARS = 400
"""执行报错交还模型时最多几个字。"""
_ARG_CHARS = 2000
"""轨迹里记参数时，单个字符串参数最多几个字。"""

_KEYWORD_SPLIT = re.compile(r"[\s,，、;；:：。．.!！?？()（）\[\]【】{}<>《》\"'“”‘’`/\\|=+*&^%$#@~]+")
_PG_MISSING_COLUMN = re.compile(r'column\s+"?([\w.]+)"?\s+does not exist', re.IGNORECASE)
_PG_MISSING_TABLE = re.compile(r'relation\s+"?([\w.]+)"?\s+does not exist', re.IGNORECASE)


@dataclass(frozen=True)
class LoopBudget:
    """
    一次查询里循环能花多少（设计稿 §4.1，默认值按 §11 第 4 项）。

    API 服务按 `AI_SQL_LOOP_MAX_TURNS` / `AI_SQL_LOOP_MAX_SQL_RUNS` / `AI_SQL_LOOP_WALL_CLOCK_S`
    填前三项、按 `AI_SQL_HANDLE_MAX_BYTES` 填 `handle_max_bytes`（`from_settings`），其余用默认值。
    """

    max_turns: int = 6
    """循环里的模型调用，第 max_turns 次是收尾轮；不含预取的抽词和交付后的语义自检。"""
    max_sql_runs: int = 8
    """run_sql 实际执行的次数（执行器真跑了才算，失败的也算）；去重命中、检查没过、被权限拒掉的不算。"""
    max_schema_searches: int = 3
    max_calls_per_turn: int = 3
    """一轮里模型发起的工具调用，多出的不执行、回 is_error。"""
    max_probe_runs: int = 8
    """交付前检查自己跑的 COUNT 探查，整次查询合计；用完就不再探查（见 `delivery_checks`）。"""
    wall_clock_s: float = 60.0
    """循环部分的墙钟上限：保护服务自己，不替调用方计时（契约 §5.3）。"""
    reserve_s: float = 10.0
    """剩余时间不到这个数，就进入收尾轮。剩余时间取墙钟和 run 的 deadline 里更早的那个。"""
    observation_rows: int = 20
    """观察里给模型看的行数。"""
    observation_chars: int = 4000
    """一条观察的字数上限，宽表也不会撑爆上下文。"""
    handle_max_values: int = HANDLE_MAX_VALUES
    """一个句柄引用最多展开成多少个字面量。"""
    handle_max_bytes: int = HANDLE_MAX_BYTES
    """展开后整条 SQL 最多多少字节（UTF-8），和流水线的回填共用 `AI_SQL_HANDLE_MAX_BYTES`。"""

    @classmethod
    def from_settings(cls, settings: Any = None) -> "LoopBudget":
        settings = settings or get_settings()
        return cls(
            max_turns=int(settings.loop_max_turns),
            max_sql_runs=int(settings.loop_max_sql_runs),
            wall_clock_s=float(settings.loop_wall_clock_s),
            handle_max_bytes=int(settings.handle_max_bytes),
        )


@dataclass
class ToolResult:
    """一次工具调用的结果（§4.1）。"""

    content: str
    """给模型的文本。"""
    is_error: bool = False
    refusal: str = ""
    """交付前检查退回时填检查名（`delivery_checks.CHECK_NAMES`）；几项一起退回时用逗号连起来。"""
    record: Dict[str, Any] = field(default_factory=dict)
    """进轨迹（附录 A）。"""


def tool_specs(databases: Sequence[str]) -> Tuple[ToolSpec, ToolSpec, ToolSpec]:
    """
    三个工具的定义。`database` 的枚举列出全部库，不按用户裁剪（§4.8）：tools 和 system 一起落在
    缓存前缀里；没有权限的库由执行前检查和执行器拒掉，search_schema 也检索不到。
    """
    names = list(databases)
    search = ToolSpec(
        name=SEARCH_SCHEMA,
        description=(
            "按业务说法检索表结构：表、字段、样例值、取值范围、关联键。"
            "已经给过的结构够用时不用调；已经给过的表只列表名。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "要找的业务说法，例如「供应商准时率」「采购单的入库数量」，1–200 字。",
                },
                "database": {
                    "type": "string",
                    "enum": names,
                    "description": "只在这个库里找；不填就在全部有权限的库里找。",
                },
            },
            "required": ["query"],
        },
    )
    run_sql = ToolSpec(
        name=RUN_SQL,
        description=(
            "在一个库上执行一条只读 SELECT，返回句柄号、行数、列和前 20 行。"
            "后面的 SQL 可以写 {{rK.列名}} 引用这次的结果（只能放在 IN ( ) 里），由系统展开成取值。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "database": {"type": "string", "enum": names, "description": "这条 SQL 在哪个库上跑。"},
                "sql": {
                    "type": "string",
                    "description": "一条 SELECT，只用这个库的表。要用之前的结果时写 {{rK.列名}}，只能放在 IN ( ) 里。",
                },
                "purpose": {"type": "string", "description": "一句话：这条查什么。"},
                "final": {
                    "type": "boolean",
                    "description": "这一条的结果就是答案时设为 true：执行成功就直接交付，省一轮。",
                },
            },
            "required": ["database", "sql", "purpose"],
        },
    )
    submit = ToolSpec(
        name=SUBMIT,
        description="交付答案：列出要交付的句柄，最后一个是答案；它引用的句柄会自动带上。",
        parameters={
            "type": "object",
            "properties": {
                "handles": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": '句柄号，最后一个是答案，例如 ["r2"]。',
                },
                "note": {"type": "string", "description": "可选：口径说明，只进日志。"},
            },
            "required": ["handles"],
        },
    )
    return search, run_sql, submit


@dataclass(frozen=True)
class _OnlyDatabase:
    """
    search_schema 指定了 `database` 时的检索范围：只放行这一个库。

    只拿来和调用方原有的权限取交集（`IntersectionPolicy`），所以只会收窄、不会放宽：调用方没有
    权限的库，指定了也检索不到。不是授权判据，执行器的授权关卡不看它。
    """

    database: str

    def allows_table(self, database: str, table: str) -> bool:
        return database == self.database

    def allows_column(self, database: str, table: str, column: str) -> bool:
        return database == self.database

    def restricts_columns(self, database: str, table: str) -> bool:
        return False

    def is_unrestricted(self) -> bool:
        return False

    def row_predicate(self, database: str, table: str) -> Optional[str]:
        return None


def scoped_access(access: Any, database: str) -> IntersectionPolicy:
    """调用方的权限收窄到一个库：两者的交集。"""
    return IntersectionPolicy(service=_OnlyDatabase(database), user=access)


def tables_in_text(text: str) -> Dict[str, Set[str]]:
    """
    结构文本里出现的表（小写），按库分组。格式同 `SchemaGraph.to_prompt_context`；
    和 `columns_in_prompt` 一样，没有换行收尾的最后一行可能被截断，不算。
    """
    found: Dict[str, Set[str]] = {}
    lines = text.split("\n")
    if text and not text.endswith("\n"):
        lines = lines[:-1]
    database = ""
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("数据库："):
            database = stripped[len("数据库："):].strip()
        elif stripped.startswith("表名：") and database:
            table = stripped[len("表名："):].strip()
            if table:
                found.setdefault(database, set()).add(table.lower())
    return found


class LoopTools:
    """一次查询的三个工具和它们的状态。"""

    def __init__(
        self,
        pipeline,
        *,
        budget: LoopBudget,
        access: Any,
        prepared: Any,
        query: str,
        time_left: Optional[Callable[[], float]] = None,
    ):
        self.pipeline = pipeline
        self.budget = budget
        self.access = access
        self.time_left: Callable[[], float] = time_left or (lambda: math.inf)
        """循环剩余的秒数（墙钟和 run 的 deadline 里更早的那个）；交付前检查据此决定还探不探。"""
        self.handles = HandleTable()
        self.sql_runs = 0
        self.schema_searches = 0
        self.delivered: List[ResultHandle] = []
        self.flagged: List[DeliveryFinding] = []
        """接受交付时，交付前检查记在答案步骤上的发现（退回过、模型原样再交的，或者收尾轮查出来的）。"""
        self.finishing = False
        """收尾轮：循环在进收尾轮之前置上，交付前检查只记发现、不退回。"""
        self.checks = DeliveryChecks(self, query=query)
        self.shown_columns: Set[str] = set(columns_in_prompt(prepared.schema_context or ""))
        """预取和 search_schema 给模型看过的列，形如 `db.table.column`（算字段召回用）。"""
        self.executed: List[Dict[str, str]] = []
        """
        真执行过、或者被权限拒掉的 SQL，按执行顺序，进审计（§5.4）：run_sql 的是
        `{"database", "sql", "handle"}`（失败、被拒的没有 handle），交付前检查的探查是
        `{"database", "sql", "kind": "probe"}`。
        """
        self.denied_tables: List[str] = []
        self.last_database = ""
        """最后一次 run_sql 的库；没交付时那个失败步骤记在这里（artifact 要求库名合法）。"""
        self._prefetch_text = prepared.schema_context or ""
        self._seen: Dict[str, Set[str]] = {}
        self._graphs: Dict[str, SchemaGraph] = {}
        seen = tables_in_text(self._prefetch_text)
        graphs = getattr(prepared.retrieval_result, "schema_graphs", {}) or {}
        for database, tables in seen.items():
            self._remember(database, tables, graphs.get(database))

    # ------------------------------------------------------------------
    # 分发
    # ------------------------------------------------------------------

    def call(self, tool_call: ToolCall, *, turn: int) -> ToolResult:
        """执行一次工具调用；结果的 `record` 是这一条轨迹（附录 A）。"""
        started = time.perf_counter()
        if tool_call.parse_error:
            result = _error(
                f"参数解析不了：{tool_call.parse_error}。照工具定义写成一个 JSON 对象再调。",
                outcome="bad_arguments",
            )
        elif tool_call.name == SEARCH_SCHEMA:
            result = self.search_schema(tool_call.arguments, turn=turn)
        elif tool_call.name == RUN_SQL:
            result = self.run_sql(tool_call.arguments, turn=turn)
        elif tool_call.name == SUBMIT:
            result = self.submit(tool_call.arguments, turn=turn)
        else:
            result = _error(
                f"没有 {tool_call.name} 这个工具，只有 search_schema、run_sql、submit。",
                outcome="unknown_tool",
            )
        result.record = {
            "turn": turn,
            "call_id": tool_call.id,
            "tool": tool_call.name,
            "args": _clip_args(tool_call.arguments),
            **result.record,
            "is_error": result.is_error,
            "duration_ms": round((time.perf_counter() - started) * 1000, 2),
        }
        return result

    def has_handles(self) -> bool:
        return len(self.handles) > 0

    def handle_summary(self) -> str:
        """收尾轮给模型看的已有句柄，一行一个。"""
        return "\n".join(
            f"- {handle.id}（{handle.database}，{handle.result.row_count} 行"
            f"{'，被截断' if handle.result.truncated else ''}）：{handle.purpose or '没写用途'}"
            for handle in self.handles
        )

    # ------------------------------------------------------------------
    # search_schema
    # ------------------------------------------------------------------

    def search_schema(self, arguments: Mapping[str, Any], *, turn: int) -> ToolResult:
        query = arguments.get("query")
        database = arguments.get("database") or ""
        if not isinstance(query, str) or not query.strip():
            return _error("query 要写一句要找的业务说法（1–200 字）。", outcome="bad_arguments")
        query = query.strip()[:200]
        if not isinstance(database, str) or (database and database not in self.pipeline.dialects):
            return _error(
                f"没有 {database} 这个库。可用的库：{'、'.join(self.pipeline.dialects)}。",
                outcome="bad_arguments",
            )
        if self.schema_searches >= self.budget.max_schema_searches:
            return _error(
                f"search_schema 最多用 {self.budget.max_schema_searches} 次，已经用完了。"
                "用已经给过的结构写 SQL，或者先跑一条小查询看看数据。",
                outcome="budget",
            )
        self.schema_searches += 1
        keywords = self._keywords(query)
        access = scoped_access(self.access, database) if database else self.access
        fields: Dict[str, Any] = {"step": turn, "keywords": keywords}
        if database:
            fields["database"] = database
        # 内部 stage：不在 A2A 的 _STAGE_MAP 里，进度 sink 直接丢掉（§5.5）
        with stage("schema_search", _logger, **fields) as search_stage:
            retrieval = self.pipeline.schema_retrieval_service.retrieve(
                query=query, keywords=keywords, access=access
            )
            content, new_tables, repeated = self._render_search(retrieval)
            search_stage.set(new_tables=new_tables, repeated_tables=repeated, chars=len(content))
        return ToolResult(
            content,
            record={"outcome": "ok", "keywords": keywords, "new_tables": new_tables, "repeated_tables": repeated},
        )

    def _keywords(self, query: str) -> List[str]:
        """
        search_schema 的关键词：规则抽词（`SimpleKeywordExtractor`，不调模型）的短语命中，
        加上按空白和标点切开的片段，去重，最多 `SEARCH_MAX_KEYWORDS` 个。

        必须显式传：不传时三层检索会去调抽词模型（§4.4）。不用逐字切分：一句话切成单字和二元组
        有二十来个关键词，每个都要在三层各跑一遍召回，单字噪声还会进融合排序。BM25 自己会对
        每个关键词再分词，切成短语不丢召回。
        """
        rule = getattr(self.pipeline.keyword_extractor, "rule_extractor", None)
        phrases = [phrase for phrase in (rule.extract(query) if rule is not None else []) if phrase]
        pieces = [piece for piece in _KEYWORD_SPLIT.split(query) if len(piece) >= 2]
        keywords = list(dict.fromkeys(phrases + pieces))[:SEARCH_MAX_KEYWORDS]
        return keywords or [query]

    def _render_search(self, retrieval) -> Tuple[str, List[str], List[str]]:
        """检索结果 → 给模型的结构文本、新给的表、已经给过只列名的表（都是 `库.表`）。"""
        graphs = getattr(retrieval, "schema_graphs", {}) or {}
        trimmed: List[SchemaGraph] = []
        repeated: List[str] = []
        skipped = 0
        kept_total = 0
        for database, graph in graphs.items():
            tables = getattr(graph, "tables", None) or {}
            seen = self._seen.get(database, set())
            keep: List[str] = []
            for table_name in tables:
                if table_name.lower() in seen:
                    repeated.append(f"{database}.{table_name}")
                elif kept_total < SEARCH_MAX_TABLES:
                    keep.append(table_name)
                    kept_total += 1
                else:
                    skipped += 1
            if not keep:
                continue
            known = {name.lower() for name in keep} | seen
            trimmed.append(
                SchemaGraph(
                    database=database,
                    tables={name: tables[name] for name in keep},
                    columns={name: list((graph.columns or {}).get(name, []))[:SEARCH_MAX_COLUMNS] for name in keep},
                    relations=[
                        relation
                        for relation in (graph.relations or [])
                        if relation.source_table.lower() in known
                        and relation.target_table.lower() in known
                        and (relation.source_table in keep or relation.target_table in keep)
                    ],
                )
            )

        structure = _fit_structure(trimmed)
        parts: List[str] = []
        if structure:
            parts.append(structure)
        if skipped:
            parts.append(
                f"（另有 {skipped} 张表没列出：一次最多给 {SEARCH_MAX_TABLES} 张。"
                "需要的话把 query 写具体些再查。）"
            )
        if repeated:
            parts.append(f"已经给过的表（结构见前面，不再重复）：{'、'.join(repeated)}")
        notes = (getattr(retrieval, "cross_database_notes", "") or "").strip()
        if notes and structure and notes not in self._prefetch_text:
            parts.append(notes)
        if not parts:
            parts.append("没检索到相关的表。换个说法再查，或者用已经给过的结构。")

        # 记下模型实际看到的表和列：截掉的部分不算
        shown = tables_in_text(structure + "\n") if structure else {}
        new_tables: List[str] = []
        by_database = {graph.database: graph for graph in trimmed}
        for database, tables in shown.items():
            self._remember(database, tables, by_database.get(database))
            new_tables.extend(f"{database}.{table}" for table in sorted(tables))
        if structure:
            self.shown_columns.update(columns_in_prompt(structure + "\n"))
        return "\n\n".join(parts), new_tables, repeated

    def _remember(self, database: str, tables: Iterable[str], graph: Optional[SchemaGraph]) -> None:
        """记下看过的表（小写），并把它们的结构并进这个库的结构图（交付时生成 local_schema）。"""
        tables = {table.lower() for table in tables}
        self._seen.setdefault(database, set()).update(tables)
        if graph is None:
            return
        merged = self._graphs.setdefault(
            database, SchemaGraph(database=database, tables={}, columns={}, relations=[])
        )
        for name, table in (getattr(graph, "tables", None) or {}).items():
            if name.lower() not in tables:
                continue
            merged.tables.setdefault(name, table)
            columns = merged.columns.setdefault(name, [])
            present = {column.column_name for column in columns}
            columns.extend(
                column for column in (graph.columns or {}).get(name, []) if column.column_name not in present
            )
        for relation in graph.relations or []:
            if relation not in merged.relations:
                merged.relations.append(relation)

    def schema_graph(self, database: str) -> Optional[SchemaGraph]:
        """这个库里看过的表的结构（预取加 search_schema 的，并在一起）；一张都没看过是 None。"""
        return self._graphs.get(database)

    def local_schema(self, handle: ResultHandle) -> str:
        """交付步骤的 `local_schema`：这个库里看过的表的结构，只取这条 SQL 用到的表（§5.2）。"""
        graph = self._graphs.get(handle.database)
        if graph is None:
            return ""
        used = extract_referenced_tables(handle.sql)
        names = [name for name in graph.tables if name.lower() in used] or list(graph.tables)
        return SchemaGraph(
            database=graph.database,
            tables={name: graph.tables[name] for name in names},
            columns={name: list(graph.columns.get(name, [])) for name in names},
            relations=[
                relation
                for relation in graph.relations
                if relation.source_table in names and relation.target_table in names
            ],
        ).to_prompt_context(compact=True)

    # ------------------------------------------------------------------
    # run_sql
    # ------------------------------------------------------------------

    def run_sql(self, arguments: Mapping[str, Any], *, turn: int) -> ToolResult:
        database = arguments.get("database")
        sql = arguments.get("sql")
        purpose = arguments.get("purpose")
        purpose = purpose.strip()[:200] if isinstance(purpose, str) else ""
        final = arguments.get("final") is True
        if not isinstance(database, str) or database not in self.pipeline.dialects:
            return _error(
                f"没有 {database} 这个库。可用的库：{'、'.join(self.pipeline.dialects)}。",
                outcome="bad_arguments",
            )
        if not isinstance(sql, str) or not sql.strip():
            return _error("sql 要写一条 SELECT。", outcome="bad_arguments")
        record: Dict[str, Any] = {"database": database}

        # 1. 预算（每轮调用数由循环管）
        if self.sql_runs >= self.budget.max_sql_runs:
            return _error(
                f"run_sql 最多执行 {self.budget.max_sql_runs} 次，已经用完了。用已有的句柄 submit 交付。",
                outcome="budget",
                **record,
            )

        dialect = self.pipeline.dialects[database]
        # 2. 句柄展开。方言认不出（ValueError）是配置的错，不交还模型
        try:
            expansion = self.handles.expand(
                sql,
                dialect=dialect,
                max_values=self.budget.handle_max_values,
                max_bytes=self.budget.handle_max_bytes,
            )
        except HandleError as error:
            return _error(str(error), outcome="handle_error", code=error.code, **record)
        expanded = expansion.sql
        if expansion.depends_on:
            record.update(depends_on=list(expansion.depends_on), expanded=dict(expansion.counts))

        # 3. 去重：同一个库里跑过同一条（规范化后相同）就复用原句柄，不算次数
        existing = self.handles.find(database, expanded, dialect=dialect)
        if existing is not None:
            content = (
                f"这条和 {existing.id} 是同一条查询，没有重跑，直接用 {existing.id}。\n"
                + self._observation(existing)
            )
            record.update(outcome="dedup", handle=existing.id)
            return self._maybe_final(ToolResult(content, record=record), existing, final, turn=turn)

        # 4–5. 单库、表存在、看过的表
        problem = self._table_problem(database, expanded)
        if problem:
            return _error(problem, outcome="table_check", **record)

        # 6. 自比较：放在权限之前（§4.5），和流水线是同一句报错
        self_comparison = self.pipeline._self_comparison_error(expanded, dialect)
        if self_comparison:
            return _error(self_comparison, outcome="self_comparison", **record)

        # 7–8. 权限预判 → 执行，和流水线共用一个函数；tool.sql 事件带 kind=run_sql
        with stage("execution", _logger, step=turn, database=database) as execution_stage, sql_kind(RUN_SQL):
            result, denied = self.pipeline._execute_with_access_check(
                database=database,
                sql=expanded,
                access=self.access,
                dialect=dialect,
                execution_stage=execution_stage,
            )
        self.last_database = database
        if denied:
            # 被拒的 SQL 也进审计、被拒的名字进 denied_tables（同流水线）
            self.executed.append({"database": database, "sql": expanded})
            self.denied_tables.extend(name for name in denied if name not in self.denied_tables)
            return _error(
                f"{result.error}改写 SQL 也拿不到权限：换别的表，或者用已有的结果交付。",
                outcome="denied",
                denied=list(denied),
                **record,
            )
        self.sql_runs += 1
        if not result.success:
            self.executed.append({"database": database, "sql": result.sql or expanded})
            # 9. 失败：报错压短交还模型；不调修复模型，模型自己改写就是修复
            return _error(self._execution_error(database, expanded, result.error), outcome="error", **record)

        handle = self.handles.register(
            result, dialect=dialect, purpose=purpose, depends_on=expansion.depends_on, turn=turn
        )
        self.executed.append({"database": database, "sql": handle.sql, "handle": handle.id})
        record.update(
            outcome="ok", handle=handle.id, row_count=result.row_count, truncated=bool(result.truncated)
        )
        return self._maybe_final(ToolResult(self._observation(handle), record=record), handle, final, turn=turn)

    def _maybe_final(self, result: ToolResult, handle: ResultHandle, final: bool, *, turn: int) -> ToolResult:
        """`final=true`：执行成功就等于立刻 submit 这一个句柄（§4.4），同样要过交付前检查。"""
        if not final:
            return result
        submitted = self.submit({"handles": [handle.id]}, turn=turn)
        result.content = f"{result.content}\n\n{submitted.content}"
        result.is_error = submitted.is_error
        result.refusal = submitted.refusal
        result.record["final"] = True
        result.record["submit"] = submitted.record.get("outcome")
        for key in ("refusal", "delivered", "flagged", "probe"):
            if key in submitted.record:
                result.record[key] = submitted.record[key]
        return result

    def _table_problem(self, database: str, sql: str) -> str:
        """单库（§4.5 第 4 条）和看过的表（第 5 条）；没问题时是空串。"""
        available = {name.lower(): name for name in self.pipeline._tables_of(database)}
        if not available:
            # 这个库没有业务元数据：判不出来，交给执行器（同流水线的跨库检查）
            return ""
        # 解析出来的表名是小写的，元数据里的表名大小写按原样：比较时统一成小写
        foreign = [table for table in self.pipeline._foreign_tables(database, sql) if table not in available]
        if foreign:
            owners = {
                name.lower(): owner
                for name, owner in self.pipeline._table_owner().items()
                if self._visible(owner, name)
            }
            elsewhere = [table for table in foreign if table in owners and owners[table] != database]
            if elsewhere:
                where = "、".join(f"{table} 在 {owners[table]}" for table in elsewhere)
                return (
                    f"每条 SQL 只能查一个库：{where}，不在 {database}。"
                    "先在那个库查出要用的列，再在这里写 {{rK.列名}} 引用（只能放在 IN ( ) 里），"
                    "不要跨库 JOIN 或子查询。"
                )
            return self._unknown_tables(database, foreign)
        unseen = [
            table
            for table in sorted(extract_referenced_tables(sql))
            if table in available and table not in self._seen.get(database, set())
        ]
        if unseen:
            visible = [table for table in unseen if self._visible(database, available[table])]
            if len(visible) < len(unseen):
                return self._unknown_tables(database, [table for table in unseen if table not in visible])
            return (
                f"{'、'.join(unseen)} 的结构还没看过：先用 search_schema 查一下"
                f"（database 填 {database}），确认字段再写 SQL。"
            )
        return ""

    def _unknown_tables(self, database: str, tables: Sequence[str]) -> str:
        """表名写错，或者没有权限（不区分，不透露无权的表存不存在）；给最多 3 个看得见的候选。"""
        visible = [name for name in self.pipeline._tables_of(database) if self._visible(database, name)]
        lines = [f"{database} 里没有 {'、'.join(tables)} 这张表（或者你没有它的权限）。"]
        for table in tables:
            close = difflib.get_close_matches(table, [name.lower() for name in visible], n=3, cutoff=0.5)
            if close:
                lines.append(f"{table} 可能是：{'、'.join(close)}。")
        lines.append("不确定的话用 search_schema 查一下。")
        return "".join(lines)

    def _visible(self, database: str, table: str) -> bool:
        if database not in self.pipeline.dialects:
            return False
        return bool(
            bind_dialect(self.access, self.pipeline._dialect_name(database)).allows_table(database, table)
        )

    def _execution_error(self, database: str, sql: str, error: Optional[str]) -> str:
        """执行报错经 `ExecutionLogParser` 归类、压短；字段名、表名写错时给最多 3 个候选。"""
        text = error or ""
        parsed = ExecutionLogParser().parse(text)
        kind, detail = parsed.error_type, parsed.detail
        if kind == "unknown":
            for pattern, name in ((_PG_MISSING_COLUMN, "no_such_column"), (_PG_MISSING_TABLE, "no_such_table")):
                match = pattern.search(text)
                if match:
                    kind, detail = name, match.group(1)
                    break
        message = " ".join(text.split()) or "执行失败，没有给出错误信息。"
        if len(message) > _ERROR_CHARS:
            message = message[:_ERROR_CHARS] + "…"
        hint = ""
        if kind == "no_such_column" and detail:
            candidates = self._column_candidates(database, sql, detail.split(".")[-1])
            if candidates:
                hint = f"相近的字段：{'、'.join(candidates)}。"
        elif kind == "no_such_table" and detail:
            hint = self._unknown_tables(database, [detail.split(".")[-1].lower()])
        return f"执行出错（{kind}）：{message}" + (f"\n{hint}" if hint else "")

    def _column_candidates(self, database: str, sql: str, name: str) -> List[str]:
        metas = self.pipeline.business_metas.get(database) or {}
        used = extract_referenced_tables(sql)
        access = bind_dialect(self.access, self.pipeline._dialect_name(database))
        pool: Dict[str, str] = {}
        for table, meta in metas.items():
            if table.lower() not in used or not access.allows_table(database, table):
                continue
            for column in (meta or {}).get("columns") or {}:
                if access.allows_column(database, table, column):
                    pool.setdefault(column.lower(), f"{table}.{column}" if len(used) > 1 else column)
        close = difflib.get_close_matches(name.lower(), list(pool), n=3, cutoff=0.5)
        return [pool[item] for item in close]

    def _observation(self, handle: ResultHandle) -> str:
        """给模型看的结果摘要：句柄号、行数、列和单位、前几行、是否截断（§4.4）。"""
        result = handle.result
        units, _records, _metadata = self.pipeline._provenance(
            database=handle.database, sql=handle.sql, execution_result=result
        )
        head = f"{handle.id}（{handle.database}）：{result.row_count} 行"
        if result.truncated:
            limit = result.row_limit if result.row_limit is not None else result.row_count
            head += f"，结果在 {limit} 行处被截断，不是全部"
        lines = [head + "。"]
        if result.columns:
            lines.append(
                "列："
                + ", ".join(
                    f"{column}（单位 {units[column]}）" if units.get(column) else column for column in result.columns
                )
            )
        if not result.rows:
            lines.append(self._empty_hint(handle.database, handle.sql))
            return "\n".join(lines)

        rows = list(result.rows)
        shown = rows[: self.budget.observation_rows]
        title = f"前 {len(shown)} 行：" if len(rows) > len(shown) or result.truncated else "结果："
        body: List[str] = []
        used = len("\n".join(lines)) + len(title) + 40
        for row in shown:
            line = json.dumps({key: _clip_value(value) for key, value in row.items()}, ensure_ascii=False, default=str)
            if used + len(line) + 1 > self.budget.observation_chars and body:
                break
            body.append(line)
            used += len(line) + 1
        if len(body) < len(shown):
            title = f"前 {len(body)} 行（篇幅所限，只列这么多）："
        lines.append(title)
        lines.extend(body)
        return "\n".join(lines)

    def _empty_hint(self, database: str, sql: str) -> str:
        """0 行时：筛选条件里写的取值，以及那一列的样例值和取值范围（§4.4）。"""
        hints: List[str] = []
        for column, values in _filter_literals(sql, self.pipeline.dialects.get(database, "")):
            hint = f"{column} 用了 {'、'.join(values)}"
            samples, value_range = self.column_samples(database, sql, column)
            if samples:
                hint += f"；库里这一列的样例值：{'、'.join(samples)}"
            if value_range:
                hint += f"；取值范围：{value_range}"
            hints.append(hint)
            if len(hints) >= 4:
                break
        if not hints:
            return "0 行。检查筛选条件和取值写法，或者先跑一条不带条件的小查询看看数据。"
        return "0 行。筛选条件里写的取值：" + "。".join(hints) + "。"

    def column_samples(self, database: str, sql: str, column: str) -> Tuple[List[str], str]:
        """
        语义层里这一列的样例值（最多 8 个）和取值范围，在这条 SQL 用到的表里按列名找（第一张有它的表）。
        调用方没有这一列的权限、或者语义层里没写，就是 `([], "")`。run_sql 的 0 行提示和交付前的
        空结果探查都用它。
        """
        metas = self.pipeline.business_metas.get(database) or {}
        used = extract_referenced_tables(sql)
        access = bind_dialect(self.access, self.pipeline._dialect_name(database))
        for table, table_meta in metas.items():
            if table.lower() not in used:
                continue
            columns = {name.lower(): (name, value) for name, value in ((table_meta or {}).get("columns") or {}).items()}
            if column.lower() not in columns:
                continue
            name, meta = columns[column.lower()]
            if not meta or not access.allows_column(database, table, name):
                return [], ""
            samples = [str(sample) for sample in (meta.get("samples") or [])][:8]
            return samples, str(meta.get("value_range") or "")
        return [], ""

    # ------------------------------------------------------------------
    # submit
    # ------------------------------------------------------------------

    def submit(self, arguments: Mapping[str, Any], *, turn: int) -> ToolResult:
        handle_ids = arguments.get("handles")
        if isinstance(handle_ids, str):
            handle_ids = [handle_ids]
        if not isinstance(handle_ids, list) or not all(isinstance(item, str) for item in handle_ids):
            return _error('handles 要写成句柄号列表，答案放在最后，例如 ["r2"]。', outcome="bad_arguments")
        try:
            delivered = self.handles.closure(handle_ids)
        except HandleError as error:
            return _error(str(error), outcome="rejected", code=error.code)
        # 交付前检查（§4.6）：只查答案步骤。每项对同一条 SQL 只退回一次；收尾轮不退回，发现直接记下
        answer = delivered[-1]
        review = self.checks.review(answer, turn=turn, finishing=self.finishing)
        if review.refused:
            refusal = ",".join(item.check for item in review.refused)
            record: Dict[str, Any] = {"outcome": "refused", "refusal": refusal}
            if review.probe:
                record["probe"] = review.probe
            return ToolResult(
                self.checks.refusal_text(answer, review.refused), is_error=True, refusal=refusal, record=record
            )
        self.delivered = delivered
        self.flagged = list(review.flagged)
        record = {"outcome": "accepted", "delivered": [handle.id for handle in delivered]}
        if review.flagged:
            record["flagged"] = [item.check for item in review.flagged]
        if review.probe:
            record["probe"] = review.probe
        note = arguments.get("note")
        if isinstance(note, str) and note.strip():
            record["note"] = note.strip()[:200]
        ids = "、".join(handle.id for handle in delivered)
        return ToolResult(f"已交付 {ids}，答案是 {answer.id}。", record=record)


def _error(message: str, *, outcome: str, **record: Any) -> ToolResult:
    return ToolResult(message, is_error=True, record={"outcome": outcome, **record})


def _clip_value(value: Any) -> Any:
    if isinstance(value, str) and len(value) > _CELL_CHARS:
        return value[:_CELL_CHARS] + "…"
    return value


def _clip_args(arguments: Mapping[str, Any]) -> Dict[str, Any]:
    clipped = copy.deepcopy(dict(arguments or {}))
    for key, value in clipped.items():
        if isinstance(value, str) and len(value) > _ARG_CHARS:
            clipped[key] = value[:_ARG_CHARS] + "…"
    return clipped


def _fit_structure(graphs: Sequence[SchemaGraph]) -> str:
    """几个库的结构文本；超过 `SEARCH_MAX_CHARS` 先换紧凑格式，还超就按整行截掉并说明。"""
    if not graphs:
        return ""
    text = "\n\n".join(graph.to_prompt_context() for graph in graphs).strip()
    if len(text) > SEARCH_MAX_CHARS:
        text = "\n\n".join(graph.to_prompt_context(compact=True) for graph in graphs).strip()
    if len(text) > SEARCH_MAX_CHARS:
        cut = text.rfind("\n", 0, SEARCH_MAX_CHARS)
        text = text[: cut if cut > 0 else SEARCH_MAX_CHARS].rstrip()
        text += "\n（结构太长，后面的截掉了：把 query 写具体些，或者指定 database 再查。）"
    return text


def _filter_literals(sql: str, dialect: str) -> List[Tuple[str, List[str]]]:
    """WHERE / ON 里「字段 比较 字面量」的条件：(字段名, [字面量])，按出现顺序。解析不了时为空。"""
    read = _sqlglot_dialect(dialect)
    try:
        tree = sqlglot.parse_one(sql, read=read)
    except Exception:  # noqa: BLE001 - 只是给模型的提示，解析不了就不给
        return []
    found: List[Tuple[str, List[str]]] = []
    for node in tree.find_all(exp.EQ, exp.NEQ, exp.In, exp.Like, exp.ILike):
        column = node.this if isinstance(node.this, exp.Column) else None
        if isinstance(node, exp.In):
            values = [item.sql(dialect=read) for item in node.expressions if isinstance(item, exp.Literal)]
        else:
            other = node.expression
            if column is None and isinstance(other, exp.Column):
                column, other = other, node.this
            values = [other.sql(dialect=read)] if isinstance(other, exp.Literal) else []
        if column is not None and values:
            found.append((column.name, values[:5] + (["…"] if len(values) > 5 else [])))
    return found
