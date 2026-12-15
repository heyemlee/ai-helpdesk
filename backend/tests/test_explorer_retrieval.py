import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from app.events.retrieval import retrieval_progress, retrieval_stage
from app.tools.tool_manager import RerankOutcome, ToolManager


@pytest.mark.asyncio
async def test_retrieval_rounds_emit_counts_without_customer_or_model_text():
    manager = ToolManager.__new__(ToolManager)
    secret = "private query"
    manager._rewritten = AsyncMock(return_value=([secret], False))
    manager._recall = AsyncMock(return_value=[{"content": secret}])
    manager._rerank = AsyncMock(side_effect=[
        RerankOutcome([], True, sufficient=False, missing=secret),
        RerankOutcome([secret], True, sufficient=True),
    ])
    frames = []
    with patch("app.events.retrieval.events") as recorder, retrieval_progress(frames.append):
        result = await manager._search_with_rewrite("knowledge_search", secret)
    assert result.corrected and result.evidence_ok
    recorded = [call.args[1] for call in recorder.return_value.emit.call_args_list]
    assert [(r["phase"], r["round"]) for r in recorded] == [
        (phase, n) for n in (1, 2) for phase in ("rewrite", "recall", "rerank")]
    assert len(frames) == 12
    assert all(r["status"] == "running" for r in frames[::2])
    assert frames[6]["reason"] == "insufficient_evidence"
    assert frames[-1]["selected"] == 1
    assert secret not in str(frames) + str(recorded)


@pytest.mark.asyncio
async def test_progress_is_request_local_and_does_not_swallow_cancellation():
    async def run(n):
        frames = []
        with retrieval_progress(frames.append), pytest.raises(asyncio.CancelledError):
            with retrieval_stage("recall", n):
                await asyncio.sleep(0)
                raise asyncio.CancelledError()
        assert [(f["round"], f["status"]) for f in frames] == [(n, "running"), (n, "failed")]

    await asyncio.gather(run(1), run(2))
