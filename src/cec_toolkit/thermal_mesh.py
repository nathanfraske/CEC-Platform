"""Optional hash-bound, steady layered field study. Never grants release."""

import json
import math
import time

from .paths import native_path, sha


def _compiled_mode(design, identity, mode_id):
    from cec_thermal_validation import scenario_inputs

    if design.get("board_sha256") != identity:
        raise ValueError("mesh_design_board_sha256_mismatch")
    found = [m for m in design["thermal_modes"] if m["id"] == mode_id]
    if len(found) != 1 or not design.get("allocations", {}).get(mode_id, {}).get("circuits_A"):
        raise ValueError("one_compiled_circuit_mode_required")
    mode = found[0]
    s = mode["scenario"]
    if mode.get("linear") is not True or set(s) - {
        "ambient",
        "h_eff",
        "component_power",
        "net_currents",
        "src_sink_override",
        "t_plating_um",
        "stackup_oz",
        "dielectric_mm",
    }:
        raise ValueError("layered_mesh_requires_explicit_supported_linear_boundaries")
    if set(mode) - {
        "id",
        "linear",
        "scenario",
        "grid_mm",
        "rise_limit_K",
        "max_drop_mV",
        "max_terminal_drop_mV",
        "max_copper_W",
    }:
        raise ValueError("unmodeled_mode_constraints")
    options = scenario_inputs(s, linear=True)
    if not options.get("net_currents") or set(options.get("src_sink_override", {})) != set(
        options["net_currents"]
    ):
        raise ValueError("explicit_terminal_banks_required")
    for net, selection in options["src_sink_override"].items():
        for side, key in (("src", "source_pad_uuids"), ("sink", "sink_pad_uuids")):
            branch_pads = [
                p
                for row in selection.get(side + "_branches_A", [])
                for p in row.get("pad_uuids", [])
            ]
            if not branch_pads or sorted(branch_pads) != sorted(selection.get(key, [])):
                raise ValueError("missing_or_duplicate_terminal_branch_scope:" + net)
    if not math.isfinite(s.get("ambient", math.nan)) or not s.get("h_eff", 0) > 0:
        raise ValueError("explicit_ambient_and_positive_combined_h_required")
    if not math.isfinite(mode["rise_limit_K"]) or mode["rise_limit_K"] <= 0:
        raise ValueError("invalid_rise_limit")
    for ref, w in design["allocations"][mode_id]["series_W"].items():
        if not math.isclose(s.get("component_power", {}).get(ref, -1), w, rel_tol=1e-9):
            raise ValueError("series_loss_missing_or_counted_twice:" + ref)
    for key in ("max_drop_mV", "max_terminal_drop_mV", "max_copper_W"):
        for net, x in mode.get(key, {}).items():
            if net not in s["net_currents"] or not math.isfinite(x) or x < 0:
                raise ValueError("invalid_net_limit:" + net)
    return mode, options


def _validate(design, identity, args):
    mode, options = _compiled_mode(design, identity, args["mode"])
    grids = args.get("grids_mm", [0.8, 0.56, 0.4])
    if (
        len(grids) not in (1, 3, 4, 5)
        or any(not math.isfinite(x) or not 0.1 <= x <= 2 for x in grids)
        or any(b > a / 1.1 for a, b in zip(grids, grids[1:]))
    ):
        raise ValueError("one_or_three_to_five_decreasing_grids_required")
    if not 0 < args["plating_um"] <= 100 or not 0 <= args.get("top_fraction", 0.5) <= 1:
        raise ValueError("invalid_plating_or_cooling")
    options["t_plating_um"] = args["plating_um"]
    if "combined_h" in args:
        if not math.isfinite(args["combined_h"]) or args["combined_h"] <= 0:
            raise ValueError("invalid_cooling_sensitivity")
        options["h_eff"] = args["combined_h"]
    return mode, options, grids


def _raw_checks(design, mode, runs, requested):
    from cec_thermal_validation import compare
    from .circuit_results import evaluate

    errors = []
    issues = []
    pending = []
    deltas = []
    for a, b in zip(runs, runs[1:]):
        tests = compare(a, b)
        if a["peak_layer"] != b["peak_layer"]:
            tests.append("peak_layer_changed")
        # Report signed changes in the optional pickup measurements. A
        # stable total loss cannot establish local sense voltage accuracy.
        offsets = {}
        for net, field in a.get("fields", {}).items():
            for name, tap in field.get("open_circuit_taps", {}).items():
                other = b["fields"][net]["open_circuit_taps"][name]
                if tap["uuid"] != other["uuid"]:
                    tests.append("tap_changed:" + name)
                offsets[name] = {
                    side: [
                        y - x for x, y in zip(values, other["tap_minus_bank_mV"][side], strict=True)
                    ]
                    for side, values in tap["tap_minus_bank_mV"].items()
                }
        errors.extend(tests)
        deltas.append(
            dict(
                grids_mm=[a["pitch_mm"], b["pitch_mm"]],
                change_K=b["rise_K"] - a["rise_K"],
                tap_offset_changes_mV=offsets,
                findings=tests,
            )
        )
    mesh = dict(
        runs=runs,
        errors=errors,
        tolerances=dict(relative_loss=0.05, delta_K=1.0, regional_fraction=0.15, bin_mm=5.0),
    )
    required = max(3, requested)
    circuits = evaluate(design, mode["id"], mesh, issues, pending, required_grids=required)
    if len(runs) != required:
        pending.append("all_requested_grids_and_at_least_three_required")
    for row in runs:
        for net, field in row.get("fields", {}).items():
            if field.get("lateral_copper", {}).get("review"):
                errors.append("unresolved_lateral_copper:" + net)
        if row["rise_K"] > mode["rise_limit_K"]:
            issues.append("rise_limit_exceeded")
        for key, metric in (
            ("max_drop_mV", "equivalent_drop_mV"),
            ("max_terminal_drop_mV", "terminal_span_mV"),
            ("max_copper_W", "copper_W"),
        ):
            for net, x in mode.get(key, {}).items():
                if row[metric][net] > x:
                    issues.append(key + ":" + net)
    raw_stable = bool(len(runs) == required and not errors)
    return errors, issues, pending, deltas, circuits, raw_stable


def _results(design, mode, runs, requested=3):
    from cec_thermal_phase import PHASES
    from cec_thermal_refine import FACTORS

    errors, issues, pending, deltas, circuits, raw_stable = _raw_checks(
        design, mode, runs, requested
    )
    phase_peaks = []
    previous = None
    for index, row in enumerate(runs):
        review = row.get("phase_review", {})
        errors.extend(review.get("findings", []))
        cases = review.get("cases", [])
        for case in cases:
            phase_peaks.append(case["rise_K"])
            if case["rise_K"] > mode["rise_limit_K"]:
                issues.append("phase_rise_limit_exceeded")
        offsets = tuple(tuple(c["offset_cells"]) for c in cases)
        if not review.get("complete") or offsets != PHASES:
            errors.append("grid_phase_unassessed")
            previous = None
            continue
        if previous is not None:
            changes = [
                dict(offset_cells=c["offset_cells"], change_K=c["rise_K"] - p["rise_K"])
                for p, c in zip(previous, cases, strict=True)
            ]
            deltas[index - 1]["phase_changes"] = changes
            if any(abs(c["change_K"]) > 1.0 for c in changes):
                errors.append("grid_phase_pitch_change")
        previous = cases
    local = runs[-1].get("local_refinement", {}) if runs else {}
    levels = local.get("levels", [])
    refined = [c["rise_K"] for level in levels for c in level["cases"]]
    controls = [
        c["centroid_control"]["rise_K"]
        for level in levels
        for c in level["cases"]
        if "centroid_control" in c
    ]
    if any(rise > mode["rise_limit_K"] for rise in controls):
        issues.append("centroid_control_rise_limit_exceeded")
    if any(rise > mode["rise_limit_K"] for rise in refined):
        issues.append("refined_rise_limit_exceeded")
    measured = (
        local.get("complete") is True
        and tuple(level["factor"] for level in levels) == FACTORS
        and all(
            tuple(tuple(c["offset_cells"]) for c in level["cases"]) == PHASES for level in levels
        )
    )
    errors.extend(local.get("findings", []))
    if not measured:
        errors.append("local_refinement_unassessed")
    stable = raw_stable and not errors
    return dict(
        status="limits_exceeded"
        if issues
        else "diagnostic_only"
        if stable and not pending
        else "review",
        grid_sensitivity_passed=stable,
        raw_grid_sensitivity_passed=raw_stable,
        worst_local_phase_rise_K=max(phase_peaks, default=None),
        worst_refined_rise_K=max(refined, default=None),
        worst_centroid_control_rise_K=max(controls, default=None),
        local_refinement_complete=measured,
        local_sensitivity_passed=measured and not local.get("findings"),
        grid_errors=sorted(set(errors)),
        changes=deltas,
        circuits=circuits,
        limit_findings=sorted(set(issues)),
        unassessed_limits=pending,
        worst_rise_K=max((q["rise_K"] for q in runs), default=None),
        completed_grids=len(runs),
        qualification=False,
    )


def run(workspace, args, out):
    import numpy as np
    import cec_swig_guard

    cec_swig_guard.pin()
    from cec_thermal_planes import extract, heat_geometry
    from cec_thermal_layered import coupled
    from importlib.metadata import version
    import pcbnew as k

    path = native_path(args["board"], workspace)
    source = native_path(args["design_report"], workspace)
    identity = sha(path)
    basis = sha(source)
    design = json.loads(source.read_bytes())
    mode, options, grids = _validate(design, identity, args)
    scheme = args.get("contact_model", "area")
    frac = args.get("top_fraction", 0.5)
    report = out / "thermal-mesh.json"
    start = time.monotonic()

    def log(*message):
        print(round(time.monotonic() - start, 2), *message, flush=True)

    def verify():
        if sha(path) != identity or sha(source) != basis:
            raise ValueError("mesh_input_changed")

    data = dict(
        format="cec.thermal-mesh.v1",
        board_sha256=identity,
        design_report_sha256=basis,
        mode=mode["id"],
        source_mode=mode,
        requested_grids_mm=grids,
        plating_um=options["t_plating_um"],
        contact_model=scheme,
        combined_h=options["h_eff"],
        top_fraction=frac,
        tap_pads=args.get("tap_pads", []),
        voltage_basis="Within-net differences only. Circuit drop includes return and declared series loss. No regulated voltage or feedback response is inferred.",
        scope="Saved, drilled board copper and explicitly applied component heat. No independent refill, package, junction, airflow, Kelvin or release qualification.",
        assumptions=dict(
            electrical="DC, prescribed branch currents, equipotential wall rings, nominal thin wall",
            thermal="Steady, fixed combined h on projected material. Constant dielectric and copper conductivity.",
            tap_model="Open circuit relative to the ordered same-net banks. No resistor network, offset or control model.",
            component_heat="Only the specified fixed watts, spread over drilled lands on the mounting face.",
            phase_review="Local frozen-loss challenge with interpolated perimeter temperatures. Mixed thermal cells do not establish electrical contact or causal attribution.",
            local_refinement="At the last requested pitch only. Frozen electrical loss by triangle overlap on nested thermal windows. Raw board peaks and limits remain binding.",
            missing_models=[
                "package thermal network",
                "junctions",
                "unlisted heat sources",
                "transients",
                "switching and AC losses",
                "airflow",
                "enclosure",
            ],
        ),
        release_authority=False,
        runs=[],
        summary=dict(status="running", qualification=False),
    )

    def save():
        temp = report.with_suffix(".tmp")
        temp.write_text(json.dumps(data, indent=2, allow_nan=False) + "\n", encoding="utf-8")
        temp.replace(report)

    save()
    try:
        data["versions"] = {
            p: version(p) for p in ("numpy", "scipy", "shapely", "triangle", "pyamg", "cvxopt")
        }
        data["versions"]["kicad"] = k.GetBuildVersion()
        model = extract(path, options, log, deadline=start + 300, tap_pads=data["tap_pads"])
        data["native_board_sha256"] = model["native_epoch"]
        data["terminals"] = model["proof"]
        data["drills"] = len(model["holes"])
        data["arc_envelopes"] = model["arc_envelopes"]
        data["stack"] = dict(origin=model["stack_basis"], oz=model["oz"], centers_m=model["z"])
        save()
        foils, sources = heat_geometry(
            path, model, options.get("component_power", {}), log, deadline=start + 480
        )
        data["foil_area_mm2"] = {name: g.area for name, g in foils.items()}
        audit = model["all_fill_audit"]
        data["saved_fill"] = dict(
            exact_integer_area_and_edges=True,
            outlines=sum(row["outlines"] for row in audit.values()),
            holes=sum(row["holes"] for row in audit.values()),
            per_layer=audit,
        )
        for index, size in enumerate(grids):
            verify()

            def progress(history):
                data["current_grid"] = dict(pitch_mm=size, iterations=history)
                save()

            row, field, watts = coupled(
                model,
                foils,
                sources,
                options,
                size,
                log,
                scheme=scheme,
                top_fraction=frac,
                phase_check=True,
                refine=index == len(grids) - 1,
                progress=progress,
            )
            verify()
            data["runs"].append(row)
            maps = out / f"fields-{index}.npz"
            np.savez_compressed(
                maps,
                rise_K=field,
                applied_W=watts,
                layers=list(model["z"]),
                board_sha256=identity,
                spacing_mm=row["spacing_mm"],
                origin_mm=row["origin_mm"],
            )
            row["maps"] = dict(file=maps.name, sha256=sha(maps))
            data.pop("current_grid", None)
            data["summary"] = _results(design, mode, data["runs"], len(grids))
            save()
        verify()
    except Exception as exc:
        data["refusal"] = f"{type(exc).__name__}: {exc}"
        data["summary"].update(status="incomplete", grid_sensitivity_passed=False)
        save()
        raise
    data["elapsed_s"] = time.monotonic() - start
    save()
    return dict(
        board_sha256=identity, report=str(report), summary=data["summary"], review_required=True
    )
