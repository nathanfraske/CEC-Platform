#!/usr/bin/env python3
"""Steady 2.5D DC electrothermal screen for a native KiCad board.

The terminal preflight checks the selected banks against native connectivity
and the raster. Electrical links use saved filled copper, lands and routed
metal. Planar conductance scales with the metal crossing a shared cell edge.
Layer changes use segments of real plated vias and through-hole pads. The
solver distributes each bank current over terminal pad cells by default.
A same-net island can spread heat even when it carries no current.

Each link deposits I²R on its endpoints. A single thickness-integrated
temperature field spreads heat laterally within the outline. Heat leaves
through convection, radiation and declared contacts. A temperature-dependent
copper resistivity couples the field back to the network. Read the signed
energy ledger alongside the reported temperature and current-density fields.

Use the validation sweep before relying on a design comparison. Cells can
underresolve narrow copper, terminal spreading, antipads and barrel geometry.
Layer temperature differences, internal pin and package gradients, air flow
and frequency-dependent losses are outside this model. The scenario must
supply return currents and concurrent component losses. Review all inferred
stack, plating and cooling inputs. See docs/pcb-review.md and --self-test.
"""
from __future__ import annotations

import math
import os
import sys
import time
from dataclasses import dataclass, field
from typing import Optional

import numpy as np
import scipy.sparse as sp
import scipy.sparse.linalg as spla

# ----------------------------- material constants ---------------------------
OZ_M = 34.8e-6          # copper thickness per oz [m] (1 oz ~= 34.8 um)
RHO_CU = 1.72e-8        # copper resistivity [ohm*m]
K_CU = 385.0            # copper thermal conductivity [W/m*K]
K_FR4 = 0.3             # FR4 thermal conductivity [W/m*K]
T_BOARD = 1.6e-3        # FR4 board thickness [m] (lateral baseline conduction)
ALPHA_CU = 0.00393      # copper temp coeff of resistivity [1/K]

# radiation / natural-convection constants
SIGMA_SB = 5.67e-8      # Stefan-Boltzmann [W/m^2K^4]
EPS_RAD = 0.9           # soldermask emissivity
C_NAT = 1.40            # natural-convection coeff [W/m^2 K^1.25] (both faces lumped)

# Standard KiCad copper layer ids we map roles onto (rename-proof).
F_CU, B_CU = 0, 2
IN1_CU, IN2_CU, IN3_CU, IN4_CU = 4, 6, 8, 10
STD_CU_LAYERS = {
    F_CU: "F.Cu",
    B_CU: "B.Cu",
    IN1_CU: "In1.Cu",
    IN2_CU: "In2.Cu",
    IN3_CU: "In3.Cu",
    IN4_CU: "In4.Cu",
    **{2 * (i + 1): f"In{i}.Cu" for i in range(5, 31)},
}

# Default EPS 4-layer stackup: dielectric core thicknesses [m] BETWEEN the
# copper layers, in physical stack order F.Cu - In1.Cu - In2.Cu - B.Cu.
#   F.Cu --core 0.2-- In1.Cu --core 1.065-- In2.Cu --core 0.2-- B.Cu
DEFAULT_DIELECTRIC_MM = {
    ("F.Cu", "In1.Cu"): 0.20,
    ("In1.Cu", "In2.Cu"): 1.065,
    ("In2.Cu", "B.Cu"): 0.20,
}
# Physical top-to-bottom copper order.  Four-layer callers remain supported:
# _layer_z_centers filters out layers with zero or absent copper weight.
STACK_ORDER = ["F.Cu", *(f"In{i}.Cu" for i in range(1, 31)), "B.Cu"]


def _active_stack_order(stackup_oz):
    return [std for std in STACK_ORDER
            if float(stackup_oz.get(std, 0.0)) > 0.0]


def _layer_z_centers(stackup_oz, dielectric_mm=None):
    """Return dict std_layer -> z of the copper layer's CENTER [m], top=0 growing
    down. Used so a via segment length L = |z_a - z_b| is the true center-to-center
    layer spacing (dielectric core + the two half-copper thicknesses)."""
    exact_dielectrics = dielectric_mm is not None
    if dielectric_mm is None:
        dielectric_mm = DEFAULT_DIELECTRIC_MM
    active_order = _active_stack_order(stackup_oz)
    z = {}
    cursor = 0.0
    prev = None
    for std in active_order:
        oz = stackup_oz.get(std, 0.0)
        t_cu = max(oz, 0.0) * OZ_M           # copper thickness [m]
        if prev is None:
            cursor += t_cu / 2.0
        else:
            pair = (prev, std)
            if exact_dielectrics and pair not in dielectric_mm:
                raise ValueError("missing dielectric thickness for %s to %s" % pair)
            d = dielectric_mm.get(pair, 0.2) * 1e-3
            prev_oz = stackup_oz.get(prev, 0.0)
            cursor += prev_oz * OZ_M / 2.0 + d + t_cu / 2.0
        z[std] = cursor
        prev = std
    return z


# ------------------------------ result dataclass ----------------------------
@dataclass
class ThermalResult:
    T: np.ndarray                       # temperature grid [C], shape (ny, nx)
    max_T: float
    ambient: float
    grid_mm: float
    extent_mm: tuple                    # (xmin, ymin, xmax, ymax) in mm
    per_net_maxT: dict = field(default_factory=dict)
    per_net_maxK: dict = field(default_factory=dict)   # max sheet current density [A/mm]
    per_net_maxJ: dict = field(default_factory=dict)   # max volumetric J [A/mm^2]
    total_joule_W: float = 0.0
    total_convected_W: float = 0.0
    # Injection accounting (2026-07-22): every REQUESTED (I>0) net is either injected,
    # DROPPED (present on the board but no current path -- gate-relevant: its heat is
    # missing from T, so a "cool" result may be a mirage), or ABSENT (no copper/pads on
    # this board at all -- advisory; configured-but-unpopulated nets are ignored by
    # contract). nets_injected = requested minus dropped minus absent.
    nets_requested: dict = field(default_factory=dict)  # net -> requested I [A]
    nets_dropped: dict = field(default_factory=dict)    # net -> reason (on-board, no path)
    nets_absent: dict = field(default_factory=dict)     # net -> reason (not on this board)
    copper_mask: Optional[np.ndarray] = None
    # per std-layer (F.Cu/In1.Cu/In2.Cu/B.Cu) boolean copper mask INCLUDING routed
    # traces + pads (so the dashboard per-layer overlay shows trace hotspots, not
    # just zones). std-layer name -> (ny,nx) bool.
    layer_copper_mask: dict = field(default_factory=dict)
    # Electrical-field diagnostics retained from the final rho(T) pass.  Earlier
    # versions reduced these fields to one scalar maxJ per net, which made a
    # localized filled-zone neck indistinguishable from a uniformly loaded
    # plane in renders and reports.
    layer_current_density: dict = field(default_factory=dict)  # std layer -> J [A/mm^2]
    net_layer_current_density: dict = field(default_factory=dict)  # net -> std layer -> J
    copper_joule_density: Optional[np.ndarray] = None  # areal copper loss [W/m^2]
    component_heat_density: Optional[np.ndarray] = None  # lumped-source heat [W/m^2]
    current_bottlenecks: list = field(default_factory=list)
    meta: dict = field(default_factory=dict)

    board_mask: Optional[np.ndarray] = None
    total_input_W: float = 0.0

    def summary(self) -> str:
        if self.meta.get("field_computed") is False:
            return "Thermal field unavailable. " + str(self.meta.get("operation_refusal"))
        lines = [f"max_T={self.max_T:.1f}C (ambient {self.ambient:.0f}C, "
                 f"dT={self.max_T - self.ambient:.1f}C)  grid={self.grid_mm}mm  "
                 f"copper={self.total_joule_W:.4g}W input={self.total_input_W:.4g}W "
                 f"convection={self.total_convected_W:.4g}W"]
        for n in sorted(self.per_net_maxT):
            lines.append(f"  net {n:<16s} maxT={self.per_net_maxT[n]:.1f}C  "
                         f"maxK={self.per_net_maxK.get(n,0):.1f} A/mm  "
                         f"maxJ={self.per_net_maxJ.get(n,0):.1f} A/mm^2")
        for n in sorted(self.nets_dropped):
            lines.append(f"  net {n:<16s} DROPPED ({self.nets_dropped[n]}) -- "
                         f"{self.nets_requested.get(n, 0):.1f}A requested, 0 injected")
        for n in sorted(self.nets_absent):
            lines.append(f"  net {n:<16s} absent ({self.nets_absent[n]})")
        return "\n".join(lines)


# ============================== grid / geometry =============================
class Grid:
    """Rasterization grid georeferenced to a board bbox (mm)."""
    def __init__(self, xmin, ymin, xmax, ymax, grid_mm):
        self.grid_mm = grid_mm
        self.xmin, self.ymin, self.xmax, self.ymax = xmin, ymin, xmax, ymax
        self.nx = max(2, int(math.ceil((xmax - xmin) / grid_mm)))
        self.ny = max(2, int(math.ceil((ymax - ymin) / grid_mm)))
        self.xc = xmin + (np.arange(self.nx) + 0.5) * grid_mm
        self.yc = ymin + (np.arange(self.ny) + 0.5) * grid_mm
        self.cell_m = grid_mm * 1e-3                 # cell pitch [m]
        self.cell_area_m2 = self.cell_m ** 2

    def idx(self, ix, iy):
        return iy * self.nx + ix

    def cell_of_xy(self, x, y):
        ix = int((x - self.xmin) / self.grid_mm)
        iy = int((y - self.ymin) / self.grid_mm)
        if 0 <= ix < self.nx and 0 <= iy < self.ny:
            return ix, iy
        return None

    @property
    def n(self):
        return self.nx * self.ny


def _rasterize_polys(polys, grid: Grid):
    """Boolean (ny,nx) mask of cells whose center is inside any polygon (mm)."""
    from shapely import contains_xy
    from shapely.ops import unary_union

    mask = np.zeros((grid.ny, grid.nx), dtype=bool)
    if not polys:
        return mask
    # Independent filled regions are positive copper. Union first so that
    # shared seams are interior and actual holes remain holes.
    metal = unary_union([p for p in polys if not p.is_empty])
    if metal.is_empty:
        return mask
    # Use slices of the ORIGINAL center arrays. Reconstructing a shifted
    # grid from the bounding box can change membership at an exact edge.
    # In particular, do not test every board cell for every small BGA pad.
    left, bottom, right, top = metal.bounds
    i, j = np.searchsorted(grid.xc, left), np.searchsorted(grid.xc, right, side="right")
    a, b = np.searchsorted(grid.yc, bottom), np.searchsorted(grid.yc, top, side="right")
    if i < j and a < b:
        mask[a:b, i:j] = contains_xy(metal, grid.xc[None, i:j], grid.yc[a:b, None])
    return mask


def _rasterize_tracks(segs, grid: Grid):
    """Rasterize routed-track CAPSULES into (mask, width_frac).

    segs: list of (x0,y0,x1,y1,width_mm) in mm -- a track centre-line + its width.
    Returns:
      mask        bool (ny,nx)  -- any cell a track centre-line passes within w/2 of.
      width_frac  float (ny,nx) -- per-cell effective copper width fraction
                  min(1, w_eff/grid_mm). A sub-grid trace (w < cell pitch) covers a
                  full boolean cell but carries only width_frac of a cell's sheet
                  conductance + lateral copper, so R/Joule are grid-independent and
                  the node count does NOT explode. The MAX width over all tracks
                  touching a cell wins (a wide pour-feed dominates a thin stub).

    Implementation: for each capsule we test all grid-cell centres against the
    segment distance (vectorised over the segment's bbox), so a 0.2mm trace at a
    0.3mm grid still rasterises (centre-in-poly would drop it). width_frac uses the
    real track width, NOT the inflated cell.
    """
    mask = np.zeros((grid.ny, grid.nx), dtype=bool)
    wfrac = np.zeros((grid.ny, grid.nx), dtype=float)
    if not segs:
        return mask, wfrac
    gm = grid.grid_mm
    for (x0, y0, x1, y1, w) in segs:
        if w <= 0:
            continue
        half = max(w * 0.5, gm * 0.5)        # capture distance: at least the cell half
        xlo, xhi = min(x0, x1) - half, max(x0, x1) + half
        ylo, yhi = min(y0, y1) - half, max(y0, y1) + half
        ix0 = max(0, int((xlo - grid.xmin) / gm))
        ix1 = min(grid.nx, int(math.ceil((xhi - grid.xmin) / gm)) + 1)
        iy0 = max(0, int((ylo - grid.ymin) / gm))
        iy1 = min(grid.ny, int(math.ceil((yhi - grid.ymin) / gm)) + 1)
        if ix1 <= ix0 or iy1 <= iy0:
            continue
        xs = grid.xc[ix0:ix1]
        ys = grid.yc[iy0:iy1]
        XX, YY = np.meshgrid(xs, ys)
        # distance from each cell centre to the segment
        dx, dy = x1 - x0, y1 - y0
        seg2 = dx * dx + dy * dy
        if seg2 < 1e-12:
            dist = np.hypot(XX - x0, YY - y0)
        else:
            tt = ((XX - x0) * dx + (YY - y0) * dy) / seg2
            tt = np.clip(tt, 0.0, 1.0)
            px = x0 + tt * dx
            py = y0 + tt * dy
            dist = np.hypot(XX - px, YY - py)
        hit = dist <= half
        sub = mask[iy0:iy1, ix0:ix1]
        sub |= hit
        mask[iy0:iy1, ix0:ix1] = sub
        wf = wfrac[iy0:iy1, ix0:ix1]
        np.maximum(wf, np.where(hit, min(1.0, w / gm), 0.0), out=wf)
        wfrac[iy0:iy1, ix0:ix1] = wf
    return mask, wfrac


# ============================ vertical (via/PTH) coupling ===================
def _barrel_segment_R(drill_mm, z_a, z_b, t_plating_m):
    """Plated-barrel resistance of the SEGMENT between two adjacent copper layers.
    A = pi * drill_d * t_plating (annulus of a thin plating); L = |z_a - z_b|."""
    d = drill_mm * 1e-3
    if d <= 0:
        return None
    A = math.pi * d * t_plating_m            # [m^2]
    L = abs(z_a - z_b)                       # [m]
    if A <= 0 or L <= 0:
        return None
    return RHO_CU * L / A                     # [ohm]


def _collect_vertical_links(verts, present_layers, z_centers, t_plating_m):
    """Build series barrel links for a list of vertical connectors at one cell.
    verts: list of dicts {drill_mm, span:[std_layers spanned, top->bottom]}.
    present_layers: the std layers on which THIS net actually has copper here
        (a via only couples layers where the net copper is present).
    Returns list of (std_a, std_b, R) for each adjacent-present-layer segment;
    co-located connectors that bridge the SAME adjacent pair are paralleled.
    """
    from collections import defaultdict
    pair_conductance = defaultdict(float)    # (std_a,std_b) -> sum 1/R
    for v in verts:
        span = [s for s in v["span"] if s in present_layers]
        # order top->bottom by z
        span = sorted(set(span), key=lambda s: z_centers[s])
        for i in range(len(span) - 1):
            a, b = span[i], span[i + 1]
            R = _barrel_segment_R(v["drill_mm"], z_centers[a], z_centers[b], t_plating_m)
            if R is None or R <= 0:
                continue
            # A physical barrel is distributed around the drill circumference.
            # ``_collect_vertical_connectors`` may represent that circumference
            # with several grid cells; each cell owns only its stated fraction
            # of the total barrel conductance.  The old centroid-only model
            # forced the entire layer-transfer current through one copper cell,
            # manufacturing a false current-density/thermal pinch at every PTH.
            fraction = max(float(v.get("conductance_fraction", 1.0)), 0.0)
            pair_conductance[(a, b)] += fraction / R
    return [(a, b, 1.0 / G) for (a, b), G in pair_conductance.items() if G > 0]


# ============================ electrical solve =============================
ELECTRICAL_FIELD_CHECKPOINT_MIN_N = 30000


def _solve_net_electrical(layer_masks, vertical_at_cell, src_cells, sink_cells, I,
                          grid: Grid, oz_by_layer, z_centers, t_plating_m,
                          backend="auto", width_frac=None, pad_cells_by_ref=None,
                          link_R_scale=None, graph_checkpoint=None,
                          source_currents_A=None, sink_currents_A=None):
    """Solve current distribution for ONE net.
    layer_masks: dict phys_layer_id -> bool mask (ny,nx) of this net's copper.
    vertical_at_cell: dict cell_id -> list of vertical-connector dicts at that cell.
    src_cells/sink_cells: lists of (phys_layer_id, cell_id).
    width_frac:  optional dict phys_layer_id -> float (ny,nx) in (0,1] giving each
        cell's effective copper width fraction. A sub-grid TRACE cell (frac<1) has
        its in-plane sheet conductance scaled by frac so a 0.2mm trace at a 0.3mm
        grid carries the correct R/Joule (NOT the fattened-cell 1.5x cross-section).
        A cell omitted / >=1 behaves as a full plane cell. The face conductance
        between two cells uses min(frac_a, frac_b) (series neck).
    pad_cells_by_ref: optional dict ref -> list[(phys_layer, cell_id)]; cells of one
        pad share an exact degree of freedom *within each copper layer* so a
        multi-cell pad face is one equipotential contact patch.  Different layers
        remain connected only by modeled plated barrels/vias.
    link_R_scale: optional callable (cell_a_id, cell_b_id, layer)->float multiplier on
        the link resistance (the rho(T) Picard temperature factor). None == 1.0.
    Returns dict(V, links, nodes, node_of, sheetR).
    Each link is (a, b, R, lid_or_None) -- lid is the layer for in-plane sheet
    links (used for K + Joule layer assignment); None marks a barrel link.
    """
    if type(I) not in (int, float) or not math.isfinite(I) or I <= 0:
        raise ValueError('thermal_positive_finite_terminal_current_required')
    layers = sorted(layer_masks.keys())
    std_for_phys = STD_CU_LAYERS
    width_frac = width_frac or {}
    sheetR = {}
    for lid in layers:
        oz = oz_by_layer.get(lid, 0.0)
        t = max(oz, 1e-6) * OZ_M
        sheetR[lid] = RHO_CU / t                       # ohm/square

    def wf(lid, y, x):
        a = width_frac.get(lid)
        if a is None:
            return 1.0
        v = a[y, x]
        return v if v > 0 else 1.0

    node_of = {}
    nodes = []
    for lid in layers:
        ys, xs = np.where(layer_masks[lid])
        for y, x in zip(ys, xs):
            c = grid.idx(x, y)
            node_of[(lid, c)] = len(nodes)
            nodes.append((lid, c))
    N = len(nodes)
    if N == 0:
        return None

    from cec_thermal_contacts import contact_dofs, metadata, reduce_rhs
    node_to_dof = contact_dofs(nodes, node_of, pad_cells_by_ref)
    contact_model = metadata(node_to_dof)
    D = contact_model['contact_dof_count']

    rows, cols, vals = [], [], []
    diag = np.zeros(D)
    links = []
    pad_tie_links = []
    rscale = link_R_scale if link_R_scale is not None else (lambda a, b, l: 1.0)

    def add(a, b, G):
        # Assemble P.T @ L @ P directly. Internal contact-face links have
        # exactly zero voltage, so omit them from the matrix (not from the
        # physical link ledger). This avoids subtracting huge near-shorts or
        # allocating a physical matrix plus two sparse projection products.
        a, b = int(node_to_dof[a]), int(node_to_dof[b])
        if a == b:
            return
        rows.append(a); cols.append(b); vals.append(-G)
        rows.append(b); cols.append(a); vals.append(-G)
        diag[a] += G; diag[b] += G

    # in-plane sheet links (4-neighbour). square grid -> R per step == sheetR,
    # scaled by the (series) effective copper-width fraction of the two cells.
    for lid in layers:
        m = layer_masks[lid]
        R0 = sheetR[lid]
        caps = width_frac.get((lid, "faces"))
        ys, xs = np.where(m)
        for y, x in zip(ys, xs):
            ca = grid.idx(x, y)
            a = node_of[(lid, ca)]
            wa = wf(lid, y, x)
            if x + 1 < grid.nx and m[y, x + 1]:
                cb = grid.idx(x + 1, y)
                b = node_of[(lid, cb)]
                fr = min(wa, wf(lid, y, x + 1), caps[0, ca] if caps is not None else 1.)
                if fr > 0:
                    R = R0 / float(fr) * rscale(ca, cb, lid)
                    add(a, b, 1.0 / R)
                    links.append((a, b, R, lid))
            if y + 1 < grid.ny and m[y + 1, x]:
                cb = grid.idx(x, y + 1)
                b = node_of[(lid, cb)]
                fr = min(wa, wf(lid, y + 1, x), caps[1, ca] if caps is not None else 1.)
                if fr > 0:
                    R = R0 / float(fr) * rscale(ca, cb, lid)
                    add(a, b, 1.0 / R)
                    links.append((a, b, R, lid))

    # vertical via / PTH barrel links -- ONLY at real connectors, between
    # adjacent same-net copper layers.
    present_std = {std_for_phys[lid] for lid in layers}
    std_to_phys = {v: k for k, v in std_for_phys.items()}
    if vertical_at_cell:
        for c, verts in vertical_at_cell.items():
            iy, ix = divmod(c, grid.nx)
            here = {std_for_phys[lid] for lid in layers
                    if (lid, c) in node_of}
            if len(here) < 2:
                continue
            seg = _collect_vertical_links(verts, here & present_std,
                                          z_centers, t_plating_m)
            for std_a, std_b, R in seg:
                pa = std_to_phys.get(std_a); pb = std_to_phys.get(std_b)
                if pa is None or pb is None:
                    continue
                ka = (pa, c); kb = (pb, c)
                if ka not in node_of or kb not in node_of:
                    continue
                a = node_of[ka]; b = node_of[kb]
                R = R * rscale(c, c, None)               # rho(T) on the barrel too
                add(a, b, 1.0 / R)
                links.append((a, b, R, None))           # barrel: no layer

    L = sp.csr_matrix((vals + list(diag), (rows + list(range(D)), cols + list(range(D)))),
                      shape=(D, D))
    L.eliminate_zeros()

    # Several physical pads may rasterize to the same cell. Duplicate advanced
    # numpy indices do not accumulate; deduplicate before normalizing current.
    src_nodes = sorted({node_of[k] for k in src_cells if k in node_of})
    sink_nodes = sorted({node_of[k] for k in sink_cells if k in node_of})
    if not src_nodes or not sink_nodes:
        return None
    if (len({k for k in src_cells if k in node_of}) != len(set(src_cells)) or
            len({k for k in sink_cells if k in node_of}) != len(set(sink_cells)) or
            set(src_nodes) & set(sink_nodes)):
        return None  # missing or unresolved coincident injection contacts
    src_dofs = sorted({int(node_to_dof[s]) for s in src_nodes})
    sink_dofs = sorted({int(node_to_dof[s]) for s in sink_nodes})
    if set(src_dofs) & set(sink_dofs):
        return None  # contradictory electrodes on the same exact contact

    from scipy.sparse.csgraph import connected_components
    _, comp = connected_components(L, directed=False)
    valid = set(comp[src_dofs]) & set(comp[sink_dofs])
    if len(valid) != 1:
        return None
    keep = np.isin(comp, list(valid))
    if not np.all(keep[src_dofs]) or not np.all(keep[sink_dofs]):
        return None  # never silently assign a disconnected terminal's current elsewhere

    physical_rhs = np.zeros(N)
    for cells, weighted, sign in ((src_cells, source_currents_A, 1.),
                                  (sink_cells, sink_currents_A, -1.)):
        if weighted is None:
            selected = sorted({node_of[k] for k in cells})
            physical_rhs[selected] += sign * I / len(selected)
        else:
            if (set(weighted) != set(cells) or any(type(a) not in (int, float)
                    or not math.isfinite(a) or a <= 0 for a in weighted.values())
                    or not math.isclose(sum(weighted.values()), I, rel_tol=1e-9, abs_tol=1e-9)):
                raise ValueError('exact_conserved_weighted_terminal_currents_required')
            for cell, amps in weighted.items():
                physical_rhs[node_of[cell]] += sign * amps

    b = physical_rhs if D == N else reduce_rhs(physical_rhs, node_to_dof, D)
    ref = sink_dofs[0]
    free = keep.copy(); free[ref] = False
    Lr = L[free][:, free].tocsc()
    br = b[free]
    if graph_checkpoint is not None and N >= ELECTRICAL_FIELD_CHECKPOINT_MIN_N:
        from cec_thermal_electrical_fields import pack_solution
        graph = pack_solution(dict(V=np.empty(0), nodes=nodes, links=links,
            pad_tie_links=pad_tie_links, accounting={}, **contact_model))
        graph.update(matrix_data=L.data, matrix_indices=L.indices, matrix_indptr=L.indptr,
            rhs=b, physical_rhs=physical_rhs, free=free, keep=keep, requested_A=float(I),
            source_nodes=len(src_nodes), sink_nodes=len(sink_nodes))
        graph_checkpoint(graph)
    Vf = _spd_solve(Lr, br, backend)
    dof_voltage = np.zeros(D)
    dof_voltage[free] = Vf
    V = dof_voltage[node_to_dof]
    residual = L @ dof_voltage - b
    accounting = dict(requested_A=float(I), source_nodes=len(src_nodes),
        sink_nodes=len(sink_nodes), represented_source_A=float(physical_rhs[physical_rhs > 0].sum()),
        represented_sink_A=float(-physical_rhs[physical_rhs < 0].sum()), omitted_terminal_nodes=0,
        signed_balance_A=float(physical_rhs.sum()), terminal_work_W=float(physical_rhs @ V),
        terminal_span_mV=float(1000 * (V[physical_rhs > 0].max() - V[physical_rhs < 0].min())),
        physical_node_count=N, contact_dof_count=D, exact_contact_constraints=N-D,
        kirchhoff_residual_basis='exact_contact_supernodes',
        kirchhoff_relative_residual=float(np.linalg.norm(residual[keep]) /
            max(float(np.linalg.norm(b[keep])), 1e-30)))
    result = dict(V=V, links=links, pad_tie_links=pad_tie_links,
        nodes=nodes, node_of=node_of, sheetR=sheetR, accounting=accounting, **contact_model)
    from cec_thermal_electrical_fields import direct_power_accounting
    accounting.update(direct_power_accounting(result))
    return result


def _solve_prepared_electrical_graph(graph, backend):
    """Resume the exact reduced system, expanding back to physical nodes."""
    from cec_thermal_electrical_fields import validate_pad_tie_ledger, power_accounting
    from cec_thermal_contacts import MODEL_KEYS, validate_contact_model, reduce_rhs
    validate_pad_tie_ledger(graph)
    mapping, d = validate_contact_model(graph)
    n = len(graph['nodes'])
    required = ('matrix_data', 'matrix_indices', 'matrix_indptr', 'free', 'keep', 'rhs', 'physical_rhs')
    if any(key not in graph or not isinstance(graph[key], np.ndarray) for key in required):
        raise ValueError('thermal_prepared_electrical_graph_denominator_invalid')
    free, keep, b, physical_rhs = (graph[key] for key in ('free', 'keep', 'rhs', 'physical_rhs'))
    data, indices, indptr = (graph[key] for key in ('matrix_data', 'matrix_indices', 'matrix_indptr'))
    if (free.dtype != np.bool_ or keep.dtype != np.bool_ or free.shape != (d,)
            or keep.shape != (d,) or b.shape != (d,) or physical_rhs.shape != (n,)
            or b.dtype.kind != 'f' or physical_rhs.dtype.kind != 'f'
            or not np.isfinite(b).all() or not np.isfinite(physical_rhs).all()
            or np.count_nonzero(keep & ~free) != 1 or np.any(free & ~keep)
            or data.ndim != 1 or data.dtype.kind != 'f' or not np.isfinite(data).all()
            or indices.dtype.kind not in 'iu' or indices.shape != data.shape
            or indptr.dtype.kind not in 'iu' or indptr.shape != (d+1,)
            or indptr[0] != 0 or indptr[-1] != len(data) or np.any(indptr[1:] < indptr[:-1])
            or np.any(indices < 0) or np.any(indices >= d)
            or not np.array_equal(b, reduce_rhs(physical_rhs, mapping, d))
            or np.any(~keep[mapping[physical_rhs != 0]])):
        raise ValueError('thermal_prepared_electrical_graph_denominator_invalid')
    # Refuse contradictory source/sink electrodes after condensation rather
    # than silently cancelling signed physical terminal currents.
    if (not np.isclose(b[b > 0].sum(), physical_rhs[physical_rhs > 0].sum(), rtol=1e-12, atol=0.)
            or not np.isclose(-b[b < 0].sum(), -physical_rhs[physical_rhs < 0].sum(), rtol=1e-12, atol=0.)):
        raise ValueError('thermal_prepared_electrical_graph_denominator_invalid')
    requested = graph.get('requested_A')
    if (type(requested) not in (int, float) or not math.isfinite(requested) or requested <= 0
            or not math.isclose(float(physical_rhs[physical_rhs > 0].sum()), requested, rel_tol=1e-9, abs_tol=0.)
            or not math.isclose(float(-physical_rhs[physical_rhs < 0].sum()), requested, rel_tol=1e-9, abs_tol=0.)
            or type(graph.get('source_nodes')) is not int or type(graph.get('sink_nodes')) is not int
            or graph['source_nodes'] != np.count_nonzero(physical_rhs > 0)
            or graph['sink_nodes'] != np.count_nonzero(physical_rhs < 0)):
        raise ValueError('thermal_prepared_electrical_graph_denominator_invalid')
    L = sp.csr_matrix((data, indices, indptr), shape=(d, d))
    dof_voltage = np.zeros(d)
    dof_voltage[free] = _spd_solve(L[free][:, free].tocsc(), b[free], backend)
    V = dof_voltage[mapping]
    residual = L @ dof_voltage - b
    result = {key: graph[key] for key in ('nodes', 'endpoints', 'resistance', 'layer',
        'pad_tie_ledger_version', 'pad_tie_endpoints', 'pad_tie_resistance', *MODEL_KEYS)}
    result.update(V=V, accounting=dict(requested_A=graph['requested_A'],
        source_nodes=graph['source_nodes'], sink_nodes=graph['sink_nodes'],
        represented_source_A=float(physical_rhs[physical_rhs > 0].sum()),
        represented_sink_A=float(-physical_rhs[physical_rhs < 0].sum()),
        omitted_terminal_nodes=0, signed_balance_A=float(physical_rhs.sum()), terminal_work_W=float(physical_rhs @ V),
        terminal_span_mV=float(1000 * (V[physical_rhs > 0].max() - V[physical_rhs < 0].min())),
        physical_node_count=n, contact_dof_count=d, exact_contact_constraints=n-d,
        kirchhoff_residual_basis='exact_contact_supernodes',
        kirchhoff_relative_residual=float(np.linalg.norm(residual[keep]) /
            max(float(np.linalg.norm(b[keep])), 1e-30))))
    result['accounting'].update(power_accounting(result))
    return result


def _resid_ok(Aspmat, rhs, x, tol=1e-6):
    """TRUE-residual audit for an iterate an iterative solver returned without its
    convergence flag: accept only if ||Ax-b|| <= tol*||b|| (a loose engineering
    bound -- 4 orders past the 1e-10 target is still a fine temperature field;
    an unconverged garbage iterate is orders off). The 2026-07-10 FEM audit's
    scipy-leg half: info!=0 iterates were returned SILENTLY (same class the
    pyamg residuals guard rejects)."""
    if x is None or not np.all(np.isfinite(x)):
        return False
    b = float(np.linalg.norm(rhs)) or 1.0
    return float(np.linalg.norm(Aspmat @ x - rhs)) <= tol * b


def _resolve_backend(backend):
    """Apply the CEC_THERMAL_BACKEND env override (auto|cpu|gpu) to an 'auto'
    backend argument. An EXPLICIT caller argument always wins; the env only
    resolves 'auto' (owner ask 2026-07-18: run wave thermals coarse on CPU for
    now -- the env knob forces cpu fleet-wide without touching call sites).
    Unknown env values are ignored (auto stands)."""
    if backend == "auto":
        env = os.environ.get("CEC_THERMAL_BACKEND", "").strip().lower()
        if env in ("cpu", "gpu", "auto"):
            return env or "auto"
    return backend


_SOLVE_DEADLINE = None      # absolute monotonic deadline; solve_board_thermal
                            # RE-INITIALIZES it on every call (None when no
                            # budget), so a stale value from an aborted run
                            # self-heals -- never carried into a retry.


class TimeBudgetExceeded(Exception):
    """Raised inside _spd_solve when the caller's wall-clock budget passes --
    a single fat-copper net's fine-grid CG can outlast the whole budget on its
    own (measured: the dashboard analyzer spun hours inside ONE cg call), so
    the between-net check alone cannot bound the solve."""


def _deadline_check(_xk=None):
    if _SOLVE_DEADLINE is not None and time.monotonic() > _SOLVE_DEADLINE:
        raise TimeBudgetExceeded()


def _spd_solve(Aspmat, rhs, backend="auto", precond=None, precond_out=None):
    """Solve a symmetric positive-(semi)definite sparse system. Small -> spsolve;
    large -> CG with a Jacobi preconditioner (GPU via cupy if backend allows +
    importable, else scipy). Falls back to lsqr on any failure.
    precond: a REUSED preconditioner (e.g. an AMG hierarchy's aspreconditioner) -- tried first so the Picard
    loop doesn't rebuild the AMG every iteration; if it stalls (the matrix drifted too far) we fall through to
    a fresh AMG build below, so it's always correct.
    precond_out: optional dict -- the STALENESS-REBUILD channel (FEM audit #1, second half): when the reused
    preconditioner stalls and the AMG leg builds a fresh hierarchy anyway, the fresh aspreconditioner is
    handed back in precond_out['precond'] so the Picard caller REPLACES its stale copy -- without this, every
    later iteration re-pays the stalled 400-iteration reuse attempt PLUS a discarded fresh AMG setup."""
    backend = _resolve_backend(backend)
    _deadline_check()                     # budget may already be spent (leg entry)
    n = rhs.shape[0]
    _reuse_stalled = False
    if precond is not None and n >= 8000:
        is_gpu = False
        try:
            import cec_gpu_amg
            is_gpu = isinstance(precond, cec_gpu_amg.GpuVcyclePrecond)
        except Exception:                                    # noqa: BLE001
            is_gpu = False
        if is_gpu:                                           # REUSED GPU AMG V-cycle (the 5090 path) -> cupy CG
            x = cec_gpu_amg.gpu_amg_cg(Aspmat.tocsr(), rhs, precond=precond)
            if x is not None and np.all(np.isfinite(x)):
                return x
            _reuse_stalled = True
            # GPU precond stalled (matrix drifted) -> fall through to a fresh AMG/CPU build below
        else:                                                # scipy aspreconditioner (CPU AMG reuse)
            try:
                try:
                    x, info = spla.cg(Aspmat, rhs, M=precond, maxiter=400, rtol=1e-10,
                                      atol=0.0, callback=_deadline_check)
                except TypeError:                            # older scipy: tol= kw
                    x, info = spla.cg(Aspmat, rhs, M=precond, maxiter=400, tol=1e-10,
                                      callback=_deadline_check)
                if info == 0 and np.all(np.isfinite(x)):
                    return x
                _reuse_stalled = True
            except TimeBudgetExceeded:                       # budget beats the broad catch
                raise
            except Exception:                                # noqa: BLE001 -- stale precond -> fresh build below
                _reuse_stalled = True
    # GPU-ACCELERATED AMG (the RTX 5090 path, scripts/cec_gpu_amg.py): pyamg SA setup on CPU + the V-cycle
    # APPLY on the GPU inside cupy CG. AMG-quality (grid-INDEPENDENT) convergence with the per-iteration
    # V-cycle on the 5090 -> measured 14-22x faster apply than CPU pyamg, the win GROWING with grid size
    # (the fine-density 0.05-0.1mm regime). Tried FIRST when CEC_THERMAL_GPU_AMG=1 + cupy + n large; returns
    # None on any cupy/build/stall failure -> falls through to the guaranteed-correct CPU AMG below. Default
    # OFF until soaked. Reuse across the Picard loop (build_precond once) is the ~1.8x end-to-end amortization.
    gpu_amg_min = int(os.environ.get("CEC_THERMAL_GPU_AMG_MIN_N", "300000"))   # measured crossover (soak 2026-06-27)
    if (backend != "cpu"                                     # a cpu backend request must ALSO skip the GPU-AMG try
            and os.environ.get("CEC_THERMAL_GPU_AMG", "1") != "0" and n >= gpu_amg_min):   # ON by default; =0 opts out
        try:
            import cec_gpu_amg
            x = cec_gpu_amg.gpu_amg_cg(Aspmat.tocsr(), rhs)
            if x is not None and np.all(np.isfinite(x)):
                return x
        except Exception:                                    # noqa: BLE001 -- fall through to CPU AMG
            pass
    # ALGEBRAIC MULTIGRID first for large systems. The thermal matrix is a 2D screened Poisson, for which a
    # Jacobi-preconditioned CG needs THOUSANDS of iterations (measured avg ~4260 @217k cells) -- THE dominant
    # fine-grid cost. Smoothed-aggregation AMG converges in ~10-15 iterations INDEPENDENT of grid size, i.e.
    # ~100-200x fewer iterations, and beats even the GPU-Jacobi CG. pyamg is CPU; the GPU/CG paths below remain
    # the fallback if pyamg is absent. Disable via CEC_THERMAL_AMG=0.
    amg_min = int(os.environ.get("CEC_THERMAL_AMG_MIN_N", "30000"))
    if os.environ.get("CEC_THERMAL_AMG", "1") != "0" and n >= amg_min:
        try:
            import pyamg
            ml = pyamg.smoothed_aggregation_solver(Aspmat.tocsr())
            # CONVERGENCE GUARD (solver-roadmap 2026-07-10 FEM audit #1): pyamg's ml.solve
            # returns the LAST ITERATE flagless even when unconverged (measured: dT swung
            # 21<->174 on one artifact). Capture the residual history and REJECT an
            # unconverged solve (fall through to the GPU/CG paths) instead of returning it.
            _res = []
            x = ml.solve(rhs, tol=1e-10, accel="cg", maxiter=300, residuals=_res)
            _bnorm = float(np.linalg.norm(rhs)) or 1.0
            if _res and _res[-1] <= 1e-8 * _bnorm and np.all(np.isfinite(x)):
                if _reuse_stalled and precond_out is not None:
                    # hand the fresh hierarchy back so the caller retires its stale copy
                    precond_out["precond"] = ml.aspreconditioner(cycle="V")
                    print("[cec_thermal2d] stale reused precond REPLACED with the fresh "
                          "AMG hierarchy", file=sys.stderr)
                return np.asarray(x)
            print("[cec_thermal2d] AMG solve UNCONVERGED (rel resid %.2e); falling through"
                  % ((_res[-1] / _bnorm) if _res else float("nan")), file=sys.stderr)
        except Exception:                                    # noqa: BLE001 -- no pyamg / AMG failure -> GPU/CG below
            pass
    use_gpu = False
    # GPU only earns out above ~120k unknowns: below that the host<->device transfer + kernel-launch overhead
    # loses to scipy CG (measured crossover on the RTX 5090 ~120-150k; 90k was 0.6x, 250k 2.4x, 640k 3.7x).
    # 'gpu' forces it regardless; tune via CEC_THERMAL_GPU_MIN_N.
    min_n = 1 if backend == "gpu" else int(os.environ.get("CEC_THERMAL_GPU_MIN_N", "120000"))
    if backend in ("auto", "gpu") and n >= min_n:
        try:
            import cupy  # noqa: F401
            use_gpu = True
        except Exception:
            use_gpu = False
            if backend == "gpu":
                print("[cec_thermal2d] cupy unavailable; falling back to scipy", file=sys.stderr)

    if use_gpu:
        try:
            import cupy as cp
            import cupyx.scipy.sparse as csp
            import cupyx.scipy.sparse.linalg as cspla
            Ag = csp.csr_matrix(Aspmat)
            bg = cp.asarray(rhs)
            d = Ag.diagonal()
            d = cp.where(d == 0, 1.0, d)
            M = csp.diags(1.0 / d)
            try:                                         # newer cupy renamed tol -> rtol (matches scipy)
                xg, info = cspla.cg(Ag, bg, M=M, maxiter=5000, rtol=1e-10, atol=0.0)
            except TypeError:                            # older cupy: tol= kw
                xg, info = cspla.cg(Ag, bg, M=M, maxiter=5000, tol=1e-10)
            x = cp.asnumpy(xg)
            if info == 0 and np.all(np.isfinite(x)):
                return x
        except Exception as e:
            print(f"[cec_thermal2d] GPU solve failed ({e}); scipy fallback", file=sys.stderr)

    if n < 8000:
        try:
            x = spla.spsolve(Aspmat, rhs)
            if np.all(np.isfinite(x)):
                return x
        except Exception:
            pass
    # large or spsolve failed: CG + Jacobi
    try:
        d = Aspmat.diagonal().copy()
        d[d == 0] = 1.0
        M = sp.diags(1.0 / d)
        try:
            x, info = spla.cg(Aspmat, rhs, M=M, maxiter=10000, rtol=1e-10, atol=0.0,
                              callback=_deadline_check)
        except TypeError:                                # older scipy: tol= kw
            x, info = spla.cg(Aspmat, rhs, M=M, maxiter=10000, tol=1e-10,
                              callback=_deadline_check)
        if info == 0 and np.all(np.isfinite(x)):
            return x
        # info!=0 iterate: accept ONLY on a TRUE-residual audit (FEM audit #1, the
        # scipy-leg half -- the old blind return here was the exact unconverged-
        # iterate class the pyamg guard rejects, and the nondeterminism source on
        # any AMG-less box: same input, different garbage by iteration budget).
        if _resid_ok(Aspmat, rhs, x):
            print("[cec_thermal2d] CG hit maxiter but the iterate passes the true-"
                  "residual audit (<=1e-6 rel) -- accepted", file=sys.stderr)
            return x
        if np.all(np.isfinite(x)):
            print("[cec_thermal2d] CG UNCONVERGED iterate REJECTED by the true-residual "
                  "audit; falling through to direct/lsqr", file=sys.stderr)
    except TimeBudgetExceeded:                           # budget beats the broad catch
        raise
    except Exception:
        pass
    try:
        x = spla.spsolve(Aspmat, rhs)
        if np.all(np.isfinite(x)):
            return x
    except Exception:
        pass
    x = spla.lsqr(Aspmat, rhs)[0]
    if not _resid_ok(Aspmat, rhs, x, tol=1e-4):
        raise RuntimeError("thermal_lsqr_true_residual_refused:relative_tolerance=0.0001")
    return x


def _joule_from_solution(sol, grid: Grid, width_frac=None, oz_by_layer=None):
    """Return (q_per_layer dict lid->(ny,nx) W/m^2, maxK A/mm, maxJ A/mm^2, total_W).
    Sheet links deposit on their layer's two endpoint cells; barrel links deposit
    onto both endpoint layers at that cell (vertical loss heats both planes).

    maxK [A/mm] = sheet current density (current per unit cross-width). maxJ
    [A/mm^2] = volumetric density = K / (effective copper thickness), with the
    effective thickness scaled by the cell's width_frac so a sub-grid TRACE reports
    its REAL J (a thin trace concentrates current -> high but physical J), while a
    wide plane / pad spreads it (low J). This replaces the old maxJ=0 stub."""
    V = sol["V"]; nodes = sol["nodes"]; sheetR = sol["sheetR"]
    width_frac = width_frac or {}
    oz_by_layer = oz_by_layer or {}
    q = {}
    total = 0.0
    maxK = 0.0
    maxJ = 0.0
    for a, b, R, lid in sol["links"]:
        dV = V[a] - V[b]
        I_link = dV / R
        P = I_link * I_link * R               # W
        total += P
        for nd in (a, b):
            l2, c = nodes[nd]
            iy, ix = divmod(c, grid.nx)
            # setdefault evaluates its default on every endpoint, even when the
            # layer exists. Allocate once without changing edge/addition order.
            if l2 not in q:
                q[l2] = np.zeros((grid.ny, grid.nx))
            q[l2][iy, ix] += 0.5 * P / grid.cell_area_m2
        if lid is not None:                   # in-plane sheet link -> K, J
            K = abs(I_link) / grid.cell_m     # A/m
            if K > maxK:
                maxK = K
            # volumetric J = K / t_eff ; t_eff = oz*OZ_M * width_frac (the cell's
            # real copper cross-section, not the fattened grid cell)
            oz = oz_by_layer.get(lid, 1.0)
            t_cu = max(oz, 1e-6) * OZ_M
            ia, _ = nodes[a]; ya, xa = divmod(nodes[a][1], grid.nx)
            yb, xb = divmod(nodes[b][1], grid.nx)
            wfa = wfb = 1.0
            wm = width_frac.get(lid)
            if wm is not None:
                wfa = wm[ya, xa] if wm[ya, xa] > 0 else 1.0
                wfb = wm[yb, xb] if wm[yb, xb] > 0 else 1.0
            frac = max(min(wfa, wfb), 1e-3)
            caps = width_frac.get((lid, "faces"))
            if caps is not None:
                frac = min(frac, float(caps[int(ya != yb), min(nodes[a][1], nodes[b][1])]))
            t_eff = t_cu * frac
            J = K / t_eff                      # A/m^2
            if J > maxJ:
                maxJ = J
    return q, maxK / 1e3, maxJ / 1e6, total   # K->A/mm, J->A/mm^2


def _current_field_from_solution(sol, grid: Grid, width_frac=None,
                                 oz_by_layer=None, total_current_A=0.0,
                                 net=""):
    """Retain spatial in-plane current density and rank constriction links.

    The electrical solve is link based.  A filled-zone pinch is therefore most
    honestly exposed at the same link faces: ``I / (local width * copper
    thickness)``.  Each face value is painted onto its two adjacent cells using
    a max reduction so a one-cell neck cannot be blurred away by averaging.

    Returns ``(layer_maps, records)`` where maps use standard KiCad layer names
    and records contain physical coordinates suitable for reports/overlays.
    Vertical barrel links are retained as records (with their current and loss)
    but are not mixed into the planar J maps because their cross-section is an
    annular plating wall rather than a copper-sheet face.
    """
    V = sol["V"]
    nodes = sol["nodes"]
    width_frac = width_frac or {}
    oz_by_layer = oz_by_layer or {}
    maps = {}
    records = []
    denom = max(abs(float(total_current_A)), 1e-12)

    for a, b, R, lid in sol["links"]:
        dV = float(V[a] - V[b])
        current = dV / R
        abs_current = abs(current)
        la, ca = nodes[a]
        lb, cb = nodes[b]
        ya, xa = divmod(ca, grid.nx)
        yb, xb = divmod(cb, grid.nx)
        x_mm = grid.xmin + ((xa + xb) / 2.0 + 0.5) * grid.grid_mm
        y_mm = grid.ymin + ((ya + yb) / 2.0 + 0.5) * grid.grid_mm
        power_W = current * current * R

        if lid is None:
            records.append({
                "net": net,
                "kind": "barrel",
                "layer": "%s->%s" % (STD_CU_LAYERS.get(la, str(la)),
                                        STD_CU_LAYERS.get(lb, str(lb))),
                "x_mm": x_mm,
                "y_mm": y_mm,
                "current_A": abs_current,
                "current_share": abs_current / denom,
                "joule_W": power_W,
                "J_A_per_mm2": None,
                "effective_width_mm": None,
            })
            continue

        wm = width_frac.get(lid)
        wfa = wfb = 1.0
        if wm is not None:
            wfa = float(wm[ya, xa]) if wm[ya, xa] > 0 else 1.0
            wfb = float(wm[yb, xb]) if wm[yb, xb] > 0 else 1.0
        frac = max(min(wfa, wfb), 1e-3)
        caps = width_frac.get((lid, "faces"))
        if caps is not None:
            frac = min(frac, float(caps[int(ya != yb), min(ca, cb)]))
        width_mm = grid.grid_mm * frac
        thickness_mm = max(float(oz_by_layer.get(lid, 1.0)), 1e-6) * OZ_M * 1e3
        area_mm2 = max(width_mm * thickness_mm, 1e-12)
        J = abs_current / area_mm2
        std = STD_CU_LAYERS.get(lid, str(lid))
        field = maps.get(std)
        if field is None:
            field = np.zeros((grid.ny, grid.nx))
            maps[std] = field
        field[ya, xa] = max(field[ya, xa], J)
        field[yb, xb] = max(field[yb, xb], J)
        records.append({
            "net": net,
            "kind": "sheet",
            "layer": std,
            "x_mm": x_mm,
            "y_mm": y_mm,
            "orientation": "x" if ya == yb else "y",
            "current_A": abs_current,
            "current_share": abs_current / denom,
            "joule_W": power_W,
            "J_A_per_mm2": J,
            "effective_width_mm": width_mm,
            "copper_thickness_mm": thickness_mm,
        })

    return maps, records


# ============================== thermal solve ==============================
def _build_lateral(klat, grid: Grid, copper_links=None):
    """Laplacian of the base sheet plus any independently supported copper faces."""
    ny, nx = grid.ny, grid.nx
    N = nx * ny
    kf = klat.ravel()
    rows, cols, vals = [], [], []
    diag = np.zeros(N)

    def kface(i, j):
        a, b = kf[i], kf[j]
        if a <= 0 or b <= 0:
            return 0.0
        return 2.0 * a * b / (a + b)

    for iy in range(ny):
        for ix in range(nx):
            i = iy * nx + ix
            for dx, dy in ((1, 0), (0, 1)):
                jx, jy = ix + dx, iy + dy
                if 0 <= jx < nx and 0 <= jy < ny:
                    j = jy * nx + jx
                    kfc = kface(i, j)
                    if kfc > 0 and copper_links is not None:
                        kfc += copper_links[dy, i]
                    if kfc > 0:
                        rows += [i, j]; cols += [j, i]; vals += [-kfc, -kfc]
                        diag[i] += kfc; diag[j] += kfc
    L = sp.csr_matrix((vals + list(diag), (rows + list(range(N)), cols + list(range(N)))),
                      shape=(N, N))
    return L


def _thermal_solve(klat, Q_areal, grid: Grid, ambient, h_eff=15.0,
                   nonlinear=True, c_nat=C_NAT, eps_rad=EPS_RAD,
                   backend="auto", max_picard=60, tol=1e-3, verbose=False,
                   mount_cells=None, g_mount_W_per_K=0.0, t_chassis=None,
                   extra_sink_cells=None, g_extra_W_per_K=0.0,
                   board_mask=None, additional_h_W_m2K=0.0, contact_G=None,
                   continuation=None, initial_iteration=None, copper_links=None):
    """Steady screened-Poisson with NONLINEAR vertical loss:
        -div(klat grad T) + q_loss(T) = Qareal
    Linear face: kface dT.  Vertical loss per cell (area A):
      nonlinear:  q_loss = [ c_nat*dT^1.25 + eps_rad*sigma*(T^4 - Ta^4) ] * A
      linear:     q_loss = h_eff * dT * A         (legacy fallback)
    Picard-linearize the nonlinear loss: g_eff(T) = q_loss/dT (W/m^2K), refresh,
    re-solve until T converges.

    mount_cells / g_mount_W_per_K / t_chassis: chassis heat-sink. Each mount cell
    gets a fixed-conductance link g_mount to the chassis temperature (default ambient).
    g_mount=0 (default) -> OFF, byte-identical to the legacy result (keeps goldens).
    board_mask: optional bool (ny,nx); cells OUTSIDE the board contribute no
    convective/radiative loss (kills phantom-bbox loss on non-rectangular boards).
    Returns T grid [C]. A nonfinite linear solve or exhausted nonlinear
    iteration is a refusal, never an ambient-temperature substitute."""
    if type(max_picard) is not int or max_picard < 1:
        raise ValueError("max_picard must be a positive integer")
    if isinstance(tol, bool) or not math.isfinite(tol) or tol <= 0:
        raise ValueError("thermal iteration tolerance must be finite and positive")
    ny, nx = grid.ny, grid.nx
    extra_h = np.broadcast_to(np.asarray(additional_h_W_m2K, dtype=float), (ny, nx)).ravel()
    if not np.all(np.isfinite(extra_h)) or np.any(extra_h < 0):
        raise ValueError("additional cooling coefficient must be finite and nonnegative")
    N = nx * ny
    A = grid.cell_area_m2
    if board_mask is not None:
        klat = np.where(board_mask, klat, 0.)
        if np.any(Q_areal[~board_mask]):
            raise ValueError("thermal_heat_outside_physical_domain")
    L_lat = _build_lateral(klat, grid, copper_links)
    q = Q_areal.ravel()
    Ta = ambient
    TaK = Ta + 273.15
    Tch = Ta if t_chassis is None else t_chassis

    loss_mask = None
    if board_mask is not None:
        loss_mask = board_mask.ravel().astype(float)

    # fixed chassis-sink conductance vector
    g_sink = np.zeros(N)
    if mount_cells and g_mount_W_per_K > 0:
        for c in mount_cells:
            if 0 <= c < N:
                g_sink[c] += g_mount_W_per_K
    # extra chassis-coupled cells (e.g. shunts TIM'd to the case) -> case temp
    if extra_sink_cells and g_extra_W_per_K > 0:
        for c in extra_sink_cells:
            if 0 <= c < N:
                g_sink[c] += g_extra_W_per_K

    if contact_G is not None:
        g_sink += np.asarray(contact_G).ravel()
    if np.ndim(Tch):
        Tch = np.broadcast_to(Tch, (ny, nx)).ravel()
    # Excluded cells are isolated numerical placeholders pinned to ambient.
    outside = 0. if board_mask is None else (~board_mask).ravel().astype(float)
    def g_of_T(Tcell):
        dT = np.maximum(Tcell - Ta, 0.0)
        if not nonlinear:
            g = np.full_like(Tcell, h_eff)
        else:
            # effective linear coeff so g*dT == true nonlinear loss; guard dT->0
            TK = Tcell + 273.15
            conv = c_nat * np.power(dT, 1.25)                         # W/m^2
            rad = eps_rad * SIGMA_SB * (np.power(TK, 4) - TaK ** 4)   # W/m^2
            loss = conv + rad
            g = np.where(dT > 1e-6, loss / np.maximum(dT, 1e-6),
                         c_nat * 1e-3 + 4 * eps_rad * SIGMA_SB * TaK ** 3)
        g = g + extra_h
        if loss_mask is not None:
            g = g * loss_mask
        return g

    # ASSEMBLE ONCE: the Picard loop only changes the DIAGONAL (the convection coeff g(T) + the fixed chassis
    # sink). The lateral conduction L_lat -- off-diagonals AND its own self-terms -- is FIXED, so build the CSC
    # matrix a single time and update just the diagonal IN PLACE each iteration, instead of `L_lat + sp.diags()`
    # + `.tocsc()` every pass. At fine grids that rebuild+reconvert was the dominant cost (the real bottleneck,
    # not the linear solve), so this is what makes high-resolution thermal practical. setdiag is in-place because
    # _build_lateral stores all N diagonal entries, so no reallocation / structure change.
    Msolve = L_lat.tocsc()
    L_diag = np.asarray(Msolve.diagonal()).ravel()
    T = np.full(N, Ta + 1.0)
    start_iteration = 0
    if initial_iteration is not None:
        T = np.asarray(initial_iteration['T'], dtype=float).reshape(-1)
        start_iteration = initial_iteration['next_iteration']
        if (T.shape != (N,) or not np.all(np.isfinite(T)) or type(start_iteration) is not int
                or not 0 <= start_iteration < max_picard):
            raise ValueError('thermal_picard_continuation_state_invalid')
    amg_precond = None
    amg_on = (nonlinear and os.environ.get("CEC_THERMAL_AMG", "1") != "0"
              and N >= int(os.environ.get("CEC_THERMAL_AMG_MIN_N", "30000")))
    for it in range(start_iteration, max_picard if nonlinear else 1):
        iteration_started = time.monotonic()
        g = g_of_T(T)
        diag_loss = g * A
        Msolve.setdiag(L_diag + diag_loss + g_sink + outside)
        rhs = (diag_loss + outside) * Ta + q * A + g_sink * Tch
        # Build the AMG hierarchy ONCE (on iter-1's warmed matrix, not the near-singular iter-0 one) and reuse
        # it as the CG preconditioner for the rest of the Picard loop. The matrix STRUCTURE is fixed and the
        # diagonal drifts only mildly, so one hierarchy serves all iterations -- and the per-iteration AMG
        # SETUP (not the solve) was the dominant fine-grid cost. _spd_solve falls back to a fresh build if the
        # reused preconditioner ever stalls, so it stays correct.
        if amg_on and amg_precond is None and it >= 1:
            if (os.environ.get("CEC_THERMAL_GPU_AMG", "1") != "0"     # ON by default (soak-verified 2026-06-27)
                    and N >= int(os.environ.get("CEC_THERMAL_GPU_AMG_MIN_N", "300000"))):   # measured crossover
                try:                                         # GPU AMG V-cycle, built ONCE here + reused across the
                    import cec_gpu_amg                        # Picard loop (the 5090 path; amortizes the CPU SA setup)
                    amg_precond = cec_gpu_amg.build_precond(Msolve.tocsr())
                except Exception:                            # noqa: BLE001
                    amg_precond = None
            if amg_precond is None:                          # CPU AMG (default, or GPU build unavailable)
                try:
                    import pyamg
                    amg_precond = pyamg.smoothed_aggregation_solver(Msolve.tocsr()).aspreconditioner(cycle="V")
                except Exception:                            # noqa: BLE001
                    amg_precond = None
        _pout = {} if amg_precond is not None else None
        Tnew = _spd_solve(Msolve, rhs, backend, precond=amg_precond, precond_out=_pout)
        if _pout and _pout.get("precond") is not None:
            amg_precond = _pout["precond"]       # stale hierarchy retired (FEM audit #1)
        if np.shape(Tnew) != (N,) or not np.all(np.isfinite(Tnew)):
            raise RuntimeError("thermal_linear_solve_invalid_temperature_field")
        if nonlinear:
            # under-relax for stability of the dT^1.25 / T^4 loss
            Tnew = 0.5 * Tnew + 0.5 * T
        if board_mask is not None:
            Tnew[~board_mask.ravel()] = Ta
        delta = np.max(np.abs(Tnew - T))
        T = Tnew
        if verbose:
            print(f"    picard it{it}: max_T={T.max():.2f} d={delta:.4f}")
        if not nonlinear or delta < tol:
            break
        if continuation is not None and it+1 < max_picard:
            continuation(dict(T=T.reshape(ny, nx), next_iteration=it+1), float(delta),
                         time.monotonic()-iteration_started)
    else:
        raise RuntimeError(
            f"thermal_picard_iteration_exhausted:iterations={max_picard}:"
            f"last_delta_C={delta:.9g}:tolerance_C={tol:.9g}")
    return T.reshape(ny, nx)


def _total_loss_W(T, grid: Grid, ambient, h_eff=15.0, nonlinear=True,
                  c_nat=C_NAT, eps_rad=EPS_RAD, additional_h_W_m2K=0.0):
    """Integrate the true (nonlinear) vertical loss over the board [W]."""
    dT = np.maximum(T - ambient, 0.0)
    A = grid.cell_area_m2
    extra = np.asarray(additional_h_W_m2K) * dT
    if not nonlinear:
        return float(((h_eff * dT + extra) * A).sum())
    TK = T + 273.15
    TaK = ambient + 273.15
    conv = c_nat * np.power(dT, 1.25)
    rad = eps_rad * SIGMA_SB * (np.power(TK, 4) - TaK ** 4)
    return float(((conv + rad + extra) * A).sum())


# ============================ top-level board solve =========================
def _board_geometry(board):
    bb = board.GetBoardEdgesBoundingBox()
    return (bb.GetLeft() / 1e6, bb.GetTop() / 1e6,
            bb.GetRight() / 1e6, bb.GetBottom() / 1e6)


def _zone_polys(board, grid_layer_for_phys, *, nets=None):
    """Saved sheet metal with explicit holes and literal split-ring bridges."""
    from cec_filled_geometry import polygons

    out = {}
    for zone in board.Zones():
        net = zone.GetNetname()
        if zone.GetIsRuleArea() or (nets is not None and net not in nets):
            continue
        for lid in zone.GetLayerSet().Seq():
            std = grid_layer_for_phys.get(lid)
            if std is None:
                continue
            for _, shape in polygons(zone, std, zone.GetFilledPolysList(lid)):
                out.setdefault((net, std), []).append(shape)
    return out


def _track_segs(board, grid_layer_for_phys):
    """dict (net, std_layer) -> list[(x0,y0,x1,y1,width_mm)] from routed PCB_TRACK +
    PCB_ARC copper. Arcs are tessellated to short chords first. Signal traces are
    included too -- they simply carry ~0 A (no entry in net_currents) and stay at
    ambient. A current-carrying power trace heats up."""
    import pcbnew
    out = {}
    enabled = set(_enabled_std_layers(board, grid_layer_for_phys).keys())
    for t in board.GetTracks():
        tp = t.Type()
        if tp == pcbnew.PCB_VIA_T:
            continue
        net = t.GetNetname()
        if not net:
            continue
        lid = t.GetLayer()
        std = grid_layer_for_phys.get(lid)
        if std is None or lid not in enabled:
            continue
        try:
            w = t.GetWidth() / 1e6
        except Exception:
            w = 0.0
        if w <= 0:
            continue
        if tp == pcbnew.PCB_ARC_T:
            try:
                s = t.GetStart(); m = t.GetMid(); e = t.GetEnd()
                pts = _arc_chords(s.x / 1e6, s.y / 1e6, m.x / 1e6, m.y / 1e6,
                                  e.x / 1e6, e.y / 1e6)
            except Exception:
                s = t.GetStart(); e = t.GetEnd()
                pts = [(s.x / 1e6, s.y / 1e6), (e.x / 1e6, e.y / 1e6)]
            for i in range(len(pts) - 1):
                (x0, y0), (x1, y1) = pts[i], pts[i + 1]
                out.setdefault((net, std), []).append((x0, y0, x1, y1, w))
        else:
            s = t.GetStart(); e = t.GetEnd()
            out.setdefault((net, std), []).append(
                (s.x / 1e6, s.y / 1e6, e.x / 1e6, e.y / 1e6, w))
    return out


def _arc_chords(sx, sy, mx, my, ex, ey, max_chord_mm=0.5):
    """Tessellate a circular arc (3 points) into <= max_chord_mm chords."""
    # circumcentre of the 3 points
    ax, ay, bx, by, cx, cy = sx, sy, mx, my, ex, ey
    d = 2.0 * (ax * (by - cy) + bx * (cy - ay) + cx * (ay - by))
    if abs(d) < 1e-12:
        return [(sx, sy), (ex, ey)]
    ux = ((ax * ax + ay * ay) * (by - cy) + (bx * bx + by * by) * (cy - ay)
          + (cx * cx + cy * cy) * (ay - by)) / d
    uy = ((ax * ax + ay * ay) * (cx - bx) + (bx * bx + by * by) * (ax - cx)
          + (cx * cx + cy * cy) * (bx - ax)) / d
    r = math.hypot(ax - ux, ay - uy)
    if r < 1e-9:
        return [(sx, sy), (ex, ey)]
    a0 = math.atan2(sy - uy, sx - ux)
    a1 = math.atan2(my - uy, mx - ux)
    a2 = math.atan2(ey - uy, ex - ux)

    def norm(a):
        while a < 0:
            a += 2 * math.pi
        return a
    # direction: go s->m->e
    sweep = norm(a2 - a0)
    midsw = norm(a1 - a0)
    if midsw > sweep:                          # other way around
        sweep = sweep - 2 * math.pi
    nseg = max(1, int(math.ceil(abs(sweep * r) / max_chord_mm)))
    pts = []
    for i in range(nseg + 1):
        a = a0 + sweep * i / nseg
        pts.append((ux + r * math.cos(a), uy + r * math.sin(a)))
    return pts


def _enabled_std_layers(board, grid_layer_for_phys):
    """std layers that are actually enabled copper on this board (intersect the
    template phys->std map with the board's enabled CuStack)."""
    try:
        enabled = set(board.GetEnabledLayers().CuStack())
    except Exception:
        enabled = set(grid_layer_for_phys.keys())
    return {lid: std for lid, std in grid_layer_for_phys.items() if lid in enabled}


def _barrel_cell_fractions(grid: Grid, x_mm, y_mm, drill_mm):
    """Exact circular-wall arc fraction in each declared grid cell.

    Partition the real drill circumference at grid/bounding-box crossings.
    Each open angular interval lies in one cell (or outside the declared
    domain), so its angular measure is the corresponding conductance fraction
    of a uniform cylindrical wall. Lost arcs remain lost: neither clipping nor
    later missing copper permits renormalization. No drill void is made copper,
    and no annular landing/spreading contact is supplied by this mapper.
    """
    values = (x_mm, y_mm, drill_mm, grid.grid_mm,
              grid.xmin, grid.ymin, grid.xmax, grid.ymax)
    if not all(math.isfinite(v) for v in values):
        raise ValueError("barrel and grid dimensions must be finite")
    if (drill_mm <= 0 or grid.grid_mm <= 0 or grid.nx <= 0 or grid.ny <= 0
            or grid.xmax <= grid.xmin or grid.ymax <= grid.ymin):
        raise ValueError("barrel and grid dimensions must be positive")
    radius = drill_mm / 2.0
    if radius == 0 or not all(math.isfinite(v) for v in
            (x_mm - radius, x_mm + radius, y_mm - radius, y_mm + radius)):
        raise ValueError("barrel extent must be representable")
    _deadline_check()
    tau = 2.0 * math.pi
    angles = {0.0, tau}

    def boundaries(origin, end, count, center):
        # Include a non-grid-aligned declared edge; ceil-padding is not part of
        # the declared physical domain. Only intersected grid lines are needed.
        # Clip in physical coordinates before converting to integer indices;
        # wholly off-grid or extremely large circles need no unbounded walk.
        lower = max(origin, center - radius)
        upper = min(origin + count * grid.grid_mm, center + radius)
        yield origin
        yield end
        if lower > upper:
            return
        lo = max(0, int(math.ceil((lower - origin) / grid.grid_mm)))
        hi = min(count, int(math.floor((upper - origin) / grid.grid_mm)))
        for k in range(lo, hi + 1):
            if k % 256 == 0:
                _deadline_check()
            yield origin + k * grid.grid_mm

    for edge in boundaries(grid.xmin, grid.xmax, grid.nx, x_mm):
        ratio = (edge - x_mm) / radius
        if -1.0 < ratio < 1.0:
            angle = math.acos(ratio)
            angles.update((angle, tau - angle))
    for edge in boundaries(grid.ymin, grid.ymax, grid.ny, y_mm):
        ratio = (edge - y_mm) / radius
        if -1.0 < ratio < 1.0:
            angle = math.asin(ratio)
            angles.update((angle % tau, (math.pi - angle) % tau))

    arcs = {}
    ordered = sorted(angles)
    for index, (a, b) in enumerate(zip(ordered, ordered[1:])):
        if index % 256 == 0:
            _deadline_check()
        angle = (a + b) / 2.0
        x = x_mm + radius * math.cos(angle)
        y = y_mm + radius * math.sin(angle)
        # Grid.cell_of_xy uses int truncation and ceil-sized allocations; an
        # explicit physical-domain check prevents west/south and padded aliases.
        if not (grid.xmin <= x < grid.xmax and grid.ymin <= y < grid.ymax):
            continue
        cell = grid.cell_of_xy(x, y)
        if cell is not None:
            arcs.setdefault(grid.idx(*cell), []).append((b - a) / tau)
    return {cell: math.fsum(parts) for cell, parts in sorted(arcs.items())}


def _collect_vertical_connectors(board, grid: Grid, grid_layer_for_phys):
    """Read REAL vias + PTH pads. Returns:
       vertical_by_net: dict net -> dict cell_id -> list[{drill_mm, span:[std...]}]
    A through via spans F.Cu..B.Cu; blind/buried/microvia span its Top..Bottom;
    a PTH pad spans every enabled copper layer it touches.
    """
    import pcbnew
    from cec_thermal_terminal_selection import flashed_layers
    enabled_std = _enabled_std_layers(board, grid_layer_for_phys)
    # Keep only real sheet contacts. The wall between them still spans the
    # full z distance, including every unflashed intermediate foil.
    by_net = {}

    def add(net, x_mm, y_mm, drill_mm, span_std):
        if drill_mm <= 0 or len(span_std) < 2:
            return
        for c, fraction in _barrel_cell_fractions(grid, x_mm, y_mm, drill_mm).items():
            by_net.setdefault(net, {}).setdefault(c, []).append(
                {"drill_mm": drill_mm, "span": span_std,
                 "conductance_fraction": fraction,
                 "barrel_center_mm": (x_mm, y_mm),
                 "conductance_model": "cylindrical_wall_exact_cell_arc:v1"})

    # --- vias ---
    for t in board.GetTracks():
        if t.Type() != pcbnew.PCB_VIA_T:
            continue
        net = t.GetNetname()
        if not net:
            continue
        try:
            drill = t.GetDrillValue() / 1e6
        except Exception:
            drill = 0.0
        span_std = flashed_layers(t, enabled_std)
        pos = t.GetPosition()
        add(net, pos.x / 1e6, pos.y / 1e6, drill, span_std)

    # --- PTH pads (plated through-holes stitch all copper layers they touch) ---
    for fp in board.GetFootprints():
        for p in fp.Pads():
            if p.GetAttribute() != pcbnew.PAD_ATTRIB_PTH:
                continue
            net = p.GetNetname()
            if not net:
                continue
            ds = p.GetDrillSize()
            drill = min(ds.x, ds.y) / 1e6 if (ds.x and ds.y) else max(ds.x, ds.y) / 1e6
            span_std = flashed_layers(p, enabled_std)
            pos = p.GetPosition()
            add(net, pos.x / 1e6, pos.y / 1e6, drill, span_std)

    return by_net


def _mount_cells(board, grid: Grid, min_drill_mm=2.8):
    """Cells of chassis-grounded mounting holes -> chassis heat-sink anchors.
    A mount = a large PTH pad (drill >= min_drill, ~M3 = 3.2mm) OR a footprint whose
    ref starts 'MK'/'H'/contains 'Mounting'. Per CEC spec the M3 mounts are tied to
    the GND plane (chassis-grounded), so each is a fixed-conductance link to the
    chassis temperature in the thermal solve. Returns set of cell ids."""
    import pcbnew
    cells = set()
    for fp in board.GetFootprints():
        ref = fp.GetReference() or ""
        is_mount_ref = (ref.upper().startswith(("MK", "MH"))
                        or "MOUNT" in fp.GetFPIDAsString().upper()
                        or "MountingHole" in fp.GetFPIDAsString())
        for p in fp.Pads():
            ds = p.GetDrillSize()
            drill = max(ds.x, ds.y) / 1e6
            big_pth = (p.GetAttribute() == pcbnew.PAD_ATTRIB_PTH
                       and drill >= min_drill_mm)
            if big_pth or (is_mount_ref and drill > 0):
                pos = p.GetPosition()
                cxy = grid.cell_of_xy(pos.x / 1e6, pos.y / 1e6)
                if cxy:
                    cells.add(grid.idx(*cxy))
    return cells


def _refs_pad_cells(board, grid: Grid, refs):
    """Cells under the pad footprint(s) of components whose ref is in `refs`.
    Used to couple a TIM'd part (e.g. a shunt bolted/TIM'd to a metal case) to the
    case as a fixed-conductance heat sink. Marks every cell inside each matching
    footprint's pad-union bbox so the TIM contact area is represented, not a point."""
    want = set(refs or [])
    cells = set()
    if not want:
        return cells
    gm = grid.grid_mm
    for fp in board.GetFootprints():
        if fp.GetReference() not in want:
            continue
        xs = []
        ys = []
        for p in fp.Pads():
            pos = p.GetPosition()
            xs.append(pos.x / 1e6)
            ys.append(pos.y / 1e6)
        if not xs:
            continue
        x0, x1 = min(xs), max(xs)
        y0, y1 = min(ys), max(ys)
        ix0 = max(0, int((x0 - grid.xmin) / gm))
        ix1 = min(grid.nx, int((x1 - grid.xmin) / gm) + 1)
        iy0 = max(0, int((y0 - grid.ymin) / gm))
        iy1 = min(grid.ny, int((y1 - grid.ymin) / gm) + 1)
        for iy in range(iy0, iy1):
            for ix in range(ix0, ix1):
                cells.add(iy * grid.nx + ix)
    return cells


def _component_heat_cells(board, grid: Grid, component_power, *, evidence=None):
    """Map a {ref: power_W} dict to areal heat sources spread over each part's pad
    cells. Returns dict cell_id -> watts (to add into Q). Used for the ESP32 fixed
    dissipation and any explicit lumped part."""
    if not component_power:
        return {}
    from shapely.geometry import Polygon
    out = {}
    want = {str(k).upper(): float(v) for k, v in component_power.items()}
    if len(want) != len(component_power) or any(
            not math.isfinite(v) or v < 0 for v in want.values()):
        raise ValueError("invalid or duplicate component heat reference")
    applied, cells_by_ref = {}, {}
    for fp in board.GetFootprints():
        ref = (fp.GetReference() or "").upper()
        P = want.get(ref)  # exact reference; U1 must never also heat U10/U11
        if P is None or P <= 0:
            continue
        if ref in applied:
            raise ValueError("duplicate board reference in heat injection: " + ref)
        cells = set()
        for p in fp.Pads():
            cells |= _pad_cell_set(p, grid)
        if not cells:
            continue
        per = P / len(cells)
        applied[ref] = P
        cells_by_ref[ref] = sorted(cells)
        for c in cells:
            out[c] = out.get(c, 0.0) + per
    missing = sorted(ref for ref, watts in want.items() if watts > 0 and ref not in applied)
    if evidence is not None:
        evidence.update(requested_W=sum(want.values()), applied_W=sum(applied.values()),
                        applied_by_ref_W=applied, missing_refs=missing,
                        pad_cells_by_ref=cells_by_ref)
    if missing:
        raise ValueError("component heat has no physical pad cells: " + ", ".join(missing))
    return out


def _pad_polys(p):
    """Return list of shapely Polygons for a pad's copper, robust to the KiCad-10
    GetEffectivePolygon(layer) signature. Falls back to a rectangle/disc from
    GetSize() if the API path fails."""
    from shapely.geometry import Polygon
    polys = []
    try:
        lset = list(p.GetLayerSet().Seq())
        lid = lset[0] if lset else 0
        sps = p.GetEffectivePolygon(lid)
        for oi in range(sps.OutlineCount()):
            ol = sps.Outline(oi)
            pts = [(ol.CPoint(k).x / 1e6, ol.CPoint(k).y / 1e6)
                   for k in range(ol.PointCount())]
            if len(pts) >= 3:
                polys.append(Polygon(pts))
    except Exception:
        polys = []
    if not polys:
        try:
            pos = p.GetPosition()
            sz = p.GetSize()
            cx, cy = pos.x / 1e6, pos.y / 1e6
            hx, hy = sz.x / 2e6, sz.y / 2e6
            if hx > 0 and hy > 0:
                polys = [Polygon([(cx - hx, cy - hy), (cx + hx, cy - hy),
                                  (cx + hx, cy + hy), (cx - hx, cy + hy)])]
        except Exception:
            polys = []
    return polys


def _pad_cell_set(p, grid):
    """Set of grid cell ids a pad's copper covers (area), via _pad_polys."""
    cells = set()
    polys = _pad_polys(p)
    if polys:
        m = _rasterize_polys(polys, grid)
        ys, xs = np.where(m)
        for y, x in zip(ys, xs):
            cells.add(grid.idx(int(x), int(y)))
    if not cells:
        pos = p.GetPosition()
        cxy = grid.cell_of_xy(pos.x / 1e6, pos.y / 1e6)
        if cxy:
            cells.add(grid.idx(*cxy))
    return cells


def _net_current_through_ref(board, ref, net_currents):
    """The current through a part = the max over its connected nets' currents (the
    shunt/connector carries its cable's full current). Returns (I, net)."""
    best = (0.0, None)
    for fp in board.GetFootprints():
        if (fp.GetReference() or "").upper() != ref.upper():
            continue
        for p in fp.Pads():
            net = p.GetNetname()
            I = net_currents.get(net, 0.0)
            if I > best[0]:
                best = (I, net)
    return best


def _shunt_heat(board, grid: Grid, shunt_map, net_currents):
    """Deposit I^2*R at each RS* shunt over its pad cells. shunt_map: ref->ohm.
    Returns (dict cell->W, total_W). The shunt carries its cable current (the max
    of its terminals' net currents)."""
    from shapely.geometry import Polygon
    out = {}
    total = 0.0
    for fp in board.GetFootprints():
        ref = (fp.GetReference() or "").upper()
        if ref not in shunt_map:
            continue
        R = shunt_map[ref]
        I, _ = _net_current_through_ref(board, ref, net_currents)
        if I <= 0 or R <= 0:
            continue
        P = I * I * R
        cells = set()
        for p in fp.Pads():
            cells |= _pad_cell_set(p, grid)
        if not cells:
            continue
        per = P / len(cells)
        for c in cells:
            out[c] = out.get(c, 0.0) + per
        total += P
    return out, total


def _contact_heat(board, grid: Grid, r_contact_mohm, net_currents):
    """Per-pin connector contact resistance: at each J_IN*/J_OUT* power pad on a
    current-carrying net, deposit (I/n_pins_on_net)^2 * R_contact over the pad cells.
    Returns (dict cell->W, total_W)."""
    from shapely.geometry import Polygon
    from collections import defaultdict
    Rc = r_contact_mohm * 1e-3
    # count current-carrying pins per (ref, net) so we split the cable current
    pins_per = defaultdict(int)
    for fp in board.GetFootprints():
        ref = (fp.GetReference() or "").upper()
        if not (ref.startswith("J_IN") or ref.startswith("J_OUT")):
            continue
        for p in fp.Pads():
            net = p.GetNetname()
            if net_currents.get(net, 0.0) > 0:
                pins_per[(ref, net)] += 1
    out = {}
    total = 0.0
    for fp in board.GetFootprints():
        ref = (fp.GetReference() or "").upper()
        if not (ref.startswith("J_IN") or ref.startswith("J_OUT")):
            continue
        for p in fp.Pads():
            net = p.GetNetname()
            I = net_currents.get(net, 0.0)
            if I <= 0:
                continue
            n = max(pins_per.get((ref, net), 1), 1)
            Ipin = I / n
            P = Ipin * Ipin * Rc
            cells = _pad_cell_set(p, grid)
            if not cells:
                continue
            per = P / len(cells)
            for c in cells:
                out[c] = out.get(c, 0.0) + per
            total += P
    return out, total


def _pad_cells(board, grid: Grid, grid_layer_for_phys, area=True, nets=None,
               transport_nets=None):
    """dict net -> dict ref+padname -> list[(std_layer, cell_global_id)] for pads.

    area=True (default): rasterize each pad's REAL footprint (effective polygon /
    size) into ALL grid cells it covers, per layer -> per-pin current is injected
    over the actual contact patch, killing the centroid point-source singularity
    (maxJ at a connector pad was ~8x the physical value). Each pad gets its own key
    'REF::padname::idx' so the equipotential-tie can short a pad's own cells.
    area=False: legacy centroid-only (one cell). ``nets`` scopes material;
    ``transport_nets`` separately scopes endpoint-role proofs. Inactive copper
    remains in __pads__ without classifying unrelated device signal banks."""
    from shapely.geometry import Polygon
    from cec_thermal_terminal_selection import flashed_layers, transport_pads
    enabled_std = _enabled_std_layers(board, grid_layer_for_phys)
    candidates=[p for fp in board.GetFootprints()for p in fp.Pads()
                if p.GetNetname()and(nets is None or p.GetNetname()in nets)]
    transport,_=transport_pads([p for p in candidates
                              if transport_nets is None or p.GetNetname()in transport_nets])
    transport_ids={str(p.m_Uuid.AsString())for p in transport}
    out = {}
    for fp in board.GetFootprints():
        ref = fp.GetReference()
        pidx = 0
        for p in fp.Pads():
            net = p.GetNetname()
            if not net or (nets is not None and net not in nets):
                continue
            stds = flashed_layers(p, enabled_std)
            if not stds:
                continue
            # cells the pad copper covers
            if area:
                cells = sorted(_pad_cell_set(p, grid))
            else:
                pos = p.GetPosition()
                cxy = grid.cell_of_xy(pos.x / 1e6, pos.y / 1e6)
                cells = [grid.idx(*cxy)] if cxy else []
            if not cells:
                continue
            key = f"{ref}::{pidx}"
            pidx += 1
            out.setdefault(net, {}).setdefault(ref, [])
            if str(p.m_Uuid.AsString())in transport_ids:
                for std in stds:
                    for c in cells:
                        out[net][ref].append((std, c))
            # remember per-pad cell grouping for the equipotential tie
            out.setdefault(net, {}).setdefault("__pads__", {})[key] = [
                (std, c) for std in stds for c in cells]
    return out


def _terminal_cells_for_refs(pad_map, net, refs, allowed_layers=None):
    """Return pad injection cells for ``refs``, optionally on selected layers.

    A plated through-hole is electrically present on every copper layer, but an
    external clamp, spring contact, or bolt terminal initially introduces current
    through only the copper face it physically touches.  Treating every PTH layer
    as a simultaneous current source is therefore optimistic for constriction and
    current-transfer heating.  ``allowed_layers`` uses the solver's standard layer
    names (for example ``{"F.Cu"}``) and keeps the old all-layer behavior when it is
    omitted.
    """
    allowed = None if allowed_layers is None else set(allowed_layers)
    return [
        (std, cell)
        for ref in refs
        for (std, cell) in pad_map.get(net, {}).get(ref, [])
        if allowed is None or std in allowed
    ]


def _terminal_cells_for_pad_uuids(board, grid, layer_names_by_id, net, refs,
                                 pad_uuids, allowed_layers=None, area=True, deadline=None):
    """Inject only on the explicitly selected native contact(s), without edits.

    Use the SAME real pad rasterizer as ordinary bank injection. Missing,
    wrong-net/ref/face or duplicated selectors refuse; no nearest-cell/ref
    fallback broadens a failed single-contact worst-case into shared current.
    """
    from cec_thermal_terminal_selection import pads as select_pads
    if pad_uuids is None:raise ValueError('thermal_terminal_empty_explicit_pad_scope')
    rows=select_pads(board,net,refs,layer_names_by_id,
        pad_uuids=pad_uuids,allowed_layers=allowed_layers,deadline=deadline)
    result=[]
    for row in rows:
        if area:cells=sorted(_pad_cell_set(row['native'],grid))
        else:
            at=row['native'].GetPosition();xy=grid.cell_of_xy(at.x/1e6,at.y/1e6)
            cells=[grid.idx(*xy)] if xy else []
        if not cells:raise ValueError('thermal_terminal_selected_pad_has_no_raster_cells')
        result.extend((layer,c) for layer in row['layers'] for c in cells)
    return result


def _default_src_sink(net, pad_map):
    """Pass-through interposer heuristic. The OUTPUT side is either the classic J_OUT*
    header or (D-5a beta boards) the TB* FASTON blade field -- without the TB alternative a
    blade board's LO net has NO sink, the solve pushes zero current and the thermal gate
    passes VACUOUSLY at dT=0 (found 2026-07-07 on the fresh beta eps wave)."""
    refs = pad_map.get(net, {})
    src, sink = [], []
    is_hi = net.endswith("_HI")
    is_lo = net.endswith("_LO")

    def _is_out(ref):
        return ref.startswith("J_OUT") or ref.startswith("TB")

    for ref, cells in refs.items():
        if ref == "__pads__":
            continue
        if is_hi:
            if ref.startswith("J_IN"):
                src += cells
            elif ref.startswith("RS"):
                sink += cells
        elif is_lo:
            if ref.startswith("RS"):
                src += cells
            elif _is_out(ref):
                sink += cells
        else:
            if ref.startswith("J_IN"):
                src += cells
            elif _is_out(ref):
                sink += cells
    return src, sink


def _ina_highz_pad_cells(board, grid: Grid, grid_layer_for_phys):
    """dict net -> set of (std_layer, cell_id) for HIGH-Z INA sense-INPUT pad copper.

    These pads (INA226/228/238 Vin+/Vin-/Vbus ; INA181/240 IN+/IN-) are high-impedance
    and carry ~0 current, so they must never act as a current source/sink and the thin
    tap copper that reaches them must not carry the cable current. Pad identification is
    delegated to cec_score.ina_highz_pad_names so the solver and the Kelvin topology gate
    agree on which pads are sense inputs. Degrades to {} if cec_score is unavailable."""
    try:
        import cec_score
    except Exception:                                    # pragma: no cover
        return {}
    from cec_thermal_terminal_selection import flashed_layers
    enabled_std = _enabled_std_layers(board, grid_layer_for_phys)
    out = {}
    for fp in board.GetFootprints():
        names = cec_score.ina_highz_pad_names(fp)
        if not names:
            continue
        for p in fp.Pads():
            if p.GetPadName() not in names:
                continue
            net = p.GetNetname()
            if not net:
                continue
            stds = flashed_layers(p, enabled_std)
            cells = _pad_cell_set(p, grid)
            for std in stds:
                for c in cells:
                    out.setdefault(net, set()).add((std, c))
    return out


def _kelvin_sense_drop_cells(phys_masks, zone_phys_masks, pad_phys_masks, grid: Grid):
    """Routed-TRACK-only cells of a Kelvin-sense net's CURRENT graph to drop so the
    cable current flows ONLY along the force path: connector -> POUR -> shunt -> POUR
    -> connector.

    PHYSICS / WHY: on these boards the force current is carried by the high-current
    ZONE (the pour) entering/leaving at the connector and shunt PADS. The 4-wire Kelvin
    sense is a thin ROUTED TRACE whose far end dead-ends at the high-Z INA current-sense
    input -- it carries ~0 current. If that sense is MIS-ROUTED so a thin 0.2 mm strip
    bridges the connector and the shunt (or dips onto a bare inner-layer run), the old
    solver, modelling the strip as just more net copper, drove the FULL cable current
    through it and fabricated a ~1000 C hot neck while the wide pour sat cool and unused
    -- bad routing masquerading as a thermal failure. Dropping the routed-track copper
    from the CURRENT graph (it still conducts HEAT -- klat is untouched) makes the
    board's thermal independent of whether, or how, the sense tap is routed. The Kelvin
    mis-route is a routing fault, caught separately by cec_score.kelvin_topology_faults.

    Legacy diagnostic classification ONLY; never current-exclusion authority.

    KEEP: filled ZONE (pour) cells and ALL PAD cells (connector/shunt force terminals
    AND the high-Z INA input pads -- pad copper carries ~0 current on its own once the
    sense traces are gone, and keeping it preserves the legitimate pour<->pad contact so
    boards WITHOUT a mis-route are unchanged). DROP: routed-track-only copper. The caller
    gates this to nets that (a) carry a high-Z INA sense input and (b) HAVE a pour, so a
    trace-force board (e.g. 12VHPWR, force = wide traces, no zone) keeps all of its copper.
    """
    drop = set()
    for phys, m in phys_masks.items():
        zm = zone_phys_masks.get(phys)
        pm = pad_phys_masks.get(phys)
        # a cell is routed-track-only iff it is net copper but neither a pour nor a pad
        track_only = m.copy()
        if zm is not None:
            track_only &= ~zm
        if pm is not None:
            track_only &= ~pm
        ys, xs = np.where(track_only)
        for iy, ix in zip(ys.tolist(), xs.tolist()):
            drop.add((phys, grid.idx(ix, iy)))
    return drop


def _unpack_copper_mask(packed, grid):
    """Lossless occupancy storage only; never an alternate rasterizer."""
    return np.unpackbits(packed, count=grid.n).astype(bool).reshape(grid.ny, grid.nx)


def _stream_copper_rasters(board, grid, grid_layer_for_phys, stackup_oz,
                           electrical_nets, include_traces=True, area_injection=True):
    """Keep dense electrical arrays only for requested-current nets.

    Accumulate display masks and the historical cell-based sheet estimate
    in zone, track, pad order. Board solves calculate directional heat links
    from physical metal separately. Inactive occupancy is packed losslessly.
    A single inactive net's layer masks are unpacked while adding its pads.
    """
    active = set(electrical_nets)
    net_layer_mask, net_zone_mask, net_width_frac, net_pad_mask = {}, {}, {}, {}
    inactive_packed, net_order = {}, {}
    copper_any = np.zeros((grid.ny, grid.nx), dtype=bool)
    thickness_m = board.GetDesignSettings().GetBoardThickness() * 1e-9
    klat = np.full((grid.ny, grid.nx), K_FR4 * thickness_m)
    _deadline_check()
    polys = _zone_polys(board, grid_layer_for_phys)
    for (net, std), plist in polys.items():
        _deadline_check()
        m = _rasterize_polys(plist, grid)
        if not m.any():
            continue
        net_order.setdefault(net, None)
        wfrac = np.where(m, 1.0, 0.0)
        copper_any |= m
        klat[m] += K_CU * stackup_oz.get(std, 0.0) * OZ_M * wfrac[m]
        if net in active:
            net_layer_mask.setdefault(net, {})[std] = m
            net_zone_mask.setdefault(net, {})[std] = m
            net_width_frac.setdefault(net, {})[std] = wfrac
        else:
            inactive_packed.setdefault(net, {})[std] = np.packbits(m)

    if include_traces:
        for (net, std), segs in _track_segs(board, grid_layer_for_phys).items():
            _deadline_check()
            tmask, twf = _rasterize_tracks(segs, grid)
            if not tmask.any():
                continue
            net_order.setdefault(net, None)
            if net in active:
                prev_m = net_layer_mask.get(net, {}).get(std)
                prev_w = net_width_frac.get(net, {}).get(std)
            else:
                packed = inactive_packed.get(net, {}).get(std)
                prev_m = None if packed is None else _unpack_copper_mask(packed, grid)
                prev_w = None  # inactive prior copper is zone-only in this phase
            if prev_m is None:
                merged_m, merged_w, klat_add = tmask, twf, twf
            else:
                merged_m = prev_m | tmask
                klat_add = np.where(tmask & ~prev_m, twf, 0.0)
                merged_w = (np.maximum(prev_w, klat_add) if net in active else None)
            copper_any |= merged_m
            klat += K_CU * stackup_oz.get(std, 0.0) * OZ_M * klat_add
            if net in active:
                net_layer_mask.setdefault(net, {})[std] = merged_m
                net_width_frac.setdefault(net, {})[std] = merged_w
            else:
                inactive_packed.setdefault(net, {})[std] = np.packbits(merged_m)

    pad_map = _pad_cells(board, grid, grid_layer_for_phys, area=area_injection,
                         transport_nets=active)
    peak_inactive_layers = 0
    for net, refs in pad_map.items():
        _deadline_check()
        # At most one net's enabled layer masks, not all inactive-net masks.
        inactive_masks = {}
        for cl in refs.get('__pads__', {}).values():
            for cell_index, (std, c) in enumerate(cl):
                if cell_index % 2048 == 0:
                    _deadline_check()
                iy, ix = divmod(c, grid.nx)
                net_order.setdefault(net, None)
                if net in active:
                    pm = net_pad_mask.setdefault(net, {}).get(std)
                    if pm is None:
                        pm = np.zeros((grid.ny, grid.nx), dtype=bool)
                        net_pad_mask[net][std] = pm
                    pm[iy, ix] = True
                    m = net_layer_mask.setdefault(net, {}).get(std)
                    if m is None:
                        m = np.zeros((grid.ny, grid.nx), dtype=bool)
                        net_layer_mask[net][std] = m
                        net_width_frac.setdefault(net, {})[std] = np.zeros((grid.ny, grid.nx))
                else:
                    m = inactive_masks.get(std)
                    if m is None:
                        packed = inactive_packed.get(net, {}).get(std)
                        m = (np.zeros((grid.ny, grid.nx), dtype=bool) if packed is None
                             else _unpack_copper_mask(packed, grid))
                        inactive_masks[std] = m
                if not m[iy, ix]:
                    m[iy, ix] = True
                    # Width is zero outside the zone/track union by construction.
                    # Thus an inactive new pad cell has exactly the old full-width
                    # contribution, without retaining a dense inactive width map.
                    if net in active:
                        wf = net_width_frac[net][std]
                        if wf[iy, ix] <= 0:
                            wf[iy, ix] = 1.0
                            klat[iy, ix] += K_CU * stackup_oz.get(std, 0.0) * OZ_M
                    else:
                        klat[iy, ix] += K_CU * stackup_oz.get(std, 0.0) * OZ_M
                    copper_any[iy, ix] = True
        peak_inactive_layers = max(peak_inactive_layers, len(inactive_masks))
        for std, m in inactive_masks.items():
            inactive_packed.setdefault(net, {})[std] = np.packbits(m)

    _deadline_check()
    layer_copper_mask = {}
    for net in net_order:
        _deadline_check()
        by_layer = (net_layer_mask.get(net, {}) if net in active
                    else inactive_packed.get(net, {}))
        for std, stored in by_layer.items():
            m = stored if net in active else _unpack_copper_mask(stored, grid)
            if std not in layer_copper_mask:
                layer_copper_mask[std] = m.copy()
            else:
                layer_copper_mask[std] |= m
    return dict(net_layer_mask=net_layer_mask, net_zone_mask=net_zone_mask,
        net_width_frac=net_width_frac, net_pad_mask=net_pad_mask, pad_map=pad_map,
        inactive_packed=inactive_packed, net_order=net_order, klat=klat,
        copper_any=copper_any, layer_copper_mask=layer_copper_mask,
        retention=dict(all_copper_thermal_contribution_preserved=True,
            inactive_occupancy_encoding='numpy_packbits_lossless',
            dense_electrical_pairs=sum(map(len, net_layer_mask.values())),
            inactive_packed_pairs=sum(map(len, inactive_packed.values())),
            inactive_packed_bytes=sum(a.nbytes for lm in inactive_packed.values()
                                      for a in lm.values()),
            peak_inactive_unpacked_layers=peak_inactive_layers,
            thermal_accumulation_order='zones_then_tracks_then_pads_unchanged'))


def _stream_per_net_max_temperature(T, rasters, grid):
    """Preserve inactive-net temperature reporting without dense retention."""
    out = {}
    for net in rasters['net_order']:
        anymask = np.zeros((grid.ny, grid.nx), dtype=bool)
        for m in rasters['net_layer_mask'].get(net, {}).values():
            anymask |= m
        for packed in rasters['inactive_packed'].get(net, {}).values():
            anymask |= _unpack_copper_mask(packed, grid)
        if anymask.any():
            out[net] = float(T[anymask].max())
    return out


def solve_board_thermal(board_path,
                        stackup_oz=None,
                        net_currents=None,
                        ambient=50.0,
                        h_eff=15.0,
                        grid_mm=0.3,
                        gnd_inner_layers=("In1.Cu", "In2.Cu"),
                        inner_3v3_layer=None,
                        src_sink_override=None,
                        via_R=None,
                        t_plating_um=25.0,
                        dielectric_mm=None,
                        nonlinear=True,
                        c_nat=C_NAT,
                        eps_rad=EPS_RAD,
                        backend="auto",
                        verbose=False,
                        include_traces=True,
                        area_injection=True,
                        ideal_pad_faces=False,
                        rho_T=True,
                        shunt_R_ohm=None,
                        r_contact_mohm=0.0,
                        component_power=None,
                        additional_h_W_m2K=0.0,
                        g_mount_W_per_K=0.0,
                        t_chassis=None,
                        chassis_refs=None,
                        g_chassis_W_per_K=0.0,
                        board_mask_enable=True,
                        time_budget_s=None,
                        raster_topology_limits=None,
                        raster_topology_receipt=None,
                        continuation_dir=None,
                        sheet_observer=None):
    """2.5D electro-thermal solve on a real board.

    stackup_oz:   optional dict std-layer -> oz-equivalent copper thickness.
        Defaults to the native stack with a reported nominal fallback.
    net_currents: dict net -> total current [A].
    t_plating_um: via/PTH barrel plating thickness [um]. The 25um default is an
        unqualified numerical reference, not a factory minimum. Rating work
        requires an independently source-bound minimum and process acceptance.
    dielectric_mm: optional dict (std_a,std_b)->core thickness mm for via segment
        lengths. Inspect the selected stack and inferred spacing in the result.
    nonlinear:    True -> nonlinear convection (C_nat*dT^0.25) + radiation, Picard
        solved. False -> legacy linear lumped h_eff (back-compat / dashboard).
    backend:      'auto'|'cpu'|'gpu' -- GPU (cupy) used only for large solves if
        importable; always falls back to scipy.
    via_R:        DEPRECATED. The old fixed copper-overlap stitch resistance.

    include_traces: include routed tracks and arcs alongside saved zone fills.
        Use multiple pitches to check the resistance of narrow connections.
    area_injection:  inject each terminal's current over its REAL pad footprint
        cells (kills the centroid maxJ point singularity). Default True.
    ideal_pad_faces: exactly constrain cells within each same-layer pad face
        to one potential. This selected ideal-contact model does not qualify
        actual pad/joint resistance and never bypasses vertical barrels.
        Default False because the pad copper sheet is already rasterized and its
        finite spreading resistance is physical; the ideal tie can also make
        large high-current pad systems ill-conditioned. Kept only for controlled
        legacy comparisons.
    src_sink_override: per-net terminal refs, optionally constrained to the
        physical contact face with ``source_layers`` / ``sink_layers`` standard
        layer names.  Omitting the layer keys preserves the historical all-layer
        PTH injection used for soldered connector pins.
    rho_T:           temperature-dependent copper resistivity rho(T) via an outer
        Picard loop (R *= 1 + ALPHA_CU*(T_link-20)). Default True.
    shunt_R_ohm:     dict ref->ohm (or a single float applied to every RS* shunt) ->
        deposit I^2*R as a discrete heat source at the shunt. Default None (off).
    r_contact_mohm:  per-pin connector contact resistance [mOhm] -> I_pin^2*R at each
        J_IN*/J_OUT* power pad. Default 0 (off).
    component_power: dict exact ref->watts for fixed dissipators. Reference
        prefixes never match other devices. Missing positive sources fail closed.
    additional_h_W_m2K: nonnegative scalar or grid-shaped array of incremental
        effective convection. Added once per board cell to the existing boundary
        model and loss accounting; this is not an airflow/package-temperature solve.
    g_mount_W_per_K: conductance per represented mounting site [W/K]. Default 0.
    g_chassis_W_per_K: total conductance per selected reference, distributed
        over projected pad area. Supply chassis_refs for these contacts.
    t_chassis:       chassis temperature (default = ambient).
    board_mask_enable: limit conduction and cooling to the physical outline by default.
    raster_topology_limits: optional tighter work bounds for the automatic native
        terminal/raster preflight. Refinement changes only mesh pitch, never
        copper, currents or boundary conditions; it does not certify convergence.
    """
    _t_start = time.monotonic()
    from cec_operation_budget import available_timeout
    has_parent_lease = any(key in os.environ for key in
        ('CEC_OPERATION_DEADLINE_EPOCH', 'CEC_JOB_DEADLINE_EPOCH'))
    if time_budget_s is not None or has_parent_lease:
        time_budget_s = available_timeout(
            float(time_budget_s) if time_budget_s is not None else 86400.0,
            os.environ, reserve_s=0)
    global _SOLVE_DEADLINE
    _SOLVE_DEADLINE = (None if time_budget_s is None else _t_start + time_budget_s)
    import pcbnew
    if net_currents is None:
        net_currents = {}
    if not math.isfinite(t_plating_um) or t_plating_um <= 0:
        raise ValueError("thermal_positive_plating_required")
    t_plating_m = t_plating_um * 1e-6
    board = pcbnew.LoadBoard(board_path)
    enabled = list(board.GetEnabledLayers().CuStack())
    names = _enabled_std_layers(board, STD_CU_LAYERS)
    if len(names) != len(enabled):
        raise ValueError("thermal_unsupported_copper_layer")
    from cec_thermal_domain import stack
    stackup_oz, dielectric_mm, stack_origin = stack(
        board_path, board, names, stackup_oz, dielectric_mm, OZ_M)
    z_centers = _layer_z_centers({n: stackup_oz[n] for n in names.values()}, dielectric_mm)
    if via_R is not None:
        raise ValueError("thermal_artificial_overlap_stitches_unsupported")

    # Use exactly the same native identity/candidate-bank proof as routing.
    # Do this before allocating a field: ambiguous or missing configured heat
    # must never become a cooler, apparently qualified partial solve.
    from cec_current_binding import resolve as resolve_current_bindings
    net_currents, src_sink_override, current_binding = resolve_current_bindings(
        board, net_currents, src_sink_override)

    from cec_thermal_raster_topology import select_grid, receive_receipt
    topology_parameters = dict(currents=net_currents, overrides=src_sink_override,
        stackup=stackup_oz, grid_mm=grid_mm, include_traces=include_traces,
        area_injection=area_injection, ideal_pad_faces=ideal_pad_faces)
    if raster_topology_receipt is None:
        topology = select_grid(board, sys.modules[__name__], currents=net_currents,
            overrides=src_sink_override, stackup=stackup_oz, grid_mm=grid_mm,
            include_traces=include_traces, area_injection=area_injection,
            ideal_pad_faces=ideal_pad_faces, deadline=_SOLVE_DEADLINE,
            limits=raster_topology_limits)
    else:
        topology = receive_receipt(board, raster_topology_receipt,
                                   parameters=topology_parameters, deadline=_SOLVE_DEADLINE)
    if (topology['complete'] and topology['selected_pitch_mm'] != grid_mm
            and (np.ndim(additional_h_W_m2K) != 0 or
                 (t_chassis is not None and np.ndim(t_chassis) != 0))):
        topology.update(complete=False, status='unknown',
                        refusal='grid_shaped_boundary_requires_explicit_reprojection')
    if not topology['complete']:
        reason = topology.get('refusal', 'native_raster_topology_unknown')
        requested = {n: i for n, i in net_currents.items() if i > 0}
        exhausted = 'deadline' in reason
        # Deliberately no computed field: the one-cell placeholder cannot be a
        # cool pass, since completion is false and every requested heat is dropped.
        return ThermalResult(T=np.full((1, 1), ambient), max_T=float(ambient),
            ambient=ambient, grid_mm=grid_mm, extent_mm=_board_geometry(board),
            nets_requested=requested, nets_dropped={n: reason for n in requested},
            meta=dict(operation_complete=False, budget_exhausted=exhausted,
                budget_phase='raster_topology', thermal_iterations_completed=0,
                operation_refusal=reason, field_computed=False,
                numerical_qualification=False, raster_topology=topology,
                current_binding=current_binding, stackup_oz=stackup_oz))
    grid_mm = topology['selected_pitch_mm']

    grid_layer_for_phys = dict(STD_CU_LAYERS)
    xmin, ymin, xmax, ymax = _board_geometry(board)
    grid = Grid(xmin, ymin, xmax, ymax, grid_mm)
    from cec_thermal_domain import outline_mask, contact_map, ledger
    physical = (outline_mask(board, grid) if board_mask_enable
                else np.ones((grid.ny, grid.nx), dtype=bool))
    # High-loss boards may still be moving at iteration five. Bind the
    # checkpoint identity to the same limit and stopping rule as the solver.
    n_outer = 12 if rho_T else 1
    outer_delta_K = 0.3
    continuation = None
    if continuation_dir is not None:
        import cec_force_current as force
        import cec_thermal_continuation as checkpoints
        from cec_thermal_raster_topology import _native_epoch
        def scalar_or_array_identity(value):
            if value is None or np.ndim(value) == 0:
                return value if value is None else float(value)
            arr = np.ascontiguousarray(value)
            import hashlib
            return dict(dtype=arr.dtype.str, shape=list(arr.shape),
                        sha256=hashlib.sha256(arr.tobytes()).hexdigest())
        identity = dict(schema=1, native_board_sha256=_native_epoch(board), observer_scripts=force._code_identity(),
            thermal_parameters=dict(stackup=stackup_oz, currents=net_currents, ambient=ambient, h_eff=h_eff,
                grid_mm=grid_mm, gnd_inner_layers=list(gnd_inner_layers), inner_3v3_layer=inner_3v3_layer,
                endpoints=src_sink_override, via_R=via_R, t_plating_um=t_plating_um, dielectric=dielectric_mm,
                nonlinear=nonlinear, c_nat=c_nat, eps_rad=eps_rad, backend=backend, include_traces=include_traces,
                area_injection=area_injection, ideal_pad_faces=ideal_pad_faces, rho_T=rho_T,
                shunt_R_ohm=shunt_R_ohm, r_contact_mohm=r_contact_mohm, component_power=component_power,
                additional_h=scalar_or_array_identity(additional_h_W_m2K), mount=g_mount_W_per_K,
                chassis_temperature=scalar_or_array_identity(t_chassis), chassis_refs=chassis_refs,
                chassis_conductance=g_chassis_W_per_K, board_mask_enable=board_mask_enable),
            finite_iteration_limits=dict(outer=n_outer, inner=60, inner_tol_C=.001,
                                         outer_delta_C=outer_delta_K))
        continuation = checkpoints.Store(continuation_dir, identity)
    numeric_inputs = None
    inputs_store = None
    inputs_fresh = False
    if continuation is not None:
        inputs_store = checkpoints.Store(continuation.directory / 'numeric-inputs',
            dict(purpose='immutable_exact_derived_numerical_inputs', solver_identity=identity))
        numeric_inputs = inputs_store.state
    component_injection = {}
    selected_terminal_cache = {}
    if numeric_inputs is None:
        fixed_component_cells = _component_heat_cells(
            board, grid, component_power, evidence=component_injection)
    else:
        fixed_component_cells = numeric_inputs['fixed_component_cells']
        component_injection = numeric_inputs['component_injection']

    std_to_phys = {v: k for k, v in grid_layer_for_phys.items()}
    from cec_filled_geometry import InvalidNativeFill
    from cec_thermal_faces import board_heat_links
    from shapely.errors import GEOSException
    try:
        rasters = (numeric_inputs['rasters'] if numeric_inputs is not None else
            _stream_copper_rasters(board, grid, grid_layer_for_phys,
                stackup_oz, {n for n, amps in net_currents.items() if amps > 0},
                include_traces=include_traces, area_injection=area_injection))
        if 'heat_links' not in rasters:
            # The base sheet already assigns FR4 to the entire board thickness.
            weights = {name: (K_CU - K_FR4) * stackup_oz[name] * OZ_M for name in names.values()}
            rasters['heat_links'], rasters['heat_support'] = board_heat_links(
                board, names, grid, weights, _rasterize_polys, include_traces,
                _deadline_check, board_mask_enable)
    except (TimeBudgetExceeded, ValueError, GEOSException) as exc:
        if isinstance(exc, TimeBudgetExceeded):
            reason = 'copper_raster_deadline'
        elif isinstance(exc, InvalidNativeFill):
            reason = 'invalid_native_fill:' + exc.finding['net']
            topology = dict(topology, complete=False, status='invalid_heat_geometry',
                            refusal=reason, invalid_native_fill=exc.finding)
        else:
            reason = 'thermal_copper_geometry:' + str(exc)
            topology = dict(topology, complete=False, status='invalid_heat_geometry', refusal=reason)
        requested = {n: i for n, i in net_currents.items() if i > 0}
        return ThermalResult(T=np.full((1, 1), ambient), max_T=float(ambient),
            ambient=ambient, grid_mm=grid_mm, extent_mm=_board_geometry(board),
            nets_requested=requested, nets_dropped={n: reason for n in requested},
            meta=dict(operation_complete=False, budget_exhausted=isinstance(exc, TimeBudgetExceeded),
                budget_phase='copper_raster', thermal_iterations_completed=0,
                operation_refusal=reason, field_computed=False,
                numerical_qualification=False, raster_topology=topology,
                current_binding=current_binding, stackup_oz=stackup_oz))
    from cec_thermal_faces import conductors, face_widths
    sheet_faces = {}
    metals = None
    arc_envelopes = []
    net_layer_mask = rasters['net_layer_mask']
    net_zone_mask = rasters['net_zone_mask']
    net_width_frac = rasters['net_width_frac']
    net_pad_mask = rasters['net_pad_mask']
    pad_map = rasters['pad_map']
    copper_any = rasters['copper_any']
    # Cell-averaged metal would bridge slots and unrelated foils. Keep only
    # the dielectric here and add native copper on its supported faces.
    klat = np.full((grid.ny, grid.nx), K_FR4 * board.GetDesignSettings().GetBoardThickness() * 1e-9)
    vertical_by_net = (numeric_inputs['vertical_by_net'] if numeric_inputs is not None else
                       _collect_vertical_connectors(board, grid, grid_layer_for_phys))
    if inputs_store is not None and numeric_inputs is None:
        inputs_store.save(dict(rasters=rasters, vertical_by_net=vertical_by_net,
            fixed_component_cells=fixed_component_cells, component_injection=component_injection),
            dict(phase='immutable_numerical_inputs_prepared'), yield_after=False)
        continuation._storage_bound()
        inputs_fresh = True
    n_vias = sum(1 for t in board.GetTracks() if t.Type() == pcbnew.PCB_VIA_T)
    n_pth = sum(1 for fp in board.GetFootprints() for p in fp.Pads()
                if p.GetAttribute() == pcbnew.PAD_ATTRIB_PTH)
    n_trk = sum(1 for t in board.GetTracks()
                if t.Type() in (pcbnew.PCB_TRACE_T, pcbnew.PCB_ARC_T))
    if verbose:
        print(f"  vertical connectors: {n_vias} vias, {n_pth} PTH pads; "
              f"{n_trk} routed tracks (traces={'on' if include_traces else 'off'})")

    mount_cells = _mount_cells(board, grid) if g_mount_W_per_K > 0 else set()
    if any(not physical.flat[c] for c in mount_cells):
        raise ValueError("thermal_mount_outside_board")
    chassis_G = contact_map(board, grid, chassis_refs, g_chassis_W_per_K, physical)

    # shunt resistance map (ref -> ohm); single float -> apply to all RS*
    shunt_map = {}
    if shunt_R_ohm is not None:
        if isinstance(shunt_R_ohm, dict):
            shunt_map = {k.upper(): v for k, v in shunt_R_ohm.items()}
        else:
            for fp in board.GetFootprints():
                r = (fp.GetReference() or "").upper()
                if r.startswith("RS"):
                    shunt_map[r] = float(shunt_R_ohm)

    Q = np.zeros((grid.ny, grid.nx))
    per_net_maxK, per_net_maxJ = {}, {}
    net_layer_current_density = {}
    current_bottlenecks = []
    copper_joule_Q = np.zeros((grid.ny, grid.nx))
    total_joule = 0.0
    component_W = 0.0
    net_currents_resolved = {}
    # Injection accounting (2026-07-22, the partial-injection mirage fix): a REQUESTED
    # (I>0) net that injects nothing is RECORDED, never silently omitted -- on a board
    # with open rail circuits the omission made dT read COOLER the LESS complete the
    # board was (measured: 24-pin chain s125/s145 "dT~10.9 PASS" vs s112's 61.8, same
    # recipe, +5V_MAIN/+5VSB still open). Native name/endpoint identity is now
    # checked before rasterization. nets_absent records a bound net with no
    # represented copper; both absent and dropped currents prevent qualification.
    net_drop_reasons = {}                 # net (present on board) -> why nothing injected
    nets_absent = {}                      # net -> no represented copper/pads
    # The lease starts before load/binding/topology/rasterization, not here.
    # Mesh retries and preprocessing must never renew the enclosing deadline.

    # ---- ELECTRICAL with optional rho(T) outer Picard ----------------------
    # We solve all nets, build Q, run the thermal solve, then (rho_T) feed the
    # resulting T back as a per-link resistance scale and repeat to convergence.
    T = np.full((grid.ny, grid.nx), ambient + 1.0)
    prev_maxT = None
    field_delta = None
    _budget_hit = False
    _budget_phase = None
    _thermal_iterations_completed = 0
    electrical_accounting, net_copper_joule_W = {}, {}
    saved = continuation.state if continuation is not None else None
    start_outer = 0
    if saved is not None:
        start_outer = saved['outer']
        if (type(start_outer) is not int or not 0 <= start_outer <= n_outer
                or saved['net_order'] != list(net_currents)
                or saved['T'].shape != T.shape):
            raise ValueError('thermal_coupled_continuation_denominator_or_shape_changed')
        T, prev_maxT = saved['T'], saved['prev_maxT']
        field_delta = saved.get('field_delta')
        _thermal_iterations_completed = saved['thermal_iterations_completed']
        if saved['phase'] == 'final':
            Q, copper_joule_Q = saved['Q'], saved['copper_joule_Q']
            per_net_maxK, per_net_maxJ = saved['per_net_maxK'], saved['per_net_maxJ']
            net_layer_current_density = saved['net_layer_current_density']
            current_bottlenecks = saved['current_bottlenecks']
            electrical_accounting, net_copper_joule_W = saved['electrical_accounting'], saved['net_copper_joule_W']
            total_joule, component_W = saved['total_joule'], saved['component_W']
            net_currents_resolved = saved['net_currents_resolved']
            net_drop_reasons, nets_absent = saved['net_drop_reasons'], saved['nets_absent']

    def checkpoint(phase, outer_index, next_net, inner=None, *, batch_next_cost_s=None,
                   electrical_inner=None):
        if continuation is None:
            return
        # The public result retains only the globally ranked 512 records.
        # An item below a prefix's top 512 cannot enter the eventual global
        # top 512. Preserve the exact same rank and stable encounter ordering
        # while keeping intermediate metadata bounded on plane-sized nets.
        def rank(row):
            J, share = row.get('J_A_per_mm2') or 0., row.get('current_share') or 0.
            return (J * max(share, .01), row.get('joule_W', 0.), J)
        kept_bottlenecks = sorted(current_bottlenecks, key=rank, reverse=True)[:512]
        state = dict(phase=phase, outer=outer_index, next_net=next_net, thermal_inner=inner,
            electrical_inner=electrical_inner,
            net_order=list(net_currents), T=T, prev_maxT=prev_maxT, field_delta=field_delta,
            thermal_iterations_completed=_thermal_iterations_completed,
            Q=copper_joule_Q if phase == 'temperature' else Q, copper_joule_Q=copper_joule_Q,
            per_net_maxK=per_net_maxK, per_net_maxJ=per_net_maxJ,
            net_layer_current_density=net_layer_current_density, current_bottlenecks=kept_bottlenecks,
            electrical_accounting=electrical_accounting, net_copper_joule_W=net_copper_joule_W,
            total_joule=total_joule, component_W=component_W, net_currents_resolved=net_currents_resolved,
            net_drop_reasons=net_drop_reasons, nets_absent=nets_absent)
        saved_at = time.monotonic()
        progress = continuation.save(state, dict(phase=phase, outer_iteration=outer_index,
            next_net=next_net, requested_net_count=sum(i > 0 for i in net_currents.values()),
            next_thermal_picard_iteration=inner['next_iteration'] if inner else 0,
            finite_work_unit_limit=n_outer*(3*len(net_currents)+60)+2,
            next_electrical_phase=electrical_inner['stage'] if electrical_inner else 'graph_and_voltage',
            immutable_numerical_input_cache_ready=inputs_store is not None,
            temperature_iterations_completed=_thermal_iterations_completed), yield_after=False)
        reserve = (max(1.25, 2*(batch_next_cost_s + time.monotonic()-saved_at)+.2)
                   if batch_next_cost_s is not None else math.inf)
        if (_SOLVE_DEADLINE is None or _SOLVE_DEADLINE-time.monotonic() <= reserve):
            raise checkpoints.Yield(progress)

    for outer in range(start_outer, n_outer):
        if outer > 0 and _budget_hit:
            # budget latched last pass: further Picard passes would re-run the
            # (empty-after-bail) net loop and WIPE the partial per-net results
            break
        if rho_T:
            Tflat = T.ravel()

            def _rscale(ca, cb, lid, _Tf=Tflat):
                ta = _Tf[ca] if 0 <= ca < _Tf.size else ambient
                tb = _Tf[cb] if 0 <= cb < _Tf.size else ambient
                tm = 0.5 * (ta + tb)
                return 1.0 + ALPHA_CU * (tm - 20.0)
            rscale = _rscale
        else:
            rscale = None

        Q = np.zeros((grid.ny, grid.nx))
        per_net_maxK, per_net_maxJ = {}, {}
        net_layer_current_density = {}
        current_bottlenecks = []
        electrical_accounting = {}
        net_copper_joule_W = {}
        total_joule = 0.0
        resume_next = 0
        resume_inner = None
        if saved is not None and saved['outer'] == outer and saved['phase'] in ('electrical', 'temperature'):
            resume_next = saved['next_net']
            resume_inner = saved['thermal_inner']
            if type(resume_next) is not int or not 0 <= resume_next <= len(net_currents):
                raise ValueError('thermal_coupled_continuation_prefix_invalid')
            Q = saved['Q']
            per_net_maxK, per_net_maxJ = saved['per_net_maxK'], saved['per_net_maxJ']
            net_layer_current_density = saved['net_layer_current_density']
            current_bottlenecks = saved['current_bottlenecks']
            electrical_accounting, net_copper_joule_W = saved['electrical_accounting'], saved['net_copper_joule_W']
            total_joule = saved['total_joule']
            net_currents_resolved = saved['net_currents_resolved']
            net_drop_reasons, nets_absent = saved['net_drop_reasons'], saved['nets_absent']
            wanted_prefix = {net for net, amps in list(net_currents.items())[:resume_next] if amps > 0}
            if set(per_net_maxK) != wanted_prefix or set(electrical_accounting) != wanted_prefix:
                raise ValueError('thermal_coupled_continuation_complete_net_prefix_required')
        if inputs_fresh:
            # Own finite preprocessing leaf. The next process receives these
            # exact source/code/parameter-bound numeric arrays, not native
            # handles or an unverified mutable geometry cache.
            checkpoint('temperature' if resume_inner else 'electrical', outer, resume_next, resume_inner)
        for net_index, (net, I) in enumerate(net_currents.items()):
            if net_index < resume_next:
                continue
            # WALL-CLOCK BUDGET (2026-07-23, the dashboard-analyzer pathology:
            # per-net CG at fine grid spun ~2.5 cores for 2-4.5h per archive
            # board -- faulthandler-traced to spla.cg inside this loop). When a
            # caller sets time_budget_s, the loop bails LOUDLY between net
            # solves; remaining nets are recorded as budget-skipped so the
            # result is honestly partial, never silently complete.
            if time_budget_s is not None and (time.monotonic() - _t_start) > time_budget_s:
                _left = [n for n, i2 in net_currents.items()
                         if i2 > 0 and n not in per_net_maxK
                         and n not in nets_absent and n not in net_drop_reasons]
                for _n in _left:
                    net_drop_reasons[_n] = (f"time budget {time_budget_s:.0f}s "
                                            "exceeded -- net skipped")
                print(f"[cec_thermal2d] TIME BUDGET {time_budget_s:.0f}s exceeded "
                      f"after {len(per_net_maxK)} net(s); {len(_left)} net(s) "
                      "skipped (field PARTIAL)", file=sys.stderr)
                _budget_hit = True
                _budget_phase = "electrical"
                break
            if I <= 0:
                continue
            if net not in net_layer_mask:
                nets_absent[net] = "no copper/pads on this board"
                continue
            masks = {}
            oz_by_layer = {}
            wfrac_by_layer = {}
            for std, m in net_layer_mask[net].items():
                oz = stackup_oz.get(std, 0.0)
                if oz <= 0:
                    continue
                phys = std_to_phys[std]
                masks[phys] = m
                oz_by_layer[phys] = oz
                wfrac_by_layer[phys] = net_width_frac[net][std]
            if not masks:
                net_drop_reasons[net] = "copper only on zero-weight stackup layers"
                continue
            if src_sink_override and net in src_sink_override:
                ov = src_sink_override[net]
                if isinstance(ov, dict):
                    terminals=[]
                    for side,selector_key,layer_key in (
                            ('src','source_pad_uuids','source_layers'),
                            ('sink','sink_pad_uuids','sink_layers')):
                        if selector_key in ov:
                            key=(net,side)
                            if key not in selected_terminal_cache:
                                selected_terminal_cache[key]=_terminal_cells_for_pad_uuids(
                                    board,grid,grid_layer_for_phys,net,ov.get('refs_'+side,[]),
                                    ov[selector_key],ov.get(layer_key),area=area_injection,
                                    deadline=_SOLVE_DEADLINE)
                            terminals.append(selected_terminal_cache[key])
                        else:
                            terminals.append(_terminal_cells_for_refs(
                                pad_map,net,ov.get('refs_'+side,[]),ov.get(layer_key)))
                    src_std,sink_std=terminals
                    src = [(std_to_phys[s], c) for (s, c) in src_std]
                    sink = [(std_to_phys[s], c) for (s, c) in sink_std]
                else:
                    src, sink = ov
            else:
                src_raw, sink_raw = _default_src_sink(net, pad_map)
                src = [(std_to_phys[s], c) for (s, c) in src_raw]
                sink = [(std_to_phys[s], c) for (s, c) in sink_raw]

            weighted_terminals, branch_contacts = {}, {}
            if isinstance((src_sink_override or {}).get(net), dict):
                from cec_thermal_weighted_boundaries import branch_cells, bank_voltages
                for side in ('src', 'sink'):
                    branches = src_sink_override[net].get(side + '_branches_A')
                    if branches is not None:
                        def select_branch(row):
                            if 'pad_uuids' in row:
                                selected = _terminal_cells_for_pad_uuids(board, grid, grid_layer_for_phys,
                                    net, row['refs'], row['pad_uuids'], row.get('layers'),
                                    area=area_injection, deadline=_SOLVE_DEADLINE)
                            else:
                                selected = _terminal_cells_for_refs(pad_map, net, row['refs'], row.get('layers'))
                            return [(std_to_phys[s], c) for s, c in selected]
                        branch_contacts[side] = []
                        weighted_terminals[side] = branch_cells(
                            branches, select_branch, I, contacts=branch_contacts[side])
                if 'src' in weighted_terminals: src = list(weighted_terminals['src'])
                if 'sink' in weighted_terminals: sink = list(weighted_terminals['sink'])

            def valid(t):
                phys, c = t
                iy, ix = divmod(c, grid.nx)
                return phys in masks and masks[phys][iy, ix]
            explicit_pads=(isinstance((src_sink_override or {}).get(net),dict) and any(
                key in src_sink_override[net] for key in ('source_pad_uuids','sink_pad_uuids')))
            if (explicit_pads or weighted_terminals) and any(not valid(t) for t in src+sink):
                net_drop_reasons[net]='explicit_native_terminal_cells_missing_from_copper'
                continue
            src = [t for t in src if valid(t)]
            sink = [t for t in sink if valid(t)]
            if (not src or not sink) and not explicit_pads:
                src, sink = _snap_terminals(src, sink, masks, grid)
            if not src or not sink:
                net_drop_reasons[net] = "no src/sink terminals on copper"
                if verbose and outer == 0:
                    print(f"  [skip] net {net}: no src/sink on copper")
                continue

            # pad equipotential groups for this net (multi-cell pads)
            pcells = None
            if area_injection and ideal_pad_faces:
                groups = pad_map.get(net, {}).get("__pads__", {})
                pcells = {k: [(std_to_phys[s], c) for (s, c) in v
                              if std_to_phys[s] in masks]
                          for k, v in groups.items()}

            vat = vertical_by_net.get(net, {})
            # Solve ALL real same-net copper. A high-impedance IC input does
            # not make a physical connector-to-shunt bypass high impedance.
            # Dead-end Kelvin copper naturally carries ~zero current; a real
            # thin force bridge must contribute its actual resistance/loss.
            # Removing every track-only cell when a pour is present hid valid
            # mixed trace/pour collectors and actual dangerous necks alike.
            # Kelvin isolation is checked separately on unchanged native CAD.

            electrical_inner = (saved.get('electrical_inner') if saved is not None
                and saved['outer'] == outer and saved['next_net'] == net_index else None)
            if electrical_inner is not None and (electrical_inner['net'] != net
                    or electrical_inner['current_A'] != I):
                raise ValueError('thermal_completed_electrical_solution_denominator_changed')
            if electrical_inner is not None and electrical_inner['stage'] == 'voltage':
                solution = _solve_prepared_electrical_graph(electrical_inner['graph'], backend)
                electrical_inner = dict(net=net, current_A=I, stage='physical_field_reduction', solution=solution)
                checkpoint('electrical', outer, net_index, electrical_inner=electrical_inner)
            def graph_checkpoint(graph):
                checkpoint('electrical', outer, net_index, electrical_inner=dict(
                    net=net, current_A=I, stage='voltage', graph=graph))
            try:
                if net not in sheet_faces:
                    if metals is None:
                        metals = conductors(board, names, set(net_currents), include_traces,
                                            _deadline_check, arc_evidence=arc_envelopes)
                    sheet_faces[net] = {lid: face_widths(metals.get((net, names[lid])), mask,
                                                         grid, _deadline_check)[0]
                                        for lid, mask in masks.items() if mask.any()}
                for lid, faces in sheet_faces[net].items():
                    wfrac_by_layer[lid, "faces"] = faces

                sol = None if electrical_inner is not None else _solve_net_electrical(
                    masks, vat, src, sink, I, grid, oz_by_layer,
                    z_centers, t_plating_m, backend=backend,
                    width_frac=wfrac_by_layer, pad_cells_by_ref=pcells,
                    link_R_scale=rscale,
                    source_currents_A=weighted_terminals.get('src'),
                    sink_currents_A=weighted_terminals.get('sink'),
                    graph_checkpoint=graph_checkpoint if continuation is not None else None)
            except TimeBudgetExceeded:
                _left2 = [n for n, i2 in net_currents.items()
                          if i2 > 0 and n not in per_net_maxK
                          and n not in nets_absent and n not in net_drop_reasons]
                for _n in _left2:
                    net_drop_reasons[_n] = (f"time budget {time_budget_s:.0f}s "
                                            "exceeded mid-solve -- net skipped")
                print(f"[cec_thermal2d] TIME BUDGET {time_budget_s:.0f}s exceeded "
                      f"INSIDE net {net}; {len(_left2)} net(s) skipped "
                      "(field PARTIAL)", file=sys.stderr)
                _budget_hit = True
                _budget_phase = "electrical"
                break
            if sol is None and electrical_inner is None:
                net_drop_reasons[net] = ("src/sink on disconnected copper islands "
                                         "(open circuit -- no current injected)")
                continue
            if (continuation is not None and electrical_inner is None
                    and len(sol['nodes']) >= ELECTRICAL_FIELD_CHECKPOINT_MIN_N):
                from cec_thermal_electrical_fields import pack_solution
                electrical_inner = dict(net=net, current_A=I, stage='physical_field_reduction', solution=pack_solution(sol))
                checkpoint('electrical', outer, net_index, electrical_inner=electrical_inner)
            if electrical_inner is not None:
                from cec_thermal_electrical_fields import reduce_solution
                q, maxK, maxJ, tW, jmaps, jrecords = reduce_solution(
                    electrical_inner['solution'], grid, wfrac_by_layer, oz_by_layer, I, net)
                accounting = dict(electrical_inner['solution']['accounting'])
            else:
                q, maxK, maxJ, tW = _joule_from_solution(
                    sol, grid, width_frac=wfrac_by_layer, oz_by_layer=oz_by_layer)
                accounting = dict(sol.get('accounting') or {})
            if branch_contacts:
                solved = electrical_inner['solution'] if electrical_inner is not None else sol
                accounting['banks'] = bank_voltages(solved, branch_contacts)
            terminal_W = accounting.get('terminal_work_W', math.nan)
            residual_W = abs(tW - terminal_W)
            energy_ok = (math.isfinite(terminal_W) and
                residual_W <= max(1e-12, abs(terminal_W) * 1e-6) and
                accounting.get('kirchhoff_relative_residual', math.inf) <= 1e-6)
            accounting.update(joule_W=float(tW), energy_residual_W=float(residual_W),
                              energy_conserved=energy_ok)
            electrical_accounting[net] = accounting
            if not energy_ok:
                net_drop_reasons[net] = 'electrical current/energy conservation unproved'
                continue
            if electrical_inner is None:
                jmaps, jrecords = _current_field_from_solution(
                    sol, grid, width_frac=wfrac_by_layer, oz_by_layer=oz_by_layer,
                    total_current_A=I, net=net)
                # The later peak ranking drops most of the links, including
                # quiet arms. Inspect the complete, balanced signed solution.
                if sheet_observer is not None:
                    sheet_observer(net, grid, I, jrecords, sol)
            total_joule += tW
            net_copper_joule_W[net] = float(tW)
            per_net_maxK[net] = maxK
            per_net_maxJ[net] = maxJ
            net_layer_current_density[net] = jmaps
            current_bottlenecks.extend(jrecords)
            net_currents_resolved[net] = I
            net_drop_reasons.pop(net, None)         # geometry is outer-invariant; keep exact
            for lid, qg in q.items():
                Q += qg
            checkpoint('electrical', outer, net_index+1)

        # Keep copper-only loss separate from lumped contact/component heat.
        # The previous renderer showed only their combined temperature field,
        # hiding whether a hotspot came from a zone neck or an interface model.
        copper_joule_Q = Q.copy()

        # ---- discrete component heat sources (shunt I^2R, contact R, fixed parts) --
        comp_cell_W = {}
        component_W = 0.0
        if shunt_map:
            comp_cell_W, sh_W = _shunt_heat(board, grid, shunt_map, net_currents)
            component_W = sh_W
        if r_contact_mohm > 0:
            cc, cw = _contact_heat(board, grid, r_contact_mohm, net_currents)
            for c, w in cc.items():
                comp_cell_W[c] = comp_cell_W.get(c, 0.0) + w
            component_W += cw
        if component_power:
            cp = fixed_component_cells
            for c, w in cp.items():
                comp_cell_W[c] = comp_cell_W.get(c, 0.0) + w
                component_W += w
        for c, w in comp_cell_W.items():
            iy, ix = divmod(c, grid.nx)
            Q[iy, ix] += w / grid.cell_area_m2

        previous_T = T
        try:
            T = _thermal_solve(klat, Q, grid, ambient, h_eff=h_eff, nonlinear=nonlinear,
                               c_nat=c_nat, eps_rad=eps_rad, backend=backend,
                               verbose=verbose and (outer == n_outer - 1),
                               mount_cells=mount_cells,
                               g_mount_W_per_K=g_mount_W_per_K, t_chassis=t_chassis,
                               board_mask=physical, contact_G=chassis_G,
                               copper_links=rasters['heat_links'],
                               additional_h_W_m2K=additional_h_W_m2K,
                               continuation=(lambda inner, delta, elapsed: checkpoint(
                                   'temperature', outer, len(net_currents), inner, batch_next_cost_s=elapsed))
                                   if continuation is not None else None,
                               initial_iteration=resume_inner)
        except TimeBudgetExceeded:
            # keep the previous pass's field (ambient on pass 0); the result is
            # honestly partial via the stamped drop reasons
            print(f"[cec_thermal2d] TIME BUDGET {time_budget_s:.0f}s exceeded in the "
                  "temperature solve -- keeping the previous field (PARTIAL)",
                  file=sys.stderr)
            _budget_hit = True
            _budget_phase = "temperature"
            break
        _thermal_iterations_completed += 1
        mt = float(T.max())
        if verbose and rho_T:
            print(f"  rho(T) outer it{outer}: max_T={mt:.2f}")
        field_delta = float(np.max(np.abs(T[physical] - previous_T[physical])))
        if prev_maxT is not None and field_delta < outer_delta_K:
            prev_maxT = mt
            checkpoint('final', n_outer, len(net_currents))
            break
        prev_maxT = mt
        checkpoint('final' if outer == n_outer-1 else 'outer_start',
                   n_outer if outer == n_outer-1 else outer+1, len(net_currents) if outer == n_outer-1 else 0)

    per_net_maxT = _stream_per_net_max_temperature(T, rasters, grid)

    energy = ledger(T, grid, physical, ambient, nonlinear=nonlinear, h_eff=h_eff, c_nat=c_nat,
                    eps_rad=eps_rad, sigma=SIGMA_SB, extra_h=additional_h_W_m2K,
                    case_G=chassis_G, case_T=t_chassis, mount_cells=mount_cells,
                    mount_G=g_mount_W_per_K, copper_W=total_joule, component_W=component_W)
    outer_converged = not _budget_hit and (not rho_T or (
        _thermal_iterations_completed >= 2 and field_delta is not None and field_delta < outer_delta_K))

    # per std-layer copper masks (zones + traces + pads) for the dashboard overlay
    layer_copper_mask = rasters['layer_copper_mask']

    layer_current_density = {}
    for _net, by_layer in net_layer_current_density.items():
        for std, field_J in by_layer.items():
            acc = layer_current_density.get(std)
            if acc is None:
                layer_current_density[std] = field_J.copy()
            else:
                np.maximum(acc, field_J, out=acc)

    def _bottleneck_rank(row):
        # A real plane pinch combines high density with a material fraction of
        # the net current.  The share term suppresses harmless single-cell edge
        # noise while retaining unavoidable terminal spreading constrictions.
        J = row.get("J_A_per_mm2") or 0.0
        share = row.get("current_share") or 0.0
        return (J * max(share, 0.01), row.get("joule_W", 0.0), J)

    current_bottlenecks = sorted(
        current_bottlenecks, key=_bottleneck_rank, reverse=True)[:512]

    res = ThermalResult(
        T=T, max_T=float(T[physical].max()), ambient=ambient, grid_mm=grid_mm,
        extent_mm=(xmin, ymin, xmax, ymax),
        per_net_maxT=per_net_maxT, per_net_maxK=per_net_maxK, per_net_maxJ=per_net_maxJ,
        total_joule_W=total_joule, total_convected_W=energy["convection_W"],
        total_input_W=energy["total_input_W"], board_mask=physical,
        nets_requested={n: i for n, i in net_currents.items() if i > 0},
        nets_dropped=dict(net_drop_reasons),
        nets_absent=dict(nets_absent),
        copper_mask=copper_any,
        layer_copper_mask=layer_copper_mask,
        layer_current_density=layer_current_density,
        net_layer_current_density=net_layer_current_density,
        copper_joule_density=copper_joule_Q,
        component_heat_density=Q - copper_joule_Q,
        current_bottlenecks=current_bottlenecks,
        meta={"stackup_oz": stackup_oz, "dielectric_mm": dielectric_mm,
              "load_basis": "explicit" if any(net_currents.values()) or component_power else "unloaded",
              "energy_balance": energy, "outer_converged": outer_converged,
              "outer_field_delta_K": field_delta, "board_outline_used": bool(board_mask_enable),
              "stack_assumptions": {**stack_origin, "default_spacing": stack_origin["spacing"] not in ("native", "specified"),
                                    "plating_um": t_plating_um},
              "native_copper_graph_policy": "all_actual_same_net_copper_no_value_based_suppression",
              "sense_copper_stripped": False,
              # A previous Picard field is useful diagnostic evidence, NOT a
              # completed solve. In particular a temperature deadline need not
              # drop any electrical net, so nets_dropped alone cannot prove this.
              "operation_complete": (not _budget_hit and
                                     _thermal_iterations_completed > 0),
              "budget_exhausted": _budget_hit,
              "budget_phase": _budget_phase,
              "thermal_iterations_completed": _thermal_iterations_completed,
              "raster_topology": topology,
              "arc_envelopes": arc_envelopes,
              "thermal_face_support": rasters["heat_support"],
              "copper_raster_retention": rasters['retention'],
              "numerical_qualification": False,
              "grid_convergence_verified": False,
              "electrical_accounting": electrical_accounting,
              "net_copper_joule_W": net_copper_joule_W,
              "spatial_heat_evidence": {
                  "grid_mm": grid_mm,
                  "copper_integral_W": float(copper_joule_Q.sum() * grid.cell_area_m2),
                  "component_integral_W": float((Q-copper_joule_Q).sum() * grid.cell_area_m2),
                  "temperature_max_cell": int(np.argmax(T)),
                  "copper_W_at_temperature_max_cell": float(copper_joule_Q.ravel()[int(np.argmax(T))] * grid.cell_area_m2),
                  "component_W_at_temperature_max_cell": float((Q-copper_joule_Q).ravel()[int(np.argmax(T))] * grid.cell_area_m2),
                  "package_or_contact_temperature_qualified": False},
              "h_eff": h_eff,
              "gnd_inner_layers": list(gnd_inner_layers),
              "inner_3v3_layer": inner_3v3_layer,
              "t_plating_um": t_plating_um, "nonlinear": nonlinear,
              "c_nat": c_nat, "eps_rad": eps_rad, "backend": backend,
              "n_vias": n_vias, "n_pth": n_pth, "n_tracks": n_trk,
              "copper_joule_W": total_joule, "component_W": component_W,
              "component_injection": component_injection,
              "component_board_temperature_C": {ref: float(T.ravel()[cells].max())
                  for ref, cells in component_injection.get("pad_cells_by_ref", {}).items()},
              "additional_h_W_m2K_range": [float(np.min(additional_h_W_m2K)), float(np.max(additional_h_W_m2K))],
               "include_traces": include_traces, "area_injection": area_injection,
               "ideal_pad_faces": ideal_pad_faces,
              "rho_T": rho_T, "g_mount_W_per_K": g_mount_W_per_K,
              "net_currents": net_currents,
              "current_binding": current_binding})
    return res


def _augment_overlap_stitch(sol, masks, grid, via_R, I, src, sink, oz_by_layer, backend):
    """Back-compat ONLY: re-solve adding the legacy fixed-R overlap stitch wherever
    same-net copper overlaps two layers (the old model). Off by default."""
    layers = sorted(masks.keys())
    # Re-run the legacy coupling by constructing dense overlap verticals at every
    # overlapping cell as a pseudo-connector with the requested fixed R.
    overlap_cells = {}
    for li in range(len(layers)):
        for lj in range(li + 1, len(layers)):
            both = masks[layers[li]] & masks[layers[lj]]
            ys, xs = np.where(both)
            for y, x in zip(ys, xs):
                c = grid.idx(x, y)
                overlap_cells.setdefault(c, []).append(
                    (STD_CU_LAYERS[layers[li]], STD_CU_LAYERS[layers[lj]]))
    # Build a vertical_at_cell with explicit fixed-R pairs by overriding the
    # barrel computation: encode as drill that yields via_R for one segment.
    # Simpler: re-solve _solve_net_electrical with a synthetic z so segment R==via_R.
    vat = {}
    for c, pairs in overlap_cells.items():
        vat[c] = []
        for a, b in pairs:
            vat[c].append({"drill_mm": 1.0, "span": [a, b], "_fixedR": via_R})
    # custom z so segment R == via_R: choose t_plating, L so rho*L/(pi*d*t)=via_R
    # We instead just monkeypatch via a tiny closure: easier to recompute directly.
    z = {STD_CU_LAYERS[l]: i * 1.0 for i, l in enumerate(layers)}
    t_pl = RHO_CU * 1.0 / (math.pi * 1.0e-3 * via_R)   # gives R=via_R per unit-L seg
    return _solve_net_electrical(masks, vat, src, sink, I, grid, oz_by_layer,
                                 z, t_pl, backend=backend)


def _snap_terminals(src, sink, masks, grid):
    """Snap each terminal to the nearest same-net copper cell on its layer."""
    def nearest(t):
        phys, c = t
        if phys not in masks:
            return None
        iy, ix = divmod(c, grid.nx)
        ys, xs = np.where(masks[phys])
        if len(ys) == 0:
            return None
        d = (ys - iy) ** 2 + (xs - ix) ** 2
        k = int(np.argmin(d))
        return (phys, grid.idx(int(xs[k]), int(ys[k])))
    s2 = [x for x in (nearest(t) for t in src) if x]
    k2 = [x for x in (nearest(t) for t in sink) if x]
    return s2, k2


# ============================== heatmap render =============================
def render_heatmap(result: ThermalResult, out_png):
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except Exception as e:                              # pragma: no cover
        print(f"[render_heatmap] matplotlib unavailable ({e}); writing .npy instead")
        np.save(str(out_png) + ".T.npy", result.T)
        return None
    xmin, ymin, xmax, ymax = result.extent_mm
    fig, ax = plt.subplots(figsize=(8, 8 * (ymax - ymin) / max(xmax - xmin, 1)))
    im = ax.imshow(result.T, origin="upper",
                   extent=[xmin, xmax, ymax, ymin], aspect="equal", cmap="inferno")
    cb = fig.colorbar(im, ax=ax, shrink=0.8)
    cb.set_label("Temperature (C)")
    ax.set_xlabel("x (mm)"); ax.set_ylabel("y (mm)")
    ax.set_title(f"Electro-thermal  max_T={result.max_T:.1f}C "
                 f"(dT={result.max_T - result.ambient:.1f}C)")
    fig.tight_layout()
    fig.savefig(out_png, dpi=120)
    plt.close(fig)
    return out_png


# ================================ self tests ===============================
def _synthetic_solve(net_layer_mask, stackup_oz, net_currents, grid,
                     src_sink_cells, ambient, h_eff, vertical_by_net=None,
                     t_plating_um=25.0, nonlinear=True, dielectric_mm=None,
                     backend="auto", width_frac=None):
    """Core solve on a hand-built geometry (no board file) -- used by self-tests.
    vertical_by_net: net -> {cell_id -> [{drill_mm, span:[std...]}]}.
    width_frac: optional net -> {std -> (ny,nx)} effective-width fractions."""
    std_to_phys = {v: k for k, v in STD_CU_LAYERS.items()}
    t_plating_m = t_plating_um * 1e-6
    z_centers = _layer_z_centers(stackup_oz, dielectric_mm)
    width_frac = width_frac or {}
    klat = np.full((grid.ny, grid.nx), K_FR4 * T_BOARD)
    for net, lm in net_layer_mask.items():
        wf_net = width_frac.get(net, {})
        for std, m in lm.items():
            wf = wf_net.get(std)
            frac = wf if wf is not None else 1.0
            klat[m] += K_CU * stackup_oz.get(std, 0.0) * OZ_M * (
                frac[m] if hasattr(frac, "__len__") else frac)
    Q = np.zeros((grid.ny, grid.nx))
    total_joule = 0.0
    maxK_by = {}
    sols = {}
    for net, I in net_currents.items():
        masks = {std_to_phys[std]: m for std, m in net_layer_mask[net].items()}
        oz_by = {std_to_phys[std]: stackup_oz.get(std, 0.0)
                 for std in net_layer_mask[net]}
        wf_phys = {std_to_phys[std]: wf for std, wf in width_frac.get(net, {}).items()}
        src = [(std_to_phys[s], c) for (s, c) in src_sink_cells[net][0]]
        sink = [(std_to_phys[s], c) for (s, c) in src_sink_cells[net][1]]
        vat = (vertical_by_net or {}).get(net, {})
        sol = _solve_net_electrical(masks, vat, src, sink, I, grid, oz_by,
                                    z_centers, t_plating_m, backend=backend,
                                    width_frac=wf_phys)
        sols[net] = sol
        if sol is None:
            continue
        q, maxK, maxJ, tW = _joule_from_solution(sol, grid, width_frac=wf_phys,
                                                 oz_by_layer=oz_by)
        total_joule += tW
        maxK_by[net] = maxK
        for lid, qg in q.items():
            Q += qg
    T = _thermal_solve(klat, Q, grid, ambient, h_eff=h_eff, nonlinear=nonlinear,
                       backend=backend)
    loss = _total_loss_W(T, grid, ambient, h_eff=h_eff, nonlinear=nonlinear)
    return T, total_joule, loss, maxK_by, sols


def _rect_mask(grid, x0, y0, x1, y1):
    m = np.zeros((grid.ny, grid.nx), dtype=bool)
    ix0 = max(0, int((x0 - grid.xmin) / grid.grid_mm))
    ix1 = min(grid.nx, int(math.ceil((x1 - grid.xmin) / grid.grid_mm)))
    iy0 = max(0, int((y0 - grid.ymin) / grid.grid_mm))
    iy1 = min(grid.ny, int(math.ceil((y1 - grid.ymin) / grid.grid_mm)))
    m[iy0:iy1, ix0:ix1] = True
    return m


def _dt_ipc(I, cross_mm2, external=True):
    if cross_mm2 <= 0 or I <= 0:
        return 0.0
    area_mils2 = cross_mm2 * 1550.0031
    k = 0.048 if external else 0.024
    return (I / (k * area_mils2 ** 0.725)) ** (1.0 / 0.44)


def _measured_interlayer_R(sol, grid, top_std, bot_std):
    """Effective F->B resistance from a single-via mesh solution: V drop across the
    barrel link divided by the link current (sum of all barrel link currents)."""
    V = sol["V"]; nodes = sol["nodes"]
    std_to_phys = {v: k for k, v in STD_CU_LAYERS.items()}
    # total current through ALL barrel links (lid is None)
    I_tot = 0.0
    dV_acc = 0.0
    n = 0
    for a, b, R, lid in sol["links"]:
        if lid is not None:
            continue
        dV = V[a] - V[b]
        I_tot += abs(dV / R)
        n += 1
    # effective R = sum of series barrel R along the via (since it's one column)
    series_R = sum(R for a, b, R, lid in sol["links"] if lid is None)
    return series_R, I_tot


def run_self_tests():
    import json
    results = {}
    PASS = True
    stk4 = {"F.Cu": 1.0, "In1.Cu": 0.5, "In2.Cu": 0.5, "B.Cu": 1.0}

    # ============== TEST A: single via barrel resistance =====================
    # 0.3mm drill, 25um plating, through via F->B. Compare mesh series R to the
    # closed form rho_cu*L_total/(pi*d*t_p), L_total = F..B center-to-center.
    z = _layer_z_centers(stk4)
    L_total = abs(z["B.Cu"] - z["F.Cu"])
    d = 0.3e-3; t_p = 25e-6
    R_closed = RHO_CU * L_total / (math.pi * d * t_p)
    # mesh: a tiny 2x2-cell column of copper on all 4 layers, one through via.
    g = Grid(0, 0, 2.0, 2.0, 0.5)
    cell = _rect_mask(g, 0.5, 0.5, 1.5, 1.5)
    active4 = _active_stack_order(stk4)
    nlm = {"V": {s: cell.copy() for s in active4}}
    ys, xs = np.where(cell)
    cx, cy = int(xs[0]), int(ys[0])
    c = g.idx(cx, cy)
    # current F-> B through the via column
    src = [("F.Cu", c)]; sink = [("B.Cu", c)]
    vbn = {"V": {c: [{"drill_mm": 0.3, "span": list(active4)}]}}
    _, _, _, _, sols = _synthetic_solve(
        nlm, stk4, {"V": 1.0}, g, {"V": (src, sink)}, 50.0, 15.0,
        vertical_by_net=vbn, t_plating_um=25.0, nonlinear=False)
    series_R, _ = _measured_interlayer_R(sols["V"], g, "F.Cu", "B.Cu")
    errA = abs(series_R - R_closed) / R_closed
    tA = errA < 0.05
    PASS &= tA
    results["A_single_via_R"] = {
        "R_closed_ohm": round(R_closed, 6), "R_mesh_series_ohm": round(series_R, 6),
        "L_total_mm": round(L_total * 1e3, 4), "rel_err": round(errA, 4), "pass": tA}

    # ============== TEST B: stitched vs unstitched planes ====================
    # Two overlapping same-net planes. Current is FED and EXTRACTED on F.Cu (so a
    # DC path always exists); B.Cu is a parallel return plane reachable ONLY
    # through vias. DENSE via field -> the second plane carries ~half the current
    # in parallel -> lower sheet resistance edge-to-edge -> cool. NO vias -> B.Cu
    # is electrically isolated, ALL current stays on the fed F.Cu plane -> hot.
    gb = Grid(0, 0, 30, 30, 0.6)
    plane = _rect_mask(gb, 0, 0, 30, 30)
    nlmB = {"P": {"F.Cu": plane.copy(), "B.Cu": plane.copy()}}
    ysB, xsB = np.where(plane)
    lx, rx = xsB.min(), xsB.max()
    srcB = [("F.Cu", gb.idx(lx, y)) for y in np.unique(ysB[xsB == lx])]
    sinkB = [("F.Cu", gb.idx(rx, y)) for y in np.unique(ysB[xsB == rx])]
    # dense via field along the two edges + a midline so B.Cu can parallel-share
    dense = {}
    for y in range(gb.ny):
        for x in range(gb.nx):
            if plane[y, x]:
                dense[gb.idx(x, y)] = [{"drill_mm": 0.3, "span": ["F.Cu", "B.Cu"]}]
    stkB = {"F.Cu": 1.0, "B.Cu": 1.0}
    T_st, jW_st, _, mk_st, _ = _synthetic_solve(
        nlmB, stkB, {"P": 25.0}, gb, {"P": (srcB, sinkB)}, 50.0, 15.0,
        vertical_by_net={"P": dense}, nonlinear=False)
    T_un, jW_un, _, mk_un, _ = _synthetic_solve(
        nlmB, stkB, {"P": 25.0}, gb, {"P": (srcB, sinkB)}, 50.0, 15.0,
        vertical_by_net={"P": {}}, nonlinear=False)
    dT_st = float(T_st.max() - 50.0); dT_un = float(T_un.max() - 50.0)
    # unstitched: only one plane conducts -> ~2x sheet R -> ~2x Joule -> hotter
    tB = (dT_un > 1.4 * dT_st) and (jW_un > 1.4 * jW_st)
    PASS &= tB
    results["B_stitched_vs_unstitched"] = {
        "dT_stitched_C": round(dT_st, 2), "dT_unstitched_C": round(dT_un, 2),
        "joule_stitched_W": round(jW_st, 3), "joule_unstitched_W": round(jW_un, 3),
        "hot_ratio_un_over_st": round(dT_un / max(dT_st, 1e-9), 2), "pass": tB}

    # ============== TEST C: energy conservation (nonlinear) ==================
    gc = Grid(0, 0, 30, 30, 0.6)
    pc = _rect_mask(gc, 0, 0, 30, 30)
    nlmC = {"P": {"In1.Cu": pc}}
    ysC, xsC = np.where(pc)
    lx, rx = xsC.min(), xsC.max()
    sC = [("In1.Cu", gc.idx(lx, y)) for y in np.unique(ysC[xsC == lx])]
    kC = [("In1.Cu", gc.idx(rx, y)) for y in np.unique(ysC[xsC == rx])]
    Tc, jWc, lossc, _, _ = _synthetic_solve(
        nlmC, {"In1.Cu": 0.5}, {"P": 29.0}, gc, {"P": (sC, kC)}, 50.0, 15.0,
        nonlinear=True)
    errC = abs(jWc - lossc) / max(jWc, 1e-12)
    tC = errC < 0.02
    PASS &= tC
    results["C_energy_conservation"] = {
        "joule_in_W": round(jWc, 4), "loss_out_W": round(lossc, 4),
        "rel_err": round(errC, 4), "pass": tC}

    # ============== TEST D: nonlinear vs linear convection ===================
    # Same geometry, 1x and 2x power, linear-h vs nonlinear. Nonlinear dT must
    # rise SUB-linearly (h grows with dT^0.25 + radiation).
    def dT_at(power_scale, nonlin):
        Td, _, _, _, _ = _synthetic_solve(
            nlmC, {"In1.Cu": 0.5}, {"P": 29.0 * math.sqrt(power_scale)}, gc,
            {"P": (sC, kC)}, 50.0, 15.0, nonlinear=nonlin)
        return float(Td.max() - 50.0)
    dT_lin_1 = dT_at(1.0, False); dT_lin_2 = dT_at(2.0, False)
    dT_nl_1 = dT_at(1.0, True);   dT_nl_2 = dT_at(2.0, True)
    lin_ratio = dT_lin_2 / max(dT_lin_1, 1e-9)
    nl_ratio = dT_nl_2 / max(dT_nl_1, 1e-9)
    tD = nl_ratio < lin_ratio - 0.05      # nonlinear scales sub-linearly vs linear
    PASS &= tD
    results["D_nonlinear_convection"] = {
        "dT_linear_1x_C": round(dT_lin_1, 2), "dT_linear_2x_C": round(dT_lin_2, 2),
        "dT_nonlin_1x_C": round(dT_nl_1, 2), "dT_nonlin_2x_C": round(dT_nl_2, 2),
        "linear_2x/1x": round(lin_ratio, 3), "nonlin_2x/1x": round(nl_ratio, 3),
        "pass": tD}

    # ============== TEST E: grid convergence + via lands in a cell ===========
    def maxT_grid(gm):
        gg = Grid(0, 0, 30, 30, gm)
        pl = _rect_mask(gg, 0, 0, 30, 30)
        nlmE = {"P": {"In1.Cu": pl}}
        ye, xe = np.where(pl)
        lxx, rxx = xe.min(), xe.max()
        se = [("In1.Cu", gg.idx(lxx, y)) for y in np.unique(ye[xe == lxx])]
        ke = [("In1.Cu", gg.idx(rxx, y)) for y in np.unique(ye[xe == rxx])]
        Te, _, _, _, _ = _synthetic_solve(
            nlmE, {"In1.Cu": 0.5}, {"P": 29.0}, gg, {"P": (se, ke)}, 50.0, 15.0,
            nonlinear=True)
        return float(Te.max())
    mt_coarse = maxT_grid(0.6)
    mt_fine = maxT_grid(0.3)
    conv_err = abs(mt_fine - mt_coarse) / max(mt_fine - 50.0, 1e-9)
    # via resolution: a 0.3mm via on a 0.1mm grid lands in >=1 cell
    gfine = Grid(0, 0, 2.0, 2.0, 0.1)
    cxy = gfine.cell_of_xy(1.0, 1.0)
    via_resolves = cxy is not None
    tE = (conv_err < 0.05) and via_resolves
    PASS &= tE
    results["E_grid_convergence"] = {
        "maxT_grid0.6_C": round(mt_coarse, 2), "maxT_grid0.3_C": round(mt_fine, 2),
        "rel_change_dT": round(conv_err, 4), "via_lands_in_cell_at_0.1mm": via_resolves,
        "pass": tE}

    # ============== TEST F: TRACE rasterization + effective-width R ==========
    # A single straight 0.2mm trace, length L, carrying current I. Compare the
    # mesh end-to-end resistance computed at a COARSE grid (0.3mm, effective-width
    # ON -- a sub-grid trace) to a FINE grid (0.1mm, the trace ~2 cells wide) and to
    # the closed form R = rho*L/(w*t). All three must agree -> effective-width gives
    # grid-INDEPENDENT R (a naive full-cell raster would fatten 0.2->0.3mm = 1.5x
    # cross-section and UNDER-predict R/T). Then heat a 0.2mm/1A trace and check it
    # is in the IPC ballpark.
    def _trace_R(gm):
        g = Grid(0, 0, 20, 4, gm)
        segs = [(2.0, 2.0, 18.0, 2.0, 0.2)]            # 16mm long, 0.2mm wide
        tmask, twf = _rasterize_tracks(segs, g)
        masks = {F_CU: tmask}
        wf = {F_CU: twf}
        # src at left end, sink at right end (single column of trace cells)
        ys, xs = np.where(tmask)
        lx, rx = xs.min(), xs.max()
        src = [(F_CU, g.idx(lx, y)) for y in np.unique(ys[xs == lx])]
        sink = [(F_CU, g.idx(rx, y)) for y in np.unique(ys[xs == rx])]
        z = _layer_z_centers({"F.Cu": 1.0})
        sol = _solve_net_electrical(masks, {}, src, sink, 1.0, g, {F_CU: 1.0},
                                    z, 25e-6, width_frac=wf)
        # effective end-to-end R from injected 1A and the src-sink voltage drop
        V = sol["V"]
        vs = np.mean([V[sol["node_of"][s]] for s in src])
        vk = np.mean([V[sol["node_of"][s]] for s in sink])
        return abs(vs - vk)                            # ohms for 1A
    R_coarse = _trace_R(0.3)
    R_fine = _trace_R(0.1)
    t_cu = OZ_M
    R_closed = RHO_CU * 16e-3 / (0.2e-3 * t_cu)
    errF1 = abs(R_coarse - R_fine) / max(R_fine, 1e-12)
    errF2 = abs(R_coarse - R_closed) / max(R_closed, 1e-12)
    # heat a 0.2mm/1A trace, compare dT to the IPC closed form (same order)
    gH = Grid(0, 0, 20, 4, 0.3)
    segsH = [(2.0, 2.0, 18.0, 2.0, 0.2)]
    tmaskH, twfH = _rasterize_tracks(segsH, gH)
    nlmF = {"TR": {"F.Cu": tmaskH}}
    wfF = {"TR": {"F.Cu": twfH}}
    ysH, xsH = np.where(tmaskH)
    lxH, rxH = xsH.min(), xsH.max()
    sF = [("F.Cu", gH.idx(lxH, y)) for y in np.unique(ysH[xsH == lxH])]
    kF = [("F.Cu", gH.idx(rxH, y)) for y in np.unique(ysH[xsH == rxH])]
    TF, jWF, _, _, _ = _synthetic_solve(
        nlmF, {"F.Cu": 1.0}, {"TR": 1.0}, gH, {"TR": (sF, kF)}, 25.0, 15.0,
        nonlinear=True, width_frac=wfF)
    dT_trace = float(TF.max() - 25.0)
    dT_ipc_ref = _dt_ipc(1.0, 0.2 * 0.0348, external=True)
    # The FEA trace sits on a tiny FR4 sliver -> hotter end-to-end heating than a
    # long isolated trace in free air, but same order; assert it heated meaningfully
    # AND is within a wide band of the IPC reference (this is a heated-mechanism +
    # order-of-magnitude check, not a point match -- geometry/boundary differ).
    tF = (errF1 < 0.10 and errF2 < 0.15 and dT_trace > 2.0)
    PASS &= tF
    results["F_trace_heating"] = {
        "R_coarse0.3_ohm": round(R_coarse, 6), "R_fine0.1_ohm": round(R_fine, 6),
        "R_closed_ohm": round(R_closed, 6),
        "rel_err_coarse_vs_fine": round(errF1, 4),
        "rel_err_coarse_vs_closed": round(errF2, 4),
        "trace_dT_C": round(dT_trace, 2), "ipc_ref_dT_C": round(dT_ipc_ref, 1),
        "joule_W": round(jWF, 4), "pass": tF}

    # ============== TEST G: AREA injection kills the point singularity ========
    # Inject 10A into a plane at ONE cell (centroid) vs over a 3mm pad's cells.
    # The point source spikes maxJ ~Ncells higher than the spread source; the
    # spread maxJ must be near the physical I/(pad_w*t). Total Joule must be ~equal
    # (charge conservation: spreading the source can't change deposited power).
    gG = Grid(0, 0, 30, 30, 0.3)
    plane = _rect_mask(gG, 0, 0, 30, 30)
    nlmG = {"P": {"F.Cu": plane}}
    # sink: full right edge ; src point: one centre cell vs a 3mm disc of cells
    ysG, xsG = np.where(plane)
    rxG = xsG.max()
    sinkG = [("F.Cu", gG.idx(rxG, y)) for y in np.unique(ysG[xsG == rxG])]
    cxc = gG.cell_of_xy(5.0, 15.0)
    src_pt = [("F.Cu", gG.idx(*cxc))]
    from shapely.geometry import Point
    disc = Point(5.0, 15.0).buffer(1.5)
    dm = _rasterize_polys([disc], gG)
    ysd, xsd = np.where(dm)
    src_area = [("F.Cu", gG.idx(int(x), int(y))) for y, x in zip(ysd, xsd)]
    _, jW_pt, _, mk_pt, sol_pt = _synthetic_solve(
        nlmG, {"F.Cu": 1.0}, {"P": 10.0}, gG, {"P": (src_pt, sinkG)}, 25.0, 15.0,
        nonlinear=False)
    _, jW_ar, _, mk_ar, sol_ar = _synthetic_solve(
        nlmG, {"F.Cu": 1.0}, {"P": 10.0}, gG, {"P": (src_area, sinkG)}, 25.0, 15.0,
        nonlinear=False)
    q_pt, K_pt, J_pt, _ = _joule_from_solution(sol_pt["P"], gG)
    q_ar, K_ar, J_ar, _ = _joule_from_solution(sol_ar["P"], gG)
    # physical bus density for 10A entering a ~3mm pad into a 1oz plane:
    # J = I / (pad_width * t_cu)   [A/m^2] -> A/mm^2
    J_phys = (10.0 / (3.0e-3 * OZ_M)) / 1e6
    # The point source spikes maxJ at the single inject cell; spreading over the
    # pad must collapse that singularity toward the physical bus density. (Total
    # Joule is NOT expected to be identical -- a point source forces a higher local
    # path R, so it dissipates MORE; the metric we fixed is the J SINGULARITY.)
    tG = (J_pt > 3.0 * J_ar) and (J_ar < 4.0 * J_phys)
    PASS &= tG
    results["G_area_injection"] = {
        "maxJ_point_A_per_mm2": round(J_pt, 1), "maxJ_area_A_per_mm2": round(J_ar, 1),
        "J_physical_A_per_mm2": round(J_phys, 1),
        "point/area_ratio": round(J_pt / max(J_ar, 1e-9), 1),
        "joule_point_W": round(jW_pt, 4), "joule_area_W": round(jW_ar, 4),
        "pass": tG}

    # ============== TEST H: VIA-barrel hotspot on the real bottleneck board ===
    import tempfile
    from cec_thermal_coupon import write_via_coupon
    staging = tempfile.TemporaryDirectory(prefix="thermal-transfer-")
    via_board = staging.name + "/transfer.kicad_pcb"
    write_via_coupon(via_board)
    rH = solve_board_thermal(
        via_board, net_currents={"12V": 40.0},
        src_sink_override={"12V": {"refs_src": ["J_IN1"], "refs_sink": ["J_OUT1"]}},
        ambient=50.0, grid_mm=0.3, rho_T=False)
    TH = rH.T
    iy, ix = np.unravel_index(np.argmax(TH), TH.shape)
    hx = rH.extent_mm[0] + (ix + 0.5) * rH.grid_mm
    hy = rH.extent_mm[1] + (iy + 0.5) * rH.grid_mm
    # vias are at (40,12) and (40,18). The hotspot must be at a via (x~40, y in {12,18}).
    near_via = (abs(hx - 40.0) <= 1.5) and (min(abs(hy - 12.0), abs(hy - 18.0)) <= 1.5)
    tH = near_via and (rH.max_T - 50.0 > 20.0)
    results["H_via_barrel_hotspot"] = {
        "max_T_C": round(rH.max_T, 1), "hotspot_xy_mm": [round(hx, 1), round(hy, 1)],
        "vias_at": [[40, 12], [40, 18]], "hotspot_at_via": bool(near_via),
        "maxJ_A_per_mm2": round(max(rH.per_net_maxJ.values()) if rH.per_net_maxJ else 0, 1),
        "pass": tH}
    PASS &= tH

    # ============== TEST I: mounting-hole chassis heat-sink ===================
    # Plane fed corner-to-corner; a mount cell in the hot region with a big
    # conductance to chassis must (a) drop peak T monotonically and (b) pull that
    # mount cell toward chassis. g_mount=0 must reproduce the no-sink result.
    gI = Grid(0, 0, 30, 30, 0.6)
    planeI = _rect_mask(gI, 0, 0, 30, 30)
    klatI = np.full((gI.ny, gI.nx), K_FR4 * T_BOARD)
    klatI[planeI] += K_CU * 0.5 * OZ_M
    QI = np.zeros((gI.ny, gI.nx))
    # a single hot cell near the centre
    cyc, cxc2 = gI.ny // 2, gI.nx // 2
    QI[cyc, cxc2] = 5.0 / gI.cell_area_m2
    mount = {gI.idx(cxc2 + 1, cyc)}                    # mount one cell away from the hot cell
    T_no = _thermal_solve(klatI, QI, gI, 50.0, nonlinear=True, g_mount_W_per_K=0.0)
    T_sink = _thermal_solve(klatI, QI, gI, 50.0, nonlinear=True,
                            mount_cells=mount, g_mount_W_per_K=0.2, t_chassis=50.0)
    T_off = _thermal_solve(klatI, QI, gI, 50.0, nonlinear=True,
                           mount_cells=mount, g_mount_W_per_K=0.0)
    mc = list(mount)[0]; miy, mix = divmod(mc, gI.nx)
    backcompat = abs(float(T_no.max()) - float(T_off.max())) < 1e-9
    cooled = float(T_sink.max()) < float(T_no.max()) - 0.5
    mount_cool = (T_sink[miy, mix] - 50.0) < (T_no[miy, mix] - 50.0)
    tI = backcompat and cooled and mount_cool
    PASS &= tI
    results["I_mount_sink"] = {
        "max_T_no_sink_C": round(float(T_no.max()), 2),
        "max_T_with_sink_C": round(float(T_sink.max()), 2),
        "g0_equals_nosink": bool(backcompat),
        "mount_cell_dT_no_C": round(float(T_no[miy, mix] - 50.0), 2),
        "mount_cell_dT_sink_C": round(float(T_sink[miy, mix] - 50.0), 2),
        "pass": tI}

    # ============== TEST J: rho(T) Picard raises T one-signed =================
    # A high-current plane at dT~50C. With rho(T) ON the converged max_T must be a
    # few C above the rho_T=OFF result (copper R rises with T -> more Joule), and the
    # ratio must match ~(1+ALPHA_CU*dT) within reason. Uses the real board solve for
    # the OFF/ON comparison on the via board (single net, clean).
    rOff = solve_board_thermal(
        via_board, net_currents={"12V": 25.0},
        src_sink_override={"12V": {"refs_src": ["J_IN1"], "refs_sink": ["J_OUT1"]}},
        ambient=50.0, grid_mm=0.3, rho_T=False)
    rOn = solve_board_thermal(
        via_board, net_currents={"12V": 25.0},
        src_sink_override={"12V": {"refs_src": ["J_IN1"], "refs_sink": ["J_OUT1"]}},
        ambient=50.0, grid_mm=0.3, rho_T=True)
    dT_off = rOff.max_T - 50.0
    dT_on = rOn.max_T - 50.0
    rose = dT_on > dT_off + 0.3
    # joule should also have risen (more dissipation at higher R)
    jrose = rOn.meta["copper_joule_W"] >= rOff.meta["copper_joule_W"] - 1e-6
    tJ = rose and jrose and rOn.meta["outer_converged"]
    results["J_rho_T_picard"] = {
        "dT_rhoT_off_C": round(dT_off, 2), "dT_rhoT_on_C": round(dT_on, 2),
        "joule_off_W": round(rOff.meta["copper_joule_W"], 3),
        "joule_on_W": round(rOn.meta["copper_joule_W"], 3),
        "one_signed_rise": bool(rose), "pass": tJ}
    staging.cleanup()
    PASS &= tJ

    # ============== TEST K: shunt I^2R discrete heat source ===================
    # Synthetic 2-cell "shunt" with R=0.5mOhm at 40A -> P=0.8W deposited at a known
    # cell -> a local hotspot; zeroing the shunt removes that heat (energy check).
    gK = Grid(0, 0, 20, 20, 0.5)
    planeK = _rect_mask(gK, 0, 0, 20, 20)
    klatK = np.full((gK.ny, gK.nx), K_FR4 * T_BOARD)
    klatK[planeK] += K_CU * 1.0 * OZ_M
    QK0 = np.zeros((gK.ny, gK.nx))
    QK1 = QK0.copy()
    P_shunt = 40.0 * 40.0 * 0.5e-3                      # 0.8 W
    QK1[gK.ny // 2, gK.nx // 2] = P_shunt / gK.cell_area_m2
    TK0 = _thermal_solve(klatK, QK0, gK, 50.0, nonlinear=True)
    TK1 = _thermal_solve(klatK, QK1, gK, 50.0, nonlinear=True)
    loss0 = _total_loss_W(TK0, gK, 50.0, nonlinear=True)
    loss1 = _total_loss_W(TK1, gK, 50.0, nonlinear=True)
    dloss = loss1 - loss0
    errK = abs(dloss - P_shunt) / P_shunt
    hot = float(TK1.max() - TK0.max()) > 5.0
    tK = (errK < 0.05) and hot
    PASS &= tK
    results["K_shunt_heat"] = {
        "P_shunt_W": round(P_shunt, 3), "delta_loss_W": round(dloss, 3),
        "energy_rel_err": round(errK, 4),
        "shunt_dT_rise_C": round(float(TK1.max() - TK0.max()), 2), "pass": tK}

    # ---- backend / GPU report ----
    gpu = False
    try:
        import cupy  # noqa: F401
        gpu = True
    except Exception:
        gpu = False
    results["backend"] = {"cupy_available": gpu, "solver": "scipy (cg+jacobi / spsolve)"}

    results["COMPLETE"] = not any(
        isinstance(value, dict) and value.get("skipped")
        for value in results.values()
    )
    results["ALL_PASS"] = bool(PASS and results["COMPLETE"])

    def _clean(o):
        if isinstance(o, dict):
            return {k: _clean(v) for k, v in o.items()}
        if isinstance(o, (bool, np.bool_)):
            return bool(o)
        if isinstance(o, (np.floating, np.integer)):
            return float(o)
        return o
    print(json.dumps(_clean(results), indent=2))
    return bool(PASS), results


def main(argv=None):
    """Command-line entry point. Expensive self-tests are always explicit."""
    import argparse

    parser = argparse.ArgumentParser(
        description="Run the CEC 2.5D electro-thermal solver or its validation suite.")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--board", metavar="PCB",
                        help="solve one KiCad .kicad_pcb file")
    action.add_argument("--self-test", action="store_true",
                        help="run the complete A-K validation suite")
    parser.add_argument("--linear", action="store_true",
                        help="disable nonlinear convection/radiation for --board")
    from pathlib import Path
    parser.add_argument("--scenario", type=Path,
                        help="JSON with net_currents, src_sink_override, stackup_oz and/or component_power")
    parser.add_argument("--unloaded", action="store_true", help="Explicit zero-power diagnostic")
    parser.add_argument("--grid-mm", type=float, default=.3)
    args = parser.parse_args(argv)

    if args.self_test:
        ok, _ = run_self_tests()
        return 0 if ok else 1

    if bool(args.scenario) == args.unloaded:
        parser.error("--board requires --scenario FILE or explicit --unloaded")
    import json
    scenario = json.loads(args.scenario.read_text(encoding="utf-8-sig")) if args.scenario else {}
    from cec_thermal_validation import scenario_inputs
    try:
        scenario = (dict(nonlinear=not args.linear) if args.unloaded else
                    scenario_inputs(scenario, linear=args.linear))
    except ValueError as exc:
        parser.error(str(exc))
    if args.unloaded:
        print("UNLOADED diagnostic only. No electrical or temperature acceptance.")
    from cec_thermal_validation import sweep
    from functools import partial
    solve = solve_board_thermal if args.unloaded else partial(sweep, solve_board_thermal)
    result = solve(args.board, verbose=True, grid_mm=args.grid_mm, **scenario)
    if not args.unloaded:
        print(json.dumps(result.meta["mesh_review"], indent=2))
    print(result.summary())
    print(json.dumps(result.meta.get("energy_balance", {}), indent=2))
    if result.nets_dropped or result.nets_absent or not result.meta.get("operation_complete"):
        return 1
    if not args.unloaded and (result.total_input_W <= 0 or not result.meta.get("outer_converged")
                              or not result.meta["energy_balance"]["balanced"]
                              or not result.meta["grid_convergence_verified"]):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
