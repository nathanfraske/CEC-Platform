---
name: pcb-bulk-edit
description: Make large coordinated changes to an existing KiCad board, including routed boards, component relocation, bus or plane rebuilds, candidate branching, rollback, and resumable private layout edits.
---

# Change a routed board

1. Use `cec-board.bulk_begin` with `board` and `intent`. Supply `expected_sha256` when the user pins an exact design. Record the session and revision. Review the listed external library or model dependencies. Add project-local inputs with `extra_files` when needed.
2. Use `bulk_open` to obtain a writable native project. It can be edited in KiCad or by a board generator, native router or script. Use `bulk_checkpoint` with the working board, session, current `expected_revision` and intent after each coherent change. An incomplete rip-up, reroute or layer migration is a valid checkpoint. With `replace_family: true` the revision also captures revised schematic hierarchy, project rules or library tables.
3. For explicit placements and copper operations, use `bulk_apply` with an `operations` JSON file, the current expected revision and intent. It atomically handles long files. Example operation: `{"kind":"remove_copper","uuids":["<native track UUID>"]}`. Use `board_objects` with exact nets, references or object kinds to obtain the UUIDs and coordinates. Use actual native UUIDs and integer nm. The [operation reference](../../../docs/agentic-bulk-edits.md) lists poses, group transforms, routes, vias and zones. Whole-project edits via `bulk_open` also support features outside the typed vocabulary.
4. Reopen any revision with `bulk_open`. Use `bulk_sessions` and `bulk_history` after an interruption. To resume an older alternative, use `bulk_restore` with the current expected head and the desired saved revision. Intervening revisions stay readable. On a stale-head error inspect history before replaying an edit.
5. At an electrical review boundary use `bulk_receive` with the chosen revision. It refills an independent copy, runs DRC, counts native opens and checks available schematic parity/ERC. Evaluate project timing, power, fit and fab requirements on that same candidate. Report both the committed source hash and the received copper hash when refill changes it.

Use `cec-bulk.edit_begin` and its matching `edit_*` family for CEC's registered product campaigns with independent physics and assembly receivers. Keep each session on its originating service. For CLI equivalents see the [toolkit guide](../../../docs/pcb-agent-toolkit.md).
