"""One parameter definition supplies CLI validation, MCP discovery and the native command builder."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Param:
    name: str
    kind: str
    description: str
    optional: bool = False
    enum: tuple = ()
    minimum: float | None = None

    def schema(self):
        kind = {
            "file": "string",
            "files": "array",
            "strings": "array",
            "numbers": "array",
            "sha": "string",
            "revision": "string",
            "session": "string",
        }.get(self.kind, self.kind)
        result = {"type": kind, "description": self.description}
        if self.kind in ("files", "strings", "numbers"):
            result.update(
                items={"type": "number" if self.kind == "numbers" else "string"}, minItems=1
            )
        if self.enum:
            result["enum"] = list(self.enum)
        if self.minimum is not None:
            result["minimum"] = self.minimum
        if self.kind in ("sha", "session", "revision"):
            length = {"sha": 64, "session": 32, "revision": 40}[self.kind]
            result["pattern"] = "^[a-f0-9]{" + str(length) + "}$"
        if kind == "string":
            result["minLength"] = 1
        return result


@dataclass(frozen=True)
class Tool:
    name: str
    topic: str
    description: str
    program: str
    args: tuple = ()
    params: tuple = ()
    report: str | None = "report.json"
    mutates_session: bool = False

    def schema(self):
        return {
            "type": "object",
            "properties": {p.name: p.schema() for p in self.params},
            "required": [p.name for p in self.params if not p.optional],
            "additionalProperties": False,
        }


def file(name, desc, optional=False):
    return Param(name, "file", desc, optional)


board = file("board", "Saved native KiCad .kicad_pcb file.")
schematic = file("schematic", "Root KiCad .kicad_sch file.")
profile = file("profile", "JSON profile for this operation and board stack.")
sections = file("sections", "Synthesized section table with per-layer velocities.")
guides = file("guides", "Ordered lane/guide geometry and required pitches.")
intent = Param("intent", "string", "What this edit changes and why.")
session = Param("session", "session", "Private board session ID returned by bulk_begin.")
expected = Param("expected_revision", "revision", "Exact current revision from the session head.")
revision = Param("revision", "revision", "Saved revision to inspect or restore.")
optional_revision = Param(
    "revision", "revision", "Saved revision, defaults to the working head.", True
)
extra = Param(
    "extra_files",
    "strings",
    "Additional project-relative files to capture with the native family.",
    True,
)
limit = Param("limit", "integer", "Number of records to return.", True, minimum=1)
