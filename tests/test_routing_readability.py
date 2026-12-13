"""Check that equal-density, equal-length traces cannot substitute for a functional pair."""

from pathlib import Path

import pytest


def test_rubric_requires_the_declared_peers(monkeypatch, tmp_path):
    k = pytest.importorskip("pcbnew")
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "experiments/route-ranker"))
    from native_geometry import Native
    from readability import score

    def board(path, signal, other):
        native = k.BOARD()
        for name, offset in (("RX_P",1.),("RX_N",signal),("OTHER",other)):
            net = k.NETINFO_ITEM(native,name)
            native.Add(net)
            track = k.PCB_TRACK(native)
            track.SetStart(k.VECTOR2I(1_000_000,round(offset*1e6)))
            track.SetEnd(k.VECTOR2I(9_000_000,round(offset*1e6)))
            track.SetWidth(150_000)
            track.SetLayer(k.F_Cu)
            track.SetNet(net)
            native.Add(track)
        assert k.SaveBoard(str(path),native)

    same, different = tmp_path/"same.kicad_pcb", tmp_path/"different.kicad_pcb"
    board(same,1.25,2.3)
    board(different,2.3,1.25)
    options = dict(pitch_band_mm=[.20,.35],order_axis=[1,0])
    window = [.9,.9,9.1,2.5]
    good = score(Native(same,("RX_P","RX_N")),window,options)
    broken = score(Native(different,("RX_P","RX_N")),window,options)
    assert good["score"] == pytest.approx(100)
    assert good["components"]["steady_pitch"] == pytest.approx(1)
    assert broken["components"]["side_by_side"] == 0
    assert broken["score"] < 15
