"""Verify frozen layout records in place without invalidating checkpoint receipts."""

import hashlib
from pathlib import Path
import re
import sys


def verified_archive(root: Path) -> list[str]:
    records = set()
    for line in (root / "old-revisions/layouts.sha256").read_text(encoding="utf-8").splitlines():
        digest, name = line.split("  ", 1)
        skeleton = re.fullmatch(
            r"checkpoints/review-[a-z0-9-]+/boards/[a-z0-9-]+/board\.pourfirst-skeleton\.kicad_pcb",
            name,
        )
        if not (skeleton or re.fullmatch(r"old-revisions/(?:[\w-]+/)+[\w-]+\.kicad_pcb", name)):
            raise ValueError(f"Not an archived layout path: {name}")
        path = root / name
        if name in records or path.resolve() != path or hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            raise ValueError(f"Changed or duplicate layout archive entry: {name}")
        if skeleton:
            routed = path.with_name("board.kicad_pcb")
            if (routed.resolve() != routed or (path.parent / "DRAFT").exists()
                    or b"(footprint" not in routed.read_bytes()):
                raise ValueError(f"Missing active DRC companion for {name}")
        records.add(name)
    return sorted(records)


if __name__ == "__main__":
    for record in verified_archive(Path(sys.argv[1]).resolve()):
        print(record)
