# Exchanging tuned native copper

Use `scripts/cec_timed_copper.py` with the Python interpreter containing KiCad's `pcbnew` module. The exported JSON carries complete centerline geometry, including the midpoint of each three-point arc, widths in integer nanometres, native layer names and source/target signatures per net.

```sh
/usr/bin/python3 scripts/cec_timed_copper.py export before.kicad_pcb \
    tuned.kicad_pcb phase.json --net-regex 'DDR_DQS[0-7]_[PN]'
/usr/bin/python3 scripts/cec_timed_copper.py apply receiver.kicad_pcb \
    phase.json output/receiver.kicad_pcb --nets DDR_DQS3_P DDR_DQS3_N --refill
```

Export requires the same pad positions, sizes, rotations and named layers on the two boards. It rejects changes outside the selected nets and changes to vias. Apply accepts independently edited routing on unrelated nets. For each selected net it checks its pad signature and *all* of its source copper, which includes via coordinates, widths, drill, layer span and unused-pad policy. A net already carrying the target geometry is skipped. On success the tool reloads the saved board and verifies every selected net, every unaffected copper fingerprint and the pad signatures. The output uses a separate file or directory.

Run the destination project's normal zone fill, DRC, connectivity, package timing, reference-plane and impedance audits after applying a patch to a different revision. Replay verifies native shape identity. Electrical interaction with other changed nets remains a property of the destination board.
