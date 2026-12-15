"""Signed, per-foil section observations for the saved-pour advisory.

A face between adjacent cell centers is a measurement of the complete sheet
(pads and traces included). A projected section does not imply either that
the pour alone carries that current or that the two arms have common ends.
"""

import json
import math
from pathlib import Path

import numpy as np

from .paths import native_path, sha

MAX_FACES = 2000000
MAX_SECTIONS = 72
MIN_SHARE = 0.05
DENSITY_RATIO = 2.0
REACH_MM = 6.0


def _targets(field):
    seen = set()
    for row in field["selected_sites"]:
        a = int(row["section_axis"] == "y")
        anchor = row.get("section_anchor_mm", row["at_mm"])
        key = (a, *np.round(anchor, 5))
        if key in seen:
            continue
        seen.add(key)
        yield row, a, anchor


def _shoulder_ratio(layer, site, a, cut, pitch, arm):
    """Compare like through-currents at two adjacent, wider cross sections."""
    b = 1 - a
    if (
        site["type"] != "pour_throat"
        or not arm["absolute_A"]
        or abs(arm["signed_A"]) < 0.9 * arm["absolute_A"]
        or arm["faces"] < 2
    ):
        return None
    if not arm["span_mm"][0] - pitch <= site["at_mm"][b] <= arm["span_mm"][1] + pitch:
        return None
    step = max(3, round(2 * site["width_mm"] / pitch)) * pitch
    baseline = []
    for sign in (-1, 1):
        section = layer[(layer[:, 2] == 1 - a) & (abs(layer[:, a] - cut - sign * step) < 1e-6)]
        section = section[np.argsort(section[:, b])]
        found = []
        for part in np.split(section, np.flatnonzero(np.diff(section[:, b]) > pitch * 1.1) + 1):
            if not len(part) or not part[0, b] - pitch <= site["at_mm"][b] <= part[-1, b] + pitch:
                continue
            signed = float(part[:, 3].sum())
            absolute = float(abs(part[:, 3]).sum())
            if 0.8 <= signed / arm["signed_A"] <= 1.2 and abs(signed) >= 0.9 * absolute:
                found.append(absolute / float(part[:, 5].sum()))
        if len(found) != 1:
            return None
        baseline.append(found[0])
    return (arm["absolute_A"] / arm["supported_mm"]) / max(baseline)


def _section(data, site, a, anchor, cut, pitch, load, layer):
    # Columns are XY, axis (1 for X), signed A, mW, face width and J.
    b = 1 - a
    lines = data[np.argsort(data[:, b])]
    point = site["at_mm"]
    arms = []
    weighted_density = 0.0
    for part in np.split(lines, np.flatnonzero(np.diff(lines[:, b]) > 1.1 * pitch) + 1):
        if not len(part):
            continue
        lo, hi = float(part[0, b]), float(part[-1, b])
        dist = max(lo - anchor[b], anchor[b] - hi, 0.0)
        if dist > REACH_MM:
            continue
        support = site.get("same_component_intervals_mm")
        if support is not None and not any(
            min(hi + pitch / 2, stop) > max(lo - pitch / 2, start) for start, stop in support
        ):
            continue
        weighted_density += float(part[:, 6] @ part[:, 5])
        i = int(np.argmax(part[:, 6]))
        flow = part[:, 3]
        arms.append(
            dict(
                span_mm=[lo, hi],
                signed_A=float(flow.sum()),
                absolute_A=float(abs(flow).sum()),
                supported_mm=float(part[:, 5].sum()),
                loss_mW_per_mm=float(part[:, 4].sum() / pitch),
                peak_A_mm2=float(part[i, 6]),
                peak_mm=part[i, :2].tolist(),
                faces=len(part),
            )
        )
    if not arms:
        return None
    if site["type"] == "pour_throat" and not any(
        x["span_mm"][0] - pitch <= point[b] <= x["span_mm"][1] + pitch for x in arms
    ):
        return None
    basis = dict(
        at_mm=point,
        net=site["net"],
        layer=site["layer"],
        pitch_mm=pitch,
        zone_uuids=site["zone_uuids"],
        native_uuids=site.get("native_uuids", []),
    )
    section = dict(**basis, feature=site["type"], cut_axis="xy"[a], cut_mm=cut, arms=arms)
    section.update({k: site[k] for k in ("width_mm", "gap_mm") if k in site})
    total = sum(p["absolute_A"] for p in arms)
    span = sum(p["supported_mm"] for p in arms)
    significant = max(p["absolute_A"] for p in arms) >= load * MIN_SHARE
    alerts = []
    for arm in arms:
        # Compare peak density to the face-area-weighted mean absolute
        # density on this same foil. Thickness cancels in this ratio.
        share = arm["absolute_A"] / total if total > 0 else None
        arm["absolute_share"] = share
        if share is None:
            continue
        if weighted_density <= 0:
            raise ValueError("positive_current_without_density")
        ratio = arm["peak_A_mm2"] * span / weighted_density
        if not math.isfinite(ratio):
            raise ValueError("nonfinite_section_density")
        arm["peak_to_section_mean"] = float(ratio)
        if not significant:
            continue
        shoulder = _shoulder_ratio(layer, site, a, cut, pitch, arm)
        if shoulder is not None:
            arm["mean_to_shoulders"] = shoulder
        flags = []
        if (
            len(arms) > 1
            and share <= MIN_SHARE
            and arm["supported_mm"] >= max(2 * pitch, 0.10 * span)
            and arm["faces"] >= 3
        ):
            flags.append("low_branch_utilization")
        crowded = (len(arms) > 1 and share >= 0.5 and ratio >= DENSITY_RATIO) or (
            shoulder or 0
        ) >= DENSITY_RATIO
        if crowded and arm["absolute_A"] >= MIN_SHARE * load:
            flags.append("sheet_current_concentration")
        if abs(arm["signed_A"]) <= 0.05 * arm["absolute_A"] and share > 0.05:
            arm["counterflow"] = True
        for rule in flags:
            arm["advisory"] = rule
            alerts.append(
                dict(
                    **basis,
                    type=rule,
                    severity="advisory",
                    cut_mm=cut,
                    cut_axis="xy"[a],
                    arm=arm,
                    site_type=site["type"],
                    observed_absolute_A=total,
                )
            )
    return section, alerts


def measure(net, layer_data, pitch, origin, load, lanes, *, bounds=None):
    if not math.isfinite(load) or load <= 0:
        raise ValueError("positive_sheet_load_required")
    sections = []
    issues = []
    alerts = []
    maxima = []
    for field in lanes["fields"]:
        if field["net"] != net:
            continue
        layer = field["layer"]
        data = layer_data.get(layer)
        if data is None or not len(data):
            issues.append(dict(layer=layer, reason="no_sheet_faces"))
            continue
        peak = data[int(np.argmax(data[:, 6]))]
        maxima.append(
            dict(
                layer=layer,
                net=net,
                peak_mm=peak[:2].tolist(),
                peak_A_mm2=float(peak[6]),
                signed_A=float(peak[3]),
                supported_mm=float(peak[5]),
                axis="x" if peak[2] else "y",
            )
        )
        groups = {}
        for site, a, anchor in _targets(field):
            key = (a, round((anchor[a] - origin[a]) / pitch))
            groups.setdefault(key, []).append((site, anchor))
        if len(groups) > MAX_SECTIONS:
            issues.append(dict(layer=layer, reason="section_budget"))
        for (a, col), targets in list(groups.items())[:MAX_SECTIONS]:
            cut = origin[a] + pitch * col
            subset = data[(data[:, 2] == 1 - a) & (abs(data[:, a] - cut) < 1e-6)]
            for site, anchor in targets:
                if bounds is not None:
                    # Require the transverse neighborhood as well as a complete
                    # observed run. A crop edge is not a physical end of an arm.
                    b = 1 - a
                    if (
                        not bounds[a] <= cut <= bounds[a + 2]
                        or anchor[b] - REACH_MM < bounds[b]
                        or anchor[b] + REACH_MM > bounds[b + 2]
                    ):
                        issues.append(
                            dict(layer=layer, at_mm=site["at_mm"], reason="cropped_section")
                        )
                        continue
                result = _section(subset, site, a, anchor, cut, pitch, load, data)
                if result is None:
                    issues.append(
                        dict(layer=layer, at_mm=site["at_mm"], reason="no_matching_faces")
                    )
                else:
                    section, flags = result
                    if bounds is not None and any(
                        arm["span_mm"][0] - pitch < bounds[b]
                        or arm["span_mm"][1] + pitch > bounds[b + 2]
                        for arm in section["arms"]
                    ):
                        issues.append(dict(layer=layer, at_mm=site["at_mm"], reason="cropped_arm"))
                        continue
                    sections.append(section)
                    alerts.extend(flags)
    unique = {}
    for row in alerts:
        arm = row["arm"]
        key = (row["layer"], row["cut_axis"], row["cut_mm"], tuple(arm["span_mm"]), row["type"])
        unique.setdefault(key, row)
    return dict(
        net=net,
        current_A=load,
        pitch_mm=pitch,
        sections=sections,
        peaks=maxima,
        issues=issues,
        advisories=list(unique.values()),
        status="diagnostic" if sections or maxima else "unassessed",
        basis="Signed sheet links through local cuts including pads and traces. "
        "Low absolute participation is distinct from counterflow. No ampacity or temperature inference.",
        release_authority=False,
    )


def attach_imported(lanes, path, identity, board):
    results = imported(path, identity, board, lanes)
    lanes["fields_by_mode"] = results
    for field in lanes["fields"]:
        for mode in results:
            if field["net"] != mode["net"]:
                continue
            if any(p["layer"] == field["layer"] for p in mode["peaks"]):
                field["electrical_status"] = lanes["electrical_status"] = "diagnostic"
            points = {tuple(s["at_mm"]) for s in mode["sections"] if s["layer"] == field["layer"]}
            for site in field["selected_sites"]:
                if tuple(site["at_mm"]) in points:
                    site["electrical_status"] = "diagnostic"
                    site.setdefault("measured_modes", []).append(mode["mode"])


def imported(path, identity, board, lanes):
    """Accept only an explicitly provided, digest-bound, numeric face export."""
    from cec_thermal2d import _board_geometry
    from cec_thermal_raster_topology import _native_epoch

    profile = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    layers = [board.GetLayerName(lid) for lid in board.GetEnabledLayers().CuStack()]
    if (
        profile.get("format") != "cec.pour-sheets.v1"
        or profile.get("board_sha256") != identity
        or profile.get("layers") != layers
        or not isinstance(profile.get("fields"), list)
        or not 1 <= len(profile["fields"]) <= 8
    ):
        raise ValueError("Expected board and physical layer order of cec.pour-sheets.v1")
    if "native_board_sha256" in profile and profile["native_board_sha256"] != _native_epoch(board):
        raise ValueError("sheet_native_serialization_mismatch")
    x, y, xx, yy = _board_geometry(board)
    results = []
    names = set()
    for spec in profile["fields"]:
        source = native_path(spec["file"], Path(path).parent)
        mode = spec["mode"]
        net = spec["net"]
        if (
            not isinstance(mode, str)
            or not mode
            or not isinstance(net, str)
            or not net
            or (mode, net) in names
            or not any(r["net"] == net for r in lanes["fields"])
        ):
            raise ValueError("missing_or_duplicate_sheet_net_or_mode")
        names.add((mode, net))
        if not isinstance(spec.get("scope"), str) or not spec["scope"].strip():
            raise ValueError("sheet_export_scope_required")
        bounds = spec.get("bounds_mm")
        if bounds is not None and (
            not isinstance(bounds, list)
            or len(bounds) != 4
            or any(type(v) not in (int, float) or not math.isfinite(v) for v in bounds)
            or bounds[0] >= bounds[2]
            or bounds[1] >= bounds[3]
        ):
            raise ValueError("invalid_sheet_export_bounds")
        if (
            source.suffix.lower() != ".npy"
            or source.stat().st_size > MAX_FACES * 64 + 65536
            or sha(source) != spec["sha256"]
        ):
            raise ValueError("sheet_file_limit_or_digest")
        pitch = spec["pitch_mm"]
        load = spec["current_A"]
        if any(
            type(v) not in (int, float) or not math.isfinite(v) or v <= 0 for v in (pitch, load)
        ):
            raise ValueError("bad_sheet_pitch_or_load")
        thickness = np.array(spec["foil_mm"], dtype=float)
        if (
            thickness.shape != (len(layers),)
            or not np.isfinite(thickness).all()
            or np.any(thickness <= 0)
        ):
            raise ValueError("missing_sheet_thickness")
        values = np.load(source, allow_pickle=False, mmap_mode="r")
        if (
            not isinstance(values, np.ndarray)
            or values.dtype != np.float64
            or values.ndim != 2
            or values.shape[1] != 8
            or not 0 < len(values) <= MAX_FACES
            or not np.isfinite(values).all()
        ):
            raise ValueError("expected_finite_N_by_8_float64_sheet")
        lid, xs, ys, axis, amps, mw, width, density = values.T
        if bounds is not None and (
            xs.min() < bounds[0]
            or ys.min() < bounds[1]
            or xs.max() > bounds[2]
            or ys.max() > bounds[3]
        ):
            raise ValueError("sheet_face_outside_export_bounds")
        gx = (xs - x) / pitch - 0.5 * (1 - axis)
        gy = (ys - y) / pitch - 0.5 * axis
        if (
            np.any(lid != np.floor(lid))
            or lid.min() < 0
            or lid.max() >= len(layers)
            or np.any((axis != 0) & (axis != 1))
            or np.any(width <= 0)
            or np.any(width > pitch + 1e-7)
            or np.any(mw < 0)
            or np.any(density < 0)
            or xs.min() < x
            or ys.min() < y
            or xs.max() > xx + pitch
            or ys.max() > yy + pitch
            or np.max(abs(gx - np.rint(gx))) > 1e-6
            or np.max(abs(gy - np.rint(gy))) > 1e-6
        ):
            raise ValueError("invalid_sheet_face_or_grid")
        if not np.allclose(
            abs(amps), width * density * thickness[lid.astype(int)], atol=1e-10, rtol=1e-6
        ):
            raise ValueError("sheet_density_inconsistent_with_thickness")
        indices = np.lexsort((np.rint(gx), np.rint(gy), axis, lid))
        if np.any(
            (np.diff(lid[indices]) == 0)
            & (np.diff(axis[indices]) == 0)
            & (np.diff(np.rint(gx[indices])) == 0)
            & (np.diff(np.rint(gy[indices])) == 0)
        ):
            raise ValueError("duplicate_sheet_face")
        field = measure(
            net,
            {name: values[lid == i, 1:] for i, name in enumerate(layers)},
            pitch,
            (x, y),
            load,
            lanes,
            bounds=bounds,
        )
        if sha(source) != spec["sha256"]:
            raise ValueError("sheet_changed_during_analysis")
        field.update(
            mode=mode,
            source_sha256=spec["sha256"],
            origin_mm=[x, y],
            foil_mm=spec["foil_mm"],
            source="external_signed_faces",
            scope=spec["scope"],
            bounds_mm=bounds,
            mesh_convergence="unverified",
        )
        results.append(field)
    return results


class Capture:
    """Observe standard board solves before truncation. Never use ranked links as a full field."""

    def __init__(self, lanes):
        self.lanes = lanes
        self.runs = {}
        self.nets = {field["net"] for field in lanes.get("fields", [])}

    def __call__(self, net, grid, load, records, sol):
        if net not in self.nets:
            return
        key = (grid.grid_mm, net)
        try:
            self.runs[key] = self._capture(net, grid, load, records, sol)
        except Exception as exc:
            # Lane diagnostics must not alter the field or reuse a preceding iterate.
            self.runs[key] = dict(
                net=net,
                status="unassessed",
                issues=[f"{type(exc).__name__}: {exc}"],
                sections=[],
                advisories=[],
                peaks=[],
                release_authority=False,
            )

    def _capture(self, net, grid, load, records, sol):
        if len(records) != len(sol["links"]) or len(records) > MAX_FACES:
            raise ValueError("incomplete_or_oversize_sheet_inventory")
        names = self.lanes["native_layer_names"]
        counts = {}
        for row in records:
            if row["kind"] == "sheet":
                counts[row["layer"]] = counts.get(row["layer"], 0) + 1
        data = {name: np.empty((count, 7)) for name, count in counts.items()}
        offset = dict.fromkeys(counts, 0)
        for row, (u, v, resistance, _) in zip(records, sol["links"]):
            if row["kind"] != "sheet":
                continue
            name = row["layer"]
            amps = float(sol["V"][u] - sol["V"][v]) / resistance
            if sol["nodes"][v][1] < sol["nodes"][u][1]:
                amps = -amps
            if not math.isclose(abs(amps), row["current_A"], abs_tol=1e-12):
                raise ValueError("signed_sheet_link_mismatch")
            data[name][offset[name]] = (
                row["x_mm"],
                row["y_mm"],
                int(row["orientation"] == "x"),
                amps,
                row["joule_W"] * 1000,
                row["effective_width_mm"],
                row["J_A_per_mm2"],
            )
            offset[name] += 1
        return measure(
            net,
            {names[name]: values for name, values in data.items()},
            grid.grid_mm,
            (grid.xmin, grid.ymin),
            load,
            self.lanes,
        )

    def attach(self, mesh):
        for run in mesh["runs"]:
            fields = []
            if run["usable"]:
                for net in run["currents_A"]:
                    if net not in self.nets:
                        continue
                    data = self.runs.get((run["pitch_mm"], net))
                    if data:
                        fields.append(data)
            run["sheet_observations"] = fields
            run["sheet_status"] = (
                "diagnostic" if any(q["status"] == "diagnostic" for q in fields) else "unassessed"
            )


def queue_rows(fields, mode, converged):
    """One example per site and rule per mode on the finest usable run."""
    seen = set()
    for field in fields:
        for row in field["advisories"]:
            key = (row["layer"], row["net"], tuple(row["at_mm"]), row["type"])
            if key in seen:
                continue
            seen.add(key)
            yield dict(
                row,
                id=mode,
                thermal_grid_convergence_verified=converged,
                local_current_convergence_verified=False,
            )
