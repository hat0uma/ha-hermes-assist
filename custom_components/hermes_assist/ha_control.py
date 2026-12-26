"""Local Home Assistant context collection, safe control execution, and idle job notifier."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections import OrderedDict
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from homeassistant.core import HomeAssistant

from .api import HermesAPIClient

_LOGGER = logging.getLogger(__name__)


def _load_jst() -> tzinfo:
    try:
        return ZoneInfo("Asia/Tokyo")
    except ZoneInfoNotFoundError:
        return timezone(timedelta(hours=9), "JST")


JST: tzinfo = _load_jst()

EXPOSED_ALLOWED_DOMAINS: frozenset[str] = frozenset(
    {
        "light",
        "switch",
        "climate",
        "cover",
        "fan",
        "media_player",
        "sensor",
        "binary_sensor",
        "script",
        "scene",
        "button",
        "input_boolean",
    }
)

FORBIDDEN_HIGH_RISK_DOMAINS: frozenset[str] = frozenset(
    {
        "lock",
        "alarm_control_panel",
        "siren",
        "valve",
        "camera",
        "person",
        "device_tracker",
    }
)

CONTROLLABLE_DOMAINS: frozenset[str] = frozenset(
    {
        "light",
        "switch",
        "climate",
        "cover",
        "fan",
        "media_player",
        "script",
        "scene",
        "button",
        "input_boolean",
    }
)

_HVAC_MODES: frozenset[str] = frozenset({"heat", "cool", "dry", "fan_only", "auto", "off"})

_FAST_DOMAINS: frozenset[str] = frozenset({"light", "switch", "fan", "input_boolean"})
_SLOW_DOMAINS: frozenset[str] = frozenset({"climate", "cover", "media_player"})

_SAFE_ATTR_KEYS: tuple[str, ...] = (
    "temperature",
    "current_temperature",
    "hvac_mode",
    "hvac_modes",
    "min_temp",
    "max_temp",
    "brightness",
    "current_position",
    "unit_of_measurement",
    "device_class",
    "assumed_state",
)


def _should_expose_entity(hass: HomeAssistant, entity_id: str) -> bool:
    """Safely query HA's exposed_entities registry for the `conversation` assistant."""
    try:
        from homeassistant.components.homeassistant import exposed_entities

        fn = getattr(exposed_entities, "async_should_expose", None)
        if callable(fn):
            return bool(fn(hass, "conversation", entity_id))
    except Exception:
        pass
    # Fallback for test/minimal HA instances with an explicit exposed set on hass
    exposed_set = getattr(hass, "_exposed_entities", None)
    if isinstance(exposed_set, (set, frozenset, list, tuple)):
        return entity_id in exposed_set
    return True


def _resolve_registries(hass: HomeAssistant) -> tuple[Any, Any, Any]:
    """Return `(device_reg, area_reg, entity_reg)` safely, or Nones if unavailable."""
    dev_reg = area_reg = ent_reg = None
    with contextlib.suppress(Exception):
        from homeassistant.helpers import device_registry as dr

        dev_reg = dr.async_get(hass)
    with contextlib.suppress(Exception):
        from homeassistant.helpers import area_registry as ar

        area_reg = ar.async_get(hass)
    with contextlib.suppress(Exception):
        from homeassistant.helpers import entity_registry as er

        ent_reg = er.async_get(hass)
    return dev_reg, area_reg, ent_reg


def _area_name_by_id(area_reg: Any, area_id: str | None) -> str | None:
    if not area_reg or not area_id:
        return None
    area = area_reg.async_get_area(area_id)
    if area is None:
        return None
    name = getattr(area, "name", None)
    return str(name).strip() if isinstance(name, str) and name.strip() else None


def resolve_device_context(
    hass: HomeAssistant,
    *,
    device_id: str | None = None,
    satellite_id: str | None = None,
) -> tuple[str | None, str | None]:
    """Resolve `(area_name, satellite_entity_id)` from HA registries."""
    dev_reg, area_reg, ent_reg = _resolve_registries(hass)
    area_name: str | None = None
    satellite_entity_id: str | None = (
        satellite_id if isinstance(satellite_id, str) and satellite_id.strip() else None
    )

    if device_id and dev_reg is not None:
        dev = dev_reg.async_get(device_id)
        if dev is not None:
            area_name = _area_name_by_id(area_reg, getattr(dev, "area_id", None))

    if ent_reg is not None:
        if satellite_entity_id is None and device_id:
            entries = getattr(ent_reg, "entities", {})
            values = entries.values() if isinstance(entries, dict) else entries
            for ent_entry in values:
                eid = str(getattr(ent_entry, "entity_id", ""))
                if getattr(ent_entry, "device_id", None) == device_id and eid.startswith(
                    "assist_satellite."
                ):
                    satellite_entity_id = eid
                    break

        if area_name is None and satellite_entity_id:
            ent_entry = ent_reg.async_get(satellite_entity_id)
            if ent_entry is not None:
                area_name = _area_name_by_id(area_reg, getattr(ent_entry, "area_id", None))
                if area_name is None and getattr(ent_entry, "device_id", None) and dev_reg:
                    dev = dev_reg.async_get(ent_entry.device_id)
                    if dev is not None:
                        area_name = _area_name_by_id(area_reg, getattr(dev, "area_id", None))

    return area_name, satellite_entity_id


def _entity_area_name(entity_id: str, dev_reg: Any, area_reg: Any, ent_reg: Any) -> str | None:
    if ent_reg is None:
        return None
    ent_entry = ent_reg.async_get(entity_id)
    if ent_entry is None:
        return None
    area_id = getattr(ent_entry, "area_id", None)
    if area_id:
        return _area_name_by_id(area_reg, area_id)
    dev_id = getattr(ent_entry, "device_id", None)
    if dev_id and dev_reg is not None:
        dev = dev_reg.async_get(dev_id)
        if dev is not None:
            return _area_name_by_id(area_reg, getattr(dev, "area_id", None))
    return None


def extract_unsent_turns(chat_log: Any, *, already_sent_count: int = 0) -> list[dict[str, str]]:
    """Extract prior Tier-0 local turns from `chat_log.content` not yet sent to backend."""
    contents = getattr(chat_log, "content", None)
    if not isinstance(contents, list) or len(contents) <= 1:
        return []
    # Exclude the latest entry (the current user utterance being handled right now)
    prior = contents[:-1]
    if already_sent_count >= len(prior):
        return []
    unsent: list[dict[str, str]] = []
    for item in prior[already_sent_count:]:
        role = getattr(item, "role", None)
        text = getattr(item, "content", None)
        if role in ("user", "assistant") and isinstance(text, str) and text.strip():
            unsent.append({"role": role, "content": text.strip()})
    return unsent


def collect_ha_context(
    hass: HomeAssistant,
    *,
    device_id: str | None = None,
    satellite_id: str | None = None,
    chat_log: Any = None,
    already_sent_turns: int = 0,
) -> dict[str, Any] | None:
    """Collect area, satellite, weather, unsent Tier-0 turns, and exposed entities."""
    area_name, satellite_entity_id = resolve_device_context(
        hass, device_id=device_id, satellite_id=satellite_id
    )
    dev_reg, area_reg, ent_reg = _resolve_registries(hass)

    exposed_entities: list[dict[str, Any]] = []
    weather_summary: dict[str, Any] | None = None

    states_obj = getattr(hass, "states", None)
    all_states = (
        states_obj.async_all()
        if states_obj is not None and hasattr(states_obj, "async_all")
        else []
    )

    for st in all_states:
        eid = str(getattr(st, "entity_id", ""))
        if "." not in eid:
            continue
        domain = eid.split(".", 1)[0]
        state_val = str(getattr(st, "state", "unknown"))
        attrs = getattr(st, "attributes", {}) or {}

        if (
            domain == "weather"
            and weather_summary is None
            and state_val not in ("unavailable", "unknown")
        ):
            weather_summary = {
                "entity_id": eid,
                "state": state_val,
                "temperature": attrs.get("temperature"),
                "humidity": attrs.get("humidity"),
            }
            continue

        if domain in FORBIDDEN_HIGH_RISK_DOMAINS or domain not in EXPOSED_ALLOWED_DOMAINS:
            continue
        if not _should_expose_entity(hass, eid):
            continue

        safe_attrs = {k: attrs[k] for k in _SAFE_ATTR_KEYS if k in attrs}
        exposed_entities.append(
            {
                "entity_id": eid,
                "domain": domain,
                "name": str(attrs.get("friendly_name") or eid),
                "area_name": _entity_area_name(eid, dev_reg, area_reg, ent_reg),
                "state": state_val,
                "assumed_state": bool(attrs.get("assumed_state", False)),
                "attributes": safe_attrs,
            }
        )

    unsent_turns = extract_unsent_turns(chat_log, already_sent_count=already_sent_turns)

    if (
        area_name is None
        and satellite_entity_id is None
        and not exposed_entities
        and weather_summary is None
        and not unsent_turns
    ):
        return None

    return {
        "device_id": device_id,
        "area_name": area_name,
        "satellite_entity_id": satellite_entity_id,
        "weather": weather_summary,
        "exposed_entities": exposed_entities,
        "unsent_turns": unsent_turns,
    }


def _matches_target_state(
    state_obj: Any,
    *,
    domain: str,
    action: str,
    action_data: dict[str, Any],
) -> bool:
    if state_obj is None:
        return False
    cur_state = str(getattr(state_obj, "state", "")).lower()
    attrs = getattr(state_obj, "attributes", {}) or {}

    if action == "turn_on":
        if domain == "climate":
            return cur_state not in ("off", "unavailable", "unknown", "")
        return cur_state == "on"
    if action == "turn_off":
        return cur_state == "off"
    if action == "set_temperature":
        target = action_data.get("temperature")
        cur_temp = attrs.get("temperature")
        if target is None or cur_temp is None:
            return False
        try:
            return abs(float(cur_temp) - float(target)) < 0.05
        except TypeError, ValueError:
            return False
    if action == "set_hvac_mode":
        target_mode = str(action_data.get("hvac_mode") or "").lower()
        return cur_state == target_mode
    if action == "set_brightness_pct":
        target_pct = action_data.get("brightness_pct")
        if target_pct is None:
            return False
        target_val = int(target_pct)
        if target_val == 0:
            return cur_state == "off"
        if cur_state != "on":
            return False
        bri = attrs.get("brightness")
        if bri is None:
            return False
        cur_pct = round(float(bri) * 100 / 255)
        return abs(cur_pct - target_val) <= 1
    if action == "set_cover_position":
        target_pos = action_data.get("cover_position")
        cur_pos = attrs.get("current_position")
        if target_pos is None or cur_pos is None:
            return False
        return abs(int(cur_pos) - int(target_pos)) <= 1
    return False


class ControlExecutor:
    """Validates and executes `hermes_assist.control_request` actions locally inside HA."""

    def __init__(self, *, max_idempotency_entries: int = 64) -> None:
        self._max_entries = max_idempotency_entries
        self._completed_cache: OrderedDict[str, list[dict[str, Any]]] = OrderedDict()

    async def async_execute(
        self,
        hass: HomeAssistant,
        *,
        request_id: str,
        actions: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Execute actions with idempotency protection and 5-value status reporting."""
        if request_id and request_id in self._completed_cache:
            self._completed_cache.move_to_end(request_id)
            return list(self._completed_cache[request_id])

        results: list[dict[str, Any]] = []
        for action_spec in actions:
            if not isinstance(action_spec, dict):
                continue
            res = await self._execute_single(hass, action_spec)
            results.append(res)

        if request_id:
            self._completed_cache[request_id] = list(results)
            self._completed_cache.move_to_end(request_id)
            while len(self._completed_cache) > self._max_entries:
                self._completed_cache.popitem(last=False)

        return results

    async def _execute_single(
        self,
        hass: HomeAssistant,
        spec: dict[str, Any],
    ) -> dict[str, Any]:
        entity_id = str(spec.get("entity_id") or "").strip()
        action = str(spec.get("action") or "").strip()
        fallback_name = str(spec.get("name") or entity_id or "機器")

        if "." not in entity_id:
            return {
                "entity_id": entity_id,
                "name": fallback_name,
                "action": action,
                "status": "failed",
                "error": "invalid_entity",
            }

        domain = entity_id.split(".", 1)[0]
        if domain in FORBIDDEN_HIGH_RISK_DOMAINS or domain not in CONTROLLABLE_DOMAINS:
            return {
                "entity_id": entity_id,
                "name": fallback_name,
                "action": action,
                "status": "failed",
                "error": "not_allowed",
            }

        if not _should_expose_entity(hass, entity_id):
            return {
                "entity_id": entity_id,
                "name": fallback_name,
                "action": action,
                "status": "failed",
                "error": "not_allowed",
            }

        states_obj = getattr(hass, "states", None)
        before_obj = states_obj.get(entity_id) if states_obj is not None else None
        if before_obj is None:
            return {
                "entity_id": entity_id,
                "name": fallback_name,
                "action": action,
                "status": "failed",
                "error": "not_found",
            }

        before_state = str(getattr(before_obj, "state", "unknown"))
        attrs = getattr(before_obj, "attributes", {}) or {}
        name = str(attrs.get("friendly_name") or fallback_name)
        assumed_state = bool(attrs.get("assumed_state", False))

        if before_state.lower() == "unavailable":
            return {
                "entity_id": entity_id,
                "name": name,
                "action": action,
                "status": "failed",
                "before_state": before_state,
                "error": "unavailable",
            }

        # Validate action × domain × parameter bounds & map to HA service call
        service_call = self._build_service_call(domain, entity_id, action, spec, attrs)
        if service_call is None:
            return {
                "entity_id": entity_id,
                "name": name,
                "action": action,
                "status": "failed",
                "before_state": before_state,
                "error": "out_of_range",
            }
        svc_domain, svc_name, svc_data, report_value, report_hvac_mode = service_call

        # Pre-check `no_change` (skip for optimistic/IR assumed_state devices)
        if (
            not assumed_state
            and action not in ("press", "run_script")
            and domain != "scene"
            and _matches_target_state(before_obj, domain=domain, action=action, action_data=spec)
        ):
            return {
                "entity_id": entity_id,
                "name": name,
                "action": action,
                "status": "no_change",
                "value": report_value,
                "hvac_mode": report_hvac_mode,
                "before_state": before_state,
                "after_state": before_state,
            }

        # Subscribe to state_changed BEFORE invoking service so fast transitions aren't missed
        changed_event = asyncio.Event()
        unsub: Any = None
        bus = getattr(hass, "bus", None)
        if bus is not None and hasattr(bus, "async_listen"):

            def _on_state_changed(event: Any) -> None:
                data = getattr(event, "data", {}) or {}
                if data.get("entity_id") != entity_id:
                    return
                new_state = data.get("new_state")
                if new_state is not None and (
                    str(getattr(new_state, "state", "")).lower() == "unavailable"
                    or _matches_target_state(
                        new_state, domain=domain, action=action, action_data=spec
                    )
                ):
                    changed_event.set()

            unsub = bus.async_listen("state_changed", _on_state_changed)

        try:
            await hass.services.async_call(svc_domain, svc_name, svc_data, blocking=True)
        except Exception as err:
            _LOGGER.warning("HA service call %s.%s failed: %s", svc_domain, svc_name, err)
            if callable(unsub):
                unsub()
            return {
                "entity_id": entity_id,
                "name": name,
                "action": action,
                "status": "failed",
                "value": report_value,
                "hvac_mode": report_hvac_mode,
                "before_state": before_state,
                "error": type(err).__name__,
            }

        try:
            # Optimistic/IR/fire-and-forget actions return `accepted` immediately
            if assumed_state or action in ("press", "run_script") or domain == "scene":
                return {
                    "entity_id": entity_id,
                    "name": name,
                    "action": action,
                    "status": "accepted",
                    "value": report_value,
                    "hvac_mode": report_hvac_mode,
                    "before_state": before_state,
                }

            # Check immediate state right after blocking service call
            after_obj = states_obj.get(entity_id) if states_obj is not None else None
            if after_obj is not None:
                after_str = str(getattr(after_obj, "state", ""))
                if after_str.lower() == "unavailable":
                    return {
                        "entity_id": entity_id,
                        "name": name,
                        "action": action,
                        "status": "failed",
                        "value": report_value,
                        "hvac_mode": report_hvac_mode,
                        "before_state": before_state,
                        "after_state": after_str,
                        "error": "unavailable",
                    }
                if _matches_target_state(after_obj, domain=domain, action=action, action_data=spec):
                    return {
                        "entity_id": entity_id,
                        "name": name,
                        "action": action,
                        "status": "confirmed",
                        "value": report_value,
                        "hvac_mode": report_hvac_mode,
                        "before_state": before_state,
                        "after_state": after_str,
                    }

            # Domain-specific wait window for async state transition
            wait_sec = 0.4 if domain in _FAST_DOMAINS else 0.8
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(changed_event.wait(), timeout=wait_sec)

            after_obj = states_obj.get(entity_id) if states_obj is not None else None
            after_str = str(getattr(after_obj, "state", "")) if after_obj is not None else ""
            if after_str.lower() == "unavailable":
                status = "failed"
            elif _matches_target_state(after_obj, domain=domain, action=action, action_data=spec):
                status = "confirmed"
            elif domain == "cover":
                status = "accepted"
            else:
                status = "unknown"

            return {
                "entity_id": entity_id,
                "name": name,
                "action": action,
                "status": status,
                "value": report_value,
                "hvac_mode": report_hvac_mode,
                "before_state": before_state,
                "after_state": after_str or None,
            }
        finally:
            if callable(unsub):
                unsub()

    @staticmethod
    def _build_service_call(
        domain: str,
        entity_id: str,
        action: str,
        spec: dict[str, Any],
        attrs: dict[str, Any],
    ) -> tuple[str, str, dict[str, Any], Any, str | None] | None:
        if action == "turn_on":
            if domain not in (
                "light",
                "switch",
                "climate",
                "fan",
                "media_player",
                "input_boolean",
                "scene",
            ):
                return None
            return (domain, "turn_on", {"entity_id": entity_id}, "on", None)

        if action == "turn_off":
            if domain not in (
                "light",
                "switch",
                "climate",
                "fan",
                "media_player",
                "input_boolean",
            ):
                return None
            return (domain, "turn_off", {"entity_id": entity_id}, "off", None)

        if action == "set_temperature":
            if domain != "climate":
                return None
            raw_temp = spec.get("temperature")
            if raw_temp is None:
                return None
            try:
                temp = float(raw_temp)
            except TypeError, ValueError:
                return None
            min_t = max(16.0, float(attrs.get("min_temp", 16.0)))
            max_t = min(32.0, float(attrs.get("max_temp", 32.0)))
            if temp < min_t or temp > max_t:
                return None
            svc_data: dict[str, Any] = {"entity_id": entity_id, "temperature": temp}
            hvac_mode = spec.get("hvac_mode")
            if isinstance(hvac_mode, str) and hvac_mode.lower() in _HVAC_MODES:
                svc_data["hvac_mode"] = hvac_mode.lower()
            return (
                "climate",
                "set_temperature",
                svc_data,
                temp,
                str(svc_data.get("hvac_mode")) if "hvac_mode" in svc_data else None,
            )

        if action == "set_hvac_mode":
            if domain != "climate":
                return None
            mode = str(spec.get("hvac_mode") or "").lower()
            if mode not in _HVAC_MODES:
                return None
            supported = attrs.get("hvac_modes")
            if isinstance(supported, list) and supported and mode not in supported:
                return None
            return (
                "climate",
                "set_hvac_mode",
                {"entity_id": entity_id, "hvac_mode": mode},
                mode,
                mode,
            )

        if action == "set_brightness_pct":
            if domain != "light":
                return None
            raw_pct = spec.get("brightness_pct")
            if raw_pct is None:
                return None
            try:
                pct = int(raw_pct)
            except TypeError, ValueError:
                return None
            if pct < 0 or pct > 100:
                return None
            if pct == 0:
                return ("light", "turn_off", {"entity_id": entity_id}, 0, None)
            return (
                "light",
                "turn_on",
                {"entity_id": entity_id, "brightness_pct": pct},
                pct,
                None,
            )

        if action == "set_cover_position":
            if domain != "cover":
                return None
            raw_pos = spec.get("cover_position")
            if raw_pos is None:
                return None
            try:
                pos = int(raw_pos)
            except TypeError, ValueError:
                return None
            if pos < 0 or pos > 100:
                return None
            return (
                "cover",
                "set_cover_position",
                {"entity_id": entity_id, "position": pos},
                pos,
                None,
            )

        if action == "press":
            if domain != "button":
                return None
            return ("button", "press", {"entity_id": entity_id}, None, None)

        if action == "run_script":
            if domain != "script":
                return None
            return ("script", "turn_on", {"entity_id": entity_id}, None, None)

        return None


def is_quiet_hours(
    now: datetime | None = None,
    *,
    quiet_start: int = 23,
    quiet_end: int = 7,
) -> bool:
    """Return True if `now` (in JST) falls within quiet hours."""
    current = (now or datetime.now(JST)).astimezone(JST)
    hour = current.hour
    if quiet_start == quiet_end:
        return False
    if quiet_start > quiet_end:
        return hour >= quiet_start or hour < quiet_end
    return quiet_start <= hour < quiet_end


def _satellite_is_idle_for(
    hass: HomeAssistant,
    satellite_entity_id: str,
    *,
    now: datetime,
    min_idle_seconds: float,
) -> bool:
    states_obj = getattr(hass, "states", None)
    if states_obj is None:
        return False
    sat_state = states_obj.get(satellite_entity_id)
    if sat_state is None:
        return False
    if str(getattr(sat_state, "state", "")).lower() != "idle":
        return False
    last_changed = getattr(sat_state, "last_changed", None)
    if not isinstance(last_changed, datetime):
        return False
    if last_changed.tzinfo is None:
        last_changed = last_changed.replace(tzinfo=now.tzinfo)
    return (now - last_changed) >= timedelta(seconds=min_idle_seconds)


async def async_check_and_notify_jobs_once(
    hass: HomeAssistant,
    client: HermesAPIClient,
    *,
    now: datetime | None = None,
    quiet_start: int = 23,
    quiet_end: int = 7,
    min_idle_seconds: float = 3.0,
) -> list[str]:
    """Fetch unnotified completed jobs and announce them when satellite is idle >=3s & daytime."""
    current = (now or datetime.now(JST)).astimezone(JST)
    if is_quiet_hours(current, quiet_start=quiet_start, quiet_end=quiet_end):
        return []

    try:
        jobs = await client.async_get_job_notifications()
    except Exception as err:
        _LOGGER.debug("Failed to poll job notifications: %s", err)
        return []

    announced_ids: list[str] = []
    for job in jobs:
        if not isinstance(job, dict):
            continue
        job_id = str(job.get("id") or "")
        sat_id = str(job.get("satellite_entity_id") or "")
        summary = str(job.get("summary_speech") or "").strip()
        if not job_id or not sat_id or not summary:
            continue
        if not _satellite_is_idle_for(hass, sat_id, now=current, min_idle_seconds=min_idle_seconds):
            continue
        try:
            await hass.services.async_call(
                "assist_satellite",
                "announce",
                {"entity_id": sat_id, "message": summary},
                blocking=True,
            )
            await client.async_ack_job_notification(job_id=job_id)
            announced_ids.append(job_id)
        except Exception as err:
            _LOGGER.warning("Failed to announce job %s on %s: %s", job_id, sat_id, err)

    return announced_ids


class JobNotificationWatcher:
    """Lightweight background poller that wakes up when a job is delegated."""

    def __init__(
        self,
        hass: HomeAssistant,
        client: HermesAPIClient,
        *,
        poll_interval: float = 3.0,
        quiet_start: int = 23,
        quiet_end: int = 7,
        min_idle_seconds: float = 3.0,
    ) -> None:
        self._hass = hass
        self._client = client
        self._poll_interval = poll_interval
        self._quiet_start = quiet_start
        self._quiet_end = quiet_end
        self._min_idle_seconds = min_idle_seconds
        self._task: asyncio.Task[None] | None = None
        self._pending_watch_cycles = 0

    def notify_job_delegated(self) -> None:
        """Ensure background watcher is running for newly delegated jobs."""
        self._pending_watch_cycles = max(self._pending_watch_cycles, 120)
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._watch_loop(), name="hermes-assist-job-notifier")

    async def _watch_loop(self) -> None:
        try:
            while self._pending_watch_cycles > 0:
                await asyncio.sleep(self._poll_interval)
                self._pending_watch_cycles -= 1
                await async_check_and_notify_jobs_once(
                    self._hass,
                    self._client,
                    quiet_start=self._quiet_start,
                    quiet_end=self._quiet_end,
                    min_idle_seconds=self._min_idle_seconds,
                )
        except asyncio.CancelledError:
            return

    async def async_stop(self) -> None:
        """Stop the background watcher cleanly."""
        if self._task is not None and not self._task.done():
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        self._task = None
