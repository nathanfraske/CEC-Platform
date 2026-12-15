"""Put electrical faults before cleanup and group repeated witnesses for navigation."""

from collections import defaultdict
import csv
import json

ORDER = (
    "native",
    "intent",
    "pour",
    "thermal",
    "return",
    "route",
    "fabrication",
    "low_speed",
    "contour",
    "craft",
)


def native_measurement(issue):
    """Distinguish clearances on the same pair and changes in pad partitions."""
    if issue["type"] == "drc_error":
        return issue["description"]
    if issue["type"] == "separate_pad_groups":
        return sorted(sorted(p["uuid"] for p in group) for group in issue["contact_groups"])
    return None


def native_issues(out):
    """Use KiCad connectivity, never a net guessed from a localized DRC description."""
    groups = json.loads((out / "connectivity.json").read_text())["open_contacts"]
    for net, components in groups.items():
        yield dict(
            net=net,
            type="separate_pad_groups",
            contact_groups=components,
            native_uuids=[p["uuid"] for group in components for p in group],
            at_mm=components[0][0]["at_mm"],
        )
    # DRC includes track-only opens and errors which do not split any pad bank.
    for item in json.loads((out / "drc.json").read_text())["violations"]:
        if item.get("severity") != "error":
            continue
        objects = item.get("items", [])
        pos = objects[0].get("pos", {}) if objects else {}
        yield dict(
            type="drc_error",
            id=item.get("type"),
            description=item.get("description"),
            at_mm=[pos["x"], pos["y"]] if {"x", "y"} <= pos.keys() else None,
            native_uuids=[ob["uuid"] for ob in objects if ob.get("uuid")],
            items=objects,
        )


def order(row):
    return (
        row["priority"],
        ORDER.index(row["group"]) if row["group"] in ORDER else len(ORDER),
        not row["roles"],
        row["rule"] == "native_findings",
        row["net"],
        row["site"],
        row["id"],
    )


def _bend_runs(rows):
    """Join successive bends only when they share an actual section of track."""
    owners = {}
    parent = {}

    def root(key):
        while parent[key] != key:
            parent[key] = parent[parent[key]]
            key = parent[key]
        return key

    for row in rows:
        if row["rule"] != "abrupt_bend":
            continue
        key = row["id"]
        parent[key] = key
        for track in row["native_ids"]:
            section = (row["net"], row["layer"], track)
            member = owners.setdefault(section, key)
            parent[root(key)] = root(member)
    return {key: root(key) for key in parent}


def group_actions(rows):
    """Retain every queue ID when grouping a physical site or a reference check."""
    bends = _bend_runs(rows)
    batches = defaultdict(list)
    for row in rows:
        item = row["evidence"]
        rule = row["rule"]
        if rule == "abrupt_bend":
            key = (rule, bends[row["id"]])
        elif rule in ("drill_to_copper_below_floor", "drill_web_below_floor"):
            hole = item["source"]
            key = (rule, hole["uuid"], tuple(hole["at_mm"]), item["basis"])
        elif "drill" in item and "bore" in item and item["drill"]["drill_kind"] == "via":
            key = (
                rule,
                row["priority"],
                row["layer"],
                item["land"]["owner_uuid"],
                item["same_net"],
                item["filled_and_capped"],
                item["zone_support"],
            )
        elif rule == "reference_anchor_open":
            key = (rule, item["return_group"], item["reference"][1])
        elif rule == "projected_reference_gap":
            key = (rule, row["net"], row["layer"], tuple(item["reference"]))
        else:
            key = (row["id"],)
        batches[key].append(row)
    for batch in batches.values():
        first = batch[0]
        info = first["evidence"]
        group = first["group"]
        if first["rule"] == "abrupt_bend":
            angles = [r["evidence"]["turn_deg"] for r in batch]
            detail = f"Largest turn {max(angles):.1f}° along this run."
        elif first["rule"] == "acute_departure":
            detail = f"Minimum departure {info['min_departure_deg']:.1f}°."
        elif first["rule"] in ("drill_to_copper_below_floor", "drill_web_below_floor"):
            worst = min((r["evidence"] for r in batch), key=lambda item: item["margin_mm"])
            detail = (
                f"{worst['basis']} check. Gap {worst['gap_mm']:.4f} mm "
                f"against a {worst['floor_mm']:.4f} mm floor on the tightest pair."
            )
        elif len(batch) > 1 and "drill" in info and "bore" in info:
            detail = f"{len(batch)} via and land pairs. First pair {info['id']}."
        elif first["rule"] == "planar_loop" and "saved_fill" in info:
            fill = info["saved_fill"]
            support = {
                "no_same_net_zone": "No same-net zone on this foil.",
                "empty_saved_fill": "No saved same-net fill.",
                "clear_of_saved_fill": "The pocket is clear of saved same-net fill.",
                "covered": "Saved fill covers the pocket. Review the parallel route.",
                "unknown": "Resolve missing or invalid fill before assessing this pocket.",
                "coverage_unproved": "Check the local fill boundary.",
            }[fill["status"]]
            if "uncovered_interior" in fill:
                support = "An interior region is clear of saved same-net fill."
            pads = ", ".join(info["pads"][:4])
            detail = (
                f"{pads} {info['enclosed_area_mm2']:.6f} mm² in explicit routing. {support}".strip()
            )
        elif "contact_geometry" in info:
            contact = info["contact_geometry"]
            if contact["collinear_retrace_mm"]:
                detail = f"Collinear retrace of {contact['collinear_retrace_mm']:.6f} mm."
            elif contact["centerlines_meet"]:
                detail = f"Shared projected run of {contact['projected_run_mm']:.6f} mm."
            else:
                detail = (
                    f"Axis separation {contact['axis_gap_mm']:.6f} mm. "
                    f"Radial cap overlap {contact['cap_overlap_mm']:.6f} mm."
                )
        elif first["rule"] == "interlayer_series_foldback":
            terminals = [
                ", ".join(sorted({entry["pad"] for entry in side}))
                for side in info["terminal_witnesses"]
            ]
            detail = (
                f"{info['combined_length_mm']:.3f} mm combined across both legs. "
                f"Cut separates {terminals[0]} from {terminals[1]}."
            )
        elif first["rule"] == "separate_pad_groups":
            contacts = info["contact_groups"]
            pins = ", ".join(p["pin"] for p in contacts[0][:4])
            detail = f"{len(contacts)} disconnected groups. Start with {pins}."
        elif first["rule"] == "native_findings":
            detail = f"Native checks reported {info['opens']} unconnected items."
        elif first["rule"] == "drc_error":
            detail = info["description"]
        elif first["rule"] == "reference_anchor_open":
            detail = (
                f"Check the {info['return_group']} return between "
                + ", ".join(info["anchor_pins"])
                + "."
            )
        elif first["rule"] == "projected_reference_gap":
            detail = f"{info['total_gap_mm']:.3f} mm cumulative gap over {info['reference'][1]} on {info['reference'][0]}."
        elif first["rule"] == "pour_throat":
            detail = f"Advisory. {info['width_mm']:.4f} mm separating throat on saved fill."
        elif first["rule"] == "pour_lane_interruption":
            detail = f"Advisory. Local gap of {info['gap_mm']:.4f} mm despite a connected fill."
        elif first["rule"] in ("low_branch_utilization", "sheet_current_concentration"):
            arm = info["arm"]
            detail = (
                f"Advisory. {info['id']} at {info['cut_axis']}={info['cut_mm']:.4f} mm. "
                f"{arm['signed_A']:.4g} A net, {arm['absolute_A']:.4g} A absolute, "
                f"{arm['peak_A_mm2']:.4g} A/mm² peak on a {info['pitch_mm']:g} mm grid."
            )
        elif group == "thermal":
            reasons = info["issues"] or list(set(info["dropped"].values())) or info["mesh_errors"]
            detail = " ".join([info["id"], info["field_status"], *sorted(reasons)[:3]])
        else:
            detail = " ".join(str(info[k]) for k in ("id", "reason") if info.get(k))
        yield dict(
            priority=first["priority"],
            group=group,
            rule=first["rule"],
            nets=sorted({q["net"] for q in batch if q["net"]}),
            layers=sorted({q["layer"] for q in batch if q["layer"]}),
            detail=detail,
            advisory_only=bool(first.get("advisory_only")),
            action=first["action"],
            xy_mm=first["xy_mm"],
            protected=any(q["protected"] for q in batch),
            witness_count=len(batch),
            target_ids=[q["id"] for q in batch],
        )


def safe(value):
    if isinstance(value, (list, dict)):
        return json.dumps(value, allow_nan=False)
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def write_table(path, columns, rows):
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(columns)
        for row in rows:
            writer.writerow([safe(row.get(k)) for k in columns])
