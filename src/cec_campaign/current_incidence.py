"""Exact signed-affine current incidence for a caller-supplied finite model.

Positive terminal current enters the component; negative current enters its
board net. This module receives numeric consistency only, not native identity,
device loads, contact sharing, operating demand, thermal or release authority.
It never creates residual/external terminals or divides an electrode bank.
"""
from __future__ import annotations

from fractions import Fraction
import hashlib
import json

from . import current_envelopes as envelopes


def _identity(value):
    if type(value) is not str or not value or len(value) > 128:
        raise ValueError('bounded_nonempty_current_terminal_identity_required')
    return value


def project(envelope, terminals):
    """Validate and project exact affine terminal currents at every vertex.

    Each terminal has exactly ``id, component, net, coefficients_A, offset_A,
    allowed_direction``. Direction is into_component, out_of_component, or
    bidirectional. Coefficients multiply the envelope's existing nonnegative
    coordinates; no new load variables or constraints are inferred.

    Returned source/sink rows retain terminal_id and nonnegative amps for an
    explicit native-bank adapter to the weighted electrical APIs. Neither refs
    nor UUIDs are guessed here. Same-net physical terminals never merge.
    """
    if type(terminals) is not list or not 1 <= len(terminals) <= 256:
        raise ValueError('bounded_explicit_current_terminal_inventory_required')
    received = envelopes.vertices(envelope)
    names = received['variables']
    compiled = []; ids = set(); components = set(); nets = set()
    keys = {'id', 'component', 'net', 'coefficients_A', 'offset_A', 'allowed_direction'}
    for row in terminals:
        if type(row) is not dict or set(row) != keys:
            raise ValueError('exact_current_terminal_schema_required')
        uid, component, net = (_identity(row[k]) for k in ('id', 'component', 'net'))
        if uid in ids:
            raise ValueError('unique_current_terminal_identity_required')
        ids.add(uid); components.add(component); nets.add(net)
        if len(components) > 64 or len(nets) > 64:
            raise ValueError('current_component_or_net_inventory_bound')
        coefs = row['coefficients_A']; direction = row['allowed_direction']
        if type(coefs) is not dict or not set(coefs) <= set(names):
            raise ValueError('known_current_terminal_coefficient_variables_required')
        if type(direction) is not str or direction not in (
                'into_component', 'out_of_component', 'bidirectional'):
            raise ValueError('explicit_current_terminal_direction_required')
        compiled.append((uid, component, net,
            tuple(envelopes._number(coefs.get(name, 0)) for name in names),
            envelopes._number(row['offset_A']), direction))
    projected = []
    for point_text in received['vertices_exact']:
        point = tuple(map(Fraction, point_text))
        comp_balance = {k: Fraction(0) for k in components}
        net_balance = {k: Fraction(0) for k in nets}
        values = {}; by_net = {k: dict(sources=[], sinks=[], zero_terminal_ids=[])
            for k in sorted(nets)}
        for uid, component, net, coefs, offset, direction in compiled:
            value = offset + sum(a*x for a, x in zip(coefs, point))
            if ((direction == 'into_component' and value < 0) or
                    (direction == 'out_of_component' and value > 0)):
                raise ValueError('current_terminal_direction_violated:' + uid)
            values[uid] = value
            comp_balance[component] += value; net_balance[net] += value
            if value:
                # Component input consumes sheet current: it is a sheet sink.
                side = 'sinks' if value > 0 else 'sources'
                by_net[net][side].append(dict(terminal_id=uid, amps=float(abs(value)),
                    amps_exact=str(abs(value))))
            else:
                by_net[net]['zero_terminal_ids'].append(uid)
        for component, value in sorted(comp_balance.items()):
            if value:
                raise ValueError('signed_component_current_not_conserved:' + component)
        for net, value in sorted(net_balance.items()):
            if value:
                raise ValueError('signed_net_current_not_conserved:' + net)
            total = sum((values[r['terminal_id']] for r in by_net[net]['sinks']), Fraction(0))
            by_net[net].update(total_A=float(total), total_exact=str(total))
        projected.append(dict(vertex_A=[float(v) for v in point], vertex_exact=point_text,
            terminal_currents_A={k: float(v) for k, v in values.items()},
            terminal_currents_exact={k: str(v) for k, v in values.items()}, nets=by_net))
    return dict(schema=1, consistent=True, vertices=projected,
        envelope_receipt=received,
        terminal_model_sha256=hashlib.sha256(json.dumps(terminals, sort_keys=True,
            separators=(',', ':'), allow_nan=False).encode()).hexdigest(),
        scope='caller_supplied_signed_affine_incidence_only',
        exact_for_supplied_decimal_coefficients=True,
        native_identity_or_load_or_current_or_thermal_or_release_qualified=False,
        missing_external_or_residual_or_split_terminals_invented=False,
        spatial_terminal_identity_preserved=True)
