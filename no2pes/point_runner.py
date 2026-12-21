from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from . import config, task


def _log(message: str) -> None:
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"[{stamp}] {message}", flush=True)


def _parse_utc(value):
    if not value:
        return None
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _project_root(project: dict) -> Path:
    return Path(project.get("_root", ".")).resolve()


def _resolve(project: dict, value) -> Path:
    return config.resolve_path(_project_root(project), value)


def _donors_from_task(data: dict) -> list[dict]:
    donors = data.get("donors") or []
    if donors:
        return [entry for entry in donors if isinstance(entry, dict)]
    parent = data.get("parent")
    parent_dir = data.get("parent_dir") or data.get("seed_dir")
    if parent and parent_dir:
        return [{"pid": parent, "dir": parent_dir}]
    return []


def _command(project: dict, task_cores: int) -> list[str]:
    molpro = project.get("molpro") or {}
    command = str(molpro.get("command", "molpro"))
    raw_args = molpro.get("args") or [
        "-n",
        "{task_cores}",
        "-s",
        "-W",
        "./",
        "-d",
        "tmp/",
        "--no-xml-output",
    ]
    args = [str(arg).format(task_cores=task_cores) for arg in raw_args]
    args.append("point.inp")
    return [command] + args


def run_task_dir(project: dict, task_dir: Path, task_cores: int | None = None) -> str:
    task_dir = Path(task_dir).resolve()
    data = task.load_task(task_dir)
    if data is None:
        raise SystemExit(f"task.json not found in {task_dir}")
    pid = data.get("pid", task_dir.name)
    stage = data.get("stage", "")
    if task_cores is None:
        task_cores = int(
            project.get("job_cores")
            or project.get("task_cores")
            or 8
        )
    task_cores = int(task_cores)

    attempt = int(data.get("attempt", 0)) or 1
    donors = _donors_from_task(data)
    fresh = bool(data.get("fresh", False))
    reuse_wfu = bool(data.get("reuse_wfu", False))
    if reuse_wfu and not (task_dir / "no2.wfu").is_file():
        reuse_wfu = False
    if stage != "eq" and not donors and not fresh and not reuse_wfu:
        raise SystemExit(
            f"{pid}: no donor WFU in task.json; run `pesctl prepare` "
            "or submit the parent point first"
        )

    started_utc = task.utc_now()
    started_epoch = time.time()
    start_monotonic = time.monotonic()
    enqueued_utc = data.get("enqueued_utc")
    task.update_task(
        task_dir,
        status="running",
        started_utc=started_utc,
        attempt=attempt,
    )
    _log(f"{pid}: started in {task_dir} (attempt {attempt})")

    donors_tried = []
    return_codes = []
    donor_used = None
    run_seconds_total = 0.0
    reasons = []

    candidates = [None] if (fresh or stage == "eq" or reuse_wfu) else donors
    for donor in candidates:
        donor = donor or {}
        donor_pid = donor.get("pid")
        try:
            task.archive_attempt(
                task_dir,
                attempt,
                keep_wfu=reuse_wfu,
                archive_wfu=bool(project.get("archive_wfu", True)),
                archive_tmp=bool(project.get("archive_tmp", True)),
            )
            donor_dir_value = donor.get("dir")
            if donor_dir_value and not reuse_wfu:
                donor_dir = _resolve(project, donor_dir_value)
                source = donor_dir / "no2.wfu"
                if not source.is_file():
                    raise FileNotFoundError(f"donor wfu missing: {source}")
                destination = task_dir / "no2.wfu"
                if source.resolve() != destination.resolve():
                    shutil.copy2(str(source), str(destination))

            run_start = time.monotonic()
            with (task_dir / "job.out").open(
                "w", encoding="utf-8"
            ) as stdout, (task_dir / "job.err").open(
                "w", encoding="utf-8"
            ) as stderr:
                process = subprocess.Popen(
                    _command(project, task_cores),
                    cwd=str(task_dir),
                    stdout=stdout,
                    stderr=stderr,
                )
                while True:
                    try:
                        returncode = int(process.wait(timeout=30))
                        break
                    except subprocess.TimeoutExpired:
                        try:
                            os.utime(task_dir / "task.json", None)
                        except OSError:
                            pass
            run_seconds_total += time.monotonic() - run_start
            return_codes.append(returncode)

            ok, reason = task.verify_outputs(task_dir)
            if ok:
                donor_used = donor_pid
                donors_tried.append(
                    {"pid": donor_pid, "dir": donor.get("dir"), "ok": True}
                )
                break
            reason = reason or f"molpro exited with {returncode}"
            reasons.append(reason)
            donors_tried.append(
                {
                    "pid": donor_pid,
                    "dir": donor.get("dir"),
                    "ok": False,
                    "reason": reason,
                }
            )
            _log(f"{pid}: attempt {attempt} failed: {reason}")
        except Exception as exc:
            reasons.append(str(exc))
            donors_tried.append(
                {
                    "pid": donor_pid,
                    "dir": donor.get("dir"),
                    "ok": False,
                    "reason": str(exc),
                }
            )
            _log(f"{pid}: attempt {attempt} error: {exc}")

    finished_utc = task.utc_now()
    wall_seconds = time.monotonic() - start_monotonic
    enqueued_epoch = _parse_utc(enqueued_utc)
    queue_seconds = (
        max(0.0, started_epoch - enqueued_epoch)
        if enqueued_epoch is not None
        else None
    )
    success = donor_used is not None or any(
        entry.get("ok") for entry in donors_tried
    )
    status = "done" if success else "failed"

    timing = {
        "pid": pid,
        "enqueued_utc": enqueued_utc,
        "started_utc": started_utc,
        "finished_utc": finished_utc,
        "queue_seconds": queue_seconds,
        "run_seconds": run_seconds_total,
        "wall_seconds": wall_seconds,
        "attempt": attempt,
        "pool_id": "serial",
        "worker_id": "point_runner",
        "donor_used": donor_used,
        "donors_tried": donors_tried,
        "molpro_returncodes": return_codes,
        "reused_wfu": reuse_wfu,
        "status": status,
    }
    task.write_json_atomic(task_dir / "timing.json", timing)

    if success:
        if project.get("cleanup_tmp", True):
            shutil.rmtree(task_dir / "tmp", ignore_errors=True)
        try:
            (task_dir / "FAILED").unlink()
        except FileNotFoundError:
            pass
        task.write_done(
            task_dir,
            {
                "pid": pid,
                "finished_utc": finished_utc,
                "wall_seconds": wall_seconds,
                "attempt": attempt,
                "donor_used": donor_used,
                "donors_tried": donors_tried,
                "input_sha256": data.get("input_sha256"),
                "reused_wfu": reuse_wfu,
                },
        )
        task.update_task(
            task_dir,
            status="done",
            finished_utc=finished_utc,
            wall_seconds=wall_seconds,
            donor_used=donor_used,
            reuse_wfu=False,
        )
    else:
        try:
            (task_dir / "DONE").unlink()
        except FileNotFoundError:
            pass
        reason = reasons[-1] if reasons else "all donor attempts failed"
        task.write_failed(
            task_dir,
            {
                "pid": pid,
                "finished_utc": finished_utc,
                "wall_seconds": wall_seconds,
                "attempt": attempt,
                "donor_used": donor_used,
                "donors_tried": donors_tried,
                "input_sha256": data.get("input_sha256"),
                "reused_wfu": reuse_wfu,
                    "reason": reason,
            },
        )
        task.update_task(
            task_dir,
            status="failed",
            finished_utc=finished_utc,
            wall_seconds=wall_seconds,
            donor_used=donor_used,
            reason=reason,
        )

    _log(
        f"{pid}: {status} ({wall_seconds:.1f}s, "
        f"{len(donors_tried)} donor tries)"
    )
    return status


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Run one NO2 PES point")
    parser.add_argument("--task-dir", default=".")
    parser.add_argument("--project-root", default=".")
    parser.add_argument("--task-cores", type=int, default=None)
    args = parser.parse_args(argv)

    root = Path(args.project_root).resolve()
    project = config.load_project(root)
    project["_root"] = str(root)
    status = run_task_dir(project, Path(args.task_dir), args.task_cores)
    return 0 if status == "done" else 1


if __name__ == "__main__":
    sys.exit(main())
