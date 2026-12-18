#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Nathan M. Fraske
#
# CI sweep: run ERC over every schematic and DRC over every layout that has
# placed parts. Boards with no placed symbols/footprints (skeleton stubs) are
# skipped — there is nothing to check yet — so a young repo stays green until
# real design content lands. Exits nonzero if any populated board reports
# violations or a tool error.
source "$(dirname "${BASH_SOURCE[0]}")/_common.sh"

status=0
found=0

# R-03 (agentic-pipeline review): a board that has SHIPPED -- any fab/<board>-* snapshot
# exists -- is ALWAYS checked, DRAFT marker or not. Before this rule every design dir
# carried DRAFT, so the CI ERC/DRC gate checked ZERO boards while two of them had fabbed
# gerbers in fab/. A DRAFT marker on a fabbed board would hide exactly the divergences
# the gate exists to surface.
fabbed() {  # $1 = board file -> 0 if a fab snapshot exists for its board dir
  local board
  board="$(basename "$(dirname "$1")")"
  compgen -G "$CEC_REPO_ROOT/fab/$board-*" >/dev/null 2>&1
}

# The CI gate fails on ERROR-level violations only. The hand-maintained boards carry
# documented-benign WARNING noise (lib_symbol_mismatch generator cache, silk overlaps,
# the two pre-existing off-grid PWR_FLAG stamps) -- gating on warnings makes the sweep
# permanently red and the signal indistinguishable from noise. Warnings still land in
# the JSON reports under build/ for review; run erc.sh/drc.sh directly (no env) for the
# all-severities interactive check.
export CEC_SEVERITY_FLAGS="--severity-error"
export CEC_SWEEP_REPORTS=1

# Static connectivity audit (no kicad-cli): catches dangling wires/labels/
# no-connects and off-grid points in the generated schematics. Runs even for
# DRAFT boards, since it is a generator regression guard, not an ERC pass.
printf '==> schematic connectivity audit\n'
python3 "$CEC_SCRIPTS_DIR/audit-sch.py" || status=1

# Archive by exact path and digest, never by basename, DRC result or directory.
# An invalid inventory fails the sweep and leaves every layout eligible for DRC.
archived=""
if [ -f "$CEC_REPO_ROOT/old-revisions/layouts.sha256" ]; then
  if ! archived="$(python3 "$CEC_SCRIPTS_DIR/cec_layout_archive.py" "$CEC_REPO_ROOT")"; then
    archived=""
    status=1
  fi
fi

# tests/ is pruned from both sweeps: it holds FIXTURES (e.g. the frozen, deliberately
# UNROUTED golden floorplan for scripts/cec_golden.py), not design sources.

# Hierarchical projects (round-4 conversions, ent-common, hub-enterprise): a LEAF
# sheet file is not an ERC unit — kicad-cli treats a bare leaf as its own root, so
# its hierarchical labels read dangling and the verdict is meaningless. ERC the
# project ROOT only; the root's ERC covers every leaf through the hierarchy.
# A file is a leaf iff a SIBLING .kicad_sch references it as a (property "Sheetfile").
is_subsheet() {  # $1 = schematic file -> 0 if some sibling sheet-references it
  local dir base sib
  dir="$(dirname "$1")"; base="$(basename "$1")"
  for sib in "$dir"/*.kicad_sch; do
    [ "$sib" = "$1" ] && continue
    grep -qF "(property \"Sheetfile\" \"$base\"" "$sib" 2>/dev/null && return 0
  done
  return 1
}

# A routed Standard project's thin parent can contain only sheet symbols.
# Do not let an old DRAFT marker on its staging PCB hide that hierarchy.
standard_roots=""
if [ -d "$CEC_REPO_ROOT/beta" ]; then
  standard_roots="$(PYTHONPATH="$CEC_SCRIPTS_DIR" python3 - "$CEC_REPO_ROOT" <<'PY'
from pathlib import Path
import sys
from cec_beta_manifest import STANDARD_MAIN_BOARDS, project_paths

root = Path(sys.argv[1])
for _, _, schematic in project_paths(root / "beta", STANDARD_MAIN_BOARDS):
    print(Path(schematic).relative_to(root).as_posix())
PY
  )" || status=1
fi

# Electrical rule check over whole projects, including hierarchical parents.
while IFS= read -r -d '' f; do
  found=1
  rel="${f#"$CEC_REPO_ROOT"/}"
  registered=0
  if grep -Fxq -- "$rel" <<< "$standard_roots"; then
    registered=1
    printf 'ERC registered Standard project: %s\n' "$rel"
  elif is_subsheet "$f"; then
    printf 'skip ERC (sub-sheet of a hierarchical project): %s\n' "$rel"
    continue
  elif [ -e "$(dirname "$f")/DRAFT" ]; then
    if fabbed "$f"; then
      printf 'ERC despite DRAFT (fab snapshot exists): %s\n' "$rel"
    else
      printf 'skip ERC (DRAFT marker): %s\n' "$rel"
      continue
    fi
  fi
  if ! grep -Eq '\((symbol|sheet)([[:space:]]|$)' "$f" 2>/dev/null; then
    if [ "$registered" -eq 1 ]; then
      printf 'ERROR: registered schematic has no design content: %s\n' "$rel" >&2
      status=1
    else
      printf 'skip ERC (no placed symbols or sheets): %s\n' "$rel"
    fi
    continue
  fi
  printf '==> ERC %s\n' "$rel"
  "$CEC_SCRIPTS_DIR/erc.sh" "$f" || status=1
done < <(find "$CEC_REPO_ROOT" \( -path '*/build' -o -path '*/.git' -o -path "$CEC_REPO_ROOT/tests" \) -prune -o \
         -type f -name '*.kicad_sch' -print0)

# Design rule check over layouts that contain footprints.
while IFS= read -r -d '' f; do
  found=1
  rel="${f#"$CEC_REPO_ROOT"/}"
  if [[ "$rel" != *$'\n'* ]] && grep -Fxq -- "$rel" <<< "$archived"; then
    printf 'verified archived layout (SHA-256): %s\n' "$rel"
    continue
  fi
  if [ -e "$(dirname "$f")/DRAFT" ]; then
    if fabbed "$f"; then
      printf 'DRC despite DRAFT (fab snapshot exists): %s\n' "$rel"
    else
      printf 'skip DRC (DRAFT marker): %s\n' "$rel"
      continue
    fi
  fi
  if ! grep -q '(footprint' "$f" 2>/dev/null; then
    printf 'skip DRC (no placed footprints): %s\n' "$rel"
    continue
  fi
  printf '==> DRC %s\n' "$rel"
  "$CEC_SCRIPTS_DIR/drc.sh" "$f" || status=1
done < <(find "$CEC_REPO_ROOT" \( -path '*/build' -o -path '*/.git' -o -path "$CEC_REPO_ROOT/tests" \) -prune -o \
         -type f -name '*.kicad_pcb' -print0)

if [ "$found" -eq 0 ]; then
  printf 'check-all: no .kicad_sch or .kicad_pcb files yet — nothing to check.\n'
fi
exit "$status"
