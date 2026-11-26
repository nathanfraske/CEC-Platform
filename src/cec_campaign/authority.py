"""Bind semantic source and selected assembly inputs, not only Python code.

Missing physical peers remain missing observations, never an applicability
waiver. Receiving must still establish the complete physical contract.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

from cec_pipeline.legacy import ROOT, bootstrap
from .identity import require

bootstrap()


def environment_identity():
    return {
        key: hashlib.sha256(value.encode()).hexdigest()
        for key, value in os.environ.items()
        if key.startswith(("CEC_", "KICAD_"))
    }



def _source_companions(directory):
    """Bound semantic project inputs, independently of PCB stem or registry."""
    directory=Path(directory)
    if not directory.is_dir():return set()
    paths=set()
    # Board-local declarations and generated source netlists may have names
    # unrelated to the selected reviewed PCB. Runtime descendants are not a
    # semantic JSON directory; hierarchical schematic sheets are source.
    for pattern in ('*.json','*.csv','*.kicad_pro','*.kicad_dru','*.net'):
        for path in directory.glob(pattern):
            if path.is_file():paths.add(path)
            require(len(paths)<=1024,'bounded_semantic_authority_closure_required')
    for pattern in ('*.kicad_sch','*.kicad_sym'):
        for path in directory.rglob(pattern):
            if path.is_file():paths.add(path)
            require(len(paths)<=1024,'bounded_semantic_authority_closure_required')
    if (directory/'bom').is_dir():
        for path in (directory/'bom').rglob('*.csv'):
            if path.is_file():paths.add(path)
            require(len(paths)<=1024,'bounded_semantic_authority_closure_required')
    return paths


def inputs(source, board_hint):
    import cec_beta_manifest as manifest
    import cec_assembly_envelope as assembly
    import cec_board_policy as board_policy
    from .native import _native

    paths = {ROOT / "cec-policy.json"}
    paths.update((ROOT / "lib").rglob("*.json"))
    paths.update((ROOT / "lib").rglob("*.csv"))
    source=Path(source).resolve()
    if source.is_file():paths.update(_source_companions(source.parent))
    # The actual shared policy resolver owns identity/alias/path selection.
    # A manifest lookup is supplementary source provenance, never permission
    # to omit an unregistered board's current/endpoint/manufacturer facts.
    resolved=board_policy.policy_path(str(source),board_hint=board_hint)
    declaration=board_policy.load(str(source),board_hint=board_hint)if resolved else {}
    if resolved:
        policy_path=Path(resolved).resolve()
        require(declaration.get('source')and Path(declaration['source']).resolve()==policy_path,
                'resolved_source_policy_identity_changed')
        paths.add(policy_path)
        paths.update(_source_companions(policy_path.parent))
    entry = manifest.BY_BOARD.get(board_hint)
    if entry:paths.update(_source_companions(ROOT / "beta" / entry["directory"]))
    pcbnew, quiet = _native()
    policy = assembly.declared_policy(str(source),declaration.get("params",{}))
    if policy:
        require(
            policy.get("role") in ("carrier", "cover"),
            "literal_selected_assembly_role_required",
        )
        contract = ROOT / policy["contract"]
        pair = ROOT / policy["pair"]
        paths.update((contract, pair))
        if pair.is_file():
            declaration = json.loads(pair.read_text())
            peer = declaration["cover" if policy["role"] == "carrier" else "carrier"]
            paths.add(ROOT / peer["path"])
    require(len(paths) <= 1024, "bounded_semantic_authority_closure_required")
    result = {}
    total = 0
    for path in sorted(paths):
        path = path.resolve()
        identity = None
        if path.is_file():
            total += path.stat().st_size
            require(
                total <= 128 * 1024 * 1024, "bounded_semantic_authority_bytes_required"
            )
            identity = hashlib.sha256(path.read_bytes()).hexdigest()
        result[str(path)] = identity
    return result
