from __future__ import annotations

import argparse
import sys

from ai_sql_agent.core import get_settings
from benchmark.backfill import BACKFILL_SETTINGS, check_backfill, path_counts
from benchmark.cost import describe_costs, summarize_costs
from benchmark.report import (
    build_run_report,
    describe_pass_k,
    pass_hat_k,
    relative_dataset,
    utc_now,
    write_report,
)
from benchmark.hard import HARD_CASE_FILES, case_file_summary
from benchmark.runner import (
    ABORT_MODEL_ACCESS,
    ABORT_MODEL_UNAVAILABLE,
    ABORT_SUMMARY,
    EXIT_INCOMPLETE,
    HARD_CATEGORIES,
    MISMATCH_LABELS,
    MODES,
    BenchmarkRunner,
    check_mode,
    describe_degraded,
    save_incomplete,
)

# 离线冒烟子集：Mock 模型可以正确处理的样例（单库 + 跨库各一条）。
# 完整 150 条评测需要配置模型凭证（OPENAI_API_KEY / ANTHROPIC_API_KEY）走真实模型。
SMOKE_IDS = ["q003", "q010", "q046", "q101"]
"""
离线冒烟子集：Mock 模型能正确处理的样例，覆盖单表 / 多表 join / 跨库三类。

`--smoke --mode loop` 跑的也是这四条，但循环没有 Mock：按 `benchmark.golden_loop` 的金标轨迹回放，
每条都有一份脚本（加题要同时加脚本，有测试盯着）。
"""

EXIT_GOLDEN_FAILED = 1
"""金标轨迹有题没答对：循环没调模型，错的只能是管道。"""


def _report_incomplete(report, *, output, completed_rounds=None, rounds_planned=1, mode="pipeline") -> int:
    """
    评测中途停下（模型凭证不可用，或者某一题的模型调用失败）：把已完成的部分存下来，
    说明没有结论，返回非零。

    不打印准确率汇总——只跑了一部分的数字摆在那里，早晚会被人当成结果引用。
    """
    summary = ABORT_SUMMARY.get(report.abort_reason, ABORT_SUMMARY[ABORT_MODEL_ACCESS])
    payload = {
        "mode": mode,
        "abort_reason": report.abort_reason,
        "abort_detail": report.abort_detail,
        "rounds_planned": rounds_planned,
        "rounds_completed": len(completed_rounds or []),
        "completed_rounds": completed_rounds or [],
        "partial_round": report.to_dict(),
    }
    target = save_incomplete(payload, output, "benchmark")
    print("=" * 60, file=sys.stderr)
    print(
        f"[未完成] {summary}，评测已停止：这一轮跑完 {report.total}/{report.planned_total} 条"
        + (f"，此前完整跑完 {len(completed_rounds)}/{rounds_planned} 轮" if rounds_planned > 1 else "")
        + "。",
        file=sys.stderr,
    )
    for block in report.abort_detail:
        if block.get("scope") == "item":
            print(f"[未完成] {describe_degraded(block)}。", file=sys.stderr)
            continue
        print(
            f"[未完成] 已知故障：{block.get('reason')}（范围 {block.get('scope')}"
            + (f"，模型 {block.get('model')}" if block.get("model") else "")
            + f"，自 {block.get('since')}）",
            file=sys.stderr,
        )
    print(f"[未完成] 已完成的部分已写入 {target}（标注 incomplete，不能当作评测结果引用）。", file=sys.stderr)
    fix = "确认模型服务恢复后" if report.abort_reason == ABORT_MODEL_UNAVAILABLE else "修复凭证后"
    print(f"[未完成] 没有补跑，也不会自动重试。{fix}请重新安排完整的一轮。", file=sys.stderr)
    return EXIT_INCOMPLETE


def _write_run_report(args, suite, reports, started_at) -> None:
    """每次跑完都写一份运行报告（格式见 benchmark/report.py），打印写到了哪里。"""
    if suite == "hard":
        # 两份题集一起跑：都写上，每题来自哪份看题目里的 case_file
        dataset = " + ".join(relative_dataset(path) for path in HARD_CASE_FILES)
    else:
        dataset = relative_dataset(args.dataset) if args.dataset else _default_dataset(suite)
    golden = _golden(args)
    payload = build_run_report(
        suite=suite,
        mode=args.mode,
        rounds=reports,
        rounds_planned=args.repeat,
        started_at=started_at,
        dataset=dataset,
        smoke=args.smoke,
        options={
            "repair": not args.no_repair,
            "categories": args.category or [],
            "limit": args.limit,
            "backfill": getattr(args, "backfill", None),
        },
        golden_replay=golden,
    )
    variant = "golden" if golden else ("smoke" if args.smoke else "")
    target = write_report(payload, args.output, suite=suite, mode=args.mode, variant=variant)
    print(f"\n报告已写入 {target}")


def _golden(args) -> bool:
    """这次是不是金标轨迹回放（`--smoke --mode loop`）。"""
    return bool(getattr(args, "smoke", False)) and getattr(args, "mode", "pipeline") == "loop"


def _golden_verdict(reports) -> int:
    """
    金标轨迹每一轮都要把有脚本的题正好回放一遍、而且全答对；否则以非零退出——循环没调模型，
    错的只能是管道。一题都没跑不算通过：题被筛光时 `wrong` 是空的，以前会照样报「全部答对」。
    """
    from benchmark.golden_loop import GOLDEN_SCRIPTS

    expected = set(GOLDEN_SCRIPTS)
    problems = [] if reports else ["一轮都没有跑"]
    for trial, report in enumerate(reports, start=1):
        replayed = {item.item_id for item in report.items}
        where = f"第 {trial} 轮" if len(reports) > 1 else ""
        missing = sorted(expected - replayed)
        extra = sorted(replayed - expected)
        if missing:
            problems.append(f"{where}少了 {'、'.join(missing)}")
        if extra:
            problems.append(f"{where}多了没有金标轨迹的 {'、'.join(extra)}")
    if problems:
        print(
            f"[金标轨迹] 每一轮都要正好回放这 {len(expected)} 题（{'、'.join(sorted(expected))}）："
            f"{'；'.join(problems)}，不能算通过。",
            file=sys.stderr,
        )
        return EXIT_GOLDEN_FAILED
    wrong = sorted({item.item_id for report in reports for item in report.items if not item.correct})
    if not wrong:
        print("金标轨迹全部答对：循环从工具到打分的管道是通的（分数不代表模型水平）。")
        return 0
    print(
        f"[金标轨迹] {'、'.join(wrong)} 没答对：工具循环按脚本回放、没调模型，这是管道的问题，"
        "看上面的失败样例和报告里的 loop_trace。",
        file=sys.stderr,
    )
    return EXIT_GOLDEN_FAILED


def _default_dataset(suite: str) -> str:
    return "benchmark/customer_cases.json" if suite == "customer" else "benchmark/dataset.json"


def _run_repeated(runner, args, suite="benchmark") -> int:
    """跑 N 轮，报告均值与区间，让波动显式可见；另报 pass^N（N 轮都答对的题占比）。"""
    from statistics import mean

    started_at = utc_now()
    accuracies, recalls, silent, false_alarm, grouped = [], [], [], [], {}
    completed_rounds, reports = [], []
    for trial in range(1, args.repeat + 1):
        report = runner.run(
            categories=args.category,
            ids=SMOKE_IDS if args.smoke else None,
            limit=args.limit,
        )
        if report.incomplete:
            return _report_incomplete(
                report,
                output=args.output,
                completed_rounds=completed_rounds,
                rounds_planned=args.repeat,
                mode=args.mode,
            )
        reports.append(report)
        round_payload = report.to_dict()
        completed_rounds.append(
            {
                "round": trial,
                "accuracy": report.accuracy,
                "column_recall": report.column_recall,
                "silent_error_rate": report.silent_error_rate,
                "false_alarm_rate": report.false_alarm_rate,
                "grouped_accuracy": report.grouped_accuracy(),
                "cost": round_payload["cost"],
                "items": round_payload["items"],
            }
        )
        accuracies.append(report.accuracy)
        recalls.append(report.column_recall)
        silent.append(report.silent_error_rate)
        false_alarm.append(report.false_alarm_rate)
        for group, value in report.grouped_accuracy().items():
            grouped.setdefault(group, []).append(value)
        print(
            f"[第 {trial}/{args.repeat} 轮] "
            f"执行准确率={report.accuracy:.2%} 字段召回率={report.column_recall:.2%} "
            f"静默错误率={report.silent_error_rate:.2%}",
            flush=True,
        )

    def summarize(name, values):
        print(
            f"  {name}: 均值 {mean(values):.2%}  "
            f"区间 [{min(values):.2%}, {max(values):.2%}]  "
            f"跨度 {max(values) - min(values):.1%}"
        )

    print("=" * 60)
    print(f"{args.repeat} 轮汇总（--mode {args.mode}）")
    summarize("执行准确率", accuracies)
    # pass^k 和均值放在一起：均值是问一次答对的概率，pass^k 是问 k 次都答对的概率
    print(f"  {describe_pass_k(pass_hat_k(reports))}")
    summarize("字段召回率", recalls)
    for group, values in sorted(grouped.items()):
        summarize(group, values)
    summarize("静默错误率（越低越好）", silent)
    summarize("风险提示误报率", false_alarm)
    print("\n注：区间跨度反映模型输出的不确定性，不是代码变更造成的。")
    print("对比两次改动的效果时，跨度小于该区间的差异不能认定为有效。")
    print()
    for line in describe_costs(
        summarize_costs(item.cost for report in reports for item in report.items),
        credentials=get_settings().has_model_credentials,
    ):
        print(line)
    _write_run_report(args, suite, reports, started_at)
    return _golden_verdict(reports) if _golden(args) else 0


def main() -> int:
    parser = argparse.ArgumentParser(description="AI SQL Agent 150 条执行准确率评测")
    parser.add_argument(
        "--smoke",
        action="store_true",
        help=(
            "只跑离线冒烟子集（无 API Key 时使用）。和 --mode loop 一起用时回放金标轨迹："
            "工具循环不调模型，只验管道，分数不代表模型水平。"
        ),
    )
    parser.add_argument(
        "--category",
        action="append",
        help=(
            "只评测指定类别（single_table / multi_join / aggregation / having / cross_db / time_range；"
            "加 --hard 时是难例集的类别，见 README）"
        ),
    )
    parser.add_argument("--limit", type=int, help="限制评测条数")
    parser.add_argument(
        "--repeat",
        type=int,
        default=1,
        help=(
            "重复跑 N 轮并报告均值与区间，以及 pass^N（N 轮都答对的题占比）。"
            "模型输出并非完全确定，单次跑分不可靠——实测同一份代码、同一批 25 条"
            "跨库题，准确率在 16%%～36%% 之间波动。要引用的数字建议至少跑 3 轮。"
        ),
    )
    parser.add_argument(
        "--no-repair",
        action="store_true",
        help="关闭回溯回路。与默认跑一次对比即得「回溯增益」",
    )
    parser.add_argument(
        "--mode",
        choices=MODES,
        default="pipeline",
        help=(
            "查询模式，记进报告。pipeline 是流水线；loop 是工具循环（同 AI_SQL_AGENT_MODE=loop），"
            "要调真实模型、没有离线 Mock：没有模型凭证时只能加 --smoke，回放金标轨迹。"
        ),
    )
    parser.add_argument(
        "--backfill",
        choices=BACKFILL_SETTINGS,
        default=None,
        help=(
            "流水线跨库时上一步结果怎么回填给下一步，记进报告，报告里逐步、逐题记走了哪条路"
            "（none / literal / handle / flagged）。literal（默认）是开关关着的做法：每列不超过 50 个取值时给字面量，"
            "超过就不给、用到了就标记 backfill_incomplete。handle 是开着句柄回填（同 AI_SQL_BACKFILL_HANDLES=true，"
            "部署的默认）：51–1000 个取值的列给句柄引用，执行前展开。两种都只管这一次运行、不看环境变量；"
            "评测的默认没跟着部署改，要量部署的样子写 --backfill handle。只对流水线有用，--mode loop 不能给。"
        ),
    )
    parser.add_argument(
        "--output",
        help=(
            "运行报告写到哪里。每次运行都会写：不指定就写到 runtime_data/benchmark/"
            "<UTC 时间>-<套件>-<模式>.json。没跑完时写的是标注 incomplete 的那一份。"
        ),
    )
    parser.add_argument(
        "--dataset",
        help=(
            "评测集 JSON 路径，默认 benchmark/dataset.json。"
            "中英文业务用例在 benchmark/bilingual_cases.json（4 个场景各一中一英）。"
        ),
    )
    parser.add_argument(
        "--customer",
        action="store_true",
        help=(
            "跑客服转来的问法（benchmark/customer_cases.json）：在按固定种子现建的精简业务库上跑，"
            "每题顺带记下生产入口的路由。报告里单独一行，不进门禁。"
        ),
    )
    parser.add_argument(
        "--hard",
        action="store_true",
        help=(
            "跑难例集：按失败类型写的题。benchmark/hard_cases.json 在内置演示库上跑，"
            "benchmark/hard_cases_bizdb.json（跨库大中间结果）在现建的精简业务库上跑，"
            "两份合成一份报告、每题记下来自哪份。只比最后一步，单独一组（hard），不进门禁。"
        ),
    )
    args = parser.parse_args()
    try:
        check_mode(args.mode)
    except ValueError as exc:
        parser.error(str(exc))
    if args.repeat < 1:
        parser.error("--repeat 至少是 1")
    try:
        args.backfill = check_backfill(args.backfill, mode=args.mode)
    except ValueError as exc:
        parser.error(str(exc))
    if args.customer and (args.smoke or args.dataset or args.category):
        parser.error("--customer 自带题集和业务库，不能和 --smoke / --dataset / --category 一起用")
    if args.hard and (args.customer or args.smoke or args.dataset):
        parser.error("--hard 自带题集，不能和 --customer / --smoke / --dataset 一起用")
    if _golden(args) and (args.dataset or args.category or args.limit is not None):
        # 题被筛掉的话，回放的就不是全部金标题（筛光了还会一题不跑就报通过）
        parser.error(
            "--smoke --mode loop 回放的是 benchmark/dataset.json 冒烟题的金标轨迹，每次全部回放，"
            "不能和 --dataset / --category / --limit 一起用"
        )
    if args.mode == "loop" and not args.smoke and not get_settings().has_model_credentials:
        # 循环没有离线 Mock：没凭证时每一题都走 _degrade，跑出来是一份全错的报告，不如直接说清楚
        parser.error(
            "--mode loop 要调真实模型（工具循环没有离线 Mock），当前没有模型凭证。"
            "配好凭证再跑；离线只能用 --smoke --mode loop 回放金标轨迹（只验管道，分数不代表模型水平）。"
        )

    # 用 Settings 判断而不是 os.getenv：凭证可能配在 .env 里，
    # os.getenv 读不到会误报「未检测到 Key」并让门禁悄悄降级成冒烟模式。
    if not args.smoke and not get_settings().has_model_credentials:
        print(
            "[warn] 未检测到模型凭证（OPENAI_API_KEY / ANTHROPIC_API_KEY），Mock 模型只能覆盖冒烟样例；"
            "完整评测请配置 API Key，或使用 --smoke 跑离线子集。",
            file=sys.stderr,
        )

    if args.customer:
        from benchmark.customer import customer_runner

        with customer_runner(
            enable_repair=not args.no_repair, mode=args.mode, backfill=args.backfill
        ) as runner:
            return _run(runner, args, "customer")

    if args.hard:
        from benchmark.hard import hard_runner

        with hard_runner(
            enable_repair=not args.no_repair, mode=args.mode, backfill=args.backfill
        ) as runner:
            return _run(runner, args, "hard")

    if _golden(args):
        from benchmark.golden_loop import GOLDEN_BANNER, golden_runner

        print(GOLDEN_BANNER, flush=True)
        return _run(golden_runner(enable_repair=not args.no_repair), args, "benchmark")

    runner = BenchmarkRunner(
        enable_repair=not args.no_repair,
        dataset_path=args.dataset,
        mode=args.mode,
        backfill=args.backfill,
    )
    return _run(runner, args, "benchmark")


def _run(runner, args, suite="benchmark") -> int:
    from benchmark.customer import customer_summary

    if args.repeat > 1:
        return _run_repeated(runner, args, suite)

    started_at = utc_now()
    report = runner.run(
        categories=args.category,
        ids=SMOKE_IDS if args.smoke else None,
        limit=args.limit,
    )
    if report.incomplete:
        return _report_incomplete(report, output=args.output, mode=args.mode)

    print("=" * 60)
    print(
        f"模式：{'关闭回溯' if args.no_repair else '开启回溯'}  --mode {args.mode}"
        + (f"  --backfill {args.backfill}" if getattr(args, "backfill", None) else "")
        + ("（金标轨迹回放，不调模型）" if _golden(args) else "")
    )
    print(f"总计：{report.correct}/{report.total}  执行准确率={report.accuracy:.2%}")
    if report.total_columns:
        columns = (
            f"平均进图 {report.avg_retrieved_columns:.1f}/{report.total_columns} "
            f"= {report.avg_column_ratio:.1%}"
        )
    else:
        # 几份题集各用各的库（--hard），全库字段数不一样，算不出一个占比
        columns = f"平均进图 {report.avg_retrieved_columns:.1f} 个字段，几套库字段数不同，不算占比"
    print(f"字段召回率：{report.column_recall:.2%}（{columns}）")
    # 静默错误率单列：执行失败、空结果告警、降级答复用户都看得见，
    # 只有「跑通了、有结果、没提示、但是错的」这一类需要单独盯。
    silent_items = [item for item in report.items if item.silent_error]
    print(
        f"静默错误率：{report.silent_error_rate:.2%}"
        f"（{len(silent_items)}/{report.total}）  "
        f"风险提示误报率：{report.false_alarm_rate:.2%}"
    )
    for group, accuracy in report.grouped_accuracy().items():
        print(f"  {group}: {accuracy:.2%}")
    for category in sorted(report.category_totals):
        label = HARD_CATEGORIES.get(category)
        print(
            f"    {category}{f'（{label}）' if label else ''}: "
            f"{report.category_correct.get(category, 0)}"
            f"/{report.category_totals[category]} "
            f"({report.category_accuracy(category):.2%})"
        )
    for line in case_file_summary(report):
        print(line)
    for line in customer_summary(report):
        print(line)
    if report.backfill_setting:
        paths = path_counts([item.backfill for item in report.items])
        print("回填路径：" + "，".join(f"{path} {count} 题" for path, count in paths))

    if silent_items:
        print(f"\n静默错误样例（前 5 条 / 共 {len(silent_items)} 条）：")
        for item in silent_items[:5]:
            print(f"  [{item.item_id}] {item.query}")
            print(f"      sql: {item.predicted_sql}")

    failures = [item for item in report.items if not item.correct]
    if failures:
        print(f"\n失败样例（前 10 条 / 共 {len(failures)} 条）：")
        for item in failures[:10]:
            print(f"  [{item.item_id}] {item.query}")
            if item.error:
                print(f"      error: {item.error}")
            if item.mismatch:
                print(f"      结果：{MISMATCH_LABELS[item.mismatch]}")

    print()
    for line in describe_costs(
        summarize_costs(item.cost for item in report.items),
        credentials=get_settings().has_model_credentials,
    ):
        print(line)
    _write_run_report(args, suite, [report], started_at)
    return _golden_verdict([report]) if _golden(args) else 0


if __name__ == "__main__":
    sys.exit(main())
