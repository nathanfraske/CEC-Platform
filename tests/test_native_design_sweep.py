"""Regression cases for source discovery, schematic connectivity and native DRC."""

import hashlib
import json
from decimal import Decimal
from pathlib import Path
import runpy
import shutil
import subprocess
import xml.etree.ElementTree as ET

import pytest

from cec_beta_manifest import PROJECTS, STANDARD_MAIN_BOARDS
from cec_layout_archive import verified_archive
from cec_sch_lint import first_string, iter_children


ROOT = Path(__file__).resolve().parents[1]
AUDIT = runpy.run_path(str(ROOT / "scripts/audit-sch.py"))["audit"]


def findings(tmp_path, content):
    sheet = tmp_path / "test.kicad_sch"
    sheet.write_text(f"(kicad_sch {content})", encoding="utf-8")
    result, errors = AUDIT(sheet)
    assert not errors
    return {k: v for k, v in result.items() if v}


def test_wire_interior_needs_exact_contact_and_a_junction_for_a_branch(tmp_path):
    wires = """
    (wire (pts (xy 0 0) (xy 5.08 0)))
    (label "IN" (at 0 0 0)) (label "OUT" (at 5.08 0 0))
    (label "TAP" (at 1.27 0 0))
    (wire
      (pts (xy 2.54 0) (xy 2.54 2.54)))
    (label "BRANCH" (at 2.54 2.54 0))
    """
    assert findings(tmp_path, wires) == {"unconnected_wire_endpoint": [(2.54, 0)]}
    joined = wires + "(junction (at 2.54 0))"
    assert not findings(tmp_path, joined)
    detached = findings(tmp_path, joined.replace("1.27 0 0", "1.27 0.000001 0"))
    assert detached["label_dangling"] == detached["endpoint_off_grid"] == [(1.27, 0.000001)]
    assert findings(tmp_path, "(junction (at 0 0)) (wire (pts (xy 0 0) (xy 1.27 0)))") == {
        "unconnected_wire_endpoint": [(0, 0), (1.27, 0)]
    }


def test_cached_symbol_uses_qualified_id_and_only_the_placed_unit(tmp_path):
    def pin(x):
        return f'(pin passive line (at {x} 0 0) (name "{"a" * 300}") (number "1"))'

    content = f"""
    (lib_symbols
      (symbol "other:R" (symbol "R_1_1" {pin(1.27)}))
      (symbol "local:R" (symbol "R_0_1" {pin(0)})
        (symbol "R_1_1" {pin(2.54)}) (symbol "R_2_1" {pin(3.81)})
        (symbol "R_1_2" {pin(5.08)})))
    (symbol (lib_id "local:R") (at 0 0 90) (unit 1) (property "Reference" "R1"))
    (no_connect (at 0 0)) (no_connect (at 0 -2.54))
    """
    assert not findings(tmp_path, content)
    bad = content + " ".join(f"(no_connect (at 0 -{x}))" for x in (1.27, 3.81, 5.08))
    assert findings(tmp_path, bad) == {"no_connect_dangling": [(0, -1.27), (0, -3.81), (0, -5.08)]}
    missing = content.replace('lib_id "local:R"', 'lib_id "absent:R"')
    assert findings(tmp_path, missing)["missing_lib_symbol"] == ["absent:R"]


def test_archive_cannot_hide_new_content_or_an_active_board(tmp_path):
    inventory = tmp_path / "old-revisions/layouts.sha256"
    inventory.parent.mkdir()
    skeleton = tmp_path / "checkpoints/review-one/boards/example/board.pourfirst-skeleton.kicad_pcb"
    skeleton.parent.mkdir(parents=True)
    routed = skeleton.with_name("board.kicad_pcb")
    skeleton.write_bytes(b"(kicad_pcb (footprint ...))")
    digest = hashlib.sha256(skeleton.read_bytes()).hexdigest()
    name = skeleton.relative_to(tmp_path).as_posix()
    inventory.write_text(f"{digest}  {name}\n")
    with pytest.raises(FileNotFoundError):
        verified_archive(tmp_path)
    shutil.copy2(skeleton, routed)
    assert verified_archive(tmp_path) == [name]
    skeleton.write_bytes(b"changed")
    with pytest.raises(ValueError, match="Changed"):
        verified_archive(tmp_path)
    for invalid in ("beta/example/board.kicad_pcb", "old-revisions/../beta/board.kicad_pcb",
                    routed.relative_to(tmp_path).as_posix()):
        inventory.write_text(f"{digest}  {invalid}\n")
        with pytest.raises(ValueError, match="archived layout path"):
            verified_archive(tmp_path)


def test_kvm_fused_input_is_separate_from_ground(tmp_path):
    sheet = ROOT / "modules/ent-kvm-carrier/ent-kvm-carrier.kicad_sch"
    target = tmp_path / "kvm.xml"
    subprocess.run(["kicad-cli", "sch", "export", "netlist", "--format", "kicadxml",
                    "-o", target, sheet], check=True, timeout=90)
    pins = {net.get("name"): {(n.get("ref"), n.get("pin")) for n in net.findall("node")}
            for net in ET.parse(target).findall("nets/net")}
    assert pins["/08-compute-power/MAIN5V_F"] == {
        ("F1", "2"), ("C30", "1"), ("D6", "1"), *(("U7", str(p)) for p in range(9, 14))
    }
    assert {("D6", "2"), ("C30", "2"), ("U7", "16"), ("U7", "21")} <= pins["GND"]


def verify_name_pins(root):
    """Replay default ERC before the project-specific label severity is loaded."""
    report = root.with_suffix(".erc.json")
    subprocess.run(["kicad-cli", "sch", "erc", "--format", "json", "--severity-error",
                    "-o", report, root], check=True, timeout=60)
    hits = [(s["path"], v) for s in json.loads(report.read_text())["sheets"] for v in s["violations"]]
    if not hits:
        return

    # KiCad reports a lone root naming stub as dangling. Prove the *same*
    # local label ends on its named sheet pin and actually names a live net.
    def point(xy):
        return tuple(map(Decimal, xy[3:-1].split()[:2]))

    labels, pins, wires = {}, {}, []
    for tag, block in iter_children(root.read_text(encoding="utf-8").strip()):
        if tag == "label":
            fields = dict(iter_children(block))
            labels[first_string(fields["uuid"])] = (first_string(block), point(fields["at"]))
        elif tag == "sheet":
            for kind, pin in iter_children(block):
                if kind == "pin":
                    pins[point(dict(iter_children(pin))["at"])] = first_string(pin)
        elif tag == "wire":
            pts = dict(iter_children(block))["pts"]
            wires.append(tuple(point(xy) for kind, xy in iter_children(pts) if kind == "xy"))

    xml = root.with_suffix(".xml")
    subprocess.run(["kicad-cli", "sch", "export", "netlist", "--format", "kicadxml",
                    "-o", xml, root], check=True, timeout=60)
    nets = {net.get("name"): {(n.get("ref"), n.get("pin")) for n in net.findall("node")}
            for net in ET.parse(xml).findall("nets/net")}
    for path, violation in hits:
        assert path == "/" and violation["type"] == "label_dangling", (root, path, violation)
        (item,) = violation["items"]
        name, start = labels[item["uuid"]]
        (end,) = [b if a == start else a for a, b in wires if start in (a, b)]
        assert start != end and pins[end] == name, (root, name, start, end)
        assert len(nets["/" + name]) >= 2, (root, name)


def test_standard_projects_get_native_erc_through_thin_parents_and_draft_markers(tmp_path):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for name in ("_common.sh", "check-all.sh", "erc.sh", "kicad-cli.sh", "audit-sch.py",
                 "cec_sch.py", "cec_sch_layout.py", "cec_sch_lint.py", "cec_beta_manifest.py"):
        shutil.copy2(ROOT / "scripts" / name, scripts)
    shutil.copy2(ROOT / "versions.env", tmp_path)
    roots = []
    for item in PROJECTS:
        if item["board"] not in STANDARD_MAIN_BOARDS:
            continue
        rel = Path("beta", item["directory"])
        target = tmp_path / rel
        target.mkdir(parents=True)
        (target / "DRAFT").touch()
        for source in (ROOT / rel).glob("*.kicad_sch"):
            shutil.copy2(source, target)
        roots.append(rel / item["schematic"])
        verify_name_pins(tmp_path / roots[-1])
        shutil.copy2((ROOT / roots[-1]).with_suffix(".kicad_pro"), target)
    sweep = subprocess.run([scripts / "check-all.sh"], cwd=tmp_path, capture_output=True,
                           text=True, timeout=120)
    assert sweep.returncode == 0, sweep.stderr
    reports = tmp_path / "build/check-all"
    assert set(reports.rglob("erc.json")) == {reports / r.with_suffix("") / "erc.json" for r in roots}
    for report in reports.rglob("erc.json"):
        sheets = json.loads(report.read_text())["sheets"]
        assert len(sheets) > 1 and not any(s["violations"] for s in sheets)


def test_unqualified_atx_ground_vias_still_fail_geometry_conformance():
    """Frozen counterexample. A native via-group rule cannot qualify the barrel."""
    import pcbnew
    from cec_constraints import CHECKERS

    path = (ROOT / "checkpoints/review-20261105-outline-compaction/boards"
            / "atx-24pin-rev3/board.kicad_pcb")
    board = pcbnew.LoadBoard(str(path))
    ok, detail, failures = CHECKERS["netclass-geometry-conformance"](board, str(path), {})
    assert ok is False, detail
    # One stitch with no bounded SMD connection and one partial C21.2 overlap.
    witnesses = {"1076641b-2a27-468c-9995-9d74a0e78441", "37c7b200-d194-4cad-8ffc-72a2ebb2b071"}
    drills = {uid for row in failures if row["net"] == "GND" and row["kind"] == "via_drill"
              for uid in row["uuids"]}
    assert witnesses <= drills and len(drills) == 12

    # The repair retains the original twelve native identities. A stitch has
    # to reach both planes. The one small barrel needs a real land as well.
    import cec_fab_profile as fab

    (live,) = (ROOT / "beta/atx-24pin-rev3/candidate").glob("*.kicad_pcb")
    updated = pcbnew.LoadBoard(str(live))
    conn = updated.GetConnectivity()
    vias = {v.m_Uuid.AsString(): v for v in updated.GetTracks() if isinstance(v, pcbnew.PCB_VIA)}
    (pad,) = (p for p in updated.GetPads()
              if p.GetParentFootprint().GetReference() == "C21" and p.GetNumber() == "2")
    for uid in drills:
        via = vias[uid]
        assert via.IsLocked() and via.GetNetname() == "GND"
        planes = {updated.GetLayerName(lid) for lid in via.GetLayerSet().CuStack()
                  if conn.IsConnectedOnLayer(via, lid)}
        assert {"GND", "GND2"} <= planes
        if uid.startswith("37c7b200-"):
            assert "F.Cu" in planes
            assert via.GetPrimaryDrillFilledFlag() and via.GetPrimaryDrillCappedFlag()
            ok, why = fab.via_pad_decision(updated, pad, via.GetPosition(),
                                            via.GetWidth(pcbnew.F_Cu) + 20_000,
                                            via.GetDrillValue(), via.GetNetCode())
            assert ok, why
        else:
            assert via.GetDrillValue() >= 300_000
            assert min(via.GetWidth(lid) for lid in via.GetLayerSet().CuStack()) >= 600_000
            assert not via.GetParentGroup()


@pytest.mark.parametrize("isolated", [False, True])
def test_refill_preserves_fab_and_assembly_properties(tmp_path, isolated):
    import pcbnew
    import cec_fr

    (source,) = (ROOT / "beta/atx-24pin-rev3/candidate").glob("*.kicad_pcb")
    layout = tmp_path / source.name
    for suffix in (".kicad_pcb", ".kicad_pro", ".kicad_dru"):
        shutil.copy2(source.with_suffix(suffix), tmp_path)
    def properties(board):
        return {str(k): str(v) for k, v in board.GetProperties().asdict().items()}

    before = properties(pcbnew.LoadBoard(str(layout)))
    assert {"CEC_FAB_PROFILE", "CEC_ASSEMBLY_POLICY", "CEC_VIA_PROTECTION"} <= set(before)
    refill = cec_fr.refill_zones_isolated if isolated else cec_fr.refill_zones
    assert refill(str(layout))
    updated = pcbnew.LoadBoard(str(layout))
    assert properties(updated) == before
    assert any(z.IsFilled() for z in updated.Zones())
    for suffix in (".kicad_pro", ".kicad_dru"):
        assert source.with_suffix(suffix).read_bytes() == layout.with_suffix(suffix).read_bytes()


def test_refill_checks_original_fill_and_never_installs_a_failed_save(tmp_path, monkeypatch):
    import cec_fr
    import cec_native_save
    import cec_zone_fill

    (source,) = (ROOT / "beta/eps-8pin-rev3/candidate").glob("*.kicad_pcb")
    layout = tmp_path / source.name
    original = source.read_bytes()
    layout.write_bytes(original)
    observed = []

    def refuse(board):
        observed.append(any(z.IsFilled() for z in board.Zones()))
        raise RuntimeError("unsupported source fill")

    def broken_writer(path, board):
        Path(path).write_bytes(b"incomplete native save")
        observed.append(True)
        raise OSError("failed verification")

    with monkeypatch.context() as guard:
        guard.setattr(cec_zone_fill, "_assert_unowned_refill_safe", refuse)
        assert not cec_fr.refill_zones(str(layout))
    assert observed == [True] and layout.read_bytes() == original
    monkeypatch.setattr(cec_native_save, "save_private_board", broken_writer)
    assert not cec_fr.refill_zones(str(layout))
    assert observed == [True, True] and layout.read_bytes() == original


def test_saved_copper_replay_keeps_unresolved_items_visible():
    import cec_copper_review as review

    folder = ROOT / "checkpoints/review-20261218-copper-repairs"
    receipt = json.loads((folder / "receipt.json").read_text())
    assert not receipt["release_accepted"] and not receipt["route_gate_passed"]
    assert {r["board"] for r in receipt["boards"]} == set(STANDARD_MAIN_BOARDS) - {"pcie-8pin-2port"}
    for row in receipt["boards"]:
        pcb = folder / row["path"]
        ledger = pcb.with_name("route-changes.csv")
        assert hashlib.sha256(ledger.read_bytes()).hexdigest() == row["route_changes_sha256"]
        assert hashlib.sha256((ROOT / row["previous_source"]).read_bytes()).hexdigest() == row["previous_sha256"]
        assert not row["bulk_trial"]["accepted"] and row["bulk_trial"]["reasons"]
        assert row["bulk_trial"]["trial"]["state"] == "native_checks_passed"
        for name, entry in row["input_family"].items():
            assert hashlib.sha256((pcb.parent / name).read_bytes()).hexdigest() == entry["sha256"]
        candidate = ROOT / "beta" / row["board"] / "candidate"
        (live,) = candidate.glob("*.kicad_pcb")
        evidence = review.review(live)
        counts = evidence["counts"]
        assert counts["duplicate_route_ids"] == counts["unqualified_via_pad"] == 0
        assert counts["netclass"] <= row["after"]["netclass"] < row["before"]["netclass"]
        for metric in ("corridor_tracks", "corridor_vias", "zone_pads", "zone_tracks", "zone_vias"):
            if row["after"][metric] is not None:
                assert counts[metric] is not None and counts[metric] <= row["after"][metric]
        if evidence["sha256"] == row["sha256"]:
            assert counts == row["after"]
            assert evidence["screen_clear"] == row["screen_clear"]
            grade = json.loads((candidate / "candidate.json").read_text())["grade"]
            assert grade["netclass_geometry_ok"] == (counts["netclass"] == 0)
            for field in ("tracks", "vias", "parts"):
                assert grade["foreign"][field] == evidence["zone_outlines"]["n_" + field]
        if row["board"] == "pcie-8pin-3port":
            assert evidence["screen_clear"] and evidence["corridor"]["applicable"]
        if row["board"] == "eps-8pin-rev3" and counts["zone_pads"]:
            assert not evidence["screen_clear"]
            pads = [i for i in evidence["zone_outlines"]["items"] if i["kind"] == "pad"]
            assert len(pads) == len({i["uuid"] for i in pads}) == counts["zone_pads"]
            assert all(i["ref"] in {"TB13", "TB14"} and i["layer"] == "B.Cu" for i in pads)


@pytest.mark.parametrize("product,source", [(p, False) for p in STANDARD_MAIN_BOARDS]
                         + [("12vhpwr-standard", True)])
def test_routed_product_matches_live_schematic_and_survives_refill(tmp_path, product, source):
    import pcbnew
    import cec_constraints as checks

    directory = ROOT / "beta" / product
    (layout,) = (directory if source else directory / "candidate").glob("*.kicad_pcb")
    meta = json.loads((directory / "candidate/candidate.json").read_text())
    if source:
        (reference,) = (directory / "candidate").glob("*.kicad_pcb")
        assert layout.read_bytes() == reference.read_bytes()
    else:
        receipt = ROOT / meta["receipt"]
        assert hashlib.sha256(receipt.read_bytes()).hexdigest() == meta["receipt_sha256"]
        (row,) = (r for r in json.loads(receipt.read_text())["boards"] if r["board"] == product)
        assert receipt.parent / row["path"] == ROOT / meta["source"]
        assert row["sha256"] == meta["source_sha256"]
        for suffix in (".kicad_pcb", ".kicad_dru"):
            data = layout.with_suffix(suffix).read_bytes()
            assert hashlib.sha256(data).hexdigest() == row["input_family"]["board" + suffix]["sha256"]
        assert meta["release_accepted"] is False
    native = pcbnew.LoadBoard(str(layout))
    if product == "eps-8pin-rev3":
        import cec_fab_profile as fab

        (clock,) = (v for v in native.GetTracks()
                    if v.m_Uuid.AsString() == "5d9ce1c5-d905-4bf0-9e99-42cccc8df96f")
        (land,) = (p for p in native.GetPads()
                   if p.GetParentFootprint().GetReference() == "U1" and p.GetNumber() == "25")
        assert clock.GetPrimaryDrillFilledFlag() and clock.GetPrimaryDrillCappedFlag()
        assert clock.GetPosition() == land.GetPosition()
        ok, why = fab.local_pofv_via_decision(native, clock)
        assert ok, why
        ok, why = fab.via_pad_decision(native, land, clock.GetPosition(),
                                        clock.GetWidth(pcbnew.F_Cu) + 20_000,
                                        clock.GetDrillValue(), clock.GetNetCode())
        assert ok, why
    ok, detail = checks._chk_sch_pcb_sync(native, str(layout), {})
    assert ok, detail
    if product in ("hub-standard-rev2", "atx-24pin-rev3"):
        # Run through the regular policy resolver in both directions. The
        # opposing member must be the other routed board in this checkout.
        policy = json.loads((directory / "pipeline-policy.json").read_text())["params"]["assembly_envelope"]
        pair = json.loads((ROOT / policy["pair"]).read_text())
        assert ROOT / pair[policy["role"]]["path"] == layout
        ctx = {}
        ok, detail = checks._chk_paired_assembly_envelope(native, str(layout), ctx)
        assert ok, detail
        result = ctx["assembly_envelope"]
        assert result["authority_unchanged"] and not result["release_accepted"]
        assert result["contacts"] and result["vent_reservations"] and result["hardware"]
    for suffix in (".kicad_pcb", ".kicad_pro", ".kicad_dru"):
        shutil.copy2(layout.with_suffix(suffix), tmp_path)
    project = json.loads((tmp_path / layout.with_suffix(".kicad_pro").name).read_text())
    assert not project["board"]["design_settings"].get("drc_exclusions")
    root = next(p["schematic"] for p in PROJECTS if p["board"] == product)
    for sch in directory.glob("*.kicad_sch"):
        shutil.copy2(sch, tmp_path / (layout.with_suffix(".kicad_sch").name if sch.name == root else sch.name))
    report = tmp_path / "refill.json"
    subprocess.run(["kicad-cli", "pcb", "drc", "--schematic-parity", "--refill-zones",
                    "--all-track-errors", "--exit-code-violations", "--severity-error",
                    "--format", "json", "-o", report, tmp_path / layout.name], check=True, timeout=180)
    result = json.loads(report.read_text())
    assert result["violations"] == result["unconnected_items"] == result["schematic_parity"] == []
