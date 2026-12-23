"""
Every model request of a run goes through here, and this is the only process that could
hold a real key.

The three callers (the support agent, the SQL agent, the simulated customer) each get
their own temporary token, so a request is booked under whoever sent it. A request is
written to the ledger before it is sent and never refunded. Once the budget is spent,
requests are refused with 402, which the clients don't retry, and /health says so; the
runner then stops the round.

Embedding requests are cheap and many, so they have a ledger and a limit of their own.
"""
from __future__ import annotations

import argparse
import hmac
import json
import time
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import StreamingResponse

from acceptance.budget import Exhausted, Ledger
from acceptance.common import canonical, read

SOURCES = ("support", "sql", "customer")
PASS_ON = ("content-type", "retry-after")   # retry-after: the clients back off by it


def ledgers(config: dict) -> dict[str, Ledger]:
    root = Path(config["root"])
    return {kind: Ledger(root / f"ledger-{kind}.sqlite", {"requests": limit, "scenarios": 0, "max_output_tokens": 0})
            for kind, limit in config["limits"].items()}


def usage(config: dict) -> dict:
    """Requests, failures and tokens per caller, as the ledgers have them."""
    result = {}
    for kind, ledger in ledgers(config).items():
        report = ledger.report()
        callers = {source: {"requests": 0, "failed": 0, "input_tokens": 0, "output_tokens": 0, "no_usage": 0}
                   for source in SOURCES}
        for attempt in report["attempts"]:
            row, tokens = callers[attempt["service"]], attempt["usage"]
            row["requests"] += 1
            row["failed"] += attempt["status"] != 200 or bool(attempt["error"])
            row["no_usage"] += tokens is None
            row["input_tokens"] += (tokens or {}).get("prompt_tokens") or 0
            row["output_tokens"] += (tokens or {}).get("completion_tokens") or 0
        result[kind] = {"limit": ledger.limits["requests"], "requests": report["reserved_requests"], "callers": callers}
    return result


def create_app(books: dict[str, Ledger], tokens: dict[str, str], models: dict[str, str], upstreams: dict[str, dict],
               transport: httpx.AsyncBaseTransport | None = None) -> FastAPI:
    """
    tokens: caller -> its token. models and upstreams go by "caller/kind", for example
    "sql/chat": the only model that caller may ask for, and {base_url, api_key}. transport
    replaces the network in offline runs and tests; the rest is the same code either way.
    """
    app = FastAPI()
    refused = 0

    @app.get("/health")
    async def health():
        return {"refused": refused}

    @app.post("/v1/{path:path}")
    async def forward(path: str, request: Request):
        nonlocal refused
        given = request.headers.get("authorization", "")
        source = next((s for s, token in tokens.items() if hmac.compare_digest(given, "Bearer " + token)), None)
        if source is None:
            raise HTTPException(401, "Unknown caller")
        kind = {"chat/completions": "chat", "embeddings": "embeddings"}.get(path)
        if kind is None:
            raise HTTPException(404, "Only chat completions and embeddings go through here")
        body = await request.json()
        allowed = models.get(f"{source}/{kind}")
        if not allowed or body.get("model") != allowed:
            raise HTTPException(400, f"{source} may not ask for this model")
        try:
            attempt = books[kind].reserve(source, kind, body, input_chars=len(canonical(body)))
        except Exhausted:
            refused += 1
            raise HTTPException(402, "The budget of this run is spent") from None

        upstream, started = upstreams[f"{source}/{kind}"], time.monotonic()
        client = httpx.AsyncClient(transport=transport, trust_env=False, follow_redirects=False,
                                   timeout=httpx.Timeout(150, connect=20))
        try:
            response = await client.send(client.build_request(
                "POST", f"{upstream['base_url'].rstrip('/')}/{path}", json=body,
                headers={"Authorization": "Bearer " + upstream["api_key"]}), stream=True)
        except Exception as exc:
            books[kind].finish(attempt, error=type(exc).__name__)
            await client.aclose()
            raise HTTPException(502, "The model service could not be reached") from None

        async def relay():
            """Bytes go straight through; usage and model name are picked up on the way."""
            seen, error, first, pending = {}, None, None, b""
            streamed = "text/event-stream" in response.headers.get("content-type", "")
            try:
                async for chunk in response.aiter_bytes():
                    first = first or (time.monotonic() - started) * 1000
                    pending += chunk
                    if streamed:
                        *lines, pending = pending.split(b"\n")
                        for line in lines:
                            seen = _noted(line.removeprefix(b"data:"), seen)
                    yield chunk
                seen = _noted(pending.removeprefix(b"data:"), seen)
            except BaseException as exc:
                error = type(exc).__name__
                raise
            finally:
                books[kind].finish(attempt, status=response.status_code, usage=seen.get("usage"),
                                   model=seen.get("model"), error=error, first_byte_ms=first)
                await response.aclose()
                await client.aclose()

        return StreamingResponse(relay(), response.status_code,
                                 {k: response.headers[k] for k in PASS_ON if k in response.headers})

    return app


def _noted(raw: bytes, seen: dict) -> dict:
    try:
        value = json.loads(raw)
    except ValueError:
        return seen
    return {**seen, **{k: value[k] for k in ("usage", "model") if value.get(k)}} if isinstance(value, dict) else seen


def main() -> None:
    import uvicorn

    from customer_eval import offline_model

    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, required=True)
    config = read(parser.parse_args().config)
    # Real suppliers come with S2, together with the approval they need
    offline = {"base_url": "http://offline/v1", "api_key": "offline"}
    app = create_app(ledgers(config), config["tokens"], config["models"], dict.fromkeys(config["models"], offline),
                     httpx.ASGITransport(app=offline_model.app))
    uvicorn.run(app, host="127.0.0.1", port=config["port"], log_level="warning", access_log=False)


if __name__ == "__main__":
    main()
