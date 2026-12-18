# Three ways to connect BUS

These are synthetic KiCad 10 fixtures. Each board has a 20 × 12 mm outline, two front-side contacts, a 2 A BUS load and a request for continuous F.Cu fill with a 0.5 mm minimum neck. The external current return is outside this coupon. The examples omit trace, signal-reference and assembly requirements.

Open any of these boards in KiCad. Inspect the small horizontal separation near X = 10 mm. The two separated regions on the open board belong to the same named net.

| KiCad project | Electrical result | Shared F.Cu pour | Thermal screen |
| --- | --- | --- | --- |
| [Continuous foil](../../../tests/fixtures/pcb-review/solid/coupon.kicad_pcb) | Connected | Yes | PASS |
| [0.18 mm slot](../../../tests/fixtures/pcb-review/open/coupon.kicad_pcb) | One open | No | FAIL due to disconnected terminals |
| [Slot bridged by a 0.20 mm trace](../../../tests/fixtures/pcb-review/thin_link/coupon.kicad_pcb) | Connected | No | REVIEW due to changes in loss on finer grids |

## Reproduce

The three projects live in [the regression fixtures](../../../tests/fixtures/pcb-review/). The test runs the product sweep on disposable copies and requires exactly one open between the two BUS zones. It also runs each example through the standard board worker. Run it from the [toolkit checkout](../../../) with KiCad 10 on Linux.

```sh
.venv/bin/python -m pytest -q tests/test_pcb_review_examples.py
```

For an interactive pass, run the following two commands from the checkout. Replace the session and revision arguments with the values returned by the first command. Select `open` or `thin_link` in the path to try the other projects.

```sh
node scripts/cec-mcp-host.mjs board run bulk_begin --json '{"board":"tests/fixtures/pcb-review/solid/coupon.kicad_pcb","intent":"Review BUS"}'
node scripts/cec-mcp-host.mjs board run bulk_receive --json '{"session":"<session>","revision":"<revision>"}'
```

The session automatically captures the adjacent [operating mode](../../../tests/fixtures/pcb-review/solid/pcb-review-profile.json) and [required filled connection](../../../tests/fixtures/pcb-review/solid/pour-fill-profile.json). The receiver refills privately and returns links to `thermal-modes.json`, `pour-fill.json` and the repair queue. Check the measured `two_amp` verdict and the number of continuous connections. The command itself succeeds for all three designs.

The thermal solver uses a linear 15 W/(m² K) boundary at 25 °C, a 10 K screening limit and a 0.5 mm starting grid. These are fixture inputs. A low reported peak on the bridged board cannot establish convergence. The required common pour remains broken even though the trace provides a conductive path.

For a real design, [declare the operating and return paths](../../pcb-review.md), set justified budgets, and update the pad UUIDs before starting a new session. The synthetic limits do not qualify a product.
