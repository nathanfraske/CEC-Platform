"""Author an ordered same-layer bus spine with tangent, fixed-endpoint transitions."""

from hashlib import sha256
from itertools import pairwise
import json
import math
import os
from pathlib import Path
import re
import shutil
import tempfile

import numpy as np
import pcbnew as pcb
from shapely import union_all
from shapely.geometry import LineString, Point

from cec_bga_breakout import LocalCopper
from cec_bus_corridors import Extent, shape_record
from cec_bus_geometry import channel_map, frame, geometry, native_runs, project_hashes
from cec_hf_channel import FilledPlane, native_line
from cec_timed_copper import export, native


def unit(a):
    return a / np.linalg.norm(a)


def arc_from_tangent(a, heading, z, minimum):
    chord = z - a
    normal = np.array([-heading[1], heading[0]])
    across = chord @ normal
    if abs(across) < 1e-9:
        if chord @ heading <= 0:
            raise ValueError("Tangent transition would reverse")
        return "line", [a, z]
    radius = (chord @ chord) / (2 * across)
    center = a + radius * normal
    theta = 2 * math.atan2(across, chord @ heading)
    if abs(radius) < minimum or abs(theta) > math.radians(100):
        raise ValueError("Tangent transition exceeds bend limits")
    start = math.atan2(*(a - center)[::-1])
    middle = center + abs(radius) * np.array(
        [math.cos(start + theta / 2), math.sin(start + theta / 2)]
    )
    return "arc", [a, middle, z]


def biarc(a, u, z, v, minimum):
    """Equal tangent-distance circular biarc through constrained tangents at both endpoints."""
    chord = z - a
    if min(chord @ u, chord @ v) <= 0:
        raise ValueError("Tangent approach would double back")
    projection = chord @ (u + v)
    denominator = (
        math.sqrt(projection**2 + 2 * (1 - np.clip(u @ v, -1, 1)) * (chord @ chord)) + projection
    )
    join = (a + z + (chord @ chord) / denominator * (u - v)) / 2
    x = arc_from_tangent(a, u, join, minimum)
    kind, points = arc_from_tangent(z, -v, join, minimum)
    if x[0] == kind == "line":
        return [("line", [a, z])]
    return [x, (kind, points[::-1])]


def crossings(run, origin, u, v, station, target, guide):
    hits = []
    for i, (item, p) in enumerate(run):
        if type(item) is not pcb.PCB_TRACK:
            continue
        a, z = p[0], p[-1]
        da = (z - a) @ u
        if abs(da) < 1.0e-8:
            continue
        t = (station - (a - origin) @ u) / da
        if not 1.0e-5 < t < 1 - 1.0e-5:
            continue
        pt = a + t * (z - a)
        direction = unit(z - a) * np.sign(da)
        if abs((pt - origin) @ v - target) <= guide["capture_mm"] and direction @ u >= math.cos(
            math.radians(guide.get("max_entry_heading_deg", 65))
        ):
            hits.append((i, pt, direction, da > 0))
    return hits


def lane_recipe(b, runs, net, guide, target):
    origin, u, v, length = frame(guide)
    lead = guide["lead_mm"]
    target_a = origin + target * v
    target_z = target_a + length * u
    matches = []
    for run in runs:
        if run[0][0].GetLayerName() != guide["layer"]:
            continue
        for side in (1, -1):
            ordered = run if side == 1 else [(it, pts[::-1]) for it, pts in reversed(run)]
            left = crossings(ordered, origin, u, v, -lead, target, guide)
            right = crossings(ordered, origin, u, v, length + lead, target, guide)
            for i, a, ua, forward1 in left:
                for j, z, uz, forward2 in right:
                    if not forward1 or not forward2 or i > j:
                        continue
                    section = ordered[i : j + 1]
                    touched = {t.m_Uuid.AsString() for t, _ in section}
                    if len(touched) != len(section) or any(t.IsLocked() for t, _ in section):
                        continue
                    widths = {t.GetWidth() for t, p in section}
                    if len(widths) != 1:
                        continue
                    width = next(iter(widths))
                    expected = b.widths[b.key(net, guide["layer"])]
                    if expected is None or abs(width / 1e6 - expected) > 0.0005:
                        continue
                    try:
                        primitives = [
                            *biarc(a, ua, target_a, u, guide["min_radius_mm"]),
                            ("line", [target_a, target_z]),
                            *biarc(target_z, u, z, uz, guide["min_radius_mm"]),
                        ]
                    except ValueError:
                        continue
                    # The old and new portions meet at the exact same mid-segment points.
                    bookends = [(section[0][1][0], a), (z, section[-1][1][-1])]

                    def rec(kind, points):
                        return shape_record(guide["layer"], width, kind, points)

                    records = [
                        rec("line", bookends[0]),
                        *(rec(kind, points) for kind, points in primitives),
                        rec("line", bookends[1]),
                    ]
                    center = LineString(
                        np.vstack(
                            [
                                np.array(native_line(native(b.board, net, r), pcb, 0.00025).coords)[
                                    0 if k == 0 else 1 :
                                ]
                                for k, r in enumerate(records[1:-1])
                            ]
                        )
                    )
                    if not center.is_simple:
                        continue
                    old_length = sum(t.GetLength() / 1e6 for t, _ in section)
                    new_length = sum(native(b.board, net, r).GetLength() / 1e6 for r in records)
                    matches.append(
                        dict(
                            net=net,
                            remove=touched,
                            records=records,
                            center=center,
                            width=width / 1e6,
                            delta_ps=(new_length - old_length) * b.rate(net, guide["layer"]),
                            source_mm=old_length,
                            candidate_mm=new_length,
                        )
                    )
    if len(matches) != 1:
        raise ValueError(
            f"{net}: expected one editable continuous same-foil path, found {len(matches)}"
        )
    return matches[0]


def plane_margin(plane, geometry, check_distance):
    """Conservative distance from a centerline to an unfilled spot, capped at check_distance."""
    roi = geometry.envelope.buffer(check_distance + 0.01)
    fragments = []
    for i in plane.tree.query(roi, predicate="intersects"):
        material = plane.islands[i].intersection(roi)
        holes = plane.holes[i]
        cut = holes.query(roi, predicate="intersects")
        if len(cut):
            material = material.difference(union_all(holes.geometries.take(cut)))
        fragments.append(material)
    fill = union_all(fragments)
    return min(check_distance, geometry.distance(fill.boundary)) if fill.covers(geometry) else 0.0


class SpineEnvironment:
    def __init__(self, native_board, source):
        self.native = native_board
        self.field = LocalCopper(
            native_board.board,
            Extent(native_board.board),
            dict(reach_mm=0, diameter_mm=0.45, drill_mm=0.25),
            source,
        )
        self.planes = {}

    def references(self, guide):
        n = self.native
        foil = n.layers.index(guide["layer"])
        adjacent = {n.layers[i] for i in (foil - 1, foil + 1) if 0 <= i < len(n.layers)}
        refs = guide["reference_layers"]
        if not refs or len(set(refs)) != len(refs) or not set(refs) <= adjacent:
            raise ValueError("Set adjacent copper reference foil(s) for each edited spine")
        for ref in refs:
            key = ref, guide["reference_net"]
            if key not in self.planes:
                self.planes[key] = FilledPlane(n.board, *key, pcb)
        return [(ref, self.planes[ref, guide["reference_net"]]) for ref in refs]

    def fill_guards(self, rows, guide):
        margin = guide["reference_edge_margin_mm"]
        for row in rows:
            needed = margin + row["width"] / 2 + 0.0005
            row["reference_copper_edge_margin_mm"] = {}
            for ref, plane in self.references(guide):
                available = plane_margin(plane, row["center"], max(1.0, needed + 0.01))
                if available + 1.0e-7 < needed:
                    raise ValueError(
                        f"{row['net']}: insufficient filled {ref} margin ({available:.4f} vs {needed:.4f} mm)"
                    )
                row["reference_copper_edge_margin_mm"][ref] = available - row["width"] / 2 - 0.0005

    def check(self, rows, guide):
        board = self.native.board
        field = self.field
        layer = board.GetLayerID(guide["layer"])
        retired = set().union(*(r["remove"] for r in rows))
        for i, row in enumerate(rows):
            net, center, width = row["net"], row["center"], row["width"]
            radius = width / 2 + 0.0005
            if not field.material.covers(center.buffer(radius + field.edge)):
                raise ValueError(f"{net}: board edge encroachment")
            blocker = field.blocker(net, center, radius, "track", layer, retired, ())
            if blocker:
                raise ValueError(f"{net}: blocked by {blocker}")
            for o in field.nearby(
                center, radius + max(field.maximum_clearance, guide["min_edge_gap_mm"]) + 0.001
            ):
                if o.uid in retired or o.kind != "copper" or o.layer != layer:
                    continue
                # Own retained neighboring copper may join a short bookend at its far tip.
                if o.net == net:
                    contact = center.buffer(radius).intersection(o.shape)
                    if not contact.is_empty and not any(
                        Point(p).buffer(width + 0.003).covers(contact)
                        for p in (center.coords[0], center.coords[-1])
                    ):
                        raise ValueError(f"{net}: would introduce an additional same-net contact")
                elif center.distance(o.shape) < radius + max(o.clearance, field.copper) - 1.0e-7:
                    raise ValueError(f"{net}: clearance to {o.label}")
            for earlier in rows[:i]:
                distance = center.distance(earlier["center"]) - (width + earlier["width"]) / 2
                needed = max(
                    field.copper,
                    field.project_clearances.get(net, 0),
                    field.project_clearances.get(earlier["net"], 0),
                    guide["min_edge_gap_mm"],
                )
                if distance + 1.0e-7 < needed + 0.0005:
                    raise ValueError(f"{net}: bundle edge clearance {distance:.4f} mm")
        # Check proposed sweeps against the retained portions of all other replaced conductors.
        for row in rows:
            for other in rows:
                if row is other:
                    continue
                for rec in (other["records"][0], other["records"][-1]):
                    keep = native_line(native(board, other["net"], rec), pcb)
                    gap = row["center"].distance(keep) - (row["width"] + other["width"]) / 2
                    if (
                        gap
                        < max(
                            field.copper,
                            field.project_clearances.get(other["net"], 0),
                            field.project_clearances.get(row["net"], 0),
                        )
                        + 0.0005
                    ):
                        raise ValueError("Spine transition encroaches on a retained track")
        self.fill_guards(rows, guide)


def propose(env, profile, before, runs_by_net, guide):
    dims = [guide[k] for k in ("lead_mm", "min_radius_mm", "reference_edge_margin_mm")]
    if not np.isfinite(dims).all() or min(dims[:2]) <= 0 or dims[2] < 0:
        raise ValueError("Invalid transition or reference guard dimension")
    relaxation = guide.get("max_existing_excess_increase_ps", 0)
    if (
        not math.isfinite(relaxation)
        or relaxation < 0
        or not 0 < guide.get("max_entry_heading_deg", 65) < 90
    ):
        raise ValueError("Use a nonnegative timing allowance and an acute entry heading limit")
    if guide["pitch_mm"] <= guide["min_edge_gap_mm"]:
        raise ValueError("Lane pitch must accommodate conductor widths")
    net_index = channel_map(profile)
    refs = {g["reference"] for g in profile["groups"]}
    rows = []
    for i, n in enumerate(guide["order"]):
        name, _ = net_index[n]
        if (
            len(profile["channels"][name]["legs"]) != 1
            or name in refs
            or before["channels"][name]["status"] != "ok"
        ):
            raise ValueError(
                f"{n}: author requires a connected single-ended data or control channel"
            )
        row = lane_recipe(
            env.native,
            runs_by_net[n],
            n,
            guide,
            (i - (len(guide["order"]) - 1) / 2) * guide["pitch_mm"],
        )
        comparisons = [r for r in before["comparisons"] if r["member"] == name]
        for r in comparisons:
            if r["status"] == "unresolved":
                raise ValueError("Unresolved shared reference")
            lo, hi = r["required_relative_shift_ps"]
            old = max(0, lo, -hi)
            new = max(0, lo - row["delta_ps"], row["delta_ps"] - hi)
            allowance = (
                0 if r["status"] == "within" else guide.get("max_existing_excess_increase_ps", 0)
            )
            if new > old + allowance + 1.0e-5:
                raise ValueError(f"{n}: would worsen protected socket timing")
        rows.append(row)
    env.check(rows, guide)
    return rows


def write_spines(
    source, profile, sections, recipe, dest, before, native_board, traces, run_drc=False, keep_draft=False
):
    from cec_bus_timing import analyze, json_out
    from cec_bus_verification import drc_in_stage
    from cec_bus_geometry import validate_guides

    cfg = json.loads(recipe.read_text())
    validate_guides(cfg, profile, native_board)
    if dest.exists():
        raise FileExistsError(f"Choose a new output directory: {dest}")
    index = channel_map(profile)
    wanted = [n for g in cfg["guides"] for n in g["order"]]
    if not wanted or len(set(wanted)) != len(wanted):
        raise ValueError("Use nonempty spines with each edited net assigned once per transaction")
    runs = {n: native_runs(native_board, traces, *index[n]) for n in wanted}
    original = geometry(profile, before, native_board, traces, cfg)
    env = SpineEnvironment(native_board, source)
    bundles = [propose(env, profile, before, runs, g) for g in cfg["guides"]]
    for i, (g, rows) in enumerate(zip(cfg["guides"], bundles)):
        for other, previous in zip(cfg["guides"][:i], bundles[:i]):
            if other["layer"] != g["layer"]:
                continue
            for row in rows:
                for old in previous:
                    gap = row["center"].distance(old["center"]) - (row["width"] + old["width"]) / 2
                    if (
                        gap
                        < max(
                            env.field.copper,
                            env.field.project_clearances.get(row["net"], 0),
                            env.field.project_clearances.get(old["net"], 0),
                        )
                        + 0.001
                    ):
                        raise ValueError(
                            "Separate spine transitions would violate copper clearance"
                        )
    dest.parent.mkdir(parents=True, exist_ok=True)
    b = native_board.board
    with tempfile.TemporaryDirectory(dir=dest.parent) as folder:
        stage = Path(folder) / "result"
        stage.mkdir()
        out = stage / source.name
        for bundle in bundles:
            for row in bundle:
                for uid in row["remove"]:
                    b.Remove(native_board.tracks[uid])
                for rec in row["records"]:
                    b.Add(native(b, row["net"], rec))
        pcb.ZONE_FILLER(b).Fill(b.Zones())
        pcb.SaveBoard(str(out.resolve()), b)
        for suffix in (".kicad_pro", ".kicad_dru"):
            src = source.with_suffix(suffix)
            if src.is_file():
                shutil.copyfile(src, out.with_suffix(suffix))
        after, saved, actual = analyze(out, profile, sections)
        after.update(
            profile_sha256=before.get("profile_sha256"),
            sections_sha256=before.get("sections_sha256"),
        )
        eligible = {
            n: g.get("max_existing_excess_increase_ps", 0)
            for g in cfg["guides"]
            for n in g["order"]
        }
        for n, old in before["channels"].items():
            new = after["channels"][n]
            if old["status"] != new["status"] or old.get("pair_within") != new.get("pair_within"):
                raise ValueError(f"Native continuity or pair result changed on {n}")

        def excess(row):
            lo, hi = row["required_relative_shift_ps"]
            return max(0, lo, -hi)

        for old, new in zip(before["comparisons"], after["comparisons"], strict=True):
            channel = profile["channels"][old["member"]]
            allowance = (
                eligible.get(channel["legs"][0]["net"], 0) if old["status"] == "exceeds" else 0
            )
            if old["status"] == "unresolved" and old["status"] == new["status"]:
                continue
            if new["status"] == "unresolved" or excess(new) > excess(old) + allowance + 1.0e-4:
                raise ValueError(f"Saved copper exceeds timing protections on {old['member']}")
        verified = geometry(profile, after, saved, actual, cfg)
        evidence = []
        # Reconstruct each authored shape from the loaded native path, retaining exact pad-to-pad proofs.
        from cec_timed_copper import describe, pack

        saved_environment = SpineEnvironment(saved, out)
        for guide, bundle, result in zip(cfg["guides"], bundles, verified["guides"]):
            if result["length_mm"] - result["all_lanes_aligned_and_spaced"]["longest_mm"] > 1.0e-6:
                raise ValueError(
                    f"Saved copper does not occupy the entire ordered guide {guide['name']}"
                )
            for row in bundle:
                n = row["net"]
                name, leg = index[n]
                inventory = {
                    pack(describe(saved.board, saved.tracks[uid])): saved.tracks[uid]
                    for uid in actual[name][leg]
                    if not isinstance(saved.tracks[uid], pcb.PCB_VIA)
                }
                parts = []
                for rec in row["records"][1:-1]:
                    key = pack(describe(saved.board, native(saved.board, n, rec)))
                    if key not in inventory:
                        raise ValueError(
                            f"{n}: authored copper missing from saved source-to-sink path"
                        )
                    line = native_line(inventory[key], pcb, 0.00025)
                    p = np.asarray(line.coords)
                    if np.linalg.norm(p[-1] - np.array(rec["points"][0]) / 1e6) < 0.000001:
                        p = p[::-1]
                    parts.extend(p[1:] if parts else p)
                row["center"] = LineString(parts)
            saved_environment.fill_guards(bundle, guide)
            evidence.append(
                dict(
                    guide=guide["name"],
                    minimum_transition_edge_gaps_mm=[
                        dict(
                            legs=[left["net"], right["net"]],
                            conservative_minimum_mm=left["center"].distance(right["center"])
                            - (left["width"] + right["width"]) / 2
                            - 0.0005,
                        )
                        for left, right in pairwise(bundle)
                    ],
                    lanes=[
                        {k: v for k, v in r.items() if k not in ("center", "records", "remove")}
                        for r in bundle
                    ],
                )
            )
        export(source, out, stage / "copper-patch.json", "|".join(re.escape(n) for n in wanted))
        drc = drc_in_stage(source, stage, out) if run_drc else None
        has_findings = bool(drc and any(drc.values()))
        if has_findings:
            rejected = dest.with_name(f"{dest.name}-rejected-{after['native_sha256'][:12]}.json")
            json_out(
                rejected,
                dict(
                    format="cec-bus-spine-rejected-1",
                    source_sha256=before["native_sha256"],
                    native_sha256=after["native_sha256"],
                    **project_hashes(saved.board),
                    native_drc=drc,
                    report=json.loads((stage / "drc.json").read_text()),
                ),
            )
            if not keep_draft:
                raise ValueError(f"Native DRC rejected spine transaction: {drc}. Report: {rejected}")
        json_out(stage / "before-geometry.json", original)
        json_out(stage / "after-geometry.json", verified)
        json_out(stage / "before-timing.json", before)
        json_out(stage / "after-timing.json", after)
        json_out(
            stage / "spine.json",
            dict(
                format="cec-bus-spine-1",
                **project_hashes(saved.board),
                source_sha256=before["native_sha256"],
                native_sha256=after["native_sha256"],
                guides_sha256=sha256(recipe.read_bytes()).hexdigest(),
                before_counts=before["counts"],
                after_counts=after["counts"],
                self_coupling=after["self_coupling"],
                native_drc=drc,
                state="private_draft_with_findings" if has_findings else "candidate",
                release_authority=False,
                bundles=evidence,
            ),
        )
        out.with_suffix(".kicad_prl").unlink(missing_ok=True)
        os.replace(stage, dest)
