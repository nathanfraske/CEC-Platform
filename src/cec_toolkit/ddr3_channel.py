"""Local DDR3 channel sensitivity. Complements the original unloaded byte replay."""

import json
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

import numpy as np

from .bus_slew import schedule
from .bus_transient import build
from .ddr3_aperture import apertures, observe, rails, reference
from .ddr3_load import (
    Boundary,
    finite,
    fixture_center,
    line,
    package_pins,
    series_section,
    simulate,
    switched_load,
)
from .ddr3_slew import Study, checked


def _keys(row, required, optional=()):
    if (
        not isinstance(row, dict)
        or set(row) - set(required) - set(optional)
        or set(required) - row.keys()
    ):
        raise ValueError("invalid_channel_fields:" + ",".join(sorted(required)))


def validate_layout(study, layout):
    _keys(layout, ["basis", "connector", "trunk", "ranks", "signals"])
    if not isinstance(layout["basis"], str) or not layout["basis"].strip():
        raise ValueError("missing_channel_basis")
    count = study.info["controls"]["cs_n"]["mig"]
    if count not in (1, 2) or len(layout["ranks"]) != count:
        raise ValueError("rank_count_mismatch")
    _keys(layout["connector"], ["l_nh", "r_ohm", "c_pf"])
    for spec in [layout["trunk"], *layout["ranks"]]:
        _keys(spec, ["ps", "ohm", "r_ohm"])
        finite(spec["ps"], 0.001, 2000)
        finite(spec["ohm"], 1.0, 250.0)
        finite(spec["r_ohm"], 0, 100)
    signals = layout["signals"]
    pins = study.info["pins"]
    expected = {n for n, p in pins.items() if p["role"] != "DM"}
    if set(signals) != expected:
        raise ValueError("incomplete_module_pin_map")
    for n, binding in signals.items():
        _keys(binding, ["contact", "dram", "delta_ps"])
        if (
            binding["contact"] != pins[n]["contact"]
            or binding["contact"] != study.geometry["legs"][n]["sink"]
            or len(binding["delta_ps"]) != count
        ):
            raise ValueError("module_contact_or_rank_mismatch:" + n)
        for delta, spec in zip(binding["delta_ps"], layout["ranks"]):
            finite(spec["ps"] + finite(delta, -2000, 2000), 0.001, 2000)
    if (
        len(set(v["contact"] for v in signals.values())) != 10
        or {v["dram"] for v in signals.values()} != {"DQS", "DQS#", *(f"DQ{i}" for i in range(8))}
        or [signals[n]["dram"] for n in study.pair] != ["DQS", "DQS#"]
    ):
        raise ValueError("invalid_module_swizzle")


def envelope(t, start, end, ramp):
    """Linear enable weighting as an explicit sensitivity, not an IBIS enable waveform."""
    if not 0 < start - ramp < start < end < end + ramp < t[-1]:
        raise ValueError("enable_window_out_of_range")
    return np.interp(t, [start - ramp, start, end, end + ramp], [0.0, 1.0, 1.0, 0.0])


def launch_offsets(record, study, names, direction, column, plane):
    """Only comparable phase differences belong here. Flight is already in the model."""
    if record is None:
        return dict.fromkeys(names, (0.0, 0.0))
    _keys(
        record,
        [
            "source_sha256",
            "profile",
            "direction",
            "column",
            "board_sha256",
            "plane",
            "includes_flight",
            "offsets_ps",
        ],
    )
    if (
        record["profile"] != study.info["profile"]
        or record["board_sha256"] != study.digests["board"]
        or record["direction"] != direction
        or record["column"] != column
        or record["plane"] != plane
        or record["includes_flight"] is not False
        or not set(names) <= record["offsets_ps"].keys()
    ):
        raise ValueError("launch_calibration_binding")
    result = {}
    for n in names:
        rise, fall = record["offsets_ps"][n]
        result[n] = finite(rise, -200, 200), finite(fall, -200, 200)
    return result


class Channel:
    def __init__(self, study, layout):
        validate_layout(study, layout)
        self.study = study
        self.layout = layout
        self.pins = package_pins(study.memory)
        self.timing = {}

    def _driver(self, role, direction, column, dci, package, phase, fit):
        write = direction == "write"
        alignment = "vtt_half_rail" if write else "mean_midpoint"
        (source, load, edges), key = self.study._models(
            role, direction, column, column, dci, fit, alignment
        )
        if phase == "legacy":
            return source, load, edges, key
        if phase not in ("reference", "alternate") or (not write and phase == "alternate"):
            raise ValueError("invalid_phase_reference")
        ohm = 25 if not write or phase == "alternate" else 50
        index = (key, ohm, None if write else package["pin"])
        if index not in self.timing:
            self.timing[index] = {
                sign: replace(
                    edge,
                    midpoint_ps=fixture_center(source, edge, sign, None if write else package, ohm),
                )
                for sign, edge in edges.items()
            }
        return source, load, self.timing[index], key

    def run(
        self,
        *,
        direction,
        rank,
        data,
        other_odt,
        dci=None,
        column="typ",
        phase="reference",
        fit="raw",
        refine=1,
        pre_ui=2.0,
        post_ui=1.5,
        ramp_ps=80.0,
        odt_window_ui=None,
        vref_mv=None,
        late_ps=(0.0, 0.0),
        package_indices=(1, 1),
        invert=False,
        calibration=None,
        floating_initial_v=None,
    ):
        """Simulate a driven eight-transition burst with a separate receiver for each rank."""
        st = self.study
        count = len(self.layout["ranks"])
        if (
            type(rank) is not int
            or not 0 <= rank < count
            or other_odt not in ("on", "off")
            or (count == 1 and other_odt != "off")
            or direction not in ("read", "write")
            or type(refine) is not int
            or refine not in (1, 2, 4)
            or type(invert) is not bool
            or not isinstance(data, dict)
            or len(data) > 8
            or any(
                n not in st.info["pins"]
                or st.info["pins"][n]["role"] != "DQ"
                or sign not in (-1, 1)
                for n, sign in data.items()
            )
        ):
            raise ValueError("invalid_channel_case")
        if (
            len(late_ps) != 2
            or len(package_indices) != 2
            or any(type(k) is not int or k not in (0, 1, 2) for k in package_indices)
        ):
            raise ValueError("invalid_pair_offsets")
        for v in late_ps:
            finite(v, -100, 100)
        write = direction == "write"
        names = [*st.pair, *data]
        plane = (
            ("fpga_die_vtt50" if write else "dram_ball_vtt25") if phase == "reference" else phase
        )
        offsets = launch_offsets(calibration, st, names, direction, column, plane)
        ui = st.info["ui_ps"]
        rate = st.info["rate"]
        dt = 0.8 / refine
        step = 1.92 / refine
        pre = finite(pre_ui, 1.0, 4.0) * ui
        post = finite(post_ui, 1.0, 4.0) * ui
        ramp = finite(ramp_ps, 10.0, ui / 2)
        start = pre + 3 * ui
        last = start + 7 * ui
        trunk = self.layout["trunk"]
        extent = max(
            sum(r["ps"] for r in st.routes[n])
            + trunk["ps"]
            + self.layout["ranks"][rank]["ps"]
            + self.layout["signals"][n]["delta_ps"][rank]
            for n in names
        )
        stop = last + post + extent + 3 * ui
        if stop / dt > 119990:
            raise ValueError("channel_sample_budget")
        t = np.arange(0.0, stop + dt, dt)
        if odt_window_ui is not None:
            if not write:
                raise ValueError("read_target_cannot_terminate_its_own_drive")
            begin, end = odt_window_ui
            target_gate = envelope(
                t, start + finite(begin, -4, 0) * ui, start + finite(end, 7, 14) * ui, ramp
            )
        else:
            target_gate = np.ones_like(t)
        q = st.cases[direction]["profile"].copy()
        q.update(cell_ps=step, field_step_mm=0.016 / refine, ports=dict(q["ports"]))
        for net in data:
            q["ports"][net] = {"z_ohm": st.geometry["legs"][net]["target_ohm"]}
        ladder, ports = build({}, st.routes, q, 1)
        loss = {}
        terminals = []
        probes = []
        details = {}
        expected = {}
        holds = set(st.info["holds"]) | {
            "module_geometry_and_pin_map_hypothesis",
            "no_board_loss_or_frequency_dependent_loss",
            "fpga_package_pure_delay",
            "linear_enable_no_turnaround",
            "fixed_supply_iv_tables",
            "partial_coupling_only",
            "example_receiver_only",
            "driven_bl8_only",
        }
        if len(data) < 8:
            holds.add("partial_byte_activity")
        if calibration is None:
            holds.add("launch_phase_hypothesis")
        else:
            holds.add("external_launch_offsets_require_review")
        if fit != "raw":
            holds.add("constrained_drive_fit")
        for j, (net, port) in enumerate(zip(names, ports)):
            fpga, contact = port if write else port[::-1]
            role = st.info["pins"][net]["role"]
            binding = self.layout["signals"][net]
            pkg = self.pins[binding["dram"]]
            driver, receiver, edges, key = self._driver(
                role, direction, column, dci, pkg, phase, fit
            )
            pin = st.info["pins"][net]
            flight = pin["package_ps"][package_indices[j] if j < 2 else 1]
            polarity = (1 if j == 0 else -1) if j < 2 else data[net]
            if invert:
                polarity = -polarity
            when = start - (0.5 * ui if write and j >= 2 else 0.0)
            events = []
            for beat in range(8):
                sign = polarity * (-1) ** beat
                center = (
                    when + beat * ui + (late_ps[j] if j < 2 else 0) + offsets[net][int(sign < 0)]
                )
                events.append((center, sign))
            if any(b - a < ui * 0.6 for (a, _), (b, _) in zip(events, events[1:])):
                raise ValueError("launch_alignment_overlap")
            shift = flight if write else 0.0
            weights, tail = schedule(t, [(a + shift, s) for a, s in events], edges)
            gate = envelope(t, when - pre + shift, when + 7 * ui + post + shift, ramp)
            weights *= gate[:, None]
            if tail > 0.05:
                holds.add("drive_kernel_truncation")
            if any(e.k.min() < -0.05 or e.k.max() > 1.05 for e in edges.values()):
                holds.add("nonunit_drive_coefficients")
            if any(w["peak_error_mv"] > 1 for e in st.fits[key].values() for w in e["fixtures"]):
                holds.add("fixture_replay_over_1mv")
            idle = np.zeros_like(weights)
            terminals.append(
                Boundary(fpga, driver if write else receiver, weights if write else idle)
            )
            socket = series_section(ladder, loss, contact, self.layout["connector"])
            tap = line(ladder, loss, socket, trunk, step)
            rank_pins = []
            for index, spec in enumerate(self.layout["ranks"]):
                path = spec | {"ps": spec["ps"] + binding["delta_ps"][index]}
                ball = line(ladder, loss, tap, path, step)
                die = series_section(ladder, loss, ball, pkg, ball=True)
                rank_pins.extend([ball, die])
                if index == rank:
                    distance = path["ps"]
                    if write:
                        model, k = switched_load(receiver, target_gate)
                    else:
                        model, k = driver, weights
                else:
                    # Inactive rank still has pin RLC, C_comp and base clamps.
                    odt = st.info["odt_ohm"]
                    model = st.memory.terminal(f"{role}_34_ODT{odt}_{rate}", column, driving=False)
                    if model.submodel != f"{odt}ohm_ODT_{rate}":
                        raise ValueError("missing_inactive_rank_termination")
                    model, k = switched_load(model, np.full_like(t, float(other_odt == "on")))
                terminals.append(Boundary(die, model, k))
            signals = [fpga, contact, *rank_pins]
            detail = dict(
                driver=driver.name,
                receiver=receiver.name,
                source_vdd_v=driver.vdd,
                receiver_vdd_v=receiver.vdd,
                source_temperature_c=driver.temperature,
                receiver_temperature_c=receiver.temperature,
                fit_key=key,
                tail_delta=tail,
                package_ps=flight,
                dram_pin=package_record(pkg, binding),
                events=events,
                timing_reference_ps={str(s): float(e.midpoint_ps) for s, e in edges.items()},
            )
            details[net] = detail
            probes.extend(signals)
            propagation = sum(r["ps"] for r in st.routes[net]) + flight + trunk["ps"] + distance
            expected[net] = [(a + propagation, s) for a, s in events]
        wave, solver = simulate(
            ladder, loss, terminals, probes, dt, floating_initial_v=floating_initial_v
        )
        if solver["floating_initial_v"] is not None:
            holds.add("assumed_initial_charge")
        rx = {}
        ref = reference(t, vref_mv, start, receiver.vdd / 2)
        for i, net in enumerate(names):
            detail = details[net]
            traces = wave[i * (2 + 2 * count) : (i + 1) * (2 + 2 * count)]
            if write:
                raw = traces[2 + 2 * rank]
                rx[net] = raw
            else:
                raw = traces[0]
                rx[net] = np.interp(t - detail["package_ps"], t, raw)
            vdd = detail["receiver_vdd_v"]
            detail["receiver_rails"] = rails(t, raw, vdd, rate, write)
            if any(rail.get("over_example_limit") for rail in detail["receiver_rails"].values()):
                holds.add("example_rail_limit_exceeded")
            detail["ranges_v"] = {
                key: [float(y.min()), float(y.max())]
                for key, y in zip(
                    [
                        "fpga",
                        "contact",
                        *(f"rank{j}_{site}" for j in range(count) for site in ("ball", "die")),
                    ],
                    traces,
                )
            }
            kind = "leg" if i < 2 else "dq"
            detail["edges"] = observe(t, rx[net] - vdd / 2, expected[net], ui, kind, write=write)
            if i >= 2 and vref_mv is not None:
                detail["moving_reference"] = observe(
                    t, rx[net] - ref, expected[net], ui, kind, write=False
                )
                for row, nom in zip(detail["moving_reference"], detail["edges"]):
                    if not ("hold" in row or "hold" in nom):
                        row["shift_ps"] = row["crossing_ps"] - nom["crossing_ps"]
                    else:
                        holds.add("reference_crossing_unverified")
        pos, neg = st.pair
        middle = [((a + b) / 2, s) for (a, s), (b, _) in zip(expected[pos], expected[neg])]
        strobes = observe(
            t,
            rx[pos] - rx[neg],
            middle,
            ui,
            "dqs",
            write=write,
            common=(rx[pos] + rx[neg]) / 2,
            vdd=receiver.vdd,
        )
        for row, a, b in zip(strobes, details[pos]["edges"], details[neg]["edges"]):
            if not any("hold" in v for v in (row, a, b)):
                row["half_rail_p_minus_n_ps"] = a["crossing_ps"] - b["crossing_ps"]
            if row.get("inside_vix") is False:
                holds.add("outside_example_vix")
        groups = [strobes] + [p["edges"] for p in details.values()]
        if any("hold" in row for group in groups for row in group):
            holds.add("unresolved_receiver_transition")
        if any(row.get("clears_dwell_ceiling") is False for group in groups for row in group):
            holds.add("ac_dwell_requires_review")
        if any(not row.get("clears_dwell_ceiling", True) for row in strobes):
            holds.add("strobe_ac_dwell_unverified")
        for n in data:
            samples = apertures(strobes, details[n]["edges"], rate, None if write else ui / 2)
            details[n]["apertures"] = samples
            for sample in samples:
                holds.update(sample.get("hold", "").split(",") if "hold" in sample else [])
        return dict(
            release_authority=False,
            holds=sorted(holds),
            solver=solver,
            ui_ps=ui,
            dt_ps=dt,
            cell_ps=step,
            field_step_mm=q["field_step_mm"],
            rank=rank,
            plane=plane,
            receiver_plane="dram_ball" if write else "fpga_with_flight",
            pins=details,
            strobe=strobes,
        )


def package_record(pkg, binding):
    return dict(pkg, signal=binding["dram"], contact=binding["contact"])


def mesh_changes(coarse, fine):
    """Compare all declared events. Reject a comparison if a transition is ambiguous."""
    if any(coarse[k] != 2 * fine[k] for k in ("dt_ps", "cell_ps", "field_step_mm")):
        raise ValueError("mesh_ratio")
    if coarse["pins"].keys() != fine["pins"].keys():
        raise ValueError("mesh_net_set")
    peaks = {}

    def delta(k, x, y):
        peaks[k] = max(peaks.get(k, 0.0), abs(x - y))

    def edges(a, b):
        if len(a) != 8 or len(b) != 8:
            raise ValueError("incomplete_mesh_history")
        for x, y in zip(a, b):
            if (
                "hold" in x
                or "hold" in y
                or x["sign"] != y["sign"]
                or x["expected_ps"] != y["expected_ps"]
            ):
                raise ValueError("mesh_crossing_unresolved")
            for k in (
                "crossing_ps",
                "half_rail_p_minus_n_ps",
                "common_mode_v",
                "differential_v_ns",
                "setup_chord_v_ns",
                "hold_chord_v_ns",
                "shift_ps",
            ):
                if k in x or k in y:
                    delta(k, x[k], y[k])
            for k in (
                "inside_vix",
                "setup_needs_tangent",
                "hold_needs_tangent",
                "clears_dwell_ceiling",
            ):
                if x.get(k) != y.get(k):
                    peaks["threshold_class_changed"] = True

    edges(coarse["strobe"], fine["strobe"])
    for n, p in coarse["pins"].items():
        q = fine["pins"][n]
        edges(p["edges"], q["edges"])
        if "moving_reference" in p:
            edges(p["moving_reference"], q["moving_reference"])
        for side in ("above", "below"):
            a = p["receiver_rails"][side]
            b = q["receiver_rails"][side]
            for k in ("peak_v", "largest_area_v_ps"):
                delta(k, a[k], b[k])
    return peaks


def _records(path, request):
    records = {}
    for name, entry in request.get("calibrations", {}).items():
        _keys(entry, ["offsets", "source"])
        record = json.loads(checked(entry["offsets"], path.parent))
        source = checked(entry["source"], path.parent)
        if not source or record["source_sha256"] != sha256(source).hexdigest():
            raise ValueError("launch_evidence_hash_mismatch")
        records[name] = record
    return records


def batch(study, request_path, *, mig=None):
    raw = request_path.read_bytes()
    request = json.loads(raw)
    _keys(request, ["board_sha256", "profile", "layout", "cases"], ["calibrations", "spd"])
    if (
        request["board_sha256"] != study.digests["board"]
        or request["profile"] != study.info["profile"]
    ):
        raise ValueError("stale_channel_profile")
    channel = Channel(study, request["layout"])
    spd = None
    if "spd" in request:
        from .ddr3_spd import check_spd

        if mig is None or sha256(mig).hexdigest() != study.digests["mig"]:
            raise ValueError("stale_mig")
        spd = check_spd(
            checked(request["spd"], request_path.parent), mig, study.info["controls"]["cs_n"]["mig"]
        )
    records = _records(request_path, request)
    cases = request["cases"]
    if not isinstance(cases, dict) or not 1 <= len(cases) <= 128:
        raise ValueError("channel_batch_budget")
    groups = {}
    shots = {}
    for label, spec in cases.items():
        config = spec.copy()
        grade = config.pop("refine", 1)
        group = groups.setdefault(json.dumps(config, sort_keys=True), {})
        if grade in group:
            raise ValueError("duplicate_channel_case")
        group[grade] = label
        if "calibration" in config:
            config["calibration"] = records[config["calibration"]]
        try:
            r = channel.run(**config, refine=grade)
        except (ValueError, np.linalg.LinAlgError) as error:
            r = dict(release_authority=False, holds=[str(error)])
        shots[label] = dict(config=spec, result=r)
    comparisons = []
    for group in groups.values():
        for scale in (1, 2):
            if scale not in group or scale * 2 not in group:
                continue
            a, b = group[scale], group[scale * 2]
            row = dict(coarse=a, fine=b)
            try:
                row["max_absolute_change"] = mesh_changes(shots[a]["result"], shots[b]["result"])
            except (ValueError, KeyError) as exc:
                row["hold"] = "unresolved_mesh:" + str(exc)
            comparisons.append(row)
    report = study.report()
    for mod in ("ddr3_spd", "ddr3_load", "ddr3_aperture", "ddr3_channel"):
        report["code_sha256"][mod] = sha256(
            Path(__file__).with_name(mod + ".py").read_bytes()
        ).hexdigest()
    return dict(
        report,
        spd=spd,
        spd_status="checked_geometry_and_speed" if spd else "missing_module_spd",
        layout=request["layout"],
        request_sha256=sha256(raw).hexdigest(),
        cases=shots,
        mesh_comparisons=comparisons,
        calibrations=records,
    )


def main():
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inputs", type=Path)
    parser.add_argument("experiment", type=Path)
    args = parser.parse_args()
    study = Study(args.inputs)
    mig = checked(json.loads(args.inputs.read_bytes())["files"]["mig"], args.inputs.parent)
    print(json.dumps(batch(study, args.experiment, mig=mig), indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
