"""One bounded EMOS session; acquisition and Git publication have separate outcomes.

No device writes. This entry point refuses to run outside the production main workflow.
The publisher can be tested against a disposable local bare Git repository.
"""
from __future__ import annotations

import json
import base64
import os
import signal
import subprocess
import time
import urllib.request
from datetime import timedelta
from pathlib import Path

from indoor_state import atomic_json, iso, parse_instant, read_json, utc_now

ROOT = Path(__file__).resolve().parents[1]
PUBLIC_FILES = [
    "data/indoor-history.json", "data/indoor-latest.json", "data/indoor-history-status.json",
    "data/indoor-collector-status.json", "data/indoor-publication-status.json",
    "data/indoor-session-status.json", "data/indoor-dp-diagnostic.json",
    "data/indoor-thermal-model.json", "data/dwd-sohland-live.json",
    "data/chmi-live.json", "data/radar-live.json",
]


def git(root, *args, check=True):
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, check=check, timeout=90)


def merged_pending_bytes(name, remote, pending):
    """Preserve remote archive bytes; append only records absent from that archive.

    Concurrent derived-history writers are merged by timestamp; ordinary summaries
    keep the newer generated_at. No original archive file is deleted or truncated.
    """
    if remote is None:
        return pending
    if remote == pending:
        return remote
    if Path(name).suffix == ".jsonl":
        from collect_indoor_emos import event_key
        def key(line):
            try:
                row = json.loads(line)
                return event_key(row) if "timeStamp" in row else (row.get("fetched_at") or row.get("timestamp_local"), row.get("source"))
            except ValueError:
                return ("unparsed", line)
        known = {key(line) for line in remote.splitlines()}
        added = []
        for line in pending.splitlines():
            if line and key(line) not in known:
                known.add(key(line)); added.append(line)
        if added:
            return remote + (b"\n" if remote and not remote.endswith(b"\n") else b"") + b"\n".join(added) + b"\n"
        return remote
    ours, theirs = json.loads(pending), json.loads(remote)
    if Path(name).name == "indoor-history.json":
        points = {row["timestamp_local"]: row for row in theirs.get("points", [])}
        points.update({row["timestamp_local"]: row for row in ours.get("points", [])})
        # Offset strings sort incorrectly during the repeated autumn hour.
        ours["points"] = sorted(points.values(), key=lambda row: (
            parse_instant(row["timestamp_local"], legacy_local=True).timestamp()
            if parse_instant(row["timestamp_local"], legacy_local=True) else float("-inf")))
    else:
        older = parse_instant(ours.get("generated_at") or ours.get("generated_at_utc"))
        newer = parse_instant(theirs.get("generated_at") or theirs.get("generated_at_utc"))
        if older and newer and newer > older:
            return remote
    return (json.dumps(ours, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")


def merge_pending(path, pending):
    remote = path.read_bytes() if path.exists() else None
    value = merged_pending_bytes(path.name, remote, pending)
    if value == remote:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("wb") as handle:
        handle.write(value)
        handle.flush()
        os.fsync(handle.fileno())
    temporary.replace(path)


class Publisher:
    def __init__(self, root, spool, sleep=time.sleep):
        self.root, self.spool, self.sleep = Path(root), Path(spool), sleep
        self.spool.mkdir(parents=True, exist_ok=True)
        self.receipt_file = self.spool / "receipt.json"
        self.receipt = read_json(self.receipt_file) or read_json(self.root / "data/indoor-publication-status.json")
        self.pending = {}
        self.pending_file = self.spool / "pending.json"
        if self.pending_file.exists():
            # A corrupt checkpoint must stop startup, not silently lose its rows.
            saved = json.loads(self.pending_file.read_text(encoding="utf-8"))
            self.pending = {name: base64.b64decode(value, validate=True) for name, value in saved.items()}
        self.synchronized = not bool(self.pending)

    def capture(self):
        captured = dict(self.pending)
        for name in PUBLIC_FILES + [p.relative_to(self.root).as_posix() for p in (self.root / "data/indoor-cloud").glob("*.jsonl")]:
            path = self.root / name
            if path.exists():
                # A reset/replay may have restored only part of the checkout.
                # Union archives with the previous buffer, never replace them.
                captured[name] = merged_pending_bytes(name, captured.get(name), path.read_bytes())
        atomic_json(self.pending_file, {name: base64.b64encode(value).decode("ascii") for name, value in captured.items()})
        self.pending = captured  # A failed read/merge/checkpoint leaves the old buffer intact.

    def refresh(self):
        self.synchronized = False
        try:
            self.capture()  # Capture before any destructive local reset.
            git(self.root, "fetch", "origin", "main")
            git(self.root, "reset", "--hard", "origin/main")
            for name, value in self.pending.items():
                merge_pending(self.root / name, value)
            self.synchronized = True
            return True
        except (subprocess.SubprocessError, OSError, ValueError):
            self.failed("publication_sync")
            return False

    def stage_status(self):
        atomic_json(self.root / "data/indoor-publication-status.json", {
            **self.receipt, "schema_version": 2, "generated_at": iso(utc_now()),
            "status": "pending", "last_attempt_at": iso(utc_now()),
            "acknowledgement": "last_success_at is a completed earlier push; its receipt travels with the next publication",
        })

    def publish(self):
        try:
            return self._publish()
        except subprocess.TimeoutExpired:
            self.failed("publication_timeout")
        except (subprocess.SubprocessError, OSError, ValueError):
            self.failed("publication_local")
        return False

    def _publish(self):
        if not self.synchronized and not self.refresh():
            return False  # Never stage or push a partially restored checkout.
        self.stage_status()
        self.capture()
        for attempt in range(3):
            paths = [name for name in self.pending if (self.root / name).exists()]
            if paths:
                git(self.root, "add", "--", *paths)
            if git(self.root, "diff", "--cached", "--quiet", check=False).returncode != 0:
                git(self.root, "commit", "-m", "data: indoor live " + iso(utc_now()))
            # An unchanged index can still have an unpushed commit from a failed
            # attempt. Only a successful push acknowledges publication.
            for push_attempt in range(6):
                result = git(self.root, "push", "origin", "HEAD:main", check=False)
                if result.returncode == 0:
                    self.receipt = {"schema_version": 2, "status": "ok", "last_success_at": iso(utc_now()),
                                    "last_success_commit": git(self.root, "rev-parse", "HEAD").stdout.strip(),
                                    "last_result": {"ok": True},
                                    "last_error": self.receipt.get("last_error")}
                    atomic_json(self.receipt_file, self.receipt)
                    atomic_json(self.pending_file, {})
                    self.pending = {}
                    return True
                message = (result.stdout + result.stderr).lower()
                if any(term in message for term in ("non-fast-forward", "fetch first", "[rejected]")):
                    break
                if not any(term in message for term in ("500", "502", "503", "504", "connection", "rpc failed", "temporarily", "timed out", "tls")):
                    self.failed("publication_rejected"); return False
                if push_attempt < 5:
                    self.sleep((10, 20, 40, 60, 90)[push_attempt])
            else:
                self.failed("publication_transport"); return False
            if attempt < 2:
                if not self.refresh():  # Reapply results, never recollect/re-login on a Git conflict.
                    return False
        self.failed("publication_conflict")
        return False

    def failed(self, category):
        self.receipt = {**self.receipt, "status": "error", "last_result": {"ok": False, "category": category},
                        "last_error": {"at": iso(utc_now()), "category": category}}
        atomic_json(self.receipt_file, self.receipt)
        print(json.dumps({"publication": "error", "category": category}), flush=True)


class SessionDiagnostics:
    def __init__(self, path, session_id, *, now=None, run_created_at=None, job_started_at=None):
        self.path = Path(path)
        now = now or utc_now()
        prior = read_json(self.path)
        previous = prior.get("current") or {}
        ended = parse_instant(previous.get("ended_at"))
        self.previous = (prior.get("previous", []) + ([previous] if previous else []))[-8:]
        self.current = {"id": session_id, "run_created_at": run_created_at, "started_at": iso(now),
                        "job_started_at": job_started_at, "start_phase": "collector_process_after_checkout",
                        "ended_at": None, "end_reason": None, "successful_cycles": 0, "failed_cycles": 0,
                        "publication_successes": 0, "publication_failures": 0,
                        "last_measured_at": previous.get("last_measured_at"), "last_error_category": None,
                        "previous_session_id": previous.get("id"),
                        "gap_from_previous_end_seconds": max(0, (now - ended).total_seconds()) if ended else None,
                        "previous_end_known": ended is not None}
        created = parse_instant(run_created_at)
        job_start = parse_instant(job_started_at)
        self.current["run_creation_to_collector_start_seconds"] = max(0, (now - created).total_seconds()) if created else None
        self.current["run_creation_to_job_start_seconds"] = max(0, (job_start - created).total_seconds()) if created and job_start else None
        self.save()

    def cycle(self, rc, status):
        key = "successful_cycles" if rc == 0 and status.get("ok") is True else "failed_cycles"
        self.current[key] += 1
        self.current["last_cycle_at"] = iso(utc_now())
        self.current["last_measured_at"] = status.get("last_measured_at") or self.current["last_measured_at"]
        if key == "failed_cycles":
            self.current["last_error_category"] = (status.get("last_result") or {}).get("category") or "collector_exit"
        self.save()

    def finish(self, reason):
        self.current.update(ended_at=iso(utc_now()), end_reason=reason)
        self.save()

    def save(self):
        atomic_json(self.path, {"schema_version": 1, "generated_at": iso(utc_now()), "current": self.current, "previous": self.previous})


def cycle_should_stop(rc):
    return rc not in (0, 76)


def run_metadata():
    token, repo, run = (os.getenv(k) for k in ("GH_TOKEN", "GITHUB_REPOSITORY", "GITHUB_RUN_ID"))
    if not all((token, repo, run)):
        return {}
    try:
        request = urllib.request.Request(f"https://api.github.com/repos/{repo}/actions/runs/{run}",
                                         headers={"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json"})
        with urllib.request.urlopen(request, timeout=15) as response:
            created = json.load(response).get("created_at")
    except Exception:
        created = None
    job_started = None
    try:
        request = urllib.request.Request(f"https://api.github.com/repos/{repo}/actions/runs/{run}/jobs?per_page=100",
                                         headers={"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json"})
        with urllib.request.urlopen(request, timeout=15) as response:
            jobs = json.load(response).get("jobs", [])
        job_started = next((job.get("started_at") for job in jobs if job.get("name") == "collect-indoor" and job.get("status") == "in_progress"), None)
    except Exception:
        pass
    return {"created_at": created, "job_started_at": job_started}


def run_session(root, spool, *, cycles=44, interval=420, collect=None, auxiliary=None, publisher=None, sleep=time.sleep, created_at=None, job_started_at=None, dispatch=None):
    import collect_indoor_emos as collector
    collector.ROOT, collector.DATA = root, root / "data"
    collect = collect or collector.run
    publisher = publisher or Publisher(root, spool)
    if not publisher.refresh():
        print('{"session_start":"refused","category":"publication_sync"}', flush=True)
        return 1
    session = SessionDiagnostics(root / "data/indoor-session-status.json",
                                 os.getenv("GITHUB_RUN_ID", "local") + ":" + os.getenv("GITHUB_RUN_ATTEMPT", "1"),
                                 run_created_at=created_at, job_started_at=job_started_at)
    started = time.monotonic()
    reason, result = "cycle_limit", 0
    try:
        for cycle in range(1, cycles + 1):
            if time.monotonic() - started > 345 * 60 - interval:
                reason = "deadline_headroom"; break
            if cycle > 1:
                if not publisher.refresh():
                    reason, result = "publication_sync", 1
                    break
            rc = collect()
            status = read_json(root / "data/indoor-collector-status.json")
            session.cycle(rc, status)
            if rc == 0 and auxiliary:
                auxiliary(cycle)
            published = publisher.publish()  # Includes failures and 75/76 before considering stop/continue.
            session.current["publication_successes" if published else "publication_failures"] += 1
            if not published:
                session.current["last_publication_error_category"] = (publisher.receipt.get("last_error") or {}).get("category")
            if published and dispatch:
                dispatch()
            if cycle_should_stop(rc):
                reason = "session_limit" if rc == 75 else (status.get("last_result") or {}).get("category") or "collector_error"
                result = rc; break
            if cycle < cycles:
                sleep(interval)
        if session.current["successful_cycles"] == 0 and result == 0:
            result = 1
    except (KeyboardInterrupt, SystemExit):
        reason, result = "interrupted", 1
    except Exception:
        # Never log subprocess/HTTP payloads; GitHub logs still retain the safe failure category.
        reason, result = "session_internal_error", 1
    finally:
        session.finish(reason)
        try:
            if not publisher.publish():
                result = result or 1
        except Exception:
            result = result or 1
        print(json.dumps({"session": session.current, "exit_code": result}), flush=True)
    return result


def main():
    if (os.getenv("GITHUB_REF") != "refs/heads/main"
            or os.getenv("GITHUB_REPOSITORY") != "chongxxl-code/meteo-nove-hrabeci"
            or os.getenv("METEO_PRODUCTION") != "1"):
        print("Production session refused outside the authorized main workflow.")
        return 2
    import sys
    def auxiliary(cycle):
        names = ["collect_dwd_sohland_live.py", "collect_chmi_live.py"]
        if (cycle - 1) % 2 == 0:
            names.append("build_radar_live.py")
        if (cycle - 1) % 6 == 0:
            names.append("build_indoor_thermal_model.py")
        for name in names:
            result = subprocess.run([sys.executable, str(ROOT / "scripts" / name)], cwd=ROOT, check=False)
            if result.returncode:
                print(json.dumps({"auxiliary": name, "ok": False}))
    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
    git(ROOT, "config", "user.name", "github-actions[bot]")
    git(ROOT, "config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com")
    def dispatch():
        # Keep the existing deployment cadence; this hook is unreachable on a development branch.
        result = subprocess.run(["gh", "workflow", "run", "deploy-pages.yml", "--ref", "main"], cwd=ROOT, capture_output=True)
        if result.returncode:
            print('{"pages_dispatch":"failed"}')
    metadata = run_metadata()
    code = run_session(ROOT, Path(os.environ["RUNNER_TEMP"]) / "indoor-publication", auxiliary=auxiliary,
                       **metadata, dispatch=dispatch)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
