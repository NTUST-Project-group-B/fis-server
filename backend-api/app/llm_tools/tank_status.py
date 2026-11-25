"""工具 `get_tank_status`:查本缸最新讀值、品質旗標和進行中的警報。

名稱沿用 v2 第 5.1 節。v2 的輸出還有開缸天數、是否新缸期。
目前沒有 `tank_profile`,所以先不放。

照 v2 第 5 節的原則:
- 唯讀。只呼叫 `TankDataSource.latest()`。
- 數值計算由程式完成。「距今幾分鐘」在這裡算好，不讓 LLM 自己算時間。
- 警報由規則引擎判斷。這裡只轉交規則引擎的結果,LLM 只負責說明。

假版本跟正式版的差異:
- 進行中的警報：用最新讀值即時呼叫 `evaluate()` 算出。正式版改查資料庫的警報紀錄。
- 規則引擎還不讀品質旗標。讀值不可信時，警報照樣算出。LLM 要依品質旗標說明「請確認」。

輸出格式是草案，未凍結。
"""

from collections.abc import Callable
from datetime import datetime
from typing import Any

from app.llm_tools.base import ToolError, ToolSpec
from app.llm_tools.data_source import Quality, TankDataSource
from app.rules_engine.engine import ReadingInput, evaluate

TOOL_NAME = "get_tank_status"

# 說明裡不用系統內部的名稱(品質旗標、規則引擎)。理由：模型會照抄給使用者(規劃稿 8.7 節)
_DESCRIPTION = (
    "查詢本缸最新一筆讀值(水溫 temperature_c 單位 °C、pH、TDS tds_ppm 單位 ppm)、"
    "量測時間、距今幾分鐘、每個讀值的可信度 quality,以及系統依規則判定的進行中警報 active_alerts。"
    "回答跟本缸目前狀況有關的問題時呼叫。不需要參數。"
    "quality 的意思:ok=正常;offline=裝置離線;stuck=數值卡死;out_of_range=超出物理範圍;"
    "temp_mismatch=兩支溫度計不一致;calibration_overdue=pH 校正逾期。"
    "quality 不是 ok 的讀值可能不可信。"
)

_READING_FIELDS = ("temperature_c", "ph", "tds_ppm")


def get_tank_status(source: TankDataSource, device_id: str, now: datetime) -> dict[str, Any]:
    snap = source.latest(device_id)
    if snap is None:
        raise ToolError(f"查無裝置 {device_id} 的讀值")

    readings = {name: getattr(snap, name) for name in _READING_FIELDS if getattr(snap, name) is not None}
    quality = {name: str(snap.quality.get(name, Quality.OK)) for name in readings}
    alerts = evaluate(ReadingInput(device_id=snap.device_id, temperature_c=snap.temperature_c, ph=snap.ph))

    return {
        "device_id": snap.device_id,
        "measured_at": snap.measured_at.isoformat(timespec="seconds"),
        "age_minutes": int((now - snap.measured_at).total_seconds() // 60),
        "readings": readings,
        "quality": quality,
        "active_alerts": [
            {
                "rule_id": a.rule_id,
                "severity": str(a.severity),
                "title": a.title,
                "interpretation": a.interpretation,
                "next_step": a.next_step,
                "basis": a.basis,
            }
            for a in alerts
        ],
    }


def make_tank_status_tool(source: TankDataSource, device_id: str, clock: Callable[[], datetime]) -> ToolSpec:
    """建立工具。

    device_id 由程式指定，不讓 LLM 傳入。理由:LLM 只能查本缸，不能查別缸。
    clock 回傳現在時間。測試時傳固定時間，結果就能重現。
    """
    return ToolSpec(
        name=TOOL_NAME,
        description=_DESCRIPTION,
        parameters={"type": "object", "properties": {}, "required": []},
        func=lambda _args: get_tank_status(source, device_id, clock()),
    )
