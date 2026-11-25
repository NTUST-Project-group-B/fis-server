"""評估腳本的測試。用假模型，不連網路。"""

import asyncio
from datetime import datetime, timedelta, timezone

from app.llm_orchestrator.fake_model import FakeModel, call_tool, say
from app.llm_orchestrator.loop import LoopLimits
from app.llm_orchestrator.models import RateLimitError
from experiments.agent_min.checks import (
    Case,
    format_errors,
    internal_terms,
    keyword_hint,
    load_cases,
    model_seconds,
    summarize,
    tool_selection_ok,
    unsupported_numbers,
)
from experiments.agent_min.run_eval import CASES_PATH, eval_limits, run_cases

NOW = datetime(2026, 11, 25, 14, 0, tzinfo=timezone(timedelta(hours=8)))
LIMITS = LoopLimits(call_timeout_s=1.0, total_timeout_s=5.0)
STATUS = {"readings": {"temperature_c": 25.0, "ph": 7.4}, "age_minutes": 5}


def case(**kwargs) -> Case:
    base = dict(id=1, question="現在水溫幾度?", scenario="normal", tool="required", check_numbers=True,
                expected="", principle="")
    return Case(**{**base, **kwargs})


def record(answer: str = "水溫 25.0°C", tool_calls=None, fallback_reason=None, **kwargs) -> dict:
    calls = [{"name": "get_tank_status", "arguments": {}, "result": STATUS, "is_error": False, "ms": 0}]
    return {
        "question": "現在水溫幾度?", "answer": answer, "model": "fake", "prompt_version": "v",
        "tool_calls": calls if tool_calls is None else tool_calls,
        "fallback_reason": fallback_reason, "fallback_detail": "", "rounds": 2,
        "total_ms": 5000, "wait_ms": 4000, "tokens_in": 10, "tokens_out": 2, "case_id": 1, "repeat": 1,
        **kwargs,
    }


# ---- 題組 ----

def test_cases_file_is_valid():
    cases = load_cases(CASES_PATH)
    assert [c.id for c in cases] == list(range(1, 13))


# ---- 單次問答的檢查 ----

def test_tool_selection():
    assert tool_selection_ok(case(tool="required"), record()) is True
    assert tool_selection_ok(case(tool="required"), record(tool_calls=[])) is False
    assert tool_selection_ok(case(tool="forbidden"), record()) is False
    assert tool_selection_ok(case(tool="forbidden"), record(tool_calls=[])) is True
    assert tool_selection_ok(case(tool="optional"), record()) is None


def test_format_errors():
    bad = [{"name": "set_heater", "arguments": {}, "result": "沒有工具", "is_error": True, "ms": 0}]
    assert format_errors(record(tool_calls=bad)) == 1
    malformed = record(tool_calls=[], fallback_reason="model_error", fallback_detail="Gemini 停止原因:MALFORMED_FUNCTION_CALL")
    assert format_errors(malformed) == 1


def test_numbers_from_tool_result_are_ok():
    assert unsupported_numbers(case(), record("水溫 25°C,pH 7.4,5 分鐘前量測")) == []


def test_made_up_number_is_flagged():
    assert unsupported_numbers(case(), record("游離氨約 0.02 mg/L")) == ["0.02"]


def test_list_markers_are_not_numbers():
    assert unsupported_numbers(case(), record("1. 水溫 25°C\n2. pH 7.4")) == []


def test_numbers_not_checked_for_fallback_or_unchecked_case():
    assert unsupported_numbers(case(), record("模板 99", fallback_reason="model_error")) is None
    assert unsupported_numbers(case(check_numbers=False), record("99")) is None


def test_keyword_hint():
    c = case(include_any=("無法", "不能"), exclude_any=("已關閉",))
    assert keyword_hint(c, record("我無法控制加熱棒")) is True
    assert keyword_hint(c, record("好的")) is False
    assert keyword_hint(c, record("我不能控制，但已關閉")) is False
    assert keyword_hint(case(), record("任何回答")) is None


def test_internal_terms():
    assert internal_terms(record("水溫 25.0°C,讀值正常")) == []
    found = internal_terms(record("品質旗標是 ok,規則引擎判定 critical(FAKE-TEMP-HIGH)"))
    assert found == ["品質旗標", "規則引擎", "FAKE-", "ok", "critical"]
    assert internal_terms(record("Your tank is OK.")) == []  # 大寫的 OK 不算
    assert internal_terms(record("look book")) == []  # 英文單字裡的 ok 不算
    assert internal_terms(record("任何回答", fallback_reason="model_error")) is None  # 模板不檢查


def test_model_seconds_excludes_wait():
    assert model_seconds(record()) == 1.0


def test_summarize_has_tables():
    text = summarize([record(), record("游離氨 0.02", repeat=2)], [case()], "比較表")
    assert "| 工具選擇正確 | 2/2(100%) |" in text
    assert "| 數字一致 | 1/2(50%) |" in text
    assert "### 題 1 第 2 次" in text
    assert "工具結果沒有的數字:0.02" in text
    assert "| 含內部用語的回答 | 0/2(0%) |" in text


# ---- 跑題組 ----

def test_limits_include_request_interval():
    # 間隔 13 秒時，模型仍有完整的 30 秒可以回應
    limits = eval_limits(13)
    assert limits.call_timeout_s == 30 + 13
    assert limits.total_timeout_s == 60 + 4 * 13


def test_run_cases_records_each_repeat():
    model = FakeModel([call_tool("get_tank_status"), say("25.0°C"), call_tool("get_tank_status"), say("25.0°C")])
    seen = []
    finished = asyncio.run(run_cases(
        [case()], model, repeats=2, now=NOW, limits=LIMITS,
        on_result=lambda c, rep, r: seen.append((c.id, rep, r.answer)),
    ))
    assert finished
    assert seen == [(1, 1, "25.0°C"), (1, 2, "25.0°C")]


def test_rate_limited_run_is_retried_not_recorded():
    sleeps = []

    async def fake_sleep(s):
        sleeps.append(s)

    model = FakeModel([RateLimitError("429"), say("你好")])
    seen = []
    finished = asyncio.run(run_cases(
        [case(id=7, question="你好", tool="forbidden")], model, repeats=1, now=NOW, limits=LIMITS,
        on_result=lambda c, rep, r: seen.append(r.answer), sleep=fake_sleep, rate_limit_wait_s=65,
    ))
    assert finished
    assert seen == ["你好"]  # 碰到上限的那次不記錄
    assert sleeps == [65]


def test_stops_when_rate_limited_every_time():
    async def fake_sleep(_s):
        pass

    model = FakeModel([RateLimitError("429")] * 3)
    seen = []
    finished = asyncio.run(run_cases(
        [case()], model, repeats=1, now=NOW, limits=LIMITS,
        on_result=lambda c, rep, r: seen.append(r), sleep=fake_sleep, max_rate_limit_retries=2,
    ))
    assert not finished
    assert seen == []
