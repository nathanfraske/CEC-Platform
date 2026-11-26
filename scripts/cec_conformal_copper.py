"""Direct finite sheet/wall diagnostics; no CAD mutation or rating authority.

P1 diffusion elements use physical sheet conductance [S]. Coordinates may be
mm: area and gradient units cancel in the elemental stiffness. Barrel walls
are periodic unwrapped surfaces, not perfect rings. Local linear trace
constraints join only a proven finite sheet boundary edge to its wall.
"""
from collections import Counter
import math
import time

import numpy as np
from scipy import sparse
from scipy.sparse import csgraph
from scipy.sparse.linalg import spsolve
import shapely
from shapely.geometry import LineString, Point, Polygon
from shapely.ops import unary_union


class Refusal(ValueError):
    pass


def check(deadline):
    if deadline is not None and time.monotonic() > deadline:
        raise Refusal('conformal_deadline')


def edge_counts(triangles):
    return Counter(tuple(sorted((int(a),int(b)))) for t in triangles
                   for a,b in zip(t,np.roll(t,-1)))


def mesh(domain, max_edge_mm, *, deadline=None, max_triangles=120000):
    """CDT + conforming longest-edge red/green refinement; preserve all holes."""
    check(deadline)
    if not hasattr(shapely,'constrained_delaunay_triangles'):
        raise Refusal('Shapely_2_1_or_later_required_for_constrained_mesh')
    if domain.is_empty or not domain.is_valid or domain.geom_type not in ('Polygon','MultiPolygon'):
        raise Refusal('valid_nonempty_polygon_required')
    if not math.isfinite(max_edge_mm) or max_edge_mm <= 0:
        raise Refusal('positive_finite_max_edge_required')
    original_domain = domain
    # Native-envelope Boolean operations can leave nearly collinear vertices
    # at sub-ulp distances. Remove that numerical spelling, not a fab feature:
    # .0001 nm tolerance is 10,000 times smaller than the native database unit.
    domain = domain.simplify(1e-10,preserve_topology=True)
    original_parts = list(original_domain.geoms) if original_domain.geom_type=='MultiPolygon' else [original_domain]
    parts = list(domain.geoms) if domain.geom_type == 'MultiPolygon' else [domain]
    if (len(parts)!=len(original_parts)
            or sorted(len(p.interiors) for p in parts)!=sorted(len(p.interiors) for p in original_parts)
            or domain.hausdorff_distance(original_domain)>1.01e-10):
        raise Refusal('computational_simplification_changed_topology_or_bound')
    raw = [(owner,t) for owner,part in enumerate(parts)
           for t in shapely.constrained_delaunay_triangles(part).geoms]
    united = unary_union([t for _,t in raw])
    if not united.equals(domain):
        raise Refusal('constrained_mesh_domain_mismatch')
    points, integer_points, owners, lookup, triangles = [],[],[],{},[]
    displacement_max = 0.
    collapsed_triangles = 0
    def node(xy,owner):
        nonlocal displacement_max
        xy = tuple(xy)
        # GEOS intersections and dyadic midpoints can spell one location two
        # ways, a few ulps apart. Keep this numerical normalization SIX orders
        # below one native nm. Separate polygons are never joined by proximity.
        integer = tuple(int(round(float(q)*1e12)) for q in xy)
        normalized = tuple(q/1e12 for q in integer)
        displacement_max = max(displacement_max,math.dist(xy,normalized))
        key = (owner,integer)
        if key not in lookup:
            lookup[key] = len(points)
            points.append(normalized)
            integer_points.append(integer)
            owners.append(owner)
        return lookup[key]
    def positive_area(triangle):
        a,b,c = (integer_points[q] for q in triangle)
        return (b[0]-a[0])*(c[1]-a[1]) != (b[1]-a[1])*(c[0]-a[0])
    for owner,polygon in raw:
        triangle = tuple(node(xy,owner) for xy in list(polygon.exterior.coords)[:3])
        if len(set(triangle))==3 and positive_area(triangle):
            triangles.append(triangle)
        else:
            collapsed_triangles += 1
    initial_count = len(triangles)
    for level in range(24):
        check(deadline)
        if len(triangles) > max_triangles:
            raise Refusal('conformal_triangle_budget')
        edges = edge_counts(triangles)
        if any(n not in (1,2) for n in edges.values()):
            raise Refusal('nonmanifold_sheet_mesh')
        marked = {e for e in edges if math.dist(points[e[0]],points[e[1]]) > max_edge_mm}
        if not marked:
            break
        mids = {e:node(tuple((a+b)/2 for a,b in zip(points[e[0]],points[e[1]])),owners[e[0]])
                for e in sorted(marked)}
        refined = []
        for a,b,c in triangles:
            v = (a,b,c)
            m = [mids.get(tuple(sorted((v[i],v[(i+1)%3])))) for i in range(3)]
            count = sum(q is not None for q in m)
            if count == 0:
                refined.append(v)
            elif count == 3:
                ab,bc,ca = m
                refined.extend(((a,ab,ca),(ab,b,bc),(ca,bc,c),(ab,bc,ca)))
            elif count == 1:
                i = next(i for i in range(3) if m[i] is not None)
                x,y,z = v[i],v[(i+1)%3],v[(i+2)%3]
                refined.extend(((x,m[i],z),(m[i],y,z)))
            else:
                # Rotate so marked edges are x-y and y-z, with shared vertex y.
                i = next(i for i in range(3) if m[i] is not None and m[(i+1)%3] is not None)
                x,y,z = v[i],v[(i+1)%3],v[(i+2)%3]
                xy,yz = m[i],m[(i+1)%3]
                refined.extend(((y,yz,xy),(x,xy,z),(xy,yz,z)))
        kept = [t for t in refined if len(set(t))==3 and positive_area(t)]
        collapsed_triangles += len(refined)-len(kept)
        triangles = kept
    else:
        raise Refusal('mesh_refinement_limit')
    check(deadline)
    points = np.asarray(points,dtype=float)
    triangles = np.asarray(triangles,dtype=np.int64)
    actual = unary_union([Polygon(points[t]) for t in triangles])
    actual_parts = list(actual.geoms) if actual.geom_type=='MultiPolygon' else [actual]
    topology_preserved = (len(actual_parts)==len(parts)
        and sorted(len(p.interiors) for p in actual_parts)==sorted(len(p.interiors) for p in parts)
        and all(sum(p.intersection(q).area>0 for q in actual_parts)==1 for p in parts))
    area_delta = actual.symmetric_difference(original_domain).area
    if not topology_preserved or area_delta > max(1e-14,original_domain.length*2e-10):
        raise Refusal('numerical_node_normalization_changed_domain_or_topology')
    # Refinement is algebraic inside original triangles; this check also
    # detects accidental hanging boundary nodes/holes in implementation.
    boundary = unary_union([LineString(points[list(e)]) for e,n in edges.items() if n == 1])
    mismatch = boundary.symmetric_difference(domain.boundary).length
    # Exact line-set subtraction is unstable for dyadic midpoints of decimal
    # coordinates: an ulp off a line can classify its entire length as absent.
    # Measure displacement instead, at <.001 native database units (nm).
    displacement = boundary.hausdorff_distance(domain.boundary)
    if displacement > 1e-9:
        raise Refusal('refined_boundary_mismatch')
    return dict(points=points,triangles=triangles,boundary_edges=[e for e,n in edges.items() if n==1],
        domain=domain,receipt=dict(initial_triangles=initial_count,triangles=len(triangles),
        nodes=len(points),refinement_levels=level,max_edge_mm=max(math.dist(points[a],points[b]) for a,b in edges),
        exact_line_symdiff_length_mm=mismatch,boundary_hausdorff_mm=displacement,
        node_rounding_grid_mm=1e-12,max_node_rounding_displacement_mm=displacement_max,
        computational_collinearity_tolerance_mm=1e-10,strict_lower_conductance_bound=False,
        collapsed_numerical_triangles=collapsed_triangles,mesh_domain_area_difference_mm2=area_delta,
        component_and_hole_topology_preserved=topology_preserved,
        initial_domain_equal=True,separate_polygon_point_contacts_not_merged=True,no_hole_filling=True))


class Model:
    def __init__(self, *, deadline=None):
        self.deadline = deadline
        self.nodes = []
        self.groups = []
        self.constraints = {}
        self.sheets = {}

    def node(self, kind, key):
        result = len(self.nodes)
        self.nodes.append((kind,key))
        return result

    def group(self, key, kind, ids, coordinates, conductance_S):
        if not math.isfinite(conductance_S) or conductance_S <= 0:
            raise Refusal('positive_finite_sheet_conductance_required')
        self.groups.append(dict(key=key,kind=kind,ids=np.asarray(ids,dtype=np.int64),
            coordinates=np.asarray(coordinates,dtype=float),conductance_S=conductance_S))

    def add_sheet(self, key, z_mm, sheet_mesh, conductance_S):
        if key in self.sheets:
            raise Refusal('duplicate_sheet_identity')
        ids = np.asarray([self.node('sheet',(key,tuple(xy))) for xy in sheet_mesh['points']])
        self.group(key,'sheet',ids[sheet_mesh['triangles']],
            sheet_mesh['points'][sheet_mesh['triangles']],conductance_S)
        self.sheets[key] = dict(z_mm=z_mm,mesh=sheet_mesh,ids=ids)
        return ids

    def add_wall(self, key, ring, z_levels_mm, conductance_S, *, max_axial_mm=.2,
                 tolerance_mm=1e-8):
        """Finite periodic wall; attach via local P1 interpolation, never ring ties.

        `ring` is a source-declared closed polygonal bore boundary. This is a
        polygon-prism thin-wall model; no circular/3D exactness is implied.
        Every accepted interface has a positive-length sheet edge lying on
        that same ring to the stated computational tolerance.
        """
        check(self.deadline)
        if not ring.is_ring or ring.length <= 0 or max_axial_mm <= 0:
            raise Refusal('closed_positive_wall_geometry_required')
        if key in {g['key'] for g in self.groups}:
            raise Refusal('duplicate_wall_identity')
        length = ring.length
        tube = ring.buffer(tolerance_mm)
        xmin,ymin,xmax,ymax = ring.bounds
        positions = {0.}
        positions.update(ring.project(Point(xy)) % length for xy in list(ring.coords)[:-1])
        contact_edges = []
        for sheet in self.sheets.values():
            check(self.deadline)
            if not min(z_levels_mm)-tolerance_mm <= sheet['z_mm'] <= max(z_levels_mm)+tolerance_mm:
                continue
            p = sheet['mesh']['points']
            for a,b in sheet['mesh']['boundary_edges']:
                if any(not (xmin-tolerance_mm <= xy[0] <= xmax+tolerance_mm and
                            ymin-tolerance_mm <= xy[1] <= ymax+tolerance_mm) for xy in p[[a,b]]):
                    continue
                edge = LineString(p[[a,b]])
                # All of an actual finite boundary edge, not merely an endpoint
                # or nearest-node test, must lie on this bore polygon.
                if (edge.length > tolerance_mm and edge.difference(tube).length == 0
                        and ring.distance(edge.interpolate(.5,normalized=True)) <= tolerance_mm):
                    sa,sb = ring.project(Point(p[a])) % length,ring.project(Point(p[b])) % length
                    positions.update((sa,sb))
                    contact_edges.append((sheet,sa,sb,a,b))
        if not contact_edges:
            raise Refusal('wall_has_no_proven_positive_length_sheet_contacts')
        s = sorted(positions)
        # Close numerical duplicates at common geometry vertices only. Never
        # enlarge a contact, renormalize a missing arc or bridge a real gap.
        unique = []
        for value in s:
            if not unique or value-unique[-1] > tolerance_mm:
                unique.append(value)
        # Angular coordinates are periodic. A projected contact just below
        # the perimeter is the same computational vertex as zero, not a
        # second node connected by a sub-resolution closing sliver. Use the
        # existing interface tolerance, not a larger geometry/DRC tolerance.
        seam_displacement = 0.
        seam_merged = 0
        if len(unique) > 1 and length-unique[-1]+unique[0] <= tolerance_mm:
            seam_displacement = length-unique[-1]+unique[0]
            unique.pop()
            seam_merged = 1
        s = unique
        z = sorted(set(float(q) for q in z_levels_mm))
        if len(z)<2 or not all(math.isfinite(q) for q in z):
            raise Refusal('at_least_two_finite_wall_depths_required')
        z = [q for a,b in zip(z,z[1:]) for q in np.linspace(a,b,
            max(1,math.ceil((b-a)/max_axial_mm))+1)[:-1]]+[z[-1]]
        ids = np.asarray([[self.node('barrel',(key,si,zi)) for si in s] for zi in z])
        attached = 0
        for sheet,sa,sb,a,b in contact_edges:
            zi = min(range(len(z)),key=lambda i:abs(z[i]-sheet['z_mm']))
            if abs(z[zi]-sheet['z_mm']) > tolerance_mm:
                raise Refusal('missing_actual_sheet_depth_in_wall_mesh')
            if sb-sa > length/2:
                sa += length
            elif sa-sb > length/2:
                sb += length
            for j,sj in enumerate(s):
                for value in (sj,sj+length):
                    if min(sa,sb)-tolerance_mm <= value <= max(sa,sb)+tolerance_mm:
                        t = (value-sa)/(sb-sa)
                        if not -1e-6 <= t <= 1+1e-6:
                            continue
                        t = min(1.,max(0.,t))
                        if abs(value-sa) <= tolerance_mm:
                            t = 0.
                        elif abs(value-sb) <= tolerance_mm:
                            t = 1.
                        weights = {int(sheet['ids'][a]):1-t,int(sheet['ids'][b]):t}
                        weights = {q:w for q,w in weights.items() if w > 1e-12}
                        old = self.constraints.get(int(ids[zi,j]))
                        if old is not None and (old.keys()!=weights.keys() or any(abs(old[q]-weights[q])>1e-6 for q in old)):
                            raise Refusal('inconsistent_local_wall_trace')
                        self.constraints[int(ids[zi,j])] = weights
                        attached += 1
                        break
        elements, coords = [],[]
        for k in range(len(z)-1):
            for j in range(len(s)):
                n = (j+1)%len(s)
                right = s[n] if n else length
                a,b,c,d = int(ids[k,j]),int(ids[k,n]),int(ids[k+1,n]),int(ids[k+1,j])
                xy = ((s[j],z[k]),(right,z[k]),(right,z[k+1]),(s[j],z[k+1]))
                elements.extend(((a,b,c),(a,c,d)))
                coords.extend(((xy[0],xy[1],xy[2]),(xy[0],xy[2],xy[3])))
        self.group(key,'barrel',elements,coords,conductance_S)
        return dict(nodes=int(ids.size),angular_nodes=len(s),axial_nodes=len(z),
            attached_trace_nodes=sum(int(q) in self.constraints for q in ids.flat),
            positive_length_contact_edges=len(contact_edges),perimeter_mm=length,
            periodic_seam_duplicates_merged=seam_merged,
            periodic_seam_max_displacement_mm=seam_displacement,
            model='finite_periodic_polygon_prism_wall_with_local_linear_trace')

    def solve(self, source_nodes, sink_nodes, current_A):
        check(self.deadline)
        if not math.isfinite(current_A) or current_A <= 0:
            raise Refusal('positive_finite_current_required')
        source,sink = set(map(int,source_nodes)),set(map(int,sink_nodes))
        if not source or not sink or source&sink:
            raise Refusal('missing_or_aliased_terminal')
        n = len(self.nodes)
        if any(q<0 or q>=n or q in self.constraints or self.nodes[q][0]!='sheet' for q in source|sink):
            raise Refusal('terminal_must_reference_real_unconstrained_sheet_node')
        rows,cols,values = [],[],[]
        for g in self.groups:
            xy = g['coordinates']
            cross = ((xy[:,1,0]-xy[:,0,0])*(xy[:,2,1]-xy[:,0,1])
                    -(xy[:,1,1]-xy[:,0,1])*(xy[:,2,0]-xy[:,0,0]))
            if not np.all(np.isfinite(xy)) or np.any(cross==0):
                raise Refusal('degenerate_or_nonfinite_element')
            grad = np.stack((xy[:,[1,2,0],1]-xy[:,[2,0,1],1],
                             xy[:,[2,0,1],0]-xy[:,[1,2,0],0]),axis=2)/cross[:,None,None]
            area = np.abs(cross)/2
            stiffness = g['conductance_S']*area[:,None,None]*np.einsum('nik,njk->nij',grad,grad)
            g.update(grad=grad,area=area,stiffness=stiffness)
            rows.append(np.repeat(g['ids'],3,axis=1).ravel())
            cols.append(np.tile(g['ids'],(1,3)).ravel())
            values.append(stiffness.ravel())
        K = sparse.coo_matrix((np.concatenate(values),(np.concatenate(rows),np.concatenate(cols))),shape=(n,n)).tocsr()
        base = [i for i in range(n) if i not in self.constraints]
        dof = {old:i for i,old in enumerate(base)}
        tr,tc,tv = list(base),list(range(len(base))),[1.]*len(base)
        for old,weights in self.constraints.items():
            if abs(sum(weights.values())-1)>1e-12 or any(q not in dof for q in weights):
                raise Refusal('nonlocal_or_invalid_trace_constraint')
            for q,w in weights.items():
                tr.append(old);tc.append(dof[q]);tv.append(w)
        T = sparse.coo_matrix((tv,(tr,tc)),shape=(n,len(base))).tocsr()
        A = (T.T@K@T).tocsr()
        src,snk = np.asarray(sorted(dof[q] for q in source)),np.asarray(sorted(dof[q] for q in sink))
        adjacency = A.copy();adjacency.data[:] = 1
        _,labels = csgraph.connected_components(adjacency,directed=False)
        terminal_labels = set(labels[np.r_[src,snk]])
        if len(terminal_labels)!=1:
            raise Refusal('terminal_components_disconnected')
        kept = np.flatnonzero(labels==next(iter(terminal_labels)))
        free = np.setdiff1d(kept,np.r_[src,snk])
        V = np.zeros(len(base));V[src] = 1.
        check(self.deadline)
        if len(free):
            block = A[free][:,free]
            scale = 1/np.sqrt(block.diagonal())
            normalized = sparse.diags(scale)@block@sparse.diags(scale)
            V[free] = scale*spsolve(normalized.tocsc(),-scale*np.asarray(A[free][:,src].sum(axis=1)).ravel())
        reaction = A@V
        total = float(reaction[src].sum())
        if not np.all(np.isfinite(V)) or not math.isfinite(total) or total <= 0:
            raise Refusal('nonfinite_or_nonpositive_conductance')
        V *= current_A/total
        reaction = A@V
        full = T@V
        residual = float(np.max(np.abs(reaction[free]),initial=0)/current_A)
        groups = []
        for g in self.groups:
            local = full[g['ids']]
            # Differences preserve the exact constant-potential null mode and
            # avoid cancellation on skinny but genuine finite elements.
            gradient = np.einsum('ni,nik->nk',local[:,1:]-local[:,:1],g['grad'][:,1:])
            loss = g['conductance_S']*g['area']*np.einsum('ni,ni->n',gradient,gradient)
            g.update(voltage=local,gradient_V_per_mm=gradient,loss_W=loss)
            groups.append(dict(key=g['key'],kind=g['kind'],elements=len(loss),
                loss_W=float(loss.sum()),max_sheet_A_per_mm=float(np.linalg.norm(
                    g['conductance_S']*gradient,axis=1).max())))
        power = sum(g['loss_W'] for g in groups)
        terminal_work = float(V[src]@reaction[src]+V[snk]@reaction[snk])
        error = abs(power-terminal_work)/max(abs(terminal_work),1e-30)
        if residual > 1e-6 or error > 1e-6 or abs(reaction[snk].sum()+current_A)>1e-6*current_A:
            raise Refusal('conformal_KCL_or_energy_failed:'+str(dict(
                free_relative_residual=residual,relative_energy_error=error,
                sink_current_A=float(reaction[snk].sum()),requested_current_A=current_A)))
        return dict(V=full,reactions_by_sheet_node={old:float(reaction[dof[old]]) for old in source|sink},
            resistance_ohm=terminal_work/current_A**2,terminal_drop_V=terminal_work/current_A,
            source_A=float(reaction[src].sum()),sink_A=float(reaction[snk].sum()),
            joule_W=power,terminal_work_W=terminal_work,relative_energy_error=error,
            relative_free_dof_KCL=residual,groups=groups,nodes=n,dofs=len(base),
            floating_unenergized_dofs=len(base)-len(kept),local_trace_constraints=len(self.constraints),
            full_ring_or_cross_layer_ideal_ties=False,physical_or_numerical_qualification=False)
