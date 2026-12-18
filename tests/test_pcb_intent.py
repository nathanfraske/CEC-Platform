"""Exercise project intent at the same entry points used by a routing agent."""

from copy import deepcopy
import csv
import json
from pathlib import Path
import shutil

import pytest

import cec_swig_guard
from cec_toolkit.design import authorized_changes, compile_design
from cec_toolkit.intent_flow import compile_modes
from cec_toolkit.paths import sha
from cec_toolkit.runtime import invoke

ROOT = Path(__file__).resolve().parents[1]
k = pytest.importorskip("pcbnew")
cec_swig_guard.pin()

DEMO = ROOT / "docs/examples/pcb-intent"
PRODUCTS = [
    "eps-8pin-rev3",
    "hub-standard-rev2",
    "atx-24pin-rev3",
    "12vhpwr-standard",
    "pcie-8pin-2port",
    "pcie-8pin-3port",
]


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def call(work, name, **args):
    result = invoke(name, args, work)
    assert result["ok"], result
    return result


@pytest.fixture
def project(tmp_path):
    folder = tmp_path / "project"
    shutil.copytree(DEMO, folder)
    return folder / "dual-load.kicad_pcb", folder / "pcb-intent.json"


def test_capture_receive_and_joint_screen(tmp_path, project):
    board, profile = project
    original = sha(board)
    begin = call(tmp_path, "bulk_begin", board=str(board), intent="Two load branches")
    assert begin["design_intent"]["pcb-intent.json"] == sha(profile)
    # The reviewed board must use the captured inputs, even after the live file changes.
    profile.write_text("{}")
    result = call(tmp_path, "bulk_receive", session=begin["session"])
    report = read(result["design_intent"]["report"])
    assert result["design_intent"]["profile_sha256"] == begin["design_intent"]["pcb-intent.json"]
    assert not result["release_authority"] and not result["review_required"]
    assert result["repair_queue"]["count"] == 0 and sha(board) == original
    assert result["pour_fill"]["summary"]["connections_continuous"] == 4
    assert result["review_scope"]["returns"] == "assessed"
    assert result["thermal"]["verdicts"] == {"single": "PASS", "split": "PASS"}
    thermal = read(result["thermal"]["report"])
    assert thermal["board_sha256"] == report["board_sha256"] == result["checked_board_sha256"]
    single, split = thermal["modes"]
    for mode in (single, split):
        assert mode["field_status"] == "computed"
        assert not mode["unassessed_limits"]
        assert mode["energy"]["balanced"] and len(mode["mesh"]["runs"]) == 3
        assert mode["scenario"]["scenario"]["net_currents"] == {"VIN": 2, "GND": 2}
        for run in mode["mesh"]["runs"]:
            assert run["usable"]
            assert abs(run["loop_power"]["residual_W"]) < 1e-9
            assert run["circuits"]["J2"]["out_mV"] > 0
            assert run["circuits"]["J2"]["return_mV"] > 0
            assert run["terminal_span_mV"]["VIN"] >= run["equivalent_drop_mV"]["VIN"] > 0
    assert single["worst_rise_K"] > split["worst_rise_K"] > 0
    assert set(single["circuits"]) == {"J2"}
    assert (
        10 > split["circuits"]["J2"]["worst_drop_mV"] > split["circuits"]["J3"]["worst_drop_mV"] > 0
    )
    bindings = split["scenario"]["scenario"]["src_sink_override"]
    for net, side in (("VIN", "sink"), ("GND", "src")):
        assert {r["refs"][0]: r["amps"] for r in bindings[net][side + "_branches_A"]} == {
            "J2": 1.5,
            "J3": 0.5,
        }
    assert bindings["VIN"]["src_branches_A"][0]["amps"] == 2
    assert all("/" in uid for uid in bindings["GND"]["source_pad_uuids"])


def test_terminal_span_budget_and_same_net_open(tmp_path, project):
    board, profile = project
    data = read(profile)
    data["budgets"]["VIN"]["max_terminal_drop_mV"] = 0.1
    data["circuits"]["J2"]["max_loop_drop_mV"] = 0.1
    profile.write_text(json.dumps(data))
    result = call(tmp_path, "board_thermal", board=str(board))
    assert result["review_required"]
    for mode in read(result["thermal"]["report"])["modes"]:
        assert mode["issues"] == ["max_terminal_drop_mV:VIN", "max_loop_drop_mV:J2"]
        assert mode["verdict"] == "FAIL"
    b = k.LoadBoard(str(board))
    b.Remove(next(z for z in b.Zones() if z.GetNetname() == "VIN"))
    assert k.SaveBoard(str(board), b)
    result = call(tmp_path, "board_thermal", board=str(board))
    assert result["review_required"]
    assert (
        result["pour_fill"]["review_required"]
        and result["pour_fill"]["summary"]["connections_failed"] == 2
    )
    issues = read(result["design_intent"]["report"])["issues"]
    assert {v["id"] for v in issues if v["type"] == "intent_open"} == {"J2_VIN", "J3_VIN"}
    for mode in read(result["thermal"]["report"])["modes"]:
        assert mode["field_status"] == "unavailable" and mode["verdict"] == "FAIL"
        assert not mode["issues"] and "max_terminal_drop_mV:VIN" in mode["unassessed_limits"]
        assert mode["worst_rise_K"] is None and mode["mesh"]["runs"][0]["rise_K"] is None
        assert "native_terminal_disconnected" in str(mode["dropped"])
        assert "max_loop_drop_mV:J2" in mode["unassessed_limits"]
        assert mode["circuits"]["J2"]["worst_drop_mV"] is None


@pytest.mark.parametrize("product,legacy", [(p, False) for p in PRODUCTS] + [("eps-8pin-rev3", True)])
def test_registered_native_product_and_physical_terminals(tmp_path, product, legacy):
    # Retain the old EPS duplicate local pad UUID case alongside the routed
    # board, which uses two positive and two return blades per cable.
    base = ROOT / "tests/fixtures/native-202608" if legacy else ROOT
    path = next((base / "beta" / product / "candidate").glob("*.kicad_pcb"))
    project = tmp_path / product
    project.mkdir()
    for src in [path, path.parent / "pcb-intent.json", ROOT / "beta" / product / "pipeline-policy.json"]:
        shutil.copyfile(src, project / src.name)
    report = compile_design(project / path.name, tmp_path)
    assert report["product"]["board"] == product and not report["release_authority"]
    assert report["coverage"] == "declared_scope" and "usb" in report["pairs"]
    assert not report["product"]["unresolved"]
    assert not any(r["type"] == "product_path_undeclared" for r in report["issues"])
    if product.startswith(("hub", "atx")):
        assert not report["thermal_modes"]
        assert any(r["type"] == "product_modes_undeclared" for r in report["issues"])
    else:
        amps = report["allocations"]["balanced"]
        assert sum(amps["source_draw_A"].values()) == pytest.approx(amps["nets_A"]["GND"])
    if product.startswith("eps"):
        assert amps["series_W"] == pytest.approx({"RS1": 14.6**2 * 0.0005, "RS2": 14.6**2 * 0.0005})
        assert amps["nets_A"]["GND"] == 29.2
        assert len(report["pours"]) == (48 if legacy else 88)
        assert report["product"]["matched_ratings_A"]["/SENSEC2_LO"] == 52
        groups = report["returns"]["groups"]
        assert groups["can"]["signals"] == ["/CAN_H", "/CAN_L"]
        assert groups["usb"]["signals"] == ["/USB_D_N", "/USB_D_P"]
        assert not set(groups["can"]["anchors"]["GND"]) & set(groups["usb"]["anchors"]["GND"])
        pads = report["thermal_modes"][0]["scenario"]["src_sink_override"]["GND"]["source_pad_uuids"]
        if legacy:
            one, two = [
                report["connections"][key]["source"][0]["uuid"] for key in ("return1", "return2")
            ]
            assert one != two and one.split("/")[-1] == two.split("/")[-1]
            assert len(pads) == 8
        else:
            assert len(pads) == len(set(pads)) == 16
            for cable in (1, 2):
                for blade in (1, 2):
                    key = f"cable{cable}_{blade}"
                    lo = report["connections"][key + "_LO"]["sink"]
                    back = report["connections"][key + "_return"]["source"]
                    assert len(lo) == len(back) == 4
                    assert {p["ref"] for p in lo} == {f"TB{cable}{blade}"}
                    assert {p["ref"] for p in back} == {f"TB{cable}{blade + 2}"}
                    assert {p["uuid"] for p in back} <= set(pads)
        assert all(
            r["isolation"]["cut"]["complete"]
            for r in report["connections"].values()
            if r["role"] == "kelvin"
        )
        for key in ("series_ohm", "component_power"):
            d = deepcopy(report["declaration"])
            if key == "series_ohm":
                d[key].pop("RS1")
            else:
                d["modes"]["balanced"][key] = {"RS1": 0.01}
            with pytest.raises(ValueError, match="series"):
                compile_modes(d, report["connections"])
    if product.startswith("pcie"):
        assert len(report["connections"]["cable1_LO"]["sink"]) == 2
        d = deepcopy(report["declaration"])
        d["circuits"]["cable1"]["external_load"].reverse()
        with pytest.raises(ValueError, match="external load"):
            compile_modes(d, report["connections"])
    if product.startswith("12v"):
        assert amps["nets_A"]["GND"] == pytest.approx(50)
        assert [p["selector"] for p in report["connections"]["pin6_HI"]["source"]] == ["J3.6"]


@pytest.mark.parametrize(
    "field,match",
    [
        ("anchor", "distinct endpoint"),
        ("duplicate_group", "Repeated or non-signal"),
        ("missing", "explicit zeroes"),
        ("reverse", "equipment chain"),
        ("exclusive", "exclusive"),
        ("over", "Source limit"),
        ("return", "Conductor limit"),
        ("not_exercised", "never exercised"),
        ("power", "Invalid component_power"),
        ("bad_face", "missing face"),
        ("assignment", "expected exactly one"),
        ("contact_overlap", "Overlapping"),
        ("layer", "native copper order"),
        ("missing_return", "reference foil"),
        ("component", "Changed or ambiguous"),
        ("terminal", "aliased"),
        ("shadow", "Unknown design fields"),
        ("malformed", "expected exactly one"),
        ("automatic_power", "unsuitable"),
        ("unpaired", "pair budget"),
    ],
)
def test_malformed_design_contracts(tmp_path, project, field, match):
    board, profile = project
    d = read(profile)
    c = d["connections"]
    if field == "missing":
        del d["modes"]["single"]["currents_A"]["J3"]
    if field == "reverse":
        c["J2_GND"]["source"] = ["J3.2"]
    if field == "exclusive":
        d["exclusive"] = [["J2", "J3"]]
    if field == "over":
        d["source_limits_A"]["J1"] = 1
    if field == "return":
        d["budgets"]["GND"]["max_A"] = 1
    if field == "not_exercised":
        d["modes"].pop("split")
    if field == "power":
        d["modes"]["single"]["component_power"] = {"J2": -0.1}
    if field == "bad_face":
        c["J2_VIN"]["source_layers"] = ["B.Cu"]
    if field == "assignment":
        c["J2_VIN"]["sink"] = ["J2.2"]
    if field == "contact_overlap":
        data = compile_design(board, tmp_path)
        rows = data["connections"]
        rows["J3_VIN"]["sink"] = rows["J2_VIN"]["source"]
        rows["J3_GND"]["source"] = rows["J2_GND"]["sink"]
        with pytest.raises(ValueError, match=match):
            compile_modes(d, rows)
        return
    if field == "layer":
        d["stack"].reverse()
    if field == "anchor":
        d["returns"]["anchors"]["GND"] = ["J1.2"]
    if field == "duplicate_group":
        group = dict(anchors=d["returns"].pop("anchors"), connections=["data"])
        d["returns"]["groups"] = dict(first=group, second=group)
    if field == "missing_return":
        del d["returns"]
    if field == "component":
        d["components"]["J1"] = "LOAD"
    if field == "terminal":
        c["data"]["sink"] = ["J1.3"]
    if field == "shadow":
        d["thermal_modes"] = []
    if field == "malformed":
        c["data"]["sink"] = ["J9.5"]
    if field == "automatic_power":
        c["J2_VIN"].update(allow_trim=True, protect=False)
    if field == "unpaired":
        c["data"].update(role="differential", allow_trim=False)
    profile.write_text(json.dumps(d))
    with pytest.raises(ValueError, match=match):
        compile_design(board, tmp_path)


def test_undeclared_project_offers_intake_without_inventing_loads(tmp_path, project):
    board, profile = project
    profile.unlink()
    r = call(tmp_path, "board_intent", board=str(board))
    assert not read(r["draft"])["connections"]
    assert sorted(read(r["inventory"])["nets"]) == ["DATA", "GND", "VIN"]
    assert r["design_intent"]["coverage"] == "undeclared" and r["review_required"]
    assert not r["design_intent"]["modes"] and not profile.exists()


def test_trial_cannot_change_protected_zone_or_drop_intent(tmp_path, project):
    board, profile = project
    begin = call(tmp_path, "bulk_begin", board=str(board), intent="Freeze the design")
    b = k.LoadBoard(str(board))
    next(z for z in b.Zones() if z.GetNetname() == "VIN").SetLocalClearance(k.FromMM(0.25))
    after = tmp_path / "candidate.kicad_pcb"
    assert k.SaveBoard(str(after), b)
    plan = compile_design(board, tmp_path)["routing_plan"]
    assert authorized_changes(board, after, plan)["outside_edit_scope"] == ["VIN"]
    args = dict(
        session=begin["session"],
        expected_revision=begin["revision"],
        board=str(after),
        intent="Protected change",
    )
    rejected = call(tmp_path, "bulk_trial", **args)
    assert not rejected["accepted"] and rejected["revision"] == begin["revision"]
    assert "outside_declared_edit_scope" in rejected["reasons"]
    result = invoke("bulk_checkpoint", dict(args, replace_family=True), tmp_path)
    assert (
        not result["ok"]
        and "lose captured design intent" in Path(result["directory"], "worker.log").read_text()
    )


def test_visible_but_floating_reference_island_cannot_back_a_signal(tmp_path, project):

    board, _ = project
    b = k.LoadBoard(str(board))
    vias = [t.m_Uuid.AsString() for t in b.GetTracks() if isinstance(t, k.PCB_VIA)]
    assert len(vias) == 2
    ops = tmp_path / "remove-stitches.json"
    ops.write_text(json.dumps([dict(kind="remove_copper", uuids=vias)]))
    # GND and DATA endpoints remain joined on the front. Back fill is
    # geometrically perfect underneath DATA and has lost both stitches.
    begin = call(tmp_path, "bulk_begin", board=str(board), intent="Trace the back reference")
    draft = call(
        tmp_path,
        "bulk_apply",
        session=begin["session"],
        expected_revision=begin["revision"],
        operations=str(ops),
        intent="Remove both return stitches",
    )
    native = call(tmp_path, "bulk_receive", session=begin["session"], revision=draft["revision"])
    assert native["unconnected_items"] == 0
    report = read(native["return_paths"]["report"])
    assert native["repair_queue"]["by_rule"]["reference_island_without_anchor"] == 1
    (run,) = report["projected_runs"]
    assert not run["gaps"] and run["status"] == "reference_island_without_anchor"
    assert not report["anchor_checks"][0]["witnessed_components"]


def test_authorized_width_repair_can_advance_private_revision(tmp_path, project):
    board, profile = project
    d = read(profile)
    d["route_limits"]["DATA"]["min_width_mm"] = 0.30
    profile.write_text(json.dumps(d))
    original = sha(board)
    begin = call(tmp_path, "bulk_begin", board=str(board), intent="Check the width target")
    b = k.LoadBoard(str(board))
    trace = next(t for t in b.GetTracks() if t.GetNetname() == "DATA")
    trace.SetWidth(k.FromMM(0.30))
    after = tmp_path / "wider.kicad_pcb"
    assert k.SaveBoard(str(after), b)
    result = call(
        tmp_path,
        "bulk_trial",
        session=begin["session"],
        expected_revision=begin["revision"],
        board=str(after),
        intent="Meet the declared DATA width",
    )
    assert result["accepted"] and result["revision"] != begin["revision"], result
    assert result["design_changes"]["changed"] == ["DATA"] and result["disappeared"]
    assert sha(board) == original and not result["release_authority"]


@pytest.mark.parametrize("product", [p for p in PRODUCTS if not p.startswith("hub")])
def test_native_source_and_routed_candidate_have_separate_contracts(tmp_path, product):
    (path,) = (ROOT / "beta" / product).glob("*.kicad_pcb")
    for name in (path.name, "pcb-intent.json", "pipeline-policy.json"):
        shutil.copyfile(path.parent / name, tmp_path / name)
    d = compile_design(tmp_path / path.name, tmp_path)
    assert d["product"]["board"] == product
    assert not d["product"]["unresolved"]
    assert d["policy_sha256"] != sha(path.parent / "candidate/pcb-intent.json")
    if product.startswith("eps"):
        # Two external loads share a source and a shunt. Square the sum.
        assert len(d["connections"]["cable1_1_LO"]["sink"]) == 4
        assert d["allocations"]["balanced"]["series_W"]["RS1"] == pytest.approx(14.6**2 * 0.0005)
        changed = read(tmp_path / "pcb-intent.json")
        changed["connections"]["cable1_1_LO"]["sink"][0]["count"] = 3
        (tmp_path / "pcb-intent.json").write_text(json.dumps(changed))
        with pytest.raises(ValueError, match="bank changed"):
            compile_design(tmp_path / path.name, tmp_path)
    if product.startswith("atx"):
        assert d["connections"]["standby_lo"]["source"][0]["selector"] == "RS4.3"
        assert d["product"]["matched_ratings_A"]["/SENSE12V_HI"] == 12


def test_batch_reviews_survive_one_bad_input(tmp_path, project):
    board, profile = project
    disconnected = ROOT / "tests/fixtures/pcb-review/open/coupon.kicad_pcb"
    result = invoke(
        "board_review", {"boards": [str(board), "absent.kicad_pcb", str(disconnected)]}, tmp_path
    )
    assert not result["ok"] and not result["release_authority"]
    assert result["completed"] == 2 and result["failed"] == 1 and result["review_required"]
    clean, missing, opened = read(result["report"])["projects"]
    assert not clean["review_required"] and clean["profile_sha256"] == sha(profile)
    assert not missing["complete"] and "absent.kicad_pcb" in missing["error"]
    assert opened["opens"] and opened["session"] != clean["session"]
    assert opened["input_sha256"] == sha(disconnected)
    assert opened["first"][0]["rule"] == "separate_pad_groups"
    with Path(result["plan"]).open(encoding="utf-8-sig") as stream:
        actions = list(csv.DictReader(stream))
    assert len(actions) == opened["actions"]
    assert all(a["checked_sha256"] == opened["checked_sha256"] for a in actions)
    ids = [i for a in actions for i in json.loads(a["target_ids"])]
    assert len(ids) == len(set(ids)) == opened["findings"]
    assert json.loads(actions[0]["nets"]) == ["BUS"]
    assert len(read(opened["queue"])["rows"][0]["evidence"]["contact_groups"]) == 2


@pytest.mark.parametrize("packed", [True, False])
def test_electrode_average_and_missing_cells(packed):
    from cec_thermal_weighted_boundaries import bank_voltages
    import numpy as np

    cells = [(0, 1, 2), (1, 2, 3)]
    field = dict(V=np.array([0.002, 0.007, 0.004]), nodes=np.array([cells[0], (4, 5, 6), cells[1]]))
    if not packed:
        field["node_of"] = {cells[0]: 0, cells[1]: 2}
    bank = dict(amps=2, refs=["J"], pad_uuids=["J/b", "J/a"])
    row = bank_voltages(field, {"src": [(bank, cells)]})["src"][0]
    assert row["pad_uuids"] == ["J/a", "J/b"]
    assert row["mean_mV"] == 3 and row["cell_count"] == 2
    with pytest.raises(ValueError, match="contact_missing"):
        bank_voltages(field, {"src": [(bank, [(1, 1, 1)])]})
    field["V"][0] = np.nan
    with pytest.raises(ValueError, match="nonfinite"):
        bank_voltages(field, {"src": [(bank, cells)]})


def test_loop_voltage_uses_independent_datums_and_shared_series_current(tmp_path, project):
    from cec_toolkit.circuit_results import evaluate

    board, _ = project
    design = compile_design(board, tmp_path)
    allocation = design["allocations"]["split"]
    # Add a shared 1 milliohm link to a hand-calculated two-load network.
    allocation.update(
        series_mV={"R": 2}, series_W={"R": 0.004}, series_devices={"J2": ["R"], "J3": ["R"]}
    )

    def bank(leg, side, amps, mv):
        pins = design["connections"][leg][side]
        return dict(amps=amps, mean_mV=mv, pad_uuids=sorted(p["uuid"] for p in pins))

    contacts = {
        "VIN": dict(
            src=[bank("J2_VIN", "source", 2, 101)],
            sink=[bank("J2_VIN", "sink", 1.5, 99), bank("J3_VIN", "sink", 0.5, 100)],
        ),
        "GND": dict(
            src=[bank("J2_GND", "source", 1.5, 11), bank("J3_GND", "source", 0.5, 10.5)],
            sink=[bank("J2_GND", "sink", 2, 10)],
        ),
    }
    run = dict(usable=True, bank_potentials=contacts, copper_W={"VIN": 0.0035, "GND": 0.00175})
    mesh = dict(
        errors=[], runs=[run, deepcopy(run), deepcopy(run)], tolerances=dict(relative_loss=0.05)
    )
    issues, missing = [], []
    results = evaluate(design, "split", mesh, issues, missing)
    assert not (issues or missing or mesh["errors"])
    assert results["J2"]["worst_drop_mV"] == 5 and results["J3"]["worst_drop_mV"] == 3.5
    assert run["loop_power"]["terminal_W"] == pytest.approx(0.00925)
    contacts["GND"]["sink"][0]["amps"] = 1.5
    with pytest.raises(ValueError, match="Electrode current"):
        evaluate(design, "split", mesh, [], [])
    contacts["GND"]["sink"][0]["amps"] = 2
    run["copper_W"]["VIN"] = 0
    with pytest.raises(ValueError, match="reconcile"):
        evaluate(design, "split", mesh, [], [])


def test_signal_jumper_declaration_cannot_create_copper_or_bridge_an_open(tmp_path):
    import cec_component_jumper_metadata as jumpers
    from test_component_jumper_metadata import board_fixture, exported
    from cec_toolkit.design_native import bind, inventory

    path = board_fixture(tmp_path)

    def check(role="signal", *, dnp=False, disconnected=False):
        b = k.LoadBoard(str(path))
        b.FindFootprintByReference("X72").SetDNP(dnp)
        target = "X72.6"
        if disconnected:
            # A third contact carries the same net label but has no path to either jumper pad.
            fp = k.FOOTPRINT(b)
            fp.SetReference("J8")
            b.Add(fp)
            pad = k.PAD(fp)
            pad.SetNumber("1")
            pad.SetPosition(k.VECTOR2I(50_000_000, 50_000_000))
            pad.SetNet(b.FindNet("signal-P"))
            fp.Add(pad)
            target = "J8.1"
        data = dict(
            connections=dict(path=dict(net="signal-P", role=role, source=["X72.1"], sink=[target]))
        )
        paths, _, issues, _, _ = bind(b, data, inventory(b))
        row = paths["path"]
        assert not row["native_continuity"] and row["copper_unreached"]
        assert row["intent_continuity"] == (not any(i["type"] == "intent_open" for i in issues))
        return row

    assert not check()["intent_continuity"]
    jumpers.apply_saved(path, jumpers.from_export(exported()))
    row = check()
    assert row["intent_continuity"] and row["jumper_links"][0]["pins"] == ["1", "6"]
    assert not check(dnp=True)["intent_continuity"]
    assert not check(disconnected=True)["intent_continuity"]
    assert not check("power")["intent_continuity"]
