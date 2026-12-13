"""Generate the two-via transfer coupon used by the native thermal controls."""


def write_via_coupon(path):
    import pcbnew as k
    import cec_swig_guard

    cec_swig_guard.pin()
    board = k.BOARD()
    board.SetCopperLayerCount(2)
    net = k.NETINFO_ITEM(board, "12V")
    board.Add(net)
    xy = k.VECTOR2I_MM
    edge = k.PCB_SHAPE(board)
    edge.SetShape(k.SHAPE_T_RECT)
    edge.SetStart(xy(0, 0))
    edge.SetEnd(xy(80, 30))
    edge.SetLayer(k.Edge_Cuts)
    board.Add(edge)
    for layer, x, x0, ref in ((k.F_Cu, 5, 1, "J_IN1"), (k.B_Cu, 75, 39, "J_OUT1")):
        fp = k.FOOTPRINT(board)
        fp.SetReference(ref)
        fp.SetLayer(layer)
        board.Add(fp)
        pad = k.PAD(fp)
        pad.SetNumber("1")
        pad.SetAttribute(k.PAD_ATTRIB_SMD)
        pad.SetShape(k.PAD_SHAPE_RECT)
        pad.SetSize(xy(6, 16))
        layers = k.LSET()
        layers.AddLayer(layer)
        pad.SetLayerSet(layers)
        pad.SetPosition(xy(x, 15))
        pad.SetNet(net)
        fp.Add(pad)
        zone = k.ZONE(board)
        zone.SetLayer(layer)
        zone.SetNet(net)
        zone.SetPadConnection(k.ZONE_CONNECTION_FULL)
        zone.SetMinThickness(k.FromMM(0.15))
        zone.Outline().NewOutline()
        for u, v in ((x0, 1), (x0 + 40, 1), (x0 + 40, 29), (x0, 29)):
            zone.Outline().Append(xy(u, v))
        board.Add(zone)
    for y in (12, 18):
        via = k.PCB_VIA(board)
        via.SetPosition(xy(40, y))
        via.SetViaType(k.VIATYPE_THROUGH)
        via.SetLayerPair(k.F_Cu, k.B_Cu)
        via.SetWidth(k.FromMM(0.65))
        via.SetDrill(k.FromMM(0.30))
        via.SetNet(net)
        board.Add(via)
    board.BuildConnectivity()
    k.ZONE_FILLER(board).Fill(board.Zones())
    board.BuildConnectivity()
    if board.GetConnectivity().GetUnconnectedCount(False) or not k.SaveBoard(str(path), board):
        raise ValueError("Unable to generate the via transfer control")
