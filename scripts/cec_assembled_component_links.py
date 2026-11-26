"""Reviewed fitted-component *topology*, separate from PCB metal and capacity.

No inferred same-net/same-number shorts, electrical resistances, heatless bars,
joint quality, current ratings or installed geometry. Explicit selections bind
registered part evidence to separate physical electrodes and a fresh source
export. The copper-cut core still evaluates all actual copper at consumption.
"""
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import time
from types import MappingProxyType
from uuid import UUID
from weakref import WeakValueDictionary
import xml.etree.ElementTree as ET

import pcbnew
import cec_component_jumper_metadata as metadata
from cec_footprint_fields import footprint_properties

ROOT = Path(__file__).resolve().parent.parent
_SEAL = object()  # In-process provenance; never serialized/caller JSON authority.
_ENROLLED = WeakValueDictionary()  # Opaque live instance enrollment, not a sandbox.
# Part models, not board/refdes/placement exceptions. New models need reviewed
# primary evidence and electrode enrollment, not a caller success boolean.
MODELS = MappingProxyType({name:MappingProxyType(model) for name,model in {
    'Mac8/MJP-1.0': dict(manufacturer='Mac8', mpn='MJP-1.0',
        footprint='Mac8_MJP_1p0_NOMINAL_PROTOTYPE', half_pitch_nm=12700000, land_nm=2000000,
        pdf='experiments/busbars/full-trunk-screen-20261106/mac8-mjp-manufacturer.pdf',
        sha256='c36c7df239585ae253183bb457c8d6cd24610c395ab2b82475334250e99a7e9b',
        url='https://www.mac8japan.com/uploads/entry_meta/file_value/2890/en_2022a_mjp.pdf',
        page=242, revision='44526A'),
    'Mac8/MJW-0.8': dict(manufacturer='Mac8', mpn='MJW-0.8',
        footprint='Mac8_MJW_0p8_NOMINAL_PROTOTYPE', half_pitch_nm=12160000, land_nm=4000000,
        pdf='experiments/busbars/vertical-lanes-20261106/mac8-mjw-manufacturer.pdf',
        sha256='b1133cdb287e1064d04aecbb3171348cb676e20658709e3cfeb1d3e191e21586',
        url='https://www.mac8japan.com/uploads/entry_meta/file_value/2357/en_2022a_mjw.pdf',
        page=245, revision='44526A'),
}.items()})


def _need(value, reason):
    if not value:
        raise ValueError(reason)


def _sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _uid(item):
    return str(item.m_Uuid.AsString())


def _fingerprint(fp):
    io = pcbnew.PCB_IO_KICAD_SEXPR()
    io.Format(fp)
    return hashlib.sha256(io.GetStringOutput(False).encode()).hexdigest()


def _one_xml(parent, tag):
    rows = parent.findall(tag)
    _need(len(rows) == 1, 'single_assembled_source_field_required:'+tag)
    return rows[0]


def _unique_xml(rows):
    result = {}
    for row in rows:
        name = row.get('name')
        _need(name and name not in result, 'unique_assembled_source_named_fields_required')
        result[name] = row
    return result


def _uuid(text):
    _need(type(text) is str, 'assembled_source_uuid_required')
    value = str(UUID(text))
    _need(text == value, 'canonical_assembled_source_uuid_required')
    return value


def _source_instance(comp, root_uuid):
    sheet = _one_xml(comp, 'sheetpath').get('tstamps')
    _need(sheet and sheet.startswith('/') and sheet.endswith('/'),
        'assembled_source_sheet_path_required')
    # Exported sheet paths omit the root schematic UUID, whereas native
    # footprint paths include it. Never enroll another same-ref instance.
    sheets = [] if sheet == '/' else [_uuid(part) for part in sheet[1:-1].split('/')]
    symbol = _uuid(_one_xml(comp, 'tstamps').text)
    return '/'+'/'.join([_uuid(root_uuid), *sheets, symbol])


def _observe(schematic, deadline):
    """Fresh actual hierarchy and XML, including implicit single-pin jumpers."""
    import cec_toolchain
    path = Path(schematic).resolve(strict=True)
    files = metadata._hierarchy(path, deadline=deadline)
    source_tree = metadata._parse(path.read_text())
    root_uuid = _uuid(metadata._atom(metadata._one(source_tree, 'uuid')[1]))
    cli = cec_toolchain.require_kicad_cli('assembled component source export')
    cli_sha = _sha(cli)
    with tempfile.TemporaryDirectory(prefix='cec-assembled-source-') as tmp:
        output = Path(tmp)/'source.xml'
        remaining = deadline-time.monotonic()
        _need(remaining > 0, 'assembled_source_deadline')
        run = subprocess.run([cli, 'sch', 'export', 'netlist', '--format', 'kicadxml',
            '--output', str(output), str(path)], capture_output=True, timeout=remaining)
        _need(run.returncode == 0 and output.is_file(), 'assembled_source_export_failed')
        _need(output.stat().st_size <= 16*1024*1024, 'assembled_source_export_oversized')
        raw = output.read_bytes()
    _need(files == metadata._hierarchy(path, deadline=deadline) and _sha(cli) == cli_sha,
        'assembled_source_or_exporter_changed')
    root = ET.fromstring(raw)
    _need(root.tag == 'export', 'assembled_native_source_export_required')
    components = {}
    for comp in root.findall('./components/comp'):
        ref = comp.get('ref')
        _need(ref and ref not in components, 'assembled_unique_source_reference_required')
        components[ref] = comp
    nets = {}
    for net in root.findall('./nets/net'):
        for node in net.findall('node'):
            key = (node.get('ref'), node.get('pin'))
            _need(key not in nets, 'assembled_unique_source_pin_required')
            nets[key] = dict(net=net.get('name'), pintype=node.get('pintype'))
    return dict(components=components, nets=nets, root_uuid=root_uuid,
        files={str(p):h for p,h in files.items()},
        exporter=str(cli), exporter_sha256=cli_sha,
        export_sha256=hashlib.sha256(raw).hexdigest())


@dataclass(frozen=True)
class _Link:
    a: object
    b: object
    _witness_json: str

    @property
    def witness(self):
        return json.loads(self._witness_json)


@dataclass(frozen=True)
class BoundConnections:
    _entries: tuple
    _footprints: tuple
    _files: tuple
    _producer_sha256: str
    _seal: object

    def validate(self, board, deadline):
        _need(_ENROLLED.get(id(self)) is self and self._seal is _SEAL
            and 1 <= len(self._entries) == len(self._footprints) <= 8,
            'enrolled_assembled_context_required')
        _need(time.monotonic() < deadline, 'assembled_context_deadline')
        _need(self._producer_sha256 == _sha(__file__), 'assembled_context_code_changed')
        _need(all(_sha(path) == sha for path,sha in self._files), 'assembled_context_source_changed')
        fps = {_uid(fp): fp for fp in board.GetFootprints()}
        _need(all(uid in fps and _fingerprint(fps[uid]) == sha for uid,sha in self._footprints),
            'assembled_context_component_changed')

    def links(self, net):
        return [entry for entry in self._entries if entry.a.GetNetname() == net]

    def evidence(self, net):
        return [entry.witness for entry in self.links(net)]


def bind(board, selections, schematic, *, timeout_s=5.):
    """Enroll only explicitly selected registered fitted conducting components.

    Uses actual source Manufacturer/MPN/value/footprint/passive pin/net and
    distinct native electrode UUIDs. Neither footprint naming nor jumper
    metadata alone is authority. This never changes the board or its graph.
    """
    _need(type(timeout_s) in (int,float) and 0 < timeout_s <= 7., 'bounded_assembled_binding_required')
    deadline = time.monotonic()+timeout_s
    _need(type(selections) is list and 1 <= len(selections) <= 8,
        'bounded_explicit_component_selections_required')
    fps = {_uid(fp): fp for fp in board.GetFootprints()}
    seen = set()
    pending = []
    for selection in selections:
        _need(type(selection) is dict and set(selection) == {'footprint_uuid','model_id'},
            'exact_component_selection_required')
        uid, model_id = selection['footprint_uuid'], selection['model_id']
        _need(type(uid) is str and uid in fps and uid not in seen
            and type(model_id) is str and model_id in MODELS, 'registered_distinct_component_required')
        seen.add(uid)
        fp, model = fps[uid], MODELS[model_id]
        props = footprint_properties(fp)
        _need(not fp.IsDNP() and fp.GetDuplicatePadNumbersAreJumpers()
            and props.get('Manufacturer') == model['manufacturer']
            and props.get('MPN') == model['mpn'] and fp.GetValue() == model['mpn']
            and fp.GetFPIDAsString().split(':')[-1] == model['footprint'],
            'selected_fitted_manufacturer_component_required')
        pads = list(fp.Pads())
        _need(len(pads) == 2 and len({_uid(p) for p in pads}) == 2
            and len({p.GetNetname() for p in pads}) == 1 and bool(pads[0].GetNetname()),
            'distinct_same_net_component_electrodes_required')
        _need(all(p.GetAttribute() == pcbnew.PAD_ATTRIB_SMD and not p.HasHole()
            and p.GetNumber() == '1' and p.GetShape() == pcbnew.PAD_SHAPE_RECT
            and list(p.GetSize()) == [model['land_nm']]*2
            and list(p.GetLayerSet().CuStack()) == [fp.GetLayer()] for p in pads)
            and sorted(tuple(p.GetFPRelativePosition()) for p in pads) ==
                [(-model['half_pitch_nm'],0),(model['half_pitch_nm'],0)],
            'registered_native_electrode_pattern_required')
        pdf = ROOT/model['pdf']
        _need(_sha(pdf) == model['sha256'], 'reviewed_continuity_drawing_changed')
        pending.append((fp,model_id,model,pads,pdf))
    observed = _observe(schematic, deadline)
    entries, hashes, fingerprints = [], dict(observed['files']), []
    hashes[observed['exporter']] = observed['exporter_sha256']
    from cec_kelvin_copper_cut import identity
    for fp,model_id,model,pads,pdf in pending:
        ref = fp.GetReference()
        comp = observed['components'].get(ref)
        _need(comp is not None, 'selected_component_source_instance_missing')
        fields = _unique_xml(_one_xml(comp, 'fields').findall('field'))
        properties = _unique_xml(comp.findall('property'))
        _need(not {'dnp','exclude_from_board'}.intersection(properties),
            'selected_component_source_not_populated_on_board')
        instance_path = _source_instance(comp, observed['root_uuid'])
        _need(str(fp.GetPath().AsString()) == instance_path,
            'selected_component_source_instance_path_disagrees')
        units = _one_xml(comp, 'units').findall('unit')
        _need(len(units) == 1 and units[0].get('name') == 'A',
            'selected_component_source_unit_inventory_disagrees')
        pins = _one_xml(units[0], 'pins').findall('pin')
        _need(len(pins) == 1 and pins[0].get('num') == '1',
            'selected_component_source_pin_inventory_disagrees')
        relation = observed['nets'].get((ref,'1'))
        _need(all(name in fields and fields[name].text == model[key]
                and (name not in properties or properties[name].get('value') == model[key])
                for name,key in [('Manufacturer','manufacturer'),('MPN','mpn')])
            and _one_xml(comp, 'value').text == model['mpn']
            and (_one_xml(comp, 'footprint').text or '').split(':')[-1] == model['footprint']
            and _one_xml(comp, 'duplicate_pin_numbers_are_jumpers').text == '1'
            and relation == dict(net=pads[0].GetNetname(), pintype='passive')
            and {key for key in observed['nets'] if key[0] == ref} == {(ref,'1')},
            'selected_component_source_part_pin_or_net_disagrees')
        witness = dict(kind='FITTED_COMPONENT_CONDUCTOR', model_id=model_id,
            footprint_uuid=_uid(fp), ref=ref, electrodes=[identity(p) for p in pads],
            manufacturer_drawing=dict(path=str(pdf),sha256=model['sha256'],url=model['url'],
                catalog_page=model['page'],revision=model['revision']),
            source_export_sha256=observed['export_sha256'],
            source_instance_path=instance_path,
            source_excluded_from_bom='exclude_from_bom' in properties,
            topology_only=True, PCB_copper_invented=False, zero_ohm_resistance_assumed=False,
            current_joint_height_or_thermal_qualified=False,
            conditions=['Correct selected part populated with both intended conducting joints',
                'No unintended component-body contact with other conductors'])
        entries.append(_Link(pads[0],pads[1],json.dumps(witness,sort_keys=True)))
        hashes[str(pdf)] = model['sha256']
        fingerprints.append((_uid(fp),_fingerprint(fp)))
    context = BoundConnections(tuple(entries),tuple(fingerprints),tuple(sorted(hashes.items())),_sha(__file__),_SEAL)
    _ENROLLED[id(context)] = context
    context.validate(board,deadline)
    return context
