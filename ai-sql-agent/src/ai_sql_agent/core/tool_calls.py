"""
工具调用（function calling）：中性的消息格式，以及它和三种接口形态之间的转换。

发请求的是 `ModelTransport.chat_tools`（core/transport.py）。重试、熔断、访问状态、`model.call`
事件、用量和取消检查点都在它下面的 `post_json` 那一层，和 `chat` 一样；这里只管长什么样：
请求怎么写（消息、工具定义、指定工具），响应怎么读（→ `ToolTurn`）。

| | OpenAI chat | OpenAI Responses | Anthropic Messages |
| --- | --- | --- | --- |
| 工具定义 | `{"type": "function", "function": {…}}` | `{"type": "function", "name", …, "strict": false}` | `{"name", "description", "input_schema"}` |
| 指定工具 | `{"type": "function", "function": {"name"}}` | `{"type": "function", "name"}` | `{"type": "tool", "name"}` |
| 取工具调用 | `choices[0].message.tool_calls[]` | `output[]` 里的 `function_call` 项 | `content[]` 里的 `tool_use` 块 |
| 回传 assistant | 带 `tool_calls` 的 assistant 消息 | 原样追加 `output[]` 的项，含加密的 reasoning | 原样追加 `content[]` 的块 |
| 回传结果 | `{"role": "tool", …}` | `{"type": "function_call_output", …}` | user 消息里的 `tool_result` 块 |
| 结果出错 | 内容前加「错误：」 | 同左 | 原生的 `is_error` |

调用方只和中性消息打交道：

    {"role": "system" | "user", "content": str}
    {"role": "assistant", "content": str, "tool_calls": [{"id", "name", "arguments"}, …],
     "raw": <供应商原样内容>, "wire": "chat" | "responses" | "anthropic"}
    {"role": "tool", "tool_call_id": str, "content": str, "is_error": bool}

assistant 消息就是 `ToolTurn.assistant_message`，下一轮原样放回 messages。Responses 那一列最要紧：
请求带着 `store: false`，推理内容不存在服务端，加密的 reasoning 项不传回去，模型每一轮都要从头想。
`raw` 只在同一种形态下回传；形态对不上（两轮之间换了模型连接）就按中性字段重拼，丢的只是 reasoning。
"""
from __future__ import annotations

import copy
import json
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Sequence, Union

from .errors import ModelResponseError

AGENT_LOOP_COMPONENT = "agent_loop"
"""工具循环的组件名。模型仍是 `coder_model`，熔断器和用量按这个名字单独记。"""

WIRE_CHAT = "chat"
WIRE_RESPONSES = "responses"
WIRE_ANTHROPIC = "anthropic"

STOP_END = "end"
STOP_TOOL_USE = "tool_use"
STOP_LENGTH = "length"

TOOL_CHOICES = ("auto", "required", "none")
ToolChoice = Union[str, Mapping[str, Any]]
"""`"auto"`（默认）、`"required"`、`"none"`，或者 `{"name": 工具名}` 指定一个工具。"""

ERROR_PREFIX = "错误："
"""OpenAI 两种形态的工具结果没有 is_error 字段，出错的结果在内容前加这几个字。"""

_RAW_EXCERPT = 1000


@dataclass(frozen=True)
class ToolSpec:
    """一个工具：名字、给模型看的说明、参数的 JSON Schema（一个 object）。"""

    name: str
    description: str = ""
    parameters: Mapping[str, Any] = field(
        default_factory=lambda: {"type": "object", "properties": {}}
    )


@dataclass
class ToolCall:
    """模型发起的一次工具调用。"""

    id: str
    name: str
    """原样返回，不按给出的工具过滤：名字不认识时由调用方回一条出错的结果。"""
    arguments: Dict[str, Any]
    """解析失败时是 {}，原文和错误在 `parse_error` 里。"""
    parse_error: str = ""

    def as_dict(self) -> Dict[str, Any]:
        entry: Dict[str, Any] = {
            "id": self.id,
            "name": self.name,
            "arguments": copy.deepcopy(self.arguments),
        }
        if self.parse_error:
            entry["parse_error"] = self.parse_error
        return entry


@dataclass
class ToolTurn:
    """一轮带工具的对话的结果。"""

    text: str
    """这一轮写的正文。可能和工具调用一起出现，也可能是空的。"""
    tool_calls: List[ToolCall]
    stop_reason: str
    """end / tool_use / length。length：输出到了上限，正文和最后一个调用可能不完整。"""
    assistant_message: Dict[str, Any]
    """中性格式的 assistant 消息，带着供应商原样内容，下一轮原样放回 messages。"""
    usage: Dict[str, int] = field(default_factory=dict)


def wire_of(provider: str, api_mode: str) -> str:
    """这个连接用哪种接口形态。"""
    if provider == "anthropic":
        return WIRE_ANTHROPIC
    return WIRE_RESPONSES if api_mode == "responses" else WIRE_CHAT


def tool_result_message(call_id: str, content: str, *, is_error: bool = False) -> Dict[str, Any]:
    """回一个工具调用的中性消息。"""
    return {"role": "tool", "tool_call_id": call_id, "content": content, "is_error": is_error}


def forced_tool(tool_choice: ToolChoice) -> str:
    """指定了哪个工具；没指定（auto / required / none）时是空串。"""
    if isinstance(tool_choice, Mapping):
        return str(tool_choice.get("name") or "")
    return ""


def check_tool_request(tools: Sequence[ToolSpec], tool_choice: ToolChoice) -> None:
    """调用方写错了就别发出去：没给工具、工具重名、指定了不存在的工具、不认识的 tool_choice。"""
    if not tools:
        raise ValueError("chat_tools 至少要给一个工具。")
    for tool in tools:
        if not isinstance(tool, ToolSpec):
            raise TypeError(f"工具要用 ToolSpec 描述，收到的是 {type(tool).__name__}。")
    names = [tool.name for tool in tools]
    if len(set(names)) != len(names):
        raise ValueError(f"工具重名：{names}")
    if isinstance(tool_choice, Mapping):
        if forced_tool(tool_choice) not in names:
            raise ValueError(f"tool_choice 指定的工具不在 tools 里：{dict(tool_choice)!r}")
    elif tool_choice not in TOOL_CHOICES:
        raise ValueError(f"不认识的 tool_choice：{tool_choice!r}")


# ----------------------------------------------------------------------
# 请求
# ----------------------------------------------------------------------


def wire_tools(wire: str, tools: Sequence[ToolSpec]) -> List[Dict[str, Any]]:
    """
    工具定义。

    Responses 的函数工具不写 strict 时按 strict 处理：参数 Schema 里每个字段都得是必填的，
    可选参数（只在需要时才给的库名、默认 false 的开关）会让整个请求被拒。参数由调用方自己校验，
    所以明确写 `strict: false`，和 chat 形态的默认一致。
    """
    specs = []
    for tool in tools:
        parameters = copy.deepcopy(dict(tool.parameters))
        if wire == WIRE_ANTHROPIC:
            spec: Dict[str, Any] = {"name": tool.name}
            if tool.description:
                spec["description"] = tool.description
            spec["input_schema"] = parameters
        elif wire == WIRE_RESPONSES:
            spec = {"type": "function", "name": tool.name}
            if tool.description:
                spec["description"] = tool.description
            spec.update(parameters=parameters, strict=False)
        else:
            function: Dict[str, Any] = {"name": tool.name}
            if tool.description:
                function["description"] = tool.description
            function["parameters"] = parameters
            spec = {"type": "function", "function": function}
        specs.append(spec)
    return specs


def wire_tool_choice(wire: str, tool_choice: ToolChoice) -> Optional[Any]:
    """`tool_choice` 的写法。返回 None 表示不发：三家不给时都是 auto。"""
    name = forced_tool(tool_choice)
    if name:
        if wire == WIRE_ANTHROPIC:
            return {"type": "tool", "name": name}
        if wire == WIRE_RESPONSES:
            return {"type": "function", "name": name}
        return {"type": "function", "function": {"name": name}}
    if tool_choice == "auto":
        return None
    if wire == WIRE_ANTHROPIC:
        return {"type": "any" if tool_choice == "required" else "none"}
    return tool_choice


def forced_wire_tool(choice: Any) -> str:
    """请求体里的 `tool_choice` 指定了哪个工具（三种写法都认）；auto / required / none 时是空串。"""
    return _wire_name(choice) if isinstance(choice, Mapping) else ""


def keep_only_forced_tool(payload: Dict[str, Any], choice: Any) -> None:
    """
    指定工具被拒、`tool_choice` 已经去掉之后：工具只留下原来指定的那一个。

    等于"降级成 auto，但只能调这一个"。模型仍可能一个工具也不调、只写文字：
    这种回合由 `check_required_call` 当错误抛出，不会被当成正常结果。
    """
    name = forced_wire_tool(choice)
    tools = payload.get("tools")
    if not name or not isinstance(tools, list):
        return
    kept = [tool for tool in tools if isinstance(tool, Mapping) and _wire_name(tool) == name]
    if kept:
        payload["tools"] = kept


def _wire_name(entry: Mapping[str, Any]) -> str:
    """三种写法的工具定义和指定工具里，取出工具名。"""
    function = entry.get("function")
    if isinstance(function, Mapping) and function.get("name"):
        return str(function["name"])
    return str(entry.get("name") or "")


def wire_messages(wire: str, messages: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """中性消息 → 这种形态的 messages（Responses 是 input）。system 消息留在列表里，由请求体那一层处理。"""
    if wire == WIRE_RESPONSES:
        return _responses_input(messages)
    if wire == WIRE_ANTHROPIC:
        return _anthropic_messages(messages)
    return _chat_messages(messages)


def _raw_of(message: Mapping[str, Any], wire: str) -> Any:
    """同一种形态来的原样内容；形态对不上就没有。"""
    return message.get("raw") if message.get("wire") == wire else None


def _arguments_text(call: Mapping[str, Any]) -> str:
    return _json_text(call.get("arguments") or {})


def _json_text(arguments: Mapping[str, Any]) -> str:
    return json.dumps(arguments, ensure_ascii=False)


def _result_text(message: Mapping[str, Any]) -> str:
    content = message.get("content")
    text = content if isinstance(content, str) else ("" if content is None else str(content))
    if message.get("is_error") and not text.startswith(ERROR_PREFIX):
        return ERROR_PREFIX + text
    return text


def _chat_messages(messages: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    converted: List[Dict[str, Any]] = []
    for message in messages:
        role = message.get("role")
        if role == "assistant":
            assistant = _chat_assistant(message)
            if assistant:
                converted.append(assistant)
        elif role == "tool":
            converted.append({
                "role": "tool",
                "tool_call_id": message.get("tool_call_id", ""),
                "content": _result_text(message),
            })
        else:
            converted.append({"role": role, "content": message.get("content", "")})
    return converted


def _chat_assistant(message: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """
    带 tool_calls 的 assistant 消息。tool_calls 照服务端回的原样发回去（参数原文不替模型改写）。

    原样消息里的其他字段（refusal、annotations、各家的 reasoning_content）不带：OpenAI 不需要，
    有的网关见到不认识的字段会拒绝整个请求。什么都没有的 assistant 消息不发。
    """
    raw = _raw_of(message, WIRE_CHAT)
    if isinstance(raw, Mapping):
        content = raw.get("content")
        calls = list(raw.get("tool_calls") or [])
    else:
        content = message.get("content")
        calls = [
            {"id": call.get("id"), "type": "function",
             "function": {"name": call.get("name"), "arguments": _arguments_text(call)}}
            for call in message.get("tool_calls") or []
        ]
    if not content and not calls:
        return None
    assistant: Dict[str, Any] = {"role": "assistant", "content": content or None}
    if calls:
        assistant["tool_calls"] = calls
    return assistant


def _responses_input(messages: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    for message in messages:
        role = message.get("role")
        if role == "assistant":
            items.extend(_responses_assistant(message))
        elif role == "tool":
            items.append({
                "type": "function_call_output",
                "call_id": message.get("tool_call_id", ""),
                "output": _result_text(message),
            })
        else:
            items.append({"role": role, "content": message.get("content", "")})
    return items


def _responses_assistant(message: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """
    上一轮的输出项，原样回传：reasoning 项（加密内容）、message 项、function_call 项。

    只去掉末尾落单的 reasoning：reasoning 要和紧跟着它产出的那一项一起回传，输出在推理阶段
    就到了上限时没有那一项，单独传回去会被拒。
    """
    raw = _raw_of(message, WIRE_RESPONSES)
    if isinstance(raw, list):
        items = [dict(item) for item in raw if isinstance(item, Mapping)]
        while items and items[-1].get("type") == "reasoning":
            items.pop()
        return items
    items = []
    if message.get("content"):
        items.append({"role": "assistant", "content": message["content"]})
    for call in message.get("tool_calls") or []:
        items.append({
            "type": "function_call",
            "call_id": call.get("id"),
            "name": call.get("name"),
            "arguments": _arguments_text(call),
        })
    return items


def _anthropic_messages(messages: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """
    Anthropic 的工具结果放在 user 消息里：同一轮的结果合进一条 user 消息，紧跟在发起调用的
    assistant 后面；结果之后的文字（比如"还剩一轮"的提醒）接在同一条消息的结果块后面。
    """
    converted: List[Dict[str, Any]] = []
    for message in messages:
        role = message.get("role")
        if role == "assistant":
            blocks = _anthropic_assistant(message)
            if blocks:
                converted.append({"role": "assistant", "content": blocks})
        elif role == "tool":
            block: Dict[str, Any] = {
                "type": "tool_result",
                "tool_use_id": message.get("tool_call_id", ""),
                "content": message.get("content") or "",
            }
            if message.get("is_error"):
                block["is_error"] = True
            if _ends_with_tool_results(converted):
                converted[-1]["content"].append(block)
            else:
                converted.append({"role": "user", "content": [block]})
        elif role == "user" and _ends_with_tool_results(converted):
            content = message.get("content")
            if isinstance(content, list):
                converted[-1]["content"].extend(content)
            elif content:
                converted[-1]["content"].append({"type": "text", "text": content})
        else:
            converted.append({"role": role, "content": message.get("content", "")})
    return converted


def _ends_with_tool_results(converted: List[Dict[str, Any]]) -> bool:
    if not converted or converted[-1].get("role") != "user":
        return False
    content = converted[-1].get("content")
    return isinstance(content, list) and any(
        isinstance(block, Mapping) and block.get("type") == "tool_result" for block in content
    )


def _anthropic_assistant(message: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """
    原样回传内容块，thinking 块的签名一个字都不能动。只去掉空的 text 块：
    Anthropic 不收空文字块，它也不带任何内容。
    """
    raw = _raw_of(message, WIRE_ANTHROPIC)
    if isinstance(raw, list):
        return [
            dict(block) for block in raw
            if isinstance(block, Mapping) and not (block.get("type") == "text" and not block.get("text"))
        ]
    blocks: List[Dict[str, Any]] = []
    if message.get("content"):
        blocks.append({"type": "text", "text": message["content"]})
    for call in message.get("tool_calls") or []:
        blocks.append({
            "type": "tool_use",
            "id": call.get("id"),
            "name": call.get("name"),
            "input": copy.deepcopy(call.get("arguments") or {}),
        })
    return blocks


# ----------------------------------------------------------------------
# 响应
# ----------------------------------------------------------------------


def parse_turn(wire: str, result: Any, *, component: str = "", model: str = "") -> ToolTurn:
    """
    响应体 → `ToolTurn`。`usage` 不在这里填（由 transport 按同一套口径记）。

    这份返回不能用时抛 `ModelResponseError`：模型拒绝回答、输出被内容过滤、Responses 没有完成、
    出现了没要过的输出类型、结构不对。输出到上限不算错，`stop_reason` 是 length。
    """
    try:
        if wire == WIRE_RESPONSES:
            return _parse_responses(result, component, model)
        if wire == WIRE_ANTHROPIC:
            return _parse_anthropic(result, component, model)
        return _parse_chat(result, component, model)
    except ModelResponseError:
        raise
    except (AttributeError, IndexError, KeyError, TypeError, ValueError) as exc:
        raise ModelResponseError(
            f"解析工具调用的返回失败，原始返回：{str(result)[:500]}",
            component=component,
            model=model,
        ) from exc


def check_required_call(
    turn: ToolTurn,
    tool_choice: ToolChoice,
    *,
    component: str = "",
    model: str = "",
    downgraded: bool = False,
) -> None:
    """
    要求必须调工具（指定了某个工具，或 required）时，这一轮就得调：没调、也不是输出到上限，
    抛 `ModelResponseError`。

    原生支持的接口不会这样。网关不支持指定工具、降级成 auto 之后（只给被指定的那个工具），
    或者网关没理会 tool_choice，模型仍可能只写一段文字；不拦下来，调用方拿到的是一个看起来正常、
    却没有交付的回合。输出到上限时 `stop_reason` 已经是 length，由调用方处理。
    `downgraded`：这一轮发出去时，指定工具已经降级成了 auto（写进错误信息，方便排查）。
    """
    name = forced_tool(tool_choice)
    if not name and tool_choice != "required":
        return
    if turn.stop_reason == STOP_LENGTH:
        return
    if name and any(call.name == name for call in turn.tool_calls):
        return
    if not name and turn.tool_calls:
        return
    if name:
        what = f"指定了工具 {name}，模型没有调用它"
        if downgraded:
            what += "（网关不支持指定工具，这一轮已降级成 auto）"
    else:
        what = "要求必须调用工具（required），模型一个也没调"
    raise ModelResponseError(
        f"工具调用的返回不能用：{what}。正文：{turn.text[:200] or '（空）'}",
        component=component,
        model=model,
    )


def parse_arguments(call_id: str, name: Any, arguments: Any) -> ToolCall:
    """
    一次调用的参数。解析不了不抛错：调用照样返回（每个调用都要回一条结果，少一条下一轮请求
    就会被拒），`arguments` 是 {}，`parse_error` 里写明原因并带上原文，由调用方回一条出错的结果。
    """
    name = name if isinstance(name, str) else ""
    if isinstance(arguments, Mapping):
        return ToolCall(call_id, name, dict(arguments))
    if arguments is None or (isinstance(arguments, str) and not arguments.strip()):
        return ToolCall(call_id, name, {})
    if not isinstance(arguments, str):
        return ToolCall(call_id, name, {}, parse_error=f"参数不是 JSON 文本：{_excerpt(repr(arguments))}")
    try:
        parsed = json.loads(arguments)
    except ValueError as exc:
        return ToolCall(
            call_id, name, {},
            parse_error=f"参数不是合法的 JSON（{exc}）。原文：{_excerpt(arguments)}",
        )
    if not isinstance(parsed, dict):
        return ToolCall(call_id, name, {}, parse_error=f"参数不是 JSON 对象。原文：{_excerpt(arguments)}")
    return ToolCall(call_id, name, parsed)


def _excerpt(text: str) -> str:
    return text if len(text) <= _RAW_EXCERPT else f"{text[:_RAW_EXCERPT]}…（共 {len(text)} 个字符）"


def _new_call_id() -> str:
    return f"call_{uuid.uuid4().hex[:24]}"


class _CallIds:
    """网关没给调用 id、或者给重了时补一个，并写回原样内容：下一轮的结果要靠它对上。"""

    def __init__(self) -> None:
        self._seen: set = set()

    def take(self, call_id: Any) -> str:
        if not isinstance(call_id, str) or not call_id or call_id in self._seen:
            call_id = _new_call_id()
        self._seen.add(call_id)
        return call_id


def _stop(*, length: bool, calls: List[ToolCall]) -> str:
    if length:
        return STOP_LENGTH
    return STOP_TOOL_USE if calls else STOP_END


def _turn(wire: str, text: str, calls: List[ToolCall], raw: Any, *, length: bool) -> ToolTurn:
    message = {
        "role": "assistant",
        "content": text,
        "tool_calls": [call.as_dict() for call in calls],
        "raw": raw,
        "wire": wire,
    }
    return ToolTurn(text, calls, _stop(length=length, calls=calls), message)


def _parse_chat(result: Any, component: str, model: str) -> ToolTurn:
    def fail(reason: str) -> ModelResponseError:
        return ModelResponseError(f"工具调用的返回不能用：{reason}", component=component, model=model)

    choices = result.get("choices") if isinstance(result, dict) else None
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise fail(f"没有 choices，原始返回：{str(result)[:500]}")
    choice = choices[0]
    message = choice.get("message")
    if not isinstance(message, dict):
        raise fail(f"没有 message，原始返回：{str(result)[:500]}")
    finish_reason = choice.get("finish_reason")
    if finish_reason == "content_filter":
        raise fail("输出被内容过滤拦下（finish_reason=content_filter）")

    raw = dict(message)
    ids = _CallIds()
    calls: List[ToolCall] = []
    raw_calls = []
    for entry in message.get("tool_calls") or []:
        if not isinstance(entry, dict):
            raise fail(f"tool_calls 里有一项不是对象：{str(entry)[:200]}")
        entry = dict(entry)
        entry["id"] = ids.take(entry.get("id"))
        function = entry.get("function") if isinstance(entry.get("function"), dict) else {}
        call = parse_arguments(entry["id"], function.get("name"), function.get("arguments"))
        if function and not isinstance(function.get("arguments"), str):
            # 有的中转站把参数给成对象或 null；回传时只收 JSON 文本
            entry["function"] = {**function, "arguments": _json_text(call.arguments)}
        calls.append(call)
        raw_calls.append(entry)
    if raw_calls:
        raw["tool_calls"] = raw_calls

    text = _chat_text(message.get("content"))
    refusal = message.get("refusal")
    if refusal and not text and not calls:
        raise fail(f"模型拒绝回答：{str(refusal)[:200]}")
    return _turn(WIRE_CHAT, text, calls, raw, length=finish_reason == "length")


def _chat_text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, list):
        return "".join(
            str(part.get("text") or "") for part in content
            if isinstance(part, dict) and part.get("type") in ("text", "output_text")
        ).strip()
    return str(content).strip()


def _parse_responses(result: Any, component: str, model: str) -> ToolTurn:
    def fail(reason: str) -> ModelResponseError:
        return ModelResponseError(
            f"工具调用的返回不能用（Responses：{reason}）", component=component, model=model
        )

    if not isinstance(result, dict):
        raise fail("invalid_response")
    status = result.get("status")
    length = False
    if status == "incomplete":
        reason = (result.get("incomplete_details") or {}).get("reason") or "unknown"
        if reason != "max_output_tokens":
            raise fail(f"incomplete:{reason}")
        length = True
    elif status != "completed":
        raise fail(status or "missing_status")
    output = result.get("output")
    if not isinstance(output, list):
        raise fail("missing_output")

    ids = _CallIds()
    raw: List[Dict[str, Any]] = []
    texts: List[str] = []
    calls: List[ToolCall] = []
    for item in output:
        if not isinstance(item, dict):
            raise fail("invalid_item")
        if not length and item.get("status") in ("incomplete", "in_progress"):
            raise fail("incomplete_item")
        item = dict(item)
        kind = item.get("type")
        if kind == "message":
            for block in item.get("content") or []:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "refusal":
                    raise fail("refusal")
                if block.get("type") == "output_text" and isinstance(block.get("text"), str):
                    texts.append(block["text"])
        elif kind == "function_call":
            item["call_id"] = ids.take(item.get("call_id"))
            call = parse_arguments(item["call_id"], item.get("name"), item.get("arguments"))
            if not isinstance(item.get("arguments"), str):
                item["arguments"] = _json_text(call.arguments)
            calls.append(call)
        elif kind != "reasoning":
            # 没要过内置工具：出现别的输出项说明请求和返回对不上，不能悄悄丢掉
            raise fail(f"unsupported_item:{kind}")
        raw.append(item)
    return _turn(WIRE_RESPONSES, "".join(texts).strip(), calls, raw, length=length)


def _parse_anthropic(result: Any, component: str, model: str) -> ToolTurn:
    def fail(reason: str) -> ModelResponseError:
        return ModelResponseError(f"工具调用的返回不能用：{reason}", component=component, model=model)

    if not isinstance(result, dict) or not isinstance(result.get("content"), list):
        raise fail(f"没有 content，原始返回：{str(result)[:500]}")
    stop_reason = result.get("stop_reason")
    if stop_reason == "refusal":
        raise fail("模型拒绝回答（stop_reason=refusal）")

    ids = _CallIds()
    raw: List[Dict[str, Any]] = []
    texts: List[str] = []
    calls: List[ToolCall] = []
    for block in result["content"]:
        if not isinstance(block, dict):
            raise fail(f"content 里有一项不是对象：{str(block)[:200]}")
        block = dict(block)
        kind = block.get("type")
        if kind == "text":
            texts.append(str(block.get("text") or ""))
        elif kind == "tool_use":
            block["id"] = ids.take(block.get("id"))
            call = parse_arguments(block["id"], block.get("name"), block.get("input"))
            if not isinstance(block.get("input"), Mapping):
                # 有的中转站把 input 给成 JSON 文本；回传时 Anthropic 只收对象
                block["input"] = copy.deepcopy(call.arguments)
            calls.append(call)
        elif kind not in ("thinking", "redacted_thinking"):
            raise fail(f"出现了没要过的内容块：{kind}")
        raw.append(block)
    length = stop_reason in ("max_tokens", "model_context_window_exceeded")
    return _turn(WIRE_ANTHROPIC, "".join(texts).strip(), calls, raw, length=length)
