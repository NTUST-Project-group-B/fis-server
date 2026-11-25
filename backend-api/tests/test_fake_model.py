import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from app.llm_orchestrator.fake_model import FakeModel, call_tool, say
from app.llm_orchestrator.models import (
    AssistantMessage,
    ChatModel,
    Message,
    ModelError,
    ModelReply,
    ToolCall,
    ToolResultMessage,
    UserMessage,
)
from app.llm_tools.fake_data import DEVICE_ID, FakeTankDataSource, make_snapshot
from app.llm_tools.registry import build_registry

NOW = datetime(2026, 11, 25, 14, 0, tzinfo=timezone(timedelta(hours=8)))
SYSTEM = "你是魚缸助手。"


def chat(model: ChatModel, messages: list[Message]) -> ModelReply:
    return asyncio.run(model.chat(SYSTEM, messages, []))


def test_replies_follow_script():
    model = FakeModel([call_tool("get_tank_status"), say("水溫 25.0°C")])

    first = chat(model, [UserMessage("現在水溫幾度?")])
    assert first.wants_tools
    assert first.tool_calls[0].name == "get_tank_status"

    second = chat(model, [UserMessage("現在水溫幾度?")])
    assert not second.wants_tools
    assert second.text == "水溫 25.0°C"


def test_records_what_it_received():
    model = FakeModel([say("好")])
    messages: list[Message] = [UserMessage("你好")]
    asyncio.run(model.chat(SYSTEM, messages, []))
    messages.append(UserMessage("之後才加的訊息"))

    assert model.calls[0].system == SYSTEM
    assert model.calls[0].messages == [UserMessage("你好")]  # 不受之後的修改影響


def test_scripted_error():
    model = FakeModel([ModelError("HTTP 500")])
    with pytest.raises(ModelError, match="500"):
        chat(model, [UserMessage("你好")])


def test_script_used_up():
    with pytest.raises(ModelError, match="劇本用完"):
        chat(FakeModel([]), [UserMessage("你好")])


def test_delay_can_trigger_timeout():
    model = FakeModel([say("太慢了")], delay_s=1.0)

    async def ask() -> ModelReply:
        return await asyncio.wait_for(model.chat(SYSTEM, [], []), timeout=0.01)

    with pytest.raises(TimeoutError):
        asyncio.run(ask())


def test_function_step_reads_tool_result():
    # 模擬一輪完整的工具呼叫：工具結果是真的工具層算出來的
    registry = build_registry(FakeTankDataSource(make_snapshot("normal", NOW)), DEVICE_ID, clock=lambda: NOW)
    result = registry.call("get_tank_status", {})

    def answer(system, messages, tools) -> ModelReply:
        last = messages[-1]
        assert isinstance(last, ToolResultMessage)
        return say(f"水溫 {last.content['readings']['temperature_c']}°C")

    model = FakeModel([answer])
    reply = chat(model, [
        UserMessage("現在水溫幾度?"),
        AssistantMessage("", tool_calls=(ToolCall("call-1", "get_tank_status"),)),
        ToolResultMessage("call-1", "get_tank_status", result),
    ])
    assert reply.text == "水溫 25.0°C"


def test_assistant_message_keeps_reply_fields():
    reply = ModelReply(
        text="我查一下",
        tool_calls=(ToolCall("call-1", "get_tank_status", "{}"),),
        raw={"原始欄位": 1},
    )
    msg = AssistantMessage.from_reply(reply)
    assert msg.text == "我查一下"
    assert msg.tool_calls == reply.tool_calls
    assert msg.raw == {"原始欄位": 1}
