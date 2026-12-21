import tempfile
import unittest
import warnings
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from no2pes.coordinates import Coord, coord_tag, fmt_R, fmt_r, fmt_theta
from no2pes.grid import (
    TaskSpec,
    build_product_grid,
    build_stage1_specs,
    build_stage2_specs,
    ensure_stage2_file,
    format_points_csv,
    load_points,
    validate_lines,
)


def make_lines():
    return {
        "equilibrium": {"r": 2.2, "R": 0.5, "theta": 90.0},
        "r": [2.0, 2.2, 2.5],
        "R": [0.4, 0.5],
        "theta": [0.0, 90.0],
    }


class CoordinateTests(unittest.TestCase):
    def test_two_decimal_formatting(self):
        coord = Coord(2.2, 0.5, 90.0)
        self.assertEqual(fmt_r(coord.r), "2.20")
        self.assertEqual(fmt_R(coord.R), "0.50")
        self.assertEqual(fmt_theta(coord.theta), "90.00")
        self.assertEqual(coord_tag(coord), "r_2.20_R_0.50_th_90.00")


class GridTests(unittest.TestCase):
    def test_stage1_is_only_equilibrium(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = {"theta_range": [0, 90]}
            specs = build_stage1_specs(root, project, make_lines())
        self.assertEqual(len(specs), 1)
        self.assertEqual(specs[0].pid, "eq")
        self.assertEqual(specs[0].point_dir, root / "runs" / "stage1" / "eq")

    def test_product_grid_and_stage2_csv(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = {"theta_range": [0, 90], "min_bond": 0.6,
                       "stage2": "config/stage2.csv"}
            (root / "config").mkdir()
            (root / "config" / "lines.yaml").write_text(
                "equilibrium:\n  r: 2.2\n  R: 0.5\n  theta: 90\n"
                "r: [2.0, 2.2, 2.5]\nR: [0.4, 0.5]\ntheta: [0, 90]\n",
                encoding="utf-8",
            )
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                coords = build_product_grid(make_lines(), project)
            self.assertTrue(coords)
            path, rebuilt, count = ensure_stage2_file(root, project, rebuild=True)
            self.assertTrue(rebuilt)
            self.assertEqual(count, len(coords))
            self.assertTrue(path.is_file())
            loaded = load_points(path, equilibrium=Coord(2.2, 0.5, 90.0), min_bond=0.6)
            self.assertEqual(len(loaded), len(coords))
            self.assertTrue(format_points_csv(loaded).startswith("r,R,theta\n"))

    def test_stage2_specs_use_two_decimal_dirs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config").mkdir()
            (root / "config" / "lines.yaml").write_text(
                "equilibrium:\n  r: 2.2\n  R: 0.5\n  theta: 90\n"
                "r: [2.2]\nR: [0.5]\ntheta: [90]\n",
                encoding="utf-8",
            )
            points = root / "config" / "stage2.csv"
            points.write_text("r,R,theta\n2.10,0.50,90.0\n2.20,0.50,90.0\n", encoding="utf-8")
            project = {"theta_range": [0, 90], "min_bond": 0.6,
                       "stage2": str(points)}
            specs = build_stage2_specs(root, project)
            self.assertEqual(len(specs), 2)
            self.assertEqual(specs[0].stage, "stage2")
            self.assertEqual(
                specs[0].point_dir,
                root / "runs" / "stage2" / "r_2.10_R_0.50_th_90.00",
            )
            self.assertEqual(specs[0].pid, "stage2_r2.10_R0.50_th90.00")

    def test_stage2_collision_after_rounding_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config").mkdir()
            (root / "config" / "lines.yaml").write_text(
                "equilibrium:\n  r: 2.2\n  R: 0.5\n  theta: 90\n"
                "r: [2.2]\nR: [0.5]\ntheta: [90]\n",
                encoding="utf-8",
            )
            points = root / "config" / "stage2.csv"
            points.write_text(
                "r,R,theta\n2.101,0.50,90.0\n2.104,0.50,90.0\n",
                encoding="utf-8",
            )
            project = {"theta_range": [0, 90], "min_bond": 0.6,
                       "stage2": str(points)}
            with self.assertRaises(ValueError):
                build_stage2_specs(root, project)

    def test_load_points_canonicalizes_R_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "points.csv"
            path.write_text("r,R,theta\n2.0,0.0,20.0\n", encoding="utf-8")
            coords = load_points(path, equilibrium=Coord(2.2, 0.5, 90.0))
        self.assertEqual(coords[0].theta, 90.0)


if __name__ == "__main__":
    unittest.main()
