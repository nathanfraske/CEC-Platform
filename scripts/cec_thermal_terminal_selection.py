"""Exact optional native pad selection for worst-contact thermal scenarios.

References/net/layers remain explicit. A pad UUID is never a current rating,
an ideal barrel, or authority to distribute current across connector pins.
Reference banks exclude manufacturer-verified control/measurement lands;
unknown package functions remain conservative. Actual pad copper is retained.
"""
import time
import os


def scoped_pad_id(pad):
    """Legacy boards can reuse library pad UUIDs across distinct footprints."""
    return pad.GetParentFootprint().m_Uuid.AsString() + "/" + pad.m_Uuid.AsString()


def flashed_layers(item, enabled):
    """Sheet contacts only. A plated barrel can pass through an unflashed foil."""
    return [name for layer, name in enabled.items()
            if item.IsOnLayer(layer) and item.FlashLayer(layer)]


def transport_pads(pads):
    """Resolve only banks which actually contain a known nonload function.

    A plain power/connector bank needs no new Source classification. Every
    exclusion still requires the shared complete manufacturer/package proof.
    """
    import cec_device_power_roles as roles
    groups={}
    for pad in pads:
        fp=pad.GetParentFootprint()
        groups.setdefault(str(fp.m_Uuid.AsString()),(fp,[]))[1].append(pad)
    kept=[];excluded=[]
    for fp,bank in groups.values():
        model=roles.footprint_contract(fp)
        if model and any(model['pins'].get(str(p.GetNumber()))in roles.NONTRANSPORT_ROLES for p in bank):
            accepted,omitted=roles.transport_terminals(bank,board_hint=os.environ.get('CEC_THERMAL_BOARD_HINT'))
            kept.extend(accepted);excluded.extend(omitted)
        else:kept.extend(bank)
    return kept,excluded


def pads(board, net, refs, layer_names_by_id, *, allowed_layers=None,
         pad_uuids=None, deadline=None, max_pads=4096):
    if (type(net) is not str or not net or not isinstance(refs,(list,tuple,set,frozenset))
            or not refs or any(type(ref) is not str or not ref for ref in refs)
            or len(refs)!=len(set(refs))):
        raise ValueError('thermal_terminal_explicit_unique_references_required')
    wanted=set(refs)
    if pad_uuids is not None:
        if (not isinstance(pad_uuids,(list,tuple,set,frozenset))
                or not 1<=len(pad_uuids)<=max_pads
                or any(type(uid) is not str or not uid for uid in pad_uuids)
                or len(pad_uuids)!=len(set(pad_uuids))):
            raise ValueError('thermal_terminal_unique_nonempty_pad_scope_required')
        selected=set(pad_uuids)
    else:selected=None
    scoped = selected is not None and all("/" in value for value in selected)
    enabled={int(layer) for layer in board.GetEnabledLayers().CuStack()}
    layer_names_by_id={layer:name for layer,name in layer_names_by_id.items() if int(layer) in enabled}
    allowed=set(layer_names_by_id.values()) if allowed_layers is None else set(allowed_layers)
    rows=[];all_ids=set();count=0
    for fp in board.GetFootprints():
        for pad in fp.Pads():
            if deadline is not None and time.monotonic()>=deadline:
                raise ValueError('thermal_terminal_selection_deadline')
            count+=1
            if count>50000:raise ValueError('thermal_terminal_native_inventory_bound')
            uid=scoped_pad_id(pad) if scoped else str(pad.m_Uuid.AsString())
            if uid in all_ids:raise ValueError('thermal_terminal_ambiguous_native_identity')
            all_ids.add(uid)
            ref=str(fp.GetReference())
            if (ref not in wanted or str(pad.GetNetname())!=net
                    or selected is not None and uid not in selected):continue
            flashed = set(flashed_layers(pad, layer_names_by_id))
            layers = sorted(flashed & allowed)
            if not layers:continue
            nominal = {layer_names_by_id[layer] for layer in pad.GetLayerSet().Seq()
                       if layer in layer_names_by_id}
            rows.append(dict(uuid=uid,ref=ref,pad=str(pad.GetNumber()),layers=layers,native=pad,
                             unflashed_layers=sorted(nominal-flashed)))
            if len(rows)>max_pads:raise ValueError('thermal_terminal_pad_inventory_bound')
    kept,excluded=transport_pads([row['native']for row in rows])
    kept_ids={scoped_pad_id(p) if scoped else str(p.m_Uuid.AsString()) for p in kept}
    if selected is not None and selected&{row['uuid']for row in excluded}:
        raise ValueError('thermal_terminal_explicit_scope_contains_nontransport_pin')
    rows=[row for row in rows if row['uuid']in kept_ids]
    if (not rows or wanted-{row['ref'] for row in rows}
            or selected is not None and selected!={row['uuid'] for row in rows}):
        raise ValueError('thermal_terminal_selected_native_pad_unresolved')
    return rows
