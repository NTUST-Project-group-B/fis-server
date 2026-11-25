"""Ollama 的模型實作(原生 API /api/chat,REST)。

用現有的 httpx 直接呼叫，不加套件。理由：跟 gemini.py 一樣，少一個依賴。
用 Ollama 自己的格式，不用 OpenAI 相容格式。理由：可以關掉思考模式(think)。
格式依 Ollama 0.40.18 實測(2026-11-25)。沒有實測到的地方，註解標「推估」。

本機服務沒有每日額度，所以不做請求間隔和重試。
"""

import json
import time
from typing import Any

import httpx

from app.llm_orchestrator.models import (
    AssistantMessage,
    Message,
    ModelError,
    ModelReply,
    ToolCall,
    ToolResultMessage,
    UserMessage,
)
from app.llm_tools.base import ToolSpec

DEFAULT_BASE_URL = "http://127.0.0.1:11434"

# Ollama 沒給工具呼叫 id 時，由這裡產生 id。送回時不帶這種 id
_LOCAL_ID_PREFIX = "local-"


class OllamaModel:
    def __init__(
        self,
        model: str,
        *,
        base_url: str = DEFAULT_BASE_URL,
        think: bool | None = False,
        keep_alive: str | None = "10m",
        options: dict[str, Any] | None = None,
        http_timeout_s: float = 300.0,
    ):
        self.name = model  # Ollama 的模型名稱，例如 qwen3.5:4b
        self._base_url = base_url.rstrip("/")
        # 思考模式。預設關閉。理由：用 CPU 或小顯卡跑，思考會讓一次回應多花幾十秒。
        # None 表示不送這個欄位，由模型自己決定
        self._think = think
        # 模型留在記憶體的時間。理由：每次重新載入要花幾秒到幾十秒，會讓耗時紀錄失真
        self._keep_alive = keep_alive
        # 模型參數。預設不送，用模型的預設值。理由：Gemini 也用預設值。
        # 例外:num_gpu(放上顯卡的層數)只影響速度，不影響回答
        self._options = dict(options or {})
        self._http_timeout_s = http_timeout_s

    @property
    def options(self) -> dict[str, Any]:
        """送給 Ollama 的模型參數。實驗腳本寫進紀錄。"""
        return dict(self._options)

    async def chat(self, system: str, messages: list[Message], tools: list[ToolSpec]) -> ModelReply:
        body = build_request(
            self.name, system, messages, tools,
            think=self._think, keep_alive=self._keep_alive, options=self._options,
        )
        return parse_response(await self._post("/api/chat", body))

    async def load(self) -> float:
        """先把模型載入記憶體，回傳花費的秒數。

        理由：第 1 題的耗時才不會包含載入時間。
        Ollama 文件：messages 是空的時候，只載入模型。
        """
        t0 = time.perf_counter()
        body: dict[str, Any] = {"model": self.name, "messages": []}
        if self._keep_alive is not None:
            body["keep_alive"] = self._keep_alive
        # 參數要跟提問時一樣。理由:num_gpu 不同時,Ollama 會重新載入模型
        if self._options:
            body["options"] = self._options
        await self._post("/api/chat", body)
        return time.perf_counter() - t0

    async def _post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        url = f"{self._base_url}{path}"
        async with httpx.AsyncClient(timeout=self._http_timeout_s) as client:
            try:
                resp = await client.post(url, json=body)
            except httpx.RequestError as e:
                raise ModelError(f"連線失敗:{type(e).__name__}。Ollama 可能沒有啟動") from None

        if not resp.is_success:
            raise ModelError(f"Ollama 回應 {resp.status_code}:{_error_message(resp)}")
        try:
            data = resp.json()
        except ValueError:
            raise ModelError("Ollama 回應不是 JSON") from None
        if not isinstance(data, dict):
            raise ModelError("Ollama 回應格式不對")
        return data


# ---- 送出：協調器的訊息 → Ollama 格式 ----

def build_request(
    model: str,
    system: str,
    messages: list[Message],
    tools: list[ToolSpec],
    *,
    think: bool | None = False,
    keep_alive: str | None = None,
    options: dict[str, Any] | None = None,
) -> dict[str, Any]:
    msgs: list[dict[str, Any]] = []
    if system:
        msgs.append({"role": "system", "content": system})
    msgs.extend(_message(m) for m in messages)

    # stream 要明確關閉。理由：Ollama 預設是串流，回應會分成很多行
    body: dict[str, Any] = {"model": model, "messages": msgs, "stream": False}
    if tools:
        body["tools"] = [_tool(t) for t in tools]
    if think is not None:
        body["think"] = think
    if keep_alive is not None:
        body["keep_alive"] = keep_alive
    if options:
        body["options"] = options
    return body


def _tool(tool: ToolSpec) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {"name": tool.name, "description": tool.description, "parameters": tool.parameters},
    }


def _message(msg: Message) -> dict[str, Any]:
    if isinstance(msg, UserMessage):
        return {"role": "user", "content": msg.text}
    if isinstance(msg, AssistantMessage):
        out: dict[str, Any] = {"role": "assistant", "content": msg.text}
        if msg.tool_calls:
            out["tool_calls"] = [_tool_call(c) for c in msg.tool_calls]
        return out
    if isinstance(msg, ToolResultMessage):
        # 工具結果要轉成字串。失敗時跟 gemini.py 一樣用 error 鍵
        payload = {"error": msg.content} if msg.is_error else msg.content
        content = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
        return {"role": "tool", "content": content, "tool_name": msg.name}
    raise TypeError(f"不認得的訊息型別:{type(msg).__name__}")


def _tool_call(call: ToolCall) -> dict[str, Any]:
    fn: dict[str, Any] = {"name": call.name, "arguments": _args_dict(call.arguments)}
    out: dict[str, Any] = {"function": fn}
    if not call.id.startswith(_LOCAL_ID_PREFIX):
        out["id"] = call.id
    return out


def _args_dict(arguments: dict[str, Any] | str | None) -> dict[str, Any]:
    # Ollama 的參數要用物件，不能用 JSON 字串
    if isinstance(arguments, dict):
        return arguments
    if isinstance(arguments, str) and arguments:
        try:
            parsed = json.loads(arguments)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


# ---- 收到:Ollama 格式 → ModelReply ----

def parse_response(data: dict[str, Any]) -> ModelReply:
    if "error" in data:
        raise ModelError(f"Ollama 錯誤:{str(data['error'])[:300]}")
    msg = data.get("message")
    if not isinstance(msg, dict):
        raise ModelError("Ollama 回應沒有 message")

    # 思考內容在 thinking 欄位，不算回答
    text = msg.get("content") or ""
    calls = []
    for i, tc in enumerate(msg.get("tool_calls") or []):
        fn = tc.get("function") or {}
        calls.append(ToolCall(
            id=tc.get("id") or f"{_LOCAL_ID_PREFIX}{i}",
            name=fn.get("name", ""),
            arguments=fn.get("arguments"),
        ))

    done_reason = data.get("done_reason", "")
    if not text.strip() and not calls and done_reason not in ("", "stop"):
        # 例如 length:輸出長度用完，還沒寫出回答
        raise ModelError(f"Ollama 停止原因:{done_reason}")

    return ModelReply(
        text=text,
        tool_calls=tuple(calls),
        # 實測:prompt_eval_count 包含快取命中的部分(prompt_eval_cached_count)
        input_tokens=data.get("prompt_eval_count"),
        output_tokens=data.get("eval_count"),
        raw={"done_reason": done_reason, "stats": _stats(data)},
    )


def _stats(data: dict[str, Any]) -> dict[str, Any]:
    """效能數字。Ollama 的時間單位是奈秒，這裡轉成毫秒和每秒 token 數。"""

    def ms(key: str) -> int | None:
        v = data.get(key)
        return int(v / 1_000_000) if isinstance(v, (int, float)) else None

    def rate(count_key: str, dur_key: str) -> float | None:
        count, dur = data.get(count_key), data.get(dur_key)
        if isinstance(count, (int, float)) and isinstance(dur, (int, float)) and dur > 0:
            return round(count / (dur / 1e9), 1)
        return None

    return {
        "load_ms": ms("load_duration"),
        "prompt_tokens_per_s": rate("prompt_eval_count", "prompt_eval_duration"),
        "output_tokens_per_s": rate("eval_count", "eval_duration"),
        "total_ms": ms("total_duration"),
    }


def _error_message(resp: httpx.Response) -> str:
    try:
        return str(resp.json()["error"])[:300]
    except (ValueError, KeyError, TypeError):
        return resp.text[:300]
