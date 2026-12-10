"""
评测报告里的回填路径（设计稿 pipeline-large-intermediate §7.1、§7.5）。

跨库计划里，依赖上一步的步骤拿上一步的结果回填（`Text2SQLPipeline._serialize_step_result`）：
每列不超过 50 个取值时给字面量 IN 列表；超过 50 个时不给列表，下一步又用到了，就在它的校验结论里
记一条 `backfill_incomplete`。开关 `AI_SQL_BACKFILL_HANDLES` 开着时，51–1000 个取值的列改给句柄引用
（`{{r1.order_no}}`），执行前展开。评测按组覆盖回填的做法（`run_benchmark --backfill`），报告里逐步、
逐题记走了哪条路：

- 依赖上一步、拿到了它的回填的步骤，`backfill_source` 记依赖的是第几步，`backfill_path` 是：
  - `literal`：用到的都是字面量档的列，就是今天的路径；
  - `handle`：至少展开了一个句柄引用（PR-H1，`{{r1.order_no}}`）；
  - `flagged`：记了 `backfill_incomplete`。
- 其余步骤 `backfill_path` 是 `none`，`backfill_source` 是 null。
- 一题的 `backfill` 取它各步里最「重」的那个：flagged > handle > literal；没有依赖步骤的是 `none`。

每步另记 `expanded`（展开了哪些引用、各几个取值）、`handle_error`（句柄展开的报错码）、
`sql_bytes`（实际执行的 SQL 有多少字节，UTF-8）、`repairs`（修复了几次）、
`placeholder_before_repair`（修复之前写的 SQL 里有没有 `{{` 占位符，算首次照抄率用）和
`path_from`（路径是流水线自己记的 `pipeline`，还是这里按步骤日志推出来的 `derived`）。

**路径照流水线自己的记录填**（PR-H1 起）：流水线给每个拿到回填的步骤记一份回填记录
（`StepExecutionLog.backfill`，字段同 `pipeline.backfill` 事件：`source_step`、`path`、`expanded`、
`handle_error`、`placeholder_before_repair` 等），开关开、关都记。有记录就照记录填，`path_from` 是
`pipeline`。

没有记录的依赖步骤（PR-H0 时的流水线、旧报告）只在 literal 下推：照 `_run_steps` 的规则重算每一步拿到
的回填来自第几步，依赖关系用流水线自己的 `_step_dependencies`（同一条规则，不另写一份），校验结论里
有 `backfill_incomplete` 就是 flagged，否则 literal，`path_from` 是 `derived`。其它做法下路径是
null——统计脚本据此判「路径覆盖 100%」（§8.3 的前提），不会拿推出来的路径冒充流水线的记录。

工具循环不走这套回填（它直接用句柄），循环模式下路径相关的几项都是 null，只记 `sql_bytes` 和 `repairs`。
"""
from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from ai_sql_agent.validation.objects import AnomalyType

BACKFILL_SETTINGS = ("literal", "handle")
"""
`run_benchmark --backfill` 的取值（设计稿 §5.6）。literal 是今天的回填：不超过 50 个取值给字面量，
超过就不给、用到了就标记。handle 是开着句柄的回填（开关 `AI_SQL_BACKFILL_HANDLES`）：51–1000 个取值
的列给句柄引用、执行前展开，其余同 literal。评测器按它设这一轮流水线的开关（`apply_backfill`），
不看环境变量。
"""

DEFAULT_BACKFILL = "literal"
"""
流水线不指定 `--backfill` 时的做法：literal，即开关关着。PR-H2 把部署的默认（`AI_SQL_BACKFILL_HANDLES`）
改成了开，评测的默认没跟着改：以前的 A/B 运行脚本（baseline/2026-12-04、2026-12-07）都没写 --backfill，
复现时还得是当时的做法；门禁、客户问法和留出集够不着句柄那一档，开、关走的是同一条路
（`benchmark/backfill_audit.py`）。要量部署默认的样子，写 `--backfill handle`。
"""

PATH_NONE = "none"
PATH_LITERAL = "literal"
PATH_HANDLE = "handle"
PATH_FLAGGED = "flagged"
DEPENDENT_PATHS = (PATH_LITERAL, PATH_HANDLE, PATH_FLAGGED)
"""依赖上一步的步骤可能走的路径（§7.1）。键投影（第 3 阶段）之后也落到这三种之一。"""

PATH_WEIGHT = {PATH_NONE: 0, PATH_LITERAL: 1, PATH_HANDLE: 2, PATH_FLAGGED: 3}
"""一题取最「重」的那一步：flagged > handle > literal > none。"""

FROM_PIPELINE = "pipeline"
FROM_DERIVED = "derived"

BACKFILL_INCOMPLETE = AnomalyType.BACKFILL_INCOMPLETE.value

STEP_FIELDS = (
    "backfill_source",
    "backfill_path",
    "path_from",
    "expanded",
    "handle_error",
    "sql_bytes",
    "repairs",
    "placeholder_before_repair",
)
"""报告 `steps[]` 每一项在库、SQL、行数之后接的字段，按这个顺序。"""


def check_backfill(setting: Optional[str], *, mode: str = "pipeline") -> Optional[str]:
    """
    校验 `--backfill` 并补上默认值：流水线不给就是 literal。工具循环不走这套回填，只能不给，
    返回 None；给了就抛 ValueError（入口转成用法错误）。
    """
    if mode == "loop":
        if setting is not None:
            raise ValueError("--backfill 只对流水线有用：工具循环不走这套回填，直接用句柄")
        return None
    setting = DEFAULT_BACKFILL if setting is None else setting
    if setting not in BACKFILL_SETTINGS:
        raise ValueError(
            f"不认识的 --backfill：{setting}（可选 {' / '.join(BACKFILL_SETTINGS)}）"
        )
    return setting


def apply_backfill(config: Any, setting: Optional[str]) -> None:
    """
    按评测的回填做法设这一轮流水线的开关（`PipelineConfig.backfill_handles`）：handle 开、literal 关，
    只管这一轮，不看环境变量 `AI_SQL_BACKFILL_HANDLES`——报告里记的做法就是流水线实际的做法。

    工具循环（setting 是 None）和没有这个开关的替身不动。配置里已经明写了、和做法对不上时抛
    ValueError：免得跑出一份标着 literal、实际给了句柄的报告。
    """
    if setting is None or config is None or not hasattr(config, "backfill_handles"):
        return
    wanted = setting == PATH_HANDLE
    current = getattr(config, "backfill_handles")
    if current is not None and bool(current) != wanted:
        raise ValueError(
            f"评测记的是 --backfill {setting}，给的流水线却{'开着' if current else '关着'}句柄回填"
        )
    config.backfill_handles = wanted


def received_sources(step_logs: Sequence[Any]) -> List[int]:
    """
    每一步拿到的回填来自第几步（0 是没有回填），照 `Text2SQLPipeline._run_steps` 的规则重算：

    - 被拦下的步骤（依赖的步骤没交出取值，执行结果带 `held_reason`）：回填清空；
    - 执行了的步骤（有 `execution_request`）：成功又有行，就成了下一步的回填，否则清空
      （`_serialize_step_result` 给的是空回填）；
    - 没生成、没执行的步骤（Schema 不足、原始列检查没过）：回填照旧。
    """
    sources: List[int] = []
    current = 0
    for number, log in enumerate(step_logs, start=1):
        sources.append(current)
        execution = getattr(log, "execution_result", None) or {}
        if execution.get("held_reason"):
            current = 0
        elif getattr(log, "execution_request", None):
            current = number if execution.get("success") and execution.get("rows") else 0
    return sources


def step_backfill(
    step_logs: Sequence[Any], *, setting: Optional[str], mode: str
) -> List[Dict[str, Any]]:
    """每一步的回填字段（`STEP_FIELDS`），和 step_logs 一一对应。"""
    logs = list(step_logs or [])
    if mode == "loop":
        return [
            {
                **dict.fromkeys(STEP_FIELDS),
                "sql_bytes": _sql_bytes(log),
                "repairs": _repairs(log),
            }
            for log in logs
        ]
    return [
        _step_fields(log, number=number, source=source, setting=setting)
        for number, (log, source) in enumerate(zip(logs, received_sources(logs)), start=1)
    ]


def question_path(steps: Sequence[Mapping[str, Any]]) -> Optional[str]:
    """
    一题的回填路径：依赖步骤里最「重」的那个；没有依赖步骤是 `none`。
    有依赖步骤的路径不知道（null，或者不认得）时这一题也不知道，返回 None。
    """
    paths = [step.get("backfill_path") for step in steps if step.get("backfill_source") is not None]
    if not paths:
        return PATH_NONE
    if any(path not in DEPENDENT_PATHS for path in paths):
        return None
    return max(paths, key=PATH_WEIGHT.__getitem__)


def _step_fields(log: Any, *, number: int, source: int, setting: Optional[str]) -> Dict[str, Any]:
    record = _pipeline_record(log)
    dependent = bool(source) and (
        source in _dependencies(log, number) or bool(record and record.get("expanded"))
    )
    if not dependent:
        backfill_source, path, path_from = None, PATH_NONE, FROM_DERIVED
    elif record is not None:
        backfill_source = record.get("source_step") or source
        path, path_from = record.get("path"), FROM_PIPELINE
    elif setting == PATH_LITERAL:
        # 今天的流水线：没有句柄，依赖步骤要么照字面量走，要么被标记
        backfill_source, path_from = source, FROM_DERIVED
        path = PATH_FLAGGED if _flagged(log) else PATH_LITERAL
    else:
        # 别的做法下流水线该记、却没记：路径不知道，统计脚本按「没覆盖」算
        backfill_source, path, path_from = source, None, None

    placeholder = (record or {}).get("placeholder_before_repair")
    if not isinstance(placeholder, bool):
        placeholder = "{{" in _sql_before_repair(log)
    return {
        "backfill_source": backfill_source,
        "backfill_path": path,
        "path_from": path_from,
        "expanded": dict((record or {}).get("expanded") or {}),
        "handle_error": (record or {}).get("handle_error"),
        "sql_bytes": _sql_bytes(log),
        "repairs": _repairs(log),
        "placeholder_before_repair": placeholder,
    }


def _pipeline_record(log: Any) -> Optional[Mapping[str, Any]]:
    """流水线给这一步记的回填（PR-H1 起才有）；没有是 None。"""
    record = getattr(log, "backfill", None)
    return record if isinstance(record, Mapping) else None


def _dependencies(log: Any, number: int) -> set:
    """这一步依赖前面哪几步：用流水线自己的规则（宽口径，和 `_incomplete_backfill` 同一套）。"""
    cot_step = getattr(log, "cot_step", None)
    if cot_step is None:
        return set()
    from ai_sql_agent.pipeline.text2sql_pipeline import Text2SQLPipeline

    return Text2SQLPipeline._step_dependencies(cot_step, step_index=number)


def _flagged(log: Any) -> bool:
    findings = (getattr(log, "validation", None) or {}).get("findings") or []
    return any(
        isinstance(finding, Mapping) and finding.get("anomaly") == BACKFILL_INCOMPLETE
        for finding in findings
    )


def _executed_sql(log: Any) -> str:
    return str(getattr(log, "final_sql", "") or getattr(log, "sql", "") or "")


def _sql_before_repair(log: Any) -> str:
    """修复之前的那条 SQL：修过的是第一次修复的原 SQL，没修过就是生成的那条。"""
    attempts = getattr(log, "repair_attempts", None) or []
    first = attempts[0] if attempts else None
    if isinstance(first, Mapping) and first.get("original_sql"):
        return str(first["original_sql"])
    return str(getattr(log, "sql", "") or "")


def _sql_bytes(log: Any) -> int:
    return len(_executed_sql(log).encode("utf-8"))


def _repairs(log: Any) -> int:
    return len(getattr(log, "repair_attempts", None) or [])


def path_counts(paths: Sequence[Optional[str]]) -> List[Tuple[str, int]]:
    """各条路径各几题，按 none / literal / handle / flagged / 不知道 的顺序，只列出现过的。"""
    order = [PATH_NONE, *DEPENDENT_PATHS]
    counts = {path: 0 for path in order}
    unknown = 0
    for path in paths:
        if path in counts:
            counts[path] += 1
        else:
            unknown += 1
    rows = [(path, counts[path]) for path in order if counts[path]]
    if unknown:
        rows.append(("unknown", unknown))
    return rows
