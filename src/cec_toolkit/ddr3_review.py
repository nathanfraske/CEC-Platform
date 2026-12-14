"""Make channel sensitivities reviewable without relaxing any board-timing gate."""

from hashlib import sha256
from pathlib import Path
import json
from math import isfinite

from .ddr3_channel import batch
from .ddr3_slew import Study, checked


def _range(values):
    values = list(values)
    if not values or not all(isfinite(x) for x in values):
        return None
    return [min(values), max(values)]


def review(study, report):
    """Retain every non-result. Mesh comparisons are numerical screens only."""
    if report["release_authority"] is not False or study.info != report["binding"]:
        raise ValueError("invalid_study_binding")
    checks = {}
    matches = set()
    for pair in report["mesh_comparisons"]:
        fine = pair["fine"]
        job = report["cases"][fine]["config"]
        limits = study.cases[job["direction"]]["profile"]
        row = dict(
            coarse=pair["coarse"],
            tolerance_ps=limits["tolerance_ps"],
            tolerance_v=limits["tolerance_v"],
        )
        changes = pair.get("max_absolute_change")
        reasons = []
        if not changes:
            reasons.append("unresolved_comparison")
        else:
            for key in ("crossing_ps", "half_rail_p_minus_n_ps", "common_mode_v", "peak_v"):
                limit = row["tolerance_ps" if key.endswith("_ps") else "tolerance_v"]
                if key not in changes or not isfinite(changes[key]) or changes[key] > limit:
                    reasons.append(key)
            if changes.get("threshold_class_changed"):
                reasons.append("threshold_class_changed")
        row["outside_or_missing"] = reasons
        checks[fine] = row
        matches.add(pair["coarse"])
    results = {}
    directions = {"read": set(), "write": set()}
    for label, case in report["cases"].items():
        r = case["result"]
        if r["release_authority"] is not False:
            raise ValueError("invalid_case_authority")
        holds = set(r["holds"])
        if not report.get("spd"):
            holds.add("missing_module_spd")
        if label not in checks:
            holds.add("coarser_mesh" if label in matches else "no_mesh_comparison")
        elif checks[label]["outside_or_missing"]:
            holds.add("mesh_review_required")
        summary = results[label] = dict(modeled="solver" in r)
        if "solver" in r:
            strobes = r["strobe"]
            summary["held_transitions"] = []
            channels = [("DQS differential", strobes)]
            for net, pin in r["pins"].items():
                channels.append((net, pin["edges"]))
                if "moving_reference" in pin:
                    channels.append((net + " vs moving VREF", pin["moving_reference"]))
            for name, edges in channels:
                for beat, edge in enumerate(edges):
                    if "hold" in edge:
                        summary["held_transitions"].append(
                            dict(
                                signal=name,
                                beat=beat,
                                reason=edge["hold"],
                                midpoint_found="crossing_ps" in edge,
                            )
                        )
            valid = len(strobes) == 8 and all(
                "half_rail_p_minus_n_ps" in e and "hold" not in e for e in strobes
            )
            if valid:
                summary["half_rail_p_minus_n_ps"] = _range(
                    e["half_rail_p_minus_n_ps"] for e in strobes
                )
                summary["common_mode_v"] = _range(e["common_mode_v"] for e in strobes)
                summary["differential_local_v_ns"] = _range(e["local_slope_v_ns"] for e in strobes)
                if summary["half_rail_p_minus_n_ps"] is None:
                    raise ValueError("nonfinite_strobe")
            else:
                holds.add("incomplete_strobe")
            summary["rail_peak_v"] = max(
                rail["peak_v"] for p in r["pins"].values() for rail in p["receiver_rails"].values()
            )
            affected = []
            for net, pin in r["pins"].items():
                if "apertures" not in pin:
                    continue
                if len(pin["edges"]) == 8 and not any("hold" in e for e in pin["edges"]):
                    directions[case["config"]["direction"]].add(net)
                for e in pin.get("moving_reference", []):
                    if "shift_ps" in e:
                        affected.append((abs(e["shift_ps"]), net))
            if affected:
                summary["max_reference_shift_ps"], summary["reference_victim"] = max(affected)
        summary["holds"] = sorted(holds)
    expected = {n for n, v in study.info["pins"].items() if v["role"] == "DQ"}
    return dict(
        release_authority=False,
        board_sha256=study.digests["board"],
        profile=study.info["profile"],
        request_sha256=report["request_sha256"],
        modeled=sum(r["modeled"] for r in results.values()),
        missing_data={k: sorted(expected - v) for k, v in directions.items()},
        mask="unmodeled",
        mesh_checks=checks,
        cases=results,
    )


def run(inputs, experiment, output, existing=None):
    if output.exists():
        raise ValueError("new_output_directory_required")
    study = Study(inputs)
    if existing is None:
        mig = checked(json.loads(inputs.read_bytes())["files"]["mig"], inputs.parent)
        report = batch(study, experiment, mig=mig)
        raw = json.dumps(report, indent=2, allow_nan=False).encode()
    else:
        raw = existing.read_bytes()
        report = json.loads(raw)
        request = experiment.read_bytes()
        if (
            report["sha256"] != study.digests
            or report["request_sha256"] != sha256(request).hexdigest()
            or {k: v["config"] for k, v in report["cases"].items()} != json.loads(request)["cases"]
        ):
            raise ValueError("stale_channel_cache")
        modules = {
            "ddr3_spd",
            "ddr3_channel",
            "ddr3_aperture",
            "ddr3_load",
            "ddr3_slew",
            "ibis_source",
            "bus_slew",
            "bus_transient",
        }
        if set(report["code_sha256"]) != modules or any(
            sha256(Path(__file__).with_name(name + ".py").read_bytes()).hexdigest()
            != report["code_sha256"][name]
            for name in modules
        ):
            raise ValueError("channel_code_changed")
        for paths in json.loads(request).get("calibrations", {}).values():
            for entry in paths.values():
                checked(entry, experiment.parent)
        if "spd" in json.loads(request):
            checked(json.loads(request)["spd"], experiment.parent)
    result = review(study, report)
    result["evidence_sha256"] = sha256(raw).hexdigest()
    result["review_sha256"] = sha256(Path(__file__).read_bytes()).hexdigest()
    summary = json.dumps(result, indent=2, allow_nan=False)
    output.mkdir()
    (output / "evidence.json").write_bytes(raw)
    (output / "review.json").write_text(summary, encoding="utf8")
    return result


def main():
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inputs", type=Path)
    parser.add_argument("experiment", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument(
        "--existing", type=Path, help="Recheck an existing local channel result against its inputs"
    )
    args = parser.parse_args()
    r = run(args.inputs, args.experiment, args.output, args.existing)
    print(
        f"{r['modeled']} of {len(r['cases'])} cases modeled. Review holds in {args.output / 'review.json'}"
    )


if __name__ == "__main__":
    main()
