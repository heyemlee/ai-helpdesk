"""
金标轨迹（设计稿 §7.3）：`python -m benchmark.run_benchmark --smoke --mode loop` 离线回放的脚本。

`SMOKE_IDS` 四条各一份：用金标 SQL 走 search_schema / run_sql / submit，跨库那条拆成两步，
第二步写 {{r1.列名}} 引用第一步的结果。回放时工具循环一次模型都不调：每题换上一个按脚本出牌的
transport（`GoldenTransport`），循环、执行前检查、句柄展开、执行、结果校验、转成流水线的步骤、
打分都照真的走。循环之外的环节（抽词、语义自检）照常：没有模型凭证时走 Mock，CI 就是这样。

所以它只验证「从工具到打分」这条管道通不通，**分数不代表模型的水平**：报告里写
`golden_replay: true`，`benchmark.compare` 遇到它直接拒绝比较。有一题没答对、哪一轮没把这几题
正好回放一遍，或者循环没有照着脚本走完（多要了一轮、提前停了），`run_benchmark` 以非零退出：
模型没参与，错的只能是管道。题集固定，不能和 `--dataset` / `--category` / `--limit` 一起用。

脚本照模型的写法：表名不带库前缀，库由 `database` 参数给（每条 SQL 只查一个库）。四份脚本把
三个工具和两种交付都走到：q003 用 final 交付，q010 先查再 submit，q046 先 search_schema，
q101 两步加句柄。
"""
from __future__ import annotations

import itertools
import json
from collections import deque
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Mapping, Optional, Sequence, Tuple

from ai_sql_agent.core.run_context import check_cancelled
from ai_sql_agent.core.tool_calls import (
    STOP_END,
    STOP_TOOL_USE,
    ToolCall,
    ToolChoice,
    ToolSpec,
    ToolTurn,
    check_tool_request,
)
from ai_sql_agent.pipeline import Text2SQLPipeline
from ai_sql_agent.pipeline.agent_loop import AgentLoop, AgentLoopModelClient, AgentLoopModelConfig
from ai_sql_agent.pipeline.loop_tools import RUN_SQL, SEARCH_SCHEMA, SUBMIT, LoopBudget
from ai_sql_agent.pipeline.objects import PipelineConfig

DATASET = Path(__file__).parent / "dataset.json"
"""金标轨迹只为这份题集的冒烟题写了脚本。"""

GOLDEN_MODEL = "golden-replay"
"""回放时循环 client 用的模型名，只进日志；回放不记用量，成本汇总里的模型调用数和 token 都是 0。"""

GOLDEN_BANNER = (
    "金标轨迹回放（--smoke --mode loop）：工具循环按脚本回放、不调模型，只验证循环从工具到打分的管道；"
    "分数不代表模型水平，报告标 golden_replay，benchmark.compare 不收。"
)

Call = Tuple[str, Dict[str, Any]]
Turn = Sequence[Call]


def _call(name: str, **arguments: Any) -> Call:
    return name, arguments


GOLDEN_SCRIPTS: Dict[str, List[Turn]] = {
    # 单表，final 交付：一轮就结束
    "q003": [
        [_call(
            RUN_SQL,
            database="erp_db",
            sql="SELECT supplier_name FROM supplier WHERE on_time_rate < 0.9",
            purpose="准时率低于 0.9 的供应商",
            final=True,
        )],
    ],
    # 单表，先查、下一轮再 submit
    "q010": [
        [_call(
            RUN_SQL,
            database="pm_db",
            sql="SELECT project_name FROM project WHERE actual_cost > budget_amt",
            purpose="实际成本超过预算的项目",
        )],
        [_call(SUBMIT, handles=["r1"])],
    ],
    # 两表 JOIN，先在指定的库里 search_schema（预取已经给过的表只列名）
    "q046": [
        [_call(SEARCH_SCHEMA, query="物料 安全库存 库存快照", database="wms_db")],
        [_call(
            RUN_SQL,
            database="wms_db",
            sql=(
                "SELECT m.material_name FROM material m "
                "JOIN stock_snapshot s ON m.material_code = s.material_code "
                "WHERE s.on_hand_qty < m.safety_stock"
            ),
            purpose="库存低于安全库存的物料",
            final=True,
        )],
    ],
    # 跨库：pm_db 查出项目编号，erp_db 用 {{r1.project_code}} 接着查，交付 r1、r2
    "q101": [
        [_call(
            RUN_SQL,
            database="pm_db",
            sql="SELECT project_code FROM project WHERE actual_cost > budget_amt",
            purpose="实际成本超过预算的项目编号",
        )],
        [_call(
            RUN_SQL,
            database="erp_db",
            sql=(
                "SELECT job_no, SUM(po_amt) AS total_po_amt FROM purchase_order "
                "WHERE job_no IN ({{r1.project_code}}) GROUP BY job_no"
            ),
            purpose="这些项目各自的采购总金额",
            final=True,
        )],
    ],
}


class GoldenReplayError(RuntimeError):
    """循环没有照金标脚本走：多要了一轮、提前停了、或者收尾轮里脚本要调别的工具。"""


class GoldenTransport:
    """
    按脚本逐轮出牌的 transport，签名同 `ModelTransport.chat_tools`，不发任何请求。

    照 transport 的样子过取消检查点，但不记用量：没有调模型，成本汇总里不该多出模型调用。
    脚本用完了还被调用就抛 `GoldenReplayError`，带上最后一批工具结果，方便看循环卡在哪。
    """

    def __init__(self, item_id: str, script: Sequence[Turn]):
        self.item_id = item_id
        self.calls = 0
        self._turns: Deque[Turn] = deque(script)
        self._ids = itertools.count(1)

    @property
    def remaining(self) -> int:
        return len(self._turns)

    def chat_tools(
        self,
        url: str,
        messages: List[Dict[str, Any]],
        *,
        model: str,
        tools: Sequence[ToolSpec],
        tool_choice: ToolChoice = "auto",
        max_tokens: int = 0,
    ) -> ToolTurn:
        check_cancelled()
        tools = tuple(tools)
        check_tool_request(tools, tool_choice)
        self.calls += 1
        if not self._turns:
            raise GoldenReplayError(
                f"{self.item_id} 的金标轨迹只有 {self.calls - 1} 轮，循环要了第 {self.calls} 轮：没有照脚本走。"
                f"上一轮的工具结果：{_last_tool_results(messages)}"
            )
        offered = {tool.name for tool in tools}
        turn = self._turns.popleft()
        unexpected = [name for name, _arguments in turn if name not in offered]
        if unexpected:
            raise GoldenReplayError(
                f"{self.item_id} 第 {self.calls} 轮只给了 {'、'.join(sorted(offered))}，脚本要调 "
                f"{'、'.join(unexpected)}：循环提前进了收尾轮。"
            )
        calls = [
            ToolCall(f"call_{next(self._ids)}", name, json.loads(json.dumps(arguments)))
            for name, arguments in turn
        ]
        return ToolTurn(
            "",
            calls,
            STOP_TOOL_USE if calls else STOP_END,
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [tool_call.as_dict() for tool_call in calls],
                "raw": None,
                "wire": "golden",
            },
        )

    def check_finished(self) -> None:
        """一题跑完：脚本应该正好用完。"""
        if self._turns:
            raise GoldenReplayError(
                f"{self.item_id} 的金标轨迹还剩 {len(self._turns)} 轮没用上（用了 {self.calls} 轮）：循环提前停了。"
            )


def _last_tool_results(messages: Sequence[Mapping[str, Any]], limit: int = 600) -> str:
    """最后一条 assistant 之后的工具结果，压成一行。"""
    results: List[str] = []
    for message in reversed(messages):
        if message.get("role") == "assistant":
            break
        if message.get("role") == "tool":
            results.append(" ".join(str(message.get("content") or "").split()))
    text = " | ".join(reversed(results)) or "（没有）"
    return text if len(text) <= limit else text[:limit] + "…"


def scripts_by_query(
    dataset: Sequence[Mapping[str, Any]],
    scripts: Optional[Mapping[str, Sequence[Turn]]] = None,
) -> Dict[str, Tuple[str, Sequence[Turn]]]:
    """问题原文 → (题号, 脚本)。流水线拿到的只有问题原文，按它找脚本；题集里缺了金标题就报错。"""
    scripts = GOLDEN_SCRIPTS if scripts is None else scripts
    by_id = {str(item.get("id")): item for item in dataset}
    missing = sorted(set(scripts) - set(by_id))
    if missing:
        raise GoldenReplayError(f"题集里没有这几道金标题：{'、'.join(missing)}")
    return {str(by_id[item_id]["query"]): (item_id, script) for item_id, script in scripts.items()}


class GoldenReplayPipeline(Text2SQLPipeline):
    """
    循环模式的流水线：每题按问题找到金标脚本，换上回放的 transport，跑完核对脚本正好用完。

    没照脚本走时抛 `GoldenReplayError`；评测器把它记成这一题「pipeline 异常」、判错。
    """

    def __init__(
        self,
        config: PipelineConfig,
        scripts: Mapping[str, Tuple[str, Sequence[Turn]]],
    ):
        if config.mode != "loop":
            raise ValueError("金标轨迹只回放工具循环：PipelineConfig.mode 要是 loop")
        super().__init__(config)
        self._golden = dict(scripts)
        self.transports: Dict[str, GoldenTransport] = {}
        """每题用过的 transport（题号 → transport），测试里看循环调了几轮。"""

    def run(self, query: str, *args: Any, **kwargs: Any):
        if query not in self._golden:
            raise GoldenReplayError(f"这道题没有金标轨迹：{query}")
        item_id, script = self._golden[query]
        transport = GoldenTransport(item_id, script)
        self.transports[item_id] = transport
        self.agent_loop = AgentLoop(
            self,
            budget=self.config.loop_budget or LoopBudget.from_settings(),
            client=AgentLoopModelClient(AgentLoopModelConfig(model=GOLDEN_MODEL), transport=transport),
        )
        result = super().run(query, *args, **kwargs)
        transport.check_finished()
        return result


def golden_runner(
    *,
    enable_repair: Optional[bool] = None,
    access_check: Optional[Callable] = None,
):
    """跑金标轨迹的评测器：内置演示库、`benchmark/dataset.json`、循环模式。"""
    from benchmark.runner import BenchmarkRunner

    dataset = json.loads(DATASET.read_text(encoding="utf-8"))
    config = PipelineConfig(mode="loop")
    if enable_repair is not None:
        config.enable_repair = enable_repair
    pipeline = GoldenReplayPipeline(config, scripts_by_query(dataset))
    return BenchmarkRunner(pipeline=pipeline, dataset_path=DATASET, access_check=access_check, mode="loop")
