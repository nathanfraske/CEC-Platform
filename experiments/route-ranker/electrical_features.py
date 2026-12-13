"""Cheap, pre-solve observations for the electrical proposal ranker."""

import numpy as np

from geometry import FEATURES as GEOMETRY


ROLES = ("rf", "pair", "decoupling", "power", "ordinary")
CONTEXT = (
    "frequency_ghz", "relative_trace_width", "relative_pair_gap", "relative_aggressor_gap",
    "coupled_exposure_mm", "modeled_line_mm", "guarded_fraction", "transition_count",
    "via_stub_mm", "declared_delay_offset_ps", "unpaired_mm", "reference_gap_mm", "stitch_gap_mm",
    "return_loss_budget_db", "crosstalk_budget_db", "skew_budget_ps", "impedance_budget_pct",
    "connection_length_mm", "conductor_width_mm", "copper_mm", "load_current_a",
    "supply_vias", "mount_inductance_nh", "loop_source_nh", "effective_capacitance_uf",
    "source_resistance_mohm", "cap_esr_mohm", "cap_esl_nh", "driver_ohm", "load_pf",
    "rise_time_ns", "voltage_drop_budget_mv", "impedance_budget_mohm", "timing_budget_ns",
)
FEATURES = (*GEOMETRY, *ROLES, *CONTEXT)


def encode(geometry, route):
    role = route["kind"]
    if role not in ROLES or len(geometry) != len(GEOMETRY):
        raise ValueError("Electrical proposal requires an explicit role and the native geometry features")
    data = dict.fromkeys(CONTEXT, 0.)
    limits = route["limits"]

    def limit(key):
        return limits.get(key, {}).get("value", 0.)

    data["frequency_ghz"] = route.get("frequency_hz", (0., 0.))[1] * 1e-9
    if role in ("pair", "rf"):
        lines = [row for row in route["sections"] if "stack" in row]
        dominant = max(lines, key=lambda row: row["length_mm"])
        strips = dominant["strips_mm"]
        height = sum(d[0] for d in dominant["stack"]["below"])
        length = sum(row["length_mm"] for row in lines)
        split = route.get("unpaired_mm", 0.)
        lead = 2 if role == "pair" else 1
        vias = [row for row in route["sections"] if "via" in row]
        data.update(
            relative_trace_width=(strips[0][1] - strips[0][0])/height,
            relative_pair_gap=(strips[1][0] - strips[0][1])/height if role == "pair" else 0.,
            relative_aggressor_gap=(strips[lead][0] - strips[lead-1][1])/height,
            coupled_exposure_mm=route.get("co_run_mm", length), modeled_line_mm=length,
            guarded_fraction=sum(row["length_mm"] for row in lines if row.get("guards_mm"))/length,
            transition_count=sum(row.get("count", 1) for row in vias),
            via_stub_mm=sum(row["via"].get("stub_mm", 0.)*row.get("count", 1) for row in vias),
            declared_delay_offset_ps=max(abs(route.get("pcb_skew_ps", 0.) + p)
                                         for p in route.get("package_skew_ps", [0., 0.])),
            unpaired_mm=split, reference_gap_mm=route.get("return_gap_mm", 0.),
            stitch_gap_mm=route.get("stitch_gap_mm", 0.),
            return_loss_budget_db=limit("return_loss_db"), crosstalk_budget_db=limit("crosstalk_db"),
            skew_budget_ps=limit("skew_ps"), impedance_budget_pct=limit("impedance_error_pct"),
        )
    elif role == "decoupling":
        data.update(
            connection_length_mm=route.get("mount_length_mm", 0.), mount_inductance_nh=route["mount_nh"],
            loop_source_nh=route["source_nh"], effective_capacitance_uf=route["effective_uf"],
            source_resistance_mohm=route["source_mohm"], cap_esr_mohm=route["cap_esr_mohm"]+route["mount_mohm"],
            cap_esl_nh=route["cap_esl_nh"], impedance_budget_mohm=limit("peak_z_mohm"),
            voltage_drop_budget_mv=limit("dc_drop_mv"), load_current_a=route["step_a"],
        )
    elif role == "power":
        lengths, widths, thickness = zip(*route["runs_mm"])
        data.update(connection_length_mm=sum(lengths), conductor_width_mm=min(widths), copper_mm=min(thickness),
                    load_current_a=route["current_a"],
                    supply_vias=sum(row["parallel"] for row in route["via_banks"]),
                    voltage_drop_budget_mv=limit("drop_mv"))
    else:
        data.update(connection_length_mm=route["length_mm"], transition_count=route["via_count"],
                    driver_ohm=route["driver_ohm"], load_pf=route["load_pf"],
                    rise_time_ns=route["source_edge_ns"], timing_budget_ns=limit("threshold_ns"))
    values = np.asarray([*geometry, *(float(role == key) for key in ROLES), *data.values()], dtype=np.float32)
    if not np.isfinite(values).all():
        raise ValueError("Candidate descriptors must be finite")
    return values


def infer(values, weights):
    """Use the trained proposal ranker without requiring PyTorch."""
    if tuple(weights["features"]) != FEATURES:
        raise ValueError("Weights do not match the electrical feature schema")
    x = np.clip((values - weights["mean"]) / weights["scale"], -8., 8.)
    for i in range(3):
        x = x @ weights[f"weight{i}"].T + weights[f"bias{i}"]
        if i < 2:
            x = np.maximum(x, 0.)
    return x[..., 0]
