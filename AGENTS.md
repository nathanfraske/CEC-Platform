# Board design in this repository

Use the repo-local PCB skills and the registered `cec-board` MCP tools for KiCad design. This applies to new boards, external board projects and existing routed designs. Open [the toolkit guide](docs/pcb-agent-toolkit.md) for setup, service selection and runnable examples. Run tools from the repository root. Choose the project explicitly.

| Work | Start here |
| --- | --- |
| Sweeping moves, reroutes, large batches, resume or rollback | [pcb-bulk-edit](.agents/skills/pcb-bulk-edit/SKILL.md) |
| FPGA or RAM buses, BGA escapes, forwarded clocks, impedance or curved pairs | [pcb-signal-integrity](.agents/skills/pcb-signal-integrity/SKILL.md) |
| Capacitor grids, component groups, power planes or stitching vias | [pcb-placement-power](.agents/skills/pcb-placement-power/SKILL.md) |
| Schematic, BOM, native board inspection or fabrication outputs | [pcb-design](.agents/skills/pcb-design/SKILL.md) |

Use `board_review` with [the project list](docs/examples/pcb-intent/cec-boards.json) for a multi-board baseline. Resume the returned session for each project and verify grouped repair targets against its queue.

Start routing with `board_intent` on the exact native input and use its [design plan](docs/pcb-intent.md). Capture `pcb-intent.json` with the project. Check the equipment contacts, operating modes, critical routes, return anchors and edit permissions before choosing targets. Keep uncovered requirements visible and preserve the applicable product policy.

For coordinated changes to an existing board, take one baseline with `bulk_begin`, edit a writable `bulk_open` project, and checkpoint useful intermediate states. Large rip-ups, unconnected pads and incomplete pours can be saved. Use separate native receiving on a chosen revision. For a registered CEC board whose product campaign needs electrical, thermal and manufacturing receivers, use the dedicated `cec-bulk` workbench described in the guide.

When MCP is unavailable, use `node scripts/cec-mcp-host.mjs board list` and `describe TOOL`. The CLI has the same schemas and operations. Save native candidate paths, revision IDs and measured findings in the handoff. Apply the repository ground-truth spec to CEC products and the supplied design requirements to other projects.
