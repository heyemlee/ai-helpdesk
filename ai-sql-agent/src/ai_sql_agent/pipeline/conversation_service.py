from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Optional

from ai_sql_agent.memory import ConversationMemoryContext, ConversationMemoryService, LongTermMemory

from .objects import PipelineResult
from .text2sql_pipeline import Text2SQLPipeline

ANSWER_PREVIEW_CHARS = 1500
"""answer 里嵌的查询结果最多这么长，超出的截到 ANSWER_PREVIEW_CHARS - 10 再接省略号。"""


def answer_result_preview(step_logs) -> str:
    """
    answer 里嵌的那段查询结果：每一步执行结果的 JSON，过长截断。

    调用方（客服）能看到的就是这一段，不是 steps[] 的完整行。评测按所有步骤判分时用它
    确认对上的那一步真的在这段里（benchmark/runner.py），两边共用这一个函数，免得口径走样。
    """
    preview = json.dumps(
        [{k: v for k, v in log.execution_result.items() if k != "observed_at"} for log in step_logs],
        ensure_ascii=False,
        default=str,
    )
    if len(preview) > ANSWER_PREVIEW_CHARS:
        preview = preview[:ANSWER_PREVIEW_CHARS - 10] + "……"
    return preview


@dataclass
class ConversationPipelineResult:
    pipeline_result: PipelineResult
    memory_context: ConversationMemoryContext
    answer: str = ""


class MemoryAwareSqlAgentService:
    """把记忆上下文接入现有 Text2SQL 流程的轻量会话编排层。"""

    def __init__(
        self,
        pipeline: Text2SQLPipeline,
        memory: ConversationMemoryService,
    ):
        self.pipeline = pipeline
        self.memory = memory

    def run(
        self,
        *,
        user_id: str,
        session_id: str,
        query: str,
        enable_long_term: bool = False,
        long_term_top_k: Optional[int] = None,
    ) -> ConversationPipelineResult:
        context = self.memory.begin_user_turn(
            user_id=user_id,
            session_id=session_id,
            query=query,
            enable_long_term=enable_long_term,
            long_term_top_k=long_term_top_k,
        )
        return self.run_with_context(
            user_id=user_id,
            session_id=session_id,
            query=query,
            context=context,
        )

    def run_with_context(
        self,
        *,
        user_id: str,
        session_id: str,
        query: str,
        context: ConversationMemoryContext,
        assistant_metadata: Optional[dict] = None,
        access=None,
        mode: Optional[str] = None,
    ) -> ConversationPipelineResult:
        """使用已准备的记忆上下文执行查询，供动态路由服务复用。mode 为 None 时用流水线配置的默认模式。"""
        result = self.pipeline.run(
            query,
            conversation_context=context.to_prompt_context(),
            access=access,
            user_id=user_id,
            **({"mode": mode} if mode is not None else {}),
        )
        payload = result.to_dict()
        result_preview = answer_result_preview(result.step_logs)
        if result.degraded and result.step_logs:
            answer = (
                "模型服务暂时不可用，已用你上次相同问题的 SQL 重新执行，"
                f"数据是刚查出来的。查询结果：{result_preview}"
            )
        elif result.degraded:
            answer = (
                "模型服务暂时不可用，且没有可复用的历史查询，本次无法生成 SQL。"
                "请稍后重试；如果紧急，可以让管理员从审计记录里找同类问题的 SQL 手动执行。"
            )
        else:
            answer = f"已完成数据库查询。查询结果：{result_preview}"
        metadata = {
            "sql": [log.sql for log in result.step_logs],
            "database": [log.database for log in result.step_logs],
        }
        metadata.update(assistant_metadata or {})
        self.memory.record_assistant_message(
            user_id=user_id,
            session_id=session_id,
            content=answer,
            message_type="sql_result",
            payload=payload,
            metadata=metadata,
        )
        return ConversationPipelineResult(
            pipeline_result=result,
            memory_context=context,
            answer=answer,
        )

    def save_result_to_personal_knowledge_base(
        self, *, user_id: str, result: PipelineResult
    ) -> LongTermMemory:
        """UI 中的“保存到个人知识库”动作应调用此方法。"""
        return self.memory.save_pipeline_result(user_id=user_id, result=result)
