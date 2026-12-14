"""Physical controls and deliberate provenance failures for the opt-in slew study."""

from hashlib import sha256

import numpy as np
import pytest

from cec_toolkit.bus_slew import Pad, characterize, excursion, measure, schedule, solve, trace
from cec_toolkit.bus_transient import Ladder
from cec_toolkit.ddr3_slew import checked
from cec_toolkit.ibis_source import Fixture, Library, Terminal, number, recover


def linear():
    # Symmetric 50 ohm push-pull, 1 V. A second 50 ohm to a DC reference
    # multiplies the unloaded swing by 1/2 for either polarity.
    x = np.array([-2.0, 0.0, 1.0, 3.0])
    iv = {"pulldown": (x, x / 50), "pullup": (x, (x - 1) / 50)}
    src = Terminal("driver", "typ", "output", 1.0, 25.0, 1.0, {}, iv, {}, None)
    load = Terminal(
        "receiver", "typ", "input", 1.0, 25.0, 0.5, {}, {"gnd_clamp": (x, (x - 0.5) / 50)}, {}, None
    )
    for sign in (1, -1):
        t = np.arange(0.0, 502.0, 2.0)

        # Exact first-order RC response to an ideal linear ramp of length 100 ps.
        def r(u):
            return np.where(u <= 0, 0.0, u - 25 * (1 - np.exp(-u / 25)))

        v = (r(t - 30) - r(t - 130)) / 100.0
        if sign < 0:
            v = 1 - v
        src.fixtures[sign] = [Fixture(50.0, bias, t, (bias + v) / 2) for bias in (0.0, 1.0)]
    return src, load


@pytest.mark.parametrize("reversed_port", [True, False])
def test_port_reduction_matches_original_linear_mna(reversed_port):
    src, load = linear()
    ladder = Ladder()
    a = ladder.node()
    b = ladder.line(a, 45.0, 42.0, 3.0)
    ports = [(b, a) if reversed_port else (a, b)]
    t = np.arange(0, 800, 0.5)
    wave = 0.5 + 0.5 * np.tanh((t - 180) / 55)
    weights = np.zeros((len(t), 2, 2))
    weights[:, 0, 0] = wave
    weights[:, 0, 1] = 1 - wave
    actual, info = solve(ladder, ports, [src, load], weights, 0.5)
    assert info["max_residual_v"] < 1e-10
    ladder.c[ports[0][0], ports[0][0]] += src.pf
    expected = ladder.solve(ports, [(50.0, 50.0, 0.5, load.pf)], wave[None, :], 0.5)
    np.testing.assert_allclose(actual[:, 1], expected[0], atol=2e-11)


def test_known_weight_recovery_and_load_replay():
    src, _ = linear()
    edges, report = characterize(src)
    assert max(w["peak_error_mv"] for d in report.values() for w in d["fixtures"]) < 0.1
    assert all(w["start_v"] > w["end_v"] for w in report["falling"]["fixtures"])
    for sign, edge in edges.items():
        i = np.argmin(abs(edge.t - 80))
        assert edge.k[i] == pytest.approx([0.5, 0.5], abs=0.001)
        boxed = recover(src, sign, unit_box=True)
        assert np.all((boxed.k >= 0) & (boxed.k <= 1))
    src.fixtures[1][1] = src.fixtures[1][0]
    with pytest.raises(ValueError, match="singular"):
        recover(src, 1)


def test_no_clipping_no_alias_and_no_silent_threshold_substitution():
    src, load = linear()
    with pytest.raises(ValueError, match="outside_ibis_table"):
        Pad(src).at(4)
    edges, _ = characterize(src)
    with pytest.raises(ValueError, match="invalid_burst"):
        schedule(np.arange(500), [(100, 1), (200, 1)], edges)
    t = np.arange(11.0)
    y = np.array([-0.5, -0.5, -0.25, 0.05, -0.01, 0.1, 0.2, 0.3, 0.4, 0.5, 0.5])
    assert "recrossing" in measure(t, y, [(5, 1)], 10)[0]["hold"]
    y = np.linspace(0.5, -0.5, 11)
    event = measure(t, y, [(5, -1)], 10, dict(vinl_ac=-0.15))[0]
    assert event["zero_to_ac_v_ns"] == pytest.approx(100)
    assert event["crossing_ps"] == pytest.approx(5)
    assert "ac_hold" in measure(t, y, [(5, -1)], 10, dict(vinl_ac=-0.9))[0]
    stats = excursion(np.arange(3.0), np.array([0.0, 2.0, 0.0]), 1.0)
    assert stats["above"] == dict(peak_v=1.0, duration_ps=1.0, area_v_ps=0.5)
    assert stats["below"]["area_v_ps"] == 0
    assert load.pf == 0.5


@pytest.mark.parametrize("direction", ["read", "write"])
def test_package_once_per_leg_before_differencing(direction):
    src, load = linear()
    edges, _ = characterize(src)
    case = dict(
        ports={n: dict(z_ohm=50) for n in "PN"},
        direction=direction,
        dt_ps=0.5,
        cell_ps=3.0,
        field_step_mm=0.01,
        banks=[],
        pairs=[["P", "N"]],
        duration_ps=1400,
    )
    routes = {n: [dict(layer="F.Cu", uid=n, ps=35.0)] for n in "PN"}

    def shot(delays, offset=0.0):
        r, _, _ = trace(
            routes,
            case,
            dict.fromkeys("PN", (src, load, edges)),
            {"P": [(600.0, 1)], "N": [(600.0, -1)]},
            delays,
            600,
            vref_offset_v=offset,
        )
        assert r["release_authority"] is False
        return r["pairs"]["P/N"][0]

    base = shot({"P": 0.0, "N": 0.0})
    delayed = shot({"P": 40.0, "N": 40.0}, 0.12)
    assert delayed["crossing_ps"] == pytest.approx(base["crossing_ps"] + 40, abs=0.0001)
    skew = shot({"P": 40.0, "N": 46.0})
    assert skew["half_rail_p_minus_n_ps"] == pytest.approx(-6, abs=0.0001)
    assert skew["crossing_ps"] == pytest.approx(delayed["crossing_ps"] + 3, abs=0.15)


def test_evidence_digest_required(tmp_path):
    p = tmp_path / "study"
    p.write_bytes(b"live")
    record = dict(path="study", sha256=sha256(p.read_bytes()).hexdigest())
    assert checked(record, tmp_path) == b"live"
    p.write_bytes(b"stale")
    with pytest.raises(ValueError, match="hash_mismatch"):
        checked(record, tmp_path)
    with pytest.raises(ValueError, match="ibis_digest"):
        Library(b"wrong", record["sha256"])


INPUT_TEXT = """[IBIS Ver] 4.2
[Model Selector] DATA
TERM Input
[Model] TERM
Model_type Input
C_comp 1pF 1.1pF 1.2pF
[Temperature Range] 25 90 0
[Voltage Range] 1 0.9 1.1
[Receiver Thresholds]
Vinh_ac = 150mV
Vinl_ac = -150mV
[Add Submodel]
rtt Non-Driving
[GND Clamp]
-1 0 0 0
2 0 0 0
[Submodel] rtt
Submodel_type Dynamic_clamp
[GND Clamp]
-1 -10mA -10mA -10mA
2 20mA 20mA 20mA
[POWER Clamp]
-1 10mA 10mA 10mA
2 -20mA -20mA -20mA
[End]
"""


def lib(data):
    return Library(data.encode(), sha256(data.encode()).hexdigest())


def test_high_side_reference_corner_and_non_driving_submodel():
    library = lib(INPUT_TEXT)
    assert library.selector("DATA") == ["TERM"]
    rx = library.terminal("TERM", "min", driving=False)
    assert rx.temperature == 90 and rx.pf == pytest.approx(1.1)
    assert rx.submodel == "rtt" and rx.thresholds["vinl_ac"] == -0.15
    assert rx.current(0.45) == pytest.approx(0.0, abs=1e-14)
    assert rx.current(0.9) == pytest.approx(0.009)
    assert Pad(rx).at(0.2) == pytest.approx((-0.005, 0.02))
    with pytest.raises(ValueError, match="direction_mismatch"):
        library.terminal("TERM", "min", driving=True)


@pytest.mark.parametrize(
    "before,after,error",
    [
        ("Non-Driving", "All", "unsupported_ibis_submodel"),
        ("1.1pF", "NA", "ibis_number"),
        ("[Voltage Range]", "[Voltage Range] 1 1 1\n[Voltage Range]", "duplicate"),
        ("[End]", "", "missing_ibis_end"),
        ("2 -20mA", "-1 -20mA", "nonascending"),
        ("[Add Submodel]", "[External Model]\n[Add Submodel]", "unsupported_ibis_keyword"),
    ],
)
def test_bad_ibis_fails_closed(before, after, error):
    with pytest.raises(ValueError, match=error):
        lib(INPUT_TEXT.replace(before, after)).terminal("TERM", "min", driving=False)


@pytest.mark.parametrize("token", ["NA", "NaN", "1e1000", "2nonsense", "10ns/2"])
def test_reject_bad_or_missing_values(token):
    with pytest.raises(ValueError):
        number(token)


def test_mesh_contract_and_crossing_holds():
    import copy
    import json
    from cec_toolkit.bus_slew import mesh_difference

    coarse = dict(
        direction="read",
        events={"n": [[10, 1]]},
        ui_ps=100,
        fit_key="a",
        package_indices=[1, 1],
        dci_ohm=40,
        dt_ps=0.2,
        cell_ps=1,
        field_step_mm=0.01,
        ports={},
        pairs={"n/m": [dict(sign=1, expected_ps=10.0, crossing_ps=9.0, local_slope_v_ns=5.0)]},
    )
    fine = dict(json.loads(json.dumps(coarse)), dt_ps=0.1, cell_ps=0.5, field_step_mm=0.005)
    fine["pairs"]["n/m"][0]["crossing_ps"] = 9.5
    assert mesh_difference(coarse, fine)["crossing_ps"] == 0.5
    invalid = copy.deepcopy(fine)
    invalid["pairs"]["n/m"][0]["hold"] = "receiver_recrossing"
    with pytest.raises(ValueError, match="ambiguous_mesh_crossings"):
        mesh_difference(coarse, invalid)
    with pytest.raises(ValueError, match="incomparable_slew_meshes"):
        mesh_difference(coarse, dict(fine, dci_ohm=60))


def synthetic_sources():
    import json
    from cec_toolkit.ddr3_slew import DM, INPUT, OUTPUT, SELECTOR

    fields = {
        "TargetFPGA": "xc7v2000t-flg1925/-1",
        "DataWidth": "64",
        "MemoryVoltage": "1.5V",
        "InternalVref": "0",
        "emrOutputDriveStrength": "RZQ/7",
        "mr2RTTWR": "Dynamic ODT off",
        "TimePeriod": "1875",
        "emrRTT": "RZQ/4",
        "CustomPart": "TRUE",
        "MemoryDevice": "test",
        "C0_MEM_SIZE": str(16 * 2**30),
    }
    mig = [f"<{k}>{v}</{k}>" for k, v in fields.items()]
    pins = ["net,ball,contact,mig,bank,test,minimum_fs,maximum_fs"]
    report = ["Device : xc7v2000t", "Speed File : -1"]
    data = [
        "port\tpackage_pin\tmin_package_delay_fs\tmax_package_delay_fs\tbank\tio_standard\tdirection\tdiff_partner_pin"
    ]
    names = [("DDR_DQS0_P", "ddr3_dqs_p[0]"), ("DDR_DQS0_N", "ddr3_dqs_n[0]")]
    names += [(f"DDR_DQ{i}", f"ddr3_dq[{i}]") for i in range(8)]
    names += [("DDR_DM0", "ddr3_dm[0]")]
    capture = ["[Pin] signal_name model_name"]
    for i, (net, port) in enumerate(names):
        ball = f"A{i + 1}"
        std = "DIFF_SSTL15_T_DCI" if i < 2 else "SSTL15" if i == 10 else "SSTL15_T_DCI"
        pins.append(f"{net},{ball},J1.{i + 1},{port},37,{ball},1000,2000")
        mig.append(
            f'<Pin name="{port}" PADName="{ball}" SLEW="" VCCAUX_IO="HIGH" IOSTANDARD="{std}"/>'
        )
        row = [
            "",
            ball,
            port,
            "High Performance",
            "",
            "",
            "TRISTATE" if i == 10 else "BIDIR",
            std,
            "37",
            "",
            "FAST",
            "DCI SPLIT",
            "",
            "",
            "",
            "",
            "",
            "External",
            "",
        ]
        report.append(" | ".join(row).strip())
        data.append(
            "\t".join(
                [port, ball, "1000", "2000", "37", std, "OUT" if i == 10 else "INOUT", f"A{2 - i}"]
            )
        )
        capture.append(f"{ball} {port} {DM if i == 10 else SELECTOR}")
    for signal in ["cs_n", "odt", "ck_p", "ck_n", "addr"]:
        for i in range(2):
            port = f"ddr3_{signal}[{i}]"
            mig.append(f'<Pin name="{port}" PADName="B{i}"/>')
            report.append(f"| B{i} | {port} |")
            if i == 0:
                data.append(f"{port}\tB{i}")
    model_names = [OUTPUT, INPUT.format(40), INPUT.format(60)]
    capture.extend(
        ["[Diff Pin] inv_pin", "A1 A2 0.1", "[Model Selector] " + SELECTOR, *model_names]
    )
    capture.extend("[Model] " + k + "\nModel_type Input" for k in model_names + [DM])
    preamble = "[IBIS Ver] 4.2\n[File Rev] 1\n[Date] Today\n"
    raw = dict(
        capture=preamble + "\n".join(capture) + "\n[End]",
        environment="design part xc7v2000tflg1925-1\n",
        dram=preamble + "[Component] MT41J512M8RH\n[End]",
        mig="<Project>" + "".join(mig) + "</Project>",
        pins="\n".join(pins),
        ports="\n".join(data),
        routed_io="\n".join(report),
    )
    raw["reference"] = raw["capture"]
    raw["package"] = json.dumps(
        dict(
            board="abc",
            part="xc7v2000tflg1925-1",
            grade="commercial",
            mig_sha256={"test": sha256(raw["mig"].encode()).hexdigest()},
        )
    )
    return {k: v.encode() for k, v in raw.items()}


def binding(files):
    from cec_toolkit.ddr3_slew import bind

    hashes = {k: sha256(v).hexdigest() for k, v in files.items()}
    return bind(files, dict(hashes, board="abc"), "test", 0)[0]


def test_port_match_does_not_clear_the_module_or_rank():
    result = binding(synthetic_sources())
    assert len(result["pins"]) == 11
    assert result["rate"] == 1066 and result["odt_ohm"] == 60
    assert result["pins"]["DDR_DQS0_P"]["package_ps"] == [1, 1.5, 2]
    assert result["controls"]["cs_n"]["mismatch"] == ["ddr3_cs_n[1]"]
    assert "x8_4gbit_density_incompatible" in result["holds"]
    assert result["release_authority"] is False


@pytest.mark.parametrize(
    "source,old,new,reason",
    [
        ("routed_io", "FAST", "SLOW", "byte_pin"),
        ("routed_io", "DCI SPLIT", "NONE", "byte_pin"),
        ("routed_io", "External", "Internal", "byte_pin"),
        ("ports", "1000", "999", "byte_pin"),
        ("environment", "-1", "-1L", "capture_part"),
        ("reference", "Model_type Input", "Model_type Output", "curve_mismatch"),
        ("capture", "A1 A2", "A2 A1", "pair_or_bank"),
        ("mig", "RZQ/4", "RZQ/6", "package_or_mig_binding"),
        ("dram", "MT41J512M8RH", "OTHER", "dram_family"),
    ],
)
def test_incompatible_pins_exports_and_models_refuse(source, old, new, reason):
    files = synthetic_sources()
    files[source] = files[source].replace(old.encode(), new.encode())
    with pytest.raises(ValueError, match=reason):
        binding(files)


def test_recrossing_in_idle_gap_and_signed_dc_ac_thresholds():
    t = np.arange(601.0)
    v = np.interp(t, [0, 100, 200, 240, 260, 280, 400, 500, 600], [-1, 0, 1, 1, -1, 1, 1, 0, -1])
    result = measure(
        t,
        v,
        [(100.0, 1), (500.0, -1)],
        200.0,
        dict(vinl_dc=-0.1, vinh_dc=0.1, vinh_ac=0.15, vinl_ac=-0.15),
    )
    assert all(e["hold"] == "unexpected_receiver_transitions" for e in result)
    assert [e["dc_threshold_ps"] for e in result] == pytest.approx([90.0, 490.0])
    assert [e["ac_threshold_ps"] for e in result] == pytest.approx([115.0, 515.0])
