"""
评测运行报告：每次运行都写一份，逐题 × 逐轮。

以前门禁通过时不写任何文件，`run_benchmark` 也只在给了 `--output` 时才写；要拿两次运行
逐题比（`benchmark.compare`），或者事后查某一轮哪题错了、花了多少，都没有东西可查。

写在哪：`--output` 指定的路径；不指定就写到当前目录的 `runtime_data/benchmark/` 下
（`<UTC 时间>-<套件>-<模式>.json`），和没跑完时的 `runtime_data/*_incomplete_*.json`
放在同一个不入库的目录里。`benchmark/baseline/` 只放人工挑过的基线，跑出来的报告不往那里写。

格式（`kind` / `version` 两个字段标明）：

- 顶层：套件、模式、题集、选项、提交号、模型配置（不含 Key 和地址）、轮数、`summary`；
- `summary`：准确率均值和各轮值、pass^k、分组准确率、静默错误率、成本汇总；
- `rounds[]`：每一轮一份 `BenchmarkReport.to_dict()`，里面 `items[]` 是逐题结果，
  每题带 `cost`（`benchmark.cost`）和 `loop_trace`（循环模式的轨迹摘要，流水线为空）；
- `golden_replay: true`：只在金标轨迹回放时有——工具循环的 `run_benchmark --smoke --mode loop`，流水线的
  `benchmark.golden_pipeline`。按脚本回放、没调模型，分数不代表模型水平，`benchmark.compare` 遇到它拒绝比较。

门禁另有 `gate`（阈值、测得值、逐项判定）和 `holdout`（每轮留出集的逐题结果）。
"""
from __future__ import annotations

import json
import statistics
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

from benchmark.cost import summarize_costs
from benchmark.runner import GROUP_ORDER, BenchmarkReport, accuracy_group

REPORT_KIND = "ai-sql-agent/benchmark-run"
REPORT_VERSION = 1
REPORT_DIR = Path("runtime_data") / "benchmark"


def utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def default_report_path(suite: str, mode: str, variant: str = "") -> Path:
    """`runtime_data/benchmark/<UTC 时间>-<套件>[-<变体>]-<模式>.json`；同一秒里重名时加序号。"""
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    stem = "-".join(part for part in (stamp, suite, variant, mode) if part)
    target = REPORT_DIR / f"{stem}.json"
    number = 2
    while target.exists():
        target = REPORT_DIR / f"{stem}-{number}.json"
        number += 1
    return target


def write_report(payload: Mapping[str, Any], output: Optional[str], *, suite: str, mode: str,
                 variant: str = "") -> Path:
    """写报告，返回写到了哪里。"""
    target = Path(output) if output else default_report_path(suite, mode, variant)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(payload, ensure_ascii=False, indent=1, default=str), encoding="utf-8"
    )
    return target


def pass_hat_k(rounds: Sequence[BenchmarkReport]) -> Dict[str, Any]:
    """
    pass^k：k 轮都答对的题占比，k 是跑完的轮数。

    和均值一起看：均值是「随便问一次答对的概率」，pass^k 是「同一个问题问 k 次都答对的概率」。
    均值高、pass^k 低，说明答对的那些题不稳，换个时候再问就可能错。k = 1 时两者相等。

    只算每一轮都跑到的题（没跑完的轮次不会进到这里，所以通常就是全部题）。`unstable` 是有的轮
    对、有的轮错的题。
    """
    k = len(rounds)
    if not k:
        return {"k": 0, "items": 0, "all_correct": 0, "value": None, "by_group": {}, "unstable": []}
    by_round = [{item.item_id: item for item in report.items} for report in rounds]
    shared = set(by_round[0]).intersection(*by_round[1:])
    ids = [item.item_id for item in rounds[0].items if item.item_id in shared]
    correct_rounds = {item_id: sum(1 for items in by_round if items[item_id].correct) for item_id in ids}

    by_group: Dict[str, Dict[str, Any]] = {}
    for item_id in ids:
        group = by_group.setdefault(
            accuracy_group(by_round[0][item_id].category), {"items": 0, "all_correct": 0}
        )
        group["items"] += 1
        group["all_correct"] += correct_rounds[item_id] == k
    for group in by_group.values():
        group["value"] = round(group["all_correct"] / group["items"], 4)

    all_correct = sum(1 for item_id in ids if correct_rounds[item_id] == k)
    return {
        "k": k,
        "items": len(ids),
        "all_correct": all_correct,
        "value": round(all_correct / len(ids), 4) if ids else None,
        "by_group": {name: by_group[name] for name in GROUP_ORDER if name in by_group},
        "unstable": [item_id for item_id in ids if 0 < correct_rounds[item_id] < k],
    }


def _series(values: Sequence[float]) -> Dict[str, Any]:
    return {
        "mean": round(statistics.fmean(values), 4) if values else None,
        "min": round(min(values), 4) if values else None,
        "max": round(max(values), 4) if values else None,
        "rounds": [round(value, 4) for value in values],
    }


def summarize_rounds(rounds: Sequence[BenchmarkReport]) -> Dict[str, Any]:
    """几轮放在一起的汇总：各项指标的均值和逐轮值、pass^k、全部题 × 全部轮的成本。"""
    grouped: Dict[str, List[float]] = {}
    for report in rounds:
        for group, value in report.grouped_accuracy().items():
            grouped.setdefault(group, []).append(value)
    return {
        "accuracy": _series([report.accuracy for report in rounds]),
        "pass_k": pass_hat_k(rounds),
        "grouped_accuracy": {group: _series(values) for group, values in grouped.items()},
        "silent_error_rate": _series([report.silent_error_rate for report in rounds]),
        "false_alarm_rate": _series([report.false_alarm_rate for report in rounds]),
        "column_recall": _series([report.column_recall for report in rounds]),
        "cost": summarize_costs(item.cost for report in rounds for item in report.items),
    }


def model_setup() -> Dict[str, Any]:
    """
    这次跑用的模型配置：协议、接口形态、两个模型名、配置来源。**不含 Key 和地址。**

    A/B 两组必须是同一套模型设置；报告里不记，事后就没法确认。
    """
    from ai_sql_agent.core import get_settings

    settings = get_settings()
    return {
        "credentials": bool(settings.has_model_credentials),
        "provider": settings.model_provider,
        "api_mode": settings.openai_api_mode if settings.model_provider == "openai" else "messages",
        "chat_model": settings.chat_model,
        "coder_model": settings.coder_model,
        "source": "console" if (settings.page_store or {}).get("values") else "server",
        "embedding_backend": settings.embedding_backend,
    }


def git_revision() -> Dict[str, Any]:
    """当前提交号，以及工作区有没有没提交的改动。取不到（没有 git、不在仓库里）时为空。"""
    here = Path(__file__).resolve().parent

    def git(*args: str) -> Optional[str]:
        try:
            done = subprocess.run(
                ["git", *args], cwd=here, capture_output=True, text=True, timeout=10, check=False
            )
        except (OSError, subprocess.SubprocessError):
            return None
        return done.stdout if done.returncode == 0 else None

    commit = (git("rev-parse", "HEAD") or "").strip()
    if not commit:
        return {"commit": "", "dirty": None}
    status = git("status", "--porcelain", "--untracked-files=no")
    return {"commit": commit, "dirty": bool(status.strip()) if status is not None else None}


def build_run_report(
    *,
    suite: str,
    mode: str,
    rounds: Sequence[BenchmarkReport],
    rounds_planned: int,
    started_at: str,
    dataset: str = "",
    smoke: bool = False,
    options: Optional[Mapping[str, Any]] = None,
    extra: Optional[Mapping[str, Any]] = None,
    golden_replay: bool = False,
) -> Dict[str, Any]:
    """组一份运行报告（格式见模块说明）。`golden_replay` 只在为真时写进报告，别的报告格式不变。"""
    payload: Dict[str, Any] = {
        "kind": REPORT_KIND,
        "version": REPORT_VERSION,
        "suite": suite,
        "mode": mode,
        "smoke": smoke,
        "dataset": dataset,
        "options": dict(options or {}),
        "started_at": started_at,
        "finished_at": utc_now(),
        "revision": git_revision(),
        "model": model_setup(),
        "rounds_planned": rounds_planned,
        "rounds_completed": len(rounds),
        "summary": summarize_rounds(rounds),
        "rounds": [{"round": number, **report.to_dict()} for number, report in enumerate(rounds, 1)],
    }
    if golden_replay:
        payload["golden_replay"] = True
    payload.update(extra or {})
    return payload


def describe_pass_k(pass_k: Mapping[str, Any]) -> str:
    """pass^k 那一行，跟在准确率均值后面。"""
    k, value = pass_k.get("k", 0), pass_k.get("value")
    if not k or value is None:
        return "pass^k：没有可算的题"
    return (
        f"pass^{k}（{k} 轮都答对）: {value:.2%}"
        f"（{pass_k['all_correct']}/{pass_k['items']}，不稳的题 {len(pass_k.get('unstable') or [])} 道）"
    )


def relative_dataset(path: Optional[str | Path]) -> str:
    """报告里记的题集路径：在 ai-sql-agent/ 下面的写相对路径，免得报告里带上本机目录。"""
    if not path:
        return ""
    resolved = Path(str(path)).resolve()
    root = Path(__file__).resolve().parents[1]
    try:
        return str(resolved.relative_to(root))
    except ValueError:
        return resolved.name
