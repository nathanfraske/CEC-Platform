"""Regression coverage for class limits and nanometre copper joins."""

from pathlib import Path

import pytest


@pytest.fixture
def policy(monkeypatch):
    path = Path(__file__).resolve().parents[1] / "experiments/route-ranker"
    monkeypatch.syspath_prepend(str(path))
    from si_policy import geometry_screen

    return geometry_screen


def board_with_tracks(k, positions):
    board = k.BOARD()
    net = k.NETINFO_ITEM(board,"CLK")
    board.Add(net)
    for start,stop,layer in positions:
        track=k.PCB_TRACK(board)
        track.SetStart(k.VECTOR2I(*start))
        track.SetEnd(k.VECTOR2I(*stop))
        track.SetLayer(layer)
        track.SetWidth(160000)
        track.SetNet(net)
        board.Add(track)
    return board


def test_same_foil_bend_depends_on_interface(policy):
    k=pytest.importorskip("pcbnew")
    p,q,r=(1000000,1000000),(2000000,1000000),(2000000,2000000)
    board=board_with_tracks(k,[(p,q,k.F_Cu),(q,r,k.F_Cu),((1500000,500000),(1500000,1500000),k.B_Cu)])
    assert policy(board,["CLK"],{"class":"ordinary"})["passes"]
    result=policy(board,["CLK"],{"class":"controlled_impedance"})
    assert not result["passes"]
    assert result["failure_counts"]["free"]==1
    assert result["worst_turn_deg"]==pytest.approx(90.)


@pytest.mark.parametrize("outgoing,allowed", [((3000000,1000002),True),((2000001,2000000),False)])
def test_tiny_splice_preserves_through_turn(policy,outgoing,allowed):
    k=pytest.importorskip("pcbnew")
    a,b,c=(1000000,1000000),(2000000,1000000),(2000001,1000002)
    board=board_with_tracks(k,[(a,b,k.F_Cu),(b,c,k.F_Cu),(c,outgoing,k.F_Cu)])
    result=policy(board,["CLK"],{"class":"fast_edge"})
    assert result["passes"] is allowed
    assert len(result["microsplices"])==1


def test_width_audit_counts_same_foil_join_only(policy):
    k = pytest.importorskip("pcbnew")
    a,b,c,d = (1_000_000,1_000_000),(2_000_000,1_000_000),(3_000_000,1_000_000),(4_000_000,1_000_000)
    board = board_with_tracks(k, [(a,b,k.F_Cu),(b,c,k.F_Cu),(c,d,k.B_Cu)])
    next(t for t in board.GetTracks() if t.GetEnd().x == c[0]).SetWidth(120_000)
    result = policy(board,["CLK"],{"class":"controlled_impedance"})
    assert not result["passes"]
    assert result["failure_counts"]["unmodeled_width_step"] == 1
    assert policy(board, ["CLK"], {"class": "ordinary"})["passes"]
    steps = result["same_foil_width_steps"]
    assert len(steps) == 1
    assert steps[0]["at_nm"] == list(b)
    assert sorted(steps[0]["widths_nm"]) == [120_000,160_000]
