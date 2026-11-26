"""Freeze a durable, explicitly authored edit revision for independent receiving."""
from .identity import require


def _construct(source, candidate, request, board_hint):
    from .edits import construct

    require(request.get("kind") == "bulk_edit", "durable_bulk_edit_revision_required")
    return construct(source, candidate, request)
