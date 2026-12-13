"""Run normal private intake and receiving on an explicit list of native projects."""

from collections import Counter
import json
from pathlib import Path

from .paths import native_path, sha
from .repair_plan import ORDER, write_table
from .runtime import invoke


def _checked_actions(result, board_hash):
    """Verify the saved handoff, including all underlying trial targets."""
    queue = json.loads(Path(result["repair_queue"]["report"]).read_text())
    plan = json.loads(Path(result["repair_plan"]["report"]).read_text())
    if (
        plan["board_sha256"] != board_hash
        or queue["board_sha256"] != board_hash
        or plan["policy_sha256"] != queue["policy_sha256"]
    ):
        raise ValueError("Repair plan and queue must use the reviewed board and policy")
    targets = Counter(key for action in plan["actions"] for key in action["target_ids"])
    if (
        len(queue["rows"]) != result["repair_queue"]["count"]
        or len(plan["actions"]) != result["repair_plan"]["count"]
        or targets != Counter(row["id"] for row in queue["rows"])
        or any(count != 1 for count in targets.values())
        or any(a["witness_count"] != len(a["target_ids"]) for a in plan["actions"])
    ):
        raise ValueError("Repair plan must identify every queue witness exactly once")
    return plan["actions"]


def _observe(workspace, board, row):
    row["input_sha256"] = sha(board)
    start = invoke(
        "bulk_begin",
        dict(
            board=str(board),
            expected_sha256=row["input_sha256"],
            intent="Review the captured design and its operating cases",
        ),
        workspace,
    )
    row["intake"] = start["directory"]
    if not start["ok"]:
        raise ValueError(start["error"])
    row.update(session=start["session"], revision=start["revision"])
    result = invoke(
        "bulk_receive", dict(session=start["session"], revision=start["revision"]), workspace
    )
    row["directory"] = result["directory"]
    if not result["ok"]:
        raise ValueError(result["error"])
    if result.get("detail"):
        result = json.loads(Path(result["detail"]).read_text())
    binding = result["design_intent"]
    board_hash = result["checked_board_sha256"]
    if (
        row["input_sha256"] != result["input_board_sha256"]
        or board_hash != sha(result["board"])
        or start["design_intent"].get("pcb-intent.json") != binding.get("profile_sha256")
        or start["design_intent"].get("pipeline-policy.json")
        != binding.get("product_policy_sha256")
    ):
        raise ValueError("Reviewed inputs or captured policies disagree")
    row.update(
        checked_sha256=board_hash,
        profile_sha256=binding.get("profile_sha256"),
        product_policy_sha256=binding.get("product_policy_sha256"),
        coverage=binding["coverage"],
        native_state=result["state"],
        opens=result["unconnected_items"],
        review_required=result["review_required"],
        review_scope=result["review_scope"],
        findings=result["repair_queue"]["count"],
        plan=result["repair_plan"]["csv"],
        queue=result["repair_queue"]["report"],
        review_state=result["review_state"],
    )
    actions = _checked_actions(result, board_hash)
    row["actions"] = len(actions)
    row["first"] = result["repair_plan"]["first"]
    modes = []
    if "thermal" in result:
        fields = json.loads(Path(result["thermal"]["report"]).read_text())
        if fields["board_sha256"] != board_hash:
            raise ValueError("Thermal report refers to a different board")
        row["thermal_report"] = result["thermal"]["report"]
        for mode in fields["modes"]:
            modes.append(
                dict(
                    id=mode["id"],
                    verdict=mode["verdict"],
                    field_status=mode["field_status"],
                    worst_rise_K=mode["worst_rise_K"],
                    circuits=mode["circuits"],
                    mesh_errors=mode["mesh"]["errors"],
                    issues=mode["issues"],
                    unassessed=mode["unassessed_limits"],
                    dropped=mode["dropped"],
                )
            )
    row["modes"] = modes
    if sha(board) != row["input_sha256"]:
        raise ValueError("Source changed during review")
    row["complete"] = True
    return actions


def review(workspace, args, out):
    """Keep successful receipts even when another project cannot be reviewed."""
    boards = [native_path(name, workspace) for name in args["boards"]]
    if not boards or len(set(boards)) != len(boards):
        raise ValueError("Select distinct native boards")
    records = []
    actions = []
    for board in boards:
        row = dict(board=str(board), complete=False, review_required=True)
        records.append(row)
        try:
            plan = _observe(workspace, board, row)
        except (ValueError, KeyError, OSError, RuntimeError) as exc:
            row.update(complete=False, review_required=True, error=str(exc))
        else:
            actions.extend(
                dict(action, board=str(board), checked_sha256=row["checked_sha256"])
                for action in plan
            )
        # A long multi-board review remains inspectable after every project.
        path = out / "review-index.json"
        partial = path.with_suffix(".tmp")
        partial.write_text(
            json.dumps(
                dict(requested=len(boards), projects=records, release_authority=False),
                allow_nan=False,
                indent=2,
            )
            + "\n"
        )
        partial.replace(path)
    index = out / "review-index.csv"
    write_table(
        index,
        "board complete native_state opens review_required coverage findings actions thermal plan session revision input_sha256 checked_sha256 error".split(),
        (
            dict(
                row,
                thermal=", ".join(
                    f"{m['id']} {m['verdict']} ({m['field_status']})" for m in row.get("modes", [])
                )
                or "unassessed",
            )
            for row in records
        ),
    )
    # Preserve project and queue order within each priority and check family.
    actions.sort(
        key=lambda a: (
            a["priority"],
            ORDER.index(a["group"]) if a["group"] in ORDER else len(ORDER),
        )
    )
    write_table(
        out / "repair-plan.csv",
        "board priority group rule nets layers detail action xy_mm protected witness_count target_ids checked_sha256".split(),
        actions,
    )
    failed = sum(not row["complete"] for row in records)
    return dict(
        ok=not failed,
        requested=len(boards),
        completed=len(boards) - failed,
        failed=failed,
        review_required=any(r["review_required"] for r in records),
        report=str(path),
        csv=str(index),
        plan=str(out / "repair-plan.csv"),
        release_authority=False,
    )
