"""
模型层的工具调用：`ModelTransport.chat_tools` 的三种接口形态、指定工具被拒之后的降级、走 `post_json`
那一层的重试 / 熔断 / 事件 / 用量 / 取消，以及脚本化的工具调用假模型。

全部离线：进程共用的 HTTP Client 换成 httpx.MockTransport（做法同 test_model_access 的
_ModelServiceEnvironment），地址用 .invalid，一个字节都出不了本机。响应按三家文档里的返回体录的。
"""
import inspect
import json
import unittest

import httpx

import ai_sql_agent.core.transport as transport_module
from ai_sql_agent.core import (
    CIRCUIT_REGISTRY,
    MODEL_ACCESS,
    CircuitState,
    ModelBadRequestError,
    ModelCircuitOpenError,
    ModelResponseError,
    ModelServerError,
    usage_scope,
    usage_summary,
)
from ai_sql_agent.core.run_context import RunCancelled, RunContext, use_run
from ai_sql_agent.core.tool_calls import (
    AGENT_LOOP_COMPONENT,
    EMPTY_ERROR_TEXT,
    ERROR_PREFIX,
    WIRE_ANTHROPIC,
    WIRE_CHAT,
    WIRE_RESPONSES,
    ToolSpec,
    tool_result_message,
)
from ai_sql_agent.core.transport import ModelTransport, RetryPolicy, forget_parameter_adaptations
from fakes.scripted_tool_model import ConversationError, ScriptedToolModel, broken_call, call, reply

WIRES = (WIRE_CHAT, WIRE_RESPONSES, WIRE_ANTHROPIC)
URLS = {
    WIRE_CHAT: "https://model.invalid/v1/chat/completions",
    WIRE_RESPONSES: "https://model.invalid/v1/responses",
    WIRE_ANTHROPIC: "https://model.invalid/v1/messages",
}
CONNECTIONS = {
    WIRE_CHAT: ("openai", "chat"),
    WIRE_RESPONSES: ("openai", "responses"),
    WIRE_ANTHROPIC: ("anthropic", "chat"),
}
MODELS = {WIRE_CHAT: "gpt-6.1-sol", WIRE_RESPONSES: "gpt-6.1-sol", WIRE_ANTHROPIC: "claude-sonnet-5"}

SEARCH = ToolSpec("search_schema", "按关键词查表结构。", {
    "type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]})
RUN_SQL = ToolSpec("run_sql", "在一个库上执行一条只读 SQL。", {
    "type": "object",
    "properties": {"database": {"type": "string"}, "sql": {"type": "string"},
                   "purpose": {"type": "string"}, "final": {"type": "boolean"}},
    "required": ["database", "sql"]})
SUBMIT = ToolSpec("submit", "交付查询结果，最后一个句柄是答案。", {
    "type": "object", "properties": {"handles": {"type": "array", "items": {"type": "string"}}},
    "required": ["handles"]})
TOOLS = [SEARCH, RUN_SQL, SUBMIT]

QUESTION = [
    {"role": "system", "content": "你是只读的数据查询助手。"},
    {"role": "user", "content": "哪些项目超预算了？"},
]
ARGS = {"database": "pm_db", "sql": "SELECT project_code FROM project WHERE actual_cost > budget_amt",
        "purpose": "超预算的项目", "final": True}
ARGS_JSON = json.dumps(ARGS, ensure_ascii=False)

WIRE_TOOLS = {
    WIRE_CHAT: [{"type": "function", "function": {"name": t.name, "description": t.description,
                                                  "parameters": t.parameters}} for t in TOOLS],
    WIRE_RESPONSES: [{"type": "function", "name": t.name, "description": t.description,
                      "parameters": t.parameters, "strict": False} for t in TOOLS],
    WIRE_ANTHROPIC: [{"name": t.name, "description": t.description, "input_schema": t.parameters}
                     for t in TOOLS],
}


# ---- 录下来的响应 ----------------------------------------------------------


def chat_response(*calls, content=None, finish_reason="tool_calls", refusal=None):
    message = {"role": "assistant", "content": content, "refusal": refusal, "annotations": []}
    if calls:
        message["tool_calls"] = list(calls)
    return {
        "id": "chatcmpl-CJ3y1kQm", "object": "chat.completion", "created": 1764633600,
        "model": "gpt-6.1-sol-2026-09-01",
        "choices": [{"index": 0, "message": message, "logprobs": None, "finish_reason": finish_reason}],
        "usage": {"prompt_tokens": 1200, "completion_tokens": 60, "total_tokens": 1260,
                  "prompt_tokens_details": {"cached_tokens": 1024, "audio_tokens": 0},
                  "completion_tokens_details": {"reasoning_tokens": 32, "audio_tokens": 0,
                                                "accepted_prediction_tokens": 0,
                                                "rejected_prediction_tokens": 0}},
        "service_tier": "default", "system_fingerprint": None,
    }


def chat_call(call_id, name, arguments):
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}}


REASONING = {"id": "rs_68af4030592c8193", "type": "reasoning", "summary": [],
             "encrypted_content": "gAAAAABor0AxWjE6-opaque-reasoning-state"}


def responses_response(*items, status="completed", reason=None):
    return {
        "id": "resp_68af4030", "object": "response", "created_at": 1764633600, "status": status,
        "error": None, "incomplete_details": {"reason": reason} if reason else None,
        "model": "gpt-6.1-sol-2026-09-01", "output": list(items), "parallel_tool_calls": True,
        "reasoning": {"effort": "low", "summary": None}, "store": False, "tool_choice": "auto",
        "usage": {"input_tokens": 1500, "input_tokens_details": {"cached_tokens": 1280},
                  "output_tokens": 90, "output_tokens_details": {"reasoning_tokens": 48},
                  "total_tokens": 1590},
    }


def function_call(call_id, name, arguments, status="completed"):
    return {"id": f"fc_{call_id}", "type": "function_call", "status": status,
            "arguments": arguments, "call_id": call_id, "name": name}


def output_text(text, status="completed"):
    return {"id": "msg_68af4031", "type": "message", "status": status, "role": "assistant",
            "content": [{"type": "output_text", "annotations": [], "logprobs": [], "text": text}]}


def anthropic_response(*blocks, stop_reason="tool_use"):
    return {
        "id": "msg_01Aq9w938a90dw8q", "type": "message", "role": "assistant", "model": "claude-sonnet-5",
        "content": list(blocks), "stop_reason": stop_reason, "stop_sequence": None,
        "usage": {"input_tokens": 300, "cache_creation_input_tokens": 0,
                  "cache_read_input_tokens": 2048, "output_tokens": 70, "service_tier": "standard"},
    }


def text_block(text):
    return {"type": "text", "text": text}


def tool_use(call_id, name, arguments):
    return {"type": "tool_use", "id": call_id, "name": name, "input": arguments}


def only_calls(wire, *calls):
    """只有工具调用的一轮。每个调用是 (id, 名字, 参数)：参数是 dict 时照 JSON 写，是字符串时原样给。"""
    def text(arguments):
        return arguments if isinstance(arguments, str) else json.dumps(arguments, ensure_ascii=False)

    if wire == WIRE_CHAT:
        return chat_response(*[chat_call(i, name, text(a)) for i, name, a in calls])
    if wire == WIRE_RESPONSES:
        return responses_response(REASONING, *[function_call(i, name, text(a)) for i, name, a in calls])
    # Anthropic 原生的 input 是对象；中转站转过来的可能是字符串，原样给
    return anthropic_response(*[tool_use(i, name, a) for i, name, a in calls])


def tool_names(body):
    return [tool.get("name") or tool["function"]["name"] for tool in body["tools"]]


class _ToolEnvironment(unittest.TestCase):
    """把进程共用的 HTTP Client 换成 MockTransport；每个请求体记在 `sent` 里，按顺序回 `replies`。"""

    def setUp(self):
        self.sent = []
        self.replies = []
        self._saved_client = transport_module._shared_client
        transport_module._shared_client = httpx.Client(transport=httpx.MockTransport(self._serve))
        self._forget()
        self.addCleanup(self._restore)

    @staticmethod
    def _forget():
        MODEL_ACCESS.reset_all()
        CIRCUIT_REGISTRY.reset_all()
        forget_parameter_adaptations()

    def _restore(self):
        transport_module._shared_client.close()
        transport_module._shared_client = self._saved_client
        self._forget()

    def _serve(self, request):
        self.sent.append(json.loads(request.content))
        if not self.replies:
            raise AssertionError(f"第 {len(self.sent)} 个请求没有安排响应")
        return self.replies.pop(0)

    def answer(self, *bodies):
        for body in bodies:
            self.replies.append(httpx.Response(200, json=body))

    def reject(self, status, message, headers=None):
        self.replies.append(httpx.Response(status, json={"error": {"message": message}}, headers=headers))

    def transport(self, wire, *, component=AGENT_LOOP_COMPONENT, retries=0):
        provider, api_mode = CONNECTIONS[wire]
        return ModelTransport(
            component,
            api_key="test-key",
            provider=provider,
            api_mode=api_mode,
            retry_policy=RetryPolicy(max_retries=retries, backoff_base_seconds=0),
            sleeper=lambda _seconds: None,
        )

    def ask(self, wire, messages=None, *, transport=None, **kwargs):
        kwargs.setdefault("tools", TOOLS)
        kwargs.setdefault("model", MODELS[wire])
        return (transport or self.transport(wire)).chat_tools(
            URLS[wire], QUESTION if messages is None else messages, **kwargs
        )


class ToolTurnShapesTest(_ToolEnvironment):
    """三种形态各录一组响应，读成同一个 ToolTurn。"""

    def test_only_tool_calls(self):
        for wire in WIRES:
            with self.subTest(wire=wire):
                self.answer(only_calls(wire, ("call_1", "run_sql", ARGS)))
                turn = self.ask(wire)
                self.assertEqual((turn.text, turn.stop_reason), ("", "tool_use"))
                self.assertEqual(
                    [(c.id, c.name, c.arguments, c.parse_error) for c in turn.tool_calls],
                    [("call_1", "run_sql", ARGS, "")],
                )
                body = self.sent[-1]
                self.assertEqual(body["tools"], WIRE_TOOLS[wire])
                self.assertNotIn("tool_choice", body)  # auto：三家不给时都是 auto
                self.assertNotIn("parallel_tool_calls", body)
                self.assertIs(body["stream"], False)

    def test_tool_calls_with_text(self):
        bodies = {
            WIRE_CHAT: chat_response(chat_call("call_1", "run_sql", ARGS_JSON), content="先查超预算的项目。"),
            WIRE_RESPONSES: responses_response(
                REASONING, output_text("先查超预算的项目。"), function_call("call_1", "run_sql", ARGS_JSON)),
            WIRE_ANTHROPIC: anthropic_response(
                text_block("先查超预算的项目。"), tool_use("call_1", "run_sql", ARGS)),
        }
        for wire, body in bodies.items():
            with self.subTest(wire=wire):
                self.answer(body)
                turn = self.ask(wire)
                self.assertEqual((turn.text, turn.stop_reason), ("先查超预算的项目。", "tool_use"))
                self.assertEqual([c.arguments for c in turn.tool_calls], [ARGS])

    def test_bad_arguments_and_unknown_tools_come_back_for_the_caller_to_answer(self):
        calls = [
            ("call_1", "run_sql", '{"database": "pm_db", "sql": "SELECT'),  # 不是合法 JSON
            ("call_2", "run_sql", '["pm_db"]'),  # 是 JSON，但不是对象
            ("call_3", "drop_table", '{"table": "project"}'),  # 没给过这个工具
        ]
        for wire in WIRES:
            with self.subTest(wire=wire):
                self.answer(only_calls(wire, *calls))
                turn = self.ask(wire)
                broken, not_object, unknown = turn.tool_calls
                self.assertEqual(turn.stop_reason, "tool_use")
                self.assertEqual((broken.arguments, not_object.arguments), ({}, {}))
                self.assertIn("不是合法的 JSON", broken.parse_error)
                self.assertIn('"sql": "SELECT', broken.parse_error)  # 原文也带着
                self.assertIn("不是 JSON 对象", not_object.parse_error)
                self.assertEqual((unknown.name, unknown.arguments, unknown.parse_error),
                                 ("drop_table", {"table": "project"}, ""))

    def test_output_cut_at_the_limit_is_a_stop_reason_not_an_error(self):
        bodies = {
            WIRE_CHAT: chat_response(chat_call("call_1", "run_sql", '{"database": "pm_db", "sql": "SELECT proj'),
                                     content="我先看看", finish_reason="length"),
            WIRE_RESPONSES: responses_response(REASONING, output_text("我先看看", status="incomplete"),
                                               status="incomplete", reason="max_output_tokens"),
            WIRE_ANTHROPIC: anthropic_response(text_block("我先看看"), stop_reason="max_tokens"),
        }
        turns = {}
        for wire, body in bodies.items():
            with self.subTest(wire=wire):
                self.answer(body)
                turns[wire] = self.ask(wire)
                self.assertEqual((turns[wire].stop_reason, turns[wire].text), ("length", "我先看看"))
        # 截在半路的调用照样返回，带着解析错误，由调用方回一条出错的结果
        (cut,) = turns[WIRE_CHAT].tool_calls
        self.assertEqual(cut.arguments, {})
        self.assertIn("SELECT proj", cut.parse_error)

    def test_unusable_replies_raise_and_still_count_usage(self):
        cases = [
            (WIRE_CHAT, chat_response(refusal="I can't help with that.", finish_reason="stop")),
            (WIRE_CHAT, chat_response(content="", finish_reason="content_filter")),
            (WIRE_RESPONSES, responses_response(status="failed")),
            (WIRE_RESPONSES, responses_response(REASONING, status="incomplete", reason="content_filter")),
            (WIRE_RESPONSES, responses_response({
                "id": "msg_1", "type": "message", "status": "completed", "role": "assistant",
                "content": [{"type": "refusal", "refusal": "no"}]})),
            (WIRE_RESPONSES, responses_response({"id": "ws_1", "type": "web_search_call", "status": "completed"})),
            (WIRE_ANTHROPIC, anthropic_response(stop_reason="refusal")),
        ]
        for index, (wire, body) in enumerate(cases):
            with self.subTest(case=index, wire=wire), usage_scope():
                sent = len(self.sent)
                self.answer(body)
                with self.assertRaises(ModelResponseError):
                    self.ask(wire, transport=self.transport(wire, retries=2))
                self.assertEqual(len(self.sent), sent + 1)  # 不重试
                self.assertEqual(usage_summary()["calls"], 1)  # 已经计费，用量照记

    def test_text_calls_still_reject_tool_output(self):
        """`chat` 一字没改：遇到工具调用、输出到上限，照旧报错，不会把调用当成正文。"""
        for wire in WIRES:
            with self.subTest(wire=wire):
                self.answer(only_calls(wire, ("call_1", "run_sql", ARGS)))
                with self.assertRaises(ModelResponseError):
                    self.transport(wire, component="coder").chat(URLS[wire], QUESTION, model=MODELS[wire])
        self.answer(chat_response(content="SELECT 1", finish_reason="length"))
        with self.assertRaises(ModelResponseError):
            self.transport(WIRE_CHAT, component="coder").chat(URLS[WIRE_CHAT], QUESTION, model=MODELS[WIRE_CHAT])

    def test_missing_call_ids_are_filled_in_and_carried_into_the_next_turn(self):
        self.answer(
            chat_response(chat_call(None, "run_sql", ARGS_JSON), chat_call("", "search_schema", '{"query": "预算"}')),
            only_calls(WIRE_CHAT, ("call_9", "submit", {"handles": ["r1"]})),
        )
        transport = self.transport(WIRE_CHAT)
        turn = self.ask(WIRE_CHAT, transport=transport)
        first, second = (c.id for c in turn.tool_calls)
        self.assertTrue(first.startswith("call_") and second.startswith("call_"))
        self.assertNotEqual(first, second)
        self.ask(WIRE_CHAT, QUESTION + [turn.assistant_message, tool_result_message(first, "r1：3 行"),
                                        tool_result_message(second, "project 表")], transport=transport)
        sent = self.sent[1]["messages"]
        self.assertEqual([c["id"] for c in sent[2]["tool_calls"]], [first, second])
        self.assertEqual([m["tool_call_id"] for m in sent[3:]], [first, second])


class RoundTripTest(_ToolEnvironment):
    """上一轮的 assistant_message 原样放回 messages、加上工具结果之后，下一轮各形态发出去的样子。"""

    def test_chat(self):
        first = chat_response(chat_call("call_a", "run_sql", ARGS_JSON),
                              chat_call("call_b", "search_schema", '{"query":"预算"}'),
                              content="先查超预算的项目。")
        self.answer(first, only_calls(WIRE_CHAT, ("call_c", "submit", {"handles": ["r1"]})))
        transport = self.transport(WIRE_CHAT)
        turn = self.ask(WIRE_CHAT, transport=transport)
        self.ask(WIRE_CHAT, QUESTION + [
            turn.assistant_message,
            tool_result_message("call_a", "r1：3 行"),
            tool_result_message("call_b", "没有找到相关的表", is_error=True),
        ], transport=transport)
        sent = self.sent[1]["messages"]
        self.assertEqual(sent[:2], QUESTION)
        # 调用照服务端给的原样发回去，参数原文（这里没有空格）不替模型改写
        self.assertEqual(sent[2], {"role": "assistant", "content": "先查超预算的项目。",
                                   "tool_calls": first["choices"][0]["message"]["tool_calls"]})
        self.assertEqual(sent[3:], [
            {"role": "tool", "tool_call_id": "call_a", "content": "r1：3 行"},
            {"role": "tool", "tool_call_id": "call_b", "content": "错误：没有找到相关的表"},
        ])

    def test_responses_passes_reasoning_back_verbatim(self):
        first = responses_response(REASONING, function_call("call_a", "run_sql", ARGS_JSON))
        self.answer(first, only_calls(WIRE_RESPONSES, ("call_b", "submit", {"handles": ["r1"]})))
        transport = self.transport(WIRE_RESPONSES)
        turn = self.ask(WIRE_RESPONSES, transport=transport)
        self.ask(WIRE_RESPONSES, QUESTION + [
            turn.assistant_message, tool_result_message("call_a", "表 project 不存在", is_error=True),
        ], transport=transport)
        body = self.sent[1]
        self.assertIs(body["store"], False)
        self.assertEqual(body["include"], ["reasoning.encrypted_content"])
        self.assertEqual(body["input"][:2], QUESTION)
        # reasoning 项（含加密内容）和 function_call 项一字不差地回传
        self.assertEqual(body["input"][2:4], first["output"])
        self.assertEqual(body["input"][2]["encrypted_content"], REASONING["encrypted_content"])
        self.assertEqual(body["input"][4:], [
            {"type": "function_call_output", "call_id": "call_a", "output": "错误：表 project 不存在"}])

    def test_responses_drops_reasoning_left_without_its_output(self):
        """推理阶段就到了上限，只有一个 reasoning 项：单独传回去会被拒，下一轮不带它。"""
        self.answer(responses_response(REASONING, status="incomplete", reason="max_output_tokens"),
                    only_calls(WIRE_RESPONSES, ("call_b", "submit", {"handles": []})))
        transport = self.transport(WIRE_RESPONSES)
        turn = self.ask(WIRE_RESPONSES, transport=transport)
        self.assertEqual((turn.stop_reason, turn.text, turn.tool_calls), ("length", "", []))
        reminder = {"role": "user", "content": "只调工具，不要写长文。"}
        self.ask(WIRE_RESPONSES, QUESTION + [turn.assistant_message, reminder], transport=transport)
        self.assertEqual(self.sent[1]["input"], QUESTION + [reminder])

    def test_anthropic_keeps_blocks_and_marks_errors_natively(self):
        thinking = {"type": "thinking", "thinking": "先看预算表。", "signature": "EqQBCgIYAhIM-opaque"}
        first = anthropic_response(thinking, text_block("先查一下。"),
                                   tool_use("toolu_a", "run_sql", ARGS),
                                   tool_use("toolu_b", "search_schema", {"query": "预算"}))
        self.answer(first, only_calls(WIRE_ANTHROPIC, ("toolu_c", "submit", {"handles": ["r1"]})))
        transport = self.transport(WIRE_ANTHROPIC)
        turn = self.ask(WIRE_ANTHROPIC, transport=transport)
        self.ask(WIRE_ANTHROPIC, QUESTION + [
            turn.assistant_message,
            tool_result_message("toolu_a", "r1：3 行"),
            tool_result_message("toolu_b", "没有找到相关的表", is_error=True),
            {"role": "user", "content": "还剩 1 轮，请交付。"},
        ], transport=transport)
        body = self.sent[1]
        self.assertEqual(body["system"], QUESTION[0]["content"])
        self.assertEqual(body["messages"], [
            QUESTION[1],
            {"role": "assistant", "content": first["content"]},  # thinking 块连签名原样回传
            {"role": "user", "content": [  # 同一轮的结果合进一条 user 消息，提醒接在后面
                {"type": "tool_result", "tool_use_id": "toolu_a", "content": "r1：3 行"},
                {"type": "tool_result", "tool_use_id": "toolu_b", "content": "没有找到相关的表", "is_error": True},
                {"type": "text", "text": "还剩 1 轮，请交付。"},
            ]},
        ])

    def test_arguments_go_back_in_the_type_each_api_takes(self):
        """有的中转站把参数给成对象（OpenAI 两种形态）或 JSON 文本（Anthropic）：读得出来，回传时按各家要的类型。"""
        firsts = {
            WIRE_CHAT: chat_response(chat_call("call_a", "run_sql", ARGS)),
            WIRE_RESPONSES: responses_response(REASONING, function_call("call_a", "run_sql", ARGS)),
            WIRE_ANTHROPIC: anthropic_response(tool_use("call_a", "run_sql", ARGS_JSON)),
        }
        for wire, first in firsts.items():
            with self.subTest(wire=wire):
                self.answer(first, only_calls(wire, ("call_b", "submit", {"handles": ["r1"]})))
                turn = self.ask(wire)
                self.assertEqual(turn.tool_calls[0].arguments, ARGS)
                self.ask(wire, QUESTION + [turn.assistant_message, tool_result_message("call_a", "r1")])
                body = self.sent[-1]
                if wire == WIRE_ANTHROPIC:
                    self.assertEqual(body["messages"][1]["content"][0]["input"], ARGS)
                    continue
                if wire == WIRE_CHAT:
                    sent = body["messages"][2]["tool_calls"][0]["function"]["arguments"]
                else:
                    sent = body["input"][3]["arguments"]
                self.assertIsInstance(sent, str)
                self.assertEqual(json.loads(sent), ARGS)

    def test_an_error_result_without_text_is_never_sent_empty(self):
        """`str(TimeoutError())` 是空串：出错的结果没有文字时用占位说明，Anthropic 不收内容为空的出错结果。"""
        fake = ScriptedToolModel([reply(call("run_sql", database="pm_db", sql="SELECT 1"))])
        turn = fake.chat_tools(URLS[WIRE_CHAT], QUESTION, model="m", tools=TOOLS)
        failed = tool_result_message("call_1", str(TimeoutError()), is_error=True)
        for wire in WIRES:
            self.answer(only_calls(wire, ("call_2", "submit", {"handles": []})))
            self.ask(wire, QUESTION + [turn.assistant_message, failed])
        chat, responses, anthropic = self.sent
        self.assertEqual(chat["messages"][-1]["content"], ERROR_PREFIX + EMPTY_ERROR_TEXT)
        self.assertEqual(responses["input"][-1]["output"], ERROR_PREFIX + EMPTY_ERROR_TEXT)
        self.assertEqual(anthropic["messages"][-1]["content"], [
            {"type": "tool_result", "tool_use_id": "call_1", "content": EMPTY_ERROR_TEXT, "is_error": True}])

    def test_turns_from_the_fake_or_another_wire_are_rebuilt_from_neutral_fields(self):
        fake = ScriptedToolModel([reply(call("run_sql", database="pm_db", sql="SELECT 1"), text="先查")])
        turn = fake.chat_tools(URLS[WIRE_CHAT], QUESTION, model="m", tools=TOOLS)
        messages = QUESTION + [turn.assistant_message, tool_result_message("call_1", "没有这张表", is_error=True)]
        for wire in WIRES:
            self.answer(only_calls(wire, ("call_2", "submit", {"handles": []})))
            self.ask(wire, messages)
        chat, responses, anthropic = self.sent
        arguments = '{"database": "pm_db", "sql": "SELECT 1"}'
        self.assertEqual(chat["messages"][2:], [
            {"role": "assistant", "content": "先查", "tool_calls": [
                {"id": "call_1", "type": "function", "function": {"name": "run_sql", "arguments": arguments}}]},
            {"role": "tool", "tool_call_id": "call_1", "content": "错误：没有这张表"},
        ])
        self.assertEqual(responses["input"][2:], [
            {"role": "assistant", "content": "先查"},
            {"type": "function_call", "call_id": "call_1", "name": "run_sql", "arguments": arguments},
            {"type": "function_call_output", "call_id": "call_1", "output": "错误：没有这张表"},
        ])
        self.assertEqual(anthropic["messages"][1:], [
            {"role": "assistant", "content": [
                text_block("先查"), tool_use("call_1", "run_sql", {"database": "pm_db", "sql": "SELECT 1"})]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "call_1", "content": "没有这张表", "is_error": True}]},
        ])

        # 两轮之间换了模型连接：chat 形态的原样内容对不上 Anthropic，按中性字段重拼
        self.answer(chat_response(chat_call("call_7", "run_sql", ARGS_JSON), content="先查"),
                    only_calls(WIRE_ANTHROPIC, ("call_8", "submit", {"handles": []})))
        chat_turn = self.ask(WIRE_CHAT)
        self.ask(WIRE_ANTHROPIC, QUESTION + [chat_turn.assistant_message, tool_result_message("call_7", "r1")])
        self.assertEqual(self.sent[-1]["messages"][1], {
            "role": "assistant", "content": [text_block("先查"), tool_use("call_7", "run_sql", ARGS)]})


class ToolChoiceTest(_ToolEnvironment):
    def test_how_each_wire_writes_tool_choice(self):
        expected = {
            WIRE_CHAT: ({"type": "function", "function": {"name": "submit"}}, "required"),
            WIRE_RESPONSES: ({"type": "function", "name": "submit"}, "required"),
            WIRE_ANTHROPIC: ({"type": "tool", "name": "submit"}, {"type": "any"}),
        }
        for wire, (forced, required) in expected.items():
            with self.subTest(wire=wire):
                self.answer(only_calls(wire, ("call_1", "submit", {"handles": ["r1"]})),
                            only_calls(wire, ("call_2", "submit", {"handles": ["r1"]})))
                self.ask(wire, tools=[SUBMIT], tool_choice={"name": "submit"})
                self.assertEqual(self.sent[-1]["tool_choice"], forced)
                self.ask(wire, tool_choice="required")
                self.assertEqual(self.sent[-1]["tool_choice"], required)

    def test_rejected_forced_tool_falls_back_to_auto_with_only_that_tool(self):
        self.reject(400, "Invalid value for 'tool_choice': this model does not support forcing a specific function.")
        self.answer(only_calls(WIRE_CHAT, ("call_1", "submit", {"handles": ["r1"]})))
        turn = self.ask(WIRE_CHAT, tool_choice={"name": "submit"})
        self.assertEqual([c.name for c in turn.tool_calls], ["submit"])
        refused, retried = self.sent
        self.assertEqual(refused["tool_choice"], {"type": "function", "function": {"name": "submit"}})
        self.assertEqual(tool_names(refused), ["search_schema", "run_sql", "submit"])
        self.assertNotIn("tool_choice", retried)
        self.assertEqual(tool_names(retried), ["submit"])

        # 按模型记住：同一个模型再指定工具，直接按降级后的样子发，只发一次
        self.answer(only_calls(WIRE_CHAT, ("call_2", "submit", {"handles": ["r1"]})))
        self.ask(WIRE_CHAT, tool_choice={"name": "submit"})
        self.assertEqual(len(self.sent), 3)
        self.assertNotIn("tool_choice", self.sent[2])
        self.assertEqual(tool_names(self.sent[2]), ["submit"])

        # 不指定工具的请求照旧带全部工具；别的模型照旧发指定工具
        self.answer(only_calls(WIRE_CHAT, ("call_3", "run_sql", ARGS)),
                    only_calls(WIRE_CHAT, ("call_4", "submit", {"handles": ["r1"]})))
        self.ask(WIRE_CHAT)
        self.assertEqual(tool_names(self.sent[3]), ["search_schema", "run_sql", "submit"])
        self.ask(WIRE_CHAT, model="gpt-6.1-terra", tool_choice={"name": "submit"})
        self.assertEqual(self.sent[4]["tool_choice"], {"type": "function", "function": {"name": "submit"}})

    def test_responses_falls_back_on_tool_choice_and_nothing_else(self):
        self.reject(400, "tool_choice: forcing a function is not supported for this model")
        self.answer(only_calls(WIRE_RESPONSES, ("call_1", "submit", {"handles": ["r1"]})))
        turn = self.ask(WIRE_RESPONSES, tool_choice={"name": "submit"})
        self.assertTrue(turn.forced_tool_dropped)
        self.assertNotIn("tool_choice", self.sent[1])
        self.assertEqual(tool_names(self.sent[1]), ["submit"])
        # 别的参数在 Responses 上照旧不降级（和 chat 一样）：被拒一次就报错
        self.reject(400, "Unsupported parameter: 'reasoning.effort' is not supported with this model.")
        with self.assertRaises(ModelBadRequestError):
            self.ask(WIRE_RESPONSES)
        self.assertEqual(len(self.sent), 3)

    def test_only_a_forced_tool_is_downgraded(self):
        """required / none 被拒是请求本身不对，照旧报错；指定工具的降级也不连带它们。"""
        self.reject(400, "Invalid value for 'tool_choice': 'required' is not supported by this model.")
        with self.assertRaises(ModelBadRequestError):
            self.ask(WIRE_CHAT, tool_choice="required")
        self.assertEqual(len(self.sent), 1)

        self.reject(400, "Invalid value for 'tool_choice': this model does not support forcing a specific function.")
        self.answer(only_calls(WIRE_CHAT, ("call_1", "submit", {"handles": ["r1"]})),
                    chat_response(content="不用再查了。", finish_reason="stop"))
        self.ask(WIRE_CHAT, tool_choice={"name": "submit"})
        # 同一个模型记下了指定工具的降级，none 照样发出去：悄悄去掉它，模型反而能调全部工具
        turn = self.ask(WIRE_CHAT, tool_choice="none")
        self.assertEqual((turn.stop_reason, turn.text, turn.forced_tool_dropped), ("end", "不用再查了。", False))
        self.assertEqual(self.sent[-1]["tool_choice"], "none")
        self.assertEqual(tool_names(self.sent[-1]), ["search_schema", "run_sql", "submit"])

    def test_a_dropped_forced_tool_is_flagged_on_the_turn(self):
        """
        降级之后模型可以不调工具、直接回文字：照常返回（不是错误），`forced_tool_dropped` 标出
        这次的指定工具没发出去，由调用方看 tool_calls 里有没有被指定的那个工具。
        """
        # 没降级的指定调用
        self.answer(only_calls(WIRE_CHAT, ("call_1", "submit", {"handles": ["r1"]})))
        self.assertFalse(self.ask(WIRE_CHAT, tool_choice={"name": "submit"}).forced_tool_dropped)

        # 网关拒了指定工具，降级重发之后模型只回了文字
        relay = "gpt-6.1-terra"
        self.reject(400, "Invalid value for 'tool_choice': this model does not support forcing a specific function.")
        self.answer(chat_response(content="超预算的有 3 个项目。", finish_reason="stop"))
        dropped = self.ask(WIRE_CHAT, model=relay, tool_choice={"name": "submit"})
        self.assertEqual((dropped.text, dropped.tool_calls, dropped.stop_reason, dropped.forced_tool_dropped),
                         ("超预算的有 3 个项目。", [], "end", True))

        # 同一个模型下一次指定工具：直接按记下的降级发，照样标出来
        self.answer(only_calls(WIRE_CHAT, ("call_2", "submit", {"handles": ["r1"]})))
        remembered = self.ask(WIRE_CHAT, model=relay, tool_choice={"name": "submit"})
        self.assertNotIn("tool_choice", self.sent[-1])
        self.assertEqual((len(self.sent), remembered.forced_tool_dropped), (4, True))

        # 没指定工具的请求不算
        self.answer(only_calls(WIRE_CHAT, ("call_3", "run_sql", ARGS)))
        self.assertFalse(self.ask(WIRE_CHAT, model=relay).forced_tool_dropped)

    def test_mistakes_in_the_request_fail_before_anything_is_sent(self):
        for kwargs in ({"tools": []}, {"tools": [RUN_SQL, RUN_SQL]},
                       {"tool_choice": {"name": "drop_table"}}, {"tool_choice": "any"}):
            with self.subTest(case=str(kwargs)), self.assertRaises(ValueError):
                self.ask(WIRE_CHAT, **kwargs)
        self.assertEqual(self.sent, [])


class TransportPlumbingTest(_ToolEnvironment):
    """chat_tools 和 chat 走同一个 post_json：重试、熔断、model.call 事件、用量、取消都一样。"""

    def test_retries_and_reports_each_attempt(self):
        events = []
        run = RunContext(run_id="run-1", sink=lambda kind, _stage, _step, attrs: events.append((kind, attrs)))
        self.reject(503, "upstream overloaded")
        self.reject(429, "slow down", headers={"Retry-After": "0"})
        self.answer(only_calls(WIRE_CHAT, ("call_1", "run_sql", ARGS)))
        with use_run(run):
            turn = self.ask(WIRE_CHAT, transport=self.transport(WIRE_CHAT, retries=2))
        self.assertEqual(len(self.sent), 3)
        self.assertEqual([c.name for c in turn.tool_calls], ["run_sql"])
        calls = [attrs for kind, attrs in events if kind == "model.call"]
        self.assertEqual([c["status"] for c in calls], ["error", "error", "ok"])
        self.assertEqual({c["component"] for c in calls}, {AGENT_LOOP_COMPONENT})
        self.assertEqual(calls[-1]["cache_read_tokens"], 1024)

    def test_agent_loop_trips_its_own_circuit(self):
        loop = self.transport(WIRE_CHAT)
        if not loop.circuit.config.enabled:
            self.skipTest("熔断器被配置关掉了")
        for _ in range(loop.circuit.config.failure_threshold):
            self.reject(500, "boom")
            with self.assertRaises(ModelServerError):
                self.ask(WIRE_CHAT, transport=loop)
        sent = len(self.sent)
        with self.assertRaises(ModelCircuitOpenError):
            self.ask(WIRE_CHAT, transport=loop)
        self.assertEqual(len(self.sent), sent)  # 断开时一个请求也不发
        self.assertEqual(CIRCUIT_REGISTRY.get(AGENT_LOOP_COMPONENT).state, CircuitState.OPEN)
        # 写 SQL 的 coder 用的是同一个模型，熔断器是分开的
        self.answer(chat_response(content="SELECT 1", finish_reason="stop"))
        coder = self.transport(WIRE_CHAT, component="coder")
        self.assertEqual(coder.chat(URLS[WIRE_CHAT], QUESTION, model=MODELS[WIRE_CHAT]), "SELECT 1")
        self.assertEqual(CIRCUIT_REGISTRY.get("coder").state, CircuitState.CLOSED)

    def test_usage_goes_to_agent_loop_with_cache_hits_from_every_wire(self):
        expected = {
            WIRE_CHAT: {"prompt_tokens": 1200, "completion_tokens": 60,
                        "cache_read_tokens": 1024, "reasoning_tokens": 32},
            WIRE_RESPONSES: {"prompt_tokens": 1500, "completion_tokens": 90,
                             "cache_read_tokens": 1280, "reasoning_tokens": 48},
            WIRE_ANTHROPIC: {"prompt_tokens": 300, "completion_tokens": 70,
                             "cache_read_tokens": 2048, "reasoning_tokens": 0},
        }
        for wire, numbers in expected.items():
            with self.subTest(wire=wire), usage_scope():
                self.answer(only_calls(wire, ("call_1", "run_sql", ARGS)))
                turn = self.ask(wire)
                self.assertEqual(turn.usage, numbers)
                summary = usage_summary()
                self.assertEqual(summary["calls"], 1)
                self.assertEqual(summary["by_component"],
                                 {AGENT_LOOP_COMPONENT: numbers["prompt_tokens"] + numbers["completion_tokens"]})
                self.assertEqual(summary["cache_read_tokens"], numbers["cache_read_tokens"])

    def test_a_cancelled_run_sends_nothing(self):
        run = RunContext(run_id="run-1")
        run.token.cancel("user")
        with use_run(run), self.assertRaises(RunCancelled):
            self.ask(WIRE_CHAT)
        self.assertEqual(self.sent, [])


class ScriptedToolModelTest(unittest.TestCase):
    URL = URLS[WIRE_CHAT]

    def test_signature_matches_the_transport(self):
        self.assertEqual(str(inspect.signature(ScriptedToolModel.chat_tools)),
                         str(inspect.signature(ModelTransport.chat_tools)))

    def test_plays_the_script_and_records_each_request(self):
        model = ScriptedToolModel([
            reply(call("run_sql", database="pm_db", sql="SELECT 1"), text="先查一下",
                  usage={"prompt_tokens": 100, "completion_tokens": 20}),
            reply(call("submit", handles=["r1"])),
        ])
        messages = list(QUESTION)
        with usage_scope():
            first = model.chat_tools(self.URL, messages, model="m", tools=TOOLS)
            messages += [first.assistant_message, tool_result_message(first.tool_calls[0].id, "r1：1 行")]
            second = model.chat_tools(self.URL, messages, model="m", tools=[SUBMIT], tool_choice={"name": "submit"})
            summary = usage_summary()
        self.assertEqual((summary["calls"], summary["by_component"]), (2, {AGENT_LOOP_COMPONENT: 120}))
        self.assertEqual([c.id for c in first.tool_calls + second.tool_calls], ["call_1", "call_2"])
        self.assertEqual((first.text, first.stop_reason, second.stop_reason), ("先查一下", "tool_use", "tool_use"))
        self.assertEqual(first.assistant_message["tool_calls"],
                         [{"id": "call_1", "name": "run_sql", "arguments": {"database": "pm_db", "sql": "SELECT 1"}}])
        one, two = model.requests
        self.assertEqual((one.turn, two.turn), (1, 2))
        self.assertEqual(one.tool_names, ["search_schema", "run_sql", "submit"])
        self.assertEqual((one.forced_tool, two.forced_tool), ("", "submit"))
        self.assertEqual(len(one.messages), 2)  # 发出时的快照，之后追加的不算
        self.assertEqual(two.tool_results(), [tool_result_message("call_1", "r1：1 行")])
        model.assert_exhausted()

    def test_errors_computed_replies_and_running_out(self):
        def submit_the_question(request):
            return reply(call("submit", handles=[request.last_user_text]))

        model = ScriptedToolModel([
            ModelServerError("upstream down", component=AGENT_LOOP_COMPONENT),
            submit_the_question,
            reply(broken_call("run_sql", '{"sql": "SELECT'), stop_reason="length"),
        ])
        with self.assertRaises(ModelServerError):
            model.chat_tools(self.URL, QUESTION, model="m", tools=TOOLS)
        turn = model.chat_tools(self.URL, QUESTION, model="m", tools=TOOLS)
        self.assertEqual(turn.tool_calls[0].arguments, {"handles": ["哪些项目超预算了？"]})
        cut = model.chat_tools(self.URL, QUESTION, model="m", tools=TOOLS)
        self.assertEqual((cut.stop_reason, cut.tool_calls[0].id, cut.tool_calls[0].arguments),
                         ("length", "call_2", {}))
        self.assertIn("不是合法的 JSON", cut.tool_calls[0].parse_error)
        with self.assertRaisesRegex(AssertionError, "脚本用完了"):
            model.chat_tools(self.URL, QUESTION, model="m", tools=TOOLS)
        self.assertEqual(len(model.requests), 4)

    def test_a_dropped_forced_tool_can_be_scripted(self):
        """假模型自己不降级；"指定工具被降级、模型只回了文字"这种回合在脚本里写出来，原样返回。"""
        model = ScriptedToolModel([reply(text="超预算的有 3 个项目。", forced_tool_dropped=True)])
        turn = model.chat_tools(self.URL, QUESTION, model="m", tools=TOOLS, tool_choice={"name": "submit"})
        self.assertEqual((turn.tool_calls, turn.stop_reason, turn.forced_tool_dropped), ([], "end", True))
        self.assertEqual(model.requests[0].forced_tool, "submit")

    def test_rejects_conversations_a_real_endpoint_would_reject(self):
        model = ScriptedToolModel([reply(call("run_sql", sql="SELECT 1"), call("search_schema", query="预算"))])
        turn = model.chat_tools(self.URL, QUESTION, model="m", tools=TOOLS)
        asked = QUESTION + [turn.assistant_message]
        answered_one = asked + [tool_result_message("call_1", "r1")]
        cases = {
            "调用没回就发下一轮": asked,
            "只回了一个": answered_one,
            "没回完就插了一条 user": answered_one + [{"role": "user", "content": "继续"}],
            "回给了不存在的调用": asked + [tool_result_message("call_9", "r9")],
            "同一个调用回了两次": answered_one + [tool_result_message("call_1", "r1")],
        }
        for case, messages in cases.items():
            with self.subTest(case=case), self.assertRaises(ConversationError):
                model.chat_tools(self.URL, messages, model="m", tools=TOOLS)
        self.assertEqual(len(model.requests), 1)  # 不合规的请求没有"发出去"
        model.add(reply(call("submit", handles=["r1"])))
        model.chat_tools(self.URL, answered_one + [tool_result_message("call_2", "project 表")],
                         model="m", tools=TOOLS)
        model.assert_exhausted()


if __name__ == "__main__":
    unittest.main()
