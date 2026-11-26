---
name: pcb-design
description: Start or inspect a native KiCad design, work on schematics and electrical connectivity, export a parts BOM, render the board and produce Gerbers, drill and placement files using the repository PCB tools.
---

# Work from native design files

Locate the project root, root schematic, board, rules, libraries and current candidate. Keep generated outputs in the returned run directory. Run `node scripts/cec-mcp-host.mjs board doctor` when starting on an unfamiliar machine. Use the [toolkit guide](../../../docs/pcb-agent-toolkit.md) for setup or a CLI fallback.

- For existing schematics use `cec-schematic` for wire, overlap and hierarchy checks or guarded readability edits. For electrical changes edit the native schematic and compare the new `schematic_netlist`, `schematic_erc` results and intent. Use `schematic_bom` for actual fields and quantities.
- For PCB changes use `board_inspect` on the source. Route existing designs through the [bulk editing workflow](../pcb-bulk-edit/SKILL.md), then run `board_drc` on the selected board or `bulk_receive` on a private revision. Track remaining opens and design-rule findings separately.
- Use `board_render` or `board_step` for assembly review. For requested fabrication deliverables use `board_gerbers`, `board_drill` and `board_positions` on the same reviewed revision. Identify assumptions about footprints, stack, assembly access and models.
- For a CEC registered product use its ground-truth specification and product receivers as described in the toolkit guide. Keep design outputs attributable to the specific board or schematic that generated them.
