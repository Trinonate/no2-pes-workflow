import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import recover_stage2
from no2pes import config, grid, lsf, scheduler, task


TEMPLATE = """***,no2
roo=2.2
R=0.5
theta=90 Degree
geometry={
N 0 0 0
o1 0 -1.1 0
o2 0 1.1 0
}
"""

FAKE_MOLPRO = """#!/bin/bash
set -e
echo "wfu" > no2.wfu
echo "0.5 1.0 2.0 3.0 4.0 5.0" > 2ap.tab
echo "0.5 1.5 2.5 3.5 4.5 5.5" > 2app.tab
exit 0
"""


class FakeLSF:
    def __init__(self):
        self.jobs = {}
        self.counter = 0
        self.lock = threading.Lock()

    def _launch(self, directory):
        with self.lock:
            self.counter += 1
            jobid = f"fake{self.counter}"
        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
        process = subprocess.Popen(
            ["bash", "job.sh"],
            cwd=str(directory),
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        with self.lock:
            self.jobs[jobid] = process
        return jobid

    def submit_pool(self, pool_dir):
        return self._launch(pool_dir)

    def submit_task(self, task_dir):
        return self._launch(task_dir)

    def job_stat(self, jobid):
        process = self.jobs.get(jobid)
        if process is None:
            return ""
        code = process.poll()
        return "RUN" if code is None else ("DONE" if code == 0 else "EXIT")

    def job_alive(self, jobid):
        return self.job_stat(jobid) in lsf.ALIVE_STATES

    def kill_job(self, jobid):
        process = self.jobs.get(jobid)
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
        return True

    def wait_all(self):
        for process in self.jobs.values():
            try:
                process.wait(timeout=30)
            except subprocess.TimeoutExpired:
                process.kill()


class SchedulerIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "config").mkdir()
        (self.root / "runs").mkdir()
        (self.root / "template.in").write_text(TEMPLATE, encoding="utf-8")
        fake = self.root / "fake_molpro.sh"
        fake.write_text(FAKE_MOLPRO, encoding="utf-8")
        fake.chmod(0o755)
        (self.root / "config" / "project.yaml").write_text(
            "\n".join(
                [
                    "template: template.in",
                    "stage2: config/stage2.csv",
                    "stage2_bad_points: config/stage2_bad_points.csv",
                    "queue: mpi",
                    "pool_cores: 64",
                    "tasks_per_64_cores: 6",
                    "task_cores: 8",
                    "job_queue: serial",
                    "job_cores: 8",
                    "cores: 64",
                    "theta_range: [0.0, 90.0]",
                    "equilibrium:",
                    "  r: 2.2",
                    "  R: 0.5",
                    "  theta: 90.0",
                    "min_bond: 0.6",
                    "donor_candidates: 3",
                    "max_attempts: 2",
                    "poll: 1",
                    "idle_poll: 1",
                    "idle_timeout: 30",
                    "molpro:",
                    f"  command: {fake}",
                    "  args: ['-n', '{task_cores}', '-s', '-W', './', '-d', 'tmp/', '--no-xml-output']",
                    "",
                ]
            ),
            encoding="utf-8",
        )
        (self.root / "config" / "lines.yaml").write_text(
            "\n".join(
                [
                    "equilibrium:",
                    "  r: 2.2",
                    "  R: 0.5",
                    "  theta: 90.0",
                    "r: [2.0, 2.2]",
                    "R: [0.4, 0.5]",
                    "theta: [90.0]",
                    "",
                ]
            ),
            encoding="utf-8",
        )
        self.fake = FakeLSF()
        self.original = {
            "submit_pool": lsf.submit_pool,
            "submit_task": lsf.submit_task,
            "job_stat": lsf.job_stat,
            "job_alive": lsf.job_alive,
            "kill_job": lsf.kill_job,
        }
        lsf.submit_pool = self.fake.submit_pool
        lsf.submit_task = self.fake.submit_task
        lsf.job_stat = self.fake.job_stat
        lsf.job_alive = self.fake.job_alive
        lsf.kill_job = self.fake.kill_job

    def tearDown(self):
        self.fake.wait_all()
        for name, function in self.original.items():
            setattr(lsf, name, function)
        self.tmp.cleanup()

    def test_generate_uses_new_layout_and_two_decimal_names(self):
        self.assertEqual(scheduler.generate_stage(self.root, "stage1"), 0)
        eq_dir = self.root / "runs" / "stage1" / "eq"
        self.assertTrue((eq_dir / "task.json").is_file())
        self.assertEqual(scheduler.generate_stage(self.root, "stage2"), 0)
        self.assertTrue((self.root / "config" / "stage2.csv").is_file())
        self.assertTrue((self.root / "data" / "normalized_stage2.csv").is_file())
        specs = grid.build_stage2_specs(self.root, config.load_project(self.root))
        self.assertTrue(specs)
        for spec in specs:
            self.assertTrue(spec.point_dir.name.startswith("r_"))
            self.assertRegex(spec.point_dir.name, r"_R_\d+\.\d{2}_th_\d+\.\d{2}$")
            self.assertTrue((spec.point_dir / "point.inp").is_file())
        self.assertEqual(scheduler.verify_generated(self.root, "stage2"), len(specs))

    def test_recover_scan_and_order_all_failed_points(self):
        self.assertEqual(scheduler.generate_stage(self.root, "stage1"), 0)
        self.assertEqual(scheduler.generate_stage(self.root, "stage2"), 0)
        eq_dir = self.root / "runs" / "stage1" / "eq"
        (eq_dir / "DONE").write_text("{}", encoding="utf-8")
        (eq_dir / "no2.wfu").write_text("wfu", encoding="utf-8")
        specs = grid.build_stage2_specs(
            self.root, config.load_project(self.root)
        )
        terminal = specs[0]
        waiting = specs[1]
        for spec, attempt in ((terminal, 2), (waiting, 1)):
            task.update_task(
                spec.point_dir, status="failed", attempt=attempt
            )
            (spec.point_dir / "FAILED").write_text(
                json.dumps(
                    {
                        "pid": spec.pid,
                        "attempt": attempt,
                        "reason": "disk quota",
                    }
                ),
                encoding="utf-8",
            )

        (terminal.point_dir / "task.json").unlink()
        failed_csv = self.root / "data" / "failed_points.csv"
        if failed_csv.exists():
            failed_csv.unlink()

        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(recover_stage2.scan(self.root), 0)
        rows = failed_csv.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(rows), 3)
        self.assertIn(str(waiting.pid), rows[1] + rows[2])
        self.assertIn(str(terminal.pid), rows[1] + rows[2])
        terminal_data = task.load_task(terminal.point_dir)
        self.assertEqual(terminal_data["attempt"], 2)
        self.assertTrue(terminal_data["failure_recorded"])
        waiting_data = task.load_task(waiting.point_dir)
        self.assertFalse(waiting_data.get("failure_recorded", False))

        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(recover_stage2.scan(self.root), 0)
        rows = failed_csv.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(rows), 3)

        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            self.assertEqual(
                recover_stage2.recalc(
                    self.root, dry_run=True, submit=False
                ),
                0,
            )
        lines = [
            line for line in buffer.getvalue().splitlines()
            if line.startswith("[dry-run] reset ")
        ]
        self.assertEqual(len(lines), 2)
        self.assertIn("terminal", lines[0])
        self.assertIn("attempt=2/2", lines[0])
        self.assertIn("waiting", lines[1])
        self.assertIn("attempt=1/2", lines[1])

    def test_run_stage1_then_stage2_pool_status_and_retry(self):
        self.assertEqual(scheduler.run_stage1(self.root, poll=1), 0)
        eq_dir = self.root / "runs" / "stage1" / "eq"
        self.assertTrue(task.is_done(eq_dir))
        self.assertEqual(scheduler.run_stage2(self.root, cores=64, poll=1), 0)
        specs = grid.build_stage2_specs(self.root, config.load_project(self.root))
        for spec in specs:
            self.assertTrue(task.is_done(spec.point_dir), spec.pid)
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            scheduler.status(self.root, "stage2")
        text = buffer.getvalue()
        self.assertIn("stage: stage2", text)
        self.assertIn(f"{len(specs)}/{len(specs)}", text)
        self.assertIn("100.0%", text)

        bad = specs[0]
        bad_csv = self.root / "config" / "bad.csv"
        bad_csv.write_text(
            f"r,R,theta\n{bad.coords.r},{bad.coords.R},{bad.coords.theta}\n",
            encoding="utf-8",
        )
        self.assertEqual(
            scheduler.retry_stage2(self.root, points_path=str(bad_csv)), 0
        )
        self.assertTrue(task.is_done(bad.point_dir))


if __name__ == "__main__":
    unittest.main()
