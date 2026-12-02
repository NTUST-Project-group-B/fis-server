"""讀取 .env 設定。"""

from functools import lru_cache

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8")

    # 必填。沒設定時，第一次送通知就會報錯並指出缺哪個欄位。
    # 用 SecretStr,印出設定時只會顯示 **********,URL 不會出現在 log。
    discord_webhook_url: SecretStr

    # 裝置金鑰。ESP32 上傳時放在 X-Device-Key header。
    # 沒設定或是空字串時，裝置 API 拒收所有上傳(回 500)
    device_key: SecretStr | None = None

    # Gemini API(最小 Agent 實驗用)。沒設定時，只有用到 Gemini 才會報錯
    gemini_api_key: SecretStr | None = None
    # API 用的模型 ID。換模型時，在 .env 設 GEMINI_MODEL
    gemini_model: str = "gemini-3.5-flash-lite"
    # 兩次請求的最短間隔(秒)。免費方案的 3.5 Flash-Lite 每分鐘 15 次，所以是 4 秒
    gemini_min_interval_s: float = 4.0

    # Ollama(最小 Agent 實驗用)。服務只聽本機，不用金鑰
    ollama_base_url: str = "http://127.0.0.1:11434"
    # 換模型時，在 .env 設 OLLAMA_MODEL
    ollama_model: str = "qwen3.5:4b"
    # 放上顯卡的層數。None 表示由 Ollama 自動決定。
    # 自動決定的層數偏少。4 GB 顯卡實測(2026-11-25):qwen3.5:4b 可以放 31 層,gemma4:e4b 可以放 35 層
    ollama_num_gpu: int | None = None


@lru_cache
def get_settings() -> Settings:
    return Settings()
