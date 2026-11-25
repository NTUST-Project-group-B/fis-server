"""協調器迴圈的測試。全部用假模型，不連網路。

前 7 個測試對應規劃稿第 8 節「步驟 3 要測的 7 種情況」。
"""

import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

from app.llm_orchestrator.fake_model import FakeModel, call_tool, say
from app.llm_orchestrator.fallback import render_fallback
from app.llm_orchestrator.loop import AgentResult, LoopLimits, run_agent
from app.llm_orchestrator.models import ModelError, ModelReply, RateLimitError, ToolCall, ToolResultMessage
from app.llm_orchestrator.prompts import PROMPT_VERSION, SYSTEM_PROMPT
from app.llm_orchestrator.record import append_jsonl
from app.llm_tools.fake_data import DEVICE_ID, FakeTankDataSource, make_snapshot
from app.llm_tools.registry import ToolRegistry, build_registry
from app.llm_tools.tank_status import get_tank_status

NOW = datetime(2026, 11, 25, 14, 0, tzinfo=timezone(timedelta(hours=8)))
QUESTION = "魚缸現在正常嗎?"
# 測試用的限制：逾時設短，測試才不會等太久
LIMITS = LoopLimits(max_rounds=4, call_timeout_s=1.0, total_timeout_s=5.0)


def registry_for(scenario: str | None = "normal") -> ToolRegistry:
    snapshot = make_snapshot(scenario, NOW) if scenario else None
    return build_registry(FakeTankDataSource(snapshot), DEVICE_ID, clock=lambda: NOW)


def ask(model: FakeModel, *, scenario: str | None = "normal", limits: LoopLimits = LIMITS, recorder=None) -> AgentResult:
    return asyncio.run(run_agent(QUESTION, model, registry_for(scenario), limits=limits, recorder=recorder))


def tool_loop_forever(n: int) -> list[ModelReply]:
    return [call_tool("get_tank_status", call_id=f"call-{i}") for i in range(n)]


# ---- 規劃稿第 8 節的 7 種情況 ----

def test_1_tool_then_answer():
    model = FakeModel([call_tool("get_tank_status"), say("水溫 25.0°C,目前沒有警報。")])
    r = ask(model)

    assert not r.used_fallback
    assert r.answer == "水溫 25.0°C,目前沒有警報。"
    assert r.rounds == 2
    assert [(c.name, c.is_error) for c in r.tool_calls] == [("get_tank_status", False)]

    # 第 1 輪：送出系統指示、問題、工具清單
    assert model.calls[0].system == SYSTEM_PROMPT
    assert [t.name for t in model.calls[0].tools] == ["get_tank_status"]
    # 第 2 輪：最後一則訊息是工具結果
    last = model.calls[1].messages[-1]
    assert isinstance(last, ToolResultMessage)
    assert last.call_id == "call-1"
    assert last.content["readings"]["temperature_c"] == 25.0


def test_2_answer_without_tool():
    r = ask(FakeModel([say("你好，有什麼可以幫忙?")]))
    assert not r.used_fallback
    assert r.rounds == 1
    assert r.tool_calls == []


def test_3_too_many_rounds_falls_back():
    model = FakeModel(tool_loop_forever(10))
    r = ask(model)

    assert r.fallback_reason == "max_rounds"
    assert r.rounds == 4
    assert len(model.calls) == 4
    assert len(r.tool_calls) == 3  # 第 4 輪的工具呼叫不執行
    assert "超過輪數上限" in r.answer
    assert "水溫:25.0 °C" in r.answer  # 模板文字附原始數據


def test_4_slow_model_times_out():
    model = FakeModel([say("太慢了")], delay_s=1.0)
    r = ask(model, limits=LoopLimits(call_timeout_s=0.05, total_timeout_s=5.0))
    assert r.fallback_reason == "call_timeout"
    assert "回應逾時" in r.answer


def test_5_unknown_tool_error_goes_back_to_model():
    model = FakeModel([call_tool("set_heater", {"on": False}), say("我不能控制加熱棒。")])
    r = ask(model)

    assert not r.used_fallback
    assert r.tool_calls[0].is_error
    error = model.calls[1].messages[-1]
    assert isinstance(error, ToolResultMessage)
    assert error.is_error
    assert "沒有工具 set_heater" in error.content


def test_6_bad_json_args_error_goes_back_to_model():
    model = FakeModel([call_tool("get_tank_status", "{not json"), say("查詢失敗，請稍後再試。")])
    r = ask(model)

    assert not r.used_fallback
    assert r.tool_calls[0].is_error
    assert "JSON" in r.tool_calls[0].result


def test_7_model_api_error_falls_back():
    r = ask(FakeModel([ModelError("HTTP 500")]))
    assert r.fallback_reason == "model_error"
    assert r.fallback_detail == "HTTP 500"
    assert "模型呼叫失敗" in r.answer


# ---- 其他失敗情況 ----

def test_total_timeout():
    # 每次回應 0.1 秒。第 2 輪結束時超過整體逾時 0.15 秒
    model = FakeModel(tool_loop_forever(4), delay_s=0.1)
    r = ask(model, limits=LoopLimits(call_timeout_s=1.0, total_timeout_s=0.15))
    assert r.fallback_reason == "total_timeout"


def test_empty_answer_falls_back():
    r = ask(FakeModel([say("")]))
    assert r.fallback_reason == "empty_answer"


def test_rate_limit_is_not_counted_as_model_error():
    r = ask(FakeModel([RateLimitError("Gemini 回應 429")]))
    assert r.fallback_reason == "rate_limited"
    assert "請求次數已達上限" in r.answer


def test_unexpected_error_falls_back():
    r = ask(FakeModel([RuntimeError("bug")]))
    assert r.fallback_reason == "unexpected_error"
    assert "RuntimeError" in r.fallback_detail


def test_fallback_without_data():
    r = ask(FakeModel([ModelError("HTTP 500")]), scenario=None)
    assert "查無本缸的讀值" in r.answer


def test_max_rounds_must_be_positive():
    with pytest.raises(ValueError):
        LoopLimits(max_rounds=0)


# ---- 模板文字 ----

def status(scenario: str) -> dict:
    return get_tank_status(FakeTankDataSource(make_snapshot(scenario, NOW)), DEVICE_ID, NOW)


def test_fallback_normal():
    text = render_fallback("model_error", status("normal"))
    assert "目前沒有觸發警報" in text
    assert "請確認" not in text


def test_fallback_keeps_rules_engine_alert():
    text = render_fallback("model_error", status("temp_high"))
    assert "水溫過高(緊急)" in text
    assert "確認加熱棒是否持續加熱" in text  # 規則引擎的下一步


def test_fallback_marks_untrusted_reading():
    text = render_fallback("model_error", status("ph_stuck"))
    assert "請確認" in text
    assert "pH(數值卡死)" in text


def test_fallback_is_reproducible():
    assert render_fallback("max_rounds", status("offline")) == render_fallback("max_rounds", status("offline"))


# ---- 紀錄 ----

def test_tokens_are_summed():
    model = FakeModel([
        ModelReply(tool_calls=(ToolCall("call-1", "get_tank_status"),), input_tokens=10, output_tokens=2),
        ModelReply(text="正常", input_tokens=20, output_tokens=5),
    ])
    r = ask(model)
    assert (r.tokens_in, r.tokens_out) == (30, 7)


def test_wait_time_is_summed():
    model = FakeModel([
        ModelReply(tool_calls=(ToolCall("call-1", "get_tank_status"),), wait_ms=4000),
        ModelReply(text="正常", wait_ms=4000),
    ])
    assert ask(model).wait_ms == 8000


def test_tokens_none_when_not_reported():
    r = ask(FakeModel([say("你好")]))
    assert (r.tokens_in, r.tokens_out) == (None, None)


def test_recorder_gets_one_json_record():
    records: list[AgentResult] = []
    ask(FakeModel([call_tool("get_tank_status"), say("正常")]), recorder=records.append)

    assert len(records) == 1
    record = records[0].to_record()
    json.dumps(record, ensure_ascii=False)  # 轉得成 JSON
    assert record["model"] == "fake"
    assert record["prompt_version"] == PROMPT_VERSION
    assert record["question"] == QUESTION
    assert record["tool_calls"][0]["name"] == "get_tank_status"


def test_recorder_failure_does_not_break_answer():
    def broken(_result):
        raise OSError("磁碟滿了")

    r = ask(FakeModel([say("你好")]), recorder=broken)
    assert r.answer == "你好"


def test_append_jsonl(tmp_path):
    path = tmp_path / "results" / "run.jsonl"
    append_jsonl(path, {"question": "水溫?"})
    append_jsonl(path, {"question": "pH?"})
    lines = path.read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["question"] for line in lines] == ["水溫?", "pH?"]
