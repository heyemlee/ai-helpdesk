"""
流水线的金标轨迹（设计稿 pipeline-large-intermediate §8.1 第 2 条）：`python -m benchmark.golden_pipeline`
离线回放跨库大中间结果那五道难例（hard21–25，`benchmark/hard_cases_bizdb.json`）。

规划和 SQL 生成换成按脚本出牌的替身，其余都照真的走：在按固定种子现建的精简业务库上抽词、检索，
按脚本的计划逐步生成、执行、回填、修复、校验，最后打分。每题的脚本：

1. 规划给两步：第一步在一个库里查出相关的订单号，第二步到另一个库里按这些单号算答案；
2. 第一步写题目里的 `first_step_sql`（去掉 `erp.` / `prod.` / `svc.` 这样的库别名）；
3. 第二步照回填写（`write_placeholder_or_copy`）：回填给了句柄引用（提示词里有
   `order_no IN ({{r1.order_no}})` 那一行）就照抄那一行，写题目的模板（`GoldenCase.second.sql`）；没给就是
   今天的写法（`copy_listed_values`），从回填的 JSON 里抄列出来的单号，最多 50 个，模拟今天的失败——答案
   只算了一部分，回填完整性检查给第二步记一条 `backfill_incomplete`。

所以 `--backfill literal` 预期 0/5 答对、5/5 的回填路径是 flagged、0 条静默错误；`--backfill handle`
（开着句柄回填）预期 5/5 答对、5/5 走 handle、0 条静默错误。不是这样就以非零退出：模型没参与，错的只能
是管道。判的是回填路径，不是「有没有风险提示」：hard23 问的是「有几张」，句子里没有「多少」「统计」这类
词，`COUNT(*)` 又把结果收成一行，形状检查会另记一条 `aggregation_unrequested`，答对的时候也有（12-04、
12-07 循环答对的 hard23 都带着它）。

两条反例（`--scenario`，都只在 `--backfill handle` 下回放）：
- `misplaced_placeholder`：给了引用，第二步却把占位符写在 IN 外面（`order_no = {{r1.order_no}}`）→ 展开报
  `bad_position`，当成一次执行失败进修复 → 修复（`repairs` 里按顺序给修复调用的回答）照修复提示词里
  占位符那一条把它放回 `IN ( )` → 重新展开、执行。预期 5/5 答对、5/5 走 handle、每题修复 1 次；
- `copied_under_handle`：给了引用，第二步却照今天的写法从 JSON 里抄单号 → 引用没展开，按丢了取值算
  （设计稿 §5.4），被标记。预期 0/5 答对、5/5 flagged、0 条静默错误。

规划、生成之外还会调模型的环节（抽词、语义自检、Rerank、Embedding）不替换，所以只在离线环境回放：
没有模型凭证、Embedding 走本地、没有 Rerank 的 Key——这时它们走规则或 Mock，和离线 CI 一样。配了任何
一项就拒绝回放（退出码 2），保证一次真实模型都不调。语义自检复用规划的客户端，替身说自己「按脚本回答」，
自检按不适用处理，也和离线 CI 一样。

报告写 `golden_replay: true`，`benchmark.compare` 不收；回放不记用量，成本汇总里的模型调用数是 0。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Callable, Deque, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple
from unittest import mock

from ai_sql_agent.generation.coder_client import CoderModelClient, CoderModelConfig
from ai_sql_agent.pipeline import Text2SQLPipeline
from ai_sql_agent.pipeline import text2sql_pipeline as pipeline_module
from ai_sql_agent.pipeline.objects import PipelineConfig
from ai_sql_agent.planning.cot_planner import CotPlanner
from benchmark.backfill import BACKFILL_SETTINGS, DEFAULT_BACKFILL, PATH_FLAGGED, PATH_HANDLE
from benchmark.runner import HARD_CASES_BIZDB, BenchmarkReport, BenchmarkRunner

DATASET = HARD_CASES_BIZDB
"""五道题都在精简业务库那份难例集里。"""

GOLDEN_IDS = ("hard21", "hard22", "hard23", "hard24", "hard25")

GOLDEN_BANNER = (
    "流水线金标轨迹回放（hard21–25）：规划和 SQL 生成按脚本回放、不调模型，只验证从回填到打分的管道；"
    "分数不代表模型水平，报告标 golden_replay，benchmark.compare 不收。"
)

EXIT_GOLDEN_FAILED = 1
"""回放的结果和预期不符：模型没参与，错的只能是管道。"""

EXIT_USAGE = 2
"""用法不对，或者不在离线环境里（会调真实模型）。"""

KEY_COLUMN = "order_no"
"""五道题两步之间传的都是订单号。"""


@dataclass(frozen=True)
class PlanStep:
    """计划里的一步，和这一步按脚本写的 SQL。"""

    database: str
    objects: str
    instruction: str
    output: str
    cardinality: str
    sql: str
    """第一步是要执行的 SQL；第二步是模板：上一步的单号写成 `{{r1.order_no}}`。"""


@dataclass(frozen=True)
class GoldenCase:
    """一道题的脚本：两步计划，第一步的 SQL，第二步的模板。"""

    item_id: str
    first: PlanStep
    second: PlanStep
    key: str = KEY_COLUMN

    @property
    def placeholder(self) -> str:
        return "{{r1.%s}}" % self.key

    def plan_text(self) -> str:
        """规划模型的回答：照规划提示词要的格式写两步（`CotStepParser` 认的就是它）。"""
        return "\n".join(
            f"步骤{number}：\n(\n"
            f"  数据库: {step.database},\n"
            f"  处理对象: {step.objects},\n"
            f"  操作指令: {step.instruction},\n"
            f"  输出目标: {step.output},\n"
            f"  预期输出量级: {step.cardinality}\n)"
            for number, step in enumerate((self.first, self.second), start=1)
        )


def _two_steps(item_id: str, first: Tuple[str, ...], second: Tuple[str, ...]) -> GoldenCase:
    return GoldenCase(item_id, PlanStep(*first), PlanStep(*second))


GOLDEN_CASES: Dict[str, GoldenCase] = {
    case.item_id: case
    for case in (
        _two_steps(
            "hard21",
            ("prod_db", "work_order.order_no，work_order.is_rush",
             "在work_order表中筛选is_rush等于1的加急生产记录；输出这些记录的order_no",
             "work_order.order_no", "数百条",
             "SELECT order_no FROM work_order WHERE is_rush = 1"),
            ("erp_db", "orders.order_no，orders.contract_amount",
             "先读取上一步结果中的order_no列表；在orders表中筛选order_no在该列表内的订单；最后对contract_amount求和",
             "total_contract_amount", "单条",
             "SELECT SUM(contract_amount) AS total_contract_amount FROM orders "
             "WHERE order_no IN ({{r1.order_no}})"),
        ),
        _two_steps(
            "hard22",
            ("svc_db", "service_ticket.order_no，service_ticket.issue_type",
             "在service_ticket表中筛选issue_type为缺件的售后工单；输出去重后的order_no",
             "service_ticket.order_no", "数百条",
             "SELECT DISTINCT order_no FROM service_ticket WHERE issue_type = '缺件'"),
            ("erp_db", "orders.order_no，orders.order_status",
             "先读取上一步结果中的order_no列表；在orders表中筛选order_no在该列表内的订单；最后按order_status分组计数",
             "orders.order_status，order_count", "数条",
             "SELECT order_status, COUNT(*) AS order_count FROM orders "
             "WHERE order_no IN ({{r1.order_no}}) GROUP BY order_status"),
        ),
        _two_steps(
            "hard23",
            ("erp_db", "orders.order_no，orders.signed_date",
             "在orders表中筛选signed_date在2026年内的订单；输出这些订单的order_no",
             "orders.order_no", "数百条",
             "SELECT order_no FROM orders WHERE signed_date >= '2026-01-01' AND signed_date < '2027-01-01'"),
            ("prod_db", "work_order.order_no，work_order.production_status",
             "先读取上一步结果中的order_no列表；在work_order表中筛选order_no在该列表内、production_status为生产中的记录；最后计数",
             "order_count", "单条",
             "SELECT COUNT(*) AS order_count FROM work_order "
             "WHERE production_status = '生产中' AND order_no IN ({{r1.order_no}})"),
        ),
        _two_steps(
            "hard24",
            ("erp_db", "orders.order_no，orders.contract_amount",
             "在orders表中筛选contract_amount大于等于100000的订单；输出这些订单的order_no",
             "orders.order_no", "数百条",
             "SELECT order_no FROM orders WHERE contract_amount >= 100000"),
            ("svc_db", "delivery.order_no，delivery.delivery_status",
             "先读取上一步结果中的order_no列表；在delivery表中筛选order_no在该列表内、delivery_status为已送达的记录；最后计数",
             "delivered_orders", "单条",
             "SELECT COUNT(*) AS delivered_orders FROM delivery "
             "WHERE delivery_status = '已送达' AND order_no IN ({{r1.order_no}})"),
        ),
        _two_steps(
            "hard25",
            ("svc_db", "delivery.order_no，delivery.delivery_method",
             "在delivery表中筛选delivery_method为物流的配送记录；输出这些记录的order_no",
             "delivery.order_no", "数百条",
             "SELECT order_no FROM delivery WHERE delivery_method = '物流'"),
            ("prod_db", "work_order.order_no，work_order.current_stage",
             "先读取上一步结果中的order_no列表；在work_order表中筛选order_no在该列表内的记录；最后按current_stage分组计数",
             "work_order.current_stage，order_count", "数条",
             "SELECT current_stage, COUNT(*) AS order_count FROM work_order "
             "WHERE order_no IN ({{r1.order_no}}) GROUP BY current_stage"),
        ),
    )
}
"""
五道题的脚本。第一步的 SQL 就是题目的 `first_step_sql` 去掉库别名；第二步的模板是题目的金标 SQL，跨库子查询
换成 `{{r1.order_no}}`（有测试核对：两者都和题集对得上，模板换上第一步的全部单号跑出来就是标准答案）。
计划的「预期输出量级」照实际行数写，基数检查不会多报。
"""


class GoldenReplayError(RuntimeError):
    """流水线没有照金标脚本走：多要了一次规划或生成、提前停了，或者第二步的提示词里没有上一步的结果。"""


class ReplayNeedsOffline(RuntimeError):
    """配着模型凭证、远端 Embedding 或 Rerank 的 Key：回放会真调模型，拒绝回放。"""


Responder = Callable[[GoldenCase, str], str]
"""SQL 生成（或修复）的一次回答：拿这道题的脚本和这一次的提示词，返回模型会写的 SQL。"""


def first_step_sql(case: GoldenCase, prompt: str) -> str:
    """第一步：照题目的 `first_step_sql` 写。"""
    return case.first.sql


_BACKFILL_JSON = re.compile(r"(?:部分|完整)结果（JSON）：\n(\{.*\})")


def listed_backfill(prompt: str) -> Dict[str, Any]:
    """提示词里上一步结果的 JSON（`_serialize_step_result` 写的那一段，最多列 50 行）。"""
    match = _BACKFILL_JSON.search(prompt)
    if not match:
        raise GoldenReplayError("第二步的提示词里没有上一步结果的 JSON：回填没有传到第二步")
    return json.loads(match.group(1))


def _sql_literal(value: Any) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return "'" + str(value).replace("'", "''") + "'"


def _offered_reference(case: GoldenCase, prompt: str) -> bool:
    """回填给了这一列的句柄引用：提示词里有 `order_no IN ({{r1.order_no}})` 那一行（`_serialize_step_result`）。"""
    return f"  {case.key} IN ({case.placeholder})" in prompt


def write_placeholder_or_copy(case: GoldenCase, prompt: str) -> str:
    """
    第二步：回填给了引用就照抄那一行，写题目的模板（`GoldenCase.second.sql`），执行前展开成全部单号；
    没给就是今天的写法（`copy_listed_values`）。
    """
    if _offered_reference(case, prompt):
        return case.second.sql
    return copy_listed_values(case, prompt)


def misplace_placeholder(case: GoldenCase, prompt: str) -> str:
    """
    反例一：回填给了引用，第二步却把占位符写在 IN 外面（`order_no = {{r1.order_no}}`）。展开时报
    `bad_position`，当成一次执行失败进修复。
    """
    if not _offered_reference(case, prompt):
        raise GoldenReplayError(f"{case.item_id} 第二步的提示词里没有句柄引用：回填没有给引用")
    written = f"IN ({case.placeholder})"
    if written not in case.second.sql:
        raise GoldenReplayError(f"{case.item_id} 的模板里没有 {written}")
    return case.second.sql.replace(written, f"= {case.placeholder}", 1)


def repair_placeholder(case: GoldenCase, prompt: str) -> str:
    """
    反例一的修复：照修复提示词里占位符那一条（`repairer.PLACEHOLDER_RULE`），把占位符放回 `IN ( )`，
    写回题目的模板。修复看的是模板，提示词里没有那一条、或者拿到的不是模板，就是没照脚本走。
    """
    from ai_sql_agent.repair.repairer import PLACEHOLDER_RULE

    if PLACEHOLDER_RULE not in prompt:
        raise GoldenReplayError(f"{case.item_id} 的修复提示词里没有占位符那一条")
    if case.placeholder not in prompt:
        raise GoldenReplayError(f"{case.item_id} 的修复提示词里没有模板：修复拿到的是展开后的 SQL")
    return case.second.sql


def copy_despite_reference(case: GoldenCase, prompt: str) -> str:
    """反例二：回填给了引用，第二步却照今天的写法从 JSON 里抄单号（`copy_listed_values`）。"""
    if not _offered_reference(case, prompt):
        raise GoldenReplayError(f"{case.item_id} 第二步的提示词里没有句柄引用：回填没有给引用")
    return copy_listed_values(case, prompt)


def copy_listed_values(case: GoldenCase, prompt: str) -> str:
    """
    今天的写法：从回填的 JSON 里抄列出来的单号（JSON 最多列 50 行），写成字面量 IN 列表。

    上一步超过 50 行时，这只是一部分单号，答案跟着只算了一部分——hard21–25 在 12-04 的流水线组里就是
    这么错的。
    """
    rows = listed_backfill(prompt).get("rows") or []
    values = list(dict.fromkeys(row.get(case.key) for row in rows if row.get(case.key) is not None))
    if not values:
        raise GoldenReplayError(f"{case.item_id} 第二步的提示词里，上一步结果没有 {case.key} 的取值")
    return case.second.sql.replace(case.placeholder, ", ".join(_sql_literal(value) for value in values))


@dataclass(frozen=True)
class Expectation:
    """某种回填做法下，回放应该得到的结果。"""

    correct: int
    backfill: str
    """每一题的回填路径（`benchmark.backfill`）。"""

    silent: int = 0
    handle_error: Optional[str] = None
    """每一题第二步记的句柄展开报错码（`steps[].handle_error`）；None 是没有报错。"""

    repairs: int = 0
    """每一题第二步修复了几次。"""


@dataclass(frozen=True)
class Scenario:
    """
    一套回放脚本：第二步怎么写、修复调用怎么回答、回放哪几题，以及在各种回填做法下应该得到什么。

    第一步的 SQL 所有脚本都一样（`first_step_sql`）。修复调用按顺序取 `repairs` 里的回答；脚本里没写
    修复的回答却触发了修复，就是没照脚本走。
    """

    name: str
    description: str
    second_step: Responder
    repairs: Tuple[Responder, ...] = ()
    ids: Tuple[str, ...] = GOLDEN_IDS
    expected: Mapping[str, Expectation] = field(default_factory=dict)


SCENARIOS: Dict[str, Scenario] = {
    "golden": Scenario(
        name="golden",
        description="第二步照回填写：给了句柄引用就写模板，没给就从 JSON 里抄列出来的单号（最多 50 个）",
        second_step=write_placeholder_or_copy,
        expected={
            "literal": Expectation(correct=0, backfill=PATH_FLAGGED),
            "handle": Expectation(correct=5, backfill=PATH_HANDLE),
        },
    ),
    "misplaced_placeholder": Scenario(
        name="misplaced_placeholder",
        description="反例：占位符写在 IN 外面，展开报 bad_position，修复放回 IN ( ) 后答对",
        second_step=misplace_placeholder,
        repairs=(repair_placeholder,),
        expected={
            "handle": Expectation(correct=5, backfill=PATH_HANDLE, handle_error="bad_position", repairs=1),
        },
    ),
    "copied_under_handle": Scenario(
        name="copied_under_handle",
        description="反例：给了句柄引用，第二步却从 JSON 里抄单号，被标记",
        second_step=copy_despite_reference,
        expected={"handle": Expectation(correct=0, backfill=PATH_FLAGGED)},
    ),
}
"""按名字找回放脚本（`--scenario`）。"""


class ScriptedPlanner:
    """
    规划模型的替身：每题按脚本给一份计划，签名同 `ThinkingModelClient.generate`，不发任何请求。

    流水线的语义自检复用规划的客户端（`Text2SQLPipeline.__init__`）。替身说自己在「按脚本回答」
    （`answers_from_mock`），自检按不适用处理、不调它——和离线 CI 里规划客户端走 Mock 时一样。
    """

    def __init__(self) -> None:
        self.item_id = ""
        self.calls = 0
        self._plans: Deque[str] = deque()

    def load(self, item_id: str, plans: Sequence[str]) -> None:
        self.item_id, self.calls, self._plans = item_id, 0, deque(plans)

    def answers_from_mock(self) -> bool:
        return True

    def generate(self, prompt: str) -> str:
        self.calls += 1
        if not self._plans:
            raise GoldenReplayError(
                f"{self.item_id} 的脚本只有 1 份计划，流水线要了第 {self.calls} 次规划：多半是计划和库对不上、重新规划了"
            )
        return self._plans.popleft()

    def check_finished(self) -> None:
        if self._plans:
            raise GoldenReplayError(f"{self.item_id} 的计划没用上：流水线没有调规划")


class ScriptedCoder:
    """
    SQL 生成和修复的替身：按顺序拿脚本里的回答，签名同 `CoderModelClient`，不发任何请求。

    每次生成都记下提示词（`prompts`），测试里看第二步拿到的回填。`clean_sql` 交给真的 Coder 客户端，
    执行的 SQL 和模型写出这段文字时一样。说自己有模型可用（`model_available`），修复就走模型那条路、
    来要脚本里的回答，不会悄悄退回启发式修复。
    """

    def __init__(self, case: GoldenCase, responders: Sequence[Responder], cleaner: CoderModelClient):
        self.case = case
        self.prompts: List[str] = []
        self._responders: Deque[Responder] = deque(responders)
        self._cleaner = cleaner

    def model_available(self) -> bool:
        return True

    def answers_from_mock(self) -> bool:
        return False

    def generate_sql(self, prompt: str) -> str:
        self.prompts.append(prompt)
        if not self._responders:
            raise GoldenReplayError(
                f"{self.case.item_id} 的脚本只有 {len(self.prompts) - 1} 次 SQL 生成，流水线要了第 "
                f"{len(self.prompts)} 次：没有照脚本走（输出字段检查、单库检查或者修复多要了一次）"
            )
        return self._responders.popleft()(self.case, prompt)

    def clean_sql(self, text: str) -> str:
        return self._cleaner.clean_sql(text)

    def check_finished(self) -> None:
        if self._responders:
            raise GoldenReplayError(
                f"{self.case.item_id} 的脚本还剩 {len(self._responders)} 次 SQL 生成没用上"
                f"（用了 {len(self.prompts)} 次）：流水线提前停了"
            )


class GoldenReplayPipeline(Text2SQLPipeline):
    """
    流水线模式、规划和生成按脚本回放：每题按问题找到脚本，跑完核对脚本正好用完。

    SQL 生成的客户端是 `_run_step` 每一步现建的（`text2sql_pipeline.CoderModelClient`），回放时把它换成
    这一题的替身，跑完换回去；修复用的客户端也换成同一个替身。没照脚本走时抛 `GoldenReplayError`，评测器
    把它记成这一题「pipeline 异常」、判错。
    """

    def __init__(self, config: PipelineConfig, scripts: Mapping[str, Tuple[GoldenCase, Scenario]]):
        if config.mode != "pipeline":
            raise ValueError("流水线的金标轨迹只回放流水线：PipelineConfig.mode 要是 pipeline")
        self.planner = ScriptedPlanner()
        self._golden = dict(scripts)
        self._cleaner = CoderModelClient(CoderModelConfig(use_mock_when_no_api_key=True))
        super().__init__(config)
        self.coders: Dict[str, ScriptedCoder] = {}
        """每题用过的 SQL 生成替身（题号 → 替身），测试里看提示词。"""

    def _build_cot_planner(self) -> CotPlanner:
        return CotPlanner(thinking_client=self.planner)

    def run(self, query: str, *args: Any, **kwargs: Any):
        if query not in self._golden:
            raise GoldenReplayError(f"这道题没有金标轨迹：{query}")
        case, scenario = self._golden[query]
        coder = ScriptedCoder(
            case, (first_step_sql, scenario.second_step, *scenario.repairs), self._cleaner
        )
        self.coders[case.item_id] = coder
        self.planner.load(case.item_id, [case.plan_text()])
        repair_client = self.sql_repair.coder_client
        self.sql_repair.coder_client = coder
        try:
            with mock.patch.object(pipeline_module, "CoderModelClient", lambda *_args, **_kwargs: coder):
                result = super().run(query, *args, **kwargs)
        finally:
            self.sql_repair.coder_client = repair_client
        self.planner.check_finished()
        coder.check_finished()
        return result


def online_components(settings=None) -> List[str]:
    """会让回放真调模型的配置（不含任何 Key 和地址）；空列表才能回放。"""
    if settings is None:
        from ai_sql_agent.core import get_settings

        settings = get_settings()
    found = []
    if settings.has_model_credentials:
        found.append("模型凭证（抽词会真调模型）")
    if settings.embedding_backend != "local":
        found.append(f"Embedding 走 {settings.embedding_backend}")
    if settings.resolved_rerank_api_key():
        found.append("Rerank 的 Key")
    return found


def scripts_by_query(
    dataset: Sequence[Mapping[str, Any]], scenario: Scenario
) -> Dict[str, Tuple[GoldenCase, Scenario]]:
    """问题原文 → (脚本, 这一套回放)。流水线拿到的只有问题原文，按它找脚本；题集里缺了题就报错。"""
    by_id = {str(item.get("id")): item for item in dataset}
    missing = sorted(set(scenario.ids) - set(by_id))
    if missing:
        raise GoldenReplayError(f"题集里没有这几道金标题：{'、'.join(missing)}")
    return {str(by_id[item_id]["query"]): (GOLDEN_CASES[item_id], scenario) for item_id in scenario.ids}


@contextmanager
def golden_pipeline_runner(
    *,
    scenario: str = "golden",
    backfill: str = DEFAULT_BACKFILL,
    access_check: Optional[Callable] = None,
) -> Iterator[BenchmarkRunner]:
    """
    跑流水线金标轨迹的评测器：现建精简业务库（同 `--hard`、`--customer`），流水线换成按脚本回放的那个。
    不在离线环境里时抛 `ReplayNeedsOffline`，库都不建。
    """
    from benchmark.customer import simple_erp_runner

    chosen = SCENARIOS[scenario]
    online = online_components()
    if online:
        raise ReplayNeedsOffline(
            f"金标轨迹只在离线环境回放：现在配着{'、'.join(online)}，规划和生成之外的环节会真调模型。"
            "换一个没有这些配置的环境跑（比如 test-backend 的干净副本，或者 CI）。"
        )
    dataset = json.loads(DATASET.read_text(encoding="utf-8"))
    scripts = scripts_by_query(dataset, chosen)
    with simple_erp_runner(
        dataset_path=DATASET,
        access_check=access_check,
        mode="pipeline",
        backfill=backfill,
        prefix="golden-pipeline-",
        pipeline_factory=lambda config: GoldenReplayPipeline(config, scripts),
    ) as runner:
        yield runner


def verdict(report: BenchmarkReport, *, scenario: Scenario, backfill: str) -> List[str]:
    """回放的结果哪里和预期不符；空列表是全部符合。"""
    expected = scenario.expected[backfill]
    items = list(report.items)
    problems: List[str] = []
    if report.incomplete:
        problems.append(f"没跑完（{report.abort_reason}）")
    replayed = sorted(item.item_id for item in items)
    if replayed != sorted(scenario.ids):
        problems.append(f"回放的题是 {'、'.join(replayed) or '（没有）'}，应该正好是 {'、'.join(scenario.ids)} 各一遍")
    strayed = [item.item_id for item in items if (item.error or "").startswith("pipeline异常")]
    if strayed:
        problems.append(f"{'、'.join(strayed)} 没有照脚本走（见上面的 error）")
    correct = sum(1 for item in items if item.correct)
    if correct != expected.correct:
        problems.append(f"答对 {correct}/{len(items)}，预期 {expected.correct}/{len(scenario.ids)}")
    other_paths = [f"{item.item_id}={item.backfill}" for item in items if item.backfill != expected.backfill]
    if other_paths:
        problems.append(f"回填路径应该都是 {expected.backfill}，这几题不是：{'、'.join(other_paths)}")
    silent = [item.item_id for item in items if item.silent_error]
    if len(silent) != expected.silent:
        problems.append(f"静默错误 {len(silent)} 条（{'、'.join(silent) or '无'}），预期 {expected.silent} 条")
    other_errors = [
        f"{item.item_id}={_second_step(item).get('handle_error')}"
        for item in items
        if _second_step(item).get("handle_error") != expected.handle_error
    ]
    if other_errors:
        problems.append(f"第二步的句柄报错应该都是 {expected.handle_error}，这几题不是：{'、'.join(other_errors)}")
    other_repairs = [
        f"{item.item_id}={_second_step(item).get('repairs')}"
        for item in items
        if (_second_step(item).get("repairs") or 0) != expected.repairs
    ]
    if other_repairs:
        problems.append(f"第二步应该都修复 {expected.repairs} 次，这几题不是：{'、'.join(other_repairs)}")
    return problems


def _second_step(item) -> Mapping[str, Any]:
    """一题报告里第二步的字段（`benchmark.backfill.STEP_FIELDS`）；没有第二步时是空的。"""
    steps = list(item.steps or [])
    return steps[1] if len(steps) > 1 and isinstance(steps[1], Mapping) else {}


def describe_item(item) -> str:
    """回放的一题一行：对错、回填路径、风险提示、每一步的行数。"""
    steps = " → ".join(
        f"第 {number} 步 {step.get('row_count')} 行" + ("" if step.get("success") else "（没查成）")
        for number, step in enumerate(item.steps or [], start=1)
    )
    flags = "、".join(item.flag_reasons) or "无"
    second = _second_step(item)
    extras = "".join(
        part
        for part in (
            f" · 句柄报错 {second['handle_error']}" if second.get("handle_error") else "",
            f" · 修复 {second['repairs']} 次" if second.get("repairs") else "",
        )
    )
    line = (
        f"  [{item.item_id}] {'答对' if item.correct else '答错'} · 回填路径 {item.backfill} · "
        f"风险提示 {flags} · {steps or '没有步骤'}{extras}"
    )
    return line + (f"\n      error: {item.error}" if item.error else "")


def main(argv: Optional[Sequence[str]] = None) -> int:
    from benchmark.report import build_run_report, relative_dataset, utc_now, write_report

    parser = argparse.ArgumentParser(
        description="流水线金标轨迹：离线回放 hard21–25（跨库大中间结果），规划和 SQL 生成按脚本、不调模型"
    )
    parser.add_argument(
        "--backfill",
        choices=BACKFILL_SETTINGS,
        default=DEFAULT_BACKFILL,
        help="流水线的回填做法，同 run_benchmark --backfill（默认 literal：开关关着；handle 开句柄回填，即部署的默认）",
    )
    parser.add_argument(
        "--scenario",
        choices=sorted(SCENARIOS),
        default="golden",
        help="回放哪一套脚本（默认 golden）",
    )
    parser.add_argument(
        "--output",
        help="运行报告写到哪里；不指定就写到 runtime_data/benchmark/<UTC 时间>-hard-golden-pipeline.json",
    )
    args = parser.parse_args(argv)
    scenario = SCENARIOS[args.scenario]
    if args.backfill not in scenario.expected:
        parser.error(f"回放脚本 {scenario.name} 没有写 --backfill {args.backfill} 下的预期")

    print(GOLDEN_BANNER, flush=True)
    started_at = utc_now()
    try:
        with golden_pipeline_runner(scenario=scenario.name, backfill=args.backfill) as runner:
            report = runner.run(ids=list(scenario.ids))
    except ReplayNeedsOffline as exc:
        print(f"[金标轨迹] {exc}", file=sys.stderr)
        return EXIT_USAGE

    print("=" * 60)
    print(f"脚本 {scenario.name}（{scenario.description}）  --backfill {args.backfill}")
    for item in report.items:
        print(describe_item(item))
    silent = sum(1 for item in report.items if item.silent_error)
    print(f"答对 {report.correct}/{report.total}，静默错误 {silent} 条")

    payload = build_run_report(
        suite="hard",
        mode="pipeline",
        rounds=[report],
        rounds_planned=1,
        started_at=started_at,
        dataset=relative_dataset(DATASET),
        options={
            "repair": True,
            "categories": [],
            "limit": None,
            "backfill": args.backfill,
            "scenario": scenario.name,
        },
        golden_replay=True,
    )
    target = write_report(payload, args.output, suite="hard", mode="pipeline", variant="golden")
    print(f"\n报告已写入 {target}")

    problems = verdict(report, scenario=scenario, backfill=args.backfill)
    if problems:
        print(
            f"[金标轨迹] 和预期不符：{'；'.join(problems)}。规划和生成按脚本回放、没调模型，这是管道的问题。",
            file=sys.stderr,
        )
        return EXIT_GOLDEN_FAILED
    expected = scenario.expected[args.backfill]
    print(
        f"金标轨迹符合预期：答对 {expected.correct}/{len(scenario.ids)}，回填路径全是 {expected.backfill}，"
        f"静默错误 {expected.silent} 条（分数不代表模型水平）。"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
