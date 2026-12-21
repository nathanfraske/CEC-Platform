"""Physical support and heat ledgers for the steady PCB sheet model."""

import math
import numpy as np


def outline_shape(board):
    import pcbnew
    from cec_assembly_envelope import polygon_from_native

    poly = pcbnew.SHAPE_POLY_SET()
    if not board.GetBoardPolygonOutlines(poly, False) or not poly.OutlineCount():
        raise ValueError("thermal_closed_edge_cuts_required")
    area = polygon_from_native(poly)
    if not area.is_valid or area.is_empty:
        raise ValueError("thermal_invalid_board_domain")
    return area


def outline_mask(board, grid):
    import shapely

    area = outline_shape(board)
    shapely.prepare(area)
    mask = shapely.contains_xy(area, grid.xc[None, :], grid.yc[:, None])
    if not mask.any():
        raise ValueError("thermal_outline_not_resolved")
    return mask


def contact_map(board, grid, refs, conductance, mask):
    """W/K per component, distributed by actual projected pad-metal overlap.

    Pad metal is an explicit proxy for the contact footprint. Evaluate each ref
    separately even where multiple contacts land in the same thermal cell.
    """
    import shapely
    from cec_thermal2d import _pad_polys

    if not math.isfinite(conductance) or conductance < 0:
        raise ValueError("invalid_chassis_conductance")
    result = np.zeros((grid.ny, grid.nx))
    if not conductance:
        return result
    wanted = set(refs or ())
    if not wanted or len(wanted) != len(refs):
        raise ValueError("explicit_unique_chassis_refs_required")
    seen = set()
    for fp in board.GetFootprints():
        name = fp.GetReference()
        if name not in wanted:
            continue
        if name in seen:
            raise ValueError("duplicate_chassis_reference:" + name)
        seen.add(name)
        geom = shapely.union_all([g for pad in fp.Pads() for g in _pad_polys(pad)])
        half = grid.grid_mm / 2
        x0, y0, x1, y1 = geom.bounds
        cols = np.flatnonzero((grid.xc + half > x0) & (grid.xc - half < x1))
        rows = np.flatnonzero((grid.yc + half > y0) & (grid.yc - half < y1))
        x, y = grid.xc[cols][None, :], grid.yc[rows][:, None]
        regions = shapely.box(x - half, y - half, x + half, y + half)
        weights = shapely.area(shapely.intersection(geom, regions))
        indices = np.ix_(rows, cols)
        weights *= mask[indices]
        if not np.isfinite(weights).all() or weights.sum() <= 0:
            raise ValueError("unresolved_chassis_contact:" + name)
        result[indices] += conductance * weights / weights.sum()
    if wanted != seen:
        raise ValueError("missing_chassis_reference:" + ",".join(sorted(wanted - seen)))
    return result


def surface_coefficients(T, ambient, nonlinear, h_eff, c_nat, eps_rad, sigma):
    """Return air and radiation secants in W/m²K, including the zero-rise limit."""
    if not nonlinear:
        return h_eff, 0.0
    absolute, air = T + 273.15, ambient + 273.15
    if air <= 0 or np.any(absolute <= 0):
        raise ValueError("nonpositive_boundary_temperature_K")
    # The symmetric magnitude law retains the sign of heat exchanged
    # with a colder chassis. Factor T^4-Ta^4 to avoid a division at Ta.
    return (
        c_nat * np.abs(T - ambient) ** 0.25,
        eps_rad * sigma * (absolute + air) * (absolute**2 + air**2),
    )


def ledger(
    T,
    grid,
    mask,
    ambient,
    *,
    nonlinear,
    h_eff,
    c_nat,
    eps_rad,
    sigma,
    extra_h,
    case_G,
    case_T,
    mount_cells,
    mount_G,
    copper_W,
    component_W,
):
    """Positive losses leave the physical board. Keep signed boundary exchange."""
    delta = T - ambient
    base, radiation = surface_coefficients(T, ambient, nonlinear, h_eff, c_nat, eps_rad, sigma)
    air = float(((base + extra_h) * delta)[mask].sum() * grid.cell_area_m2)
    rad = float((radiation * delta)[mask].sum() * grid.cell_area_m2)
    difference = T - (ambient if case_T is None else case_T)
    chassis = float((difference * case_G).sum())
    mounts = float(sum(difference.flat[i] * mount_G for i in mount_cells))
    total = float(copper_W + component_W)
    residual = total - air - rad - chassis - mounts
    return dict(
        copper_W=copper_W,
        component_W=component_W,
        total_input_W=total,
        convection_W=air,
        radiation_W=rad,
        chassis_W=chassis,
        mounts_W=mounts,
        residual_W=residual,
        contact_conductance_W_K=float(case_G.sum()),
        area_mm2=float(mask.sum() * grid.grid_mm**2),
        cooling_law="natural_plus_radiation" if nonlinear else "linear",
        linear_h_W_m2K=None if nonlinear else h_eff,
        balanced=abs(residual) <= max(1e-6, 0.002 * max(abs(total), abs(air) + abs(rad))),
    )


def stack(path, board, names, oz, dielectric, ounce_m):
    """Prefer explicit weights and spacings, then the saved physical stack."""
    from cec_hf_channel import board_stack

    order = [names[lid] for lid in board.GetEnabledLayers().CuStack()]
    rows = [r for r in board_stack(path) if r["type"] in ("core", "prepreg", "copper")]
    native_oz, gaps = {}, {}
    previous, space = None, 0.0
    for row in rows:
        thickness = sum(part.get("thickness", 0.0) for part in row["sublayers"])
        if not math.isfinite(thickness) or thickness <= 0:
            raise ValueError("thermal_invalid_native_stack_thickness")
        if row["type"] == "copper":
            key = row["layer"]
            native_oz[key] = thickness / (1000 * ounce_m)
            if previous is not None:
                gaps[previous, key] = space
            previous, space = key, 0.0
        else:
            space += thickness
    if rows and list(native_oz) != order:
        raise ValueError("thermal_native_foil_order_mismatch")
    origins = dict(
        copper="specified" if oz is not None else ("native" if rows else "nominal"),
        spacing="specified" if dielectric is not None else ("native" if rows else "nominal"),
    )
    if oz is None:
        oz = native_oz or {key: (1.0 if key in ("F.Cu", "B.Cu") else 0.5) for key in order}
    if any(not math.isfinite(oz.get(n, 0.0)) or oz.get(n, 0.0) <= 0 for n in order):
        raise ValueError("thermal_positive_copper_weight_required_for_every_enabled_foil")
    if dielectric is None:
        if rows:
            dielectric = gaps
        elif len(order) == 4:
            from cec_thermal2d import DEFAULT_DIELECTRIC_MM

            dielectric = DEFAULT_DIELECTRIC_MM.copy()
        else:
            total = board.GetDesignSettings().GetBoardThickness() / 1e6
            height = (total - sum(oz[key] * 1000 * ounce_m for key in order)) / (len(order) - 1)
            dielectric = dict.fromkeys(zip(order, order[1:]), height)
            origins["spacing"] = "uniform_from_board_thickness"
    if any(not math.isfinite(value) or value <= 0 for value in dielectric.values()):
        raise ValueError("thermal_invalid_dielectric_spacing")
    return oz, dielectric, origins
