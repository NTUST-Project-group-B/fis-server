"""Gemini API 的模型實作(generateContent,REST)。

用現有的 httpx 直接呼叫，不加 SDK。理由：少一個依賴，送出和收到的格式都看得到。
格式依 Gemini API 參考文件(2026-11-25 查詢)。文件沒寫明的地方，註解標「推估」。

各家 API 的格式差異都在這個檔案處理。協調器只看 ModelReply。
"""

import asyncio
import json
import logging
import ssl
import time
from collections.abc import Awaitable, Callable
from dataclasses import replace
from functools import cache
from typing import Any

import certifi
import httpx

from app.llm_orchestrator.models import (
    AssistantMessage,
    Message,
    ModelError,
    ModelReply,
    RateLimitError,
    ToolCall,
    ToolResultMessage,
    UserMessage,
)
from app.llm_tools.base import ToolSpec

log = logging.getLogger(__name__)

BASE_URL = "https://generativelanguage.googleapis.com/v1beta"

# Gemini 沒給工具呼叫 id 時，由這裡產生 id。送回工具結果時不帶這種 id
_LOCAL_ID_PREFIX = "local-"
# 這些狀態碼等一下再重試，可能會成功
_RETRY_STATUS = {408, 429, 500, 502, 503, 504}


@cache
def _ssl_context() -> ssl.SSLContext:
    """SSL 設定只建立一次。

    理由：每次建立 httpx 連線都重新載入憑證，本機實測約 0.5 秒，會讓耗時紀錄失真。
    """
    return ssl.create_default_context(cafile=certifi.where())


class GeminiModel:
    def __init__(
        self,
        api_key: str,
        model: str,
        *,
        min_interval_s: float = 0.0,
        max_retries: int = 2,
        max_retry_wait_s: float = 10.0,
        http_timeout_s: float = 120.0,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.name = model  # API 用的模型 ID,例如 gemini-3.5-flash-lite
        self._api_key = api_key
        # 兩次請求的最短間隔。理由：免費方案每分鐘有請求上限
        self._min_interval_s = min_interval_s
        self._max_retries = max_retries
        # 服務要求等更久時，不等，直接丟 RateLimitError。理由：協調器的單次逾時會先到
        self._max_retry_wait_s = max_retry_wait_s
        self._http_timeout_s = http_timeout_s
        self._sleep = sleep
        self._clock = clock
        self._last_request_at: float | None = None
        self._waited_s = 0.0

    async def chat(self, system: str, messages: list[Message], tools: list[ToolSpec]) -> ModelReply:
        self._waited_s = 0.0
        data = await self._post(build_request(system, messages, tools))
        return replace(parse_response(data), wait_ms=int(self._waited_s * 1000))

    async def _wait(self, seconds: float) -> None:
        """為了遵守請求上限而等待。等待的時間另外記錄，比較速度時扣掉。"""
        self._waited_s += seconds
        await self._sleep(seconds)

    async def _post(self, body: dict[str, Any]) -> dict[str, Any]:
        url = f"{BASE_URL}/models/{self.name}:generateContent"
        # 金鑰放在 header,不放在網址。理由：網址可能出現在 log 裡
        headers = {"x-goog-api-key": self._api_key}
        async with httpx.AsyncClient(timeout=self._http_timeout_s, verify=_ssl_context()) as client:
            for attempt in range(self._max_retries + 1):
                await self._pace()
                try:
                    resp = await client.post(url, json=body, headers=headers)
                except httpx.RequestError as e:
                    raise ModelError(f"連線失敗:{type(e).__name__}") from None

                if resp.is_success:
                    try:
                        return resp.json()
                    except ValueError:
                        raise ModelError("Gemini 回應不是 JSON") from None

                message = f"Gemini 回應 {resp.status_code}:{_error_message(resp)}"
                if resp.status_code not in _RETRY_STATUS:
                    raise ModelError(message)

                suggested = _retry_delay_s(resp)
                wait = suggested if suggested is not None else float(2**attempt)
                if attempt == self._max_retries or wait > self._max_retry_wait_s:
                    if resp.status_code == 429:
                        raise RateLimitError(message, retry_after_s=suggested)
                    raise ModelError(message)
                log.warning("%s。%.1f 秒後重試", message, wait)
                await self._wait(wait)
        raise AssertionError("不會執行到這裡")

    async def _pace(self) -> None:
        if self._last_request_at is not None:
            wait = self._last_request_at + self._min_interval_s - self._clock()
            if wait > 0:
                await self._wait(wait)
        self._last_request_at = self._clock()


# ---- 送出：協調器的訊息 → Gemini 格式 ----

def build_request(system: str, messages: list[Message], tools: list[ToolSpec]) -> dict[str, Any]:
    body: dict[str, Any] = {"contents": _contents(messages)}
    if system:
        body["systemInstruction"] = {"parts": [{"text": system}]}
    if tools:
        body["tools"] = [{"functionDeclarations": [_declaration(t) for t in tools]}]
    return body


def _declaration(tool: ToolSpec) -> dict[str, Any]:
    decl: dict[str, Any] = {"name": tool.name, "description": tool.description}
    # 沒有參數的工具不放參數格式。推估：文件沒寫空的 properties 能不能用
    if tool.parameters.get("properties"):
        decl["parametersJsonSchema"] = tool.parameters
    return decl


def _contents(messages: list[Message]) -> list[dict[str, Any]]:
    contents: list[dict[str, Any]] = []
    for msg in messages:
        if isinstance(msg, UserMessage):
            contents.append({"role": "user", "parts": [{"text": msg.text}]})
        elif isinstance(msg, AssistantMessage):
            contents.append(_model_content(msg))
        elif isinstance(msg, ToolResultMessage):
            part = {"functionResponse": _function_response(msg)}
            prev = contents[-1] if contents else None
            # 同一輪的多個工具結果，放在同一則訊息裡
            if prev and prev["role"] == "user" and all("functionResponse" in p for p in prev["parts"]):
                prev["parts"].append(part)
            else:
                # 角色用 user。推估：文件有一處寫 function,但 Content.role 只列 user 和 model
                contents.append({"role": "user", "parts": [part]})
        else:
            raise TypeError(f"不認得的訊息型別:{type(msg).__name__}")
    return contents


def _model_content(msg: AssistantMessage) -> dict[str, Any]:
    raw = msg.raw.get("gemini") if isinstance(msg.raw, dict) else None
    if raw is not None:
        # 上一輪的回應原樣送回。理由：裡面可能有思考簽章(thoughtSignature),少了會出錯
        return {**raw, "role": "model"}

    # 不是 Gemini 產生的訊息(例如測試)才自己組
    parts: list[dict[str, Any]] = []
    if msg.text:
        parts.append({"text": msg.text})
    for call in msg.tool_calls:
        fc: dict[str, Any] = {"name": call.name, "args": _args_dict(call.arguments)}
        if not call.id.startswith(_LOCAL_ID_PREFIX):
            fc["id"] = call.id
        parts.append({"functionCall": fc})
    return {"role": "model", "parts": parts}


def _function_response(msg: ToolResultMessage) -> dict[str, Any]:
    # 文件：response 的鍵可以自己取，失敗時可以用 error
    response = {"error": msg.content} if msg.is_error else {"result": msg.content}
    fr: dict[str, Any] = {"name": msg.name, "response": response}
    if not msg.call_id.startswith(_LOCAL_ID_PREFIX):
        fr["id"] = msg.call_id
    return fr


def _args_dict(arguments: dict[str, Any] | str | None) -> dict[str, Any]:
    if isinstance(arguments, dict):
        return arguments
    if isinstance(arguments, str) and arguments:
        try:
            parsed = json.loads(arguments)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


# ---- 收到:Gemini 格式 → ModelReply ----

def parse_response(data: dict[str, Any]) -> ModelReply:
    candidates = data.get("candidates") or []
    if not candidates:
        reason = (data.get("promptFeedback") or {}).get("blockReason", "沒有 candidates")
        raise ModelError(f"Gemini 沒有回應內容:{reason}")

    candidate = candidates[0]
    content = candidate.get("content") or {}
    parts = content.get("parts") or []
    finish = candidate.get("finishReason", "")

    # 思考內容(thought 為 true)不算回答
    text = "".join(p["text"] for p in parts if "text" in p and not p.get("thought"))
    calls = [
        ToolCall(
            id=p["functionCall"].get("id") or f"{_LOCAL_ID_PREFIX}{i}",
            name=p["functionCall"].get("name", ""),
            arguments=p["functionCall"].get("args"),
        )
        for i, p in enumerate(parts)
        if "functionCall" in p
    ]
    if not text and not calls and finish not in ("", "STOP"):
        # 例如 MALFORMED_FUNCTION_CALL:模型要呼叫工具，但格式錯誤
        raise ModelError(f"Gemini 停止原因:{finish}")

    usage = data.get("usageMetadata") or {}
    out, thoughts = usage.get("candidatesTokenCount"), usage.get("thoughtsTokenCount")
    # 輸出 token 包含思考 token。推估：計費時兩者都算輸出
    tokens_out = None if out is None and thoughts is None else (out or 0) + (thoughts or 0)

    return ModelReply(
        text=text,
        tool_calls=tuple(calls),
        input_tokens=usage.get("promptTokenCount"),
        output_tokens=tokens_out,
        raw={"gemini": content, "finish_reason": finish, "model_version": data.get("modelVersion")},
    )


# ---- 錯誤訊息 ----

def _error_message(resp: httpx.Response) -> str:
    try:
        return str(resp.json()["error"]["message"])[:300]
    except (ValueError, KeyError, TypeError):
        return resp.text[:300]


def _retry_delay_s(resp: httpx.Response) -> float | None:
    """讀取服務建議的等待秒數。

    推估：錯誤內容採 Google API 常見格式,details 裡有 RetryInfo.retryDelay(例如 "37s")。
    本次查的文件沒寫這一點。讀不到時回傳 None。
    """
    try:
        details = resp.json()["error"].get("details", [])
    except (ValueError, KeyError, TypeError, AttributeError):
        details = []
    for d in details if isinstance(details, list) else []:
        if isinstance(d, dict) and str(d.get("@type", "")).endswith("RetryInfo"):
            try:
                return float(str(d.get("retryDelay", "")).rstrip("s"))
            except ValueError:
                return None
    header = resp.headers.get("retry-after")
    if header:
        try:
            return float(header)
        except ValueError:
            return None
    return None
