from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from . import config, task, workqueue


def _log(message: str) -> None:
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"[{stamp}] {message}", flush=True)


def _parse_utc(value) -> float | None:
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
    for key in ("_root", "root"):
        if project.get(key):
            return Path(project[key]).resolve()
    runs_dir = Path(project.get("runs_dir", "."))
    return runs_dir.resolve().parent


def _state_dir(project: dict, task_file: Path) -> Path:
    root = _project_root(project)
    value = project.get("_state_dir") or project.get("state_dir")
    if value:
        return config.resolve_path(root, value)
    try:
        parts = Path(task_file).resolve().parts
        index = parts.index("running")
        if index >= 2:
            return Path(*parts[: index - 1])
    except ValueError:
        pass
    return root / "state"


def _resolve_task_dir(project: dict, value) -> Path:
    if not value:
        raise ValueError("queue task has no task_dir")
    return config.resolve_path(_project_root(project), value)


def _remove_status(task_dir: Path, name: str) -> None:
    try:
        (task_dir / name).unlink()
    except FileNotFoundError:
        pass


def _donor_tried(entry: dict, ok: bool, reason: str = "") -> dict:
    result = {
        "pid": entry.get("pid"),
        "dir": entry.get("dir"),
        "ok": ok,
    }
    if reason:
        result["reason"] = reason
    return result


def run_one(
    project: dict,
    task_file: Path,
    pool_id: str = "p",
    worker_id: str = "1",
    task_cores: int | None = None,
    state_dir: Path | None = None,
) -> str:
    task_file = Path(task_file)
    data = task.read_json(task_file)
    pid = data.get("pid")
    if not pid:
        raise ValueError(f"queue task {task_file} has no pid")
    task_dir = _resolve_task_dir(project, data.get("task_dir"))
    root = _project_root(project)
    queue_state = Path(state_dir) if state_dir else _state_dir(project, task_file)
    stage = data.get("stage", "")
    coords = data.get("coords", {})
    donors = data.get("donors") or []
    attempt = int(data.get("attempt", 0))
    enqueued_utc = data.get("enqueued_utc")
    input_sha256 = data.get("input_sha256")
    reuse_wfu = bool(data.get("reuse_wfu", False))

    if task_cores is None:
        task_cores = (
            data.get("task_cores")
            or project.get("task_cores")
            or project.get("nproc", 8)
        )
    task_cores = int(task_cores)

    started_utc = task.utc_now()
    started_epoch = time.time()
    start_monotonic = time.monotonic()

    existing_task = task.load_task(task_dir)
    if existing_task is None:
        existing_task = {
            "pid": pid,
            "stage": stage,
            "coords": coords,
            "input": "point.inp",
            "input_sha256": input_sha256,
            "attempt": attempt,
        }
        task.save_task(task_dir, existing_task)
    task.update_task(
        task_dir,
        status="running",
        started_utc=started_utc,
        attempt=attempt,
        pool_id=pool_id,
        worker_id=worker_id,
    )
    _log(f"worker {worker_id}: started {pid} in {task_dir}")

    molpro_config = project.get("molpro") or {}
    command = molpro_config.get("command", "molpro")
    default_args = [
        "-n",
        "{task_cores}",
        "-s",
        "-W",
        "./",
        "-d",
        "tmp/",
        "--no-xml-output",
    ]
    raw_args = molpro_config.get("args", default_args)
    args = [str(arg).format(task_cores=task_cores) for arg in raw_args]
    args.append("point.inp")

    donors_tried: list[dict] = []
    return_codes: list[int] = []
    donor_used = None
    run_seconds_total = 0.0

    try:
        if reuse_wfu and not (task_dir / "no2.wfu").is_file():
            raise FileNotFoundError(
                "no2.wfu is missing; cannot reuse the low-precision result"
            )
        attempts = donors if donors and not reuse_wfu else [None]
        for donor in attempts:
            donor_entry = donor if isinstance(donor, dict) else {}
            donor_pid = donor_entry.get("pid")
            try:
                task.archive_attempt(
                    task_dir,
                    attempt,
                    keep_wfu=reuse_wfu,
                    archive_wfu=bool(project.get("archive_wfu", True)),
                    archive_tmp=bool(project.get("archive_tmp", True)),
                )
                donor_dir_value = donor_entry.get("dir")
                if donor_dir_value and not reuse_wfu:
                    donor_dir = config.resolve_path(root, donor_dir_value)
                    source = donor_dir / "no2.wfu"
                    if not source.is_file():
                        raise FileNotFoundError(
                            f"donor wfu missing: {source}"
                        )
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
                        [command] + args,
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
                                os.utime(task_file, None)
                            except OSError:
                                pass
                    returncode = int(returncode or 0)
                run_seconds = time.monotonic() - run_start
                run_seconds_total += run_seconds
                return_codes.append(returncode)

                ok, reason = task.verify_outputs(task_dir)
                if ok:
                    donor_used = donor_pid
                    donors_tried.append(_donor_tried(donor_entry, True))
                    break
                donors_tried.append(
                    _donor_tried(
                        donor_entry,
                        False,
                        reason
                        or f"molpro exited with {returncode}",
                    )
                )
                _log(
                    f"worker {worker_id}: {pid} attempt {attempt} "
                    f"failed: {reason or returncode}"
                )
            except Exception as exc:
                donors_tried.append(
                    _donor_tried(donor_entry, False, str(exc))
                )
                _log(
                    f"worker {worker_id}: {pid} attempt {attempt} "
                    f"error: {exc}"
                )

        finished_utc = task.utc_now()
        wall_seconds = time.monotonic() - start_monotonic
        enqueued_epoch = _parse_utc(enqueued_utc)
        queue_seconds = (
            max(0.0, started_epoch - enqueued_epoch)
            if enqueued_epoch is not None
            else None
        )

        if donor_used is not None or any(
            entry.get("ok") for entry in donors_tried
        ):
            status = "done"
            timing_status = "done"
        else:
            status = "failed"
            timing_status = "failed"

        timing = {
            "pid": pid,
            "enqueued_utc": enqueued_utc,
            "started_utc": started_utc,
            "finished_utc": finished_utc,
            "queue_seconds": queue_seconds,
            "run_seconds": run_seconds_total,
            "wall_seconds": wall_seconds,
            "attempt": attempt,
            "pool_id": pool_id,
            "worker_id": worker_id,
            "donor_used": donor_used,
            "donors_tried": donors_tried,
            "molpro_returncodes": return_codes,
            "reused_wfu": reuse_wfu,
            "status": timing_status,
        }
        task.write_json_atomic(task_dir / "timing.json", timing)

        if status == "done":
            if project.get("cleanup_tmp", True):
                shutil.rmtree(task_dir / "tmp", ignore_errors=True)
            _remove_status(task_dir, "FAILED")
            task.write_done(
                task_dir,
                {
                    "pid": pid,
                    "finished_utc": finished_utc,
                    "wall_seconds": wall_seconds,
                    "attempt": attempt,
                    "donor_used": donor_used,
                    "donors_tried": donors_tried,
                    "input_sha256": input_sha256,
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
            _remove_status(task_dir, "DONE")
            reason = donors_tried[-1].get("reason", "") if donors_tried else ""
            task.write_failed(
                task_dir,
                {
                    "pid": pid,
                    "finished_utc": finished_utc,
                    "wall_seconds": wall_seconds,
                    "attempt": attempt,
                    "donor_used": donor_used,
                    "donors_tried": donors_tried,
                    "input_sha256": input_sha256,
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

        workqueue.finish(queue_state, task_file, status)
        _log(
            f"worker {worker_id}: {pid} {status} "
            f"({wall_seconds:.1f}s, {len(donors_tried)} donor tries)"
        )
        return status
    except Exception as exc:
        finished_utc = task.utc_now()
        wall_seconds = time.monotonic() - start_monotonic
        timing = {
            "pid": pid,
            "enqueued_utc": enqueued_utc,
            "started_utc": started_utc,
            "finished_utc": finished_utc,
            "queue_seconds": None,
            "run_seconds": run_seconds_total,
            "wall_seconds": wall_seconds,
            "attempt": attempt,
            "pool_id": pool_id,
            "worker_id": worker_id,
            "donor_used": donor_used,
            "donors_tried": donors_tried,
            "molpro_returncodes": return_codes,
            "reused_wfu": reuse_wfu,
            "status": "failed",
            "reason": str(exc),
        }
        task.write_json_atomic(task_dir / "timing.json", timing)
        _remove_status(task_dir, "DONE")
        task.write_failed(
            task_dir,
            {
                "pid": pid,
                "finished_utc": finished_utc,
                "wall_seconds": wall_seconds,
                "attempt": attempt,
                "donor_used": donor_used,
                "donors_tried": donors_tried,
                "input_sha256": input_sha256,
                "reused_wfu": reuse_wfu,
                    "reason": str(exc),
            },
        )
        task.update_task(
            task_dir,
            status="failed",
            finished_utc=finished_utc,
            wall_seconds=wall_seconds,
            reason=str(exc),
        )
        try:
            workqueue.finish(queue_state, task_file, "failed")
        except Exception:
            pass
        _log(f"worker {worker_id}: {pid} failed with error: {exc}")
        return "failed"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="NO2 PES queue worker")
    parser.add_argument("--project-root", default=".", help="project root")
    parser.add_argument("--pool-id", default="pool", help="worker pool id")
    parser.add_argument("--worker-id", default="1", help="worker id")
    parser.add_argument(
        "--task-cores", type=int, default=None, help="cores per molpro task"
    )
    parser.add_argument(
        "--state-dir", default=None, help="override queue state directory"
    )
    args = parser.parse_args(argv)

    root = Path(args.project_root).resolve()
    project = config.load_project(root)
    project["_root"] = str(root)
    state_dir = config.resolve_path(
        root, args.state_dir or project.get("state_dir", "state")
    )
    project["_state_dir"] = str(state_dir)
    workqueue.ensure_queue(state_dir)

    idle_poll = float(project.get("idle_poll", 10))
    idle_timeout = float(project.get("idle_timeout", 3600))
    last_task_time = time.monotonic()

    _log(
        f"worker {args.worker_id}: pool {args.pool_id}, state {state_dir}"
    )
    while True:
        if workqueue.stop_requested(state_dir):
            _log(f"worker {args.worker_id}: stop flag set, exiting")
            return 0

        claimed = workqueue.claim(state_dir, args.pool_id, args.worker_id)
        if claimed is None:
            if idle_timeout > 0 and time.monotonic() - last_task_time >= idle_timeout:
                _log(f"worker {args.worker_id}: idle timeout, exiting")
                return 0
            time.sleep(max(0.1, idle_poll))
            continue

        last_task_time = time.monotonic()
        claimed_path, _ = claimed
        try:
            run_one(
                project,
                claimed_path,
                pool_id=args.pool_id,
                worker_id=args.worker_id,
                task_cores=args.task_cores,
                state_dir=state_dir,
            )
        except Exception as exc:
            _log(f"worker {args.worker_id}: task crashed: {exc}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
