import json
import logging

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from app.config import Settings, get_settings
from app.device_api.router import get_notifier
from app.main import app
from app.notifier.discord import DiscordWebhookNotifier
from app.rules_engine.engine import ReadingInput, evaluate

FAKE_URL = "https://discord.test/api/webhooks/fake"
READINGS_URL = "/api/v1/device/readings"
# 測試用的假金鑰，不讀 .env
TEST_KEY = "test-device-key"
KEY_HEADER = {"X-Device-Key": TEST_KEY}


def fake_settings(device_key: str | None) -> Settings:
    return Settings(_env_file=None, discord_webhook_url=FAKE_URL, device_key=device_key)


@pytest.fixture
def client():
    app.dependency_overrides[get_notifier] = lambda: DiscordWebhookNotifier(FAKE_URL, max_retries=1)
    app.dependency_overrides[get_settings] = lambda: fake_settings(TEST_KEY)
    yield TestClient(app)
    app.dependency_overrides.clear()


# ---- 規則引擎：純函式，可重現 ----

def test_normal_reading_no_alert():
    assert evaluate(ReadingInput("t", temperature_c=25.0, ph=7.4)) == []


def test_high_temp_alert():
    alerts = evaluate(ReadingInput("t", temperature_c=30.5))
    assert [a.rule_id for a in alerts] == ["FAKE-TEMP-HIGH"]


def test_evaluate_is_reproducible():
    r = ReadingInput("t", temperature_c=20.0, ph=6.5)
    assert evaluate(r) == evaluate(r)
    assert {a.rule_id for a in evaluate(r)} == {"FAKE-TEMP-LOW", "FAKE-PH-RANGE"}


# ---- 整條流程：裝置 API → 規則引擎 → 通知模組 → Discord ----

@respx.mock
def test_alert_is_sent_to_discord(client):
    route = respx.post(FAKE_URL).mock(return_value=httpx.Response(204))
    resp = client.post(READINGS_URL, json={"device_id": "tank-01", "temperature_c": 30.5}, headers=KEY_HEADER)

    assert resp.status_code == 200
    assert resp.json()["alerts"][0]["rule_id"] == "FAKE-TEMP-HIGH"
    assert resp.json()["notify_errors"] == []
    assert route.call_count == 1
    embed = json.loads(route.calls[0].request.content)["embeds"][0]
    assert embed["title"] == "水溫過高"


@respx.mock
def test_webhook_url_not_in_logs(client, caplog):
    # webhook 網址裡有密碼部分，不可以寫進伺服器紀錄
    caplog.set_level(logging.INFO)
    route = respx.post(FAKE_URL).mock(return_value=httpx.Response(204))
    resp = client.post(READINGS_URL, json={"device_id": "tank-01", "temperature_c": 30.5}, headers=KEY_HEADER)

    assert resp.status_code == 200
    assert route.call_count == 1
    assert FAKE_URL not in caplog.text


@respx.mock
def test_no_alert_no_discord_call(client):
    route = respx.post(FAKE_URL).mock(return_value=httpx.Response(204))
    resp = client.post(READINGS_URL, json={"device_id": "tank-01", "temperature_c": 25.0}, headers=KEY_HEADER)
    assert resp.json()["alerts"] == []
    assert route.call_count == 0


@respx.mock
def test_rate_limit_retry(client):
    route = respx.post(FAKE_URL).mock(side_effect=[
        httpx.Response(429, json={"retry_after": 0.01}),
        httpx.Response(204),
    ])
    resp = client.post(READINGS_URL, json={"device_id": "tank-01", "temperature_c": 30.5}, headers=KEY_HEADER)
    assert resp.json()["notify_errors"] == []
    assert route.call_count == 2


def test_misspelled_field_is_rejected(client):
    resp = client.post(
        READINGS_URL,
        json={"device_id": "tank-01", "temperature_c": 25.0, "pH": 7.2},
        headers=KEY_HEADER,
    )
    assert resp.status_code == 422
    assert resp.json()["detail"][0]["loc"] == ["body", "pH"]


@respx.mock
def test_discord_failure_does_not_fail_upload(client):
    respx.post(FAKE_URL).mock(return_value=httpx.Response(500, text="boom"))
    resp = client.post(READINGS_URL, json={"device_id": "tank-01", "temperature_c": 30.5}, headers=KEY_HEADER)
    assert resp.status_code == 200
    assert "500" in resp.json()["notify_errors"][0]


# ---- 裝置金鑰 ----
# 讀值用 30.5°C(會觸發警報)。如果金鑰檢查沒擋住，Discord 就會收到訊息

@respx.mock
def test_missing_key_is_rejected(client):
    route = respx.post(FAKE_URL).mock(return_value=httpx.Response(204))
    resp = client.post(READINGS_URL, json={"device_id": "tank-01", "temperature_c": 30.5})
    assert resp.status_code == 401
    assert route.call_count == 0


@respx.mock
def test_wrong_key_is_rejected(client):
    route = respx.post(FAKE_URL).mock(return_value=httpx.Response(204))
    resp = client.post(
        READINGS_URL,
        json={"device_id": "tank-01", "temperature_c": 30.5},
        headers={"X-Device-Key": "wrong-key"},
    )
    assert resp.status_code == 401
    assert route.call_count == 0


def test_wrong_key_with_bad_format_returns_401(client):
    # 先檢查金鑰。沒有金鑰的人看不到格式哪裡錯
    resp = client.post(
        READINGS_URL,
        json={"device_id": "tank-01", "temperature_c": "abc"},
        headers={"X-Device-Key": "wrong-key"},
    )
    assert resp.status_code == 401


@pytest.mark.parametrize("server_key", [None, ""])
@respx.mock
def test_server_without_key_rejects_all(client, server_key):
    # .env 沒設定 DEVICE_KEY,或設成空字串。空的 header 也不能通過
    app.dependency_overrides[get_settings] = lambda: fake_settings(server_key)
    route = respx.post(FAKE_URL).mock(return_value=httpx.Response(204))
    resp = client.post(
        READINGS_URL,
        json={"device_id": "tank-01", "temperature_c": 30.5},
        headers={"X-Device-Key": ""},
    )
    assert resp.status_code == 500
    assert route.call_count == 0
