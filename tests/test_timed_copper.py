from pathlib import Path
import sys
import tempfile
import unittest

import pcbnew

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import cec_timed_copper as copper


class NativeTimedCopperTest(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.path = Path(td.name)
        self.before = self.path / "before.kicad_pcb"
        self.after = self.path / "after.kicad_pcb"
        self.patch = self.path / "patch.json"
        self.output = self.path / "out.kicad_pcb"
        self.src = pcbnew.BOARD()
        for index, name in enumerate(("DP_P", "SIDE"), 1):
            self.src.Add(pcbnew.NETINFO_ITEM(self.src, name))
            fp = pcbnew.FOOTPRINT(self.src)
            fp.SetReference(f"J{index}")
            fp.SetPosition(pcbnew.VECTOR2I(5000000 * (index-1), 0))
            pad = pcbnew.PAD(fp)
            pad.SetNumber("1")
            pad.SetAttribute(pcbnew.PAD_ATTRIB_SMD)
            layer_set = pcbnew.LSET()
            layer_set.AddLayer(pcbnew.F_Cu)
            pad.SetLayerSet(layer_set)
            pad.SetSize(pcbnew.VECTOR2I(500000, 500000))
            pad.SetPosition(fp.GetPosition())
            pad.SetNet(self.src.FindNet(name))
            fp.Add(pad)
            self.src.Add(fp)
        self.line = {"type":"line","layer":"F.Cu","width":150000,"points":[[0,0],[2000000,0]]}
        self.arc = {"type":"arc","layer":"F.Cu","width":150000,
                    "points":[[0,0],[1000000,1000000],[2000000,0]]}
        self.src.Add(copper.native(self.src, "DP_P", self.line))
        self.src.Add(copper.native(self.src, "SIDE", {**self.line,"points":[[5000000,0],[7000000,0]]}))
        v = pcbnew.PCB_VIA(self.src)
        v.SetPosition(pcbnew.VECTOR2I(0,0))
        v.SetWidth(450000)
        v.SetDrill(250000)
        v.SetNet(self.src.FindNet("DP_P"))
        self.src.Add(v)
        pcbnew.SaveBoard(str(self.before), self.src)
        dst = pcbnew.LoadBoard(str(self.before))
        prev = next(t for t in dst.GetTracks() if not isinstance(t, pcbnew.PCB_VIA) and t.GetNetname()=="DP_P")
        dst.Remove(prev)
        dst.Add(copper.native(dst, "DP_P", {**self.arc, "points":self.arc["points"][::-1]}))
        pcbnew.SaveBoard(str(self.after), dst)

    def test_round_trip_and_idempotence(self):
        result = copper.export(self.before,self.after,self.patch,"DP_[PN]")
        self.assertEqual(result["DP_P"]["add"],[self.arc])
        self.assertEqual(copper.apply(self.before,self.patch,self.output),["DP_P"])
        self.assertEqual(copper.apply(self.output,self.patch,self.path/"second.kicad_pcb"),[])

    def test_unselected_and_stale_inputs_are_rejected(self):
        with self.assertRaisesRegex(ValueError,"Unselected copper"):
            copper.export(self.before,self.after,self.patch,"SIDE")
        copper.export(self.before,self.after,self.patch,"DP_[PN]")
        via = next(t for t in self.src.GetTracks() if isinstance(t,pcbnew.PCB_VIA))
        via.SetDrill(200000)
        pcbnew.SaveBoard(str(self.before),self.src)
        with self.assertRaisesRegex(ValueError,"Source geometry mismatch on DP_P"):
            copper.apply(self.before,self.patch,self.output)
        self.assertFalse(self.output.exists())

    def test_unrelated_routing_can_evolve(self):
        copper.export(self.before,self.after,self.patch,"DP_[PN]")
        revised = pcbnew.LoadBoard(str(self.before))
        revised.Add(copper.native(revised,"SIDE",{**self.line,"points":[[7000000,0],[7000000,1000000]]}))
        pcbnew.SaveBoard(str(self.before),revised)
        self.assertEqual(copper.apply(self.before,self.patch,self.output),["DP_P"])
        board=pcbnew.LoadBoard(str(self.output))
        self.assertEqual(sum(t.GetNetname()=="SIDE" for t in board.GetTracks()),2)


if __name__=="__main__":
    unittest.main()
