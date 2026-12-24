from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import List, Optional


class AnomalyType(str, Enum):
    """软异常类型。

    与硬错误（语法错误、未知字段）区分：硬错误 SQL 跑不通，执行日志里有明确
    错误码；软异常是 **SQL 跑通了、有结果、但结果可能是错的**——这类错误最危险，
    因为它不会自己暴露。
    """

    EMPTY_RESULT = "empty_result"
    """空结果：可能确实没有，也可能是过滤条件写错。"""

    CARDINALITY_DEVIATION = "cardinality_deviation"
    """基数异常：实际行数与计划预期量级偏离过大，典型成因是 join 扇出重复计数。"""

    SEMANTIC_MISMATCH = "semantic_mismatch"
    """语义不一致：SQL 实际计算的内容与用户问题对不上。"""

    AGGREGATION_UNREQUESTED = "aggregation_unrequested"
    """用户没要求汇总，SQL 却把明细聚合成了一个数（或按某维度折叠）。

    这是实测中静默错误的头号形态：问「台面类供应商的采购金额」，
    模型答一个 SUM——用户以为看到的是每一单的金额，实际拿到的是总额。
    数字本身没错，但回答的不是他问的问题，而且没有任何迹象提示这一点。
    """

    SHAPE_CONTRADICTS_PLAN = "shape_contradicts_plan"
    """SQL 的结构性行数与计划里声明的预期量级矛盾（如计划说数条、SQL 结构上只能出一行）。"""

    SELF_CHECK_NOT_RUN = "self_check_not_run"
    """语义自检本该做、但没做成（模型调用失败）。

    结果本身未必有问题，问题在于少了一道核对：以前这种情况什么都不留，
    从响应上看和「自检做了、没发现问题」一模一样。没核对过不能当成核对过。
    """

    BACKFILL_INCOMPLETE = "backfill_incomplete"
    """这一步用到了前面步骤的取值，交给它的却缺了一些。

    跨库时前一步的取值经回填抄进这一步的 SQL。回填每列最多给 50 个取值，超过就不给这一列的
    IN 列表；前一步结果在执行时也可能已经被截断。这两种情况下，第一步查出 300 个单号、第二步
    只用上 50 个，结果照样「成功」——不标出来就是静默错误。依赖这份回填的步骤，只有能确认
    它是用给全了的列筛的（最终 SQL 的 IN 列表或等值比较里只有给全了列表的那几列的取值），才
    不记；用到了被丢的取值、一个回填取值都没写、或者上一步结果本身就不全，都记。只按取值认，
    列名不算（同名列在几个库里很常见）。只是 JSON 没列全、IN 列表都给全了的不记。记在依赖这份
    回填的步骤上（见 `Text2SQLPipeline._incomplete_backfill`）。

    不叫 result_truncated：A2A 结果顶层已有同名字段，说的是某一步**自己的**结果被执行器截断；
    这里说的是这一步的**输入**（回填）丢了取值，它自己的结果可能一行没少。
    """

    RESULT_TRUNCATED = "result_truncated"
    """答案步骤自己的结果被执行器截断了，却仍被当成答案交付。

    只有工具循环会记这一条（`pipeline.delivery_checks`）：交付前检查发现答案句柄被截断，退回过
    一次，模型原样再交；或者在收尾轮里交付了它（收尾轮不退回，直接记）。流水线不记，校验器也不出。

    和 A2A 结果顶层的 `result_truncated` 不是一回事：顶层那个是 any(steps[].truncated)，任何一步
    被截断就为真，不管是哪种模式、有没有人提醒过，它本身也不进 `has_risk`。这一条记在答案步骤的
    `risk_findings` 里，所以 `has_risk` 跟着为真。有它的时候顶层的 `result_truncated` 一定也为真；
    反过来不成立。
    """


SELF_CHECK_PASSED = "passed"
"""语义自检做了，SQL 的实际行为与问题一致。"""

SELF_CHECK_MISMATCH = "mismatch"
"""语义自检做了，发现不一致（对应一条 `semantic_mismatch`）。"""

SELF_CHECK_PARTIAL = "partial"
"""
语义自检做了：返回的数据是对的，只是没覆盖所问的全部（`ValidationOutcome.unanswered` 说缺哪部分）。

不算风险、不进 `risk_findings`：数据本身没错，整份作废的话，客服手里明明有「当前工序：封边」，
也只能说查不到。缺的那部分经契约 §4.6.2 的 `steps[].unanswered` 交给调用方。只有最后一步、
而且真的查到了行时才有；别的情况照旧按不一致处理（见 `ResultValidator.validate`）。
"""

SELF_CHECK_NOT_RUN = "not_run"
"""语义自检本该做，模型调用失败，没有结论（对应一条 `self_check_not_run`）。"""

SELF_CHECK_NOT_APPLICABLE = "not_applicable"
"""这一步本来就不做语义自检：没开、没配模型、空结果，或者是没有步骤目标的中间步骤。"""


@dataclass
class CardinalityExpectation:
    """把「数条」这类自然语言量级映射为可比较的行数区间。"""

    label: str
    low: int
    high: int

    def contains(self, row_count: int) -> bool:
        return self.low <= row_count <= self.high


@dataclass
class ValidationFinding:
    """一条校验发现。"""

    anomaly: AnomalyType
    detail: str
    severity: str = "warn"
    """warn：提示但不阻断；block：需要回溯重来。"""


@dataclass
class ValidationOutcome:
    """校验结论。"""

    passed: bool
    """没有需要回溯的发现，**并且**该做的语义自检确实做了。自检没做成时为 False。"""

    findings: List[ValidationFinding] = field(default_factory=list)
    self_check_paraphrase: Optional[str] = None
    """语义自检时模型对 SQL 的自然语言复述，便于排查与展示。"""

    self_check: str = SELF_CHECK_NOT_APPLICABLE
    """语义自检的实际状态：passed / partial / mismatch / not_run / not_applicable。"""

    unanswered: str = ""
    """自检是 partial 时，所问里没有覆盖到的部分（模型写的一句话）；其余情况是空串。"""

    self_check_error: str = ""
    """自检没做成时，是哪一类错误（异常类名）。"""

    self_check_reason: str = ""
    """审阅者给结论时写的那句理由，判「一致」时也有。只进阶段日志，不进 `to_dict`。"""

    @property
    def should_retry(self) -> bool:
        return any(f.severity == "block" for f in self.findings)

    def to_dict(self) -> dict:
        return {
            "passed": self.passed,
            "should_retry": self.should_retry,
            "findings": [
                {"anomaly": f.anomaly.value, "detail": f.detail, "severity": f.severity}
                for f in self.findings
            ],
            "self_check_paraphrase": self.self_check_paraphrase,
            "self_check": self.self_check,
            "self_check_error": self.self_check_error,
            "unanswered": self.unanswered,
        }
