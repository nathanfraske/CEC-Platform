"""Assemble a fitted comparison on the same native pair and the same registered lands."""

from collections import defaultdict
from dataclasses import replace
import math
from types import MappingProxyType

import numpy as np
import shapely as sh

import cec_thermal_fem as fem
from cec_thermal_joints import _check
from cec_thermal_laminate import assemble
from cec_thermal_volume import Metal, MAX_BOARD_NODES, MAX_BOARD_TRIANGLES, RADIUS_MM


def _unpowered(model, foils):
    """Match each loaded polygon once. Retain every remaining island and annulus."""
    parts = []
    used = set()
    holes = {h.bore.bounds: h for h in model["holes"] if h.perimeter}
    _check(len(holes) == sum(bool(h.perimeter) for h in model["holes"]), "volume_drill_identity")
    for layer, foil in foils.items():
        active = {}
        for rows in model["sheets"].values():
            for name, p, rings, _ in rows:
                if layer != name:
                    continue
                _check(p.bounds not in active, "volume_duplicate_sheet")
                active[p.bounds] = p
                used.update((uid, name) for uid in rings.values())
        for p in sh.get_parts(foil):
            if p.is_empty:
                continue
            other = active.pop(p.bounds, None)
            if other is not None:
                _check(other.equals(p), "volume_active_foil_changed:" + layer)
                continue
            rings = {}
            for i, ring in enumerate(p.interiors, 1):
                h = holes.get(ring.bounds)
                if h is None:
                    continue
                _check(
                    layer in h.contacts and sh.Polygon(ring).equals(h.bore),
                    "volume_passive_flash:" + h.uuid,
                )
                rings[i] = h.uuid
                used.add((h.uuid, layer))
            parts.append((layer, p, rings, {}))
        _check(not active, "volume_foil_registration:" + layer)
    _check(
        used == {(h.uuid, k) for h in holes.values() for k in h.contacts}, "volume_missing_flash"
    )
    return parts


def _weights(terms, area, label):
    _check(len(terms) > 0, "volume_empty_land:" + label)
    i, w = [np.concatenate(x) for x in zip(*terms)]
    nodes, inv = np.unique(i, return_inverse=True)
    weights = np.bincount(inv.ravel(), weights=w)
    _check(
        weights.min() >= -1e-12 and math.isclose(weights.sum(), area, rel_tol=1e-8),
        "volume_land_area:" + label,
    )
    take = weights > 0
    return nodes[take], weights[take] / weights[take].sum()


def _fixed(study, solids, offsets, n):
    fixed = np.zeros(n)
    power = study["scenario"].get("component_power", {})
    for ref, (layer, shape) in study["sources"].items():
        terms = []
        for s, offset in zip(solids, offsets, strict=True):
            for name, p, a, b in s.surfaces:
                if name != layer:
                    continue
                _check(layer in (s.layers[0], s.layers[-1]), "volume_component_face")
                # Each footprint may straddle many electrically distinct nets.
                x, y, r, t = shape.bounds
                hit = (
                    (p[:, :, 0].max(axis=1) >= x)
                    & (p[:, :, 1].max(axis=1) >= y)
                    & (p[:, :, 0].min(axis=1) <= r)
                    & (p[:, :, 1].min(axis=1) <= t)
                )
                if not hit.any():
                    continue
                q = p[hit]
                f = (a if layer == s.layers[0] else b)[hit] + offset
                intersections = sh.intersection(sh.polygons(q), shape)
                land = sh.union_all(intersections[sh.area(intersections) > 0])
                if land.area <= 0:
                    continue
                u, v = q[:, 1] - q[:, 0], q[:, 2] - q[:, 0]
                terms.append(fem.land_load(q, u[:, 0] * v[:, 1] - u[:, 1] * v[:, 0], f, land))
        nodes, w = _weights(terms, shape.area, ref)
        fixed[nodes] += power[ref] * w
    _check(math.isclose(fixed.sum(), sum(power.values()), rel_tol=1e-10), "volume_fixed_heat")
    return fixed


def plate(study, parent, factor, centers, log, *, gap_factor=1, depth_factor=1):
    model, m = study["model"], study["mesh"]
    pitch = parent["pitch"]
    size = min(pitch, 0.4)
    parts = _unpowered(model, study["foils"])
    remaining = [MAX_BOARD_NODES, MAX_BOARD_TRIANGLES]
    solids, offsets, n = [], [], 0
    powered = {}
    for net, seq in [*model["sheets"].items(), (None, parts)]:
        if not seq:
            continue
        target = size if net is None else m["runs"][-1]["fields"][net]["target_edge_mm"]
        volume = Metal(model, net, seq, target, m["plating_um"], factor, centers, remaining)
        solids.append(volume)
        offsets.append(n)
        if net is not None:
            bc = fem.boundary(
                dict(n=volume.n, terminals=volume.terminals),
                study["scenario"]["src_sink_override"][net],
                parent["currents"][net],
                m["contact_model"],
            )
            powered[net] = volume, n, bc
        n += volume.n
    log("volume copper", study["side"], factor, n, "nodes")
    A, cooling, g, cells = assemble(
        model,
        solids,
        offsets,
        pitch / gap_factor,
        m["combined_h"],
        m["top_fraction"],
        log,
        z_pitch=pitch,
        depth_factor=depth_factor,
    )
    total = A.shape[0]
    fixed = _fixed(study, solids, offsets, total)
    side = parent["side"]
    weights, banks = {}, {}
    for key, bank in side.evidence.items():
        v, off, _ = powered[bank["net"]]
        terms = [v.terminals[uid] for uid in bank["pad_ids"]]
        nodes, w = _weights(terms, bank["area_mm2"], key)
        weights[key] = (nodes + off, w)
        banks[key] = dict(bank, cell_count=len(w))
    side = replace(
        side, total=total, weights=MappingProxyType(weights), evidence=MappingProxyType(banks)
    )
    # A uniform starting temperature avoids sampling a shifted/removed cell.
    rise = np.full(total, parent["solution"].mean())
    info = dict(
        gap_factor=gap_factor,
        depth_factor=depth_factor,
        gap_sections=g.gap_sections,
        gap_depths_mm=g.gap_depths_mm,
        prisms=sum(s.triangles for s in solids),
        metal_nodes=n,
        wall_nodes=sum(s.n - s.foil_nodes for s in solids),
        barrels=sum(len(s.walls) for s in solids),
        gap_nodes=total - n,
        gap_spacing_mm=g.step,
        centers_mm=centers,
        half_width_mm=RADIUS_MM,
        local_prisms=sum(s.local_count for s in solids),
        max_local_edge_mm=max(s.local_max_mm for s in solids),
        factor=factor,
        fixed_W=float(fixed.sum()),
        plating_um=m["plating_um"],
    )
    for v in solids:
        # Release assembly-only storage before factoring the two boards.
        del v.L, v.surfaces

    def system(net, T):
        vol, offset, bc = powered[net]
        take = slice(offset, offset + vol.n)
        matrix, apply = vol.dc(T[take])

        def finish(voltage, boundary, watts):
            return apply(voltage, boundary, watts[take])

        return matrix, bc, finish

    def report(row, peak, u, w):
        layer_z = np.array(list(model["z"].values())) * 1000
        if peak < n:
            i = int(np.searchsorted(offsets, peak, side="right") - 1)
            v = solids[i]
            j = peak - offsets[i]
            x, y, z = v.xyz[j]
            material = "wall" if j >= v.foil_nodes else "foil"
            layer = v.layers[np.argmin(abs(layer_z - z))]
        else:
            plane, cell = divmod(peak - n, len(cells))
            x, y = g.point(int(cells[cell]))
            depth, z_m = g.z_planes[plane]
            a, b = list(model["z"])[depth : depth + 2]
            z = z_m * 1000
            material, layer = "dielectric", a + "/" + b
        bins = defaultdict(float)
        wall_peaks = []
        for v, offset in zip(solids, offsets, strict=True):
            if v.n > v.foil_nodes:
                wall_peaks.append(float(u[offset + v.foil_nodes : offset + v.n].max()))
            if v.net is None:
                continue
            q = w[offset : offset + v.n] - fixed[offset : offset + v.n]
            ids, inv = np.unique(
                np.floor(v.xyz[:, :2] / 5).astype(int), axis=0, return_inverse=True
            )
            for (ix, iy), p in zip(ids, np.bincount(inv.ravel(), weights=q)):
                bins[f"{ix},{iy}"] += float(p)
        row.update(
            mesh=info,
            peak_mm=[float(x), float(y)],
            peak_z_mm=float(z),
            peak_layer=layer,
            peak_material=material,
            copper_bins_W=dict(bins),
            peak_wall_interior_rise_K=max(wall_peaks, default=None),
            hotspot_in_window=any(max(abs(x - cx), abs(y - cy)) <= RADIUS_MM for cx, cy in centers),
        )

    return dict(
        system=system,
        report=report,
        mask=np.ones(total, bool),
        side=side,
        ambient=parent["ambient"],
        currents=parent["currents"],
        fixed=fixed,
        limit=parent["limit"],
        rise=rise,
        A=A,
        cooling=cooling,
    )
