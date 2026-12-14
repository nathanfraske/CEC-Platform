# Byte timing, copper and electrical sensitivity

Use `board_bus_physics` before tuning a memory byte and after any change to its launches, planes or nearby routes. It reads one saved KiCad board and one profile. It writes a digest-bound engineering report with `release_authority=false`. It never edits a board.

For a hash-bound Virtex-7 DDR3 study, use [slew sensitivity from effective IBIS exports](ddr3-slew.md) alongside the ideal-edge sweep. Compare loaded voltages, drive fits and receiver history before using a routing change to address a timing issue.

## Run a complete example

Use the [toolkit environment](pcb-agent-toolkit.md#set-up-a-checkout) with native KiCad bindings, NumPy, SciPy and Shapely. The [example generator](examples/bus-physics/make_board.py) creates a new directory, a 13-leg synthetic byte with ground fill, and a matching PCB intent. Values in the example are illustrative.

```sh
export PYTHONPATH="$PWD/src:$PWD/scripts"
python docs/examples/bus-physics/make_board.py /tmp/byte-demo
python -m cec_toolkit.bus_physics \
  --board /tmp/byte-demo/byte.kicad_pcb \
  --profile /tmp/byte-demo/pcb-intent.json \
  --output /tmp/byte-demo/bus-report.json
node scripts/cec-mcp-host.mjs board describe board_bus_physics
python -m pytest -q tests/test_bus_physics.py
```

The direct command checks existing saved fills. For a design workflow, place the same `bus_physics` object inside [pcb-intent.json](pcb-intent.md). `board_intent` and `bulk_receive` check their private revision, include the electrical results in `design-intent.json` and feed findings to the normal repair queue. The fixture deliberately covers just one switching pattern. Look for `bus_model_missing` even when both example field cases converge. Direct runs require a new output file. Read `issues`, `coverage` and each case status before using numbers from the report.

## Profile contract

A direct profile has `format` equal to `cec.bus-physics.v1` and an engineering `basis`. Include device, speed grade, rate, population, stack, supplier tolerances, environment and evidence identifiers in the basis. The exact input JSON is hashed. An optional `board_sha256` pins one saved board. A refill can change that digest. For a design profile that follows candidate revisions, bind the pads, native primitive IDs and per-case evidence instead of pinning the original digest.

| Setting | Meaning |
| --- | --- |
| `legs` | Keyed by native net name. Each value has `source`, `sink` in REF.PAD notation, `target_ohm`, `package_ps` and `uncertainty_ps`. Optional `source_layer` and `sink_layer` choose endpoint foils. The package term covers controller die to controller pad exactly once. |
| `clocks` | Clock ID to ordered [P, N] leg names. |
| `lanes` | Each unique `id` has `dqs` [P,N], eight `dq` names, one `dm`, a `limit_ps` and a `socket_allowance_ps`. Every leg has one role. Split x16 devices into two bytes. Other lane structures need their own model. |
| `pair_limit_ps`, `ck_window_ps` | Pair skew limit and [minimum, maximum] CK minus DQS at the device. Set from the controller and installed memory specification. |
| `ranks` | Optional map from rank ID to device-byte records. Each gives `device`, `lane`, `clock` and `flight_ps` keyed by actual leg. Include the connector and module segment up to the specified device observation plane once. Account for fly-by order. An absent rank map or delay remains unresolved. |
| `sections` | Rows with `layer`, `ohm` and `ps_per_mm`. Use one coherent stack corner per run. Native foil order must agree with the saved stack or the complete `layer_depth_mm` and `barrel_ps_per_mm` override. |
| `layout` | Ground net, reference candidates and physical budgets shown below. |
| `transients`, `patches` | Named cases. The exact compact input for each family is in the generator. Empty families are reported. Limit a run to 64 switching cases, 12 field patches, 16 ranks and 256 legs. |

Delays are nonnegative scalars or sorted [early, nominal, late] lists in ps. Each leg adds its package flight and symmetric uncertainty to native propagation. Input uncertainties must cover separate error sources. A shared material corner belongs in a separate stack replay. The pair arrival is the arithmetic mean of the two legs at each corner. Independent difference extrema subtract late from early, then early from late. Socket CK comparisons enumerate possible clocks without choosing a rank. If the socket interval is [a,b] and the target [L,H], the admissible added CK minus DQS interval is [L−a,H−b]. A reversed interval means no constant addition works. At a mapped device, explicit module flights replace the socket-only allowance.

For AMD 7-series DDR3, [UG586 trace lengths](https://docs.amd.com/r/en-US/ug586_7Series_MIS/Trace-Lengths?tocId=Rcd7jGSqLsjP20bZnIPa7A) specifies a device calibration range of 0 to 1600 ps. Its recommendations depend on module type. Select the data limit for the actual FPGA, memory bin and operating rate. Use [AMD's routing guidance](https://docs.amd.com/r/en-US/ug586_7Series_MIS/General-Memory-Routing-Guidelines) to review foil changes outside breakout, spacing from reference edges and local ground transfers. These limits do not apply universally to other interfaces.

## Copper and launch checks

* The native flight engine checks pad identity, connectivity, cycles and unintended shortcuts before measuring. Additional loads, DNP endpoints and unused branch primitives hold that leg. Ordered geometry must reproduce native flight within 0.03 ps. Off-centre partial primitives with an unresolved residual withhold the spatial calculation. The base table can still show independently measured flight.
* `layout.references` maps each routed foil to candidate foils on `layout.ground`. Declare physical nearby faces. The tool removes drill openings and clips to the board domain. It tests each stroke outside `breakout_mm` at each end, then the wider envelope from `reference_edge_mm`, `registration_mm` and `edge_growth_mm`. Inspect the reported primitive when the envelope fails. A flagged primitive length counts the full reviewed interval, even for a single local violation. Isolated metal can support a projection. Verify actual closure with [return loops](pcb-return-loops.md).
* Each signal transition reports its two unused barrel lengths in travel order and the nearest candidate ground via with flashed, extended metal on relevant faces. `max_stitch_mm` is a proximity budget. Neither proximity nor a net label establishes a low-impedance return.
* `review_gap_mm` triggers inspection of round-ended straight and curved strokes. Twice the assumed outward edge change can close the gap. The two-arc chord approximation allows 0.1 µm error against the through-three-point centerlines. Film generation and fabrication can introduce additional error. Common same-layer registration does not change a same-foil gap. Buried endcaps covered by another local stroke are excluded. Existing native shortcut checks remain in force. Unless `survey_other_pairs` is false, named P/N pairs outside the profiled byte are also scanned. Their path detour is unknown. Use actual artwork and [fabrication margins](fabrication-margins.md) for pads, zones, drills, etch and supplier limits.
* A track skipped by a same-pad or same-via access edge earns an exception only if an outer envelope of the **entire swept stroke**, including both caps, lies in the union of guaranteed flashed metal on the actual endpoints and traversed vias on that foil. The report lists `contained_access_strokes`. If that proof fails, a second check attempts a single full physical path through every primitive and flashed transfer. It requires exactly two verified tips and refuses branches and ambiguous contacts. Where this succeeds, `access_sensitivity` retains both the original and full-centerline times. Their range widens the independent flight bounds. The exposed strokes remain in the repair queue and withhold a corrected byte result. If the second proof also fails, `unverified_extra_metal` withholds the leg. The process scan still checks these nets. Inspect the listed UUIDs before deciding a reroute is warranted.

## Coupled switching study

Use one named case per edge pattern, read or write direction, drive corner, skew and reference waveform. The supplied example exercises the strobe and one data bit simultaneously. For each case specify the following.

* `direction` selects write or read. Read swaps the drive and receiver ports. Supply the corresponding device parameters and actual launch timing for that direction. `ports` maps each participating net to single-ended `z_ohm`, Thevenin `source_ohm`, `odt_ohm`, bias `odt_v`, receiver `load_pf`, `edge` (+1, −1, or 0 for steady `quiet_v`) and `launch_ps`. Independent launch offsets can encode jitter and correlated or opposite switching. Explicit `pairs` must include both strobe or clock legs in P,N order.
* Use `rise_ps` for a Gaussian 0–1 V transition with the given 10–90% time. Alternatively supply a measured or simulated `waveform` of [relative ps, open-circuit V] points and its own `basis`. Do not reuse a loaded receiver waveform as the source. This is a linear source reduction. Generate actual FPGA configuration data using [Vivado write_ibis](https://docs.amd.com/r/2023.1-English/ug835-vivado-tcl-commands/write_ibis) and use an IBIS-capable simulator for nonlinear clamps, package return and load-dependent drive.
* `vref` is [absolute ps, V] over time. Interpolation holds the end samples outside the supplied range. The control threshold is `nominal_vref_v`. Data and mask decisions use V minus VREF(t). The differential decision uses P minus N. Per-leg diagnostics use a fixed midpoint. Inspect slew, peak changes relative to control and common-mode change. Missing, clipped, plateau and repeated decisions withhold the case.
* `banks` selects groups of two to twelve parallel straight native `uids` on one foil. Within each shared projected interval, `section` defines copper thickness and [thickness mm, relative permittivity] arrays outward from the trace, as in [HF channel](hf-channel.md). The solver replaces the local uncoupled line with a simultaneous Maxwell C and external L block. Reversed travel swaps physical capacitive endpoints and the sign of mutual inductance. The same leg can traverse a bank several times. Overlapping intervals are rejected. `edge_change_mm` perturbs each selected edge, positive outward. Outside selected intervals the line uses native time and the port impedance.
* Traversed barrels require a `launch` entry. `extra_nh` is the excess series L over the active barrel line and `pad_pf` the total excess shunt C across both ends. Each unused depth gets its own open stub using `stub_ps_per_mm` and `stub_ohm`. Optional `mutual_nh` entries [via UUID, via UUID, signed nH] use controller-to-socket current directions. The excess inductance block must be positive definite. Use a separate characterized model for different launches.
* The trapezoidal solver starts at DC equilibrium. It halves `dt_ps`, maximum line `cell_ps` and cross-section `field_step_mm` together. Both crossing and shift changes must be within `tolerance_ps`. Peak and common-mode changes must settle within `tolerance_v`. The limits are 3500 branches and 16000 time intervals per mesh. Check a longer duration for late echoes. Repeat with denser inputs and larger field windows before interpreting a close result.

The control has the same terminations, ordered nominal flight, driver and loads, ideal uncoupled lines, and fixed reference. A signed case adds the change of data minus strobe once. The conservative guard deducts both absolute changes and two mesh differences. Keep alternative line models separate. The report withholds a byte-wide sensitivity if any declared case for that byte failed, an edge is missing, folds are unresolved or the guarded pair reserve is negative. An unavailable upstream fold checker is explicitly unresolved. The `coverage.byte_edges` inventory asks for both data directions, both data polarities and write mask transitions. Coverage of these four combinations does not exhaust patterns, driver modes or all interacting intervals. There is no training or eye certification.

## Three-dimensional patch

Declare consecutive `layers`, one `epsilon_r` per gap, `bounds_mm` [xmin,ymin,xmax,ymax], `step_mm`, `frequencies_hz`, relative and transfer tolerances. The local solver cuts saved foils, tracks, pads and flashed vias to the window and subtracts actual drills. Each isolated in-window component receives its own port, including two pieces bearing the same name. Through walls connect only verified flashed lands. A turn outside the cut is outside this model. Local slices can isolate adjacent fingers of a folded trace. Unknown barrel construction, lost electrodes and ambiguous contacts hold the result.

`anchors` binds `signal`, `ground` and any external ports by net, layer and a point on copper. The finite-volume grid has insulating outer faces, sheet conductors at foil center depths, a one-cell plated wall and air bores. It solves the dielectric Laplace equation for unit electrode excitations. The charge response gives the Maxwell matrix in pF. Checks include residuals, reciprocity, positive energy and charge balance. The maximum mesh has 40,000 nodes and 40 electrodes.

The AC network uses jωC with signal and ground held at 1 V and 0 V. Unconnected conductors float with zero external current. Optional `mounted` branches connect named anchors through effective series `esr_ohm`, `mounted_nh` and `cap_pf`. These are external impedances as seen at the anchor, including mounting and access. Supply the measurement or extraction basis. The report compares complex transfer and drive admittance with and without the network. Complex numbers are [real, imaginary]. Halving the step must meet `relative_tolerance` for matrix and input-admittance changes and `transfer_tolerance` for absolute transfer components.

This is local electrostatics. Plane spreading inductance, resonant cavities, copper thickness, dielectric loss, full-wave radiation, package and cable closure remain external. Repeat different window sizes and stack assumptions. Never add a patch capacitance to a line already containing the same field energy.

## Review and evidence

Read the [coverage sweep](pcb-check-coverage.md) before treating a clean subset as a board result. A transit-time comparison, a stable field sensitivity and a loaded measurement answer different questions. Retain the board and profile digests, native tool version, model basis, full reports, failed runs and first-article comparisons together.
