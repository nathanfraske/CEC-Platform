# High-speed channel geometry

`scripts/cec_hf_channel.py` sizes single-ended and coupled differential traces, checks their reference copper in the saved KiCad board and estimates length corrections using per-pin delay ranges. Run it with Python 3, NumPy, SciPy, Shapely 2 and KiCad's Python bindings.

```sh
python3 scripts/cec_hf_channel.py stack board.kicad_pcb --output native-stack.json
python3 scripts/cec_hf_channel.py synthesize stock-profile.json --output widths.json
python3 scripts/cec_hf_channel.py sensitivity stock-profile.json widths.json --output sensitivities.json
python3 scripts/cec_hf_channel.py audit board.kicad_pcb stock-profile.json --output channels.json
python3 scripts/cec_hf_channel.py geometry board.kicad_pcb stock-profile.json widths.json --net-regex '^(HOST|AUX)_' --pitch-factor 1.5 --min-fold-gap-mm .30 --sample-mm .08 --output pair-geometry.json
python3 scripts/cec_hf_channel.py tune flights.csv --output tuning.json
python3 scripts/cec_hf_channel.py fold --added-mm 1.25 --span-mm 1.6 2.0 2.4 3.0 --width-mm .110 --min-edge-gap-mm .30 --max-amplitude-mm .90 --min-radius-mm .115 --output fold.json
```

## Declare a physical cross-section

The audit binds canonical KiCad copper names and project labels through the enabled layer IDs. For example, a saved `In1.Cu` row and the project label `GND` can refer to the same foil. Check `native_copper_names` and `native_stack_check` together. Conflicting aliases are rejected. A name match still requires the specified copper thickness, dielectric sequence and reference planes on the correct sides.

`below` and `above` list dielectric thickness in millimetres and relative permittivity, ordered from the trace towards each reference plane. On an exterior trace `below` means into the laminate on either face of the board. An empty `above` opens the surface to air. `width_mm` and differential `edge_gap_mm` refer to the base of the finished etched conductor. Copper, etch taper and soldermask have independent dimensions. This example sizes a differential route on L1 of a 12-layer board.

```json
{
  "name": "Twelve-layer surface example",
  "copper_layer_count": 12,
  "reference_net": "GND",
  "route_tolerance_fraction": 0.10,
  "sections": {
    "outer": {
      "below": [[0.0964, 4.31]], "above": [], "copper_mm": 0.035,
      "base_minus_top_mm": 0.01778, "mask_base_mm": 0.03048,
      "mask_top_mm": 0.01524, "mask_er": 3.8
    }
  },
  "layers": {"F.Cu": {"section": "outer", "references": ["In1.Cu"]}},
  "targets": [{"name": "PCIe", "mode": "differential", "ohms": 85, "design_band_ohm": 1.5}],
  "net_rules": [{"pattern": "PORT_TX[0-3]_(?P<leg>[PN])", "target": "PCIe"}],
  "manufacturing": {
    "min_width_mm": 0.105, "max_width_mm": 0.42, "width_grid_mm": 0.005,
    "min_gap_mm": 0.105, "pair_gaps_mm": [0.105, 0.15, 0.20],
    "mesh_mm": 0.009, "validation_mesh_mm": 0.005
  },
  "process_scenarios": {
    "alternative_finished_foil": {"external_copper_mm": 0.04064},
    "narrower_trace": {"width_delta_mm": -0.010, "gap_delta_mm": 0.010}
  }
}
```

Use a nonempty `above` with a second reference for asymmetric striplines. Differential matching replaces only the capture called `leg` with its mate. A rule may set `legs` to two other literal names. Single-ended rules use a full net-name expression without a capture. The first full match sets the target. Each unique electrical section needs one declaration. Provide actual copper and laminate data from the fabricator. The two interior layers next to a split supply require a local return-path assessment before applying a two-plane width. JLC's guide gives separate finished-foil, mask and etch values and material-specific permittivities. [JLCPCB impedance guide](https://jlcpcb.com/help/article/user-guide-to-the-jlcpcb-impedance-calculator)

## How widths and fields are calculated

The solver uses triangular linear finite elements for the two-dimensional electrostatic boundary-value problem. The grid follows the etched sidewalls, copper thickness, dielectric interfaces and mask heights. An electric wall through a symmetric differential pair sets odd-mode excitation. A magnetic wall halves a single-ended domain. From loaded capacitance and vacuum capacitance per metre it obtains propagation time and characteristic impedance. A homogeneous centered strip with vanishing copper thickness has an independent elliptic-integral solution. The native tests compare that solution, verify convergence and compare the unmasked exterior trace against the existing CEC microstrip calculator. [Stripline conformal mapping](https://courses.egr.uh.edu/ECE/ECE5317/Class%20Notes/Notes%2010%205317-6351%20Waveguiding%20Structures%20Part%205%20%28Planar%20Transmission%20Lines%29.pdf)

Width synthesis searches the actual width grid for each permitted pair gap. It returns the smallest occupied span that meets the declared design band. When the limits make a target infeasible the result includes the closest candidate and a false `within_design_band` flag. Sensitivity re-solves the selected geometry on a finer mesh and with a wider field box. It also runs the explicitly supplied thickness, dielectric and etch scenarios. A user-defined scenario represents an engineering assumption until the fabricator supplies its process limits.

## Inspect native copper

Save the filled board before running `audit`. The tool uses the stack stored in `setup/stackup`, measurements of native straight and circular tracks, and private copies of KiCad's filled polygons. It decodes bridges into actual holes. Projecting the trace centerline onto those polygons finds reference-plane openings even when the track endpoints both have ground underneath. The tool cross-checks the midpoint of each reported gap longer than 5 µm using KiCad's native filled-area query. The report contains each affected track UUID and coordinates. It distinguishes openings in one assigned reference from openings on all of them. A supply net, isolated same-net pads and return vias are outside this plane-only metric. Adjacent primitives can share a physical opening.

The audit samples actual pair spacing along the native curves. It checks local tangent alignment, relative width and whether the potential mate really lies beside the trace. Crossing and fanout portions receive the `transition` category. Widely separated legs use twice the isolated single-ended impedance as a differential-equivalent design target. The interpolation grid for coupled spacing is geometric with a 1.14 ratio between adjacent field solves. The default longitudinal sampling interval is 0.25 mm, and arcs use a maximum 0.001 mm chord error. `--sample-mm` and `--mesh-mm` change the routing and field resolutions. The reported impedance range covers sections with matching native laminate and copper geometry and projected copper on all assigned planes. Classification by centerline excludes lateral field/fringing effects at plane edges. Finite-conductivity loss, plating roughness, launch/via fields, connector models, and coupling to other traces need independent channel modelling or measurement. Coupons confirm the pressed stack.

## Measure loop area, pair spacing and folds

`geometry` joins native straight and circular traces into same-layer, same-net chains. Its 0.002 mm endpoint tolerance accommodates the nanometre-scale changes in coordinates that can appear when KiCad saves an arc. It pairs P/N components by the least total endpoint distance. Each unmatched branch is counted explicitly. For a fanout with several disconnected or branched components, inspect the pairings against their physical pad/via endpoints.

Each P/N loop uses straight closures between corresponding endpoints on that layer. The signed area exposes orientation. The unsigned area sums the physical area of each winding-counted lobe, so a figure-eight cannot cancel itself. The projection is geometric. Current distribution, layer-transition loop area and inductance require an electromagnetic model. The bidirectional mean and 95th-percentile distance use the nearest location on the opposite conductor. The report also gives the peak location and the length where the P/N paths are both side by side and within a chosen multiple of the synthesized center pitch. Reported over-limit length sums the two conductors. Longitudinal offset, crossing and pad/launch spreading all affect these measures.

`--min-fold-gap-mm` sets the same-net copper edge spacing below which parallel or antiparallel sections of a tuning fold should be reviewed. `--fold-skip-mm` excludes neighboring points along a normal bend. The default sampling pitch is 0.08 mm, so reduce it when examining a short spatial period. Each exposed station contributes its length once, even if multiple nearby limbs qualify. Distance and overlap are geometry proxies for self-coupling. The propagation change caused by a dense accordion requires a coupled-field transient model or a measured coupon.

For each signal via the tool reads the native connected copper layers and finds a GND barrel spanning their named reference layers. It reports the distance, XY and KiCad identifier. Physical proximity alone does not establish a low-inductance return through a plane split. Use the filled-plane audit alongside the transition table.

The topology report directly queries KiCad for touching tracks, pads and vias. It contracts connected same-layer copper and finds independent cycles through different plated barrels. This catches a dogbone that touches the connector-side via in the middle of its length and creates a parallel path around the planned stripline. It also lists branch nodes and barrels touching at most one planar island. Evaluate those findings against the intended circuit topology. Planar loops entirely on one foil and transmission-line behavior inside pad or via bodies require a separate check.

`cec_hf_pair_geometry.pair_cost` exposes the same measurements to a routing search. Its objective is the unsigned enclosed area plus explicit weights for off-pitch conductor length, same-net fold exposure, total conductor length and peak separation. The caller can change all four weights and the pitch multiplier. These are layout priorities with dimensions of length, set by the designer. Timing, manufacturability and return-plane continuity require their own constraints.

`fold` tries the permitted straight-window spans and a configurable number of periods. It solves four tangent circular arcs per period. When the required added length exceeds the quarter-circle regime, it adds parallel straight limbs. It enforces the minimum bend radius, maximum lateral excursion and edge spacing between opposing deep-fold limbs. The feasible choice with the smallest copper envelope includes each native-compatible three-point arc or straight line in local millimetres, the physical length and the achieved limb pitch. Rotate, reflect and translate the path onto the board, run native DRC, then recheck its neighboring conductors and package-inclusive delay. The synthesis assumes ideal geometry and does not predict delay loss from mutual coupling.

## Curved fanouts and branches

`hf_corner` accepts one or more three-point corners and emits native line and three-point arc records in `corners.json`. For example, save this profile as `corner.json` and run `node scripts/cec-mcp-host.mjs board run hf_corner --json '{"profile":"corner.json"}'` from a configured workspace. Choose the layer, width and pitch from the section model for your board.

```json
{"corners":[{"name":"clock exit","points_mm":[[2,4],[5,4],[6,5]],"nets":["CLK_P","CLK_N"],"layer":"In2.Cu","width_mm":0.125,"pitch_mm":0.230,"radius_mm":0.9,"min_inner_radius_mm":0.5}]}
```

The points follow incoming-to-outgoing travel. Nets are ordered by increasing signed left offset in the supplied XY coordinates. A single net needs no pitch. Records store native widths and points in integer nanometres. Insert the records in the matching copper span of a private candidate and keep neighboring trims disjoint. The output includes centerline radii and per-conductor lengths. It assumes the supplied centerline and endpoints are available on the intended layer.

For an existing route, run `route_bends` before and after editing the same set of nets. Supply the native board path and, optionally, a `net_regex`. The detailed `bends.json` identifies nets, layers, positions and native trace IDs. A free two-leg join has a **turn** of 0° when tangent. A pad, via or tee has a **departure angle** of 180° between opposite outgoing rays. A via can have different departures on different layers. A pad can collect connections at several positions on its land. `departure_review_deg` selects the included angles to review (default 60°). An angle alone cannot establish electrical performance.

For a turn of θ and selected centerline radius R, trim each adjoining straight by R tan(θ/2) and join the tangent points with a native arc. Verify that both trims fit, including trims made for the next bend. Inspect the printed land when a reported turn lies beside a via. An off-center joint can be fully inside the plated annulus. Record exposed bends separately from corners covered by pads or annuli. For a signal via, count the foils with actual pad, track or filled-plane contact. Before removing a power or return via, compare distribution or return paths on the refilled candidate.

When a plated hole constrains a corner, check the clearance to its barrel and to the annulus on the actual routing layer. An inside fillet can cut into that clearance. Move the bend a short distance away from the hole and join both incident traces with tangent arcs. Preserve the trace width and the pair spacing through the bend. Remeasure the full pin-to-pin path, including package and barrel delay, after the copper pours have been refilled.

For two vias that take a signal off a layer and then return it to that layer, follow the route through both vias to the nearest fixed pads, branches or changes in trace width. Test a curved connection on the original layer against nearby copper, holes and return planes. If the replacement passes, check the resulting pad connectivity and the timing of the whole bus. Short same-net track ends can be removed when the refilled layout preserves every intended pad connection. Measure any change to a high-current supply or return path before accepting a similar edit on a power net.


When adding tuned copper in successive passes, allocate new primitive IDs against every ID already on that board. Check that every planned addition survives a native save and reload, and compare the full endpoint-to-endpoint route. A tuning loop that touches the same plated land twice can be electrically bypassed across the land.

For a pair of center pitch p, the concentric radii are R − p/2 and R + p/2. The outer conductor gains p × θ of length relative to the inner, with θ in radians. Inspect the smaller radius, the actual copper edge gap and both fanout transitions. Use `bus_spine` for common bends and `hf_return_cap` for a coupled reversal. If there is too little straight run, open the corridor or move the bend. Save the native revision and rerun geometry, fill, reference-plane, endpoint timing and DRC checks.

At a fork, trace the driver, both destinations and return path. Keep point-to-point lanes continuous. For a required multidrop bus, preserve the specified ordering and termination and judge the branch electrical length against driver rise time. Examine pad and via launches and any unused via barrel separately. A bypass fork calls for a short, wide connection to the capacitor and a local return to the corresponding ground. Removing a redundant copper detour can improve the loop more than rounding it. For an example of interface-specific routing guidance, see [TI's high-speed layout guide](https://www.ti.com/lit/an/scaa082a/scaa082a.pdf).

## Follow a branch beyond its root

An `acute_branch_junction` row in `route-craft.json` measures the opening between the actual departures. Its `rework` field gives the minimum opening, the incident endpoint coordinates and the route to review. Trace those endpoints to the physical anchors before moving the tee. Use tangent curves where space permits and verify the entire fork after the edit.

The optional fork audit follows every selected pair of same-net departures on the same copper layer to the next pad, flashed via, branch or track end. It splits continuous native tracks and arcs analytically for graph traversal at recognized tee locations. It measures trace copper with each piece's actual width and bounded-error arc contours. A pad or a via includes its native land in the root region.

```sh
node scripts/cec-mcp-host.mjs board run route_bends --json '{"board":"module/V7-SOM.kicad_pcb","net_regex":"^BOOT_M2$","fork_overlap":true,"root_overlap_mm":1.0}'
```

Open `fork-overlap.json` in the returned run directory. For each pair, the two contact-interval lists give distances along the corresponding arms. `common_launch_mm` measures shared running length beyond the free root or the edge of its land. `downstream_centerline_crossings_mm` gives later intersection coordinates, including a later registered rejoin. A separate patch of shared metal can also form between wider traces whose centerlines never intersect. The report includes the source SHA-256, native UUIDs, widths and endpoint types. Removing `net_regex` includes the entire board.

The default 1 mm common-launch filter is adjustable. The full measured intervals, including normal root copper, are retained at every setting. For each flagged pair, `native_copper_context` identifies its intersections with flashed same-net pads and via lands, their drilled holes and current filled zones. It gives the footprint contact or native UUID and the trace-overlap area outside those objects. A stale or unfilled zone is identified in the record. A single path returning to the same land is recorded once as a physical connection. Check the net function and actual current paths, especially when reviewing redundant supply feeds. Assess edge rate, impedance and reflections separately using the channel model.

## Make a coupled tangent return

`python scripts/cec_hf_channel.py return-cap --center-mm 0 0 --heading-deg 37 --center-radius-mm 0.52 --stem-mm 0.82 --width-mm 0.125 --edge-gap-mm 0.105 --min-inner-radius-mm 0.24 --min-return-gap-mm 0.46 --output cap.json` emits native-compatible straight and three-point arc coordinates for two conductors. The bundle has a 0.230 mm center pitch and turns 180 degrees with tangent straight stems. The heading is the incoming travel direction, measured counterclockwise in the supplied XY coordinates. Assign the left-hand incoming conductor to the inner radius. Flipping the coordinates across that heading gives a right-hand turn.

The inside and outside conductors in this example differ by π × 0.230 mm around the turn. Account for the opposite bends elsewhere in the complete path and verify package-inclusive flight at the receiver. The nearest opposing edge between the returning bundles is 2 × center radius − center pitch − trace width, which is 0.685 mm here. The specified minimum return gap and inner radius are enforced. Check both approach corridors, antipads, return paths and high-speed clearance on the populated layout. The CLI defines only the cap and stems.

## Calculate delay compensation

Provide CSV columns `group,member,board_ps,package_min_ps,package_max_ps,external_min_ps,external_max_ps,tuning_ps_per_mm,tolerance_ps`. `board_ps` is a measured or extracted pin-to-endpoint PCB delay, including the portion of each via actually traversed. External terms can include DIMM or carrier travel. Enter explicit zeros for a module-boundary comparison. Match each row's tuning rate to the layer and cross-section where extra copper can be added. A group uses a common tolerance between all distinct members. Different constraints can be analysed in separate groups.

`tune` computes independent worst-case skew and the minimum additive delay needed at each member. It reports infeasible package or external uncertainty even when nominal lengths match perfectly. The output gives additional physical length to route and recheck in KiCad. Multiple groups sharing conductors require a joint layout decision before editing the master. Via stubs, dielectric production tolerance, jig and connector skew need separate allowance in the timing budget.
### Repair an acute native fork

Run `cec-board run route_junction_repair` or the matching MCP operation on the nets whose schematic topology permits a fork. Give the search an arm length allowance from the applicable timing budget.

```json
{
  "board": "module/V7-SOM.kicad_pcb",
  "net_regex": "^REC_SPI_CS_N$",
  "minimum_opening_deg": 110,
  "anchor_reach_mm": 1.75,
  "max_shift_mm": 0.8,
  "max_arm_delta_mm": 0.6
}
```

The repair walks the same-foil arms to their retained attachments, tests a new split location and fits a straight departure and tangent arcs on each arm. It keeps the original foil and trace widths on the rebuilt span. `junction-repair.json` records the old and new openings, retained contacts, per-arm length changes, and forks requiring further review. The operation writes a separate project copy and compares native DRC and connectivity. Inspect `state` and `introduced` before checkpointing the candidate. Use `route_bends`, `hf_audit`, and the interface timing profile after loading the saved board.
