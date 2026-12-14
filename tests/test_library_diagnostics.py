"""Native library table diagnostics must survive intake and private relocation."""

import json
import shutil
import sys

import pytest

from cec_library_diagnostics import collect
from cec_toolkit import receiving


def skip(path, kind):
    return f"16:30:16: Warning: Library table '{path}' has type UNINITIALIZED but expected {kind}; skipping"


@pytest.mark.parametrize(
    "folder",
    ["/mnt/c/New project/revision", r"C:\New project\revision", "/home/user/board's project"],
)
def test_project_tables_are_distinct_and_repeatable_across_drc_and_erc(folder):
    lines = [skip(folder + "/sym-lib-table", "SYMBOL"), skip(folder + "/fp-lib-table", "FOOTPRINT")]
    report = collect(folder + "/test.kicad_pcb", {"drc.log": lines, "erc.log": lines})
    assert report["finding_count"] == 2
    fp, sym = report["findings"]
    assert (fp["id"], sym["id"]) == ("fp-lib-table", "sym-lib-table")
    assert (fp["expected_type"], sym["expected_type"]) == ("FOOTPRINT", "SYMBOL")
    assert fp["actual_type"] == "UNINITIALIZED"
    assert [item["source"] for item in fp["diagnostics"]] == ["drc.log", "erc.log"]
    assert sym["diagnostics"][0]["line"] == 1


@pytest.mark.parametrize(
    "diagnostic",
    [
        'Error loading footprint library table "/board/fp-lib-table"',
        "Failed to parse '/board/sym-lib-table' on line 9",
        "Unable to open /board/fp-lib-table",
        "Error reading library table '/board/fp-lib-table'",
        "Expecting '(' in '/board/sym-lib-table', line 4, offset 22.",
        "Cannot read '/board/sym-lib-table': Permission denied",
    ],
)
def test_unreadable_table_diagnostics(diagnostic):
    report = collect("/board/project.kicad_pcb", {"drc.log": [diagnostic]})
    (row,) = report["findings"]
    assert row["type"] == "library_table_unreadable"
    assert row["id"] in ("fp-lib-table", "sym-lib-table")
    assert row["diagnostics"][0]["message"] == diagnostic


def test_same_named_global_table_and_local_table_do_not_merge():
    report = collect(
        "/project/board.kicad_pcb",
        {
            "drc.log": [
                skip("/global/fp-lib-table", "FOOTPRINT"),
                skip("/project/fp-lib-table", "FOOTPRINT"),
            ]
        },
    )
    assert {row["id"] for row in report["findings"]} == {"/global/fp-lib-table", "fp-lib-table"}


def test_ordinary_warnings_are_not_table_failures():
    report = collect(
        "/board/test.kicad_pcb",
        {
            "drc.log": [
                "Library table '/board/fp-lib-table' loaded successfully",
                "Footprint 'X' not found in library 'custom'.",
                "Cannot load footprint 'X' from library 'board'.",
                "Failed to load symbol 'X' referenced by library table '/board/sym-lib-table'.",
                "Cannot open library 'Local' defined in '/board/fp-lib-table'.",
                "Skipping footprint 'U1' mentioned in '/board/fp-lib-table'.",
                "Library table '/project/sym-lib-table.backup' has type UNINITIALIZED but expected SYMBOL; skipping",
                "Skipped footprint library mismatch in the board.",
                "Warning: lib_footprint_issues",
            ]
        },
    )
    assert report["status"] == "no_failure_observed" and not report["findings"]


def test_nonzero_cli_exit_keeps_the_table_diagnostic_and_error(tmp_path):
    code = f"import sys; print({skip('fp-lib-table', 'FOOTPRINT')!r}); print('x'*1500);sys.exit(3)"
    with pytest.raises(ValueError, match=r"failed \(3\).*library_table_skipped fp-lib-table"):
        receiving.run_native([sys.executable, "-c", code], tmp_path / "drc.log")


@pytest.mark.parametrize("broken", [False, True])
def test_archive_counts_are_not_a_proxy_for_table_failure(tmp_path, monkeypatch, broken):
    board = tmp_path / "test.kicad_pcb"
    board.write_bytes(b"test input")
    board.with_suffix(".kicad_sch").touch()
    lines = [
        skip(tmp_path / "fp-lib-table", "FOOTPRINT"),
        skip(tmp_path / "sym-lib-table", "SYMBOL"),
    ]

    def run(argv, log):
        log.write_text("\n".join(lines) if broken else "")

        def issues(kind, n):
            return [dict(type=kind, severity="warning")] * n

        data = dict(violations=issues("lib_footprint_issues", 151), schematic_parity=[])
        if log.name == "erc.log":
            data = dict(
                sheets=[
                    dict(
                        violations=issues("lib_symbol_issues", 306)
                        + issues("footprint_link_issues", 151)
                    )
                ]
            )
        log.with_suffix(".json").write_text(json.dumps(data))

    monkeypatch.setattr(receiving, "run_native", run)
    monkeypatch.setattr(
        receiving,
        "inventory",
        lambda path: dict(
            board_sha256=receiving.sha(path), native_unconnected_items=0, pad_connections_missing=0
        ),
    )
    report = receiving.examine(board, tmp_path, erc=True)
    assert report["drc"] == {"warning": 151} and report["erc_severity"] == {"warning": 457}
    assert report["library_tables"]["native_counts"]["erc"]["lib_symbol_issues"] == 306
    assert report["library_tables"]["finding_count"] == (2 if broken else 0)
    assert report["state"] == ("findings" if broken else "native_checks_passed")
    assert not report["release_authority"]
    # Do not import the previous ERC log when the next invocation only ran DRC.
    report = receiving.examine(board, tmp_path, erc=False)
    assert report["library_tables"]["sources"] == ["drc.log"]
    assert "erc" not in report["library_tables"]["native_counts"]


def test_bound_producer_cannot_present_a_skipped_table_as_complete(tmp_path, monkeypatch):
    import cec_native_drc_runner as runner

    board = tmp_path / "test.kicad_pcb"
    board.write_bytes(b"(kicad_pcb)")
    destination = tmp_path / "drc.json"
    payload = json.dumps(
        dict(
            kicad_version="10.0.5",
            violations=[dict(type="lib_footprint_issues")],
            unconnected_items=[],
        )
    ).encode()

    class NativeExit:
        returncode = 0

        def __init__(self, command, *, stderr, **kwargs):
            assert str(destination) in command
            destination.write_bytes(payload)
            stderr.write(skip(tmp_path / "fp-lib-table", "FOOTPRINT").encode())

        def poll(self):
            return self.returncode

        def wait(self, timeout):
            return self.returncode

    monkeypatch.setattr(runner.toolchain, "require_kicad_cli", lambda action: sys.executable)
    monkeypatch.setattr(runner.subprocess, "Popen", NativeExit)
    produced = runner.run(board, destination)
    assert not produced["ok"] and not produced["complete"]
    assert produced["errors"] == ["library_table_skipped:fp-lib-table"]
    assert produced["library_tables"]["native_counts"]["drc"] == {"lib_footprint_issues": 1}
    assert produced["source_and_producer_unchanged"] and not produced["faults_suppressed"]
    assert destination.read_bytes() == payload


@pytest.mark.skipif(not shutil.which("kicad-cli"), reason="native KiCad CLI required")
@pytest.mark.parametrize("compact", [True, False])
def test_real_kicad_distinguishes_table_skip_from_part_mismatch(tmp_path, compact):
    k = pytest.importorskip("pcbnew")
    from cec_toolkit.review import review
    from cec_route_quality import analyze_board

    lib = tmp_path / "local.pretty"
    lib.mkdir()
    (lib / "part.kicad_mod").write_text(
        '(footprint "part" (version 20241229) (generator pcbnew) (layer "F.Cu"))'
    )
    for kind, target in [("fp", "local.pretty"), ("sym", "local.kicad_sym")]:
        row = (
            '(lib (name "Local") (type "KiCad") '
            f'(uri "${{KIPRJMOD}}/{target}") (options "") (descr ""))'
        )
        if compact:
            row = row.replace("lib (name", "lib(name").replace(") (", ")(")
        (tmp_path / (kind + "-lib-table")).write_text(
            f"({kind}_lib_table\n (version 7)\n {row}\n)\n"
        )
    b = k.BOARD()
    points = [(0, 0), (20, 0), (20, 20), (0, 20), (0, 0)]
    for a, z in zip(points, points[1:]):
        edge = k.PCB_SHAPE(b)
        edge.SetShape(k.SHAPE_T_SEGMENT)
        edge.SetLayer(k.Edge_Cuts)
        edge.SetStart(k.VECTOR2I_MM(*a))
        edge.SetEnd(k.VECTOR2I_MM(*z))
        b.Add(edge)
    fp = k.FootprintLoad(str(lib), "part")
    fp.SetReference("U1")
    fp.SetFPID(k.LIB_ID("Local", "part"))
    fp.SetPosition(k.VECTOR2I_MM(10, 10))
    b.Add(fp)
    pad = k.PAD(fp)
    pad.SetNumber("1")
    pad.SetAttribute(k.PAD_ATTRIB_SMD)
    pad.SetLayerSet(k.LSET.FrontMask())
    pad.SetSize(k.VECTOR2I_MM(1, 1))
    pad.SetPosition(k.VECTOR2I_MM(10, 10))
    fp.Add(pad)
    path = tmp_path / "fixture.kicad_pcb"
    k.SaveBoard(str(path), b)
    inputs = [path, tmp_path / "fp-lib-table", tmp_path / "sym-lib-table"]
    before = [p.read_bytes() for p in inputs]
    report = receiving.examine(path, tmp_path)
    tables = report["library_tables"]
    types = tables["native_counts"]["drc"]
    if compact:
        assert report["state"] == "findings"
        assert tables["finding_count"] == 2 and types["lib_footprint_issues"] == 1
    else:
        assert not tables["findings"] and types["lib_footprint_mismatch"] == 1
        assert "lib_footprint_issues" not in types
    craft = analyze_board(k.LoadBoard(str(path)))
    craft["board_sha256"] = receiving.sha(path)
    review(
        tmp_path,
        report,
        tmp_path,
        {},
        None,
        craft,
        dict(board_sha256=receiving.sha(path), complete=True),
    )
    queue = json.loads((tmp_path / "repair-queue.json").read_text())
    rows = [r for r in queue["rows"] if r["rule"] == "library_table_skipped"]
    assert {r["evidence"]["id"] for r in rows} == (
        {"fp-lib-table", "sym-lib-table"} if compact else set()
    )
    assert all(r["priority"] == 1 and r["group"] == "native" for r in rows)
    assert len({r["id"] for r in rows}) == len(rows)
    assert [p.read_bytes() for p in inputs] == before
