# Design-driven routing and thermal checks

Start with the physical endpoints. On an EPS module the shunt feeds a load and a measurement circuit on the same net. Current belongs at the load contacts. The sense trace has a different job and needs a separate copper isolation check. The [EPS candidate profile](../beta/eps-8pin-rev3/candidate/pcb-intent.json) declares both.

## Try the full workflow

Use the [toolkit setup](pcb-agent-toolkit.md) and run these commands from the repository root. The [native example](examples/pcb-intent/dual-load.kicad_pcb) has a [design file](examples/pcb-intent/pcb-intent.json) beside it. Its two modes send 2 A to one load, then 1.5 A and 0.5 A to two loads. Both use a shared supply and a shared return.

~~~sh
node scripts/cec-mcp-host.mjs board run board_intent --json '{"board":"docs/examples/pcb-intent/dual-load.kicad_pcb"}'
node scripts/cec-mcp-host.mjs board run board_thermal --json '{"board":"docs/examples/pcb-intent/dual-load.kicad_pcb"}'
node scripts/cec-mcp-host.mjs board run bulk_begin --json '{"board":"docs/examples/pcb-intent/dual-load.kicad_pcb","intent":"Check the two external loads and the DATA reference"}'
node scripts/cec-mcp-host.mjs board run bulk_receive --json '{"session":"<session>","revision":"<revision>"}'
~~~

Use the session and revision returned by `bulk_begin`. The demo should return four continuous pour checks, a backed DATA trace and two passing three-grid screens. Removing both ground vias leaves the front-side terminals joined and the back ground island floating. The routing review reports `reference_island_without_anchor` even though the projected gap is zero. The [regressions](../tests/test_pcb_intent.py) also exercise a missing supply pour, a tightened voltage budget, an unauthorized pour edit and a successful width repair.

Both demo modes start at 0.20 mm, the radius of the ground via bores. They repeat at 0.10 and 0.05 mm. At the former 0.50 mm starting pitch some refined cells contained separate pieces of the annulus. Those grids require review. Inspect `mesh.runs[].thermal_face_support` when selecting a starting pitch for a different board.

## Review a set of projects

From the repository root, run the [eleven-project request](examples/pcb-intent/cec-boards.json) or supply your own list of distinct native board paths. Paths resolve from the board workspace.

~~~sh
node scripts/cec-mcp-host.mjs board run board_review --request docs/examples/pcb-intent/cec-boards.json
~~~

Each entry gets a private baseline through the same `bulk_begin` and `bulk_receive` tools used for editing. Open `review-index.csv` to compare projects. The JSON index is saved after each board and includes the input and refilled hashes, captured policy identities, session, revision, review coverage, operating cases and report locations. A missing input leaves a failed row and the other projects remain available. Check `completed` against `requested` after an interruption.

Start with `repair-plan.csv`. Native opens identify separated contact groups on the actual net. Each action groups successive bends sharing a track, clearances at one drill under the same rule, or repeated observations of the same reference fault. The per-project `repair-queue.json` retains every original measurement and UUID. Look up `target_ids` there, then use the corresponding session and revision for a trial. A completed command can still have `review_required` set. No review authorizes release.

## Start another board

1. Run `board_intent` on the source. It refills and checks a private copy. Read `terminal-inventory.json` for physical pad positions, flashed faces, board layer names and product limits. `design-intent.json` gives coverage, placements, pair measurements, a prioritized routing plan and exact thermal inputs. This step binds the design. Use receiving for field solves and independent checks.
2. If no design exists, fill in `pcb-intent.draft.json` and save it as `pcb-intent.json` next to the board. Alternatively pass `design_profile` to intake and session creation. Supply the actual scope, basis and exclusions. Each directory holds one project policy. A different captured file cannot be shadowed by an override.
3. Run `bulk_begin` once. Capture the board family and profiles before you edit. A board-only checkpoint retains the saved rules. Replacing the family can deliberately revise the rules and must retain the captured policy files. Compare both policy hashes in the handoff. A session created before these files existed needs a new baseline or a deliberate family checkpoint.
4. Run `bulk_receive` on the baseline and candidate. Read the native state, declared design coverage, unassigned nets, return and thermal status, and the repair queue together. The CSV contains connection names, roles, native witnesses and an action. The JSON retains the measurements. Start with priority 1 sites.
5. Keep partial work in private checkpoints. For comparable routing changes use `bulk_trial` as in [repeatable review](pcb-review.md). The trial remeasures both revisions, rejects new findings and lost coverage, checks native results and accepts only a demonstrated improvement. Trials respect protected and undeclared nets, keepouts, terminal geometry, stack and locks. A design-aware automatic trim needs explicit authorization on every use of that net. Checkpointing remains available while a larger rebuild has unresolved requirements.

## Write one project file

Use format `cec.pcb-intent.v1`. JSON keys must be unique. Use exact native net names, including hierarchical prefixes. Give quantities in A, W, Ω, mm, mV, °C and K as indicated by each field.

| Input | Meaning |
| --- | --- |
| `design`, `scope`, `basis`, `exclusions` | Identify what is being screened, where the values came from and what remains unassessed. |
| `product`, `stack`, `components` | Match the captured product policy if present, the ordered native copper names and any pinned footprint values. Use the names in the inventory, including custom inner layer names. |
| `connections` | Map each functional ID to one net, role, source and sink. Distinct functions can share copper. Pins are lists of exact `REF.PIN` selectors, unambiguous pad UUIDs or `footprint-UUID/pad-UUID` identities. Select all repeated physical lands explicitly with `{"bank":"TB11.1","count":4}`. An unexpected count, ambiguous alias or absent contact stops binding. |
| `role` | Use power and return for current, kelvin for a pickup on a force net, signal, sense, clock, control, differential or low_speed for routed signals. Bypass and guard support physical connectivity and placement checks. Specify optional `max_span_mm` for the greatest straight-line distance between two banks. |
| `priority`, `protect`, `allow_trim` | Priority 1 or 2. A protected use protects the entire net in a trial. Only signal, control and low_speed can opt in to tip trimming. |
| `pour` | Specify one native layer, optionally `min_neck_mm` and `min_fill_fraction`. Every source and sink combination must share saved metal on that foil. A track or barrel bridge can conduct current while this stricter pour check still fails. |
| `force`, `layer` | Kelvin requires one shunt pickup, one sense pin, the other force contacts and the pickup foil. The check requires both a track path on that foil and isolation after the pickup cut. Incomplete geometry stays unresolved. |
| `route_limits`, `pairs` | Each signal net needs allowed layers, maximum via count and maximum total length. Optional width bounds apply to individual tracks. Use `members`, `max_total_delta_mm` and `max_via_delta` for whole-net comparisons including branches. For orientation-specific paths use ordered pairs below. |
| `bus_physics` | [Byte timing and electrical sensitivity](bus-physics.md) on saved copper. Bind device flights, launch geometry, switching cases and local fields for receiving. |
| `return_loops` | [Check a complete ground path](pcb-return-loops.md) from a receiver pad back to a source pad. Declare both launch closures and any series links for a closed-loop estimate. Unstable paths withhold the total. |
| `returns` | Map every allowed signal layer to reference foils. Set via distance and cumulative projected gap budgets. For a common return, name at least two physical contacts per reference net in `anchors`. For separate return paths, use `groups` instead. Each named group lists `connections` and its own `anchors`. Assign each signal net to exactly one group. This keeps an open CAN ground from invalidating a separate USB return. A saved component needs a positive-area land or barrel contact in the connected anchor network. A trace-only attachment may require manual review. The check does not solve AC return impedance. |

A declared signal may cross an explicitly fitted jumper such as a flow-through protection device. In `design-intent.json`, `native_continuity` describes the bare copper. Check `copper_unreached` for pads outside the first source component. The separate `intent_continuity` result can use the exact numbered groups in a populated footprint’s `jumper_pad_groups`. The report lists the links it used in `jumper_links`. Duplicate pad numbers alone, component names and same-net membership provide no jumper evidence. The pour, transport and Kelvin checks still require physical copper.

### Compare connector orientations

The [ordered-pairs example](examples/pcb-intent/ordered-pairs.json) is a complete declaration for the [synthetic connector test](../tests/test_signal_paths.py). It uses two connector orientations. Its numeric limits exercise the checks. Choose real limits from your design requirements.

~~~json
{
  "components": {"D1": "LINK"},
  "signal_links": {
    "IO2": {"from": "D1.3", "to": "D1.4", "basis": "Fixture defines a fitted internal connection between pins 3 and 4."}
  },
  "pairs": {
    "A": {
      "positive": ["a_pos"],
      "negative": ["a_input", {"link": "IO2"}, "a_output"],
      "max_path_delta_mm": 1, "max_via_delta": 0, "max_path_mm": 10, "max_branch_trace_mm": 4
    },
    "B": {
      "positive": ["b_pos"], "negative": ["b_neg"],
      "max_path_delta_mm": 1, "max_via_delta": 0
    }
  }
}
~~~

1. Give each copper leg one `differential` connection with a single source and sink. Use those connection IDs in traversal order. The same leg may appear in several orientations. Successive legs must meet at the same physical pad or the two explicitly linked pins. Each leg needs its own bare continuity.
2. For a crossing between two different nets, pin the component value in `components`, identify distinct physical pins on that component and document the basis for the internal connection. An active link requires a fitted component in the native population data. Check that population and pin function against your actual assembly. A link only affects the ordered comparison. It never closes an open copper leg, connects a shield, or supplies a power or thermal path.
3. Read each side's `legs`, `links` and `by_net` in `design-intent.json`. Each planar section belongs to the selected route or an off-path branch. Branches include taps, the other orientation and inactive nets behind fitted links. In the example, P has 14 mm total. A uses 10 mm with 4 mm of branches. B uses 8 mm with 6 mm of branches. `off_path` lists attachment points, pins, conductor UUIDs and unused barrel lengths.
4. `path_mm` sums trace and arc centerlines plus the traversed barrel distance between native foil midplanes. Read `positive_minus_negative_mm` to see the signed trace, traversed barrel and combined path differences. Pad-center offsets are separate diagnostics. No package length or propagation delay is assumed. `max_path_delta_mm` and `max_via_delta` bound the difference between the active lanes. Optional `max_path_mm` and `max_branch_trace_mm` apply independently to each lane. The latter bounds the aggregate inactive trace length. Use timing and channel analysis for flight time, skew, coupling and impedance.
5. Check `status` and `within_limits` separately. A missing copper leg, DNP link, ambiguous access, conductive cycle, signal zone or missing via depth can yield `pair_path_unmeasured` with null deltas. Check the reported reason before comparing orientations. The whole-net route limits still apply independently.

Small endpoint offsets are recorded in `cap_contacts`. A centerline offset up to 1 µm is eligible only for a unique pair of tips on the same foil and net. KiCad must connect those two objects in isolation and their conservative copper intersection must contain the interval. The report keeps the offset separate from trace length. An `unbranched_land_escape` requires positive annular contact and a single straight-track chain inside the combined pad and via lands. Competing accesses remain unmeasured.

A single through via with two SMD pads on distinct faces can satisfy a required route. The checker requires direct native continuity, positive overlap between each land and flashed annulus after bore subtraction, and no same-net zone. Look for `measurements[net].via_only`. The planar trace length remains zero. Both contact layers and the via count still have to meet their budgets. This check establishes neither return quality nor assembly suitability.

## Allocate actual current

Each circuit has ordered power legs in `out`, ordered return legs in `back` and a current ceiling. Consecutive banks must meet at the same device. An external load across separate blades must explicitly name the positive and return references in `external_load`. A supply across separate blades likewise needs `external_source`. For a path from J10 to WP1 and back from WC1 to J16 use `"external_source": ["J10", "J16"]` and `"external_load": ["WP1", "WC1"]`. Both pairs are positive first. Supply limits still apply to the positive connector, and the return net keeps its conductor budget. External pairs declare equipment outside the board. They add no copper, resistance or heat, and cannot close an intermediate open path.

- Give each input connector a total limit in `source_limits_A`. Use `budgets` for per-net current ceilings and optional copper dissipation, equivalent drop and terminal span limits. Series devices need one resistance each in `series_ohm`. A shared resistor dissipates the square of its aggregate current times its resistance. Duplicate fixed loss on that device is refused.
- Specify `currents_A` for every circuit in every mode, including zero for each inactive one. Exercise every circuit at least once. `exclusive` is a list of groups of circuits that cannot run together. Supply a positive grid pitch, rise limit, ambient, plating and any fixed component power. A linear mode also requires a positive `h_eff`. Nonlinear cooling can take incremental convection. The report shows the origin of copper and dielectric assumptions.
- The compiler forms weighted source and sink banks, conserving the assigned current through every leg including the return. Within a bank the boundary distributes current over selected contact cells. Specify `source_layers` or `sink_layers` to limit contact faces. The default uses all represented faces. Pin sharing, contact resistance, enclosure cooling and junction temperatures need independent evidence.

## Read a result

A thermal verdict and field status answer separate questions. `unavailable` means there is no usable field. A missing path cannot establish zero rise or a violated voltage budget. Incomplete grids and mesh-sensitive results need review even when a computed result falls under a numerical limit. Inspect `unassessed_limits`, `mesh.errors`, every run's checks, terminal evidence and energy ledger. A limit exceeded on a usable grid can still fail the screen. `max_drop_mV` uses copper loss divided by net current. `max_terminal_drop_mV` uses the highest injected cell potential minus the lowest extraction potential. On split branches these can differ significantly. Neither includes voltage lost in the external load or package.

For a load-specific limit, set `max_loop_drop_mV` on the circuit. Look at `modes[].circuits` for the worst observed drop and usable grid count. Each mesh run breaks the voltage down by outgoing leg, return leg and series device. Each leg subtracts the sink bank mean from the source bank mean on the same sheet. Bank voltage uses exactly the cells carrying that bank’s current. A shared resistor uses the sum of branch currents. The solver checks that the sum of branch current times loop drop agrees with total copper and series dissipation. Unpowered loads are omitted. Missing fields leave the drop unknown.

For the split example, J2 and J3 share 2 A but lose about 5.25 and 3.62 mV respectively. These are modeled losses between the declared contacts. Absolute input voltage, connector contact resistance and external load behavior require separate evidence.

A valid sheet can still produce a degenerate rectangular clip. `exact_clip_retries` counts cuts retried with full intersection on each sheet. If a native ring is invalid before merging, inspect `topology.invalid_native_fill` for its zone UUID, foil and outline. A mode involving that field is unassessed. A successful exact clip on another field cannot clear a native defect.

For a failed thermal preflight, inspect `topology.unresolved_mesh`. Compare each terminal's `unmatched_components` and `unrepresented` status with its native component, foil, grid pitch and the specific refusal. A grid may lose a real contact. No temperature or drop is available from an unresolved field. A recovery proof has its own per-net limit, independent of the board scan.

For an invalid polygon produced from an actual circular track, `arc_envelopes` records the arc identity, chord count, approximation and native center agreement. The electrical sheet uses the inner round stroke. The Kelvin cut compares independent inner and outer cases, including all nearby bores even on foreign nets. It reports both drill counts. A bypass requires a path in the lower model. Isolation requires disconnection in the upper model. If the cases disagree the check stays unverified. This fallback never repairs a zone ring. A separate Kelvin check still requires the declared same-foil track path.

## Included CEC scopes

The [source projects and candidate directories](../beta) have separate declarations. Product policies supply critical paths and conductor ceilings. A missing operating case stays visible. Unmapped ratings and unassigned nets are listed for follow-up. The numerical routing, placement and voltage targets in the profiles are provisional review assumptions.

| Design | Captured scope |
| --- | --- |
| EPS | Two 14.6 A cable paths, common 29.2 A return and eight sense pickups. The source models a provisional even split over two blades per cable. The candidate has paired input and output connectors and 48 pour endpoint checks. |
| PCIe two and three port | 12.5 A per cable from the 150 W at 12 V sizing case. The candidate uses separate output and return blades. |
| 12VHPWR | 50 A split equally over six shunts with a shared return. Pin 6 excludes the candidate's unpopulated fan branch from the injection bank. |
| ATX | USB, both CAN segments and measurement pickups. The source has distinct standby sense leads. Multi-rail loading and output sharing remain undeclared. |
| Hub candidate | Blackout, comparator threshold, interrupt, USB and CAN. The source-selection and hold-up modes remain undeclared. |

All results are engineering screens on the recorded board and profiles. Use the dedicated product receivers and independent qualification evidence for release. The board-field calculation and a local [Elmer coupon](pcb-review.md) have different domains and boundaries.
