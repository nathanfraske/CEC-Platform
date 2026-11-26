# Timing groups of differential lanes

`scripts/cec_lane_groups.py` calculates copper delay between terminals, per-lane P/N phase, package-aware lane-to-lane skew, and data-to-forwarded-clock timing. It accepts native flight reports for the same board SHA-256. Each leg supplies its traced conductor and barrel delay, package extrema, terminal coordinates or identifiers, connectivity and cycle count. A missing package interval preserves the board-only result. An open or branched cyclic path leaves that group’s timing unqualified.

```sh
python3 scripts/cec_lane_groups.py groups.json pcie-flight.json fabric-flight.json \
    --output group-timing.json --csv per-lane.csv
```

A group contains lanes carrying signals together in one direction. Use separate groups for the transmit and receive sides of a PCIe link. For a forwarded-clock interface, include that clock in the group and name it explicitly. This minimal example assumes two data pairs and one clock. All budgets are in picoseconds.

```json
{
  "groups": [
    {
      "name": "camera",
      "lanes": ["DATA0", "DATA1", "CLOCK"],
      "clock": "CLOCK",
      "budget_scope": "independent_spread_ps",
      "budget_ps": 100,
      "clock_budget_ps": 65
    }
  ],
  "contact_model": {
    "name": "example nominal mate and independent sensitivity",
    "default": {"min_ps": 70, "nominal_ps": 75, "max_ps": 80},
    "per_lane": {"CLOCK": {"min_ps": 73, "nominal_ps": 74, "max_ps": 75}}
  }
}
```

The lane center is the average of the two polarities. Its nominal delay is the board traversal plus the mean of the two package centers. For the upper bound on each lane, both package delays take their maxima. To obtain the lower bound they both take their minima. A group spread takes the largest possible difference between **distinct** lanes. The signed data-to-clock interval pairs the data minimum with the clock maximum and the data maximum with the clock minimum. P/N skew within one lane uses its own positive and negative bounds.

An optional connector model adds an independently supplied *differential-center* interval to each lane. Its data-to-clock and inter-lane results appear under the `carrier_` fields. The connector can add different delays to the P and N paths. Characterizing that effect requires individual-conductor measurements or a suitable mixed-mode multiport model. Populate the connector interval, fabric clock phase, carrier routing, receiver aperture and device timing from the application before using these outputs for eye or clock-domain closure.
