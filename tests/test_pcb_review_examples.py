"""Run the documented sample projects through the ordinary receiving entry point."""

import json
from pathlib import Path
import shutil

import pytest

from cec_toolkit.paths import sha
from cec_toolkit.runtime import invoke

EXAMPLES = Path(__file__).resolve().parents[1] / "docs/examples/pcb-review"


@pytest.mark.parametrize(
    "name,opens,common,verdict",
    [("solid", 0, 1, "PASS"), ("open", 1, 0, "FAIL"), ("thin_link", 0, 0, "REVIEW")],
)
def test_receive_picks_up_both_profiles(tmp_path, name, opens, common, verdict):
    pytest.importorskip("pcbnew")
    project = tmp_path / "project"
    shutil.copytree(EXAMPLES / name, project)
    board = project / "coupon.kicad_pcb"
    original = {path: sha(path) for path in project.iterdir()}
    begin = invoke("bulk_begin", dict(board=str(board), intent="Review BUS"), tmp_path)
    assert begin["ok"], begin
    result = invoke(
        "bulk_receive",
        dict(session=begin["session"], revision=begin["revision"]),
        tmp_path,
    )
    assert result["ok"] and not result["release_authority"], result
    assert result["unconnected_items"] == opens
    assert result["pour_fill"]["summary"]["connections_continuous"] == common
    assert result["thermal"]["verdicts"] == {"two_amp": verdict}
    reports = [
        json.loads(Path(result[key]["report"]).read_text())
        for key in ("thermal", "repair_queue", "pour_fill")
    ]
    assert all(row["board_sha256"] == result["checked_board_sha256"] for row in reports)
    mode = reports[0]["modes"][0]
    rules = result["repair_queue"]["by_rule"]
    if name == "solid":
        assert not rules and mode["energy"]["balanced"]
    elif name == "open":
        assert rules["thermal_fail"] and "native_terminal_disconnected" in mode["dropped"]["BUS"]
    else:
        assert rules["connection_or_width_failed"] and rules["thermal_review"]
        assert "copper_loss_or_drop:BUS" in mode["mesh"]["errors"]
    assert result["review_scope"]["returns"] == "unassessed"
    assert all(sha(path) == digest for path, digest in original.items())


def test_same_objects_can_have_different_native_measurements():
    from cec_toolkit.repair_plan import native_measurement

    # The Hub reports both of these at the same track and aperture.
    drc = dict(type="drc_error", native_uuids=["edge", "track"], description="actual 0.2250 mm")
    assert native_measurement(drc) != native_measurement(dict(drc, description="actual 0.0000 mm"))
    a, b, c = (dict(uuid=uid) for uid in "abc")
    groups = dict(type="separate_pad_groups", contact_groups=[[a, b], [c]])
    assert native_measurement(groups) == native_measurement(
        dict(groups, contact_groups=[[c], [b, a]])
    )
    assert native_measurement(groups) != native_measurement(
        dict(groups, contact_groups=[[a], [b, c]])
    )


def test_repair_plan_combines_connected_bends_and_keeps_every_witness():
    from cec_toolkit.repair_plan import group_actions

    def bend(key, tracks, layer="F.Cu"):
        return dict(
            group="craft",
            priority=2,
            id=key,
            rule="abrupt_bend",
            action="Inspect",
            protected=False,
            net="DATA",
            layer=layer,
            native_ids=tracks,
            xy_mm=[0, 0],
            evidence=dict(turn_deg=45),
        )

    actions = list(
        group_actions(
            [
                bend("a", ["1", "2"]),
                bend("b", ["3", "4"]),
                bend("c", ["2", "3"]),
                bend("d", ["5", "6"]),
                bend("e", ["4", "7"], "B.Cu"),
            ]
        )
    )
    assert [a["target_ids"] for a in actions] == [["a", "b", "c"], ["d"], ["e"]]
    assert [a["witness_count"] for a in actions] == [3, 1, 1]


def test_batch_refuses_repeated_target_or_wrong_policy(tmp_path):
    from cec_toolkit.portfolio import _checked_actions

    queue = tmp_path / "queue.json"
    plan = tmp_path / "plan.json"
    result = dict(repair_queue=dict(report=queue, count=2), repair_plan=dict(report=plan, count=1))
    ids = dict(board_sha256="board", policy_sha256="policy")
    queue.write_text(json.dumps(dict(ids, rows=[dict(id="a"), dict(id="b")])))
    action = dict(witness_count=2, target_ids=["a", "a"])
    plan.write_text(json.dumps(dict(ids, actions=[action])))
    with pytest.raises(ValueError, match="exactly once"):
        _checked_actions(result, "board")
    action["target_ids"] = ["a", "b"]
    plan.write_text(json.dumps(dict(ids, policy_sha256="other", actions=[action])))
    with pytest.raises(ValueError, match="board and policy"):
        _checked_actions(result, "board")
