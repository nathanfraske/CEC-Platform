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

    def test_windowed_samples_match_full_grid_including_exact_seams_and_edges(self):
        from shapely import contains_xy
        from shapely.ops import unary_union
        for pitch in (.12, .4, .8):
            grid = Grid(-4.7, -2.35, 8, 9, pitch)
            x, y = grid.xc, grid.yc
            regions = [
                box(x[1], y[2], x[5], y[9]),
                box(x[5], y[2], x[10], y[9]),
                box(0, 1, 3, 4).difference(box(1, 2, 2, 3)),
                box(-9, -9, -6, -5),
            ]
            for polygons in ([p] for p in regions):
                actual = _rasterize_polys(polygons, grid)
                expected = contains_xy(polygons[0], *np.meshgrid(x, y))
                np.testing.assert_array_equal(actual, expected)
            expected = contains_xy(unary_union(regions), *np.meshgrid(x, y))
            np.testing.assert_array_equal(_rasterize_polys(regions, grid), expected)
            self.assertTrue(expected[4, 5])

    def test_empty_input(self):
        self.assertFalse(_rasterize_polys([],Grid(0,0,2,2,.25)).any())

if __name__=='__main__':unittest.main()
