"""
Every model request of a run goes through here, and this is the only process that opens
the file with the real keys.

The three callers (the support agent, the SQL agent, the simulated customer) each get
their own temporary token, so a request is booked under whoever sent it. A request is
written to the ledger before it is sent and never refunded. The ledger of an approved
budget outlives the round, so a second round goes on where the first one stopped.

Once the budget is spent, or the supplier keeps failing, the gateway closes for good:
requests are refused with 402, which the clients don't retry, and /health says why, so
the runner stops the round.

Embedding requests are cheap and many, so they have a ledger and a limit of their own.
"""
from __future__ import annotations

import argparse
import hmac
import json
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from dotenv import dotenv_values
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import StreamingResponse

from acceptance.budget import Exhausted, Ledger
from acceptance.common import canonical, read

SOURCES = ("support", "sql", "customer")
PASS_ON = ("content-type", "retry-after")   # retry-after: the clients back off by it
KINDS = {"chat": "CHAT", "embeddings": "EMBEDDING"}
FAILURES_IN_A_ROW = 10      # with retries on, that is an outage and not a hiccup


def ledgers(config: dict) -> dict[str, Ledger]:
    root = Path(config["ledgers"])
    return {kind: Ledger(root / f"ledger-{kind}.sqlite", {"requests": limit, "scenarios": 0, "max_output_tokens": 0})
            for kind, limit in config["limits"].items()}


def suppliers(keys: Path) -> dict[str, dict]:
    """
    CHAT_BASE_URL, CHAT_API_KEY, EMBEDDING_BASE_URL and EMBEDDING_API_KEY from a file only
    its owner can read. Errors name the setting, never its value.
    """
    if keys.stat().st_mode & 0o077:
        raise ValueError("Others can read the key file; run chmod 600 on it")
    values = dotenv_values(keys, interpolate=False)
    if missing := [f"{p}_{n}" for p in KINDS.values() for n in ("BASE_URL", "API_KEY") if not values.get(f"{p}_{n}")]:
        raise ValueError("The key file lacks " + ", ".join(missing))
    if bad := [f"{p}_BASE_URL" for p in KINDS.values() if urlsplit(values[f"{p}_BASE_URL"]).scheme != "https"]:
        raise ValueError("Not an https address: " + ", ".join(bad))
    # As both agents do: an address that is only a host means its /v1. Without it a relay answers with its web page
    for name in (f"{p}_BASE_URL" for p in KINDS.values()):
        if not urlsplit(values[name]).path.strip("/"):
            values[name] = values[name].rstrip("/") + "/v1"
    return {kind: {"base_url": values[f"{p}_BASE_URL"], "api_key": values[f"{p}_API_KEY"]} for kind, p in KINDS.items()}


def usage(config: dict) -> dict:
    """
    Requests, failures and tokens per caller in this round, and what the budget has seen in
    all. config["booked"] is where each ledger stood when the round began.
    """
    result = {}
    for kind, ledger in ledgers(config).items():
        report = ledger.report()
        callers = {source: {"requests": 0, "failed": 0, "input_tokens": 0, "output_tokens": 0, "no_usage": 0}
                   for source in SOURCES}
        for attempt in report["attempts"][config["booked"][kind]:]:
            row, tokens = callers[attempt["service"]], attempt["usage"]
            row["requests"] += 1
            row["failed"] += attempt["status"] != 200 or bool(attempt["error"])
            row["no_usage"] += tokens is None
            row["input_tokens"] += (tokens or {}).get("prompt_tokens") or 0
            row["output_tokens"] += (tokens or {}).get("completion_tokens") or 0
        result[kind] = {"limit": ledger.limits["requests"], "spent": report["reserved_requests"],
                        "requests": sum(row["requests"] for row in callers.values()), "callers": callers}
    return result


def create_app(books: dict[str, Ledger], tokens: dict[str, str], models: dict[str, str], upstreams: dict[str, dict],
               transport: httpx.AsyncBaseTransport | None = None) -> FastAPI:
    """
    tokens: caller -> its token. models and upstreams go by "caller/kind", for example
    "sql/chat": the only model that caller may ask for, and {base_url, api_key}. transport
    replaces the network in offline runs and tests; the rest is the same code either way.
    """
    app = FastAPI()
    closed = ""
    failed = dict.fromkeys(KINDS, 0)     # one each: chat can be down while embeddings answer

    def came_back(kind: str, well: bool):
        nonlocal closed
        failed[kind] = 0 if well else failed[kind] + 1
        if failed[kind] >= FAILURES_IN_A_ROW:
            closed = closed or f"the service for {kind} requests failed {failed[kind]} times in a row"

    @app.get("/health")
    async def health():
        return {"closed": closed}

    @app.post("/v1/{path:path}")
    async def forward(path: str, request: Request):
        nonlocal closed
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
            attempt = None if closed else books[kind].reserve(source, kind, body, input_chars=len(canonical(body)))
        except Exhausted:
            closed = f"the budget for {kind} requests is spent"
        if closed:
            raise HTTPException(402, f"This round is over: {closed}")

        upstream, started = upstreams[f"{source}/{kind}"], time.monotonic()
        client = httpx.AsyncClient(transport=transport, trust_env=False, follow_redirects=False,
                                   timeout=httpx.Timeout(150, connect=20))
        try:
            response = await client.send(client.build_request(
                "POST", f"{upstream['base_url'].rstrip('/')}/{path}", json=body,
                headers={"Authorization": "Bearer " + upstream["api_key"]}), stream=True)
        except Exception as exc:
            books[kind].finish(attempt, error=type(exc).__name__)
            came_back(kind, False)
            await client.aclose()
            raise HTTPException(502, "The model service could not be reached") from None
        came_back(kind, response.status_code < 400)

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


def assemble(config: dict) -> FastAPI:
    from customer_eval import offline_model

    if config["keys"]:
        by_kind, transport = suppliers(Path(config["keys"])), None
    else:
        by_kind = dict.fromkeys(KINDS, {"base_url": "http://offline/v1", "api_key": "offline"})
        transport = httpx.ASGITransport(app=offline_model.app)
    return create_app(ledgers(config), config["tokens"], config["models"],
                      {name: by_kind[name.split("/")[1]] for name in config["models"]}, transport)


def main() -> None:
    import uvicorn

    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, required=True)
    config = read(parser.parse_args().config)
    uvicorn.run(assemble(config), host="127.0.0.1", port=config["port"], log_level="warning", access_log=False)


if __name__ == "__main__":
    main()
