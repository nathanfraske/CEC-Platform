"""Exact source and evidence contracts."""

from __future__ import annotations
import hashlib, json
from pathlib import Path
from cec_pipeline.legacy import ROOT, bootstrap

bootstrap()
import cec_suite_inspection as inspection
from . import geometry as design

MODULE = ROOT / "scripts/cec_bulk_workbench.py"
MAX_JSON = 1024 * 1024
GATES = (
    "native_source",
    "native_candidate",
    "transaction_delta",
    "pair_integrity",
    "fields_source",
    "fields_candidate",
    "craft_source",
    "craft_candidate",
)
INSTRUCTIONS = (
    "Inspect native geometry and source contracts first. Author explicit edits in integer nm. "
    "Use edit_begin/edit_apply for durable whole-region batches; unfinished frames may have opens, "
    "unrouted copper and DRC faults. Inspect, branch or roll back freely. edit_finalize freezes and "
    "refills one revision for independent validation; edit-time integrity is not physical acceptance. "
    "Explicit transaction intent authorizes deliberate movement and replacement of layout-locked items. "
    "Locks record layout intent; final netlist, rated current, Kelvin, return, mating and fabrication "
    "requirements remain authoritative. Derived geometry annotations may be regenerated. "
    "Stage only private candidates, then run every required independent check. Failed/unknown checks "
    "cannot select a candidate. Read actual before/after plots. No manufacturing/release authority. "
    "Generic completed-candidate current/Kelvin/thermal/assembly receiving is mandatory; native DRC alone is insufficient."
)


def require(ok, message):
    if not ok:
        raise ValueError(message)


def digest(value):
    return hashlib.sha256(
        json.dumps(
            value, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode()
    ).hexdigest()


def code_identity():
    """Bind package and retained validator implementations, not just a launcher."""
    # Validators import one another lazily. Bind the full local Python tree
    # instead of pretending a short hand-maintained list is its closure.
    paths = list((ROOT / "scripts").rglob("*.py"))
    paths.extend((ROOT / "ops").rglob("*.py"))
    paths.extend(sorted(Path(__file__).parent.glob("*.py")))
    paths.extend(sorted((ROOT / "src/cec_pipeline").rglob("*.py")))
    paths.extend(sorted((ROOT / "experiments/legacy_2026").glob("*.py")))
    paths.append(ROOT / "cec-policy.json")
    paths.extend((ROOT / "beta").rglob("pipeline-policy.json"))
    return {str(path.relative_to(ROOT)): inspection.sha(path) for path in paths}


def observation_code_identity(identity=None):
    """Conservative observer closure, independent of author-only controls.

    Keep every retained native/physics module, policy, receiving dispatcher,
    workbench acceptance rule and validator coordinator. Only explicit pure
    author/transport modules are excluded. A validator edit invalidates cached
    observations; an editor or MCP schema edit does not re-export the source.
    """
    author_only={
        'src/cec_campaign/edit_ops.py','src/cec_campaign/edit_diagnostics.py',
        'src/cec_campaign/edits.py',
        'src/cec_campaign/construction.py','src/cec_campaign/protocol.py',
        'src/cec_campaign/cli.py',
    }
    return {key:value for key,value in (code_identity()if identity is None else identity).items()
            if key not in author_only}


def evidence_summary(record):
    """Keep tool context small; full immutable evidence remains on disk."""
    result = record.get("result", {})
    keys = (
        "ok",
        "complete",
        "scope",
        "errors",
        "reason",
        "status",
        "counts",
        "blocking_count",
        "issue_count",
        "non_octilinear_count",
        "craft_ok",
        "geometry_ok",
        "elapsed_s",
    )
    summary = {key: result[key] for key in keys if key in result}
    stack = []

    def walk(value, at, depth=0):
        if depth > 8 or len(stack) >= 32 or type(value) is not dict:
            return
        if (
            value.get("errors")
            or value.get("ok") is False
            or value.get("complete") is False
        ):
            stack.append(
                dict(
                    path=at,
                    ok=value.get("ok"),
                    complete=value.get("complete"),
                    errors=value.get("errors", []),
                    reason=value.get("reason"),
                )
            )
        for key, child in value.items():
            if type(child) is dict:
                walk(child, at + "." + str(key), depth + 1)

    walk(result, "result")
    blockers = [r for r in result.get("interactions", []) if r.get("blocking")]
    if blockers:
        summary["blocking_interactions"] = blockers[:8]
    summary["failure_stack"] = stack
    summary["detail_is_compact_full_evidence_is_separate"] = True
    return dict(
        complete=record.get("complete") is True,
        result=summary,
        **{
            k: record[k]
            for k in ("error", "candidate_sha256", "status", "message")
            if k in record
        },
    )


def check_passed(record, gate=None):
    result = record.get("result", {})
    passed = (
        record.get("complete") is True
        and result.get("complete") is True
        and result.get("ok") is True
    )
    if gate in ('native_source','native_candidate'):
        # Native tool execution can succeed while its report contains real
        # opens/errors. Grouped gate results must report physical closure,
        # rather than confusing a completed observer with a passing board.
        counts=result.get('counts',{})
        passed &= all(type(counts.get(key))is int and counts[key]==0
                      for key in('opens','errors','exclusions'))
    return passed


def family(path):
    """Exact native artifact family; non-stem semantic inputs bind in authority.inputs."""
    path = Path(path)
    files = sorted(p for p in path.parent.glob(path.stem + ".*") if p.is_file())
    require(
        len(files) <= 64 and sum(p.stat().st_size for p in files) <= 64 * 1024 * 1024,
        "bounded_source_family_required",
    )
    return {p.name: inspection.sha(p) for p in files}
