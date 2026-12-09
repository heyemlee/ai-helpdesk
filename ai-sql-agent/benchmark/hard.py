"""
难例集（`run_benchmark --hard`）：两份题集，各在自己那套库上跑，合成一份报告。

- `hard_cases.json` 在内置演示库上（门禁同一套库）：取值写法陷阱、JOIN 扇出、三个库的链、
  先看数据再定写法；
- `hard_cases_bizdb.json` 在精简业务库上（`tools/simple_erp`，和客服问法同一套、同一个现建
  办法）：跨库大中间结果。这一类要第一步带出 100 个以上的取值，演示库每张表最多 12 行，写不出来。

两份都只比最后一步（`result_matches`），不看路由，汇总里都归 `hard` 一组，不进门禁。
合成的报告里每题带 `case_file`，分得清来自哪份。整个过程不碰 pgvector：两套库的 Schema
索引都建在内存里（原因见 `benchmark.customer._without_pgvector`）。
"""
from __future__ import annotations

from contextlib import contextmanager
from typing import Callable, Dict, Iterator, List, Optional, Sequence

from benchmark.report import relative_dataset
from benchmark.runner import HARD_CASES, HARD_CASES_BIZDB, BenchmarkReport, BenchmarkRunner

HARD_CASE_FILES = (HARD_CASES, HARD_CASES_BIZDB)
"""`--hard` 跑的两份题集，按这个顺序跑。"""

DATABASE_LABELS = {
    relative_dataset(HARD_CASES): "内置演示库",
    relative_dataset(HARD_CASES_BIZDB): "精简业务库",
}


def merge_reports(
    reports: Sequence[BenchmarkReport], *, planned_total: Optional[int] = None
) -> BenchmarkReport:
    """
    把几份题集各跑出来的报告合成一份：题目接在一起，计数相加；有一份没跑完，合起来就算没跑完，
    停下的原因取那一份的。planned_total 给了就用它（后面没轮到跑的题集也算在「本来要跑」里）。

    全库字段数只在各份相同时保留。几套库字段数不同时记 0，「平均进图字段占比」不算：
    拿一套库的字段数去除另一套库的进图字段数，得出来的占比没有意义。
    """
    merged = BenchmarkReport(
        total=0,
        correct=0,
        mode=reports[0].mode if reports else "pipeline",
        backfill_setting=reports[0].backfill_setting if reports else None,
    )
    columns = {report.total_columns for report in reports}
    merged.total_columns = columns.pop() if len(columns) == 1 else 0
    for report in reports:
        merged.total += report.total
        merged.correct += report.correct
        merged.planned_total += report.planned_total or report.total
        merged.items.extend(report.items)
        for category, count in report.category_totals.items():
            merged.category_totals[category] = merged.category_totals.get(category, 0) + count
        for category, count in report.category_correct.items():
            merged.category_correct[category] = merged.category_correct.get(category, 0) + count
        if report.incomplete and not merged.incomplete:
            merged.incomplete = True
            merged.abort_reason = report.abort_reason
            merged.abort_detail = list(report.abort_detail)
    if planned_total is not None:
        merged.planned_total = planned_total
    return merged


class CombinedRunner:
    """
    按顺序跑几份题集（每份一个 `BenchmarkRunner`，各带各的库），合成一份报告。

    和 `BenchmarkRunner` 一样只用 `run()`，所以 `run_benchmark` 的单轮、多轮和运行报告都照旧。
    - `limit` 按先后合计：前一份用掉的条数从后一份里扣；
    - 按类别筛掉了一整份题集时，那一份不跑；
    - 前一份没跑完（模型不可用）就停，后面的不再跑，报告记为没跑完。
    """

    def __init__(self, runners: Sequence[BenchmarkRunner]):
        if not runners:
            raise ValueError("至少要一份题集")
        self.runners = list(runners)
        self.mode = self.runners[0].mode
        self.backfill = getattr(self.runners[0], "backfill", None)

    def _plan(self, categories, ids, limit) -> List[tuple]:
        """每份题集这一轮跑几道：[(评测器, 交给它的 limit, 条数)]，筛完一道不剩的不列。"""
        plan = []
        remaining = limit
        for runner in self.runners:
            if limit and remaining <= 0:
                break
            count = len(runner.select(categories, ids, remaining))
            if count:
                plan.append((runner, remaining, count))
                if limit:
                    remaining -= count
        return plan

    def run(
        self,
        categories: Optional[List[str]] = None,
        ids: Optional[List[str]] = None,
        limit: Optional[int] = None,
    ) -> BenchmarkReport:
        plan = self._plan(categories, ids, limit)
        reports = []
        for runner, cap, _count in plan:
            report = runner.run(categories=categories, ids=ids, limit=cap)
            case_file = relative_dataset(runner.dataset_path)
            for item in report.items:
                item.case_file = case_file
            reports.append(report)
            if report.incomplete:
                break
        if not reports:
            return BenchmarkReport(total=0, correct=0, mode=self.mode, backfill_setting=self.backfill)
        return merge_reports(reports, planned_total=sum(count for _runner, _cap, count in plan))


@contextmanager
def hard_runner(
    *,
    enable_repair: Optional[bool] = None,
    access_check: Optional[Callable] = None,
    mode: str = "pipeline",
    backfill: Optional[str] = None,
) -> Iterator[CombinedRunner]:
    """
    给出跑两份难例集的评测器：演示库那份直接建，业务库那份按固定种子现建精简业务库
    （和 `--customer` 同一个办法）。退出时业务库连同临时目录一起删掉。backfill 是流水线的回填做法
    （`run_benchmark --backfill`），两份一样。
    """
    from benchmark.customer import _without_pgvector, simple_erp_runner

    with _without_pgvector():
        demo = BenchmarkRunner(
            enable_repair=enable_repair,
            dataset_path=HARD_CASES,
            access_check=access_check,
            mode=mode,
            backfill=backfill,
        )
        try:
            with simple_erp_runner(
                dataset_path=HARD_CASES_BIZDB,
                enable_repair=enable_repair,
                access_check=access_check,
                mode=mode,
                backfill=backfill,
                prefix="hard-cases-",
            ) as bizdb:
                yield CombinedRunner([demo, bizdb])
        finally:
            demo.gold_executor.close()


def case_file_summary(report: BenchmarkReport) -> List[str]:
    """几份题集合起来跑时，每份各答对几道；题目没带 `case_file`（只跑一份题集）时是空列表。"""
    counts: Dict[str, List[int]] = {}
    for item in report.items:
        if item.case_file:
            tally = counts.setdefault(item.case_file, [0, 0])
            tally[0] += 1
            tally[1] += int(bool(item.correct))
    lines = []
    for case_file, (total, correct) in counts.items():
        label = DATABASE_LABELS.get(case_file)
        lines.append(f"  题集 {case_file}{f'（{label}）' if label else ''}：{correct}/{total}")
    return lines
