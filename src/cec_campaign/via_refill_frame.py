"""Author a native-refilled private VIP frame, NEVER a local-window receipt.

Adding a hole can retessellate remote saved pour rims. A strict local-window
operation must refuse that delta; authoring a whole native draft may proceed
without pretending the locality/current/release gate passed. This constructor
retains those debts, immutable Source rules/parts and the fully guarded typed
manufacturing exception. It is not reachable through a Boolean waiver.
"""
from pathlib import Path
import os
import tempfile
import time

from .identity import require
from . import local_vip as vip,process_authority as process


def construct(source,values,*,board_hint,deadline):
    import pcbnew as p
    import cec_force_current as force
    import cec_signal_via_clearance_window as windows
    import cec_zone_fill as fill
    import cec_field_coupling as field
    import cec_native_frozen_zone_access as frozen
    from cec_native_items import discard_items
    source=Path(source).resolve(strict=True);binding=process.pin(source)
    rows=list(vip.rows(values).values());require(rows,'nonempty_typed_factory_VIP_refill_frame_required')
    require(type(board_hint)is str and board_hint,'explicit_refill_frame_board_identity_required')
    def remaining():
        require(time.monotonic()<deadline,'private_VIP_refill_frame_deadline')
        return min(7.,deadline-time.monotonic())
    plans=[]
    for row in rows:
        plans.append(windows.plan(source,board_hint=board_hint,pad_uuid=row['owner_pad_uuid'],
            position_nm=row['at_nm'],factory_vip_intent=row,timeout_s=remaining()))
    require(len({row['group_uuid']for row in rows})==1,'one_exact_refill_frame_scope_group_required')
    board=p.LoadBoard(str(source));windows._install_Source_floors(board,plans[0]['full_Source_board_floors_mm'])
    for proposal in plans:windows._add(board,proposal)
    compilation=fill.compile_selected(board,[z for z in board.Zones()if not z.GetIsRuleArea()],
        timeout_s=remaining(),initialize_selected=True)
    require(compilation['stable'],'private_VIP_frame_native_refill_incomplete')
    with tempfile.TemporaryDirectory(prefix='cec-private-VIP-refill-')as work:
        snapshot=force._copy_family(source,Path(work)/'snapshot');field._save_field_snapshot(board,snapshot)
        probe=p.LoadBoard(str(snapshot));probe.SetFileName(str(source))
        windows._install_Source_floors(probe,plans[0]['full_Source_board_floors_mm'])
        incoming={row['uuid']for row in rows}
        discard_items(probe,[t for t in probe.GetTracks()if force._uid(t)in incoming])
        # The holes are absent from this fresh probe: no existing-hole escape.
        # Exact freshly compiled material replaces outline reservations only
        # for this bounded guard, not for locality/current acceptance.
        with frozen.frozen(probe,snapshot,timeout_s=remaining()):
            received=vip.construct(source,probe,rows,deadline=deadline)
    process._validate_pin(binding);remaining()
    return probe,dict(scope='PRIVATE_WHOLE_NATIVE_REFILL_AUTHORING_ONLY',source=binding,
        source_window_plans=plans,explicit_factory_vip_construction=received,native_fill=compilation,
        actual_all_layer_new_hole_guards_pass=True,source_parts_rules_and_current_requirements_unchanged=True,
        strict_local_window_received=False,all_power_material_current_and_return_gates_still_required=True,
        geometry_or_connectivity_accepted=False,routing_admitted=False,current_qualified=False,
        release_authority=False)


def write_private(source,values,directory,*,board_hint,timeout_s=10.):
    import cec_force_current as force
    import cec_signal_via_clearance_window as windows
    import cec_source_retaining_ses_import as text_io
    import cec_native_ground_span_reflow as lease
    deadline=lease._deadline(timeout_s);source=Path(source).resolve(strict=True)
    board,receipt=construct(source,values,board_hint=board_hint,deadline=deadline)
    # Whole native refill is deliberately disclosed. Preserve every literal
    # Source static zone definition and noncopper object, replacing ONLY its
    # derived positive fill; normal literal assembly owns new vias/groups.
    proposal=dict(ground_zone_uuids=[force._uid(z)for z in board.Zones()
            if not z.GetIsRuleArea()and z.GetNetname()=='GND'],
        foreign_zones=[dict(uuid=force._uid(z))for z in board.Zones()
            if not z.GetIsRuleArea()and z.GetNetname()!='GND'])
    destination=Path(directory).resolve();require(not destination.exists(),'new_private_refill_frame_directory_required')
    material=windows.geometry._literal_text(source,board,proposal)
    with tempfile.TemporaryDirectory(prefix='cec-private-VIP-publish-',dir=destination.parent)as work:
        staging=Path(work)/'frame';temporary=force._copy_family(source,staging)
        text_io.write_raw(temporary,material);candidate=process.pin(temporary)
        process._validate_pin(receipt['source'])
        require(time.monotonic()<deadline,'private_VIP_refill_frame_saved_deadline')
        require(not destination.exists(),'new_private_refill_frame_directory_required')
        os.rename(staging,destination)
    candidate['path']=str(destination/source.name)
    return dict(receipt,candidate=candidate,complete=True,
        independent_saved_DRC_partitions_process_material_and_craft_receiving_required=True)
