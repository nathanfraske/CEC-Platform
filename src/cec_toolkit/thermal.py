"""Screen declared, simultaneous load modes on the actual refilled board."""

import json
import math
from pathlib import Path

from .paths import native_path, sha


def _mesh_follow_up(board, out, identity, design, rows):
    """Point failed, supported compiled modes to a separate diagnostic."""
    from .thermal_mesh import _compiled_mode

    compiled = out / "design-intent.json"
    if not design or design.get("board_sha256") != identity or not compiled.is_file():
        return []
    choices = []
    for row in rows:
        if row["verdict"] == "PASS":
            continue
        try:
            mode, _ = _compiled_mode(design, identity, row["id"])
        except (ValueError, TypeError, KeyError):
            continue
        if mode != row["scenario"]:
            continue
        choices.append(dict(
            tool="board_thermal_mesh", mode=mode["id"], board=str(board),
            design_report=str(compiled), requires=["plating_um"], diagnostic_only=True,
        ))
    return choices


def screen(board, modes, out, *, design=None, pour_report=None):
    from .circuit_results import evaluate
    import cec_thermal2d as thermal
    from cec_thermal_overlay import _blend_thermal_verdict
    from cec_thermal_validation import scenario_inputs, sweep
    from .pour_flow import Capture

    identity = sha(board)
    rows = []
    if not isinstance(modes, list) or not modes:
        raise ValueError("At least one named thermal operating mode is required")
    for mode in modes:
        if (
            not isinstance(mode, dict)
            or set(mode)
            - {
                "id",
                "scenario",
                "linear",
                "grid_mm",
                "rise_limit_K",
                "max_drop_mV",
                "max_terminal_drop_mV",
                "max_copper_W",
            }
            or not isinstance(mode.get("id"), str)
            or not mode["id"].strip()
            or mode["id"] in {q["id"] for q in rows}
            or type(mode.get("linear", False)) is not bool
        ):
            raise ValueError("Expected named, distinct thermal operating modes")
        grid = mode.get("grid_mm", 0.4)
        limit = mode["rise_limit_K"]
        if any(
            type(v) not in (int, float) or not math.isfinite(v) or v <= 0 for v in (grid, limit)
        ):
            raise ValueError("Invalid thermal grid or rise budget")
        options = scenario_inputs(mode["scenario"], linear=mode.get("linear", False))
        if pour_report is None:
            from .pour_fill import audit_pour_fill

            pour_report = audit_pour_fill(board, loaded=options.get("net_currents", {}))
        if pour_report["board_sha256"] != identity:
            raise ValueError("Thermal lane evidence belongs to another board")
        capture = Capture(pour_report.get("power_lanes", {}))
        options["sheet_observer"] = capture
        result = sweep(thermal.solve_board_thermal, board, grid_mm=grid, **options)
        verdict, _ = _blend_thermal_verdict(result, limit)
        meta = result.meta
        mesh = meta["mesh_review"]
        capture.attach(mesh)
        samples = [q for q in mesh["runs"] if q["usable"]]
        # The largest excursion may come from an earlier, coarser grid.
        # A failed refinement can also leave the previous field in result.
        worst = max(samples, key=lambda q: q["rise_K"], default=None)
        converged = (
            meta.get("grid_convergence_verified") is True
            and len(samples) == len(mesh["runs"]) == 3
            and not mesh["errors"]
        )
        if samples and any(
            not math.isfinite(x) or x < 0 for q in samples for x in q["terminal_span_mV"].values()
        ):
            raise ValueError("Invalid terminal potential range")
        issues, unavailable = [], []
        for name, metric in (
            ("max_drop_mV", "equivalent_drop_mV"),
            ("max_terminal_drop_mV", "terminal_span_mV"),
            ("max_copper_W", "copper_W"),
        ):
            for net, bound in mode.get(name, {}).items():
                if type(bound) not in (int, float) or not math.isfinite(bound) or bound < 0:
                    raise ValueError("Invalid per-net thermal limit")
                if net not in mode["scenario"].get("net_currents", {}):
                    raise ValueError("Budget on an unloaded or unknown net " + net)
                measured = [q[metric][net] for q in samples if net in q[metric]]
                if not measured or len(measured) != len(mesh["runs"]) or len(measured) < 3:
                    unavailable.append(name + ":" + net)
                if any(value > bound for value in measured):
                    issues.append(name + ":" + net)
        if any(q["rise_K"] > limit for q in samples):
            issues.append("rise_limit_exceeded")
        circuits = evaluate(design, mode["id"], mesh, issues, unavailable)
        if issues:
            verdict = "FAIL"
        elif verdict == "PASS" and (unavailable or mesh["errors"]):
            verdict = "REVIEW"
        rows.append(
            dict(
                id=mode["id"],
                circuits=circuits,
                verdict=verdict,
                sheet_status=samples[-1]["sheet_status"] if samples else "unassessed",
                sheet_advisories=sum(
                    len(q["advisories"]) for q in samples[-1]["sheet_observations"]
                )
                if samples
                else 0,
                sheet_pitch_mm=samples[-1]["pitch_mm"] if samples else None,
                field_status=(
                    "unavailable"
                    if not samples
                    else "incomplete"
                    if len(samples) < 3
                    else "mesh_sensitive"
                    if mesh["errors"]
                    else "computed"
                ),
                unassessed_limits=unavailable,
                issues=issues,
                rise_limit_K=limit,
                worst_rise_K=worst["rise_K"] if worst else None,
                worst_rise_pitch_mm=worst["pitch_mm"] if worst else None,
                grid_convergence_verified=converged,
                converged_rise_K=samples[-1]["rise_K"] if converged else None,
                energy=meta.get("energy_balance"),
                energy_pitch_mm=result.grid_mm if meta.get("energy_balance") else None,
                mesh=mesh,
                topology=meta["raster_topology"],
                stack_assumptions=meta.get("stack_assumptions"),
                stackup_oz=meta["stackup_oz"],
                dropped=result.nets_dropped,
                absent=result.nets_absent,
                scenario=mode,
            )
        )
    if identity != sha(board):
        raise ValueError("Board changed between thermal modes")
    follow_up = _mesh_follow_up(board, out, identity, design, rows)
    report = dict(
        board_sha256=identity,
        modes=rows,
        mesh_follow_up=follow_up,
        voltage_basis="Differences of current-weighted bank means within each net. Loop totals include return and declared series devices. Each net has an independent zero. No regulated voltage is inferred.",
        release_authority=False,
        scope="Steady board-field screen of the declared loads. Package and enclosure evidence separate.",
    )
    path = out / "thermal-modes.json"
    path.write_text(json.dumps(report, allow_nan=False, indent=2) + "\n")
    return dict(
        board_sha256=identity,
        report=str(path),
        mesh_follow_up=follow_up,
        verdicts={q["id"]: q["verdict"] for q in rows},
        status={q["id"]: q["field_status"] for q in rows},
        sheet_status={q["id"]: q["sheet_status"] for q in rows},
        sheet_advisories={q["id"]: q["sheet_advisories"] for q in rows},
        field_checks_passed=all(q["verdict"] == "PASS" for q in rows),
    )


def run(workspace, args, out):
    from .design import FORMAT, FILENAME, compile_design, private_project, summary

    source = native_path(args["board"], workspace)
    selected = native_path(args["profile"], workspace) if "profile" in args else None
    requested = json.loads(selected.read_text(encoding="utf-8-sig")) if selected else {}
    is_design = requested.get("format") == FORMAT
    native = private_project(workspace, source, out, selected if is_design else None)
    checked = Path(native["board"])
    design = compile_design(checked, out)
    native["design_intent"] = summary(design, out)
    if (checked.parent / FILENAME).exists():
        if selected and not is_design:
            raise ValueError("Thermal overrides cannot replace a captured design contract")
        modes = design["thermal_modes"]
        if not modes:
            raise ValueError(
                "No closed operating mode in the captured design. Run board_intent and declare supply and return paths."
            )
    else:
        if not selected:
            selected = checked.parent / "pcb-review-profile.json"
            if not selected.is_file():
                raise ValueError("Supply a declared operating profile or a project pcb-intent.json")
            requested = json.loads(selected.read_text(encoding="utf-8-sig"))
        modes = requested["thermal_modes"]
    # A conducting trace can legitimately carry heat across a break in a
    # required pour. Keep field quality and the declared foil test distinct.
    pour_review = False
    fills = None
    loaded = {n for m in modes for n in m.get("scenario", {}).get("net_currents", {})}
    pour_file = checked.parent / "pour-fill-profile.json"
    if (design and design["pours"]) or pour_file.is_file():
        from .design import enroll
        from .pour_fill import audit_pour_fill
        from .review import _save

        constraints = (
            json.loads(pour_file.read_text(encoding="utf-8-sig")) if pour_file.is_file() else None
        )
        fills = audit_pour_fill(checked, profile=enroll(design, {}, constraints), loaded=loaded)
        if fills["board_sha256"] != native["checked_board_sha256"]:
            raise ValueError("Thermal and pour evidence identities disagree")
        fill_path = out / "pour-fill.json"
        _save(fill_path, fills)
        counts = fills["summary"]
        pour_review = bool(
            not fills["complete"]
            or counts["connections_failed"]
            or counts["connections_unverified"]
            or not counts["connections_requested"]
        )
        native["pour_fill"] = dict(
            summary=counts, report=str(fill_path), review_required=pour_review
        )
    if fills is None:
        from .pour_fill import audit_pour_fill
        from .review import _save

        fills = audit_pour_fill(checked, loaded=loaded)
        fill_path = out / "pour-fill.json"
        _save(fill_path, fills)
        native["pour_fill"] = dict(summary=fills["summary"], report=str(fill_path))
    thermal = screen(checked, modes, out, design=design, pour_report=fills)
    if thermal["board_sha256"] != native["checked_board_sha256"]:
        raise ValueError("Thermal and native board identities disagree")
    return native | dict(
        thermal=thermal,
        review_required=(
            not thermal["field_checks_passed"]
            or native["state"] != "native_checks_passed"
            or pour_review
            or bool(native["design_intent"].get("issues"))
        ),
    )


def coupon(workspace, args, out):
    import subprocess
    import sys
    from .runtime import SCRIPTS

    folder = out / "elmer"
    command = [
        sys.executable,
        str(SCRIPTS / "cec_elmer_coupon.py"),
        str(native_path(args["board"], workspace)),
        str(native_path(args["contact_plan"], workspace)),
        str(folder),
        "--variant",
        args["variant"],
        "--plating-mm",
        str(args["plating_mm"]),
        "--step",
        str(args.get("grid_mm", 0.85)),
        "--time-step",
        str(args.get("time_step_s", 10.0)),
        "--power-w",
        str(args.get("power_W", 0.4)),
        "--solve",
    ]
    subprocess.run(
        command,
        check=True,
        stdin=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if args["variant"] == "compare":
        report = folder / "comparison.json"
        result = json.loads(report.read_text())
        return dict(
            result,
            report=str(report),
            state="local_sensitivity" if result["local_screen_complete"] else "review_required",
        )
    data = json.loads((folder / "result.json").read_text())
    return dict(
        board_sha256=data["board_sha256"],
        report=str(folder / "result.json"),
        endpoint=data["endpoint"],
        scope=data["scope"],
        state="local_sensitivity"
        if data["endpoint"]["spatial_geometry_verified"]
        else "review_required",
    )
