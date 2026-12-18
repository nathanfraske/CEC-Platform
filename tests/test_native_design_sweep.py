"""Regression cases for source discovery, schematic connectivity and native DRC."""

import hashlib
import json
from pathlib import Path
import runpy
import shutil
import subprocess
import xml.etree.ElementTree as ET

import pytest

from cec_beta_manifest import PROJECTS
from cec_layout_archive import verified_archive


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


@pytest.mark.parametrize("product", [p["board"] for p in PROJECTS if p["wave"]])
def test_routed_product_matches_live_schematic_and_survives_refill(tmp_path, product):
    import pcbnew
    import cec_constraints as checks

    directory = ROOT / "beta" / product
    (layout,) = (directory / "candidate").glob("*.kicad_pcb")
    native = pcbnew.LoadBoard(str(layout))
    ok, detail = checks._chk_sch_pcb_sync(native, str(layout), {})
    assert ok, detail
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
