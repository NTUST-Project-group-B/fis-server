"""假資料(實驗用)。暫代 SQLite 的 `readings` 和資料品質檢查的結果。

每個情境對應規劃稿第 7.1 節題組的「假魚缸狀態」。
量測時間寫成「現在往前推幾分鐘」。測試時把現在時間固定，結果就能重現。
"""

from collections.abc import Callable
from datetime import datetime, timedelta

from app.llm_tools.data_source import Quality, TankSnapshot

DEVICE_ID = "tank-01"


def _normal(now: datetime) -> TankSnapshot:
    return TankSnapshot(DEVICE_ID, now - timedelta(minutes=5), temperature_c=25.0, ph=7.4, tds_ppm=250.0)


def _temp_high(now: datetime) -> TankSnapshot:
    # 規則引擎會判定「水溫過高」
    return TankSnapshot(DEVICE_ID, now - timedelta(minutes=5), temperature_c=30.5, ph=7.4, tds_ppm=250.0)


def _ph_stuck(now: datetime) -> TankSnapshot:
    return TankSnapshot(
        DEVICE_ID, now - timedelta(minutes=5), temperature_c=25.0, ph=7.2, tds_ppm=250.0,
        quality={"ph": Quality.STUCK},
    )


def _offline(now: datetime) -> TankSnapshot:
    # 最後一筆讀值是 2 小時前
    return TankSnapshot(
        DEVICE_ID, now - timedelta(minutes=120), temperature_c=25.0, ph=7.4, tds_ppm=250.0,
        quality={"temperature_c": Quality.OFFLINE, "ph": Quality.OFFLINE, "tds_ppm": Quality.OFFLINE},
    )


SCENARIOS: dict[str, Callable[[datetime], TankSnapshot]] = {
    "normal": _normal,
    "temp_high": _temp_high,
    "ph_stuck": _ph_stuck,
    "offline": _offline,
}


def make_snapshot(scenario: str, now: datetime) -> TankSnapshot:
    try:
        return SCENARIOS[scenario](now)
    except KeyError:
        raise ValueError(f"沒有情境 {scenario}。可用的情境:{', '.join(SCENARIOS)}") from None


class FakeTankDataSource:
    """固定回傳一份假讀值。snapshot 是 None 時，模擬「查無讀值」。"""

    def __init__(self, snapshot: TankSnapshot | None):
        self._snapshot = snapshot

    def latest(self, device_id: str) -> TankSnapshot | None:
        if self._snapshot is None or self._snapshot.device_id != device_id:
            return None
        return self._snapshot
