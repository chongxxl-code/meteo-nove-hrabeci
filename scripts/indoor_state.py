"""Indoor status contract. UTC instants; no inferred device connectivity or sample time."""
from __future__ import annotations

import json
import math
import os
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
POLICY = json.loads((ROOT / "config/indoor-state-policy.json").read_text(encoding="utf-8"))


def utc_now():
    return datetime.now(timezone.utc).replace(microsecond=0)


def iso(value):
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def parse_instant(value, *, legacy_local=False):
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            if not legacy_local:
                return None
            parsed = parsed.replace(tzinfo=ZoneInfo("Europe/Prague"))
        return parsed.astimezone(timezone.utc)
    except (ValueError, TypeError, AttributeError):
        return None


def read_json(path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {} if default is None else default


def atomic_json(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("w", encoding="utf-8", newline="\n") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2, allow_nan=False)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    temporary.replace(path)


def age_minutes(value, now):
    stamp = parse_instant(value)
    if stamp is None:
        return None
    age = (now - stamp).total_seconds() / 60
    return max(0, age) if age >= -POLICY["clock_skew_minutes"] else None


def alerts_fresh(payload, now=None):
    age = age_minutes(payload.get("computed_at_utc") or payload.get("computed_at_local"), now or utc_now())
    return age is not None and age <= POLICY["alerts_fresh_minutes"]


def evaluate(latest=None, collector=None, publication=None, now=None):
    latest, collector, publication = latest or {}, collector or {}, publication or {}
    now = now or utc_now()
    # Legacy last_timestamp represented polling time. It is never upgraded to a measurement.
    measurement = latest.get("measured_at") if latest.get("schema_version") == 2 else None
    measured_age = age_minutes(measurement, now)
    attempt_age = age_minutes(collector.get("last_attempt_at"), now)
    success_age = age_minutes(collector.get("last_success_at"), now)
    fetched_age = age_minutes(latest.get("fetched_at"), now)
    device = collector.get("device") or {}
    device_age = age_minutes(device.get("checked_at"), now)
    device_state = device.get("state", "unknown") if device_age is not None and device_age <= POLICY["outage_minutes"] else "unknown"
    collection_outage = (attempt_age is not None and attempt_age > POLICY["outage_minutes"]) or (
        collector.get("ok") is False and success_age is not None and success_age > POLICY["outage_minutes"])
    collection_state = "unknown" if attempt_age is None else "outage" if collection_outage else "error" if collector.get("ok") is False else "ok"
    measurement_state = "unknown" if measured_age is None else "fresh" if measured_age <= POLICY["fresh_minutes"] else "delayed"
    publication_state = publication.get("status", "unknown")
    last_publication_error = parse_instant((publication.get("last_error") or {}).get("at"))
    last_published = parse_instant(publication.get("last_success_at"))
    if (publication.get("last_result") or {}).get("ok") is False or (last_publication_error and (not last_published or last_publication_error > last_published)):
        publication_state = "error"
    category = (collector.get("last_result") or {}).get("category")
    value = latest.get("latest_indoor_c")
    valid_value = isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
    if device_state == "offline":
        state = "device_offline"
    elif collection_state == "outage":
        state = "collection_outage"
    elif collection_state == "error":
        state = "delayed" if category in POLICY["transient_categories"] else "error"
    elif publication_state == "error":
        state = "error"
    elif latest.get("attempt_id") and collector.get("attempt_id") and latest["attempt_id"] != collector["attempt_id"]:
        state = "unverified"
    elif not valid_value or measured_age is None or attempt_age is None or success_age is None or fetched_age is None:
        state = "unverified"
    elif max(measured_age, success_age, fetched_age) > POLICY["fresh_minutes"]:
        state = "delayed"
    else:
        state = "current"
    return {"state": state, "label": POLICY["labels"][state], "can_assess": state == "current",
            "message": "Údaje o objektu jsou aktuální." if state == "current" else POLICY["unverified_message"],
            "device_state": device_state, "collection_state": collection_state,
            "measurement_state": measurement_state, "publication_state": publication_state,
            "measured_at": measurement, "measurement_age_minutes": measured_age,
            "fetched_at": latest.get("fetched_at"), "fetch_age_minutes": fetched_age,
            "last_attempt_at": collector.get("last_attempt_at"), "last_success_at": collector.get("last_success_at"),
            "last_published_at": publication.get("last_success_at")}
