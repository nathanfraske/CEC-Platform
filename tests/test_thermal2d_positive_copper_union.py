"""Independent positive copper regions must union, never become parity holes."""
import sys
import unittest
from pathlib import Path
import numpy as np
from shapely.geometry import Polygon, box
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
from cec_thermal2d import Grid, _rasterize_polys

class PositiveCopperUnionTest(unittest.TestCase):
    def test_nested_and_overlapping_positive_regions(self):
        grid=Grid(0,0,8,8,.25)
        outer=box(0,0,7,7)
        expected=_rasterize_polys([outer],grid)
        got=_rasterize_polys([outer,box(2,2,4,4),box(3,3,6,6)],grid)
        np.testing.assert_array_equal(got,expected)

    def test_real_void_is_preserved_unless_positive_copper_fills_it(self):
        grid=Grid(0,0,8,8,.25)
        holed=Polygon(box(0,0,7,7).exterior.coords,
                       [box(2,2,5,5).exterior.coords])
        filled=box(3,3,4,4)
        expected=_rasterize_polys([holed],grid)|_rasterize_polys([filled],grid)
        got=_rasterize_polys([holed,filled,filled],grid)
        np.testing.assert_array_equal(got,expected)
        self.assertFalse(got[10,10])
        self.assertTrue(got[14,14])

    def test_empty_input(self):
        self.assertFalse(_rasterize_polys([],Grid(0,0,2,2,.25)).any())

if __name__=='__main__':unittest.main()
