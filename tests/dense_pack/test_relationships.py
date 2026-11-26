"""Standalone stdlib regressions: python -m unittest discover -s tests."""
import copy
import importlib.util
import math
from pathlib import Path
import sys,os
import unittest

P = Path(__file__).resolve().parents[1]
if (P/"toolkit/relationships.py").exists():
    spec = importlib.util.spec_from_file_location("relationships", P/"toolkit/relationships.py")
    r = importlib.util.module_from_spec(spec);spec.loader.exec_module(r)
else:
    from cec_pipeline.dense_pack import relationships as r
    P=Path(os.environ.get("CEC_DENSE_EVIDENCE_DIR",P))


def part(x, y, face="F", pads=None):
    return {"origin": [x, y], "angle_deg": 0, "face": face,
            "pads": pads or {"1": {"xy": [x, y], "net": "s"},
                             "2": {"xy": [x+1, y], "net": "r"}}, "courtyard": []}


def fixture():
    return {"parts": {"owner": part(0, 0), "child": part(1, 1)},
            "stack": {"board_thickness_mm": 1.6}}


def bypass():
    return {"id": "sensitive", "kind": "bypass", "owner": "owner", "child": "child",
            "required_roles": ["supply", "return"], "pairs": [
                {"owner_pad": "1", "child_pad": "1", "role": "supply", "max_mm": 2, "same_net": True},
                {"owner_pad": "2", "child_pad": "2", "role": "return", "max_mm": 2, "same_net": True}]}


class RelationshipsTest(unittest.TestCase):
    def test_import_is_native_free(self):
        import os
        import subprocess
        root = Path(__file__).resolve().parents[2]
        subprocess.run([sys.executable, "-c",
                        "import sys; import cec_pipeline.dense_pack.relationships; assert 'pcbnew' not in sys.modules"],
                       env={**os.environ, "PYTHONPATH": str(root / "src")}, check=True)

    def test_named_supply_and_ground(self):
        result = r.evaluate_relationships(fixture(), {"relationships": [bypass()]})
        self.assertTrue(result["within_intent"])
        self.assertAlmostEqual(result["relationships"][0]["loop_proxy_mm"], 2*math.sqrt(2)+2)

    def test_sensitive_return_not_hidden_by_close_supply(self):
        s = fixture(); s["parts"]["child"]["pads"]["1"]["xy"] = [.01, 0]
        s["parts"]["child"]["pads"]["2"]["xy"] = [10, 0]
        out = r.evaluate_relationships(s, {"relationships": [bypass()]})
        self.assertTrue(out["blocked"])
        self.assertEqual(out["relationships"][0]["violations"][0]["role"], "return")

    def test_wrong_numbered_pad_net(self):
        s = fixture(); s["parts"]["child"]["pads"]["1"]["net"] = "wrong"
        self.assertTrue(r.evaluate_relationships(s, {"relationships": [bypass()]})["blocked"])

    def test_cross_face_penalty(self):
        s = fixture(); s["parts"]["child"]["face"] = "B"
        out = r.evaluate_relationships(s, {"relationships": [bypass()]})["relationships"][0]
        self.assertAlmostEqual(out["cross_face_penalty_mm"], 3.2)

    def test_unknown_cross_face_stack_is_not_pass(self):
        s = fixture(); s.pop("stack"); s["parts"]["child"]["face"] = "B"
        self.assertFalse(r.evaluate_relationships(s, {"relationships": [bypass()]})["within_intent"])

    def test_explicit_same_face_gate(self):
        s = fixture(); s["parts"]["child"]["face"] = "B"; rel = bypass(); rel["required_face"] = "same"
        self.assertTrue(r.evaluate_relationships(s, {"relationships": [rel]})["blocked"])

    def test_required_return_missing(self):
        rel = bypass(); rel["pairs"].pop()
        self.assertTrue(r.evaluate_relationships(fixture(), {"relationships": [rel]})["blocked"])

    def test_loop_budget(self):
        rel = bypass(); rel["max_loop_proxy_mm"] = 4
        self.assertTrue(r.evaluate_relationships(fixture(), {"relationships": [rel]})["blocked"])

    def test_missing_pad_is_explicit(self):
        rel = bypass(); rel["pairs"][0]["owner_pad"] = "missing"
        out = r.evaluate_relationships(fixture(), {"relationships": [rel]})
        self.assertFalse(out["validation"]["valid"]); self.assertTrue(out["blocked"])

    def test_two_owner_ambiguity(self):
        s = fixture(); s["parts"]["second"] = part(20, 20)
        intent = {"ownership": {"owner_candidates": ["owner", "second"], "excluded_nets": ["r"], "children": [{"child": "child"}]}}
        self.assertEqual(r.resolve_ownership(s, intent)[0]["status"], "ambiguous")
        self.assertFalse(r.evaluate_relationships(s, intent)["within_intent"])

    def test_explicit_owner_over_shared_power(self):
        intent = {"ownership": {"children": [{"child": "child", "owner": "owner"}]}}
        self.assertEqual(r.resolve_ownership(fixture(), intent)[0]["status"], "explicit")

    def test_unique_net_owner(self):
        intent = {"ownership": {"owner_candidates": ["owner"], "children": [{"child": "child"}]}}
        self.assertEqual(r.resolve_ownership(fixture(), intent)[0]["status"], "unique_net_candidate")

    def test_overlapping_group_ownership(self):
        intent = {"groups": [{"id": "a", "members": ["child"]}, {"id": "b", "members": ["child"]}]}
        self.assertFalse(r.validate_intent(intent, fixture())["valid"])

    def test_rigid_preserves_numbered_pair_distance(self):
        s = fixture(); p = r.propose_templates(s, {"groups": [{"id": "g", "members": ["owner", "child"], "rotation_deg": 90, "anchor": {"part": "owner", "target": [10, 20]}}]})["proposals"][0]
        t = r.transform_snapshot(s, p["poses"])
        self.assertAlmostEqual(math.dist(t["parts"]["owner"]["pads"]["1"]["xy"], t["parts"]["child"]["pads"]["1"]["xy"]), math.sqrt(2))

    def test_native_face_flip_cannot_be_faked(self):
        with self.assertRaises(ValueError):r.transform_snapshot(fixture(), {"child": {"face": "B"}})

    def test_owner_relative_real_pad(self):
        s = fixture(); intent = {"groups": [{"id": "g", "kind": "flexible", "members": ["owner", "child"], "pad_local": [{"owner": {"part": "owner", "pad": "2"}, "child": {"part": "child", "pad": "1"}, "offset": [0, .5]}]}]}
        p = r.propose_templates(s, intent)["proposals"][0]
        t = r.transform_snapshot(s, p["poses"])
        self.assertEqual(t["parts"]["child"]["pads"]["1"]["xy"], [1, .5])

    def test_quadrant(self):
        g = {"id": "g", "members": ["owner"], "quadrant": "SE", "bounds": [0, 0, 100, 80]}
        p = r.propose_templates(fixture(), {"groups": [g]})["proposals"][0]
        self.assertEqual(p["poses"]["owner"]["origin"], [75, 60])

    def test_grid(self):
        g = {"id": "g", "kind": "flexible", "members": ["owner", "child"], "grid": {"columns": 1, "pitch": [3, 4]}}
        p = r.propose_templates(fixture(), {"groups": [g]})["proposals"][0]
        self.assertEqual(p["poses"]["child"]["origin"], [0, 4])

    def test_lane(self):
        g = {"id": "g", "kind": "flexible", "members": ["owner", "child"], "lane": {"axis": "y", "coordinate": 8, "pitch": 3, "start": 2}}
        p = r.propose_templates(fixture(), {"groups": [g]})["proposals"][0]
        self.assertEqual(p["poses"]["child"]["origin"], [8, 5])

    def test_arrangement_mirror_preserves_pad_chirality(self):
        g = {"id": "g", "kind": "flexible", "members": ["owner", "child"], "mirror": {"axis": "x", "coordinate": 5}}
        p = r.propose_templates(fixture(), {"groups": [g]})["proposals"][0]
        t = r.transform_snapshot(fixture(), p["poses"])
        self.assertEqual(t["parts"]["owner"]["pads"]["2"]["xy"], [11, 0])

    def test_rigid_mirror_rejected(self):
        g = {"id": "g", "members": ["owner"], "mirror": {"axis": "x", "coordinate": 5}}
        self.assertTrue(r.propose_templates(fixture(), {"groups": [g]})["errors"])

    def test_symmetry(self):
        g = {"id": "g", "kind": "flexible", "members": ["owner", "child"], "symmetry": {"axis": "x", "coordinate": 4, "pairs": [["owner", "child"]]}}
        p = r.propose_templates(fixture(), {"groups": [g]})["proposals"][0]
        self.assertEqual(p["poses"]["child"]["origin"], [8, 0])

    def test_split_numbered_land_ambiguity(self):
        s = fixture(); s["parts"]["owner"]["pads"]["1"]["additional_lands"] = [{"xy": [4, 4], "net": "s"}]
        out = r.evaluate_relationships(s, {"relationships": [bypass()]})
        self.assertTrue(out["blocked"])

    def test_no_source_mutation(self):
        s = fixture(); original = copy.deepcopy(s)
        r.evaluate_relationships(s, {"relationships": [bypass()]}, {"child": {"origin": [4, 4]}})
        self.assertEqual(s, original)

    def test_default_bypass_requires_real_return(self):
        rel = bypass(); rel.pop('required_roles'); rel['pairs'].pop()
        self.assertTrue(r.evaluate_relationships(fixture(), {'relationships':[rel]})['blocked'])

    def test_large_EP_gap_is_not_body_centroid(self):
        poly=lambda x,y,X,Y:{'outer':[[x,y],[X,y],[X,Y],[x,Y]],'holes':[]}
        a={'polygons':{'B':[poly(-3,-3,3,3)]}}
        b={'polygons':{'B':[poly(4,-.2,5,.2)]}}
        self.assertAlmostEqual(r.copper_gap(a,b),1)

    def test_copper_hole_is_not_conductive(self):
        a={'polygons':{'B':[{'outer':[[-4,-4],[4,-4],[4,4],[-4,4]],'holes':[[[-2,-2],[2,-2],[2,2],[-2,2]]]}]}}
        b={'polygons':{'F':[{'outer':[[-.5,-.5],[.5,-.5],[.5,.5],[-.5,.5]],'holes':[]}]}}
        self.assertAlmostEqual(r.copper_gap(a,b),1.5)

    def test_unknown_copper_gap_is_unqualified(self):
        rel=bypass();rel['pairs'][1]['metric']='copper_gap'
        self.assertFalse(r.evaluate_relationships(fixture(),{'relationships':[rel]})['within_intent'])

    def test_actual_w1_crystal_is_not_admitted_by_rigid_group(self):
        import json
        witness=P/'child-evidence/comparison.json'
        if not witness.exists():self.skipTest('run child-evidence/witness.py to bind native evidence')
        data=json.loads(witness.read_text())
        row=next(x for x in data['results']['w1']['relationships'] if x['id']=='crystal-sensitive-legs')
        self.assertEqual(row['status'],'blocked')
        self.assertGreater(next(p['distance_mm'] for p in row['pairs'] if p['role']=='negative'),8)

    def test_child_enumeration_is_numbered_pad_local(self):
        s=fixture();ps=r.propose_child_positions(s,bypass(),'child',[[0,1]],angles_deg=[0,90])
        self.assertEqual(len(ps),2)
        for p in ps:
            t=r.transform_snapshot(s,p['poses'])
            self.assertEqual(t['parts']['child']['pads']['1']['xy'],[0,1])
            self.assertIn('requires_geometry_gate',p)

    def test_actual_native_delta_matches_every_numbered_land(self):
        import json
        a=P/'child-evidence/w1-snapshot.json';b=P/'child-evidence/cpu-after-snapshot.json'
        if not a.exists() or not b.exists():self.skipTest('native witness not generated')
        source=json.loads(a.read_text());actual=json.loads(b.read_text());name='C_MCU_CPU'
        old=source['parts'][name]
        posed=r.transform_snapshot(source,{name:{'origin':[43.5,56],'angle_deg':old['angle_deg']-90}})
        for number,pad in actual['parts'][name]['pads'].items():
            self.assertLess(math.dist(pad['xy'],posed['parts'][name]['pads'][number]['xy']),1e-6)

    def test_selected_corridor_pass_does_not_waive_declared_proximity(self):
        import json
        p=P/'child-evidence/selected-summary.json'
        if not p.exists():self.skipTest('selected native witness not generated')
        d=json.loads(p.read_text());self.assertTrue(d['no_sampled_regressions_vs_parent'])
        self.assertTrue(d['no_sampled_regressions_vs_W1'])
        self.assertTrue(d['remaining_declared_target_failures'])
        self.assertFalse(d['release_admitted'])


if __name__ == "__main__":unittest.main()
