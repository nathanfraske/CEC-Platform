"""Same-leg fold screening and quasi-TEM loaded-line sensitivity for native bus paths."""

import math
from collections import defaultdict
from functools import lru_cache

import numpy as np
from scipy.spatial import cKDTree


def native_path(tracks, walk):
    """Preserve the actual direction of travel, including reversed arcs and tap splits."""

    def xy(p):
        return (p.x / 1e6, p.y / 1e6)

    result = []
    for start, edge in walk:
        base = dict(mm=edge.mm, ps=edge.ps, uid=edge.uid, layer=edge.layer)
        if not edge.uid or edge.layer == "barrel":
            if edge.ps:
                result.append(dict(base, ps=edge.ps))
            continue
        t = tracks[edge.uid]
        a, b = xy(t.GetStart()), xy(t.GetEnd())
        x, y = tuple(np.array(start[1:]) / 1000), tuple(np.array(edge.end[1:]) / 1000)
        if math.dist(a, x) > math.dist(b, x):
            a, b = b, a
        # Graph stations use micrometres, but unsplit landings have native coordinates.
        if math.dist(a, x) > 0.00071:
            a = x
        if math.dist(b, y) > 0.00071:
            b = y
        if edge.interval_nm is not None:
            a, b = (tuple(float(v) / 1e6 for v in point) for point in edge.interval_nm)
        mid = xy(t.GetMid()) if t.GetClass() == "PCB_ARC" else None
        result.append(dict(base, a=a, b=b, mid=mid, width=t.GetWidth() / 1e6))
    return result


def _sample(s, step):
    a, b = np.array(s["a"]), np.array(s["b"])
    n = max(1, math.ceil(s["mm"] / step))
    mid = s.get("mid")
    if mid is None:
        return np.linspace(a, b, n + 1)
    m = np.array(mid)
    ab = np.array([m - a, b - a])
    if abs(np.linalg.det(ab)) < 1e-14:
        return np.linspace(a, b, n + 1)
    c = a + np.linalg.solve(2 * ab, (ab * ab).sum(axis=1))
    u, w, v = np.arctan2(*((np.array([a, m, b]) - c).T[::-1]))
    sweep = (v - u) % math.tau
    if (w - u) % math.tau > sweep:
        sweep -= math.tau
    angle = np.linspace(u, u + sweep, 1 + max(n, math.ceil(abs(sweep) / 0.10)))
    return c + np.linalg.norm(a - c) * np.stack((np.cos(angle), np.sin(angle)), axis=1)


def mesh(spans, step):
    """Subdivide physical station intervals. Keep access and barrel delays in series."""
    parts = []
    for idx, s in enumerate(spans):
        if s["ps"] <= 0:
            continue
        if "a" not in s:
            # A lumped access has no projected fold area.
            n = max(1, math.ceil(s["ps"] / (step * 6)))
            parts.append(np.tile([idx, 0.0, 0.0, 0.0, 0.0, 0.0, s["ps"] / n, 0.0], (n, 1)))
            continue
        pts = _sample(s, step)
        d = np.diff(pts, axis=0)
        lengths = np.linalg.norm(d, axis=1)
        if np.any(lengths <= 0):
            raise ValueError("Degenerate planar fold span")
        n = len(d)
        parts.append(
            np.column_stack(
                (
                    np.full(n, idx),
                    (pts[1:] + pts[:-1]) / 2,
                    d / lengths[:, None],
                    np.tile([s["mm"] / n, s["ps"] / n, s["width"]], (n, 1)),
                )
            )
        )
    return np.vstack(parts) if parts else np.empty((0, 8))


def overlaps(spans, cells, ratio, angle):
    """Common projected length of nonlocal station cells. Never couple a pair's other net."""
    if not len(cells):
        return []
    idx = cells[:, 0].astype(int)
    coords = cells[:, 1:3]
    axes = cells[:, 3:5]
    length = cells[:, 5]
    w = cells[:, 7]
    along = length.cumsum() - length / 2
    layers = np.array([s["layer"] for s in spans])[idx]
    radius = length.max() + w.max() * (ratio + 1)
    i, j = cKDTree(coords).query_pairs(radius, output_type="ndarray").T
    dot = (axes[i] * axes[j]).sum(axis=1)
    orient = np.where(dot < 0, -1, 1)
    keep = (
        (w[i] > 0)
        & (w[j] > 0)
        & (layers[i] == layers[j])
        & (abs(dot) >= math.cos(math.radians(angle)))
    )
    i, j, o = i[keep], j[keep], orient[keep]
    bis = axes[i] + axes[j] * o[:, None]
    bis /= np.linalg.norm(bis, axis=1)[:, None]
    delta = coords[j] - coords[i]
    separation = np.abs((delta * bis[:, ::-1] * [-1, 1]).sum(axis=1))
    gap = separation - (w[i] + w[j]) / 2
    center = (delta * bis).sum(axis=1)
    ri = length[i] * abs((axes[i] * bis).sum(axis=1)) / 2
    rj = length[j] * abs((axes[j] * bis).sum(axis=1)) / 2
    overlap = np.minimum(ri, center + rj) - np.maximum(-ri, center - rj)
    # Remove the local neighbours of the same bend and micron-scale graph roundoff.
    keep = (
        (overlap > 1e-7)
        & (gap <= ratio * np.maximum(w[i], w[j]))
        & ((along[j] - along[i]) > np.maximum(1.2 * separation, 1.5 * np.maximum(w[i], w[j])))
    )
    # Two semicircular ends can have many mutually aligned tangents. Do not
    # assign the same piece of copper more than once to the same side.
    # Allocate both members together, nearest first, so a third strip
    # behind a closer one cannot halve the first neighbour's interaction.
    ci, cj = i[keep], j[keep]
    sign = np.sign((delta[keep] * bis[keep, ::-1] * [-1, 1]).sum(axis=1))
    side_i = 2 * ci + (sign > 0)
    side_j = 2 * cj + (-sign * o[keep] > 0)
    request = overlap[keep]
    remaining = np.repeat(length, 2)
    granted = np.zeros_like(request)
    for k in np.lexsort((-request, np.round(gap[keep], 5))):
        u, v = side_i[k], side_j[k]
        grant = min(remaining[u], remaining[v], request[k])
        remaining[u] -= grant
        remaining[v] -= grant
        granted[k] = grant
    return [
        (int(a), int(b), int(d), float(g), float(dx))
        for a, b, d, g, dx in zip(ci, cj, o[keep], gap[keep], granted)
        if dx > 1.0e-9
    ]


def _positive(policy, key, default):
    v = float(policy.get(key, default))
    if not math.isfinite(v) or v <= 0:
        raise ValueError("Expected positive finite " + key)
    return v


def _summary(spans, cells, pairs):
    from shapely import LineString
    from shapely.ops import nearest_points

    @lru_cache(None)
    def centerline(index):
        s = spans[index]
        if s.get("mid") is None:
            return LineString([s["a"], s["b"]])
        return LineString(_sample(s, 0.001))

    groups = defaultdict(list)
    for i, j, d, g, dx in pairs:
        groups[int(cells[i, 0]), int(cells[j, 0]), d].append((g, dx, i, j))
    rows = []
    stations = np.r_[0.0, np.cumsum([s["mm"] for s in spans])]
    for (a, b, d), hits in groups.items():
        g, _, i, j = min(hits)
        witness = {}
        if a != b:
            p, q = nearest_points(centerline(a), centerline(b))
            # A short straight can split a single smooth arc into two
            # primitives. The ends of that link are not a remote fold.
            along = stations[b] + centerline(b).project(q) - stations[a] - centerline(a).project(p)
            if (
                p.distance(q) > 1e-6
                and along
                > max(1.2 * p.distance(q), 1.5 * max(spans[a]["width"], spans[b]["width"]))
                and min(math.dist(spans[a][x], spans[b][y]) for x in ("a", "b") for y in ("a", "b"))
                > 0.002
            ):
                witness = dict(
                    primitive_gap_mm=p.distance(q) - (spans[a]["width"] + spans[b]["width"]) / 2,
                    primitive_centers_mm=[[p.x, p.y], [q.x, q.y]],
                )
        rows.append(
            dict(
                layer=spans[a]["layer"],
                uids=[spans[t].get("uid") for t in [a, b]],
                widths_mm=[spans[t]["width"] for t in [a, b]],
                parallel_mm=sum(h[1] for h in hits),
                min_edge_gap_mm=g,
                direction="counter" if d < 0 else "co",
                closest_cells_mm=cells[[i, j], 1:3].tolist(),
                **witness,
            )
        )
    return sorted(rows, key=lambda x: -x["parallel_mm"])


def _coverage(cells, pairs):
    by_pair = defaultdict(float)
    for i, j, d, _, length in pairs:
        by_pair[int(cells[i, 0]), int(cells[j, 0]), d] += length
    return by_pair


def assess(spans, policy):
    if not isinstance(policy, dict):
        raise ValueError("self_coupling requires a settings object")
    ratio = _positive(policy, "gap_widths", 3)
    angle = _positive(policy, "parallel_deg", 15)
    if angle >= 90:
        raise ValueError("parallel_deg must be below 90")
    ds = _positive(policy, "station_mm", 0.08)
    cells = mesh(spans, ds)
    pairs = overlaps(spans, cells, ratio, angle)
    fine_cells = mesh(spans, ds / 2)
    fine_pairs = overlaps(spans, fine_cells, ratio, angle)
    a, b = _coverage(cells, pairs), _coverage(fine_cells, fine_pairs)
    delta = sum(abs(a.get(k, 0) - b.get(k, 0)) for k in set(a) | set(b))
    tolerance = max(ds / 2, _positive(policy, "coverage_fraction", 0.05) * sum(b.values()))
    stable = bool(pairs) == bool(fine_pairs) and delta <= tolerance
    geometry = (
        _summary(spans, fine_cells, fine_pairs) if fine_pairs else _summary(spans, cells, pairs)
    )
    floor = _positive(policy, "min_fold_gap_mm", 0.10)
    tight = [
        i for i, x in enumerate(geometry) if x.get("primitive_gap_mm", x["min_edge_gap_mm"]) < floor
    ]
    row = dict(
        status="review" if pairs or fine_pairs else "no_close_parallel_spans",
        coverage_change_mm=delta,
        coverage_tolerance_mm=tolerance,
        gap_widths=ratio,
        parallel_deg=angle,
        station_mm=ds,
        folds=geometry,
        gap_review_indices=tight,
        min_fold_gap_mm=floor,
        parallel_mm=sum(t["parallel_mm"] for t in geometry),
        release_authority=False,
        scope="Same-net coplanar folds only. Geometry cannot certify flight time or a plane return.",
    )
    if not stable:
        row.update(reason="fold_coverage_disagreement")
        return row
    if not pairs:
        return row
    if min(s[3] for s in pairs) <= 0:
        row.update(reason="apparent_contact_check_native_copper")
        return row
    if not policy.get("sections"):
        row.update(reason="field_sections_required")
        return row
    try:
        coarse = solve(spans, cells, pairs, policy, 1)
        if not fine_pairs or min(s[3] for s in fine_pairs) <= 0:
            raise ValueError("Fold geometry not resolved on fine mesh")
        fine = solve(spans, fine_cells, fine_pairs, policy, 2)
        dv = [abs(a - b) for a, b in zip(coarse["shift_ps"], fine["shift_ps"])]
        row.update(coarse=coarse, fine=fine, max_mesh_delta_ps=max(dv))
        if max(dv) > _positive(policy, "mesh_tolerance_ps", 0.1):
            row["reason"] = "mesh_disagreement"
        else:
            row.update(
                status="sensitivity",
                shift_ps=fine["shift_ps"],
                erosion_ps=max(abs(a) + err for a, err in zip(fine["shift_ps"], dv)),
            )
    except (ValueError, ArithmeticError, np.linalg.LinAlgError) as err:
        row.update(reason=str(err))
    return row


@lru_cache(maxsize=8192)
def _fields(section, w1, w2, gap, h):
    from cec_multiconductor import extract

    spans = ((0.0, w1),) if not w2 else ((0.0, w1), (w1 + gap, w1 + gap + w2))
    return extract(section, spans, step_mm=h)


def _transient(c, inductance, dt, edges, delay):
    """Trapezoidal transient of the full reciprocal ladder, normalized to 1 ohm and ps."""
    from scipy import sparse as sp
    from scipy.sparse.linalg import splu
    from scipy.special import ndtr

    n = inductance.shape[0]
    m = sp.block_diag((c, inductance), format="csr")
    diag = m.diagonal()
    if not np.isfinite(m.data).all() or np.any(2 * diag <= np.asarray(abs(m).sum(axis=1)).ravel()):
        raise ValueError("Overlapping sections require multi-body field extraction")
    g = sp.csr_matrix(([1.0, 1.0], ([0, n], [0, n])), shape=(n + 1, n + 1))
    inc = sp.diags([-1.0, 1.0], [0, -1], shape=(n + 1, n), format="csr")
    k = sp.bmat([[g, -inc], [inc.T, None]], format="csr")
    lhs = (m + dt * 0.5 * k).tocsc()
    # Preserve the positive energy block structure. General sparse pivoting
    # can lose accuracy on a very short access next to a folded path.
    fac = splu(lhs, permc_spec="MMD_AT_PLUS_A", diag_pivot_thresh=0.0)
    probe = np.random.default_rng(17).standard_normal((len(diag), len(edges)))
    residual = np.max(np.abs(lhs @ fac.solve(probe) - probe))
    if not np.isfinite(residual) or residual > 1.0e-9:
        raise ValueError("Transient factorization residual exceeds tolerance")
    a = m - dt * 0.5 * k
    sigma = np.asarray(edges) / 2.56310313109
    start = -6 * max(sigma)
    ts = np.arange(start, delay + 7 * max(sigma) + max(50.0, 0.25 * delay), dt)
    excitation = ndtr(ts[:, None] / sigma)
    x = np.zeros((2 * n + 1, len(edges)))
    v = np.zeros_like(excitation)
    for i in range(1, len(ts)):
        b = a @ x
        b[0] += dt * (excitation[i - 1] + excitation[i])
        x = fac.solve(b)
        v[i] = x[n]
    t = []
    for trace in v.T:
        hit = np.flatnonzero(np.diff(trace >= 0.5))
        if len(hit) != 1 or not np.isfinite(trace).all():
            raise ValueError("Missing or ambiguous receiver threshold")
        i = hit[0]
        t.append(float(ts[i] + dt * (0.5 - trace[i]) / (trace[i + 1] - trace[i])))
    return t, v, float(residual)


def solve(spans, cells, pairs, policy, refine):
    """Pairwise field increments on an ordered ladder. Retain the physical direction of each cell."""
    from cec_hf_channel import Section
    from scipy.sparse import coo_matrix, diags

    ref = _positive(policy, "termination_ohm", 50.0)
    h = _positive(policy, "field_mesh_mm", 0.012) / refine
    pitch = _positive(policy, "gap_bin_mm", 0.005) / refine
    dt = _positive(policy, "time_step_ps", 1.0) / refine
    edges = policy.get("rise_ps", [50.0, 100.0, 250.0])
    if (
        not isinstance(edges, list)
        or not edges
        or not all(math.isfinite(t) and t > 0 for t in edges)
        or min(edges) < 10 * dt
    ):
        raise ValueError("Provide positive 10-90 rise times and at least ten temporal steps")
    if not isinstance(policy["sections"], dict):
        raise ValueError("self_coupling.sections must map copper layers to field sections")
    try:
        sections = {k: Section.from_json(v) for k, v in policy["sections"].items()}
    except TypeError as err:
        raise ValueError(f"Invalid field section ({err})") from err

    def foil(i):
        key = spans[int(cells[i, 0])]["layer"]
        if key not in sections:
            raise ValueError("Missing reference cross section on " + key)
        return sections[key]

    n = len(cells)
    # Normalize each capacitance to C*Z, each inductance to L/Z. 1e9 converts
    # s/m to ps/mm. Untouched barrel and terminal blocks use their specified delay.
    nominal = np.array(cells[:, 6])
    cap, ind = nominal.copy(), nominal.copy()
    for i in np.flatnonzero(cells[:, 7]):
        c, inductance = _fields(foil(i), cells[i, 7], 0.0, 0.0, h)
        cap[i] = c[0, 0] * cells[i, 5] * 1e9 * ref
        ind[i] = inductance[0, 0] * cells[i, 5] * 1e9 / ref
    c0 = diags(0.5 * (np.r_[cap, 0.0] + np.r_[0.0, cap]), format="csr")
    l0 = diags(ind, format="csr")
    dc = []
    dl = []
    keys = set()
    exposure = np.zeros(n)
    for i, j, d, gap, dx in pairs:
        w1, w2 = cells[i, 7], cells[j, 7]
        # Floor the gap for a repeatable tight-side sensitivity. Never enlarge it.
        g = round(math.floor(gap / pitch + 1e-10) * pitch, 10)
        if g <= 0:
            raise ValueError("Gap below field bin")
        section = foil(i)
        keys.add((section, w1, w2, g))
        c, inductance = _fields(section, w1, w2, g, h)
        exposure[[i, j]] += dx
        for t, w, b in [(i, w1, 0), (j, w2, 1)]:
            ca, la = _fields(section, w, 0.0, 0.0, h)
            dl.append((t, t, (inductance[b, b] - la[0, 0]) * dx * 1e9 / ref))
            for p in (t, t + 1):
                dc.append((p, p, (c[b, b] - ca[0, 0]) * dx * 0.5e9 * ref))
        # Opposing signal directions reverse M. The Maxwell matrix still
        # couples physical near ends, even when one branch is traversed backwards.
        for a, b in [(i, j), (j, i)]:
            dl.append((a, b, d * inductance[0, 1] * dx * 1e9 / ref))
            for end in (0, 1):
                dc.append((a + end, b + (1 - end if d < 0 else end), c[0, 1] * dx * 0.5e9 * ref))

    def add(matrix, entries):
        a, b, v = zip(*entries)
        return matrix + coo_matrix((v, (a, b)), shape=matrix.shape).tocsr()

    t0, v0, r0 = _transient(c0, l0, dt, edges, nominal.sum())
    t1, v1, r1 = _transient(add(c0, dc), add(l0, dl), dt, edges, nominal.sum())
    return dict(
        rise_ps=edges,
        matched_source_load_ohm=ref,
        field_mesh_mm=h,
        gap_bin_mm=pitch,
        time_step_ps=dt,
        stations=n,
        cross_sections=len(keys),
        parallel_mm=sum(p[4] for p in pairs),
        multineighbor_screen=bool(np.any(exposure > cells[:, 5] * 1.1 + 1e-6)),
        isolated_t50_ps=t0,
        coupled_t50_ps=t1,
        shift_ps=[a - b for a, b in zip(t1, t0)],
        linear_solve_probe_max_residual=max(r0, r1),
        peak_change_fraction=np.max(abs(v1 - v0), axis=0).tolist(),
    )


def reserve_guard(channels, comparisons, profile):
    """Take no credit for a faster fold. Charge both sides of each timing comparison."""
    penalties = {}
    pending = []
    spacing = []
    dense = []
    pairs = []
    nfold = 0
    for name, ch in channels.items():
        values = []
        for leg in ch["legs"]:
            result = leg.get("self_coupling", {})
            if result.get("gap_review_indices"):
                spacing.append(leg["net"])
            if result.get("fine", {}).get("multineighbor_screen"):
                dense.append(leg["net"])
            if result.get("folds"):
                nfold += 1
            if result.get("status") == "no_close_parallel_spans":
                values.append(0.0)
            elif result.get("status") == "sensitivity":
                values.append(result["erosion_ps"])
            else:
                pending.append(leg["net"])
        penalties[name] = sum(values) / len(values) if len(values) == len(ch["legs"]) else None
        if len(ch["legs"]) == 2:
            margin = None
            if len(values) == 2:
                margin = (
                    profile["channels"][name]["pair_skew_ps"]
                    - max(map(abs, ch["p_minus_n_ps"]))
                    - sum(values)
                )
            pairs.append(dict(channel=name, remaining_ps=margin))
    windows = []
    for row in comparisons:
        keys = row["member"], row["reference"]
        margin = None
        if all(penalties[k] is not None for k in keys) and "offset_ps" in row:
            off = row["offset_ps"]
            lo, hi = row["window_ps"]
            margin = min(off[0] - lo, hi - off[-1]) - sum(penalties[k] for k in keys)
        windows.append(
            dict(group=row["group"], member=keys[0], reference=keys[1], remaining_ps=margin)
        )
    over = [
        item
        for item in pairs + windows
        if item["remaining_ps"] is not None and item["remaining_ps"] < 0.0
    ]
    return dict(
        scope="Present copper, independent absolute sensitivity plus mesh delta on each leg. No timing credit. Does not model differential partners, other nets or reference voids.",
        legs_with_close_spans=nfold,
        unresolved_nets=sorted(set(pending)),
        fold_gap_review=sorted(set(spacing)),
        multiple_neighbor_review=sorted(set(dense)),
        per_channel_erosion_ps=penalties,
        pairs=pairs,
        comparisons=windows,
        negative_reserve=over,
        review_required=bool(pending or over or spacing or dense),
        release_authority=False,
    )


def comb_transient(
    section, strips, common_mm, joins_mm, ref, rises, field_mm=0.006, station_mm=0.04, time_ps=0.5
):
    """Joint field solve for one uniform common window of a single serpentine.

    Strips are transverse conductor edges in electrical order. Each successive
    strip reverses traversal. The joining lengths are isolated lines. This
    fixture does not establish the reference conditions on the physical board.
    """
    from cec_multiconductor import extract
    from scipy.sparse import coo_matrix, diags

    n = len(strips)
    if (
        n < 2
        or len(joins_mm) != n - 1
        or not rises
        or not all(
            math.isfinite(x) and x > 0
            for x in [common_mm, ref, field_mm, station_mm, time_ps, *rises, *joins_mm]
        )
    ):
        raise ValueError("Expected physical comb dimensions, joining lengths and rise times")
    if not all(a[1] < b[0] for a, b in zip(strips, strips[1:])):
        raise ValueError("Use ascending transverse coordinates along the serpentine")
    width = strips[0][1] - strips[0][0]
    if width <= 0 or any(abs(z - a - width) > 1e-7 for a, z in strips):
        raise ValueError("Use equal widths over the common comb window")
    ca, la = extract(section, ((0.0, width),), step_mm=field_mm)
    c, lmat = extract(section, tuple(map(tuple, strips)), step_mm=field_mm)
    count = math.ceil(common_mm / station_mm)
    ds = common_mm / count
    lengths = []
    ids = []
    for i in range(n):
        line = np.arange(count) + len(lengths)
        ids.append(line if i % 2 == 0 else line[::-1])
        lengths.extend([ds] * count)
        if i < n - 1:
            steps = math.ceil(joins_mm[i] / station_mm)
            lengths.extend([joins_mm[i] / steps] * steps)
    dx = np.asarray(lengths)
    c0 = ca[0, 0] * dx * 1e9 * ref
    l0 = la[0, 0] * dx * 1e9 / ref
    delay = np.sqrt(c0 * l0).sum()
    m0 = diags(0.5 * (np.r_[c0, 0.0] + np.r_[0.0, c0]), format="csr")
    k0 = diags(l0, format="csr")
    t0, v0, r0 = _transient(m0, k0, time_ps, rises, delay)
    dl = []
    dc = []
    for i, a in enumerate(ids):
        for j, b in enumerate(ids):
            diff = (i - j) % 2
            mutual = (-1 if diff else 1) * (lmat[i, j] - (la[0, 0] if i == j else 0.0))
            dl.extend(zip(a, b, np.full(count, mutual * ds * 1e9 / ref)))
            electric = c[i, j] - (ca[0, 0] if i == j else 0.0)
            for end in [0, 1]:
                dc.extend(
                    zip(
                        a + end,
                        b + (1 - end if diff else end),
                        np.full(count, electric * ds * 0.5e9 * ref),
                    )
                )

    def combine(x, delta):
        a, b, v = zip(*delta)
        return x + coo_matrix((v, (a, b)), shape=x.shape).tocsr()

    t1, v1, r1 = _transient(combine(m0, dc), combine(k0, dl), time_ps, rises, delay)
    return dict(
        common_mm=common_mm,
        strip_edges_mm=strips,
        joins_mm=joins_mm,
        field_mm=field_mm,
        station_mm=station_mm,
        step_ps=time_ps,
        rise_ps=rises,
        ref_ohm=ref,
        maxwell_pF_m=(c * 1e12).tolist(),
        external_nH_m=(lmat * 1e9).tolist(),
        isolated_t50_ps=t0,
        coupled_t50_ps=t1,
        shift_ps=[y - x for x, y in zip(t0, t1)],
        peak_change_fraction=np.max(abs(v1 - v0), axis=0).tolist(),
        linear_solve_probe_max_residual=max(r0, r1),
        release_authority=False,
    )
