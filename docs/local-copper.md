# Local power copper and duplicate paths

Use `copper_refine` through the cec-board MCP service or CLI. The command reads the saved native board. Without a plan it only writes a report. A full `bulk_receive` also runs the audit on its independently refilled copy and includes the findings in the repair queue. Look for `local-copper.json` and `trace_loops`.

```sh
node scripts/cec-mcp-host.mjs board run copper_refine --json '{"board":"Module.kicad_pcb"}'
node scripts/cec-mcp-host.mjs board run copper_refine --json '{"board":"Module.kicad_pcb","plan":"selected.json"}'
```

Keep the project, design rules and `pcb-intent.json` beside the board. Check the net roles in `connections` first. A zone boundary limits where KiCad can fill. A legal feed can bridge a concavity with a thin track even while the polygon stops well short of the outer land. A different net can split a zone into a working field and a spur with only one contact. Neither shape requires a ratsnest error.

## Read the evidence

| Evidence | Question to answer |
| --- | --- |
| `open_power_shoulder` | Would broadening the solid supply or return landing remove a narrow last link? The report measures missing copper between local terminals and groups overlapping probes by feed. |
| `open_pour_notch` | Is this small open bay between the lips of an authored contour useful? This screen also runs without a feed. It leaves purposeful setbacks and manual repairs for review. |
| `one_via_pour_lobe` | Is there a single via under the fill with no other same-layer terminal, trace or touching same-net zone? Check the other layers and the return path. An isolated shape on one foil may be electrically live. |
| `loops` | Does a planar pocket in the trace, arc and land union represent a duplicate path? Check its saved fill, any parallel current sharing, timing, Kelvin or shielding role, and all branch terminals. A possible straight line only describes geometry. |
| `loops[].via_recontacts` | Does a separate approach meet the plated ring away from the intended launch? Check for bypassed length tuning. The annular test subtracts the drill and requires a distinct contact whose traces miss the barrel center. A single centered trace crossing a bore does not qualify. |

Select distinct enabled `layers` or leave the key out for all copper layers. Default contact reach and local bay span are 2 mm (`span_mm`), minimum open depth and mouth 0.10 mm (`depth_mm`), and minimum opportunity area 0.025 mm² (`area_mm2`). Obstacle screening takes the greater of the local zone clearance and `clearance_mm` (default 0.15 mm). All are positive review parameters. The pass uses solid power, bypass, return and guard fields, skips internal antipads and tests adjacent copper and zone keepouts. It cannot infer prohibited changes from circuit function alone. Boards with missing intent can still expose topological loops or lobes. They cannot use the edit path without declared roles. Invalid or stale fills leave the audit incomplete.

## Stage a change

Copy the input digest and native identifiers from the report. Supply a JSON object like the following and replace all placeholders. Choose actions independently. The array can hold a coordinated batch.

```json
{
  "board_sha256": "<input board digest>",
  "actions": [
    {"kind":"expand","net":"Rail","roles":["power"],"layer":"B.Cu","zone":"<zone>","feed":"<trace>"},
    {"kind":"trim_lobe","net":"Rail","roles":["power"],"layer":"In7.Cu","zone":"<zone>","via":"<via>"},
    {"kind":"single_span","net":"Ref","roles":["sense"],"layer":"B.Cu","seed":"<loop track>","width_mm":0.3}
  ]
}
```

* Match **all** roles. Expansion consumes a selected straight feed and adds a local envelope around its contacts. Only select a solid unlocked, single-layer zone with one authored outline. Thermal spokes, explicit cutouts and keepouts require separate review.
* Trimming needs a split field with a separable fragment. It retains the via. The postcheck counts remaining flashed contacts on other foils. A via with only one remaining contact fails the check. A ground stub may still serve a shield or return function.
* A single span is limited to sense, low-speed and control roles. The tool collects the entire physically connected route group, tests every tap, checks locks and requires a shorter line. An optional `pad_offsets_mm` object maps an endpoint pad such as `U1.6` to an in-pad displacement `[dx,dy]` in board coordinates. Check the resulting analog path at the intended bandwidth.
* `private_candidate` requires native refill, clean DRC, connectivity, a complete post-audit and support for each selected change. Read `checks`, `changes`, `after` and the actual newly filled copper. A failed check leaves a private result for inspection. No candidate replaces the input or grants release authority.

Compare CAM, mask, plated bores, local path cross sections, return projection, reference timing, rail and thermal budgets as applicable. Bind the chosen candidate to a new checkpoint and use `bulk_receive`. The tests in `tests/test_local_copper.py` include a case where the ratsnest clears but the barrel loses its second foil.
