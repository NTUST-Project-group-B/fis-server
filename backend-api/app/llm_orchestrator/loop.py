"""LLM 協調器的工具呼叫迴圈(v2 圖 6 第 3～13 步)。

計畫書第六節：協調器組合提示、執行工具呼叫迴圈、限制輪數與逾時、
失敗時改用模板文字、全部存檔。協調器不直接寫入資料庫。

1 輪 = 呼叫模型 1 次。一般的問答用 2 輪：第 1 輪要求呼叫工具，第 2 輪回答。

和 v2 圖 6 的差異(規劃稿第 5.2 節):
- 第 3 步不放魚缸狀態摘要。理由：放了以後 LLM 不用呼叫工具，就測不到工具呼叫。
- 第 10 步防護檢查還沒做。
"""

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any

from app.llm_orchestrator.fallback import fetch_status, render_fallback
from app.llm_orchestrator.models import (
    AssistantMessage,
    ChatModel,
    Message,
    ModelError,
    ModelReply,
    RateLimitError,
    ToolCall,
    ToolResultMessage,
    UserMessage,
)
from app.llm_orchestrator.prompts import PROMPT_VERSION, SYSTEM_PROMPT
from app.llm_tools.base import ToolError
from app.llm_tools.registry import ToolRegistry

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class LoopLimits:
    """初始值是推估(規劃稿第 3.4 節),跑過再調。預設值給雲端模型用。"""

    max_rounds: int = 4
    call_timeout_s: float = 30.0   # 單次呼叫模型
    total_timeout_s: float = 60.0  # 整個問答

    def __post_init__(self) -> None:
        if self.max_rounds < 1:
            raise ValueError("max_rounds 至少要 1")


@dataclass(frozen=True)
class ToolCallRecord:
    name: str
    arguments: Any  # 模型給的原始參數
    result: dict[str, Any] | str
    is_error: bool
    ms: int


@dataclass
class AgentResult:
    """一次問答的結果。欄位名稱就是紀錄檔的欄位(草案)。"""

    time: str
    model: str
    prompt_version: str
    question: str
    answer: str
    fallback_reason: str | None  # None 表示正常完成;其他值見 fallback.REASON_LABELS
    fallback_detail: str
    rounds: int
    tool_calls: list[ToolCallRecord]
    total_ms: int
    wait_ms: int  # total_ms 裡為了遵守請求上限而等待的時間。比較速度時用 total_ms - wait_ms
    tokens_in: int | None
    tokens_out: int | None

    @property
    def used_fallback(self) -> bool:
        return self.fallback_reason is not None

    def to_record(self) -> dict[str, Any]:
        return asdict(self)


class _GiveUp(Exception):
    """迴圈放棄，改用模板文字。"""

    def __init__(self, reason: str, detail: str):
        super().__init__(detail)
        self.reason = reason
        self.detail = detail


@dataclass
class _State:
    """迴圈中途失敗時，也要保留到紀錄裡的資料。"""

    rounds: int = 0
    tool_calls: list[ToolCallRecord] = field(default_factory=list)
    wait_ms: int = 0
    tokens_in: int | None = None
    tokens_out: int | None = None

    def add_reply(self, reply: ModelReply) -> None:
        self.wait_ms += reply.wait_ms
        if reply.input_tokens is not None:
            self.tokens_in = (self.tokens_in or 0) + reply.input_tokens
        if reply.output_tokens is not None:
            self.tokens_out = (self.tokens_out or 0) + reply.output_tokens


async def run_agent(
    question: str,
    model: ChatModel,
    registry: ToolRegistry,
    *,
    limits: LoopLimits = LoopLimits(),
    system: str = SYSTEM_PROMPT,
    prompt_version: str = PROMPT_VERSION,
    recorder: Callable[[AgentResult], None] | None = None,
) -> AgentResult:
    """回答一個問題。任何失敗都改用模板文字，不往外丟例外。"""
    started_at = datetime.now().astimezone().isoformat(timespec="seconds")
    t0 = time.perf_counter()
    state = _State()
    answer = ""
    reason: str | None = None
    detail = ""

    try:
        async with asyncio.timeout(limits.total_timeout_s):
            answer = await _loop(question, model, registry, system, limits, state)
    except _GiveUp as e:
        reason, detail = e.reason, e.detail
    except TimeoutError:
        reason, detail = "total_timeout", f"整個問答超過 {limits.total_timeout_s} 秒"
    except RateLimitError as e:
        # 要放在 ModelError 前面。RateLimitError 是 ModelError 的一種
        reason, detail = "rate_limited", str(e)
    except ModelError as e:
        reason, detail = "model_error", str(e)
    except Exception as e:
        # 不讓程式錯誤變成沒有回答。錯誤細節寫進 log 和紀錄
        log.exception("協調器發生未預期的錯誤")
        reason, detail = "unexpected_error", f"{type(e).__name__}: {e}"

    if reason is not None:
        answer = render_fallback(reason, fetch_status(registry))

    result = AgentResult(
        time=started_at,
        model=model.name,
        prompt_version=prompt_version,
        question=question,
        answer=answer,
        fallback_reason=reason,
        fallback_detail=detail,
        rounds=state.rounds,
        tool_calls=state.tool_calls,
        total_ms=int((time.perf_counter() - t0) * 1000),
        wait_ms=state.wait_ms,
        tokens_in=state.tokens_in,
        tokens_out=state.tokens_out,
    )
    if recorder is not None:
        try:
            recorder(result)
        except Exception:
            # 紀錄寫不進去，不影響回答
            log.exception("寫入紀錄失敗")
    return result


async def _loop(
    question: str, model: ChatModel, registry: ToolRegistry, system: str, limits: LoopLimits, state: _State
) -> str:
    messages: list[Message] = [UserMessage(question)]
    tools = registry.specs()

    for round_no in range(1, limits.max_rounds + 1):
        state.rounds = round_no
        try:
            reply = await asyncio.wait_for(model.chat(system, messages, tools), timeout=limits.call_timeout_s)
        except TimeoutError:
            raise _GiveUp("call_timeout", f"第 {round_no} 輪超過 {limits.call_timeout_s} 秒") from None
        state.add_reply(reply)
        messages.append(AssistantMessage.from_reply(reply))

        if not reply.wants_tools:
            if not reply.text.strip():
                raise _GiveUp("empty_answer", f"第 {round_no} 輪沒有回答，也沒有呼叫工具")
            return reply.text

        if round_no == limits.max_rounds:
            # 已經是最後一輪。執行工具也沒有下一輪可以回答，所以不執行
            break
        for call in reply.tool_calls:
            messages.append(_run_tool(registry, call, state))

    names = "、".join(c.name for c in reply.tool_calls)
    raise _GiveUp("max_rounds", f"第 {limits.max_rounds} 輪仍要求呼叫工具:{names}")


def _run_tool(registry: ToolRegistry, call: ToolCall, state: _State) -> ToolResultMessage:
    """執行 1 個工具。工具失敗時，把錯誤訊息當成工具結果回給 LLM(規劃稿第 3.4 節第 4 步)。"""
    t0 = time.perf_counter()
    try:
        content: dict[str, Any] | str = registry.call(call.name, call.arguments)
        is_error = False
    except ToolError as e:
        content, is_error = str(e), True
    except Exception:
        log.exception("工具 %s 執行失敗", call.name)
        content, is_error = "工具執行失敗", True

    state.tool_calls.append(ToolCallRecord(
        name=call.name,
        arguments=call.arguments,
        result=content,
        is_error=is_error,
        ms=int((time.perf_counter() - t0) * 1000),
    ))
    return ToolResultMessage(call_id=call.id, name=call.name, content=content, is_error=is_error)
