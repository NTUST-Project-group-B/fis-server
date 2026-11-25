"""模板文字:LLM 失敗時改用(v2 圖 6 第 12 步：規則模板文字＋原始數據)。

計畫書：即使 LLM 效果不好，系統仍用規則和模板文字運作。
這裡不呼叫 LLM。內容全部來自工具層和規則引擎，結果可以重現。
"""

import logging
from typing import Any

from app.llm_tools.base import ToolError
from app.llm_tools.registry import ToolRegistry
from app.llm_tools.tank_status import TOOL_NAME

log = logging.getLogger(__name__)

REASON_LABELS = {
    "max_rounds": "超過輪數上限",
    "empty_answer": "模型沒有給出回答",
    "call_timeout": "回應逾時",
    "total_timeout": "回應逾時",
    "rate_limited": "模型服務的請求次數已達上限",
    "model_error": "模型呼叫失敗",
    "unexpected_error": "程式發生錯誤",
}

_READING_LABELS = {"temperature_c": ("水溫", " °C"), "ph": ("pH", ""), "tds_ppm": ("TDS", " ppm")}
_QUALITY_LABELS = {
    "offline": "裝置離線",
    "stuck": "數值卡死",
    "out_of_range": "超出物理範圍",
    "temp_mismatch": "兩支溫度計不一致",
    "calibration_overdue": "pH 校正逾期",
}
_SEVERITY_LABELS = {"info": "資訊", "warning": "警告", "critical": "緊急"}


def fetch_status(registry: ToolRegistry) -> dict[str, Any] | None:
    """由程式直接呼叫工具，不經過 LLM。查不到時回傳 None。"""
    try:
        return registry.call(TOOL_NAME, {})
    except ToolError:
        return None
    except Exception:
        log.exception("模板文字查詢讀值失敗")
        return None


def render_fallback(reason: str, status: dict[str, Any] | None) -> str:
    lines = [f"AI 說明暫時無法使用(原因:{REASON_LABELS.get(reason, reason)})。以下是規則判斷結果和原始數據。", ""]
    if status is None:
        lines.append("查無本缸的讀值。請確認裝置是否連線。")
        return "\n".join(lines)

    alerts = status["active_alerts"]
    if alerts:
        lines.append("警報:")
        for a in alerts:
            severity = _SEVERITY_LABELS.get(a["severity"], a["severity"])
            lines.append(f"- {a['title']}({severity}):{a['interpretation']}下一步:{a['next_step']}")
    else:
        lines.append("警報：目前沒有觸發警報。")

    lines += ["", f"讀值(量測時間 {status['measured_at']},{status['age_minutes']} 分鐘前):"]
    for name, value in status["readings"].items():
        label, unit = _READING_LABELS.get(name, (name, ""))
        lines.append(f"- {label}:{value}{unit}")

    untrusted = [
        f"{_READING_LABELS.get(name, (name, ''))[0]}({_QUALITY_LABELS.get(flag, flag)})"
        for name, flag in status["quality"].items()
        if flag != "ok"
    ]
    if untrusted:
        lines += ["", f"請確認：這些讀值可能不可信:{'、'.join(untrusted)}。"]
    return "\n".join(lines)
