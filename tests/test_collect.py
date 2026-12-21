import json
import tempfile
import unittest
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from no2pes.collect import (
    collect_rows,
    deduplicate,
    format_csv,
    mirror_theta,
    sort_rows,
    write_points_manifest,
)


def make_task(root, name, stage, r, R, theta, active=True, done=True):
    point = root / "runs" / name
    point.mkdir(parents=True)
    data = {
        "pid": name,
        "stage": stage,
        "r": r,
        "R": R,
        "theta": theta,
        "active": active,
        "status": "done" if done else "pending",
    }
    (point / "task.json").write_text(json.dumps(data), encoding="utf-8")
    if done:
        (point / "DONE").write_text("done\n", encoding="utf-8")
        (point / "2ap.tab").write_text(
            f"{R} 1.0 2.0 3.0 4.0\n", encoding="utf-8"
        )
        (point / "2app.tab").write_text(
            f"{R} 1.1 2.1 3.1 4.1\n", encoding="utf-8"
        )
        (point / "no2.wfu").write_text("wfu\n", encoding="utf-8")
    return point


class CollectTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_collects_stage1_and_stage2_and_filters(self):
        make_task(self.root, "eq", "eq", 2.2, 0.5, 90.0)
        make_task(self.root, "s2a", "stage2", 2.1, 0.5, 90.0)
        make_task(self.root, "inactive", "stage2", 2.3, 0.5, 90.0, active=False)
        rows, issues = collect_rows(self.root / "runs", stages="stage1")
        self.assertEqual([row.pid for row in rows], ["eq"])
        rows, issues = collect_rows(self.root / "runs", stages="stage2")
        self.assertEqual([row.pid for row in rows], ["s2a"])
        rows, issues = collect_rows(
            self.root / "runs", stages="all", include_inactive=True
        )
        self.assertEqual(len(rows), 3)
        self.assertFalse(issues)

    def test_csv_and_manifest(self):
        make_task(self.root, "eq", "eq", 2.2, 0.5, 90.0)
        make_task(self.root, "s2a", "stage2", 2.1, 0.5, 90.0)
        rows, _issues = collect_rows(self.root / "runs", stages="all")
        text = format_csv(rows, "hartree")
        self.assertTrue(text.startswith("r,R,theta,"))
        manifest = self.root / "data" / "calculated_points.csv"
        count = write_points_manifest(self.root / "runs", manifest)
        self.assertEqual(count, 2)
        self.assertIn("s2a", manifest.read_text(encoding="utf-8"))

    def test_dedup_prefers_stage2(self):
        make_task(self.root, "eq", "eq", 2.2, 0.5, 90.0)
        make_task(self.root, "s2a", "stage2", 2.2, 0.5, 90.0)
        rows, _issues = collect_rows(self.root / "runs", stages="all")
        rows = deduplicate(rows, "stage", [])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].stage, "stage2")

    def test_sort_and_mirror(self):
        make_task(self.root, "eq", "eq", 2.2, 0.5, 90.0)
        make_task(self.root, "s2a", "stage2", 2.1, 0.5, 30.0)
        rows, _issues = collect_rows(
            self.root / "runs", stages="all", preserve_state_order=True
        )
        rows = sort_rows(rows, "r,R,theta")
        self.assertEqual([row.pid for row in rows], ["s2a", "eq"])
        rows = mirror_theta(rows, [])
        self.assertTrue(any(row.theta == 150.0 for row in rows))


if __name__ == "__main__":
    unittest.main()
