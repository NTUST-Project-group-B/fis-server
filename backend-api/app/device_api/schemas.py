"""裝置 API 的格式(假版本)。

格式未凍結(第 2 個月底前兩人共同凍結)。
"""

from pydantic import BaseModel, ConfigDict, Field


class ReadingIn(BaseModel):
    # 欄位名稱拼錯時回 422。不擋的話，拼錯的欄位會被忽略，當成沒送
    model_config = ConfigDict(extra="forbid")

    device_id: str = Field(min_length=1, examples=["tank-01"])
    temperature_c: float = Field(examples=[30.5])
    ph: float | None = Field(default=None, examples=[7.2])
    tds_ppm: float | None = Field(default=None, examples=[250])


class AlertOut(BaseModel):
    rule_id: str
    severity: str
    title: str


class ReadingResult(BaseModel):
    alerts: list[AlertOut]
    notify_errors: list[str]
