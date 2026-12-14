"""Trace a signal and a return witness on the exact saved board. No implicit launch models."""

import argparse
from collections import Counter
from itertools import combinations
import json
import math
from pathlib import Path

from .design_native import SIGNAL, _contacts, inventory, uid
from .intent_flow import fields, number, require
from .loop_inductance import inductance, polyline, rectangle_gmd
from .paths import sha
from .return_mesh import Copper, path, xy, _shape
from .signal_graph import Unmeasured
from .signal_paths import _Paths, _chain, _links


def _closure(spec, side):
    if spec is None:
        return None
    fields(spec, "points_mm radius_mm basis", side)
    require(
        isinstance(spec.get("basis"), str) and spec["basis"].strip(), "Document the launch model"
    )
    number(spec.get("radius_mm"), side, positive=True)
    points = spec.get("points_mm")
    require(
        isinstance(points, list)
        and len(points) <= 64
        and all(
            isinstance(p, list)
            and len(p) == 3
            and all(type(v) in (int, float) and math.isfinite(v) for v in p)
            for p in points
        ),
        "Launch points must be finite interior XYZ triples in mm",
    )
    return spec


def _settings(name, config, info, paths, links):
    fields(
        config,
        "return_net source_return sink_return return_width_mm corridor_mm "
        "tolerance_fraction source_closure sink_closure max_loop_nH steps link_models mesh_levels",
        name,
    )
    steps = config.get("steps", [name])
    legs, devices = _chain(steps, paths, links, name, roles=SIGNAL)
    require(
        len(devices) == len(legs) - 1 and len(legs) <= 16,
        "Alternate signal legs and physical links",
    )
    rail = config.get("return_net")
    require(
        isinstance(rail, str)
        and rail in info[1]
        and all(rail != paths[key]["net"] for key in legs),
        "A loop needs a distinct return net",
    )
    models = config.get("link_models", {})
    require(
        isinstance(models, dict) and models.keys() <= set(devices), "Unexpected series link model"
    )
    levels = config.get("mesh_levels", 2)
    require(type(levels) is int and levels in (2, 3), "mesh_levels must be 2 or 3")
    options = dict(
        mesh_levels=levels,
        return_net=rail,
        legs=legs,
        links=devices,
        link_models={key: _closure(models.get(key), key) for key in devices},
    )
    for side, leg in (("source", legs[0]), ("sink", legs[-1])):
        row = paths[leg]
        target = config.get(side + "_return")
        require(
            isinstance(target, str) and len(row[side]) == 1,
            "One physical endpoint per side required",
        )
        pads = info[3].get(target, [])
        require(
            len(pads) == 1
            and pads[0]["net"] == rail
            and info[2][pads[0]["uuid"]].GetParentFootprint().m_Uuid.AsString()
            == info[2][row[side][0]["uuid"]].GetParentFootprint().m_Uuid.AsString(),
            "Expected a unique return pad on the signal endpoint component: " + target,
        )
        options[side + "_return"] = pads[0]
        options[side + "_closure"] = _closure(config.get(side + "_closure"), side)
    require(
        options["source_return"]["uuid"] != options["sink_return"]["uuid"],
        "Distinct ground pads required",
    )
    for key, default in (
        ("return_width_mm", 0.06),
        ("corridor_mm", 2.5),
        ("tolerance_fraction", 0.05),
    ):
        options[key] = number(config.get(key, default), key, positive=True)
    require(options["tolerance_fraction"] <= 0.1, "Quadrature tolerance exceeds 10 percent")
    if "max_loop_nH" in config:
        options["max_loop_nH"] = number(config["max_loop_nH"], "max_loop_nH", positive=True)
    return options


def _signal(analyzer, row, thickness):
    from cec_hf_channel import native_line
    from cec_kelvin_copper_cut import _simple_drill
    from shapely import LineString

    if not row["native_continuity"]:
        raise Unmeasured("bare_signal_open")
    graph, contacts = analyzer.graph(row["net"])
    depths = analyzer.depths
    if not depths:
        raise Unmeasured("missing_copper_stack")
    start, finish = [contacts[row[s][0]["uuid"]][0] for s in ("source", "sink")]
    indices = graph.walk(start, finish)
    segments = []

    def xyz(p):
        return (p[1] / 1e6, p[2] / 1e6, depths[p[0]])

    def launch(side, station):
        pad = analyzer.native[row[side][0]["uuid"]]
        pt = (*xy(pad.GetPosition()), depths[station[0]])
        points = [pt, xyz(station)]
        if pt != points[1] and not _shape(pad, station[0], analyzer.k).covers(
            LineString([p[:2] for p in points])
        ):
            raise Unmeasured("off_center_signal_launch_not_contained")
        if side == "sink":
            points.reverse()
        return polyline(
            points,
            rectangle_gmd(min(pad.GetSize().x, pad.GetSize().y) / 1e6, thickness[station[0]]),
            "signal",
            uid(pad),
        )

    segments.extend(launch("source", start))
    at = start
    for i in indices:
        e = graph.edges[i]
        other = e.end if e.start == at else e.start
        lid = at[0]
        points = [xyz(at), xyz(other)]
        name = e.uid
        if i in graph.junctions:
            subjects = graph.junctions[i]["track_uuids"]
            width = min(graph.native[k].GetWidth() for k in subjects) / 1e6
            gmd = rectangle_gmd(width, thickness[lid])
            name = "verified_cap_contact"
        else:
            t = graph.native[name]
            if lid != other[0]:
                if not _simple_drill(t, list(depths)):
                    raise Unmeasured("unmodeled_signal_barrel")
                gmd = t.GetDrillValue() / 2e6
            else:
                gmd = rectangle_gmd(t.GetWidth() / 1e6, thickness[lid])
                if t.GetClass() == "PCB_ARC":
                    line = native_line(t, analyzer.k, chord_mm=0.0005)
                    points = [(*p, depths[lid]) for p in line.coords]
                    if points[0] != xyz(at):
                        points.reverse()
                    if points[0] != xyz(at) or points[-1] != xyz(other):
                        raise Unmeasured("arc_endpoint_mismatch")
        segments.extend(polyline(points, gmd, "signal", name))
        at = other
    segments.extend(launch("sink", finish))
    if not segments:
        raise Unmeasured("empty_forward_path")
    return segments, graph.lengths(indices)


def _join(spec, start, end, part):
    points = [start, *map(tuple, spec["points_mm"]), end]
    if any(a == b for a, b in zip(points, points[1:])):
        raise Unmeasured("degenerate_launch")
    return polyline(points, spec["radius_mm"] * math.exp(-0.25), part, spec["basis"])


def _solve(result, analyzer, settings, thickness, copper):
    signal, sections = [], []
    result["signal"] = []
    result["series_links"] = [analyzer.links[k] for k in settings["links"]]
    for i, key in enumerate(settings["legs"]):
        leg = analyzer.paths[key]
        pieces, stats = _signal(analyzer, leg, thickness)
        sections.append((pieces, leg["net"]))
        result["signal"].append(
            dict(id=key, net=leg["net"], source=leg["source"][0], sink=leg["sink"][0], **stats)
        )
        if i:
            device = settings["links"][i - 1]
            if not analyzer.links[device]["populated"]:
                raise Unmeasured("unpopulated_signal_link:" + device)
            model = settings["link_models"][device]
            if not model:
                raise Unmeasured("missing_series_geometry:" + device)
            signal.extend(_join(model, signal[-1].b, pieces[0].a, "series:" + device))
        signal.extend(pieces)
    ground = []
    for side in ("sink", "source"):
        pad = analyzer.native[settings[side + "_return"]["uuid"]]
        if pad.GetParentFootprint().IsDNP():
            raise Unmeasured("unpopulated_endpoint:" + side)
        faces = [lid for lid in analyzer.depths if pad.IsOnLayer(lid) and pad.FlashLayer(lid)]
        if len(faces) != 1 or pad.HasHole():
            raise Unmeasured("ground_launch_needs_one_surface_pad")
        ground.append((pad, faces[0]))
    network = analyzer.board.GetConnectivity()
    target = uid(ground[1][0])
    if not any(
        obj.GetClass() == "PAD" and uid(obj) == target
        for obj in network.GetConnectedItems(ground[0][0])
    ):
        raise Unmeasured("native_ground_open")
    result["native_ground_continuity"] = True
    net = settings["return_net"]
    if net not in copper:
        copper[net] = Copper(analyzer.board, analyzer.k, net)
    model = copper[net]
    for section, signal_net in sections:
        model.check_signal(section, signal_net)
    route_args = (
        model,
        signal,
        ground,
        analyzer.depths,
        thickness,
        settings["return_width_mm"],
        settings["corridor_mm"],
    )
    tol = settings["tolerance_fraction"]
    closed = settings["source_closure"] is not None and settings["sink_closure"] is not None
    runs = result["mesh_runs"] = []
    for index in range(settings["mesh_levels"]):
        result["failed_level"] = index + 1
        returning, mesh = path(*route_args, refine=index)
        if not returning:
            raise Unmeasured("empty_return_path")
        result["ground_path_verified"] = True
        result["ground"] = mesh
        result.setdefault("coarse_ground", mesh)
        run = dict(level=index + 1, ground=mesh, return_segments=[vars(s) for s in returning])
        runs.append(run)
        if closed:
            sink = _join(settings["sink_closure"], signal[-1].b, returning[0].a, "receiver")
            source = _join(settings["source_closure"], returning[-1].b, signal[0].a, "source")
            loop = [*signal, *sink, *returning, *source]
            result["segments"] = [vars(s) for s in loop]
            estimate = inductance(loop, tol)
            run.update(
                estimate_nH=estimate["total_loop_nH"],
                quadrature_changes=estimate["relative_changes"],
            )
            if not estimate["converged"]:
                result.update(estimate)
                raise Unmeasured("loop_quadrature_not_converged")
        else:
            result["segments"] = [vars(s) for s in [*signal, *returning]]
        del result["failed_level"]
    # Compare all pairs. A third result cannot erase an earlier disagreement,
    # and small successive shifts can still accumulate beyond the tolerance.
    comparisons = result["mesh_comparisons"] = []
    for a, b in combinations(runs, 2):
        ga, gb = a["ground"], b["ground"]
        pair = dict(
            levels=[a["level"], b["level"]],
            relative_length_change=abs(ga["length_mm"] / gb["length_mm"] - 1),
            same_transfers=ga["via_transitions"] == gb["via_transitions"],
        )
        if closed:
            pair["relative_change"] = abs(a["estimate_nH"] / b["estimate_nH"] - 1)
        comparisons.append(pair)
    check = result["mesh_check"] = dict(
        relative_length_change=max(p["relative_length_change"] for p in comparisons),
        same_transfers=all(p["same_transfers"] for p in comparisons),
    )
    if not closed:
        raise Unmeasured("missing_launch_closure")
    check.update(
        coarse_nH=runs[0]["estimate_nH"],
        refined_nH=runs[-1]["estimate_nH"],
        relative_change=max(p["relative_change"] for p in comparisons),
    )
    result.update(estimate)
    result["scope"] = (
        f"Declared closed filament, {len(runs)} return meshes and three quadrature levels per route."
    )
    if (
        not check["same_transfers"]
        or max(check["relative_change"], check["relative_length_change"]) > tol
    ):
        raise Unmeasured("return_mesh_not_converged")
    result["status"] = "modeled"
    if "max_loop_nH" in settings:
        result["budget_comparison_nH"] = max(r["estimate_nH"] for r in runs)
        result["within_limit"] = result["budget_comparison_nH"] <= settings["max_loop_nH"]


def check(board, k, info, paths, data, issues, *, min_levels=2):
    from cec_hf_channel import board_stack
    from cec_kelvin_copper_cut import Unknown
    from shapely.errors import GEOSException

    require(type(min_levels) is int and min_levels in (2, 3), "Expected two or three meshes")
    declarations = data["return_loops"]
    require(
        isinstance(declarations, dict)
        and declarations
        and all(isinstance(n, str) and n.strip() for n in declarations),
        "Named return loops required",
    )
    links = _links(data, info[3], info[2])
    specs = {name: _settings(name, v, info, paths, links) for name, v in declarations.items()}
    nets = {paths[key]["net"] for spec in specs.values() for key in spec["legs"]}
    analyzer = _Paths(board, k, info, paths, links, nets)
    rows = (
        [r for r in board_stack(board.GetFileName()) if r["type"] == "copper"]
        if analyzer.depths
        else []
    )
    thickness = {
        lid: sum(p["thickness"] for p in row["sublayers"])
        for lid, row in zip(analyzer.depths, rows)
    }
    result, copper = {}, {}
    for name, spec in specs.items():
        spec["mesh_levels"] = max(spec["mesh_levels"], min_levels)
        row = paths[spec["legs"][0]]
        differential = any(paths[leg]["role"] == "differential" for leg in spec["legs"])
        record = dict(
            excitation="differential_leg_to_ground" if differential else "single_ended_to_ground",
            mixed_mode=False,
            conditional_on_population=bool(spec["links"]),
            id=name,
            net=row["net"],
            settings=spec,
            release_authority=False,
            status="unmeasured",
            total_loop_nH=None,
            converged=False,
            native_ground_continuity=None,
            ground_path_verified=False,
            model="One return ribbon on saved copper, axial through barrels and explicit launch filaments. "
            "Quasistatic uniform-current approximation. No plane current sharing, skin effect or package validation.",
        )
        result[name] = record
        issue = dict(id=name, net=row["net"], at_mm=row["source"][0]["xy_mm"])
        try:
            _solve(record, analyzer, spec, thickness, copper)
        except (ValueError, Unknown, GEOSException) as exc:
            record.update(reason=str(exc), converged=False, total_loop_nH=None)
            if str(exc) == "native_ground_open":
                record["native_ground_continuity"] = False
            issues.append(dict(issue, type="return_loop_unmeasured", reason=str(exc)))
            continue
        if record.get("within_limit") is False:
            issues.append(
                dict(
                    issue,
                    type="max_loop_nH",
                    value=record["budget_comparison_nH"],
                    budget=spec["max_loop_nH"],
                )
            )
    return result


def main():
    import cec_swig_guard

    cec_swig_guard.pin()
    import pcbnew as k
    from .design import _read

    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("board", "profile", "output"):
        parser.add_argument("--" + arg, type=Path, required=True)
    parser.add_argument(
        "--mesh-levels",
        type=int,
        choices=(2, 3),
        default=2,
        help="Minimum number of return meshes per loop. Cannot reduce profile settings.",
    )
    args = parser.parse_args()
    identity, policy = sha(args.board), sha(args.profile)
    data = _read(args.profile)
    board = k.LoadBoard(str(args.board.resolve()))
    info = inventory(board)
    # This view can select one leg of a differential pair. Resolve the
    # two native contacts without claiming to validate the rest of intent.
    paths, issues = {}, []
    require(
        isinstance(data.get("connections"), dict) and isinstance(data.get("return_loops"), dict),
        "Supply connections and return_loops",
    )
    selected = set()
    for name, config in data["return_loops"].items():
        require(
            isinstance(config, dict) and isinstance(config.get("steps", []), list),
            "Expected a loop specification",
        )
        selected.update(s for s in config.get("steps", [name]) if isinstance(s, str))
    for name in sorted(selected):
        spec = data["connections"].get(name)
        require(
            isinstance(spec, dict) and spec.get("role") in SIGNAL, "Expected a signal connection"
        )
        row = dict(spec, id=name)
        for side in ("source", "sink"):
            row[side] = list(_contacts(spec.get(side), info[3], spec["net"], name))
            require(len(row[side]) == 1, "One terminal per side required")
        start = info[2][row["source"][0]["uuid"]]
        end = row["sink"][0]["uuid"]
        row["native_continuity"] = any(
            obj.GetClass() == "PAD" and uid(obj) == end
            for obj in board.GetConnectivity().GetConnectedItems(start)
        )
        paths[name] = row
    loops = check(board, k, info, paths, data, issues, min_levels=args.mesh_levels)
    require(sha(args.board) == identity and sha(args.profile) == policy, "Loop inputs changed")
    output = dict(
        format="cec.return-loops.v1",
        status_counts=dict(Counter(row["status"] for row in loops.values())),
        summary=dict(
            unmeasured=[key for key, row in loops.items() if row["status"] == "unmeasured"],
            over_limit=[key for key, row in loops.items() if row.get("within_limit") is False],
            mixed_mode=False,
            release_authority=False,
        ),
        board_sha256=identity,
        profile_sha256=policy,
        minimum_mesh_levels=args.mesh_levels,
        release_authority=False,
        return_loops=loops,
        issues=issues,
    )
    with args.output.open("x", encoding="utf8") as stream:
        json.dump(output, stream, indent=2, allow_nan=False)
        stream.write("\n")
    print(output["status_counts"])


if __name__ == "__main__":
    main()
