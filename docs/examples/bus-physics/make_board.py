"""Write a synthetic x8 byte and physically bound sensitivity cases into a new directory."""

from pathlib import Path
import json
import sys

import pcbnew as k


def pt(x, y):
    return k.VECTOR2I(k.FromMM(x), k.FromMM(y))


def profile():
    dqs = ["DDR_DQS0_P", "DDR_DQS0_N"]
    ck = ["DDR_CK0_P", "DDR_CK0_N"]
    bits = [f"DDR_DQ{i}" for i in range(8)]
    dm = "DDR_DM0"
    nets = dqs + bits + [dm] + ck
    legs = {
        n: dict(
            source=f"TX.{i}",
            sink=f"RX.{i}",
            target_ohm=80 if n in dqs + ck else 40,
            package_ps=[19.0, 20.0, 21.0],
            uncertainty_ps=0.3,
        )
        for i, n in enumerate(nets, 1)
    }
    flight = {n: [39, 40, 41] if n not in ck else [239, 240, 241] for n in nets}
    return dict(
        format="cec.bus-physics.v1",
        basis="Synthetic one-rank example with arbitrary package and module delays",
        legs=legs,
        clocks={"clock": ck},
        lanes=[dict(id="byte", dqs=dqs, dq=bits, dm=dm, limit_ps=10, socket_allowance_ps=1)],
        ranks={"rank0": [dict(device="M0", lane="byte", clock="clock", flight_ps=flight)]},
        pair_limit_ps=5,
        ck_window_ps=[0, 1600],
        layer_depth_mm={"F.Cu": 0, "In1.Cu": 0.15, "In2.Cu": 1.45, "B.Cu": 1.6},
        barrel_ps_per_mm=6.6,
        sections=[dict(layer="F.Cu", ohm=z, ps_per_mm=6) for z in (40, 80)],
        layout=dict(
            ground="GND",
            references={"F.Cu": ["In1.Cu"]},
            max_stitch_mm=1.27,
            breakout_mm=0.6,
            registration_mm=0.03,
            reference_edge_mm=0.5,
            edge_growth_mm=0.01,
            review_gap_mm=0.1,
        ),
    )


def stimulus(ids, direction="write"):
    names = ["DDR_DQS0_P", "DDR_DQS0_N", "DDR_DQ0"]
    return dict(
        basis="Synthetic 1 V edge and 10 mV threshold step, no IBIS model",
        direction=direction,
        ports={
            n: dict(
                edge=sign,
                z_ohm=40,
                source_ohm=40,
                odt_ohm=60,
                odt_v=0.5,
                load_pf=0.5,
                launch_ps=180,
                rise_ps=90,
            )
            for n, sign in zip(names, (1, -1, 1))
        },
        pairs=[names[:2]],
        banks=[
            dict(
                uids=[ids[n] for n in names],
                section=dict(above=[], below=[[0.1325, 4.1]], copper_mm=0.035),
            )
        ],
        nominal_vref_v=0.5,
        vref=[[0, 0.5], [160, 0.5], [190, 0.51], [740, 0.51]],
        dt_ps=1.0,
        duration_ps=740.0,
        cell_ps=3,
        field_step_mm=0.021,
        tolerance_ps=0.35,
        tolerance_v=0.005,
    )


def write(directory):
    directory.mkdir(parents=True, exist_ok=False)
    p = profile()
    board = k.BOARD()
    board.SetCopperLayerCount(4)
    points = [(0, 0), (25, 0), (25, 17), (0, 17), (0, 0)]
    for a, b in zip(points, points[1:]):
        line = k.PCB_SHAPE(board)
        line.SetShape(k.SHAPE_T_SEGMENT)
        line.SetLayer(k.Edge_Cuts)
        line.SetStart(pt(*a))
        line.SetEnd(pt(*b))
        board.Add(line)
    fps = []
    for ref in ("TX", "RX"):
        fp = k.FOOTPRINT(board)
        fp.SetReference(ref)
        fp.SetFPID(k.LIB_ID("fixture", "byte"))
        board.Add(fp)
        fps.append(fp)
    ids = {}
    for i, n in enumerate([*p["legs"], "GND"], 1):
        net = k.NETINFO_ITEM(board, n)
        board.Add(net)
        y = 3 + 0.5 * (i - 1)
        for x, fp in zip((3, 22), fps):
            pad = k.PAD(fp)
            pad.SetNumber(str(i))
            pad.SetShape(k.PAD_SHAPE_RECT)
            pad.SetSize(pt(0.3, 0.3))
            pad.SetAttribute(k.PAD_ATTRIB_SMD)
            pad.SetLayerSet(k.LSET.FrontMask())
            pad.SetPosition(pt(x, y))
            pad.SetNet(net)
            fp.Add(pad)
        if n == "GND":
            for x in (3, 22):
                via = k.PCB_VIA(board)
                via.SetNet(net)
                via.SetLayerPair(k.F_Cu, k.B_Cu)
                via.SetPosition(pt(x, y))
                via.SetWidth(400000)
                via.SetDrill(200000)
                board.Add(via)
            zone = k.ZONE(board)
            zone.SetNet(net)
            zone.SetLayer(k.In1_Cu)
            zone.SetMinThickness(150000)
            zone.SetPadConnection(k.ZONE_CONNECTION_FULL)
            zone.SetIslandRemovalMode(k.ISLAND_REMOVAL_MODE_NEVER)
            zone.Outline().NewOutline()
            for a, b in ((1, 1), (24, 1), (24, 16), (1, 16)):
                zone.Outline().Append(pt(a, b))
            board.Add(zone)
        else:
            t = k.PCB_TRACK(board)
            t.SetNet(net)
            t.SetWidth(200000)
            t.SetStart(pt(3, y))
            t.SetEnd(pt(22, y))
            t.SetLayer(k.F_Cu)
            board.Add(t)
            ids[n] = t.m_Uuid.AsString()
    board.BuildConnectivity()
    k.ZONE_FILLER(board).Fill(board.Zones())
    path = directory / "byte.kicad_pcb"
    if not k.SaveBoard(str(path), board):
        raise RuntimeError("Could not save synthetic byte")
    p["transients"] = {"write": stimulus(ids)}
    p["patches"] = {
        "launch_slice": dict(
            bounds_mm=[9, 2.8, 10, 3.2],
            basis="Short uniform coupon",
            layers=["F.Cu", "In1.Cu"],
            epsilon_r=[4.1],
            step_mm=0.05,
            relative_tolerance=0.15,
            transfer_tolerance=0.02,
            frequencies_hz=[1e8],
            mounted=[],
            anchors=dict(
                signal=dict(net="DDR_DQS0_P", layer="F.Cu", at_mm=[9.5, 3]),
                ground=dict(net="GND", layer="In1.Cu", at_mm=[9.5, 3]),
            ),
        )
    }
    data = dict(
        format="cec.pcb-intent.v1",
        design="Synthetic byte",
        basis=p["basis"],
        scope="Byte physics with one example signal binding",
        stack=list(p["layer_depth_mm"]),
        connections=dict(bit=dict(net="DDR_DQ0", role="signal", source=["TX.3"], sink=["RX.3"])),
        route_limits=dict(
            DDR_DQ0=dict(allowed_layers=["F.Cu"], max_vias=0, max_total_length_mm=22)
        ),
        returns=dict(
            references={"F.Cu": [dict(layer="In1.Cu", net="GND")]},
            anchors=dict(GND=["TX.14", "RX.14"]),
            max_via_distance_mm=2,
            max_reference_gap_mm=0.2,
        ),
        bus_physics=p,
    )
    (directory / "pcb-intent.json").write_text(json.dumps(data, indent=2))
    return path, data


if __name__ == "__main__":
    write(Path(sys.argv[1]))
