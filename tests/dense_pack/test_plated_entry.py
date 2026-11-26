import unittest
from shapely.geometry import Point,box
try:from cec_pipeline.dense_pack.plated_entry import evaluate_geometry
except ModuleNotFoundError:from toolkit.plated_entry import evaluate_geometry

class TestPlatedEntry(unittest.TestCase):
 def setUp(self):
  self.e=[dict(id=str(i),uuid=str(i),net='P',land=Point(x,0).buffer(.85,quad_segs=64),hole=Point(x,0).buffer(.5,quad_segs=64),center=(x,0),eligible=True) for i,x in enumerate([0,2.54])]
  self.o=[dict(id=x['id'],uuid=x['uuid'],net='P',geo=x['hole'],kind='drill') for x in self.e];self.r=dict(width_mm=1.,clearance_mm=.2,hole_mm=.25,edge_mm=.5);self.outline=box(-3,-3,6,3)
 def run_case(self,extra=(),held=()):return evaluate_geometry(self.outline,self.e,self.o+list(extra),self.r,held)
 def test_real_plated_entry(self):
  r=self.run_case();self.assertTrue(r['witness']);self.assertTrue(r['actual_conductor_connected']);self.assertTrue(all(x['positive_annular_overlap_mm2']>0 for x in r['entries']));self.assertFalse(r['release_admitted']);self.assertFalse(r['current_qualified'])
 def test_foreign_same_net_hole_not_waived(self):self.assertFalse(self.run_case([dict(id='other',uuid='foreign',net='P',geo=Point(1.27,0).buffer(.2),kind='drill')])['witness'])
 def test_keepout_not_waived(self):self.assertFalse(self.run_case([dict(id='keepout',uuid='k',net='',geo=box(1,-.2,1.5,.2),kind='keepout')])['witness'])
 def test_foreign_copper_not_waived(self):self.assertFalse(self.run_case([dict(id='G',uuid='g',net='G',geo=box(1,-.2,1.5,.2),kind='copper')])['witness'])
 def test_held_corridor_not_waived(self):self.assertFalse(self.run_case(held=[dict(id='held',net='G',geo=box(1,-.2,1.5,.2))])['witness'])
 def test_unplated_not_eligible(self):self.e[0]['eligible']=False;self.assertNotEqual(self.run_case()['status'],'analytic_plated_entry_witness')
 def test_no_annulus_not_eligible(self):self.e[0]['land']=self.e[0]['hole'];self.assertFalse(self.run_case()['witness'])
 def test_entry_clearance_not_global_exception(self):self.r['hole_mm']=.6;self.assertFalse(self.run_case()['witness'])
 def test_cutout_not_waived(self):self.outline=self.outline.difference(box(1,-.1,1.5,.1));self.assertFalse(self.run_case()['witness'])
if __name__=='__main__':unittest.main()
