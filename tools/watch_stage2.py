#!/usr/bin/env python3
"""Standalone stage2 watchdog.

It polls `pesctl status stage2`. If the stage2 pool is empty while pending
tasks remain, it runs:

    ./pesctl stop stage2 --now
    ./pesctl submit stage2 --cores <cores>

It does not modify runs/, DONE markers, TAB files, or no2.wfu files.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path


PROGRESS_RE = re.compile(
    r"\]\s+(\d+)/(\d+)\s+[\d.]+%.*?"
    r"done=(\d+) failed=(\d+) blocked=(\d+) pending=(\d+)"
)
SCHED_RE = re.compile(
    r"scheduler\[stage2\]: status=(\S+) pid=(\S+) alive=(\S+).*?"
    r"stop=(\S+)"
)
QUEUE_RE = re.compile(r"queue: ready=(\d+) running=(\d+)")
POOL_RE = re.compile(r"pool\s+(\d+)\s+jobid=(\S+)\s+state=(\S+)\s+running=(\d+)")

ALIVE_POOL_STATES = {
    "PEND",
    "RUN",
    "PSUSP",
    "USUSP",
    "SSUSP",
    "WAIT",
}


class Watchdog:
    def __init__(self, args):
        self.args = args
        self.root = Path(args.root).resolve()
        self.state_dir = self.root / "state"
        self.log_path = self.root / "logs" / "watch_stage2.log"
        self.stop_file = self.root / "state" / "watch_stage2.stop"
        self.restart_marker = self.root / "state" / "watch_stage2.restarting"
        self.lock_path = self.root / "state" / "watch_stage2.lock"
        self.pid_path = self.root / "state" / "watch_stage2.pid"
        self.empty_checks = 0
        self.restart_count = 0
        self.stopping = False
        self._lock_handle = None

    def log(self, message):
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        line = f"[{stamp}] {message}"
        try:
            print(line, flush=True)
        except OSError:
            pass
        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            with self.log_path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        except OSError as exc:
            try:
                print(f"warning: cannot write watchdog log: {exc}", file=sys.stderr)
            except OSError:
                pass

    def acquire_lock(self):
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self._lock_handle = self.lock_path.open("a+", encoding="utf-8")
        try:
            fcntl.flock(
                self._lock_handle.fileno(),
                fcntl.LOCK_EX | fcntl.LOCK_NB,
            )
        except BlockingIOError:
            self.log(f"ERROR another watchdog is already running: {self.lock_path}")
            self._lock_handle.close()
            self._lock_handle = None
            return False
        self.pid_path.write_text(str(os.getpid()) + "\n", encoding="utf-8")
        return True

    def release_lock(self):
        try:
            if self.pid_path.exists():
                self.pid_path.unlink()
        except OSError:
            pass
        if self._lock_handle is not None:
            try:
                fcntl.flock(self._lock_handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            self._lock_handle.close()
            self._lock_handle = None

    def signal_stop(self, signum, _frame):
        self.stopping = True
        self.log(f"STOP manual signal={signum}")

    def read_state(self):
        path = self.state_dir / "scheduler_stage2.json"
        if not path.is_file():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def cores(self, state):
        if self.args.cores is not None:
            return int(self.args.cores)
        value = state.get("cores")
        if value:
            try:
                return int(value)
            except (TypeError, ValueError):
                pass
        try:
            sys.path.insert(0, str(self.root))
            from no2pes.config import load_project

            return int(load_project(self.root).get("cores", 64))
        except Exception:
            return 64

    def status(self):
        command = [str(self.root / "pesctl"), "status", "stage2"]
        try:
            result = subprocess.run(
                command,
                cwd=str(self.root),
                capture_output=True,
                text=True,
                timeout=self.args.status_timeout,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return None, f"status command failed: {exc}"
        text = (result.stdout or "") + (result.stderr or "")
        if result.returncode != 0:
            return None, f"status command exit={result.returncode}: {text.strip()}"
        return text, ""

    def parse_status(self, text):
        progress = PROGRESS_RE.search(text)
        if not progress:
            return None, "cannot parse stage2 progress line"
        total = int(progress.group(2))
        done = int(progress.group(3))
        failed = int(progress.group(4))
        blocked = int(progress.group(5))
        pending = int(progress.group(6))
        sched = SCHED_RE.search(text)
        queue = QUEUE_RE.search(text)
        pools = [
            {
                "number": int(match.group(1)),
                "jobid": match.group(2),
                "state": match.group(3),
                "running": int(match.group(4)),
            }
            for match in POOL_RE.finditer(text)
        ]
        return {
            "total": total,
            "done": done,
            "failed": failed,
            "blocked": blocked,
            "pending": pending,
            "scheduler_status": sched.group(1) if sched else "idle",
            "pid": sched.group(2) if sched else "",
            "alive": sched.group(3) if sched else "no",
            "stop": sched.group(4) if sched else "no",
            "ready": int(queue.group(1)) if queue else 0,
            "running": int(queue.group(2)) if queue else 0,
            "pools": pools,
        }, ""

    def pool_blocking(self, pool):
        return pool["state"] in ALIVE_POOL_STATES or pool["state"] == "UNKNOWN"

    def run_pesctl(self, *args):
        command = [str(self.root / "pesctl"), *map(str, args)]
        if self.args.dry_run:
            self.log("DRY-RUN " + " ".join(command))
            return 0
        try:
            result = subprocess.run(
                command,
                cwd=str(self.root),
                capture_output=True,
                text=True,
                timeout=self.args.command_timeout,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            self.log(f"ERROR command failed: {' '.join(command)}: {exc}")
            return 1
        output = ((result.stdout or "") + (result.stderr or "")).strip()
        if output:
            self.log(f"COMMAND {' '.join(command)} -> {output.splitlines()[-1]}")
        if result.returncode != 0:
            self.log(
                f"ERROR command exit={result.returncode}: {' '.join(command)}"
            )
            return result.returncode
        return 0

    def wait_stopped(self):
        deadline = time.monotonic() + self.args.stop_timeout
        while time.monotonic() < deadline:
            text, error = self.status()
            if error:
                self.log(f"ERROR while confirming stop: {error}")
                return False
            info, error = self.parse_status(text)
            if error:
                self.log(f"ERROR while confirming stop: {error}")
                return False
            if info["alive"] == "no":
                if not any(self.pool_blocking(pool) for pool in info["pools"]):
                    return True
            if self.stopping:
                return False
            time.sleep(self.args.stop_poll)
        self.log("ERROR stop timeout; old scheduler or pool jobs still present")
        return False

    def restart(self, reason, state):
        cores = self.cores(state)
        if self.restart_count >= self.args.max_restarts:
            self.log(
                f"ERROR max_restarts={self.args.max_restarts} reached; "
                f"reason={reason}"
            )
            return False
        self.restart_count += 1
        restart_time = datetime.now().isoformat(timespec="seconds")
        self.log(
            f"ERROR reason={reason} restart_time={restart_time} "
            f"restart={self.restart_count}/{self.args.max_restarts} cores={cores}"
        )
        try:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            self.restart_marker.write_text(restart_time + "\n", encoding="utf-8")
            if self.run_pesctl("stop", "stage2", "--now") != 0:
                return False
            if not self.wait_stopped():
                return False
            # Remove stale scheduler state/stop flag before starting a new run.
            if self.run_pesctl("clear", "stage2") != 0:
                return False
            if self.run_pesctl("submit", "stage2", "--cores", str(cores)) != 0:
                return False
            self.empty_checks = 0
            self.log(f"RESTART submitted stage2 cores={cores}")
            time.sleep(self.args.startup_wait)
            return True
        finally:
            try:
                self.restart_marker.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                pass

    def check_once(self):
        if self.stop_file.exists():
            self.log("STOP manual stop_file")
            try:
                self.stop_file.unlink()
            except OSError:
                pass
            return "stop"
        if self.stopping:
            return "stop"

        state = self.read_state()
        text, error = self.status()
        if error:
            self.log(f"ERROR {error}")
            return "error"
        info, error = self.parse_status(text)
        if error:
            self.log(f"ERROR {error}")
            return "error"

        summary = (
            f"done={info['done']} total={info['total']} "
            f"failed={info['failed']} blocked={info['blocked']} "
            f"pending={info['pending']} ready={info['ready']} "
            f"running={info['running']} scheduler={info['scheduler_status']} "
            f"alive={info['alive']} cores={self.cores(state)}"
        )

        if info["total"] <= 0:
            self.log(f"ERROR no stage2 tasks found; {summary}")
            return "error"
        if (
            info["pending"] == 0
            and info["failed"] == 0
            and info["blocked"] == 0
            and info["done"] == info["total"]
        ):
            self.log(f"COMPLETE {summary}")
            return "complete"
        if info["pending"] == 0 and (info["failed"] or info["blocked"]):
            self.log(f"ERROR terminal failures {summary}")
            return "terminal"

        if info["stop"] == "yes":
            if self.restart_marker.exists():
                self.log(f"STOP script restart marker present; {summary}")
            else:
                self.log(f"STOP manual stop flag set; exiting; {summary}")
                return "stop"

        empty = (
            info["pending"] > 0
            and info["ready"] == 0
            and info["running"] == 0
        )
        # A stale/dead scheduler is always an error.
        if info["alive"] == "no":
            empty = True
        if empty:
            self.empty_checks += 1
            self.log(f"WAIT empty_check={self.empty_checks}/{self.args.empty_checks} {summary}")
            if self.empty_checks >= self.args.empty_checks:
                reason = "scheduler dead" if info["alive"] == "no" else "stage2 pool empty"
                if self.args.dry_run:
                    self.log(f"DRY-RUN would restart: reason={reason} {summary}")
                    self.empty_checks = 0
                    return "restart-dry"
                if not self.restart(reason, state):
                    return "error"
                return "restarted"
            return "ok"
        self.empty_checks = 0
        self.log(f"OK {summary}")
        return "ok"

    def run(self):
        if not self.acquire_lock():
            return 1
        old_int = signal.getsignal(signal.SIGINT)
        old_term = signal.getsignal(signal.SIGTERM)
        signal.signal(signal.SIGINT, self.signal_stop)
        signal.signal(signal.SIGTERM, self.signal_stop)
        self.log(
            f"START interval={self.args.interval}s empty_checks={self.args.empty_checks} "
            f"max_restarts={self.args.max_restarts} dry_run={self.args.dry_run}"
        )
        try:
            while not self.stopping:
                result = self.check_once()
                if result in ("complete", "terminal", "stop", "error"):
                    return 0 if result in ("complete", "stop") else 1
                if self.args.once:
                    return 0
                deadline = time.monotonic() + self.args.interval
                while not self.stopping and time.monotonic() < deadline:
                    time.sleep(min(1.0, deadline - time.monotonic()))
            self.log("STOP manual")
            return 0
        finally:
            signal.signal(signal.SIGINT, old_int)
            signal.signal(signal.SIGTERM, old_term)
            self.release_lock()


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Watch and restart stage2 if its pool empties")
    parser.add_argument("--root", default=str(Path(__file__).resolve().parents[1]))
    parser.add_argument("--interval", type=int, default=120)
    parser.add_argument("--empty-checks", type=int, default=2)
    parser.add_argument("--cores", type=int, default=None)
    parser.add_argument("--max-restarts", type=int, default=3)
    parser.add_argument("--status-timeout", type=int, default=120)
    parser.add_argument("--command-timeout", type=int, default=120)
    parser.add_argument("--stop-timeout", type=int, default=60)
    parser.add_argument("--stop-poll", type=int, default=5)
    parser.add_argument("--startup-wait", type=int, default=30)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--once", action="store_true")
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    if args.interval < 10:
        args.interval = 10
    return Watchdog(args).run()


if __name__ == "__main__":
    raise SystemExit(main())
