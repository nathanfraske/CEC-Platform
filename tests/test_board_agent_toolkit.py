"""Public contracts for coordinated native edits and the discoverable agent workflow."""

import asyncio
import hashlib
import json
import os
from pathlib import Path
import runpy
import sys

import pytest

from cec_toolkit.catalog import TOOLS
from cec_toolkit.runtime import invoke
from cec_toolkit.paths import project_files

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "docs/examples/bus-timing"


@pytest.fixture
def adc(tmp_path):
    pytest.importorskip("pcbnew")
    project = tmp_path / "original"
    project.mkdir()
    board = project / "adc.kicad_pcb"
    runpy.run_path(str(EXAMPLE / "make_board.py"))["write"](board)
    return board


def write(path, value):
    path.write_text(json.dumps(value))
    return str(path)


def test_atomic_bulk_resume_and_receive_on_an_open_board(adc, tmp_path):
    baseline_bytes = adc.read_bytes()
    source_hash = hashlib.sha256(baseline_bytes).hexdigest()
    rules = adc.with_suffix(".kicad_dru")
    rules.write_text("(version 1)\n")

    def call(name, **args):
        response = invoke(name, args, tmp_path)
        assert response["ok"], response
        return response

    part = call("board_objects", board=str(adc), nets=["A"], kinds=["track"])
    uuid = part["sample"][0]["uuid"]
    assert part["total"] == 1
    baseline = call(
        "bulk_begin", board=str(adc), expected_sha256=source_hash, intent="Rebuild the ADC bus"
    )
    session = baseline["session"]
    ref = baseline["revision"]
    file = tmp_path / "move.json"
    removal = {"kind": "remove_copper", "uuids": [uuid]}
    # Failure in a late operation cannot partially publish the earlier removals.
    write(file, [removal, removal])
    failed = invoke(
        "bulk_apply",
        dict(session=session, expected_revision=ref, operations=str(file), intent="bad batch"),
        tmp_path,
    )
    assert not failed["ok"]
    assert call("bulk_history", session=session)["revision"] == ref
    write(file, [removal])
    draft = call(
        "bulk_apply",
        session=session,
        expected_revision=ref,
        operations=str(file),
        intent="Working rip-up",
    )
    assert draft["revision"] != ref
    assert call("board_inspect", board=draft["board"])["native_unconnected_items"] == 1
    stale = invoke(
        "bulk_restore",
        dict(session=session, expected_revision=ref, revision=ref, intent="Concurrent edit"),
        tmp_path,
    )
    assert not stale["ok"]
    reopened = call("bulk_open", session=session)
    copy = Path(reopened["board"])
    copy.with_suffix(".kicad_dru").write_text("(version 1)\n# revised draft\n")
    new = call(
        "bulk_checkpoint",
        session=session,
        board=str(copy),
        expected_revision=draft["revision"],
        intent="New project rules",
        replace_family=True,
    )
    assert (
        Path(call("bulk_open", session=session)["board"])
        .with_suffix(".kicad_dru")
        .read_text()
        .endswith("# revised draft\n")
    )
    checked = call("bulk_receive", session=session, revision=new["revision"])
    assert checked["state"] == "findings" and checked["unconnected_items"] == 1
    assert checked["schematic_parity"] is None and not checked["release_authority"]
    assert checked["route_bends"]["changed_net_count"] == 1
    bend_report = json.loads((Path(checked["directory"]) / "bends.json").read_text())
    assert bend_report["changed_nets"] == ["A"]
    assert bend_report["baseline_board_sha256"] == source_hash
    old = call(
        "bulk_restore",
        session=session,
        revision=ref,
        expected_revision=new["revision"],
        intent="Restore baseline",
    )
    restored = Path(call("bulk_open", session=session, revision=old["revision"])["board"])
    assert restored.read_bytes() == baseline_bytes == adc.read_bytes()
    assert restored.with_suffix(".kicad_dru").read_bytes() == rules.read_bytes()
    assert len(call("bulk_history", session=session)["revisions"]) == 4
    assert call("bulk_sessions")["sessions"][0]["revision"] == old["revision"]


def test_single_sweeping_selection_exceeds_old_object_cap(adc, tmp_path):
    import pcbnew as k

    board = k.LoadBoard(str(adc))
    added = []
    for i in range(8200):
        track = k.PCB_TRACK(board)
        track.SetStart(k.VECTOR2I(i * 20, 0))
        track.SetEnd(k.VECTOR2I(i * 20, 10))
        board.Add(track)
        added.append(track.m_Uuid.AsString())
    assert k.SaveBoard(str(adc), board)
    base = invoke("bulk_begin", dict(board=str(adc), intent="large board"), tmp_path)
    operations = write(tmp_path / "objects.json", [dict(kind="remove_copper", uuids=added)])
    candidate = invoke(
        "bulk_apply",
        dict(
            session=base["session"],
            expected_revision=base["revision"],
            operations=operations,
            intent="remove 8,200 items in one selection",
        ),
        tmp_path,
    )
    assert candidate["ok"], candidate
    final_board = k.LoadBoard(candidate["board"])
    assert len(list(final_board.GetTracks())) == 9


def test_bulk_receive_finds_inherited_cardinal_to_diagonal_backtrack(adc, tmp_path):
    import pcbnew as k

    board = k.LoadBoard(str(adc))
    width = 700000
    points = [(33500000, 27500000), (33500000, 35760000),
              (33280000, 35980000), (37620000, 40320000)]
    ids = []
    for start, end in zip(points, points[1:]):
        track = k.PCB_TRACK(board)
        track.SetLayer(k.B_Cu)
        track.SetNet(board.FindNet("A"))
        track.SetWidth(width)
        track.SetStart(k.VECTOR2I(*start))
        track.SetEnd(k.VECTOR2I(*end))
        board.Add(track)
        ids.append(track.m_Uuid.AsString())
    assert k.SaveBoard(str(adc), board)
    baseline = invoke("bulk_begin", {"board": str(adc), "intent": "Independently check inherited route geometry"}, tmp_path)
    assert baseline["ok"], baseline
    checked = invoke("bulk_receive", {
        "session": baseline["session"], "revision": baseline["revision"]
    }, tmp_path)
    assert checked["ok"], checked
    assert checked["route_bends"]["changed_net_count"] == 0
    assert checked["review_required"] and checked["review_scope"]["pours"] == "unassessed"
    assert checked["review_scope"]["returns"] == "unassessed"
    queue = json.loads(Path(checked["repair_queue"]["report"]).read_text())
    assert queue["board_sha256"] == checked["checked_board_sha256"]
    assert any(row["rule"] == "reverse_diagonal_jog" for row in queue["rows"])
    summary = checked["route_craft"]
    assert summary["complete"] and not summary["craft_ok"]
    report = json.loads(Path(summary["report"]).read_text(encoding="utf-8"))
    assert report["board_sha256"] == checked["checked_board_sha256"]
    assert any(r["type"] == "reverse_diagonal_jog" and set(r["track_uuids"]) == set(ids)
               for r in report["issues"])


def test_capture_nested_sheets_and_local_library(tmp_path):
    pcb = tmp_path / "board.kicad_pcb"
    pcb.write_text("")
    schematic = pcb.with_suffix(".kicad_sch")
    schematic.write_text('(property "Sheetfile" "parts/sub.kicad_sch")')
    nested = tmp_path / "parts"
    nested.mkdir()
    (nested / "sub.kicad_sch").write_text('(property "Sheet file" "nested.kicad_sch")')
    (nested / "nested.kicad_sch").write_text("")
    lib = tmp_path / "part.pretty"
    lib.mkdir()
    (lib / "R.kicad_mod").write_text('(model "outside.step")')
    (tmp_path / "fp-lib-table").write_text('(uri "part.pretty")')
    files, external = project_files(pcb)
    assert {p.name for p in files} == {
        "board.kicad_pcb",
        "board.kicad_sch",
        "sub.kicad_sch",
        "nested.kicad_sch",
        "fp-lib-table",
        "R.kicad_mod",
    }
    assert external == ["outside.step"]


def test_chain_timing_requires_external_delays_and_physical_paths(adc, tmp_path):
    original = json.loads((EXAMPLE / "adc-profile.json").read_text())

    def side(net, pin):
        return dict(
            source_ps=[1, 2, 3],
            sink_ps=[1, 2, 3],
            segments=[dict(net=net, source=f"ADC.{pin}", sink=f"RX.{pin}")],
        )

    profile = {
        **original,
        "format": "cec-series-flight-1",
        "pairs": {"sample": dict(target_ohm=50, limit_ps=30, P=side("A", 1), N=side("B", 2))},
    }

    def run():
        return invoke(
            "differential_chain",
            dict(
                board=str(adc),
                profile=write(tmp_path / "series.json", profile),
                sections=str(EXAMPLE / "adc-sections.json"),
            ),
            tmp_path,
        )

    measured = run()
    assert measured["ok"] and measured["within"] == 1, measured
    assert measured["pairs"]["sample"]["independent_P_minus_N_ps"] == pytest.approx([2, 10])
    del profile["pairs"]["sample"]["P"]["source_ps"]
    assert run()["unresolved"] == 1
    profile["pairs"]["sample"]["P"]["segments"].append(dict(net="B", source="ADC.2", sink="RX.2"))
    assert not run()["ok"]


def test_stdio_discovery_matches_cli_and_executes(adc, tmp_path):
    mcp = pytest.importorskip("mcp")
    from mcp.client.stdio import stdio_client

    async def exercise():
        params = mcp.StdioServerParameters(
            command=sys.executable,
            args=[str(ROOT / "scripts/cec_board.py"), "--workspace", str(tmp_path), "serve"],
            env=os.environ.copy(),
        )
        async with stdio_client(params) as (read, write_stream):
            async with mcp.ClientSession(read, write_stream) as client:
                await client.initialize()
                methods = (await client.list_tools()).tools
                assert {t.name: t.inputSchema for t in methods} == {
                    name: t.schema() for name, t in TOOLS.items()
                }
                result = await client.call_tool(
                    "board_objects", {"board": str(adc), "nets": ["A"], "kinds": ["track"]}
                )
                assert not result.isError and json.loads(result.content[0].text)["total"] == 1
                invalid = await client.call_tool(
                    "board_inspect", {"board": str(adc), "wrong": True}
                )
                assert invalid.isError

    asyncio.run(exercise())
