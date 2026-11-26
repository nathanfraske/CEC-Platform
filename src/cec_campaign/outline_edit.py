"""Literal native boundary construction and fail-closed substrate receiving.

No rectangle, board identity, manufacturing waiver or placement authority is
encoded here. Completed changes may only remove connected source substrate;
internal cutouts remain exact. Native DRC and assembly gates remain separate.
"""
from __future__ import annotations

import time
from decimal import Decimal

from .identity import require
from .native import _native


EDGE_KINDS = {'gr_line', 'gr_arc', 'gr_rect', 'gr_poly', 'gr_circle'}


def edge_node(node):
    return node is not None and node[0] in EDGE_KINDS and any(
        isinstance(row, list) and row == ['layer', '"Edge.Cuts"'] for row in node)


def edge_process(node):
    """Preserve native edge stroke/lock/process, not literal boundary geometry."""
    import cec_copper_echo as syntax
    fields = {'uuid', 'start', 'mid', 'end', 'center', 'pts', 'angle'}
    return syntax._freeze([row for row in node[1:] if not (
        isinstance(row, list) and row and row[0] in fields)])


def domain(board, deadline):
    pcbnew, _ = _native()
    shape = pcbnew.SHAPE_POLY_SET()
    require(time.monotonic() < deadline, 'bulk_outline_observation_deadline')
    # Preserve live arc primitives for the following analytical proof. The
    # default API silently polygonizes them, which is not an exact no-growth
    # proof at a concave circular boundary.
    require(board.GetBoardPolygonOutlines(shape, False, None, True) and shape.OutlineCount() == 1,
            'bulk_single_closed_connected_substrate_required')
    chains = [shape.COutline(0), *[shape.CHole(0, j) for j in range(shape.HoleCount(0))]]
    require(len(chains) <= 257 and sum(c.PointCount() for c in chains) <= 200000,
            'bulk_outline_complexity_bound')
    return shape


def _ring_identity(chain):
    points = [(chain.CPoint(j).x, chain.CPoint(j).y) for j in range(chain.PointCount())]
    if len(points) > 1 and points[0] == points[-1]: points.pop()
    require(len(points) >= 3 and len(set(points)) == len(points),
            'bulk_simple_native_outline_ring_required')
    # Same geometric ring, independent of native traversal direction/start.
    def rotate(values):
        index = values.index(min(values))
        return tuple(values[index:] + values[:index])
    arcs = sorted(_arc_points(chain.Arc(j)) for j in range(chain.ArcCount()))
    return min(rotate(points), rotate(points[::-1])), tuple(arcs)


def _xy(point):
    return point.x, point.y


def _arc_points(arc, origin=(0, 0)):
    points = [tuple(v-o for v,o in zip(_xy(point),origin))
              for point in (arc.GetStart(),arc.GetArcMid(),arc.GetEnd())]
    center=tuple(v-o for v,o in zip(_xy(arc.GetCenter()),origin))
    return min(tuple(points),tuple(points[::-1])),center


def _rounded_profile(chain):
    """An orthogonally monotone rounded rectangle, not nominal-radius fitting.

    Four actual minor circular arcs lie in their endpoint corner rectangles.
    The actual native INTEGER center must be on the interior side of BOTH
    endpoint intervals, with EXACT equal positive squared endpoint radii.
    This proves monotonicity in both axes; the native midpoint inside the
    rectangle selects the minor branch. The rounded serialized midpoint is
    NOT treated as an exact circumcircle fit. All other boundary segments
    must be the four straight sides. Corners may have distinct native radii.
    """
    require(chain.ArcCount()==4,'bulk_supported_exact_curved_boundary_required')
    points=[_xy(chain.CPoint(j))for j in range(chain.PointCount())]
    left,right=min(x for x,y in points),max(x for x,y in points)
    top,bottom=min(y for x,y in points),max(y for x,y in points)
    require(left<right and top<bottom,'bulk_nonzero_rounded_boundary_required')
    side_segments={'left':[],'right':[],'top':[],'bottom':[]}
    for index,(a,b)in enumerate(zip(points,points[1:]+points[:1])):
        if chain.IsArcSegment(index):continue
        require(a!=b,'bulk_nonzero_rounded_side_required')
        matches=[name for name,axis,value in [('left',0,left),('right',0,right),
                 ('top',1,top),('bottom',1,bottom)]if a[axis]==b[axis]==value]
        require(len(matches)==1,'bulk_only_axis_aligned_rounded_sides_supported')
        side_segments[matches[0]].append((a,b))
    require(all(len(rows)==1 for rows in side_segments.values()),
            'bulk_four_complete_straight_rounded_sides_required')
    corners={}
    for j in range(4):
        arc=chain.Arc(j);a,m,b=map(_xy,(arc.GetStart(),arc.GetArcMid(),arc.GetEnd()))
        lowx,highx=sorted((a[0],b[0]));lowy,highy=sorted((a[1],b[1]))
        require(lowx<m[0]<highx and lowy<m[1]<highy,
                'bulk_monotone_minor_corner_arc_required')
        matches=[(x,y)for x in(left,right)for y in(top,bottom)
                 if (a[0]==x and b[1]==y or b[0]==x and a[1]==y)]
        require(len(matches)==1 and matches[0]not in corners,
                'bulk_one_literal_arc_per_rounded_corner_required')
        x,y=matches[0];centerx,centery=_xy(arc.GetCenter())
        radius2=lambda point:(point[0]-centerx)**2+(point[1]-centery)**2
        require(radius2(a)==radius2(b)>0,'bulk_exact_native_corner_circle_required')
        require((centerx>=highx if x==left else centerx<=lowx)
                and (centery>=highy if y==top else centery<=lowy),
                'bulk_exact_corner_monotonicity_unknown')
        corners[(x==right,y==bottom)]=_arc_points(arc,(x,y))
    require(len(corners)==4,'bulk_four_literal_rounded_corners_required')
    return (left,top,right,bottom),corners


def _authored_corner_triples(edges,bounds):
    """Bind observed outer arcs to exact serialized native defining points."""
    left,top,right,bottom=bounds;result={}
    for node in edges.values():
        if node[0]!='gr_arc':continue
        points=[]
        for name in ('start','mid','end'):
            rows=[r for r in node if isinstance(r,list)and r and r[0]==name]
            require(len(rows)==1 and len(rows[0])==3,'bulk_literal_corner_points_required')
            values=[Decimal(v)*1000000 for v in rows[0][1:]]
            require(all(v.is_finite()and v==v.to_integral_value()for v in values),
                    'bulk_exact_literal_corner_nanometres_required')
            points.append(tuple(map(int,values)))
        a,m,b=points
        matches=[(x,y)for x in(left,right)for y in(top,bottom)
                 if (a[0]==x and b[1]==y or b[0]==x and a[1]==y)]
        if not matches:continue  # An internal cutout, received separately.
        require(len(matches)==1,'bulk_one_literal_arc_per_rounded_corner_required')
        x,y=matches[0];key=(x==right,y==bottom)
        require(key not in result,'bulk_one_literal_arc_per_rounded_corner_required')
        relative=tuple((px-x,py-y)for px,py in points)
        result[key]=min(relative,relative[::-1])
    require(len(result)==4,'bulk_four_literal_rounded_corners_required')
    return result


def _rounded_subset(source,candidate,source_edges,candidate_edges):
    bounds,corners=_rounded_profile(source.COutline(0))
    child,child_corners=_rounded_profile(candidate.COutline(0))
    literal=_authored_corner_triples(source_edges,bounds)
    child_literal=_authored_corner_triples(candidate_edges,child)
    require(literal=={k:v[0]for k,v in corners.items()}
            and child_literal=={k:v[0]for k,v in child_corners.items()},
            'bulk_native_outer_arc_differs_from_literal_points')
    # The defining integer triples, not GetCenter(), identify the authored
    # curve. Native center calculation is not translation invariant: identical
    # local triples can acquire different integer centers at different board
    # coordinates. Do not ignore that difference in the containment proof.
    require(literal==child_literal,
            'bulk_literal_rounded_corner_curve_changed')
    require(bounds[0]<=child[0] and bounds[1]<=child[1]
            and child[2]<=bounds[2] and child[3]<=bounds[3],
            'bulk_substrate_enlargement_refused')
    for corner in corners:
        require(_corner_disk_subset(bounds,corners[corner],child,child_corners[corner],corner),
                'bulk_exact_native_corner_subset_unknown')
    return bounds!=child


def _corner_disk_subset(bounds,source,child,candidate,corner):
    """Exact sufficient containment, including actual native center drift.

    Within a source endpoint rectangle, rounded substrate is the interior of
    its native circle. Inward side moves and equal local endpoint triples put
    every remaining candidate point there in its candidate corner rectangle
    too. For F(p)=|p-center|²-radius², Fs-Fc is affine: its maximum over the
    entire source rectangle is attained at a vertex. If that maximum is <=0,
    Fc<=0 implies Fs<=0. Outside those four rectangles the source substrate is
    filled, so the inward side bounds suffice. All arithmetic is integer; no
    tessellation, epsilon, nominal radius or fitted-circle credit is used.
    """
    right,bottom=corner
    def circle(box,profile):
        triple,relative_center=profile
        origin=(box[2] if right else box[0],box[3] if bottom else box[1])
        center=tuple(v+o for v,o in zip(relative_center,origin))
        points=[tuple(v+o for v,o in zip(point,origin))for point in triple]
        radius2=sum((v-c)**2 for v,c in zip(points[0],center))
        return center,radius2,points
    a,ra,points=circle(bounds,source);b,rb,_=circle(child,candidate)
    # Endpoints alone bound the monotone arc, already proved by the profile.
    endpoints=(points[0],points[2])
    xs=[point[0] for point in endpoints];ys=[point[1] for point in endpoints]
    constant=sum(v*v for v in a)-sum(v*v for v in b)-ra+rb
    return max(2*sum((v-u)*p for u,v,p in zip(a,b,(x,y)))+constant
               for x in (min(xs),max(xs)) for y in (min(ys),max(ys)))<=0


def receive(old, new, first, last, deadline):
    """Only invoked when literal board-owned Edge.Cuts items differ."""
    old_edges = {key: node for key, node in first.items() if edge_node(node)}
    new_edges = {key: node for key, node in last.items() if edge_node(node)}
    require(len(old_edges) <= 8192 and len(new_edges) <= 8192,
            'bulk_native_edge_inventory_bound')
    processes = {edge_process(node) for node in old_edges.values()}
    for key in old_edges.keys() | new_edges.keys():
        a, b = first.get(key), last.get(key)
        require(a is None or edge_node(a), 'bulk_outline_uuid_reused_for_non_edge')
        require(b is None or edge_node(b), 'bulk_outline_uuid_reused_for_non_edge')
        if b is not None:
            require(edge_process(b) in processes,
                    'bulk_outline_requires_source_edge_process')
            if a is not None:
                require(edge_process(a) == edge_process(b), 'bulk_outline_edge_process_changed')
    source, candidate = domain(old, deadline), domain(new, deadline)
    holes = lambda shape: sorted(_ring_identity(shape.CHole(0, j)) for j in range(shape.HoleCount(0)))
    require(holes(source) == holes(candidate), 'bulk_internal_substrate_cutouts_changed')
    curved=bool(source.COutline(0).ArcCount() or candidate.COutline(0).ArcCount())
    if curved:
        removed=_rounded_subset(source,candidate,old_edges,new_edges)
    else:
        pcbnew,_=_native()
        source_outer=pcbnew.SHAPE_POLY_SET();source_outer.AddOutline(source.COutline(0))
        candidate_outer=pcbnew.SHAPE_POLY_SET();candidate_outer.AddOutline(candidate.COutline(0))
        added=candidate_outer.CloneDropTriangulation();added.BooleanSubtract(source_outer)
        require(added.OutlineCount()==0,'bulk_substrate_enlargement_refused')
        lost=source_outer.CloneDropTriangulation();lost.BooleanSubtract(candidate_outer)
        removed=bool(lost.OutlineCount())
    require(time.monotonic() < deadline, 'bulk_outline_observation_deadline')
    return dict(changed=True, source_substrate_contains_candidate=True,
                native_single_connected_substrate=True, internal_cutouts_preserved=True,
                material_removed=removed, enlargement_authorized=False,
                subset_proof=('exact_literal_monotone_rounded_boundary'if curved else 'native_integer_polygon_boolean'),
                edge_clearance_and_assembly_qualified=False)
