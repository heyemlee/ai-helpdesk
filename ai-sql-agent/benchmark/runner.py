from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from collections import Counter
from typing import Any, Callable, Dict, List, Optional

from benchmark.backfill import apply_backfill, check_backfill, question_path, step_backfill
from benchmark.cost import RunMeter, summarize_costs

ABORT_MODEL_ACCESS = "model_access_unavailable"
"""中止原因：模型凭证被拒 / 额度耗尽 / 无权使用模型（见 ai_sql_agent.core.model_access）。"""

ABORT_MODEL_UNAVAILABLE = "model_unavailable"
"""
中止原因：某一题的模型调用失败，流水线走了降级链路（`PipelineResult.degraded`）。

和上一种不是一回事：凭证被拒、额度耗尽会记进进程的状态表，下一题之前就看得到；
服务端报错不会记——中转站回 404「这个分组里没有账号支持该模型」、重试完仍然 5xx、
连不上——只能从这一题的结果上看出来。降级答复不是模型答的（一句固定话术，或者重放的
历史 SQL），接着跑只会把剩下的题全记成答错：2026-10-14 那次门禁在第 65 题断供，
最后打出来的是「阻断发布」，而不是「没跑完」。
"""

ABORT_SUMMARY = {
    ABORT_MODEL_ACCESS: "模型凭证不可用",
    ABORT_MODEL_UNAVAILABLE: "模型服务不可用",
}
"""入口打印「为什么停」时的说法。"""

EXIT_INCOMPLETE = 3
"""
评测没有跑完时入口的退出码。与另外两个非零码分开：1 是「跑完了，没达标」，
2 是「压根没法跑」（没配凭证）；3 是「跑到一半停了，已完成的部分存下来了，没有结论」。
"""

CUSTOMER_CATEGORY = "customer"
"""
客服转来的问法（`customer_cases.json`）。

客服问订单时，把客户的原话直接转给 SQL Agent；150 条评测集全是分析员问法。这一类在
报告里单独成一组，**不并进 single_db，也不进任何一条门禁线**——题目对着的是精简业务库，
和门禁用的内置演示库不是一套结构，两边的数字不能放在一起比。
"""

HARD_CASES = Path(__file__).parent / "hard_cases.json"
"""难例集在内置演示库（门禁同一套库）上的那一份，见 README 的「难例集」一节。"""

HARD_CASES_BIZDB = Path(__file__).parent / "hard_cases_bizdb.json"
"""
难例集在精简业务库（`tools/simple_erp`，和客服问法同一套、同一个现建办法）上的那一份。

跨库大中间结果要第一步带出 100 个以上的取值，演示库每张表最多 12 行，写不出来；精简业务库
有 1200 张订单。`run_benchmark --hard` 把两份一起跑（`benchmark.hard`），每题记下来自哪份。
"""

HARD_GROUP = "hard"
"""难例集在汇总里自成一组，不并进 single_db / cross_db，也不进任何一条门禁线。"""

HARD_CATEGORIES = {
    "hard_large_intermediate": "跨库大中间结果",
    "hard_value_spelling": "取值写法陷阱",
    "hard_join_fanout": "JOIN 扇出",
    "hard_three_db_chain": "三个库的链",
    "hard_look_first": "先看数据再定写法",
}
"""
难例集按失败类型分的五类（设计稿 §7.1）。题目照失败类型写，不照哪个模型跑出来的错写。

hard_large_intermediate 只写在 HARD_CASES_BIZDB 里：演示库最大的表只有 12 行，跨库能对上的
取值最多 8 个，到不了流水线回填的 50 个上限。演示库和门禁数据不为它改。
"""

MODES = ("pipeline", "loop")
"""
`--mode` 的取值：pipeline 是流水线，loop 是工具循环（设计稿 §5，同 `AI_SQL_AGENT_MODE`）。

loop 要调真实模型，没有离线 Mock：没有模型凭证时入口直接报用法错误，离线只能跑
`run_benchmark --smoke --mode loop`（金标轨迹回放，见 `benchmark.golden_loop`）。
"""


def check_mode(mode: str) -> str:
    """校验 `--mode`，不认识时抛 ValueError（入口转成用法错误，退出码 2）。"""
    if mode not in MODES:
        raise ValueError(f"不认识的 --mode：{mode}（可选 {' / '.join(MODES)}）")
    return mode


def accuracy_group(category: str) -> str:
    """
    一个类别在汇总里归哪一组：cross_db、客服问法、难例各自一组，其余五类合并为 single_db。

    门禁的 single_db / cross_db 两条线只看 150 条评测集的六个类别，这里的分组对它们不变。
    """
    if category in ("cross_db", CUSTOMER_CATEGORY):
        return category
    if category in HARD_CATEGORIES:
        return HARD_GROUP
    return "single_db"


GROUP_ORDER = ("single_db", "cross_db", CUSTOMER_CATEGORY, HARD_GROUP)
"""汇总里各组的先后，只影响打印顺序。"""

MISMATCH_LABELS = {
    "empty": "查出来是空的",
    "row_count": "行数不对",
    "wrong_values": "取值不对",
    "extra_columns": "取值都对，多输出了列",
}
"""答错时错在哪（`explain_mismatch`）。只用来看错因，不参与判分。"""


def save_incomplete(payload: Dict[str, Any], output: Optional[str], prefix: str) -> Path:
    """
    把没跑完的那部分结果存下来。没指定路径就写到当前目录的 runtime_data/ 下。

    文件里 `incomplete` 一定是 true：这份东西只用来看「停下来之前跑了什么」，
    不能当成一轮评测的结果引用。
    """
    import time

    payload = {**payload, "incomplete": True}
    if output:
        target = Path(output)
    else:
        target = Path("runtime_data") / f"{prefix}_incomplete_{time.strftime('%Y%m%d-%H%M%S')}.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return target


def model_access_blocks() -> List[Dict[str, Any]]:
    """
    当前进程里已知的、**永久性**的模型访问故障（凭证被拒、额度耗尽、模型无权限）。

    只读本进程的状态表，不发任何请求。基准入口靠它决定要不要停下来：凭证已经被拒了，
    剩下的题每一道都只会得到「模型不可用」，逐题跑完既测不出任何东西，还会算出一个
    看起来像样的准确率。
    """
    from ai_sql_agent.core import MODEL_ACCESS

    return MODEL_ACCESS.permanent_blocks()


def is_degraded(pipeline_result) -> bool:
    """流水线这一次走了降级链路（模型不可用）。只认真的 True：测试里的 Mock 什么属性都有。"""
    return getattr(pipeline_result, "degraded", False) is True


def degraded_detail(item_id: Any, reason: str) -> Dict[str, Any]:
    """
    撞上模型故障的那一题，写进 abort_detail。

    只有题号、降级原因和时间；模型这一侧的原始报错在日志的 `pipeline.model_unavailable` 里，
    按时间去找。
    """
    import time

    return {
        "scope": "item",
        "item": item_id,
        "reason": reason or ABORT_MODEL_UNAVAILABLE,
        "since": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


def describe_degraded(detail: Dict[str, Any]) -> str:
    """把 degraded_detail 写成给人看的一句话，两个入口共用。"""
    return (
        f"{detail.get('item')} 拿到的是降级答复（{detail.get('reason')}，{detail.get('since')}），"
        "模型的原始报错见日志里的 pipeline.model_unavailable"
    )


class BenchmarkIncomplete(RuntimeError):
    """
    一轮评测没能跑完：模型凭证不可用，或者某一题的模型调用失败（reason 区分这两种）。

    带着已经完成的那部分结果，由入口决定怎么保存；**不是**一个可以拿来算指标的结果。
    """

    def __init__(
        self,
        message: str,
        *,
        stage: str,
        completed: int,
        planned: int,
        hits: int = 0,
        blocks: Optional[List[Dict[str, Any]]] = None,
        rows: Optional[List[Dict[str, Any]]] = None,
        reason: str = ABORT_MODEL_ACCESS,
    ):
        super().__init__(message)
        self.stage = stage
        self.completed = completed
        self.planned = planned
        self.hits = hits
        self.blocks = list(blocks or [])
        self.rows = list(rows or [])
        self.reason = reason

    def to_dict(self) -> Dict[str, Any]:
        return {
            "incomplete": True,
            "abort_reason": self.reason,
            "stage": self.stage,
            "completed": self.completed,
            "planned": self.planned,
            "hits": self.hits,
            "abort_detail": self.blocks,
            "items": self.rows,
        }


@dataclass
class BenchmarkItemResult:
    """单条评测结果。"""

    item_id: str
    category: str
    query: str
    correct: bool
    predicted_sql: str = ""
    error: Optional[str] = None
    repair_used: bool = False
    recall_hit: Optional[bool] = None
    """
    gold 字段是否全部**进入 Prompt**；无 gold_columns 时为 None。

    口径刻意是「进 Prompt」而不是「被检索到」：Schema 图受 Token 预算裁剪，
    检索命中但被裁掉的字段，模型压根看不到，对下游等于不存在。
    """
    retrieval_recall_hit: Optional[bool] = None
    """gold 字段是否全部被**检索**命中（裁剪之前）。只用于定位瓶颈，不进门禁。"""
    retrieved_columns: int = 0
    """实际进入 Prompt 的字段数。"""

    answered: bool = False
    """系统给出了一个看起来正常的答案：最终步骤执行成功、且没有走降级链路。"""

    flagged: bool = False
    """任一步骤带上了风险信号（软异常校验发现 / 修复痕迹以外的显式提示）。"""

    degraded: bool = False
    """模型不可用时的降级答复。用户看得到，属于显性失败。"""

    degrade_reason: str = ""
    """降级原因（model_unavailable / model_unavailable_replayed_sql）；没降级时为空。"""

    flag_reasons: List[str] = field(default_factory=list)
    """触发风险提示的软异常类型，用于定位误报是哪一类校验打出来的。"""

    steps: List[Dict[str, Any]] = field(default_factory=list)
    """
    每一步的库、SQL 与行数。

    只存最后一步会让多步查询无法事后归因：跨库失败里最常见的一种是
    「步骤 1 返回空 → 步骤 2 退化成 WHERE 0」，而报告里只看得到步骤 2，
    看上去像是步骤 2 写错了。缺了这一段，每次定位都要重跑一次评测。
    """

    mismatch: str = ""
    """查成功了但答错时错在哪，取值见 MISMATCH_LABELS；答对、没查成时为空。不参与判分。"""

    route: str = ""
    """
    生产入口（/query、A2A）这一题会走哪条路：`database_query` 查库，`data_qa` 对话问答、不查库。

    空串表示这次没看路由——150 条评测集直接调流水线，不看。客服转来的问法要看：生产上
    客户原话先过这一道，判成 `data_qa` 的根本不会查库，客服那边收到的是「不需要查」。
    这一项只记录，不改判分：流水线照样跑、照样按标准答案打分。
    """

    matched_step: Optional[int] = None
    """
    按所有步骤判分时（`score_all_steps`），和标准答案对上的是第几步（从 1 数）；
    最后一步就对上了也记最后一步。前面某一步对上、但客服用不上时也记着（见
    `unusable_match`）。没对上、或者没按所有步骤判，为 None。
    """

    unusable_match: bool = False
    """
    前面某一步和标准答案对上了，但客服用不上，所以不算对：这次结果带风险提示（has_risk，
    客服的可信校验整份不用），或者那一步被截在 answer 的结果预览外面（客服读的就是那一段）。
    和 `mismatch` 分开记：`mismatch` 说的始终是最后一步错在哪——客服照着说的是它。
    """

    route_signals: List[str] = field(default_factory=list)
    """路由的依据。模型判的带 `model_classifier`；没有它就是规则判的（没配模型，或模型调用失败退回了规则）。"""

    cost: Dict[str, Any] = field(default_factory=dict)
    """
    这一题那一次 `pipeline.run()` 的成本和进度（`benchmark.cost.RunMeter.record()`）：
    模型调用数、token（输入 / 输出 / 缓存命中 / 推理）、耗时、进度最大间隔和进度时间线。
    不含判分（gold SQL）和路由。只记录，不参与判分。
    """

    route_cost: Optional[Dict[str, Any]] = None
    """看了路由时（客服问法），路由那一次判定的成本，格式同 `cost`；没看路由为 None。"""

    loop_trace: Optional[List[Dict[str, Any]]] = None
    """
    循环模式的轨迹摘要：每次工具调用一条（设计稿附录 A 的字段），外加没有工具调用的那几轮。
    流水线模式没有，为 None。
    """

    backfill: Optional[str] = None
    """
    这一题的回填路径（`benchmark.backfill.question_path`）：none / literal / handle / flagged，取它各步里
    最「重」的那个；每一步的在 `steps[]` 里。工具循环不走这套回填，是 None；流水线抛了异常、或者有依赖
    步骤的路径不知道，也是 None。
    """

    case_file: str = ""
    """
    这一题来自哪份题集（如 `benchmark/hard_cases_bizdb.json`）。几份题集各用各的库、合起来跑时
    才填（`run_benchmark --hard`，见 `benchmark.hard`）；只跑一份题集时为空，报告里也不写。
    """

    @property
    def silent_error(self) -> bool:
        """
        静默错误：答案是错的，但用户全程看不到任何异常信号。

        这是四项落地指标里唯一「越低越好」的一项，也是最贵的一类错误——
        执行失败、空结果告警、降级答复用户都能看见，会自己去核对；
        而一个跑通了、有结果、没有任何提示的错误数字，会被当成事实带进决策。
        """
        return (not self.correct) and self.answered and not self.flagged

    @property
    def false_alarm(self) -> bool:
        """误报：答案本来是对的，却被打上了风险提示。"""
        return self.correct and self.flagged


@dataclass
class BenchmarkReport:
    """评测报告。"""

    total: int
    correct: int
    category_totals: Dict[str, int] = field(default_factory=dict)
    category_correct: Dict[str, int] = field(default_factory=dict)
    items: List[BenchmarkItemResult] = field(default_factory=list)
    total_columns: int = 0
    """全库字段总数，用于把「平均进图字段数」换算成占比。"""

    planned_total: int = 0
    """本来要跑多少条。跑完时等于 total；中途停下时 total 只是已完成的条数。"""

    incomplete: bool = False
    """
    这一轮没有跑完。**没跑完的报告里的指标不是这份评测集上的指标**——
    只是已完成那几条上的数，不能拿去比门禁线，也不能和完整轮次取均值。
    """

    abort_reason: str = ""
    abort_detail: List[Dict[str, Any]] = field(default_factory=list)
    """
    为什么停：中止时已知的模型访问故障（不含 Key，不含主机名），
    或者拿到降级答复的那一题（`scope` 为 `item`，见 degraded_detail）。
    """

    mode: str = "pipeline"
    """这一轮跑的是哪种模式（`MODES`）。"""

    backfill_setting: Optional[str] = None
    """
    这一轮流水线用的回填做法（`run_benchmark --backfill`，取值见 `benchmark.backfill.BACKFILL_SETTINGS`）；
    工具循环不走这套回填，是 None。分组比较（设计稿 pipeline-large-intermediate §8.2 的 P0 / P1）看的就是它。
    """

    @property
    def column_recall(self) -> float:
        """字段召回率：gold 字段全部被检索命中的条目占比。"""
        scored = [i for i in self.items if i.recall_hit is not None]
        if not scored:
            return 0.0
        return sum(1 for i in scored if i.recall_hit) / len(scored)

    @property
    def retrieval_recall(self) -> float:
        """
        检索口径召回率（裁剪之前）。

        与 column_recall 的差值就是「检索到了、但被 Token 预算裁掉」的部分。
        两者拉开差距时，瓶颈不在检索而在预算分配，加大召回只会让情况更糟。
        """
        scored = [i for i in self.items if i.retrieval_recall_hit is not None]
        if not scored:
            return 0.0
        return sum(1 for i in scored if i.retrieval_recall_hit) / len(scored)

    @property
    def recall_gap(self) -> float:
        """
        检索召回率 − 进 Prompt 召回率：**检索捞到了、但模型没看到**的那部分。

        比单看任一个更能定位问题：落差拉开说明瓶颈在 Token 预算分配而不在检索，
        这时继续加大召回只会让情况更糟——多召回的字段一样进不去，
        还会把本来进得去的挤掉。实测这个落差从 0 涨到 6.6pp 时，
        单库准确率掉了 2.4pp、静默错误率涨了 3.3pp，而召回率本身毫无反应。
        """
        return max(0.0, self.retrieval_recall - self.column_recall)

    @property
    def silent_error_rate(self) -> float:
        """
        静默错误率：答错且无任何风险提示的条目 / 全部条目。

        分母刻意用「全部条目」而不是「答错的条目」：用户关心的是
        「我问 100 次会被悄悄骗几次」，不是「错误里有多大比例是隐蔽的」。
        """
        if not self.total:
            return 0.0
        return sum(1 for i in self.items if i.silent_error) / self.total

    @property
    def false_alarm_rate(self) -> float:
        """
        风险提示误报率：正确答案里被打上风险提示的占比。

        必须和静默错误率一起看：把每条结果都标成「可疑」，静默错误率能刷到 0，
        但提示会被用户当噪音忽略，等于没有提示。这一项是它的对偶护栏。
        """
        if not self.correct:
            return 0.0
        return sum(1 for i in self.items if i.false_alarm) / self.correct

    @property
    def avg_retrieved_columns(self) -> float:
        """平均进图字段数。"""
        counts = [i.retrieved_columns for i in self.items if i.retrieved_columns]
        if not counts:
            return 0.0
        return sum(counts) / len(counts)

    @property
    def avg_column_ratio(self) -> float:
        """
        平均进图字段占比。

        字段召回率的对偶护栏：把全库字段一股脑塞进 Schema 图，召回率必然 100%，
        但三级检索就失去意义，Prompt 也被无关字段稀释。两个数必须一起报。
        """
        if not self.total_columns:
            return 0.0
        return self.avg_retrieved_columns / self.total_columns

    @property
    def accuracy(self) -> float:
        return self.correct / self.total if self.total else 0.0

    def category_accuracy(self, category: str) -> float:
        total = self.category_totals.get(category, 0)
        if not total:
            return 0.0
        return self.category_correct.get(category, 0) / total

    def grouped_accuracy(self) -> Dict[str, float]:
        """
        汇总口径：cross_db 单独一桶，其余五类合并为 single_db。

        与文档的「单库 / 多库执行准确率」两个指标对齐。客服转来的问法（customer）
        另成一桶，不算进 single_db——它不是门禁线，见 CUSTOMER_CATEGORY。难例集（hard）
        同理，见 HARD_CATEGORIES。分组规则在 `accuracy_group`。
        """
        totals: Dict[str, int] = {}
        correct: Dict[str, int] = {}
        for category, total in self.category_totals.items():
            group = accuracy_group(category)
            totals[group] = totals.get(group, 0) + total
            correct[group] = correct.get(group, 0) + self.category_correct.get(category, 0)
        return {
            group: correct[group] / totals[group]
            for group in GROUP_ORDER
            if totals.get(group)
        }

    def to_dict(self) -> Dict[str, Any]:
        return {
            "mode": self.mode,
            "backfill_setting": self.backfill_setting,
            "incomplete": self.incomplete,
            "planned_total": self.planned_total or self.total,
            "abort_reason": self.abort_reason,
            "abort_detail": self.abort_detail,
            "total": self.total,
            "correct": self.correct,
            "accuracy": round(self.accuracy, 4),
            "column_recall": round(self.column_recall, 4),
            "retrieval_recall": round(self.retrieval_recall, 4),
            "recall_gap": round(self.recall_gap, 4),
            "silent_error_rate": round(self.silent_error_rate, 4),
            "false_alarm_rate": round(self.false_alarm_rate, 4),
            "avg_retrieved_columns": round(self.avg_retrieved_columns, 2),
            "avg_column_ratio": round(self.avg_column_ratio, 4),
            "grouped_accuracy": {
                key: round(value, 4)
                for key, value in self.grouped_accuracy().items()
            },
            "category_accuracy": {
                category: round(self.category_accuracy(category), 4)
                for category in sorted(self.category_totals)
            },
            "cost": summarize_costs(item.cost for item in self.items),
            "items": [
                {
                    "id": item.item_id,
                    "category": item.category,
                    "query": item.query,
                    "correct": item.correct,
                    "predicted_sql": item.predicted_sql,
                    "error": item.error,
                    "repair_used": item.repair_used,
                    "recall_hit": item.recall_hit,
                    "retrieval_recall_hit": item.retrieval_recall_hit,
                    "answered": item.answered,
                    "flagged": item.flagged,
                    "degraded": item.degraded,
                    "degrade_reason": item.degrade_reason,
                    "silent_error": item.silent_error,
                    "flag_reasons": item.flag_reasons,
                    "mismatch": item.mismatch,
                    "matched_step": item.matched_step,
                    "unusable_match": item.unusable_match,
                    "route": item.route,
                    "route_signals": item.route_signals,
                    "backfill": item.backfill,
                    "steps": item.steps,
                    "cost": item.cost,
                    "route_cost": item.route_cost,
                    "loop_trace": item.loop_trace,
                    **({"case_file": item.case_file} if item.case_file else {}),
                }
                for item in self.items
            ],
        }


class DatasetSchemaMismatch(RuntimeError):
    """评测夹具引用的库在当前语义层里不存在。见 GoldExecutor 的说明。"""


class GoldExecutor:
    """
    Gold SQL 执行器。

    在同一个连接上 ATTACH 四个业务库，
    统一执行 erp.xxx / pm.xxx / mes.xxx / wms.xxx 形式的 gold SQL。

    **夹具与语义层对不上时直接报错，不出分。** 这份数据集是照内置演示元数据
    （erp_db / pm_db / mes_db / wms_db）写的；换成 `tools/sim_erp/semantic`
    （erp_db / prod_db / svc_db / wms_db）之后 `pm` 和 `mes` 两个别名 ATTACH 不上，
    一半的 gold SQL 会直接抛异常——而以前的实现照样把它算成「答错」，
    最后给出一个看起来正常、实际毫无意义的准确率。

    契约 v1.6 已经把 `mes_db` / `pm_db` 标为退役（`mes_db` 是 `prod_db` 的旧名，
    `pm_db` 的职责本就在 `erp_db`）。**不为了让夹具成立去造这两个模拟库**——
    那会造出两个和现有库业务重复的库，语义检索选库时直接打架，而跨库准确率
    本来就只有 16%。夹具要跟着语义层重写，那是一件独立的数据工作；在它做完
    之前，这里的正确行为是**拒绝出分**。

    `prod` / `svc` 两个别名给客服转来的问法（`customer_cases.json`）用：那份题对着的是
    生产在用的精简业务库（`tools/simple_erp`，erp_db / prod_db / svc_db / wms_db），
    由 `benchmark.customer` 现建。150 条评测集在精简库上照样 ATTACH 不上 `pm` / `mes`，
    照样拒绝出分；客服问法在内置演示库上 ATTACH 不上 `prod` / `svc`，也一样。
    """

    ALIASES = {
        "erp_db": "erp",
        "pm_db": "pm",
        "mes_db": "mes",
        "wms_db": "wms",
        "prod_db": "prod",
        "svc_db": "svc",
    }

    def __init__(self, db_paths: Dict[str, str], required_aliases=None):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.attached = set()
        for database, alias in self.ALIASES.items():
            path = db_paths.get(database)
            if path:
                self.conn.execute(f"ATTACH DATABASE '{path}' AS {alias}")
                self.attached.add(alias)

        missing = sorted(set(required_aliases or ()) - self.attached)
        if missing:
            available = sorted(db_paths)
            raise DatasetSchemaMismatch(
                f"评测夹具引用了这些库前缀：{'、'.join(missing)}，"
                f"但当前语义层只提供 {'、'.join(available) or '（空）'}。\n"
                "这不是配置问题，是夹具与语义层对不上——继续跑只会给出一个"
                "看起来正常、实际毫无意义的准确率。\n"
                "150 条评测集要用内置演示元数据（AI_SQL_SEMANTIC_DIR 留空），"
                "或者按新语义层重写 benchmark/dataset.json；"
                "客服转来的问法用 `run_benchmark --customer`，它自己现建精简业务库。"
            )

    def execute(self, sql: str) -> List[Dict[str, Any]]:
        rows = self.conn.execute(sql).fetchall()
        return [dict(row) for row in rows]

    def close(self) -> None:
        self.conn.close()


MAX_EXTRA_COLUMNS = 1
"""允许模型比 gold 多输出的列数上限。"""


def result_matches(gold_rows: List[Dict[str, Any]], predicted_rows: List[Dict[str, Any]]) -> bool:
    """
    判定模型结果是否回答了问题。

    规则（口径 C）：行数相同，且 gold 的每一行都能一一对应到模型的某一行、
    值多重集是其子集；模型的列数最多比 gold 多 `MAX_EXTRA_COLUMNS` 列。

    为什么不要求列集合完全相等：问「采购总金额超过 5 万的工程号」，
    模型答 `J24001 | 636000`——工程号、筛选、分组、行数全对，只是把金额
    一并显示了。严格相等会把它判错，而且因为 SQL 跑通、没有告警，
    这条还会被计进**静默错误率**，也就是把「答对了」算成「悄悄答错」。
    实测 32 条错题里有 6 条属于这一类，21 条静默错误里占 5~6 条。

    为什么仍然卡列数上限：不卡的话 `SELECT *` 能通吃所有题，判定就没有了。
    多一列对应「顺带把聚合值显示出来」这种真实且合理的行为，多得更多就不是了。

    值用多重集而不是集合比对：gold 一行是 (5, 5)、模型是 (5, 9) 时，
    集合口径会误判为命中。
    """
    if len(gold_rows) != len(predicted_rows):
        return False
    if not gold_rows:
        return True

    gold_width = max(len(row) for row in gold_rows)
    predicted_width = max(len(row) for row in predicted_rows)
    if predicted_width > gold_width + MAX_EXTRA_COLUMNS:
        return False

    return _rows_cover(gold_rows, predicted_rows)


def _rows_cover(gold_rows: List[Dict[str, Any]], predicted_rows: List[Dict[str, Any]]) -> bool:
    """gold 的每一行都能一一对应到模型的某一行，且值多重集是它的子集（不看列数）。"""
    pool = [Counter(_normalize_values(row)) for row in predicted_rows]
    for row in gold_rows:
        wanted = Counter(_normalize_values(row))
        index = next(
            (i for i, have in enumerate(pool) if not wanted - have),
            None,
        )
        if index is None:
            return False
        pool.pop(index)
    return True


def _contradicts(
    gold_rows: List[Dict[str, Any]],
    rows: List[Dict[str, Any]],
    matched_rows: List[Dict[str, Any]] = (),
) -> bool:
    """
    rows 对同一件事给了另一个说法：有「答案字段」、取值却不在标准答案里。

    判分不看列名，模型又常给字段起别名（`order_status AS 状态`），所以答案字段除了标准
    答案自己的列名，还算上对上的那一步里取值全在标准答案里的列（`order_no` 这类标识列
    取值不在答案里，不算）。换了个完全不同的名字说同一件事的，这里分不出来——和「最后一步
    查的是另一件事」（c02）一样看不出区别，不硬猜。
    """
    gold_all = {_normalize_value(value) for row in gold_rows for value in row.values()}
    answer_values: Dict[str, set] = {}
    for row in gold_rows:
        for column, value in row.items():
            answer_values.setdefault(column, set()).add(_normalize_value(value))
    matched_columns = {column for row in matched_rows for column in row}
    for column in matched_columns:
        values = {_normalize_value(row.get(column)) for row in matched_rows if column in row}
        if values and values <= gold_all:
            answer_values.setdefault(column, set()).update(values)
    return any(
        column in answer_values and _normalize_value(value) not in answer_values[column]
        for row in rows
        for column, value in row.items()
    )


def _normalize_value(value: Any) -> str:
    return str(round(value, 6) if isinstance(value, float) else value)


def explain_mismatch(gold_rows: List[Dict[str, Any]], predicted_rows: List[Dict[str, Any]]) -> str:
    """
    答错时错在哪，取值见 MISMATCH_LABELS；答对返回空串。**只用来看错因，不改判分**。

    分开看的理由：静默错误里有一类只是「多输出了列」——取值全对，行数也对，只是超过了
    MAX_EXTRA_COLUMNS。对调用方（比如客服照着结果回答客户）这一类不会说错话；取值不对、
    行数不对才是会被当成事实转述出去的那种。混在一个数里，看不出该修哪一头。
    """
    if result_matches(gold_rows, predicted_rows):
        return ""
    if gold_rows and not predicted_rows:
        return "empty"
    if len(gold_rows) != len(predicted_rows):
        return "row_count"
    if _rows_cover(gold_rows, predicted_rows):
        return "extra_columns"
    return "wrong_values"


def _normalize_values(row: Dict[str, Any]) -> List[str]:
    """行取值归一化：忽略列名与列顺序，浮点保留 6 位。"""
    return [
        str(round(value, 6) if isinstance(value, float) else value)
        for value in row.values()
    ]


class BenchmarkRunner:
    """
    执行准确率评测器。

    对每条评测数据：
    1. 走完整 Pipeline 得到最终步骤的执行结果；
    2. 在 ATTACH 双库连接上执行 gold SQL；
    3. 按归一化结果集比较判定正确性。
    """

    def __init__(
        self,
        pipeline=None,
        dataset_path: Optional[str | Path] = None,
        enable_repair: Optional[bool] = None,
        access_check: Optional[Callable[[], List[Dict[str, Any]]]] = None,
        router=None,
        score_all_steps: bool = False,
        mode: str = "pipeline",
        backfill: Optional[str] = None,
    ):
        """
        mode 是要跑的模式（`MODES`），记进报告，自己建流水线时也按它建。给了 pipeline 的话，
        它的 `config.mode` 必须和 mode 一致，不然抛 ValueError：免得跑出一份标着 loop、实际是流水线的报告。

        backfill 是流水线的回填做法（`benchmark.backfill.BACKFILL_SETTINGS`），记进报告，也按它设这一轮
        流水线的开关（`apply_backfill`：handle 开句柄回填，literal 关，不看环境变量）。流水线不给就是
        literal（今天的回填）；工具循环不走这套回填，只能不给。给了 pipeline 的话，它的配置里明写的开关
        和做法对不上时抛 ValueError，同 mode。

        enable_repair 显式传 False 时关闭回溯回路，用于测「回溯增益」：
        同一评测集分别开/关跑一次，两次准确率之差即增益。

        access_check 返回当前已知的模型访问故障，非空就停止评测；默认读本进程的
        模型访问状态表（不发请求）。测试里可以换成自己的。

        router（`ai_sql_agent.pipeline.DynamicIntentRouter`）给了的话，每一题先问一遍生产入口
        会不会查库，记进 `route`；不给就不看（150 条评测集不看）。只记录，不改判分。

        score_all_steps 为 True 时，任何一步执行成功、结果和标准答案对得上（同一条
        `result_matches`），这一题就算对，`matched_step` 记是第几步。给客服转来的问法用：
        客服拿到的是每一步的结果，客户问法又常被拆成 订单 → 生产 → 配送 几步，答案在前面
        某一步时，只比最后一步会把答对的题记成错。默认 False：150 条评测集和门禁只比最后一步。
        """
        self.mode = check_mode(mode)
        self.backfill = check_backfill(backfill, mode=self.mode)
        self.access_check = access_check or model_access_blocks
        self.router = router
        self.score_all_steps = score_all_steps
        if pipeline is None:
            from ai_sql_agent.pipeline import Text2SQLPipeline
            from ai_sql_agent.pipeline.objects import PipelineConfig

            config = PipelineConfig(mode=self.mode)
            if enable_repair is not None:
                config.enable_repair = enable_repair
            apply_backfill(config, self.backfill)
            pipeline = Text2SQLPipeline(config)
        else:
            built_mode = getattr(getattr(pipeline, "config", None), "mode", None)
            if isinstance(built_mode, str) and built_mode != self.mode:
                raise ValueError(f"评测记的是 --mode {self.mode}，给的流水线却是 {built_mode} 模式")
            apply_backfill(getattr(pipeline, "config", None), self.backfill)

        self.pipeline = pipeline

        resolved_path = Path(
            dataset_path or Path(__file__).parent / "dataset.json"
        )
        self.dataset_path = resolved_path
        self.dataset: List[Dict] = json.loads(
            resolved_path.read_text(encoding="utf-8")
        )

        databases = {
            database.name: str(database.db_path)
            for database in self.pipeline.databases
        }
        self.gold_executor = GoldExecutor(
            databases, required_aliases=self._dataset_aliases()
        )

    def _dataset_aliases(self) -> set:
        """gold SQL 里真正用到的库前缀（`erp.` / `pm.` / …）。"""
        used = set()
        for item in self.dataset:
            used.update(
                re.findall(r"\b([a-z][a-z0-9_]*)\s*\.", item.get("gold_sql", ""))
            )
        return used & set(GoldExecutor.ALIASES.values())

    def select(
        self,
        categories: Optional[List[str]] = None,
        ids: Optional[List[str]] = None,
        limit: Optional[int] = None,
    ) -> List[Dict]:
        """按类别、题号、条数挑出这一轮要跑的题；`run` 用的就是它。"""
        items = self.dataset
        if categories:
            items = [item for item in items if item["category"] in categories]
        if ids:
            wanted = set(ids)
            items = [item for item in items if item["id"] in wanted]
        if limit:
            items = items[:limit]
        return items

    def run(
        self,
        categories: Optional[List[str]] = None,
        ids: Optional[List[str]] = None,
        limit: Optional[int] = None,
    ) -> BenchmarkReport:
        items = self.select(categories, ids, limit)

        report = BenchmarkReport(
            total=len(items),
            correct=0,
            total_columns=self._total_columns(),
            planned_total=len(items),
            mode=self.mode,
            backfill_setting=self.backfill,
        )

        for item in items:
            # 模型凭证已知不可用就停：先问一次（上一轮可能已经撞上了），跑完这一条再问一次。
            # 第二次问到了，说明这一条是在故障里跑出来的，不算数——不计入已完成的结果。
            blocks = self.access_check()
            if not blocks:
                result = self._run_item(item)
                blocks = self.access_check()
            if blocks:
                report.incomplete = True
                report.abort_reason = ABORT_MODEL_ACCESS
                report.abort_detail = blocks
                report.total = len(report.items)
                break
            # 状态表里没有记录，这一题的模型调用却失败了（服务端报错，不是凭证）：
            # 拿到的是降级答复，不是模型答的。一样停下，这一题一样不计入。
            if result.degraded:
                report.incomplete = True
                report.abort_reason = ABORT_MODEL_UNAVAILABLE
                report.abort_detail = [degraded_detail(result.item_id, result.degrade_reason)]
                report.total = len(report.items)
                break

            report.items.append(result)
            report.category_totals[result.category] = (
                report.category_totals.get(result.category, 0) + 1
            )
            if result.correct:
                report.correct += 1
                report.category_correct[result.category] = (
                    report.category_correct.get(result.category, 0) + 1
                )

        return report

    def _total_columns(self) -> int:
        """全库字段总数，用于把平均进图字段数换算成占比。"""
        total = 0
        for database in self.pipeline.databases:
            meta = getattr(self.pipeline, "business_metas", {}).get(database.name, {})
            for table_meta in meta.values():
                total += len(table_meta.get("columns", {}))
        return total

    def _step_trace(self, pipeline_result) -> List[Dict[str, Any]]:
        """每一步的库 / SQL / 行数，供事后归因用；后面接这一步的回填字段（`benchmark.backfill`）。"""
        logs = list(getattr(pipeline_result, "step_logs", None) or [])
        backfill = step_backfill(logs, setting=self.backfill, mode=self._result_mode(pipeline_result))
        return [
            {
                "database": log.database,
                "sql": log.final_sql or log.sql,
                "success": bool(log.execution_result.get("success")),
                "row_count": int(log.execution_result.get("row_count") or 0),
                **fields,
            }
            for log, fields in zip(logs, backfill)
        ]

    def _result_mode(self, pipeline_result) -> str:
        """这一次实际跑的模式：结果上记了就用它（降级的也记），否则按评测器的。"""
        mode = getattr(pipeline_result, "mode", None)
        return mode if mode in MODES else self.mode

    @staticmethod
    def _risk_signals(pipeline_result) -> tuple:
        """
        用户这一侧看得到的风险信号，用于判定「静默错误」。

        answered：最终步骤执行成功、且不是降级答复——界面上呈现为一个正常答案。
        flagged：任一步骤的软异常校验有 finding（空结果 / 基数异常 / 语义不一致），或者说了没覆盖全部。
                 只要有一条，用户就被提醒了，错误不算「静默」。
        reasons：具体是哪几类校验打出来的，用于定位误报来源。
        """
        degraded = bool(getattr(pipeline_result, "degraded", False))
        step_logs = getattr(pipeline_result, "step_logs", None) or []
        answered = bool(step_logs) and bool(
            step_logs[-1].execution_result.get("success")
        ) and not degraded
        reasons = [
            finding.get("anomaly", "")
            for log in step_logs
            for finding in (log.validation or {}).get("findings") or []
        ]
        # 「数据对、但没覆盖所问的全部」不算风险，可用户照样看得到这句提示，所以也不算静默。
        # 以前这种会判成 semantic_mismatch：算进来，前后两次跑分才是同一个口径
        reasons += ["partial_answer" for log in step_logs if (log.validation or {}).get("unanswered")]
        return answered, bool(reasons), degraded, reasons

    @staticmethod
    def _collect_retrieved_columns(pipeline_result) -> set:
        """检索命中的 {db.table.column} 集合，用于算字段召回率。"""
        return set(getattr(pipeline_result, "retrieved_columns", None) or [])

    @staticmethod
    def _score_recall(item: Dict, pipeline_result) -> tuple:
        """返回 (进 Prompt 是否全中, 检索是否全中, 进 Prompt 字段数)。"""
        gold_columns = item.get("gold_columns") or []
        if not gold_columns:
            return None, None, 0
        retrieved = BenchmarkRunner._collect_retrieved_columns(pipeline_result)
        in_prompt = set(getattr(pipeline_result, "prompt_columns", None) or [])
        if not retrieved:
            return None, None, 0
        if not in_prompt:
            in_prompt = retrieved
        return (
            all(c in in_prompt for c in gold_columns),
            all(c in retrieved for c in gold_columns),
            len(in_prompt),
        )

    def _route(self, query: str) -> tuple:
        """
        生产入口对这句话的路由：(route, signals)；没给 router 时是 ("", [])。

        上下文是空的会话——客服每次委派带的是这一轮的原话，这里按会话里的第一句算，并照 A2A 入口标成委派。
        """
        if self.router is None:
            return "", []
        from ai_sql_agent.memory import ConversationMemoryContext, ShortTermContext

        context = ConversationMemoryContext(
            short_term=ShortTermContext(session_id="benchmark", user_id="benchmark")
        )
        decision = self.router.route(query, context, delegated=True)
        return decision.route.value, list(decision.signals)

    def _run_item(self, item: Dict) -> BenchmarkItemResult:
        gold_rows = self.gold_executor.execute(item["gold_sql"])
        # Equivalent answer forms are explicitly frozen in the dataset, never
        # inferred from a model response. Each form must match in its entirety.
        gold_variants = [gold_rows] + [
            self.gold_executor.execute(sql)
            for sql in item.get("gold_sql_alternatives", [])
        ]
        # 判分用的 gold SQL 不在计量里；路由和 pipeline.run() 各量各的（路由两种模式一样，单独记）
        with RunMeter() as route_meter:
            route, route_signals = self._route(item["query"])

        failure: Optional[Exception] = None
        pipeline_result = None
        with RunMeter() as meter:
            try:
                pipeline_result = self.pipeline.run(item["query"])
            except Exception as exc:
                failure = exc

        result = self._judge(item, gold_variants, pipeline_result, failure, route, route_signals)
        if pipeline_result is not None and self._result_mode(pipeline_result) == "pipeline":
            # 每一步的回填字段已经在 steps 里（`_step_trace`），一题取最「重」的那一步
            result.backfill = question_path(result.steps)
        if self.mode == "loop" and pipeline_result is not None:
            # 降级的那一题没进循环，loop 是空的：轨迹记成空列表（流水线模式是 None）
            result.loop_trace = list((getattr(pipeline_result, "loop", None) or {}).get("trajectory") or [])
        result.cost = meter.record()
        if self.router is not None:
            result.route_cost = route_meter.record()
        return result

    def _judge(
        self,
        item: Dict,
        gold_variants: List[List[Dict[str, Any]]],
        pipeline_result,
        failure: Optional[Exception],
        route: str,
        route_signals: List[str],
    ) -> BenchmarkItemResult:
        """按标准答案给 `pipeline.run()` 的结果判分（判分口径见 `result_matches`）。"""
        if failure is not None:
            return BenchmarkItemResult(
                item_id=item["id"],
                category=item["category"],
                query=item["query"],
                correct=False,
                error=f"pipeline异常：{failure}",
                route=route,
                route_signals=route_signals,
            )

        # 每个分支都把降级带出去：run() 靠它认出「这一题是在模型故障里跑的」。
        # 以前只有执行成功的分支带，断供时规划失败、没有步骤，就被记成了普通的答错。
        degraded = is_degraded(pipeline_result)
        degrade_reason = getattr(pipeline_result, "degrade_reason", "") if degraded else ""

        if not pipeline_result.step_logs:
            return BenchmarkItemResult(
                item_id=item["id"],
                category=item["category"],
                query=item["query"],
                correct=False,
                error="未生成执行步骤",
                degraded=degraded,
                degrade_reason=degrade_reason,
                route=route,
                route_signals=route_signals,
            )

        gold_rows = self._select_gold_variant(gold_variants, pipeline_result)
        final_log = pipeline_result.step_logs[-1]
        execution = final_log.execution_result
        matched_step = (
            self._matching_step(gold_rows, pipeline_result) if self.score_all_steps else None
        )

        if not execution.get("success"):
            recall_hit, retrieval_hit, retrieved_count = self._score_recall(
                item, pipeline_result
            )
            matched_log = (
                pipeline_result.step_logs[matched_step - 1] if matched_step else final_log
            )
            _answered, flagged, _degraded, flag_reasons = self._risk_signals(pipeline_result)
            # 前面某一步对上了也要客服用得上：带风险提示的结果（has_risk），客服的可信校验
            # 整份不用（backend/app/core/evidence.py），这时算对就是把「客户没拿到」记成「拿到了」
            usable = matched_step is not None and self._earlier_match_usable(
                gold_rows, pipeline_result, matched_step, flagged=flagged, degraded=degraded
            )
            return BenchmarkItemResult(
                item_id=item["id"],
                category=item["category"],
                query=item["query"],
                correct=usable,
                unusable_match=matched_step is not None and not usable,
                predicted_sql=matched_log.final_sql or matched_log.sql,
                error=execution.get("error"),
                repair_used=bool(final_log.repair_attempts),
                recall_hit=recall_hit,
                retrieval_recall_hit=retrieval_hit,
                retrieved_columns=retrieved_count,
                flagged=flagged,
                degraded=degraded,
                degrade_reason=degrade_reason,
                flag_reasons=flag_reasons,
                steps=self._step_trace(pipeline_result),
                matched_step=matched_step,
                route=route,
                route_signals=route_signals,
            )

        predicted_rows = list(execution.get("rows") or [])
        recall_hit, retrieval_hit, retrieved_count = self._score_recall(
            item, pipeline_result
        )
        answered, flagged, degraded, flag_reasons = self._risk_signals(pipeline_result)
        final_correct = result_matches(gold_rows, predicted_rows)
        # 只在前面某一步对上时才看风险提示（理由同上）；最后一步对上的判法和评测集一样
        earlier = (
            matched_step
            if matched_step is not None and matched_step != len(pipeline_result.step_logs)
            else None
        )
        earlier_usable = earlier is not None and self._earlier_match_usable(
            gold_rows, pipeline_result, earlier, flagged=flagged, degraded=degraded
        )
        correct = final_correct or earlier_usable
        # 错因说的始终是最后一步：客服照着说的是它（静默错误里「取值不对」要照常数进去）
        mismatch = "" if correct else explain_mismatch(gold_rows, predicted_rows)
        shown_log = (
            pipeline_result.step_logs[earlier - 1] if earlier is not None and correct else final_log
        )

        return BenchmarkItemResult(
            item_id=item["id"],
            category=item["category"],
            query=item["query"],
            correct=correct,
            predicted_sql=shown_log.final_sql or shown_log.sql,
            repair_used=bool(final_log.repair_attempts),
            recall_hit=recall_hit,
            retrieval_recall_hit=retrieval_hit,
            retrieved_columns=retrieved_count,
            answered=answered,
            flagged=flagged,
            degraded=degraded,
            degrade_reason=degrade_reason,
            flag_reasons=flag_reasons,
            steps=self._step_trace(pipeline_result),
            mismatch=mismatch,
            matched_step=matched_step,
            unusable_match=earlier is not None and not earlier_usable,
            route=route,
            route_signals=route_signals,
        )

    def _select_gold_variant(self, variants, pipeline_result):
        """Prefer an equivalent final answer, then an eligible earlier shape.

        This only selects the reference representation. Risk, visibility and
        contradiction checks below still decide whether an earlier match counts.
        """
        logs = pipeline_result.step_logs
        candidates = [logs[-1]] + (list(logs[:-1]) if self.score_all_steps else [])
        for log in candidates:
            execution = log.execution_result or {}
            if execution.get("success"):
                for rows in variants:
                    if result_matches(rows, list(execution.get("rows") or [])):
                        return rows
        return variants[0]

    @classmethod
    def _earlier_match_usable(
        cls, gold_rows, pipeline_result, step_number: int, *, flagged: bool, degraded: bool
    ) -> bool:
        """
        前面第 step_number 步对上了标准答案，客服能不能把它当答案用：

        - 这次结果不带风险提示、也不是降级答复（带了 has_risk，客服的可信校验整份不用）；
        - 那一步整段落在 answer 的结果预览里（客服读的就是那一段）；
        - 别的步骤没有给出矛盾的值：同名字段、取值不在标准答案里（第 1 步「已签单」、
          最后一步又说「生产中」，客服可能照着后者说）。
        """
        if flagged or degraded or not cls._visible_to_caller(pipeline_result, step_number):
            return False
        logs = list(getattr(pipeline_result, "step_logs", None) or [])
        matched_rows = list((logs[step_number - 1].execution_result or {}).get("rows") or [])
        return not any(
            _contradicts(
                gold_rows, list((log.execution_result or {}).get("rows") or []), matched_rows
            )
            for number, log in enumerate(logs, start=1)
            if number != step_number and (log.execution_result or {}).get("success")
        )

    @staticmethod
    def _visible_to_caller(pipeline_result, step_number: int) -> bool:
        """
        第 step_number 步的结果整段落在 answer 的结果预览里。

        客服拿到的不是 steps[] 的完整行，是 answer 里嵌的那段 JSON，过长截断
        （`pipeline.conversation_service.answer_result_preview`）。前面几步结果一多，后面
        对上的那一步就被截掉了，客服根本看不到。预览是完整 JSON 的前缀，所以只要看
        前 step_number 步序列化之后的长度有没有超出截断点。
        """
        from ai_sql_agent.pipeline.conversation_service import (
            ANSWER_PREVIEW_CHARS,
            answer_result_preview,
        )

        logs = list(getattr(pipeline_result, "step_logs", None) or [])
        preview = answer_result_preview(logs)

        def dumps(part):
            return json.dumps(
                [log.execution_result for log in part], ensure_ascii=False, default=str
            )

        if preview == dumps(logs):
            return True  # 没截断，每一步都在
        # 截断了：preview 是完整 JSON 的前缀（再接省略号）。到这一步为止的那一段
        # （去掉末尾的 "]"）整段落在截断点之内，这一步才算看得到
        return len(dumps(logs[:step_number])) - 1 <= ANSWER_PREVIEW_CHARS - 10

    @staticmethod
    def _matching_step(gold_rows, pipeline_result) -> Optional[int]:
        """和标准答案对得上的那一步（从 1 数）：先看最后一步，再从前往后看；都对不上是 None。"""
        logs = list(getattr(pipeline_result, "step_logs", None) or [])
        # 标准答案是空的时候只看最后一步：前面随便哪一步 0 行都会「对上」
        order = [len(logs)] + (list(range(1, len(logs))) if gold_rows else [])
        for number in order:
            execution = logs[number - 1].execution_result or {}
            if execution.get("success") and result_matches(
                gold_rows, list(execution.get("rows") or [])
            ):
                return number
        return None


def run_holdout_recall(
    pipeline=None,
    holdout_path: Optional[str | Path] = None,
    access_check: Optional[Callable[[], List[Dict[str, Any]]]] = None,
    rows_out: Optional[List[Dict[str, Any]]] = None,
) -> float:
    """
    留出集字段召回率。

    与评测集分开跑：评测集的召回率被短语表、别名、枚举词表反复调过，
    留出集用完全不同的口语问法且不参与调参，才是「上线后遇到真实用户」的估计值。
    发布门禁卡的是这一项，评测集那一项只作为不许退化的下限。

    模型凭证不可用、或者某一题拿到的是降级答复时，抛 `BenchmarkIncomplete`（带着已完成的
    逐题结果），不返回一个数——一个只跑了一半的召回率不是召回率。降级的结果里没有进 Prompt 的
    字段，照常算会把每一题都记成没召回。

    rows_out 给了的话，跑完把逐题结果（题号、问法、是否全召回、这一次运行的成本）追加进去，
    门禁写进报告；返回值照旧只是召回率。
    """
    access_check = access_check or model_access_blocks
    if pipeline is None:
        from ai_sql_agent.pipeline import Text2SQLPipeline

        pipeline = Text2SQLPipeline()

    path = Path(holdout_path or Path(__file__).parent / "holdout.json")
    items = json.loads(path.read_text(encoding="utf-8"))
    if not items:
        return 0.0

    hit = 0
    rows: List[Dict[str, Any]] = []
    for item in items:
        blocks = access_check()
        if not blocks:
            with RunMeter() as meter:
                result = pipeline.run(item["query"])
            blocks = access_check()
        if blocks:
            raise BenchmarkIncomplete(
                f"留出集只跑完 {len(rows)}/{len(items)} 条：模型凭证不可用。",
                stage="holdout",
                completed=len(rows),
                planned=len(items),
                hits=hit,
                blocks=blocks,
                rows=rows,
            )
        if is_degraded(result):
            raise BenchmarkIncomplete(
                f"留出集只跑完 {len(rows)}/{len(items)} 条：模型服务不可用。",
                stage="holdout",
                completed=len(rows),
                planned=len(items),
                hits=hit,
                blocks=[degraded_detail(item.get("id"), getattr(result, "degrade_reason", ""))],
                rows=rows,
                reason=ABORT_MODEL_UNAVAILABLE,
            )
        visible = set(result.prompt_columns or result.retrieved_columns)
        matched = all(column in visible for column in item["gold_columns"])
        rows.append(
            {"id": item.get("id"), "query": item["query"], "hit": matched, "cost": meter.record()}
        )
        if matched:
            hit += 1
    if rows_out is not None:
        rows_out.extend(rows)
    return hit / len(items)
