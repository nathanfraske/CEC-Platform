#!/usr/bin/env python3
"""Synthesize manufacturable transmission lines and inspect their return copper in native KiCad."""

import argparse
import csv
from dataclasses import dataclass, replace
from functools import lru_cache
from hashlib import sha256
import json
import math
from pathlib import Path
import re

import numpy as np
from scipy.sparse import coo_matrix
from scipy.sparse.linalg import spsolve


EPS0 = 8.8541878128e-12
C0 = 299792458.0


@dataclass(frozen=True)
class Section:
    """Dielectric tuples run from the signal outward. An empty upper stack means open air."""

    below: tuple
    above: tuple
    copper_mm: float
    base_minus_top_mm: float = 0.0
    mask_base_mm: float = 0.0
    mask_top_mm: float = 0.0
    mask_er: float = 1.0

    @classmethod
    def from_json(cls, val):
        data = dict(val)
        for face in ("below", "above"):
            data[face] = tuple(tuple(map(float, p)) for p in data.get(face, ()))
        out = cls(**data)
        values = (out.copper_mm, out.base_minus_top_mm, out.mask_base_mm, out.mask_top_mm)
        if (
            not out.below
            or any(v < 0 or not math.isfinite(v) for v in values)
            or not math.isfinite(out.mask_er)
            or out.mask_er < 1
            or any(h <= 0 or er < 1 or not np.isfinite([h, er]).all() for h, er in out.below + out.above)
        ):
            raise ValueError("Invalid stack dimensions or permittivity")
        if out.above and (out.mask_base_mm or out.mask_top_mm):
            raise ValueError("A buried section cannot have an exterior solder mask")
        return out


def grid(lo, hi, max_step):
    return np.linspace(lo, hi, max(1, math.ceil((hi - lo) / max_step)) + 1)


def piecewise_grid(points, step):
    points = np.unique(np.round(points, 11))
    return np.concatenate([grid(a, b, step)[:-1] for a, b in zip(points, points[1:])] + [points[-1:]])


def stretch(start, stop, first_step):
    """Only stretch the remote open region. Conductors and dielectric interfaces stay aligned."""
    result = [start]
    h = first_step
    while result[-1] + h < stop:
        result.append(result[-1] + h)
        h *= 1.16
    if stop > result[-1]:
        result.append(stop)
    return np.array(result)


def mesh_terms(x, y):
    """Assemble the triangular cell terms shared by the electrostatic solvers."""
    yy = np.broadcast_to(y[:, None], x.shape)
    ids = np.arange(x.size).reshape(x.shape)
    lower_left, lower_right, upper_left, upper_right = (
        ids[:-1, :-1], ids[:-1, 1:], ids[1:, :-1], ids[1:, 1:],
    )
    triangles = np.concatenate((
        np.stack((lower_left, lower_right, upper_right), axis=-1).reshape(-1, 3),
        np.stack((lower_left, upper_right, upper_left), axis=-1).reshape(-1, 3),
    ))
    tx, ty = x.ravel()[triangles], yy.ravel()[triangles]
    twice_area = (tx[:, 1] - tx[:, 0]) * (ty[:, 2] - ty[:, 0]) - (tx[:, 2] - tx[:, 0]) * (
        ty[:, 1] - ty[:, 0]
    )
    if (twice_area <= 0).any():
        raise ValueError("The cross-section produced a degenerate mesh")
    bx = np.roll(ty, -1, axis=1) - np.roll(ty, -2, axis=1)
    by = np.roll(tx, -2, axis=1) - np.roll(tx, -1, axis=1)
    local = (bx[:, :, None] * bx[:, None, :] + by[:, :, None] * by[:, None, :]) / (
        2 * twice_area[:, None, None]
    )
    rows = np.broadcast_to(triangles[:, :, None], local.shape).ravel()
    cols = np.broadcast_to(triangles[:, None, :], local.shape).ravel()
    return triangles, local, rows, cols, np.mean(tx, axis=1), np.mean(ty, axis=1)


@lru_cache(maxsize=1024)
def field(section, width, gap=None, step=0.008, extent=10.0):
    """Return (impedance in ohms, ps/mm) for a symmetric differential pair or one isolated trace."""
    if (
        not all(math.isfinite(x) for x in (width, step, extent))
        or width <= section.base_minus_top_mm
        or step <= 0
        or extent < 4
        or (gap is not None and (not math.isfinite(gap) or gap <= 0))
    ):
        raise ValueError("Invalid conductor geometry, mesh step or field-box extent")
    h = sum(v for v, _ in section.below)
    upper = sum(v for v, _ in section.above)
    scale = max(h, upper)
    t = section.copper_mm
    # Single-ended solves half of the conductor with a magnetic symmetry wall.
    # An odd-mode pair has an electric symmetry wall and one whole conductor at +1 V.
    left = 0.0 if gap is None else gap / 2
    right = width / 2 if gap is None else left + width
    xp = piecewise_grid([0.0, left, right, right + 1.5 * scale], step)
    xp = np.r_[xp, stretch(xp[-1], right + extent * scale, step)[1:]]
    below_faces = h - np.cumsum([v for v, _ in section.below])
    upper_faces = h + t + np.cumsum([v for v, _ in section.above])
    ys = [0.0, h, h + t, *below_faces, *upper_faces]
    if not section.above:
        ys += [
            h + section.mask_base_mm,
            h + t + section.mask_top_mm,
            h + t + max(section.mask_base_mm, section.mask_top_mm) + 1.5 * scale,
        ]
    y = piecewise_grid(ys, step)
    if not section.above:
        y = np.r_[y, stretch(y[-1], y[-1] + (extent - 1.5) * scale, step)[1:]]
    # Warp the horizontal grid to the physical etched trapezoid. Every sidewall
    # is mesh-conforming at every resolution, including the narrowest escape neck.
    etch = section.base_minus_top_mm / 2
    anchors = np.unique([0.0, left, right, xp[-1]])
    destination = [
        x + (etch if gap is not None and x == left else -etch if x == right else 0.0) for x in anchors
    ]
    shift = np.interp(xp, anchors, destination) - xp
    taper = np.clip((y - h) / t, 0, 1) if t else np.zeros(len(y))
    x = xp[None, :] + taper[:, None] * shift[None, :]
    triangles, local, rows, cols, cx, cy = mesh_terms(x, y)
    er = np.ones(len(triangles))
    bottom = h
    for height, dk in section.below:
        er[(cy < bottom) & (cy >= bottom - height - 1e-12)] = dk
        bottom -= height
    if section.above:
        top = h
        for i, (height, dk) in enumerate(section.above):
            next_top = top + height + (t if i == 0 else 0.0)
            er[(cy >= top) & (cy < next_top + 1e-12)] = dk
            top = next_top
    else:
        # JLC quotes separate mask on laminate and over copper. The projection
        # above the trapezoid is the top-copper footprint; side fillets are unmodelled.
        top_left = left + (etch if gap is not None else 0.0)
        over = (cx >= top_left) & (cx <= right - etch)
        mask_top = np.where(over, h + t + section.mask_top_mm, h + section.mask_base_mm)
        er[(cy >= h) & (cy < mask_top)] = section.mask_er
    metal = ((xp >= left - 1e-10) & (xp <= right + 1e-10))[None, :] & (
        (y >= h - 1e-10) & (y <= h + t + 1e-10)
    )[:, None]
    fixed = metal.copy()
    fixed[0, :] = fixed[-1, :] = fixed[:, -1] = True
    if gap is not None:
        fixed[:, 0] = True
    free = np.flatnonzero(~fixed.ravel())
    v0 = metal.ravel().astype(float)

    def capacitance(permittivity):
        vals = (local * permittivity[:, None, None]).ravel()
        stiffness = coo_matrix((vals, (rows, cols)), shape=(x.size, x.size)).tocsr()
        v = v0.copy()
        v[free] = spsolve(stiffness[free][:, free], -(stiffness @ v0)[free])
        return EPS0 * float(v @ (stiffness @ v)) * (2.0 if gap is None else 1.0)

    vacuum = capacitance(np.ones_like(er))
    active_er = er[~np.all(metal.ravel()[triangles], axis=1)]
    loaded = vacuum * active_er[0] if np.ptp(active_er) < 1e-11 else capacitance(er)
    return (2.0 if gap is not None else 1.0) / (C0 * math.sqrt(vacuum * loaded)), math.sqrt(
        loaded / vacuum
    ) * 1e9 / C0


def synthesis(spec):
    design = spec["manufacturing"]
    pitch = design["width_grid_mm"]
    if pitch <= 0 or design["min_width_mm"] <= 0 or design["min_gap_mm"] <= 0:
        raise ValueError("Manufacturing dimensions must be positive")
    low = math.ceil(design["min_width_mm"] / pitch - 1e-10)
    high = math.floor(design["max_width_mm"] / pitch + 1e-10)
    if high < low:
        raise ValueError("No width on the declared manufacturing grid")
    coarse = design["mesh_mm"]
    fine = design["validation_mesh_mm"]
    if not 0 < fine < coarse:
        raise ValueError("Select two positive meshes, with a finer validation mesh")
    results = []
    for name, definition in spec["sections"].items():
        sec = Section.from_json(definition)
        for target in spec["targets"]:
            pair = target["mode"] == "differential"
            if not pair and target["mode"] != "single":
                raise ValueError("Unknown impedance mode")
            gaps = (
                [g for g in design["pair_gaps_mm"] if g >= design["min_gap_mm"] - 1e-10] if pair else [None]
            )
            if not gaps:
                raise ValueError("No differential gaps meet the manufacturing floor")
            target_z = target["ohms"]
            allowance = target["design_band_ohm"]
            if target_z <= 0 or allowance < 0:
                raise ValueError("Invalid impedance target")
            options = []
            for gap in gaps:
                i, j = low, high
                while i < j:
                    mid = (i + j) // 2
                    z, _ = field(sec, round(mid * pitch, 9), gap, coarse)
                    if z > target_z:
                        i = mid + 1
                    else:
                        j = mid

                # Re-bracket on the finer mesh to avoid inheriting a coarse-mesh bias.
                def result(index):
                    width = round(index * pitch, 9)
                    z, delay = field(sec, width, gap, fine)
                    return width, z, delay

                while i > low and result(i - 1)[1] <= target_z:
                    i -= 1
                while i < high and result(i)[1] > target_z:
                    i += 1
                picks = {max(low, i - 1), i}
                chosen = min((result(k) for k in picks), key=lambda k: abs(k[1] - target_z))
                width, z, delay = chosen
                occupied = 2 * width + gap if pair else width
                options.append(
                    (abs(z - target_z) > allowance, occupied, abs(z - target_z), width, gap, z, delay)
                )
            successes = [r for r in options if not r[0]]
            best = (
                min(successes, key=lambda r: (r[1], r[2]))
                if successes
                else min(options, key=lambda r: r[2])
            )
            outside, occupied, error, w, g, z, d = best
            rough, _ = field(sec, w, g, coarse)
            results.append(
                dict(
                    section=name,
                    signal_class=target["name"],
                    target_ohm=target_z,
                    design_band_ohm=allowance,
                    within_design_band=not outside,
                    width_mm=w,
                    edge_gap_mm=g,
                    occupied_mm=round(occupied, 6),
                    calculated_ohm=round(z, 4),
                    coarse_minus_fine_ohm=round(rough - z, 4),
                    ps_per_mm=round(d, 5),
                )
            )
    return results


def sensitivities(profile, selected):
    """Re-solve selected widths at a finer mesh and at specified physical process scenarios."""
    m = profile["manufacturing"]
    mesh = m["validation_mesh_mm"] / 2
    output = []
    for row in selected["rows"]:
        base = Section.from_json(profile["sections"][row["section"]])
        w, g = row["width_mm"], row["edge_gap_mm"]
        nominal, delay = field(base, w, g, mesh)
        box, _ = field(base, w, g, mesh, extent=16.0)
        values = {}
        for name, case in profile["process_scenarios"].items():
            height = case.get("dielectric_height_scale", 1.0)
            delta_er = case.get("dielectric_er_delta", 0.0)

            def transform(layers):
                return tuple((h * height, k + delta_er) for h, k in layers)

            t = case.get("internal_copper_mm" if base.above else "external_copper_mm", base.copper_mm)
            sec = replace(base, below=transform(base.below), above=transform(base.above), copper_mm=t)
            width = w + case.get("width_delta_mm", 0.0)
            gap = g + case.get("gap_delta_mm", 0.0) if g is not None else None
            if t < 0 or height <= 0 or any(e < 1.0 for _, e in sec.below + sec.above):
                raise ValueError("Invalid physical tolerance case")
            z, _ = field(sec, width, gap, mesh)
            values[name] = round(z, 4)
        output.append(
            dict(
                section=row["section"],
                signal_class=row["signal_class"],
                width_mm=w,
                edge_gap_mm=g,
                mesh_mm=mesh,
                refined_nominal_ohm=round(nominal, 4),
                ps_per_mm=round(delay, 6),
                finer_mesh_delta_ohm=round(nominal - row["calculated_ohm"], 4),
                larger_box_delta_ohm=round(box - nominal, 4),
                scenarios_ohm=values,
            )
        )
    return output


def native_line(item, pcb, chord_mm=0.001):
    from shapely.geometry import LineString

    pt = lambda p: (p.x / 1e6, p.y / 1e6)
    start, end = pt(item.GetStart()), pt(item.GetEnd())
    if not isinstance(item, pcb.PCB_ARC):
        return LineString([start, end])
    x, y = pt(item.GetCenter())
    r = item.GetRadius() / 1e6
    if r <= 0:
        raise ValueError("Invalid native arc")
    theta = item.GetAngle().AsRadians()
    angle = math.atan2(start[1] - y, start[0] - x)
    step = 2 * math.acos(max(-1.0, 1 - min(chord_mm / r, 1.0)))
    angles = angle + np.linspace(0, theta, max(1, math.ceil(abs(theta) / step)) + 1)
    points = np.column_stack((x + r * np.cos(angles), y + r * np.sin(angles)))
    points[0], points[-1] = start, end
    return LineString(points)


class FilledPlane:
    """Index native filled islands and their holes without buffering or refilling the design."""

    def __init__(self, board, layer, net, pcb):
        from shapely import STRtree, prepare
        from cec_filled_geometry import rings

        self.islands = []
        self.holes = []
        self.zone_count = 0
        self.hole_count = 0
        layer_id = board.GetLayerID(layer)
        self.native_zones = []
        self.layer_id = layer_id
        self.pcb = pcb

        for z in board.Zones():
            if z.GetIsRuleArea() or z.GetNetname() != net or not z.GetLayerSet().Contains(layer_id):
                continue
            if not z.IsFilled() or z.NeedRefill():
                raise ValueError(f"Refill {net} on {layer} before measuring native reference copper")
            # PCBNew fractures holes into bridge contours. Unfracture a private copy.
            poly = pcb.SHAPE_POLY_SET(z.GetFilledPolysList(layer_id))
            poly.Unfracture()
            self.zone_count += 1
            self.native_zones.append(z)
            for _, shell, voids in rings(z, layer, poly):
                prepare(shell)
                self.islands.append(shell)
                self.holes.append(STRtree(voids))
                self.hole_count += len(voids)
        self.tree = STRtree(self.islands)

    def missing(self, line):
        from shapely import union_all

        covered_intervals = []
        for i in self.tree.query(line, predicate="intersects"):
            shell = self.islands[i]
            covered = line if shell.covers(line) else line.intersection(shell)
            tree = self.holes[i]
            hits = tree.query(covered, predicate="intersects")
            if len(hits):
                covered = covered.difference(union_all(tree.geometries.take(hits)))
            for piece in line_parts(covered):
                if piece.length >= line.length - 1e-10:
                    return []
                a = line.project(piece.interpolate(0))
                b = line.project(piece.interpolate(piece.length))
                lo, hi = sorted((a, b))
                if line.is_ring and abs(hi - lo - piece.length) > 1e-6:
                    covered_intervals.extend(((0, lo), (hi, line.length)))
                else:
                    covered_intervals.append((lo, hi))
        # Splitting a shallow diagonal at a polygon produces roundoff in its
        # endpoints. Numeric stations avoid subtracting nearly coincident lines.
        gaps = []
        cursor = 0.0
        for a, b in sorted(covered_intervals):
            if a > cursor + 1e-9:
                gaps.append((cursor, a))
            cursor = max(cursor, b)
        if cursor < line.length - 1e-9:
            gaps.append((cursor, line.length))
        return gaps

    def verify(self, line, missing):
        """Cross-check each measured gap against PCBNew's original, fractured fill."""
        for a, b in missing:
            if b - a <= 0.005:
                continue
            p = line.interpolate((a + b) / 2)
            point = self.pcb.VECTOR2I(round(1e6 * p.x), round(1e6 * p.y))
            if any(z.HitTestFilledArea(self.layer_id, point) for z in self.native_zones):
                raise ValueError(f"KiCad disagrees with the projected plane void at {p}")


def common_intervals(left, right):
    return [(max(a, c), min(b, d)) for a, b in left for c, d in right if min(b, d) - max(a, c) > 1e-9]


def combined_intervals(intervals):
    merged = []
    for a, b in sorted(intervals):
        if merged and a <= merged[-1][1] + 1e-9:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    return merged


def rule_for(net, rules, targets):
    for regex, name, legs in rules:
        m = regex.fullmatch(net)
        if m is None:
            continue
        row = targets[name]
        if row["mode"] == "single":
            return name, row["ohms"], None
        leg = m.group("leg")
        if len(legs) != 2 or len(set(legs)) != 2 or leg not in legs:
            raise ValueError(f"Invalid matched differential leg on {net}")
        a, b = m.span("leg")
        return name, row["ohms"], net[:a] + legs[1 - legs.index(leg)] + net[b:]
    return None


def trace_rows(board, config, pcb):
    targets = {row["name"]: row for row in config["targets"]}
    rules = [
        (re.compile(r["pattern"]), r["target"], r.get("legs", ["P", "N"])) for r in config["net_rules"]
    ]
    records = []
    for t in board.GetTracks():
        if isinstance(t, pcb.PCB_VIA) or not t.GetLength():
            continue
        net = t.GetNetname()
        rule = rule_for(net, rules, targets)
        if rule:
            records.append(
                dict(
                    net=net,
                    layer=board.GetLayerName(t.GetLayer()),
                    width=t.GetWidth() / 1e6,
                    length=t.GetLength() / 1e6,
                    line=native_line(t, pcb),
                    uuid=t.m_Uuid.AsString(),
                    signal=rule[0],
                    target=rule[1],
                    mate=rule[2],
                )
            )
    return sorted(records, key=lambda r: (r["net"], r["layer"], r["uuid"]))


def tangent(line, along):
    d = min(0.0002, line.length / 3)
    a = line.interpolate(max(0, along - d)).coords[0]
    b = line.interpolate(min(line.length, along + d)).coords[0]
    dx, dy = b[0] - a[0], b[1] - a[1]
    scale = math.hypot(dx, dy)
    return (dx / scale, dy / scale) if scale else (0.0, 0.0)


def paired_section(trace, along, others, tree, distance_limit):
    """Distinguish locally parallel differential routing from crossings, fans and isolated legs."""
    width, line = trace["width"], trace["line"]
    if trace["mate"] is None:
        return "single", None
    if tree is None:
        return "isolated", None
    p = line.interpolate(along)
    other = others[tree.nearest(p)]
    mate = other["line"]
    station = mate.project(p)
    near = mate.interpolate(station)
    vx, vy = near.x - p.x, near.y - p.y
    apart = math.hypot(vx, vy)
    gap = apart - (width + other["width"]) / 2
    if gap > distance_limit:
        return "isolated", None
    u, v = tangent(line, along), tangent(mate, station)
    if (
        gap <= 0
        or abs(other["width"] - width) > 0.0001
        or abs(u[0] * v[0] + u[1] * v[1]) < 0.94
        or abs(vx * u[0] + vy * u[1]) > 0.35 * apart + 0.001
    ):
        return "transition", None
    return "coupled", gap


def local_field(section, width, mode, gap, step):
    if mode == "single":
        return field(section, width, None, step)[0]
    if mode == "isolated":
        return 2 * field(section, width, None, step)[0]
    # Geometric gap bins are close around tightly coupled traces and spread
    # in the weakly coupled tail. Linear interpolation uses solved endpoints.
    exponent = math.floor(math.log(gap / 0.1, 1.14))
    lo, hi = 0.1 * 1.14**exponent, 0.1 * 1.14 ** (exponent + 1)
    z0 = field(section, width, round(lo, 9), step)[0]
    z1 = field(section, width, round(hi, 9), step)[0]
    return z0 + (z1 - z0) * (gap - lo) / (hi - lo)


def line_parts(shape):
    if shape.is_empty:
        return
    if shape.geom_type == "LineString":
        yield shape
    elif hasattr(shape, "geoms"):
        for child in shape.geoms:
            yield from line_parts(child)


def board_stack(path):
    """Read the saved setup/stackup expression, preserving dielectric sublayers and their order."""
    import cec_copper_echo as sexpr

    heads = []
    tokens = []
    recording = False
    for m in sexpr._TOKEN.finditer(Path(path).read_text(encoding="utf-8")):
        token = m.group()
        if recording:
            tokens.append(token)
        if token == "(":
            heads.append(None)
        elif token == ")":
            ended = heads.pop()
            if recording and ended == "stackup":
                break
            if heads == ["kicad_pcb"] and ended == "setup" and not recording:
                return []
        elif heads and heads[-1] is None:
            heads[-1] = token
            if heads == ["kicad_pcb", "setup", "stackup"]:
                tokens = ["(", "stackup"]
                recording = True
    if not tokens:
        return []
    native = sexpr._parse(tokens)
    result = []

    def value(atom):
        return json.loads(atom) if atom.startswith('"') else atom

    for layer in native[1:]:
        if not isinstance(layer, list) or layer[0] != "layer":
            continue
        name = value(layer[1])
        kind = next(value(x[1]) for x in layer[2:] if isinstance(x, list) and x[0] == "type")
        sections = [{}]
        for item in layer[2:]:
            if not isinstance(item, list):
                continue
            if item[0] == "add_sublayer":
                sections.append({})
            elif item[0] in ("thickness", "epsilon_r", "loss_tangent"):
                sections[-1][item[0]] = float(item[1])
            elif item[0] == "material":
                sections[-1]["material"] = value(item[1])
        result.append(dict(layer=name, type=kind, sublayers=sections))
    return result


def crosscheck_stack(native, spec):
    """Compare adjacent physical face geometries. Permit turning a section upside down."""
    names = [r["layer"] for r in native]
    results = {}
    for name, mapping in spec["layers"].items():
        section = Section.from_json(spec["sections"][mapping["section"]])
        if not native:
            results[name] = "no explicit native stack"
            continue
        if name not in names or not set(mapping["references"]) <= set(names):
            results[name] = "layer missing from native stack"
            continue
        center = names.index(name)
        reference_indices = [names.index(ref) for ref in mapping["references"]]
        copper_indices = [i for i, row in enumerate(native) if row["type"] == "copper"]
        if center not in copper_indices or any(i not in copper_indices for i in reference_indices):
            results[name] = "signal or reference is not native copper"
            continue
        if section.above and not (
            len(reference_indices) == 2 and min(reference_indices) < center < max(reference_indices)
        ):
            results[name] = "stripline requires a native reference on each side"
            continue
        if not section.above and center not in (min(copper_indices), max(copper_indices)):
            results[name] = "surface section is not on an outer copper layer"
            continue
        thickness = native[center]["sublayers"][0].get("thickness")
        if thickness is None or abs(thickness - section.copper_mm) > 0.001:
            results[name] = "native copper thickness differs from field section"
            continue
        faces = []
        for other in reference_indices:
            direction = 1 if other > center else -1
            dielectric = []
            for j in range(center + direction, other, direction):
                r = native[j]
                if r["type"] == "copper":
                    dielectric.append((math.inf, math.inf))
                else:
                    parts = r["sublayers"] if direction > 0 else r["sublayers"][::-1]
                    dielectric.extend((s.get("thickness"), s.get("epsilon_r")) for s in parts)
            faces.append(dielectric)
        declared = [section.below] + ([section.above] if section.above else [])

        def close(a, b):
            return len(a) == len(b) and all(
                na is not None and nb is not None and abs(na - x) <= 0.001 and abs(nb - y) <= 0.025
                for (na, nb), (x, y) in zip(a, b)
            )

        if len(faces) != len(declared):
            results[name] = "reference count differs from field section"
        elif any(all(close(a, b) for a, b in zip(faces, order)) for order in (declared, declared[::-1])):
            results[name] = "matches copper and laminate"
        else:
            results[name] = "native copper/dielectric separation or Dk differs from field section"
    return results


def resolve_stack_layers(board, pcb, native, spec):
    """Bind setup copper and profile aliases to enabled KiCad layer IDs."""
    display = {}
    aliases = {}
    for lid in board.GetEnabledLayers().CuStack():
        label = board.GetLayerName(lid)
        display[pcb.LayerName(lid)] = label
        for key in (pcb.LayerName(lid), label):
            if aliases.setdefault(key, lid) != lid:
                raise ValueError(f"Ambiguous enabled copper layer {key}")

    def resolve(name):
        if name not in aliases:
            raise ValueError(f"Unknown enabled copper layer {name}")
        return board.GetLayerName(aliases[name])

    stack = [
        dict(row, layer=resolve(row["layer"])) if row["type"] == "copper" else row for row in native
    ]
    foils = [row["layer"] for row in stack if row["type"] == "copper"]
    if len(foils) != len(set(foils)):
        raise ValueError("Multiple native stack rows describe the same foil")
    layers = {}
    for signal, definition in spec["layers"].items():
        name = resolve(signal)
        refs = [resolve(ref) for ref in definition["references"]]
        if name in layers or name in refs or not refs or len(set(refs)) != len(refs):
            raise ValueError(f"Invalid signal or reference layers for {signal}")
        layers[name] = dict(definition, references=refs)
    return stack, dict(spec, layers=layers), display


def audit(path, spec, sample_mm=0.25, mesh_mm=0.009):
    import pcbnew as pcb
    from collections import defaultdict
    from shapely import STRtree

    if sample_mm <= 0 or mesh_mm <= 0:
        raise ValueError("Positive sample and mesh dimensions are required")
    board = pcb.LoadBoard(str(path))
    if board.GetCopperLayerCount() != spec["copper_layer_count"]:
        raise ValueError("The native layer count differs from the declared analysis stack")
    stack, spec, layer_names = resolve_stack_layers(board, pcb, board_stack(path), spec)
    records = trace_rows(board, spec, pcb)
    if not records:
        raise ValueError("No routed conductors match the net rules")
    sections = {name: Section.from_json(v) for name, v in spec["sections"].items()}
    native_check = crosscheck_stack(stack, spec)
    plane_layers = sorted({l for cfg in spec["layers"].values() for l in cfg["references"]})
    planes = {l: FilledPlane(board, l, spec["reference_net"], pcb) for l in plane_layers}
    groups = defaultdict(list)
    for r in records:
        groups[r["net"], r["layer"]].append(r)
    trees = {key: STRtree([r["line"] for r in rows]) for key, rows in groups.items()}
    results = []
    reference_events = []
    for (net, layer), traces in groups.items():
        mate, target = traces[0]["mate"], traces[0]["target"]
        cfg = spec["layers"].get(layer)
        acc = dict(
            net=net,
            layer=layer,
            signal_class=traces[0]["signal"],
            target_ohm=target,
            length_mm=sum(r["length"] for r in traces),
        )
        if cfg is None:
            results.append(dict(**acc, status="unmodelled-layer"))
            continue
        sec = sections[cfg["section"]]
        height = max(sum(h for h, _ in sec.below), sum(h for h, _ in sec.above))
        missing_by_layer = {l: 0.0 for l in cfg["references"]}
        modes = defaultdict(float)
        missing_all = missing_any = outside = assessed = 0.0
        low = high = None
        neighbours = groups.get((mate, layer), [])
        tree = trees.get((mate, layer))
        for trace in traces:
            length, line = trace["length"], trace["line"]
            if line.length <= 0:
                raise ValueError(f"Degenerate native track {trace['uuid']}")
            factor = length / line.length
            no_refs = None
            partial = []
            for ref in cfg["references"]:
                lost = planes[ref].missing(line)
                planes[ref].verify(line, lost)
                missing_by_layer[ref] += sum(b - a for a, b in lost) * factor
                partial.extend(lost)
                no_refs = lost if no_refs is None else common_intervals(no_refs, lost)
            missing_all += sum(b - a for a, b in no_refs) * factor
            partial = combined_intervals(partial)
            missing_any += sum(b - a for a, b in partial) * factor
            for first, last in no_refs:
                if last - first > 1e-6:
                    a, b = line.interpolate(first).coords[0], line.interpolate(last).coords[0]
                    reference_events.append(
                        dict(
                            net=net,
                            layer=layer,
                            uuid=trace["uuid"],
                            unreferenced_mm=round((last - first) * factor, 6),
                            start_mm=list(map(lambda x: round(x, 6), a)),
                            end_mm=list(map(lambda x: round(x, 6), b)),
                        )
                    )
            count = max(1, math.ceil(length / sample_mm)) if mate is not None else 1
            distance = length / count
            for j in range(count):
                mode, gap = paired_section(
                    trace, line.length * (j + 0.5) / count, neighbours, tree, 6 * height
                )
                modes[mode] += distance
                if mode == "transition" or native_check[layer] != "matches copper and laminate":
                    continue
                overlaps = common_intervals(
                    [(line.length * j / count, line.length * (j + 1) / count)], partial
                )
                backed = max(0.0, distance - sum(b - a for a, b in overlaps) * factor)
                if backed <= 1e-9:
                    continue
                z = local_field(sec, trace["width"], mode, gap, mesh_mm)
                assessed += backed
                low = z if low is None else min(low, z)
                high = z if high is None else max(high, z)
                if abs(z - target) > target * spec["route_tolerance_fraction"]:
                    outside += backed
        results.append(
            dict(
                **acc,
                status="measured",
                missing_each_ref_mm={k: round(v, 5) for k, v in missing_by_layer.items()},
                missing_all_refs_mm=round(missing_all, 5),
                missing_any_ref_mm=round(missing_any, 5),
                native_stack_check=native_check[layer],
                mode_length_mm={k: round(v, 5) for k, v in modes.items()},
                section_modelled_mm=round(assessed, 5),
                outside_model_band_mm=round(outside, 5),
                nominal_section_min_ohm=None if low is None else round(low, 3),
                nominal_section_max_ohm=None if high is None else round(high, 3),
            )
        )
    return dict(
        board_sha256=sha256(Path(path).read_bytes()).hexdigest(),
        stack=spec["name"],
        mesh_mm=mesh_mm,
        pair_sample_mm=sample_mm,
        arc_sagitta_limit_mm=0.001,
        reference_net=spec["reference_net"],
        tolerance_fraction=spec["route_tolerance_fraction"],
        native_stack_check=native_check,
        native_copper_names=layer_names,
        planes={l: dict(zones=p.zone_count, holes=p.hole_count) for l, p in planes.items()},
        segments=len(records),
        unique_nets=len({r["net"] for r in records}),
        channels=results,
        gaps_missing_all_references=sorted(reference_events, key=lambda v: -v["unreferenced_mm"]),
    )


def tuning_plan(rows):
    """Least additive nominal delay at every pin satisfying all distinct-member package extrema."""
    from collections import defaultdict

    groups = defaultdict(list)
    for r in rows:
        groups[r["group"]].append(r)
    if not groups:
        raise ValueError("No delay groups")
    out = []
    for group, members in sorted(groups.items()):
        members = sorted(members, key=lambda r: r["member"])
        names = [r["member"] for r in members]
        if len(names) < 2 or len(set(names)) != len(names):
            raise ValueError(f"{group} needs distinct members")

        def col(name):
            v = np.array([float(r[name]) for r in members])
            if not np.isfinite(v).all():
                raise ValueError(f"Non-finite {name} in {group}")
            return v

        package_lo, package_hi = col("package_min_ps"), col("package_max_ps")
        external_lo, external_hi = col("external_min_ps"), col("external_max_ps")
        slope, limits = col("tuning_ps_per_mm"), col("tolerance_ps")
        if (
            (slope <= 0).any()
            or (limits < 0).any()
            or np.ptp(limits)
            or (package_hi < package_lo).any()
            or (external_hi < external_lo).any()
        ):
            raise ValueError(f"Invalid delay extremum, tuning rate or tolerance in {group}")
        fixed = col("board_ps")
        low = fixed + package_lo + external_lo
        high = fixed + package_hi + external_hi
        center = (low + high) / 2
        half = (high - low) / 2
        # Between distinct channels, the spread can reach |ca-cb|+ra+rb.
        pair_budget = limits[0] - half[:, None] - half[None, :]
        np.fill_diagonal(pair_budget, 0.0)

        def worst(c):
            worsts = np.abs(c[:, None] - c[None, :]) + half[:, None] + half[None, :]
            np.fill_diagonal(worsts, -np.inf)
            return float(np.max(worsts))

        record = dict(
            group=group, tolerance_ps=limits[0], initial_independent_skew_ps=round(worst(center), 5)
        )
        if np.min(pair_budget) < -1e-9:
            out.append(dict(**record, status="uncertainty-exceeds-budget", members=names))
            continue
        corrected = center.copy()
        # Difference constraints are monotone. Propagate all pair bounds until
        # no member needs additional delay. Every component is then the minimum
        # allowed by the original routes, so all nonnegative length costs are minimized.
        for _ in range(len(names)):
            proposal = np.maximum(corrected, np.max(corrected[:, None] - pair_budget, axis=0))
            if np.max(proposal - corrected) < 1e-9:
                break
            corrected = proposal
        bound = worst(corrected)
        if bound > limits[0] + 1e-7:
            raise ValueError("Delay constraint solution did not converge")
        out.append(
            dict(
                **record,
                status="within" if np.max(corrected - center) < 1e-8 else "add-length",
                planned_independent_skew_ps=round(bound, 5),
                members=[
                    dict(
                        member=name,
                        additional_delay_ps=round(delta, 6),
                        additional_mm=round(delta / rate, 6),
                    )
                    for name, delta, rate in zip(names, corrected - center, slope)
                ],
            )
        )
    return out


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    cap = sub.add_parser("return-cap", help="synthesize a constant-pitch differential 180-degree return with tangent stems")
    cap.add_argument("--center-mm", type=float, nargs=2, default=(0.0, 0.0))
    cap.add_argument("--heading-deg", type=float, default=0.0)
    cap.add_argument("--center-radius-mm", type=float, required=True)
    cap.add_argument("--stem-mm", type=float, required=True)
    cap.add_argument("--width-mm", type=float, required=True)
    cap.add_argument("--edge-gap-mm", type=float, required=True)
    cap.add_argument("--min-inner-radius-mm", type=float, required=True)
    cap.add_argument("--min-return-gap-mm", type=float, required=True)
    cap.add_argument("--output", type=Path, required=True)
    fold = sub.add_parser("fold", help="synthesize a localized tangent circular phase-compensation window")
    fold.add_argument("--added-mm", type=float, required=True)
    fold.add_argument("--span-mm", type=float, nargs="+", required=True)
    fold.add_argument("--width-mm", type=float, required=True)
    fold.add_argument("--min-edge-gap-mm", type=float, required=True)
    fold.add_argument("--min-radius-mm", type=float, required=True)
    fold.add_argument("--max-amplitude-mm", type=float, required=True)
    fold.add_argument("--max-periods", type=int, default=8)
    fold.add_argument("--output", type=Path, required=True)
    solve = sub.add_parser(
        "synthesize", help="select stock width/gap combinations using an electrostatic solve"
    )
    solve.add_argument("profile", type=Path)
    solve.add_argument("--output", type=Path, required=True)
    sweep = sub.add_parser(
        "sensitivity", help="test selected widths against explicit material and process variations"
    )
    sweep.add_argument("profile", type=Path)
    sweep.add_argument("sections", type=Path, help="output of synthesize for this same profile")
    sweep.add_argument("--output", type=Path, required=True)
    review = sub.add_parser("audit", help="measure routed channel sections and actual filled return copper")
    review.add_argument("board", type=Path)
    review.add_argument("profile", type=Path)
    review.add_argument("--sample-mm", type=float, default=0.25)
    review.add_argument("--mesh-mm", type=float, default=0.009)
    review.add_argument("--output", type=Path, required=True)
    geometry = sub.add_parser(
        "geometry", help="measure native P/N loop area, spacing, folds and return transitions"
    )
    geometry.add_argument("board", type=Path)
    geometry.add_argument("profile", type=Path)
    geometry.add_argument("sections", type=Path, help="synthesize output for this profile")
    geometry.add_argument("--net-regex", default=".*")
    geometry.add_argument("--sample-mm", type=float, default=0.08)
    geometry.add_argument("--pitch-factor", type=float, default=1.5)
    geometry.add_argument("--min-fold-gap-mm", type=float, default=0.30)
    geometry.add_argument("--fold-skip-mm", type=float, default=0.60)
    geometry.add_argument("--output", type=Path, required=True)
    tuning = sub.add_parser(
        "tune", help="calculate minimum per-member added length with package delay intervals"
    )
    tuning.add_argument("flights", type=Path)
    tuning.add_argument("--output", type=Path, required=True)
    extraction = sub.add_parser("stack", help="extract the native KiCad copper, dielectric and mask stack")
    extraction.add_argument("board", type=Path)
    extraction.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.action == "return-cap":
        from cec_hf_pair_geometry import coupled_return_cap

        try:
            result = coupled_return_cap(args.center_mm, args.heading_deg, args.center_radius_mm,
                                        args.stem_mm, args.width_mm, args.edge_gap_mm,
                                        args.min_inner_radius_mm, args.min_return_gap_mm)
        except ValueError as error:
            parser.error(str(error))
        args.output.write_text(json.dumps(result, indent=2, allow_nan=False) + "\n")
        return
    if args.action == "fold":
        from cec_hf_pair_geometry import fold_choices

        choices = fold_choices(
            args.span_mm,
            args.added_mm,
            args.width_mm,
            args.min_edge_gap_mm,
            args.max_amplitude_mm,
            args.min_radius_mm,
            args.max_periods,
        )
        result = dict(
            added_mm=args.added_mm,
            feasible=bool(choices),
            candidate_count=len(choices),
            widths_mm=dict(trace=args.width_mm, min_opposing_limb_gap=args.min_edge_gap_mm),
            best=choices[0] if choices else None,
        )
        args.output.write_text(json.dumps(result, indent=2, allow_nan=False) + "\n")
        return
    if args.action == "stack":
        rows = board_stack(args.board)
        if not rows:
            parser.error("The board does not contain an explicit native setup/stackup")
        result = dict(board_sha256=sha256(args.board.read_bytes()).hexdigest(), layers=rows)
        args.output.write_text(json.dumps(result, indent=2, allow_nan=False) + "\n")
        return
    if args.action == "tune":
        with args.flights.open(newline="") as source:
            result = dict(
                flights_sha256=sha256(args.flights.read_bytes()).hexdigest(),
                groups=tuning_plan(csv.DictReader(source)),
            )
        args.output.write_text(json.dumps(result, indent=2, allow_nan=False) + "\n")
        return
    spec = json.loads(args.profile.read_text())
    if args.action == "geometry":
        from cec_hf_pair_geometry import evaluate

        selected = json.loads(args.sections.read_text())
        if selected["profile_sha256"] != sha256(args.profile.read_bytes()).hexdigest():
            parser.error("Run synthesize again after changing the process assumptions")
        result = evaluate(
            args.board,
            spec,
            selected,
            args.sample_mm,
            args.pitch_factor,
            args.min_fold_gap_mm,
            args.fold_skip_mm,
            args.net_regex,
        )
    elif args.action == "synthesize":
        result = dict(stack=spec["name"], rows=synthesis(spec))
    elif args.action == "sensitivity":
        selected = json.loads(args.sections.read_text())
        if selected["profile_sha256"] != sha256(args.profile.read_bytes()).hexdigest():
            parser.error("Run synthesize again after changing the process assumptions")
        result = dict(stack=spec["name"], rows=sensitivities(spec, selected))
    else:
        result = audit(args.board, spec, args.sample_mm, args.mesh_mm)
    result["profile_sha256"] = sha256(args.profile.read_bytes()).hexdigest()
    args.output.write_text(json.dumps(result, indent=2, allow_nan=False) + "\n")


if __name__ == "__main__":
    main()
