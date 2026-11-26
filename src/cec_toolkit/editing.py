"""Run typed coordinated edits on disposable family copies and commit only fully applied batches."""

import json
from . import sessions
from .paths import native_path, sha


def apply(workspace, args, out):
    import pcbnew
    from cec_campaign import edit_ops
    from cec_campaign.identity import digest

    store = sessions.store_for(workspace, args["session"])
    key = sessions.revision(store, args["expected_revision"])
    if key != sessions.revision(store):
        raise ValueError("Stale board revision. Read the current head.")
    ops = json.loads(native_path(args["operations"], workspace).read_text())
    if not isinstance(ops, list) or not ops:
        raise ValueError("Supply a JSON array containing the requested native edits")
    board = sessions.materialize(store, key, out / "project")
    native = pcbnew.LoadBoard(str(board))
    control = None
    if any(
        isinstance(op, dict) and op.get("kind") in {"restore_copper", "local_pofv_vias"}
        for op in ops
    ):
        baseline = json.loads((store.parent / "session.json").read_text())["baseline"]
        source = sessions.materialize(store, baseline, out / "source")
        control = pcbnew.LoadBoard(str(source))
    via_intents = sessions.meta(store, key).get("local_pofv_vias", [])
    reports = []
    # All chunks operate on this one disposable native object. No partial head is published.
    for start in range(0, len(ops), edit_ops.MAX_OPERATIONS):
        chunk = ops[start : start + edit_ops.MAX_OPERATIONS]
        reports.append(
            edit_ops.apply(
                native,
                chunk,
                identity=f"{key}:{start}:{digest(chunk)}",
                deadline=float("inf"),
                source_board=control,
                whole_board=True,
                prior_local_pofv_vias=via_intents,
            )
        )
        for op in reports[-1]["operations"]:
            via_intents.extend(op.get("local_pofv_vias", []))
    if not pcbnew.SaveBoard(str(board), native):
        raise ValueError("KiCad could not write the edited native board")
    details = out / "operations.json"
    details.write_text(json.dumps(reports, indent=2) + "\n")
    result = sessions.snapshot(
        workspace,
        dict(
            session=args["session"], expected_revision=key, board=str(board), intent=args["intent"]
        ),
        out,
        via_intents=via_intents,
    )
    return {
        **result,
        "board": str(board),
        "requested_operations": len(ops),
        "operation_report": str(details),
        "board_sha256": sha(board),
    }
