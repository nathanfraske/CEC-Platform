import copy
from pathlib import Path
import sys
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from cec_lane_groups import add_contact_delays, measure_groups, read_lanes


def flights():
    report = {"native_sha256": "board", "pairs": {"CLK": {}, "DQ": {}}, "legs": {}}
    for n, pcb, package in (
        ("CLK_P", 20, [5, 7]),
        ("CLK_N", 22, [3, 5]),
        ("DQ_P", 28, [0, 2]),
        ("DQ_N", 26, [2, 4]),
    ):
        report["legs"][n] = dict(
            board_ps=pcb,
            package_min_ps=package[0],
            package_max_ps=package[1],
            native_continuity=True,
            graph_continuity=True,
            native_multilayer_cycles=0,
            ball=n,
            connector=n,
        )
    return report


def config():
    return {
        "groups": [
            dict(
                name="sample",
                lanes=["CLK", "DQ"],
                budget_scope="independent_spread_ps",
                budget_ps=5.0,
                clock="CLK",
                clock_budget_ps=6.0,
            )
        ]
    }


def test_clocks_package_and_mated_connector_are_independent():
    _, lanes = read_lanes([flights()])
    clk = lanes["CLK"]
    assert [clk["center_min_ps"], clk["center_max_ps"], clk["PN_min_ps"], clk["PN_max_ps"]] == [
        25,
        27,
        -2,
        2,
    ]
    add_contact_delays(lanes, {"default": {"min_ps": 70, "nominal_ps": 72, "max_ps": 74}})
    group = measure_groups(lanes, config())[0]
    assert group["board_spread_ps"] == 6 and group["independent_spread_ps"] == 5
    assert group["carrier_independent_spread_ps"] == 9
    data = group["relative_to_clock"]["DQ"]
    assert [data["min_ps"], data["nominal_ps"], data["max_ps"]] == [1, 3, 5]
    assert [data["carrier_min_ps"], data["carrier_max_ps"], data["carrier_within_budget"]] == [
        -3,
        9,
        False,
    ]


def test_worst_distinct_lanes_and_missing_package():
    x = flights()
    for s in "PN":
        x["legs"]["CLK_" + s].update(board_ps=5, package_min_ps=0, package_max_ps=100)
        x["legs"]["DQ_" + s].update(board_ps=55, package_min_ps=0, package_max_ps=0)
    _, lanes = read_lanes([x])
    assert measure_groups(lanes, config())[0]["independent_spread_ps"] == 50
    x["legs"]["DQ_P"]["package_min_ps"] = None
    _, lanes = read_lanes([x])
    group = measure_groups(lanes, config())[0]
    assert group["board_spread_ps"] == 50 and group["independent_spread_ps"] is None
    assert group["relative_to_clock"]["DQ"] is None and group["within_budget"] is None


def test_branch_or_missing_route_is_unqualified():
    x = flights()
    x["legs"]["DQ_P"]["native_multilayer_cycles"] = 1
    _, lanes = read_lanes([x])
    assert measure_groups(lanes, config())[0]["board_spread_ps"] is None
    x["legs"]["DQ_P"].update(native_multilayer_cycles=0, graph_continuity=False)
    _, lanes = read_lanes([x])
    assert not lanes["DQ"]["continuous_and_acyclic"]


def test_rejects_mixed_hashes_repeated_groups_and_invalid_contacts():
    a = flights()
    b = copy.deepcopy(a)
    b["native_sha256"] = "different"
    with pytest.raises(ValueError, match="same native board"):
        read_lanes([a, b])
    with pytest.raises(ValueError, match="Duplicate pair"):
        read_lanes([a, a])
    _, lanes = read_lanes([a])
    spec = config()
    spec["groups"][0]["lanes"] = ["CLK", "CLK"]
    with pytest.raises(ValueError, match="two distinct"):
        measure_groups(lanes, spec)
    with pytest.raises(ValueError, match="Invalid contact"):
        add_contact_delays(lanes, {"default": {"min_ps": 5, "nominal_ps": 2, "max_ps": 6}})
