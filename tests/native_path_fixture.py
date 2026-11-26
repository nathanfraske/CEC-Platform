"""Synthetic native geometry for read-only path screens."""
import pcbnew


def fixture():
    b=pcbnew.BOARD()
    for a,c in zip([(0,0),(40,0),(40,40),(0,40)],[(40,0),(40,40),(0,40),(0,0)]):
        e=pcbnew.PCB_SHAPE(b);e.SetShape(pcbnew.SHAPE_T_SEGMENT);e.SetLayer(pcbnew.Edge_Cuts)
        e.SetStart(pcbnew.VECTOR2I_MM(*a));e.SetEnd(pcbnew.VECTOR2I_MM(*c));e.SetWidth(50000);b.Add(e)
    nets=[]
    for name in ('SUPPLY','OTHER'):
        n=pcbnew.NETINFO_ITEM(b,name);b.Add(n);nets.append(n)
    return b,nets


def track(b,n,a,c,width=.3,face=pcbnew.B_Cu):
    t=pcbnew.PCB_TRACK(b);t.SetStart(pcbnew.VECTOR2I_MM(*a));t.SetEnd(pcbnew.VECTOR2I_MM(*c))
    t.SetWidth(pcbnew.FromMM(width));t.SetLayer(face);t.SetNet(n);b.Add(t);return t


def pad(b,n,at=(10,15),drill=.8):
    f=pcbnew.FOOTPRINT(b);f.SetReference('arbitrary-leaded-part');f.SetPosition(pcbnew.VECTOR2I_MM(*at));b.Add(f)
    p=pcbnew.PAD(f);p.SetNumber('7');p.SetNet(n);p.SetShape(pcbnew.PAD_SHAPE_CIRCLE)
    p.SetSize(pcbnew.VECTOR2I_MM(1.5,1.5));p.SetDrillSize(pcbnew.VECTOR2I_MM(drill,drill))
    p.SetAttribute(pcbnew.PAD_ATTRIB_PTH);p.SetLayerSet(pcbnew.PAD.PTHMask());p.SetPosition(f.GetPosition());f.Add(p)
    return p
