"""Generate tangent, constant-pitch line/arc records for a signal or an ordered group."""

import json
import math

import numpy as np

from .paths import native_path


def left(vector):
    return np.array([-vector[1], vector[0]])


def make_corner(spec):
    from cec_bus_corridors import shape_record

    points = np.asarray(spec["points_mm"], dtype=float)
    if points.shape != (3, 2) or not np.isfinite(points).all():
        raise ValueError("Supply three finite XY points along the direction of travel")
    nets = spec["nets"]
    if (
        not isinstance(nets, list)
        or not nets
        or not all(isinstance(n, str) and n for n in nets)
        or len(set(nets)) != len(nets)
    ):
        raise ValueError("Provide ordered, distinct net names")
    radius = float(spec["radius_mm"])
    width = float(spec["width_mm"])
    pitch = float(spec.get("pitch_mm", 0))
    minimum = float(spec.get("min_inner_radius_mm", 0))
    if (
        not all(math.isfinite(v) for v in (radius, width, pitch, minimum))
        or min(radius, width) <= 0
        or min(minimum, pitch) < 0
    ):
        raise ValueError(
            "Supply positive width and radius and nonnegative finite pitch and minimum radius"
        )
    if len(nets) > 1 and pitch <= width:
        raise ValueError("The specified pitch must leave a positive edge gap")
    a, corner, z = points
    before, after = corner - a, z - corner
    l1, l2 = np.linalg.norm(before), np.linalg.norm(after)
    if min(l1, l2) == 0:
        raise ValueError("Consecutive route points must be distinct")
    u, v = before / l1, after / l2
    theta = math.atan2(float(left(u) @ v), float(u @ v))
    if abs(math.sin(theta)) < 1e-12:
        raise ValueError("Use a straight for aligned points or hf_return_cap for a reversal")
    sign = math.copysign(1, theta)
    trim = radius * math.tan(abs(theta) / 2)
    if trim > min(l1, l2) + 1e-12:
        raise ValueError("Adjoining straight is too short for the requested tangent trim")
    start, end = corner - trim * u, corner + trim * v
    center = start + sign * radius * left(u)
    half = theta / 2
    lanes = []
    for index, net in enumerate(nets):
        offset = (index - (len(nets) - 1) / 2) * pitch
        lane_radius = radius - sign * offset
        if lane_radius < minimum or lane_radius <= width / 2:
            raise ValueError(f"Inside radius or copper edge cannot fit on {net}")
        first = start + offset * left(u)
        last = end + offset * left(v)
        radial = first - center
        mid = center + math.cos(half) * radial + math.sin(half) * left(radial)
        records = []
        for kind, coords in (
            ("line", [a + offset * left(u), first]),
            ("arc", [first, mid, last]),
            ("line", [last, z + offset * left(v)]),
        ):
            rec = shape_record(spec["layer"], round(width * 1e6), kind, coords)
            xy = rec["points"]
            if kind == "arc":
                (ax, ay), (mx, my), (bx, by) = xy
                if (mx - ax) * (by - ay) == (my - ay) * (bx - ax):
                    raise ValueError(f"Arc on {net} collapses on the native nanometre grid")
            elif xy[0] == xy[1]:
                continue
            records.append(rec)
        lanes.append(
            dict(
                net=net,
                offset_left_mm=offset,
                radius_mm=lane_radius,
                length_mm=float(l1 + l2 - 2 * trim + lane_radius * abs(theta)),
                records=records,
            )
        )
    return dict(
        name=spec["name"],
        turn_deg=math.degrees(theta),
        trim_mm=trim,
        center_mm=center.tolist(),
        edge_gap_mm=pitch - width if len(nets) > 1 else None,
        lanes=lanes,
    )


def plan(workspace, args, out):
    spec = json.loads(native_path(args["profile"], workspace).read_text())
    if not isinstance(spec.get("corners"), list) or not spec["corners"]:
        raise ValueError("Supply at least one named corner in the corners array")
    corners = [make_corner(s) for s in spec["corners"]]
    report = dict(unit="nanometre", corners=corners)
    (out / "corners.json").write_text(json.dumps(report, indent=2) + "\n")
    return dict(corners=len(corners), conductors=sum(len(c["lanes"]) for c in corners))
