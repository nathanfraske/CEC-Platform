#!/usr/bin/env python3
"""Fail-closed, product-neutral comparison of independently supplied trial evidence.

This does not solve current/thermal physics, certify a via-only edit, or replace
native final qualification. Evidence producers must use qualified methods.
Each metric object is bound to a board/case/conditions/units/domain-sealed JSON
producer receipt and each board to actual bytes. Receipts assert completion;
they are not cryptographic authentication of a producer's scientific method.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path
import re


UNITS = {"current": "A", "temperature": "degC", "route": "mm"}
METRICS = ("current", "thermal", "route", "guardrails")


def _number(value, label, *, minimum=None):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{label}: finite numeric value required")
    if minimum is not None and value < minimum:
        raise ValueError(f"{label}: must be >= {minimum}")
    return value


def _digest(path):
    result = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(chunk)
    return result.hexdigest()


def _sha(value, label):
    if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None:
        raise ValueError(f"{label}: lowercase SHA256 required")
    return value


def _pairs(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"duplicate JSON key: {key}")
        out[key] = value
    return out


def load_json(path):
    with Path(path).open(encoding="utf-8") as stream:
        return json.load(stream, object_pairs_hook=_pairs,
                         parse_constant=lambda value: (_ for _ in ()).throw(ValueError(f"invalid JSON number: {value}")))


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def metric_receipt(document, case, domain):
    """Canonical producer receipt contract (producer must establish identity).

    Adapters must not re-label an old report to create this receipt. Board and
    case identities must originate in the actual run's bound inputs.
    """
    return {"schema": "cec.via_trial_metric.v1", "status": "complete",
            "board_id": document["board_id"], "board_sha256": document["board_sha256"],
            "case_id": case["case_id"], "conditions": document["conditions"],
            "units": document["units"], "domain": domain, "values": case[domain]}


def _cases(doc, policy, base, board_path, role):
    if doc["schema"] != "cec.via_trial_evidence.v1":
        raise ValueError(f"{role}: unsupported evidence schema")
    if not isinstance(doc["board_id"], str) or not doc["board_id"].strip():
        raise ValueError(f"{role}: nonempty board_id required")
    digest = _sha(doc["board_sha256"], role)
    if digest != policy[f"{role}_sha256"] or _digest(board_path) != digest:
        raise ValueError(f"{role}: board bytes or policy digest mismatch")
    if doc["units"] != UNITS:
        raise ValueError(f"{role}: unsupported or mismatched units")
    if not isinstance(doc["conditions"], dict) or not doc["conditions"]:
        raise ValueError(f"{role}: nonempty conditions required")
    # Force JSON-safe, finite conditions even for direct Python callers.
    json.dumps(doc["conditions"], allow_nan=False)
    rows = doc["cases"]
    if not isinstance(rows, list) or not rows:
        raise ValueError(f"{role}: nonempty cases required")
    result = {}
    for case in rows:
        name = case["case_id"]
        if not isinstance(name, str) or not name.strip() or name in result:
            raise ValueError(f"{role}: duplicate/invalid case_id")
        for metric in METRICS:
            values = case[metric]
            if not isinstance(values, dict):
                raise ValueError(f"{role}/{name}/{metric}: evidence object required")
            source = case["sources"][metric]
            source_path = Path(source["path"])
            if not source_path.is_absolute():
                source_path = Path(base) / source_path
            if _digest(source_path) != _sha(source["sha256"], "source"):
                raise ValueError(f"{role}/{name}/{metric}: source digest mismatch")
            if _canonical(load_json(source_path)) != _canonical(metric_receipt(doc, case, metric)):
                raise ValueError(f"{role}/{name}/{metric}: producer receipt identity/values mismatch")
        current, thermal, route = (case[key] for key in METRICS[:3])
        for metric, keys in (("current", {"demand_A", "capacity_A"}),
                             ("thermal", {"peak_C"}),
                             ("route", {"unconnected", "drc_errors", "length_mm",
                                        "unconnected_ids", "drc_error_ids"})):
            if set(case[metric]) != keys:
                raise ValueError(f"{role}/{name}/{metric}: unexpected or missing metric fields")
        _number(current["demand_A"], "demand_A", minimum=0)
        if _number(current["capacity_A"], "capacity_A", minimum=0) == 0:
            raise ValueError("capacity_A: positive capacity required")
        _number(thermal["peak_C"], "peak_C", minimum=-273.15)
        for key in ("unconnected", "drc_errors"):
            if type(route[key]) is not int or route[key] < 0:
                raise ValueError(f"{key}: nonnegative integer required")
            ids = route["unconnected_ids" if key == "unconnected" else "drc_error_ids"]
            if (not isinstance(ids, list) or any(not isinstance(item, str) or not item.strip() for item in ids)
                    or len(set(ids)) != len(ids) or len(ids) != route[key]):
                raise ValueError(f"{key}: unique violation identities must match count")
        _number(route["length_mm"], "length_mm", minimum=0)
        if set(case["guardrails"]) != set(policy["guardrails"]):
            raise ValueError(f"{role}/{name}: guardrail coverage mismatch")
        for key, value in case["guardrails"].items():
            _number(value, key)
        result[name] = case
    if set(result) != set(policy["expected_cases"]):
        raise ValueError(f"{role}: case coverage mismatch")
    return result


def evaluate(before, after, policy, *, before_board, after_board,
             before_base=".", after_base="."):
    """Return an auditable trial verdict; malformed/missing evidence is rejection.

    Policy requires schema, exact before_sha256/after_sha256, expected_cases,
    max_peak_C, max_current_utilization, and guardrails {name:{direction,limit}}.
    Optional allowances are peak_C, utilization, length_mm, and guardrails.
    Allowances affect relative regression only, never absolute limits or counts.
    """
    errors = []
    result = {"schema": "cec.via_trial_gate.v1", "ok": False,
              "trial_accepted": False, "release_qualified": False,
              "scope": "evidence-comparison-only", "errors": errors}
    try:
        if policy["schema"] != "cec.via_trial_policy.v1":
            raise ValueError("unsupported policy schema")
        for role in ("before", "after"):
            _sha(policy[f"{role}_sha256"], role)
        if policy["before_sha256"] == policy["after_sha256"]:
            raise ValueError("trial board must differ from baseline")
        expected = policy["expected_cases"]
        if (not isinstance(expected, list) or not expected
                or any(not isinstance(x, str) or not x.strip() for x in expected)
                or len(set(expected)) != len(expected)):
            raise ValueError("expected_cases: unique nonempty names required")
        _number(policy["max_peak_C"], "max_peak_C", minimum=-273.15)
        if not 0 < _number(policy["max_current_utilization"], "max_current_utilization") <= 1:
            raise ValueError("max_current_utilization: must be > 0 and <= 1")
        if not isinstance(policy["guardrails"], dict):
            raise ValueError("guardrails policy must be an object")
        for name, rule in policy["guardrails"].items():
            if rule["direction"] not in ("min", "max"):
                raise ValueError(f"{name}: guardrail direction must be min or max")
            _number(rule["limit"], name)
        allowances = policy.get("allowances", {})
        if not isinstance(allowances, dict) or set(allowances) - {"peak_C", "utilization", "length_mm", "guardrails"}:
            raise ValueError("invalid allowances")
        guard_allowances = allowances.get("guardrails", {})
        if not isinstance(guard_allowances, dict) or set(guard_allowances) - set(policy["guardrails"]):
            raise ValueError("unknown guardrail allowance")
        for key, value in allowances.items():
            if key != "guardrails":
                _number(value, key, minimum=0)
        for key, value in guard_allowances.items():
            _number(value, key, minimum=0)
        first = _cases(before, policy, before_base, before_board, "before")
        second = _cases(after, policy, after_base, after_board, "after")
        if before["board_id"] != after["board_id"]:
            raise ValueError("board_id mismatch")
        if _canonical(before["conditions"]) != _canonical(after["conditions"]):
            raise ValueError("conditions mismatch")
        for name in expected:
            old, new = first[name], second[name]
            def check(condition, message):
                if not condition:
                    errors.append(f"{name}: {message}")
            # Candidate must meet all absolute limits; an already failing
            # baseline does not excuse an improved but still failing trial.
            old_u = old["current"]["demand_A"] / old["current"]["capacity_A"]
            new_u = new["current"]["demand_A"] / new["current"]["capacity_A"]
            check(old["current"]["demand_A"] == new["current"]["demand_A"], "load demand mismatch")
            check(new_u <= policy["max_current_utilization"], "current limit exceeded")
            check(new_u <= old_u + allowances.get("utilization", 0), "current utilization worsened")
            check(new["thermal"]["peak_C"] <= policy["max_peak_C"], "thermal limit exceeded")
            check(new["thermal"]["peak_C"] <= old["thermal"]["peak_C"] + allowances.get("peak_C", 0), "temperature worsened")
            for key in ("unconnected", "drc_errors"):
                check(new["route"][key] <= old["route"][key], f"route {key} worsened")
                identity_key = "unconnected_ids" if key == "unconnected" else "drc_error_ids"
                check(set(new["route"][identity_key]) <= set(old["route"][identity_key]), f"new route {key} identity")
            check(new["route"]["length_mm"] <= old["route"]["length_mm"] + allowances.get("length_mm", 0), "route length worsened")
            for key, rule in policy["guardrails"].items():
                sign = 1 if rule["direction"] == "max" else -1
                check(sign * new["guardrails"][key] <= sign * rule["limit"], f"guardrail {key} limit exceeded")
                check(sign * new["guardrails"][key] <= sign * old["guardrails"][key] + guard_allowances.get(key, 0), f"guardrail {key} worsened")
        result.update(before_sha256=policy["before_sha256"], after_sha256=policy["after_sha256"], cases=expected)
    except (KeyError, TypeError, ValueError, OSError, OverflowError) as exc:
        errors.append(f"incomplete_or_invalid_evidence: {exc}")
    result["ok"] = result["trial_accepted"] = not errors
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ("before", "after", "policy", "before-board", "after-board"):
        parser.add_argument("--" + flag, required=True, type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    # Never let an output path overwrite any supplied input.
    inputs = (args.before, args.after, args.policy, args.before_board, args.after_board)
    if args.output and args.output.resolve() in {path.resolve() for path in inputs}:
        parser.error("output must not overwrite an input")
    try:
        result = evaluate(load_json(args.before), load_json(args.after), load_json(args.policy),
                          before_board=args.before_board, after_board=args.after_board,
                          before_base=args.before.parent, after_base=args.after.parent)
    except (OSError, ValueError, TypeError) as exc:
        result = {"schema": "cec.via_trial_gate.v1", "ok": False, "trial_accepted": False,
                  "release_qualified": False, "errors": [f"incomplete_or_invalid_evidence: {exc}"]}
    payload = json.dumps(result, indent=2, sort_keys=True) + "\n"
    if args.output:
        # Exclusive creation also protects evidence source files, which are
        # indirectly supplied inputs rather than top-level CLI arguments.
        with args.output.open("x", encoding="utf-8") as stream:
            stream.write(payload)
    print(payload, end="")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
