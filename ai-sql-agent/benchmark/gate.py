from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from statistics import mean

from ai_sql_agent.core import get_settings
from benchmark.cost import describe_costs
from benchmark.report import (
    build_run_report,
    describe_pass_k,
    relative_dataset,
    summarize_rounds,
    utc_now,
    write_report,
)
from benchmark.run_benchmark import SMOKE_IDS
from benchmark.runner import (
    ABORT_MODEL_ACCESS,
    ABORT_SUMMARY,
    EXIT_INCOMPLETE,
    MODES,
    BenchmarkIncomplete,
    BenchmarkRunner,
    check_mode,
    describe_degraded,
    run_holdout_recall,
    save_incomplete,
)

"""
发布门禁：每次发布前跑评测，任一指标未达「企业落地合理线」即退出非 0，阻断发布。

卡四项主指标 + 三项对偶护栏（阈值与依据见 thresholds.json / README.md）：

    字段召回率（评测集 / 留出集）  越高越好，护栏：平均进图字段占比
    单库执行准确率                越高越好
    跨库执行准确率                越高越好
    静默错误率                    越低越好，护栏：风险提示误报率

护栏的作用是堵住「刷指标」的路：召回率可以靠全量召回刷满，
静默错误率可以靠把每条结果都标成可疑刷到 0，两者都等于没做。

用法：
    python -m benchmark.gate            # 有 API Key：跑完整 150 条 + 留出集，用 full 阈值
    python -m benchmark.gate --smoke    # 离线：跑冒烟子集，用 smoke 阈值

每次跑完（通过或未达标）都写一份运行报告（`benchmark/report.py`）：逐题 × 逐轮的结果和成本，
外加 `gate`（阈值、测得值、逐项判定）和 `holdout`（每轮留出集的逐题结果）。报告里的 pass^k、
成本只是记下来，不参与判定。
"""


def _passes(value: float, rule: dict) -> bool:
    if "min" in rule and value < rule["min"]:
        return False
    if "max" in rule and value > rule["max"]:
        return False
    return True


def _format_rule(rule: dict) -> str:
    if "min" in rule:
        return f">= {rule['min']:.2%}"
    return f"<= {rule['max']:.2%}"


def _abort_incomplete(*, output, rounds, samples, report=None, holdout=None, mode="pipeline") -> int:
    """
    门禁中途停下（模型凭证不可用，或者某一题的模型调用失败）。**不判定**：既不是通过，
    也不是未达标。

    已完成的轮次与这一轮跑完的部分存下来备查；退出码与「未达标」（1）、
    「没法跑」（2）都不同，CI 不会把它读成任何一种结论。
    """
    blocks = (holdout.blocks if holdout is not None else None) or (
        report.abort_detail if report is not None else []
    )
    reason = (holdout.reason if holdout is not None else None) or (
        report.abort_reason if report is not None else ""
    ) or ABORT_MODEL_ACCESS
    payload = {
        "mode": mode,
        "abort_reason": reason,
        "abort_detail": blocks,
        "rounds_planned": rounds,
        "rounds_completed": min((len(v) for v in samples.values()), default=0),
        "completed_round_values": samples,
        "partial_round": report.to_dict() if report is not None else None,
        "partial_holdout": holdout.to_dict() if holdout is not None else None,
    }
    target = save_incomplete(payload, output, "gate")
    where = (
        f"留出集 {holdout.completed}/{holdout.planned} 条"
        if holdout is not None
        else f"评测集 {report.total}/{report.planned_total} 条"
    )
    print(f"[gate] 未完成：{ABORT_SUMMARY.get(reason, reason)}，门禁在{where}处停止。", file=sys.stderr)
    for block in blocks:
        if block.get("scope") == "item":
            print(f"[gate] {describe_degraded(block)}。", file=sys.stderr)
            continue
        print(
            f"[gate] 已知故障：{block.get('reason')}（范围 {block.get('scope')}，自 {block.get('since')}）",
            file=sys.stderr,
        )
    print(f"[gate] 已完成的部分已写入 {target}（标注 incomplete）。", file=sys.stderr)
    print("[gate] 本次不判定：没有通过，也不构成未达标。不会自动补跑。", file=sys.stderr)
    return EXIT_INCOMPLETE


def main() -> int:
    parser = argparse.ArgumentParser(description="AI SQL Agent 发布评测门禁")
    parser.add_argument("--smoke", action="store_true", help="离线冒烟模式")
    parser.add_argument(
        "--allow-degrade",
        action="store_true",
        help=(
            "允许静默降级：没有模型凭证时自动转冒烟、缺指标时跳过比较。"
            "**只给本地自查用**——发布门禁必须直接失败，否则一次凭证配错就会"
            "把「跑了 4 条冒烟」当成「通过了发布门禁」。"
        ),
    )
    parser.add_argument(
        "--repeat",
        type=int,
        default=1,
        help=(
            "跑 N 轮取均值再判定。模型输出不确定，单次跑分不足以判断达标与否——"
            "实测同一份代码、同一批 25 条跨库题，准确率在 16%%~36%% 之间波动。"
            "**发布门禁建议用 --repeat 3**；默认 1 只适合本地快速自查。"
        ),
    )
    parser.add_argument(
        "--thresholds",
        default=str(Path(__file__).parent / "thresholds.json"),
    )
    parser.add_argument(
        "--partial-output",
        help=(
            "门禁中途停下（模型凭证不可用）时，把已完成的部分写到哪里。"
            "不指定则写到 runtime_data/gate_incomplete_<时间>.json。"
        ),
    )
    parser.add_argument(
        "--mode",
        choices=MODES,
        default="pipeline",
        help=(
            "查询模式，记进报告。pipeline 是流水线；loop 是工具循环（同 AI_SQL_AGENT_MODE=loop），"
            "要调真实模型：没有模型凭证时直接失败，--smoke 和 --allow-degrade 也一样。"
        ),
    )
    parser.add_argument(
        "--output",
        help=(
            "跑完时的运行报告写到哪里（通过、未达标都写）。不指定则写到 runtime_data/benchmark/"
            "<UTC 时间>-gate-<模式>.json。没跑完时写的是 --partial-output 那一份。"
        ),
    )
    args = parser.parse_args()
    try:
        check_mode(args.mode)
    except ValueError as exc:
        parser.error(str(exc))

    # 必须用 Settings，否则配在 .env 里的凭证会被漏掉，
    # 门禁只跑 4 条冒烟就放行，给出虚假信心。
    has_credentials = get_settings().has_model_credentials
    if args.mode == "loop" and not has_credentials:
        # 工具循环没有离线 Mock：没凭证时每一题都走 _degrade，冒烟也一样，降级成冒烟也救不了
        print(
            "[gate] --mode loop 要调真实模型（工具循环没有离线 Mock），当前没有模型凭证，"
            "--smoke 和 --allow-degrade 也不行。\n"
            "[gate] 离线只能验管道：python -m benchmark.run_benchmark --smoke --mode loop（金标轨迹回放）。",
            file=sys.stderr,
        )
        return 2
    if not args.smoke and not has_credentials:
        if not args.allow_degrade:
            # 这里以前是「自动降级为冒烟门禁」并继续。降级本身不是问题，
            # **静默**才是：CI 日志里那行 stderr 没人看，而退出码是 0，
            # 于是「没配上凭证」和「通过了发布门禁」长得一模一样。
            print(
                "[gate] 未配置模型凭证，无法跑完整门禁。\n"
                "[gate] 发布门禁不做静默降级：要跑冒烟请显式加 --smoke，"
                "本地自查可以加 --allow-degrade。",
                file=sys.stderr,
            )
            return 2
        print("[gate] 未配置模型凭证，按 --allow-degrade 降级为冒烟门禁", file=sys.stderr)
    smoke = args.smoke or not has_credentials

    thresholds_config = json.loads(
        Path(args.thresholds).read_text(encoding="utf-8")
    )
    thresholds = thresholds_config["smoke" if smoke else "full"]

    runner = BenchmarkRunner(mode=args.mode)
    rounds = max(1, args.repeat)
    samples: dict = {}
    started_at = utc_now()
    reports, holdout_rounds = [], []

    for trial in range(rounds):
        report = runner.run(ids=SMOKE_IDS if smoke else None)
        if report.incomplete:
            return _abort_incomplete(
                output=args.partial_output, rounds=rounds, samples=samples, report=report,
                mode=args.mode,
            )
        values = dict(report.grouped_accuracy())
        values["column_recall"] = report.column_recall
        values["avg_column_ratio"] = report.avg_column_ratio
        values["silent_error_rate"] = report.silent_error_rate
        values["false_alarm_rate"] = report.false_alarm_rate
        values["recall_gap"] = report.recall_gap
        # 留出集只测检索，单独跑（40 条口语问法，不参与任何调参）
        if "holdout_recall" in thresholds:
            holdout_rows: list = []
            try:
                values["holdout_recall"] = run_holdout_recall(
                    runner.pipeline, access_check=runner.access_check, rows_out=holdout_rows
                )
            except BenchmarkIncomplete as exc:
                return _abort_incomplete(
                    output=args.partial_output,
                    rounds=rounds,
                    samples=samples,
                    report=report,
                    holdout=exc,
                    mode=args.mode,
                )
            holdout_rounds.append(
                {"round": trial + 1, "recall": values["holdout_recall"], "items": holdout_rows}
            )
        reports.append(report)
        for key, value in values.items():
            samples.setdefault(key, []).append(value)
        if rounds > 1:
            print(f"[gate] 第 {trial + 1}/{rounds} 轮完成", flush=True)

    measured = {key: mean(values) for key, values in samples.items()}

    print(f"[gate] 模式：{'smoke' if smoke else 'full'}  轮次：{rounds}  查询模式：{args.mode}")
    if rounds == 1 and not smoke:
        print(
            "[gate] ⚠️ 单轮判定。模型输出不确定，单次跑分不足以判断达标与否，"
            "发布前请用 --repeat 3。",
            file=sys.stderr,
        )
    passed = True
    checks = []
    for group, rule in thresholds.items():
        value = measured.get(group)
        if value is None:
            # 「未测得」以前是跳过。一个测不出来的指标和一个不达标的指标，
            # 对「能不能发布」这个问题是同一个答案：不知道就是不能发。
            print(f"[gate] {rule.get('label', group)}: 未测得", file=sys.stderr)
            if not args.allow_degrade:
                passed = False
            checks.append({"metric": group, "rule": rule, "value": None, "status": "missing"})
            continue
        ok = _passes(value, rule)
        passed = passed and ok
        checks.append(
            {"metric": group, "rule": rule, "value": value, "status": "pass" if ok else "fail"}
        )
        spread = ""
        series = samples.get(group, [])
        if len(series) > 1:
            # 区间必须打出来：均值达标但区间下沿在线下，说明只是这次运气好
            spread = f"  区间 [{min(series):.2%}, {max(series):.2%}]"
        print(
            f"[gate] {rule.get('label', group)}: "
            f"{value:.2%} ({_format_rule(rule)}) {'PASS' if ok else 'FAIL'}{spread}"
        )

    # 下面这些只是记下来：pass^k 和成本不进阈值，不改变判定
    summary = summarize_rounds(reports)
    if rounds > 1:
        print(f"[gate] {describe_pass_k(summary['pass_k'])}——只报告，不进门禁")
    for line in describe_costs(summary["cost"], credentials=has_credentials):
        print(f"[gate] {line}")
    exit_code = 0 if passed else 1
    payload = build_run_report(
        suite="gate",
        mode=args.mode,
        rounds=reports,
        rounds_planned=rounds,
        started_at=started_at,
        dataset="benchmark/dataset.json",
        smoke=smoke,
        options={"allow_degrade": args.allow_degrade},
        extra={
            "gate": {
                "profile": "smoke" if smoke else "full",
                "thresholds_file": relative_dataset(args.thresholds),
                "thresholds": thresholds,
                "measured": measured,
                "series": samples,
                "checks": checks,
                "passed": passed,
                "exit_code": exit_code,
            },
            "holdout": holdout_rounds,
        },
    )
    target = write_report(
        payload, args.output, suite="gate", mode=args.mode, variant="smoke" if smoke else ""
    )
    print(f"[gate] 报告已写入 {target}")

    if not passed:
        print("[gate] 未达企业落地合理线，阻断发布", file=sys.stderr)
        return exit_code

    print("[gate] 通过发布门禁")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
