"""Run the documented sample projects through the ordinary receiving entry point."""

import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

from cec_toolkit.paths import sha
from cec_toolkit.runtime import invoke

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "tests/fixtures/pcb-review"


@pytest.mark.skipif(os.name == "nt", reason="The repository sweep uses Bash and POSIX paths")
def test_sweep_preserves_the_open_and_both_same_named_controls(tmp_path):
    """Run the real design gate on a scratch project containing the three coupons."""
    pytest.importorskip("pcbnew")
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for name in ("_common.sh", "check-all.sh", "audit-sch.py", "erc.sh", "drc.sh", "kicad-cli.sh",
                 "cec_sch.py", "cec_sch_layout.py", "cec_sch_lint.py", "cec_layout_archive.py"):
        shutil.copy2(ROOT / "scripts" / name, scripts / name)
    shutil.copy2(ROOT / "versions.env", tmp_path)
    shutil.copytree(EXAMPLES, tmp_path / "bus examples")
    # Archiving a byte-identical open in a retired project must never suppress
    # the live open or either same-named control.
    archive = tmp_path / "old-revisions"
    archive.mkdir()
    shutil.copytree(EXAMPLES / "open", archive / "old")
    frozen = archive / "old/coupon.kicad_pcb"
    (archive / "layouts.sha256").write_text(
        f"{sha(frozen)}  old-revisions/old/coupon.kicad_pcb\n"
    )
    result = subprocess.run(
        [scripts / "check-all.sh"], cwd=tmp_path, capture_output=True, text=True, timeout=90
    )
    assert result.returncode == 1, result
    assert result.stderr.count("DRC VIOLATIONS:") == 1, result.stderr
    assert "verified archived layout (SHA-256): old-revisions/old/coupon.kicad_pcb" in result.stdout
    for name in ("solid", "open", "thin_link"):
        report = tmp_path / "build/check-all/bus examples" / name / "coupon/drc.json"
        native = json.loads(report.read_text())
        assert native["violations"] == []
        if name == "open":
            assert str(report) in result.stderr
            (gap,) = native["unconnected_items"]
            assert gap["severity"] == "error"
            assert sorted(item["uuid"] for item in gap["items"]) == [
                "34625447-ae6c-436b-bf88-677ce9eeb2ea",
                "3e92d69b-b9a6-4bb0-a4f9-27442d027b0d",
            ]
        else:
            assert native["unconnected_items"] == []

    # A single-board command still writes the documented short path.
    subprocess.run(
        [scripts / "drc.sh", "bus examples/solid/coupon.kicad_pcb"],
        cwd=tmp_path,
        env={**os.environ, "CEC_SEVERITY_FLAGS": "--severity-error"},
        check=True,
        timeout=30,
    )
    assert (tmp_path / "build/coupon/drc.json").is_file()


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


def test_batch_distinguishes_coincident_pad_and_via_departures(tmp_path):
    k = pytest.importorskip("pcbnew")
    board_path = tmp_path / "launch.kicad_pcb"
    board = k.LoadBoard(str(EXAMPLES / "solid" / "coupon.kicad_pcb"))
    pad = min(board.GetPads(), key=lambda p: p.GetPosition().x)
    via = k.PCB_VIA(board)
    via.SetPosition(pad.GetPosition())
    via.SetWidth(k.FromMM(0.6))
    via.SetDrill(k.FromMM(0.3))
    via.SetLayerPair(k.F_Cu, k.B_Cu)
    via.SetNet(pad.GetNet())
    board.Add(via)
    for y in (6, 8):
        arm = k.PCB_TRACK(board)
        arm.SetStart(pad.GetPosition())
        arm.SetEnd(k.VECTOR2I(k.FromMM(9), k.FromMM(y)))
        arm.SetLayer(k.F_Cu)
        arm.SetNet(pad.GetNet())
        arm.SetWidth(k.FromMM(0.2))
        board.Add(arm)
    assert k.SaveBoard(str(board_path), board)
    result = invoke("board_review", dict(boards=[str(board_path)]), tmp_path)
    assert result["ok"], result
    project, = json.loads(Path(result["report"]).read_text())["projects"]
    assert project["complete"]
    queue = json.loads((Path(project["directory"]) / "repair-queue.json").read_text())
    exits = [row for row in queue["rows"] if row["rule"] == "acute_departure"]
    assert len(exits) == len({row["id"] for row in exits}) == 2
    assert {row["evidence"]["uuid"] for row in exits} == {
        pad.m_Uuid.AsString(), via.m_Uuid.AsString()
    }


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
