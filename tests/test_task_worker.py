from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import shutil
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

try:
    from no2pes.coordinates import Coord
except Exception:
    module = types.ModuleType("no2pes.coordinates")

    @dataclasses.dataclass(frozen=True)
    class Coord:
        r: float
        R: float
        theta: float

    def coord_to_dict(coord):
        return {
            "r": float(coord.r),
            "R": float(coord.R),
            "theta": float(coord.theta),
        }

    def coord_from_dict(data):
        return Coord(
            float(data["r"]), float(data["R"]), float(data["theta"])
        )

    module.Coord = Coord
    module.coord_to_dict = coord_to_dict
    module.coord_from_dict = coord_from_dict
    sys.modules["no2pes.coordinates"] = module
    import no2pes

    no2pes.coordinates = module

from no2pes import task, workqueue, worker
from no2pes.scheduler import Logger, _record_existing_terminal_failures


REPO_ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = REPO_ROOT / "template.in"


def _write_executable(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)


class TaskTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _create(self, name="point", coords=None, force=False):
        point = self.root / "runs" / name
        coords = coords or Coord(2.2, 0.4, 90.0)
        data = task.create_task(
            point, TEMPLATE, "pid-" + name, "stage2", coords, self.root,
            force=force
        )
        return point, data

    def test_create_task_writes_inputs_and_preserves_done(self):
        point, data = self._create()
        self.assertTrue((point / "point.inp").exists())
        text = (point / "point.inp").read_text(encoding="utf-8")
        self.assertIn("roo=2.2", text)
        self.assertIn("R=0.4", text)
        self.assertIn("theta=90.0", text)
        task_json = json.loads((point / "task.json").read_text())
        self.assertEqual(task_json["pid"], "pid-point")
        self.assertEqual(task_json["status"], "pending")
        self.assertEqual(task_json["attempt"], 0)
        self.assertEqual(task_json["input"], "point.inp")
        self.assertTrue(task_json["input_sha256"])
        self.assertTrue(task_json["template_sha256"])
        self.assertEqual(task_json["coords"]["r"], 2.2)
        job_text = (point / "job.sh").read_text(encoding="utf-8")
        self.assertIn("#BSUB -q serial", job_text)
        self.assertIn("#BSUB -n 8", job_text)
        self.assertIn("no2pes.point_runner", job_text)
        self.assertTrue(os.access(point / "job.sh", os.X_OK))

        task.update_task(point, attempt=3)
        task.write_done(point, {"pid": "pid-point"})
        done_text = (point / "DONE").read_text(encoding="utf-8")
        again = task.create_task(
            point, TEMPLATE, "pid-point", "stage2", Coord(2.2, 0.4, 90.0),
            self.root
        )
        self.assertEqual(again["status"], "done")
        self.assertEqual(again["attempt"], 3)
        self.assertTrue(task.is_done(point))
        self.assertEqual((point / "DONE").read_text(), done_text)
        self.assertEqual(task.read_done(point)["pid"], "pid-point")

        with self.assertRaises(RuntimeError):
            task.create_task(
                point, TEMPLATE, "pid-point", "stage2",
                Coord(2.2, 0.5, 90.0), self.root
            )

    def test_archive_attempt_moves_only_result_files(self):
        point, _ = self._create()
        names = ["2ap.tab", "2app.tab", "no2.wfu", "point.out", "job.out",
                 "job.err"]
        for name in names:
            (point / name).write_text("x", encoding="utf-8")
        (point / "tmp").mkdir()
        (point / "tmp" / "scratch").write_text("x", encoding="utf-8")
        protected = ["task.json", "timing.json", "point.inp", "DONE",
                     "FAILED"]
        for name in protected:
            (point / name).write_text("keep", encoding="utf-8")

        target = task.archive_attempt(point, 0)
        self.assertEqual(target, point / "archive" / "attempt_000")
        for name in names:
            self.assertFalse((point / name).exists())
            self.assertTrue((target / name).exists())
        self.assertFalse((point / "tmp").exists())
        self.assertTrue((target / "tmp" / "scratch").exists())
        for name in protected:
            self.assertTrue((point / name).exists())

        (point / "2ap.tab").write_text("again", encoding="utf-8")
        second = task.archive_attempt(point, 0)
        self.assertNotEqual(second, target)
        self.assertTrue(second.name.startswith("attempt_000_"))

        empty = self.root / "runs" / "empty"
        empty.mkdir(parents=True)
        (empty / "task.json").write_text("{}", encoding="utf-8")
        self.assertIsNone(task.archive_attempt(empty, 1))

    def test_archive_attempt_removes_residue_outputs(self):
        point, _ = self._create()
        (point / "2ap.tab").write_text("tab", encoding="utf-8")
        residue = [
            "no2.wfu.failed",
            "point.out_001",
            "point.out_002",
            "point.out.003",
            "job.out.001",
            "job.err.001",
        ]
        for name in residue:
            (point / name).write_text("x", encoding="utf-8")
        target = task.archive_attempt(point, 0, archive_wfu=False)
        self.assertTrue(target.is_dir())
        for name in residue:
            self.assertFalse((point / name).exists(), name)
            self.assertFalse((target / name).exists(), name)
        self.assertTrue((target / "2ap.tab").exists())

    def test_archive_attempt_can_drop_wfu_and_tmp(self):
        point, _ = self._create()
        (point / "no2.wfu").write_text("wfu", encoding="utf-8")
        (point / "2ap.tab").write_text("tab", encoding="utf-8")
        (point / "tmp").mkdir()
        (point / "tmp" / "scratch").write_text("x", encoding="utf-8")

        target = task.archive_attempt(
            point,
            0,
            archive_wfu=False,
            archive_tmp=False,
        )
        self.assertTrue(target.is_dir())
        self.assertFalse((point / "no2.wfu").exists())
        self.assertFalse((point / "tmp").exists())
        self.assertTrue((target / "2ap.tab").exists())
        self.assertFalse((target / "no2.wfu").exists())
        self.assertFalse((target / "tmp").exists())

    def test_verify_outputs(self):
        point, _ = self._create()
        (point / "no2.wfu").write_text("wfu", encoding="utf-8")
        (point / "2ap.tab").write_text(
            "2.2 1 2 3 4 5\n", encoding="utf-8"
        )
        (point / "2app.tab").write_text(
            "2.2 1 2 3 4 5\n", encoding="utf-8"
        )
        self.assertEqual(task.verify_outputs(point), (True, ""))
        (point / "2app.tab").write_text("", encoding="utf-8")
        ok, reason = task.verify_outputs(point)
        self.assertFalse(ok)
        self.assertIn("2app.tab", reason)


class LoggerTests(unittest.TestCase):
    def test_log_survives_disk_quota_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            logger = Logger(Path(tmp) / "logs" / "scheduler.log")
            with mock.patch.object(
                Path,
                "open",
                side_effect=OSError(122, "Disk quota exceeded"),
            ):
                logger.log("test message")
            self.assertFalse(logger.ok)


class FailedPointsTests(unittest.TestCase):
    def test_only_terminal_failures_are_recorded(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            point = root / "runs" / "stage2" / "p"
            project = {
                "_root": str(root),
                "data_dir": str(root / "data"),
                "max_attempts": 2,
            }
            task.create_task(
                point, TEMPLATE, "p", "stage2", Coord(2.2, 0.5, 90.0), root
            )
            (point / "FAILED").write_text(
                json.dumps({"reason": "transient"}), encoding="utf-8"
            )
            task.update_task(point, attempt=1)
            spec = types.SimpleNamespace(point_dir=point)
            _record_existing_terminal_failures(project, [spec])
            self.assertFalse((root / "data" / "failed_points.csv").exists())

            task.update_task(point, attempt=2)
            _record_existing_terminal_failures(project, [spec])
            _record_existing_terminal_failures(project, [spec])
            path = root / "data" / "failed_points.csv"
            lines = path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 2)
            self.assertIn("transient", lines[1])

    def test_failed_points_csv_is_appended_and_keeps_coordinates(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            point = root / "runs" / "stage2" / "p"
            project = {
                "_root": str(root),
                "data_dir": str(root / "data"),
                "max_attempts": 2,
            }
            task.create_task(
                point, TEMPLATE, "p", "stage2", Coord(2.2, 0.5, 90.0), root
            )
            task.record_failed_point(
                project, point, attempt=1, reason="first", max_attempts=2
            )
            task.record_failed_point(
                project, point, attempt=2, reason="second", max_attempts=2
            )
            path = root / "data" / "failed_points.csv"
            lines = path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(lines[0].split(",")[-4:], ["r", "R", "theta", "reason"])
            self.assertEqual(len(lines), 3)
            self.assertIn("2.2000000000", lines[1])
            self.assertIn("0.5000000000", lines[1])
            self.assertIn("90.0000000000", lines[1])
            self.assertIn("second", lines[2])


class WorkQueueTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name) / "state"

    def tearDown(self):
        self.tmp.cleanup()

    def test_enqueue_claim_finish_recover_and_stop(self):
        workqueue.ensure_queue(self.state)
        shards = self.state / "queue" / "ready"
        self.assertEqual(len(list(shards.iterdir())), 16)

        pid = "task-a"
        ready = workqueue.enqueue(
            self.state, {"pid": pid, "task_dir": "runs/a"}
        )
        digest = hashlib.sha1(pid.encode("utf-8")).hexdigest()
        shard = f"{int(digest[:2], 16) % 16:02x}"
        self.assertEqual(ready, shards / shard / "task-a.task.json")
        self.assertTrue(ready.exists())
        self.assertEqual(workqueue.count_ready(self.state), 1)

        claimed = workqueue.claim(self.state, "pool/1", "worker 1")
        self.assertIsNotNone(claimed)
        claimed_path, data = claimed
        self.assertEqual(data["pid"], pid)
        self.assertTrue(data["enqueued_utc"])
        self.assertFalse(ready.exists())
        self.assertTrue(claimed_path.exists())
        self.assertIn("running", claimed_path.parts)
        self.assertIn("pool_1", claimed_path.parts)
        self.assertIn("worker_1", claimed_path.parts)
        self.assertIsNone(workqueue.claim(self.state, "pool", "2"))

        finished = workqueue.finish(self.state, claimed_path, "done")
        self.assertEqual(
            finished, self.state / "queue" / "done" / "task-a.task.json"
        )
        self.assertTrue(finished.exists())

        workqueue.enqueue(self.state, {"pid": "task-b"})
        claimed_b = workqueue.claim(self.state, "pool", "2")
        self.assertIsNotNone(claimed_b)
        self.assertEqual(workqueue.recover_running(self.state), 1)
        self.assertEqual(workqueue.count_ready(self.state), 1)

        workqueue.enqueue(self.state, {"pid": "task-c"})
        claimed_c = workqueue.claim(self.state, "pool", "3")
        self.assertIsNotNone(claimed_c)
        old = time.time() - 7200
        os.utime(claimed_c[0], (old, old))
        self.assertEqual(
            workqueue.recover_stale_running(self.state, 3600), 1
        )
        self.assertEqual(workqueue.count_ready(self.state), 2)

        self.assertFalse(workqueue.stop_requested(self.state))
        workqueue.request_stop(self.state)
        self.assertTrue(workqueue.stop_requested(self.state))
        stamp = (self.state / "stop.flag").read_text(encoding="utf-8")
        self.assertIn("T", stamp.strip())
        workqueue.clear_stop(self.state)
        self.assertFalse(workqueue.stop_requested(self.state))


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "root"
        self.root.mkdir()
        self.state = self.root / "state"
        self.bin_ok = Path(self.tmp.name) / "bin_ok"
        self.bin_bad = Path(self.tmp.name) / "bin_bad"
        self.bin_ok.mkdir()
        self.bin_bad.mkdir()
        _write_executable(
            self.bin_ok / "molpro",
            "#!/bin/sh\n"
            "printf '2.2 1.0 2.0 3.0 4.0 5.0\\n' > 2ap.tab\n"
            "printf '2.2 1.1 2.1 3.1 4.1 5.1\\n' > 2app.tab\n"
            "printf 'wfu\\n' > no2.wfu\n"
            "exit 0\n",
        )
        _write_executable(
            self.bin_bad / "molpro",
            "#!/bin/sh\n"
            "exit 7\n",
        )
        self.project = {
            "_root": str(self.root),
            "_state_dir": str(self.state),
            "runs_dir": str(self.root / "runs"),
            "nproc": 8,
            "molpro": {
                "command": "molpro",
                "args": ["-n", "{task_cores}", "-s"],
            },
        }

    def tearDown(self):
        self.tmp.cleanup()

    def _queue_task(self, name, pid, donors=None, **extra):
        point = self.root / "runs" / name
        data = task.create_task(
            point, TEMPLATE, pid, "stage2", Coord(2.2, 0.4, 90.0),
            self.root
        )
        data["task_dir"] = f"runs/{name}"
        data["donors"] = donors or []
        data.update(extra)
        queued = workqueue.enqueue(self.state, data)
        claimed = workqueue.claim(self.state, "p", "1")
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed[0].name, queued.name)
        return point, claimed[0]

    def test_run_one_success_with_donor(self):
        donor = self.root / "runs" / "seed"
        donor.mkdir(parents=True)
        (donor / "no2.wfu").write_text("seed", encoding="utf-8")
        point, claimed = self._queue_task(
            "success", "pid-success",
            donors=[{"pid": "seed", "dir": "runs/seed"}],
        )
        env = dict(os.environ)
        env["PATH"] = str(self.bin_ok) + os.pathsep + env.get("PATH", "")
        with mock.patch.dict(os.environ, env, clear=True):
            result = worker.run_one(
                self.project, claimed, pool_id="p", worker_id="1",
                task_cores=2
            )
        self.assertEqual(result, "done")
        self.assertTrue(task.is_done(point))
        done = task.read_done(point)
        self.assertEqual(done["pid"], "pid-success")
        self.assertEqual(done["donor_used"], "seed")
        self.assertIn("input_sha256", done)
        timing = json.loads((point / "timing.json").read_text())
        self.assertEqual(timing["status"], "done")
        self.assertEqual(timing["donor_used"], "seed")
        self.assertEqual(timing["pool_id"], "p")
        self.assertEqual(timing["worker_id"], "1")
        self.assertEqual(len(timing["donors_tried"]), 1)
        self.assertEqual(task.load_task(point)["status"], "done")
        self.assertTrue(
            (self.state / "queue" / "done" / claimed.name).exists()
        )
        self.assertFalse(claimed.exists())

    def test_run_one_failure_writes_failed(self):
        point, claimed = self._queue_task("failure", "pid-failure")
        env = dict(os.environ)
        env["PATH"] = str(self.bin_bad) + os.pathsep + env.get("PATH", "")
        with mock.patch.dict(os.environ, env, clear=True):
            result = worker.run_one(
                self.project, claimed, pool_id="p", worker_id="1",
                task_cores=2
            )
        self.assertEqual(result, "failed")
        self.assertFalse(task.is_done(point))
        self.assertTrue((point / "FAILED").exists())
        timing = json.loads((point / "timing.json").read_text())
        self.assertEqual(timing["status"], "failed")
        self.assertEqual(timing["molpro_returncodes"], [7])
        self.assertEqual(task.load_task(point)["status"], "failed")
        self.assertTrue(
            (self.state / "queue" / "failed" / claimed.name).exists()
        )
        failed_csv = self.root / "data" / "failed_points.csv"
        self.assertFalse(failed_csv.exists())

    def test_run_one_reuses_local_wfu(self):
        point, claimed = self._queue_task(
            "reuse",
            "pid-reuse",
            reuse_wfu=True,
            attempt=1,
        )
        (point / "no2.wfu").write_text("low", encoding="utf-8")
        (point / "2ap.tab").write_text("low-ap\n", encoding="utf-8")
        (point / "2app.tab").write_text("low-app\n", encoding="utf-8")
        env = dict(os.environ)
        env["PATH"] = str(self.bin_ok) + os.pathsep + env.get("PATH", "")
        with mock.patch.dict(os.environ, env, clear=True):
            result = worker.run_one(
                self.project, claimed, pool_id="p", worker_id="1",
                task_cores=2,
            )
        self.assertEqual(result, "done")
        self.assertTrue(task.is_done(point))
        done = task.read_done(point)
        self.assertTrue(done["reused_wfu"])
        self.assertIsNone(done["donor_used"])
        self.assertEqual(
            (point / "no2.wfu").read_text(encoding="utf-8"), "wfu\n"
        )
        archived = point / "archive" / "attempt_001" / "2ap.tab"
        self.assertTrue(archived.is_file())
        self.assertEqual(
            archived.read_text(encoding="utf-8"), "low-ap\n"
        )
        timing = json.loads((point / "timing.json").read_text())
        self.assertTrue(timing["reused_wfu"])

    def test_run_one_reuse_without_wfu_fails(self):
        point, claimed = self._queue_task(
            "reuse-missing",
            "pid-reuse-missing",
            reuse_wfu=True,
            attempt=1,
        )
        env = dict(os.environ)
        env["PATH"] = str(self.bin_ok) + os.pathsep + env.get("PATH", "")
        with mock.patch.dict(os.environ, env, clear=True):
            result = worker.run_one(
                self.project, claimed, pool_id="p", worker_id="1",
                task_cores=2,
            )
        self.assertEqual(result, "failed")
        self.assertFalse(task.is_done(point))
        failed = json.loads((point / "FAILED").read_text())
        self.assertIn("no2.wfu", failed["reason"])


if __name__ == "__main__":
    unittest.main()
