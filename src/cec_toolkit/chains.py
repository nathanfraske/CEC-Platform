"""Measure a pair through named series-component lands and explicit terminal delay intervals."""

import json
import math

from .paths import native_path


def measure(workspace, args, out):
    from cec_bus_routing import NativeFlight, corners

    path = native_path(args["board"], workspace)
    profile = json.loads(native_path(args["profile"], workspace).read_text())
    sections = json.loads(native_path(args["sections"], workspace).read_text())
    if profile.get("format") != "cec-series-flight-1" or not profile.get("pairs"):
        raise ValueError("Supply a cec-series-flight-1 profile with named P/N pairs")
    channels = {}
    for name, pair in profile["pairs"].items():
        for side in ("P", "N"):
            route = pair[side]["segments"]
            if not route:
                raise ValueError(f"{name} {side} needs at least one native segment")
            for a, b in zip(route, route[1:]):
                ref, pin = a["sink"].rsplit(".", 1)
                next_ref, next_pin = b["source"].rsplit(".", 1)
                if ref != next_ref or pin == next_pin or a["net"] == b["net"]:
                    raise ValueError(
                        f"{name} {side}: adjacent legs must cross two distinct lands of the same series part"
                    )
            channels[name + ":" + side] = {"target_ohm": pair["target_ohm"], "legs": route}
    flight = NativeFlight(path, {**profile, "channels": channels}, sections)
    result = {}
    for name, pair in profile["pairs"].items():
        legs = {}
        for side in ("P", "N"):
            authored = pair[side]
            traces = []
            for part in authored["segments"]:
                data, _ = flight.trace(part)
                traces.append(data)
            good = all(s["status"] == "ok" for s in traces)
            planar = sum(s["board_ps"] for s in traces) if good else None
            arrival = None
            if good and "source_ps" in authored and "sink_ps" in authored:
                endpoint = [corners(authored[key]) for key in ("source_ps", "sink_ps")]
                series_models = authored.get("device_delay_ps", [])
                if series_models and len(series_models) != len(traces) - 1:
                    raise ValueError(
                        "Supply a device interval for each series component or use ideal series transfer"
                    )
                endpoint.extend(corners(v) for v in series_models)
                arrival = [planar + sum(v[i] for v in endpoint) for i in range(3)]
            legs[side] = dict(continuous=good, board_ps=planar, arrival_ps=arrival, segments=traces)
        p, n = legs["P"]["arrival_ps"], legs["N"]["arrival_ps"]
        skew = [p[0] - n[2], p[2] - n[0]] if p and n else None
        limit = float(pair["limit_ps"])
        if limit <= 0 or not math.isfinite(limit):
            raise ValueError("Positive finite P/N limit required")
        result[name] = dict(
            legs=legs,
            independent_P_minus_N_ps=skew,
            limit_ps=limit,
            within=all(abs(x) <= limit for x in skew) if skew is not None else None,
        )
    return dict(
        board_sha256=flight.tag,
        pairs=result,
        total=len(result),
        within=sum(p["within"] is True for p in result.values()),
        unresolved=sum(p["within"] is None for p in result.values()),
        model="Named pad-to-pad native copper and used barrel traversal. Per-section propagation rates. Package and optional component interval extrema are independent. Omitted series body delays are ideal transfers. Broadband launches and the assembled eye require separate evidence.",
    )
