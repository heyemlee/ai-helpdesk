"""
句柄回填真跑（设计稿 pipeline-large-intermediate §8.2）的汇总和判据（§8.3）。

不联网、不调模型、不读设置，只用标准库、不引用仓库里别的模块：开跑前把这个文件的 sha256 写进共享笔记，
判据和算法就都冻结了（做法同第三轮的 run3-criteria.md）。

分组：P0 是 `--backfill literal`（开关关，今天的默认），P1 是 `--backfill handle`（开关开）。同一个提交、
同一套模型设置，hard21–25 × 3 轮 × 2 组，批次交替：P0 第 1 轮、P1 第 1 轮、P1 第 2 轮、P0 第 2 轮、
P0 第 3 轮、P1 第 3 轮。

判据开跑前定好，原样写在 PREREQUISITES、CRITERIA 里，跑完不改：

前提（不满足就不下结论：只补缺的批次，补之前先问）：
- §8.1 的三条腿都过：不在这个脚本里判，开跑前由主对话核对；
- 6 个批次都完整：包装脚本退出码 0；计划里正好 6 批、每组每轮正好一批；每批都跑完、没标 incomplete；
  每批正好是 hard21–25 各一题；没有降级答复；每题都记了对话调用数；
- 路径覆盖 100%：P1 每个依赖步骤（`backfill_source` 不是 null）都有流水线自己的回填记录——`path_from`
  是 pipeline、`backfill_path` 是 literal / handle / flagged。评测按步骤日志推出来的路径（`derived`）
  不算记录。P1 一个依赖步骤都没有也不算满足。

判据（全部满足才把默认改成开）：
- a. 答对：P1 ≥ 12/15。
- b. 静默错误：P1 为 0（答错又没被标记的，一条都不行）。
- c. 成本：P1 的每题对话调用中位数不超过 P0；P1 的耗时 p95 ≤ 40 秒。

结果怎么用：全部满足，PR-H2 把默认改成开（部署另定）；有一条不满足，开关保持关、照实写进记录，不在这
5 道题上调提示词再重跑。

只报告、不作判据：首次照抄率（修复之前的第二步 SQL 里有没有占位符，`placeholder_before_repair`）、句柄
报错按报错码的分布、修复次数、SQL 字节数、P0 和 12-04 是否一致（预期 0/15 答对、15/15 被标记；P0 出了
静默错误是 PR0 的问题，单独列出来）。

口径：
- 每题对话调用：包装脚本给这一题记的对话调用数（`call_counts.chat`；没有时数 `calls` 里不是 embedding 的
  条数），减去路由的调用（难例不看路由，是 0）。和第一、三轮 ab_stats.py 的算法一样。
- 耗时：报告里这一题 `pipeline.run()` 的耗时（`cost.duration_s`）。p95 取最近秩（nearest rank）。
- 取等：「≥」「≤」「不超过」都含等号。
- 依赖步骤：`steps[]` 里 `backfill_source` 不是 null 的步骤（`benchmark.backfill` 的定义）。

输入（`RUN_DIR`，包装脚本的输出，形状同第三轮 ab_run.py 的输出）：
- `ab-calls.json`：`plan`（每批 `index`、`suite`、`round`、`backfill`）、`batches`（每批 `index`、`file`、
  `incomplete`、`finished_at`）、`items`（每题 `batch`、`id`，`call_counts` 或 `calls`）、`exit`；
- `batches/*.json`：每批一份 `BenchmarkReport.to_dict()`，加 `ab_batch`（`index`、`suite`、`round`、
  `backfill`）。分组以报告自己记的 `backfill_setting` 为准，和计划或 `ab_batch` 里的 `backfill` 对不上
  就算不完整。

用法（在 ai-sql-agent/ 下）：
    python -m benchmark.backfill_ab_stats RUN_DIR [--baseline benchmark/baseline/2026-12-04] [--out OUT_DIR]
写 OUT_DIR/backfill-ab-stats.json 和 OUT_DIR/backfill-ab-stats.md（OUT_DIR 不给就写回 RUN_DIR），md 同时打到
标准输出。退出码：0 判据全部满足；1 跑完了、有判据没满足；3 前提不满足、不下结论；2 输入读不了。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import statistics
import sys
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

HERE = Path(__file__).resolve().parent
CASE_FILE = HERE / "hard_cases_bizdb.json"
BASELINE_1204 = HERE / "baseline" / "2026-12-04"

IDS = ("hard21", "hard22", "hard23", "hard24", "hard25")
ROUNDS = (1, 2, 3)
GROUPS = {"P0": "literal", "P1": "handle"}
"""组 → `--backfill`：P0 开关关（今天的默认），P1 开关开。"""
GROUP_OF = {setting: group for group, setting in GROUPS.items()}
ORDER = (("P0", 1), ("P1", 1), ("P1", 2), ("P0", 2), ("P0", 3), ("P1", 3))
"""§8.2 的批次顺序。只核对、报告，不算前提。"""

MIN_CORRECT = 12
MAX_SILENT = 0
MAX_P95_S = 40.0
EPS = 1e-9
DEPENDENT_PATHS = ("literal", "handle", "flagged")

PREREQUISITES = {
    "legs": "§8.1 的三条腿都过（不在这个脚本里判，开跑前由主对话核对）。",
    "complete": (
        "6 个批次都完整：包装脚本退出码 0；计划里正好 6 批、每组每轮正好一批；每批都跑完、没标 incomplete；"
        "每批正好是 hard21–25 各一题；没有降级答复；每题都记了对话调用数。"
    ),
    "coverage": (
        "路径覆盖 100%：P1 每个依赖步骤都有流水线自己的回填记录（path_from 是 pipeline，"
        "backfill_path 是 literal / handle / flagged）；一个依赖步骤都没有也不算满足。"
    ),
}
CRITERIA = {
    "a": "答对：P1 ≥ 12/15。",
    "b": "静默错误：P1 为 0（答错又没被标记的，一条都不行）。",
    "c": "成本：P1 的每题对话调用中位数不超过 P0；P1 的耗时 p95 ≤ 40 秒。",
}
DECISIONS = {
    None: "不下结论：前提没满足。只补缺的批次，补之前先问。",
    True: "判据全部满足：PR-H2 把默认改成开（部署另定）。",
    False: (
        "有判据没满足：开关保持关，照实写进记录。不在这 5 道题上调提示词再重跑——它们是这一档唯一的测试集，"
        "下一步先补新的大中间结果难例。"
    ),
}

EXIT_MET, EXIT_NOT_MET, EXIT_INPUT, EXIT_NO_CONCLUSION = 0, 1, 2, 3


class InputError(Exception):
    """RUN_DIR 读不了：缺文件、不是 JSON、批次文件没有 ab_batch。"""


# ----------------------------------------------------------------------------
# 分布
# ----------------------------------------------------------------------------


def percentile(values: Sequence[float], fraction: float) -> Optional[float]:
    """最近秩：排好序后取第 ceil(fraction × n) 个（至少第 1 个）。"""
    ordered = sorted(values)
    if not ordered:
        return None
    rank = max(1, math.ceil(fraction * len(ordered)))
    return ordered[min(rank, len(ordered)) - 1]


def dist(values: Sequence[Optional[float]]) -> Dict[str, Any]:
    values = [value for value in values if value is not None]
    if not values:
        return {"n": 0}
    return {
        "n": len(values),
        "median": round(statistics.median(values), 3),
        "p95": round(percentile(values, 0.95), 3),
        "mean": round(statistics.fmean(values), 3),
        "min": round(min(values), 3),
        "max": round(max(values), 3),
    }


# ----------------------------------------------------------------------------
# 读输入
# ----------------------------------------------------------------------------


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise InputError(f"没有 {path.name}") from exc
    except json.JSONDecodeError as exc:
        raise InputError(f"{path.name} 不是 JSON：{exc}") from exc


def load_run(run_dir: Path) -> Tuple[Dict[str, Any], Dict[int, Tuple[str, Dict[str, Any]]]]:
    """包装脚本的计数（ab-calls.json）和每批报告（批次序号 → (文件名, 报告)）。"""
    calls = _read_json(run_dir / "ab-calls.json")
    reports: Dict[int, Tuple[str, Dict[str, Any]]] = {}
    for path in sorted((run_dir / "batches").glob("*.json")):
        payload = _read_json(path)
        index = (payload.get("ab_batch") or {}).get("index")
        if index is None:
            raise InputError(f"batches/{path.name} 没有 ab_batch.index，分不出是哪一批")
        if int(index) in reports:
            raise InputError(f"第 {index} 批有两份报告：{reports[int(index)][0]}、{path.name}")
        reports[int(index)] = (path.name, payload)
    return calls, reports


def chat_calls(entry: Mapping[str, Any], report_item: Mapping[str, Any]) -> Optional[int]:
    """这一题的对话调用数（口径见模块说明）；包装脚本没记是 None。"""
    counts = entry.get("call_counts")
    if isinstance(counts, Mapping) and counts.get("chat") is not None:
        chat = int(counts["chat"])
    elif isinstance(entry.get("calls"), list):
        chat = sum(1 for call in entry["calls"] if (call or {}).get("component") != "embedding")
    else:
        return None
    route = int(((report_item.get("route_cost") or {}).get("model_calls")) or 0)
    return max(0, chat - route)


# ----------------------------------------------------------------------------
# 前提
# ----------------------------------------------------------------------------


def collect(calls: Mapping[str, Any], reports: Mapping[int, Tuple[str, Dict[str, Any]]]):
    """
    按计划把每批对上报告，核对完整性，整理出逐题的行。

    返回 (完整性的问题列表, 每批的摘要, 逐题的行)。分不出组的批不出行。
    """
    problems: List[str] = []
    if calls.get("exit") != 0:
        problems.append(f"包装脚本退出码是 {calls.get('exit')!r}，不是 0")
    plan = list(calls.get("plan") or [])
    if len(plan) != len(ORDER):
        problems.append(f"计划里有 {len(plan)} 批，应该是 {len(ORDER)} 批")
    meta = {int(entry["index"]): entry for entry in calls.get("batches") or [] if "index" in entry}
    counted = {(int(entry["batch"]), str(entry["id"])): entry for entry in calls.get("items") or []}
    planned = {int(entry["index"]) for entry in plan}
    extra = sorted(set(reports) - planned)
    if extra:
        problems.append(f"第 {'、'.join(map(str, extra))} 批有报告、计划里却没有")

    batches: List[Dict[str, Any]] = []
    rows: List[Dict[str, Any]] = []
    seen: Counter = Counter()
    for entry in sorted(plan, key=lambda e: int(e["index"])):
        index = int(entry["index"])
        label = f"第 {index} 批"
        if index not in reports:
            problems.append(f"{label}没有报告文件")
            continue
        name, report = reports[index]
        ab_batch = report.get("ab_batch") or {}
        setting = report.get("backfill_setting")
        group = GROUP_OF.get(setting)
        if group is None:
            problems.append(f"{label}（{name}）报告记的回填做法是 {setting!r}，不是 literal / handle")
            continue
        for source, declared in (("计划", entry.get("backfill")), ("ab_batch", ab_batch.get("backfill"))):
            if declared is not None and declared != setting:
                problems.append(f"{label}的{source}写的是 --backfill {declared}，报告记的是 {setting}")
        suite = entry.get("suite") or ab_batch.get("suite")
        if suite not in (None, "hard"):
            problems.append(f"{label}跑的是 {suite}，不是难例")
        round_no = int(entry.get("round") or ab_batch.get("round") or 0)
        label = f"{label}（{group} 第 {round_no} 轮）"
        seen[(group, round_no)] += 1
        info = meta.get(index) or {}
        if not info.get("finished_at") or info.get("incomplete") or report.get("incomplete"):
            problems.append(f"{label}没跑完")
        items = list(report.get("items") or [])
        ids = [str(item.get("id")) for item in items]
        if sorted(ids) != sorted(IDS):
            problems.append(f"{label}的题是 {'、'.join(ids) or '（没有）'}，应该正好是 hard21–25 各一题")
        degraded = [str(item.get("id")) for item in items if item.get("degraded")]
        if degraded:
            problems.append(f"{label}的 {'、'.join(degraded)} 是降级答复")
        missing = []
        for item in items:
            entry_calls = counted.get((index, str(item.get("id"))))
            calls_count = chat_calls(entry_calls, item) if entry_calls is not None else None
            if calls_count is None:
                missing.append(str(item.get("id")))
            cost = item.get("cost") or {}
            rows.append({
                "batch": index,
                "group": group,
                "round": round_no,
                "id": str(item.get("id")),
                "correct": bool(item.get("correct")),
                "silent": bool(item.get("silent_error")),
                "flagged": bool(item.get("flagged")),
                "flag_reasons": list(item.get("flag_reasons") or []),
                "backfill": item.get("backfill"),
                "steps": list(item.get("steps") or []),
                "chat_calls": calls_count,
                "model_calls": cost.get("model_calls"),
                "duration_s": cost.get("duration_s"),
                "error": item.get("error"),
            })
        if missing:
            problems.append(f"{label}的 {'、'.join(missing)} 没有记对话调用数")
        batches.append({
            "index": index,
            "group": group,
            "backfill": setting,
            "round": round_no,
            "file": name,
            "items": len(items),
            "correct": sum(1 for item in items if item.get("correct")),
            "finished_at": info.get("finished_at"),
        })
    for group in GROUPS:
        for round_no in ROUNDS:
            if seen[(group, round_no)] != 1:
                problems.append(f"{group} 第 {round_no} 轮有 {seen[(group, round_no)]} 批，应该正好 1 批")
    return problems, batches, rows


def dependent_steps(rows: Sequence[Mapping[str, Any]], group: str) -> List[Tuple[Mapping[str, Any], int, Mapping[str, Any]]]:
    """某一组的依赖步骤：(那一题的行, 第几步, 步骤)。"""
    return [
        (row, number, step)
        for row in rows
        if row["group"] == group
        for number, step in enumerate(row["steps"], start=1)
        if step.get("backfill_source") is not None
    ]


def coverage(rows: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """P1 的路径覆盖：依赖步骤里有几个有流水线的回填记录。"""
    steps = dependent_steps(rows, "P1")
    missing = [
        f"{row['id']} 第 {row['round']} 轮第 {number} 步"
        f"（path_from={step.get('path_from')!r}，backfill_path={step.get('backfill_path')!r}）"
        for row, number, step in steps
        if step.get("path_from") != "pipeline" or step.get("backfill_path") not in DEPENDENT_PATHS
    ]
    return {
        "ok": bool(steps) and not missing,
        "dependent_steps": len(steps),
        "covered": len(steps) - len(missing),
        "missing": missing,
    }


# ----------------------------------------------------------------------------
# 判据
# ----------------------------------------------------------------------------


def group_rows(rows: Sequence[Mapping[str, Any]], group: str) -> List[Mapping[str, Any]]:
    return [row for row in rows if row["group"] == group]


def judge(rows: Sequence[Mapping[str, Any]], prerequisites_ok: bool) -> Dict[str, Any]:
    """三条判据。前提没满足时照样算出数来，但 ok 一律是 None（判不了）。"""
    p0, p1 = group_rows(rows, "P0"), group_rows(rows, "P1")
    correct = sum(1 for row in p1 if row["correct"])
    silent = [f"{row['id']} 第 {row['round']} 轮" for row in p1 if row["silent"]]
    calls0 = [row["chat_calls"] for row in p0 if row["chat_calls"] is not None]
    calls1 = [row["chat_calls"] for row in p1 if row["chat_calls"] is not None]
    durations = [row["duration_s"] for row in p1 if row["duration_s"] is not None]
    median0 = statistics.median(calls0) if calls0 else None
    median1 = statistics.median(calls1) if calls1 else None
    p95 = percentile(durations, 0.95)

    a_ok = correct >= MIN_CORRECT
    b_ok = len(silent) <= MAX_SILENT
    median_ok = None if median0 is None or median1 is None else median1 <= median0 + EPS
    p95_ok = None if p95 is None else p95 <= MAX_P95_S + EPS
    c_ok = None if median_ok is None or p95_ok is None else (median_ok and p95_ok)
    result = {
        "a": {"ok": a_ok, "p1_correct": correct, "p1_items": len(p1), "threshold": MIN_CORRECT},
        "b": {"ok": b_ok, "p1_silent": len(silent), "p1_silent_items": silent, "threshold": MAX_SILENT},
        "c": {
            "ok": c_ok,
            "chat_calls_median_p0": median0,
            "chat_calls_median_p1": median1,
            "median_ok": median_ok,
            "duration_p95_p1": p95,
            "p95_threshold_s": MAX_P95_S,
            "p95_ok": p95_ok,
        },
    }
    if not prerequisites_ok:
        for verdict in result.values():
            verdict["ok"] = None
    return result


# ----------------------------------------------------------------------------
# 只报告的
# ----------------------------------------------------------------------------


def report_only(rows: Sequence[Mapping[str, Any]], baseline: Optional[Path]) -> Dict[str, Any]:
    out: Dict[str, Any] = {"by_group": {}}
    for group in GROUPS:
        steps = dependent_steps(rows, group)
        placeholder = sum(1 for _row, _number, step in steps if step.get("placeholder_before_repair") is True)
        repaired = [step for _row, _number, step in steps if (step.get("repairs") or 0) > 0]
        out["by_group"][group] = {
            "dependent_steps": len(steps),
            "first_copy": {
                "with_placeholder": placeholder,
                "rate": round(placeholder / len(steps), 4) if steps else None,
            },
            "handle_errors": dict(Counter(
                str(step.get("handle_error")) for _row, _number, step in steps if step.get("handle_error")
            ).most_common()),
            "repairs": {
                "steps_repaired": len(repaired),
                "total": sum(int(step.get("repairs") or 0) for _row, _number, step in steps),
            },
            "sql_bytes": dist([step.get("sql_bytes") for _row, _number, step in steps]),
            "paths": dict(Counter(str(row["backfill"]) for row in group_rows(rows, group)).most_common()),
        }
    out["p0_vs_1204"] = p0_consistency(rows, baseline)
    return out


def _consistency_counts(rows: Sequence[Mapping[str, Any]], flagged_of) -> Dict[str, Any]:
    return {
        "items": len(rows),
        "correct": sum(1 for row in rows if row["correct"]),
        "flagged": sum(1 for row in rows if flagged_of(row)),
        "silent": sum(1 for row in rows if row["silent"]),
        "silent_items": [f"{row['id']} 第 {row['round']} 轮" for row in rows if row["silent"]],
    }


def _as_expected(counts: Mapping[str, Any]) -> bool:
    """预期 0/15 答对、15/15 被标记。"""
    return counts["items"] == len(IDS) * len(ROUNDS) and counts["correct"] == 0 and counts["flagged"] == counts["items"]


def p0_consistency(rows: Sequence[Mapping[str, Any]], baseline: Optional[Path]) -> Dict[str, Any]:
    """P0 和 12-04 流水线组在 hard21–25 上是不是一样：都是 0/15 答对、15/15 被标记（核对环境）。"""
    p0 = _consistency_counts(group_rows(rows, "P0"), lambda row: row["backfill"] == "flagged")
    result: Dict[str, Any] = {"expected": "0/15 答对、15/15 被标记", "p0": p0, "p0_as_expected": _as_expected(p0)}
    dec04 = baseline_1204(baseline) if baseline is not None else None
    if dec04 is not None:
        counts = _consistency_counts(dec04, lambda row: "backfill_incomplete" in row["flag_reasons"])
        result["dec04"] = counts
        result["dec04_as_expected"] = _as_expected(counts)
        result["consistent"] = result["p0_as_expected"] and result["dec04_as_expected"]
    else:
        result["dec04"] = None
        result["consistent"] = None
    return result


def baseline_1204(baseline: Path) -> Optional[List[Dict[str, Any]]]:
    """12-04（第一轮）流水线组 hard 三批里 hard21–25 的结果；目录不在是 None。"""
    files = sorted((baseline / "batches").glob("*.json"))
    if not files:
        return None
    rows = []
    for path in files:
        data = _read_json(path)
        ab_batch = data.get("ab_batch") or {}
        if ab_batch.get("suite") != "hard" or (ab_batch.get("mode") or data.get("mode")) != "pipeline":
            continue
        for item in data.get("items") or []:
            if str(item.get("id")) in IDS:
                rows.append({
                    "round": ab_batch.get("round"),
                    "id": str(item.get("id")),
                    "correct": bool(item.get("correct")),
                    "silent": bool(item.get("silent_error")),
                    "flag_reasons": list(item.get("flag_reasons") or []),
                })
    return rows


# ----------------------------------------------------------------------------
# 汇总
# ----------------------------------------------------------------------------


def summarize(run_dir: Path, baseline: Optional[Path] = BASELINE_1204) -> Dict[str, Any]:
    calls, reports = load_run(run_dir)
    problems, batches, rows = collect(calls, reports)
    complete = {"ok": not problems, "problems": problems}
    covered = coverage(rows)
    prerequisites_ok = complete["ok"] and covered["ok"]
    verdicts = judge(rows, prerequisites_ok)
    met = None if not prerequisites_ok else all(verdict["ok"] for verdict in verdicts.values())

    actual_order = [(batch["group"], batch["round"]) for batch in sorted(batches, key=lambda b: b["index"])]
    groups = {}
    for group, setting in GROUPS.items():
        selected = group_rows(rows, group)
        groups[group] = {
            "backfill": setting,
            "items": len(selected),
            "correct": sum(1 for row in selected if row["correct"]),
            "silent": sum(1 for row in selected if row["silent"]),
            "flagged": sum(1 for row in selected if row["flagged"]),
            "chat_calls": dist([row["chat_calls"] for row in selected]),
            "model_calls": dist([row["model_calls"] for row in selected]),
            "duration_s": dist([row["duration_s"] for row in selected]),
        }
    pairs = []
    by_key = {(row["group"], row["round"], row["id"]): row for row in rows}
    for item_id in IDS:
        for round_no in ROUNDS:
            pair = {"id": item_id, "round": round_no}
            for group in GROUPS:
                row = by_key.get((group, round_no, item_id))
                pair[group] = None if row is None else {
                    "correct": row["correct"], "backfill": row["backfill"], "silent": row["silent"],
                    "chat_calls": row["chat_calls"], "duration_s": row["duration_s"],
                }
            pairs.append(pair)
    return {
        "script_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "case_file_sha256": hashlib.sha256(CASE_FILE.read_bytes()).hexdigest() if CASE_FILE.is_file() else None,
        "run_dir": _display(run_dir),
        "prerequisites_text": PREREQUISITES,
        "criteria_text": CRITERIA,
        "thresholds": {"min_correct": MIN_CORRECT, "max_silent": MAX_SILENT, "max_p95_s": MAX_P95_S},
        "prerequisites": {"complete": complete, "coverage": covered},
        "criteria": verdicts,
        "all_criteria_met": met,
        "decision": DECISIONS[met],
        "order": {
            "expected": [list(entry) for entry in ORDER],
            "actual": [list(entry) for entry in actual_order],
            "ok": tuple(actual_order) == ORDER,
        },
        "groups": groups,
        "report_only": report_only(rows, baseline),
        "pairs": pairs,
        "batches": batches,
    }


def _display(path: Path) -> str:
    """输出里写相对 ai-sql-agent/ 的路径，不带本机目录。"""
    try:
        return str(path.resolve().relative_to(HERE.parent))
    except ValueError:
        return path.name


# ----------------------------------------------------------------------------
# 给人看的
# ----------------------------------------------------------------------------


def _yes(ok: Optional[bool]) -> str:
    return "判不了" if ok is None else ("过" if ok else "不过")


def _num(value: Any, digits: int = 1) -> str:
    if value is None:
        return "—"
    if isinstance(value, int):
        return f"{value:,}"
    return f"{value:,.{digits}f}"


def _pct(value: Optional[float]) -> str:
    return "—" if value is None else f"{value * 100:.1f}%"


def render(stats: Mapping[str, Any]) -> str:
    pre, crit, groups = stats["prerequisites"], stats["criteria"], stats["groups"]
    lines = [
        "# 句柄回填真跑：汇总和判据",
        "",
        f"- 结果目录：`{stats['run_dir']}`",
        f"- 统计脚本 sha256：`{stats['script_sha256']}`",
        f"- 题集 sha256（hard_cases_bizdb.json）：`{stats['case_file_sha256']}`",
        "",
        f"**结论：{stats['decision']}**",
        "",
        "## 前提",
        "",
        f"- §8.1 三条腿：{PREREQUISITES['legs']}",
        f"- 6 批完整：{_yes(pre['complete']['ok'])}"
        + ("" if pre["complete"]["ok"] else "——" + "；".join(pre["complete"]["problems"])),
        f"- P1 路径覆盖：{_yes(pre['coverage']['ok'])}（依赖步骤 {pre['coverage']['dependent_steps']} 个，"
        f"有流水线记录的 {pre['coverage']['covered']} 个）"
        + ("" if not pre["coverage"]["missing"] else "；缺：" + "、".join(pre["coverage"]["missing"])),
        "",
        "## 判据",
        "",
        "| 判据 | 内容 | 测得 | 结果 |",
        "|---|---|---|---|",
        f"| a | {CRITERIA['a']} | P1 答对 {crit['a']['p1_correct']}/{crit['a']['p1_items']} | {_yes(crit['a']['ok'])} |",
        f"| b | {CRITERIA['b']} | P1 静默错误 {crit['b']['p1_silent']} 条"
        + (f"（{'、'.join(crit['b']['p1_silent_items'])}）" if crit["b"]["p1_silent_items"] else "")
        + f" | {_yes(crit['b']['ok'])} |",
        f"| c | {CRITERIA['c']} | 每题对话调用中位数 P0 {_num(crit['c']['chat_calls_median_p0'])}、"
        f"P1 {_num(crit['c']['chat_calls_median_p1'])}；P1 耗时 p95 {_num(crit['c']['duration_p95_p1'])} 秒 | "
        f"{_yes(crit['c']['ok'])} |",
        "",
        "## 两组",
        "",
        "| 组 | --backfill | 题次 | 答对 | 静默错误 | 有风险提示 | 对话调用 中位 / p95 | 耗时 中位 / p95（秒） |",
        "|---|---|---:|---:|---:|---:|---|---|",
    ]
    for group, block in groups.items():
        calls, duration = block["chat_calls"], block["duration_s"]
        lines.append(
            f"| {group} | {block['backfill']} | {block['items']} | {block['correct']} | {block['silent']} | "
            f"{block['flagged']} | {_num(calls.get('median'))} / {_num(calls.get('p95'))} | "
            f"{_num(duration.get('median'))} / {_num(duration.get('p95'))} |"
        )
    only = stats["report_only"]
    lines += [
        "",
        "## 只报告、不作判据",
        "",
        "| 组 | 依赖步骤 | 首次照抄率 | 句柄报错 | 修复（步数 / 次数） | SQL 字节 中位 / 最大 | 每题路径 |",
        "|---|---:|---|---|---|---|---|",
    ]
    for group, block in only["by_group"].items():
        first = block["first_copy"]
        errors = "、".join(f"{code} {count}" for code, count in block["handle_errors"].items()) or "无"
        paths = "、".join(f"{path} {count}" for path, count in block["paths"].items()) or "—"
        sizes = block["sql_bytes"]
        lines.append(
            f"| {group} | {block['dependent_steps']} | {_pct(first['rate'])}（{first['with_placeholder']}） | "
            f"{errors} | {block['repairs']['steps_repaired']} / {block['repairs']['total']} | "
            f"{_num(sizes.get('median'), 0)} / {_num(sizes.get('max'), 0)} | {paths} |"
        )
    consistency = only["p0_vs_1204"]
    p0, dec04 = consistency["p0"], consistency.get("dec04")
    lines += [
        "",
        f"P0 和 12-04 是否一致（预期 {consistency['expected']}）："
        f"P0 答对 {p0['correct']}/{p0['items']}、被标记 {p0['flagged']}/{p0['items']}；"
        + (
            f"12-04 答对 {dec04['correct']}/{dec04['items']}、被标记 {dec04['flagged']}/{dec04['items']}；"
            if dec04 else "12-04 的结果没读到；"
        )
        + f"一致：{'—' if consistency['consistent'] is None else ('是' if consistency['consistent'] else '否')}。",
    ]
    if p0["silent_items"]:
        lines.append(
            f"**P0 出了静默错误（PR0 的问题，另外报告）：{'、'.join(p0['silent_items'])}。**"
        )
    order = stats["order"]
    lines += [
        "",
        f"批次顺序：{'和 §8.2 一致' if order['ok'] else '和 §8.2 不一致'}"
        f"（{' → '.join(f'{g} 第 {r} 轮' for g, r in order['actual']) or '没有'}）。",
        "",
        "## 逐题",
        "",
        "| 题 | 轮 | P0 | P1 |",
        "|---|---:|---|---|",
    ]
    for pair in stats["pairs"]:
        cells = []
        for group in GROUPS:
            outcome = pair.get(group)
            if outcome is None:
                cells.append("没跑")
                continue
            mark = "对" if outcome["correct"] else ("错（静默）" if outcome["silent"] else "错")
            cells.append(f"{mark} · {outcome['backfill']} · {_num(outcome['chat_calls'])} 次 · {_num(outcome['duration_s'])} 秒")
        lines.append(f"| {pair['id']} | {pair['round']} | {cells[0]} | {cells[1]} |")
    return "\n".join(lines) + "\n"


def exit_code(stats: Mapping[str, Any]) -> int:
    met = stats["all_criteria_met"]
    return EXIT_NO_CONCLUSION if met is None else (EXIT_MET if met else EXIT_NOT_MET)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="句柄回填真跑（P0 / P1）的汇总和判据（§8.3）")
    parser.add_argument("run_dir", help="包装脚本的输出目录（ab-calls.json + batches/）")
    parser.add_argument(
        "--baseline",
        default=str(BASELINE_1204),
        help="12-04 那一轮的结果目录，核对 P0 用（默认 benchmark/baseline/2026-12-04）",
    )
    parser.add_argument("--out", help="写到哪个目录，默认写回 run_dir")
    args = parser.parse_args(argv)
    run_dir = Path(args.run_dir)
    try:
        stats = summarize(run_dir, Path(args.baseline) if args.baseline else None)
    except InputError as exc:
        print(f"[句柄回填统计] 读不了 {run_dir.name}：{exc}", file=sys.stderr)
        return EXIT_INPUT
    out = Path(args.out) if args.out else run_dir
    out.mkdir(parents=True, exist_ok=True)
    (out / "backfill-ab-stats.json").write_text(
        json.dumps(stats, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    text = render(stats)
    (out / "backfill-ab-stats.md").write_text(text, encoding="utf-8")
    print(text)
    return exit_code(stats)


if __name__ == "__main__":
    sys.exit(main())
