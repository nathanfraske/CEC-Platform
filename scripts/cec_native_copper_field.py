"""Explicit-plan conditional native sheet/barrel field diagnostic; never CAD writes.

No load/material defaults, rating authority, board cases or admission machinery.
CLI: PYTHONPATH=scripts:src python3 scripts/cec_native_copper_field.py PLAN.json
Requires Shapely>=2.1 for the canonical constrained conformal mesh.
"""
from copy import deepcopy
import argparse
import hashlib
import json
import math
from pathlib import Path
import time

import cec_conformal_copper as conformal
import cec_kelvin_copper_cut as native
from cec_campaign import process_authority as process


def positive(value, name):
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        raise ValueError('positive_finite_' + name + '_required')


def validate_plan(plan):
    required = {'schema', 'source', 'net', 'source_electrodes', 'sink_electrodes',
        'terminal_layer', 'approved_current_A', 'current_authority', 'reference',
        'max_edge_mm', 'timeout_s', 'output', 'physical_or_numerical_qualification'}
    if type(plan) is not dict or set(plan) != required or type(plan['schema']) is not int or plan['schema'] != 1:
        raise ValueError('exact_native_field_plan_schema_required')
    if plan['physical_or_numerical_qualification'] is not False:
        raise ValueError('conditional_reference_only_required')
    if type(plan['net']) is not str or not plan['net'] or type(plan['terminal_layer']) is not str:
        raise ValueError('explicit_net_and_terminal_layer_required')
    for key in ('approved_current_A', 'max_edge_mm', 'timeout_s'):
        positive(plan[key], key)
    if plan['timeout_s'] > 8.5:
        raise ValueError('field_timeout_must_not_exceed_8_5_seconds')
    if type(plan['current_authority']) is not str or not plan['current_authority'].strip():
        raise ValueError('explicit_current_authority_description_required')
    if type(plan['output']) is not str or not Path(plan['output']).is_absolute():
        raise ValueError('absolute_output_required')
    identities = []
    identity_keys = {'kind', 'uuid', 'net', 'footprint_uuid', 'ref', 'pad', 'position_nm'}
    for bank in ('source_electrodes', 'sink_electrodes'):
        if type(plan[bank]) is not list or not 1 <= len(plan[bank]) <= 256:
            raise ValueError('bounded_nonempty_exact_electrode_bank_required')
        for row in plan[bank]:
            if (type(row) is not dict or set(row) != identity_keys or row['kind'] != 'PAD'
                    or row['net'] != plan['net'] or type(row['uuid']) is not str
                    or type(row['position_nm']) is not list or len(row['position_nm']) != 2
                    or any(type(q) is not int for q in row['position_nm'])):
                raise ValueError('exact_native_pad_identity_required')
            identities.append(row['uuid'])
    if len(set(identities)) != len(identities):
        raise ValueError('duplicate_or_aliased_electrode_identity')
    ref = plan['reference']
    keys = {'layers', 'dielectric_mm', 'rho_ohm_m', 'barrel_wall_mm',
        'factory_minima_qualified', 'provenance'}
    if type(ref) is not dict or set(ref) != keys or ref['factory_minima_qualified'] is not False:
        raise ValueError('explicit_unqualified_reference_material_required')
    if (type(ref['layers']) is not list or not 1 <= len(ref['layers']) <= 64
            or type(ref['dielectric_mm']) is not list
            or len(ref['dielectric_mm']) != len(ref['layers']) - 1
            or type(ref['provenance']) is not str or not ref['provenance'].strip()):
        raise ValueError('complete_ordered_reference_stack_required')
    names = []
    for row in ref['layers']:
        if type(row) is not dict or set(row) != {'name', 'copper_mm'} or type(row['name']) is not str:
            raise ValueError('exact_reference_layer_required')
        positive(row['copper_mm'], 'copper_mm')
        names.append(row['name'])
    if len(set(names)) != len(names) or plan['terminal_layer'] not in names:
        raise ValueError('unique_layers_and_enabled_terminal_layer_required')
    for value in ref['dielectric_mm']:
        positive(value, 'dielectric_mm')
    for key in ('rho_ohm_m', 'barrel_wall_mm'):
        positive(ref[key], key)
    return deepcopy(plan)


def solve_plan(plan):
    """Return a source-bound JSON-compatible result; no file/board writes."""
    plan = validate_plan(plan)
    validated_plan_sha256 = hashlib.sha256(json.dumps(plan, sort_keys=True,
        separators=(',', ':'), allow_nan=False).encode()).hexdigest()
    started = time.monotonic()
    path = process._validate_pin(plan['source'])
    deadline = started + plan['timeout_s']
    result = dict(schema=1, source=plan['source'], net=plan['net'],
        terminal_layer=plan['terminal_layer'], validated_plan_sha256=validated_plan_sha256,
        source_electrodes=plan['source_electrodes'], sink_electrodes=plan['sink_electrodes'],
        approved_current_A=plan['approved_current_A'], current_authority=plan['current_authority'],
        reference=plan['reference'], max_edge_mm=plan['max_edge_mm'],
        physical_or_numerical_qualification=False, no_CAD_writes=True,
        conditional_external_terminal_model='One common-potential bank per selected source/sink bank on the explicitly selected face; no qualified pin/current-sharing/contact model.',
        no_bar_shunt_or_component_internal_transport=True,
        actual_bores_subtracted=True, real_pad_pin_weights_not_assumed_equal=True)
    try:
        import pcbnew
        import shapely
        from shapely import affinity
        from shapely.geometry import Point, LineString
        from shapely.ops import unary_union
        board = pcbnew.LoadBoard(str(path))
        work = native._Work(deadline)
        layers = tuple(board.GetEnabledLayers().CuStack())
        if not layers or len(layers) > 64:
            raise ValueError('invalid_enabled_copper_stack')
        footprints = list(board.GetFootprints())
        pads = [q for fp in footprints for q in fp.Pads()]
        tracks = list(board.GetTracks())
        zones = [q for q in board.Zones() if not q.GetIsRuleArea()]
        graphics = [*board.GetDrawings(), *[q for fp in footprints for q in fp.GraphicalItems()]]
        if len(pads) + len(tracks) + len(zones) + len(graphics) > native.MAX_ITEMS:
            raise ValueError('native_field_inventory_budget')
        layer_names = [pcbnew.LayerName(lid) for lid in layers]
        ref = plan['reference']
        if layer_names != [q['name'] for q in ref['layers']]:
            raise ValueError('reference_stack_native_layer_order_mismatch')
        terminal = layers[layer_names.index(plan['terminal_layer'])]
        byid = {q.m_Uuid.AsString(): q for q in pads}
        banks = []
        for name in ('source_electrodes', 'sink_electrodes'):
            bank = []
            for row in plan[name]:
                q = byid.get(row['uuid'])
                if q is None or native.identity(q) != row or not q.IsOnLayer(terminal) or (
                        hasattr(q, 'FlashLayer') and not q.FlashLayer(terminal)):
                    raise ValueError('stale_missing_or_wrong_face_electrode')
                bank.append(q)
            banks.append(bank)
        drilled = [q for q in [*pads, *tracks] if native._simple_drill(q, layers)]
        holes = unary_union([native._hole(q, True, work) for q in drilled])
        mm = lambda g: affinity.scale(g, xfact=1e-6, yfact=1e-6, origin=(0, 0))
        geoms, graphic_counts = {}, {}
        for lid in layers:
            work.tick()
            selected = [q for q in [*pads, *tracks] if q.GetNetname() == plan['net']
                and q.IsOnLayer(lid) and (not hasattr(q, 'FlashLayer') or q.FlashLayer(lid))]
            selected_zones = [q for q in zones if q.GetNetname() == plan['net'] and q.IsOnLayer(lid)]
            lower = [native._shape(q, lid, False, work) for q in selected]
            lower.extend(native._filled_shape(q, lid, False, work) for q in selected_zones)
            upper = unary_union([native._shape(q, lid, True, work) for q in selected] +
                [native._filled_shape(q, lid, True, work) for q in selected_zones])
            copper_graphics = [q for q in graphics if q.IsOnLayer(lid)]
            for graphic in copper_graphics:
                if not native._shape(graphic, lid, True, work).disjoint(upper):
                    raise ValueError('unassigned_copper_graphic_touches_selected_net')
            graphic_counts[pcbnew.LayerName(lid)] = len(copper_graphics)
            geoms[lid] = mm(unary_union(lower).difference(holes))
        copper = [q['copper_mm'] for q in ref['layers']]
        z = [0.]
        for i, d in enumerate(ref['dielectric_mm']):
            z.append(z[-1] + copper[i]/2 + d + copper[i+1]/2)
        model = conformal.Model(deadline=deadline)
        meshes, ids = {}, {}
        for lid, zi, thick in zip(layers, z, copper):
            if geoms[lid].is_empty:
                continue
            mesh = conformal.mesh(geoms[lid], plan['max_edge_mm'], deadline=deadline)
            meshes[lid] = mesh
            ids[lid] = model.add_sheet(pcbnew.LayerName(lid), zi, mesh, thick*1e-3/ref['rho_ohm_m'])
        result['meshes'] = {pcbnew.LayerName(lid): m['receipt'] for lid, m in meshes.items()}
        result['unassigned_copper_graphics_upper_disjoint'] = graphic_counts
        walls = []
        for q in drilled:
            if q.GetNetname() != plan['net'] or (q.GetClass() == 'PAD' and q.GetAttribute() != pcbnew.PAD_ATTRIB_PTH):
                continue
            bore = mm(native._hole(q, True, work))
            if bore.geom_type != 'Polygon':
                raise ValueError('single_barrel_polygon_required')
            receipt = model.add_wall(q.m_Uuid.AsString(), LineString(bore.exterior.coords), z,
                ref['barrel_wall_mm']*1e-3/ref['rho_ohm_m'])
            walls.append(dict(identity=native.identity(q), actual_prismatic_bore_boundary_used=True,
                circular_min_diameter_substitution=False, native_through_span=layer_names, **receipt))
        result['barrels'] = walls
        faces, per_pad = [], []
        for bank in banks:
            bank_nodes, pad_nodes = set(), []
            for q in bank:
                face = mm(native._shape(q, terminal, False, work).difference(holes))
                nodes = [int(ids[terminal][i]) for i, xy in enumerate(meshes[terminal]['points']) if face.covers(Point(xy))]
                if not nodes:
                    raise ValueError('electrode_has_no_actual_face_nodes')
                if bank_nodes.intersection(nodes):
                    raise ValueError('overlapping_pad_electrode_nodes')
                bank_nodes.update(nodes)
                pad_nodes.append((q.m_Uuid.AsString(), nodes))
            faces.append(sorted(bank_nodes))
            per_pad.append(pad_nodes)
        solved = model.solve(*faces, plan['approved_current_A'])
        result.update(status='conditional_native_multilayer_finite_contact_solved',
            solution={k:v for k,v in solved.items() if k not in ('V', 'reactions_by_sheet_node')},
            conditional_source_pin_reactions_A={key:sum(solved['reactions_by_sheet_node'][q] for q in nodes) for key,nodes in per_pad[0]},
            conditional_sink_pin_reactions_A={key:sum(solved['reactions_by_sheet_node'][q] for q in nodes) for key,nodes in per_pad[1]})
        result['layer_z_mm'] = z
        result['shapely'] = shapely.__version__
    except (ValueError, native.Unknown) as error:
        result.update(status='declined', reason=str(error))
    if process.pin(path) != plan['source']:
        raise ValueError('source_family_changed_during_field_solve')
    result.update(elapsed_s=time.monotonic()-started, source_family_unchanged=True,
        code_sha256={p.name: process._hash(p) for p in (Path(__file__), Path(conformal.__file__), Path(native.__file__))})
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('plan', type=Path)
    args = parser.parse_args(argv)
    raw = args.plan.read_bytes()
    plan = validate_plan(json.loads(raw))
    import cec_force_current as force
    protected = force._protected_paths(Path(plan['source']['path'])) | {str(args.plan.resolve())}
    destination = Path(plan['output'])
    force._check_output(destination, protected, candidate_directory=Path(plan['source']['path']).parent)
    if destination.exists():
        raise ValueError('output_must_be_new_file')
    result = solve_plan(plan)
    if args.plan.read_bytes() != raw:
        raise ValueError('plan_changed_during_field_solve')
    force._check_output(destination, protected, candidate_directory=Path(plan['source']['path']).parent)
    result['plan_sha256'] = hashlib.sha256(raw).hexdigest()
    with destination.open('x') as stream:
        json.dump(result, stream, indent=2, allow_nan=False)
        stream.write('\n')
    print(json.dumps(dict(status=result['status'], reason=result.get('reason'), output=str(destination))))
    return 0 if result['status'] != 'declined' else 2


if __name__ == '__main__':
    raise SystemExit(main())
