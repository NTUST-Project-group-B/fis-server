import json
from datetime import datetime, timedelta, timezone

import pytest

from app.llm_tools.base import ToolError, ToolSpec
from app.llm_tools.data_source import TankSnapshot
from app.llm_tools.fake_data import DEVICE_ID, SCENARIOS, FakeTankDataSource, make_snapshot
from app.llm_tools.registry import ToolRegistry, build_registry
from app.llm_tools.tank_status import get_tank_status

# 固定現在時間，結果才能重現
NOW = datetime(2026, 11, 25, 14, 0, tzinfo=timezone(timedelta(hours=8)))


def status(scenario: str) -> dict:
    return get_tank_status(FakeTankDataSource(make_snapshot(scenario, NOW)), DEVICE_ID, NOW)


def registry_for(scenario: str) -> ToolRegistry:
    return build_registry(FakeTankDataSource(make_snapshot(scenario, NOW)), DEVICE_ID, clock=lambda: NOW)


# ---- get_tank_status:每個情境的輸出 ----

def test_normal():
    s = status("normal")
    assert s["readings"] == {"temperature_c": 25.0, "ph": 7.4, "tds_ppm": 250.0}
    assert set(s["quality"].values()) == {"ok"}
    assert s["active_alerts"] == []
    assert s["measured_at"] == "2026-11-25T13:55:00+08:00"
    assert s["age_minutes"] == 5


def test_temp_high_alert_comes_from_rules_engine():
    alerts = status("temp_high")["active_alerts"]
    assert [a["rule_id"] for a in alerts] == ["FAKE-TEMP-HIGH"]
    assert alerts[0]["severity"] == "critical"
    assert alerts[0]["next_step"]
    assert alerts[0]["basis"]


def test_ph_stuck_flag():
    s = status("ph_stuck")
    assert s["quality"]["ph"] == "stuck"
    assert s["quality"]["temperature_c"] == "ok"


def test_offline():
    s = status("offline")
    assert s["age_minutes"] == 120
    assert set(s["quality"].values()) == {"offline"}


def test_missing_readings_are_left_out():
    snap = TankSnapshot(DEVICE_ID, NOW, temperature_c=25.0)
    s = get_tank_status(FakeTankDataSource(snap), DEVICE_ID, NOW)
    assert s["readings"] == {"temperature_c": 25.0}
    assert s["quality"] == {"temperature_c": "ok"}


def test_no_data():
    with pytest.raises(ToolError, match="查無"):
        get_tank_status(FakeTankDataSource(None), DEVICE_ID, NOW)


def test_other_device_not_visible():
    source = FakeTankDataSource(make_snapshot("normal", NOW))
    with pytest.raises(ToolError):
        get_tank_status(source, "tank-02", NOW)


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_output_is_json_and_reproducible(scenario):
    assert status(scenario) == status(scenario)
    json.dumps(status(scenario))  # 轉得成 JSON,才能送給 LLM


def test_unknown_scenario():
    with pytest.raises(ValueError, match="沒有情境"):
        make_snapshot("no-such-scenario", NOW)


# ---- 工具清單：名稱和參數檢查 ----

def test_only_whitelisted_tools():
    # 新增工具前，先確認它是唯讀的，再改這一行
    assert registry_for("normal").names() == {"get_tank_status"}


@pytest.mark.parametrize("raw_args", [None, "", "{}", {}])
def test_call_without_args(raw_args):
    result = registry_for("normal").call("get_tank_status", raw_args)
    assert result["readings"]["temperature_c"] == 25.0
    assert result["age_minutes"] == 5  # 用的是傳入的 clock


def test_unknown_tool():
    with pytest.raises(ToolError, match="沒有工具 set_heater"):
        registry_for("normal").call("set_heater", {})


@pytest.mark.parametrize("raw_args", ["{not json", "[]", "null"])
def test_args_not_json_object(raw_args):
    with pytest.raises(ToolError):
        registry_for("normal").call("get_tank_status", raw_args)


def test_llm_cannot_pass_device_id():
    with pytest.raises(ToolError, match="沒有這些參數"):
        registry_for("normal").call("get_tank_status", {"device_id": "tank-02"})


def test_required_arg_missing():
    spec = ToolSpec(
        name="get_dummy",
        description="測試用",
        parameters={"type": "object", "properties": {"hours": {"type": "integer"}}, "required": ["hours"]},
        func=lambda args: args,
    )
    registry = ToolRegistry([spec])
    with pytest.raises(ToolError, match="缺少必填參數"):
        registry.call("get_dummy", {})
    assert registry.call("get_dummy", {"hours": 3}) == {"hours": 3}


def test_duplicate_tool_names_rejected():
    spec = registry_for("normal").specs()[0]
    with pytest.raises(ValueError, match="重複"):
        ToolRegistry([spec, spec])
