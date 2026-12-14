"""Collect manufacturing-margin observations from the exact saved board revision."""

import json

from .paths import native_path, sha


def margins(workspace, args, out):
    from cec_drill_margin import audit
    from . import assembly_layers, pad_plating

    board = native_path(args["board"], workspace)
    identity = sha(board)
    drill = audit(board, reserve_mm=args.get("reserve_mm", 0.05))
    assembly = assembly_layers.audit(
        board, mask_web_review_mm=args.get("mask_web_review_mm", assembly_layers.DEFAULT_WEB_MM)
    )
    plating = pad_plating.audit(
        board, review_mm=args.get("pad_plating_review_mm", pad_plating.DEFAULT_REVIEW_MM)
    )
    reports = {"drill_margin": drill, "assembly_layers": assembly, "pad_plating": plating}
    if "return_profile" in args:
        from .return_paths import audit_return_paths

        profile = native_path(args["return_profile"], workspace)
        reports["return_paths"] = audit_return_paths(board, json.loads(profile.read_text()))

    if "pour_layers" in args:
        from .pour_copper import audit_pour_copper

        reports["pour_copper"] = audit_pour_copper(board, args["pour_layers"])

    if "pour_layers" in args or "pour_profile" in args:
        from .pour_fill import audit_pour_fill

        profile = (
            json.loads(native_path(args["pour_profile"], workspace).read_text(encoding="utf-8-sig"))
            if "pour_profile" in args
            else None
        )
        reports["pour_fill"] = audit_pour_fill(board, args.get("pour_layers"), profile)

    if sha(board) != identity or any(
        report["board_sha256"] != identity for report in reports.values()
    ):
        raise ValueError("Board changed while measuring manufacturing margins")
    summaries = {}
    for name, report in reports.items():
        destination = out / (name + ".json")
        destination.write_text(json.dumps(report, indent=2) + "\n")
        summaries[name] = {
            "report": str(destination),
            "summary": report["summary"],
            "complete": report["complete"],
        }
    incomplete = [name for name, report in reports.items() if not report["complete"]]
    return {
        "complete": not incomplete,
        "incomplete_checks": incomplete,
        "board_sha256": identity,
        "checks": summaries,
        "return_profile_supplied": "return_profile" in args,
    }
