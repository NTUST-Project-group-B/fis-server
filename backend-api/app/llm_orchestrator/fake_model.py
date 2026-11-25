"""假模型：照劇本回應，不連網路。用來測協調器的迴圈(規劃稿步驟 3)。

劇本是一串步驟。每次呼叫 `chat()` 用掉一步。步驟可以是:
- `ModelReply`:直接回傳。
- 例外：直接丟出，模擬 API 錯誤。
- 函式：收到 (system, messages, tools),回傳 `ModelReply`。用來依對話內容回應。
"""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from app.llm_orchestrator.models import Message, ModelError, ModelReply, ToolCall
from app.llm_tools.base import ToolSpec

Step = ModelReply | Exception | Callable[[str, list[Message], list[ToolSpec]], ModelReply]


def say(text: str) -> ModelReply:
    """劇本步驟：給出最終回答。"""
    return ModelReply(text=text)


def call_tool(name: str, arguments: dict[str, Any] | str | None = None, call_id: str = "call-1") -> ModelReply:
    """劇本步驟：要求呼叫 1 個工具。"""
    return ModelReply(tool_calls=(ToolCall(id=call_id, name=name, arguments=arguments),))


@dataclass(frozen=True)
class FakeCall:
    """假模型每次收到的內容。測試用來檢查協調器送了什麼。"""

    system: str
    messages: list[Message]
    tools: list[ToolSpec]


class FakeModel:
    def __init__(self, script: list[Step], *, name: str = "fake", delay_s: float = 0.0):
        self.name = name
        self._script = list(script)
        # 每次回應前等待的秒數。用來測逾時
        self._delay_s = delay_s
        self.calls: list[FakeCall] = []

    async def chat(self, system: str, messages: list[Message], tools: list[ToolSpec]) -> ModelReply:
        # 複製一份清單。協調器之後再加訊息，不會改到這裡的紀錄
        self.calls.append(FakeCall(system, list(messages), list(tools)))
        if self._delay_s:
            await asyncio.sleep(self._delay_s)
        if not self._script:
            raise ModelError("假模型的劇本用完了")
        step = self._script.pop(0)
        if isinstance(step, Exception):
            raise step
        if isinstance(step, ModelReply):
            return step
        return step(system, messages, tools)
