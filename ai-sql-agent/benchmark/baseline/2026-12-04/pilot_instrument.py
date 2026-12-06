"""
2026-12-03/04 的接口探测、A/B 试跑和正式 A/B 共用的计数与观测（`ab_run.py` 引用它）。

- 每一次发往模型服务的 HTTP 请求都在发出之前计数（对话 / Embedding / 其他），失败和重试也算。
  到了上限就在发出之前抛 `BudgetExceeded`。它是 BaseException：流水线和评测里的
  `except Exception` 拦不住，整个进程停下，不会再发请求。
- 记下工具轮的元数据：接口形态、停止原因、输出项类型、有没有落单的 reasoning、参数解析失败几次、
  请求里回传了几个 reasoning 项、tool_choice 写法。**不记任何内容**（问题、SQL、模型输出都不记）。
- 同一进程里的流水线共用一个远端 Embedding client：建索引的向量按文本缓存在 client 上，
  不共用的话每建一次评测器就把整个库的结构重新算一遍。向量是同一个服务按同一段文本算的，
  检索结果不变，只少发请求。
- 不读、不打印 Key。
"""
from __future__ import annotations

import hashlib
import json
import math
import threading
import time
from collections import Counter
from typing import Any, Dict, List, Optional

import httpx

CHAT_SUFFIXES = ("/chat/completions", "/responses", "/messages")
KINDS = ("chat", "embedding", "other")
LOCK = threading.Lock()


class BudgetExceeded(BaseException):
    """调用量到了上限：这一次请求没有发出去。"""


STATE: Dict[str, Any] = {
    "caps": {"chat": None, "embedding": None, "other": 0},
    "attempts": {kind: 0 for kind in KINDS},
    "ok": {kind: 0 for kind in KINDS},
    "http_errors": {kind: {} for kind in KINDS},
    "blocked": [],
    "turns": [],
    "tool_requests": [],
    "local_embedding": {"invocations": 0, "texts": 0, "estimated_remote_requests": 0},
}


def _kind(url: Any) -> str:
    path = getattr(url, "path", None) or str(url)
    if path.endswith("/embeddings"):
        return "embedding"
    if path.endswith(CHAT_SUFFIXES):
        return "chat"
    return "other"


def _on_request(request: httpx.Request) -> None:
    kind = _kind(request.url)
    with LOCK:
        cap = STATE["caps"].get(kind)
        if cap is not None and STATE["attempts"][kind] >= cap:
            STATE["blocked"].append({"kind": kind, "at": time.strftime("%H:%M:%S")})
            raise BudgetExceeded(f"{kind} 请求到了上限 {cap}，这一次没有发出")
        STATE["attempts"][kind] += 1


def _on_response(response: httpx.Response) -> None:
    kind = _kind(response.request.url)
    with LOCK:
        if response.status_code < 400:
            STATE["ok"][kind] += 1
        else:
            errors = STATE["http_errors"][kind]
            errors[str(response.status_code)] = errors.get(str(response.status_code), 0) + 1


def install(caps: Dict[str, Optional[int]]) -> None:
    """换上带计数钩子的共享 HTTP client（transport 和 Embedding 都走它）。要在第一次请求之前调。"""
    import ai_sql_agent.core.transport as transport_mod

    STATE["caps"].update(caps)
    client = httpx.Client(
        limits=httpx.Limits(max_connections=32, max_keepalive_connections=16),
        event_hooks={"request": [_on_request], "response": [_on_response]},
    )
    with transport_mod._client_lock:
        old = transport_mod._shared_client
        transport_mod._shared_client = client
    if old is not None:
        old.close()


def snapshot() -> Dict[str, int]:
    with LOCK:
        snap = {}
        for kind in KINDS:
            errors = sum(STATE["http_errors"][kind].values())
            snap[f"{kind}_attempts"] = STATE["attempts"][kind]
            snap[f"{kind}_ok"] = STATE["ok"][kind]
            snap[f"{kind}_http_errors"] = errors
            snap[f"{kind}_no_response"] = STATE["attempts"][kind] - STATE["ok"][kind] - errors
        return snap


def diff(before: Dict[str, int], after: Dict[str, int]) -> Dict[str, int]:
    return {name: after[name] - before.get(name, 0) for name in after}


def full_state() -> Dict[str, Any]:
    with LOCK:
        return json.loads(json.dumps(STATE, default=str))


def observe_tool_turns() -> None:
    """记下每一轮工具调用的请求和返回长什么样（只有类型和计数，不记内容）。"""
    import ai_sql_agent.core.transport as transport_mod

    original_parse = transport_mod.parse_turn

    def parse_and_note(wire, result, *, component="", model=""):
        meta: Dict[str, Any] = {"wire": wire, "component": component, "model": model,
                                "at": time.strftime("%H:%M:%S")}
        try:
            if wire == "responses" and isinstance(result, dict):
                output = [item for item in (result.get("output") or []) if isinstance(item, dict)]
                types = [item.get("type") for item in output]
                meta.update(
                    status=result.get("status"),
                    incomplete_reason=(result.get("incomplete_details") or {}).get("reason"),
                    output_types=types,
                    trailing_reasoning=bool(types) and types[-1] == "reasoning",
                    reasoning_items=types.count("reasoning"),
                    encrypted_reasoning_items=sum(
                        1 for item in output if item.get("type") == "reasoning" and item.get("encrypted_content")
                    ),
                    item_statuses=sorted({str(item.get("status")) for item in output if "status" in item}),
                    argument_types=[
                        type(item.get("arguments")).__name__ for item in output if item.get("type") == "function_call"
                    ],
                )
            elif wire == "chat" and isinstance(result, dict):
                choice = (result.get("choices") or [{}])[0] or {}
                message = choice.get("message") or {}
                calls = message.get("tool_calls") or []
                meta.update(
                    finish_reason=choice.get("finish_reason"),
                    message_keys=sorted(message.keys()),
                    has_reasoning_content=bool(message.get("reasoning_content")),
                    tool_call_count=len(calls),
                    argument_types=[
                        type((call.get("function") or {}).get("arguments")).__name__
                        for call in calls if isinstance(call, dict)
                    ],
                )
            usage = result.get("usage") if isinstance(result, dict) else None
            if isinstance(usage, dict):
                meta["usage_keys"] = sorted(usage.keys())
        except Exception as exc:  # 观测不能影响被观测的东西
            meta["observe_error"] = repr(exc)[:200]
        try:
            turn = original_parse(wire, result, component=component, model=model)
        except Exception as exc:
            meta["parse_failed"] = f"{type(exc).__name__}: {str(exc)[:300]}"
            with LOCK:
                STATE["turns"].append(meta)
            raise
        meta.update(
            stop_reason=turn.stop_reason,
            calls=[call.name for call in turn.tool_calls],
            parse_errors=sum(1 for call in turn.tool_calls if call.parse_error),
            text_chars=len(turn.text),
        )
        with LOCK:
            STATE["turns"].append(meta)
        return turn

    transport_mod.parse_turn = parse_and_note

    original_post = transport_mod.ModelTransport.post_json

    def post_and_note(self, url, payload, **kwargs):
        if isinstance(payload, dict) and "tools" in payload:
            items = payload.get("input") if "input" in payload else payload.get("messages")
            kinds: Counter = Counter()
            for item in items or []:
                if not isinstance(item, dict):
                    continue
                kinds[item.get("type") or f"role:{item.get('role')}"] += 1
                if item.get("role") == "assistant" and "reasoning_content" in item:
                    kinds["assistant_with_reasoning_content"] += 1
                if item.get("role") == "assistant" and item.get("tool_calls"):
                    kinds["assistant_with_tool_calls"] += 1
            tools = [tool for tool in payload.get("tools") or [] if isinstance(tool, dict)]
            stricts = [tool.get("strict") for tool in tools if "strict" in tool]
            with LOCK:
                STATE["tool_requests"].append({
                    "component": self.component,
                    "at": time.strftime("%H:%M:%S"),
                    "tool_names": [tool.get("name") or (tool.get("function") or {}).get("name") for tool in tools],
                    "strict_values": stricts,
                    "tool_choice": payload.get("tool_choice"),
                    "input_kinds": dict(kinds),
                    "max_output": payload.get("max_output_tokens") or payload.get("max_completion_tokens")
                    or payload.get("max_tokens"),
                    "reasoning": payload.get("reasoning") or payload.get("reasoning_effort"),
                    "include": payload.get("include"),
                    "store": payload.get("store"),
                })
        return original_post(self, url, payload, **kwargs)

    transport_mod.ModelTransport.post_json = post_and_note


def share_embedding_client() -> Dict[tuple, Any]:
    """同一进程里的流水线共用一个远端 Embedding client（按连接配置分），向量缓存跟着共用。"""
    import ai_sql_agent.pipeline.text2sql_pipeline as pipeline_mod

    original = pipeline_mod.schema_embedding_client
    shared: Dict[tuple, Any] = {}

    def shared_client(settings=None):
        from ai_sql_agent.core import get_settings

        current = settings or get_settings()
        if current.embedding_backend != "remote":
            return original(settings)
        key = (
            current.embedding_url,
            current.embedding_model,
            int(current.embedding_dimensions),
            int(current.embedding_batch_size),
            hashlib.sha256(current.resolved_embedding_api_key().encode("utf-8")).hexdigest(),
        )
        if key not in shared:
            shared[key] = original(settings)
        return shared[key]

    pipeline_mod.schema_embedding_client = shared_client
    return shared


INDEX_TEXTS: set = set()
"""建评测器（建 Schema 索引）时送去 embed 的文本。查询时的向量缓存清掉时，这些留着。"""
CONSTRUCTING = {"on": False}


def track_index_texts() -> None:
    """建评测器期间送进远端 Embedding client 的文本记作索引文本（命中缓存的也记）。"""
    from ai_sql_agent.retrieval.embedding_client import RemoteEmbeddingClient

    original = RemoteEmbeddingClient.embed_texts

    def tracked(self, texts):
        if CONSTRUCTING["on"]:
            with LOCK:
                INDEX_TEXTS.update(text for text in texts if text)
        return original(self, texts)

    RemoteEmbeddingClient.embed_texts = tracked


def evict_query_vectors(clients) -> Dict[str, int]:
    """
    清掉共用 client 里查询时算的向量，只留建索引的那些：两组问的是同一批问题，不清的话后跑的一组
    检索时全部命中缓存，Embedding 次数和耗时偏低。之后再建的评测器照样命中索引文本，不重算索引。
    """
    kept = evicted = 0
    for client in clients:
        cache = getattr(client, "_cache", None)
        lock = getattr(client, "_lock", None)
        if cache is None or lock is None:
            continue
        with lock:
            for text in list(cache):
                if text in INDEX_TEXTS:
                    kept += 1
                else:
                    del cache[text]
                    evicted += 1
    return {"kept_index_vectors": kept, "evicted_query_vectors": evicted, "index_texts": len(INDEX_TEXTS)}


def parameter_adjustments() -> Dict[str, Any]:
    """transport 记下的参数降级（同一进程里后面的调用直接按降级发）。键只留接口路径，不留主机。"""
    from urllib.parse import urlparse

    import ai_sql_agent.core.transport as transport_mod

    return {f"{urlparse(endpoint).path}|{model}": dict(values)
            for (endpoint, model), values in transport_mod._ADJUSTMENTS.items()}


def count_local_embedding(batch_size: int = 10) -> None:
    """离线时数一下本地向量算了多少段文本，估算换成远端（每次请求 batch_size 段）要发几次。"""
    from ai_sql_agent.pipeline.local_clients import LocalHashEmbeddingClient

    original = LocalHashEmbeddingClient.embed_texts

    def counted(self, texts):
        unique = len(dict.fromkeys(texts))
        with LOCK:
            local = STATE["local_embedding"]
            local["invocations"] += 1
            local["texts"] += unique
            local["estimated_remote_requests"] += math.ceil(unique / batch_size) if unique else 0
        return original(self, texts)

    LocalHashEmbeddingClient.embed_texts = counted


def masked_status() -> Dict[str, Any]:
    """服务自己打过码的模型连接状态（同 `/admin/model` 给只读请求看的那一份）：不含 Key 和地址。"""
    from types import SimpleNamespace

    from ai_sql_agent.api.model_admin import describe
    from ai_sql_agent.core import get_settings

    return describe(get_settings(), SimpleNamespace(may_edit=False, reason="read_only"))
