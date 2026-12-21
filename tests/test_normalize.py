import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from no2pes.coordinates import Coord, valid_geometry
from no2pes.normalize import (
    NeighborIndex,
    Normalization,
    build_points,
    load_table,
    write_table,
)


class NormalizeTest(unittest.TestCase):
    def test_normalization_endpoints_and_roundtrip(self):
        coords = [
            Coord(1.0, 0.0, 0.0),
            Coord(2.0, 1.0, 90.0),
        ]
        norm = Normalization.from_coords(coords)
        self.assertEqual(norm.normalize(coords[0]), (0.0, 0.0, 0.0))
        self.assertEqual(norm.normalize(coords[1]), (1.0, 1.0, 1.0))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "norm.json"
            norm.save(path)
            self.assertEqual(Normalization.load(path), norm)

    def test_write_load_table_and_neighbor_index(self):
        coords = [
            Coord(1.0, 0.5, 90.0),
            Coord(2.0, 0.5, 90.0),
            Coord(3.0, 0.5, 90.0),
        ]
        norm = Normalization.from_coords(coords)
        items = [
            {
                "pid": f"p{i}",
                "stage": "test",
                "point_dir": Path("runs") / f"p{i}",
                "coords": coord,
            }
            for i, coord in enumerate(coords)
        ]
        points = build_points(items, norm)
        with tempfile.TemporaryDirectory() as tmp:
            csv_path = Path(tmp) / "table.csv"
            json_path = Path(tmp) / "table.json"
            write_table(csv_path, json_path, points, norm)
            loaded, loaded_norm = load_table(csv_path, json_path)
        self.assertEqual(len(loaded), 3)
        index = NeighborIndex(loaded, loaded_norm, cell_size=0.05)
        nearest = index.nearest(Coord(2.05, 0.5, 90.0), k=2)
        self.assertEqual([item[1].pid for item in nearest], ["p1", "p2"])

    def test_bond_length_filter(self):
        self.assertFalse(valid_geometry(Coord(1.0, 0.0, 90.0), 0.6))
        self.assertTrue(valid_geometry(Coord(2.2, 0.5, 90.0), 0.6))


if __name__ == "__main__":
    unittest.main()
