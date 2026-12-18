"""A cell on a diagonal track edge must preserve the supported half of the cell."""

import json

import numpy as np
import pytest
import shapely as sh

from cec_filled_geometry import clip_rectangle
from cec_thermal2d import Grid
from cec_thermal_faces import face_widths


def diagonal():
    # The In1.Cu edge from the saved +5V_MAIN case at a 75 um pitch.
    metal = sh.Polygon([(46.303430, 11.446570), (45, 12.75), (46.303430, 12.75)])
    return metal, sh.box(45.275, 12.4, 45.35, 12.475), sh.Point(45.3125, 12.4375)


def test_bends_away_from_diagonal_only_if_entire_cut_survives():
    from cec_filled_geometry import _boundary_tie

    # Reduced In5 rail case. A local fillet follows the segment containing
    # the 0.4 mm cell centre. Preserve the turns and the material side.
    center = sh.Point(96.975, 83.575)
    win = sh.box(96.775, 83.375, 97.17500000000001, 83.775)
    line = [
        (97.3, 83.9),
        (96.899581, 83.499581),
        (96.875575, 83.483541),
        (96.850443, 83.473131),
        (96.829582, 83.468982),
        (96.74, 83.46058),
    ]
    metal = sh.Polygon(line + [(96.74, 84), (97.3, 84)])
    clipped = metal.intersection(win)
    test = (center.x, center.y, metal.contains(center))
    verified = _boundary_tie(metal, win, clipped, test)
    assert verified and len(verified["chord_mm"]) > 3
    assert sh.LineString(verified["tied_segment_mm"]).distance(center) <= verified["limit_mm"]
    actual, _ = clip_rectangle(metal, win.bounds, win, (187, 146), center_test=test)
    assert actual.equals(clipped)
    simplified = sh.Polygon(line[:2] + [line[-1], (96.74, 84), (97.3, 84)])
    assert _boundary_tie(metal, win, simplified.intersection(win), test) is None
    cut = metal.difference(sh.box(96.8, 83.5, 96.81, 83.53))
    assert _boundary_tie(cut, win, clipped, test) is None
    vertex = line[1]
    assert _boundary_tie(metal, win, clipped, (*vertex, False)) is None


def test_native_diagonal_preserves_material_side_and_records_center():
    metal, window, center = diagonal()
    grid = Grid(7.475, 4.375, 45.55, 12.65, 0.075)
    x, y = 504, 107
    mask = np.zeros((grid.ny, grid.nx), bool)
    # Include candidates across the edge as well as both supported neighbors.
    mask[y, x - 1 : x + 2] = mask[y - 1 : y + 2, x] = True
    before = metal.wkb
    widths, report = face_widths(metal, mask, grid, lambda: None)
    here = y * grid.nx + x
    assert widths[0, here] == widths[1, here] == 1
    assert widths[0, here - 1] == widths[1, here - grid.nx] == 0
    assert metal.wkb == before
    assert not report["split_cells"]
    # GEOS versions that already agree on the center need no retry.
    if metal.contains(center) != metal.intersection(window).contains(center) and metal.contains(
        center
    ) != sh.clip_by_rect(metal, *window.bounds).contains(center):
        assert report["verified_boundary_ties"] >= 1
        proof = next(q for q in report["boundary_tie_samples"] if q["cell"] == [x, y])
        assert proof["center_mm"] == [center.x, center.y]
        assert proof["source_edge_distance_mm"] <= proof["limit_mm"] < 1e-6
        assert proof["clip_edge_distance_mm"] <= proof["limit_mm"]
        assert sh.LineString(proof["chord_mm"]).equals(metal.boundary.intersection(window))
    json.dumps(report, allow_nan=False)


def test_verified_exact_output_is_returned_unchanged(monkeypatch):
    metal, window, center = diagonal()
    # The two halves have the same area and chord. Only one side is copper.
    clipped = sh.Polygon([(45.275, 12.475), (45.35, 12.475), (45.35, 12.4)])
    assert metal.contains(center) and not clipped.contains(center)
    force_overlay(monkeypatch, metal, clipped)
    proofs = []
    result, retried = clip_rectangle(
        metal,
        window.bounds,
        window,
        "edge",
        center_test=(center.x, center.y, True),
        on_boundary_tie=lambda key, row: proofs.append(row),
    )
    assert retried and result.wkb == clipped.wkb and len(proofs) == 1


def force_overlay(monkeypatch, metal, clip):
    intersect = sh.intersection

    def substitute(a, b, *args, **kwargs):
        return clip if a is metal else intersect(a, b, *args, **kwargs)

    monkeypatch.setattr(sh, "clip_by_rect", lambda *args: sh.Polygon())
    monkeypatch.setattr(sh, "intersection", substitute)


@pytest.mark.parametrize(
    "fault",
    [
        "opposite_side",
        "shifted_one_ulp",
        "missing_hole",
        "missing_island",
        "missing_slot",
        "extra_hole",
        "moved_edge",
        "empty",
        "interior_bend",
    ],
)
def test_near_center_or_equal_area_alone_never_excuses_bad_clip(monkeypatch, fault):
    metal, window, center = diagonal()
    clip = sh.intersection(metal, window)
    if fault == "opposite_side":
        clip = window.difference(clip)
    elif fault == "shifted_one_ulp":
        clip = sh.Polygon([(np.nextafter(45.275, 46.0), 12.475), (45.35, 12.475), (45.35, 12.4)])
    elif fault == "missing_hole":
        metal = metal.difference(sh.box(45.33, 12.46, 45.34, 12.47))
    elif fault == "missing_island":
        metal = metal.union(sh.box(45.28, 12.41, 45.29, 12.42))
    elif fault == "missing_slot":
        metal = metal.difference(sh.box(45.33, 12.46, 45.330001, 12.49))
    elif fault == "extra_hole":
        clip = clip.difference(sh.box(45.33, 12.46, 45.34, 12.47))
    elif fault == "moved_edge":
        clip = sh.box(45.32, 12.4, 45.35, 12.475)
    elif fault == "empty":
        clip = sh.Polygon()
    elif fault == "interior_bend":
        metal = metal.union(sh.box(45.29, 12.45, 45.30, 12.47))
    assert metal.is_valid and clip.is_valid and metal.contains(center) and not clip.contains(center)
    force_overlay(monkeypatch, metal, clip)
    with pytest.raises(ValueError, match="exact_clip_center_disagrees"):
        clip_rectangle(metal, window.bounds, window, "bad", center_test=(center.x, center.y, True))
