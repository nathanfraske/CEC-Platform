from .spec import Tool, Param, file, board, profile, sections, guides

HF = "cec_hf_channel.py"
BUS = "cec_bus_timing.py"
OUTPUT = ("--output", "@report")
sample = Param(
    "sample_mm",
    "number",
    "Largest distance between measurement samples in millimetres.",
    True,
    minimum=0.000001,
)
filter_net = Param("net_regex", "string", "Regular expression for the requested nets.", True)
drc = Param("drc", "boolean", "Run native KiCad DRC on the separate candidate.", True)


def num(name, description):
    return Param(name, "number", description, minimum=0)


TOOLS = [
    Tool(
        "route_manhattan_audit",
        "routing",
        "Audit long diagonal trunks on explicitly selected low-speed nets and screen orthogonal alternatives without editing the board.",
        "cec_manhattan_audit.py",
        ("$board", "$profile", *OUTPUT),
        (board, file("profile", "Low-speed net allowlist and routing guard profile JSON.")),
    ),
    Tool(
        "bga_breakout",
        "routing",
        "Plan or write a native BGA escape using the actual ball map, process profile and pair groups.",
        "cec_bga_breakout.py",
        (
            "$board",
            "$footprint",
            "--policy",
            "$policy",
            "--out",
            "@board",
            "--report",
            "@report",
            "--anchors-csv",
            "@anchors.csv",
            "--pairs-csv",
            "@pairs.csv",
            "--mode:$mode",
        ),
        (
            board,
            Param("footprint", "string", "BGA reference designator."),
            file("policy", "Breakout and fabrication policy JSON."),
            Param(
                "mode",
                "string",
                "Place a new escape or collapse an existing fanout.",
                True,
                ("place", "collapse"),
            ),
        ),
    ),
    Tool(
        "hf_stack",
        "routing",
        "Read the native copper, dielectric and mask stack from a board.",
        HF,
        ("stack", "$board", *OUTPUT),
        (board,),
    ),
    Tool(
        "hf_synthesize",
        "routing",
        "Solve cross sections for width, gap, impedance and propagation delay on a specified stack.",
        HF,
        ("synthesize", "$profile", *OUTPUT),
        (profile,),
    ),
    Tool(
        "hf_sensitivity",
        "routing",
        "Sweep process and dielectric variation around selected field sections.",
        HF,
        ("sensitivity", "$profile", "$sections", *OUTPUT),
        (profile, sections),
    ),
    Tool(
        "hf_audit",
        "routing",
        "Measure routed widths and spacing against the actual filled reference planes and nominal field model.",
        HF,
        ("audit", "$board", "$profile", *OUTPUT, "--sample-mm:$sample_mm"),
        (board, profile, sample),
    ),
    Tool(
        "hf_geometry",
        "routing",
        "Measure differential coupling, separation, loops, vias, folded copper and topology on named nets.",
        HF,
        (
            "geometry",
            "$board",
            "$profile",
            "$sections",
            *OUTPUT,
            "--sample-mm:$sample_mm",
            "--net-regex:$net_regex",
        ),
        (board, profile, sections, sample, filter_net),
    ),
    Tool(
        "hf_corner",
        "routing",
        "Generate tangent native lines and concentric arcs for single signals, differential pairs or ordered buses.",
        "@curves.plan",
        params=(
            file(
                "profile",
                "Named three-point corners and scalar or ordered constant-pitch conductors.",
            ),
        ),
    ),
    Tool(
        "route_junction_repair",
        "routing",
        "Open acute same-foil forks with tangent copper while preserving their anchors and width. "
        "Writes a separate candidate and compares native clearance and connectivity.",
        "@junction_repair.run",
        params=(
            board,
            Param("net_regex", "string", "Route nets selected for this repair; use .* for all nets."),
            *(
                Param(n, "number", d, True, minimum=0)
                for n, d in (
                    ("review_angle_deg", "Review forks at or below this included angle. Default 60°."),
                    ("minimum_opening_deg", "Minimum included opening on the new fork. Default 90°."),
                    ("min_radius_mm", "Minimum centerline arc radius. Default 0.12 mm."),
                    ("anchor_reach_mm", "Distance to look along an arm for its preserved attachment. Default 2.5 mm."),
                    ("max_shift_mm", "Maximum movement of a free split. Default 0.75 mm."),
                    ("clearance_mm", "Additional candidate geometry clearance floor. Default 0.15 mm."),
                    ("via_bore_clearance_mm", "Via bore to copper clearance floor. Default 0.20 mm."),
                    ("pth_bore_clearance_mm", "Plated pad bore to copper clearance floor. Default 0.30 mm."),
                    ("max_arm_delta_mm", "Allowed absolute route length change per arm. Default 1 mm."),
                )
            ),
        ),
    ),
    Tool(
        "hf_return_cap",
        "routing",
        "Construct two concentric constant-pitch 180-degree return arcs with tangent stems.",
        HF,
        (
            "return-cap",
            "--center-radius-mm",
            "$radius_mm",
            "--stem-mm",
            "$stem_mm",
            "--width-mm",
            "$width_mm",
            "--edge-gap-mm",
            "$gap_mm",
            "--min-inner-radius-mm",
            "$inner_radius_mm",
            "--min-return-gap-mm",
            "$return_gap_mm",
            *OUTPUT,
        ),
        tuple(
            num(n, d)
            for n, d in (
                ("radius_mm", "Pair centerline turn radius."),
                ("stem_mm", "Tangent stem length."),
                ("width_mm", "Conductor width."),
                ("gap_mm", "Pair edge gap."),
                ("inner_radius_mm", "Minimum inside radius."),
                ("return_gap_mm", "Minimum clearance between opposite runs."),
            )
        ),
    ),
    Tool(
        "hf_fold",
        "routing",
        "Construct a tangent length correction inside an allocated tuning pocket.",
        HF,
        (
            "fold",
            "--added-mm",
            "$added_mm",
            "--span-mm",
            "$spans_mm",
            "--width-mm",
            "$width_mm",
            "--min-edge-gap-mm",
            "$gap_mm",
            "--min-radius-mm",
            "$radius_mm",
            "--max-amplitude-mm",
            "$amplitude_mm",
            *OUTPUT,
        ),
        (
            num("added_mm", "Required added conductor length."),
            Param("spans_mm", "numbers", "Candidate window lengths in mm."),
            num("width_mm", "Conductor width."),
            num("gap_mm", "Minimum edge gap."),
            num("radius_mm", "Minimum copper radius."),
            num("amplitude_mm", "Maximum fold amplitude."),
        ),
    ),
    Tool(
        "bus_plan",
        "timing",
        "Trace timed buses to named pads. Compare barrel and endpoint delays against clock or strobe. Screen same-leg folds and use profile self_coupling.sections for field and transient sensitivity.",
        BUS,
        ("plan", "$board", "$profile", "$sections", *OUTPUT),
        (board, profile, sections),
    ),
    Tool(
        "bus_allocate",
        "timing",
        "Write a separate KiCad timing candidate using assigned tuning windows on early bus members.",
        BUS,
        (
            "allocate",
            "$board",
            "$profile",
            "$sections",
            "$corridors",
            "--output-dir",
            "@dir",
            "?--drc:$drc",
        ),
        (
            board,
            profile,
            sections,
            file("corridors", "Allocated tuning areas and constraints."),
            drc,
        ),
        None,
    ),
    Tool(
        "bus_geometry",
        "timing",
        "Measure adjacent bus pitch, tangent agreement and filled reference copper along a guide.",
        BUS,
        ("geometry", "$board", "$profile", "$sections", "$guides", *OUTPUT),
        (board, profile, sections, guides),
    ),
    Tool(
        "bus_spine",
        "timing",
        "Author an ordered, tangent multi-lane bus on a new candidate and recheck its physical timing.",
        BUS,
        (
            "spine",
            "$board",
            "$profile",
            "$sections",
            "$guides",
            "--output-dir",
            "@dir",
            "?--drc:$drc",
            "?--keep-draft:$keep_draft",
        ),
        (
            board,
            profile,
            sections,
            guides,
            drc,
            Param(
                "keep_draft",
                "boolean",
                "Keep the board with explicit DRC findings for the next private edit.",
                True,
            ),
        ),
        None,
    ),
    Tool(
        "lane_groups",
        "timing",
        "Compare directional lanes, package P/N bounds, connector delays and data to forwarded clocks from same-board flight reports.",
        "cec_lane_groups.py",
        ("$groups", "$flights", *OUTPUT, "--csv", "@lanes.csv"),
        (
            file("groups", "Directional group definitions and connector model."),
            Param(
                "flights", "files", "One or more native flight reports bound to the same board SHA."
            ),
        ),
    ),
    Tool(
        "track_patch_export",
        "routing",
        "Export a per-net signed line/arc copper replacement between two native boards.",
        "cec_timed_copper.py",
        ("export", "$board", "$candidate", "@report", "--net-regex:$net_regex"),
        (board, file("candidate", "Routed donor board."), filter_net),
    ),
    Tool(
        "track_patch_apply",
        "routing",
        "Apply a guarded timed-copper patch to a fresh native candidate. Detect incompatible pad or copper geometry.",
        "cec_timed_copper.py",
        ("apply", "$board", "$patch", "@board", "--nets:$nets", "?--refill:$refill"),
        (
            board,
            file("patch", "Native timed-copper patch."),
            Param("nets", "strings", "Optional list of exact net names to apply.", True),
            Param("refill", "boolean", "Refill saved copper in the new board.", True),
        ),
        None,
    ),
    Tool(
        "differential_chain",
        "timing",
        "Trace both polarities through assigned series parts with explicit package intervals, physical pad continuity and P/N skew.",
        "@chains.measure",
        params=(board, profile, sections),
    ),
]
