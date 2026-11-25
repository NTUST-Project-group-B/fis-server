"""工具清單:LLM 能呼叫哪些工具，全部列在 `build_registry()`。

新增工具前，先確認它是唯讀的(v2 第 5 節)。
`tests/test_llm_tools.py` 會檢查清單內容。新增工具時要一起改測試，避免不小心多開放工具。

`call()` 先檢查工具名稱和參數，再執行工具。
檢查不通過時丟出 `ToolError`。協調器把錯誤訊息回給 LLM(規劃稿第 3.4 節第 3～4 步)。
"""

import json
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from typing import Any

from app.llm_tools.base import ToolError, ToolSpec
from app.llm_tools.data_source import TankDataSource
from app.llm_tools.tank_status import make_tank_status_tool


class ToolRegistry:
    def __init__(self, tools: list[ToolSpec]):
        names = [t.name for t in tools]
        if len(names) != len(set(names)):
            raise ValueError(f"工具名稱重複:{names}")
        self._tools = {t.name: t for t in tools}

    def specs(self) -> list[ToolSpec]:
        return list(self._tools.values())

    def names(self) -> set[str]:
        return set(self._tools)

    def call(self, name: str, raw_args: Mapping[str, Any] | str | None) -> dict[str, Any]:
        tool = self._tools.get(name)
        if tool is None:
            raise ToolError(f"沒有工具 {name}。可用的工具:{', '.join(sorted(self._tools))}")
        args = _parse_args(raw_args)
        _check_args(tool, args)
        return tool.func(args)


def _parse_args(raw: Mapping[str, Any] | str | None) -> dict[str, Any]:
    """各家模型給參數的方式不同：有的給物件，有的給 JSON 字串，沒有參數時可能給 None 或空字串。"""
    if raw is None or raw == "":
        return {}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError as e:
            raise ToolError(f"參數不是合法的 JSON:{e.msg}") from None
    if not isinstance(raw, Mapping):
        raise ToolError("參數必須是 JSON 物件")
    return dict(raw)


def _check_args(tool: ToolSpec, args: dict[str, Any]) -> None:
    """只檢查參數名稱：不能有多的，必填的不能少。

    還沒檢查參數型別。理由：目前唯一的工具沒有參數。加帶參數的工具時再補。
    """
    props = tool.parameters.get("properties", {})
    unknown = sorted(set(args) - set(props))
    if unknown:
        raise ToolError(f"{tool.name} 沒有這些參數:{', '.join(unknown)}")
    missing = sorted(set(tool.parameters.get("required", [])) - set(args))
    if missing:
        raise ToolError(f"{tool.name} 缺少必填參數:{', '.join(missing)}")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def build_registry(
    source: TankDataSource, device_id: str, clock: Callable[[], datetime] = _utc_now
) -> ToolRegistry:
    """建立 LLM 可以呼叫的工具清單。目前只有 1 個工具。"""
    return ToolRegistry([make_tank_status_tool(source, device_id, clock)])
