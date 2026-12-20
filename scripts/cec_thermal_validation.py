"""Repeat a board-field screen on successively finer native copper grids."""

import hashlib
import math
import operator
import time
from pathlib import Path

import numpy as np


def observe(result):
    meta = result.meta
    topology = meta.get("raster_topology", {})
    power = meta.get("net_copper_joule_W", {})
    energy = meta.get("energy_balance", {})
    requested = result.nets_requested
    last = (topology.get("attempts") or [{}])[-1]
    split = sum(
        v.get("split_cells", 0)
        for row in last.get("nets", {}).values()
        for v in row.get("sheet_contacts", {}).values()
    )
    ok = (
        meta.get("operation_complete")
        and meta.get("outer_converged")
        and meta.get("board_outline_used")
        and energy.get("balanced")
        and energy.get("total_input_W", 0) > 0
        and not result.nets_absent
        and not result.nets_dropped
        and set(requested) == set(power)
        and not topology.get("legacy_unverified_nets")
        and (
            not requested
            or (
                topology.get("native_identity_verified")
                and set(topology.get("native_terminal_nets", [])) == set(requested)
            )
        )
    )
    data = dict(
        pitch_mm=result.grid_mm,
        split_cells=split,
        thermal_face_support=meta.get("thermal_face_support", {}),
        usable=bool(ok),
        temperature_iterations=meta.get("thermal_iterations_completed"),
        budget_phase=meta.get("budget_phase"),
        outer_field_delta_K=meta.get("outer_field_delta_K"),
        checks=dict(
            operation_complete=bool(meta.get("operation_complete")),
            budget_exhausted=bool(meta.get("budget_exhausted")),
            outer_converged=bool(meta.get("outer_converged")),
            energy_balanced=bool(energy.get("balanced")),
            native_terminal_identity=bool(topology.get("native_identity_verified")),
            board_outline_used=bool(meta.get("board_outline_used")),
        ),
        rise_K=result.max_T - result.ambient if ok else None,
        energy=energy or None,
        currents_A=requested,
        copper_W=power,
        component_W=energy.get("component_W"),
        terminal_span_mV={
            n: entry["terminal_span_mV"]
            for n, entry in meta.get("electrical_accounting", {}).items()
            if "terminal_span_mV" in entry
        },
        equivalent_drop_mV={
            n: 1000 * power[n] / amps for n, amps in requested.items() if n in power
        },
        refusal=meta.get("operation_refusal"),
        dropped=result.nets_dropped,
    )
    if not ok:
        # A later refusal must stay visible even if the outer sweep retains
        # the preceding computed field as its last available observation.
        if not data["refusal"]:
            if topology.get("refusal"):
                data["refusal"] = topology["refusal"]
            elif meta.get("budget_exhausted"):
                data["refusal"] = "thermal_solve_budget_exhausted"
            elif result.nets_dropped or result.nets_absent or set(requested) != set(power):
                data["refusal"] = "incomplete_electrical_load"
            elif meta.get("operation_complete") and meta.get("outer_converged") is False:
                data["refusal"] = "temperature_dependent_resistance_not_converged"
            else:
                data["refusal"] = "incomplete_or_unbalanced_field"
        if topology.get("refusal"):
            data["topology_refusal"] = {
                key: topology[key]
                for key in (
                    "refusal",
                    "refusal_evidence",
                    "unresolved_mesh",
                    "limits",
                    "working_memory_reservation",
                    "invalid_native_fill",
                )
                if key in topology
            }
        return data
    data["bank_potentials"] = {
        n: row["banks"]
        for n, row in meta.get("electrical_accounting", {}).items()
        if "banks" in row
    }
    # Fixed spatial bins compare total deposition even when the peak is a
    # mesh-sensitive single cell. Include all bins in the L1 norm.
    y, x = np.where(result.copper_joule_density > 0)
    g = result.grid_mm
    power = result.copper_joule_density[y, x] * (g / 1000) ** 2
    cells = np.stack([np.floor((x + 0.5) * g / 5), np.floor((y + 0.5) * g / 5)], axis=1)
    ids, reverse = np.unique(cells, axis=0, return_inverse=True)
    data["copper_bins_W"] = {
        f"{int(i)},{int(j)}": float(w)
        for (i, j), w in zip(ids, np.bincount(reverse.ravel(), weights=power))
    }
    y, x = np.unravel_index(np.argmax(result.T), result.T.shape)
    data["peak_mm"] = [result.extent_mm[0] + (x + 0.5) * g, result.extent_mm[1] + (y + 0.5) * g]
    # A flat hot region can move its single hottest cell arbitrarily. Compare
    # the 1 mm bins within 1% (at most 0.05 K) of the peak as well as its point.
    close = result.T >= result.max_T - min(0.05, 0.01 * max(0.0, data["rise_K"]))
    y, x = np.where(close)
    hot = np.stack(
        [
            np.floor(result.extent_mm[0] + (x + 0.5) * g),
            np.floor(result.extent_mm[1] + (y + 0.5) * g),
        ],
        axis=1,
    )
    data["hot_bins_mm"] = np.unique(hot.astype(int), axis=0).tolist()
    return data


def compare(a, b, *, relative_loss=0.05, delta_K=1.0, regional_fraction=0.15):
    """Sensitivity thresholds for design screening only. No production authority."""
    return _compare(a, b, operator.lt, relative_loss, delta_K, regional_fraction)


def compare_origins(a, b):
    """Check the same load and pitch at different thermal origins."""
    return _compare(a, b, operator.eq, 0.05, 1.0, 0.15)


def _compare(a, b, pitch_ok, relative_loss, delta_K, regional_fraction):
    errors = []
    if not a["usable"] or not b["usable"]:
        return ["incomplete_or_unbalanced_field"]
    if not pitch_ok(b["pitch_mm"], a["pitch_mm"]) or a["currents_A"] != b["currents_A"]:
        errors.append("mesh_or_load_identity")
    if b.get("split_cells", 0):
        errors.append("unresolved_split_copper_cells")
    if b.get("thermal_face_support", {}).get("split_cells", 0):
        errors.append("unresolved_split_thermal_cells")
    if b.get("thermal_face_support", {}).get("unresolved_sheets", 0):
        errors.append("unresolved_thermal_sheets")
    if abs(a["rise_K"] - b["rise_K"]) > delta_K:
        errors.append("temperature_change")

    def near(other, point):
        return [math.floor(v) for v in point] in other.get("hot_bins_mm", [])

    if math.dist(a["peak_mm"], b["peak_mm"]) > max(1.0, 2 * a["pitch_mm"]) and not (
        near(a, b["peak_mm"]) and near(b, a["peak_mm"])
    ):
        errors.append("hotspot_moved")
    for key in a["copper_W"].keys() | b["copper_W"].keys():
        if not math.isclose(
            a["copper_W"].get(key, 0.0),
            b["copper_W"].get(key, 0.0),
            rel_tol=relative_loss,
            abs_tol=1e-9,
        ):
            errors.append("copper_loss_or_drop:" + key)
    spans_a, spans_b = a.get("terminal_span_mV", {}), b.get("terminal_span_mV", {})
    for net in spans_a.keys() | spans_b.keys():
        if not math.isclose(
            spans_a.get(net, math.nan),
            spans_b.get(net, math.nan),
            rel_tol=relative_loss,
            abs_tol=1e-6,
        ):
            errors.append("terminal_span_changed:" + net)
    if not math.isclose(a["component_W"], b["component_W"], rel_tol=relative_loss, abs_tol=1e-9):
        errors.append("component_power_changed")
    x, y = a["copper_bins_W"], b["copper_bins_W"]
    if sum(abs(x.get(k, 0.0) - y.get(k, 0.0)) for k in x.keys() | y.keys()) > max(
        1e-9, regional_fraction * max(sum(x.values()), sum(y.values()))
    ):
        errors.append("regional_loss_changed")
    return errors


def sweep(solve, board_path, *, grid_mm, time_budget_s=None, **options):
    """Require three distinct actual pitches with both refinement steps stable."""
    start = time.monotonic()
    path = Path(board_path)
    board_hash = hashlib.sha256(path.read_bytes()).hexdigest()
    runs, errors = [], []
    for step in range(3):
        remaining = None if time_budget_s is None else time_budget_s - (time.monotonic() - start)
        if remaining is not None and remaining <= 0:
            errors.append("mesh_budget_exhausted")
            break
        trial = solve(str(path), grid_mm=grid_mm, time_budget_s=remaining, **options)
        if step == 0 or trial.meta.get("operation_complete"):
            result = trial
        if hashlib.sha256(path.read_bytes()).hexdigest() != board_hash:
            raise ValueError("thermal_board_changed_during_refinement")
        data = observe(trial)
        runs.append(data)
        if not data["usable"]:
            errors.append("incomplete_or_unbalanced_field")
            break
        if step:
            errors.extend(compare(runs[-2], data))
        grid_mm = result.grid_mm / 2.0
    if not runs:
        raise TimeoutError("no thermal mesh budget")
    result.meta["grid_convergence_verified"] = len(runs) == 3 and not errors
    result.meta["mesh_review"] = dict(
        board_sha256=board_hash,
        runs=runs,
        errors=sorted(set(errors)),
        tolerances=dict(relative_loss=0.05, delta_K=1.0, regional_fraction=0.15, bin_mm=5.0),
        scope="grid sensitivity screen",
        release_authority=False,
    )
    return result


def scenario_inputs(scenario, *, linear):
    """Shared CLI/board-tool boundary. One object represents simultaneous loads."""
    allowed = {
        "net_currents",
        "src_sink_override",
        "stackup_oz",
        "ambient",
        "component_power",
        "h_eff",
        "additional_h_W_m2K",
        "shunt_R_ohm",
        "r_contact_mohm",
        "t_plating_um",
        "chassis_refs",
        "g_chassis_W_per_K",
        "g_mount_W_per_K",
        "t_chassis",
        "dielectric_mm",
    }
    if not isinstance(scenario, dict) or scenario.keys() - allowed:
        raise ValueError("Unknown scenario key or invalid scenario object")
    if not linear and "h_eff" in scenario:
        raise ValueError(
            "h_eff requires linear cooling. Use additional_h_W_m2K for incremental cooling."
        )
    args = dict(scenario, nonlinear=not linear)
    if "dielectric_mm" in args:
        pairs = {}
        for a, b, height in args["dielectric_mm"]:
            if (
                (a, b) in pairs
                or type(height) not in (int, float)
                or not math.isfinite(height)
                or height <= 0
            ):
                raise ValueError("Expected unique adjacent dielectric layer pairs and positive mm")
            pairs[a, b] = height
        args["dielectric_mm"] = pairs
    for field in ("net_currents", "component_power"):
        values = args.get(field, {})
        if not isinstance(values, dict) or any(
            type(v) not in (int, float) or not math.isfinite(v) or v < 0 for v in values.values()
        ):
            raise ValueError("Invalid " + field)
    if not any(sum(args.get(key, {}).values()) > 0 for key in ("net_currents", "component_power")):
        raise ValueError("Loaded mode requires positive current or component heat")
    for key in (
        "h_eff",
        "additional_h_W_m2K",
        "g_chassis_W_per_K",
        "g_mount_W_per_K",
        "t_plating_um",
    ):
        v = args.get(key, 0.0)
        if type(v) not in (int, float) or not math.isfinite(v) or v < 0:
            raise ValueError("Invalid " + key)
    return args
