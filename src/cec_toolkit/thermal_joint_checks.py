"""Full paired electrothermal phase challenges and fixed-flux local peak checks."""

import math
from itertools import combinations

import numpy as np
import shapely as sh

from cec_thermal_phase import PHASES, REPLAY_K
from cec_thermal_refine import refine_peak
from .thermal_mesh import _raw_checks, _results

# Keep the ordinary four matched shifts first, then vary the two board
# origins independently. Opposite errors can cancel at matched offsets.
PAIRS = tuple((p, p) for p in PHASES) + tuple((a, b) for a in PHASES for b in PHASES if a != b)


def sharing(boards, ledger):
    """Check a necessary condition for passive sharing. Remove one arbitrary gauge per net."""
    values = {}
    for key, contact in ledger["contacts"].items():
        net = contact["net"]
        means = []
        for name in "ab":
            bank = contact[name]
            rows = boards[name]["bank_potentials"][net][bank["role"]]
            matches = [r for r in rows if sorted(r["pad_uuids"]) == sorted(bank["pad_ids"])]
            if len(matches) != 1 or not math.isclose(
                matches[0]["amps"], contact["current_A"], rel_tol=1e-10
            ):
                raise ValueError("joint_potential_identity:" + key)
            means.append(matches[0]["mean_mV"])
        # Current leaves board A at a sink and enters B at its source.
        direction = 1 if contact["a"]["role"] == "sink" else -1
        values.setdefault(net, {})[key] = (
            means[0] - means[1] - direction * contact["contact_drop_mV"]
        )
    nets = {}
    for net, rows in values.items():
        first = min(rows)
        spread = max(rows.values()) - min(rows.values())
        nets[net] = dict(
            reference=first,
            residuals_mV={k: v - rows[first] for k, v in rows.items()},
            spread_mV=spread if len(rows) > 1 else None,
            comparable=len(rows) > 1,
        )
    return dict(
        nets=nets,
        passive_sharing_verified=False,
        scope="Same-net loop residuals with prescribed currents. No current redistribution, extra series paths or independent sources between mates modeled.",
    )


def _local(study, plate, ledger, minimum, log):
    """Freeze the raw pair's signed land fluxes, not a cropped image of the parent watts."""
    name = study["side"]
    side = plate["side"]
    power = study["scenario"].get("component_power", {}).copy()
    sources = study["sources"].copy()
    mapped = np.zeros(side.total)
    for key, row in ledger["contacts"].items():
        # A tuple cannot collide with a component reference.
        label = ("joint", key)
        sources[label] = side.lands[key]
        power[label] = row["q" + name + "_W"]
        i, w = side.weights[key]
        np.add.at(mapped, i, power[label] * w)
    if not np.allclose(mapped, plate["exchange"], rtol=1e-10, atol=1e-12):
        raise ValueError("joint_local_exchange_mismatch:" + name)
    g = plate["grid"]
    field = np.full(g.total, np.nan)
    field[plate["mask"]] = plate["solution"]
    result = refine_peak(
        study["model"],
        study["foils"],
        sources,
        dict(study["scenario"], component_power=power),
        g,
        field.reshape(len(g.layers), *reversed(g.dims)),
        plate["losses"],
        study["mesh"]["top_fraction"],
        log,
        allow_edge=True,
        min_rise_K=minimum - plate["ambient"],
    )
    result.update(joint_boundary="fixed_signed_land_flux", parent_joint_W=float(mapped.sum()))
    return result


def _phase_checks(raw, cases, failures, spacing):
    values = [raw["rise_K"]] + [c["rise_K"] for c in cases]
    findings = []
    complete = not failures and tuple(c["pair_offsets"] for c in cases) == PAIRS
    if not complete:
        findings.append("grid_phase_unassessed")
    if max(values) - min(values) > 1.0:
        findings.append("grid_phase_temperature_change")
    if any(c["peak_layer"] != raw["peak_layer"] for c in cases):
        findings.append("grid_phase_layer_changed")
    if any(math.dist(c["peak_mm"], raw["peak_mm"]) > max(1.0, 2 * max(spacing)) for c in cases):
        findings.append("grid_phase_hotspot_moved")
    return dict(
        method="paired_full_board_electrothermal_v1",
        complete=complete,
        cases=[c for c in cases if c["pair_offsets"][0] == c["pair_offsets"][1]],
        independent_cases=[c for c in cases if c["pair_offsets"][0] != c["pair_offsets"][1]],
        raw_rise_K=raw["rise_K"],
        worst_rise_K=max(values),
        spread_K=max(values) - min(values),
        findings=findings,
        failures=failures,
        replay_tolerance_K=REPLAY_K,
    )


def _challenge(studies, plates, register, loads, index, pair, log):
    from .thermal_joints import _plate, _solve

    trial = [
        _plate(s, register, index, log, parent=p, offset=offset)
        for s, p, offset in zip(studies, plates, pair, strict=True)
    ]
    replay = _solve(trial, loads)
    for child, parent, offset in zip(trial, plates, pair, strict=True):
        board = replay["boards"][child["side"].name]
        # A shifted run starts from reprojected heat, with no saved uncoupled field.
        board.pop("baseline_rise_K")
        board.update(
            offset_cells=offset,
            pair_offsets=pair,
            origin_mm=child["grid"].origin,
            spacing_mm=child["grid"].step,
            thermal_cut_cells=child["cut_cells"],
        )
        if pair == PAIRS[0]:
            if not np.array_equal(child["mask"], parent["mask"]):
                raise ValueError("joint_phase_replay_material_mismatch")
            board["replay_error_K"] = float(np.max(abs(child["solution"] - parent["solution"])))
            board["replay_power_error_W"] = float(
                np.abs(child["watts"] - parent["watts"]).sum()
                + np.abs(child["exchange"] - parent["exchange"]).sum()
            )
    replay["sharing"] = sharing(replay["boards"], replay["ledger"])
    return replay


def review(result, plates, studies, register, loads, index, log, save):
    """Retain every raw maximum and all successful cases, even if one offset fails."""
    result["sharing"] = sharing(result["boards"], result["ledger"])
    result["joint_phases"] = []
    cases = {"a": [], "b": []}
    failures = []
    for pair in PAIRS:
        log("paired phase", result["pitch_mm"], pair)
        try:
            replay = _challenge(studies, plates, register, loads, index, pair, log)
            for name, board in replay.pop("boards").items():
                cases[name].append(board)
            result["joint_phases"].append(dict(pair_offsets=pair, **replay))
            if pair == PAIRS[0]:
                for name in "ab":
                    board = cases[name][-1]
                    if board["replay_error_K"] > REPLAY_K or board["replay_power_error_W"] > 1e-8:
                        raise ValueError("joint_phase_replay_mismatch:" + name)
        except (ValueError, ArithmeticError, ImportError, sh.errors.GEOSException) as exc:
            failures.append(dict(pair_offsets=pair, reason=f"{type(exc).__name__}: {exc}"))
            log("paired phase incomplete", failures[-1])
        for p in plates:
            name = p["side"].name
            board = result["boards"][name]
            board["phase_review"] = _phase_checks(board, cases[name], failures, p["grid"].step)
        save()

    if index == len(studies[0]["mesh"]["runs"]) - 1:
        minimum = min(p["ambient"] for p in plates)
        for s, p in zip(studies, plates, strict=True):
            board = result["boards"][s["side"]]
            board["local_refinement"] = _local(s, p, result["ledger"], minimum, log)
            save()


def summary(study, runs):
    """Apply the same circuit and per-net limits to every resolved phase, including partial runs."""
    from cec_thermal_validation import compare_origins

    design, mode = study["design"], study["mesh"]["source_mode"]
    rows = [r["boards"][study["side"]] for r in runs]
    n = len(study["mesh"]["requested_grids_mm"])
    result = _results(design, mode, rows, n)
    result["within_pitch_checks"] = []
    for raw in rows:
        review = raw["phase_review"]
        group = [raw, *review["cases"], *review["independent_cases"]]
        witnesses = {}
        for a, b in combinations(group, 2):
            for finding in compare_origins(a, b):
                witnesses.setdefault(finding, [a.get("pair_offsets"), b.get("pair_offsets")])
        result["within_pitch_checks"].append(
            dict(
                pitch_mm=raw["pitch_mm"],
                comparisons=math.comb(len(group), 2),
                first_pairs=witnesses,
            )
        )
        result["grid_errors"] = sorted(
            set(result["grid_errors"]).union("within_pitch:" + k for k in witnesses)
        )
    result["phase_grid_checks"] = []
    for pair in PAIRS:
        group = [
            case
            for row in rows
            for kind in ("cases", "independent_cases")
            for case in row["phase_review"][kind]
            if tuple(map(tuple, case["pair_offsets"])) == pair
        ]
        if not group:
            continue
        errors, limits, pending, changes, circuits, stable = _raw_checks(design, mode, group, n)
        result["phase_grid_checks"].append(
            dict(
                pair_offsets=pair,
                completed_grids=len(group),
                changes=changes,
                circuits=circuits,
                grid_errors=errors,
                limit_findings=limits,
                unassessed_limits=pending,
                raw_grid_sensitivity_passed=stable,
            )
        )
        for key, values in (
            ("grid_errors", errors),
            ("limit_findings", limits),
            ("unassessed_limits", pending),
        ):
            result[key] = sorted(set(result[key]).union("paired_phase:" + v for v in values))
    result["worst_paired_phase_rise_K"] = max(
        (r["phase_review"]["worst_rise_K"] for r in rows), default=None
    )
    if result["grid_errors"]:
        result["grid_sensitivity_passed"] = False
    if result["limit_findings"]:
        result["status"] = "limits_exceeded"
    elif result["grid_errors"] or result["unassessed_limits"]:
        result["status"] = "review"
    return result


def joint_summary(runs):
    rows = [trial for r in runs for trial in (r, *r["joint_phases"])]
    contacts = {}
    for key in runs[0]["ledger"]["contacts"]:
        by_grid = [
            [case["ledger"]["contacts"][key]["Tjoint_C"] for case in (r, *r["joint_phases"])]
            for r in runs
        ]
        temperatures = [v for row in by_grid for v in row]
        fluxes = {
            s: [trial["ledger"]["contacts"][key]["q" + s + "_W"] for trial in rows] for s in "ab"
        }
        contacts[key] = dict(
            land_review={
                s: dict(
                    max_span_K=max(r["ledger"]["contacts"][key][s]["span_K"] for r in rows),
                    max_opposed_area_fraction=max(
                        r["ledger"]["contacts"][key][s]["opposed_area_fraction"] for r in rows
                    ),
                )
                for s in "ab"
            },
            min_C=min(temperatures),
            max_C=max(temperatures),
            max_within_pitch_spread_K=max(max(row) - min(row) for row in by_grid),
            overall_spread_K=max(temperatures) - min(temperatures),
            signed_flux_W={
                s: dict(min=min(v), max=max(v), sign_change=min(v) < 0 < max(v))
                for s, v in fluxes.items()
            },
        )
    return dict(
        contacts=contacts,
        mean_flux_conflicts=[
            key
            for key, row in contacts.items()
            if any(side["max_opposed_area_fraction"] > 0 for side in row["land_review"].values())
        ],
        worst_joint_C=max(row["peak_joint_C"] for row in rows),
        phase_complete=all(
            b["phase_review"]["complete"] for r in runs for b in r["boards"].values()
        ),
        temperature_sensitivity_over_1K=[
            k for k, v in contacts.items() if v["overall_spread_K"] > 1
        ],
        passive_sharing_verified=False,
        max_prescribed_loop_residual_mV={
            net: max(r["sharing"]["nets"][net]["spread_mV"] for r in rows)
            for net, bank in runs[0]["sharing"]["nets"].items()
            if bank["comparable"]
        },
        release_authority=False,
    )
