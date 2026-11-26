import unittest,copy
from pathlib import Path
try:from cec_pipeline.dense_pack import workbench as w,channels as ch,frontier as f
except ModuleNotFoundError:from toolkit import workbench as w,channels as ch,frontier as f
from shapely.geometry import box
def policy(kind='control'):
    return dict(id='wire',pads=['X:1','Y:2'],layers=['F.Cu'],max_vias=0,reason='test',design_rule_class='Default',**{'class':kind})
def project():
    c=dict(name='Default',track_width=.2,diff_pair_width=.22,diff_pair_gap=.30,clearance=.2,via_drill=.3,via_diameter=.6)
    return {'board':{'design_settings':{'rules':dict(min_track_width=.2,min_clearance=.2,min_copper_edge_clearance=.5,min_hole_clearance=.25,min_via_diameter=.5,min_via_annular_width=.1)}},'net_settings':{'classes':[c]}}
class DesignChecks(unittest.TestCase):
    def test_class_never_under_minimum(self):
        r=policy('dc_distribution');r['trial_min_width_mm']=1.
        self.assertEqual(w.compile_contract({'version':1,'connections':[r]},project())[0]['width_mm'],1.)
    def test_missing_reference(self):
        with self.assertRaises(ValueError):w.compile_contract({'version':1,'connections':[policy('clock')]},project())
    def test_unilateral_differential(self):
        r=policy('differential');r.update(reference_net='g',mate_id='absent')
        with self.assertRaises(ValueError):w.compile_contract({'version':1,'connections':[r]},project())
    def test_same_net_mechanically_different_branches(self):
        dc=policy('dc_distribution');kel=policy('kelvin');kel.update(id='sense',pads=['X:1','Z:3'],pickup_constraint='private')
        rows=w.compile_contract({'version':1,'connections':[kel,dc]},project())
        self.assertNotEqual(w.pending(rows[0]),w.pending(rows[1]))
    def test_shared_channel_cannot_be_double_counted(self):
        from types import SimpleNamespace
        def land(x,y):return box(x-.2,y-.2,x+.2,y+.2)
        pads={p:{0:[(n,land(x,y))]} for p,n,x,y in [('A:1','a',1,3),('B:1','a',5,3),('C:1','b',3,1),('D:1','b',3,5)]}
        ly={'pads':pads,'outline':box(0,0,6,6),'layer_id':{'F.Cu':0},'index':{'F.Cu':ch.Index([])}};held=[];req=dict(width_mm=.25,clearance_mm=.2,edge_mm=.5,hole_mm=.25,layers=['F.Cu'],**{'class':'clock'})
        self.assertEqual(ch.corridor(ly,dict(req,id='ab',pads=['A:1','B:1']),held)['status'],'planar_witness')
        second=ch.corridor(ly,dict(req,id='cd',pads=['C:1','D:1']),held)
        if second['status']=='planar_witness':self.assertGreaterEqual(held[0][1].geo.distance(held[1][1].geo),.19)
        else:self.assertEqual(second['status'],'no_planar_witness_in_budget')
    def test_drilled_centers_not_escape_anchors(self):
        p=box(-.7,-.7,.7,.7);hole=box(-.2,-.2,.2,.2)
        self.assertNotIn((0,0),ch.anchors(p,[hole],.2));self.assertTrue(ch.anchors(p,[hole],.2))
    def test_compare_does_not_count_dc_length_as_signal_regression(self):
        before={'policy_digest':'x','pcb_sha256':'1','connections':[{'class':'dc_distribution','net':'rail','id':'b','status':'planar_witness','length_mm':2}]}
        after=copy.deepcopy(before);after['connections'][0]['length_mm']=10
        result=w.compare(before,after);self.assertTrue(result['no_sampled_regressions']);self.assertFalse(result['release_admitted'])
    def test_vanished_coverage_cannot_pass(self):
        a={'policy_digest':'a','pcb_sha256':'1','connections':[],'local_escapes':[]};b=dict(a);del b['local_escapes']
        with self.assertRaises(ValueError):w.compare(a,b)
    def test_no_electrical_trade_for_smaller_outline(self):
        a={'policy_digest':'p','pcb_sha256':'1','connections':[{'class':'crystal','id':'r','net':'s','status':'planar_witness','length_mm':2}]}
        b=copy.deepcopy(a);b['connections'][0].update(status='forbidden_layer_transfer')
        self.assertFalse(w.compare(a,b)['no_sampled_regressions'])
    def test_mismatched_policy_rejected(self):
        with self.assertRaises(ValueError):w.compare({'policy_digest':'a'},{'policy_digest':'b'})
    def test_bad_board_cannot_overwrite_an_existing_project(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(FileExistsError):f.copy_project(Path(d)/'absent',d)
    def test_opposite_courtyard_is_not_a_free_pass(self):
        from shapely.geometry import Polygon
        empty=Polygon();candidate=dict(side=True,pads=box(1,1,2,2),body=box(1,1,2,2),thru=empty)
        opposite=dict(side=False,pads=empty,body=box(4,4,5,5),thru=box(1.1,1.1,1.7,1.7))
        self.assertFalse(f.check_pose(candidate,[opposite],box(0,0,6,6),{True:[],False:[]},.1))
    def test_external_seated_plug_blocks_clean_native_site(self):
        from shapely.geometry import Polygon
        p=dict(side=False,pads=box(1,1,2,2),body=box(1,1,2,2),thru=Polygon())
        self.assertFalse(f.check_pose(p,[],box(0,0,6,6),{False:[box(1.1,1.1,3,3)]},.1))
