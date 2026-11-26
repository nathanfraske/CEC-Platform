"""Conservative proposal radii; native collision checks remain authoritative."""


def proposal_buffer_mm(width_nm, clearance_nm, item_clearance_nm, *, safety_nm=20000):
    """Expand actual object material for a candidate route's centreline.

    Use the stricter caller/object requirement. A mask must not erase a
    mounting-hole, net-class or local-pad clearance by using a global constant.
    This does not prove drill, layer-span, current or manufacturing legality.
    """
    values = (width_nm, clearance_nm, item_clearance_nm, safety_nm)
    if any(type(value) is not int or not 0 <= value <= 100000000 for value in values):
        raise ValueError('bounded_integer_native_dimensions_required')
    if width_nm == 0:
        raise ValueError('positive_route_width_required')
    return (width_nm / 2 + max(clearance_nm, item_clearance_nm) + safety_nm) / 1e6
