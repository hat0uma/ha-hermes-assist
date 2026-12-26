"""Unit tests for local HA context collection, safe control execution, and extension events."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator, AsyncIterator
from datetime import datetime, timedelta
from typing import Any, Self

import pytest
from homeassistant.components import conversation
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_API_KEY, CONF_URL
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import llm as ha_llm

from custom_components.hermes_assist import (
    HermesAssistRuntimeData,
    async_setup_entry,
    async_unload_entry,
)
from custom_components.hermes_assist.api import (
    ControlRequestEvent,
    FillerEvent,
    HermesAPIClient,
    HermesAPIError,
    HermesAuthError,
    JobDelegatedEvent,
    StreamEvent,
    StreamResult,
    TextDeltaEvent,
)
from custom_components.hermes_assist.conversation import HermesAssistConversationEntity
from custom_components.hermes_assist.ha_control import (
    FORBIDDEN_HIGH_RISK_DOMAINS,
    JST,
    ControlExecutor,
    JobNotificationWatcher,
    async_check_and_notify_jobs_once,
    collect_ha_context,
    extract_unsent_turns,
    is_quiet_hours,
)

EXAMPLE_BASE_URL = "http://192.0.2.50:8642"


class FakeStreamReader:
    """Async byte-chunk stream simulating aiohttp.StreamReader.iter_any."""

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    async def iter_any(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk


class FakeResponse:
    """Async context manager simulating aiohttp.ClientResponse."""

    def __init__(
        self,
        *,
        status: int = 200,
        headers: dict[str, str] | None = None,
        json_body: Any = None,
        text_body: str = "",
        sse_chunks: list[bytes] | None = None,
    ) -> None:
        self.status = status
        self.headers = headers or {"Content-Type": "text/event-stream"}
        self._json_body = json_body
        self._text_body = text_body
        self.content = FakeStreamReader(sse_chunks or [])

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None

    async def json(self, content_type: Any = None) -> Any:
        return self._json_body

    async def text(self) -> str:
        return self._text_body


class RecordingSession:
    """Minimal aiohttp.ClientSession mock supporting scripted GET/POST calls."""

    def __init__(
        self,
        *,
        get_responses: list[FakeResponse | Exception] | None = None,
        post_responses: list[FakeResponse | Exception] | None = None,
    ) -> None:
        self._get_responses = list(get_responses or [])
        self._post_responses = list(post_responses or [])
        self.get_calls: list[dict[str, Any]] = []
        self.post_calls: list[dict[str, Any]] = []

    def get(self, url: str, **kwargs: Any) -> Any:
        self.get_calls.append({"url": url, **kwargs})
        resp = self._get_responses.pop(0)
        if isinstance(resp, Exception):
            raise resp
        return resp

    def post(self, url: str, **kwargs: Any) -> Any:
        self.post_calls.append({"url": url, **kwargs})
        resp = self._post_responses.pop(0)
        if isinstance(resp, Exception):
            raise resp
        return resp


def _sse_bytes(event: str, data: dict[str, Any]) -> bytes:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode()


def _build_ha_fixture() -> HomeAssistant:
    """Build a neutral HA environment with exposed, unexposed, and forbidden entities."""
    hass = HomeAssistant()
    area_reg = ar.async_get(hass)
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)

    area_reg.async_add("area_living", "リビング")
    area_reg.async_add("area_study", "書斎")

    dev_reg.async_add("dev_sat_living", area_id="area_living", name="Living Voice Satellite")
    dev_reg.async_add("dev_sat_study", area_id="area_study", name="Study Voice Satellite")

    ent_reg.async_add(
        "assist_satellite.living_voice",
        device_id="dev_sat_living",
        area_id="area_living",
    )
    ent_reg.async_add(
        "assist_satellite.study_voice",
        device_id="dev_sat_study",
    )
    ent_reg.async_add("light.living_main", area_id="area_living")
    ent_reg.async_add("climate.living_ac", area_id="area_living")
    ent_reg.async_add("cover.living_curtain", area_id="area_living")
    ent_reg.async_add("switch.study_lamp", device_id="dev_sat_study")

    hass.states.async_set(
        "light.living_main",
        "off",
        {"friendly_name": "リビングの照明", "brightness": 0},
    )
    hass.states.async_set(
        "light.living_unresponsive",
        "off",
        {"friendly_name": "反応しない照明"},
    )
    hass.states.async_set(
        "light.living_offline",
        "unavailable",
        {"friendly_name": "オフライン照明"},
    )
    hass.states.async_set(
        "climate.living_ac",
        "off",
        {
            "friendly_name": "リビングのエアコン",
            "temperature": 24.0,
            "current_temperature": 22.5,
            "min_temp": 16.0,
            "max_temp": 30.0,
            "hvac_modes": ["heat", "cool", "dry", "off"],
        },
    )
    hass.states.async_set(
        "climate.study_ir_ac",
        "off",
        {"friendly_name": "書斎の赤外線エアコン", "assumed_state": True},
    )
    hass.states.async_set(
        "cover.living_curtain",
        "closed",
        {"friendly_name": "リビングのカーテン", "current_position": 0},
    )
    hass.states.async_set(
        "cover.study_blind",
        "closed",
        {"friendly_name": "書斎のブラインド", "current_position": 0},
    )
    hass.states.async_set("switch.study_lamp", "off", {"friendly_name": "書斎のランプ"})
    hass.states.async_set("button.vacuum_start", "unknown", {"friendly_name": "掃除機スタート"})
    hass.states.async_set("script.morning_routine", "off", {"friendly_name": "朝のルーティン"})
    hass.states.async_set("scene.relax_mode", "scening", {"friendly_name": "リラックスモード"})
    hass.states.async_set(
        "sensor.living_temperature",
        "23.5",
        {"friendly_name": "リビングの温度", "unit_of_measurement": "℃"},
    )
    hass.states.async_set(
        "weather.home",
        "sunny",
        {"temperature": 20.5, "humidity": 50},
    )

    # All 7 forbidden high-risk domains
    forbidden_eids = [
        ("lock.front_door", "locked", "玄関の鍵"),
        ("alarm_control_panel.home_security", "armed_away", "ホームセキュリティ"),
        ("siren.hallway_alarm", "off", "廊下のサイレン"),
        ("valve.main_water", "open", "水道元栓"),
        ("camera.front_porch", "idle", "玄関カメラ"),
        ("person.resident_a", "home", "居住者A"),
        ("device_tracker.phone_a", "home", "スマートフォンA"),
    ]
    for eid, st, fname in forbidden_eids:
        hass.states.async_set(eid, st, {"friendly_name": fname})

    # Unexposed controllable entity
    hass.states.async_set("switch.unexposed_router", "on", {"friendly_name": "非公開ルーター電源"})

    hass._exposed_entities = {
        "light.living_main",
        "light.living_unresponsive",
        "light.living_offline",
        "climate.living_ac",
        "climate.study_ir_ac",
        "cover.living_curtain",
        "cover.study_blind",
        "switch.study_lamp",
        "button.vacuum_start",
        "script.morning_routine",
        "scene.relax_mode",
        "sensor.living_temperature",
        # Explicitly mark forbidden entities exposed to verify hard-coded exclusion wins
        *(eid for eid, _, _ in forbidden_eids),
    }

    def _update(
        eid: str,
        new_state: str | None = None,
        attr_updates: dict[str, Any] | None = None,
    ) -> None:
        cur = hass.states.get(eid)
        if cur is None:
            return
        attrs = dict(cur.attributes)
        if attr_updates:
            attrs.update(attr_updates)
        hass.states.async_set(eid, new_state if new_state is not None else cur.state, attrs)

    def _light_on(data: dict[str, Any]) -> None:
        eid = str(data["entity_id"])
        if eid == "light.living_unresponsive":
            return
        updates: dict[str, Any] = {}
        if "brightness_pct" in data:
            updates["brightness"] = round(int(data["brightness_pct"]) * 255 / 100)
        _update(eid, "on", updates)

    def _light_off(data: dict[str, Any]) -> None:
        eid = str(data["entity_id"])
        if eid == "light.living_unresponsive":
            return
        _update(eid, "off", {"brightness": 0})

    def _climate_temp(data: dict[str, Any]) -> None:
        eid = str(data["entity_id"])
        new_mode = str(data["hvac_mode"]) if "hvac_mode" in data else None
        _update(eid, new_mode, {"temperature": float(data["temperature"])})

    def _climate_mode(data: dict[str, Any]) -> None:
        _update(str(data["entity_id"]), str(data["hvac_mode"]))

    def _cover_pos(data: dict[str, Any]) -> None:
        eid = str(data["entity_id"])
        if eid == "cover.study_blind":
            # Simulates slow motorized cover that does not update immediately -> accepted
            return
        pos = int(data["position"])
        _update(eid, "open" if pos > 0 else "closed", {"current_position": pos})

    hass.services.async_register("light", "turn_on", _light_on)
    hass.services.async_register("light", "turn_off", _light_off)
    hass.services.async_register("climate", "set_temperature", _climate_temp)
    hass.services.async_register("climate", "set_hvac_mode", _climate_mode)
    hass.services.async_register("climate", "turn_on", lambda _d: None)
    hass.services.async_register("cover", "set_cover_position", _cover_pos)
    hass.services.async_register("switch", "turn_on", lambda d: _update(str(d["entity_id"]), "on"))
    hass.services.async_register("button", "press", lambda _d: None)
    hass.services.async_register("script", "turn_on", lambda _d: None)
    hass.services.async_register("scene", "turn_on", lambda _d: None)
    return hass


# ---------------------------------------------------------------------------
# 1. collect_ha_context & extract_unsent_turns
# ---------------------------------------------------------------------------


def test_collect_ha_context_registries_weather_filtering_and_forbidden_exclusion() -> None:
    hass = _build_ha_fixture()
    chat_log = conversation.ChatLog("c1")
    chat_log.content = [
        conversation.UserContent(content="電気つけて"),
        conversation.AssistantContent(
            agent_id="conversation.home_assistant", content="リビングの照明をつけました。"
        ),
        conversation.UserContent(content="今日の天気は？"),
    ]

    ctx = collect_ha_context(
        hass,
        device_id="dev_sat_living",
        chat_log=chat_log,
        already_sent_turns=0,
    )
    assert ctx is not None
    assert ctx["device_id"] == "dev_sat_living"
    assert ctx["area_name"] == "リビング"
    assert ctx["satellite_entity_id"] == "assist_satellite.living_voice"
    assert ctx["weather"] == {
        "entity_id": "weather.home",
        "state": "sunny",
        "temperature": 20.5,
        "humidity": 50,
    }
    assert ctx["unsent_turns"] == [
        {"role": "user", "content": "電気つけて"},
        {"role": "assistant", "content": "リビングの照明をつけました。"},
    ]

    exposed_by_id = {e["entity_id"]: e for e in ctx["exposed_entities"]}
    assert "light.living_main" in exposed_by_id
    assert exposed_by_id["light.living_main"]["area_name"] == "リビング"
    assert exposed_by_id["switch.study_lamp"]["area_name"] == "書斎"

    # Unexposed entity must be excluded
    assert "switch.unexposed_router" not in exposed_by_id

    # 100% exclusion of all 7 high-risk domains even when in _exposed_entities
    exposed_domains = {e["domain"] for e in ctx["exposed_entities"]}
    assert exposed_domains.isdisjoint(FORBIDDEN_HIGH_RISK_DOMAINS)
    expected_forbidden = frozenset(
        {"lock", "alarm_control_panel", "siren", "valve", "camera", "person", "device_tracker"}
    )
    assert expected_forbidden == FORBIDDEN_HIGH_RISK_DOMAINS


def test_collect_ha_context_satellite_fallback_and_empty_returns_none() -> None:
    hass = _build_ha_fixture()
    # Resolve area from satellite_id -> entity -> device -> area
    ctx = collect_ha_context(hass, satellite_id="assist_satellite.study_voice")
    assert ctx is not None
    assert ctx["area_name"] == "書斎"
    assert ctx["satellite_entity_id"] == "assist_satellite.study_voice"

    # Empty HA instance with no states/registries/turns returns None
    empty_hass = HomeAssistant()
    assert collect_ha_context(empty_hass) is None


def test_extract_unsent_turns_offset_and_filtering() -> None:
    chat_log = conversation.ChatLog("c_turns")
    chat_log.content = [
        conversation.UserContent(content="最初の質問"),
        conversation.AssistantContent(agent_id="a", content="最初の回答"),
        conversation.ToolResultContent(
            agent_id="a", tool_call_id="1", tool_name="t", tool_result={}
        ),
        conversation.UserContent(content="  "),
        conversation.UserContent(content="2回目の質問"),
        conversation.AssistantContent(agent_id="a", content="2回目の回答"),
        conversation.UserContent(content="現在の発話"),
    ]
    assert extract_unsent_turns(chat_log, already_sent_count=2) == [
        {"role": "user", "content": "2回目の質問"},
        {"role": "assistant", "content": "2回目の回答"},
    ]
    assert extract_unsent_turns(chat_log, already_sent_count=6) == []


# ---------------------------------------------------------------------------
# 2. ControlExecutor: all 5 statuses, bounds, domains, safety, idempotency
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_control_executor_all_five_statuses_and_domains() -> None:
    hass = _build_ha_fixture()
    executor = ControlExecutor()

    # 1. confirmed (light turn_on + set_brightness_pct + set_brightness_pct 0 -> turn_off)
    res_on = await executor.async_execute(
        hass,
        request_id="req_light_on",
        actions=[{"entity_id": "light.living_main", "action": "turn_on"}],
    )
    assert res_on[0]["status"] == "confirmed"
    assert res_on[0]["after_state"] == "on"

    # 2. no_change (already on -> no extra service call)
    before_calls = len(hass.services.calls)
    res_no_change = await executor.async_execute(
        hass,
        request_id="req_light_no_change",
        actions=[{"entity_id": "light.living_main", "action": "turn_on"}],
    )
    assert res_no_change[0]["status"] == "no_change"
    assert len(hass.services.calls) == before_calls

    # Light set_brightness_pct (60% -> confirmed; 0% -> turn_off confirmed; 101% -> out_of_range)
    res_bri = await executor.async_execute(
        hass,
        request_id="req_bri_60",
        actions=[
            {"entity_id": "light.living_main", "action": "set_brightness_pct", "brightness_pct": 60}
        ],
    )
    assert res_bri[0]["status"] == "confirmed"
    assert res_bri[0]["value"] == 60

    res_bri_zero = await executor.async_execute(
        hass,
        request_id="req_bri_0",
        actions=[
            {"entity_id": "light.living_main", "action": "set_brightness_pct", "brightness_pct": 0}
        ],
    )
    assert res_bri_zero[0]["status"] == "confirmed"
    assert res_bri_zero[0]["after_state"] == "off"

    res_bri_bad = await executor.async_execute(
        hass,
        request_id="req_bri_bad",
        actions=[
            {
                "entity_id": "light.living_main",
                "action": "set_brightness_pct",
                "brightness_pct": 120,
            }
        ],
    )
    assert res_bri_bad[0]["status"] == "failed"
    assert res_bri_bad[0]["error"] == "out_of_range"

    # 3. accepted: assumed_state climate, button.press, script.run_script, scene.turn_on
    res_accepted = await executor.async_execute(
        hass,
        request_id="req_accepted_batch",
        actions=[
            {"entity_id": "climate.study_ir_ac", "action": "turn_on"},
            {"entity_id": "button.vacuum_start", "action": "press"},
            {"entity_id": "script.morning_routine", "action": "run_script"},
            {"entity_id": "scene.relax_mode", "action": "turn_on"},
        ],
    )
    assert [r["status"] for r in res_accepted] == [
        "accepted",
        "accepted",
        "accepted",
        "accepted",
    ]

    # 4. cover set_cover_position: confirmed (immediate) and accepted (unconfirmed slow cover)
    res_cover_ok = await executor.async_execute(
        hass,
        request_id="req_cover_ok",
        actions=[
            {
                "entity_id": "cover.living_curtain",
                "action": "set_cover_position",
                "cover_position": 50,
            }
        ],
    )
    assert res_cover_ok[0]["status"] == "confirmed"
    assert res_cover_ok[0]["value"] == 50

    res_cover_slow = await executor.async_execute(
        hass,
        request_id="req_cover_slow",
        actions=[
            {
                "entity_id": "cover.study_blind",
                "action": "set_cover_position",
                "cover_position": 80,
            }
        ],
    )
    assert res_cover_slow[0]["status"] == "accepted"

    # 5. unknown: fast device whose state never transitions after service call
    res_unknown = await executor.async_execute(
        hass,
        request_id="req_unknown",
        actions=[{"entity_id": "light.living_unresponsive", "action": "turn_on"}],
    )
    assert res_unknown[0]["status"] == "unknown"

    # 6. failed: unavailable entity
    res_unavail = await executor.async_execute(
        hass,
        request_id="req_unavail",
        actions=[{"entity_id": "light.living_offline", "action": "turn_on"}],
    )
    assert res_unavail[0]["status"] == "failed"
    assert res_unavail[0]["error"] == "unavailable"


@pytest.mark.asyncio
async def test_control_executor_climate_bounds_and_async_state_event() -> None:
    hass = _build_ha_fixture()
    executor = ControlExecutor()

    # Valid temperature within 16..30 (and global 16..32)
    res_ok = await executor.async_execute(
        hass,
        request_id="req_ac_25",
        actions=[
            {
                "entity_id": "climate.living_ac",
                "action": "set_temperature",
                "temperature": 25,
                "hvac_mode": "heat",
            }
        ],
    )
    assert res_ok[0]["status"] == "confirmed"
    assert res_ok[0]["value"] == 25.0
    assert res_ok[0]["hvac_mode"] == "heat"

    # Below 16 and above entity max_temp (30) / global 32 -> failed out_of_range
    for bad_temp in (15, 31, 35):
        res_bad = await executor.async_execute(
            hass,
            request_id=f"req_ac_bad_{bad_temp}",
            actions=[
                {
                    "entity_id": "climate.living_ac",
                    "action": "set_temperature",
                    "temperature": bad_temp,
                }
            ],
        )
        assert res_bad[0]["status"] == "failed"
        assert res_bad[0]["error"] == "out_of_range"

    # Async state_changed event arriving shortly after service call -> confirmed
    def _delayed_switch_on(data: dict[str, Any]) -> None:
        eid = str(data["entity_id"])

        async def _later() -> None:
            await asyncio.sleep(0.02)
            hass.states.async_set(eid, "on")

        asyncio.create_task(_later())

    hass.services.async_register("switch", "turn_on", _delayed_switch_on)
    res_async = await executor.async_execute(
        hass,
        request_id="req_switch_async",
        actions=[{"entity_id": "switch.study_lamp", "action": "turn_on"}],
    )
    assert res_async[0]["status"] == "confirmed"


@pytest.mark.asyncio
async def test_control_executor_rejects_forbidden_and_unexposed_and_is_idempotent() -> None:
    hass = _build_ha_fixture()
    executor = ControlExecutor(max_idempotency_entries=2)

    forbidden_actions = [
        {"entity_id": "lock.front_door", "action": "turn_off"},
        {"entity_id": "alarm_control_panel.home_security", "action": "turn_off"},
        {"entity_id": "siren.hallway_alarm", "action": "turn_on"},
        {"entity_id": "valve.main_water", "action": "turn_off"},
        {"entity_id": "camera.front_porch", "action": "turn_off"},
        {"entity_id": "person.resident_a", "action": "turn_off"},
        {"entity_id": "device_tracker.phone_a", "action": "turn_off"},
        {"entity_id": "switch.unexposed_router", "action": "turn_off"},
    ]
    res = await executor.async_execute(
        hass,
        request_id="req_forbidden",
        actions=forbidden_actions,
    )
    assert len(res) == len(forbidden_actions)
    assert all(r["status"] == "failed" and r["error"] == "not_allowed" for r in res)
    assert hass.services.calls == []

    # Idempotency cache: repeating request_id does not invoke HA service again
    r1 = await executor.async_execute(
        hass,
        request_id="req_idem",
        actions=[{"entity_id": "light.living_main", "action": "turn_on"}],
    )
    r2 = await executor.async_execute(
        hass,
        request_id="req_idem",
        actions=[{"entity_id": "light.living_main", "action": "turn_on"}],
    )
    assert r1 == r2
    assert r1[0]["status"] == "confirmed"
    assert len(hass.services.calls) == 1


# ---------------------------------------------------------------------------
# 3. Quiet hours, job notification polling, JobNotificationWatcher, unload
# ---------------------------------------------------------------------------


def test_is_quiet_hours_jst_boundaries() -> None:
    assert is_quiet_hours(datetime(2026, 12, 26, 23, 0, tzinfo=JST)) is True
    assert is_quiet_hours(datetime(2026, 12, 26, 2, 30, tzinfo=JST)) is True
    assert is_quiet_hours(datetime(2026, 12, 26, 6, 59, tzinfo=JST)) is True
    assert is_quiet_hours(datetime(2026, 12, 26, 7, 0, tzinfo=JST)) is False
    assert is_quiet_hours(datetime(2026, 12, 26, 14, 0, tzinfo=JST)) is False
    assert is_quiet_hours(datetime(2026, 12, 26, 22, 59, tzinfo=JST)) is False
    assert is_quiet_hours(datetime(2026, 12, 26, 2, 0, tzinfo=JST), quiet_start=0, quiet_end=0) is (
        False
    )


@pytest.mark.asyncio
async def test_job_notifications_quiet_hours_idle_guard_announce_and_ack() -> None:
    hass = _build_ha_fixture()
    job_payload = {
        "jobs": [
            {
                "id": "job_42",
                "satellite_entity_id": "assist_satellite.living_voice",
                "summary_speech": "調べものが終わったよ。",
            }
        ]
    }
    session = RecordingSession(
        get_responses=[
            FakeResponse(
                status=200,
                headers={"Content-Type": "application/json"},
                json_body=job_payload,
            ),
            FakeResponse(
                status=200,
                headers={"Content-Type": "application/json"},
                json_body=job_payload,
            ),
        ],
        post_responses=[
            FakeResponse(status=200, headers={"Content-Type": "application/json"}, json_body={}),
        ],
    )
    client = HermesAPIClient(session, EXAMPLE_BASE_URL, "secret-key")  # type: ignore[arg-type]

    # 1. Quiet hours (01:30 JST) -> suppressed before even polling
    night = datetime(2026, 12, 26, 1, 30, tzinfo=JST)
    hass.states.async_set(
        "assist_satellite.living_voice", "idle", last_changed=night - timedelta(seconds=20)
    )
    assert await async_check_and_notify_jobs_once(hass, client, now=night) == []
    assert session.get_calls == []

    # 2. Daytime but idle < 3s (1.5s) -> suppressed, no announce or ack
    day = datetime(2026, 12, 26, 14, 0, tzinfo=JST)
    hass.states.async_set(
        "assist_satellite.living_voice", "idle", last_changed=day - timedelta(seconds=1.5)
    )
    assert await async_check_and_notify_jobs_once(hass, client, now=day) == []
    assert len(session.get_calls) == 1
    assert session.post_calls == []
    assert hass.services.calls == []

    # 3. Daytime and idle >= 3s (5s) -> assist_satellite.announce + POST /v1/jobs/job_42/ack
    hass.states.async_set(
        "assist_satellite.living_voice", "idle", last_changed=day - timedelta(seconds=5)
    )
    announced = await async_check_and_notify_jobs_once(hass, client, now=day)
    assert announced == ["job_42"]
    assert hass.services.calls == [
        (
            "assist_satellite",
            "announce",
            {
                "entity_id": "assist_satellite.living_voice",
                "message": "調べものが終わったよ。",
            },
            True,
        )
    ]
    assert len(session.post_calls) == 1
    assert session.post_calls[0]["url"] == f"{EXAMPLE_BASE_URL}/v1/jobs/job_42/ack"


@pytest.mark.asyncio
async def test_job_notification_watcher_and_async_unload_entry_stops_cleanly() -> None:
    hass = HomeAssistant()
    session = RecordingSession()
    hass._http_session = session  # type: ignore[attr-defined]
    entry = ConfigEntry(
        entry_id="entry_watch",
        data={CONF_URL: EXAMPLE_BASE_URL, CONF_API_KEY: "secret-key"},
    )

    assert await async_setup_entry(hass, entry) is True
    watcher = entry.runtime_data.job_watcher
    assert isinstance(watcher, JobNotificationWatcher)

    watcher.notify_job_delegated()
    assert watcher._task is not None
    assert watcher._task.get_name() == "hermes-assist-job-notifier"
    assert not watcher._task.done()

    assert await async_unload_entry(hass, entry) is True
    assert watcher._task is None


# ---------------------------------------------------------------------------
# 4. HermesAPIClient & HermesAssistConversationEntity extension SSE flow
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_api_client_extension_sse_events_and_endpoints() -> None:
    chunks = [
        _sse_bytes(
            "hermes_assist.filler",
            {"text": "ちょっと調べるね。", "tool_name": "search_web", "call_id": "call_1"},
        ),
        _sse_bytes(
            "hermes_assist.speech_flush",
            {"text": "確認するね。"},
        ),
        _sse_bytes(
            "hermes_assist.control_request",
            {
                "request_id": "req_1",
                "actions": [{"entity_id": "light.living_main", "action": "turn_on"}],
            },
        ),
        _sse_bytes("hermes_assist.job_delegated", {"job_id": "job_99"}),
        _sse_bytes("response.output_text.delta", {"delta": "完了したよ。"}),
        _sse_bytes(
            "response.completed",
            {
                "response": {
                    "id": "resp_ext",
                    "usage": {"input_tokens": 50, "output_tokens": 12, "total_tokens": 62},
                }
            },
        ),
    ]
    session = RecordingSession(
        post_responses=[
            FakeResponse(status=200, sse_chunks=chunks),
            FakeResponse(status=200, headers={"Content-Type": "application/json"}, json_body={}),
            FakeResponse(status=401, text_body="unauthorized"),
            FakeResponse(status=500, text_body="server error"),
        ]
    )
    client = HermesAPIClient(session, EXAMPLE_BASE_URL, "secret-key")  # type: ignore[arg-type]
    meta = StreamResult()
    ha_ctx = {"device_id": "dev_1", "area_name": "リビング", "exposed_entities": []}

    events = [
        ev
        async for ev in client.async_stream_events(
            text="電気つけて調べて",
            conversation="ha-assist:dev_1:g0",
            instructions="簡潔に",
            timeout=30,
            result_out=meta,
            ha_context=ha_ctx,
        )
    ]

    assert events == [
        FillerEvent(text="ちょっと調べるね。", tool_name="search_web", call_id="call_1"),
        FillerEvent(text="確認するね。", tool_name="search_web", call_id="hermes_assist_filler"),
        ControlRequestEvent(
            request_id="req_1",
            actions=[{"entity_id": "light.living_main", "action": "turn_on"}],
        ),
        JobDelegatedEvent(job_id="job_99"),
        TextDeltaEvent(delta="完了したよ。"),
    ]
    assert meta.job_delegated is True
    assert session.post_calls[0]["json"]["ha_context"] == ha_ctx

    # POST /v1/control_results success & error classification
    await client.async_submit_control_results(
        request_id="req_1",
        results=[{"entity_id": "light.living_main", "status": "confirmed"}],
    )
    assert session.post_calls[1]["url"] == f"{EXAMPLE_BASE_URL}/v1/control_results"
    assert session.post_calls[1]["json"] == {
        "request_id": "req_1",
        "results": [{"entity_id": "light.living_main", "status": "confirmed"}],
    }

    with pytest.raises(HermesAuthError):
        await client.async_submit_control_results(request_id="req_2", results=[])

    with pytest.raises(HermesAPIError):
        await client.async_ack_job_notification(job_id="job_bad")


@pytest.mark.asyncio
async def test_conversation_entity_extension_events_filler_control_and_job_watcher() -> None:
    hass = _build_ha_fixture()
    submitted_controls: list[tuple[str, list[dict[str, Any]]]] = []
    seen_ha_contexts: list[dict[str, Any] | None] = []
    watcher_woken = 0

    class FakeWatcher:
        def notify_job_delegated(self) -> None:
            nonlocal watcher_woken
            watcher_woken += 1

        async def async_stop(self) -> None:
            return None

    class ExtensionClient:
        async def async_stream_events(
            self,
            *,
            text: str,
            conversation: str,
            instructions: str,
            timeout: int,
            result_out: StreamResult | None = None,
            ha_context: dict[str, Any] | None = None,
        ) -> AsyncGenerator[StreamEvent]:
            seen_ha_contexts.append(ha_context)
            yield FillerEvent(
                text="ちょっと調べるね。",
                tool_name="search_web",
                call_id="call_ext_1",
            )
            yield ControlRequestEvent(
                request_id="req_ext_1",
                actions=[{"entity_id": "light.living_main", "action": "turn_on"}],
            )
            yield JobDelegatedEvent(job_id="job_ext_1")
            yield TextDeltaEvent(delta="照明をつけて、裏で調査も始めたよ。")
            if result_out is not None:
                result_out.response_id = "resp_ext_1"
                result_out.input_tokens = 120
                result_out.output_tokens = 30
                result_out.total_tokens = 150
                result_out.job_delegated = True

        async def async_submit_control_results(
            self,
            *,
            request_id: str,
            results: list[dict[str, Any]],
            timeout: int = 10,
        ) -> None:
            submitted_controls.append((request_id, results))

    entry = ConfigEntry(
        entry_id="entry_ext",
        data={CONF_URL: EXAMPLE_BASE_URL, CONF_API_KEY: "secret"},
        options={},
    )
    entry.runtime_data = HermesAssistRuntimeData(
        client=ExtensionClient(),  # type: ignore[arg-type]
        control_executor=ControlExecutor(),
        job_watcher=FakeWatcher(),  # type: ignore[arg-type]
    )
    entity = HermesAssistConversationEntity(entry)
    entity.hass = hass
    entity.entity_id = "conversation.hermes_assist"

    chat_log = conversation.ChatLog("c_ext")
    result = await entity._async_handle_message(
        conversation.ConversationInput(
            text="電気つけてついでに調べて",
            device_id="dev_sat_living",
        ),
        chat_log,
    )

    # 1. ha_context was collected and forwarded to client
    assert len(seen_ha_contexts) == 1
    assert seen_ha_contexts[0] is not None
    assert seen_ha_contexts[0]["area_name"] == "リビング"
    assert seen_ha_contexts[0]["satellite_entity_id"] == "assist_satellite.living_voice"

    # 2. Filler triggered official external ToolInput + tool_result flush before final speech
    tool_deltas = [d for d in chat_log.recorded_deltas if "tool_calls" in d]
    assert len(tool_deltas) == 1
    tool_input = tool_deltas[0]["tool_calls"][0]
    assert isinstance(tool_input, ha_llm.ToolInput)
    assert tool_input.external is True
    assert tool_input.tool_name == "search_web"
    assert tool_input.id == "call_ext_1"

    roles = [getattr(item, "role", None) for item in chat_log.content]
    assert roles == ["user", "assistant", "tool_result", "assistant"]
    assert chat_log.content[1].content == "ちょっと調べるね。"
    assert result.response.speech["plain"]["speech"] == "照明をつけて、裏で調査も始めたよ。"

    # 3. ControlRequest executed locally inside HA and posted results back
    assert hass.states.get("light.living_main") is not None
    assert hass.states.get("light.living_main").state == "on"  # type: ignore[union-attr]
    assert len(submitted_controls) == 1
    assert submitted_controls[0][0] == "req_ext_1"
    assert submitted_controls[0][1][0]["status"] == "confirmed"

    # 4. JobDelegatedEvent woke the JobNotificationWatcher
    assert watcher_woken == 1
