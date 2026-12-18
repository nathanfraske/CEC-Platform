# Repeatable PCB review

Use the [board toolkit](pcb-agent-toolkit.md) on the initial design and each proposed handoff. The same operations are exposed through the CLI and MCP. The workspace contains the private history and reports. A successful invocation means the operation ran. Native checks, engineering review and release authority are separate results.

Try the [three native examples](examples/pcb-review/README.md) to see a solid pour, an open, and a thin track bridge with their profiles and expected dispositions.

## Check the library tables first

Run `board_drc` for a read-only check on saved copper or use `board_intent` and `bulk_receive` for private intake with ERC when a schematic is present. Inspect `library_tables` before attributing a large number of warnings to missing parts. KiCad can exit successfully after skipping an entire footprint or symbol library table. A detected failure sets `state` to `findings` and adds a priority 1 `library_table_skipped` or `library_table_unreadable` item per affected table to the receive queue. Repeated DRC and ERC messages share one item with the original log names, line numbers and messages. `library_tables.native_counts` retains the individual KiCad categories.

Check the named file, type, permissions and syntax. In KiCad 10, a compact `(lib(name ...` entry can trigger an `UNINITIALIZED` table warning. Inspect the spacing between fields and rerun the native checks after correcting the source. No table is rewritten and no part findings are waived. `no_failure_observed` means the scanned logs contained no recognized table failure. It cannot establish library completeness or detect every localized diagnostic.

## Use the design's declared constraints

Start with [the design intent workflow](pcb-intent.md). The project file `pcb-intent.json` connects functional paths to native terminals, circuit modes, return contacts, service buses, pair budgets and allowed edits. Both `bulk_receive` and `board_thermal` load it automatically. Use the individual profiles below for existing jobs or additional compatible checks. A conflicting definition stops the review.

## Make the review repeatable

1. Capture project intent with the board. Place the profiles below beside the PCB before `bulk_begin`. The session retains these files. For an existing session, supply `review_profile`, `return_profile` or `pour_profile` explicitly, or capture a revised family with `bulk_checkpoint` and `replace_family`.
2. Record a baseline. Run `bulk_receive` on the selected revision. It refills a private copy and binds the reports to `checked_board_sha256`. Keep the original hash too. Rebind external models whenever the checked board changes.
3. Inspect `state`, `review_state`, `review_scope`, `inventory_review` and the repair queue. Start with native errors, missing evidence and priority 1 sites. Confirm each target with the native UUIDs and the measured evidence. Several reasons can concern the same site. Read the separate heading and drill inventories as well.
4. For a verified disposable tip, supply its current queue ID to `bulk_trim_stub`. For another improvement, edit a `bulk_open` copy and pass it to `bulk_trial`. Both tools refill baseline and proposal independently, keep rejected trials on disk and advance the private revision only after the comparison passes. The original project stays unchanged.
5. Recheck the resulting revision and keep its operating, timing, fabrication, mechanical and assembly evidence together. Record intended parallel paths or exceptions with the reason, owner, board digest and supporting measurement. An ID that disappeared after a geometry edit may have moved or been replaced. Resolve by remeasurement. Hardware release requires the applicable independent gates.

```sh
node scripts/cec-mcp-host.mjs board run bulk_begin --json '{"board":"design/module.kicad_pcb","intent":"Baseline the power and signal routes"}'
node scripts/cec-mcp-host.mjs board run bulk_receive --json '{"session":"<session>","revision":"<revision>"}'
node scripts/cec-mcp-host.mjs board run bulk_trim_stub --json '{"session":"<session>","expected_revision":"<revision>","trim_id":"<queue id>","intent":"Remove one verified bare tip"}'
node scripts/cec-mcp-host.mjs board run bulk_trial --json '{"session":"<session>","expected_revision":"<current revision>","board":"work/proposal.kicad_pcb","intent":"Restore local return"}'
```

`bulk_trial` is for routing alternatives in the same design. Optional `target_ids` must be present on the baseline and gone on the proposal. It compares individual native and engineering witnesses, protects pad identity and geometry, board outline, stack and locked traces, and refuses incomplete required checks. Use ordinary private checkpoints during placement, partial reroutes or changes to the project family. Rejecting a trial does not remove prior work. Confirm `accepted` before using a new revision.

## Project inputs

This illustrative `pcb-review-profile.json` uses one operating mode and an example stack. Replace all names, budgets, loads, contacts and foils with the project's actual constraints. No example limit is a manufacturing or system rating.

```json
{
  "format": "cec.pcb-review.v1",
  "critical_nets": ["CLK"],
  "mask_web_review_mm": 0.20,
  "pad_plating_review_mm": 0.20,
  "route_limits": {
    "CLK": {"min_width_mm": 0.14, "max_width_mm": 0.16, "max_vias": 2,
            "max_total_length_mm": 40, "allowed_layers": ["F.Cu", "B.Cu"]}
  },
  "returns": {
    "references": {"F.Cu": ["In1.Cu"], "B.Cu": ["In2.Cu"]},
    "max_via_distance_mm": 1.5,
    "max_reference_gap_mm": 0.65,
    "net_pattern": "^CLK$"
  },
  "required_pour_connections": ["feed"],
  "thermal_modes": [
    {
      "id": "run",
      "grid_mm": 0.4,
      "rise_limit_K": 20,
      "max_drop_mV": {"VCC": 15},
      "max_copper_W": {"VCC": 0.03},
      "scenario": {
        "ambient": 25,
        "net_currents": {"VCC": 2, "GND": 2},
        "src_sink_override": {
          "VCC": {"refs_src": ["J1"], "refs_sink": ["J2"]},
          "GND": {"refs_src": ["J2"], "refs_sink": ["J1"]}
        },
        "component_power": {"U1": 0.12},
        "t_plating_um": 25
      }
    }
  ]
}
```

The same directory may contain `return-profile.json` with the standalone `returns` object. A CLI override takes precedence over the embedded object. The return check examines all matching signal runs and transitions, including unchanged ones. `max_reference_gap_mm` is the sum of uncovered centerline intervals per signal, layer and reference foil. It defaults to zero and includes launch antipads. Local stitching uses saved fill and actual plated lands. A projected gap is a review prompt, separate from field-solved impedance or transfer inductance. Exact-name `route_limits` sum all routed arms of that net. Use the timing tools for individual pad-to-pad flight time. `allow_curved_nets`, `bend_threshold_deg`, `drill_reserve_mm` and a `low_speed` Manhattan audit object are optional.

The saved-fill reader works directly from KiCad's integer outline and hole coordinates. It cancels exact reverse bridge paths only when they reconnect unambiguous closed rings with matching signed area. It preserves separate islands and explicit voids, including very small features. This avoids the native `Unfracture` call, which can crash or silently change the edges. A crossing, pinch, stale fill or ambiguous winding leaves the field unverified. In `pour_fill`, inspect `invalid_outline_count` and the first 64 `invalid_outlines` with zone UUID, outline index and a location when available. The other net and layer fields remain inspectable.

Use `pour-fill-profile.json` to express continuity that must exist **in the saved fill on one foil**. A routed detour through a via or trace can satisfy electrical connectivity while this check fails.

```json
{
  "format": "cec.pour-fill.v1",
  "connections": [
    {"id":"feed", "net":"VCC", "layer":"F.Cu",
     "source":{"uuid":"<source pad UUID>"}, "sink":{"uuid":"<load pad UUID>"},
     "min_neck_mm":0.5}
  ]
}
```

The optional neck screen erodes each filled component by half the requested width and checks for a surviving core reaching both endpoint lands or selected points. Pad entries and relief spokes can limit this conservative test. The direct probe reports gaps even where the fill takes a legitimate detour. Use `min_fill_fraction` only when it has a design basis. A profile pinned by `board_sha256` applies only to that exact checked board. Missing coverage remains unassessed and an empty declared contract cannot pass.

## Reading the reports

| Report | What to inspect |
| --- | --- |
| `repair-plan.json` and `.csv` | Grouped actions in repair order. Each `target_ids` array links to the full queue for that revision. |
| `repair-queue.json` and `.csv` | Priorities, sites, rules, UUIDs, locations and suggested actions. JSON retains evidence and comparison identities. |
| `bends.json`, `whole-board/bends.json`, `route-craft.json` | Changed routes, inherited junctions, acute departures, loops, wide contours, stubs and heading inventory. Keep intentional stitches and parallel feeds under review. |
| `drill-margin.json` | Supplier and engineering reference floors, reserves and via finish flags. Check the actual supplier and process separately. |
| `pad-plating.json` | Compare drilled holes, outer copper and same-face apertures. Review land edge interception even on filled and capped vias. Set `pad_plating_review_mm` to change the 0.20 mm review distance. |
| `assembly-layers.json` | Native mask openings and webs, cross-part silkscreen, overlapping stencil graphics and DNP paste. The [fabrication review](fabrication-margins.md) describes the `mask_web_review_mm` profile field and final film checks. |
| `pour-fill.json`, `return-paths.json` | Filled-component IDs, terminal checks, neck witnesses, projected voids and local references. |
| `thermal-modes.json` | One row per simultaneous operating mode with terminal proof, dropped loads, rise, loss, equivalent drop and the heat ledger. |
| `trial.json`, `baseline/`, `trial/` | Added, persisting and disappeared findings, both native reports, rejection reasons and any private checkpoint. |

Each pad and plating queue row keeps the footprint, pad, drill and aperture UUIDs. The repair plan groups similar via findings on one footprint face while preserving every target ID. An enclosed same-net filled and capped via with positive margin stays in the report. An uncovered small gap, a bore at the land edge and an unconfirmed via finish remain separate review conditions. Compare final drill, mask and stencil films before changing a footprint.

## Distinguishing local fillets from tuning shortcuts

For a covered backtrack or offset cap contact, `contact_geometry` measures exact collinear retrace separately from length projected onto the longer stroke. `centerlines_meet` distinguishes an actual intersection from offset strokes contacting only through their width. `cap_overlap_mm` is the sum of the two end radii less their nearest end-center spacing, clipped at zero. It cannot establish a minimum current-carrying width. Review all branch arms, via access, newly enclosed pockets and local saved fill before rerouting.

Inspect `fillet_contacts` in `route-craft.json` for the original offset angle, ordered UUIDs and overlap evidence. On explicitly curve-enabled nets the observer can reclassify an apparent acute cap contact across one arc of at most two widths. It requires an equal-width open chain of at most eight local items, exact endpoints, at most 1° per join and 90° accumulated turn. Every nonadjacent upper stroke intersection must fit inside the intervening lower copper. Competing same-net lands, vias, zone extents, branches, unresolved geometry and suspected shortcuts preserve the original finding. Heading, branch, overshoot and loop checks remain independent.

Whole-board `planar_loop` rows include `saved_fill`. Pockets in the union of traces and lands at least 0.001 mm² are checked against saved same-net fill on that foil. A disk enclosing every pocket vertex with the chord and grid guard can prove coverage by a single outline or separation from all fill. A partly intersected disk may produce a smaller `uncovered_interior` witness. Missing or stale fill is unresolved. Review every loop, including covered parallel feeds. This check does not add zone edges to the barrel graph. A scoped in-flight route check skips that graph and the pocket search.

The separate `copper_shortcut` check looks along open planar runs for non-neighboring traces or arcs with over 0.10 mm of nominal detour and positive lower stroke overlap. It stops at endpoint forks and uses verified copper at unique tips up to 1 µm apart. Ambiguous bounds yield `copper_shortcut_unverified`. Review both UUIDs at the reported foil and location. The area is for the strokes before drilling. The centerline span less nearest separation estimates the detour for inspection. Overlapping witnesses can involve the same detour. Never add them or deduct their lengths from timing.

Both findings block critical nets. Bus and series flight withhold delay, and ordered intent withholds length and skew on affected nets even when native continuity passes. A clear screen does not exclude shorter folds or bypasses through branches, pads, planes and barrels. Keep the native cycle and fill checks. Deliberate parallel current paths require separate engineering review.

## Automatic pour and current review

Run the saved-fill survey without a profile, or add a `cec.pour-fill.v1` profile with just the endpoints. The same survey runs in `bulk_receive`, `board_review`, `board_thermal` and the saved-fill portion of `fab_margins`. The latter workflows use their own checked board. Keep the SHA-256 with every comparison.

```sh
node scripts/cec-mcp-host.mjs board run pour_fill_audit --json '{"board":"design/module.kicad_pcb"}'
node scripts/cec-mcp-host.mjs board run pour_fill_audit --json '{"board":"design/module.kicad_pcb","profile":"design/pour-fill-profile.json","sheet_profile":"run/sheets.json"}'
```

Inspect `pour-fill.json` under `power_lanes.fields`. Each eligible net and foil is checked, even when the only declared role is Kelvin. Loaded nets and requested endpoint pairs get priority within the work limits.

* `pour_throat` gives the local width and both opposing boundary points. Candidate pairs come from boundary samples spaced at most 0.25 mm apart, including interior rings. The check projects onto the actual segments, verifies clearance to the rest of the boundary and requires wider copper on both sides. A local slit test distinguishes a separating cut from a neck with another path on the same foil. Uniform strips need no local contraction. The minimum reported here is the smallest **detected** separating width.
* `pour_lane_interruption` identifies a gap up to 0.60 mm between two local arms of the same connected fill. Nearby foreign objects must lie on opposite sides and include a via. Review each candidate UUID and position against the native clearance, authored cutouts and any intentional relief. The check cannot establish which object caused the gap or that a parallel feed was intended.
* Every declared path gets a `disk_path_width` estimate when its endpoints can be assessed. The tool erodes saved metal by half the trial diameter and looks for a common remaining component at both endpoints. A point must be covered. A real terminal requires positive metal overlap. The search narrows the interval to 0.001 mm in ordinary board dimensions. The interval describes numerical resolution, not fabrication tolerance. Endpoint clearance can limit this width. The explicit `min_neck_mm` requirement and continuity verdict remain independent.

This survey uses saved fills and their voids. It adds no trace, pad or barrel bridges and subtracts no additional holes absent from the fill geometry. The width search starts at 0.01 mm for local candidates. Components below 0.05 mm², work limits (32,000 boundary sites per component, 240,000 per board, 128 retained witnesses per field, 96 distinct endpoint estimates) and geometry errors appear in the report. Check `power_lanes.coverage`, field `issues` and per-path status even if ordinary fill decoding was complete.

The queue includes up to three examples per geometric rule, net and foil. It prioritizes interruptions and separating throats with at least 1.3× wider shoulders and a smaller side of at least the larger of 0.25 mm² and twice the squared width. Further candidates remain in `selected_sites`. The queue and plan mark these and the field observations below as `advisory_only`. They never grant or deny private trial acceptance, set a design limit, authorize copper edits or establish ampacity.

### Reading the signed sheet currents

For declared thermal modes, `thermal-modes.json` contains `mesh.runs[].sheet_observations` on usable grids. The solver observes signed links before hotspot ranking. The repair queue uses the finest usable run and records its pitch. If a subsequent refinement failed, its earlier result stays diagnostic. Thermal grid convergence cannot prove local current convergence. Check both grids, terminal attachment, lost links, return conductors and the board stack before drawing conclusions.

The nearest Cartesian cut across each throat, or beside an obstruction at a nearby land, samples all modeled sheet metal including traces and pads. Each contiguous arm must meet the same saved component within a 6 mm transverse search. These are local projections. The two arms need not share terminals. The report separates net current, sum of absolute currents, effective width, directional loss per mm and peak face density. A near-zero signed sum may hide substantial counterflow.

* `low_branch_utilization` needs at least three faces, at least two grid pitches and 10% of the observed width, at most 5% of the absolute current, and another arm carrying at least 5% of load.
* `sheet_current_concentration` needs at least 5% of load. A dominant arm carrying at least half of local absolute flow must reach twice the width-weighted section mean density, or a throat must have twice the mean loading of both neighboring sections at comparable through-current (within 20%).

No usable field means `unassessed`. A ranked hotspot list cannot reconstruct a quiet branch. Look for omitted cuts in each mode's `issues`. The limits are 72 cut locations per field and two million links per solve observation or export.

For a large drilled plane, a refused raster or a measurement at a specific voltage pickup, use the [layered electrothermal study](thermal-mesh.md). A failed compatible operating mode exposes `mesh_follow_up` with the checked board, design report and mode. Supply the plating assumption explicitly. This separate study retains all declared circuit limits and leaves the ordinary receipt and repair queue in force.

### Replaying a signed field

An optional `sheet_profile` on `pour_fill_audit` or `bulk_receive` uses `cec.pour-sheets.v1`. Supply the SHA-256 of the exact checked file, copper layer names in physical order and up to eight unique mode/net exports. Optional `native_board_sha256` additionally binds the KiCad serialization. For a cropped export specify `bounds_mm` as [xmin, ymin, xmax, ymax]. The tool withholds sections when a declared crop could truncate an arm.

```json
{
  "format": "cec.pour-sheets.v1",
  "board_sha256": "<checked file SHA-256>",
  "layers": ["F.Cu", "B.Cu"],
  "fields": [{
    "mode": "full-load", "net": "VCC", "file": "supply.npy",
    "sha256": "<array file SHA-256>", "pitch_mm": 0.08, "current_A": 4,
    "foil_mm": [0.035, 0.035], "scope": "Complete signed sheet links for VCC"
  }]
}
```

Each row of the float64 NumPy array contains the zero-based layer index, face x and y in mm, axis (1 for x, 0 for y), signed A in increasing board coordinates, mW, supported width in mm and unsigned A/mm². Include quiet links. Files are relative to the manifest. Identity, finite values, grid alignment, duplicate faces and consistency of density with current, width and thickness are checked. The importer cannot independently verify omitted links, boundary conditions or convergence. Review `power_lanes.fields_by_mode` with the producing solve and use the native solver when possible.

## Thermal validation

`board_thermal` looks for the board’s `pcb-intent.json`. When the project has no design file it accepts a profile containing `thermal_modes`. It refills independently and runs the same modes as `bulk_receive`. For a single saved-fill diagnostic, the standalone `--scenario` file contains only the inner scenario object.

```sh
node scripts/cec-mcp-host.mjs board run board_thermal --json '{"board":"design/module.kicad_pcb","profile":"design/pcb-review-profile.json"}'
.venv/bin/python scripts/cec_thermal2d.py --board design/module.kicad_pcb --scenario run.json
.venv/bin/python scripts/cec_thermal2d.py --self-test
```

Dashboard loads inferred from net names or the legacy project tables are labeled as assumptions. A numerically sound envelope stays in review because it may energize mutually exclusive paths. Declare simultaneous modes with the profile for a pass decision. Prefer explicit source and sink banks, exact pad UUIDs for shared footprint roles, and explicit return current. Automatic J_IN, J_OUT, TB and shunt roles undergo native connectivity checks. The solver cannot infer design intent, simultaneous load combinations or all return currents from a net name. Separate mutually exclusive modes. Keep quiescent copper as thermal mass and spreading material. A warm island can dissipate zero electrical power. Inspect local current density in A/mm², copper loss in W and the equivalent bank drop P/I. A bank equivalent does not bound the worst branch drop.

The model uses saved physical stack data when available. Explicit `stackup_oz` overrides foil weights. Optional `dielectric_mm` uses rows such as `["F.Cu","In1.Cu",0.20]` for every adjacent pair. Review any inferred spacing and plating. Use `linear: true` at mode level with `h_eff` or pass `--linear` for the standalone linear law. Nonlinear cooling uses natural convection and radiation. Supplying `--h-eff` to the overlay explicitly selects the linear law. Omit it to use the nonlinear law. The dashboard withholds a clean rollup on an unverified field, including older cached passes. `additional_h_W_m2K` is additive. The chassis conductance is total W/K per selected reference distributed by projected pad area. Installed contact conductance and package junction temperatures need independent evidence.

The terminal inventory and barrel connections use the lands that KiCad actually flashes. A plated wall still crosses the full distance between retained lands. Inspect `unflashed_layers` when a pad template spans additional foils. A missing raster contact records the terminal UUID, layer and first affected cell center. A rejected track-end contact records the drill and trace UUIDs and their geometry in nm. A same-net via in the way invalidates that contact proof. A retry in that case requires a separate connectivity proof through the whole terminal bank with the drill holes removed. Each retry builds a new grid without adding an electrical link. Foreign drills and unproved paths stay unresolved.

The electrical and thermal models measure supported widths at the shared faces of neighboring cells. Each copper contribution to lateral heat flow must cross the face on one net and foil. The base sheet uses the board thickness and FR4 conductivity. Where copper replaces FR4, the added conductance in W/K is the difference in material conductivities times foil thickness in metres times the covered fraction of the face. Thermal spreading includes passive copper and subtracts nominal drill and slot voids on the pierced layers. Invalid passive copper can therefore stop a whole-board heat calculation after the active terminals passed preflight. A local extraction can bypass a bad linear contour only when its entire bounds miss the extraction window.

Inspect `thermal_face_support` for narrowed and blocked faces, split-cell coordinates and unsampled net and foil pairs. A refined grid with a split cell or a completely unsampled sheet requires review. One temperature still represents a cell across the stack. Subcell paths, the dielectric around bores, barrel conduction and heat transfer between layers are approximations. The separate `cec_dcir` advisory uses clipped face widths, requires every terminal to be represented and checks physical connectivity before tying the terminal banks. Its via and pad nodes remain lumped. Use named loads, the native terminal check and mesh refinement for a board decision.

Barrel heat enters cells along the hole wall. A cell can have its center inside a bore while part of its boundary still conducts heat through the annulus. The thermal model uses the undrilled land to select candidate cells, then clips every shared face to the actual remaining metal after subtracting bores and slots. `drill_rim_cells` counts these off-center fragments. An empty cell supplies no foil conductance. Separated fragments and sheets without any sampled metal centers retain their refinement holds.

Inspect `mesh_review.runs` for the refusal and budget phase on each attempted grid. The `topology_refusal` entry preserves the physical evidence even when an earlier field remains available. A valid-looking rectangle clip that changes whether the center lies inside copper triggers an exact intersection. If that retry puts a center on the other side of an edge within four floating-point steps, the screen requires the exact same straight cut from the original boundary and independent material checks on both sides. The layer evidence records the count and up to eight locations in `verified_boundary_ties` and `boundary_tie_samples`. Other disagreements stop the screen.

The ordinary screen compares three grids with two halvings. It requires native bank parity, closed outline, positive load, balanced heat, completed temperature iteration, stable loss/drop within 5%, regional loss within 15% in 5 mm bins, rise within 1 K and consistent peak location or a common near-peak region. These thresholds screen numerical sensitivity. An unresolved subcell split, resource limit or missing evidence requires review. The separate resumable campaign compares two distinct pitches and retains its independent qualification requirements. Use the raw mesh and energy records to assess the design margin. The model remains a 2.5D sheet approximation.

For a temperature and power from the same grid, read `rise_K` and `energy` together in one usable `mesh.runs` entry. The mode checks limits against the largest observed rise at `worst_rise_pitch_mm`. Its summary energy comes from the retained field at `energy_pitch_mm`, which can be a different pitch. Only a complete, stable three-grid run supplies `converged_rise_K` from the finest grid. A coarse limit excursion still blocks the screen even if the final refinement failed. Such an excursion alone cannot establish the actual operating temperature.

## Elmer coupon

`elmer_coupon` accepts the ATX TB2 PCB and its matching floor-boss-fit JSON. It requires ElmerSolver on PATH. The same exporter can prepare a deck without solving by omitting `--solve`.

```sh
.venv/bin/python scripts/cec_elmer_coupon.py board.kicad_pcb floor-boss-fit.json new-run \
  --variant with-boss --plating-mm 0.025 --step 0.43 --time-step 5 --power-w 0.4 --solve
```

For the repeatable study use `elmer_coupon` with `variant` set to `compare`. This runs both variants at 0.85 and 0.43 mm with 10 s steps, then repeats the fine boss case at 5 s. Omit the single-case grid and timestep options. The result includes both peak rises, their difference, the mesh and timestep changes, the actual heat residuals and `sensitivity_within_limits`. At 300 s each mesh change must be under 0.25 K and the timing change under 0.01 K. These are numerical screening limits for this coupon. An unchanged result at 300 s says little about the early transient.

```sh
node scripts/cec-mcp-host.mjs board run elmer_coupon --json '{"board":"board.kicad_pcb","contact_plan":"floor-boss-fit.json","variant":"compare","plating_mm":0.025,"power_W":0.4}'
.venv/bin/python scripts/cec_elmer_coupon.py board.kicad_pcb floor-boss-fit.json study \
  --variant compare --plating-mm 0.025 --solve
.venv/bin/python scripts/cec_elmer_coupon.py board.kicad_pcb floor-boss-fit.json study \
  --variant compare --plating-mm 0.025 --verify-existing
```

Use a fresh directory for a new solve. The final command rereads an existing study without changing it. It checks the input identity, schedule and field hashes and integrates the terminal reaction again. For single cases, compare both contact variants, at least two mesh steps and a smaller timestep. Inspect `mesh-report.json`, `result.json` and `elmer.log`. The fixed tray and cut faces define zero **rise**. The exporter reads all foils, drills and the saved stack and assembles common six-node prisms. The exporter and reader reject missing foils or area errors of 1% or more on any foil, the total drill area or the total barrel area. The endpoint check independently integrates the emitted source and reactions at the clamps. A residual can include stored energy before equilibrium. The input loss, plating, contact stack and material values are assumptions. The current exporter is specific to this contact plan and window. It cannot predict an absolute enclosure temperature.

The exporter aligns mesh vertices across all layers on a shared 0.25 µm coordinate grid. Rechecking a study also reconstructs planar material from the actual prism coordinates and body IDs. It compares the native and meshed copper on every foil, the barrel walls at each dielectric interval, the bore openings and the heated lands. `spatial_geometry` reports missed and excess area separately. The spatial screen requires one-to-one matching of connected islands and a combined missing and excess area below 1% of that material. This is a numerical screening criterion. A mesh can conserve total area while moving a narrow feature or closing a slot.

Use `local_screen_complete` for the combined result. `sensitivity_within_limits` covers only endpoint mesh and timestep changes. Missing native geometry or a failed spatial screen keeps the study under review. The reader checks every reported time and peak against the saved fields. In this heated coupon a negative local rise is numerical undershoot. The endpoint report records its size. A successful study applies only to the matching board, contact plan, imposed power and boundary conditions.

## Regression checks

The board toolkit CI job includes the coupled native examples, route rules, return checks, thermal controls and the standalone solver self-test. Run the focused checks with `.venv/bin/python -m pytest -q tests/test_pcb_intent.py tests/test_pcb_review_repairs.py tests/test_pcb_review_examples.py tests/test_thermal_saved_pours.py`. Use a compatible KiCad installation and the Python dependencies in the workflow. External Elmer and physical coupon runs require their separately supplied native inputs.
