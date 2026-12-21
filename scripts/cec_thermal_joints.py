"""Steady two-land coupling for a removable contact, with one loss per pair.

The board solvers own copper and component losses. This module owns only the
mating resistance and the signed thermal exchange. See docs/thermal-joints.md.
"""

import csv
from dataclasses import dataclass
from hashlib import sha256
import io
import math
from numbers import Real
from pathlib import Path
from types import MappingProxyType

import numpy as np


def _check(ok, message):
    if not ok:
        raise ValueError(message)


def _number(value, key):
    _check(
        isinstance(value, Real) and not isinstance(value, bool) and math.isfinite(value),
        "invalid_joint_quantity:" + key,
    )
    return float(value)


def _balanced(actual, target, scale, key):
    _check(
        math.isfinite(actual)
        and math.isfinite(target)
        and math.isfinite(scale)
        and abs(actual - target) <= 1e-12 + 1e-10 * scale,
        "joint_heat_balance:" + key,
    )


def joint_flux(Ta_C, Tb_C, current_A, Rhot_ohm, ga_W_K, gb_W_K):
    """Land means in degrees Celsius. Signed heat flow is positive into each board."""
    a = _number(Ta_C, "Ta_C")
    b = _number(Tb_C, "Tb_C")
    amps = _number(current_A, "current_A")
    r = _number(Rhot_ohm, "Rhot_ohm")
    ga = _number(ga_W_K, "ga_W_K")
    gb = _number(gb_W_K, "gb_W_K")
    _check(min(a, b) >= -273.15 and amps >= 0 and r >= 0 and min(ga, gb) > 0, "invalid_joint_range")
    total = ga + gb
    power = amps * amps * r
    drop_mV = 1000.0 * (amps * r)
    _check(
        math.isfinite(total) and math.isfinite(power) and math.isfinite(drop_mV), "joint_overflow"
    )
    # Evaluate the temperature differences before adding the absolute offset.
    # This avoids subtracting almost equal absolute temperatures at low loss.
    da = (power + gb * (b - a)) / total
    db = (power + ga * (a - b)) / total
    tj = a + da
    qa, qb = ga * da, gb * db
    _check(math.isfinite(tj), "invalid_joint_temperature")
    _balanced(qa + qb, power, power, "pair")
    return dict(
        Ta_C=a,
        Tb_C=b,
        current_A=amps,
        Rhot_ohm=r,
        ga_W_K=ga,
        gb_W_K=gb,
        Tjoint_C=tj,
        qa_W=qa,
        qb_W=qb,
        loss_W=power,
        contact_drop_mV=drop_mV,
        residual_W=qa + qb - power,
    )


@dataclass(frozen=True)
class Mate:
    """One physical joint. Each selector names one complete ref.pad bank."""

    net: str
    a: str
    b: str
    a_count: int = 1
    b_count: int = 1
    a_layer: str = "F.Cu"
    b_layer: str = "F.Cu"


def _name(value):
    return isinstance(value, str) and bool(value) and value == value.strip()


def _register(register):
    _check(
        isinstance(register, dict) and register and all(map(_name, register)),
        "missing_joint_register",
    )
    seen = {"a": set(), "b": set()}
    for key, row in register.items():
        _check(isinstance(row, Mate) and _name(row.net), "invalid_mate:" + key)
        for side in seen:
            endpoint = getattr(row, side)
            count = getattr(row, side + "_count")
            _check(
                _name(endpoint)
                and endpoint.count(".") == 1
                and all(map(_name, endpoint.split(".")))
                and type(count) is int
                and count > 0
                and getattr(row, side + "_layer") in ("F.Cu", "B.Cu"),
                "invalid_joint_bank:" + key,
            )
            _check(endpoint not in seen[side], "duplicate_joint_bank:" + endpoint)
            seen[side].add(endpoint)
    return tuple(sorted(register.items()))


def _verified_bytes(path, expected):
    raw = Path(path).read_bytes()
    _check(sha256(raw).hexdigest() == expected, "joint_sha256_mismatch:" + Path(path).name)
    return raw


def read_register(path, *, expected_sha256, nets, expected_count, a_count=1, b_count=1):
    """Import Main,Output,Net CSV. Bare references mean pad 1. Pin the full file."""
    raw = _verified_bytes(path, expected_sha256)
    rows = csv.DictReader(io.StringIO(raw.decode("utf-8-sig")), strict=True)
    names = rows.fieldnames or []
    _check(
        len(set(names)) == len(names) and {"Main", "Output", "Net"} <= set(names),
        "joint_register_columns",
    )
    _check(
        type(expected_count) is int
        and expected_count > 0
        and isinstance(nets, (list, set, tuple, frozenset))
        and nets
        and all(map(_name, nets))
        and len(nets) == len(set(nets)),
        "joint_register_scope",
    )
    result = {}
    for row in rows:
        _check(
            None not in row and all(_name(row[k]) for k in ("Main", "Output", "Net")),
            "invalid_joint_register_row",
        )
        a, b, net = row["Main"], row["Output"], row["Net"]
        if net not in nets:
            continue
        _check(a not in result, "duplicate_joint_id:" + a)
        result[a] = Mate(
            net, a if "." in a else a + ".1", b if "." in b else b + ".1", a_count, b_count
        )
    _check(
        len(result) == expected_count and {m.net for m in result.values()} == set(nets),
        "incomplete_joint_register",
    )
    _register(result)
    return result


@dataclass(frozen=True)
class Side:
    name: str
    sha256: str
    register: tuple
    total: int
    weights: object
    evidence: object
    lands: object = None


def _project(model, H, register, side, digest, power):
    """Use the same drilled, connected terminal intersections as the electrical mesh."""
    import shapely as sh
    from cec_thermal_layered import contact

    grid, mask = H["grid"], H["mask"]
    _check(
        list(grid.layers) == list(model["z"])
        and mask.shape == (grid.total,)
        and mask.dtype == np.dtype(bool),
        "joint_grid_mismatch",
    )
    _check(isinstance(power, dict), "joint_component_ledger_required")
    weights, evidence, lands_by_key = {}, {}, {}
    seen = set()
    for key, mate in register:
        selector = getattr(mate, side)
        ref, number = selector.split(".")
        face = getattr(mate, side + "_layer")
        # H["contacts"] can contain geometry-only placeholders. Only the
        # component ledger supplies actual power to the layered board.
        _check(
            all(_number(power.get(name, 0), name) == 0 for name in (ref, selector)),
            "duplicate_joint_power:" + ref,
        )
        records = model["proof"].get(mate.net, {}).get("selected_pads", ())
        rows = [p for p in records if p["ref"] == ref and p["pad"] == number]
        _check(
            len(rows) == getattr(mate, side + "_count")
            and all(p["layer"] == face for p in rows)
            and len({p["side"] for p in rows}) == 1
            and rows[0]["side"] in ("src", "sink"),
            "joint_terminal_mismatch:" + selector,
        )
        ids = {p["uuid"] for p in rows}
        _check(
            len(ids) == len(rows) and not seen.intersection(ids),
            "duplicate_joint_terminal:" + selector,
        )
        seen.update(ids)
        parts = [
            (uid, region)
            for layer, _, _, lands in model["sheets"][mate.net]
            if layer == face
            for uid, region in lands.items()
            if uid in ids
        ]
        _check(
            len(parts) == len(ids)
            and {uid for uid, _ in parts} == ids
            and all(region.is_valid and region.area > 0 for _, region in parts),
            "incomplete_joint_land:" + selector,
        )
        shape = sh.union_all([p for _, p in parts])
        _check(
            shape.is_valid
            and math.isclose(shape.area, sum(p.area for _, p in parts), rel_tol=1e-10),
            "joint_land_overlap:" + selector,
        )
        i = grid.layers.index(face) * grid.n
        cells, share = contact(grid, shape, face, mask[i : i + grid.n])
        # A clipped cell may merge into the same host as its neighbor.
        cells, index = np.unique(cells, return_inverse=True)
        share = np.bincount(index.ravel(), weights=share)
        _check(
            len(cells)
            and np.all(mask[cells])
            and np.all(share > 0)
            and math.isclose(share.sum(), 1, rel_tol=1e-12),
            "joint_projection:" + selector,
        )
        cells.flags.writeable = share.flags.writeable = False
        weights[key] = cells, share
        lands_by_key[key] = face, shape
        evidence[key] = dict(
            terminal=selector,
            net=mate.net,
            layer=face,
            pad_ids=sorted(ids),
            area_mm2=float(shape.area),
            cell_count=len(cells),
            role=rows[0]["side"],
        )
    return Side(
        side,
        digest,
        register,
        grid.total,
        MappingProxyType(weights),
        MappingProxyType(evidence),
        MappingProxyType(lands_by_key),
    )


def _branch(scenario, row):
    net, role = row["net"], row["role"]
    ref = row["terminal"].split(".")[0]
    selection = scenario.get("src_sink_override", {}).get(net, {})
    banks = selection.get(role + "_branches_A", [])
    # Multiple independent same-net contacts may be in one housing. Disjoint
    # pads distinguish them. A partial or duplicated pad must not pass.
    ids = [uid for bank in banks for uid in bank["pad_uuids"]]
    matches = [
        r
        for r in banks
        if r["refs"] == [ref]
        and sorted(r["pad_uuids"]) == row["pad_ids"]
        and r.get("layers") == [row["layer"]]
    ]
    _check(
        len(matches) == 1 and len(ids) == len(set(ids)),
        "joint_branch_mismatch:" + ref,
    )
    amps = [_number(r["amps"], "amps") for r in banks]
    _check(
        min(amps) >= 0
        and math.isclose(
            math.fsum(amps), _number(scenario["net_currents"][net], "net_currents"), rel_tol=1e-10
        ),
        "joint_branch_total:" + net,
    )
    return float(matches[0]["amps"])


def bind_side(path, sha256, model, H, register, side, *, component_power, scenario=None):
    """Bind a complete register to one board's extracted planes and layered grid."""
    import pcbnew
    from cec_thermal_raster_topology import _native_epoch
    from cec_thermal_terminal_selection import scoped_pad_id

    _check(side in ("a", "b"), "joint_side")
    entries = _register(register)
    _verified_bytes(path, sha256)
    board = pcbnew.LoadBoard(str(path))
    _check(_native_epoch(board) == model["native_epoch"], "joint_board_model_mismatch")
    # A solver may have selected just part of a repeated bank. Check the
    # requested count and the actual UUID set independently against the PCB.
    pads = {}
    for pad in board.GetPads():
        label = pad.GetParentFootprint().GetReference() + "." + pad.GetNumber()
        pads.setdefault(label, []).append(pad)
    result = _project(model, H, entries, side, sha256, component_power)
    if scenario is not None:
        _check(scenario.get("component_power", {}) == component_power, "joint_ledger_mismatch")
    for key, row in result.evidence.items():
        bank = pads.get(row["terminal"], [])
        lid = pcbnew.F_Cu if row["layer"] == "F.Cu" else pcbnew.B_Cu
        ids = row["pad_ids"]
        actual = [scoped_pad_id(p) if "/" in ids[0] else p.m_Uuid.AsString() for p in bank]
        _check(
            sorted(actual) == ids
            and all(
                p.GetNetname() == row["net"] and p.IsOnLayer(lid) and p.FlashLayer(lid)
                for p in bank
            ),
            "joint_native_bank_mismatch:" + key,
        )
        if scenario is not None:
            row["current_A"] = _branch(scenario, row)
    _verified_bytes(path, sha256)
    return result


def evaluate(a, b, loads, Ta_C, Tb_C, *, distributed=False):
    """Return full-grid incremental watts for each board and the signed ledger."""
    _check(
        (a.name, b.name) == ("a", "b") and a.register == b.register and a.sha256 != b.sha256,
        "joint_board_pair_mismatch",
    )
    _check(
        isinstance(loads, dict) and loads.keys() == a.weights.keys() == b.weights.keys(),
        "joint_load_set_mismatch",
    )
    fields = []
    for side, temp in [(a, Ta_C), (b, Tb_C)]:
        t = np.asarray(temp)
        _check(
            t.dtype.kind in "fiu" and t.shape == (side.total,) and np.isfinite(t).all(),
            "joint_temperature_field:" + side.name,
        )
        fields.append(t)
    qa, qb = np.zeros(a.total), np.zeros(b.total)
    rows = {}
    for key, mate in a.register:
        x, y = a.evidence[key], b.evidence[key]
        _check(x["role"] != y["role"], "joint_current_orientation:" + key)
        spec = loads[key]
        _check(
            isinstance(spec, dict) and set(spec) == {"current_A", "Rhot_ohm", "ga_W_K", "gb_W_K"},
            "joint_load_units:" + key,
        )
        ia, wa = a.weights[key]
        ib, wb = b.weights[key]
        row = joint_flux(wa @ fields[0][ia], wb @ fields[1][ib], **spec)
        for bank in (x, y):
            if "current_A" in bank:
                _check(
                    math.isclose(row["current_A"], bank["current_A"], rel_tol=1e-10),
                    "joint_branch_current:" + key,
                )
        fa, fb = wa * row["qa_W"], wb * row["qb_W"]
        if distributed:
            # One isothermal joint with separate area-weighted feet. The
            # equal and opposite corrections within each land sum to zero.
            fa += wa * row["ga_W_K"] * (row["Ta_C"] - fields[0][ia])
            fb += wb * row["gb_W_K"] * (row["Tb_C"] - fields[1][ib])
        np.add.at(qa, ia, fa)
        np.add.at(qb, ib, fb)
        rows[key] = dict(row, net=mate.net, a=x.copy(), b=y.copy())
        for name, temp, w in (("a", fields[0][ia], wa), ("b", fields[1][ib], wb)):
            # A coupled mean can export heat from a cell colder than the
            # joint. Report this approximation without clamping signed heat.
            delta = row["Tjoint_C"] - temp
            flux = row["q" + name + "_W"]
            conflict = (delta < -1e-8) if flux > 1e-12 else (delta > 1e-8) & (flux < -1e-12)
            rows[key][name].update(
                min_C=float(temp.min()),
                max_C=float(temp.max()),
                span_K=float(np.ptp(temp)),
                opposed_area_fraction=float(w[conflict].sum()),
            )
            if distributed:
                local = fa if name == "a" else fb
                rows[key][name].update(
                    into_land_W=float(local[local > 0].sum()),
                    from_land_W=float(-local[local < 0].sum()),
                    mean_model_opposed_area_fraction=float(w[conflict].sum()),
                    opposed_area_fraction=0.0,
                )
    power = math.fsum(row["loss_W"] for row in rows.values())
    for field, label in [(qa, "qa_W"), (qb, "qb_W")]:
        _balanced(
            float(field.sum()),
            math.fsum(r[label] for r in rows.values()),
            float(np.abs(field).sum()),
            label,
        )
    residual = float(qa.sum() + qb.sum()) - power
    _balanced(residual, 0, power, "total")
    return (
        qa,
        qb,
        dict(
            board_sha256={"a": a.sha256, "b": b.sha256},
            contacts=rows,
            branch_currents_verified=all(
                "current_A" in r[s] for r in rows.values() for s in ("a", "b")
            ),
            loss_W=power,
            qa_W=float(qa.sum()),
            qb_W=float(qb.sum()),
            residual_W=residual,
            release_authority=False,
            qualified=False,
            scope="distributed land conductances"
            if distributed
            else "prescribed branch currents and two-land steady coupling only",
        ),
    )


def linear_terms(a, b, loads):
    """Return B, g and q0 for q(T) = q0 - B.T @ (g * (B @ T)), full grids A then B."""
    from scipy.sparse import csr_matrix

    qa, qb, ledger = evaluate(a, b, loads, np.zeros(a.total), np.zeros(b.total))
    offsets, columns, values, conductance = [0], [], [], []
    for key, row in ledger["contacts"].items():
        ia, wa = a.weights[key]
        ib, wb = b.weights[key]
        columns.extend((ia, ib + a.total))
        values.extend((wa, -wb))
        offsets.append(offsets[-1] + len(ia) + len(ib))
        ga, gb = row["ga_W_K"], row["gb_W_K"]
        conductance.append(min(ga, gb) * (max(ga, gb) / (ga + gb)))
    B = csr_matrix(
        (np.concatenate(values), np.concatenate(columns), offsets),
        shape=(len(conductance), a.total + b.total),
    )
    return B, np.asarray(conductance), np.concatenate((qa, qb))
