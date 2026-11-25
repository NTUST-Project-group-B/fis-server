"""模型介面。協調器只透過這個介面跟模型溝通。

模型是可以替換的零件。雲端 LLM、Ollama、假模型各寫一個實作。
換模型時，協調器和工具層不用改。

各家 API 的訊息格式不同。格式轉換寫在各自的實作裡，這裡只定共用的型別。
"""

from dataclasses import dataclass
from typing import Any, Protocol

from app.llm_tools.base import ToolSpec


@dataclass(frozen=True)
class ToolCall:
    # 用來對應工具結果。API 沒給的話，由模型實作自己產生
    id: str
    name: str
    # 模型給的原始參數，可能是物件或 JSON 字串。由工具清單負責解析和檢查
    arguments: dict[str, Any] | str | None = None


@dataclass(frozen=True)
class ModelReply:
    """模型的一次回應：最終回答，或要求呼叫工具。"""

    text: str = ""
    tool_calls: tuple[ToolCall, ...] = ()
    # token 數。模型有回傳時才有
    input_tokens: int | None = None
    output_tokens: int | None = None
    # 為了遵守請求上限而等待的毫秒數(請求間隔、重試前的等待)。
    # 比較模型速度時要扣掉。理由：等待時間取決於額度，不是模型本身的速度
    wait_ms: int = 0
    # 有些 API 要求下一輪把上一輪回應的部分欄位原樣送回。
    # 模型實作把需要的原始資料放在這裡。協調器不讀、不改
    raw: Any = None

    @property
    def wants_tools(self) -> bool:
        return bool(self.tool_calls)


@dataclass(frozen=True)
class UserMessage:
    text: str


@dataclass(frozen=True)
class AssistantMessage:
    """模型說過的話。協調器把 ModelReply 轉成這個，放回對話紀錄。"""

    text: str
    tool_calls: tuple[ToolCall, ...] = ()
    raw: Any = None

    @classmethod
    def from_reply(cls, reply: ModelReply) -> "AssistantMessage":
        return cls(text=reply.text, tool_calls=reply.tool_calls, raw=reply.raw)


@dataclass(frozen=True)
class ToolResultMessage:
    call_id: str
    name: str
    # 工具結果;is_error 為 True 時是錯誤訊息
    content: dict[str, Any] | str
    is_error: bool = False


Message = UserMessage | AssistantMessage | ToolResultMessage


class ModelError(Exception):
    """模型呼叫失敗，例如 HTTP 錯誤、被限流、回應格式看不懂。

    協調器收到後改用模板文字。
    """


class RateLimitError(ModelError):
    """超過模型服務的請求上限，例如 HTTP 429。

    跟一般的 ModelError 分開。理由：評估時不能把額度用完算成模型失敗，否則比較結果失真。
    """

    def __init__(self, message: str, retry_after_s: float | None = None):
        super().__init__(message)
        # 服務建議的等待秒數。沒有提供時是 None
        self.retry_after_s = retry_after_s


class ChatModel(Protocol):
    # 完整模型名稱，寫進紀錄。理由：雲端模型會更新，要知道結果是哪個版本跑的
    name: str

    async def chat(self, system: str, messages: list[Message], tools: list[ToolSpec]) -> ModelReply: ...
