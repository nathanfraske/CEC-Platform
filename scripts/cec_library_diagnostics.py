"""Collect KiCad library table failures separately from individual part findings."""

from collections import Counter
import re


# KiCad 10 may exit zero after skipping an entire project table. wxWidgets
# prefixes differ between platforms. Use the diagnostic, never the number
# of unresolved parts or a guess about how KiCad tokenizes an s-expression.
_NAME = re.compile(r"(?<![\w.-])(?:fp|sym)-lib-table(?![\w-]|\.\w)", re.I)
_PATH = re.compile(
    r"""(?:^|[\s'"‘“])(?P<path>(?:[A-Z]:|\.{1,2})?[/\\](?:.*?[/\\])?(?:fp|sym)-lib-table)(?![\w-]|\.\w)""",
    re.I,
)
_TYPES = re.compile(r"\bhas type (\w+) but expected (\w+)", re.I)
_SKIPPED = re.compile(r"\b(?:skipping|skipped|ignoring|ignored)\b", re.I)
_PART = re.compile(
    r"\b(?:load|read|open|loading|reading|opening|skipping) (?:the )?(?:footprint|symbol|library)\b(?! (?:library )?table\b)",
    re.I,
)
_UNREADABLE = re.compile(
    r"\b(?:(?:failed to|could not|unable to|cannot|can't) (?:open|load|read|parse)"
    r"|(?:error|failure) (?:while |when )?(?:opening|loading|reading|parsing)"
    r"|unreadable|permission denied|access denied|no such file|syntax error|parse error"
    r"|expecting\b.*\bline \d+|IO_ERROR)\b",
    re.I,
)


def _key(path):
    path = str(path).replace("\\", "/")
    if re.match(r"^/mnt/[A-Za-z]/", path):
        path = path[5] + ":" + path[6:]
    return path.casefold() if re.match(r"^[a-zA-Z]:/", path) else path


def collect(board, logs):
    """Group repeated DRC/ERC evidence, keeping project IDs stable across copies."""
    project = _key(board).rsplit("/", 1)[0]
    rows = {}
    for source, lines in logs.items():
        for number, line in enumerate(lines, 1):
            name = _NAME.search(line)
            if not name:
                continue
            match = _PATH.search(line)
            path = match["path"] if match else name[0]
            table = name[0].lower()
            types = _TYPES.search(line)
            # Individual missing parts may also quote their lookup table.
            if not types and _PART.search(line):
                continue
            skipped = _SKIPPED.search(line)
            if not skipped and not (_UNREADABLE.search(line) or types):
                continue
            key = _key(path)
            if key in (table, f"./{table}", f"{project}/{table}"):
                key = table
            row = rows.setdefault(
                key,
                dict(
                    id=key,
                    table=table,
                    path=path,
                    type="library_table_unreadable",
                    reason="KiCad could not read the library table",
                    diagnostics=[],
                ),
            )
            if skipped:
                row.update(type="library_table_skipped", reason="KiCad skipped the library table")
            if types:
                row.update(
                    actual_type=types[1],
                    expected_type=types[2],
                    reason=f"KiCad found {types[1]} and expected {types[2]}",
                )
            row["diagnostics"].append(dict(source=source, line=number, message=line.strip()))
    return dict(
        status="findings" if rows else "no_failure_observed",
        sources=list(logs),
        finding_count=len(rows),
        findings=[rows[key] for key in sorted(rows)],
    )


def native_counts(violations):
    """These are preserved KiCad categories, with no attribution or suppression."""
    return dict(
        Counter(
            v["type"]
            for v in violations
            if v.get("type", "").startswith("lib_") or v.get("type") == "footprint_link_issues"
        )
    )
