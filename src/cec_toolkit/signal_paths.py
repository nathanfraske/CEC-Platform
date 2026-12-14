"""Ordered differential paths. Only a named, pinned component may cross net boundaries."""

from collections import Counter, defaultdict
import math

from .intent_flow import fields, number, require
from .signal_graph import SignalGraph, Unmeasured, foil_depths


def _links(data, selectors, native):
    declared = data.get("signal_links", {})
    require(isinstance(declared, dict), "signal_links must be named")
    links, used = {}, set()
    for name, spec in declared.items():
        fields(spec, "from to basis", name)
        require(
            isinstance(name, str)
            and name.strip()
            and isinstance(spec.get("basis"), str)
            and spec["basis"].strip(),
            f"Signal link {name} needs a documented basis",
        )
        contacts = []
        for side in ("from", "to"):
            pin = spec.get(side)
            require(
                isinstance(pin, str) and len(selectors.get(pin, [])) == 1,
                f"Expected one pad for {name}.{side}",
            )
            pad = selectors[pin][0]
            require(pad["layers"] and pad["uuid"] not in used, f"Missing or reused link pad {pin}")
            used.add(pad["uuid"])
            contacts.append(pad)
        a, b = contacts
        fp = native[a["uuid"]].GetParentFootprint()
        ref = a["ref"]
        require(
            fp.m_Uuid.AsString() == native[b["uuid"]].GetParentFootprint().m_Uuid.AsString()
            and a["net"] != b["net"]
            and a["pad"] != b["pad"],
            f"Signal link {name} must join distinct pins and nets on one component",
        )
        require(
            data.get("components", {}).get(ref) == fp.GetValue() and fp.GetValue(),
            f"Pin the component value of {ref} in components for link {name}",
        )
        links[name] = dict(
            id=name,
            ref=ref,
            value=fp.GetValue(),
            footprint=fp.GetFPIDAsString(),
            basis=spec["basis"],
            populated=not fp.IsDNP(),
            source=a,
            sink=b,
        )
    # A second link around the same series path creates an unmeasured
    # parallel circuit, even when each separate net is a tree.
    owners = {}

    def root(net):
        while net in owners:
            net = owners[net]
        return net

    for link in links.values():
        left, right = (root(link[s]["net"]) for s in ("source", "sink"))
        require(left != right, "Ambiguous cycle of signal links")
        owners[right] = left
    return links


def _chain(steps, paths, links, name, *, roles=("differential",)):
    require(isinstance(steps, list) and steps, f"Empty ordered path {name}")
    previous = None
    legs, devices = [], []
    for step in steps:
        if isinstance(step, dict):
            fields(step, "link", name)
            key = step.get("link")
            require(
                isinstance(key, str) and key in links and legs and isinstance(previous, str),
                f"Expected a named signal link after copper in {name}",
            )
            link = links[key]
            require(
                paths[previous]["sink"][0]["uuid"] == link["source"]["uuid"],
                f"Signal link entry does not meet {previous} in {name}",
            )
            previous = link
            devices.append(key)
        else:
            require(
                isinstance(step, str) and step in paths and paths[step]["role"] in roles,
                f"Expected a compatible signal connection in {name}",
            )
            row = paths[step]
            require(
                len(row["source"]) == len(row["sink"]) == 1,
                f"Ordered leg {step} must have one source and one sink",
            )
            if previous is not None:
                prior = (
                    paths[previous]["sink"][0] if isinstance(previous, str) else previous["sink"]
                )
                require(
                    prior["uuid"] == row["source"][0]["uuid"],
                    f"Disconnected or reversed steps before {step} in {name}",
                )
            require(step not in legs, f"Repeated leg {step} in {name}")
            legs.append(step)
            previous = step
    require(
        isinstance(previous, str) and len(set(devices)) == len(devices),
        f"Path {name} must finish on copper and use a link at most once",
    )
    return legs, devices


class _Paths:
    def __init__(self, board, k, info, paths, links, names):
        from cec_hf_pair_geometry import native_topology

        self.board, self.k = board, k
        _, self.nets, self.native, _ = info
        self.paths, self.links = paths, links
        self.records = {}
        self.depths = foil_depths(board, k)
        self.tracks = defaultdict(list)
        for track in board.GetTracks():
            if track.GetNetname() in names:
                self.tracks[track.GetNetname()].append(track)
        self.zoned = {z.GetNetname() for z in board.Zones() if not z.GetIsRuleArea()}
        self.topology = native_topology(board, names, k)

    def graph(self, net):
        if net in self.zoned:
            raise Unmeasured("signal_has_zone")
        if self.topology.get(net, {}).get("planar_shortcuts"):
            raise Unmeasured("ambiguous_planar_shortcut:" + net)
        if self.topology.get(net, {}).get("native_multilayer_cycle_count"):
            raise Unmeasured("ambiguous_native_cycle")
        if net not in self.records:
            pads = self.nets[net]
            g = SignalGraph(
                self.board,
                self.k,
                self.tracks[net],
                [self.native[p["uuid"]] for p in pads],
                self.depths,
            )
            contacts = {p["uuid"]: g.contact(self.native[p["uuid"]]) for p in pads}
            self.records[net] = (g, contacts)
        return self.records[net]

    def measure(self, legs, devices):
        nets = {self.paths[leg]["net"] for leg in legs}
        active = defaultdict(list)
        spans = []
        for leg in legs:
            row = self.paths[leg]
            if not row["native_continuity"]:
                raise Unmeasured("bare_copper_open:" + leg)
            net = row["net"]
            graph, contacts = self.graph(net)
            terminals = {}
            for side in ("source", "sink"):
                pad = row[side][0]
                _, evidence = contacts[pad["uuid"]]
                terminals[side] = dict(evidence, pin=pad["selector"], uuid=pad["uuid"])
            start, end = [contacts[row[s][0]["uuid"]][0] for s in ("source", "sink")]
            indices = graph.walk(start, end)
            if set(indices).intersection(active[net]):
                raise Unmeasured("reused_copper:" + leg)
            active[net].extend(indices)
            spans.append(
                dict(
                    id=leg,
                    net=net,
                    **terminals,
                    **graph.lengths(indices),
                    route_uuids=list(
                        dict.fromkeys(
                            graph.edges[i].uid for i in indices if i not in graph.junctions
                        )
                    ),
                )
            )
        for key in devices:
            if not self.links[key]["populated"]:
                raise Unmeasured("unpopulated_signal_link:" + key)
        # Count inactive copper behind other populated links exactly once.
        # It can load the line, but never supplies a shortcut for the path.
        while True:
            old = len(nets)
            for link in self.links.values():
                pair = {link[s]["net"] for s in ("source", "sink")}
                if link["populated"] and pair & nets:
                    nets.update(pair)
            if len(nets) == old:
                break
        branches = {}
        for net in sorted(nets):
            graph, contacts = self.graph(net)
            labels = Counter(p["selector"] for p in self.nets[net])
            pins = {
                p["selector"] if labels[p["selector"]] == 1 else p["uuid"]: contacts[p["uuid"]][0]
                for p in self.nets[net]
            }
            remainder = graph.branches(active[net], pins)
            branches[net] = dict(
                active_trace_mm=graph.lengths(active[net])["trace_mm"],
                total_trace_mm=graph.lengths(list(range(len(graph.edges))))["trace_mm"],
                branch_trace_mm=math.fsum(part["trace_mm"] for part in remainder),
                inactive_net=not active[net],
                off_path=remainder,
            )
        return dict(
            status="measured",
            legs=spans,
            links=[self.links[key] for key in devices],
            by_net=branches,
            inactive_links=[
                link["id"]
                for link in self.links.values()
                if link["id"] not in devices and link["populated"] and link["source"]["net"] in nets
            ],
            trace_mm=math.fsum(s["trace_mm"] for s in spans),
            traversed_barrel_mm=math.fsum(s["traversed_barrel_mm"] for s in spans),
            path_mm=math.fsum(s["path_mm"] for s in spans),
            vias=len({uid for s in spans for uid in s["via_uuids"]}),
            branch_trace_mm=math.fsum(b["branch_trace_mm"] for b in branches.values()),
            pad_center_offset_mm=math.fsum(
                s[side]["pad_center_offset_mm"] for s in spans for side in ("source", "sink")
            ),
        )


def ordered_pairs(board, k, info, data, paths, pairs, issues):
    """Validate declarations before making any measurement or issuing a comparison."""
    links = _links(data, info[3], info[2])
    definitions, paired, used = {}, set(), set()
    polarities = defaultdict(set)
    for name, pair in pairs.items():
        require(isinstance(name, str) and name.strip(), "Named pair required")
        fields(
            pair,
            "positive negative max_path_delta_mm max_via_delta max_path_mm max_branch_trace_mm",
            name,
        )
        require(
            type(pair.get("max_via_delta")) is int and pair["max_via_delta"] >= 0,
            f"Nonnegative integer via delta required on {name}",
        )
        number(pair.get("max_path_delta_mm"), name)
        for cap in ("max_path_mm", "max_branch_trace_mm"):
            if cap in pair:
                number(pair[cap], cap)
        definitions[name] = {}
        for side in ("positive", "negative"):
            legs, devices = _chain(pair.get(side), paths, links, name + "/" + side)
            definitions[name][side] = (legs, devices)
            paired.update(legs)
            used.update(devices)
            polarities[side].update(paths[key]["net"] for key in legs)
    if links and isinstance(data.get("return_loops"), dict):
        from .design_native import SIGNAL

        for name, loop in data["return_loops"].items():
            if isinstance(loop, dict) and "steps" in loop:
                _, devices = _chain(loop["steps"], paths, links, name, roles=SIGNAL)
                used.update(devices)
    require(used == set(links), "Every signal link must be exercised by an ordered path")
    if not definitions:
        return {}, paired
    require(
        not polarities["positive"].intersection(polarities["negative"]),
        "Ordered pair polarities share copper",
    )
    analyzer = _Paths(board, k, info, paths, links, set.union(*polarities.values()))
    results = {}
    for name, sides in definitions.items():
        spec = pairs[name]
        result = dict(
            status="measured",
            positive_minus_negative_mm=None,
            path_delta_mm=None,
            via_delta=None,
            basis="Native track and arc centerlines plus traversed copper midplane depths. "
            "Pad offsets, package internals, unused barrels and branches are excluded.",
            release_authority=False,
        )
        initial = len(issues)
        result["within_limits"] = None
        results[name] = result
        for side, (legs, devices) in sides.items():
            first = paths[legs[0]]
            here = dict(id=name, side=side, net=first["net"], at_mm=first["source"][0]["xy_mm"])
            try:
                measured = analyzer.measure(legs, devices)
                measured.update(
                    steps=spec[side],
                    bare_continuity=not devices,
                    conditional_on_population=bool(devices),
                )
            except Unmeasured as exc:
                result[side] = dict(
                    status="unmeasured", reason=str(exc), steps=spec[side], path_mm=None
                )
                result["status"] = "unmeasured"
                issues.append(dict(here, type="pair_path_unmeasured", reason=str(exc)))
                continue
            result[side] = measured
            for key in ("path_mm", "branch_trace_mm"):
                limit = spec.get("max_" + key)
                if limit is not None and measured[key] > limit + 1e-9:
                    issues.append(dict(here, type="max_" + key, value=measured[key], budget=limit))
        if result["status"] == "unmeasured":
            continue
        pos, neg = result["positive"], result["negative"]
        # A longer planar lane can become the shorter lane once its
        # counterpart's traversed barrel spans are accounted for.
        signed = {
            part: pos[part + "_mm"] - neg[part + "_mm"]
            for part in ("trace", "traversed_barrel", "path")
        }
        result["positive_minus_negative_mm"] = signed
        result["path_delta_mm"] = abs(signed["path"])
        result["via_delta"] = abs(pos["vias"] - neg["vias"])
        for key in ("path_delta_mm", "via_delta"):
            limit = spec["max_" + key]
            if result[key] > limit + 1e-9:
                issues.append(
                    dict(
                        id=name,
                        net=pos["legs"][0]["net"],
                        type="max_" + key,
                        value=result[key],
                        budget=limit,
                    )
                )
        result["within_limits"] = len(issues) == initial
    return results, paired
