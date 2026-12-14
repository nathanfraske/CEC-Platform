"""Independent controls for the opt-in multi-rank DDR3 channel."""

from binascii import crc_hqx
import copy
from types import SimpleNamespace

import numpy as np
import pytest

from cec_toolkit.bus_slew import Pad, solve
from cec_toolkit.bus_transient import Ladder
from cec_toolkit.ddr3_aperture import apertures, derating, observe, rails, reference
from cec_toolkit.ddr3_channel import envelope, launch_offsets, mesh_changes, validate_layout
from cec_toolkit.ddr3_load import Boundary, simulate, switched_load, series_section, line
from cec_toolkit.ddr3_spd import check_spd, decode_spd
from cec_toolkit.ibis_source import Terminal


def resistor(bias, ohm):
    x = np.array([-2.0, 3.0])
    return Terminal(
        "r", "typ", "input", 1.0, 25.0, 0.5, {}, {"gnd_clamp": (x, (x - bias) / ohm)}, {}, None
    )


def test_loaded_line_matches_original_in_the_lossless_limit():
    a = Ladder()
    left = a.node()
    right = a.line(left, 56.0, 48.0, 2.0)
    source = resistor(0.0, 50.0)
    x = np.array([-2.0, 3.0])
    source.iv["pullup"] = (x, np.full(2, -0.02))
    sink = resistor(0.5, 40.0)
    t = np.arange(901.0)
    weights = np.zeros((len(t), 2, 2))
    weights[:, 0, 0] = 0.5 + 0.5 * np.tanh((t - 150) / 60)
    old, _ = solve(a, [(right, left)], [source, sink], weights, 0.5)
    terminals = [Boundary(right, source, weights[:, 0]), Boundary(left, sink, weights[:, 1])]
    new, diag = simulate(a, {}, terminals, [right, left], 0.5)
    assert diag["dc_residual_v"] < 1e-9 and diag["max_residual_v"] < 1e-9
    np.testing.assert_allclose(new.T, old, atol=2e-10, rtol=0)


def test_two_rank_ir_drop_matches_closed_form():
    a = Ladder()
    source = a.node()
    r = {}
    nodes = [source]
    for resistance in (10.0, 30.0):
        nodes.append(
            series_section(a, r, source, dict(r_ohm=resistance, l_nh=2.0, c_pf=0.4), ball=True)
        )
    terms = [
        Boundary(node, resistor(bias, ohm), np.zeros((20, 2)))
        for node, bias, ohm in zip(nodes, [1.0, 0.0, 0.0], [20.0, 50.0, 30.0])
    ]
    waves, diag = simulate(a, r, terms, nodes, 1.0)
    # Two 60 ohm paths in parallel, fed through 20 ohms.
    np.testing.assert_allclose(waves, np.tile([[0.6], [0.5], [0.3]], (1, 20)), atol=1e-10)
    assert diag["terminals"] == 3


def test_precharge_is_required_when_disabled_and_cannot_supply_current():
    a = Ladder()
    node = a.node()
    r = {}
    end = line(a, r, node, dict(ps=8.0, ohm=50.0, r_ohm=1.0), 2.0)
    model = resistor(0.5, 1.0)
    x = np.array([-2.0, 3.0])
    model.iv = {"gnd_clamp": (x, x * 0)}
    terms = [Boundary(j, model, np.zeros((20, 2))) for j in (node, end)]
    with pytest.raises(ValueError, match="floating"):
        simulate(a, r, terms, [end], 1.0)
    v, diag = simulate(a, r, terms, [end], 1.0, floating_initial_v=0.25)
    assert diag["floating_initial_v"] == 0.25
    np.testing.assert_allclose(v, 0.25, atol=1e-11)
    model.iv["gnd_clamp"] = (x, x * 0 + 0.03)
    with pytest.raises(ValueError, match="inconsistent_loaded_dc"):
        simulate(a, r, terms, [end], 1.0, floating_initial_v=0.25)


def test_gating_does_not_scale_the_base_clamp_or_double_terminate():
    model = resistor(0.1, 100.0)
    model.submodel = "rtt"
    x = np.array([-1.0, 2.0])
    model.iv.update(odt_gnd_clamp=(x, x / 80.0), odt_power_clamp=(x, (x - 1) / 80.0))
    dynamic, w = switched_load(model, np.array([0.0, 0.5, 1.0]))
    values = [Pad(dynamic).at(0.7, *row)[0] for row in w]
    assert values == pytest.approx([0.006, 0.0085, 0.011])
    assert values[-1] == pytest.approx(model.current(0.7))
    with pytest.raises(ValueError, match="invalid_odt_gate"):
        switched_load(model, np.array([2.0]))
    gate = envelope(np.arange(21), 5, 15, 2)
    np.testing.assert_allclose(gate[[0, 4, 5, 15, 16, 20]], [0, 0.5, 1, 1, 0.5, 0])


def test_receiver_intervals_use_ac_dc_and_differential_slew():
    t = np.arange(2001.0)
    centers = [(500.0, 1), (1500.0, -1)]
    y = np.minimum(t - 500.0, 1500.0 - t)
    data = observe(t, 0.001 * y, centers, 1000, "dq", write=True)
    strobe = observe(t, 0.002 * y, centers, 1000, "dqs", write=True, common=np.full_like(t, 0.75))
    assert data[0]["ac_ps"] == pytest.approx(650)
    assert data[1]["dc_ps"] == pytest.approx(1400)
    assert data[0]["continuous_ac_ps"] == pytest.approx(700)
    assert strobe[0]["differential_v_ns"] == pytest.approx(2.0)
    strobe[0]["crossing_ps"] = 1000.0
    pair = apertures(strobe, data, 1600)[0]
    assert pair["setup_interval_ps"] == pytest.approx(350.0)
    assert pair["hold_interval_ps"] == pytest.approx(400.0)
    assert pair["example_setup_residual_ps"] == pytest.approx(340.0)
    assert pair["example_hold_residual_ps"] == pytest.approx(355.0)
    read = apertures(strobe, data, 1600, 0.0)[0]
    assert "example_setup_ps" not in read and "fpga" in read["hold"]
    assert derating(1066, 3.0, 1.25, True) == pytest.approx(100.0)
    for dqs, dq in [(4.01, 1.0), (2.0, 2.1), (1.9, 1.0), (3.0, 0.8)]:
        with pytest.raises(ValueError, match="outside_supported"):
            derating(1600, dqs, dq, True)


def test_recrossing_and_non_linear_edges_withhold_derating():
    t = np.arange(2001.0)
    y = np.interp(t, [0, 500, 550, 650, 1000, 1500, 2000], [-0.5, 0, 0.02, 0.15, 0.5, 0, -0.5])
    centers = [(500.0, 1), (1500.0, -1)]
    data = observe(t, y, centers, 1000, "dq", write=True)
    assert data[0]["setup_needs_tangent"]
    s = [
        dict(crossing_ps=1000.0, inside_vix=True, clears_dwell_ceiling=True, differential_v_ns=3.0)
    ] * 2
    result = apertures(s, data, 1600)[0]
    assert "tangent_required" in result["hold"] and "example_setup_residual_ps" not in result
    y[558] = -0.01
    broken = observe(t, y, centers, 1000, "dq", write=True)
    assert "hold" in broken[0]
    assert apertures(s, broken, 1600)[0]["hold"] == "unresolved_crossing"


def test_rail_areas_are_per_excursion_and_reference_is_bounded():
    t = np.arange(0.0, 7.0) * 200
    v = np.array([1.0, 1.3, 1.3, 1.0, 1.3, 1.3, 1.0])
    a = rails(t, v, 1.0, 1600, True)["above"]
    assert a["area_v_ps"] == pytest.approx(240.0)
    assert a["largest_area_v_ps"] == pytest.approx(120.0)
    assert a["excursions"] == 2 and not a["over_example_limit"]
    assert rails(t * 1.1, v, 1.0, 1600, True)["above"]["over_example_limit"]
    assert "over_example_limit" not in rails(t, v, 1.0, 1600, False)["above"]
    assert reference(t, [[0.0, -20.0], [400.0, 20.0]], 200.0, 0.75)[1:4] == pytest.approx(
        [0.73, 0.75, 0.77]
    )
    with pytest.raises(ValueError, match="invalid_receiver_reference"):
        reference(t, [[0, 0], [0, 1]], 0, 0.75)


def spd_bytes(changes=None):
    b = bytearray(256)
    # 4 Gb x8, 1Rx8 64-bit SO-DIMM, 1.25 ns, CL11, 13.75 ns tAA.
    for i, v in {
        0: 0x92,
        1: 0x11,
        2: 11,
        3: 3,
        4: 4,
        5: 33,
        6: 2,
        7: 1,
        8: 3,
        9: 17,
        10: 1,
        11: 8,
        12: 10,
        14: 128,
        16: 110,
        **(changes or {}),
    }.items():
        b[i] = v
    stop = 117 if b[0] & 128 else 126
    b[126:128] = crc_hqx(b[:stop], 0).to_bytes(2, "little")
    return b


def mig():
    return b"""<Project><DataWidth>64</DataWidth><TimePeriod>1250</TimePeriod>
    <RowAddress>16</RowAddress><ColAddress>10</ColAddress><C0_MEM_SIZE>4294967296</C0_MEM_SIZE>
    <MemoryVoltage>1.5V</MemoryVoltage><BankAddress>3</BankAddress>
    <mrCasLatency>11</mrCasLatency><emrMirrorSelection>Disable</emrMirrorSelection></Project>"""


def test_spd_geometry_speed_crc_and_fine_offset():
    assert check_spd(spd_bytes(), mig(), 1)["capacity_bytes"] == 4 * 2**30
    assert check_spd(spd_bytes({34: 255}), mig(), 1)["min_tck_ps"] == 1249.0
    assert decode_spd(spd_bytes({4: 5, 5: 34, 7: 9, 63: 1}))["capacity_bytes"] == 16 * 2**30
    with pytest.raises(ValueError, match="speed_or_latency"):
        check_spd(spd_bytes({34: 1}), mig(), 1)
    short = spd_bytes()
    short[120] ^= 1
    assert decode_spd(short)["crc_bytes"] == 117
    full = spd_bytes({0: 0x12})
    full[120] ^= 1
    with pytest.raises(ValueError, match="crc"):
        decode_spd(full)
    with pytest.raises(ValueError, match="spd_mig_mismatch:mirrored"):
        check_spd(spd_bytes({7: 9, 63: 1}), mig().replace(b"4294967296", b"8589934592"), 2)


@pytest.mark.parametrize(
    "changed", [{3: 2}, {2: 12}, {4: 5}, {6: 1}, {8: 11}, {9: 0}, {11: 0}, {7: 2}, {5: 32}, {63: 1}]
)
def test_incompatible_module_refused(changed):
    with pytest.raises(ValueError):
        check_spd(spd_bytes(changed), mig(), 1)


def layout():
    nets = ["P", "N"] + [f"bit{n}" for n in range(8)]
    pins = {k: dict(role="DQS" if i < 2 else "DQ", contact=f"J1.{i}") for i, k in enumerate(nets)}
    sig = {
        k: dict(contact=p["contact"], dram=s, delta_ps=[0, 0])
        for (k, p), s in zip(pins.items(), ["DQS", "DQS#"] + [f"DQ{i}" for i in range(8)])
    }
    cfg = dict(ps=25.0, ohm=45.0, r_ohm=0.1)
    st = SimpleNamespace(
        info=dict(controls={"cs_n": {"mig": 2}}, pins=pins, profile="x"),
        pair=["P", "N"],
        geometry=dict(legs={k: dict(sink=v["contact"]) for k, v in pins.items()}),
        digests={"board": "rev"},
    )
    return st, dict(
        trunk=cfg,
        ranks=[cfg, cfg],
        basis="synthetic",
        signals=sig,
        connector=dict(r_ohm=0.1, l_nh=0.5, c_pf=0.3),
    )


def test_module_pin_and_rank_binding():
    study, model = layout()
    validate_layout(study, model)
    for key, value in (
        ("P", {"dram": "DQS#"}),
        ("N", {"contact": "wrong"}),
        ("bit4", {"dram": "DQ1"}),
        ("bit1", {"delta_ps": [0]}),
        ("bit3", {"delta_ps": [0, -26]}),
    ):
        invalid = copy.deepcopy(model)
        invalid["signals"][key].update(value)
        with pytest.raises(ValueError):
            validate_layout(study, invalid)
    with pytest.raises(ValueError, match="rank_count"):
        validate_layout(study, model | {"ranks": [model["trunk"]]})


def test_launch_offset_rejects_double_counting_and_stale_calibration():
    study, _ = layout()
    record = dict(
        board_sha256="rev",
        profile="x",
        includes_flight=False,
        source_sha256="source",
        offsets_ps={"P": [1.0, 2.0], "N": [-1.0, 3.0]},
        plane="dram_ball_vtt25",
        column="typ",
        direction="read",
    )
    params = (study, ["P", "N"], "read", "typ", "dram_ball_vtt25")
    assert launch_offsets(record, *params)["P"] == (1.0, 2.0)
    for bad in [
        dict(plane="fpga_die_vtt50"),
        dict(includes_flight=True),
        dict(direction="write"),
        dict(board_sha256="other"),
        dict(column="min"),
    ]:
        with pytest.raises(ValueError, match="launch_calibration_binding"):
            launch_offsets(record | bad, *params)


def test_mesh_change_rejects_any_missing_strobe():
    a = dict(
        dt_ps=1.0,
        cell_ps=2.0,
        field_step_mm=0.01,
        pins={},
        strobe=[dict(sign=(-1) ** i, expected_ps=i * 100, crossing_ps=i * 100.0) for i in range(8)],
    )
    b = copy.deepcopy(a) | dict(dt_ps=0.5, cell_ps=1.0, field_step_mm=0.005)
    b["strobe"][2]["crossing_ps"] += 0.6
    assert mesh_changes(a, b)["crossing_ps"] == pytest.approx(0.6)
    b["strobe"][3]["hold"] = "recross"
    with pytest.raises(ValueError, match="unresolved"):
        mesh_changes(a, b)


def test_damped_transient_matches_continuous_time_state_solution():
    from scipy.linalg import expm

    # State is [Va, Vb, I, source V, source V/ps]. A 10 ps ramp drives
    # two 0.5 pF terminals connected by 1 nH in series with 12 ohms.
    a = Ladder()
    src = a.node()
    r = {}
    dst = series_section(a, r, src, dict(r_ohm=12.0, l_nh=1.0, c_pf=0.0))
    tx = resistor(0, 25.0)
    x = np.array([-2.0, 3.0])
    tx.iv["pullup"] = (x, np.full(2, -1 / 25))
    rx = resistor(0.0, 40.0)
    system = np.array(
        [
            [-2 / 25, 0, -2, 2 / 25, 0],
            [0, -2 / 40, 2, 0, 0],
            [0.001, -0.001, -0.012, 0, 0],
            [0, 0, 0, 0, 1],
            [0, 0, 0, 0, 0.0],
        ]
    )
    end = expm(system * 10) @ np.array([0, 0, 0, 0, 0.1])
    end[-1] = 0
    truth = (expm(system * 90) @ end)[:2]
    errors = []
    for dt in (0.4, 0.2):
        t = np.arange(0, 100 + dt / 2, dt)
        weight = np.column_stack((np.minimum(t / 10, 1), np.zeros_like(t)))
        wave, _ = simulate(
            a,
            r,
            [Boundary(src, tx, weight), Boundary(dst, rx, np.zeros_like(weight))],
            [src, dst],
            dt,
        )
        errors.append(max(abs(wave[:, -1] - truth)))
    assert errors[1] < errors[0] * 0.27 and errors[1] < 1.0e-5


def test_x8_package_and_malformed_coverage():
    from cec_toolkit.ddr3_load import package_pins

    rows = [
        f"A{i} {s} {s[:3] if i < 2 else 'DQ'} 400m 1.3nH .4pF"
        for i, s in enumerate(["DQS", "DQS#"] + [f"DQ{n}" for n in range(8)])
    ]
    library = SimpleNamespace(
        index={("component", "MT41J512M8RH"): [0]},
        sections=[("component", "", []), ("pin", "", rows)],
    )
    pins = package_pins(library)
    assert pins["DQS"]["l_nh"] == pytest.approx(1.3)
    assert pins["DQS#"]["c_pf"] == pytest.approx(0.4)
    rows.pop()
    with pytest.raises(ValueError, match="incomplete_x8"):
        package_pins(library)


@pytest.mark.parametrize("sign", [1, -1])
def test_fitted_fixture_reference_matches_independent_monotone_wave(sign):
    from cec_toolkit.ddr3_load import fixture_center
    from cec_toolkit.ibis_source import Edge

    t = np.arange(0, 800, 0.5)
    # Linear transition into 50 ohms to midrail. The input capacitance
    # moves the center by ~12.5 ps from the drive midpoint.
    up = np.clip((t - 100) / 500, 0.0, 1.0)
    if sign < 0:
        up = 1 - up
    src = resistor(0, 50.0)
    x = np.array([-2.0, 3.0])
    src.iv["pullup"] = (x, np.full(2, -1 / 50))
    edge = Edge(t, np.column_stack((up, 1 - up)), 350.0, [], 1.0)
    assert fixture_center(src, edge, sign, None, 50.0) == pytest.approx(362.5, abs=0.002)
    pkg = dict(r_ohm=0.4, l_nh=1.0, c_pf=0.4)
    first = fixture_center(src, edge, sign, pkg, 25.0)
    second = fixture_center(src, edge, sign, pkg, 25.0, dt=0.25)
    assert abs(first - second) < 0.002
    assert first > 362.5


def test_sha_locked_offsets_are_checked_before_use(tmp_path):
    from cec_toolkit.ddr3_channel import _records
    from hashlib import sha256
    import json

    def file(name, data):
        (tmp_path / name).write_bytes(data)
        return dict(path=name, sha256=sha256(data).hexdigest())

    source = file("fixture", "fixture capture".encode())
    record = file("calibration.json", json.dumps({"source_sha256": source["sha256"]}).encode())
    case = dict(calibrations=dict(id0=dict(source=source, offsets=record)))
    assert _records(tmp_path / "x.json", case)["id0"]["source_sha256"] == source["sha256"]
    case["calibrations"]["id0"]["source"] = file("replacement", b"changed")
    with pytest.raises(ValueError, match="launch_evidence_hash_mismatch"):
        _records(tmp_path / "x.json", case)


def test_review_retains_an_unsolved_case_and_separates_numerical_limits():
    from cec_toolkit.ddr3_review import review

    st, _ = layout()
    st.cases = {"write": dict(profile=dict(tolerance_ps=0.3, tolerance_v=0.005))}
    edges = [
        dict(half_rail_p_minus_n_ps=1.0, common_mode_v=0.75, local_slope_v_ns=5.0) for _ in range(8)
    ]
    complete = dict(
        config=dict(direction="write"),
        result=dict(
            release_authority=False,
            solver={},
            holds=[],
            strobe=edges,
            pins={"P": {"edges": edges, "receiver_rails": {"above": {"peak_v": 0.03}}}},
        ),
    )
    changes = dict(
        crossing_ps=0.31, half_rail_p_minus_n_ps=0.21, common_mode_v=0.001, peak_v=0.0001
    )
    failed = dict(
        config=dict(direction="write"),
        result=dict(release_authority=False, holds=["floating_or_singular_dc"]),
    )
    case = dict(
        binding=st.info,
        release_authority=False,
        request_sha256="hash",
        cases={"coarse": complete, "fine": complete, "unknown": failed},
        mesh_comparisons=[dict(coarse="coarse", fine="fine", max_absolute_change=changes)],
    )
    result = review(st, case)
    assert result["modeled"] == 2 and result["release_authority"] is False
    assert result["mesh_checks"]["fine"]["outside_or_missing"] == ["crossing_ps"]
    assert "mesh_review_required" in result["cases"]["fine"]["holds"]
    assert "coarser_mesh" in result["cases"]["coarse"]["holds"]
    assert "floating_or_singular_dc" in result["cases"]["unknown"]["holds"]
    assert "half_rail_p_minus_n_ps" not in result["cases"]["unknown"]
    assert "missing_module_spd" in result["cases"]["fine"]["holds"]
    assert len(result["missing_data"]["read"]) == 8
