"""Synthetic regressions run without pcbnew: python -m unittest discover -s tests."""
import sys,unittest
from pathlib import Path
local=Path(__file__).resolve().parents[1]/'toolkit'
if local.exists():sys.path.insert(0,str(local))
else:
 from cec_pipeline.dense_pack import escape as installed_escape
 sys.modules.setdefault('escape',installed_escape)
from escape import *
from shapely.geometry import box

def board():
 p=Pad('p','signal',{'F.Cu':box(-.2,-.2,.2,.2)})
 return BoardGeometry({'p':p},boundary=box(-5,-5,5,5))

class EscapeTests(unittest.TestCase):
 def test_local_departure_not_full_route(self):
  r=check_escape(board(),'p');self.assertEqual(r.status,'legal');self.assertTrue(all(w['local_only'] for w in r.witnesses));self.assertTrue(all(w['reference_verified'] is None for w in r.witnesses))
 def test_tight_row_expanded_obstacles(self):
  g=board();g.copper=[Copper('row','other','F.Cu',box(-3,-3,3,3).difference(box(-.35,-.35,.35,.35)))]
  self.assertEqual(check_escape(g,'p',EscapeIntent(allow_vias=False)).status,'blocked')
 def test_pad_width_sensitive_vs_power(self):
  g=board();g.copper=[Copper('upper','o','F.Cu',box(-4,.3,4,4)),Copper('lower','o','F.Cu',box(-4,-4,4,-.3))]
  fine=check_escape(g,'p',EscapeIntent(width_mm=.1,clearance_mm=.05,allow_vias=False,max_vias=0))
  power=check_escape(g,'p',EscapeIntent(width_mm=.65,clearance_mm=.1,allow_vias=True))
  self.assertEqual(fine.status,'legal');self.assertEqual(power.status,'blocked')
 def test_via_land_clipping_not_center_point(self):
  g=board();g.copper=[Copper('bottom','other','B.Cu',box(-5,-5,5,5))]
  r=check_escape(g,'p');self.assertEqual(r.status,'legal');self.assertFalse(any(w['vias'] for w in r.witnesses));self.assertIn('via_land_or_drill_clipping',r.reasons)
 def test_via_middle_layer_checked(self):
  g=board();g.layers=('F.Cu','In1.Cu','B.Cu');g.copper=[Copper('inner','other','In1.Cu',box(-5,-5,5,5))]
  r=check_escape(g,'p');self.assertFalse(any(w['vias'] for w in r.witnesses))
 def test_via_annulus_and_permissions(self):
  g=board();r=check_escape(g,'p',EscapeIntent(via_diameter_mm=.4,via_drill_mm=.3,minimum_annulus_mm=.15));self.assertIn('via_annulus_below_minimum',r.reasons);self.assertFalse(any(w['vias'] for w in r.witnesses))
  r=check_escape(g,'p',EscapeIntent(max_vias=0));self.assertFalse(any(w['vias'] for w in r.witnesses))
 def test_no_reference_unknown_not_pass(self):
  r=check_escape(board(),'p',EscapeIntent(require_reference=True,reference_net='return'));self.assertEqual(r.status,'unknown');self.assertFalse(r.witnesses)
 def test_disconnected_return_blocked(self):
  g=board();g.references=[Reference('return','B.Cu',box(-5,-5,5,5),False)]
  self.assertEqual(check_escape(g,'p',EscapeIntent(require_reference=True,reference_net='return')).status,'blocked')
 def test_connected_return_witness(self):
  g=board();g.references=[Reference('return','B.Cu',box(-5,-5,5,5),True)]
  self.assertEqual(check_escape(g,'p',EscapeIntent(require_reference=True,reference_net='return')).status,'legal')
 def test_through_pad_starts_on_annulus_not_hole(self):
  g=board();drill=Point(0,0).buffer(.3);land=Point(0,0).buffer(.75);g.pads['p']=Pad('p','signal',{'F.Cu':land,'B.Cu':land},drill,True);g.drills=[drill]
  r=check_escape(g,'p',EscapeIntent(allow_vias=False));self.assertEqual(r.status,'legal')
  for w in r.witnesses:
   for s in w['segments']:self.assertFalse(LineString([s['start'],s['end']]).buffer(s['width_mm']/2).intersects(drill.buffer(-1e-7)))
 def test_drill_and_board_clipping(self):
  g=board();g.boundary=box(-.3,-.3,.3,.3);self.assertEqual(check_escape(g,'p').status,'blocked')
  g=board();g.drills=[box(-3,-3,3,3).difference(box(-.3,-.3,.3,.3))];self.assertEqual(check_escape(g,'p').status,'blocked')
 def test_unknown_missing_geometry_budget(self):
  g=board();g.metadata['unmodeled_geometry']=['unsupported arc'];self.assertEqual(check_escape(g,'p').status,'unknown')
  g=board();g.copper=[Copper('row','o','F.Cu',box(-3,-3,3,3).difference(box(-.35,-.35,.35,.35)))];self.assertEqual(check_escape(g,'p',budget=SearchBudget(max_candidates=1)).status,'unknown')
 def test_intent_json_and_index_reuse(self):
  g=board();idx=EscapeIndex(g);it=escape_intent_from_dict({'allowed_layers':['F.Cu'],'allow_vias':False,'max_vias':0})
  r=check_escape(g,'p',it,index=idx);self.assertEqual(r.status,'legal');self.assertIsInstance(r.to_dict(),dict)
 def test_drill_broadphase_larger_than_copper_clearance(self):
  g=board();g.drills=[Point(1.25,.45).buffer(.1)];idx=EscapeIndex(g)
  # Copper clearance .1 would miss; drill clearance .4 must catch it.
  ok,why=idx.clear(Point(1.25,0).buffer(.1),'F.Cu','signal',.1,.4)
  self.assertFalse(ok);self.assertTrue(why.startswith('drill:'))
 def test_outer_land_minimum_edge_clearance(self):
  g=board();g.boundary=box(-1,-1,1,1);idx=EscapeIndex(g)
  ok,_=idx.clear(Point(.65,0).buffer(.1),'F.Cu','signal',0,0,.5)
  self.assertFalse(ok)
 def test_native_rules_cannot_be_weakened_by_defaults(self):
  g=board();g.boundary=box(-.8,-.8,.8,.8);g.metadata['native_rules']={'min_copper_edge_clearance_mm':.5,'drill_clearance_mm':.25}
  self.assertEqual(check_escape(g,'p').status,'blocked')
 def test_project_class_and_minima_are_generic(self):
  pro={'net_settings':{'classes':[{'name':'Default','track_width':.2,'clearance':.2,'via_diameter':.6,'via_drill':.3},{'name':'Heavy','track_width':1.,'clearance':.3,'via_diameter':.8,'via_drill':.4,'priority':0}],'netclass_patterns':[{'netclass':'Heavy','pattern':'rail*'}]},'board':{'design_settings':{'rules':{'min_track_width':.2,'min_copper_edge_clearance':.5,'min_hole_clearance':.25}}}}
  a,_=project_escape_intent(pro,net='rail42',overrides={'width_mm':.1,'max_vias':0});self.assertEqual(a.width_mm,1.);self.assertEqual(a.max_vias,0);self.assertEqual(a.min_copper_edge_clearance_mm,.5)
  b,_=project_escape_intent(pro,'Default',overrides={'width_mm':.1});self.assertEqual(b.width_mm,.2)
 def test_exact_land_width_medial_anchor(self):
  g=board();g.pads['p']=Pad('p','signal',{'F.Cu':box(-.1,-.3,.1,.3)})
  r=check_escape(g,'p',EscapeIntent(width_mm=.2,allow_vias=False));self.assertEqual(r.status,'legal')
 def test_simultaneous_individual_witness_conflict(self):
  a=dict(net='a',segments=[dict(layer='F.Cu',start=[-1,0],end=[1,0],width_mm=.15)],vias=[])
  b=dict(net='b',segments=[dict(layer='F.Cu',start=[0,-1],end=[0,1],width_mm=.15)],vias=[])
  self.assertFalse(check_joint_witnesses(a,b)['mutually_clear'])
  b['segments'][0]['layer']='B.Cu';self.assertTrue(check_joint_witnesses(a,b)['mutually_clear'])
 def test_reference_not_fabricated_by_disjoint_layers(self):
  g=board();g.references=[Reference('r','A',box(-5,-5,0,5),True),Reference('r','B',box(0,-5,5,5),True)]
  it=EscapeIntent(require_reference=True,reference_net='r')
  # This local projection needs both halves; neither plane alone is continuous.
  from escape import _reference
  self.assertFalse(_reference(g,it,LineString([(-1,0),(1,0)]).buffer(.1))[0])
 def test_reference_not_inherited_by_detached_pour_lobe(self):
  a,b=box(0,0,1,1),box(3,0,4,1)
  refs=native_reference_islands('r','L',unary_union([a,b]),[box(.1,.1,.9,.9)])
  self.assertEqual([v.connected for v in sorted(refs,key=lambda x:x.shape.centroid.x)],[True,None])

if __name__=='__main__':unittest.main()
