"""Explicit whole-snapshot pour compilation with saved native provenance.

Unchanged non-Ground source pours retain their exact authored positive fill
records. Ground and explicitly changed/new pours are compiled by the native
filler. Independent receiving repeats that computation and separately proves
the completed conductor against current requirements. Old pour locations are
not constraints and a replacement may remove them entirely.
"""
import time

from .identity import require
from .native import _native


def selected(source,board,deadline):
    import cec_native_construction_frame as frame
    import cec_copper_echo as syntax
    pcbnew,quiet=_native()
    baseline=pcbnew.LoadBoard(str(source))
    _,old=frame.nodes(baseline,deadline);_,new=frame.nodes(board,deadline)
    def authored(node):
        return syntax._freeze([r for r in node if not(isinstance(r,list)and r
            and r[0]in('filled_polygon','fill_segments'))])
    compile_ids=[];frozen=[]
    for zone in board.Zones():
        key=str(zone.m_Uuid.AsString())
        if zone.GetIsRuleArea():continue
        if (zone.GetNetname()!='GND'and key in old and authored(old[key])==authored(new[key])):
            require(syntax._freeze(old[key])==syntax._freeze(new[key]),
                    'unchanged_source_power_fill_was_mutated_before_finalize:'+key)
            frozen.append(key)
        else:compile_ids.append(key)
    return compile_ids,frozen


def compile(source,board,deadline):
    import cec_zone_fill as filling
    pcbnew,quiet=_native()
    ids,frozen=selected(source,board,deadline);wanted=set(ids);zones=pcbnew.ZONES()
    for zone in board.Zones():
        if str(zone.m_Uuid.AsString())in wanted:zone.UnFill();zones.append(zone)
    require(time.monotonic()<deadline,'explicit_bulk_fill_deadline')
    result=filling.compile_selected(board,zones,timeout_s=max(.01,min(8.,deadline-time.monotonic())),
                                    initialize_selected=True)
    return dict(**result,compiled_zone_uuids=ids,exact_source_owned_power_zone_uuids=frozen,
                completed_power_conductor_receiving_required=True,
                fill_compilation_alone_grants_no_current_capacity=True)


def completed(source,board,temporary,deadline):
    """Require exact fill stability across the real native save/load boundary.

    Rebinding unfinished IR can leave native caches with a different first
    fill than a clean load of the completed artifact. Only the fixed point
    of the saved board is final. Every pass uses the same source process,
    native filler and strict authored-net serializer; no copper tolerance.
    """
    import cec_field_coupling as field
    from cec_native_frozen_zone_access import _zones
    from .identity import digest
    previous=None;passes=[]
    for _ in range(3):
        require(time.monotonic()<deadline,'completed_native_fill_roundtrip_deadline')
        result=compile(source,board,deadline)
        current=digest(_zones(board))
        board=field._save_field_snapshot(board,temporary)
        require(digest(_zones(board))==current,'native_fill_save_changed_actual_copper')
        passes.append(dict(fingerprint=current,compilation=result))
        if previous==current:
            return board,dict(result,saved_roundtrip_fixed_point=True,
                saved_roundtrip_passes=len(passes),roundtrip_receipts=passes,
                native_copper_received=False,release_authority=False)
        previous=current
    raise ValueError('completed_native_saved_fill_did_not_converge_in_three_passes')
