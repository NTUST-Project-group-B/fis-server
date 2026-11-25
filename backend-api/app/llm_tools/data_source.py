"""工具層讀取的資料來源。

SQLite 暫緩，實驗先用 `fake_data.py` 的假資料。
接上 SQLite 後，另寫一個實作 `TankDataSource` 的類別。工具不用改。

欄位名稱和品質旗標的值都是草案，未凍結。
"""

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Protocol


class Quality(StrEnum):
    """讀值的品質旗標(草案)。

    來源：計畫書第六節「資料品質檢查」列的 5 種情況，加上 ok。
    正式版由資料品質檢查模組寫入。工具層只讀取，不修改。
    """

    OK = "ok"
    OFFLINE = "offline"                          # 裝置離線
    STUCK = "stuck"                              # 數值卡死
    OUT_OF_RANGE = "out_of_range"                # 超出物理範圍
    TEMP_MISMATCH = "temp_mismatch"              # 兩支溫度計不一致
    CALIBRATION_OVERDUE = "calibration_overdue"  # pH 校正逾期


@dataclass(frozen=True)
class TankSnapshot:
    """一個魚缸最新一筆讀值和品質旗標。讀值欄位名稱跟裝置 API 的假版本一致。"""

    device_id: str
    measured_at: datetime  # 量測時間，要帶時區
    temperature_c: float
    ph: float | None = None
    tds_ppm: float | None = None
    # 鍵是讀值欄位名稱。沒列到的欄位視為 ok
    quality: dict[str, Quality] = field(default_factory=dict)


class TankDataSource(Protocol):
    """唯讀的資料來源。只有讀取方法，工具拿不到寫入的介面。"""

    def latest(self, device_id: str) -> TankSnapshot | None: ...
