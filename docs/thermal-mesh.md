# High-current electrothermal study

Use `board_thermal_mesh` to study a declared closed DC path through saved, drilled copper and to estimate steady board temperature. It is a diagnostic. Keep native DRC, independent refill, [pour checks](pcb-review.md), isolation cuts, ordinary thermal receiving and device qualification in force. A completed run may exceed limits. Every result has `release_authority=false`.

For two PCBs joined by removable contacts, use the separate
[joint coupling API](thermal-joints.md) with a reviewed mating register
and both compiled current ledgers. The `board_thermal_joints` command
tests all 16 pairs of grid origins per pitch. It follows the separate
frozen-flux windows with [passive sharing and fully coupled metal
refinement](thermal-feedback.md) on both boards.

Check `fields[net].lateral_copper` on each full board solve, including
the paired shifts. A thin diagonal may conduct electrically while none
of the horizontal or vertical thermal strips span two cell centers.
Grid origins can then agree for the same wrong reason. On each connected
sheet whose Joule centroids occupy multiple thermal hosts, the audit
counts deposition at hosts without **any** in-plane copper face on that
layer. It also labels the connected components of that foil's retained
copper links. A stepped trace can break between two internally connected
groups. Even a straight trace on a cell boundary can split into parallel
rows without transverse links. `outside_largest_W` sums the loss outside
each sheet's most heavily loaded group. It can overlap `unresolved_W`.
Never add these two numbers or interpret either as a temperature error.
Over 10⁻¹² W per net on either test puts grid sensitivity under review.
The report lists example locations in board coordinates. Those watts
remain in the thermal solve and can spread through the substrate. This
witness identifies absent direct links. A surviving link could still
belong to nearby copper in a mixed cell or underestimate a trace width.
Use a finer or conforming model to resolve the affected region.

## Heat accounting in related tools

The separate `cec_thermal_scenarios` joint screen uses assumed contact
statistics. Its Monte Carlo pass fraction counts both rise and absolute
temperature at the specified ambient distribution. It is a simulated
fraction without a population confidence bound. Contact spread can move
current away from a hot joint. The CV search scans by 0.05 by default,
then refines the first observed crossing bracket. Partial-seat thresholds
use 128 logarithmic intervals and follow the same ambient and contact
specification as the sweep. A blank threshold means no sampled crossing.
Narrower excursions, common resistance shifts and overloaded neighbours
need separate checks. The adiabatic pulse estimate integrates linear
resistivity between the specified starting temperature and solidus using
the same 20 °C reference at both ends. It cannot establish protection
clearing, arc energy, or fault safety.

The sheet solver uses the same signed surface law in its nonlinear
iteration and energy ledger. Natural convection scales with
`(T − Ta) |T − Ta|^0.25` and radiation uses absolute temperatures.
A cold fixture can draw heat from ambient air. This symmetric extension
uses the same convection coefficient in both directions. Orientation,
condensation and radiative surroundings other than ambient need separate
evidence. The cable fin helper also allows exchange when the base is
at ambient and the far end is hotter or colder. The layered studies
use their declared combined coefficient independently of these helpers.

For the buck source estimator, use `efficiency_U3` with
`efficiency_basis_U3 = "total_input"` for a loaded output-to-total-input
power ratio that includes quiescent draw. Supply matching `vout_U3_V`
and `i_load_U3_A` at that operating point. The default `"excluding_iq"`
keeps the existing conversion estimate plus typical quiescent loss.
Use the actual component reference in each key. Reconcile input pins,
inductor, copper, shunts and other losses inside the measurement boundary
before assigning watts to individual parts. A measured total alone
cannot locate those losses on the board.

## Run a study

1. Run `board_intent`, `board_thermal` or `bulk_receive` on the project. Keep the exact checked PCB and its compiled `design-intent.json` together. Recompile after any change. A failed supported mode lists these inputs in `thermal.mesh_follow_up`.
2. Use a KiCad Python environment with the normal board tooling and the optional `thermal-mesh` dependencies. The project extras record the tested dependency versions. Check the [Triangle distribution terms](https://www.cs.cmu.edu/~quake/triangle.html) before distributing a solver environment. The repository does not bundle a mesher.
3. Create a request in the workspace. Specify a mode ID, nominal plating in µm, and optionally voltage taps on **loaded copper**. Replace the example names with actual selectors. Run from the toolkit root.

```sh
python -m pip install -e '.[board-tools,thermal-mesh]'
python scripts/cec_board.py doctor
OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 python scripts/cec_board.py \
  --workspace /path/to/study run board_thermal_mesh --request /path/to/study/request.json
```

```json
{
  "board": "checked/board.kicad_pcb",
  "design_report": "checked/design-intent.json",
  "mode": "full_load",
  "plating_um": 18,
  "grids_mm": [0.8, 0.56, 0.4, 0.32],
  "contact_model": "area",
  "tap_pads": ["R1.1", "R2.1"]
}
```

One pitch gives a sensitivity run. Three to five decreasing pitches evaluate every adjacent change. The default is 0.80, 0.56 and 0.40 mm. Add another grid when close to a limit or if a feature may move between cells. The target pitch is in mm and the actual spacing is fitted to the board bounds. Each pitch must be 0.1–2 mm, with a refinement ratio of at least 1.1. Allow several minutes and multiple GiB for a dense multilayer board. Run one such job at a time on a shared host. A refused solve, interrupted worker or missing final receipt carries no completed-study claim.

A supported mode has an explicit linear heat-transfer coefficient `h_eff`, ambient temperature, positive currents and exact compiled pad banks with branch currents. Each connection belongs to a circuit with both supply and return. The stack comes from the board or an explicit validated specification. Each series device's heat must be present exactly once. Chassis conductances, nonlinear cooling and additional contact losses are unsupported here. Remove no loads or constraints just to make a mode run.

The report retains the original `source_mode`. The top-level `plating_um`, `combined_h`, `top_fraction` and `contact_model` describe the actual study. The plating input explicitly overrides any source-mode nominal. Use the documented manufacturing basis. For example, [JLCPCB capabilities](https://jlcpcb.com/capabilities/pcb-capabilities) list average hole plating. An average cannot guarantee each hole. Recheck supplier minimum and measured cross-sections, etch and actual foil thickness.

## Read the evidence

Each worker creates a fresh directory. `thermal-mesh.json` records the input hashes, native geometry epoch, library versions, active and inactive components, selected pads, stack, iteration histories, electrical fields, limits and reasons for any refusal. Recompute the board and report hashes before combining runs. The worker verifies them at entry and between solves.

* Read `summary.status`, `limit_findings`, `unassessed_limits` and `grid_errors` together. A limit failure on **any** completed grid persists. The default sensitivity screen checks for ≤1 K peak shift in temperature, position and layer consistency, ≤5% changes in net loss, terminal support span and loop drop, and ≤15% redistribution by the L1 difference of 5 mm regional copper powers. The screen is not an uncertainty bound. A nonmonotonic fourth grid can reverse an apparent pass. See [NASA's spatial convergence tutorial](https://www.grc.nasa.gov/www/wind/valid/tutorial/spatconv.html).
* Read `runs[].energy`, each net's `terminal_W`, `energy_error_W`, `kcl_residual_A` and the circuit `loop_power`. The terminal work must agree with all sheet and barrel losses. Branch current times branch drop summed over the circuits must reproduce copper and series power. A shared series element contributes heat once.
* A circuit drop adds the signed differences of current-weighted bank means on each supply and return leg plus the declared series drops. Each net has an arbitrary potential zero. Never subtract raw potentials from different nets. The circuit budget constrains path loss. It does not predict a converter's regulated load voltage.
* Up to 32 unique `REF.PAD` taps may sample single-face lands on solved, active components. A missing, split, disconnected or ambiguous land blocks the measurement. `fields[net].open_circuit_taps[name].tap_minus_bank_mV` lists signed differences in `bank_potentials` order. For differential remote sense, subtract the negative tap's offset from its load return bank from the positive tap's offset from its load feed bank. Compare `summary.changes[].tap_offset_changes_mV` against the circuit's own precision needs. Separately verify sense routing, loaded dividers, bias, input offset, loop dynamics and package drop. A zero-current probe adds no electrical connection and proves no Kelvin isolation.
* The 1 mm highest-loss bin sums element watts by centroid. The top barrel entries use signed current from the first layer toward the second. A support span covers the nodes involved in pad integration and may exceed the difference of pad means. No point current density, fusing limit or ampacity is qualified.
* `fields-N.npz` contains `rise_K`, `applied_W` (watts per cell), `layers`, `spacing_mm`, `origin_mm` and board SHA-256. Arrays use layer, row, column order. Cell centres are origin plus (column + 0.5, row + 0.5) times XY spacing. NaN denotes no separate temperature unknown, including voids and agglomerated cells. Check `thermal_cut_cells` and the saved board geometry before interpreting a gap. Verify each file's SHA-256 in `runs[N].maps`. Add ambient once to convert rise to model temperature.

## Check a hot spot against grid placement

Every `board_thermal_mesh` pitch automatically runs a local thermal check. Read the original board maximum in `rise_K` and `summary.worst_rise_K`. Use `phase_review.raw_peak_cell` to locate the entire footprint. Its `foil_fraction` includes passive metal and its loaded sheets list active metal on the peak layer. A cell can contain a narrow hot trace even when its centre lies in clearance. A plotted centre is a coordinate for the cell average.

1. The solver freezes the last coupled electrical losses. It rebuilds the drilled foils, strips, through-plane links and barrel rims from saved geometry around the board peak. The square interior extends at least 5 mm or five cells each way. Two outer rings hold board temperatures. This bounds cost and tests the dominant hot spot only.
2. It replays the original lattice, then shifts X, Y and both by half a cell at the same pitch. Integer scan indices stay in the board coordinate system to preserve rays on polygon boundaries. Only the guard uses bilinear interpolation with weights renormalized over occupied samples. Each trial places element watts at physical centroids, splits barrel heat between newly sampled end rings and integrates clipped package lands by area. A void cannot receive power.
3. The zero shift must reproduce the interior material mask, deposited watts (L1 difference ≤10⁻⁸ W) and temperatures (maximum difference ≤0.05 K). Each trial checks the residual and reconciles internal input, heat to both faces and signed net export to its guard. Unsupported guard data, a clipped interior barrel, a board edge, a window over 120,000 cells or a failed replay leaves the phase check unassessed. Keep the raw run and any completed trials.
4. Inspect `phase_review.cases[].mixed_wall_cells`. This counts pairs of another net's sheet heating and a barrel interval in shared peak-layer cells. The eight largest by absolute shared barrel flow include the drill UUID and physical XY. Positive wall watts flow away from that layer. A cell's sheet watts may appear against several intervals. **Do not sum the witness rows or infer electrical contact.** The temperature discretization can couple separate pieces of copper too strongly. The DC mesh still requires real copper connectivity.

The original adjacent-grid tests remain visible in `raw_grid_sensitivity_passed`. The combined `grid_sensitivity_passed` requires all pitch and phase checks. The spread across the four offset peaks and the raw peak must stay within 1 K at each pitch. Each corresponding offset must also change by at most 1 K between adjacent pitches. See `changes[].phase_changes`. A change of peak layer or movement over the greater of 1 mm and twice the largest cell spacing also requires review. `worst_local_phase_rise_K` is separate. A shifted peak over the rise limit adds a finding even if the original passes. No average, smoothing or extrapolation replaces the raw maxima.

These trials test sensitivity to grid alignment at fixed losses. They omit renewed electrical feedback and movement of distant peaks. They cannot bound the true temperature. For a failed check, refine the entire coupled model, compare several window sizes, and independently fit the hot copper edges, dielectric clearances, wall metal and holes. Transfer loads using common element intersections when testing centroid bias. Confirm sheet losses, wall fluxes and raw peak position before interpreting a convergence rate. A reversal with refinement precludes a simple monotonic extrapolation. See [NASA on spatial convergence](https://www.grc.nasa.gov/www/wind/valid/tutorial/spatconv.html), [embedded interfaces with discontinuous conductivities](https://www.sciencedirect.com/science/article/pii/S0021999110006819) and [conservative transfer by mesh intersection](https://www.sciencedirect.com/science/article/pii/S0045782509001315).

### Inspect the refined peak

The final requested board pitch automatically triggers a second check, even in a single-pitch run. Find it in the last run's `local_refinement`. The solver rebuilds the drilled thermal geometry at half, one-third and one-quarter of the fitted board spacing. At each spacing it solves the same four grid offsets with 32 integration rays per axis. The free interior extends about 3 mm on each side of the hot cell, reduced on large stacks or fine grids to fit 150,000 layer cells. A four-cell perimeter uses bilinear samples of the enclosing field, with weights normalized over finite values only.

Each linear electrical triangle has constant loss density. The solver transfers the final coupled iteration's watts in proportion to the area of each triangle inside each thermal cell. It includes clipped triangles whose centre falls outside the window. A split cell gives heat to the corresponding connected fragment. The solver checks the area and watts transferred, reprojects component lands, and distributes barrel loss over the two rim contacts. The finest aligned trial includes a paired `centroid_control` run using the original point deposition on the same thermal mesh. Its signed change is centroid minus overlap peak in K.

At every pitch, empty sampled cells are checked against the drilled substrate. A remaining corner between rays contributes its clipped area, including actual foil coverage on each layer. It must share a positive-length face with a supported neighboring volume. A point contact or a detached fragment cannot transfer heat. `thermal_cut_cells.recovered_columns`, `recovered_area_mm2` and `recovered_examples_mm` record the corrections separately. These thermal corrections never create an electrical link.

* Check all 12 cases, their energy residuals, peak locations, `spread_K` and corresponding `changes_K`. A phase spread, adjacent refinement change, transfer-rule change or difference between the finest offset peaks and the raw board peak above 1 K requires review. Layer and position changes use the same guards as the board phase checks.
* `summary.worst_refined_rise_K` preserves the highest measured overlap peak. Any rise-limit violation persists if a later trial fails. Missing trials or unverified geometry leave `local_refinement_complete` false and block the combined sensitivity screen. A complete run may still fail `local_sensitivity_passed`.
* The electrical losses and outer temperatures stay fixed. These cases isolate thermal resolution and source transfer near one peak. They cannot establish whole-board convergence, resolve a distant competing peak or predict junction temperature. A single pitch always requires further board grids.

## What is solved

**Geometry and continuity.** The worker reads the saved board without modifying or refilling it. It binds scoped native pad UUIDs through KiCad's connectivity inventory and independently reconstructs connected components on drilled, flashed copper. A net name never joins islands. All active pads must meet positive-area material on one connected component in both models. Floating islands stay out of the electrical solve and still conduct heat.

Saved zone contours go through the shared integer bridge decoder. No native Unfracture call, polygon healing or invented fill is used. Material includes tracks, arcs, flashed pads and vias and validated zone fills, including holes. Native item chords use an inner approximation, with a recorded lower bound for unsupported arc polygons. Circular via drill cuts use circumscribed 32-gons. Native pad bores include slots. All bores cut affected sheets, even NPTH and unflashed layers. A current-carrying port needs a fully supported plated ring. Ambiguous drill contacts, incomplete stack definitions, blind or buried spans in the thermal model and multiple terminal faces are refused. Copper graphics, solder, components' internal metal and deposited via fill are outside the conductor model. Check plotted metal and any unusual padstacks separately.

Before merging or drilling, the worker independently compares each decoded polygon with KiCad's saved integer edges. It cancels only opposing walks along the same bridge. A changed directed boundary, changed integer area or more than 10⁻⁷ mm² of floating area discrepancy stops the solve. `saved_fill` reports all outlines and holes across the loaded and passive zones. The per-layer `decoded_holes` count identifies holes encoded with bridges. These are saved fill contours, separate from the drill inventory. The check establishes fidelity to the saved data. A stale or incorrectly authored pour still requires an independent refill and layout review.

**Electrical model.** Linear finite elements solve the sheet equation with local conductance per square `t / ρ(T)`. The copper law is `ρ = 1.72e−8 × [1 + 0.00393 (T°C − 20)] Ω m`. [Constrained triangulation](https://www.cs.cmu.edu/~quake/triangle.poly.html) preserves the rings, targets smaller elements on compact nets and verifies positive orientation, edge counts and total area. The size target is not a guaranteed edge bound or an a posteriori error estimate. Unrepresentably thin internal voids with area/perimeter below 0.1 nm may be widened by 10 nm only inside a verified subtraction of at most 0.001% of the component. Check `conditioned_voids`. Elements below 10⁻⁹ mm² are retained and their aggregate watts are checked.

Terminals integrate the linear basis over actual pad intersections. Prescribed currents divide by wetted copper area within a bank, or by pad count with `equal_pad`. Neither assumes a measured solder or die distribution. Compare both assumptions. Shared equipotential rings couple axial resistors between flashed foil centres. Each interval uses `R = ρ length / (perimeter × wall)` at nominal drill size, with wall temperature approximated by its endpoints. A single unloaded ring on a floating spur has zero net branch current. Its voltage is sampled along the modeled barrel without splitting the resistor. For a round bore, a specified inner or outer diameter instead of the mean shifts the annular area by ±wall/diameter relative to this approximation. That is ±9% at 18 µm and 0.20 mm. Check the fabrication definition first. [TI AN-2020](https://www.ti.com/lit/an/snva419c/snva419c.pdf) discusses separate plane, via and dielectric thermal paths.

**Heat and feedback.** A finite-volume unknown represents each active XY cell at each foil level. In-plane copper links require continuous projected metal over a centre-to-centre strip, integrated with 16 scan lines per axis. Gaps block copper strips while laminate may still conduct. Through-plane links use sampled material fraction and series dielectric and half-foil resistance. Thermal walls sample the rim and connect flashed levels. Conductivities are fixed at 385 and 0.3 W/(m·K) for copper and laminate. The maximum integrated area error is 2% per nonempty foil. Subcell temperature variations, sharing between disconnected features in one temperature cell, anisotropic laminate and local spreading in pads remain uncertainties.

**Drill edges.** A sliver of material can miss all four lateral strips and still receive barrel heat. With only face cooling it can reach an extreme temperature while passing energy balance. Before solving, the toolkit clips each isolated column to the board minus its actual bores. Each positive-area piece joins the supported neighbour with the longest shared boundary of positive length. The host must contain one connected substrate piece. Diagonal contacts and jumps across a drill cannot supply that face. Missing support, ambiguous point loads, more than 20,000 isolated columns or a remaining disconnected substrate stop the solve. See the [numerical background on merging small cut cells](https://www.sciencedirect.com/science/article/pii/S0168927415000896).

This thermal approximation gives each fragment its host temperature. It preserves the sampled cooling area and through-plane conductance, partitioned by geometric fragment area. Point loads and barrel samples follow their individual fragments. Applied lands use intersection area. `thermal_cut_cells` gives counts, reassigned area and example coordinates for each pitch and trial. Inspect the sensitivity of hot fragments to refinement. Agglomeration omits the temperature gradient within a fragment. It adds no strip of metal or electrical connection and does not separate every pair of features sharing a supported cell.

A flat hole wall can land exactly on a grid line. When that coincidence is within floating-point rounding, a two-sided test at 10⁻⁹ mm from the rim identifies the material side for cell indexing. This leaves the bore and ring geometry intact. All 64 equal-arc samples per thermal wall must reach active material. A missing sample refuses the trial with a wall identifier and coordinates.

Element heat goes to centroid cells, axial losses split across interval ends and component watts spread over drilled mounting lands. The inverse map supplies local temperature to the next DC solve. Both the maximum temperature update (≤0.02 K) and relative net loss change (≤0.0005) must settle within 12 iterations. Electrical residuals, applied heat and exterior heat rejection are independently checked. The energy balance verifies numerical accounting. It cannot validate a missing heat source. For comparable modeling principles see [Ansys DCIR electrothermal iteration](https://ansyshelp.ansys.com/public/Views/Secured/Electronics/v252/en/Subsystems/SIwave/Content/ComputingDCSimulations.htm) and [COMSOL layered Joule heating](https://doc.comsol.com/6.3/doc/com.comsol.help.models.compmat.heating_circuit_layered/heating_circuit_layered.html).

**Cooling.** `combined_h` replaces the source mode's total linear coefficient in W/(m²·K). A fraction `top_fraction` goes on the top projected material and the rest on the bottom. Default 0.5. Do not apply the combined value separately to both faces or count radiation twice. It is a boundary assumption, not air velocity. Surrounding boards, blocked flow, edge, fastener, heat sink and connector paths, TIMs, radiation exchange and the junction-to-board and junction-to-case heat split require separate evidence. See [AMD UG440 on heat-sink resistance](https://docs.amd.com/r/2024.1-English/ug440-xilinx-power-estimator/%CE%98SA-C/W) and [AMD UG907 on power terminology](https://docs.amd.com/r/2022.1-English/ug907-vivado-power-analysis-optimization/Power-Terminology).

### Account for device heat separately

Reconcile measured rail power with loss inside each package and power exported at its terminals. Use activity, clocks, I/O loads, process, voltage and junction temperature for the FPGA. Update static power as the junction warms. Separate converter die loss from external copper, inductor, capacitor and load losses. Include bias supplies in the same accounting boundary. Never apply total rail output as land heat or add full efficiency loss on top of its already modeled components. See [AMD UG907 power definitions](https://docs.amd.com/r/2024.2-English/ug907-vivado-power-analysis-optimization/Power-Terminology).

The present fixed component entry puts **all declared watts** onto the mounting lands. Use an explicitly justified board-side heat allocation for this sensitivity. A complete device model needs junction, board, case and interface nodes, the actual sink and air path, and a measured or vendor-validated heat split. Do not treat fixture-specific thermal metrics as a ready-made parallel resistance network. See [TI's package thermal metrics](https://www.ti.com/lit/an/spra953d/spra953d.pdf). Calibrate per-face exchange and other cooling paths against input heat and multiple surface temperatures, then test a different load and airflow. Record local inlet and recirculation temperatures, pressure and installed flow, case contact and orientation.

## Validation and release work

Run the analytic controls and native regressions in a KiCad-enabled environment with the optional dependencies. A skipped mesher test provides no solver evidence.

```sh
python -m pytest -q -rs tests/test_thermal_layered_mesh.py tests/test_thermal_phase.py \
  tests/test_thermal_cut_cells.py tests/test_thermal_refine.py \
  tests/test_thermal_clip_boundaries.py \
  tests/test_thermal_raster_topology.py tests/test_thermal_filled_zone_holes.py \
  tests/test_native_exact_hole_boundaries.py tests/test_native_hole_bridge_decode.py
```

The controls include the analytic integral of a distributed land load on a uniform strip, two annuli joined by one barrel, a through-board slab with asymmetric cooling, a multi-branch load, open islands, NPTH, unflashed contacts, nonperturbing probes and a fourth-grid reversal. The phase tests include uniform heating, a two-layer cosine solution with an exact 8 K peak, a separate hot trace and grounded barrel, edge-aligned rays, void interpolation, clipped land loads and failed replays. For real hardware also do the following.

1. Verify plotted film, drill registration, refilled connectivity and independent cut studies at force and sense pickups. Compare the saved geometry hash and the checked hash. Reproduce contact and total loss on a second discretization or an independent solver at matched boundaries.
2. Bracket wall and foil thickness, bank sharing, cooling and ambient. Inspect loss distribution and each local voltage tap on finer grids. A small change in integrated power can conceal a moving peak.
3. For a buck converter, a DC switch-path model approximates the inductor's mean current. Include ripple RMS, high-frequency winding and core loss, hot DCR, capacitor ESR, package, switching transitions, dead time and input bypass current in a separate loss budget. Avoid double counting the modeled series watts when using measured efficiency. Use the actual controller model, sense filter and PMBus configuration for duty limits, load line, stability and transient droop. See [TI's frequency and loss study](https://www.ti.com/lit/an/slvaed3a/slvaed3a.pdf).
4. Compare differential four-wire voltage and power measurements under controlled operating conditions. Correlate surface probes, calibrated emissivity and device telemetry with package-specific thermal paths. Record enclosure, inlet temperature, orientation, actual flow, installed heat sink and workload. Reserve a different operating point for validation.

The conventional raster can use a bounded drilled-sheet witness when pairwise contact proof is too large. That witness only permits a finer raster attempt. Independent cut budgets, false merges, lost support, time and memory guards remain effective. For an exact-clip centre disagreement, a machine-precision retry requires a unique nearby segment on a simple rim-to-rim cut with identical interior edges and both material sides verified. No vertices are moved. These guards do not transfer qualification between solvers or to a separate Elmer coupon.
