"""Apply interface-specific geometry budgets to actual KiCad routes."""

from collections import Counter
import math


# Screening targets for this workflow. A project can override each value.
CLASSES = {
    "ordinary": dict(max_turn_deg=100., max_landing_turn_deg=110., min_radius_widths=0.),
    "fast_edge": dict(max_turn_deg=45., max_landing_turn_deg=55., min_radius_widths=1.5),
    "controlled_impedance": dict(max_turn_deg=30., max_landing_turn_deg=45., min_radius_widths=2.),
}


def rules(profile):
    if not isinstance(profile, dict) or profile.get("class") not in CLASSES:
        raise ValueError("Set si_policy.class to ordinary, fast_edge, or controlled_impedance")
    base = CLASSES[profile["class"]]
    if set(profile)-({"class", "by_net"} | set(base)):
        raise ValueError("Unknown SI policy field")
    result = {name: profile.get(name, value) for name, value in base.items()}
    for name, value in result.items():
        if type(value) not in (int,float) or not math.isfinite(value) or value < 0 or name.endswith("_deg") and value > 180:
            raise ValueError(f"Invalid SI limit {name}")
    return result


def region_contains(bounds, x, y):
    return bounds is None or bounds[0] <= x/1e6 <= bounds[2] and bounds[1] <= y/1e6 <= bounds[3]


def microsplices(board, nodes, contacts, branches, ray_angle, k):
    """Read through a nanometre splice between two long, equal-width pieces."""
    bypassed, readings = set(), []
    for near, arms in nodes.items():
        code, layer, x, y = near
        if near in contacts or near in bypassed or len(arms)!=2:
            continue
        for splice,_,_ in arms:
            limit_nm = min(20., splice.GetWidth()*.0002)
            if type(splice) is not k.PCB_TRACK or not 0.<splice.GetLength()<=limit_nm:
                continue
            net=splice.GetNetname()
            foil=board.GetLayerName(layer)
            a,z=splice.GetStart(),splice.GetEnd()
            other=z if (a.x,a.y)==(x,y) else a
            far=(code,layer,other.x,other.y)
            if (far in contacts or far in bypassed or len(nodes.get(far,()))!=2
                    or (net,foil,x,y) in branches or (net,foil,other.x,other.y) in branches):
                continue
            uid=splice.m_Uuid.AsString()
            rays=[q for p in (near,far) for q in nodes[p] if q[0].m_Uuid.AsString()!=uid]
            if len(rays)!=2 or any(t.GetLength()<2000 or t.GetWidth()!=splice.GetWidth() or (dx,dy)==(0,0) for t,dx,dy in rays):
                continue
            (_,ax,ay),(_,bx,by)=rays
            turn=180.-ray_angle((ax,ay),(bx,by))
            bypassed.update((near,far))
            readings.append(dict(net=net,layer=foil,kind="free",at_nm=[x,y],turn_deg=turn,
                                 splice_nm=splice.GetLength(),uuids=[rays[0][0].m_Uuid.AsString(),uid,rays[1][0].m_Uuid.AsString()]))
            break
    return bypassed, readings


def geometry_screen(board, nets, profile, bounds=None):
    import pcbnew as k

    from cec_toolkit.junctions import measure, planar_nodes, ray_angle

    defaults = rules(profile)
    overrides = profile.get("by_net", {})
    if not isinstance(overrides, dict) or set(overrides)-set(nets):
        raise ValueError("SI overrides must key exact selected net names")
    per_net = {}
    for name in nets:
        change=overrides.get(name,{})
        if not isinstance(change,dict) or "by_net" in change:
            raise ValueError(f"Invalid SI override for {name}")
        initial={"class":profile["class"],**defaults} if "class" not in change else {}
        per_net[name]=rules(initial|change)
    selected = set(nets).__contains__
    nodes = planar_nodes(board, selected, k)
    contacts = {}
    departures = measure(board, nodes, selected, 90., k, landing_nodes=contacts)
    branches = {(x["net"],x["layer"],*x["at_nm"]) for x in departures if x["kind"]=="branch"}
    turns, arc_checks, branch_marks, width_steps = [], [], [], []
    bypassed, splices = microsplices(board,nodes,contacts,branches,ray_angle,k)
    splices=[item for item in splices if region_contains(bounds,*item["at_nm"])]
    for row in splices:
        limit=per_net[row["net"]]["max_turn_deg"]
        turns.append(row|dict(limit_deg=limit,fails=row["turn_deg"]>limit+.02))
    for (code, layer, x, y), edge in nodes.items():
        net = edge[0][0].GetNetname()
        visible = board.GetLayerName(layer)
        if not region_contains(bounds,x,y) or len(edge)!=2 or (net,visible,x,y) in branches:
            continue
        (a,ux,uy),(b,vx,vy) = edge
        if a.GetWidth() != b.GetWidth():
            controlled = overrides.get(net, {}).get("class", profile["class"]) == "controlled_impedance"
            width_steps.append(dict(fails=controlled, net=net,layer=visible,at_nm=[x,y],widths_nm=[a.GetWidth(),b.GetWidth()],
                                    uuids=[a.m_Uuid.AsString(),b.m_Uuid.AsString()]))
        if (code,layer,x,y) in contacts or (code,layer,x,y) in bypassed:
            continue
        if (ux,uy)==(0,0) or (vx,vy)==(0,0):
            continue
        angle = 180.-ray_angle((ux,uy),(vx,vy))
        limit = per_net[net]["max_turn_deg"]
        if angle > .02:
            turns.append(dict(net=net, layer=visible, at_nm=[x,y], kind="free", turn_deg=angle,
                              limit_deg=limit, fails=angle>limit+.02,
                              uuids=[a.m_Uuid.AsString(), b.m_Uuid.AsString()]))
    for row in departures:
        if not region_contains(bounds,*row["at_nm"]):
            continue
        if row["arms"]>2 or row["kind"]=="branch":
            branch_marks.append(row)
            continue
        angle = 180.-row["min_departure_deg"]
        limit = per_net[row["net"]]["max_landing_turn_deg"]
        if angle > .02:
            turns.append(dict(net=row["net"], layer=row["layer"], at_nm=row["at_nm"], kind=row["kind"],
                              turn_deg=angle, limit_deg=limit, fails=angle>limit+.02, uuids=row["closest_pair"]))
    for item in board.GetTracks():
        if not isinstance(item,k.PCB_ARC) or not selected(item.GetNetname()):
            continue
        if bounds:
            bb=item.GetBoundingBox()
            if bb.GetRight()/1e6<bounds[0] or bb.GetBottom()/1e6<bounds[1] or bb.GetLeft()/1e6>bounds[2] or bb.GetTop()/1e6>bounds[3]:
                continue
        radius = item.GetRadius()/1e6
        width = item.GetWidth()/1e6
        limit = per_net[item.GetNetname()]["min_radius_widths"]
        arc_checks.append(dict(net=item.GetNetname(), layer=board.GetLayerName(item.GetLayer()),
                               uuid=item.m_Uuid.AsString(), radius_mm=radius, radius_widths=radius/max(1e-6,width),
                               limit_widths=limit, fails=radius+.00001<width*limit))
    counts=Counter(r["kind"] for r in turns if r["fails"])
    counts["unmodeled_width_step"] = sum(r["fails"] for r in width_steps)
    counts["arc_radius"]=sum(r["fails"] for r in arc_checks)
    return dict(profile=profile, passes=not any(counts.values()), failure_counts=dict(counts),
                worst_turn_deg=max((r["turn_deg"] for r in turns),default=0.), turns=turns,
                arcs=arc_checks, branch_reviews=branch_marks, microsplices=splices,
                same_foil_width_steps=width_steps)
