"""
脚本化的工具调用假模型：顶替 `ModelTransport.chat_tools`，按脚本逐轮返回 `ToolTurn`，
并记下每次请求发出时的 messages、tools 和 tool_choice。

    from fakes.scripted_tool_model import ScriptedToolModel, call, reply

    model = ScriptedToolModel([
        reply(call("run_sql", database="erp_db", sql="SELECT 1"), text="先查一下"),
        reply(call("submit", handles=["r1"])),
    ])
    turn = model.chat_tools(url, messages, model="m", tools=TOOLS)  # 签名同 ModelTransport.chat_tools
    model.requests[1].tool_results()   # 第二次请求带回去的工具结果
    model.assert_exhausted()           # 脚本正好用完

脚本里每一项按调用顺序取用，是下面三种之一：

- `ToolTurn`，用 `reply(...)` 写最省事。调用 id 留空的按出现顺序补成 call_1、call_2……；
  `stop_reason` 留空的，有调用就是 tool_use，否则是 end；`assistant_message` 留空的按中性格式补上。
- 异常实例：这一轮抛出它，比如 `ModelServerError(...)` 模拟模型服务不可用。
- 函数 `(ToolRequest) -> ToolTurn | 异常`：按这次请求现算，比如看上一轮的工具结果再决定交付哪个句柄。

和真的接口一样，它会先检查对话（`check_conversation`）：调用没回完就发下一轮、结果回给了不存在的
调用，真的接口会回 400，这里抛 `ConversationError`。它还照 transport 的样子过取消检查点、记用量
（组件名 agent_loop，每轮算一次模型调用），循环的取消和成本统计离线也能测。
假模型自己不做指定工具的降级；要测"指定工具被网关降级、模型只回了文字"，在脚本里写
`reply(text="…", forced_tool_dropped=True)`，和真的 transport 返回的一样。
"""
from __future__ import annotations

import copy
import itertools
from collections import deque
from dataclasses import dataclass
from typing import Any, Callable, Deque, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from ai_sql_agent.core.run_context import check_cancelled
from ai_sql_agent.core.tool_calls import (
    AGENT_LOOP_COMPONENT,
    STOP_END,
    STOP_TOOL_USE,
    ToolCall,
    ToolChoice,
    ToolSpec,
    ToolTurn,
    check_tool_request,
    forced_tool,
    parse_arguments,
)
from ai_sql_agent.core.trace import record_usage

FAKE_WIRE = "fake"
"""假模型的 assistant 消息没有供应商原样内容；交给真的 transport 时，各形态按中性字段重拼。"""

_USAGE_KEYS = ("prompt_tokens", "completion_tokens", "cache_read_tokens", "reasoning_tokens")
_ROLES = ("system", "user", "assistant", "tool")


def call(name: str, /, call_id: str = "", **arguments: Any) -> ToolCall:
    """模型发起的一次调用：`call("run_sql", database="erp_db", sql="SELECT 1")`。"""
    return ToolCall(call_id, name, arguments)


def broken_call(name: str, raw_arguments: str, *, call_id: str = "") -> ToolCall:
    """参数按真的 transport 的规则解析，写坏了（不是合法 JSON 对象）就带着同样的 parse_error。"""
    return parse_arguments(call_id, name, raw_arguments)


def reply(
    *calls: ToolCall,
    text: str = "",
    stop_reason: str = "",
    usage: Optional[Mapping[str, int]] = None,
    forced_tool_dropped: bool = False,
) -> ToolTurn:
    """
    脚本里的一轮回复。输出到上限就写 `stop_reason="length"`；其余留空由假模型补。
    `forced_tool_dropped=True`：这一轮的指定工具被网关降级掉了（见 `ToolTurn.forced_tool_dropped`）。
    """
    return ToolTurn(text, list(calls), stop_reason, {}, dict(usage or {}), forced_tool_dropped)


@dataclass(frozen=True)
class ToolRequest:
    """一次 chat_tools 请求，按发出时的样子记下来。"""

    turn: int
    """第几次调用，从 1 开始（同轨迹条目里的 turn）。"""
    url: str
    model: str
    messages: List[Dict[str, Any]]
    """发出时的快照（深拷贝）：调用方之后再往自己的列表里追加，这里不变。"""
    tools: Tuple[ToolSpec, ...]
    tool_choice: ToolChoice
    max_tokens: int

    @property
    def tool_names(self) -> List[str]:
        return [tool.name for tool in self.tools]

    @property
    def forced_tool(self) -> str:
        """指定了哪个工具；没指定时是空串。"""
        return forced_tool(self.tool_choice)

    def tool_results(self) -> List[Dict[str, Any]]:
        """这次请求带回去的工具结果：最后一条 assistant 消息之后的 tool 消息，按顺序。"""
        results = []
        for message in reversed(self.messages):
            if message.get("role") == "assistant":
                break
            if message.get("role") == "tool":
                results.append(message)
        return results[::-1]

    @property
    def last_user_text(self) -> str:
        """最后一条 user 消息的文字（循环的提醒、收尾提示一般在这里）。"""
        for message in reversed(self.messages):
            if message.get("role") == "user":
                content = message.get("content")
                return content if isinstance(content, str) else ""
        return ""


Step = Union[ToolTurn, BaseException, Callable[[ToolRequest], Union[ToolTurn, BaseException]]]


class ConversationError(AssertionError):
    """messages 违反了工具调用的对话规矩：真的接口会回 400。"""


def check_conversation(messages: Sequence[Mapping[str, Any]]) -> None:
    """
    按真实接口的规矩查一遍中性消息，不对就抛 ConversationError：

    - role 只能是 system / user / assistant / tool，system 和 user 的内容是字符串；
    - assistant 发起的调用 id 齐全、不重复；紧跟在它后面，每个调用有且只有一条 tool 消息回它，
      回完之前不能插别的消息（OpenAI 要求 tool 消息紧跟着发起调用的 assistant，Anthropic 要求
      结果都在下一条 user 消息里）；
    - tool 消息只能回上一条 assistant 发起、还没回过的调用，内容是字符串；
    - 发请求时，最后一条 assistant 的调用都已经回完。
    """
    if not messages:
        raise ConversationError("messages 是空的。")
    pending: List[Any] = []
    for index, message in enumerate(messages):
        where = f"messages[{index}]"
        role = message.get("role") if isinstance(message, Mapping) else None
        if role not in _ROLES:
            raise ConversationError(f"{where} 的 role 不对：{role!r}")
        if role == "tool":
            call_id = message.get("tool_call_id")
            if call_id not in pending:
                raise ConversationError(
                    f"{where} 回的是 {call_id!r}：它不是上一条 assistant 发起的调用，或者已经回过了。"
                )
            if not isinstance(message.get("content"), str):
                raise ConversationError(f"{where} 的工具结果不是字符串。")
            pending.remove(call_id)
            continue
        if pending:
            raise ConversationError(f"{where}（{role}）之前，调用 {pending} 还没有回结果。")
        if role == "assistant":
            ids = [entry.get("id") for entry in message.get("tool_calls") or []]
            if not all(ids) or len(set(ids)) != len(ids):
                raise ConversationError(f"{where} 的调用 id 缺了或者重复：{ids}")
            pending = list(ids)
        elif not isinstance(message.get("content"), str):
            raise ConversationError(f"{where}（{role}）的内容不是字符串。")
    if pending:
        raise ConversationError(f"最后一条 assistant 发起的调用 {pending} 还没有回结果。")


class ScriptedToolModel:
    """按脚本逐轮返回 ToolTurn 的假模型。`chat_tools` 的签名和 `ModelTransport.chat_tools` 一样。"""

    def __init__(
        self,
        script: Sequence[Step] = (),
        *,
        component: str = AGENT_LOOP_COMPONENT,
        check: bool = True,
    ):
        self.component = component
        self.check = check
        """False：不查对话规矩（只在专门测"循环发了不合规的对话会怎样"时才关）。"""
        self.requests: List[ToolRequest] = []
        self.turns: List[ToolTurn] = []
        """返回过的每一轮（补好 id 之后的样子）。"""
        self._script: Deque[Step] = deque(script)
        self._ids = itertools.count(1)

    def add(self, *steps: Step) -> "ScriptedToolModel":
        """往脚本末尾再加几轮。"""
        self._script.extend(steps)
        return self

    @property
    def remaining(self) -> int:
        """脚本还剩几轮。"""
        return len(self._script)

    def assert_exhausted(self) -> None:
        if self._script:
            raise AssertionError(
                f"脚本还剩 {len(self._script)} 轮没用上（已经调用了 {len(self.requests)} 次）。"
            )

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
        if self.check:
            check_conversation(messages)
        request = ToolRequest(
            turn=len(self.requests) + 1,
            url=url,
            model=model,
            messages=copy.deepcopy(list(messages)),
            tools=tools,
            tool_choice=copy.deepcopy(tool_choice),
            max_tokens=max_tokens,
        )
        self.requests.append(request)
        if not self._script:
            raise AssertionError(
                f"脚本用完了：第 {request.turn} 次调用没有安排回复。"
                f"最后一条消息：{str(request.messages[-1])[:500]}"
            )
        step = self._script.popleft()
        if not isinstance(step, (ToolTurn, BaseException)) and callable(step):
            step = step(request)
        if isinstance(step, BaseException):
            raise step
        if not isinstance(step, ToolTurn):
            raise TypeError(
                f"脚本第 {request.turn} 轮应当是 ToolTurn、异常或函数，收到的是 {type(step).__name__}。"
            )
        turn = self._finish(step)
        self.turns.append(turn)
        record_usage(self.component, model, **{key: int(turn.usage.get(key) or 0) for key in _USAGE_KEYS})
        return turn

    def _finish(self, scripted: ToolTurn) -> ToolTurn:
        """补上 id、stop_reason 和 assistant_message。脚本里那一项不改，可以重复用。"""
        calls = [
            ToolCall(entry.id or f"call_{next(self._ids)}", entry.name,
                     copy.deepcopy(entry.arguments), entry.parse_error)
            for entry in scripted.tool_calls
        ]
        message = copy.deepcopy(scripted.assistant_message) or {
            "role": "assistant",
            "content": scripted.text,
            "tool_calls": [entry.as_dict() for entry in calls],
            "raw": None,
            "wire": FAKE_WIRE,
        }
        stop_reason = scripted.stop_reason or (STOP_TOOL_USE if calls else STOP_END)
        return ToolTurn(scripted.text, calls, stop_reason, message, dict(scripted.usage),
                        scripted.forced_tool_dropped)
