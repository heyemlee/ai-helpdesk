"""
回填的触发审计（设计稿 pipeline-large-intermediate §8.1 第 3 条 b，不回归证明的数据层）。

句柄引用只在「上一步结果里某一列超过 50 个取值」时才会给（`_MAX_BACKFILL_LITERALS`）。一列去重后的取值数
不会超过行数，所以只有**不是最后一步、又超过 50 行**的步骤，才可能让下一步拿到引用；其余的步骤，开关开不开，
回填文本都一字不差。这个脚本扫三轮 A/B 入库的全部批次，把这样的步骤按题列出来。

两种模式都扫：流水线的步骤是计划里的一步，循环的步骤是它执行过的一条 SQL，都只看非最后一步（最后一步的结果
不再回填给谁）。只读入库的批次文件（`<轮>/batches/*.json`，每份是一批的 `BenchmarkReport.to_dict()`），
不联网、不调模型、不读设置，重跑结果一样。

用法（在 ai-sql-agent/ 下）：
    python -m benchmark.backfill_audit
    python -m benchmark.backfill_audit --round 2026-12-04 --json
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

BASELINE = Path(__file__).parent / "baseline"

AB_ROUNDS = ("2026-12-04", "2026-12-07", "2026-12-08")
"""三轮 A/B（流水线对循环）入库的结果。"""

BACKFILL_LIMIT = 50
"""一列最多给多少个字面量（同 `text2sql_pipeline._MAX_BACKFILL_LITERALS`）；超过它才会给引用。"""


def scan(
    root: Path = BASELINE,
    rounds: Sequence[str] = AB_ROUNDS,
    limit: int = BACKFILL_LIMIT,
) -> Dict[str, Any]:
    """扫 root 下各轮的批次，返回扫了多少、哪些步骤够得着引用档（不是最后一步、超过 limit 行）。"""
    scanned: List[Dict[str, Any]] = []
    triggers: List[Dict[str, Any]] = []
    for name in rounds:
        files = sorted((Path(root) / name / "batches").glob("*.json"))
        if not files:
            raise FileNotFoundError(f"{Path(root) / name / 'batches'} 下没有批次文件")
        counts = {"round": name, "batches": len(files), "items": 0, "steps": 0}
        for path in files:
            data = json.loads(path.read_text(encoding="utf-8"))
            mode = (data.get("ab_batch") or {}).get("mode") or data.get("mode") or ""
            for item in data.get("items") or []:
                trace = item.get("steps") or []
                counts["items"] += 1
                counts["steps"] += len(trace)
                for number, step in enumerate(trace[:-1], start=1):
                    rows = int(step.get("row_count") or 0)
                    if rows > limit:
                        triggers.append({
                            "id": str(item.get("id")),
                            "round": name,
                            "batch": path.stem,
                            "mode": mode,
                            "step": number,
                            "steps": len(trace),
                            "row_count": rows,
                            "database": step.get("database") or "",
                        })
        scanned.append(counts)
    return {
        "root": _display(Path(root)),
        "limit": limit,
        "rounds": scanned,
        "batches": sum(entry["batches"] for entry in scanned),
        "items": sum(entry["items"] for entry in scanned),
        "steps": sum(entry["steps"] for entry in scanned),
        "triggers": triggers,
        "triggered_ids": sorted({trigger["id"] for trigger in triggers}),
    }


def by_item(triggers: Sequence[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """按题汇总：几次、两种模式各几次、第几步、多少行、哪个库。"""
    summary: Dict[str, Dict[str, Any]] = {}
    for trigger in triggers:
        entry = summary.setdefault(
            trigger["id"],
            {"count": 0, "modes": Counter(), "steps": set(), "rows": set(), "databases": set()},
        )
        entry["count"] += 1
        entry["modes"][trigger["mode"]] += 1
        entry["steps"].add(trigger["step"])
        entry["rows"].add(trigger["row_count"])
        entry["databases"].add(trigger["database"])
    return {item_id: summary[item_id] for item_id in sorted(summary)}


def render(result: Dict[str, Any]) -> str:
    """给人看的结果（PR 描述里贴的就是它）。"""
    limit = result["limit"]
    rounds = "、".join(f"{entry['round']}（{entry['batches']} 批）" for entry in result["rounds"])
    lines = [
        f"回填触发审计：非最后一步超过 {limit} 行的步骤（只有它们的下一步可能有列超过 {limit} 个取值、拿到引用）",
        f"扫了 {result['root']} 下 {len(result['rounds'])} 轮：{rounds}，共 {result['batches']} 批、"
        f"{result['items']:,} 个题次、{result['steps']:,} 个步骤。",
    ]
    summary = by_item(result["triggers"])
    if not summary:
        lines.append(f"没有一个非最后一步超过 {limit} 行：开关开不开，这些批次里的回填都一字不差。")
        return "\n".join(lines)
    lines += ["", "| 题 | 次数 | 流水线 / 循环 | 第几步 | 行数 | 库 |", "|---|---:|---|---|---|---|"]
    for item_id, entry in summary.items():
        modes = f"{entry['modes'].get('pipeline', 0)} / {entry['modes'].get('loop', 0)}"
        lines.append(
            f"| {item_id} | {entry['count']} | {modes} | {_join(entry['steps'])} | "
            f"{_join(entry['rows'])} | {_join(entry['databases'])} |"
        )
    lines += [
        "",
        f"触发的题：{'、'.join(summary)}（{len(summary)} 道题、{len(result['triggers'])} 个步骤）。"
        f"其余题次的每个非最后一步都不超过 {limit} 行，够不着引用档。",
    ]
    return "\n".join(lines)


def _join(values) -> str:
    return "、".join(str(value) for value in sorted(values))


def _display(path: Path) -> str:
    """报告里写相对 ai-sql-agent/ 的路径，免得带上本机目录。"""
    try:
        return str(path.resolve().relative_to(Path(__file__).resolve().parents[1]))
    except ValueError:
        return path.name


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="回填触发审计：扫 A/B 批次里非最后一步超过 50 行的步骤")
    parser.add_argument("--root", default=str(BASELINE), help="基线目录，默认 benchmark/baseline")
    parser.add_argument(
        "--round",
        action="append",
        dest="rounds",
        help=f"只扫这一轮（目录名，可给多次）；默认三轮 A/B：{'、'.join(AB_ROUNDS)}",
    )
    parser.add_argument("--limit", type=int, default=BACKFILL_LIMIT, help="行数超过多少算够得着（默认 50）")
    parser.add_argument("--json", action="store_true", help="输出 JSON（逐个步骤），不输出表格")
    args = parser.parse_args(argv)
    try:
        result = scan(Path(args.root), args.rounds or AB_ROUNDS, args.limit)
    except (FileNotFoundError, json.JSONDecodeError) as exc:
        print(f"[触发审计] {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=1) if args.json else render(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
