"""
流程照圖 4:接收讀值 → 觸發規則評估 → 規則引擎把警報交給通知模組。

所有路徑都要帶 `X-Device-Key` header。金鑰錯誤時回 401,不寫資料，也不發通知。

和圖 4 的差異(假版本先省略):
- 不寫入 `readings`、`device_status`
- 不觸發資料品質檢查
- 不回應最新設定(目標溫度與上下限)
"""

import logging
import secrets

from fastapi import APIRouter, Depends, Header, HTTPException, Request

from app.config import Settings, get_settings
from app.device_api.schemas import AlertOut, ReadingIn, ReadingResult
from app.notifier.base import Notifier
from app.notifier.discord import DiscordWebhookNotifier
from app.rules_engine.engine import ReadingInput, evaluate_and_notify

logger = logging.getLogger(__name__)


def require_device_key(
    request: Request,
    x_device_key: str | None = Header(default=None),
    settings: Settings = Depends(get_settings),
) -> None:
    # 伺服器沒設定金鑰時，拒收所有上傳。不拒收的話，忘了設定就等於任何人都能送資料
    if settings.device_key is None or not settings.device_key.get_secret_value():
        logger.error("沒有設定 DEVICE_KEY,裝置 API 拒收所有上傳")
        raise HTTPException(status_code=500, detail="伺服器沒有設定裝置金鑰")

    expected = settings.device_key.get_secret_value().encode()
    # 用固定時間的比對。一般的比對遇到第一個不同的字就停，別人可以從回應時間猜出金鑰
    if x_device_key is None or not secrets.compare_digest(x_device_key.encode(), expected):
        # 只記來源 IP,不記收到的金鑰
        client = request.client.host if request.client else "未知"
        logger.warning("裝置金鑰錯誤，來源 %s", client)
        raise HTTPException(status_code=401, detail="裝置金鑰錯誤")


router = APIRouter(
    prefix="/api/v1/device",
    tags=["裝置 API"],
    dependencies=[Depends(require_device_key)],
)


def get_notifier() -> Notifier:
    # 測試時用 app.dependency_overrides 換掉，就不用真的 webhook
    url = get_settings().discord_webhook_url.get_secret_value()
    return DiscordWebhookNotifier(url)


@router.post("/readings", response_model=ReadingResult)
async def upload_reading(body: ReadingIn, notifier: Notifier = Depends(get_notifier)) -> ReadingResult:
    reading = ReadingInput(device_id=body.device_id, temperature_c=body.temperature_c, ph=body.ph)
    alerts, errors = await evaluate_and_notify(reading, notifier)
    return ReadingResult(
        alerts=[AlertOut(rule_id=a.rule_id, severity=a.severity, title=a.title) for a in alerts],
        notify_errors=errors,
    )
