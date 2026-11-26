"""Bounded job execution, exact source observation reuse and finite validation.

Only immutable source observations are reusable. A candidate receives its own
checks. Background work is a finite checklist, never an optimization wave or
an AI decision loop. Native sub-stages keep their existing <=10 s budgets.
"""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import time

from .identity import MODULE, digest, inspection, require, observation_code_identity
from .thermal_transport import MAX_WORK_UNITS as THERMAL_MAX_WORK_UNITS

SOURCE_OBSERVATIONS = frozenset(
    ("world", "native_source", "fields_source", "craft_source", "bulk_current_source")
)
WORKER_MAX_SECONDS = 300.0  # finite coordinators only; native leaves stay <10s
# Durable thermal work has a strict finite unit cap and no long native leaf.
# Only the non-native checklist watchdog covers the full resumable plan.
VALIDATION_MAX_SECONDS = 600.+2*THERMAL_MAX_WORK_UNITS*10.


def required_gates(construction):
    """Every completed edit receives the same complete independent checklist."""
    from .identity import GATES

    require(construction.get("transaction_kind") == "bulk_edit",
            "durable_bulk_edit_revision_required")
    return (*GATES, "bulk_fill", "bulk_power_material", "bulk_partitions", "bulk_bypass", "bulk_returns", "bulk_mechanical",
            "bulk_current_source", "bulk_current_candidate", "current_pair", "functional", "thermal", "kelvin_pair", "assembly_pair")


def _cache_path(workspace, job, step):
    key = {
        name: job[name]
        for name in (
            "board",
            "source",
            "source_sha256",
            "source_family",
            "footprint_table_sha256",
            "reporting_build",
        )
    }
    key["observation_code_identity"] = observation_code_identity(job.get('code_identity'))
    key["authority_inputs"] = job.get("authority_inputs")
    key["environment_identity"] = job.get("environment_identity")
    key["step"] = step
    key["native_tool_identity"] = job.get("native_tool_identity")
    key["library_identity"] = job.get("library_identity")
    return workspace / "source-observations" / (digest(key) + ".json")


def run(workbench, token, step, *, slots_locked=False):
    path, job = workbench._job(token)
    target = path.parent / (step + ".json")
    if target.exists():
        record = json.loads(target.read_text())
        if step!='world'and(step!='construct'or record.get('complete')is True):
            require(
                record.get("candidate_sha256") == inspection.sha(job["candidate"]),
                "checked_candidate_changed",
            )
        return record
    if step=='construct':
        from .construction_transport import advance
        return advance(workbench,path,job)
    if step=='thermal':
        from .thermal_transport import advance
        return advance(workbench,path,job)
    cache = (
        _cache_path(workbench.workspace, job, step)
        if step in SOURCE_OBSERVATIONS or step.startswith('requirements_source_')
        else None
    )
    if cache and cache.is_file():
        cached = json.loads(cache.read_text())
        require(
            cached.get("source_sha256") == job["source_sha256"],
            "source_observation_identity_changed",
        )
        result = cached.get("result", {})
        if result.get("report"):
            require(
                inspection.sha(result["report"]) == result["report_sha256"],
                "cached_source_report_changed",
            )
        record = dict(
            cached,
            candidate_sha256=inspection.sha(job["candidate"]),
            source_observation_reused=True,
        )
        inspection.write_json(target, record)
        return record
    # These finite coordinators launch separately killable native leaves.
    if step in ("kelvin_pair","functional"):
        if not slots_locked:
            import fcntl

            with (workbench.workspace / ".receiver-slots.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                return run(workbench, token, step, slots_locked=True)
        running = path.parent / (step + ".running.json")
        if running.exists():
            record = json.loads(running.read_text())
            require(
                step == "construct"
                or record["candidate_sha256"] == inspection.sha(job["candidate"]),
                "running_candidate_changed",
            )
            if time.time() - record["started"] > WORKER_MAX_SECONDS + 2:
                record = dict(
                    complete=False,
                    error="bounded_worker_expired",
                    candidate_sha256=inspection.sha(job["candidate"]),
                )
                inspection.write_json(target, record)
                return record
            return dict(complete=False, status="running", job=token, gate=step)
        active = [
            entry
            for entry in workbench.workspace.glob("*/*.running.json")
            if entry.name != "validate.running.json"
            and not entry.with_name(
                entry.name.replace(".running.json", ".json")
            ).exists()
            and time.time() - json.loads(entry.read_text())["started"]
            <= WORKER_MAX_SECONDS + 2
        ]
        if len(active) >= 2:
            return dict(
                complete=False, status="waiting_for_receiver_slot", job=token, gate=step
            )
        with (path.parent / (step + ".worker.log")).open("wb") as log:
            process = subprocess.Popen(
                [sys.executable, str(MODULE), "--worker", str(path), step, str(target)],
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                start_new_session=True,
            )
        inspection.write_json(
            running,
            dict(
                pid=process.pid,
                started=time.time(),
                candidate_sha256=inspection.sha(job["candidate"]),
            ),
        )
        return dict(complete=False, status="running", job=token, gate=step)
    try:
        inspection.bounded(
            [sys.executable, str(MODULE), "--worker", str(path), step, str(target)],
            timeout=9.7,
        )
        record = json.loads(target.read_text())
        require(
            record.get("candidate_sha256") == inspection.sha(job["candidate"]),
            "worker_candidate_changed",
        )
        if cache and record.get("complete") is True and record.get('result',{}).get('complete')is True:
            cached = dict(record, source_sha256=job["source_sha256"])
            inspection.write_json(cache, cached)
    except (RuntimeError, ValueError, OSError, json.JSONDecodeError) as exc:
        record = dict(
            complete=False,
            error=str(exc),
            candidate_sha256=inspection.sha(job["candidate"]),
            retry_policy="No identical failed decision retry; inspect the concrete refusal.",
        )
        inspection.write_json(target, record)
    return record


def validate_worker(job_path):
    """Finite checklist coordinator. No candidate construction or redesign loop."""
    from .workbench import Workbench
    from .identity import check_passed

    path = Path(job_path)
    job = json.loads(path.read_text())
    workbench = Workbench(path.parent.parent)
    started = time.monotonic()
    deadline = started + VALIDATION_MAX_SECONDS
    result = dict(ok=False, complete=False, job=job["token"], release_authority=False)
    try:
        for step in ("construct",):
            while True:
                record = run(workbench, job["token"], step)
                if record.get("status") in ("running", "waiting_for_receiver_slot"):
                    require(
                        time.monotonic() < deadline,
                        "finite_validation_checklist_deadline",
                    )
                    time.sleep(0.2)
                    continue
                require(
                    record.get("complete") is True,
                    "construction_failed:" + str(record.get("error")),
                )
                break
        gates = required_gates(record["result"])
        observations = {}
        for step in gates:
            while True:
                try:
                    record = run(workbench, job["token"], step)
                except Exception as exc:
                    record = dict(complete=False,error=type(exc).__name__+':'+str(exc),
                        candidate_sha256=inspection.sha(job["candidate"]))
                    inspection.write_json(path.parent/(step+'.json'),record)
                if record.get("status") in ("running", "waiting_for_receiver_slot"):
                    require(
                        time.monotonic() < deadline,
                        "finite_validation_checklist_deadline",
                    )
                    time.sleep(0.2)
                    continue
                # Independent failures are diagnostics, not a reason to hide
                # subsequent independent observations of this same snapshot.
                observations[step] = dict(complete=record.get("complete") is True,
                    passed=check_passed(record,step), error=record.get("error"),
                    result=record.get("result",{}).get("errors",[]),
                    source_observation_reused=record.get("source_observation_reused",False),
                    elapsed_s=record.get("elapsed_s"),
                    full_evidence_path=str(path.parent/(step+".json")))
                break
        result["gate_diagnostics"] = observations
        result.update(workbench.verdict(job["token"]), complete=True)
    except Exception as exc:
        result["error"] = type(exc).__name__ + ":" + str(exc)
    result["candidate_sha256"] = inspection.sha(job["candidate"])
    result["validation_elapsed_s"] = round(time.monotonic()-started,6)
    inspection.write_json(path.parent / "validate.json", result)
    if result.get("ok") is not True:
        workbench.journal.transition(
            job["token"],
            "failed",
            str(result.get("error", result.get("failed", [])))[:2000],
        )
