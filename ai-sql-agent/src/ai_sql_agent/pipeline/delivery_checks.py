"""
交付前检查（设计稿 sql-agent-loop.md §4.6）：submit 接受之前，对答案步骤——最后一个交付的句柄——查四件事。
`run_sql(final=true)` 走的也是 submit，同样要过。

- `result_truncated`：答案句柄被截断。不用探查。再交时记成 `RESULT_TRUNCATED`。
- `empty_result`：0 行，且最外层 WHERE 里有条件。最多探 4 个顶层 AND 条件，每次去掉一个跑 `COUNT(*)`，
  指出是哪个条件把结果筛空的。SQL 里有 HAVING、QUALIFY、LIMIT、OFFSET 这类 WHERE 之后还会筛掉行的子句时，
  先探一次条件都留着的基线：基线有行，就是之后那一步把结果筛空的，不怪任何 WHERE 条件；基线是 0 行才逐个探。
  记成 `EMPTY_RESULT`。
- `aggregation_unrequested`：`check_unrequested_aggregation(问题, SQL)` 有发现。不用探查。
  记成 `AGGREGATION_UNREQUESTED`。
- `join_fanout`：有 JOIN，对某张表的列做 SUM / AVG，这张表的单列主键已知。在同样的 FROM / JOIN / WHERE 下
  比较这张表的行数和主键个数，行数多就是被 JOIN 重复了；有 GROUP BY 时按原来的分组在组内比，只有组内的
  重复才算。记成 `CARDINALITY_DEVIATION`。

**每项检查对同一条 SQL 只退回一次。** 记账的键是 (检查名, 库, SQL)，SQL 按句柄去重那套规范化
（`normalize_sql`：带注释的按原文比较）。模型原样再交就接受，发现记进答案步骤的 `validation.findings`
（warn），门禁里算「已标记」：给模型一次改的机会，又不会卡死；模型坚持也不会变成静默通过。几项同时
触发、又都没退回过时，一起退回。**收尾轮不退回**：检查照跑，发现直接记下，接受交付——收尾轮之后
没有下一轮可以改，退回只会把一个带标记的答案变成没有答案。

记下的发现由循环在 `ResultValidator.validate` 之后并进去（`merge_findings`）：校验器「语义自检通过
就去掉 EMPTY_RESULT」那条规则管不到它们；校验器自己也出了同一种发现时只留一条，探查结果并进它的说明。

**探查**用 sqlglot 按方言改写答案的 SQL（SELECT 换成计数，去掉 DISTINCT、HAVING、ORDER BY、LIMIT
之类；GROUP BY 只有扇出探查留着），走流水线同一个执行入口 `_execute_with_access_check`：权限预判、
执行器里的授权关卡和只读校验照旧。不登记句柄、不算 run_sql 次数；整次查询合计不超过
`LoopBudget.max_probe_runs`，剩余时间不到 `reserve_s` 的一半就不探。每次探查包在一个内部 stage
`delivery_probe` 里：不在 A2A 的 `_STAGE_MAP` 里，不发（同 schema_search，§5.5），取消和 deadline
照旧生效。探查的 SQL 都进审计，kind=probe（§5.4：探查也读了业务数据）。

SQL 解析不了、结构超出范围（UNION、WITH、FROM 里是子查询之类）、探查次数用完、时间不够、探查报错，
都当成没探：空结果照样退回，只是不带探查结果；扇出不判，不据此退回。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Dict, Iterator, List, Mapping, Optional, Sequence, Set, Tuple

import sqlglot
from sqlglot import exp
from sqlglot.errors import ErrorLevel

from ai_sql_agent.audit.objects import SQL_KIND_PROBE
from ai_sql_agent.auth.identifiers import bind_dialect
from ai_sql_agent.auth.sql_analysis import _sqlglot_dialect
from ai_sql_agent.core import get_logger, stage
from ai_sql_agent.core.run_context import RunCancelled, sql_kind
from ai_sql_agent.validation.objects import AnomalyType, ValidationFinding
from ai_sql_agent.validation.shape import check_unrequested_aggregation

from .result_handles import ResultHandle, normalize_sql

if TYPE_CHECKING:
    from .loop_tools import LoopTools

_logger = get_logger("pipeline.loop")

CHECK_TRUNCATED = "result_truncated"
CHECK_EMPTY = "empty_result"
CHECK_AGGREGATION = "aggregation_unrequested"
CHECK_FANOUT = "join_fanout"
CHECK_NAMES = (CHECK_TRUNCATED, CHECK_EMPTY, CHECK_AGGREGATION, CHECK_FANOUT)
"""检查名，按检查的顺序。退回时填进 `ToolResult.refusal`，`LoopOutcome.summary()["refusals"]` 按它计数。"""

PROBE_STAGE = "delivery_probe"
"""探查的内部 stage：不在 A2A 的 `_STAGE_MAP` 里，进度 sink 直接丢掉（同 schema_search，§5.5）。"""

MAX_PROBED_CONDITIONS = 4
"""空结果最多探几个顶层 AND 条件，每个一次探查（有 HAVING、LIMIT 这类子句时，前面另有一次基线）。"""

_COUNT = "probe_count"
_ERROR_CHARS = 200
"""探查报错进轨迹时最多几个字。"""
_SAMPLE_COLUMNS = 2
"""筛空结果的那个条件，最多给几列的样例值。"""
_REWRITE_FAILED = "改写不了这条 SQL"

_FOOTER = "改好后用 run_sql 重新查，再交付。确认结果没问题的话，原样再交一次会照收，但答案会标成有风险。"


@dataclass(frozen=True)
class DeliveryFinding:
    """一项检查的发现：退回时写给模型的话，和接受交付时记进校验结论的话。"""

    check: str
    anomaly: AnomalyType
    finding: str
    """写给模型的发现（退回时逐项列出）。"""
    advice: str
    """写给模型的建议。"""
    detail: str
    """记进 `validation.findings` 的说明：校验器没有出同一种发现时用它。"""
    note: str = ""
    """校验器已经出了同一种发现时，并进它说明的那部分（探查结果）；空串表示没什么可补的。"""

    def to_validation(self) -> ValidationFinding:
        return ValidationFinding(anomaly=self.anomaly, detail=self.detail, severity="warn")


@dataclass
class Review:
    """一次交付的检查结论。"""

    refused: List[DeliveryFinding] = field(default_factory=list)
    """这次要退回的：还没对这条 SQL 退回过的那几项。非空就不交付。"""
    flagged: List[DeliveryFinding] = field(default_factory=list)
    """接受交付时要记下的：退回过、模型原样再交的，或者收尾轮里查出来的。"""
    probe: List[Dict[str, Any]] = field(default_factory=list)
    """这次跑（或者想跑没跑成）的探查，一次一条，进轨迹（附录 A 的 `probe`）。"""


def merge_findings(findings: List[ValidationFinding], flagged: Sequence[DeliveryFinding]) -> None:
    """
    把交付前检查记下的发现并进校验器的结论（就地改 `findings`）。

    在 `ResultValidator.validate` 之后调，所以校验器「语义自检通过就去掉 EMPTY_RESULT」那条管不到
    这里加的。同一种 anomaly 只留一条：校验器已经有了，就把探查结果（`note`）并进它的说明。
    """
    for item in flagged:
        same = next((finding for finding in findings if finding.anomaly == item.anomaly), None)
        if same is None:
            findings.append(item.to_validation())
        elif item.note and item.note not in same.detail:
            same.detail = f"{same.detail.rstrip()} {item.note}"


class DeliveryChecks:
    """
    一次查询的交付前检查：退回记账、探查次数、每条 SQL 的检查结论，都随这次查询结束。

    结论按 (库, 规范化的 SQL) 记下：模型原样再交时不重跑探查，记下的发现和退回时说的是同一件事。
    """

    def __init__(self, tools: "LoopTools", *, query: str):
        self.tools = tools
        self.query = query
        """用户的原问题：和交付后的校验器用同一个，「没要求的聚合」两边才判得一样。"""
        self.probe_runs = 0
        """探查实际执行的次数（被权限拒掉、执行出错的也算）。"""
        self.refusals: Dict[str, int] = {name: 0 for name in CHECK_NAMES}
        """每项检查退回了几次。"""
        self._refused: Set[Tuple[str, str, str]] = set()
        self._findings: Dict[Tuple[str, str], List[DeliveryFinding]] = {}

    # ------------------------------------------------------------------
    # 交付
    # ------------------------------------------------------------------

    def review(self, answer: ResultHandle, *, turn: int, finishing: bool) -> Review:
        """查答案句柄。`finishing`：收尾轮，不退回，发现都记下。"""
        review = Review()
        key = (answer.database, normalize_sql(answer.sql, dialect=self._dialect(answer.database)))
        findings = self._findings.get(key)
        if findings is None:
            findings = self._evaluate(answer, turn=turn, probes=review.probe)
            self._findings[key] = findings
        fresh = [item for item in findings if (item.check, *key) not in self._refused]
        if fresh and not finishing:
            for item in fresh:
                self._refused.add((item.check, *key))
                self.refusals[item.check] += 1
            review.refused = fresh
        else:
            review.flagged = list(findings)
        return review

    @staticmethod
    def refusal_text(answer: ResultHandle, refused: Sequence[DeliveryFinding]) -> str:
        """退回时给模型的话：逐项写出检查名、发现和建议。"""
        lines = [f"交付前检查没通过，这次没有交付（答案是 {answer.id}）："]
        lines.extend(
            f"{index}. {item.check}：{item.finding}建议：{item.advice}"
            for index, item in enumerate(refused, start=1)
        )
        lines.append(_FOOTER)
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # 四项检查
    # ------------------------------------------------------------------

    def _evaluate(self, answer: ResultHandle, *, turn: int, probes: List[Dict[str, Any]]) -> List[DeliveryFinding]:
        result = answer.result
        statement = _Statement.parse(answer.sql, self._dialect(answer.database))
        findings: List[DeliveryFinding] = []
        if result.truncated:
            findings.append(_truncated(answer))
        elif result.row_count == 0 and statement.filters:
            findings.append(self._empty(answer, statement, turn=turn, probes=probes))
        aggregation = check_unrequested_aggregation(self.query, answer.sql)
        if aggregation is not None:
            findings.append(DeliveryFinding(
                check=CHECK_AGGREGATION,
                anomaly=AnomalyType.AGGREGATION_UNREQUESTED,
                finding=aggregation.detail,
                advice="问题要的是明细的话，去掉聚合、逐条列出；问题确实要一个汇总数的话，原样再交。",
                detail=aggregation.detail,
            ))
        if result.row_count > 0:
            fanout = self._fanout(answer, statement, turn=turn, probes=probes)
            if fanout is not None:
                findings.append(fanout)
        return findings

    def _empty(
        self, answer: ResultHandle, statement: "_Statement", *, turn: int, probes: List[Dict[str, Any]]
    ) -> DeliveryFinding:
        """
        0 行：每次去掉一个顶层 AND 条件跑一次 COUNT(*)，去掉之后有行的那个条件，单独就能把 WHERE 筛空。

        探查只数 WHERE 筛出来的行，不过 HAVING、QUALIFY、LIMIT、OFFSET；SQL 里有这些子句时，结果也可能是
        它们筛空的。所以先探一次条件都留着的基线（也算探查次数）：基线有行，就是之后那一步筛空的，不怪
        任何 WHERE 条件；基线是 0 行，才逐个条件探；基线没探成就都不探——分不清是 WHERE 还是之后那一步
        筛空的，逐个探出来的「元凶」可能是冤枉的，模型会因此删掉本来对的条件。

        `results` 是探出来的事实，既告诉模型，也并进记下的发现；`coverage` 说明没探全的原因，只告诉模型。
        """
        results: List[str] = []
        coverage = ""
        advice = "核对筛选条件的写法和取值（大小写、全角半角、日期格式、编码），改好再查；"
        select = statement.select
        if select is None:
            coverage = "这条 SQL 的结构探查不了（解析不了，或者有 UNION、WITH、FROM 里的子查询），没法指出是哪个条件"
        else:
            later = _later_filters(select)
            baseline: Optional[int] = 0
            record: Dict[str, Any] = {"baseline": True}
            if later:
                probes.append(record)
                probe = _counting(select, [exp.alias_(exp.Count(this=exp.Star()), _COUNT)])
                baseline = self._count(answer, probe, statement.read, turn=turn, record=record)
            if baseline is None:
                coverage = (
                    f"WHERE 之后还有 {later}，没探成 WHERE 本身筛不筛得出行（{_unprobed(record)}），"
                    "没法指出是哪个条件"
                )
            elif baseline > 0:
                results.append(
                    f"WHERE 的条件都留着有 {baseline} 行，是之后的 {later} 把结果筛空的，不是哪个 WHERE 条件"
                )
                advice = f"核对 {later} 的写法和取值，改好再查；"
            else:
                if later:
                    results.append(f"WHERE 本身就筛不出行（探查都没算 {later}）")
                found, coverage = self._blame(answer, select, statement.read, later, turn=turn, probes=probes)
                results.extend(found)
        found = "；".join(results)
        note = f"交付前探查：{found}。" if found else ""
        told = "；".join(part for part in (found, coverage) if part)
        return DeliveryFinding(
            check=CHECK_EMPTY,
            anomaly=AnomalyType.EMPTY_RESULT,
            finding=f"{answer.id} 是 0 行。" + (f"{told}。" if told else ""),
            advice=f"{advice}确实没有符合条件的记录的话，原样再交。",
            detail="查询返回 0 行：可能确实没有符合条件的记录，也可能是筛选条件写错了。" + (f" {note}" if note else ""),
            note=note,
        )

    def _blame(
        self,
        answer: ResultHandle,
        select: exp.Select,
        read: Optional[str],
        later: str,
        *,
        turn: int,
        probes: List[Dict[str, Any]],
    ) -> Tuple[List[str], str]:
        """
        WHERE 本身就是 0 行：逐个去掉顶层 AND 条件探 COUNT(*)。返回 (探出来的事实, 没探全的原因)。
        `later` 非空时行数都没过这些子句，元凶说成「把 WHERE 筛空的」。
        """
        results: List[str] = []
        conditions = _conditions(select)
        emptied = " WHERE " if later else "结果"
        cleared = 0
        failed = 0
        stopped = ""
        for index, condition in enumerate(conditions[:MAX_PROBED_CONDITIONS]):
            text = _text(condition, read)
            if isinstance(condition, exp.Connector):
                text = f"({text})"  # 「去掉 a OR b」读起来像去掉两个条件
            kept = [item.copy() for position, item in enumerate(conditions) if position != index]
            probe = _counting(select, [exp.alias_(exp.Count(this=exp.Star()), _COUNT)])
            probe.set("where", exp.Where(this=exp.and_(*kept)) if kept else None)
            record: Dict[str, Any] = {"dropped": text}
            probes.append(record)
            count = self._count(answer, probe, read, turn=turn, record=record)
            if count is None:
                if record.get("skipped"):
                    stopped = _unprobed(record)  # 次数和时间都只会越来越少：后面的条件也探不了
                    break
                failed += 1
                continue
            if not count:
                cleared += 1
                continue
            culprit = f"去掉 {text} 有 {count} 行，是这个条件把{emptied}筛空的"
            samples = self._samples(answer, condition)
            results.append(f"{culprit}（{samples}）" if samples else culprit)
        if not results and cleared == len(conditions):
            results.append(
                "去掉任何一个条件都还是 0 行：不是哪一个条件单独筛空的，"
                "可能是几个条件合在一起，或者 JOIN 本身就没有匹配的行"
            )
        elif not results and cleared:
            results.append(f"去掉探过的 {cleared} 个条件里的任何一个都还是 0 行")
        reasons = [
            reason
            for reason in (
                f"最多探前 {MAX_PROBED_CONDITIONS} 个" if len(conditions) > MAX_PROBED_CONDITIONS else "",
                stopped,
                f"{failed} 次探查出错" if failed else "",
            )
            if reason
        ]
        coverage = f"WHERE 里有 {len(conditions)} 个条件，没有都探到（{'；'.join(reasons)}）" if reasons else ""
        return results, coverage

    def _fanout(
        self, answer: ResultHandle, statement: "_Statement", *, turn: int, probes: List[Dict[str, Any]]
    ) -> Optional[DeliveryFinding]:
        """
        有 JOIN、又对某张表的列做 SUM / AVG：这张表的行有没有被 JOIN 重复（一次探查，几张表一起数）。
        有 GROUP BY 时按组比（见 `_fanout_probe`），轨迹里记 `per_group`。
        """
        select = statement.select
        if select is None or not select.args.get("joins"):
            return None
        sources = _sources(select)
        columns = self._columns_by_table(answer.database, {table for _, table in sources.values()})
        keyed = self._aggregated_tables(answer, select, sources, columns)
        if not keyed:
            return None
        grouped = select.args.get("group") is not None
        record: Dict[str, Any] = {"fanout": [{"table": item.table, "key": item.key} for item in keyed]}
        if grouped:
            record["per_group"] = True
        probes.append(record)
        probe = _fanout_probe(select, keyed, columns)
        row = self._probe(
            answer, _render(probe, statement.read) if probe is not None else None, turn=turn, check=CHECK_FANOUT,
            record=record,
        )
        if row is None:
            return None
        duplicated: List[Tuple[_Keyed, int, int]] = []
        for index, (item, entry) in enumerate(zip(keyed, record["fanout"], strict=True), start=1):
            rows, keys = _count_value(row, f"probe_rows_{index}"), _count_value(row, f"probe_keys_{index}")
            if rows is None or keys is None:
                record["error"] = "探查结果读不出来"
                return None
            entry.update(rows=rows, distinct=keys)
            if keys and rows > keys:
                duplicated.append((item, rows, keys))
        if not duplicated:
            return None
        if grouped:
            found = "；".join(
                f"{item.table} 的行在组内重复了约 {_ratio(rows, keys)} 倍"
                f"（按原来的分组，各组合计 {rows} 行，组内不同的 {item.key} 合计只有 {keys} 个）"
                for item, rows, keys in duplicated
            )
        else:
            found = "；".join(
                f"{item.table} 的行重复了约 {_ratio(rows, keys)} 倍（{rows} 行里只有 {keys} 个不同的 {item.key}）"
                for item, rows, keys in duplicated
            )
        kinds = {kind for item, _, _ in duplicated for kind in item.kinds}
        effect = "、".join(
            text for kind, text in (("SUM", "求和会被放大"), ("AVG", "求平均会偏向重复得多的行")) if kind in kinds
        )
        detail = f"JOIN 让{found}，对它的列{effect}。"
        first = duplicated[0][0]
        return DeliveryFinding(
            check=CHECK_FANOUT,
            anomaly=AnomalyType.CARDINALITY_DEVIATION,
            finding=detail,
            advice=f"先在子查询里按 {first.key} 把 {first.table} 汇总或去重再 JOIN，或者去掉不需要的 JOIN；"
            "确认这样算没错的话，原样再交。",
            detail=detail,
            note=detail,
        )

    # ------------------------------------------------------------------
    # 探查
    # ------------------------------------------------------------------

    def _probe(
        self,
        answer: ResultHandle,
        sql: Optional[str],
        *,
        turn: int,
        check: str,
        record: Dict[str, Any],
    ) -> Optional[Mapping[str, Any]]:
        """
        跑一条探查，返回结果的第一行。没跑（改写不了、次数用完、时间不够）或者出错时返回 None，
        原因写进 `record`（进轨迹）。
        """
        tools = self.tools
        if sql is None:
            record["error"] = _REWRITE_FAILED
            return None
        if self.probe_runs >= tools.budget.max_probe_runs:
            record["skipped"] = "budget"
            return None
        if tools.time_left() < tools.budget.reserve_s / 2:
            record["skipped"] = "time"
            return None
        self.probe_runs += 1
        database = answer.database
        try:
            with stage(PROBE_STAGE, _logger, step=turn, database=database, check=check) as probe_stage, \
                    sql_kind(SQL_KIND_PROBE):
                # 过了取消检查点就记审计：探查也读业务数据，执行器中途出错也不能漏记（§5.4）
                tools.executed.append({"database": database, "sql": sql, "kind": SQL_KIND_PROBE})
                result, denied = tools.pipeline._execute_with_access_check(
                    database=database,
                    sql=sql,
                    access=tools.access,
                    dialect=self._dialect(database),
                    execution_stage=probe_stage,
                )
        except RunCancelled:
            raise
        except Exception as exc:  # noqa: BLE001 - 探查出错当成没探，不能把一次正常的交付带崩
            record["error"] = _clip(f"{type(exc).__name__}: {exc}")
            return None
        if denied or not result.success:
            record["error"] = _clip(result.error or "探查失败")
            return None
        if not result.rows:
            record["error"] = "探查没有返回行"
            return None
        return result.rows[0]

    def _count(
        self,
        answer: ResultHandle,
        probe: exp.Select,
        read: Optional[str],
        *,
        turn: int,
        record: Dict[str, Any],
    ) -> Optional[int]:
        """跑一条空结果的 COUNT(*) 探查，行数也记进 `record`；没探成返回 None，原因在 `record` 里。"""
        row = self._probe(answer, _render(probe, read), turn=turn, check=CHECK_EMPTY, record=record)
        count = _count_value(row, _COUNT) if row is not None else None
        if count is None:
            if not record.get("skipped"):
                record.setdefault("error", "探查结果读不出来")
            return None
        record["count"] = count
        return count

    def _samples(self, answer: ResultHandle, condition: exp.Expression) -> str:
        """筛空结果的那个条件里的列，在语义层里的样例值和取值范围（先查列权限，同 run_sql 的 0 行提示）。"""
        parts: List[str] = []
        names = list(dict.fromkeys(column.name for column in condition.find_all(exp.Column) if column.name))
        for name in names[:_SAMPLE_COLUMNS]:
            samples, value_range = self.tools.column_samples(answer.database, answer.sql, name)
            text = f"库里 {name} 的样例值：{'、'.join(samples)}" if samples else ""
            if value_range:
                text = f"{text}，取值范围：{value_range}" if text else f"库里 {name} 的取值范围：{value_range}"
            if text:
                parts.append(text)
        return "；".join(parts)

    def _aggregated_tables(
        self,
        answer: ResultHandle,
        select: exp.Select,
        sources: Mapping[str, Tuple[exp.Identifier, str]],
        columns: Mapping[str, Set[str]],
    ) -> List["_Keyed"]:
        """被 SUM / AVG 的列属于哪几张表，只留单列主键已知、调用方看得到主键的那几张。"""
        database = answer.database
        kinds: Dict[str, Set[str]] = {}
        for aggregate in _own_aggregates(select):
            if isinstance(aggregate.this, exp.Distinct):
                continue  # SUM(DISTINCT …) 不会被重复的行放大
            kind = "SUM" if isinstance(aggregate, exp.Sum) else "AVG"
            for column in aggregate.find_all(exp.Column):
                owner = _owner(column, sources, columns)
                if owner is not None:
                    kinds.setdefault(owner, set()).add(kind)
        if not kinds:
            return []
        grouped = _grouped_columns(select, sources, columns)
        access = bind_dialect(self.tools.access, self.tools.pipeline._dialect_name(database))
        keyed: List[_Keyed] = []
        for owner, names in kinds.items():
            qualifier, table = sources[owner]
            found = self._single_key(database, table)
            if found is None:
                continue
            canonical, key = found
            if not access.allows_column(database, canonical, key):
                continue  # 调用方看不到主键，就不拿它去数
            if names == {"AVG"} and (owner, key.lower()) in grouped:
                continue  # 按这张表的主键分组：重复的行取值一样，平均值不变
            kinds_used = tuple(sorted(names, reverse=True))  # SUM 在前
            keyed.append(_Keyed(qualifier=qualifier, table=canonical, key=key, kinds=kinds_used))
        return keyed

    def _columns_by_table(self, database: str, tables: Set[str]) -> Dict[str, Set[str]]:
        """这几张表（小写）的列名（小写）：看过的结构加上语义层，判断不带表名的列属于哪张表。"""
        graph = self.tools.schema_graph(database)
        metas = self.tools.pipeline.business_metas.get(database) or {}
        wanted = {table.lower() for table in tables}
        found: Dict[str, Set[str]] = {table: set() for table in wanted}
        if graph is not None:
            for name, columns in (graph.columns or {}).items():
                if name.lower() in wanted:
                    found[name.lower()].update(column.column_name.lower() for column in columns)
        for name, meta in metas.items():
            if name.lower() in wanted:
                found[name.lower()].update(column.lower() for column in (meta or {}).get("columns") or {})
        return found

    def _single_key(self, database: str, table: str) -> Optional[Tuple[str, str]]:
        """(表名, 主键列)；主键不是单列、或者这张表的结构没看过，返回 None。"""
        graph = self.tools.schema_graph(database)
        for name, node in ((graph.tables or {}).items() if graph is not None else ()):
            if name.lower() == table.lower():
                keys = list(getattr(node, "primary_keys", None) or [])
                return (name, keys[0]) if len(keys) == 1 else None
        return None

    def _dialect(self, database: str) -> str:
        return self.tools.pipeline.dialects[database]


# ----------------------------------------------------------------------
# 解析和改写
# ----------------------------------------------------------------------


@dataclass(frozen=True)
class _Keyed:
    """一张要数重复的表。"""

    qualifier: exp.Identifier
    """SQL 里限定这张表的列用的名字（别名，没有别名就是表名），原样带引号。"""
    table: str
    key: str
    kinds: Tuple[str, ...]
    """对它的列做了哪些汇总：SUM、AVG。"""


@dataclass(frozen=True)
class _Statement:
    """答案 SQL 解析一次，几项检查共用。"""

    read: Optional[str]
    """sqlglot 的方言名。"""
    tree: Optional[exp.Expression]
    """解析不了（或者不止一条语句）时是 None。"""
    select: Optional[exp.Select]
    """探查改写得了的结构（见 `_probe_target`）；别的结构是 None。"""

    @classmethod
    def parse(cls, sql: str, dialect: str) -> "_Statement":
        read = _sqlglot_dialect(dialect)
        if read is None:
            return cls(None, None, None)
        try:
            statements = [statement for statement in sqlglot.parse(sql, read=read) if statement is not None]
        except Exception:  # noqa: BLE001 - 解析器不认识的写法五花八门，一律当解析不了
            return cls(read, None, None)
        if len(statements) != 1:
            return cls(read, None, None)
        return cls(read, statements[0], _probe_target(statements[0], sql))

    @property
    def filters(self) -> bool:
        """
        最外层 WHERE 里有条件。解析不了的按「有」算；结构超出范围的，哪一层有 WHERE 就算有。
        这两种照样退回，只是不带探查结果。
        """
        if self.select is not None:
            return self.select.args.get("where") is not None
        if self.tree is None:
            return True
        return next(self.tree.find_all(exp.Where), None) is not None


def _probe_target(tree: exp.Expression, sql: str) -> Optional[exp.Select]:
    """
    探查改写得了的结构：单个 SELECT，没有 WITH、LATERAL，FROM 和每个 JOIN 都是一张表。

    MySQL 会执行 `/*! … */` 里的内容，而改写时注释都去掉了，改出来的探查和原 SQL 就不是一回事：
    带这种注释的也不探（同 `normalize_sql` 对注释的顾虑）。
    """
    if not isinstance(tree, exp.Select) or tree.args.get("with") or tree.args.get("laterals"):
        return None
    if "/*!" in sql or "/*M!" in sql:
        return None
    source = tree.args.get("from")
    if source is None:
        return None
    tables = [source.this] + [join.this for join in tree.args.get("joins") or []]
    if not all(
        isinstance(table, exp.Table)
        and isinstance(table.this, exp.Identifier)
        and not table.args.get("joins")  # FROM (a JOIN b) 这种括号里的连接
        and not table.args.get("pivots")
        for table in tables
    ):
        return None
    return tree


def _conditions(select: exp.Select) -> List[exp.Expression]:
    """最外层 WHERE 的顶层 AND 条件，按书写顺序；括号里整组 AND 的也拆开（意思不变）。"""
    where = select.args.get("where")
    found: List[exp.Expression] = []
    stack = [where.this] if where is not None else []
    while stack:
        node = stack.pop()
        while isinstance(node, exp.Paren):
            node = node.this
        if isinstance(node, exp.And):
            stack.extend((node.expression, node.this))
        else:
            found.append(node)
    return found


def _later_filters(select: exp.Select) -> str:
    """
    WHERE 之后还可能把有行的结果筛空的子句：HAVING、QUALIFY、LIMIT（FETCH）、OFFSET，用顿号连起来；没有就是空串。
    LIMIT 是正整数、OFFSET 是 0 的不算，它们筛不空有行的结果。
    """
    found: List[str] = []
    if select.args.get("having") is not None:
        found.append("HAVING")
    if select.args.get("qualify") is not None:
        found.append("QUALIFY")
    limit = select.args.get("limit")
    if limit is not None:
        fetch = isinstance(limit, exp.Fetch)
        count = _int_literal(limit.args.get("count") if fetch else limit.expression)
        if count is None or count <= 0:
            found.append("FETCH" if fetch else "LIMIT")
    offset = select.args.get("offset")
    if offset is not None and _int_literal(offset.expression) != 0:
        found.append("OFFSET")
    return "、".join(found)


def _int_literal(node: Optional[exp.Expression]) -> Optional[int]:
    """整数字面量的值；别的写法（参数、表达式、字符串）是 None。"""
    if isinstance(node, exp.Literal) and node.is_int:
        return int(node.name)
    return None


def _counting(select: exp.Select, expressions: Sequence[exp.Expression]) -> exp.Select:
    """答案 SQL 换成计数：SELECT 换成 `expressions`，去掉 DISTINCT、GROUP BY、HAVING、ORDER BY、LIMIT 之类。"""
    probe = select.copy()
    for arg in ("distinct", "group", "having", "qualify", "windows", "order", "limit", "offset", "locks"):
        probe.set(arg, None)
    probe.set("expressions", list(expressions))
    return probe


def _fanout_probe(
    select: exp.Select, keyed: Sequence[_Keyed], columns: Mapping[str, Set[str]]
) -> Optional[exp.Select]:
    """
    扇出探查：每张表数主键非空的行（`probe_rows_i`）和不同的主键（`probe_keys_i`）。数主键非空的行，是因为
    外连接里没匹配上的那一侧是 NULL，不算重复。

    没有 GROUP BY 就在同样的 FROM / JOIN / WHERE 下整体数一次。有 GROUP BY 就按原来的分组在组内数，外层再把
    各组加起来：只有组内的重复才会放大那一组的汇总值，按 JOIN 进来的表的列分组时，同一行落进不同的组不算重复。
    按位置（GROUP BY 1）和按输出别名写的分组，SELECT 换掉以后就指不到原来的东西了，先换回原来的表达式。
    HAVING、ORDER BY、LIMIT 照样去掉，所有组都数：哪些组进结果，本身就是按（可能被放大的）汇总值挑的。

    ROLLUP、CUBE、GROUPING SETS 这类分组，和换不回原来表达式的分组（位置越界、指到 `*` 上），不探：返回 None。
    """
    expressions: List[exp.Expression] = []
    for index, item in enumerate(keyed, start=1):
        column = exp.Column(this=_identifier(item.key), table=item.qualifier.copy())
        expressions.append(exp.alias_(exp.Count(this=column), f"probe_rows_{index}"))
        expressions.append(
            exp.alias_(exp.Count(this=exp.Distinct(expressions=[column.copy()])), f"probe_keys_{index}")
        )
    probe = _counting(select, expressions)
    group = select.args.get("group")
    if group is None:
        return probe
    if any(value for arg, value in group.args.items() if arg != "expressions"):
        return None
    outputs = list(select.expressions)
    resolved = [_output_reference(item, outputs, columns) for item in group.expressions]
    if not resolved or any(item is None for item in resolved):
        return None
    probe.set("group", exp.Group(expressions=[item.copy() for item in resolved if item is not None]))
    totals = [exp.alias_(exp.Sum(this=exp.column(item.alias)), item.alias) for item in expressions]
    return exp.select(*totals).from_(probe.subquery("probe_groups"))


def _render(probe: exp.Expression, read: Optional[str]) -> Optional[str]:
    """按方言生成探查 SQL，不带注释；生成时碰到不支持的写法就不探（返回 None）。"""
    try:
        return probe.sql(dialect=read, comments=False, unsupported_level=ErrorLevel.RAISE)
    except Exception:  # noqa: BLE001 - 生成不了就当成探查不了
        return None


def _text(node: exp.Expression, read: Optional[str]) -> str:
    try:
        return node.sql(dialect=read, comments=False)
    except Exception:  # noqa: BLE001
        return node.sql(comments=False)


def _sources(select: exp.Select) -> Dict[str, Tuple[exp.Identifier, str]]:
    """FROM 和 JOIN 里的表：小写的别名（没有别名就是表名）→ (限定列用的标识符, 表名)。"""
    found: Dict[str, Tuple[exp.Identifier, str]] = {}
    tables = [select.args["from"].this] + [join.this for join in select.args.get("joins") or []]
    for table in tables:
        alias = table.args.get("alias")
        qualifier = alias.this if alias is not None and isinstance(alias.this, exp.Identifier) else table.this
        found.setdefault(qualifier.name.lower(), (qualifier, table.name))
    return found


def _owner(column: exp.Column, sources: Mapping[str, Tuple[exp.Identifier, str]],
           columns: Mapping[str, Set[str]]) -> Optional[str]:
    """这一列属于 FROM / JOIN 里的哪张表（`_sources` 的键）；判断不了是 None。"""
    if column.table:
        owner = column.table.lower()
        return owner if owner in sources else None
    name = column.name.lower()
    owners = [owner for owner, (_, table) in sources.items() if name in columns.get(table.lower(), set())]
    return owners[0] if len(owners) == 1 else None


def _own_aggregates(select: exp.Select) -> Iterator[exp.Expression]:
    """这一层查询自己的 SUM / AVG（SELECT、HAVING、ORDER BY 里的都算），不算子查询里的。"""
    for node in select.find_all(exp.Sum, exp.Avg):
        parent = node.parent
        while parent is not None and not isinstance(parent, exp.Select):
            parent = parent.parent
        if parent is select:
            yield node


def _grouped_columns(select: exp.Select, sources: Mapping[str, Tuple[exp.Identifier, str]],
                     columns: Mapping[str, Set[str]]) -> Set[Tuple[str, str]]:
    """GROUP BY 里的列：(`_sources` 的键, 小写列名)。按位置（GROUP BY 1）和按输出别名写的也认。"""
    group = select.args.get("group")
    if group is None:
        return set()
    outputs = list(select.expressions)
    found: Set[Tuple[str, str]] = set()
    for item in group.expressions:
        node = _output_reference(item, outputs, columns)
        if isinstance(node, exp.Column):
            owner = _owner(node, sources, columns)
            if owner is not None:
                found.add((owner, node.name.lower()))
    return found


def _output_reference(
    item: exp.Expression, outputs: Sequence[exp.Expression], columns: Mapping[str, Set[str]]
) -> Optional[exp.Expression]:
    """
    GROUP BY 里的一项指的是什么。按位置写的（GROUP BY 1）换成 SELECT 里那一项的表达式；按输出别名写的
    换成别名对应的表达式——不带表名、又不是 FROM 里哪张表的列才算别名（三种方言都先认表里的列）；
    别的原样返回。位置越界，或者那个位置上、之前有 `*`（展开以后位置就对不上了），返回 None。
    """
    if isinstance(item, exp.Literal) and item.is_int:
        position = int(item.name) - 1
        if not 0 <= position < len(outputs) or any(output.is_star for output in outputs[: position + 1]):
            return None
        output = outputs[position]
        return output.this if isinstance(output, exp.Alias) else output
    if isinstance(item, exp.Column) and not item.table:
        name = item.name.lower()
        if not any(name in known for known in columns.values()):
            for output in outputs:
                if isinstance(output, exp.Alias) and output.alias.lower() == name:
                    return output.this
    return item


def _identifier(name: str) -> exp.Identifier:
    """主键列名：不是纯小写的加引号（Postgres 才认得出大小写），其余照写。"""
    plain = name == name.lower() and name.replace("_", "a").isalnum() and not name[:1].isdigit()
    return exp.to_identifier(name, quoted=not plain)


def _count_value(row: Optional[Mapping[str, Any]], alias: str) -> Optional[int]:
    """探查结果里某个计数列的值；没有这一列或者不是数，返回 None。"""
    for key, value in (row or {}).items():
        if str(key).lower() == alias:
            try:
                return int(value)
            except (TypeError, ValueError):
                return None
    return None


def _ratio(rows: int, keys: int) -> str:
    """重复了几倍：两位小数，去掉末尾的 0。"""
    return f"{rows / keys:.2f}".rstrip("0").rstrip(".")


def _clip(text: str) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= _ERROR_CHARS else text[:_ERROR_CHARS] + "…"


def _unprobed(record: Mapping[str, Any]) -> str:
    """一次探查为什么没探成，写给模型看。"""
    skipped = record.get("skipped")
    if skipped:
        return "探查次数用完了" if skipped == "budget" else "剩余时间不够"
    return _REWRITE_FAILED if record.get("error") == _REWRITE_FAILED else "探查出错"


def _truncated(answer: ResultHandle) -> DeliveryFinding:
    result = answer.result
    limit = result.row_limit if result.row_limit is not None else result.row_count
    return DeliveryFinding(
        check=CHECK_TRUNCATED,
        anomaly=AnomalyType.RESULT_TRUNCATED,
        finding=f"{answer.id} 的结果在 {limit} 行处被截断，不是全部，不能当答案。",
        advice="加过滤条件缩小范围，或者按问题要的维度汇总。",
        detail=f"结果在 {limit} 行处被截断，只取回了一部分，不是完整的答案。",
    )
