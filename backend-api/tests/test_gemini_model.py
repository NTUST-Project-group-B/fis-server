"""Gemini 模型實作的測試。用 respx 攔截 HTTP,不連網路、不用金鑰。"""

import asyncio
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import respx

from app.llm_orchestrator.gemini import BASE_URL, GeminiModel, build_request, parse_response
from app.llm_orchestrator.loop import LoopLimits, run_agent
from app.llm_orchestrator.models import (
    AssistantMessage,
    ModelError,
    RateLimitError,
    ToolCall,
    ToolResultMessage,
    UserMessage,
)
from app.llm_tools.base import ToolSpec
from app.llm_tools.fake_data import DEVICE_ID, FakeTankDataSource, make_snapshot
from app.llm_tools.registry import build_registry

NOW = datetime(2026, 11, 25, 14, 0, tzinfo=timezone(timedelta(hours=8)))
MODEL_ID = "gemini-test"
URL = f"{BASE_URL}/models/{MODEL_ID}:generateContent"
KEY = "test-key"


def registry():
    return build_registry(FakeTankDataSource(make_snapshot("normal", NOW)), DEVICE_ID, clock=lambda: NOW)


def text_response(text: str, **usage) -> dict:
    return {
        "candidates": [{"content": {"role": "model", "parts": [{"text": text}]}, "finishReason": "STOP"}],
        "usageMetadata": usage,
    }


def call_response(name: str = "get_tank_status", call_id: str | None = None, signature: str | None = None) -> dict:
    fc = {"name": name, "args": {}}
    if call_id:
        fc["id"] = call_id
    part = {"functionCall": fc}
    if signature:
        part["thoughtSignature"] = signature
    return {"candidates": [{"content": {"role": "model", "parts": [part]}, "finishReason": "STOP"}]}


def error_response(status: int, message: str = "錯誤", retry_delay: str | None = None) -> httpx.Response:
    error = {"code": status, "message": message, "status": "RESOURCE_EXHAUSTED"}
    if retry_delay:
        error["details"] = [{"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": retry_delay}]
    return httpx.Response(status, json={"error": error})


class FakeClock:
    """假時鐘。sleep 不真的等待，只記錄秒數並把時間往後推。"""

    def __init__(self):
        self.now = 0.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def make_model(clock: FakeClock | None = None, **kwargs) -> GeminiModel:
    clock = clock or FakeClock()
    return GeminiModel(KEY, MODEL_ID, sleep=clock.sleep, clock=clock, **kwargs)


def chat(model: GeminiModel, messages=None) -> object:
    return asyncio.run(model.chat("系統指示", messages or [UserMessage("水溫?")], registry().specs()))


# ---- 送出的格式 ----

def test_request_format():
    body = build_request("系統指示", [UserMessage("水溫?")], registry().specs())
    assert body["systemInstruction"] == {"parts": [{"text": "系統指示"}]}
    assert body["contents"] == [{"role": "user", "parts": [{"text": "水溫?"}]}]
    decl = body["tools"][0]["functionDeclarations"][0]
    assert decl["name"] == "get_tank_status"
    assert "parametersJsonSchema" not in decl  # 沒有參數的工具不放參數格式


def test_tool_with_params_uses_json_schema():
    schema = {"type": "object", "properties": {"hours": {"type": "integer"}}, "required": ["hours"]}
    spec = ToolSpec("get_dummy", "測試用", schema, lambda a: a)
    decl = build_request("", [], [spec])["tools"][0]["functionDeclarations"][0]
    assert decl["parametersJsonSchema"] == schema


def test_model_turn_echoed_unchanged():
    # 思考簽章要原樣送回
    reply = parse_response(call_response(signature="簽章-abc"))
    body = build_request("", [UserMessage("水溫?"), AssistantMessage.from_reply(reply)], [])
    assert body["contents"][1] == {
        "role": "model",
        "parts": [{"functionCall": {"name": "get_tank_status", "args": {}}, "thoughtSignature": "簽章-abc"}],
    }


def test_tool_results_merged_into_one_turn():
    body = build_request("", [
        UserMessage("水溫?"),
        AssistantMessage("", tool_calls=(ToolCall("local-0", "a"), ToolCall("gem-1", "b"))),
        ToolResultMessage("local-0", "a", {"x": 1}),
        ToolResultMessage("gem-1", "b", "查無資料", is_error=True),
    ], [])
    assert len(body["contents"]) == 3
    last = body["contents"][2]
    assert last["role"] == "user"
    assert last["parts"] == [
        {"functionResponse": {"name": "a", "response": {"result": {"x": 1}}}},  # 本地產生的 id 不送
        {"functionResponse": {"name": "b", "response": {"error": "查無資料"}, "id": "gem-1"}},
    ]


# ---- 收到的格式 ----

def test_parse_text_and_tokens():
    reply = parse_response(text_response("水溫 25°C", promptTokenCount=100, candidatesTokenCount=20, thoughtsTokenCount=5))
    assert reply.text == "水溫 25°C"
    assert not reply.wants_tools
    assert (reply.input_tokens, reply.output_tokens) == (100, 25)  # 輸出含思考 token


def test_parse_function_call_ids():
    assert parse_response(call_response(call_id="gem-1")).tool_calls[0].id == "gem-1"
    assert parse_response(call_response()).tool_calls[0].id.startswith("local-")


def test_thought_text_not_in_answer():
    data = text_response("")
    data["candidates"][0]["content"]["parts"] = [{"text": "思考中", "thought": True}, {"text": "答案"}]
    assert parse_response(data).text == "答案"


def test_blocked_prompt():
    with pytest.raises(ModelError, match="SAFETY"):
        parse_response({"promptFeedback": {"blockReason": "SAFETY"}})


def test_malformed_function_call():
    data = {"candidates": [{"content": {}, "finishReason": "MALFORMED_FUNCTION_CALL"}]}
    with pytest.raises(ModelError, match="MALFORMED_FUNCTION_CALL"):
        parse_response(data)


# ---- HTTP:金鑰、重試、間隔 ----

@respx.mock
def test_key_in_header_not_url():
    route = respx.post(URL).mock(return_value=httpx.Response(200, json=text_response("好")))
    chat(make_model())
    request = route.calls[0].request
    assert request.headers["x-goog-api-key"] == KEY
    assert KEY not in str(request.url)


@respx.mock
def test_retry_after_429():
    clock = FakeClock()
    route = respx.post(URL).mock(side_effect=[error_response(429, retry_delay="2s"), httpx.Response(200, json=text_response("好"))])
    reply = chat(make_model(clock))
    assert reply.text == "好"
    assert route.call_count == 2
    assert clock.sleeps == [2.0]  # 照服務建議的秒數等待
    assert reply.wait_ms == 2000


@respx.mock
def test_429_every_time_raises_rate_limit_error():
    route = respx.post(URL).mock(return_value=error_response(429, retry_delay="1s"))
    with pytest.raises(RateLimitError) as info:
        chat(make_model(max_retries=2))
    assert route.call_count == 3
    assert info.value.retry_after_s == 1.0


@respx.mock
def test_long_retry_delay_not_waited():
    clock = FakeClock()
    route = respx.post(URL).mock(return_value=error_response(429, retry_delay="40s"))
    with pytest.raises(RateLimitError):
        chat(make_model(clock, max_retry_wait_s=10))
    assert route.call_count == 1
    assert clock.sleeps == []


@respx.mock
def test_400_not_retried():
    route = respx.post(URL).mock(return_value=httpx.Response(400, json={"error": {"code": 400, "message": "格式錯誤"}}))
    with pytest.raises(ModelError, match="400.*格式錯誤") as info:
        chat(make_model())
    assert not isinstance(info.value, RateLimitError)
    assert route.call_count == 1


@respx.mock
def test_503_then_success():
    route = respx.post(URL).mock(side_effect=[httpx.Response(503, text="忙碌"), httpx.Response(200, json=text_response("好"))])
    assert chat(make_model()).text == "好"
    assert route.call_count == 2


@respx.mock
def test_network_error():
    respx.post(URL).mock(side_effect=httpx.ConnectError("連不上"))
    with pytest.raises(ModelError, match="連線失敗"):
        chat(make_model())


@respx.mock
def test_min_interval_between_requests():
    clock = FakeClock()
    respx.post(URL).mock(return_value=httpx.Response(200, json=text_response("好")))
    model = make_model(clock, min_interval_s=4.0)
    first = chat(model)
    second = chat(model)
    assert clock.sleeps == [4.0]  # 第 1 次不用等，第 2 次等 4 秒
    assert (first.wait_ms, second.wait_ms) == (0, 4000)  # 等待時間另外回報


# ---- 跟協調器接起來 ----

@respx.mock
def test_run_agent_with_gemini():
    route = respx.post(URL).mock(side_effect=[
        httpx.Response(200, json=call_response(call_id="gem-1", signature="簽章-abc")),
        httpx.Response(200, json=text_response("水溫 25.0°C,目前沒有警報。", promptTokenCount=50, candidatesTokenCount=10)),
    ])
    result = asyncio.run(run_agent("魚缸正常嗎?", make_model(), registry(), limits=LoopLimits(call_timeout_s=5, total_timeout_s=10)))

    assert not result.used_fallback
    assert result.answer == "水溫 25.0°C,目前沒有警報。"
    assert result.model == MODEL_ID

    second = json.loads(route.calls[1].request.content)
    user, model_turn, tool_turn = second["contents"]
    assert model_turn["parts"][0]["thoughtSignature"] == "簽章-abc"
    response = tool_turn["parts"][0]["functionResponse"]
    assert response["id"] == "gem-1"
    assert response["response"]["result"]["readings"]["temperature_c"] == 25.0
