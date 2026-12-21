"""Automatic passive and fitted-volume checks after the prescribed pair has been saved."""

import math
import numpy as np
import shapely as sh

import cec_thermal_feedback as feedback
from cec_thermal_refine import FACTORS
from cec_thermal_validation import compare_origins
from . import thermal_joint_volume as volume
from .thermal_mesh import _raw_checks


def _assess(studies, report, stage, case):
    """Apply per-net and board limits. Never substitute a solved split in a prescribed loop."""

    def flag(key):
        if key not in report["findings"]:
            report["findings"].append(key)

    for s in studies:
        side = s["side"]
        row = case["boards"][side]
        mode = s["mesh"]["source_mode"]
        row.update(
            usable=True,
            currents_A=s["scenario"]["net_currents"],
            pitch_mm=s["mesh"]["runs"][-1]["pitch_mm"],
            component_W=math.fsum(s["scenario"].get("component_power", {}).values()),
        )
        changed = any(
            not math.isclose(bank["current_A"], bank["prescribed_A"], rel_tol=1e-10)
            for c in case["ledger"]["contacts"].values()
            for bank in [c[side]]
        )
        design = s["design"]
        if changed and design.get("allocations", {}).get(mode["id"]):
            row["circuit_check"] = "unassessed_changed_branch_allocations"
            flag("passive_loop_allocation_unassessed:" + side)
            design = {}
        # This is an extra sensitivity case, never a replacement grid.
        errors, limits, _, _, _, _ = _raw_checks(design, mode, [row], 1)
        for err in errors:
            flag(side + ":" + err)
        row["limit_findings"] = limits
        report["limit_findings"][side].extend(stage + ":" + v for v in limits)
        report["worst_rise_K"][side] = max(
            row["rise_K"], report["worst_rise_K"].get(side, -math.inf)
        )
        if "mesh" in row:
            if not row["hotspot_in_window"]:
                flag("fitted_peak_outside_window:" + side)
            if not row["mesh"]["local_prisms"]:
                flag("no_local_foil_elements:" + side)
            if report["levels"]:
                last = report["levels"][-1]["boards"][side]
                changes = compare_origins(last, row)
                if last["peak_layer"] != row["peak_layer"]:
                    changes.append("peak_layer_changed")
                if stage in ("gap_control", "depth_control"):
                    if any(
                        row["mesh"][k] != last["mesh"][k]
                        for k in ("prisms", "metal_nodes", "wall_nodes", "centers_mm", "factor")
                    ):
                        raise ValueError("gap_control_metal_changed:" + side)
                    prev = last["mesh"]
                    if stage == "depth_control":
                        if row["mesh"]["gap_spacing_mm"] != prev["gap_spacing_mm"] or row["mesh"][
                            "gap_sections"
                        ] != [2 * n for n in prev["gap_sections"]]:
                            raise ValueError("depth_control_registration:" + side)
                    elif row["mesh"]["gap_sections"] != prev["gap_sections"]:
                        raise ValueError("gap_control_depth_changed:" + side)
                    if row["mesh"]["gap_nodes"] <= last["mesh"]["gap_nodes"]:
                        changes.append("gap_resolution_not_increased")
                elif row["mesh"]["local_prisms"] <= last["mesh"]["local_prisms"]:
                    changes.append("local_element_count_not_increased")
                row["change_K"] = row["rise_K"] - last["rise_K"]
                row["changes"] = changes
                for err in changes:
                    flag(side + ":" + err)
    if report["levels"]:
        prev = report["levels"][-1]["ledger"]["contacts"]
        for k, c in case["ledger"]["contacts"].items():
            if abs(c["Tjoint_C"] - prev[k]["Tjoint_C"]) > 1:
                flag("joint_temperature_change:" + k)
            if not math.isclose(c["current_A"], prev[k]["current_A"], rel_tol=0.05, abs_tol=1e-9):
                flag("passive_current_change:" + k)
    report["worst_joint_C"] = max(
        case["peak_joint_C"],
        report["worst_joint_C"] if report["worst_joint_C"] is not None else -math.inf,
    )


def review(report, studies, parents, raw, profile, log, save, verify):
    opened = profile.get("passive_open_contacts", [])
    report.update(
        method="passive_fitted_volume_v1",
        release_authority=False,
        qualified=False,
        complete=False,
        levels=[],
        failures=[],
        findings=[],
        worst_joint_C=None,
        worst_rise_K={},
        limit_findings={"a": [], "b": []},
        electrically_open=opened,
        resistance_curves=profile.get("passive_resistance", {}),
        scope="Fixed external loads. Full temperature feedback on both boards at each local metal refinement. Open contacts retain thermal conductance.",
    )
    centers = [[raw["boards"][name]["peak_mm"]] for name in "ab"]
    for step in (0, 1, *FACTORS, "gap_control", "depth_control"):
        control = isinstance(step, str)
        factor = FACTORS[-1] if control else step
        stage = step if control else ("passive_sheet" if not factor else "fitted_" + str(factor))
        report["current_stage"] = stage
        verify()
        save()
        log("electrothermal sensitivity", stage)
        try:
            if control:
                if not report["levels"] or report["levels"][-1]["factor"] != factor:
                    raise ValueError("gap_control_missing_fine_mesh")
                plates = [
                    volume.plate(
                        s,
                        p,
                        factor,
                        report["levels"][-1]["boards"][s["side"]]["mesh"]["centers_mm"],
                        log,
                        gap_factor=1.5 if stage == "gap_control" else 1,
                        depth_factor=2 if stage == "depth_control" else 1,
                    )
                    for s, p in zip(studies, parents, strict=True)
                ]
            elif factor:
                plates = [
                    volume.plate(s, p, factor, list(points), log)
                    for s, p, points in zip(studies, parents, centers, strict=True)
                ]
            else:
                plates = [dict(p, rise=p["solution"]) for p in parents]
            case = feedback.iterate(
                plates,
                profile["loads"],
                log,
                distributed=bool(factor),
                opened=opened,
                curves=report["resistance_curves"],
            )
            _assess(studies, report, stage, case)
            if control:
                report[stage] = case
            elif factor:
                report["levels"].append(dict(factor=factor, **case))
            else:
                report["passive_sheet"] = case
            for name, points in zip("ab", centers, strict=True):
                xy = case["boards"][name]["peak_mm"]
                if all(math.dist(xy, c) > 1.5 for c in points):
                    points.append(xy)
        except (
            ArithmeticError,
            MemoryError,
            ValueError,
            RuntimeError,
            ImportError,
            np.linalg.LinAlgError,
            sh.errors.GEOSException,
        ) as exc:
            report["failures"].append(dict(stage=stage, reason=f"{type(exc).__name__}: {exc}"))
            report["findings"].append("unassessed:" + stage)
            log("feedback incomplete", report["failures"][-1])
        finally:
            plates = None
        verify()
        save()
    report.pop("current_stage")
    report["complete"] = not report["failures"]
    save()
