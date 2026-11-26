"""MCP transport over exactly the direct tool vocabulary."""

from __future__ import annotations
import base64, contextlib, json, sys
from pathlib import Path
from cec_pipeline.legacy import ROOT, bootstrap

bootstrap()
import cec_suite_inspection as inspection
from . import geometry as design

from .identity import GATES, INSTRUCTIONS, require

_POINT = dict(
    type="array",
    items=dict(type="integer", minimum=-2000000000, maximum=2000000000),
    minItems=2,
    maxItems=2,
)
TOOL_PARAMETERS = {
    "boards": {},
    "inspect": {
        "board": {"type": "string"},
        "region_nm": {"type": ["array", "null"], "items": {"type": "integer"}},
        "limit": {"type": "integer", "minimum": 1},
        "references": dict(
            type=["array", "null"], items=dict(type="string")
        ),
        "nets": dict(type=["array", "null"], items=dict(type="string")),
    },
    "issues": {
        "board": dict(type="string"),
        "offset": dict(type="integer", minimum=0),
        "limit": dict(type="integer", minimum=1),
    },
    "check": {
        "job": {"type": "string"},
        "gate": {
            "type": "string",
            "enum": [
                *GATES,
                "current_pair",
                "kelvin_pair",
                "assembly_pair",
                "functional",
                "thermal",
                "bulk_fill", "bulk_power_material", "bulk_partitions", "bulk_bypass", "bulk_returns",
                "bulk_current_source", "bulk_current_candidate",
                "bulk_mechanical",
            ],
        },
    },
    "status": {"job": dict(type="string")},
    "validate": {"job": dict(type="string")},
    "campaign": {"limit": dict(type="integer", minimum=1, maximum=64)},
    "fork": {
        "job": dict(type="string"),
        "expected_candidate_sha256": dict(type="string"),
    },
    "grid": {
        "center_nm": _POINT,
        "rows": dict(type="integer", minimum=1),
        "columns": dict(type="integer", minimum=1),
        "pitch_nm": dict(type="integer", minimum=1, maximum=10000000),
    },
    "row": {
        "board": dict(type="string"),
        "references": dict(
            type="array",
            items=dict(type="string"),
            minItems=2,
            uniqueItems=True,
        ),
        "axis": dict(type="string", enum=["x", "y"]),
        "origin_nm": _POINT,
        "pitch_nm": dict(type="integer", minimum=1, maximum=50000000),
        "rotation_deg": dict(type=["integer", "null"], multipleOf=90),
    },
    "verdict": {"job": {"type": "string"}},
    "select": {
        "job": {"type": "string"},
        "expected_candidate_sha256": {"type": "string"},
        "visual_review": {"type": "string"},
    },
    "render": {
        "job": {"type": "string"},
        "layer": {"type": "string"},
        "region_nm": {"type": ["array", "null"], "items": {"type": "integer"}},
        "guide": dict(
            type=["string", "null"],
            enum=[None, "F.Fab", "B.Fab", "F.Silkscreen", "B.Silkscreen"],
        ),
    },
}
REQUIRED = {
    "boards": [],
    "inspect": ["board"],
    "check": ["job", "gate"],
    "verdict": ["job"],
    "select": ["job", "expected_candidate_sha256", "visual_review"],
    "render": ["job", "layer"],
}
REQUIRED.update(
    status=["job"],
    validate=["job"],
    campaign=[],
    fork=["job", "expected_candidate_sha256"],
    issues=["board"],
    grid=["center_nm", "rows", "columns", "pitch_nm"],
    row=["board", "references", "axis", "origin_nm", "pitch_nm"],
)
DESCRIPTIONS = {
    "boards": "List only the exact pinned nine-board checkpoint; no newest-file fallback.",
    "inspect": "Inspect native objects, route opportunities, repeated parts, power-zone intent and existing declared current/model coverage. Returns integer nm and sourced requirements, never inferred ratings or qualification.",
    "check": "Run one bounded independent check on the exact candidate. Failure/timeout remains failed/unknown.",
    "verdict": "Require all independent evidence; return review nonregression only, never manufacturing approval or automatic publication.",
    "select": "After independent checks and native visual review, select a private child for suite replay. Never overwrite originals or authorize release.",
    "render": "Generate actual saved native before/after copper SVGs for model visual review; never synthetic fill.",
}
DESCRIPTIONS.update(
    status="Read exact-candidate validation progress or completion; never restart a failed decision.",
    validate="Start a finite independent checklist in the background. At most two candidates; no search/retry/redesign loop.",
    campaign="Read durable decisions and completion/failure events; a plateau requires model replanning.",
    fork="Adopt a selected checked child as the next model work parent; original suite controls remain immutable.",
    grid="Plan an exactly centered regular via grid. This grants no process, collision, thermal or current authority.",
)
DESCRIPTIONS["row"] = (
    "Compile a model-selected functional group to exact row/column poses. Apply the returned UUID poses with edit_apply; independently receive the completed revision."
)
DESCRIPTIONS["issues"] = (
    "Read a bounded, source-bound native/craft/field issue map with UUIDs, references, nets and a legend. Does not waive inherited faults."
)


# The persistent edit surface shares dispatch/CLI/MCP with received jobs.
# There is no shell, arbitrary native code, net creation or rule-edit escape.
_EDIT_IDS = dict(type="array", items=dict(type="string"), uniqueItems=True)
_EDIT_RING = dict(type="array", items=_POINT, minItems=3)
_VIA_INTENT = {
    key: dict(type="string") for key in ("uuid", "template_uuid", "group_uuid", "owner_footprint_uuid",
                                       "owner_pad_uuid", "profile", "net")
}
_VIA_INTENT.update(authority=dict(type="string", const="source"), at_nm=_POINT,
                   diameter_nm=dict(type="integer", minimum=1), drill_nm=dict(type="integer", minimum=1))
_EDIT_OPS = []
for _kind, _props, _required in (
    ("local_pofv_vias",dict(vias=dict(type="array",minItems=1,items=dict(type="object",
        properties=_VIA_INTENT,required=list(_VIA_INTENT),additionalProperties=False))),["vias"]),
    ("group_create",dict(name=dict(type="string",maxLength=4096),members=_EDIT_IDS),["name","members"]),
    ("group_rebind",dict(uuid=dict(type="string"),name=dict(type="string",maxLength=4096),members=_EDIT_IDS),
        ["uuid","name","members"]),
    ("group_remove",dict(uuids=dict(type="array",items=dict(type="string"),uniqueItems=True)),["uuids"]),
    ("align",dict(uuids=_EDIT_IDS,axis=dict(type="string",enum=["x","y"]),origin_nm=_POINT,
        pitch_nm=dict(type="integer",minimum=1,maximum=100000000),
        rotation_deg=dict(type="number",minimum=-360,maximum=360)),["uuids","axis","origin_nm","pitch_nm"]),
    ("poses", dict(poses=dict(type="array", minItems=1, items=dict(
        type="object", properties=dict(uuid=dict(type="string"), at_nm=_POINT,
        rotation_deg=dict(type="number",minimum=-360,maximum=360)),
        required=["uuid","at_nm","rotation_deg"],additionalProperties=False))), ["poses"]),
    ("transform", dict(uuids=_EDIT_IDS,origin_nm=_POINT,delta_nm=_POINT,
        quarter_turns=dict(type="integer",minimum=-3,maximum=3)),
        ["uuids","origin_nm","delta_nm","quarter_turns"]),
    ("remove_copper",dict(uuids=_EDIT_IDS),["uuids"]),
    ("restore_copper",dict(uuids=_EDIT_IDS),["uuids"]),
    ("split_tracks",dict(uuids=_EDIT_IDS),["uuids"]),
    ("track_path",dict(uuid=dict(type="string"),width_nm=dict(type="integer",minimum=1,maximum=100000000),
        layer=dict(type="string"),points_nm=dict(type="array",items=_POINT,minItems=2)),
        ["uuid","points_nm"]),
    ("route",dict(net=dict(type="string"),layer=dict(type="string"),
        width_nm=dict(type="integer",minimum=1,maximum=100000000),
        points_nm=dict(type="array",items=_POINT,minItems=2),
        template_uuid=dict(type="string")),["net","layer","width_nm","points_nm"]),
    ("via",dict(template_uuid=dict(type="string"),at_nm=_POINT,net=dict(type="string")),
        ["template_uuid","at_nm"]),
    ("via_move",dict(uuid=dict(type="string"),at_nm=_POINT),["uuid","at_nm"]),
    ("zone",dict(template_uuid=dict(type="string"),net=dict(type="string"),layer=dict(type="string"),
        name=dict(type="string"),priority=dict(type="integer",minimum=0),polygon_nm=_EDIT_RING,
        holes_nm=dict(type="array",items=_EDIT_RING)),["template_uuid","polygon_nm","holes_nm"]),
    ("zone_outline",dict(uuid=dict(type="string"),polygon_nm=_EDIT_RING,
        holes_nm=dict(type="array",items=_EDIT_RING)),["uuid","polygon_nm","holes_nm"]),
    ("board_outline",dict(uuids=_EDIT_IDS,polygon_nm=_EDIT_RING),["uuids","polygon_nm"]),
    ("board_edges",dict(edges=dict(type="array",minItems=1,items=dict(
        type="object",properties=dict(uuid=dict(type="string"),start_nm=_POINT,end_nm=_POINT,mid_nm=_POINT),
        required=["uuid","start_nm","end_nm"],additionalProperties=False))),["edges"]),
):
    _EDIT_OPS.append(dict(type="object",properties=dict(kind=dict(type="string",const=_kind),**_props),
                         required=["kind",*_required],additionalProperties=False))
TOOL_PARAMETERS.update(
    edit_sessions=dict(offset=dict(type="integer",minimum=0),limit=dict(type="integer",minimum=1)),
    edit_begin=dict(board=dict(type="string"),expected_source_sha256=dict(type="string"),intent=dict(type="string")),
    edit_apply=dict(session=dict(type="string"),expected_revision=dict(type="string"),
        operations=dict(type="array",minItems=1,items=dict(oneOf=_EDIT_OPS))),
    edit_inspect=dict(session=dict(type="string"),revision=dict(type=["string","null"]),
        offset=dict(type="integer",minimum=0),limit=dict(type="integer",minimum=1)),
    edit_checkout=dict(session=dict(type="string"),expected_revision=dict(type="string"),
        revision=dict(type="string"),branch=dict(type=["string","null"])),
    edit_finalize=dict(session=dict(type="string"),expected_revision=dict(type="string")),
    edit_diagnose=dict(session=dict(type="string"),revision=dict(type=["string","null"]),
        limit=dict(type="integer",minimum=1)),
)
REQUIRED.update(edit_sessions=[],edit_begin=["board","expected_source_sha256","intent"],
    edit_apply=["session","expected_revision","operations"],edit_inspect=["session"],
    edit_checkout=["session","expected_revision","revision"],edit_finalize=["session","expected_revision"],
    edit_diagnose=["session"])
DESCRIPTIONS.update(
    edit_sessions="Recover durable private edit sessions, their immutable source identities and current branch/revision pointers.",
    edit_begin="Create a durable private whole-region edit session from one exact immutable reviewed source. No physical edit admission.",
    edit_apply="Atomically save a coordinated batch of pose, copper, via and zone operations. Temporary opens, collisions and unrouted states are allowed. Returns a new immutable revision.",
    edit_inspect="Reopen and inspect exact unfinished native IR with authored nets preserved. Paged footprints/pads/copper and branches; no DRC or connectivity claim.",
    edit_checkout="Roll back to an exact private revision, optionally on a new named branch. Source and revision history remain intact.",
    edit_finalize="Freeze and explicitly refill one private revision into a workbench candidate. Then use validate/status/render/select; every independent final gate remains mandatory.",
    edit_diagnose="Group advisory native pad/track/via/pour, hole and courtyard conflicts on unfinished IR. Includes every moved footprint pad; findings never block saving an edit or grant acceptance.",
)


TOOL_PARAMETERS['via_plan']={'manifest':dict(type='string',maxLength=1024),
                             'expected_sha256':dict(type='string',pattern='^[a-f0-9]{64}$')}
REQUIRED['via_plan']=['manifest','expected_sha256']
DESCRIPTIONS['via_plan']='Read-only current, thermal and route-aware via trials from hash-pinned fields under the campaign workspace. Returns private edit_apply operation alternatives, not release authority.'


def dispatch(workbench, name, args):
    require(
        name in TOOL_PARAMETERS and type(args) is dict,
        "known_workbench_tool_and_object_arguments_required",
    )
    require(
        set(args) <= TOOL_PARAMETERS[name].keys()
        and set(REQUIRED[name]) <= args.keys(),
        "exact_tool_arguments_required",
    )
    return getattr(workbench, name)(**args)


def serve(workbench, stdin=sys.stdin, stdout=sys.stdout):
    """Small standard MCP 2025-06-18 stdio tool server, no SDK/network needed."""
    initialized = False
    for line in stdin:
        message = None
        try:
            message = json.loads(line)
            require(
                type(message) is dict and message.get("jsonrpc") == "2.0",
                "jsonrpc_2_request_required",
            )
            method = message.get("method")
            params = message.get("params", {})
            if method == "notifications/initialized":
                initialized = True
                continue
            if "id" not in message:
                continue
            if method == "initialize":
                result = dict(
                    protocolVersion="2025-06-18",
                    capabilities={"tools": {"listChanged": False}},
                    serverInfo={"name": "cec-bulk", "version": "0.2.0"},
                    instructions=INSTRUCTIONS,
                )
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                require(initialized, "mcp_initialization_required")
                result = dict(
                    tools=[
                        dict(
                            name=n,
                            description=DESCRIPTIONS[n],
                            inputSchema=dict(
                                type="object",
                                properties=p,
                                required=REQUIRED[n],
                                additionalProperties=False,
                            ),
                            annotations=dict(
                                readOnlyHint=n == "boards",
                                destructiveHint=False,
                                openWorldHint=False,
                            ),
                        )
                        for n, p in TOOL_PARAMETERS.items()
                    ]
                )
            elif method == "tools/call":
                require(initialized, "mcp_initialization_required")
                with contextlib.redirect_stdout(sys.stderr):
                    try:
                        value = dispatch(
                            workbench, params.get("name"), params.get("arguments", {})
                        )
                    except Exception as exc:
                        value = dict(
                            ok=False,
                            error=type(exc).__name__ + ":" + str(exc),
                            release_authority=False,
                        )
                content = [
                    dict(
                        type="text",
                        text=json.dumps(value, separators=(",", ":"), allow_nan=False),
                    )
                ]
                if params.get("name") == "render" and value.get("ok") is True:
                    for side, preview in value.get("previews", {}).items():
                        image_path = Path(preview["path"]).resolve()
                        require(
                            image_path.is_relative_to(workbench.workspace)
                            and image_path.stat().st_size <= 2 * 1024 * 1024
                            and inspection.sha(image_path) == preview["sha256"],
                            "exact_private_native_preview_required",
                        )
                        content.extend(
                            [
                                dict(
                                    type="text", text=side + " — actual native copper"
                                ),
                                dict(
                                    type="image",
                                    mimeType="image/png",
                                    data=base64.b64encode(
                                        image_path.read_bytes()
                                    ).decode(),
                                ),
                            ]
                        )
                result = dict(
                    content=content,
                    structuredContent=value,
                    isError=value.get("ok") is not True,
                )
            else:
                raise ValueError("unsupported_mcp_method")
            response = dict(jsonrpc="2.0", id=message["id"], result=result)
        except Exception as exc:
            response = dict(
                jsonrpc="2.0",
                id=message.get("id") if type(message) is dict else None,
                error=dict(code=-32602, message=str(exc)),
            )
        stdout.write(json.dumps(response, separators=(",", ":")) + "\n")
        stdout.flush()
