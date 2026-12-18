# Timing-matched buses and tuning corridors

`cec-pcb bus-timing plan` measures a routed bus between named pads and computes bounded changes to its shared clocks, strobes and data paths. `allocate` writes a separate KiCad candidate with tangent folds on single-ended members that arrive early. Both commands report time in picoseconds and dimensions in millimetres.

## Run a four-bit source-synchronous example

Use the Python environment with KiCad's `pcbnew`, NumPy, SciPy and Shapely 2. The fixture includes a sample clock, two early signals, a late signal with two through vias and a signal already inside its window.

```sh
ex=docs/examples/bus-timing
python3 "$ex/make_board.py" /tmp/adc-source/adc.kicad_pcb
cec-pcb bus-timing plan /tmp/adc-source/adc.kicad_pcb \
    "$ex/adc-profile.json" "$ex/adc-sections.json" --output /tmp/adc-plan.json
cec-pcb bus-timing allocate /tmp/adc-source/adc.kicad_pcb \
    "$ex/adc-profile.json" "$ex/adc-sections.json" "$ex/adc-corridors.json" \
    --output-dir /tmp/adc-tuned --drc
```

The example's data-window count goes from one of four to three of four. Channel C has a 20.2 ps nominal offset from SAMPLE. Its timing correction requires shortening the conductor or moving the reference. [Four-bit source, profile and tuning grid](examples/bus-timing)

## Describe the channels and groups

Use `cec-bus-profile-1`. Each logical channel has one leg or two ordered differential legs (positive first). Each leg names a KiCad net and physical `source` and `sink` in `footprint.pad` form. Optional `source_ps` and `sink_ps` represent vendor package, connector or other endpoint contributions. Specify a scalar or an ordered triple for early, nominal and late. Their default is zero. For known DIMM raw-card delays, define each receive tap with its own contribution. A zero downstream contribution ends the flight model at the socket.

```json
{
  "format": "cec-bus-profile-1",
  "layer_sections": {"F.Cu":"surface","B.Cu":"surface","*":"strip"},
  "channels": {
    "strobe": {
      "target_ohm": 80, "pair_skew_ps": 5, "shift_ps": [0,30], "change_cost": 3,
      "legs": [
        {"net":"ST_P","source":"U1.B6","sink":"J2.8","source_ps":[98,100,102]},
        {"net":"ST_N","source":"U1.B7","sink":"J2.9","source_ps":[99,101,103]}
      ]
    },
    "data0": {
      "target_ohm":40, "shift_ps":[-15,45],
      "legs":[{"net":"DATA_0","source":"U1.C1","sink":"J2.7","source_ps":[106,107,108]}]
    }
  },
  "groups":[{"name":"first byte","reference":"strobe","window_ps":[-5,5],"members":["data0"]}]
}
```

Reuse a channel name across groups when the same clock serves several buses. Members can override the group's signed window with `{"channel":"enable","window_ps":[-10,20]}`. A paired reference uses the mean arrival of its legs. Its internal P-minus-N corner interval is checked separately against `pair_skew_ps`. A common shift preserves internal skew. Fixed paths default to `shift_ps:[0,0]`. Negative bounds permit shortening and positive bounds permit additional delay. `change_cost` weights a picosecond of change. The planner tightens the shortening bound to the straight-line pad separation on the fastest supplied foil plus mandatory vertical flight. Obstructions can further reduce achievable shortening. Supply realistic physical ranges. Multiple fixed taps on a common net can be measured separately. Independent edits on their shared copper are rejected.

Use the `rows` from [HF section synthesis](hf-channel.md) to set the propagation rate and width for each layer section and impedance used. The normal layer depths come from the saved KiCad stack. For a fixture or a calibrated stack, supply `layer_depth_mm` with one copper-center depth per enabled foil and `barrel_ps_per_mm`. A trace uses its native straight or circular length. A via adds the distance traversed between connected foils. Through-hole endpoints can specify `source_layer` or `sink_layer`. The footprint side is the default. A 1 µm station grid joins saved trace endpoints. Native connectivity, same-foil centerline cycles and multilayer cycles are checked before scoring. Branches to other loads are allowed. Open or ambiguous paths remain visible in the receipt.

## Read the electrical plan

Each comparison reports early, nominal and late offsets. The early value combines the member's early arrival with the reference's late arrival. The late value uses the opposite corners. `required_relative_shift_ps` gives the allowed change in member delay minus reference delay. A lower endpoint greater than its upper endpoint means the independent corner spread exceeds the permitted window.

For each group, `reference_windows` intersects the allowable common reference shift with all member shift ranges. Across the profile the solver gives each physical channel one shift. It first minimizes the largest budget excess and then the weighted sum of absolute changes. A positive `minimum_worst_excess_ps` bounds the remaining error under those shift limits. This objective covers measured member-versus-reference relationships. Unresolved paths and P/N skew have their own statuses and prevent complete modeled closure. The report carries hashes of the board, profile and section model.

## Allocate copper on an array

A `cec-bus-corridors-1` file can hold individual rectangular `corridors` and repeated `arrays`. An array defines `origin_mm`, `cell_size_mm`, row and column counts, and signed XY pitch vectors. Its `template` gives layer, reference net/foils, clearance, allowed spans, bend radius, opposing-limb edge gap and transverse excursion. Optional `cells` assign channel names or entire groups in row-major order. Omitting `cells` repeats the template's assignment. Cell interiors within one array must be disjoint. Rectangles from different arrays may intersect. Copper candidates from all regions participate in the same collision check. [Runnable four-row grid](examples/bus-timing/adc-corridors.json)

An applicant needs a positive timing change that brings every declared comparison into its window with the existing references. The tool selects unlocked straight segments on its measured path that have the specified impedance width. It tries tangent circular folds facing either permitted side and preserves width, layer, endpoints and adjacent straight lead-ins. It checks flashed copper, drill clearances, route keepouts, the board edge, nearby same-net copper and the named filled ground or power planes. Every named reference foil must cover the changed span.

`choices_per_channel` bounds the number of legal shapes retained per channel and rectangle. The discrete allocator maximizes newly satisfied comparisons across this finite set, then minimizes the sum of envelope areas. It selects at most one pocket per channel per invocation. Later passes can use the saved candidate. Late paths and differential-reference changes are reported by the electrical planner. [Differential folds and paired returns](hf-channel.md)

The output contains the KiCad board, its project/rules where present, `allocation.json` and a newly measured `after.json`. A copper edit also produces a [guarded native track/arc patch](timed-copper.md). The original PCB is preserved. The tool checks the saved result for promised corrections, previous passing comparisons, path continuity and filled reference beneath the new primitives. An optional `source_sha256` binds the corridor map to a particular board. `--drc` records KiCad findings in `drc.json` and counts in `allocation.json`, including schematic parity when a matching schematic is available.

The model uses the supplied cross-section propagation constants. Crosstalk, dense-fold propagation, pad and via discontinuities, connector S-parameters, jitter and hardware training require channel-specific evaluation. Verify the pressed stack and high-speed return continuity on the finished layout.

## Measure and author an ordered parallel bus

`geometry` reports the length of native track and arc copper on each foil, the most-used foil, its share of copper, the traversed vias and changes of routing foil. Each group includes its declared reference conductors. An empty `guides` array produces this inventory alone. A guide adds physical measurements along a section of the actual bus. [Example guide](examples/bus-timing/adc-guides.json)

```sh
x=docs/examples/bus-timing
python3 "$x/make_board.py" /tmp/adc-grouped.kicad_pcb --stripe-demo
cec-pcb bus-timing geometry /tmp/adc-grouped.kicad_pcb "$x/adc-profile.json" \
    "$x/adc-sections.json" "$x/adc-guides.json" --output /tmp/adc-geometry.json
cec-pcb bus-timing spine /tmp/adc-grouped.kicad_pcb "$x/adc-profile.json" \
    "$x/adc-sections.json" "$x/adc-guides.json" --output-dir /tmp/adc-spine
```

In a `cec-bus-guides-1` file each guide specifies its timing group, signal foil, ordered physical net names and guide endpoints in native board millimetres. The endpoints define the bundle center. Order advances along the left-hand normal to the directed guide in board coordinates. Lane centers lie at the declared pitch, centered symmetrically around the guide. Several guides may describe one board. Optionally bind the recipe to an exact native revision with `source_sha256`.

The tool samples cross-sections at a spacing up to `sample_mm`. It measures each trace's deviation from its assigned stripe and consecutive lanes' copper-edge spacing at the same station. `capture_mm` limits the search and `max_heading_deg` discards steep crossings. Multiple distinct crossings of one leg at a station make that station ambiguous. A sustained interval counts only when both of its endpoint stations qualify. The reported simultaneous length requires every selected conductor to hold its stripe, its order and its spacing window. These sampled geometric measurements support layout review. Quantitative coupling and eye margins require the electrical properties of the actual stack and channel.

`spine` cuts the existing, continuous same-foil path of each selected single-ended member at straight sections `lead_mm` beyond the guide. It preserves the endpoints and the modeled section width, then joins each straight stripe with circular arcs tangent to the old entry and exit directions. The native author checks non-intersection, project clearance, adjacent-lane clearance, minimum bend radius, board edge, locked copper, drill and keepout geometry. It checks the whole added sweep against each declared adjacent plane after refill. `reference_edge_margin_mm` is measured from the copper edge to the nearest void, including an allowance for arc chord approximation. On 7-series DDR3 main traces, AMD gives 0.762 mm clearance to reference-plane edges and voids outside a breakout. [AMD UG586 general memory routing guidelines](https://docs.amd.com/r/en-US/ug586_7Series_MIS/General-Memory-Routing-Guidelines)

The transaction protects earlier socket timing passes and existing overruns. An explicit `max_existing_excess_increase_ps` can relax the protection for already-outside members. Differential references stay fixed during authoring. The saved native paths must contain every new primitive and cover the full declared parallel guide. `spine.json` includes the two board hashes, changed conductors, true minimum edge clearance across their complete transitions, and post-refill plane margins. Other receipts include before-and-after geometry and timing, plus a net- and pad-guarded native copper patch. Add `--drc` with a project and schematic to require a clean KiCad all-severity DRC, zero opens and clean schematic parity before publishing the candidate directory.

`geometry` and `spine` record the adjacent KiCad project and custom-rule file hashes. A guide recipe may also specify `project_sha256` and `rules_sha256` to require exact design settings. An unsuccessful DRC leaves its individual KiCad findings in a `*-rejected-<hash>.json` diagnostic beside the requested output location.


## Check self-coupling in folds

Every native bus leg now includes `self_coupling`. This follows the ordered routed path, including reversed arcs and changes in width. It compares separated portions of the **same** signal on the same foil. Close returns and co-directed runs can change delay and reshape the edge even when they never touch. An actual copper shortcut invalidates the path before this check. The geometry screen uses a three-width edge gap and a 15° tangent window by default. The 0.10 mm gap alert is an adjustable engineering review threshold. Check the selected process before accepting a gap.

To enable the field calculation, include a `self_coupling` object in the bus profile. The following single-layer example uses an internal stripline, matched 40 Ω test ports and three illustrative 10–90% rise times. Supply every traversed copper section in the real profile. The dielectric entries run from the trace outwards. Use the same mask and air conventions as `cec_hf_channel.Section` for outer layers.

```json
{
  "self_coupling": {
    "sections": {
      "In2.Cu": {"copper_mm": 0.0152, "above": [[0.1, 4.11]], "below": [[0.1118, 4.29]]}
    },
    "rise_ps": [50, 100, 250],
    "termination_ohm": 40,
    "gap_widths": 3,
    "parallel_deg": 15,
    "min_fold_gap_mm": 0.10,
    "field_mesh_mm": 0.012,
    "station_mm": 0.08,
    "gap_bin_mm": 0.005,
    "time_step_ps": 1,
    "mesh_tolerance_ps": 0.10
  }
}
```

The calculation solves transverse electrostatic fields with the dielectric present and in vacuum. It converts the resulting Maxwell capacitance matrices to per-length capacitance and external inductance. A distributed line model uses each cell's direction for magnetic coupling and physical near ends for electric coupling. A matched Gaussian step drives the same path with isolated cross sections and then with the pairwise field increments. `shift_ps` records the difference at the receiver's 50% crossing. Negative values indicate earlier arrival. `peak_change_fraction` compares the two waveforms, normalized to the applied step. The replay halves spatial, temporal and gap discretization. A failed solve, ambiguous crossing or excessive shift difference withholds the erosion estimate.

The top-level screen charges each leg the largest absolute shift plus its observed mesh change at that edge. It averages the leg charges for a differential clock and sums them for internal skew. Data and reference charges both reduce the comparison reserve. Original geometric offsets and counts remain available for planning. Inspect `self_coupling.review_required` on the saved candidate, including in allocation and spine receipts. Compare `gap_review_indices` against each leg's `folds`. A missing section or an unsupported route leaves affected margins unresolved.

Treat the results as sensitivity estimates. The ideal sheets cannot represent a broken plane. Cross-check `board_return_loops` and the filled references on the same board revision. Width changes, finite edge rates, adjacent folds and discretization matter. A dense cluster where pairwise contributions cover more than 110% of a station gets a multiple-neighbor review. The model excludes full multi-body coupling, other nets, the complementary leg, broadside coupling, loss, realistic terminations, plane and via fields and package models. A clean geometry screen has no measured delay correction. For a tight result run the full coupled channel with the actual returns, launches and termination. See the [measured hairpin analysis](https://www.jstage.jst.go.jp/article/transcom/E92.B/6/E92.B_6_1953/_article) and [IBM's meander delay study](https://research.ibm.com/publications/study-of-meander-line-delay-in-circuit-boards--1).


### Check a repeated bank with one joint field solution

Use `cec_meander.comb_transient` for a uniform common window shared by two or more equal-width, alternating runs. Supply the cross section, the ascending transverse copper intervals in path order, the common longitudinal distance, each intervening turn length, port resistance and rise times. All dimensions are in millimeters and times in picoseconds. This solves all strips together and retains the complete mutual matrices. Verify the saved reference coverage first. The joining arcs have isolated delay in this fixture. The function returns numerical results for one mesh. Halve the three discretizations and compare the receiver shifts.

The general bus check compares the overlap on each ordered pair of primitives across two meshes. A changed presence of folds always triggers review. The summed coverage change must fit half the coarse station length or `coverage_fraction` times total fine coverage, whichever is larger. The fraction defaults to 0.05. Each side of a station can contribute at most its physical length. Closer neighbors consume that allowance first.

`nominal_closure_possible` reports the original linear optimization. `self_coupling.comparisons` uses the present route. `self_coupling.predicted_feasible` solves with the screened allowances held fixed and remains null for unresolved, dense or small-gap cases. Always repeat the extraction after changing geometry.
