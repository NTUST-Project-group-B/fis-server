"""Ollama 模型實作的測試。用 respx 攔截 HTTP,不連 Ollama。

回應格式照 Ollama 0.40.18 的實際回應(2026-11-25)。
"""

import asyncio
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import respx

from app.llm_orchestrator.loop import LoopLimits, run_agent
from app.llm_orchestrator.models import AssistantMessage, ModelError, ToolCall, ToolResultMessage, UserMessage
from app.llm_orchestrator.ollama import DEFAULT_BASE_URL, OllamaModel, build_request, parse_response
from app.llm_tools.fake_data import DEVICE_ID, FakeTankDataSource, make_snapshot
from app.llm_tools.registry import build_registry
from experiments.agent_min.run_eval import OLLAMA_LIMITS, build_model, file_safe

NOW = datetime(2026, 11, 25, 14, 0, tzinfo=timezone(timedelta(hours=8)))
MODEL_ID = "qwen-test:4b"
URL = f"{DEFAULT_BASE_URL}/api/chat"


def registry():
    return build_registry(FakeTankDataSource(make_snapshot("normal", NOW)), DEVICE_ID, clock=lambda: NOW)


def text_response(text: str, **extra) -> dict:
    return {
        "model": MODEL_ID,
        "message": {"role": "assistant", "content": text},
        "done": True,
        "done_reason": "stop",
        **extra,
    }


def call_response(call_id: str | None = "call_abc", text: str = "") -> dict:
    tc = {"function": {"index": 0, "name": "get_tank_status", "arguments": {}}}
    if call_id:
        tc["id"] = call_id
    return {
        "model": MODEL_ID,
        "message": {"role": "assistant", "content": text, "tool_calls": [tc]},
        "done": True,
        "done_reason": "stop",
    }


def chat(model: OllamaModel, messages=None):
    return asyncio.run(model.chat("系統指示", messages or [UserMessage("水溫?")], registry().specs()))


# ---- 送出的格式 ----

def test_request_format():
    body = build_request(MODEL_ID, "系統指示", [UserMessage("水溫?")], registry().specs())
    assert body["model"] == MODEL_ID
    assert body["stream"] is False
    assert body["think"] is False  # 預設關閉思考模式
    assert body["messages"] == [
        {"role": "system", "content": "系統指示"},
        {"role": "user", "content": "水溫?"},
    ]
    tool = body["tools"][0]
    assert tool["type"] == "function"
    assert tool["function"]["name"] == "get_tank_status"
    assert tool["function"]["parameters"]["type"] == "object"
    assert "options" not in body  # 預設用模型自己的參數


def test_think_none_not_sent():
    assert "think" not in build_request(MODEL_ID, "", [], [], think=None)


def test_assistant_and_tool_messages():
    body = build_request(MODEL_ID, "", [
        UserMessage("水溫?"),
        AssistantMessage("查詢中", tool_calls=(ToolCall("call_1", "a", '{"x": 1}'), ToolCall("local-1", "b"))),
        ToolResultMessage("call_1", "a", {"溫度": 25.0}),
        ToolResultMessage("local-1", "b", "查無資料", is_error=True),
    ], [])
    _, assistant, ok, err = body["messages"]
    assert assistant == {
        "role": "assistant",
        "content": "查詢中",
        "tool_calls": [
            {"function": {"name": "a", "arguments": {"x": 1}}, "id": "call_1"},  # JSON 字串轉成物件
            {"function": {"name": "b", "arguments": {}}},  # 本地產生的 id 不送
        ],
    }
    assert ok == {"role": "tool", "content": '{"溫度": 25.0}', "tool_name": "a"}  # 中文不轉成 \u 編碼
    assert json.loads(err["content"]) == {"error": "查無資料"}


# ---- 收到的格式 ----

def test_parse_tool_call():
    reply = parse_response(call_response(call_id="call_abc", text="正在查詢"))
    assert reply.wants_tools
    assert reply.tool_calls[0] == ToolCall("call_abc", "get_tank_status", {})


def test_parse_tool_call_without_id():
    assert parse_response(call_response(call_id=None)).tool_calls[0].id.startswith("local-")


def test_parse_text_tokens_and_stats():
    reply = parse_response(text_response(
        "水溫 25°C",
        prompt_eval_count=337, eval_count=16,
        load_duration=15_000_000, eval_duration=2_000_000_000, prompt_eval_duration=1_000_000_000,
    ))
    assert reply.text == "水溫 25°C"
    assert (reply.input_tokens, reply.output_tokens) == (337, 16)
    assert reply.raw["stats"]["load_ms"] == 15
    assert reply.raw["stats"]["output_tokens_per_s"] == 8.0


def test_thinking_not_in_answer():
    data = text_response("回答")
    data["message"]["thinking"] = "思考內容"
    assert parse_response(data).text == "回答"


def test_empty_reply_cut_by_length():
    data = text_response("")
    data["done_reason"] = "length"
    with pytest.raises(ModelError, match="length"):
        parse_response(data)


def test_error_in_body():
    with pytest.raises(ModelError, match="記憶體不足"):
        parse_response({"error": "記憶體不足"})


# ---- HTTP ----

@respx.mock
def test_model_not_found():
    respx.post(URL).mock(return_value=httpx.Response(404, json={"error": "model 'x' not found"}))
    with pytest.raises(ModelError, match="404.*not found"):
        chat(OllamaModel(MODEL_ID))


@respx.mock
def test_ollama_not_running():
    respx.post(URL).mock(side_effect=httpx.ConnectError("連不上"))
    with pytest.raises(ModelError, match="Ollama 可能沒有啟動"):
        chat(OllamaModel(MODEL_ID))


@respx.mock
def test_load_sends_same_options():
    route = respx.post(URL).mock(return_value=httpx.Response(200, json=text_response("好")))
    model = OllamaModel(MODEL_ID, options={"num_gpu": 31})
    asyncio.run(model.load())
    asyncio.run(model.chat("", [UserMessage("水溫?")], []))
    load_body, chat_body = (json.loads(c.request.content) for c in route.calls)
    assert load_body["messages"] == []
    # 兩次的參數一樣。理由:num_gpu 不同時,Ollama 會重新載入模型
    assert load_body["options"] == chat_body["options"] == {"num_gpu": 31}


@respx.mock
def test_run_agent_with_ollama():
    route = respx.post(URL).mock(side_effect=[
        httpx.Response(200, json=call_response(call_id="call_abc", text="正在查詢")),
        httpx.Response(200, json=text_response("水溫 25.0°C,目前沒有警報。", prompt_eval_count=300, eval_count=12)),
    ])
    result = asyncio.run(run_agent(
        "魚缸正常嗎?", OllamaModel(MODEL_ID), registry(), limits=LoopLimits(call_timeout_s=5, total_timeout_s=10)
    ))

    assert not result.used_fallback
    assert result.answer == "水溫 25.0°C,目前沒有警報。"
    assert result.model == MODEL_ID
    assert result.wait_ms == 0  # 本機服務沒有請求間隔

    second = json.loads(route.calls[1].request.content)
    tool_msg = second["messages"][-1]
    assert tool_msg["role"] == "tool"
    assert tool_msg["tool_name"] == "get_tank_status"
    assert json.loads(tool_msg["content"])["readings"]["temperature_c"] == 25.0


# ---- 實驗腳本 ----

def test_build_ollama_model(monkeypatch):
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "https://example.invalid/webhook")
    model, limits = build_model("ollama", "gemma4:e4b", num_gpu=35)
    assert isinstance(model, OllamaModel)
    assert model.name == "gemma4:e4b"
    assert model.options == {"num_gpu": 35}
    assert limits == OLLAMA_LIMITS
    assert (limits.call_timeout_s, limits.total_timeout_s) == (120.0, 300.0)


def test_file_safe_model_name():
    assert file_safe("qwen3.5:4b") == "qwen3.5-4b"
    assert file_safe("gemini-3.5-flash-lite") == "gemini-3.5-flash-lite"
