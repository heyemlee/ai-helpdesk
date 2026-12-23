"""
Stands in for every model in an offline run. It shows that the pipes connect; the scores
of such a run mean nothing.

It knows the few prompts that have to come back in a set shape for the chain to go on:
the SQL agent's steps get a plan and a query for the order named in the question, and an
answer asks for a handoff when the customer asked for a person, and for an order number
when the conversation has none. The customer says the lines of the task's reference
conversation, whatever the agent answers. Embeddings are character n-grams hashed into
1024 numbers. Everything else gets a fixed line, or the smallest value that fits the
requested schema.
"""
from __future__ import annotations

import hashlib
import json
import re

from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse

from backend.scripts.mock_llm import _completion, instance
from customer_eval.check import transcript
from customer_eval.models import EXAMPLES, load_tasks

ORDER = re.compile(r"[A-Z]{1,3}\d{2}-\d{5}")
PERSON = re.compile(r"人工|真人|主管|经理|退款|退钱|赔|\b(?:human|person|manager|representative|refund)\b", re.I)
COLUMNS = ("order_no", "order_status", "delivery_date")
DIMENSIONS = 1024

app = FastAPI(title="offline-model")


def answer(body: dict) -> str:
    messages = body.get("messages") or []
    prompt = "\n".join(_text(m) for m in messages)
    wanted = (body.get("response_format") or {}).get("json_schema") or {}
    if wanted.get("name") == "customer":
        return _customer(messages)
    if schema := wanted.get("schema"):
        return json.dumps(_shaped(schema, prompt), ensure_ascii=False)
    if "意图路由器" in prompt:
        return _route(prompt)
    if "字段解析助手" in prompt:
        return "解析结果：订单号，订单状态，计划交付日期\n映射术语：orders，order_no，order_status，delivery_date"
    if "数据分析规划助手" in prompt:
        order = _order(prompt.split("# 用户Query")[-1].split("# Schema")[0])
        return (f"步骤1：\n（数据库：erp_db，\n处理对象：orders，\n操作指令：按订单号 {order} 查询订单，\n"
                f"输出目标：{'，'.join('orders.' + c for c in COLUMNS)}，\n预期输出量级：单条）")
    if "SQL生成助手" in prompt or "SQL修复" in prompt:
        order = _order(prompt.split("# 当前步骤CoT")[-1].split("# Schema")[0])
        return f"SELECT {', '.join(COLUMNS)} FROM orders WHERE order_no = '{order}'"
    if "一致性审阅" in prompt:
        return "结论：一致\n理由：离线替身，不判断语义。"
    if messages and PERSON.search(_text(messages[-1])):   # the customer's own words, nothing added
        return "已经为您转接人工同事处理。\n[[handoff:yes]]"
    ask = "" if ORDER.search(prompt) else "[[ask:order_no]]\n"
    return f"您说的情况我看过了，以系统里的记录为准。\n{ask}[[handoff:no]]"


def _customer(messages: list[dict]) -> str:
    said = [json.loads(m["content"])["message"] for m in messages if m["role"] == "assistant"]
    task = next(t for t in load_tasks().values() if t.opening == said[0])
    reference = json.loads((EXAMPLES / f"{task.id}.json").read_text(encoding="utf-8"))["reference"]
    return transcript(task, reference).customer_messages()[len(said)].model_dump_json()


def _vector(text: str) -> list[float]:
    text, vector = text.lower(), [0.0] * DIMENSIONS
    for size in (1, 2, 3):
        for token in {text[i:i + size] for i in range(len(text) - size + 1)}:
            vector[int.from_bytes(hashlib.md5(token.encode()).digest()[:4], "big") % DIMENSIONS] += 1.0
    return vector if any(vector) else [1.0] * DIMENSIONS


def _shaped(schema: dict, prompt: str):
    value, fields = instance(schema, schema.get("$defs", {})), schema.get("properties", {})
    if "route" in fields:
        return json.loads(_route(prompt))
    if "intent" in fields:
        said = re.findall(r'用户消息: "(.*)"', prompt)
        said = said[-1] if said else ""
        intent = "human_handoff" if PERSON.search(said) else "order_status" if ORDER.search(said) else "query"
        return {**value, "intent": intent, "confidence": 0.9}
    if "sufficient" in fields:
        return {**value, "order": [0, 1, 2], "sufficient": True, "missing": ""}
    return value


def _route(prompt: str) -> str:
    question = prompt.split("当前问题：")[-1]
    route = "database_query" if ORDER.search(question) else "data_qa"
    return json.dumps({"route": route, "confidence": 1, "reason": "offline"})


def _order(text: str) -> str:
    return next(iter(ORDER.findall(text)), "J00-00000")


def _text(message: dict) -> str:
    content = message.get("content") or ""
    return content if isinstance(content, str) else "".join(part.get("text", "") for part in content)


@app.post("/v1/chat/completions")
async def chat(request: Request):
    body = await request.json()
    reply = _completion(body, answer(body))
    if not body.get("stream"):
        return reply

    async def chunks():
        head = {key: reply[key] for key in ("id", "created", "model")} | {"object": "chat.completion.chunk"}
        text = reply["choices"][0]["message"]["content"]
        deltas = [({"role": "assistant", "content": ""}, None),
                  *(({"content": text[i:i + 8]}, None) for i in range(0, len(text), 8)), ({}, "stop")]
        for delta, finish in deltas:
            choice = {"index": 0, "delta": delta, "finish_reason": finish}
            yield f"data: {json.dumps({**head, 'choices': [choice]}, ensure_ascii=False)}\n\n"
        yield f"data: {json.dumps({**head, 'choices': [], 'usage': reply['usage']})}\n\ndata: [DONE]\n\n"

    return StreamingResponse(chunks(), media_type="text/event-stream")


@app.post("/v1/embeddings")
async def embeddings(request: Request):
    body = await request.json()
    texts = [body["input"]] if isinstance(body["input"], str) else body["input"]
    return {"object": "list", "model": body["model"], "usage": {"prompt_tokens": sum(map(len, texts)), "total_tokens": sum(map(len, texts))},
            "data": [{"object": "embedding", "index": i, "embedding": _vector(text)} for i, text in enumerate(texts)]}
