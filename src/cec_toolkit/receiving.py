"""Native copper and schematic observations on the actual saved files."""

from collections import Counter, defaultdict
from contextlib import ExitStack
import json
from pathlib import Path
import subprocess
import tempfile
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
        from cec_thermal_terminal_selection import scoped_pad_id

        return scoped_pad_id(item)

    opens, open_contacts = {}, {}
    for name, pads in sorted(nets.items()):
        remaining = {uid(p): p for p in pads}
        clusters = []
        contacts = []
        while remaining:
            _, pad = remaining.popitem()
            local = {uid(pad): pad}
            for item in conn.GetConnectedItems(pad):
                if isinstance(item, k.PAD) and item.GetNetname() == name:
                    local[uid(item)] = item
            for key in local:
                remaining.pop(key, None)
            contacts.append(
                [
                    dict(
                        uuid=identity,
                        pin=p.GetParentFootprint().GetReference() + "." + p.GetNumber(),
                        at_mm=[p.GetPosition().x / 1e6, p.GetPosition().y / 1e6],
                    )
                    for identity, p in sorted(local.items())
                ]
            )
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
            open_contacts[name] = sorted(contacts, key=lambda group: (len(group), group[0]["uuid"]))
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
        open_contacts=open_contacts,
    )


def run_native(argv, log):
    with log.open("wb") as f:
        p = subprocess.run(
            argv, stdin=subprocess.DEVNULL, stdout=f, stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    if p.returncode:
        text = log.read_text(encoding="utf-8", errors="replace")
        detail = ""
        if "lib-table" in text.lower():
            from cec_library_diagnostics import collect

            failures = collect(argv[-1], {log.name: text.splitlines()})["findings"]
            detail = "".join(f"{row['type']} {row['id']}. " for row in failures)
        raise ValueError(f"{argv[0]} failed ({p.returncode}). {detail}{text[-1200:]}")


def examine(board, out, *, refill=False, parity=True, erc=False):
    from cec_library_diagnostics import collect, native_counts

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
    logs = ["drc.log"]
    counts = {"drc": native_counts(drc["violations"])}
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
        logs.append("erc.log")
        counts["erc"] = native_counts(
            v for sheet in electrical["sheets"] for v in sheet["violations"]
        )
        ecount = dict(
            Counter(
                v.get("severity", "unknown")
                for sheet in electrical["sheets"]
                for v in sheet["violations"]
            )
        )
    with ExitStack() as stack:
        streams = {
            name: stack.enter_context((out / name).open(encoding="utf-8", errors="replace"))
            for name in logs
        }
        tables = collect(board, streams)
    tables["native_counts"] = counts
    outstanding = ["application-specific timing, power, thermal, assembly and fabrication evidence"]
    if tables["findings"]:
        outstanding.append("resolve KiCad library table diagnostics and repeat native checks")
    electrical_ok = (
        not severity.get("error", 0)
        and observed["native_unconnected_items"] == 0
        and observed["pad_connections_missing"] == 0
    )
    state = (
        "findings"
        if not electrical_ok or parity_count or (ecount or {}).get("error", 0) or tables["findings"]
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
        library_tables=tables,
        outstanding_checks=outstanding,
        release_authority=False,
    )


def bulk_receive(workspace, args, out, *, trial_board=None):
    from .observations import bends
    from .sessions import git, open_copy, store_for

    from .review import profile_for, review

    checked = open_copy(workspace, args, out)
    if trial_board is not None:
        # Replace only the copper file on this disposable copy. Keep the
        # session's rule files, profiles and schematic identical on both sides.
        import shutil

        shutil.copyfile(trial_board, checked["board"])
        checked["board_sha256"] = sha(checked["board"])
    policy = profile_for(workspace, args, Path(checked["board"]))
    result = examine(Path(checked["board"]), out, refill=True, parity=True, erc=True)
    from .design import compile_design, enroll, summary
    from .paths import native_path

    design = compile_design(checked["board"], out)
    result["design_intent"] = summary(design, out)
    profile_path = (
        native_path(args["pour_profile"], workspace)
        if "pour_profile" in args
        else Path(checked["board"]).parent / "pour-fill-profile.json"
    )
    profile = (
        json.loads(profile_path.read_text(encoding="utf-8-sig")) if profile_path.is_file() else None
    )
    if "pour_profile" in args and profile is None:
        raise ValueError("Missing explicit pour profile")
    profile = enroll(design, policy, profile)
    store = store_for(workspace, args["session"])
    session = json.loads((store.parent / "session.json").read_text())
    with tempfile.TemporaryDirectory(dir=out, prefix=".routing-baseline-") as stage:
        baseline = Path(stage) / session["board"]
        baseline.write_bytes(
            git(store, "show", f"{session['baseline']}:{session['board']}", binary=True)
        )
        result["route_bends"] = bends(
            workspace, {"board": checked["board"], "baseline_board": str(baseline)}, out
        )
    # A reverse jog can have individually legal turns (e.g. 45° then 90°).
    # Audit the entire saved board; changed-net bend inspection alone also
    # misses inherited examples, which still need to appear in the handoff.
    report_path = out / "route-craft.json"
    try:
        from cec_route_quality import analyze

        craft = analyze(
            checked["board"],
            critical_nets=policy.get("critical_nets", []),
            allow_curved_nets=policy.get("allow_curved_nets", []),
        )
        if (craft.get("power_contours") or {}).get("reason") == "track_inventory_bound":
            # A full receive has more time than the in-flight route scorer.
            import pcbnew
            from cec_power_contours import audit_board

            contour = audit_board(
                pcbnew.LoadBoard(checked["board"]), max_tracks=32768, timeout_s=10.0
            )
            craft.update(
                power_contours=contour,
                power_contour_review_ok=contour["complete"] and not contour["findings"],
            )
    except Exception as exc:
        craft = {"complete": False, "craft_ok": False, "error": f"{type(exc).__name__}: {exc}"}
    craft["board_sha256"] = result["checked_board_sha256"]
    report_path.write_text(json.dumps(craft, indent=2) + "\n", encoding="utf-8")
    loops = craft.get("trace_loops") or {}
    folds = craft.get("series_foldbacks") or {}
    result["route_craft"] = {
        "complete": craft["complete"],
        "craft_ok": craft["craft_ok"],
        "reverse_jog_count": craft.get("reverse_diagonal_jog_count"),
        "trace_overshoot_stub_count": craft.get("trace_overshoot_stub_count"),
        "fillet_contact_count": craft.get("fillet_contact_count"),
        "copper_shortcut_count": craft.get("copper_shortcut_count"),
        "planar_trace_loop_count": loops.get("planar_count"),
        "cross_layer_trace_loop_count": loops.get("cross_layer_count"),
        "series_foldback_count": folds.get("series_count"),
        "unverified_foldback_count": folds.get("unverified_count"),
        "finding_count": craft.get("issue_count"),
        "report": str(report_path),
    }
    if not craft["craft_ok"]:
        result["outstanding_checks"].append(
            "resolve or review route-craft findings on the saved board"
        )
    # Filled geometry is a separate observation from electrical connectivity.
    # A same-net trace/barrel can close DRC while the intended bus remains split.
    from .pour_fill import audit_pour_fill

    try:
        loaded = {net for mode in policy.get("thermal_modes", [])
                  for net in mode["scenario"].get("net_currents", {})}
        fills = audit_pour_fill(Path(checked["board"]), profile=profile, loaded=loaded)
    except Exception as exc:
        fills = dict(
            board_sha256=result["checked_board_sha256"],
            complete=False,
            summary={},
            error=f"{type(exc).__name__}: {exc}",
        )
    if "sheet_profile" in args and "power_lanes" in fills:
        from .pour_flow import attach_imported
        import pcbnew as k

        attach_imported(fills["power_lanes"], native_path(args["sheet_profile"], workspace),
                        fills["board_sha256"], k.LoadBoard(str(checked["board"])))
        fills["summary"].update(lane_electrical_status=fills["power_lanes"]["electrical_status"],
                                flow_advisories=sum(len(m["advisories"])
                                    for m in fills["power_lanes"]["fields_by_mode"]))
    fill_report = out / "pour-fill.json"
    fill_report.write_text(json.dumps(fills, indent=2) + "\n", encoding="utf-8")
    result["pour_fill"] = dict(
        complete=fills["complete"], summary=fills["summary"], report=str(fill_report)
    )
    if (
        not fills["complete"]
        or fills["summary"].get("fragmented_fields")
        or fills["summary"].get("empty_fields")
        or fills["summary"].get("connections_failed")
    ):
        result["outstanding_checks"].append(
            "review actual pour coverage, fragmentation and declared endpoint continuity"
        )
    review(workspace, result, out, policy, profile, craft, fills, design=design)
    return {**checked, **result}
