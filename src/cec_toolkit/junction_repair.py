"""Replace crowded native branch departures with clearance-checked tangent routes."""

from collections import Counter
from dataclasses import dataclass
from itertools import product
import json
import math
import re
import shutil

from shapely import union_all
from shapely.geometry import LineString, Point, box

from .junctions import measure, planar_nodes
from .paths import native_path, project_files, sha
from .receiving import examine


def add(a, b):
    return a[0] + b[0], a[1] + b[1]


def sub(a, b):
    return a[0] - b[0], a[1] - b[1]


def scale(a, factor):
    return a[0] * factor, a[1] * factor


def dot(a, b):
    return a[0] * b[0] + a[1] * b[1]


def unit(a):
    return scale(a, 1 / math.hypot(*a))


def heading(a):
    return math.atan2(a[1], a[0])


def ray(angle):
    return math.cos(angle), math.sin(angle)


def xy(position):
    return position.x / 1e6, position.y / 1e6


def uid(item):
    return item.m_Uuid.AsString()


@dataclass(frozen=True)
class Piece:
    start: tuple
    end: tuple
    mid: tuple | None
    length: float
    samples: tuple


def straight(a, b):
    return Piece(a, b, None, math.dist(a, b), (a, b))


def tangent_arc(a, b, direction, min_radius):
    chord = sub(b, a)
    left = -direction[1], direction[0]
    offset = dot(chord, left)
    if abs(offset) < 1e-8:
        return straight(a, b) if dot(chord, direction) > 1e-6 else None
    radius = dot(chord, chord) / (2 * offset)
    if abs(radius) < min_radius:
        return None
    center = add(a, scale(left, radius))
    start = heading(sub(a, center))
    end = heading(sub(b, center))
    sweep = (end - start) % math.tau if radius > 0 else -((start - end) % math.tau)
    if abs(sweep) > math.pi / 2 + 1e-7:
        return None
    # Limit chord error for the collision screen to roughly 1 um.
    subdivisions = max(2, math.ceil(abs(sweep) * math.sqrt(abs(radius) / 0.008)))
    samples = tuple(
        add(center, scale(ray(start + sweep * t / subdivisions), abs(radius)))
        for t in range(1, subdivisions)
    )
    mid = add(center, scale(ray(start + sweep / 2), abs(radius)))
    return Piece(a, b, mid, abs(radius * sweep), (a, *samples, b))


def biarc(a, b, incoming, outgoing, radius):
    """Construct a same-tangent pair, with straight portions where appropriate."""
    chord = sub(b, a)
    if dot(chord, incoming) <= 0 or dot(chord, outgoing) <= 0:
        return ()
    q = 2 * (1 - dot(incoming, outgoing))
    s = dot(chord, add(incoming, outgoing))
    if q < 1e-9:
        if s <= 1e-9:
            return ()
        d = dot(chord, chord) / (2 * s)
    else:
        d = dot(chord, chord) / (math.sqrt(s * s + q * dot(chord, chord)) + s)
    join = scale(add(add(a, b), scale(sub(incoming, outgoing), d)), 0.5)
    first = tangent_arc(a, join, incoming, radius)
    second = tangent_arc(b, join, scale(outgoing, -1), radius)
    if first is None or second is None:
        return ()
    return first, Piece(join, b, second.mid, second.length, second.samples[::-1])


def included_angles(angles):
    ordered = sorted(a % math.tau for a in angles)
    return [math.degrees((b - a) % math.tau) for a, b in zip(ordered, ordered[1:] + ordered[:1])]


@dataclass
class Arm:
    original: list
    anchor: tuple
    tangent: tuple
    width: float
    length: float
    continuation: Piece | None = None


def copper_shape(item, layer, k):
    from cec_assembly_envelope import polygon_from_native

    polygon = k.SHAPE_POLY_SET()
    item.TransformShapeToPolygon(polygon, layer, 0, 1000, k.ERROR_OUTSIDE)
    return polygon_from_native(polygon)


def bounds(item):
    b = item.GetBoundingBox()
    return box(b.GetLeft() / 1e6, b.GetTop() / 1e6, b.GetRight() / 1e6, b.GetBottom() / 1e6)


def read_arm(k, graph, key, track, first_endpoint, reach, pad_landings):
    """Walk one arm to a preserved contact, width transition or local trim point."""
    net, layer, x, y = key
    at = k.VECTOR2I(x, y)
    width = track.GetWidth() / 1e6
    moved = []
    length = 0.0
    end = first_endpoint
    retained_tangent = None
    while True:
        old_length = (
            math.dist(xy(at), xy(end))
            if not isinstance(track, k.PCB_ARC)
            else track.GetLength() / 1e6
        )
        if length + old_length > reach:
            if isinstance(track, k.PCB_ARC) or reach - length < width:
                # The next section stays put. Match its departure, even where
                # the old arm had a sharp bend at the trim point.
                if retained_tangent is None:
                    return None
                return Arm(moved, xy(at), retained_tangent, width, length)
            direction = unit(sub(xy(end), xy(at)))
            anchor = add(xy(at), scale(direction, reach - length))
            return Arm([*moved, track], anchor, direction, width, reach, straight(anchor, xy(end)))
        if track in moved or old_length < 1e-7:
            return None
        moved.append(track)
        length += old_length
        endpoint = net, layer, end.x, end.y
        edges = graph.get(endpoint, [])
        other = [(obj, dx, dy) for obj, dx, dy in edges if uid(obj) != uid(track)]
        incoming = next(((dx, dy) for obj, dx, dy in edges if uid(obj) == uid(track)), None)
        if incoming is None or incoming == (0, 0):
            return None
        arrival = unit(scale(incoming, -1))
        if endpoint in pad_landings or len(other) != 1:
            return Arm(moved, xy(end), arrival, width, length)
        following, dx, dy = other[0]
        if not (dx or dy):
            return None
        retained_tangent = unit((dx, dy))
        if (
            following.GetWidth() != track.GetWidth()
            or following.IsLocked()
            or following.GetParentGroup()
            or following.HasSolderMask()
        ):
            return Arm(moved, xy(end), retained_tangent, width, length)
        at = end
        track = following
        end = track.GetEnd() if track.GetStart() == at else track.GetStart()


def fit_arm(root, angle, arm, radius, spacing, guard, envelope):
    direction = ray(angle)
    for stem in (1.5, 1.0, 0.7):
        start = add(root, scale(direction, spacing * stem))
        turns = biarc(start, arm.anchor, direction, arm.tangent, radius)
        if not turns:
            continue
        pieces = (straight(root, start), *turns)
        centerline = LineString([p for item in pieces for p in item.samples[:-1]] + [arm.anchor])
        if (
            not centerline.is_simple
            or guard.intersects(centerline)
            or not envelope.covers(centerline)
        ):
            continue
        yield pieces, centerline, sum(item.length for item in pieces) - arm.length


def fit_fork(origin, arms, opening, radius, shift, envelope, guards, limit):
    """Explore branch locations and radial headings, retaining each arm's approach."""
    n = len(arms)
    spacing = max(arm.width for arm in arms)
    offsets = [(0.0, 0.0)]
    for distance in (0.3 * shift, 0.6 * shift, shift):
        offsets.extend(scale(ray(i * math.tau / 16), distance) for i in range(16))
        offsets.extend(scale(unit(sub(arm.anchor, origin)), distance) for arm in arms)
        offsets.extend(
            scale(arm.tangent, direction * distance) for arm in arms for direction in (-1, 1)
        )
    best = None
    for offset in dict.fromkeys(offsets):
        root = add(origin, offset)
        aim = [heading(sub(arm.anchor, root)) % math.tau for arm in arms]
        order = sorted(range(n), key=aim.__getitem__)
        pitches = (
            (math.tau / n,)
            if n != 2
            else tuple(math.radians(a) for a in sorted({opening, max(120, opening), 180}))
        )
        orders = (order,) if n != 2 else (order, order[::-1])
        for directions in (
            directions
            for rotation in orders
            for directions in fork_headings(aim, arms, rotation, pitches)
        ):
            # Allow an arm to leave along a natural straight when this still opens the fork.
            for variant in (
                directions,
                *(directions[:i] + [aim[i]] + directions[i + 1 :] for i in range(n)),
            ):
                angles = included_angles(variant)
                if min(angles) < opening - 1e-8:
                    continue
                choices = [
                    [
                        result
                        for result in fit_arm(
                            root,
                            angle,
                            arm,
                            max(radius, arm.width / 2),
                            spacing,
                            guards[index],
                            envelope,
                        )
                        if abs(result[2]) <= limit + 1e-8
                    ]
                    for index, (angle, arm) in enumerate(zip(variant, arms))
                ]
                if not all(choices):
                    continue
                # Copper must separate after the common root, with no downstream bridges.
                shared = Point(root).buffer(spacing * 1.4)
                for combination in product(*choices):
                    ribbons = [
                        line.buffer(arm.width / 2).difference(shared)
                        for arm, (_, line, _) in zip(arms, combination)
                    ]
                    if any(a.intersects(b) for i, a in enumerate(ribbons) for b in ribbons[:i]):
                        continue
                    deltas = [fit[2] for fit in combination]
                    cost = sum(abs(d) + 0.4 * d for d in deltas) - spacing * min(angles) / 120
                    if best is None or cost < best[0]:
                        best = cost, root, angles, combination
    return best


def fork_headings(aim, arms, order, pitches):
    for pitch in pitches:
        spread = [aim[i] - pos * pitch for pos, i in enumerate(order)]
        center = math.atan2(sum(math.sin(a) for a in spread), sum(math.cos(a) for a in spread))
        # Sweep about the natural alignment and repeat at the preserved launch headings.
        phases = [center + math.radians(a) for a in (0, -10, 10, -20, 20, -30, 30)]
        for pos, index in enumerate(order):
            phases.extend(
                (aim[index] - pos * pitch, heading(scale(arms[index].tangent, -1)) - pos * pitch)
            )
        for phase in phases:
            directions = [0.0] * len(arms)
            for pos, index in enumerate(order):
                directions[index] = phase + pos * pitch
            yield directions


def local_clearance(k, board, layer, net, scope, retired, widths, options):
    """Read actual pads, tracks, bores and rule areas on the selected foil."""
    from cec_assembly_envelope import polygon_from_native

    obstacles = []
    contacts = {}
    bores = []
    for item in [*board.GetPads(), *board.GetTracks(), *board.GetDrawings()]:
        if not item.IsOnLayer(layer) or uid(item) in retired or not bounds(item).intersects(scope):
            continue
        copper = copper_shape(item, layer, k)
        same = hasattr(item, "GetNetCode") and item.GetNetCode() == net
        if same:
            contacts[uid(item)] = copper
        else:
            obstacles.append(copper)
            if isinstance(item, k.PCB_VIA):
                radius = item.GetDrillValue() / 2e6 + options["via_bore_clearance_mm"]
                bores.append(Point(xy(item.GetPosition())).buffer(radius))
            if isinstance(item, k.PAD) and item.GetDrillSize().x:
                drill = item.GetDrillSize()
                radius = max(drill.x, drill.y) / 2e6 + options["pth_bore_clearance_mm"]
                bores.append(Point(xy(item.GetPosition())).buffer(radius))
    for zone in board.Zones():
        if not zone.IsOnLayer(layer) or not bounds(zone).intersects(scope):
            continue
        if zone.GetIsRuleArea():
            if zone.GetDoNotAllowTracks():
                obstacles.append(polygon_from_native(zone.Outline()))
        elif zone.GetNetCode() == net and zone.IsFilled() and zone.HasFilledPolysForLayer(layer):
            from cec_filled_geometry import polygons

            if zone.NeedRefill():
                raise ValueError("stale_junction_pour:" + uid(zone))
            contacts[uid(zone)] = union_all([
                shape for _, shape in polygons(
                    zone, board.GetLayerName(layer), zone.GetFilledPolysList(layer), region=scope
                )
            ])
    base = union_all(obstacles).buffer(options["clearance_mm"])
    obstacles = base.union(union_all(bores))
    return [obstacles.buffer(width / 2 + 0.003) for width in widths], contacts


def rebuild_site(k, board, key, arms, origin, movable, outline, options):
    net, layer = key[:2]
    retired = {uid(item): item for arm in arms for item in arm.original}
    fixed = [arm.continuation for arm in arms if arm.continuation]
    measure_points = [origin, *(arm.anchor for arm in arms), *(p.end for p in fixed)]
    scope = LineString(measure_points).envelope.buffer(options["max_shift_mm"] + 1)
    widths = [arm.width for arm in arms]
    guards, contacts = local_clearance(k, board, layer, net, scope, retired, widths, options)
    before = union_all([copper_shape(item, layer, k) for item in retired.values()])
    selected = fit_fork(
        origin,
        arms,
        options["minimum_opening_deg"],
        options["min_radius_mm"],
        options["max_shift_mm"] if movable else 0,
        outline.buffer(-options["clearance_mm"] - max(widths) / 2),
        guards,
        options["max_arm_delta_mm"],
    )
    if not selected:
        return None, "no_clear_tangent_layout_within_requested_window"
    _, root, _, chosen = selected
    objects = []
    departure_angles = []

    def vector(point):
        return k.VECTOR2I(*(round(p * 1e6) for p in point))

    for arm, (pieces, _, _) in zip(arms, chosen):
        extra = (arm.continuation,) if arm.continuation else ()
        for pos, piece in enumerate((*pieces, *extra)):
            start, end = map(vector, (piece.start, piece.end))
            if start == end:
                return None, "collapsed_native_leg"
            track = k.PCB_ARC(board) if piece.mid is not None else k.PCB_TRACK(board)
            track.SetLayer(layer)
            track.SetNetCode(net)
            track.SetWidth(round(arm.width * 1e6))
            track.SetStart(start)
            if piece.mid is not None:
                mid = vector(piece.mid)
                if (mid.x - start.x) * (end.y - start.y) == (mid.y - start.y) * (end.x - start.x):
                    return None, "collapsed_native_arc"
                track.SetMid(mid)
            track.SetEnd(end)
            objects.append(track)
            if not pos:
                departure_angles.append(math.atan2(end.y - start.y, end.x - start.x))
    angles = included_angles(departure_angles)
    if min(angles) < options["minimum_opening_deg"] - 0.01:
        return None, "rounded_native_opening_below_requested_angle"
    after = union_all([copper_shape(item, layer, k) for item in objects])

    def adjacent(patch):
        return {id_ for id_, shape in contacts.items() if patch.intersects(shape)}

    if adjacent(before) != adjacent(after):
        return None, "candidate_changes_retained_side_contacts"
    for item in objects:
        board.Add(item)
    from cec_native_items import discard_items

    discard_items(board, list(retired.values()))
    return dict(
        original_mm=origin,
        new_junction_mm=root,
        opening_deg=angles,
        arm_deltas_mm=[fit[2] for fit in chosen],
        retained_contacts=sorted(adjacent(before)),
        anchors_mm=[arm.anchor for arm in arms],
        retired=sorted(retired),
        added=[uid(item) for item in objects],
    ), None


def repair_board(k, board, selected, options):
    from cec_assembly_envelope import polygon_from_native

    shell = k.SHAPE_POLY_SET()
    if not board.GetBoardPolygonOutlines(shell, False):
        raise ValueError("The tangent-repair tool needs a closed native board outline.")
    outline = polygon_from_native(shell)

    def inventory():
        graph = planar_nodes(board, selected, k)
        landing = {}
        observations = measure(board, graph, selected, options["review_angle_deg"], k, landing)
        return graph, landing, observations

    graph, landing, observations = inventory()
    proposals = []
    considered = set()
    for seed in observations:
        if not seed["review"]:
            continue
        loc = seed["net"], seed["layer"], *seed["at_nm"]
        if loc in considered:
            continue
        considered.add(loc)
        net = board.FindNet(seed["net"]).GetNetCode()
        layer = board.GetLayerID(seed["layer"])
        at = k.VECTOR2I(*seed["at_nm"])
        key = net, layer, at.x, at.y
        current = next(
            (
                row
                for row in observations
                if (row["review"] and (row["net"], row["layer"], *row["at_nm"]) == loc)
            ),
            None,
        )
        if not current:
            continue
        items = [obj for obj, _, _ in graph.get(key, ())]
        starts = [
            (item, item.GetEnd() if item.GetStart() == at else item.GetStart()) for item in items
        ]
        if len(starts) != current["arms"]:
            # An unsplit straight tee supplies two independent arms from one track.
            missing = {d["uuid"] for d in current["directions"]} - {uid(t) for t in items}
            through = [t for t in board.GetTracks() if uid(t) in missing]
            if all(not isinstance(t, k.PCB_ARC) for t in through):
                starts.extend((t, end) for t in through for end in (t.GetStart(), t.GetEnd()))
        row = dict(
            net=seed["net"],
            layer=seed["layer"],
            at_nm=seed["at_nm"],
            before_opening_deg=current["min_departure_deg"],
        )
        proposals.append(row)
        if len(starts) != current["arms"] or any(
            t.IsLocked() or t.GetParentGroup() or t.HasSolderMask() for t, _ in starts
        ):
            row["review"] = "fixed_or_unresolved_source_arms"
            continue
        if options["minimum_opening_deg"] > 360 / len(starts) + 1e-7:
            row["review"] = "requested_opening_exceeds_available_angle"
            continue
        arms = [
            read_arm(k, graph, key, t, end, options["anchor_reach_mm"], landing)
            for t, end in starts
        ]
        if any(arm is None for arm in arms) or len({arm.anchor for arm in arms}) != len(arms):
            row["review"] = "route_anchors_require_manual_review"
            continue
        result, reason = rebuild_site(
            k, board, key, arms, xy(at), key not in landing, outline, options
        )
        if result is None:
            row["review"] = reason
        else:
            row["repair"] = result
            graph, landing, observations = inventory()
    return proposals


def run(workspace, args, out):
    import cec_swig_guard
    import pcbnew as k
    from cec_stage_admission import _canonical_identity

    cec_swig_guard.pin()
    board_path = native_path(args["board"], workspace)
    board_hash = sha(board_path)
    options = dict(
        review_angle_deg=60.0,
        minimum_opening_deg=90.0,
        min_radius_mm=0.12,
        anchor_reach_mm=2.5,
        max_shift_mm=0.75,
        clearance_mm=0.15,
        via_bore_clearance_mm=0.20,
        pth_bore_clearance_mm=0.30,
        max_arm_delta_mm=1.0,
    )
    options.update({name: args[name] for name in options if name in args})
    if not 0 < options["review_angle_deg"] < options["minimum_opening_deg"] <= 120:
        raise ValueError("Choose a review angle below a requested opening of at most 120 degrees.")
    if options["anchor_reach_mm"] <= 0 or options["min_radius_mm"] <= 0:
        raise ValueError("Choose a positive anchor reach and minimum trace radius.")
    expression = re.compile(args["net_regex"])
    board = k.LoadBoard(str(board_path))
    rows = repair_board(k, board, expression.search, options)
    receipt = dict(
        source_board_sha256=board_hash,
        options=options,
        findings=rows,
        repaired=sum("repair" in row for row in rows),
        pending=sum("repair" not in row for row in rows),
        state="no_geometry_change",
    )
    if receipt["repaired"]:
        candidate = out / board_path.name
        baseline = out / "baseline"
        baseline.mkdir()
        family, external = project_files(board_path, [])
        for setting in family:
            if setting != board_path:
                target = out / setting.relative_to(board_path.parent)
                target.parent.mkdir(exist_ok=True, parents=True)
                shutil.copy2(setting, target)
        if not k.SaveBoard(str(candidate), board):
            raise ValueError("KiCad could not save the proposed tangent routes.")
        for setting in family:
            target = baseline / setting.relative_to(board_path.parent)
            target.parent.mkdir(exist_ok=True, parents=True)
            shutil.copy2(setting, target)
        old = examine(baseline / board_path.name, baseline, parity=False, refill=True)
        after = examine(candidate, out, parity=False, refill=True)
        prior_drc = json.loads((baseline / "drc.json").read_text())
        new_drc = json.loads((out / "drc.json").read_text())
        introduced = {}
        for group in ("violations", "unconnected_items"):

            def identities(report):
                return Counter((_canonical_identity(r), r.get("severity")) for r in report[group])

            introduced[group] = sum((identities(new_drc) - identities(prior_drc)).values())
        worse = any(introduced.values()) or any(
            after[name] > old[name] for name in ("unconnected_items", "missing_pad_connections")
        )
        receipt.update(
            candidate=str(candidate),
            candidate_sha256=sha(candidate),
            native=after,
            baseline_native=old,
            introduced=introduced,
            external_references=external,
            state="private_draft_with_findings" if worse else "native_candidate",
        )
    if sha(board_path) != board_hash:
        raise ValueError("The source board changed during junction repair.")
    report = out / "junction-repair.json"
    report.write_text(json.dumps(receipt, indent=2, allow_nan=False) + "\n")
    return {**{k: v for k, v in receipt.items() if k != "findings"}, "report": str(report)}
