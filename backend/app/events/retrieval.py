"""Structural retrieval telemetry. Never put queries, prompts or passages in progress frames."""
import logging
import time
from contextlib import contextmanager
from contextvars import ContextVar

from app.events.recorder import events

_progress = ContextVar("retrieval_progress", default=None)
_labels = {"rewrite": "改写查询", "recall": "召回候选片段", "rerank": "重排与证据检查"}


@contextmanager
def retrieval_progress(callback):
    """Bind the stream only for the knowledge prefetch task, including concurrent turns."""
    token = _progress.set(callback)
    try:
        yield
    finally:
        _progress.reset(token)


def _report(data):
    callback = _progress.get()
    if callback is not None:
        try:
            callback({**data, "label": _labels[data["phase"]], "stage": "helpdesk.retrieval"})
        except Exception:
            logging.getLogger(__name__).debug("Retrieval progress unavailable", exc_info=True)


@contextmanager
def retrieval_stage(phase, round_number, **counts):
    data = {"phase": phase, "round": round_number, **counts, "status": "running"}
    _report(data)
    start = time.monotonic()
    try:
        yield data
    except BaseException:
        data["status"] = "failed"
        raise
    finally:
        if data["status"] == "running":
            data["status"] = "ok"
        data["latency_ms"] = round((time.monotonic() - start) * 1000, 1)
        events().emit("retrieval_stage", data)
        _report(data)
