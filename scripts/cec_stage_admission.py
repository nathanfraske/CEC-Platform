"""Shared mutation admission AND analysis-status projection.

Mutation gates compare violation identities as well as counts. The separate
tri-state reporting helpers below must coexist with that API: completing an
analysis is not permission to mutate or advance a board.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import time
from collections.abc import Mapping


SCHEMA = 1


def _value(source, name, default=None):
    if isinstance(source, Mapping):
        return source.get(name, default)
    return getattr(source, name, default)


def _detail(source):
    value = _value(source, "detail", {})
    return value if isinstance(value, Mapping) else {}


def _canonical_identity(violation):
    kind = str(violation.get("type") or "unknown")
    uuids = sorted(
        str(item.get("uuid") or "")
        for item in (violation.get("items") or ())
        if item.get("uuid"))
    if uuids:
        identity = [kind, "uuid", uuids]
    else:
        fallback = sorted([
            str(item.get("description") or ""),
            round(float((item.get("pos") or {}).get("x") or 0.0), 4),
            round(float((item.get("pos") or {}).get("y") or 0.0), 4),
        ] for item in (violation.get("items") or ()))
        identity = [kind, "fallback",
                    str(violation.get("description") or ""), fallback]
    return json.dumps(identity, sort_keys=True, separators=(",", ":"))


def native_geometry_nonregression(before,after):
    """Reject a new saved native geometry fault before a placement can advance.

    Callers must first obtain complete uncapped native reports. Only three
    explicit lettering fault types can be deferred to the separate readable
    field stage. An unknown type, courtyard overlap, new copper/hole fault,
    replacement violation or increased opens never inherits that deferral.
    Existing failures remain failures; this grants no fabrication authority.
    """
    deferred={'silk_overlap','silk_over_copper','silk_edge_clearance'}
    result=dict(schema=1,scope='saved_native_geometry_delta_only',ok=False,
        complete=False,errors=[],inherited_faults_qualified=False,
        deferred_ink_is_fab_ready=False,release_authority=False)
    try:
        for report in (before,after):
            if (not isinstance(report,Mapping)
                    or type(report.get('violations')) is not list
                    or type(report.get('unconnected_items')) is not list
                    or max(len(report['violations']),len(report['unconnected_items']))>32768
                    or any(not isinstance(row,Mapping) or type(row.get('type')) is not str
                        or not row['type'] or type(row.get('items')) is not list
                        or any(not isinstance(item,Mapping) for item in row['items'])
                        for row in report['violations'])):
                raise ValueError('complete_bounded_saved_native_fault_reports_required')
        old={_canonical_identity(v) for v in before['violations']}
        new=[v for v in after['violations'] if _canonical_identity(v) not in old]
        physical=[v for v in new if v['type'] not in deferred]
        ink=[v for v in new if v['type'] in deferred]
        increased=len(after['unconnected_items'])>len(before['unconnected_items'])
        result.update(complete=True,ok=not physical and not increased,
            source_opens=len(before['unconnected_items']),candidate_opens=len(after['unconnected_items']),
            new_physical_fault_ids=sorted({_canonical_identity(v) for v in physical}),
            new_physical_fault_types=sorted({v['type'] for v in physical}),
            deferred_ink_fault_ids=sorted({_canonical_identity(v) for v in ink}),
            readable_fields_still_required=bool(ink))
        if physical:result['errors'].append('new_native_nonlettering_geometry_fault')
        if increased:result['errors'].append('saved_native_opens_increased')
    except (ValueError,TypeError,KeyError) as exc:
        result['errors'].append(type(exc).__name__+':'+str(exc))
    return result


def structural_drc_identities(metrics):
    """Return stable, JSON-safe identities from scorer-authoritative DRC rows."""
    detail = _detail(metrics)
    return sorted({
        _canonical_identity(row)
        for row in (detail.get("structural_violations") or ())
    })


def snapshot(metrics):
    """Normalize a Metrics instance or legacy metric mapping for comparison."""
    detail = _detail(metrics)
    nets = (_value(metrics, "unconn_nets", None)
            or _value(metrics, "unconnected_nets", None)
            or detail.get("unconn_nets") or ())
    identities = _value(metrics, "structural_drc_identities", None)
    if identities is None:
        identities = structural_drc_identities(metrics)
    raw_types = _value(metrics, "drc_types", None)
    if raw_types is None:
        raw_types = {}
        for violation in (detail.get("structural_violations") or ()):
            kind = str(violation.get("type") or "unknown")
            raw_types[kind] = int(raw_types.get(kind, 0)) + 1
    kelvin_topology = (_value(metrics, "kelvin_topology_faults", None)
                       or detail.get("kelvin_topology_faults") or ())
    route_topology_nets = (
        _value(metrics, "route_topology_fault_nets", None)
        or detail.get("route_topology_fault_nets") or ())
    return {
        "drc": int(_value(metrics, "drc", 0) or 0),
        "drc_types": {
            str(kind): int(count)
            for kind, count in dict(raw_types or {}).items()},
        "unconnected": int(_value(metrics, "unconnected", 0) or 0),
        "unconn_nets": sorted({str(net) for net in nets if net}),
        "kelvin_ok": bool(_value(metrics, "kelvin_ok", False)),
        "diffpair_ok": bool(_value(metrics, "diffpair_ok", False)),
        "structural_drc_identities": sorted({
            str(identity) for identity in (identities or ())}),
        "kelvin_topology_faults": sorted({
            json.dumps(row, sort_keys=True, separators=(",", ":"),
                       default=str)
            if not isinstance(row, str) else row
            for row in kelvin_topology}),
        "route_topology_fault_nets": sorted({
            str(net) for net in route_topology_nets if net}),
        "foreign_on_laid_pour": int(
            _value(metrics, "foreign_on_laid_pour", 0) or 0),
        "foreign_on_laid_pour_identities": sorted({
            str(identity) for identity in (
                _value(metrics, "foreign_on_laid_pour_identities", ())
                or ())}),
        "unconn_signature_sha256": str(
            _value(metrics, "unconn_signature_sha256", None)
            or detail.get("unconn_signature_sha256") or ""),
    }


def _identity_kind(identity):
    try:
        row = json.loads(identity)
    except (TypeError, ValueError):
        return ""
    return str(row[0] or "") if isinstance(row, list) and row else ""


def evaluate(before, after, *, require_strict=False,
             preserve_unconnected=False, allow_unconnected_growth=False,
             allowed_new_unconnected_nets=(), allowed_new_drc_types=()):
    """Compare two board scores and return a complete admission decision.

    ``require_strict`` is for repair candidates: at least one structural count
    must improve.  Finishing passes normally allow a debt-neutral mutation.
    ``preserve_unconnected`` is for cosmetic passes that have no authority to
    change routing topology at all.
    """
    old = snapshot(before)
    new = snapshot(after)
    old_nets = set(old["unconn_nets"])
    new_nets = set(new["unconn_nets"])
    old_faults = set(old["structural_drc_identities"])
    new_faults = set(new["structural_drc_identities"])
    new_kelvin_topology = sorted(
        set(new["kelvin_topology_faults"])
        - set(old["kelvin_topology_faults"]))
    new_route_topology_nets = sorted(
        set(new["route_topology_fault_nets"])
        - set(old["route_topology_fault_nets"]))
    new_foreign_pour_identities = sorted(
        set(new["foreign_on_laid_pour_identities"])
        - set(old["foreign_on_laid_pour_identities"]))
    allowed_nets = {str(net) for net in allowed_new_unconnected_nets if net}
    allowed_drc = {str(kind) for kind in allowed_new_drc_types if kind}
    all_new_unconnected_nets = sorted(new_nets - old_nets)
    new_unconnected_nets = sorted(
        set(all_new_unconnected_nets) - allowed_nets)
    all_new_drc_identities = sorted(new_faults - old_faults)
    new_drc_identities = sorted(
        identity for identity in all_new_drc_identities
        if _identity_kind(identity) not in allowed_drc)

    old_effective_drc = old["drc"] - sum(
        old["drc_types"].get(kind, 0) for kind in allowed_drc)
    new_effective_drc = new["drc"] - sum(
        new["drc_types"].get(kind, 0) for kind in allowed_drc)

    reasons = []
    if old["kelvin_ok"] and not new["kelvin_ok"]:
        reasons.append("kelvin_gate_regressed")
    if old["diffpair_ok"] and not new["diffpair_ok"]:
        reasons.append("diffpair_gate_regressed")
    if new_kelvin_topology:
        reasons.append("new_kelvin_topology_fault")
    if new_route_topology_nets:
        reasons.append("new_route_topology_fault_nets")
    if new["foreign_on_laid_pour"] > old["foreign_on_laid_pour"]:
        reasons.append("foreign_on_laid_pour_regressed")
    if new_foreign_pour_identities:
        reasons.append("new_foreign_on_laid_pour_identity")
    if (new["unconnected"] > old["unconnected"]
            and not allow_unconnected_growth):
        reasons.append("unconnected_regressed")
    if new_unconnected_nets:
        reasons.append("new_unconnected_nets")
    if preserve_unconnected and (
            new["unconnected"] != old["unconnected"]
            or new_nets != old_nets):
        reasons.append("unconnected_identity_changed")
    if new_effective_drc > old_effective_drc:
        reasons.append("drc_regressed")
    if new_drc_identities:
        reasons.append("new_structural_drc_identity")
    if (require_strict and not reasons
            and (new["unconnected"], new["drc"],
                 new["foreign_on_laid_pour"])
            >= (old["unconnected"], old["drc"],
                old["foreign_on_laid_pour"])):
        reasons.append("no_structural_improvement")

    decision = (reasons[0] if reasons else
                ("strict_structural_improvement" if require_strict
                 else "structural_debt_monotonic"))
    return {
        "schema": SCHEMA,
        "accepted": not reasons,
        "decision": decision,
        "reasons": reasons,
        "before": old,
        "after": new,
        "new_unconnected_nets": new_unconnected_nets,
        "allowed_new_unconnected_nets": sorted(
            set(all_new_unconnected_nets) & allowed_nets),
        "new_structural_drc_identities": new_drc_identities,
        "allowed_new_structural_drc_identities": sorted(
            set(all_new_drc_identities) - set(new_drc_identities)),
        "new_kelvin_topology_faults": new_kelvin_topology,
        "new_route_topology_fault_nets": new_route_topology_nets,
        "new_foreign_on_laid_pour_identities":
            new_foreign_pour_identities,
        # Endpoint hashes remain useful forensic evidence even though they are
        # intentionally not a hard gate (see module docstring).
        "unconn_endpoint_signature_changed": bool(
            old["unconn_signature_sha256"]
            and new["unconn_signature_sha256"]
            and old["unconn_signature_sha256"]
            != new["unconn_signature_sha256"]),
    }


def accepts(before, after, *, require_strict=False,
            preserve_unconnected=False, **kwargs):
    """Compatibility tuple for callers that only need yes/no plus reason."""
    result = evaluate(
        before, after, require_strict=require_strict,
        preserve_unconnected=preserve_unconnected, **kwargs)
    return bool(result["accepted"]), str(result["decision"])



def admission_ok(result):
    """Return a strict tri-state outcome without interpreting missing evidence.

    Some analyses produce trustworthy evidence (ok=True) that explicitly
    refuses the next operation (admission_gate=False). A reporting projection
    must not invert that refusal. Malformed or missing outcomes stay unknown;
    this function never creates a waiver for an actual pipeline gate.
    """
    if not isinstance(result, dict):
        return None
    execution = result.get("ok")
    explicit = result.get("admission_gate")
    if execution is False or explicit is False:
        return False
    if execution is not True:
        return None
    if "admission_gate" in result and explicit is not True:
        return None
    return True


def label(result):
    value = admission_ok(result)
    return "PASS" if value is True else "BLOCK" if value is False else "UNKNOWN"


def stage_summary(data):
    """Keep execution completion distinct from physical admission."""
    result = data.get('result') or {}
    execution = data.get('status')
    admission = admission_ok(result) if execution == 'complete' else None
    return {'execution_status': execution,
            'status': ('blocked' if admission is False else execution),
            'admission_ok': admission,
            'reason': (result.get('reason') or result.get('stop_reason')
                       or ('explicit_admission_gate_refused'
                           if result.get('admission_gate') is False else None)
                       or (data.get('failure_evidence') or {}).get('status')
                       or (data.get('failure_evidence') or {}).get('reason')),
            'error': data.get('error'),
            'failure_evidence': data.get('failure_evidence')}

def terminalize_state(path, *, process_status, exit_code):
    """Reconcile a dead owned job's running stage without altering prior evidence."""
    path = Path(path)
    if not path.is_file():
        return None
    state = json.loads(path.read_text())
    terminal = 'timed_out' if process_status=='budget_exhausted' else 'interrupted'
    changed = False
    for row in state.get('stages', {}).values():
        if row.get('status') != 'running':
            continue
        row.update(status=terminal, terminal_utc=time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
                   failure_evidence={'reason':process_status, 'exit_code':exit_code,
                                     'authority':'campaign_observed_process_exit'})
        changed = True
    if changed:
        temporary = path.with_suffix('.json.tmp')
        temporary.write_text(json.dumps(state, indent=2, default=str) + '\n')
        os.replace(temporary, path)
    return state
