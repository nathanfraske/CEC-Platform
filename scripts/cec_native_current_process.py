"""Fail closed when an explicit native process has no current-width adapter.

An owner-declared non-POFV stackup is not permission to guess a six-layer
POFV profile from its filename. This module does not introduce a current
model, choose copper thickness, grant via capacity, or change a board.
"""
import json

def unsupported_native_process(board, known_profiles):
    """Return a stable unavailable-model reason, or None for existing routing.

    The reason deliberately excludes paths: two byte-identical native process
    declarations must not resolve differently just because one file is called
    atx24-board and another is called board. Unknown declarations also refuse.
    """
    getter=getattr(board,'GetProperties',None)
    if getter is None:return None
    properties=getter()
    try:raw=properties.asdict()
    except AttributeError:raw=dict(properties)
    props={str(k):str(v) for k,v in raw.items()}
    declared=props.get('CEC_XFCN_STACKUP','').strip()
    if not declared:return None
    other_declared=props.get('CEC_FAB_PROFILE','').strip()
    if declared in known_profiles and (not other_declared or other_declared==declared):return None
    import pcbnew
    layers=[str(pcbnew.BOARD.GetStandardLayerName(layer)) for layer in board.GetEnabledLayers().CuStack()]
    evidence=dict(declared_native_stackup=declared,native_enabled_copper_layers=layers,
        native_process_takes_precedence_over_filename=True,
        current_width_adapter_available=False,current_capacity_qualified=False)
    if other_declared:
        evidence['other_declared_profile']=other_declared
        evidence['conflicting_process_declarations_not_resolved_by_path']=True
    return 'explicit native current process has no verified current-width adapter: '+json.dumps(evidence,sort_keys=True,separators=(',',':'))
