"""Run native KiCad DRC on a staged board with the original schematic and project lookup."""

import json
import subprocess


def drc_in_stage(source, stage, out):
    links = []
    try:
        for existing in source.parent.iterdir():
            if existing.name.startswith((".", "~")) or (stage / existing.name).exists():
                continue
            if (
                existing.is_dir()
                or existing.suffix in (".kicad_sch", ".kicad_sym")
                or existing.name in ("fp-lib-table", "sym-lib-table")
            ):
                if existing.resolve() in stage.resolve().parents:
                    continue
                link = stage / existing.name
                link.symlink_to(existing.resolve(), target_is_directory=existing.is_dir())
                links.append(link)
        cmd = [
            "kicad-cli",
            "pcb",
            "drc",
            "--refill-zones",
            "--format",
            "json",
            "--severity-all",
            "-o",
            str((stage / "drc.json").resolve()),
            str(out.resolve()),
        ]
        parity_available = source.with_suffix(".kicad_sch").is_file()
        if parity_available:
            cmd.insert(3, "--schematic-parity")
        subprocess.run(cmd, check=True)
        drc = json.loads((stage / "drc.json").read_text())
        return {
            category: len(drc[category]) if category != "schematic_parity" or parity_available else None
            for category in ("violations", "unconnected_items", "schematic_parity")
        }
    finally:
        for link in links:
            link.unlink()
