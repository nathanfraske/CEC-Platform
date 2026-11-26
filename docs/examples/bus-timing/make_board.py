"""Build the four-channel source-synchronous ADC example for KiCad 9/10."""

from pathlib import Path
import sys
import pcbnew as k


def xy(x, y):
    return k.VECTOR2I(k.FromMM(x), k.FromMM(y))


def write(path, stripe_demo=False):
    b = k.BOARD()
    b.SetCopperLayerCount(4)
    for a, z in zip(((0, 0), (30, 0), (30, 34), (0, 34)), ((30, 0), (30, 34), (0, 34), (0, 0))):
        edge = k.PCB_SHAPE(b)
        edge.SetShape(k.SHAPE_T_SEGMENT)
        edge.SetLayer(k.Edge_Cuts)
        edge.SetStart(xy(*a))
        edge.SetEnd(xy(*z))
        b.Add(edge)
    footprints = []
    for ref in ("ADC", "RX"):
        f = k.FOOTPRINT(b)
        f.SetReference(ref)
        b.Add(f)
        footprints.append(f)

    def net(name):
        n = k.NETINFO_ITEM(b, name)
        b.Add(n)
        return n

    def track(n, layer, a, z):
        t = k.PCB_TRACK(b)
        t.SetStart(xy(*a))
        t.SetEnd(xy(*z))
        t.SetLayer(layer)
        t.SetWidth(k.FromMM(0.2))
        t.SetNet(n)
        b.Add(t)

    ground = net("RETURN")
    zone = k.ZONE(b)
    zone.SetNet(ground)
    zone.SetLayer(k.In1_Cu)
    zone.SetMinThickness(k.FromMM(0.15))
    zone.SetIslandRemovalMode(k.ISLAND_REMOVAL_MODE_NEVER)
    zone.Outline().NewOutline()
    for point in ((0.5, 0.5), (29.5, 0.5), (29.5, 33.5), (0.5, 33.5)):
        zone.Outline().Append(xy(*point))
    b.Add(zone)

    for pin, (name, col) in enumerate(
        (("A", 22), ("B", 21), ("C", 23), ("D", 24), ("SAMPLE", 24)), 1
    ):
        n = net(name)
        y = (8, 8.9, 10.05, 10.85, 16)[pin - 1] if stripe_demo else 6 * pin
        for f, x in zip(footprints, (4, col)):
            p = k.PAD(f)
            p.SetNumber(str(pin))
            p.SetAttribute(k.PAD_ATTRIB_SMD)
            p.SetLayerSet(k.LSET.FrontMask())
            p.SetShape(k.PAD_SHAPE_CIRCLE)
            p.SetSize(xy(0.65, 0.65))
            p.SetPosition(xy(x, y))
            p.SetNet(n)
            f.Add(p)
        if name == "C" and not stripe_demo:
            for x in (7, 20):
                v = k.PCB_VIA(b)
                v.SetNet(n)
                v.SetPosition(xy(x, y))
                v.SetWidth(k.FromMM(0.5))
                v.SetDrill(k.FromMM(0.25))
                v.SetLayerPair(k.F_Cu, k.B_Cu)
                b.Add(v)
            track(n, k.F_Cu, (4, y), (7, y))
            track(n, k.In2_Cu, (7, y), (20, y))
            track(n, k.F_Cu, (20, y), (col, y))
        else:
            track(n, k.F_Cu, (4, y), (col, y))
    b.BuildConnectivity()
    k.ZONE_FILLER(b).Fill(b.Zones())
    path.parent.mkdir(parents=True, exist_ok=True)
    k.SaveBoard(str(path), b)


if __name__ == "__main__":
    write(Path(sys.argv[1]), "--stripe-demo" in sys.argv[2:])
