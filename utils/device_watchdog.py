"""Read-only physical-infrastructure watchdog primitives.

This module deliberately does not use ServiceException or the project's
software-error registry.  Device conditions have their own persistent
open/solved lifecycle and are suitable for a human-maintenance inventory.
"""

from __future__ import annotations

import copy
import json
import math
import os
import tempfile
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

import requests
from utils.device_connectivity import KINDS as CONNECTIVITY_KINDS, migrate as migrate_connectivity, evaluate as evaluate_connectivity


STATE_RELATIVE_PATH = "system/device_watchdog_state.json"
INCIDENTS_RELATIVE_PATH = "system/device_watchdog_incidents.json"
MANUAL_STATE_RELATIVE_PATH = "system/device_watchdog_manual_state.json"
SOLVED_RELATIVE_PATH = "data/logs/device_watchdog/solved_incidents.jsonl"
DIGEST_RELATIVE_PATH = "data/logs/device_watchdog/digest.jsonl"
BOILER_UNKNOWN_CHECKS = 3
BOILER_UNKNOWN_SECONDS = 120


def now_iso(now: datetime | None = None) -> str:
    """Return a timezone-aware local ISO timestamp."""
    return (now or datetime.now().astimezone()).isoformat(timespec="seconds")


def parse_time(value: Any) -> datetime | None:
    if value is None or str(value).strip().lower() in {"", "none", "null"}:
        return None
    text = str(value).strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        for fmt in ("%Y-%m-%d-%H-%M-%S", "%Y-%m-%dT%H:%M:%S"):
            try:
                parsed = datetime.strptime(text.split(".")[0], fmt)
                break
            except ValueError:
                parsed = None
        if parsed is None:
            return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone()


def age_minutes(value: Any, now: datetime) -> float | None:
    parsed = parse_time(value)
    if parsed is None:
        return None
    return max(0.0, (now.astimezone() - parsed).total_seconds() / 60.0)


def read_json(path: str, default: Any) -> Any:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return copy.deepcopy(default)


def atomic_write_json(path: str, data: Any) -> None:
    """Persist a complete JSON document without exposing partial writes."""
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    descriptor, temporary_path = tempfile.mkstemp(
        prefix=".device-watchdog-", suffix=".json", dir=directory, text=True
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, ensure_ascii=False, sort_keys=True)
            handle.write("\n")
        os.replace(temporary_path, path)
    except Exception:
        try:
            os.unlink(temporary_path)
        except OSError:
            pass
        raise


def append_ndjson(path: str, record: dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")


def last_ndjson_record(path: str) -> dict[str, Any] | None:
    """Read the final valid NDJSON record without loading a full log."""
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            end = handle.tell()
            block_size = 8192
            remainder = b""
            while end > 0:
                size = min(block_size, end)
                end -= size
                handle.seek(end)
                remainder = handle.read(size) + remainder
                lines = remainder.splitlines()
                if end > 0:
                    remainder = lines.pop(0) if lines else b""
                for line in reversed(lines):
                    try:
                        value = json.loads(line.decode("utf-8"))
                        return value if isinstance(value, dict) else None
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        continue
    except OSError:
        return None
    return None


def battery_observation(
    raw: Any,
    low_battery: Any,
    *,
    configured_scale: str = "unknown",
    zero_is_unknown: bool = False,
) -> dict[str, Any]:
    """Preserve raw battery units and normalize only when the scale is known.

    Values above 100 establish the common 0..200 half-percent convention. A
    value at or below 100 is intrinsically ambiguous and must not be guessed.
    """
    numeric: float | None
    try:
        numeric = float(raw) if raw is not None else None
    except (TypeError, ValueError):
        numeric = None

    scale = configured_scale
    if numeric is not None and configured_scale == "unknown" and numeric > 100:
        scale = "half_percent_200"

    normalized: float | None = None
    invalid = False
    uninitialized = bool(zero_is_unknown and numeric == 0 and low_battery is not True)
    if numeric is not None:
        if scale == "percent_100":
            invalid = not 0 <= numeric <= 100
            normalized = numeric if not invalid and not uninitialized else None
        elif scale in {"half_percent_200", "conservative_half_percent_200"}:
            invalid = not 0 <= numeric <= 200
            normalized = numeric / 2 if not invalid and not uninitialized else None
        elif numeric < 0 or numeric > 200:
            invalid = True

    return {
        "battery_raw": numeric,
        "battery_scale": scale,
        "battery_percent": normalized,
        "low_battery": low_battery is True,
        "battery_invalid": invalid,
        "battery_uninitialized": uninitialized,
        "battery_zero_is_unknown": zero_is_unknown,
    }


def apply_battery_scale_learning(
    devices: list[dict[str, Any]],
    incidents: dict[str, Any],
    config: dict[str, Any],
    now: datetime,
) -> None:
    """Refine ambiguous 0..100/0..200 battery readings without human setup.

    Values above 100 prove a half-percent scale. Otherwise, after the learning
    window, use a conservative half-percent conversion: it can alert early for
    a 0..100 device but cannot mistake a low 0..200 reading for a safe value.
    """
    battery_config = config.get("battery_scales", {})
    learning_days = int(battery_config.get("learning_days", 7))
    minimum_samples = int(battery_config.get("learning_min_samples", 12))
    learning = incidents.setdefault("battery_scale_learning", {})
    for device in devices:
        facts = device.get("facts", {})
        battery = facts.get("battery")
        if not isinstance(battery, dict) or battery.get("battery_raw") is None:
            continue
        device_id = device["device_id"]
        raw = battery["battery_raw"]
        record = learning.setdefault(device_id, {
            "first_observed_at": now_iso(now), "samples": 0,
            "max_raw": raw, "min_raw": raw,
        })
        record["samples"] += 1
        record["last_observed_at"] = now_iso(now)
        record["max_raw"] = max(float(record["max_raw"]), raw)
        record["min_raw"] = min(float(record["min_raw"]), raw)

        scale = battery.get("battery_scale", "unknown")
        confidence = "configured" if scale in {"percent_100", "half_percent_200"} else "learning"
        if raw > 100 or record["max_raw"] > 100:
            scale = "half_percent_200"
            confidence = "confirmed_from_raw_above_100"
        elif scale == "unknown":
            first_seen = parse_time(record["first_observed_at"])
            elapsed_days = (now.astimezone() - first_seen).total_seconds() / 86400 if first_seen else 0
            if record["samples"] >= minimum_samples and elapsed_days >= learning_days:
                scale = "conservative_half_percent_200"
                confidence = "conservative_after_learning_window"

        learned = battery_observation(
            raw,
            battery.get("low_battery"),
            configured_scale=scale,
            zero_is_unknown=battery.get("battery_zero_is_unknown", False),
        )
        learned["battery_scale_confidence"] = confidence
        learned["battery_scale_learning"] = {
            "samples": record["samples"], "max_raw": record["max_raw"],
            "min_raw": record["min_raw"], "first_observed_at": record["first_observed_at"],
        }
        facts["battery"] = learned


def classify_zigbee(raws: Iterable[dict[str, Any]]) -> tuple[str, str]:
    """Return profile and display category for a physical deCONZ device."""
    manufacturers = {
        str(raw.get("manufacturername", "")).casefold() for raw in raws
    }
    models = {str(raw.get("modelid", "")).casefold() for raw in raws}
    types = {str(raw.get("type", "")) for raw in raws}
    if any("danfoss" in manufacturer for manufacturer in manufacturers) or any(model.startswith("etrv") for model in models):
        return "critical_danfoss_valve", "danfoss_valve"
    if "ikea of sweden" in manufacturers and any("parasoll" in model for model in models):
        return "parasoll", "parasoll"
    if "ZHAPresence" in types:
        return "zigbee", "presence_sensor"
    if any("aqara" in manufacturer for manufacturer in manufacturers):
        return "zigbee", "aqara_sensor"
    if "_tze284_xpvamyfz" in manufacturers:
        return "zigbee", "nous_sensor"
    return "zigbee", "zigbee_device"


def validate_measurements(values: dict[str, Any]) -> list[dict[str, str]]:
    """Flag only impossible values; operational ranges remain device-specific."""
    issues: list[dict[str, str]] = []
    ranges = {
        "temperature_c": (-40.0, 100.0),
        "humidity_percent": (0.0, 100.0),
        "battery_percent": (0.0, 100.0),
        "voltage_v": (180.0, 260.0),
        "frequency_hz": (45.0, 55.0),
    }
    for field, value in values.items():
        if value is None:
            continue
        try:
            numeric = float(value)
        except (TypeError, ValueError):
            issues.append({"field": field, "message": f"{field} is not numeric"})
            continue
        if not math.isfinite(numeric):
            issues.append({"field": field, "message": f"{field} is not finite"})
            continue
        if field in ranges:
            low, high = ranges[field]
            if not low <= numeric <= high:
                issues.append({"field": field, "message": f"{field}={numeric:g} outside {low:g}..{high:g}"})
    return issues


def policy_for(device: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    profile_name = device.get("profile", "infrastructure")
    profile = copy.deepcopy(config.get("profiles", {}).get(profile_name, {}))
    override = config.get("overrides", {}).get(device["device_id"], {})
    profile.update(override.get("policy", {}))
    if "class" in override:
        profile["class"] = override["class"]
    # Parasolls are maintenance-only, including when reading older deployments'
    # critical profile/overrides. Battery urgency must not bypass this policy.
    if profile_name == "parasoll":
        profile["class"] = "revision"
    if profile.get("critical_when_heating_on") and (device.get("facts", {}) or {}).get("heating_on") is not True:
        profile["class"] = "revision"
    return profile


def trv_placement(setup: dict[str, Any], resource_ids: Iterable[str]) -> str:
    """Resolve TRV IDs using the effective setup and authoritative registry names."""
    resource_ids = {str(value) for value in resource_ids}
    placements = []
    for room_id, room in setup.get("rooms", {}).items():
        assigned = room.get("thermostats")
        if isinstance(assigned, bool) or assigned is None:
            continue
        if isinstance(assigned, str):
            assigned = assigned.split(";")
        elif isinstance(assigned, int):
            assigned = [assigned]
        if not isinstance(assigned, (list, tuple)):
            continue
        matches = sorted(resource_ids.intersection(str(value).strip() for value in assigned))
        if matches:
            placements.append(f"{room.get('name') or room_id} (TRV {', '.join(matches)})")
    if placements:
        return "; ".join(placements)
    return "Unassigned in room configuration" + (
        f" (TRV {', '.join(sorted(resource_ids))})" if resource_ids else ""
    )


def hardware_type_for(device: dict[str, Any]) -> str:
    """Return a short user-facing hardware descriptor for tables and email."""
    explicit = device.get("hardware_type") or (device.get("facts", {}) or {}).get("hardware_type")
    if explicit:
        return str(explicit)
    categories = {
        "tuya_pump": "Tuya smart plug",
        "zigbee_gateway": "deCONZ Zigbee gateway",
        "heatmeter": "Modbus heat meter",
        "shelly": "Shelly device",
        "boiler_power_plug": "Shelly Plug M Gen3",
        "radiator_temperature": "DS18B20 via Shelly",
        "weather_station": "WS90 weather station",
        "electricity_meter": "HomeWizard Energy P1",
        "gas_meter": "Gas pulse meter",
        "presence_sensor": "Zigbee presence sensor",
        "aqara_sensor": "Aqara Zigbee sensor",
        "nous_sensor": "Nous Zigbee sensor",
        "collector": "Infrastructure collector",
        "log_backed_infrastructure": "Physical-infrastructure reporter",
    }
    return categories.get(str(device.get("category", "")), str(device.get("category", "unknown")).replace("_", " "))


def issue(
    device: dict[str, Any],
    kind: str,
    message: str,
    policy: dict[str, Any],
    *,
    severity: str | None = None,
    evidence: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "incident_id": f"{device['device_id']}:{kind}",
        "device_id": device["device_id"],
        "device_name": device.get("name", device["device_id"]),
        "category": device.get("category", "unknown"),
        "hardware_type": hardware_type_for(device),
        "placement": device.get("placement"),
        "kind": kind,
        "class": severity or policy.get("class", "revision"),
        "message": message,
        "open_after_runs": int(policy.get("open_after_runs", 1)),
        "evidence": evidence or {},
        "dependencies": list(device.get("dependencies") or []),
    }


def candidates_for(device: dict[str, Any], config: dict[str, Any], now: datetime) -> list[dict[str, Any]]:
    """Turn one normalized read-only observation into candidate conditions."""
    policy = policy_for(device, config)
    facts = device.get("facts", {})
    candidates: list[dict[str, Any]] = []
    if device.get("profile") == "boiler_power_plug":
        if not facts.get("armed"):
            return []
        if facts.get("collection_error") or facts.get("reachable") is False or facts.get("output_on") is None:
            candidate = issue(
                device, "state_unknown",
                f"Cannot verify relay state: {facts.get('collection_error') or 'no valid output state'}",
                policy,
                evidence={"last_seen_at": facts.get("last_seen_at")},
            )
            candidate["open_after_runs"] = BOILER_UNKNOWN_CHECKS
            return [candidate]
        if facts.get("switch_errors"):
            return [issue(device, "switch_fault", "Shelly protection fault: " +
                          ", ".join(str(error) for error in facts["switch_errors"]), policy)]
        if facts["output_on"] is False and not facts.get("rain_off_expected"):
            source = facts.get("switch_source") or "unknown"
            return [issue(
                device, "output_off", f"Relay output is OFF (last source: {source})",
                policy,
                evidence={
                    "source": source,
                    "errors": facts.get("switch_errors") or [],
                    "measurements": facts.get("measurements") or {},
                },
            )]
        return []
    if facts.get("incomplete_interview"):
        candidates.append(issue(
            device,
            "incomplete_interview",
            "deCONZ knows the IEEE address but exposes no sensor/light resources; the Zigbee interview is incomplete",
            policy,
            evidence={"ieee_address": facts.get("ieee_address")},
        ))
    temporary_battery = facts.get("temporary_nonrechargeable_battery")
    if temporary_battery:
        candidate = issue(
            device,
            "temporary_battery",
            "Temporary non-rechargeable battery installed; restore the rechargeable battery after charging",
            policy,
            severity="revision",
            evidence=temporary_battery if isinstance(temporary_battery, dict) else {},
        )
        candidate["open_after_runs"] = 1
        candidate["dependencies"] = []
        candidates.append(candidate)
    error = facts.get("collection_error")
    if error:
        candidates.append(issue(device, "unreachable", str(error), policy))
        return candidates

    if facts.get("reachable") is False:
        candidates.append(issue(device, "unreachable", "Device reports unreachable", policy))
    if facts.get("service_active") is False:
        candidates.append(issue(device, "service_down", "The required continuous service is not active", policy))

    stale_after = policy.get("stale_after_minutes")
    last_seen = facts.get("last_seen_at")
    if stale_after is not None and last_seen:
        age = age_minutes(last_seen, now)
        if age is not None and age > float(stale_after):
            candidates.append(issue(
                device, "stale", f"Last seen {age:.0f} minutes ago", policy,
                evidence={"last_seen_at": last_seen, "age_minutes": round(age, 1)},
            ))

    battery = facts.get("battery", {})
    if config.get("connectivity", {}).get("enabled"):
        measurement_limit = policy.get("measurement_stale_after_minutes", policy.get("stale_after_minutes"))
        for field, measured_at in facts.get("measurement_updated_at", {}).items():
            measured_age = age_minutes(measured_at, now)
            if measurement_limit is not None and measured_age is not None and measured_age >= float(measurement_limit):
                candidates.append(issue(
                    device, f"measurement_stale_{field}",
                    f"{field} last reported {measured_age:.0f} minutes ago (limit {measurement_limit})",
                    policy, severity="revision", evidence={"measurement": field, "last_updated_at": measured_at},
                ))
    if battery.get("battery_invalid"):
        candidates.append(issue(device, "invalid_battery", "Battery value is outside its configured raw range", policy, evidence=battery))
    battery_percent = battery.get("battery_percent")
    critical_battery = policy.get("battery_critical_percent")
    trv_battery = device.get("profile") == "critical_danfoss_valve"
    warning_severity = "revision" if trv_battery else None
    low_battery_flag = battery.get("low_battery") and (
        device.get("profile") != "parasoll"
        or battery_percent is None
        or critical_battery is None
        or battery_percent <= float(critical_battery)
    )
    if low_battery_flag:
        # A quantified TRV warning above the critical threshold is maintenance,
        # not critical merely because the valve itself is heating-critical.
        # With no usable percentage, retain a genuine hardware low-battery alarm.
        flag_severity = warning_severity if trv_battery and (
            critical_battery is None
            or (battery_percent is not None and battery_percent > float(critical_battery))
        ) else None
        candidates.append(issue(device, "low_battery", "Device reports low battery", policy, severity=flag_severity, evidence=battery))
    warning_battery = policy.get("battery_warning_percent")
    if battery_percent is not None:
        if critical_battery is not None and battery_percent <= float(critical_battery):
            candidates.append(issue(device, "low_battery", f"Battery is {battery_percent:g}%", policy, evidence=battery))
        elif warning_battery is not None and battery_percent <= float(warning_battery):
            candidates.append(issue(device, "low_battery", f"Battery is {battery_percent:g}%", policy, severity=warning_severity, evidence=battery))

    event_after = policy.get("event_after_minutes")
    last_event = facts.get("last_event_at")
    if event_after is not None:
        event_age = age_minutes(last_event, now)
        if event_age is None or event_age > float(event_after):
            description = "No expected event has ever been recorded" if event_age is None else f"No expected event for {event_age:.0f} minutes"
            candidates.append(issue(device, "event_stalled", description, policy, evidence={"last_event_at": last_event, "age_minutes": event_age}))

    for measurement_issue in validate_measurements(facts.get("measurements", {})):
        candidates.append(issue(device, f"invalid_{measurement_issue['field']}", measurement_issue["message"], policy))
    return candidates


def initial_incident_state() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "active": {},
        "pending": {},
        "known_devices": {},
        "boiler_plug_armed": {},
        "battery_scale_learning": {},
        "pending_resolution_notifications": {},
        "digest_sent_for": None,
        "digest_checked_for": None,
        "digest_last_incident_inventory": None,
        "heating_reminder_checked_for": None,
        "heating_reminder_sent_for": None,
    }


def arm_boiler_plugs(
    devices: list[dict[str, Any]], state: dict[str, Any], now: datetime
) -> None:
    """Latch monitoring after the first confirmed ON observation, across restarts."""
    armed = state.setdefault("boiler_plug_armed", {})
    for device in devices:
        if device.get("profile") != "boiler_power_plug":
            continue
        device_id = device["device_id"]
        facts = device.setdefault("facts", {})
        if facts.get("output_on") is True and device_id not in armed:
            armed[device_id] = now_iso(now)
        facts["armed"] = device_id in armed


def update_incidents(
    previous: dict[str, Any],
    devices: list[dict[str, Any]],
    config: dict[str, Any],
    now: datetime,
    *,
    scope_device_ids: set[str] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    """Advance persistent incident state and return opened/solved transitions."""
    state = copy.deepcopy(previous or initial_incident_state())
    state.setdefault("active", {})
    state.setdefault("pending", {})
    state.setdefault("known_devices", {})
    # Reclassify persisted Parasoll incidents even during a partial boiler scan
    # or unavailable collector. Keep their identity/history and delivery markers.
    for incident in state["active"].values():
        known = state["known_devices"].get(incident.get("device_id"), {})
        if incident.get("category") == "parasoll" or known.get("profile") == "parasoll":
            incident["class"] = "revision"
    connectivity_enabled = config.get("connectivity", {}).get("enabled", False)
    state["resolution_only_if_notified"] = config.get("connectivity", {}).get("resolution_only_if_notified", False)
    if connectivity_enabled and scope_device_ids is None:
        migrate_connectivity(state, devices, now)
    active = state["active"]
    previous_classes = {identifier: entry.get("class") for identifier, entry in active.items()}
    pending = state["pending"]
    current_candidates: dict[str, dict[str, Any]] = {}
    current_device_ids = {
        device["device_id"] for device in devices
        if not (device.get("facts", {}) or {}).get("manual_only")
    }
    by_id = {device["device_id"]: device for device in devices}
    unavailable = {
        device["device_id"] for device in devices
        if device.get("facts", {}).get("collection_error")
        or device.get("facts", {}).get("inventory_complete") is False
    }
    # Collector -> host -> peripheral dependencies must preserve uncertainty
    # transitively, not manufacture missing peripherals during a source outage.
    dependency_devices = list(state["known_devices"].values()) + devices
    while True:
        blocked_ids = {
            device["device_id"] for device in dependency_devices
            if set(device.get("dependencies") or []).intersection(unavailable)
        }
        if blocked_ids.issubset(unavailable):
            break
        unavailable.update(blocked_ids)
    may_resolve_connectivity = set()

    def connectivity_candidate(device, absent=False):
        existing = active.get(f"{device['device_id']}:connectivity")
        if existing:
            existing["class"] = policy_for(device, config).get("class", "revision")
        blocked = bool(set(device.get("dependencies") or []).intersection(unavailable))
        candidate, may_resolve = evaluate_connectivity(
            state, device, policy_for(device, config), now,
            absent=absent, blocked=blocked,
        )
        tracking = state["connectivity_tracking"][device["device_id"]]
        tracking["status"] = device["facts"].get("connectivity_status", "unknown")
        tracking["name"] = device.get("name", device["device_id"])
        tracking["hardware_type"] = hardware_type_for(device)
        tracking["last_seen_at"] = device["facts"].get("last_seen_at")
        if may_resolve:
            may_resolve_connectivity.add(device["device_id"])
        if candidate:
            entry = issue(device, "connectivity", candidate["message"], policy_for(device, config), evidence=candidate["evidence"])
            entry["open_after_runs"] = 1
            current_candidates[entry["incident_id"]] = entry

    for device in devices:
        if not (device.get("facts", {}) or {}).get("manual_only"):
            state["known_devices"][device["device_id"]] = {
                key: copy.deepcopy(device.get(key))
                for key in ("device_id", "name", "category", "profile", "hardware_type", "dependencies", "placement")
            }
            state["known_devices"][device["device_id"]]["facts"] = {
                "heating_on": device.get("facts", {}).get("heating_on"),
            }
        managed = connectivity_enabled and device.get("profile") != "boiler_power_plug" and not device.get("facts", {}).get("manual_only")
        if managed:
            connectivity_candidate(device)
        for candidate in candidates_for(device, config, now):
            if connectivity_enabled and candidate["kind"] != "temporary_battery" and set(device.get("dependencies") or []).intersection(unavailable):
                continue
            if managed and candidate["kind"] in CONNECTIVITY_KINDS:
                continue
            if managed and candidate["kind"].startswith("measurement_stale_"):
                if f"{device['device_id']}:connectivity" in current_candidates or f"{device['device_id']}:connectivity" in active:
                    continue
                candidate["open_after_runs"] = 1
            current_candidates[candidate["incident_id"]] = candidate

    # A known device absent from a successful collection is a disappearance.
    gateway_down = {
        candidate["device_id"] for candidate in current_candidates.values()
        if candidate["kind"] == "unreachable"
    }
    for device_id, known in state["known_devices"].items():
        if scope_device_ids is not None and device_id not in scope_device_ids:
            continue
        if device_id in current_device_ids:
            continue
        if connectivity_enabled and known.get("profile") != "boiler_power_plug":
            connectivity_candidate(known, absent=True)
            continue
        if set(known.get("dependencies") or []).intersection(gateway_down):
            continue
        policy = policy_for(known, config)
        missing = issue(known, "missing", "Known device was absent from the latest inventory", policy)
        current_candidates[missing["incident_id"]] = missing

    opened: list[dict[str, Any]] = []
    for incident_id, candidate in current_candidates.items():
        if incident_id in active:
            if candidate["kind"] == "state_unknown":
                active[incident_id].pop("healthy_since", None)
                active[incident_id].pop("healthy_runs", None)
            active[incident_id].update({
                "last_seen_at": now_iso(now),
                "message": candidate["message"],
                "evidence": candidate["evidence"],
                "class": candidate["class"],
                "hardware_type": candidate["hardware_type"],
                "device_name": candidate["device_name"],
                "placement": candidate.get("placement"),
            })
            continue
        tracker = pending.get(incident_id, {"runs": 0, "first_seen_at": now_iso(now)})
        tracker["runs"] += 1
        tracker["last_seen_at"] = now_iso(now)
        tracker["candidate"] = candidate
        unknown_age = age_minutes(tracker["first_seen_at"], now) or 0
        unknown_waiting = (candidate["kind"] == "state_unknown"
                           and unknown_age * 60 < BOILER_UNKNOWN_SECONDS)
        if tracker["runs"] >= candidate["open_after_runs"] and not unknown_waiting:
            incident = {
                **candidate,
                "status": "active",
                "first_seen_at": tracker["first_seen_at"],
                "last_seen_at": now_iso(now),
                "opened_at": now_iso(now),
                "immediate_notification_sent_at": None,
            }
            active[incident_id] = incident
            pending.pop(incident_id, None)
            opened.append(copy.deepcopy(incident))
        else:
            pending[incident_id] = tracker

    solved: list[dict[str, Any]] = []
    unknown_device_ids = {
        candidate["device_id"] for candidate in current_candidates.values()
        if candidate["kind"] == "state_unknown"
    }
    for incident_id in list(pending):
        pending_device_id = pending[incident_id].get("candidate", {}).get("device_id")
        if scope_device_ids is not None and pending_device_id not in scope_device_ids:
            continue
        if incident_id not in current_candidates:
            pending.pop(incident_id, None)
    for incident_id, incident in list(active.items()):
        if scope_device_ids is not None and incident["device_id"] not in scope_device_ids:
            continue
        if incident_id in current_candidates:
            continue
        if incident.get("kind") == "state_unknown":
            facts = by_id.get(incident["device_id"], {}).get("facts", {})
            healthy = (facts.get("reachable") is True
                       and type(facts.get("output_on")) is bool
                       and not facts.get("collection_error")
                       and not set(incident.get("dependencies") or []).intersection(unavailable))
            if not healthy:
                incident.pop("healthy_since", None)
                incident.pop("healthy_runs", None)
                continue
            incident.setdefault("healthy_since", now_iso(now))
            incident["healthy_runs"] = incident.get("healthy_runs", 0) + 1
            healthy_age = age_minutes(incident["healthy_since"], now) or 0
            if (incident["healthy_runs"] < BOILER_UNKNOWN_CHECKS
                    or healthy_age * 60 < BOILER_UNKNOWN_SECONDS):
                continue
        if connectivity_enabled and incident.get("kind") == "connectivity" and incident["device_id"] not in may_resolve_connectivity:
            incident["connectivity_status"] = by_id.get(incident["device_id"], {}).get("facts", {}).get("connectivity_status", "unknown")
            continue
        # An unsuccessful source read cannot prove that any previous condition
        # (including low battery or stale measurements) has recovered.
        if connectivity_enabled and incident.get("kind") != "temporary_battery":
            device = by_id.get(incident["device_id"])
            if device is None or device.get("facts", {}).get("collection_error") or set(incident.get("dependencies") or []).intersection(unavailable):
                continue
            if incident.get("kind", "").startswith("measurement_stale_"):
                field = incident["kind"][len("measurement_stale_"):]
                if not device.get("facts", {}).get("measurement_updated_at", {}).get(field):
                    continue
                measured_age = age_minutes(device["facts"]["measurement_updated_at"][field], now)
                policy = policy_for(device, config)
                limit = policy.get("measurement_stale_after_minutes", policy.get("stale_after_minutes"))
                if measured_age is None or (limit is not None and measured_age >= float(limit)):
                    continue
            if incident.get("kind") == "low_battery":
                battery = device.get("facts", {}).get("battery", {})
                if battery.get("battery_percent") is None and not battery.get("low_battery"):
                    continue
        if incident.get("kind") == "output_off" and incident["device_id"] in unknown_device_ids:
            continue
        if set(incident.get("dependencies") or []).intersection(gateway_down):
            continue
        solved_incident = copy.deepcopy(incident)
        solved_incident.update({"status": "solved", "solved_at": now_iso(now)})
        solved.append(solved_incident)
        active.pop(incident_id, None)

    # An open warning can become critical without changing its incident ID.
    # Re-arm immediate delivery for that escalation, not on every repeat scan.
    for identifier, incident in active.items():
        if previous_classes.get(identifier) not in (None, "critical") and incident.get("class") == "critical":
            incident["immediate_notification_sent_at"] = None

    # A delayed recovery delivery must never claim that a currently open
    # episode is resolved (for example after an SMTP outage).
    resolution_queue = state.get("pending_resolution_notifications", {})
    for incident_id in active:
        resolution_queue.pop(incident_id, None)
    state["last_updated_at"] = now_iso(now)
    return state, opened, solved


def snapshot(devices: list[dict[str, Any]], incidents: dict[str, Any], now: datetime) -> dict[str, Any]:
    active_by_device: dict[str, list[dict[str, Any]]] = {}
    for incident in incidents.get("active", {}).values():
        active_by_device.setdefault(incident["device_id"], []).append(incident)
    rows = []
    for device in sorted(devices, key=lambda item: (item.get("category", ""), item.get("name", ""))):
        rows.append({
            "device_id": device["device_id"],
            "name": device.get("name", device["device_id"]),
            "category": device.get("category"),
            "hardware_type": hardware_type_for(device),
            "profile": device.get("profile"),
            "facts": device.get("facts", {}),
            "active_incidents": active_by_device.get(device["device_id"], []),
            "status": "attention" if device["device_id"] in active_by_device else device.get("facts", {}).get("connectivity_status", "ok"),
        })
    return {
        "schema_version": 1,
        "generated_at": now_iso(now),
        "summary": {
            "devices_observed": len(devices),
            "active_incidents": len(incidents.get("active", {})),
            "critical_incidents": sum(1 for incident in incidents.get("active", {}).values() if incident.get("class") == "critical"),
            "revision_incidents": sum(1 for incident in incidents.get("active", {}).values() if incident.get("class") != "critical"),
        },
        "devices": rows,
    }


def render_table(incidents: dict[str, Any], title: str = "ACTIVE DEVICE INCIDENTS") -> str:
    rows = sorted(incidents.get("active", {}).values(), key=lambda item: (item.get("class") != "critical", item.get("name", ""), item.get("kind", "")))
    lines = [title]
    if not rows:
        return title + "\nNo active incidents."
    lines.append("CLASS     DEVICE                         TYPE                           CONDITION        DETAILS")
    lines.append("--------- ------------------------------ ------------------------------ ---------------- ------------------------------")
    for entry in rows:
        lines.append(
            f"{entry.get('class', 'revision').upper():9} "
            f"{entry.get('device_name', entry['device_id'])[:30]:30} "
            f"{entry.get('hardware_type', entry.get('category', 'unknown'))[:30]:30} "
            f"{entry.get('kind', '')[:16]:16} "
            f"{entry.get('message', '')}"
        )
    return "\n".join(lines)


def render_grouped_report(incidents: dict[str, Any], title: str = "ACTIVE DEVICE INCIDENTS") -> str:
    """Render email-friendly device blocks while retaining every incident."""
    entries = list(incidents.get("active", {}).values())
    if not entries:
        return title + "\nNo active incidents."

    grouped: dict[str, list[dict[str, Any]]] = {}
    for entry in entries:
        grouped.setdefault(str(entry.get("device_id", entry.get("device_name", "unknown"))), []).append(entry)

    def group_key(group: list[dict[str, Any]]) -> tuple[bool, str]:
        critical = any(entry.get("class") == "critical" for entry in group)
        name = str(group[0].get("device_name", group[0].get("device_id", "unknown")))
        return (not critical, name.casefold())

    lines = [title]
    for group in sorted(grouped.values(), key=group_key):
        ordered = sorted(group, key=lambda entry: (entry.get("class") != "critical", str(entry.get("kind", ""))))
        first = ordered[0]
        severity = "CRITICAL" if any(entry.get("class") == "critical" for entry in ordered) else "REVISION"
        name = first.get("device_name", first.get("device_id", "unknown"))
        hardware_type = first.get("hardware_type", first.get("category", "unknown"))
        lines.extend(["", f"{severity} — {name}", f"Type: {hardware_type}"])
        if first.get("placement"):
            lines.append(f"Placement: {first['placement']}")
        lines.append("Issues:")
        for entry in ordered:
            kind = str(entry.get("kind", "issue")).replace("_", " ").capitalize()
            lines.append(f"  - {kind}: {entry.get('message', '')}")
    return "\n".join(lines)


def queue_resolution_notifications(incidents: dict[str, Any], solved: list[dict[str, Any]]) -> None:
    """Retain confirmed resolutions until their email has been delivered."""
    pending = incidents.setdefault("pending_resolution_notifications", {})
    for entry in solved:
        notified_in_digest = any(
            item.get("incident_id") == entry["incident_id"]
            for item in (incidents.get("digest_last_incident_inventory") or [])
        )
        if incidents.get("resolution_only_if_notified") and not entry.get("immediate_notification_sent_at") and not notified_in_digest:
            continue
        pending[entry["incident_id"]] = copy.deepcopy(entry)


def render_connectivity_observations(incidents: dict[str, Any]) -> str:
    """Show unconfirmed/recovering observations in CLI, never in alert emails."""
    rows = [entry for entry in incidents.get("connectivity_tracking", {}).values()
            if entry.get("status") not in {None, "ok", "failed"}]
    if not rows:
        return ""
    lines = ["", "CONNECTIVITY OBSERVATIONS (not new confirmed incidents)",
             "DEVICE                         TYPE                           STATE                    LAST CONTACT"]
    for entry in sorted(rows, key=lambda item: item.get("name", "").casefold()):
        lines.append(f"{entry.get('name', ''):30} {entry.get('hardware_type', ''):30} {entry.get('status', ''):24} {entry.get('last_seen_at') or 'unknown'}")
    return "\n".join(lines)


def render_resolution_report(incidents: dict[str, Any], now: datetime) -> str:
    """Describe pending resolutions, grouped so each device appears once."""
    pending = incidents.get("pending_resolution_notifications", {})
    title = f"Kazanfutes physical-infrastructure resolutions — {now.strftime('%Y-%m-%d %H:%M')}"
    grouped: dict[str, list[dict[str, Any]]] = {}
    for entry in pending.values():
        grouped.setdefault(str(entry.get("device_id", "unknown")), []).append(entry)

    lines = [title, "", "RESOLVED INCIDENTS"]
    for group in sorted(grouped.values(), key=lambda items: str(items[0].get("device_name", "")).casefold()):
        first = group[0]
        name = first.get("device_name", first.get("device_id", "unknown"))
        hardware_type = first.get("hardware_type", first.get("category", "unknown"))
        lines.extend(["", str(name), f"Type: {hardware_type}"])
        if first.get("placement"):
            lines.append(f"Placement: {first['placement']}")
        lines.append("Resolved conditions:")
        for entry in sorted(group, key=lambda item: str(item.get("kind", ""))):
            kind = str(entry.get("kind", "issue")).replace("_", " ").capitalize()
            solved_at = parse_time(entry.get("solved_at"))
            when = solved_at.astimezone(now.tzinfo).strftime("%d %b, %H:%M") if solved_at else "time unknown"
            lines.append(f"  - {kind} — {when}")
    return "\n".join(lines)


def mark_resolution_notifications_sent(incidents: dict[str, Any]) -> None:
    """Clear delivered resolutions and prevent their later digest replay."""
    pending = incidents.setdefault("pending_resolution_notifications", {})
    previous_inventory = incidents.get("digest_last_incident_inventory")
    if previous_inventory is not None:
        incidents["digest_last_incident_inventory"] = [
            entry for entry in previous_inventory
            if str(entry.get("incident_id")) not in pending
        ]
    pending.clear()


def heating_reminder_due(state: dict[str, Any], config: dict[str, Any], now: datetime) -> bool:
    """Once daily at/after the local morning time, catching up after downtime.

    Only full scans use this schedule. A checked empty inventory must not cause
    a later opening to be called a reminder; that opening gets its usual alert.
    """
    settings = config.get("heating_reminders", {})
    if not settings.get("enabled", True):
        return False
    if now.hour < int(settings.get("hour", 8)):
        return False
    today = now.date().isoformat()
    return today not in {
        state.get("heating_reminder_checked_for"),
        state.get("heating_reminder_sent_for"),
    }


def heating_critical_incidents(incidents: dict[str, Any], config: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Select unresolved heating-critical issues, not non-critical maintenance."""
    selected = {}
    for identifier, entry in incidents.get("active", {}).items():
        if entry.get("class") != "critical" or entry.get("category") == "parasoll":
            continue
        known = incidents.get("known_devices", {}).get(entry.get("device_id"), {})
        profile_name = known.get("profile")
        profile = config.get("profiles", {}).get(profile_name, {})
        if profile.get("critical_when_heating_on") and policy_for(known, config).get("class") != "critical":
            continue
        if profile.get("critical_when_heating_on") or profile_name == "boiler_power_plug":
            selected[identifier] = entry
    return selected


def digest_due(state: dict[str, Any], config: dict[str, Any], now: datetime) -> bool:
    """Return whether today's scheduled incident-list comparison is due."""
    digest = config.get("digest", config.get("weekly_digest", {}))
    frequency = digest.get("frequency", "weekly")
    if frequency not in {"daily", "weekly"}:
        return False
    if frequency == "weekly" and now.weekday() != int(digest.get("weekday", 2)):
        return False
    if now.hour != int(digest.get("hour", 8)):
        return False
    if now.minute >= int(digest.get("minute_window", 15)):
        return False
    last_checked = state.get(
        "digest_checked_for",
        state.get("digest_sent_for", state.get("weekly_digest_sent_for")),
    )
    return last_checked != now.date().isoformat()


def digest_incident_inventory(incidents: dict[str, Any]) -> list[dict[str, str]]:
    """Return the stable, user-actionable identity of the active incident list.

    Messages and evidence are deliberately excluded because elapsed ages and
    live measurements can change on every run without changing the to-do list.
    Severity is included because a revision becoming critical is actionable.
    """
    inventory = []
    for incident_id, entry in incidents.get("active", {}).items():
        inventory.append({
            "incident_id": str(entry.get("incident_id", incident_id)),
            "device_id": str(entry.get("device_id", "")),
            "kind": str(entry.get("kind", "")),
            "class": str(entry.get("class", "revision")),
        })
    return sorted(inventory, key=lambda item: item["incident_id"])


def digest_delivery_needed(
    incidents: dict[str, Any], config: dict[str, Any], *, include_resolved: bool = True,
) -> bool:
    """Return whether the scheduled email has incident changes to report."""
    return bool(digest_incident_changes(incidents, include_resolved=include_resolved))


def digest_incident_changes(
    incidents: dict[str, Any], *, include_resolved: bool = True,
) -> list[dict[str, Any]]:
    """Return added and resolved incidents relative to the last emailed list.

    Mutable messages, measurements, and severity do not make an incident new.
    Critical escalation is handled separately by the immediate-alert path.
    """
    previous_inventory = incidents.get("digest_last_incident_inventory")
    previous = {
        str(item.get("incident_id")): item
        for item in (previous_inventory or [])
        if item.get("incident_id") is not None
    }
    active = {
        str(incident_id): entry
        for incident_id, entry in incidents.get("active", {}).items()
    }
    known_devices = incidents.get("known_devices", {})
    changes: list[dict[str, Any]] = []

    for incident_id in sorted(active.keys() - previous.keys()):
        changes.append({**active[incident_id], "incident_id": incident_id, "change": "added"})

    if include_resolved:
        for incident_id in sorted(previous.keys() - active.keys()):
            prior = previous[incident_id]
            device_id = str(prior.get("device_id", ""))
            known = known_devices.get(device_id, {})
            changes.append({
                **prior,
                "incident_id": incident_id,
                "device_id": device_id,
                "device_name": prior.get("device_name", known.get("name", device_id or "unknown")),
                "hardware_type": prior.get(
                    "hardware_type", known.get("hardware_type", known.get("category", "unknown"))
                ),
                "placement": prior.get("placement") or known.get("placement"),
                "change": "resolved",
            })
    return changes


def build_digest(
    incidents: dict[str, Any], now: datetime, frequency: str, *, include_resolved: bool = True,
) -> str:
    changes = digest_incident_changes(incidents, include_resolved=include_resolved)
    title = f"Kazanfutes {frequency} physical-infrastructure changes — {now.date().isoformat()}"
    if not changes:
        return title + "\n\nNo incident changes since the last email."

    def group_key(group: list[dict[str, Any]]) -> tuple[bool, str]:
        critical = any(item.get("class") == "critical" for item in group)
        name = str(group[0].get("device_name", group[0].get("device_id", "unknown")))
        return (not critical, name.casefold())

    lines = [title]
    for change_type, heading in (("added", "ADDED INCIDENTS"), ("resolved", "RESOLVED INCIDENTS")):
        section = [item for item in changes if item.get("change") == change_type]
        if not section:
            continue
        lines.extend(["", heading])
        grouped: dict[str, list[dict[str, Any]]] = {}
        for item in section:
            grouped.setdefault(str(item.get("device_id", "unknown")), []).append(item)
        for group in sorted(grouped.values(), key=group_key):
            ordered = sorted(group, key=lambda item: str(item.get("kind", "")))
            first = ordered[0]
            severity = "CRITICAL" if any(item.get("class") == "critical" for item in ordered) else "REVISION"
            name = first.get("device_name", first.get("device_id", "unknown"))
            hardware_type = first.get("hardware_type", first.get("category", "unknown"))
            lines.extend(["", f"{severity} — {name}", f"Type: {hardware_type}"])
            if first.get("placement"):
                lines.append(f"Placement: {first['placement']}")
            for item in ordered:
                kind = str(item.get("kind", "issue")).replace("_", " ").capitalize()
                detail = f": {item.get('message', '')}" if item.get("message") and change_type == "added" else ""
                lines.append(f"  - {kind}{detail}")
    return "\n".join(lines)


def ping_healthchecks(project_root: str, config: dict[str, Any]) -> bool | None:
    """Ping the optional externally hosted dead-man check after a good run."""
    settings = config.get("healthchecks", {})
    relative_path = settings.get("secret_relative_path")
    if not relative_path:
        return None
    path = os.path.join(project_root, relative_path)
    try:
        with open(path, "r", encoding="utf-8") as handle:
            url = handle.read().strip()
    except OSError:
        return None
    if not url:
        return None
    try:
        response = requests.get(url, timeout=float(settings.get("timeout_seconds", 10)))
        response.raise_for_status()
        return True
    except requests.RequestException:
        return False
