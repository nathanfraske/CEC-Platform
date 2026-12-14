"""Resolve selected physical pads on the exact received board. Never infer loads from names."""

from collections import defaultdict
import math

from .intent_flow import fields, names, number, require

SIGNAL = {"sense", "clock", "differential", "signal", "control", "low_speed"}
TRANSPORT = {"power", "return"}
ROLES = SIGNAL | TRANSPORT | {"kelvin", "bypass", "guard"}


def uid(item):
    from cec_thermal_terminal_selection import scoped_pad_id

    return scoped_pad_id(item) if item.GetClass() == "PAD" else item.m_Uuid.AsString()


def _position(pad):
    p = pad.GetPosition()
    return [p.x / 1e6, p.y / 1e6]


def inventory(board):
    layers = {lid: board.GetLayerName(lid) for lid in board.GetEnabledLayers().CuStack()}
    nets = defaultdict(list)
    by_id = {}
    selectors = defaultdict(list)
    for fp in board.GetFootprints():
        ref = fp.GetReference()
        for pad in fp.Pads():
            net = pad.GetNetname()
            if not net or net.startswith("unconnected-"):
                continue
            key = ref + "." + pad.GetNumber()
            identity = uid(pad)
            require(identity not in by_id, "Duplicate native pad UUID")
            row = dict(
                ref=ref,
                pad=pad.GetNumber(),
                selector=key,
                uuid=identity,
                net=net,
                layers=[name for lid, name in layers.items() if pad.FlashLayer(lid)],
                xy_mm=_position(pad),
            )
            by_id[identity] = pad
            nets[net].append(row)
            selectors[key].append(row)
            selectors[identity].append(row)
            selectors[pad.m_Uuid.AsString()].append(row)
    return list(layers.values()), dict(nets), by_id, selectors


def _kelvin(board, k, row, native):
    from cec_kelvin_copper_cut import audit

    a, b = (native[row[side][0]["uuid"]] for side in ("source", "sink"))
    force = [native[contact["uuid"]] for contact in row["force"]]
    cut = audit(board, a, b, force)
    # Require a continuous track path on the declared foil. An underlying
    # pour or another foil may pass native connectivity but cannot satisfy it.
    foil = row["layer"]
    conn = k.CONNECTIVITY_DATA()
    conn.Add(a)
    conn.Add(b)
    for track in board.GetTracks():
        if (
            not isinstance(track, k.PCB_VIA)
            and track.GetNetname() == row["net"]
            and board.GetLayerName(track.GetLayer()) == foil
        ):
            conn.Add(track)
    reaches = uid(b) in {uid(item) for item in conn.GetConnectedItems(a)}
    return dict(cut=cut, same_foil_track_path=reaches)


def _route_metrics(board, k, nets):
    from .signal_graph import via_only_routes

    groups = {
        net: dict(traces=0, vias=0, total_mm=0.0, layers=set(), widths_mm=set()) for net in nets
    }
    barrels = defaultdict(list)
    for item in board.GetTracks():
        v = groups.get(item.GetNetname())
        if v is None:
            continue
        if isinstance(item, k.PCB_VIA):
            v["vias"] += 1
            barrels[item.GetNetname()].append(item)
        else:
            v["traces"] += 1
            v["layers"].add(board.GetLayerName(item.GetLayer()))
            v["widths_mm"].add(item.GetWidth() / 1e6)
            v["total_mm"] += item.GetLength() / 1e6
    for v in groups.values():
        for field in ("layers", "widths_mm"):
            v[field] = sorted(v[field])
    candidates = {
        n: vias[0] for n, vias in barrels.items() if len(vias) == 1 and not groups[n]["traces"]
    }
    for net, proof in via_only_routes(board, k, candidates).items():
        groups[net]["via_only"] = proof
    return groups


def _contacts(entries, selectors, net, name):
    """A bank requests every physical land of one exact, repeated pin."""
    require(isinstance(entries, list) and entries, "Terminal list required for " + name)
    for entry in entries:
        if isinstance(entry, dict):
            fields(entry, "bank count", name)
            pin, count = entry.get("bank"), entry.get("count")
            require(type(count) is int and count >= 2, "Expected a repeated pad count")
        else:
            pin, count = entry, 1
        require(isinstance(pin, str) and pin.strip(), "Invalid terminal in " + name)
        matches = selectors.get(pin, ())
        if count == 1:
            require(
                len(matches) == 1 and matches[0]["net"] == net,
                f"{name}: expected exactly one native {pin} on {net}",
            )
        else:
            require(
                len(matches) == count
                and all(r["selector"] == pin and r["net"] == net for r in matches)
                and len({r["uuid"].split("/")[0] for r in matches}) == 1,
                f"{name}: repeated pin bank changed at {pin}",
            )
        yield from sorted(matches, key=lambda r: r["uuid"])


def _signal_jumpers(board, pads, native, selectors, reached, copper):
    """Traverse only explicit jumper groups on fitted components on this signal.

    Each numbered terminal must select one physical pad on this exact net.
    Re-enter the copper graph at each new terminal, never at every same-net pad.
    """
    from cec_component_jumper_metadata import read_native

    by_ref = defaultdict(dict)
    for pad in pads:
        if len(selectors[pad["selector"]]) == 1:
            by_ref[pad["ref"]][pad["pad"]] = pad["uuid"]
    refs = {ref for ref, numbers in by_ref.items() if len(numbers) >= 2}
    groups = []
    for ref, declaration in read_native(board, refs=refs).items():
        for numbers in declaration["groups"]:
            if not set(numbers) <= by_ref[ref].keys():
                continue
            ids = [by_ref[ref][n] for n in numbers]
            if native[ids[0]].GetParentFootprint().IsDNP():
                continue
            groups.append(dict(ref=ref, pins=list(numbers), pad_uuids=ids))
    links = []
    while True:
        before = len(reached)
        for group in groups:
            ids = set(group["pad_uuids"])
            if ids & reached and not ids <= reached:
                links.append(group)
                for key in sorted(ids - reached):
                    reached.update(copper(key))
        if len(reached) == before:
            return links


def bind(board, data, inventory_data):
    """Return records for the review, not native objects or implied plane connectivity."""
    import pcbnew as k

    layers, nets, native, selectors = inventory_data
    foil_names = {board.GetLayerName(i): k.LayerName(i) for i in board.GetEnabledLayers().CuStack()}
    connections = data.get("connections")
    require(isinstance(connections, dict) and connections, "Named functional connections required")
    issues, pours, paths = [], [], {}
    conn = k.CONNECTIVITY_DATA()
    for obj in [*board.GetFootprints(), *board.GetTracks(), *board.Zones()]:
        conn.Add(obj)

    def copper(key):
        return {key} | {
            uid(i) for i in conn.GetConnectedItems(native[key]) if i.GetClass() == "PAD"
        }

    roles = defaultdict(set)
    for name, spec in connections.items():
        require(isinstance(name, str) and name.strip(), "Connection ID required")
        fields(
            spec,
            "net role source sink source_layers sink_layers pour force layer max_span_mm "
            "priority protect allow_trim",
            name,
        )
        net, role = spec.get("net"), spec.get("role")
        require(role in ROLES and net in nets, f"Unknown role or net at {name}")
        roles[net].add(role)
        priority = spec.get("priority", 1 if role != "low_speed" else 2)
        require(type(priority) is int and priority in (1, 2), "Priority must be 1 or 2")
        for option in ("protect", "allow_trim"):
            require(type(spec.get(option, False)) is bool, f"Invalid {name}.{option}")
        require(
            not spec.get("allow_trim")
            or (not spec.get("protect") and role in ("signal", "low_speed", "control")),
            f"Automatic trim is unsuitable for {name}",
        )
        row = dict(spec, id=name, priority=priority)
        used = set()
        if role != "kelvin":
            require(
                "force" not in spec and "layer" not in spec, f"Unexpected Kelvin fields in {name}"
            )
        for side in ("source", "sink", "force") if role == "kelvin" else ("source", "sink"):
            contacts = []
            faces = spec.get(side + "_layers")
            if faces is not None:
                names(faces, name + "." + side + "_layers")
                require(set(faces) <= foil_names.keys(), f"Unknown contact foil on {name}")
                row[side + "_layers"] = [foil_names[face] for face in faces]
            for pad in _contacts(spec.get(side), selectors, net, name):
                pin = pad["selector"]
                require(
                    pad["uuid"] not in used and pad["layers"],
                    f"{name}: aliased or missing contact {pin}",
                )
                require(
                    faces is None or set(faces) <= set(pad["layers"]),
                    f"{name}: missing face on {pin}",
                )
                used.add(pad["uuid"])
                contacts.append(pad)
            row[side] = contacts
        if role in TRANSPORT:
            from cec_thermal_terminal_selection import transport_pads

            _, ignored = transport_pads([native[identity] for identity in used])
            require(not ignored, f"{name}: measurement or control pin assigned transport current")
        first = row["source"][0]
        reached = copper(first["uuid"])
        row["native_continuity"] = used <= reached
        row["copper_unreached"] = sorted(used - reached)
        row["jumper_links"] = []
        if role in SIGNAL and not row["native_continuity"]:
            row["jumper_links"] = _signal_jumpers(
                board, nets[net], native, selectors, reached, copper
            )
        missing = sorted(used - reached)
        row["intent_continuity"] = not missing
        info = dict(id=name, net=net, role=role, at_mm=first["xy_mm"], native_uuids=sorted(used))
        if missing:
            issues.append(dict(info, type="intent_open", missing=missing))
        row["span_mm"] = max(
            math.dist(a["xy_mm"], b["xy_mm"]) for a in row["source"] for b in row["sink"]
        )
        if "max_span_mm" in spec and row["span_mm"] > number(
            spec["max_span_mm"], name, positive=True
        ):
            issues.append(
                dict(info, type="placement_span", value=row["span_mm"], budget=spec["max_span_mm"])
            )
        if role == "kelvin":
            require(
                len(row["source"]) == len(row["sink"]) == 1 and spec.get("layer") in layers,
                f"{name}: Kelvin requires one pickup, one sense pin and the sense layer",
            )
            row["isolation"] = _kelvin(board, k, row, native)
            cut = row["isolation"]["cut"]
            if not cut["complete"] or cut["ok"] is not True:
                issues.append(
                    dict(
                        info,
                        type="kelvin_bypass" if cut["ok"] is False else "kelvin_unverified",
                        reason=cut["reason"],
                    )
                )
            if not row["isolation"]["same_foil_track_path"]:
                issues.append(dict(info, type="kelvin_layer_path", layer=spec["layer"]))
        if "pour" in spec:
            pour = spec["pour"]
            fields(pour, "layer min_neck_mm min_fill_fraction", name + ".pour")
            require(pour.get("layer") in layers, f"Unknown pour foil in {name}")
            for i, a in enumerate(row["source"]):
                for j, b in enumerate(row["sink"]):
                    pours.append(
                        dict(
                            pour,
                            id=f"{name}/{i + 1}/{j + 1}",
                            net=net,
                            source={"uuid": a["uuid"]},
                            sink={"uuid": b["uuid"]},
                        )
                    )
        paths[name] = row
    transport = {
        p["uuid"] for r in paths.values() if r["role"] in TRANSPORT for p in r["source"] + r["sink"]
    }
    for row in paths.values():
        if row["role"] == "kelvin":
            require(
                row["sink"][0]["uuid"] not in transport, "A Kelvin sense pin cannot transport load"
            )
            # Where a net is also used by a loop, the cut must include all of its other force terminals.
            contacts = {p["uuid"] for p in row["source"] + row["force"]}
            require(
                {uid(p) for p in (native[u] for u in transport) if p.GetNetname() == row["net"]}
                <= contacts,
                f"{row['id']}: Kelvin cut omits a declared force contact",
            )
    for net, tags in roles.items():
        require(not (TRANSPORT <= tags), f"{net}: positive and return current share a net")
    metrics = _route_metrics(board, k, roles)
    pairs = data.get("pairs", {})
    require(isinstance(pairs, dict), "Pairs must be named")
    from .signal_paths import ordered_pairs

    ordered = {
        name: pair
        for name, pair in pairs.items()
        if isinstance(pair, dict) and "members" not in pair
    }
    comparison, paired = ordered_pairs(board, k, inventory_data, data, paths, ordered, issues)
    for name, pair in pairs.items():
        if name in ordered:
            continue
        fields(pair, "members max_total_delta_mm max_via_delta", name)
        members = names(pair.get("members"), name)
        require(
            len(members) == 2
            and all(p in paths and paths[p]["role"] == "differential" for p in members)
            and not paired.intersection(members),
            f"Invalid differential pair {name}",
        )
        paired.update(members)
        pos, neg = [paths[key]["net"] for key in members]
        require(pos != neg, f"Aliased pair {name}")
        p, n = metrics[pos], metrics[neg]
        delta = abs(p["total_mm"] - n["total_mm"])
        vias = abs(p["vias"] - n["vias"])
        comparison[name] = dict(members=members, total_length_delta_mm=delta, via_delta=vias)
        require(type(pair.get("max_via_delta")) is int, "Integer via delta required")
        if delta > number(pair.get("max_total_delta_mm"), name) + 1e-9 or vias > number(
            pair["max_via_delta"], name
        ):
            issues.append(
                dict(id=name, net=pos, type="pair_geometry", value=[delta, vias], other_net=neg)
            )
    require(
        paired == {n for n, r in paths.items() if r["role"] == "differential"},
        "Every differential path needs a pair budget",
    )
    return paths, pours, issues, metrics, comparison
