# Trace a ground return and estimate a closed loop

Use this screen to ask where a particular receiver can send current back to its source on the saved board. First check whether there is a continuous, finite-width path. Then, if the package, connector and series links are modeled, estimate the magnetic inductance of **one specified loop**. This is a single-ended excitation. For a differential signal it describes only the selected leg returning on ground. It cannot supply mixed-mode inductance, pair delay, plane current sharing or a release verdict.

## Run the check

For a filled and capped via at a pad center, examine `ground.terminal_adjustments`. A projection that rounds outside an eroded sheet by at most 1e-12 mm can move at most 2 nm into the same contact polygon. The solver records the miss and displacement. Pad, drill, cap, board and ribbon containment checks still apply. An ambiguous landing stays unresolved.

Add `return_loops` alongside `connections` in [board intent](pcb-intent.md). The key defaults to the connection ID. `board_intent` binds the inputs after a private refill. `bulk_receive` runs the same check on the captured revision, including trial comparisons. Inspect `return_loops` in `design-intent.json`. Both an unmeasured loop and an exceeded budget enter the repair queue.

To investigate the exact saved fills without refilling, supply the same file or a smaller input with the selected `connections` and `return_loops`. Use `board_return_loops` through MCP or the CLI. The Python entry point accepts a new output filename. Add `--mesh-levels 3` to raise the minimum on every loop without changing the profile.

~~~sh
node scripts/cec-mcp-host.mjs board run board_return_loops --json '{"board":"board.kicad_pcb","profile":"pcb-intent.json"}'
PYTHONPATH=src:scripts .venv/bin/python -m cec_toolkit.return_loops --board board.kicad_pcb --profile loops.json --output saved-loops.json
~~~

This example matches the four-layer coupon in [the regression tests](../tests/test_return_loops.py). The component geometry is illustrative. Use pad selectors from `terminal-inventory.json`. Each launch requires a distinct return pad on the populated source or receiver footprint.

~~~json
{
  "connections": {
    "line": {"net":"S","role":"signal","source":["TX.1"],"sink":["RX.1"]}
  },
  "return_loops": {
    "line": {
      "return_net":"R", "source_return":"TX.2", "sink_return":"RX.2",
      "return_width_mm":0.06, "corridor_mm":3, "tolerance_fraction":0.05,
      "source_closure":{"points_mm":[],"radius_mm":0.025,"basis":"Straight source link on the test coupon"},
      "sink_closure":{"points_mm":[],"radius_mm":0.025,"basis":"Straight receiver link on the test coupon"},
      "max_loop_nH":20
    }
  }
}
~~~

* For a connectivity-only run, omit the launch models. Read `native_ground_continuity`, `ground_path_verified`, `ground` and the ordered segments. The result retains `missing_launch_closure` and a null total.
* `points_mm` contains only interior XYZ waypoints. Native pad centers at their foil midplanes supply both ends. XY uses board coordinates. Z increases into the board from the outer face of the first foil. A direct chord needs an explicit empty list, a positive equivalent wire radius and a documented basis. The receiver runs from signal to ground and the source runs from ground to signal.
* The default 0.06 mm return width is a modeled ribbon. The default 2.5 mm corridor bounds the search around the forward projection and anchor approaches. Change both to test the sensitivity of a design decision. A failed search can indicate insufficient corridor, landing area or width. It proves no global open.
* Set `mesh_levels` to 2 (default) or 3 per loop. The CLI can increase this setting. An optional `max_loop_nH` checks the largest estimate across all converged meshes. The reported `total_loop_nH` uses the finest mesh. Without a budget the tool makes no pass claim. Invocation success means that the report was produced.

## Cross a fitted series part

Use the [ordered signal link convention](pcb-intent.md#compare-connector-orientations). A loop with `steps` can have its own name. Adjacent bare legs must meet the exact entry and exit pads of one populated device with its value pinned in `components`. The following example replaces the direct connection above. Keep the two end closures when requesting a total.

~~~json
{
  "connections": {
    "line":{"net":"S","role":"signal","source":["TX.1"],"sink":["C7.1"]},
    "out":{"net":"S2","role":"signal","source":["C7.2"],"sink":["RX.1"]}
  },
  "components":{"C7":"100n"},
  "signal_links":{"coupler":{"from":"C7.1","to":"C7.2","basis":"Fitted AC coupling capacitor"}},
  "return_loops": {
    "lane": {
      "steps":["line",{"link":"coupler"},"out"],
      "return_net":"R","source_return":"TX.2","sink_return":"RX.2",
      "link_models":{"coupler":{"points_mm":[[10,5,-0.2]],"radius_mm":0.025,"basis":"Illustrative mounted current path"}}
    }
  }
}
~~~

Each link model goes from the entry pad to the exit pad. A missing model or unpopulated part withholds the total. A capacitor model represents a prescribed AC current trajectory only. It grants no bare continuity and provides no capacitance, ESR or package delay. The standalone subset may examine a single leg. Full differential intent still requires pair budgets. A `differential_leg_to_ground` result has `mixed_mode: false`. Adding the two legs omits their mutual coupling.

## Read the evidence

1. The forward path uses the unique native pad-to-pad centerline, with actual arc geometry, land access and the traversed plated depth. The [nonlocal overlap check](pcb-review.md#distinguishing-local-fillets-from-tuning-shortcuts) can refuse timing and inductance even when native continuity passes.
2. The return uses all enabled foils on the specified net. The mesh intersects saved filled metal, tracks, arcs and flashed lands with the board outline and subtracts drilled holes and slots. It erodes each sheet by the modeled half-width with a numerical guard. Each lateral route is checked again against the original drilled sheet, including its distance to every boundary. Layer changes require a common through barrel with a supported annular station on each participating foil. Independent plane islands cannot exchange current by proximity.
3. Constrained triangles provide connected routes around obstacles. Projection samples and lateral offsets improve the path near the signal. Search cost is edge length times one plus the mean distance to the three-dimensional signal path divided by 0.25 mm. This heuristic favors nearby return copper. A selected route represents one admissible current distribution. Unused parallel foils may change the physical distribution.
4. Review `ground.via_transitions`, the foil names and the direction of `segments`. Intermediate flashes on a continuous barrel incur no extra radial trips. The model replaces a uniform barrel wall by its axis with radial access on the entry and exit foils. It uses surface signal and return terminals, native stack thicknesses and simple through drills. Partial or post-machined barrels, stale fills and unsupported geometry can prevent an estimate. Plated component holes are removed from the sheet and do not serve as modeled return stitches.
5. Compare `coarse_ground` with `ground`. The second mesh adds two crossing stations per triangle edge and halves the maximum projection spacing from 0.2 to 0.1 mm. The optional third mesh retains those crossings, adds the outer eighths and halves the interval again to 0.05 mm. Each completed `mesh_runs` entry preserves the via sequence, layer transfers and path coordinates. A failed search identifies the first missing level. The first two levels each allow 600,000 nodes and the third allows 1,100,000.
6. Inspect `mesh_comparisons` for all pairs of completed meshes. Every pair must use identical ordered via transfers. Changes in return length and loop inductance between any two levels, and both successive quadrature changes on each mesh, must all meet `tolerance_fraction` (default 5%, maximum 10%). A changed via leaves the total null even if the last two meshes agree. Intermediate numbers are diagnostic only. Keep anchors, width, corridor, models and profile identical for before-and-after replays.

## Magnetic approximation

The solver integrates a directed, closed filament in free space. With distances in mm the regularized Neumann sum gives nH.

~~~text
L = 0.1 sum(i,j) integral_i integral_j (dl_i dot dl_j) / sqrt(|r_i - r_j|² + g_i g_j)
~~~

The regularizer uses the geometric mean distance within each conductor. For a rectangular strip the code averages the logarithm of the distance between two uniformly distributed points in its width and thickness. For a round wire with uniform current it uses radius times exp(−1/4). For a thin cylindrical barrel wall it uses the bore radius. The geometric product for unequal sections and the transitions at corners are engineering approximations. The uniform-section basis comes from [Hurwitz, Landreman and Antonsen on circular conductors](https://arxiv.org/abs/2310.09313) and [Landreman, Hurwitz and Antonsen on rectangular conductors](https://arxiv.org/abs/2310.12087). Their smooth, thin-conductor assumptions limit extrapolation to PCB corners, launches and nearby broad planes.

Straight self terms and the inner segment integral are analytic. Four-point Gauss integration on outer panels uses maximum panel lengths of 0.5, 0.25 and 0.125 mm. The symmetric partial matrix includes both directions of each mutual term. Sum all entries once. Opposing return currents normally cancel a substantial part of the forward contribution. The regression suite compares a uniform circular wire against the thin-loop formula and challenges missing closures, changing barrel choices, drills, splits and multiple reference foils.

Numerical agreement measures stability for these assumptions. It does not bound errors from unknown device geometry, skin and proximity effects, induced currents, plane spreading, dielectric displacement currents or wave propagation. For an absolute operating-frequency prediction, compare against a field model with the intended ports and measured hardware.
