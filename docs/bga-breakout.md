# Mechanical through-via BGA breakout

`scripts/cec_bga_breakout.py` places plated through-via dogbones on a native KiCad board. It reads both assembled faces, numbered ball lands, drilled holes and slots, flashed inner lands, copper tracks and arcs, ruled-out regions, component copper graphics, and the actual board outline. It writes a separate editable candidate and a report with one row for every numbered ball.

## Use

Run under KiCad 10's Python with NumPy and Shapely 2. Supply the original board and its project and custom rules together. Put matching project files and libraries beside the output when running native parity or refill. The project and local layer rules determine the verified clearances. The policy specifies the fabrication geometry and escape widths in millimetres.

```sh
/usr/bin/python3 scripts/cec_bga_breakout.py source/module.kicad_pcb U1 \
  --mode place --policy escape.json --out trial/module.kicad_pcb \
  --report trial/balls.json --drc-report trial/drc.json --schematic-parity \
  --anchors-csv trial/anchors.csv --pairs-csv trial/pair-launches.csv
```

```json
{
  "diameter_mm": 0.45,
  "drill_mm": 0.25,
  "reach_mm": 3.0,
  "default_width_mm": 0.17,
  "width_by_class_mm": {"DDR40": 0.225, "PCIE85": 0.130},
  "pair_suffixes": [["_P", "_N"]],
  "pair_perturbation_mm": 0.12,
  "direct_plane_nets": ["GND"],
  "share_return_radius_mm": 1.45,
  "max_additional_balls_per_via": 1,
  "channel_grid_mm": 0.10,
  "minimum_bend_radius_mm": 0.18,
  "fine_direct_radius_mm": 1.8
}
```

Choose widths for the intended cross-section and rail current. Use `width_by_ball_mm` for explicit local overrides. `priority_balls` accepts an ordered list of pins when a blocked pin has only one viable corridor. `protect_zone_names` reserves selected named supply islands against new foreign barrels. Other normal fills receive antipads during KiCad refill. The fixed-copper search uses native outward polygonization with a 0.5 µm approximation target and a 1.5 µm comparison guard. The report identifies irregular fixed primitives that required a conservative convex hull.

`preferred_sites_by_ball` supplies board-coordinate candidates in millimetres. Each candidate undergoes the same clearance, drill and outline checks. To reconnect a pad to an existing through barrel, give `fixed_entries_by_ball` its identity and exact native center, for example `{"A1":{"via_uuid":"…","xy_mm":[32.5,41.0]}}`. A changed center or net fails verification. Supply the actual escape master and all existing connector traces, including opposing-side lands and any already routed inner pairs.

## Loop area and reference transitions

For a differential launch, the tool samples both trace centerlines at the same fractional distance between the ball and via. It reports ball pitch, via pitch, minimum, maximum and mean sampled P/N center spacing, and surface length difference. The local area proxy in mm² is the mean spacing multiplied by the mean surface length of both conductors. It captures a wide fan-out even when lateral P/N lengths match exactly. The saved-board report resamples native lines and circular arcs at 33 positions per conductor. An in-pad pair has zero surface area proxy and retains its finite via pitch.

Placement first enforces the allowed length difference and physical clearance. It then scores area proxy divided by ball pitch, mean escape length, via pitch, differential length change and the larger distance from a signal barrel to a real return barrel. The mean escape length enters at half weight. `via_pitch_weight`, `skew_weight` and `return_distance_weight` default to 0.5, 2.0 and 0.2. Single-ended candidates also favor a closer return. `return_nets` defaults to `["GND"]`. On a fresh field, `reserve_open_ground_first` can reserve accessible return vias before signal placement. The report independently finds the closest physical plated return at each signal after saving the candidate.

For matched pairs and explicit `point_to_point_nets`, a new dogbone must clear other same-net vias between its source and its nominated landing. A new through barrel must also clear pre-existing same-net copper on the opposing face. A same-net cap via can otherwise tap the surface trace halfway to its intended launch, making an unintended parallel path when the inner route is added. Native reports inventory these surface-to-via contacts on an existing board. `allow_same_net_taps` names intentionally branched nets. `only_balls` limits an incremental operation to the listed numbered pads, including pads of a connector or service IC.

These are local geometric measures. Through-barrel inductance, below-surface reference changes, the final plane connections, package delay and coupling across the complete link need separate verification. A ground barrel can appear geometrically close while its intended plane connection is open. Inspect the final native fill, DRC and stackup before assigning SI credit.

## Placement and conversion

- **Place** preserves existing series escapes and places new ones on unescaped pads. A direct via can sit in the ball land when the fabrication process supports filled and capped via-in-pad. A blocked direct connection triggers local channel search through the ball field. The resulting tracks use straight and tangent circular primitives. The solver selects both polarities of an identified pair together and measures their difference in lateral escape length. A nonzero lead or change of layer needs the project’s impedance, stub, reference-current and package-flight checks.
- **Collapse** retains completed mechanical escapes and tries to replace a laser entry with a through barrel. It can extend a buried barrel, share a local mechanical return or shorten a straight internal endpoint along its existing tangent. The report lists each retired track and via UUID. It preserves unresolved stages in the candidate. Named ground sharing bounds the pad-to-via lead and limits the number of additional balls using a barrel.
- **Native evidence** traces every claimed local escape from the numbered pad to the reported through-via UUID in the saved copper. The report records native versus predicted length error, unassigned balls, unavailable sites, unresolved pairs and optional DRC counts. Open ends and unconnected items on a fresh breakout identify the remaining board routing. Check filled plane continuity, voltage drop, current concentration, return distances, signal flight, and fabrication rules on the completed board.

The search is deterministic for a given source, policy and candidate ordering. An unavailable site describes the tested search space. A modified placement, a reserved early escape, a different mechanical drill or a revised layer assignment can yield a different result.

Use `shared_nets` to permit qualified same-net landing reuse and `share_via_through_pad_nets` to permit a same-net surface pad with a verified path to a through barrel. The latter enforces the total traced distance in `share_return_radius_mm`. Power-rail sharing requires separate current and spreading-inductance review. `comparison_guard_mm` can be increased for process margin. Its lower bound is 1 µm; every final candidate still requires native DRC.
