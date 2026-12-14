#!/usr/bin/env python3
# GitHub Actions: used by both the ~7-minute live indoor poll and the 3-hour weather/backfill workflow.
from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import time
import unicodedata
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
from emos_resilience import EmosError, checked, classify_exception, read_with_retry
from indoor_state import atomic_json, iso, parse_instant, utc_now

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
TZ = ZoneInfo("Europe/Prague")
TARGET = os.getenv("EMOS_TARGET_NAME", "Nové hraběcí")
ENDPOINT = "https://a1-eu.emosgosmart.net/api.json"
PACKAGE = "com.emos.eu"

APP_VERSION = "3.0.2"
SDK_VERSION = "6.8.0"
APP_RN_VERSION = "5.97"
CH_KEY = "1fef4bd9"
TTID_SUFFIX = "sdk_international@"
COUNTRY = os.getenv("EMOS_COUNTRY", "420")

SIGN_KEYS = {
    "a", "v", "lat", "lon", "lang", "deviceId", "appVersion", "ttid",
    "h5", "h5Token", "os", "clientId", "postData", "time", "requestId",
    "et", "n4h5", "sid", "chKey", "sp",
}
FIXED_RSA_SEED = bytes([
    0xAA, 0xFD, 0x12, 0xF6, 0x59, 0xCA, 0xE6, 0x34, 0x89, 0xB4,
    0x79, 0xE5, 0x07, 0x6D, 0xDE, 0xC2, 0xF0, 0x6C, 0xB5, 0x8F,
])


def env(name: str) -> str:
    return (os.getenv(name) or "").strip()


def md5_hex(text: str) -> str:
    return hashlib.md5(text.encode("utf-8")).hexdigest()


def post_data_md5(post_data: str) -> str:
    value = md5_hex(post_data)
    return value[8:16] + value[0:8] + value[24:32] + value[16:24]


def normalize_cert_sha256(value: str) -> str:
    raw = value.replace(":", "").replace(" ", "").upper()
    if len(raw) != 64 or any(ch not in "0123456789ABCDEF" for ch in raw):
        raise ValueError("EMOS_CERT_SHA256 must contain 64 hexadecimal characters")
    return ":".join(raw[i:i + 2] for i in range(0, 64, 2))


def native_signing_key(app_secret: str, bmp_key: str, cert_sha256: str) -> bytes:
    cert = normalize_cert_sha256(cert_sha256)
    return f"{PACKAGE}_{cert}_{bmp_key}_{app_secret}".encode("utf-8")


def sign_input(params: dict) -> str:
    normalized = dict(params)
    if normalized.get("postData"):
        normalized["postData"] = post_data_md5(normalized["postData"])
    return "||".join(
        f"{key}={normalized[key]}"
        for key in sorted(normalized)
        if key in SIGN_KEYS and normalized.get(key) not in (None, "")
    )


def stable_device_id(username: str, app_id: str) -> str:
    material = f"{PACKAGE}|{app_id}|{username}".encode("utf-8")
    return hashlib.sha256(material).hexdigest()[:44]


def rsa_pkcs1_v15_encrypt_hex(message: str, modulus_dec: str, exponent_dec: str) -> str:
    modulus = int(modulus_dec)
    exponent = int(exponent_dec)
    key_len = (modulus.bit_length() + 7) // 8
    payload = message.encode("utf-8")
    padding_len = key_len - len(payload) - 3
    if padding_len < 8:
        raise ValueError("RSA payload too long")
    padding = (FIXED_RSA_SEED * (padding_len // len(FIXED_RSA_SEED) + 1))[:padding_len]
    encoded = b"\x00\x02" + padding + b"\x00" + payload
    cipher = pow(int.from_bytes(encoded, "big"), exponent, modulus)
    return cipher.to_bytes(key_len, "big").hex()


def normalize_name(value: str) -> str:
    text = unicodedata.normalize("NFKD", str(value or ""))
    return "".join(ch for ch in text if not unicodedata.combining(ch)).casefold()


class EmosMobileApi:
    def __init__(self, username: str, password: str, app_id: str, app_secret: str, bmp_key: str, cert_sha256: str):
        self.username = username
        self.password = password
        self.app_id = app_id
        self.device_id = stable_device_id(username, app_id)
        self.ttid = TTID_SUFFIX + app_id
        self.native_key = native_signing_key(app_secret, bmp_key, cert_sha256)
        self.sid = None

    def request(self, api: str, version: str, payload=None, *, sid=None, extra=None):
        operation = lambda: self._request_once(api, version, payload, sid=sid, extra=extra)
        # A failed login must not be blindly repeated; only read operations are retried.
        if api == "thing.m.user.email.password.login":
            try:
                return checked(operation())
            except Exception as exc:
                raise classify_exception(exc) from None
        return read_with_retry(operation)

    def _request_once(self, api: str, version: str, payload=None, *, sid=None, extra=None):
        params = {
            "a": api,
            "v": version,
            "clientId": self.app_id,
            "deviceId": self.device_id,
            "appVersion": APP_VERSION,
            "chKey": CH_KEY,
            "ttid": self.ttid,
            "lang": "en_US",
            "os": "Android",
            "et": "0",
            "time": str(int(time.time())),
            "requestId": str(uuid.uuid4()),
            "sdkVersion": SDK_VERSION,
            "deviceCoreVersion": SDK_VERSION,
            "osSystem": "11",
            "platform": "sdk_gphone_x86_64",
            "channel": "oem",
            "appRnVersion": APP_RN_VERSION,
            "bizData": "",
            "cp": "",
            "nd": "",
            "timeZoneId": "GMT",
        }
        if payload is not None:
            params["postData"] = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        if sid:
            params["sid"] = sid
        if extra:
            params.update(extra)
        params["sign"] = hmac.new(
            self.native_key,
            sign_input(params).encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()

        body = urllib.parse.urlencode(params).encode("utf-8")
        req = urllib.request.Request(
            ENDPOINT,
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "User-Agent": f"ThingSmart/{APP_VERSION} Android",
                "Accept-Encoding": "identity",
            },
        )
        with urllib.request.urlopen(req, timeout=30) as response:
            return json.loads(response.read().decode("utf-8"))

    @staticmethod
    def checked(response: dict, label: str) -> dict:
        return checked(response)

    def login(self):
        token = self.checked(
            self.request(
                "thing.m.user.username.token.get",
                "2.0",
                {"countryCode": COUNTRY, "username": self.username, "isUid": False},
            ),
            "token",
        )["result"]
        encrypted_password = rsa_pkcs1_v15_encrypt_hex(
            md5_hex(self.password),
            token["publicKey"],
            token["exponent"],
        )
        result = self.checked(
            self.request(
                "thing.m.user.email.password.login",
                "3.0",
                {
                    "countryCode": COUNTRY,
                    "email": self.username,
                    "passwd": encrypted_password,
                    "options": '{"group": 1,"mfaCode": ""}',
                    "token": token["token"],
                    "ifencrypt": 1,
                },
            ),
            "login",
        )["result"]
        self.sid = result["sid"]

    def homes(self):
        return self.checked(
            self.request("m.life.home.space.list", "1.0", sid=self.sid),
            "home list",
        ).get("result") or []

    def devices(self, home_id):
        return self.checked(self.request("m.life.my.group.device.list", "2.2", {"gid": home_id},
                                         sid=self.sid, extra={"gid": home_id}), "device list").get("result") or []


def get_dp(dps, key):
    if not isinstance(dps, dict):
        return None
    return dps.get(str(key), dps.get(key))


def normalize_online_flag(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        token = value.strip().lower()
        if token in {"true", "1", "online", "connected"}:
            return True
        if token in {"false", "0", "offline", "disconnected"}:
            return False
    return None


def device_connectivity_state(*records):
    """Return explicit Tuya/EMOS online state when the API actually exposes one.

    False is deliberately authoritative across list/detail records: when any current
    device record says offline, stale datapoints must not be timestamped as fresh.
    Unknown stays None so we never invent connectivity from unrelated fields.
    """
    observed = []
    for source, record in records:
        if not isinstance(record, dict):
            continue
        for key in ("online", "isOnline", "is_online"):
            if key not in record:
                continue
            normalized = normalize_online_flag(record.get(key))
            if normalized is not None:
                observed.append((normalized, f"{source}.{key}"))

    offline_sources = [source for value, source in observed if value is False]
    if offline_sources:
        return False, offline_sources
    online_sources = [source for value, source in observed if value is True]
    if online_sources:
        return True, online_sources
    return None, []


class DeviceOffline(RuntimeError):
    def __init__(self, sources):
        self.sources = list(sources or [])
        super().__init__("EMOS/Tuya explicitly reports the target device offline")


def temp_c(raw):
    if raw is None or isinstance(raw, bool):
        return None
    try:
        value = float(raw) / 10.0
        return round(value, 1) if math.isfinite(value) and -50 <= value <= 100 else None
    except (TypeError, ValueError):
        return None


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def env_flag(name: str) -> bool:
    return env(name).casefold() in {"1", "true", "yes", "on"}


def parse_timestamp(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=TZ)
        return dt.astimezone(TZ)
    except ValueError:
        return None



def thermostat_operating_state(dp1_raw, dp2_raw):
    """DP2 is the control mode. DP1 is False even during DP32 heat on P56S11."""
    mode = str(dp2_raw or "").strip().lower()
    if mode == "off":
        return "off"
    if mode in {"manual", "auto", "temporary", "boost"}:
        return "on"
    return "unknown"


def thermostat_heat_call_state(dp32_raw, dp2_raw):
    """EMOS DP32: heat call, not proof of actual boiler power consumption."""
    mode = str(dp2_raw or "").strip().lower()
    raw = str(dp32_raw or "").strip().lower()
    if raw == "off":
        return "idle"
    if raw == "heat" and mode in {"manual", "auto", "temporary", "boost"}:
        return "heating"
    return "unknown"


def live_snapshot_should_persist(previous, now, indoor, setpoint, dp2_raw, dp106_raw, heartbeat_minutes, dp1_raw=None, dp32_raw=None):
    if not isinstance(previous, dict) or not previous:
        return True
    same_values = (
        previous.get("latest_indoor_c") == indoor
        and previous.get("latest_setpoint_c") == setpoint
        and str(previous.get("dp2_raw")) == str(dp2_raw)
        and str(previous.get("dp106_raw")) == str(dp106_raw)
        and previous.get("dp1_raw") == dp1_raw
        and previous.get("dp32_raw") == dp32_raw
    )
    if not same_values:
        return True
    last = parse_timestamp(previous.get("last_persisted_snapshot_at") or previous.get("last_timestamp") or previous.get("generated_at"))
    if last is None:
        return True
    age_minutes = (now - last).total_seconds() / 60.0
    return age_minutes >= heartbeat_minutes


def history_row_local_timestamp(row):
    try:
        raw = float(row.get("timeStamp"))
    except (TypeError, ValueError, AttributeError):
        return None
    if raw > 1_000_000_000_000:
        raw /= 1000.0
    try:
        return datetime.fromtimestamp(raw, timezone.utc).astimezone(TZ).replace(microsecond=0).isoformat()
    except (ValueError, OverflowError, OSError):
        return None


def existing_cloud_event_bounds():
    archive_dir = DATA / "indoor-cloud"
    if not archive_dir.exists():
        return None, None
    stamps = []
    for path in archive_dir.glob("events-*.jsonl"):
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except Exception:
            continue
        for line in lines:
            try:
                item = json.loads(line)
                raw = float(item.get("timeStamp"))
                if raw > 1_000_000_000_000:
                    raw /= 1000.0
                stamps.append(raw)
            except Exception:
                continue
    if not stamps:
        return None, None
    return min(stamps), max(stamps)


def event_key(row):
    # Normalize identifiers for new deduplication; retain original archive bytes.
    try:
        stamp = float(row.get("timeStamp"))
        if not math.isfinite(stamp):
            return None
        if stamp < 1_000_000_000_000:
            stamp *= 1000
        return (int(stamp), str(row.get("dpId")), str(row.get("value")))
    except (TypeError, ValueError, AttributeError):
        return None


def request_history_window(api, dev_id, home_id, start_ms, end_ms, max_pages=8):
    extra = {"sp": "1", **({"gid": home_id} if home_id is not None else {})}
    payload = {"devId": dev_id, "dpIds": "2,3,24,106", "offset": 0, "limit": 999,
               "startTime": int(start_ms), "endTime": int(end_ms), "sortType": "ASC"}
    for api_name in ("tuya.m.smart.operate.all.log", "thing.m.smart.operate.all.log", "smartlife.m.smart.operate.all.log"):
        found = {}
        for page in range(max_pages):
            try:
                response = api.checked(api.request(api_name, "1.0", dict(payload), sid=api.sid, extra=extra), "history")
                result = response.get("result")
                rows = result.get("dps") if isinstance(result, dict) else None
                if not isinstance(rows, list) or any(not isinstance(r, dict) or event_key(r) is None for r in rows):
                    raise EmosError("invalid_response")
                previous = len(found)
                for row in rows:
                    found[event_key(row)] = row
                total = result.get("total")
                try:
                    total = int(total) if total is not None else None
                except (ValueError, TypeError):
                    raise EmosError("invalid_response")
                offset_next = payload["offset"] + len(rows)
                has_next = result.get("hasNext") in (True, "true", 1)
                more = has_next or (total is not None and offset_next < total) or ("hasNext" not in result and total is None and len(rows) == payload["limit"])
                status = {"ok": not more, "complete": not more, "api": api_name, "rows": len(found),
                          "total": total, "has_next": more, "pages": page + 1}
                if not more:
                    return list(found.values()), status
                if not rows or len(found) == previous:
                    return list(found.values()), {**status, "ok": False, "complete": False, "category": "pagination_no_progress"}
                payload["offset"] = offset_next
            except Exception as exc:
                err = classify_exception(exc)
                if err.category in ("authorization", "session_limit") or err.retry_after:
                    raise err
                if page == 0 and err.category == "provider_rejected":
                    break  # Only an unsupported API name permits trying the next historical alias.
                return list(found.values()), {"ok": False, "complete": False, "category": err.category, "pages": page + 1}
        else:
            return list(found.values()), {"ok": False, "complete": False, "category": "pagination_budget", "pages": max_pages}
    return [], {"ok": False, "complete": False, "category": "history_unavailable"}


def fetch_cloud_history(api, dev_id, home_id):
    now_s = time.time()
    earliest, latest = existing_cloud_event_bounds()
    day_s = 24 * 60 * 60
    if earliest is None or latest is None or latest - earliest < 5 * day_s or now_s - latest > day_s:
        start_s = now_s - 7 * day_s
        mode = "retention_backfill"
    else:
        start_s = max(now_s - 7 * day_s, latest - 6 * 60 * 60)
        mode = "incremental_overlap"

    all_rows = []
    windows = []
    cursor = start_s
    while cursor < now_s:
        window_end = min(cursor + day_s, now_s)
        rows, status = request_history_window(
            api,
            dev_id,
            home_id,
            cursor * 1000,
            window_end * 1000,
        )
        windows.append({
            "start": datetime.fromtimestamp(cursor, timezone.utc).isoformat(),
            "end": datetime.fromtimestamp(window_end, timezone.utc).isoformat(),
            **status,
        })
        all_rows.extend(rows)
        if not status.get("ok"):
            return all_rows, {
                "ok": False,
                "mode": mode,
                "windows": windows,
                "rows": len(all_rows),
            }
        cursor = window_end

    dedup = {}
    for row in all_rows:
        if not isinstance(row, dict):
            continue
        key = (row.get("timeStamp"), row.get("dpId"), str(row.get("value")))
        dedup[key] = row
    rows = list(dedup.values())
    rows.sort(key=lambda row: float(row.get("timeStamp") or 0))
    return rows, {
        "ok": True,
        "mode": mode,
        "windows": windows,
        "rows": len(rows),
        "window_days": round((now_s - start_s) / day_s, 2),
    }


def append_jsonl_atomic(path, items):
    if not items:
        return
    original = path.read_bytes() if path.exists() else b""
    separator = b"\n" if original and not original.endswith(b"\n") else b""
    added = "".join(json.dumps(item, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n" for item in items).encode("utf-8")
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("wb") as handle:
        handle.write(original + separator + added)
        handle.flush()
        os.fsync(handle.fileno())
    temporary.replace(path)


def append_raw_history_events(archive_dir: Path, now: datetime, rows):
    path = archive_dir / f"events-{now:%Y-%m}.jsonl"
    existing = set()
    for archived in archive_dir.glob("events-*.jsonl"):
        for line in archived.read_text(encoding="utf-8").splitlines():
            try:
                existing.add(event_key(json.loads(line)))
            except (ValueError, TypeError):
                continue
    new_items = []
    for row in rows:
        key = event_key(row)
        if key is None or key in existing:
            continue
        existing.add(key)
        timestamp = history_row_local_timestamp(row)
        if timestamp is None:
            continue
        new_items.append({"timeStamp": row.get("timeStamp"), "timeStr": row.get("timeStr"),
                          "timestamp_local": timestamp, "measured_at": iso(parse_instant(timestamp)),
                          "dpId": row.get("dpId"), "value": row.get("value"), "source": "EMOS/Tuya cloud history"})
    append_jsonl_atomic(path, new_items)
    return path, len(new_items)


def last_archived_snapshot(archive_dir):
    for path in sorted(archive_dir.glob("20??-??.jsonl"), reverse=True):
        for line in reversed(path.read_text(encoding="utf-8").splitlines()):
            try:
                point = json.loads(line)
                stamp = parse_timestamp(point.get("fetched_at") or point.get("timestamp_local"))
                if stamp is not None and temp_c(float(point["indoor_c"]) * 10) is not None:
                    return {"latest_indoor_c": point["indoor_c"], "latest_setpoint_c": point.get("setpoint_c"),
                            "last_persisted_snapshot_at": iso(stamp), **{k: point.get(k) for k in ("dp1_raw", "dp2_raw", "dp106_raw", "dp32_raw")}}
            except (ValueError, TypeError, KeyError):
                continue
    return {}


def history_temperature_points(rows, initial_setpoint=None, initial_dp2=None):
    """Replay historical Tuya events strictly forward in time.

    Historical points must never be seeded from the *current* device state:
    doing that leaks future DP2/DP3 values backwards into older DP24
    temperatures until the first historical state event appears.
    """
    state_setpoint = initial_setpoint
    state_dp2 = initial_dp2
    points = []
    def sort_key(row):
        try:
            return float(row.get("timeStamp") or 0)
        except Exception:
            return 0
    for row in sorted((r for r in rows if isinstance(r, dict)), key=sort_key):
        try:
            dp_id = int(row.get("dpId"))
        except (TypeError, ValueError):
            continue
        value = row.get("value")
        if dp_id == 3:
            parsed = temp_c(value)
            if parsed is not None:
                state_setpoint = parsed
        elif dp_id == 2:
            state_dp2 = value
        elif dp_id == 24:
            indoor = temp_c(value)
            timestamp = history_row_local_timestamp(row)
            if indoor is None or not timestamp:
                continue
            points.append({
                "timestamp_local": timestamp,
                "schema_version": 2,
                "timestamp_kind": "source_measurement",
                "measured_at": iso(parse_instant(timestamp)),
                "indoor_c": indoor,
                "setpoint_c": state_setpoint,
                "dp2_raw": state_dp2,
                "source": "EMOS/Tuya cloud history",
            })
    return points


def load_snapshot_archive_points(archive_dir: Path):
    """Recover durable indoor snapshots from append-only monthly archives.

    indoor-history.json is a derived view and may be replaced accidentally.
    The monthly snapshot JSONL files are append-only, so merge them back on
    every collector run as a coarse but durable recovery layer.
    """
    points = []
    for path in sorted(archive_dir.glob("20??-??.jsonl")):
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except Exception:
            continue
        for line in lines:
            if not line.strip():
                continue
            try:
                item = json.loads(line)
            except Exception:
                continue
            if not isinstance(item, dict):
                continue
            timestamp = item.get("timestamp_local")
            indoor = item.get("indoor_c")
            if not timestamp or indoor is None:
                continue
            point = {
                "timestamp_local": timestamp,
                "indoor_c": indoor,
                "setpoint_c": item.get("setpoint_c"),
                "dp2_raw": item.get("dp2_raw"),
                "source": item.get("source") or "EMOS/Tuya cloud snapshot archive",
            }
            for key in ("schema_version", "timestamp_kind", "fetched_at", "measured_at"):
                if key in item:
                    point[key] = item[key]
            if "dp106_raw" in item:
                point["dp106_raw"] = item.get("dp106_raw")
            if "dp32_raw" in item:
                point["dp32_raw"] = item.get("dp32_raw")
            if "heat_call_state" in item:
                point["heat_call_state"] = item.get("heat_call_state")
            points.append(point)
    return points


def load_raw_event_archive_points(archive_dir: Path):
    """Rebuild fine-grained temperature points from durable raw Tuya events.

    Limit recovery work to the newest two monthly archives, which comfortably
    covers the 30-day UI horizon while keeping each seven-minute live poll cheap.
    """
    rows = []
    paths = sorted(archive_dir.glob("events-20??-??.jsonl"))[-2:]
    for path in paths:
        try:
            for line in path.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                item = json.loads(line)
                if isinstance(item, dict) and item.get("timestamp_local"):
                    rows.append(item)
        except Exception:
            continue
    return history_temperature_points(rows)


def main():
    required = {
        "EMOS_USERNAME": env("EMOS_USERNAME"),
        "EMOS_PASSWORD": env("EMOS_PASSWORD"),
        "EMOS_APP_ID": env("EMOS_APP_ID"),
        "EMOS_APP_SECRET": env("EMOS_APP_SECRET"),
        "EMOS_BMP_KEY": env("EMOS_BMP_KEY"),
        "EMOS_CERT_SHA256": env("EMOS_CERT_SHA256"),
    }
    missing = [name for name, value in required.items() if not value]
    if missing:
        print(json.dumps({"ok": False, "skipped": "missing_secrets", "missing": missing}))
        raise EmosError("configuration")

    try:
        api = EmosMobileApi(required["EMOS_USERNAME"], required["EMOS_PASSWORD"], required["EMOS_APP_ID"],
                            required["EMOS_APP_SECRET"], required["EMOS_BMP_KEY"], required["EMOS_CERT_SHA256"])
    except ValueError:
        raise EmosError("configuration") from None

    # Reuse one Tuya/EMOS login across repeated polls in the same GitHub Actions job.
    # The SID is stored only in the runner temp directory, never in the public repo.
    session_file_raw = env("EMOS_SESSION_FILE")
    session_file = Path(session_file_raw) if session_file_raw else None
    homes = None
    if session_file and session_file.exists():
        cached_sid = session_file.read_text(encoding="utf-8").strip()
        if cached_sid:
            api.sid = cached_sid
            try:
                homes = api.homes()
            except EmosError as exc:
                if exc.category != "authorization":
                    raise  # Network/provider failure never triggers another login.
                api.sid = None

    if homes is None:
        guard_path = session_file.with_suffix(".guard.json") if session_file else None
        guard = load_json(guard_path, {}) if guard_path else {}
        after = parse_instant(guard.get("next_login_after"))
        if guard.get("attempts", 0) >= 2 or (after and utc_now() < after):
            raise EmosError("authorization")
        if guard_path:
            atomic_json(guard_path, {"attempts": guard.get("attempts", 0) + 1,
                                    "next_login_after": iso(utc_now() + timedelta(minutes=15))})
        api.login()
        if session_file:
            session_file.parent.mkdir(parents=True, exist_ok=True)
            session_file.write_text(api.sid or "", encoding="utf-8")
        homes = api.homes()
    if not isinstance(homes, list) or any(not isinstance(home, dict) for home in homes):
        raise EmosError("invalid_response")

    target = None
    target_home_id = None
    target_norm = normalize_name(TARGET)
    for home in homes:
        home_id = home.get("homeId") or home.get("gid") or home.get("id")
        if home_id is None:
            continue
        devices = api.devices(home_id)
        if isinstance(devices, dict):
            devices = devices.get("list") or devices.get("deviceList") or []
        for device in devices if isinstance(devices, list) else []:
            if target_norm in normalize_name(device.get("name")):
                target = device
                target_home_id = home_id
                break
        if target:
            break

    if not target:
        raise EmosError("device_not_found")

    dev_id = target.get("devId") or target.get("id")
    if not dev_id:
        raise EmosError("invalid_response")

    detail_payload = {"devId": dev_id}
    if target_home_id is not None:
        detail_payload["gid"] = target_home_id

    detail_response = api.request("thing.m.device.get", "4.1", detail_payload, sid=api.sid,
                                  extra={"gid": target_home_id} if target_home_id is not None else None)
    detail = api.checked(detail_response, "device detail").get("result")
    if not isinstance(detail, dict):
        raise EmosError("invalid_response")
    fetched_at = utc_now()

    device_online, connectivity_sources = device_connectivity_state(
        ("device_detail", detail),
        ("device_list", target),
    )
    if device_online is False:
        raise DeviceOffline(connectivity_sources)

    point_info = detail.get("dataPointInfo") if isinstance(detail.get("dataPointInfo"), dict) else {}
    dps = point_info.get("dps") or detail.get("dps") or target.get("dps") or {}
    diagnostic_dps = {}
    if isinstance(dps, dict):
        for key, value in dps.items():
            if isinstance(value, (str, int, float, bool)) or value is None:
                text_value = str(value)
                if len(text_value) <= 120:
                    diagnostic_dps[str(key)] = value
    indoor = temp_c(get_dp(dps, 24))
    setpoint = temp_c(get_dp(dps, 3))
    if indoor is None:
        raise EmosError("invalid_response")

    history_rows, history_status = fetch_cloud_history(api, dev_id, target_home_id)

    now = fetched_at
    timestamp = iso(now)
    # A DP24 event supplies a real source time; the device snapshot itself does not.
    measured = [p for p in history_temperature_points(history_rows) if parse_instant(p["timestamp_local"]) <= fetched_at]
    last_measured = max(measured, key=lambda p: parse_instant(p["timestamp_local"]), default=None)
    measured_at = iso(parse_instant(last_measured["timestamp_local"])) if last_measured and last_measured["indoor_c"] == indoor else None
    dp1_raw = get_dp(dps, 1)
    dp2_raw = get_dp(dps, 2)
    dp106_raw = get_dp(dps, 106)
    dp32_raw = get_dp(dps, 32)
    thermostat_state = thermostat_operating_state(dp1_raw, dp2_raw)
    heat_call_state = thermostat_heat_call_state(dp32_raw, dp2_raw)
    point = {
        "schema_version": 2,
        "timestamp_local": timestamp,
        "timestamp_kind": "cloud_retrieval",
        "fetched_at": timestamp,
        "measured_at": measured_at,
        "indoor_c": indoor,
        "setpoint_c": setpoint,
        "dp1_raw": dp1_raw if type(dp1_raw) is bool else None,
        "dp2_raw": dp2_raw,
        "dp106_raw": dp106_raw,
        "dp32_raw": dp32_raw if isinstance(dp32_raw, str) else None,
        "thermostat_state": thermostat_state,
        "heat_call_state": heat_call_state,
        "device_online": device_online,
        "source": "EMOS/Tuya cloud snapshot",
    }

    DATA.mkdir(exist_ok=True)
    archive_dir = DATA / "indoor-cloud"
    archive_dir.mkdir(exist_ok=True)
    previous_latest = last_archived_snapshot(archive_dir)
    live_mode = env_flag("EMOS_LIVE_MODE")
    try:
        heartbeat_minutes = max(7, int(env("EMOS_LIVE_HEARTBEAT_MINUTES") or "30"))
    except ValueError:
        heartbeat_minutes = 30
    persist_snapshot = (
        not live_mode
        or live_snapshot_should_persist(
            previous_latest,
            now,
            indoor,
            setpoint,
            dp2_raw,
            dp106_raw,
            heartbeat_minutes,
            dp1_raw,
            dp32_raw,
        )
    )

    archive_dir = DATA / "indoor-cloud"
    archive_dir.mkdir(exist_ok=True)
    archive_file = archive_dir / f"{now:%Y-%m}.jsonl"
    if persist_snapshot:
        append_jsonl_atomic(archive_file, [point])

    events_file, new_event_count = append_raw_history_events(archive_dir, now, history_rows)
    cloud_points = history_temperature_points(history_rows)
    history_status.update({
        "new_events_saved": new_event_count,
        "temperature_points": len(cloud_points),
        "events_file": str(events_file.relative_to(ROOT)),
    })
    (DATA / "indoor-history-status.json").write_text(
        json.dumps({
            "generated_at": now.isoformat(),
            **history_status,
        }, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    history_path = DATA / "indoor-history.json"
    history = load_json(history_path, {"points": []})
    points = history.get("points") if isinstance(history.get("points"), list) else []
    by_ts = {
        str(item.get("timestamp_local")): item
        for item in points
        if isinstance(item, dict) and item.get("timestamp_local")
    }

    # Derived history must never be allowed to forget durable snapshots.
    # This repairs accidental/truncated history files without another cloud login.
    archive_snapshot_points = load_snapshot_archive_points(archive_dir)
    raw_event_points = load_raw_event_archive_points(archive_dir)
    history_changed = False
    for archive_point in archive_snapshot_points:
        key = str(archive_point["timestamp_local"])
        if by_ts.get(key) != archive_point:
            history_changed = True
        by_ts[key] = archive_point
    for raw_point in raw_event_points:
        key = str(raw_point["timestamp_local"])
        if by_ts.get(key) != raw_point:
            history_changed = True
        by_ts[key] = raw_point

    for cloud_point in cloud_points:
        key = str(cloud_point["timestamp_local"])
        existing = by_ts.get(key)
        # The short cloud-history response may begin before its first DP2/DP3
        # state event. Durable raw-event replay can still know that state from
        # an earlier event, so never downgrade a known historical state to None.
        merged_cloud_point = dict(cloud_point)
        if isinstance(existing, dict):
            if merged_cloud_point.get("setpoint_c") is None and existing.get("setpoint_c") is not None:
                merged_cloud_point["setpoint_c"] = existing.get("setpoint_c")
            if merged_cloud_point.get("dp2_raw") is None and existing.get("dp2_raw") is not None:
                merged_cloud_point["dp2_raw"] = existing.get("dp2_raw")
        if existing != merged_cloud_point:
            history_changed = True
        by_ts[key] = merged_cloud_point
    if persist_snapshot:
        if by_ts.get(timestamp) != point:
            history_changed = True
        by_ts[timestamp] = point
    # Keep unparseable legacy rows, but never sort DST offsets lexicographically.
    merged = sorted(by_ts.values(), key=lambda row: (parse_instant(row["timestamp_local"], legacy_local=True) or datetime.min.replace(tzinfo=timezone.utc)))

    if history_changed:
        history.update({
            "generated_at": now.isoformat(),
            "resolution_minutes": None,
            "source": "EMOS GoSmart / Tuya cloud history + snapshots + display backfill",
            "source_quality": "cloud_history" if history_status.get("ok") else "mixed",
            "points": merged,
        })
        atomic_json(history_path, history)

    latest = {
        "schema_version": 2,
        "attempt_id": load_json(DATA / "indoor-collector-status.json", {}).get("attempt_id"),
        "generated_at": timestamp,
        "fetched_at": timestamp,
        "measured_at": measured_at,
        "measurement_time_source": "cloud_dp24_event" if measured_at else "unknown",
        "last_persisted_snapshot_at": timestamp if persist_snapshot else previous_latest.get("last_persisted_snapshot_at"),
        "points": len(merged),
        "first_timestamp": merged[0]["timestamp_local"] if merged else None,
        "last_timestamp": measured_at,
        "latest_indoor_c": indoor,
        "latest_setpoint_c": setpoint,
        "dp1_raw": dp1_raw if type(dp1_raw) is bool else None,
        "dp2_raw": dp2_raw,
        "dp106_raw": dp106_raw,
        "dp32_raw": dp32_raw if isinstance(dp32_raw, str) else None,
        "thermostat_state": thermostat_state,
        "heat_call_state": heat_call_state,
        "source": "EMOS/Tuya cloud snapshot",
    }
    atomic_json(DATA / "indoor-latest.json", latest)
    (DATA / "indoor-dp-diagnostic.json").write_text(
        json.dumps({
            "generated_at": now.isoformat(),
            "note": "Sanitized current scalar Tuya/EMOS datapoints for relay-status verification; no device identifiers or credentials.",
            "dps": diagnostic_dps,
        }, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    print(json.dumps({
        "ok": True,
        "indoor_c": indoor,
        "setpoint_c": setpoint,
        "dp1_raw": dp1_raw if type(dp1_raw) is bool else None,
        "dp2_raw": dp2_raw,
        "dp106_raw": dp106_raw,
        "dp32_raw": dp32_raw if isinstance(dp32_raw, str) else None,
        "thermostat_state": thermostat_state,
        "heat_call_state": heat_call_state,
        "device_online": device_online,
        "connectivity_sources": connectivity_sources,
        "points": len(merged),
        "live_mode": live_mode,
        "persist_snapshot": persist_snapshot,
        "history_changed": history_changed,
        "archive": str(archive_file.relative_to(ROOT)) if persist_snapshot else None,
        "history_ok": bool(history_status.get("ok")),
        "history_rows": len(history_rows),
        "history_temperature_points": len(cloud_points),
        "archive_snapshot_points": len(archive_snapshot_points),
        "raw_event_recovery_points": len(raw_event_points),
    }, ensure_ascii=False))
    write_status({"ok": True, "stage": "completed", "device_online": device_online,
                  "fetched_at": timestamp, "measured_at": measured_at,
                  "history_complete": bool(history_status.get("ok"))})
    return 0


def write_status(payload):
    path = DATA / "indoor-collector-status.json"
    previous = load_json(path, {})
    now = iso(utc_now())
    status = {**previous, "schema_version": 2, "generated_at": now, **payload}
    status["category"] = payload.get("category")
    status["last_result"] = {"at": now, "ok": payload.get("ok") is True,
                             "category": payload.get("category"), "stage": payload.get("stage")}
    if payload.get("ok") is True:
        status["last_success_at"] = now
        status["last_measured_at"] = payload.get("measured_at") or previous.get("last_measured_at")
        status["next_attempt_not_before"] = None
    elif payload.get("stage") != "attempting":
        status["last_error"] = {"at": now, "category": payload.get("category", "internal")}
    if "device_online" in payload:
        flag = payload["device_online"]
        status["device"] = {"state": "online" if flag is True else "offline" if flag is False else "unknown", "checked_at": now}
    # Remove legacy free-text provider errors; no credentials or provider messages in public status.
    for key in ("error", "error_type", "connectivity_sources", "note"):
        status.pop(key, None)
    atomic_json(path, status)
    return status


def run():
    previous = load_json(DATA / "indoor-collector-status.json", {})
    now = utc_now()
    write_status({"ok": False, "stage": "attempting", "last_attempt_at": iso(now), "attempt_id": str(uuid.uuid4())})
    deferred = parse_instant(previous.get("next_attempt_not_before"))
    if deferred and now < deferred:
        write_status({"ok": False, "stage": "deferred", "category": "retry_after"})
        return 76
    try:
        return main()
    except DeviceOffline:
        write_status({"ok": False, "stage": "device_offline", "category": "device_offline", "device_online": False})
        return 76
    except Exception as exc:
        err = classify_exception(exc)
        payload = {"ok": False, "stage": "error", "category": err.category}
        if err.retry_after:
            payload["next_attempt_not_before"] = iso(utc_now() + timedelta(seconds=err.retry_after))
        write_status(payload)
        print(json.dumps({"ok": False, "category": err.category}))
        return 75 if err.category == "session_limit" else 76 if err.retryable or err.category == "invalid_response" else 1


if __name__ == "__main__":
    raise SystemExit(run())
