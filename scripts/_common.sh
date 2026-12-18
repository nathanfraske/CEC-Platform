#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Nathan M. Fraske
#
# Shared helpers for the CEC kicad-cli wrapper scripts. Source this; don't run it.
# shellcheck shell=bash

set -uo pipefail

CEC_SCRIPTS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CEC_REPO_ROOT="$(cd "$CEC_SCRIPTS_DIR/.." && pwd)"
CEC_KICAD="$CEC_SCRIPTS_DIR/kicad-cli.sh"
CEC_BUILD="$CEC_REPO_ROOT/build"

# Pinned toolchain versions (single source of truth).
# shellcheck disable=SC1091
[ -f "$CEC_REPO_ROOT/versions.env" ] && . "$CEC_REPO_ROOT/versions.env"

# board_name <path> : filename with directory and extension stripped
board_name() {
  local f
  f="$(basename -- "$1")"
  printf '%s' "${f%.*}"
}

# abspath <path> : absolute path (file need not be readable, but dir must exist)
abspath() {
  if [ -d "$1" ]; then
    (cd "$1" && pwd)
  else
    printf '%s/%s' "$(cd "$(dirname -- "$1")" && pwd)" "$(basename -- "$1")"
  fi
}

# need_file <path> : exit 2 unless path is a regular file
need_file() {
  if [ ! -f "$1" ]; then
    printf 'error: file not found: %s\n' "$1" >&2
    exit 2
  fi
}

# Single-board commands keep build/<board_name>. A sweep may see the same
# filename in several product, revision or checkpoint directories.
out_dir_for() {
  local d rel
  if [[ "${CEC_SWEEP_REPORTS:-}" == 1 && "$1" == "$CEC_REPO_ROOT/"* ]]; then
    rel="${1#"$CEC_REPO_ROOT"/}"
    d="$CEC_BUILD/check-all/${rel%.*}"
  else
    d="$CEC_BUILD/$(board_name "$1")"
  fi
  mkdir -p "$d"
  printf '%s' "$d"
}
