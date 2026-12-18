"""Native assembly-layer evidence across face, net, population and ownership."""

import json
from pathlib import Path

import pytest

from cec_toolkit import assembly_layers as layers
from cec_toolkit.paths import sha

k = pytest.importorskip("pcbnew")


@pytest.fixture
def board():
    b = k.BOARD()
    b.Add(k.NETINFO_ITEM(b, "COMMON"))
    return b


def part(b, ref, dnp=False):
    f = k.FOOTPRINT(b)
    b.Add(f)
    f.SetReference(ref)
    f.SetDNP(dnp)
    for field in f.GetFields():
        field.SetVisible(False)
    return f


def land(b, f, x, number="1", *, back=False, margin=0, paste=False):
    pad = k.PAD(f)
    f.Add(pad)
    pad.SetAttribute(k.PAD_ATTRIB_SMD)
    pad.SetShape(k.PAD_SHAPE_RECT)
    pad.SetSize(k.VECTOR2I_MM(1, 1))
    pad.SetNumber(number)
    pad.SetPosition(k.VECTOR2I_MM(x, 10))
    pad.SetNet(b.FindNet("COMMON"))
    mask = k.LSET()
    mask.AddLayer(k.B_Cu if back else k.F_Cu)
    mask.AddLayer(k.B_Mask if back else k.F_Mask)
    if paste:
        mask.AddLayer(k.B_Paste if back else k.F_Paste)
    pad.SetLayerSet(mask)
    if margin:
        pad.SetLocalSolderMaskMargin(k.FromMM(margin))
    return pad


def line(owner, layer, x1=10, x2=10.2):
    item = k.PCB_SHAPE(owner)
    item.SetShape(k.SHAPE_T_SEGMENT)
    item.SetLayer(layer)
    item.SetStart(k.VECTOR2I_MM(x1, 10))
    item.SetEnd(k.VECTOR2I_MM(x2, 10))
    item.SetWidth(k.FromMM(0.05))
    owner.Add(item)
    return item


def save(board, folder):
    path = folder / "layers.kicad_pcb"
    assert k.SaveBoard(str(path), board)
    return path


def test_wide_ink_arc_past_center_remains_visible(board):
    import shapely as sh
    arc = k.PCB_SHAPE(board)
    arc.SetLayer(k.F_SilkS)
    arc.SetShape(k.SHAPE_T_ARC)
    arc.SetArcGeometry(k.VECTOR2I_MM(62.453, 36.7), k.VECTOR2I_MM(62.739, 36.854),
                       k.VECTOR2I_MM(62.75, 37.151))
    arc.SetWidth(k.FromMM(.704))
    board.Add(arc)
    ink = layers._shape(arc, k.F_SilkS)
    assert ink.is_valid and ink.area == pytest.approx(.846, abs=.004)
    assert ink.contains(sh.Point(62.739, 36.854))
    assert not ink.intersects(sh.Point(62.102, 37.48))
    assert arc.GetWidth() == k.FromMM(.704)


def test_same_net_mask_merge_crosses_parts_even_through_a_mask_graphic(board, tmp_path):
    a, b = part(board, "Q1"), part(board, "R71")
    land(board, a, 10, "3")
    land(board, b, 11.3)
    land(board, part(board, "OTHER"), 10, back=True)
    assert not layers.audit(save(board, tmp_path))["findings"]
    bridge = line(board, k.F_Mask, 10.4, 10.9)
    path = save(board, tmp_path)
    before = sha(path)
    report = layers.audit(path)
    assert report["complete"] and not report["release_authority"]
    (merge,) = report["findings"]
    assert merge["type"] == "cross_part_mask_opening" and merge["net"] == "COMMON"
    assert {q["ref"] for q in merge["items"]} == {"Q1", "R71", None}
    assert bridge.m_Uuid.AsString() in merge["native_uuids"]
    assert sha(path) == before


@pytest.mark.parametrize(
    "distance,rule", [(1.2, "narrow_mask_web"), (1.08, "mask_openings_touch"), (1.04, None)]
)
def test_same_package_web_uses_native_expansion(board, tmp_path, distance, rule):
    f = part(board, "U90")
    land(board, f, 10, back=True, margin=0.04)
    land(board, f, 10 + distance, "2", back=True, margin=0.04)
    path = save(board, tmp_path)
    report = layers.audit(path)
    assert report["complete"]
    if rule is None:
        assert not report["findings"]
        return
    (row,) = report["findings"]
    assert row["type"] == rule and row["layer"] == "B.Mask"
    assert row["width_mm"] == pytest.approx(distance - 1.08, abs=1e-8)
    assert len(layers.audit(path, mask_web_review_mm=0)["findings"]) == int(distance == 1.08)


def test_silk_on_foreign_opening_and_other_ink_preserves_owner(board, tmp_path):
    first, second = part(board, "C8"), part(board, "J3")
    land(board, first, 10)
    line(first, k.F_SilkS)
    line(second, k.B_SilkS)
    assert not layers.audit(save(board, tmp_path))["findings"]
    other = line(second, k.F_SilkS)
    report = layers.audit(save(board, tmp_path))
    assert report["summary"]["by_rule"] == {"cross_part_silk_overlap": 1, "silk_over_other_mask": 1}
    assert all(other.m_Uuid.AsString() in r["native_uuids"] for r in report["findings"])


def test_only_an_exposed_via_can_join_openings_on_its_face(board, tmp_path):
    land(board, part(board, "P1"), 10)
    land(board, part(board, "P2"), 11.3)
    via = k.PCB_VIA(board)
    via.SetViaType(k.VIATYPE_THROUGH)
    via.SetLayerPair(k.F_Cu, k.B_Cu)
    via.SetNet(board.FindNet("COMMON"))
    via.SetPosition(k.VECTOR2I_MM(10.65, 10))
    via.SetWidth(k.FromMM(0.45))
    via.SetDrill(k.FromMM(0.2))
    board.Add(via)
    via.SetFrontTentingMode(k.TENTING_MODE_TENTED)
    via.SetBackTentingMode(k.TENTING_MODE_NOT_TENTED)
    assert not layers.audit(save(board, tmp_path))["findings"]
    via.SetFrontTentingMode(k.TENTING_MODE_NOT_TENTED)
    (r,) = layers.audit(save(board, tmp_path))["findings"]
    assert r["type"] == "cross_part_mask_opening"
    assert via.m_Uuid.AsString() in r["native_uuids"]


def test_ink_ring_hole_remains_clear(board, tmp_path):
    land(board, part(board, "D1"), 10)
    ring = k.PCB_SHAPE(board)
    ring.SetShape(k.SHAPE_T_CIRCLE)
    ring.SetLayer(k.F_SilkS)
    ring.SetStart(k.VECTOR2I_MM(10, 10))
    ring.SetEnd(k.VECTOR2I_MM(11, 10))
    ring.SetWidth(k.FromMM(0.15))
    board.Add(ring)
    report = layers.audit(save(board, tmp_path))
    assert report["complete"] and not report["findings"]


@pytest.mark.parametrize("back", [False, True])
def test_dnp_paste_uses_native_population_and_checks_external_stencil(board, tmp_path, back):
    fp = part(board, "C61", True)
    land(board, fp, 10, back=back, paste=True)
    bom = part(board, "J1")
    bom.SetExcludedFromBOM(True)
    land(board, bom, 14, paste=True)
    opposite = k.F_Paste if back else k.B_Paste
    line(board, opposite)
    path = save(board, tmp_path)
    (r,) = layers.audit(path)["findings"]
    assert r["type"] == "dnp_paste" and r["basis"] == "owned_aperture" and r["id"] == "C61.1"
    line(board, k.B_Paste if back else k.F_Paste)
    rows = layers.audit(save(board, tmp_path))["findings"]
    assert {r["basis"] for r in rows} == {"owned_aperture", "external_aperture_overlap"}
    fp.SetDNP(False)
    assert not layers.audit(save(board, tmp_path))["findings"]


@pytest.mark.parametrize("back", [True, False])
def test_fitted_rectangle_over_foreign_stencil_apertures_without_dnp(board, tmp_path, back):
    connector, resistor = part(board, "J3"), part(board, "R722")
    land(board, resistor, 10, back=back, paste=True)
    land(board, resistor, 12, "2", back=back, paste=True)
    land(board, connector, 11, back=back, paste=True)
    art = k.PCB_SHAPE(connector)
    art.SetShape(k.SHAPE_T_RECTANGLE)
    art.SetStart(k.VECTOR2I_MM(9.75, 9))
    art.SetEnd(k.VECTOR2I_MM(12.5, 11))
    art.SetWidth(0)
    art.SetFillMode(k.FILL_T_FILLED_SHAPE)
    connector.Add(art)
    art.SetLayer(k.F_Paste if back else k.B_Paste)
    opposite = layers.audit(save(board, tmp_path))
    assert not [r for r in opposite["findings"] if r["type"] == "cross_part_paste_overlap"]
    art.SetLayer(k.B_Paste if back else k.F_Paste)
    report = layers.audit(save(board, tmp_path))
    assert report["complete"]
    rows = [r for r in report["findings"] if r["type"] == "cross_part_paste_overlap"]
    assert sorted(r["area_mm2"] for r in rows) == pytest.approx([0.75, 1])
    assert all(r["layer"] == ("B.Paste" if back else "F.Paste") for r in rows)
    assert all(art.m_Uuid.AsString() in r["native_uuids"] for r in rows)


def test_unmeasured_stencil_keeps_dnp_declaration(board, tmp_path, monkeypatch):
    fp = part(board, "C61", True)
    line(fp, k.F_Paste)

    def fail(*args):
        raise ValueError("unavailable")

    monkeypatch.setattr(layers, "_shape", fail)
    report = layers.audit(save(board, tmp_path))
    assert not report["complete"] and report["unresolved"][0]["layer"] == "F.Paste"
    (finding,) = report["findings"]
    assert finding["type"] == "dnp_paste" and finding["basis"] == "native_layer_unmeasured"


def test_failed_shape_does_not_suppress_other_side_or_paste(board, tmp_path, monkeypatch):
    land(board, part(board, "J1"), 10)
    land(board, part(board, "D2", True), 12, back=True, paste=True)
    original = layers._shape

    def fail(item, layer, margin):
        if layer == k.F_Cu:
            raise ValueError("bad_mask")
        return original(item, layer, margin)

    monkeypatch.setattr(layers, "_shape", fail)
    report = layers.audit(save(board, tmp_path))
    assert not report["complete"] and report["unresolved"][0]["reason"] == "bad_mask"
    assert report["summary"]["by_rule"] == {"dnp_paste": 1}


@pytest.mark.parametrize("limit", [None, 0])
def test_fab_and_receive_include_same_physical_evidence(board, tmp_path, monkeypatch, limit):
    from cec_route_quality import analyze_board
    from cec_toolkit.runtime import invoke
    from cec_toolkit.review import review

    land(board, part(board, "Q1"), 10, "3", margin=0.08)
    land(board, part(board, "R71", True), 11.06, paste=True)
    if limit is not None:
        monkeypatch.setattr(layers, "MAX_PAIRS", limit)
    path = save(board, tmp_path)
    identity = sha(path)
    args = dict(board=str(path), mask_web_review_mm=0.15)
    if limit is None:
        response = invoke("fab_margins", args, tmp_path)
        assert response["ok"], response
    else:
        # The CLI starts an isolated worker, so inject the limit in the same process.
        from cec_toolkit.fabrication import margins

        response = margins(tmp_path, args, tmp_path)
        assert "assembly_layers" in response["incomplete_checks"]
    report = json.loads(Path(response["checks"]["assembly_layers"]["report"]).read_text())
    assert report["mask_web_review_mm"] == 0.15
    assert report["complete"] is (limit is None)
    craft = analyze_board(k.LoadBoard(str(path)))
    craft["board_sha256"] = identity
    result = dict(
        board=str(path),
        checked_board_sha256=identity,
        state="native_checks_passed",
        outstanding_checks=[],
    )
    review(
        tmp_path,
        result,
        tmp_path,
        dict(mask_web_review_mm=0.15),
        None,
        craft,
        dict(board_sha256=identity, complete=True),
    )
    assert json.loads(Path(result["assembly_layers"]["report"]).read_text()) == report
    assert result["review_scope"]["assembly_layers"] == (
        "assessed" if limit is None else "incomplete"
    )
    queue = json.loads((tmp_path / "repair-queue.json").read_text())["rows"]
    expected = "cross_part_mask_opening" if limit is None else "assembly_layers_incomplete"
    assert {expected, "dnp_paste"} <= {r["rule"] for r in queue}
    assert sha(path) == identity


@pytest.mark.parametrize("value", [-0.1, True, float("nan"), "0.2"])
def test_invalid_web_threshold_refuses_before_reading(value):
    with pytest.raises(ValueError, match="mask_web_review_mm"):
        layers.audit("unused", mask_web_review_mm=value)
