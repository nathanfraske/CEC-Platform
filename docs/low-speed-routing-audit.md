# Low-speed Manhattan routing audit

Use this read-only audit to find long diagonal trunks on board-specific low-speed controls. Select the nets first using exact `net_names`, `net_classes` or full-match `net_patterns` in a JSON profile. The example covers Virtex-7 SoM straps, reset, status, presence and SPD management. Verify the selected nets and their requirements on the revision under review.

```sh
node scripts/cec-mcp-host.mjs board run route_manhattan_audit --json \
  '{"board":"/path/to/board.kicad_pcb","profile":"docs/examples/low-speed-routing/virtex7-som.json"}'
```

For a direct run, use the same Python environment as the KiCad fabrication audit.

```sh
python3 scripts/cec_manhattan_audit.py /path/to/board.kicad_pcb \
  docs/examples/low-speed-routing/virtex7-som.json --output /path/to/manhattan.json
```

The audit groups connected collinear tracks of one width into a trunk. It leaves short diagonal corners and native arcs out of the scan. The reports exclude recognized controlled-impedance and timed classes or groups, pair partners, clocks, memory signals, rails, Kelvin and switching nets. Use `protected_patterns` for any other timing-critical or analog connections. Review the reported inclusion and exclusion lists before using candidate coordinates.

`geometry_candidate` means at least one width- and layer-preserving alternative passed the configured length and nominal geometry checks on the saved files. The candidate keeps short leads at the original endpoints and bevels the right-angle turn with a short 45° segment. The checks cover the outline, native layer copper, bore clearance, track keepouts, saved foreign zone fills and incidental same-net contacts. The audit takes the more conservative numeric clearance across the profile, the board design settings and project rules. It records the source board and project hashes. `observation_only` includes the reasons that blocked these alternatives. A capacitor terminal in the local route corridor is protected from suggestion.

Tune `min_trunk_mm`, `retained_lead_mm`, `chamfer_mm`, `max_added_mm` and `max_added_fraction` to the design. The profile can also set `clearance_mm`, `via_hole_clearance_mm`, `pth_hole_clearance_mm` and `edge_clearance_mm`. Defaults are screening parameters. Apply any selected changes in a native bulk-edit revision and repeat zone refill, DRC and the applicable electrical or timing checks. Candidate coordinates have no release authority.
