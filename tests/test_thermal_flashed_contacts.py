"""Saved land presence, face clipping and independently proved thermal retries."""

from types import SimpleNamespace

import numpy as np
import pytest
import shapely as sh

import cec_kelvin_copper_cut as copper
import cec_thermal2d as th
import cec_thermal_faces as faces
import cec_thermal_raster_topology as topology
import cec_thermal_terminal_selection as selection
from cec_thermal_validation import observe
from test_thermal_raster_topology import _board, _select, _signature
from test_thermal_terminal_selection import fixture

k = pytest.importorskip("pcbnew")


@pytest.fixture(autouse=True)
def isolated_deadline(monkeypatch):
    monkeypatch.setattr(th, "_SOLVE_DEADLINE", None)


def barrel(board, net, point):
    via = k.PCB_VIA(board)
    via.SetViaType(k.VIATYPE_THROUGH)
    via.SetLayerPair(k.F_Cu, k.B_Cu)
    via.SetNet(net)
    via.SetPosition(point)
    via.SetWidth(k.FromMM(0.4))
    via.SetDrill(k.FromMM(0.2))
    board.Add(via)
    return via


@pytest.mark.parametrize("via", [False, True])
def test_unused_inner_lands_cannot_inject_or_tap_a_barrel(via):
    b, net, pads = fixture()
    item = barrel(b, net, k.VECTOR2I_MM(5, 5)) if via else pads[0]
    point = item.GetPosition()
    item.SetRemoveUnconnected(True)
    for layer in (k.F_Cu, k.In1_Cu, k.In4_Cu, k.B_Cu):
        t = k.PCB_TRACK(b)
        t.SetNet(net)
        t.SetLayer(layer)
        t.SetWidth(k.FromMM(0.25))
        t.SetStart(point)
        t.SetEnd(k.VECTOR2I(point.x, point.y + k.FromMM(1.5)))
        b.Add(t)
    b.BuildConnectivity()
    assert item.IsOnLayer(k.In2_Cu) and not item.FlashLayer(k.In2_Cu)
    before = _signature(b)
    layers = th._enabled_std_layers(b, th.STD_CU_LAYERS)
    grid = th.Grid(0, 0, 22, 10, 0.2)
    kept = {"F.Cu", "In1.Cu", "In4.Cu", "B.Cu"}
    name = net.GetNetname()
    center = (point.x / 1e6, point.y / 1e6)
    vertical = th._collect_vertical_connectors(b, grid, layers)[name]
    walls = [v for items in vertical.values() for v in items if v["barrel_center_mm"] == center]
    assert walls and all(set(v["span"]) == kept for v in walls)
    assert sum(v["conductance_fraction"] for v in walls) == pytest.approx(1)
    # The wall still conducts through the stack across the skipped foils.
    z = {
        th.STD_CU_LAYERS[layer]: i * 0.0002
        for i, layer in enumerate(b.GetEnabledLayers().CuStack())
    }
    links = th._collect_vertical_links(walls, set(layers.values()), z, 25e-6)
    assert len(links) == 3
    expected = th._barrel_segment_R(walls[0]["drill_mm"], z["In1.Cu"], z["In4.Cu"], 25e-6)
    assert next(r for a, b_, r in links if (a, b_) == ("In1.Cu", "In4.Cu")) == pytest.approx(
        expected
    )
    if not via:
        chosen = [item.m_Uuid.AsString()]
        kwargs = dict(pad_uuids=chosen)
        (row,) = selection.pads(b, name, ["SOURCE_BANK"], layers, **kwargs)
        assert set(row["layers"]) == kept and row["unflashed_layers"] == ["In2.Cu", "In3.Cu"]
        with pytest.raises(ValueError, match="selected_native_pad_unresolved"):
            selection.pads(b, name, ["SOURCE_BANK"], layers, allowed_layers=["In2.Cu"], **kwargs)
        cells = th._terminal_cells_for_pad_uuids(b, grid, layers, name, ["SOURCE_BANK"], chosen)
        assert {layer for layer, _ in cells} == kept
        groups = th._pad_cells(b, grid, layers)[name]["__pads__"]
        assert any(set(group) == set(cells) for group in groups.values())
    assert _signature(b) == before


def test_valid_but_wrong_rectangle_clip_cannot_lose_a_cell_or_fill_a_gap(monkeypatch):
    grid = th.Grid(0, 0, 3, 1, 1)
    mask = np.zeros((grid.ny, grid.nx), bool)
    mask[0] = True
    shape = sh.union_all([sh.box(0, 0.25, 1.6, 0.75), sh.box(2.8, 0, 3, 1)])

    def wrong(metal, x, y, right, top):
        return sh.box(x, y, right, y + 1e-8) if x < 2 else sh.box(x, y, right, top)

    monkeypatch.setattr(sh, "clip_by_rect", wrong)
    widths, report = faces.face_widths(shape, mask, grid, lambda: None)
    assert report["exact_clip_retries"] == 3
    assert widths[0, 0] == pytest.approx(0.5) and widths[0, 1] == 0
    monkeypatch.setattr(sh, "intersection", lambda *args: sh.Polygon())
    with pytest.raises(ValueError, match="exact_clip_center_disagrees"):
        faces.face_widths(shape, mask, grid, lambda: None)


def test_drill_conflict_remains_a_hold_for_foreign_metal():
    board, tracks, _ = _board()
    other = k.NETINFO_ITEM(board, "Other")
    board.Add(other)
    via = barrel(board, other, tracks[0].GetEnd())
    report = _select(board)
    assert not report["complete"] and report["refusal"].startswith(
        "lost_contact_intersects_actual_drill:"
    )
    witness = report["refusal_evidence"]
    assert witness["drill"]["uuid"] == via.m_Uuid.AsString()
    assert {t["uuid"] for t in witness["tracks"]} == {t.m_Uuid.AsString() for t in tracks}
    assert witness["point_nm"] == witness["drill"]["center_nm"]
    assert report["unresolved_mesh"]["terminals"][0]["unmatched_layers"][0]["layer"] == "F.Cu"


def test_same_net_via_cannot_grant_a_disk_proof_or_expand_item_budget(monkeypatch):
    board, tracks, _ = _board()
    barrel(board, tracks[0].GetNet(), tracks[0].GetEnd())
    before = _signature(board)
    monkeypatch.setattr(copper, "MAX_NET_ITEMS", 2)
    report = _select(board)
    assert not report["complete"] and report["selected_pitch_mm"] is None
    witness = report["refusal_evidence"]
    assert witness["independent_proof_refusal"].startswith("physical_terminal_net_item_limit:")
    bound = witness["independent_proof_evidence"]
    assert bound["items"] == 5 and bound["by_kind"] == dict(PAD=2, PCB_TRACK=2, PCB_VIA=1)
    assert bound["item_limit"] == 2 and len(bound["terminal_uuids"]) == 2
    assert report["unresolved_mesh"]["physical_proof_item_limit"] == 2
    assert report["unresolved_mesh"]["physical_proof_method"] == "individual_contacts"
    assert not topology._use_plane_witness({"native_net_items": 3250}, {})
    assert _signature(board) == before
    trial = SimpleNamespace(
        meta=dict(raster_topology=report),
        nets_requested={},
        nets_dropped={},
        nets_absent=[],
        grid_mm=0.25,
    )
    assert observe(trial)["topology_refusal"]["refusal_evidence"] == witness


def test_independent_drilled_bank_proof_only_allows_real_reraster():
    board, tracks, _ = _board()
    barrel(board, tracks[0].GetNet(), tracks[0].GetEnd())
    before = _signature(board)
    result = _select(board, limits={"max_attempts": 1})
    assert not result["complete"] and result["refusal"] == "topology_refinement_attempt_limit"
    first = result["attempts"][0]["nets"]["RENAMED_NATIVE_RAIL"]
    (proof,) = first["recovery_contact_witnesses"]
    assert proof["kind"] == "complete_native_lower_copper_terminal_connectivity"
    assert (
        proof["exact_linear_identity_verified"]
        and proof["rejected_cap"]["drill"]["kind"] == "PCB_VIA"
    )
    assert not proof["conductance_or_ampacity_qualified"]
    report = _select(board)
    assert report["complete"] and report["selected_pitch_mm"] < 0.25
    assert not report["added_graph_shortcuts"] and _signature(board) == before


@pytest.mark.parametrize("rho,limit", [(True, 12), (False, 1)])
def test_checkpoint_binds_the_actual_iteration_limit(monkeypatch, tmp_path, rho, limit):
    import cec_force_current as force
    import cec_thermal_continuation as checkpoints

    board, _, _ = _board()
    path = tmp_path / "corner.kicad_pcb"
    k.SaveBoard(str(path), board)
    seen, calls = [], []
    store = checkpoints.Store

    def capture(directory, identity):
        if "finite_iteration_limits" in identity:
            seen.append(identity["finite_iteration_limits"])
        return store(directory, identity)

    def moving_field(_k, _q, grid, ambient, **kwargs):
        calls.append(grid.grid_mm)
        return np.full((grid.ny, grid.nx), ambient + 1.0 + len(calls))

    monkeypatch.setattr(force, "_code_identity", lambda: {"test": "constant"})
    monkeypatch.setattr(checkpoints, "Store", capture)
    monkeypatch.setattr(th, "_thermal_solve", moving_field)
    net = "RENAMED_NATIVE_RAIL"
    options = dict(
        stackup_oz={"F.Cu": 1.0, "B.Cu": 1.0},
        net_currents={net: 1.1},
        src_sink_override={net: dict(refs_src=["SOURCE_X"], refs_sink=["LOAD_Y"])},
        grid_mm=0.25,
        time_budget_s=30,
        rho_T=rho,
        backend="cpu",
        continuation_dir=tmp_path / "checkpoint",
    )
    for _ in range(limit * 8 + 2):
        try:
            result = th.solve_board_thermal(str(path), **options)
            break
        except checkpoints.Yield:
            continue
    else:
        pytest.fail("bounded checkpoint replay did not finish")
    assert len(calls) == seen[0]["outer"] == limit
    assert seen[0]["outer_delta_C"] == 0.3
    assert result.meta["outer_converged"] is (not rho)


def test_receipt_rederives_unflashed_layers(monkeypatch):
    import cec_force_current as force

    monkeypatch.setattr(force, "_code_identity", lambda: {"test": "constant"})
    board, _, _ = _board()
    report = _select(board)
    net = "RENAMED_NATIVE_RAIL"
    parameters = dict(
        currents={net: 1.1}, overrides={net: dict(refs_src=["SOURCE_X"], refs_sink=["LOAD_Y"])}
    )
    receipt = topology.make_receipt(board, report, parameters=parameters)
    assert topology.receive_receipt(board, receipt, parameters=parameters)[
        "native_terminal_identity_rederived"
    ]
    report["attempts"][-1]["nets"][net]["terminals"][0]["unflashed_layers"] = ["B.Cu"]
    forged = topology.make_receipt(board, report, parameters=parameters)
    with pytest.raises(topology.PreflightRefusal, match="terminal_identity_or_parity_changed"):
        topology.receive_receipt(board, forged, parameters=parameters)


@pytest.mark.parametrize(
    "extra,reason",
    [
        (dict(budget_exhausted=True, budget_phase="electrical"), "thermal_solve_budget_exhausted"),
        (
            dict(operation_complete=True, outer_converged=False),
            "temperature_dependent_resistance_not_converged",
        ),
        (dict(operation_refusal="specific_hold", budget_exhausted=True), "specific_hold"),
    ],
)
def test_incomplete_fields_preserve_the_reason_and_withhold_the_rise(extra, reason):
    trial = SimpleNamespace(
        meta=extra, nets_requested={}, nets_dropped={}, nets_absent=[], grid_mm=0.12
    )
    data = observe(trial)
    assert not data["usable"] and data["rise_K"] is None
    assert data["refusal"] == reason
    assert data["budget_phase"] == extra.get("budget_phase")
    assert data["checks"]["budget_exhausted"] == bool(extra.get("budget_exhausted"))
