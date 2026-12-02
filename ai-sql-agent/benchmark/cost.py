"""
每一题的成本和进度：模型调用数、token、耗时、进度最大间隔。

为什么要逐题记：要不要把流水线换成工具循环，看的不只是答对几题，还有代价
（设计稿 sql-agent-loop.md §7.2、§7.4 第 5 条）——每题模型调用数的中位数不能比流水线多
超过 1 次，p95 耗时不能超过 40 秒（客服委派默认 45 秒超时，要留余量）。进度最大间隔是客服
走 A2A 时最长多久收不到一条消息：那边 20 秒没消息就放弃。这几个数以前只有日志里的
`pipeline.completed` 带着，评测报告里没有，A/B 没法逐题配对着比。

量的是一次 `pipeline.run()`：判分用的 gold SQL 不算；客服问法的路由另外记（`route_cost`），
两种模式的路由一样，不混进来。

口径：

- 模型调用数：返回了 usage 的模型调用次数（`usage_summary()["calls"]`）。成功的都算；
  Responses 接口返回了、但内容用不了（截断、拒答）的那次也算，token 已经花了。超时、连不上、
  服务端报错的重试不算次数，它们花的时间算在耗时里。没有模型凭证时走 Mock，不经过 transport，
  次数和 token 都是 0。
- token：输入（prompt）、输出（completion）、缓存命中、推理（输出里的推理部分）、合计
  （输入 + 输出）。OpenAI 的输入含缓存命中的部分；Anthropic 的输入不含，缓存命中另算。
  各家把缓存放在哪见 core/transport.py 的 `_cached_tokens`。
- 耗时：墙钟秒数。
- 进度最大间隔：开头、每一条会发到 A2A 的 stage 的进入时刻、结束，相邻两点之差的最大值。
  开头到第一条、最后一条到结束都算。哪些 stage 会发到 A2A，以 a2a/server.py 的 `_STAGE_MAP`
  为准（这里引用它，不另抄一份）。
"""
from __future__ import annotations

import math
import statistics
import time
from contextlib import ExitStack
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from ai_sql_agent.core.trace import usage_scope, usage_summary, use_stage_sink

TOKEN_FIELDS = (
    "prompt_tokens",
    "completion_tokens",
    "cache_read_tokens",
    "reasoning_tokens",
    "total_tokens",
)
"""每题记的几种 token。usage_summary() 只在有值时才带缓存和推理两项，缺了按 0 算。"""

START = "start"
"""进度时间线的起点：最长静默从开头算起时，`max_progress_gap_after` 记这个。"""


def a2a_stage_map() -> Dict[str, str]:
    """
    内部 stage 名 → 发到 A2A 的 stage 名，就是 a2a/server.py 的 `_STAGE_MAP`。

    不在表里的 stage（memory_context，以后循环模式的 schema_search）A2A 不发，客服那边
    看到的是一段静默，所以不算进度点。延迟导入：server 模块带着 FastAPI 路由。
    """
    from ai_sql_agent.a2a.server import _STAGE_MAP

    return dict(_STAGE_MAP)


def usage_delta(before: Mapping[str, Any], after: Mapping[str, Any]) -> Dict[str, Any]:
    """
    两次 `usage_summary()` 之差：这一段里新记的调用数和 token。

    要相减而不是直接读：`usage_scope()` 遇到外层已经有累加器时会复用它（比如整轮评测被包在
    一次请求里），那时读到的是累计值。
    """
    delta: Dict[str, Any] = {
        "model_calls": int(after.get("calls", 0) or 0) - int(before.get("calls", 0) or 0)
    }
    for name in TOKEN_FIELDS:
        delta[name] = int(after.get(name, 0) or 0) - int(before.get(name, 0) or 0)
    earlier = before.get("by_component") or {}
    by_component = {}
    for component, tokens in (after.get("by_component") or {}).items():
        spent = int(tokens or 0) - int(earlier.get(component, 0) or 0)
        if spent:
            by_component[component] = spent
    delta["tokens_by_component"] = by_component
    return delta


def longest_silence(
    started: float, marks: Sequence[Tuple[str, float]], finished: float
) -> Tuple[float, str]:
    """
    最长的一段没有进度的时间（秒），以及它从哪儿开始：`start` 是开头，否则是那一段
    前面那条进度的 stage 名。

    时间点依次是开头、每条进度、结束：开头到第一条、最后一条到结束都算——客服从发出委派
    起就在等第一条消息，最后一条之后还要等结果回来。一条进度都没有，整次运行就是一段静默。
    一样长的几段取最早的那段。
    """
    points = [(START, started), *marks, ("end", finished)]
    longest, after = 0.0, START
    for (name, at), (_next, next_at) in zip(points, points[1:]):
        gap = next_at - at
        if gap > longest:
            longest, after = gap, name
    return longest, after


def _seconds(value: float) -> float:
    return round(value, 3)


class RunMeter:
    """
    量一次运行的用量、耗时和进度：

        with RunMeter() as meter:
            result = pipeline.run(query)
        record = meter.record()

    用量：进去时包一层 `usage_scope()`——当前上下文没有累加器就建一个，有就复用；
    `pipeline.run()` 里自己那层 `usage_scope()` 看到已有的累加器也直接复用，所以它的每次
    模型调用都记在这里。进出各读一次 `usage_summary()`，相减（见 `usage_delta`）。

    进度：包一层 `use_stage_sink`，记下会发到 A2A 的 stage 的进入时刻。它会换掉当前上下文里
    已有的事件汇；评测里本来没有别的汇，不要在 A2A 流式请求里用它。

    clock 只给测试换：默认 `time.perf_counter`。
    """

    def __init__(self, clock: Callable[[], float] = time.perf_counter):
        self._clock = clock
        self._stage_map = a2a_stage_map()
        self._stack: Optional[ExitStack] = None
        self._before: Dict[str, Any] = {}
        self._after: Dict[str, Any] = {}
        self.started: Optional[float] = None
        self.finished: Optional[float] = None
        self.marks: List[Tuple[str, float]] = []

    def _on_stage(self, name: str, fields: Dict[str, Any]) -> None:
        stage = self._stage_map.get(name)
        if stage is not None:
            self.marks.append((stage, self._clock()))

    def __enter__(self) -> "RunMeter":
        stack = ExitStack()
        stack.enter_context(usage_scope())
        stack.enter_context(use_stage_sink(self._on_stage))
        self._stack = stack
        self.marks = []
        self._before = usage_summary()
        self.started = self._clock()
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self.finished = self._clock()
        self._after = usage_summary()
        stack, self._stack = self._stack, None
        if stack is None:
            return False
        return bool(stack.__exit__(exc_type, exc, tb))

    def record(self) -> Dict[str, Any]:
        """这一次的成本和进度，可以直接写进报告（只有数字和 stage 名）。"""
        if self.started is None or self.finished is None:
            raise RuntimeError("RunMeter 还没量完：要在 with 块结束之后再取")
        gap, after = longest_silence(self.started, self.marks, self.finished)
        return {
            **usage_delta(self._before, self._after),
            "duration_s": _seconds(self.finished - self.started),
            "max_progress_gap_s": _seconds(gap),
            "max_progress_gap_after": after,
            "progress": [
                {"stage": stage, "at_s": _seconds(at - self.started)} for stage, at in self.marks
            ],
        }


def percentile(values: Sequence[float], fraction: float) -> Optional[float]:
    """
    最近秩法的百分位：排序后取第 ⌈fraction × n⌉ 个（从 1 数）；没有数据是 None。

    不插值：题少的时候插值会造出一个没有哪一题真的花过的时间。p95 在 150 题里就是
    第 143 慢的那一题。
    """
    ordered = sorted(values)
    if not ordered:
        return None
    rank = max(1, math.ceil(fraction * len(ordered)))
    return ordered[min(rank, len(ordered)) - 1]


def _distribution(values: Sequence[float], digits: int = 3) -> Dict[str, Any]:
    return {
        "median": round(statistics.median(values), digits),
        "p95": round(percentile(values, 0.95), digits),
        "mean": round(statistics.fmean(values), digits),
        "max": round(max(values), digits),
    }


def summarize_costs(records: Iterable[Optional[Mapping[str, Any]]]) -> Dict[str, Any]:
    """
    一批题的成本汇总：调用数、耗时、进度最大间隔给中位数 / p95 / 均值 / 最大值，token 给均值和合计。

    没有成本记录的题（旧报告、没跑到 pipeline 的题）不算在内，`items` 是实际算进去的题数。
    """
    rows = [record for record in records if record]
    if not rows:
        return {"items": 0}
    return {
        "items": len(rows),
        "model_calls": _distribution([int(row.get("model_calls", 0) or 0) for row in rows]),
        "duration_s": _distribution([float(row.get("duration_s", 0.0) or 0.0) for row in rows]),
        "max_progress_gap_s": _distribution(
            [float(row.get("max_progress_gap_s", 0.0) or 0.0) for row in rows]
        ),
        "tokens": {
            name: {
                "mean": round(statistics.fmean(int(row.get(name, 0) or 0) for row in rows), 1),
                "sum": sum(int(row.get(name, 0) or 0) for row in rows),
            }
            for name in TOKEN_FIELDS
        },
    }


def describe_costs(summary: Mapping[str, Any], *, credentials: bool) -> List[str]:
    """把 `summarize_costs` 的结果写成给人看的几行，两个入口共用。"""
    if not summary.get("items"):
        return ["成本：没有可汇总的记录"]
    calls = summary["model_calls"]
    duration = summary["duration_s"]
    gap = summary["max_progress_gap_s"]
    tokens = summary["tokens"]
    lines = [
        f"成本（每题一次 pipeline.run，共 {summary['items']} 次；不含判分和路由）：",
        f"  模型调用：中位数 {calls['median']:g}  p95 {calls['p95']:g}  均值 {calls['mean']:g}  最多 {calls['max']:g}",
        "  token 均值：输入 {:,.0f}  输出 {:,.0f}  缓存命中 {:,.0f}  推理 {:,.0f}".format(
            tokens["prompt_tokens"]["mean"],
            tokens["completion_tokens"]["mean"],
            tokens["cache_read_tokens"]["mean"],
            tokens["reasoning_tokens"]["mean"],
        ),
        f"  耗时：中位数 {duration['median']:.2f}s  p95 {duration['p95']:.2f}s  最长 {duration['max']:.2f}s",
        f"  进度最大间隔：中位数 {gap['median']:.2f}s  p95 {gap['p95']:.2f}s  最长 {gap['max']:.2f}s",
    ]
    if not credentials:
        lines.append("  （没有模型凭证，模型走 Mock、不经过 transport：调用数和 token 都是 0）")
    return lines
