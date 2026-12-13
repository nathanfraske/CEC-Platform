# PCB route candidate ranker pilot

Run this experiment on private KiCad copies. The model scores an existing list of route candidates. The native scripts read the surrounding board copper and draw the selected native geometry for inspection. A candidate that ranks first still goes through the independent replay checks.

## Compare candidates from any KiCad project

Put the repository `scripts` and `src` directories on `PYTHONPATH` and use KiCad's Python environment. Save the candidates and their native project settings. Point the following manifest at those files. Paths resolve relative to the manifest and may be absolute.

```json
{
  "schema": "cec.route-suite.v1",
  "cases": [
    {
      "id": "connector-escape",
      "family": "my-board",
      "kind": "pair",
      "nets": ["USB_RX_P", "USB_RX_N"],
      "window_mm": [22.0, 31.5, 30.0, 41.0],
      "constraints": {"allowed_layers": ["F.Cu", "In2.Cu"], "max_join_deg": 35},
      "drc_baseline": "current",
      "candidates": [
        {"id": "current", "board": "current/board.kicad_pcb", "rank": false},
        {"id": "arc", "board": "arc/board.kicad_pcb"},
        {"id": "alternate", "board": "alternate/board.kicad_pcb"}
      ]
    }
  ]
}
```

```sh
python experiments/route-ranker/suite.py suite.json --out results --native all \
  --weight general=general.npz
```

The two deterministic scores work without a weights file. Add more named models with repeated `--weight`. Use `--native first` to refill and check the first eligible choice per score, or `--native none` for a geometry preview. With `--native all`, reports include the order and the number of checks to the first passing candidate. A case or candidate can specify `project` and `rules` for the `.kicad_pro` and `.kicad_dru`. Matching files alongside each board are picked up automatically.

The optional `window_mm` focuses geometric features and constraints on a changed area. KiCad checks the entire copied board. Use `drc_baseline` when the purpose is to catch new findings during an incremental repair. This compares native finding identities and open counts against the selected snapshot. Omit it when zero whole-board DRC errors and opens are the acceptance condition. `rank: false` keeps a snapshot available for comparison and out of the proposal list.

### Compare routing readability

Add `readability` to a native case and supply a fixed `window_mm`, a preferred center-to-center `pitch_band_mm`, and an optional XY `order_axis`. The declared case nets form the functional group. `focus` selects members to assess and `peers` can restrict a differential leg to its exact mate. Pick the window and peer rules before comparing options. A dense escape and a long paired trunk can use different windows.

The 100-point rubric uses 50 points for length beside a parallel peer on the same foil, 25 for length beside a peer at steady pitch, 15 for keeping observable lane order, and 10 for smooth native joins. Width and gap rules use the electrical specification separately. It reports per-net coverage and order observations. In windows without observable order, use the remaining criteria and keep that fact visible. Purposeful tuning may score lower on readability even when it improves electrical margin.

Other available screens are `max_mean_length_mm`, `max_length_spread_mm`, `min_parallel_fraction`, and `min_local_copper_gap_mm`. The parallel preview samples same-layer neighbors with centerline pitch under 0.9 mm. The local copper measure uses track to foreign track, pad and flashed via geometry. Run filled-plane, bore, impedance and package-aware timing checks with the project's actual interfaces and stackup. Length totals and corner samples in `suite.py` are routing previews.

## High-speed joins

Set `si_policy` on a case to audit the native copper before any ranker can select it. Choose the class using the interface's actual edge rate, reference structure and signal-integrity budget. The presets are geometry targets for this workflow. Their angles measure the change in direction, so a square corner is a 90° turn. Each exact net can override the class or individual limits.

| Preset | Maximum free turn | Maximum same-foil two-leg landing turn | Minimum arc radius |
| --- | ---: | ---: | ---: |
| `ordinary` | 100° | 110° | 0 widths |
| `fast_edge` | 45° | 55° | 1.5 widths |
| `controlled_impedance` | 30° | 45° | 2 widths |

```json
{
  "class": "fast_edge",
  "by_net": {
    "DDR_CK_P": {"class": "controlled_impedance"},
    "DDR_CK_N": {"class": "controlled_impedance"}
  }
}
```

The screen uses true native arc tangents and inspects the join to the retained copper. Review three-or-more-arm branches in the separate branch list. The checker reads through an isolated straight splice of at most 20 nm when two equal-width, same-foil continuations establish the physical through angle. Both the splice witness and any resulting turn violation remain recorded. Use native DRC for clearance and connectivity, and the relevant return-path and channel checks for controlled-impedance work.

`group_plans.py` builds lane-ordered shared spines with tangent launches and can reseat a via row while preserving the barrel and reconnecting both foils. `group_data.py` adds joint planning examples to a family-split corpus. Use `bench_corpus.py --prior prior.npz --warm-start` to continue an existing fit on the expanded data.

## Forecast congestion

`congestion.estimate` builds a per-layer cost map from a blocked-center raster
and an optional future-demand raster. Inflate fixed copper and drills for the
proposed conductor width and clearance before rasterizing. Put demand at planned
fan-out stations or along provisional corridors for later nets. The Virtex-7
pilot used nearby native high-speed corridors as a proxy for future parallel
work. A distance transform estimates the width available at each free cell.
The cost favors wide passages when narrower ones carry expected demand.

Use the map in the router's edge cost or score a completed proposal with
`path_exposure`. For a fair A/B run keep the same raster, anchors and rule set
for both rankings. Save the cell size, demand source and affected windows along
with the model version. The raster is a planning estimate, with exact native
clearance, package-aware timing and reference coverage checked independently.

## Search interacting route choices

`lookahead.py` searches an ordered list of native route windows. Every window
has a fixed boundary and a list of compatible geometries. Export one NPZ file
with cumulative `boundaries`, a symmetric boolean `block` matrix of prohibited
choice pairs, per-choice `cost` and `delay`, and `initial`, `low` and `high`
timing vectors. A window may contain a multi-net edit. A held-out neighboring
window can be required to choose a new route by excluding its incumbent choice.

Run the same problem with a one-branch baseline and wider beams. Each surviving
branch carries the space consumed by earlier choices and their accumulated
timing. The horizon checks the next windows for available choices. Final
materialization must use the original boundaries, and the filled native board
needs DRC, continuity and the applicable electrical checks.

```bash
python lookahead.py choices.npz results.json --device xpu:0 \
  --run 1:0 --run 16384:0 --run 16384:36
```

Record the input and script hashes along with the device, candidate-expansion
counts and timings. Compare an exact assignment on small finite libraries when
possible. It distinguishes a search plateau from the limit of the generated
geometry.

## Use electrical feedback and route priorities

Attach `electrical_model` to a candidate in `suite.py`. The JSON file supplies the candidate's `board_sha256`, exact `nets`, extraction `provenance` and a `route` circuit equivalent. Set `require_electrical: true` on a case when the declared profile is part of its review. The suite checks the input hashes, evaluates every declared limit independently, then adds an electrical comparison among eligible routes. It records the tightest normalized limit as well as the mean cost. `--electrical-weight FILE` adds a portable learned preview.

For a large search, check the known package skew, splits, return gaps and route limits with `electrical.preflight`. Order the surviving proposals with `electrical_features.encode` and `infer`, then run the full circuit checks on the shortlist. Expand the search when no proposal passes. Recheck a finalist's native geometry and electrical evidence after each copper change.

The circuit role selects the electrical quantities:

- RF and pairs supply uniform trace sections, dielectric layers, conductor intervals, and optional grounded coplanar strips. Supply values for every declared geometry bound. A skew limit needs signed PCB skew and an explicit package interval. The model checks the full skew interval and plots channel response at its midpoint. It treats those sections as lossless quasi-TEM lines. Attach a lossy channel or 3D EM analysis for material loss, real launches, plane discontinuities, and via fields.
- Optional `fence` geometry supplies a path, guard and return foils, reach and maximum stitch gap. The native check requires flashed GND barrel lands to touch the same pair of filled components. It measures spacing including the path ends. Ground contact and spacing are separate from the ideal coplanar guard's modeled isolation.
- Local decoupling supplies effective capacitance, ESR and ESL, source impedance, and mounting-loop R and L. Compare load impedance and hold the short supply and return access together. A longer feeder can meet DC limits while the bypass loop has too much inductance.
- General power uses copper dimensions, declared copper temperature, plated via banks and current. Compare drop and dissipation to the project budgets. Ordinary I/O uses driver impedance, capacitive load, edge and arrival limits. Protect substantial current paths, Kelvin feedback and switching loops as their own roles.

Pass unrouted demand by role into `congestion.estimate_for_role`. It prices demand for RF, matched pairs, forwarded clocks, decoupling, hot loops, Kelvin sense and constrained power ahead of flexible feeds and ordinary I/O. A detour remains eligible only if its own clearance, delay, voltage drop and other declared limits pass. Set these roles from the circuit and its edge or load requirements.

To add circuit-backed examples without mixing board or fixture families across partitions:

```sh
python experiments/route-ranker/electrical_corpus.py profiles.json corpus
python experiments/route-ranker/train_electrical.py corpus/electrical-windows.npz fit \
  --device xpu:1 --legacy general=incumbent.npz
python experiments/route-ranker/replay_electrical.py profiles.json \
  corpus/electrical-windows.npz fit/electrical.npz replay.json
```

Keep the supplied input geometry, assumptions and independent qualification with each example. Use the legacy geometry checkpoint for contexts without characterized electrical features. Analyze ranking with the candidate pool fixed first. Run a separate expansion to quantify which failures require new geometry.

## Build and train a larger corpus

```sh
python experiments/route-ranker/corpus.py --pcb-corpus /path/to/pcb-corpus \
  --extra-boards additional-boards.json --out dataset --workers 8 --windows-per-board 10
python experiments/route-ranker/bench_corpus.py --data dataset/route-windows.npz \
  --device xpu:0 --output fit
python experiments/route-ranker/materialize.py --corpus dataset --out native-holdout
```

`corpus.py` also accepts `--boards board-catalog.json` on its own. Each catalog entry supplies `id`, `family`, `board`, `url`, `upstream_commit`, `license`, `license_sha256`, `catalog_drc_errors`, and `catalog_opens`. Use `null` for unknown original DRC counts. Set `mode` to `bga` and supply `schematic` to join native escape tracks to the exported KiCad netlist. Provide a pinned `schematic_netlist` to read a supplied legacy KiCad `.net` file when the board needs it. Per-board `windows` and `assigned_split` are optional. Source repositories and identical placements stay in one split. The manifest records input hashes, the original board status, the source license and the split. Per-board extraction restarts from valid receipts.

The generated alternatives keep the edited span endpoints fixed. They sample curved, diagonal, square, common-offset and independently shifted lanes. The analytic labels screen local clearance and rank geometry. Raw labels include windows where every proposal fails. The independent native holdout uses `materialize.py` to write actual tracks and arcs with the original project rules, then `suite.py` refills and checks the copies. Specify corpus case IDs with `--case` and materialize the entire candidate pool with `--all`.

For BGA exercises, the board contributes pad grid, escape direction, routed layer and terminating via position. The schematic contributes exact pin-to-net witnesses where the export and PCB match. The extractor labels memory and interface groups and keeps no-connect pads out of the signal examples. Record vendor schematic-only references alongside the corpus as interface documentation, and use the routed examples as copper demonstrations.

Set `min_balls` to select packages by pad count and `route_context: true` to sample named differential mates and nearby parallel memory escapes together. The local screen includes short escape geometry, the paired turn limit and preservation of same-net contacts. It detects both lost connections and accidental new ones, including vias that sit beside a span. Label PCB-derived pin assignments when a separate schematic netlist is unavailable. For imported Altium layouts, pin the upstream project revision, source and conversion hashes and license. Use the traces and pad geometry for training and inspect the import before interpreting plane continuity, stackup, or fabrication rules.

## Refine an existing checkpoint

```sh
python experiments/route-ranker/refine_ranker.py route-windows.npz incumbent.npz refinement \
  --device xpu:1
```

The trainer continues from the incumbent's feature normalization and weights. It compares listwise fits that penalize highly ranked illegal candidates and tests blends with the incumbent. Board-family validation selects the checkpoint. The held-out test reports top-choice legality, how many choices require checking, and the loss in grade and route quality relative to the best available candidate.

`refinement/refined.npz` works with the same inference path as the incumbent. `refinement/refinement.json` records the device, input hashes, training variants and validation and test results. Compare both weights with `suite.py` and run the appropriate native electrical checks before manufacturing a model-ranked proposal.

Use `expand_ranker.py BASE.npz REFERENCES.npz INCUMBENT.npz PRIOR_CHALLENGER.npz out --device xpu:1` to add families without refitting from scratch. It joins the feature arrays by split, verifies distinct case IDs and disjoint family partitions, and reports the two test suites separately. It selects among fits and blends using validation from both corpora before evaluating the test suites.

## Structure

- `geometry.py` defines the preview and portable NumPy inference. It includes length, bends, local lane pitch, via-row scatter, sampled nearby copper, and sampled reference-plane loss. `cost_baselines` scores the same options with two deterministic methods.
- `synthetic.py` generates grouped route options, including a curriculum with blocked shared corridors. Its labels use exact line and obstacle geometry of the generated scene plus its declared spacing constraint.
- `reference.py` extracts designed routes from two public FPGA boards and holds out an Antmicro board. The manifest records pinned revisions, license, net groups, pad endpoints, routing foils, via sizes, and surveyed reference foils. The references supervise the ranker with real routed choices and virtual counterfactuals under the same surrounding geometry. Port assignments and observed geometry establish the physical context. Use documented design constraints for routing rationale and device timing margin.
- `train.py` runs the listwise fit on the requested PyTorch device and records the actual host, device and elapsed fit time. The optional reference mix keeps the number of training contexts presented to the model fixed. Its held-out synthetic cases are identical for the procedural and mixed runs when they use the same cache.
- `receipts.py` and `replay.py` tie the historical pool to source hashes and rerun KiCad DRC on fresh filled copies. Replay also measures the applicable bore, timing, strobe coupling and return checks. The native reference designs in `reference.py` and the Virtex-7 test cases in `fixtures.py` are separate.
- `report.py` compares the orderings and draws the first model picks against the pre-repair and hand-refined copper. It also scores the separate reference-board holdout.

## Reproduce

Use KiCad 10 with its Python bindings, NumPy and SciPy for geometry and replay. Matplotlib is needed for the figure. Put repo `scripts` and `src` on `PYTHONPATH` for the native runs. Use the matching PyTorch XPU package on the Arc workstation. `root` is the workspace containing the Virtex-7 archives and `work` is an experiment output directory.

```sh
python reference.py --folder "$work" --out "$work/reference-data"
python train.py --device xpu:0 --train-cases 2048 --runs 256:64,896:96,2048:96 \
  --blocked-fraction .75 --blocked-holdout --cache "$work/examples-blocked.npz" \
  --output "$work/procedural"
python train.py --device xpu:1 --train-cases 2048 --runs 2048:96 \
  --blocked-fraction .75 --blocked-holdout --cache "$work/examples-blocked.npz" \
  --references "$work/reference-data/references.npz" --output "$work/reference"
python receipts.py --root "$root" --out "$work/native"
python replay.py --root "$root" --native "$work/native" --out "$work/results" \
  --weight "procedural=$work/procedural/2048-cases-96-wide.npz" \
  --weight "reference=$work/reference/2048-cases-96-wide.npz"
python report.py --results "$work/results/results.json" \
  --refs "$work/reference-data/references.npz" \
  --procedural "$work/procedural/2048-cases-96-wide.npz" \
  --reference "$work/reference/2048-cases-96-wide.npz"
```

`reference.py` expects pinned checkouts under `reference-butterstick`, `reference-orangecrab`, and `reference-cm4` in `work`. The source names, revisions, and licenses are in `reference.py`.

The timing and DRC effort in the replay is the measured cost of checking saved layouts. The historical alternative count is observable. Time spent finding those alternatives by hand was not logged consistently. The virtual counterfactuals and the native replay measure different tasks, so keep their scores alongside their dataset names.
