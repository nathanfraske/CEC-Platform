# Agent PCB toolkit

Start at the repository root. Codex discovers the four task skills in `.agents/skills`. The MCP definitions are in `.codex/config.toml` for trusted Codex checkouts and `.mcp.json` for compatible clients. The same commands work directly in a terminal.

| Service | Choose it for | Durable state |
| --- | --- | --- |
| `cec-board` | Any native KiCad board. Board-wide changes, schematic outputs, placement, planes, BGA, impedance, timing, inspection and independent native checks | `.cec/board-edits` and `.cec/board-runs` under the selected workspace |
| `cec-schematic` | Schematic quality inspection, geometry and readability operations with before/after netlist comparison | Native schematics and the requested output paths |
| `cec-bulk` | The registered CEC product suite, its private edit branches, and its electrical, thermal, fabrication and assembly receivers | `.cec/bulk` |
| `cec-layout` | The original registered CEC layout interface, including connected placement, staged construction and existing campaign callers | `.cec/campaign` |

The command-line launcher takes a service first. Use `node scripts/cec-mcp-host.mjs board list`, `list timing` or `describe bulk_checkpoint` to discover the live contract. For the two registered campaign interfaces use `--schemas`, or `--call TOOL --json-file request.json`. The generic CLI and MCP share one typed tool registry; schema rejects unknown arguments. To browse additional standalone tools and their source paths, use `tool_search`.

## Plan from design intent

Run `board_intent` on the exact board. Follow [design-driven routing and thermal checks](pcb-intent.md) to read the route plan, name source and return contacts, and exercise the [two-load example](examples/pcb-intent/pcb-intent.json). Each native project captures its own constraints. The CEC source and candidate revisions can have different connectors, pin assignments and stacks.

Read the [coverage sweep](pcb-check-coverage.md) to compare the native terminal inventory with the paths, operating cases and external interfaces the profile actually covers. Use [byte timing and electrical sensitivities](bus-physics.md) for strobes, coupled turns, reference and launch checks.

## Recheck each proposed repair

Follow [repeatable PCB review](pcb-review.md) to attach return, pour, route and operating-mode constraints. Use `bulk_receive` at intake and before handoff. Read `review_state` and `review_scope` alongside the native result. The repair queue supports `bulk_trim_stub` for an explicitly selected exposed tip and `bulk_trial` for a proposed native route. Each compares two private refills. Use `board_thermal` to run the same field checks independently.

For removable power contacts between boards, run [a layered study](thermal-mesh.md) on each native PCB, then [`board_thermal_joints`](thermal-joints.md) with the mating register. Check both board limits, signed contact heat, independent shifts and [passive current sharing, fitted walls and local feedback](thermal-feedback.md). Inspect the prescribed and redistributed results separately.

## Set up a checkout

Use KiCad 10 with its matching `pcbnew` bindings and `kicad-cli`, Git, Node.js and Python 3.10 or newer. On Windows the Node launcher selects WSL by default. Run the following in the KiCad Linux/WSL environment at the repository root. Other hosts can use a compatible native Python. An editable install keeps the scripts and their profiles beside the Python packages.

```sh
/usr/bin/python3 -c "import pcbnew; print(pcbnew.GetBuildVersion())"
/usr/bin/python3 -m venv --system-site-packages .venv
.venv/bin/python -m pip install -e '.[board-tools]'
node scripts/cec-mcp-host.mjs board doctor
```

The host launcher finds the checkout's `.venv`. From Windows set `CEC_WSL_DISTRO` to choose a distribution, or `CEC_PYTHON` to select a native Windows interpreter with matching bindings. For Linux/WSL, `CEC_PYTHON` can select a local interpreter. Use `CEC_BOARD_WORKSPACE` or CLI `--workspace` to place private sessions outside the checkout. CLI input paths resolve against that workspace. Paths embedded in specialist manifests follow the relevant tool's format. Keep the emitted receipt and artifacts together.

## Make a sweeping change to a routed board

| Step | Operation | What it gives you |
| --- | --- | --- |
| Review projects | `board_review` with [a list of boards](examples/pcb-intent/cec-boards.json) | Combined repair plan, project index and independent sessions. See [batch review](pcb-intent.md#review-a-set-of-projects). |
| Plan | `board_intent` with `board` | Inventory, critical paths, operating circuits, budgets, unassigned nets and profile identity |
| Inspect | `board_return_loops` with `board` and `profile` | [Saved ground paths and closed-loop estimates](pcb-return-loops.md) with transfer and convergence checks |
| Refine | `copper_refine` with `board` and an optional explicit plan | [Power landing gaps, single-via lobes and duplicate paths](local-copper.md), with private refill and recheck |
| Start | `bulk_begin` with `board` and `intent` | Session, original SHA-256, baseline revision, and any external dependencies |
| Edit | `bulk_open`, then use KiCad, a bus router or your native board generator | Writable copy, including local project, rules, libraries and schematic hierarchy |
| Save | `bulk_checkpoint` with `board`, `session`, `expected_revision` and `intent` | Atomic new head. Interim opens and incomplete zones are valid |
| Alternatively, edit by ID | `bulk_apply` with `operations` (a JSON file), session, expected head and intent | One atomic revision for a coordinated sequence of typed moves, routes, rip-ups and zone edits |
| Revisit or recover | `bulk_sessions`, `bulk_history`, `bulk_open` at any revision, and `bulk_restore` | Resume an interrupted edit or restore previous native bytes while retaining later revisions |
| Review | `bulk_receive` on the chosen revision | Independent refill, native checks, whole-board and changed-route geometry, drill margin, filled copper, profiled returns, thermal modes and a repair queue |

External board edits can replace any amount of copper or the entire design. The default checkpoint replaces the board inside the saved family. Set `replace_family` when changing schematic, rules, libraries or project settings together. All files supplied as `extra_files` must be local to the native project. Library dependencies outside the project are listed for the reviewer. UUID operations use integer nanometres and retain native membership rules. For repairs that require several passes, checkpoint each coherent intermediate state and run the costly electrical checks when they inform a design decision. The private edit paths accept whole-board selections, long polylines and large operation files without fixed counts or a private editing stopwatch. Inline lists and artifact previews are paged for readability. If a client imposes a call timeout, use the direct CLI with the same arguments and a request file. A failed batch leaves the previous head available. Concurrent writers must supply the revision they inspected.

`bulk_receive` writes `bends.json` for all nets with routing edits since the session baseline. For a local check between two revisions, call `route_bends` with the earlier `baseline_board`. The report includes every net with added, removed or edited tracks, arcs or vias alongside any nets matched by `net_regex`.

It also writes `pour-fill.json` on the independently refilled native board:
authored versus actual filled area, fill fraction and disconnected sections per
net/foil. A project-local `pour-fill-profile.json` is captured with the family
and supplies explicit two-terminal same-component checks and optional path-gap
probes. Use `pour_fill_audit` for a read-only check outside receiving. These
observations never substitute a same-net trace/via network for a continuous
pour. See [filled-pour measurement](fabrication-margins.md#measure-the-copper-that-actually-filled).

The whole-board `route-craft.json` also reports `trace_overshoot_stub` when a track continues past a same-layer, same-net junction and the exposed copper has no further attachment. Each finding includes the junction and track-end coordinates, the protrusion measured to the copper tip and the native track UUID for review.

The same report includes `trace_loops`. It finds closed pockets in the native trace, arc and land copper and records a cycle basis for paths that close through plated barrels across layers. Planar findings include pocket bounds, area and contributing trace UUIDs. It counts pockets below 0.001 mm² separately to limit polygonization noise. Review intentionally parallel power, Kelvin, and return paths before changing a loop. Run `fab_margins` with `pour_layers` for same-net poured copper, which has its own connectivity check. Scoped router calls focus on local craft and omit the whole-board loop scan.

Whole-board review also reports `series_foldbacks`. It follows straight segments from the center of a flashed via on two foils, stopping at another via, an endpoint branch or an arc. At equal distances from the via the projected centerlines must stay within the sum of the trace radii for at least 2 mm and four times the widest trace width per leg. Lengths end at the last matching vertex on either side. They include both runs and exclude the barrel. This screen can miss offset contacts, curves and shorter detours.

For each candidate KiCad checks the original connection, a virtual via cut and a separate midpoint gap on each leg. The graph includes tracks, arcs, pads, barrels and saved same-net fills. The `interlayer_series_foldback` queue item names physical pad UUIDs that lose contact across both the via cut and their own leg cut. Alternate paths and unanchored legs stay in the report. Missing or stale fills, rejected native items and the 500,000-item graph work bound produce `interlayer_foldback_unverified` for affected candidates. This is a review prompt. It grants no trim permission, predicts no current sharing or length savings, and leaves the existing craft verdict unchanged. Verify fill freshness by normal native receive before making a routing decision.

For a read-only replay outside a project session, run `python scripts/cec_route_foldbacks.py BOARD.kicad_pcb --net '+5V_MAIN'` with KiCad Python. Omit `--net` to inspect every routed net. JSON includes the input SHA-256. Exit code 2 means at least one candidate is unverified.

```sh
node scripts/cec-mcp-host.mjs board run bulk_begin --json '{"board":"design/module.kicad_pcb","intent":"Rebuild the memory escape and relocate its termination row"}'
node scripts/cec-mcp-host.mjs board describe bulk_apply
```

A successful invocation returns `ok: true` even when the engineering result contains findings. Read `state`, the DRC and pad counts, timing results and external dependency list. The independent receiver saves its checked board in the run directory. Fabrication, signal integrity, thermal, assembled current and mechanical claims require the appropriate evidence on the candidate actually being handed off. The product-specific receiving sequence is documented in [durable CEC layout edits](agentic-bulk-edits.md).

## Try a forwarded-clock bus

Run this at the repository root under Linux/WSL after setup. The fixture contains a four-channel converter bus, a sample clock, pad endpoints, endpoint delays and a via-bearing data path. Its example uses explicit modeled copper depths and section velocities in the profiles. The generated board has no fabrication stack or schematic.

```sh
ex=docs/examples/bus-timing
.venv/bin/python "$ex/make_board.py" .cec/adc-demo/adc.kicad_pcb
node scripts/cec-mcp-host.mjs board run bus_plan --json '{"board":".cec/adc-demo/adc.kicad_pcb","profile":"docs/examples/bus-timing/adc-profile.json","sections":"docs/examples/bus-timing/adc-sections.json"}'
node scripts/cec-mcp-host.mjs board describe bus_allocate
```

Read `report.json` at the path in the receipt. The fixture's `adc-corridors.json` supplies actual tuning windows for `bus_allocate`. Run `bus_plan` again on its candidate and compare data to SAMPLE. The [timing reference](bus-timing.md) includes expected offsets and the [lane group reference](lane-groups.md) covers directional die-to-connector budgets.

## Engineering modules

| Capability | Native tools and instructions |
| --- | --- |
| Electrical, schematic and manufacturing | [General design skill](../.agents/skills/pcb-design/SKILL.md), KiCad ERC/DRC, netlist, BOM, STEP, render, Gerbers, drill and placement |
| High-density escape and RF/digital channels | [BGA breakout](bga-breakout.md), [field sections and real pair geometry](hf-channel.md), [signed copper transfer](timed-copper.md) |
| Bus routing and timing | [Spines, tuning windows and delay](bus-timing.md), [directional lane groups](lane-groups.md), `differential_chain` through series components, [curved fanouts and branches](hf-channel.md#curved-fanouts-and-branches), `route_bends` for native tangency and same-layer departures |
| Placement and planes | [Dense device/child placement](dense-placement.md), `passive_rows` for ordered chain alignment, [via placement and native field modeling](via-placement.md) |
| Fabrication margins | `fab_margins` for physical bore/foil clearance, solder-land via finish, and local return continuity. See the [fabrication review](fabrication-margins.md). |
| CEC product workflows | [Original connected workbench](agent-directed-pcb-pipeline.md), [bulk editing and full receivers](agentic-bulk-edits.md), [thermal evidence](completed-thermal-leaves.md) |

Product-specific pin maps, placement targets, delay limits and manufacturer stack assumptions belong in project profiles. The shared tools take these explicitly. The registry modules live under `src/cec_toolkit/ops_*.py`. Add each reusable operation with its schema, native implementation and a fixture that exercises its public entry point. The thin MCP and CLI adapters use the same registry. Keep single-board constructions in their projects until their inputs and results are portable.

## Series components and ordered rows

For `differential_chain` use `format: cec-series-flight-1`, the same `layer_sections` and stack inputs as `bus_plan`, and a `pairs` object. Each pair declares `target_ohm`, `limit_ps`, and separate `P` and `N` objects. Each polarity contains an ordered `segments` array of `{"net":"TX0_P","source":"U1.A1","sink":"C1.1"}` records. The next segment starts at the other pad of C1 on its downstream net. Supply `source_ps` and `sink_ps` per polarity as early/nominal/late intervals, and optional `device_delay_ps` intervals for the series parts. Missing endpoint intervals produce an unresolved package-skew result. Omitted device intervals model ideal series transfer.

For `passive_rows` the profile is `{"rows":[{"references":["C1","C2","C3"],"axis":"x","pitch_mm":1.0,"tolerance_mm":0.05}]}`. References follow signal order and must lie on one board face. The report measures pitch error and transverse span on the actual native coordinates.
