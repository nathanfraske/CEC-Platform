"""Read-only replay of saved layer-resolved fields with contact heat exchange."""

import json
import math
import time

import numpy as np

from .paths import native_path, sha
from .thermal_mesh import _compiled_mode


def _require(ok, message):
    if not ok:
        raise ValueError(message)


def _unique(pairs):
    result = {}
    for key, value in pairs:
        _require(key not in result, "duplicate_field:" + key)
        result[key] = value
    return result


def _inputs(profile):
    import cec_thermal_joints as joint

    _require(
        set(profile) - {"passive_open_contacts", "passive_resistance"}
        == {"format", "mode", "board_sha256", "register", "loads"}
        and profile["format"] == "cec.thermal-joints.v1"
        and set(profile["board_sha256"]) == {"a", "b"},
        "joint_profile_fields",
    )
    register = {k: joint.Mate(**v) for k, v in profile["register"].items()}
    joint._register(register)
    _require(profile["loads"].keys() == register.keys(), "joint_load_set_mismatch")
    opened = profile.get("passive_open_contacts", [])
    _require(
        isinstance(opened, list)
        and all(isinstance(k, str) and k in register for k in opened)
        and len(set(opened)) == len(opened),
        "joint_passive_open_set",
    )
    if "passive_resistance" in profile:
        from cec_thermal_passive import validate_curves

        validate_curves(profile["passive_resistance"], profile["loads"])
    return register


def _study(paths, profile, side, log):
    from cec_thermal_planes import extract, heat_geometry

    path, design_path, mesh_path = paths
    design, mesh = (
        json.loads(p.read_bytes(), object_pairs_hook=_unique) for p in (design_path, mesh_path)
    )
    identity = profile["board_sha256"][side]
    _require(
        sha(path) == identity == mesh["board_sha256"]
        and sha(design_path) == mesh["design_report_sha256"],
        "joint_input_hash:" + side,
    )
    mode, options = _compiled_mode(design, identity, profile["mode"])
    _require(
        mesh["format"] == "cec.thermal-mesh.v1"
        and mesh["mode"] == mode["id"]
        and mesh["source_mode"] == mode,
        "joint_source_mode:" + side,
    )
    grids = mesh["requested_grids_mm"]
    _require(
        len(grids) in (1, 3, 4, 5)
        and all(0.1 <= g <= 2 for g in grids)
        and all(x / y >= 1.1 for x, y in zip(grids, grids[1:]))
        and [r["pitch_mm"] for r in mesh["runs"]] == grids
        and mesh["summary"]["completed_grids"] == len(grids)
        and mesh["summary"]["status"] in ("limits_exceeded", "review", "diagnostic_only")
        and "refusal" not in mesh
        and all(r["usable"] is True for r in mesh["runs"]),
        "joint_incomplete_mesh:" + side,
    )
    _require(
        mesh["contact_model"] in ("area", "equal_pad")
        and all(
            r["boundary"] == mesh["contact_model"]
            and r["top_fraction"] == mesh["top_fraction"]
            and r["currents_A"] == options["net_currents"]
            for r in mesh["runs"]
        ),
        "joint_mesh_conditions:" + side,
    )
    # Use the actual study overrides on every child grid too.
    options.update(t_plating_um=mesh["plating_um"], h_eff=mesh["combined_h"])
    model = extract(path, options, log, deadline=time.monotonic() + 300, tap_pads=mesh["tap_pads"])
    _require(model["native_epoch"] == mesh["native_board_sha256"], "joint_epoch:" + side)
    foils, sources = heat_geometry(
        path, model, options.get("component_power", {}), log, deadline=time.monotonic() + 300
    )
    return dict(
        path=path,
        folder=mesh_path.parent,
        identity=identity,
        mesh=mesh,
        model=model,
        foils=foils,
        sources=sources,
        scenario=options,
        side=side,
        design=design,
    )


def _checkpoint(field_path, entry, identity, H, row):
    """Bind map identity, physical grid and inactive cells before using a single watt."""
    grid, mask = H["grid"], H["mask"]
    _require(sha(field_path) == entry["sha256"], "joint_field_hash")
    shape = (len(grid.layers), *reversed(grid.dims))
    with np.load(field_path, allow_pickle=False) as f:
        rise, watts = f["rise_K"], f["applied_W"]
        _require(
            f["board_sha256"].item() == identity
            and list(f["layers"]) == grid.layers
            and np.array_equal(f["spacing_mm"], grid.step)
            and np.array_equal(f["origin_mm"], grid.origin)
            and rise.shape == watts.shape == shape,
            "joint_field_registration",
        )
    _require(sha(field_path) == entry["sha256"], "joint_field_changed")
    rise, watts = rise.ravel(), watts.ravel()
    _require(
        rise.dtype.kind == watts.dtype.kind == "f"
        and np.isfinite(watts).all()
        and (watts >= 0).all()
        and not watts[~mask].any()
        and np.isfinite(rise[mask]).all()
        and np.isnan(rise[~mask]).all()
        and math.isclose(float(rise[mask].max()), row["rise_K"], abs_tol=1e-9)
        and math.isclose(float(watts.sum()), row["energy"]["thermal_input_W"], rel_tol=1e-9),
        "joint_field_ledger",
    )
    return rise[mask], watts[mask]


def _elements(study, row, log, retain):
    import cec_thermal_fem as fem

    m, scenario = study["mesh"], study["scenario"]
    elements = {}
    for net, amps in scenario["net_currents"].items():
        params = row["fields"][net]
        target = params["target_edge_mm"]
        _require(0.025 <= target <= row["pitch_mm"], "joint_mesh_target")
        mesh = fem.build(study["model"], net, target, log, keep_elements=retain)
        _require(
            mesh["n"] == params["nodes"] and len(mesh["faces"]) == params["triangles"],
            "joint_mesh_identity:" + net,
        )
        bc = fem.boundary(mesh, scenario["src_sink_override"][net], amps, m["contact_model"])
        elements[net] = mesh, bc
    return elements


def _prepare_feedback(study, H, elements, losses):
    import cec_thermal_fem as fem
    from cec_thermal_layered import spreading, wall_projection

    m, scenario, grid = study["mesh"], study["scenario"], H["grid"]
    fixed = np.zeros(grid.total)
    for ref, watt in scenario.get("component_power", {}).items():
        cells, weights = H["contacts"][ref]
        np.add.at(fixed, cells, watt * weights)
    states = {}
    for net, (mesh, bc) in elements.items():
        planar = grid.planar(mesh["x"]) + mesh["layer"].astype(int) * grid.n
        _require(H["mask"][planar].all(), "joint_inactive_electrical_site:" + net)
        states[net] = mesh, bc, planar, wall_projection(grid, H["rim"], mesh)

    def system(net, temperature):
        mesh, bc, planar, (a, b, weights, links) = states[net]
        wall_t = np.bincount(links, weights=weights * (temperature[a] + temperature[b]) / 2)
        A, rho, wr = fem.system(mesh, m["plating_um"], temperature[planar], wall_t)

        def finish(v, boundary, watts):
            record, _, joule, wall, _ = fem.account(mesh, boundary, A, rho, wr, v)
            record["lateral_copper"] = spreading(H, mesh, planar, joule)
            np.add.at(watts, planar, joule)
            for idx in (a, b):
                np.add.at(watts, idx, wall[links] * weights / 2)
            return record

        return A, bc, finish

    def update(temperature):
        watts = fixed.copy()
        fields = {}
        for net, (mesh, bc, planar, (a, b, weights, links)) in states.items():
            wall_t = np.bincount(links, weights=weights * (temperature[a] + temperature[b]) / 2)
            record, _, joule, wall, _ = fem.solve(
                mesh, bc, m["plating_um"], temperature[planar], wall_t
            )
            fields[net] = record
            record["lateral_copper"] = spreading(H, mesh, planar, joule)
            losses[net] = mesh, joule, wall
            watts += np.bincount(planar, weights=joule, minlength=grid.total)
            for idx in (a, b):
                np.add.at(watts, idx, wall[links] * weights / 2)
        expected = sum(r["total_W"] for r in fields.values()) + fixed.sum()
        _require(
            not watts[~H["mask"]].any()
            and math.isclose(float(watts.sum()), expected, rel_tol=1e-9, abs_tol=1e-10),
            "joint_updated_power_ledger",
        )
        return watts[H["mask"]], fields

    return update, fixed[H["mask"]], system


def _electrical(p, field):
    """Supply the ordinary mesh limit and circuit checks with the updated electrical state."""
    grid = p["grid"]
    fields = p["fields"]
    copper = np.zeros(grid.total)
    copper[p["mask"]] = p["watts"] - p["fixed"]
    planar = copper.reshape(len(grid.layers), grid.n).sum(axis=0)
    idx = np.flatnonzero(planar > 0)
    y, x = np.divmod(idx, grid.dims[0])
    ix = np.floor((grid.origin[0] + (x + 0.5) * grid.step[0]) / 5).astype(int)
    iy = np.floor((grid.origin[1] + (y + 0.5) * grid.step[1]) / 5).astype(int)
    bins, inv = np.unique(np.stack([ix, iy], axis=1), axis=0, return_inverse=True)
    totals = np.bincount(inv.ravel(), weights=planar[idx])
    field.update(
        usable=True,
        rise_K=field["coupled_rise_K"],
        pitch_mm=p["pitch"],
        currents_A=p["currents"],
        component_W=float(p["fixed"].sum()),
        bank_potentials={n: r["bank_potentials"] for n, r in fields.items()},
        terminal_span_mV={n: r["contact_support_span_mV"] for n, r in fields.items()},
        equivalent_drop_mV={n: 1000 * r["total_W"] / p["currents"][n] for n, r in fields.items()},
        copper_W={n: r["total_W"] for n, r in fields.items()},
        copper_bins_W={f"{x},{y}": float(w) for (x, y), w in zip(bins, totals)},
        fields=fields,
    )


def _interface(plates):
    # Each side of an external connector must account for every compiled branch
    # of each nominated directional bank and carry balanced supply and return.
    for p in plates:
        totals = {}
        for bank in p["side"].evidence.values():
            key = bank["net"], bank["role"]
            totals[key] = totals.get(key, 0.0) + bank["current_A"]
        for (net, role), current in totals.items():
            _require(
                (net, "sink" if role == "src" else "src") not in totals,
                "joint_opposing_roles_on_net:" + net,
            )
            _require(
                math.isclose(current, p["currents"][net], rel_tol=1e-10),
                "joint_unmapped_branch:" + net,
            )
        balance = math.fsum(
            value if role == "src" else -value for (_, role), value in totals.items()
        )
        _require(abs(balance) <= 1e-9, "joint_missing_supply_or_return")


def _plate(study, register, index, log, *, parent=None, offset=(0, 0)):
    import cec_thermal_joints as joint
    from cec_thermal_layered import assemble, cooling_operator

    m, s = study["mesh"], study["scenario"]
    row = m["runs"][index]
    entry = row["maps"]
    name = f"fields-{index}.npz"
    _require(
        entry["file"] == name and row["rays"] == 16 and 0 < m["plating_um"] <= 100,
        "joint_map_or_mesh_settings",
    )
    # The first iteration uses the original saved power. Subsequent iterations
    # reassemble copper and component power from scratch.
    window = None
    if any(offset):
        g = parent["grid"]
        dims = tuple(n + int(x > 0) for n, x in zip(g.dims, offset, strict=True))
        window = (np.asarray(g.origin) - np.asarray(offset) * g.step, g.step, (0, 0), dims)
    H = assemble(
        study["model"],
        study["foils"],
        study["sources"],
        row["pitch_mm"],
        16,
        m["plating_um"],
        log,
        window=window,
        clip_outline=window is not None,
    )
    power = s.get("component_power", {})
    A, cooling = cooling_operator(H, m["combined_h"], m["top_fraction"])
    if window is None:
        rise, watts = _checkpoint(study["folder"] / name, entry, study["identity"], H, row)
        _require(
            math.isclose(sum(power.values()), row["energy"]["component_W"], abs_tol=1e-10)
            and math.isclose(
                sum(power.values()) + sum(row["copper_W"].values()),
                float(watts.sum()),
                abs_tol=1e-10,
            ),
            "joint_component_accounting",
        )
        _require(
            np.linalg.norm(A @ rise - watts) <= 1e-6 * max(1e-6, np.linalg.norm(watts)),
            "joint_baseline_residual",
        )
    else:
        import cec_thermal_phase as phase
        import shapely as sh

        g = H["grid"]
        box = sh.box(*g.origin, *(g.origin + np.asarray(g.step) * g.dims))
        projected, _ = phase._project(H, box, study["sources"], power, parent["losses"])
        watts = projected[H["mask"]]
        _require(
            math.isclose(
                float(watts.sum()), float(parent["watts"].sum()), rel_tol=1e-9, abs_tol=1e-10
            ),
            "joint_phase_initial_power_mismatch",
        )
        rise = np.full_like(watts, parent["solution"].mean())
    if parent is None:
        side = joint.bind_side(
            study["path"],
            study["identity"],
            study["model"],
            H,
            register,
            study["side"],
            component_power=power,
            scenario=s,
        )
    else:
        # Reuse the validated native inventory, never the old cell weights.
        native = parent["side"]
        side = joint._project(study["model"], H, native.register, native.name, native.sha256, power)
        for key, bank in side.evidence.items():
            bank["current_A"] = joint._branch(s, bank)
            _require(
                dict(bank, cell_count=native.evidence[key]["cell_count"]) == native.evidence[key],
                "joint_phase_bank_changed:" + key,
            )
    elements = (
        parent["elements"]
        if parent is not None
        else _elements(study, row, log, index == len(m["runs"]) - 1)
    )
    losses = {}
    update, fixed, system = _prepare_feedback(study, H, elements, losses)
    return dict(
        elements=elements,
        losses=losses,
        cut_cells=H["cut_cells"],
        update=update,
        system=system,
        fixed=fixed,
        currents=s["net_currents"],
        pitch=row["pitch_mm"],
        side=side,
        mask=H["mask"],
        grid=H["grid"],
        A=A,
        ambient=s["ambient"],
        cooling=cooling[H["mask"]],
        watts=watts,
        rise=rise,
        map_sha256=entry["sha256"],
        limit=m["source_mode"]["rise_limit_K"],
    )


def _solve(plates, loads):
    import cec_thermal_joints as joint
    from cec_thermal_fem import solve_spd
    import pyamg
    from scipy import sparse
    from scipy.sparse.linalg import LinearOperator

    _interface(plates)
    sides = [plate["side"] for plate in plates]
    B, g, q0 = joint.linear_terms(*sides, loads)
    mask = np.concatenate([p["mask"] for p in plates])
    U = B[:, mask]
    A = sparse.block_diag([p["A"] for p in plates], format="csr")
    ambient = np.concatenate([np.full(len(p["watts"]), p["ambient"]) for p in plates])
    base = np.concatenate([p["watts"] for p in plates])
    initial = np.concatenate([p["rise"] for p in plates])

    def transfer(t):
        return U.T @ (g * (U @ t))

    # Retain the low-rank term in factored form, even for a very large land.
    coupled = LinearOperator(A.shape, matvec=lambda t: A @ t + transfer(t), dtype=float)
    joint_rhs = q0[mask] - transfer(ambient)
    pre = pyamg.ruge_stuben_solver(A, max_coarse=200).aspreconditioner()
    prior = None
    cuts = [len(plates[0]["watts"])]
    previous = initial
    history = []
    for iteration in range(20):
        change = None
        if iteration:
            losses = []
            for p, temperatures in zip(plates, np.split(previous + ambient, cuts), strict=True):
                full = np.zeros(p["grid"].total)
                full[p["mask"]] = temperatures
                p["watts"], p["fields"] = p["update"](full)
                losses.extend(r["total_W"] for r in p["fields"].values())
            if prior is not None:
                change = max(abs(x - y) / max(1e-12, y) for x, y in zip(losses, prior, strict=True))
            prior = losses
            base = np.concatenate([p["watts"] for p in plates])
        rhs = base + joint_rhs
        rise, _ = solve_spd(coupled, rhs, start=previous, backend="amg", pre=pre)
        _require(
            np.linalg.norm(coupled @ rise - rhs) <= 1e-6 * max(1e-6, np.linalg.norm(rhs))
            and min(rise + ambient) >= min(ambient) - 1e-7,
            "joint_coupled_residual",
        )
        delta = float(np.max(np.abs(rise - previous)))
        history.append(
            dict(
                iteration=iteration,
                frozen=iteration == 0,
                update_K=delta,
                max_relative_loss_change=change,
                boards_W=float(base.sum()),
                peaks_K=[float(r.max()) for r in np.split(rise, cuts)],
            )
        )
        if delta <= 0.001 and change is not None and change <= 1e-5:
            break
        previous = rise
    else:
        raise ValueError("joint_electrothermal_iteration_not_converged")
    absolute = np.zeros(mask.size)
    absolute[mask] = rise + ambient
    ta, tb = np.split(absolute, [sides[0].total])
    qa, qb, ledger = joint.evaluate(*sides, loads, ta, tb)
    _require(ledger["branch_currents_verified"], "joint_missing_branch_proof")
    rejected, results = 0.0, {}
    for p, temp, q in zip(plates, (ta, tb), (qa, qb), strict=True):
        active, grid = p["mask"], p["grid"]
        field = temp[active] - p["ambient"]
        p["solution"] = field
        p["exchange"] = q
        watts = p["watts"] + q[active]
        cooling = float(p["cooling"] @ field)
        rejected += cooling
        err = float(np.linalg.norm(p["A"] @ field - watts))
        _require(
            err <= 1e-6 * max(1e-6, np.linalg.norm(watts))
            and abs(cooling - watts.sum()) <= 1e-6 * max(1.0, abs(cooling)),
            "joint_board_residual:" + p["side"].name,
        )
        peak = int(np.flatnonzero(active)[np.argmax(field)])
        results[p["side"].name] = dict(
            baseline_rise_K=float(p["rise"].max()),
            coupled_rise_K=float(field.max()),
            limit_K=p["limit"],
            exceeded=bool(field.max() > p["limit"]),
            peak_C=float(temp[peak]),
            peak_layer=grid.layers[peak // grid.n],
            peak_mm=grid.point(peak),
            board_W=float(p["watts"].sum()),
            joint_W=float(q.sum()),
            rejected_W=cooling,
            l2_residual_W=err,
            source_field_sha256=p["map_sha256"],
        )
        _electrical(p, results[p["side"].name])
    error = float(base.sum()) + ledger["loss_W"] - rejected
    _require(abs(error) <= 1e-6 * max(1.0, abs(rejected)), "joint_combined_heat_balance")
    return dict(
        boards=results,
        iterations=history,
        ledger=ledger,
        combined_residual_W=error,
        peak_joint_C=max(r["Tjoint_C"] for r in ledger["contacts"].values()),
    )


def run(workspace, args, out):
    import cec_swig_guard
    from . import thermal_joint_checks as checks

    cec_swig_guard.pin()

    paths = [
        tuple(
            native_path(args[prefix + name], workspace)
            for name in ("board", "design_report", "mesh_report")
        )
        for prefix in ("", "mate_")
    ]
    profile_path = native_path(args["profile"], workspace)
    pins = {p: sha(p) for p in (*paths[0], *paths[1], profile_path)}
    profile = json.loads(profile_path.read_bytes(), object_pairs_hook=_unique)
    register = _inputs(profile)
    dest = out / "thermal-joints.json"
    data = dict(
        format="cec.thermal-joints.result.v1",
        profile_sha256=pins[profile_path],
        mode=profile["mode"],
        release_authority=False,
        qualified=False,
        scope="Prescribed steady controls plus a passive electrothermal comparison. "
        "All original grid, limit and release holds remain in force.",
        status="incomplete",
        sources={},
        runs=[],
    )

    def save():
        tmp = dest.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, allow_nan=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(dest)

    def verify():
        _require(all(sha(path) == key for path, key in pins.items()), "joint_input_changed")

    def log(*args):
        print(*args, flush=True)

    save()
    try:
        for name, group in zip("ab", paths, strict=True):
            mesh = json.loads(group[2].read_bytes(), object_pairs_hook=_unique)
            data["sources"][name] = dict(
                board_sha256=pins[group[0]],
                design_sha256=pins[group[1]],
                mesh_sha256=pins[group[2]],
                summary=mesh["summary"],
                conditions={
                    key: mesh.get(key)
                    for key in ("combined_h", "top_fraction", "plating_um", "contact_model")
                },
                ambient_C=mesh.get("source_mode", {}).get("scenario", {}).get("ambient"),
                requested_grids_mm=mesh["requested_grids_mm"],
                current_grid=mesh.get("current_grid"),
                refusal=mesh.get("refusal"),
            )
        save()
        studies = [
            _study(group, profile, side, log) for side, group in zip("ab", paths, strict=True)
        ]
        grids = studies[0]["mesh"]["requested_grids_mm"]
        _require(grids == studies[1]["mesh"]["requested_grids_mm"], "joint_grid_lists_differ")
        for index, pitch in enumerate(grids):
            data["current_grid_mm"] = pitch
            save()
            verify()
            plates = [_plate(study, register, index, log) for study in studies]
            pins.update(
                (s["folder"] / f"fields-{index}.npz", p["map_sha256"])
                for s, p in zip(studies, plates, strict=True)
            )
            result = _solve(plates, profile["loads"])
            verify()
            result["pitch_mm"] = pitch
            data["runs"].append(result)
            save()
            checks.review(result, plates, studies, register, profile["loads"], index, log, save)
            if index == len(grids) - 1:
                from .thermal_joint_feedback import review

                data["feedback"] = {}
                review(data["feedback"], studies, plates, result, profile, log, save, verify)
            del plates
            verify()
            data.pop("current_grid_mm")
            save()
        data["coupled_checks"] = {s["side"]: checks.summary(s, data["runs"]) for s in studies}
        data["joint_checks"] = checks.joint_summary(data["runs"])
        data["limits_exceeded"] = [
            name
            for name in ("a", "b")
            if data["coupled_checks"][name]["limit_findings"]
            or data["sources"][name]["summary"]["status"] == "limits_exceeded"
            or data["feedback"]["limit_findings"][name]
        ]
        data["status"] = "limits_exceeded" if data["limits_exceeded"] else "review_required"
        if not data["feedback"]["complete"] and not data["limits_exceeded"]:
            data["status"] = "incomplete"
        verify()
        save()
    except Exception as exc:
        data["status"] = "incomplete"
        data["refusal"] = f"{type(exc).__name__}: {exc}"
        save()
        raise
    return dict(
        report=str(dest),
        status=data["status"],
        boards_over_limits=data["limits_exceeded"],
        review_required=True,
        release_authority=False,
        completed_grids=len(grids),
        feedback_complete=data["feedback"]["complete"],
        feedback_findings=data["feedback"]["findings"],
        worst_joint_C=max(
            data["joint_checks"]["worst_joint_C"], data["feedback"]["worst_joint_C"] or -273.15
        ),
    )
