"""Native copper and schematic observations on the actual saved files."""

from collections import Counter, defaultdict
import json
from pathlib import Path
import subprocess
from .paths import sha


def inventory(path, selected=None):
    import pcbnew as k
    import cec_swig_guard

    cec_swig_guard.pin()
    b = k.LoadBoard(str(path))
    b.BuildConnectivity()
    conn = b.GetConnectivity()
    nets = defaultdict(list)
    for fp in b.GetFootprints():
        for pad in fp.Pads():
            name = pad.GetNetname()
            if (
                name
                and not name.startswith("unconnected-")
                and (selected is None or name in selected)
            ):
                nets[name].append(pad)

    def uid(item):
        return item.m_Uuid.AsString()

    opens = {}
    for name, pads in sorted(nets.items()):
        remaining = {uid(p): p for p in pads}
        clusters = []
        while remaining:
            _, pad = remaining.popitem()
            local = {uid(pad): pad}
            for item in conn.GetConnectedItems(pad):
                if isinstance(item, k.PAD) and item.GetNetname() == name:
                    local[uid(item)] = item
            for key in local:
                remaining.pop(key, None)
            clusters.append(
                sorted(
                    {
                        p.GetParentFootprint().GetReference() + "." + p.GetNumber()
                        for p in local.values()
                    }
                )
            )
        if len(clusters) > 1:
            opens[name] = clusters
    objects = Counter(t.GetClass() for t in b.GetTracks())
    return dict(
        board_sha256=sha(path),
        copper_layers=b.GetCopperLayerCount(),
        footprints=len(list(b.GetFootprints())),
        copper_objects=dict(objects),
        zones=len(list(b.Zones())),
        native_unconnected_items=conn.GetUnconnectedCount(False),
        selected_nets=sorted(selected) if selected else None,
        pad_connections_missing=sum(len(v) - 1 for v in opens.values()),
        open_nets=len(opens),
        open_pad_groups=opens,
    )


def run_native(argv, log):
    with log.open("wb") as f:
        p = subprocess.run(argv, stdout=f, stderr=subprocess.STDOUT)
    if p.returncode:
        raise ValueError(
            f"{argv[0]} failed ({p.returncode}). {log.read_text(errors='replace')[-1200:]}"
        )


def examine(board, out, *, refill=False, parity=True, erc=False):
    before = sha(board)
    native = out / "drc.json"
    sch = board.with_suffix(".kicad_sch")
    if parity and not sch.is_file():
        parity = False
    cmd = [
        "kicad-cli",
        "pcb",
        "drc",
        "--all-track-errors",
        "--severity-all",
        "--format",
        "json",
        "-o",
        str(native),
    ]
    if refill:
        cmd += ["--refill-zones", "--save-board"]
    if parity:
        cmd += ["--schematic-parity"]
    run_native([*cmd, str(board)], out / "drc.log")
    drc = json.loads(native.read_text())
    observed = inventory(board)
    (out / "connectivity.json").write_text(json.dumps(observed, indent=2) + "\n")
    severity = dict(Counter(item["severity"] for item in drc["violations"]))
    parity_count = len(drc["schematic_parity"]) if parity else None
    ecount = None
    if erc and sch.is_file():
        run_native(
            [
                "kicad-cli",
                "sch",
                "erc",
                "--severity-all",
                "--format",
                "json",
                "-o",
                str(out / "erc.json"),
                str(sch),
            ],
            out / "erc.log",
        )
        electrical = json.loads((out / "erc.json").read_text())
        ecount = dict(
            Counter(
                v.get("severity", "unknown")
                for sheet in electrical["sheets"]
                for v in sheet["violations"]
            )
        )
    electrical_ok = (
        not severity.get("error", 0)
        and observed["native_unconnected_items"] == 0
        and observed["pad_connections_missing"] == 0
    )
    state = (
        "findings"
        if not electrical_ok or (parity_count or 0) or (ecount or {}).get("error", 0)
        else "native_checks_passed"
    )
    return dict(
        state=state,
        board=str(board),
        input_board_sha256=before,
        checked_board_sha256=observed["board_sha256"],
        drc=severity,
        unconnected_items=observed["native_unconnected_items"],
        missing_pad_connections=observed["pad_connections_missing"],
        schematic_parity=parity_count,
        erc_severity=ecount,
        filled_for_this_check=refill,
        outstanding_checks=[
            "application-specific timing, power, thermal, assembly and fabrication evidence"
        ],
        release_authority=False,
    )


def bulk_receive(workspace, args, out):
    from .sessions import open_copy

    checked = open_copy(workspace, args, out)
    result = examine(Path(checked["board"]), out, refill=True, parity=True, erc=True)
    return {**checked, **result}
