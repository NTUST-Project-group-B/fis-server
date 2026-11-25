"""工具層的共用型別。

原則(v2 第 5 節):
- LLM 可呼叫的工具全部唯讀。沒有任何工具可以控制硬體。
- 數值計算由程式完成。LLM 只負責選擇工具、整理結果與解釋。
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ToolSpec:
    name: str
    # 給 LLM 看的說明。LLM 依這段文字決定要不要呼叫
    description: str
    # 參數格式(JSON Schema)。各模型實作負責轉成自己的格式
    parameters: dict[str, Any]
    # 收參數、回傳可以轉成 JSON 的結果
    func: Callable[[dict[str, Any]], dict[str, Any]]


class ToolError(Exception):
    """工具無法執行，例如工具名稱不存在、參數錯誤、查無資料。

    協調器把錯誤訊息當成工具結果回給 LLM,讓 LLM 自己修正或說明。
    """
